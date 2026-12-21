"""Read-only, scoped comparison of one MongoDB weekend against PostgreSQL/S3.

This is a diagnostic, not a cutover approval: operational collections and UI
behavior must be verified separately, and the source must be quiescent.
"""
import argparse
import gzip
import json
import os
import sys
from datetime import datetime, timezone

from bson import json_util
from pymongo import MongoClient
from sqlalchemy import select

from .database import Artifact, DatasetStatus, Event, S3Object, Session, SessionRecord, db_session
from .migrate_mongo import clean, verify_telemetry_coverage
from .object_store import ObjectStore
from .postgres_ingestion import parse_time


def verify_weekend(db, source, store, event_id: str) -> dict:
    mismatches = []
    event = source.events.find_one({"_id": event_id})
    if not event:
        raise ValueError("Source event not found")
    target_event = db.get(Event, event_id)
    if not target_event or target_event.payload != clean(event):
        mismatches.append({"subject": event_id, "dataset": "event", "reason": "missing or different payload"})
    sessions = list(source.sessions.find({"event_id": event_id}))
    if not sessions:
        raise ValueError("Source event has no sessions")
    target_ids = set(db.scalars(select(Session.id).where(Session.event_id == event_id)))
    source_ids = {str(row["_id"]) for row in sessions}
    scheduled_ids = {str(item.get("id")) for item in event.get("sessions", []) if item.get("id")}
    completeness = []
    if not scheduled_ids or scheduled_ids != source_ids or len(scheduled_ids) != len(event.get("sessions", [])):
        completeness.append("The event schedule and stored session IDs do not match.")
    if not any(str(row.get("code", "")).upper() == "R" for row in sessions):
        completeness.append("The event has no stored race session.")
    if source_ids != target_ids:
        mismatches.append({"subject": event_id, "dataset": "sessions", "reason": "session ID sets differ", "source_count": len(source_ids), "target_count": len(target_ids)})
    counts = {"sessions": len(sessions), "records": 0, "artifacts": 0, "telemetry_objects": 0, "statuses": 0}
    mappings = (("results", "result"), ("laps", "lap"), ("strategies", "strategy"), ("weather_samples", "weather"), ("race_control_messages", "race-control"))
    for session in sessions:
        sid = str(session["_id"])
        stored = db.get(Session, sid)
        if not stored or stored.payload != clean(session):
            mismatches.append({"subject": sid, "dataset": "session", "reason": "missing or different payload"})
        for collection, kind in mappings:
            source_rows = list(source[collection].find({"session_id": sid}))
            target_rows = {row.identity: row for row in db.scalars(select(SessionRecord).where(SessionRecord.session_id == sid, SessionRecord.kind == kind))}
            if len(source_rows) != len(target_rows):
                mismatches.append({"subject": sid, "dataset": collection, "reason": "row counts differ", "source_count": len(source_rows), "target_count": len(target_rows)})
            for source_row in source_rows:
                key = str(source_row.get("_id"))
                target_row = target_rows.get(key)
                if not target_row or target_row.payload != clean(source_row):
                    mismatches.append({"subject": sid, "dataset": collection, "reason": "missing or different row", "identity": key})
                counts["records"] += 1
        source_artifacts = list(source.artifacts.find({"session_id": sid}))
        target_artifacts = list(db.scalars(select(Artifact).where(Artifact.session_id == sid, Artifact.kind != "telemetry-lap")))
        if len(source_artifacts) != len(target_artifacts):
            mismatches.append({"subject": sid, "dataset": "artifacts", "reason": "artifact counts differ", "source_count": len(source_artifacts), "target_count": len(target_artifacts)})
        for artifact in source_artifacts:
            target = db.get(Artifact, str(artifact["_id"]))
            if not target or target.payload != clean(artifact):
                mismatches.append({"subject": sid, "dataset": "artifacts", "reason": "missing or different artifact", "identity": str(artifact["_id"])})
            counts["artifacts"] += 1
        source_states = list(source.dataset_status.find({"subject": sid}))
        state_map = {str(item.get("dataset")): item for item in source_states}
        starts = parse_time(session.get("starts_at"))
        if not starts or starts > datetime.now(timezone.utc):
            completeness.append(f"{sid}: session start is absent or in the future.")
        for dataset in ("summary", "results", "laps", "strategy", "weather", "race-control"):
            if state_map.get(dataset, {}).get("availability") not in {"available", "unavailable"}:
                completeness.append(f"{sid}: {dataset} is not in a terminal availability state.")
        if str(session.get("code", "")).upper() == "R":
            if state_map.get("results", {}).get("availability") != "available" or source.results.count_documents({"session_id": sid}) == 0:
                completeness.append(f"{sid}: race classification is not available.")
            if int(session.get("season") or 0) >= 2018 and state_map.get("telemetry", {}).get("availability") not in {"available", "unavailable"}:
                completeness.append(f"{sid}: telemetry is not in a terminal availability state.")
        if state_map.get("telemetry", {}).get("availability") == "available":
            try:
                verify_telemetry_coverage(source, sid)
            except ValueError:
                completeness.append(f"{sid}: source telemetry coverage is incomplete.")
        target_states = list(db.scalars(select(DatasetStatus).where(DatasetStatus.subject == sid)))
        if len(source_states) != len(target_states):
            mismatches.append({"subject": sid, "dataset": "statuses", "reason": "status counts differ", "source_count": len(source_states), "target_count": len(target_states)})
        for state in source_states:
            target = db.scalar(select(DatasetStatus).where(DatasetStatus.subject == sid, DatasetStatus.dataset == state["dataset"]))
            if not target or target.availability != state.get("availability") or target.checksum != state.get("checksum") or target.last_synced_at != parse_time(state.get("last_synced_at")):
                mismatches.append({"subject": sid, "dataset": str(state["dataset"]), "reason": "status, checksum or timestamp differs"})
            counts["statuses"] += 1
        telemetry = list(source.telemetry_laps.find({"session_id": sid}))
        targets = list(db.scalars(select(Artifact).where(Artifact.session_id == sid, Artifact.kind == "telemetry-lap")))
        if len(telemetry) != len(targets):
            mismatches.append({"subject": sid, "dataset": "telemetry", "reason": "object counts differ", "source_count": len(telemetry), "target_count": len(targets)})
        for source_object in telemetry:
            object_id = str(source_object["_id"])
            target = db.get(Artifact, f"telemetry:{object_id}")
            obj = db.get(S3Object, target.object_id) if target and target.object_id else None
            if not obj or store is None:
                mismatches.append({"subject": sid, "dataset": "telemetry", "reason": "missing object reference or object-store access", "identity": object_id})
            else:
                try:
                    restored = json_util.loads(gzip.decompress(store.read(obj)))
                    if json_util.dumps(restored, sort_keys=True) != json_util.dumps(source_object, sort_keys=True):
                        raise ValueError("object content differs")
                except Exception as exc:
                    mismatches.append({"subject": sid, "dataset": "telemetry", "reason": type(exc).__name__, "identity": object_id})
            counts["telemetry_objects"] += 1
    return {"event_id": event_id, "matched": not mismatches, "complete_weekend": not completeness, "completeness_issues": completeness, "counts": counts, "mismatches": mismatches, "scope": "session data and telemetry only; reference data, operational data and UI require separate verification"}


def verify_unscoped_artifacts(db, source, store) -> dict:
    mismatches = []
    documents = list(source.artifacts.find({"session_id": None}))
    targets = list(db.scalars(select(Artifact).where(Artifact.session_id.is_(None), Artifact.payload["encoding"].astext == "gzip-extended-json")))
    if len(documents) != len(targets):
        mismatches.append({"reason": "artifact counts differ", "source_count": len(documents), "target_count": len(targets)})
    for document in documents:
        ident = str(document["_id"])
        artifact = db.get(Artifact, ident)
        obj = db.get(S3Object, artifact.object_id) if artifact and artifact.object_id else None
        if not artifact or artifact.session_id is not None or not obj or store is None:
            mismatches.append({"identity": ident, "reason": "missing object reference or object-store access"})
            continue
        try:
            decoded = json_util.loads(gzip.decompress(store.read(obj)))
            if json_util.dumps(decoded, sort_keys=True) != json_util.dumps(document, sort_keys=True):
                raise ValueError("object content differs")
        except Exception as exc:
            mismatches.append({"identity": ident, "reason": type(exc).__name__})
    return {"matched": not mismatches, "source_count": len(documents), "target_count": len(targets), "mismatches": mismatches, "scope": "unscoped generated artifacts only"}


def main():
    parser = argparse.ArgumentParser(description="Compare one source weekend with PostgreSQL and S3 without writing data")
    selection = parser.add_mutually_exclusive_group(required=True)
    selection.add_argument("--event")
    selection.add_argument("--unscoped-artifacts", action="store_true")
    parser.add_argument("--source-db", default=os.getenv("MONGO_SOURCE_DATABASE", "race_data"))
    args = parser.parse_args()
    uri = os.getenv("MONGO_SOURCE_URL")
    if not uri:
        parser.error("MONGO_SOURCE_URL is required outside the repository")
    source = MongoClient(uri, tz_aware=True)[args.source_db]
    with db_session() as db:
        store = ObjectStore()
        result = verify_weekend(db, source, store, args.event) if args.event else verify_unscoped_artifacts(db, source, store)
    print(json.dumps(result, default=str, indent=2))
    if not result["matched"] or (args.event and not result["complete_weekend"]):
        sys.exit(1)


if __name__ == "__main__":
    main()
