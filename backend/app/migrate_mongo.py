"""Resumable, credential-free MongoDB to PostgreSQL/S3 migration command.

Credentials are supplied at runtime through MONGO_SOURCE_URL, DATABASE_URL and
standard AWS credentials. The command never writes credentials to disk.
"""
from __future__ import annotations

import argparse
import gzip
import hashlib
import json
import os
import re
from collections import Counter
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

from argon2 import extract_parameters
from alembic.config import Config
from alembic.script import ScriptDirectory
from bson import json_util
from pymongo import MongoClient
from sqlalchemy import select, text
from sqlalchemy.dialects.postgresql import insert

from .database import AdminUser, Artifact, Circuit, Constructor, DatasetStatus, Driver, Event, LegacyOperationalRecord, Season, Session, SessionRecord, Standing, db_session, engine
from .object_store import ObjectStore
from .postgres_ingestion import parse_time


MAPPED_COLLECTIONS = frozenset({"seasons", "events", "sessions", "drivers", "constructors", "circuits", "standings", "results", "laps", "strategies", "weather_samples", "race_control_messages", "telemetry_laps", "artifacts", "dataset_status"})
UNMAPPED_OPERATIONAL_COLLECTIONS = frozenset({"jobs", "sync_controls", "backfill_failures", "admin_users", "admin_sessions"})


def require_current_schema() -> None:
    """Refuse to invent unversioned tables or migrate into an outdated schema."""
    backend = Path(__file__).resolve().parent.parent
    config = Config(str(backend / "alembic.ini"))
    config.set_main_option("script_location", str(backend / "migrations"))
    expected = ScriptDirectory.from_config(config).get_current_head()
    try:
        with engine().connect() as connection:
            actual = connection.execute(text("SELECT version_num FROM alembic_version")).scalar_one_or_none()
    except Exception as exc:
        raise RuntimeError("PostgreSQL schema is not initialized; run 'python -m alembic upgrade head' first") from exc
    if actual != expected:
        raise RuntimeError("PostgreSQL schema revision is not current; run 'python -m alembic upgrade head' first")


def inventory(source) -> dict:
    """Report source-side counts without reading or displaying credentials."""
    counts = {name: source[name].count_documents({}) for name in sorted(source.list_collection_names()) if not name.startswith("system.")}
    unknown = {name: count for name, count in counts.items() if name not in MAPPED_COLLECTIONS | UNMAPPED_OPERATIONAL_COLLECTIONS and count}
    unmapped = {name: count for name, count in counts.items() if name in UNMAPPED_OPERATIONAL_COLLECTIONS and count}
    # Count unscoped artifacts separately for the S3 archive and identify
    # statuses outside the currently supported subject patterns.
    unmatched_artifacts = source.artifacts.count_documents({"$or": [{"session_id": {"$exists": False}}, {"session_id": None}]})
    session_ids = {str(item["_id"]) for item in source.sessions.find({}, {"_id": 1})}
    subjects = [str(state.get("subject", "")) for state in source.dataset_status.find({}, {"subject": 1})]
    unmatched_statuses = sum(1 for value in subjects if not re.fullmatch(r"(?:all|\d{4}(?:-\d+){0,1}(?:-[A-Za-z0-9]+)?)", value))
    orphan_statuses = sum(1 for value in subjects if re.fullmatch(r"\d{4}-\d+-[A-Za-z0-9]+", value) and value not in session_ids)
    orphaned = {}
    for collection in ("results", "laps", "strategies", "weather_samples", "race_control_messages", "telemetry_laps", "artifacts"):
        invalid = [value for value in source[collection].distinct("session_id") if value is not None and str(value) not in session_ids]
        missing = 0 if collection == "artifacts" else source[collection].count_documents({"$or": [{"session_id": {"$exists": False}}, {"session_id": None}]})
        count = missing + (source[collection].count_documents({"session_id": {"$in": invalid}}) if invalid else 0)
        if count:
            orphaned[collection] = count
    return {"collections": counts, "unmapped_operational": unmapped, "unknown_nonempty": unknown, "artifacts_without_session": unmatched_artifacts, "unrecognized_status_subjects": unmatched_statuses, "orphaned_session_statuses": orphan_statuses, "orphaned_session_documents": orphaned}


def clean(value: Any) -> Any:
    if isinstance(value, datetime):
        return value.astimezone(timezone.utc).isoformat()
    if isinstance(value, dict):
        return {str(k): clean(v) for k, v in value.items() if k != "_id"}
    if isinstance(value, list):
        return [clean(v) for v in value]
    return value


def upsert(db, model, values: dict[str, Any], keys: list[str]) -> None:
    statement = insert(model).values(**values)
    updates = {
        getattr(model, key): statement.excluded[getattr(model, key).property.columns[0].name]
        for key in values if key not in keys and key != "created_at"
    }
    db.execute(statement.on_conflict_do_update(index_elements=keys, set_=updates))


def migrate_status(db, state: dict, *, telemetry_copied: bool = True) -> None:
    subject, dataset = str(state["subject"]), str(state["dataset"])
    timestamp = state.get("last_synced_at")
    if not isinstance(timestamp, datetime):
        raise ValueError(f"Missing source timestamp for {subject}:{dataset}; refusing to invent freshness")
    availability = str(state.get("availability", "unavailable"))
    reason = state.get("unavailable_reason")
    if dataset == "telemetry" and availability == "available" and not telemetry_copied:
        availability = "awaiting_data"
        reason = "Telemetry objects were not copied during this migration."
    upsert(db, DatasetStatus, {"id": f"{subject}:{dataset}", "subject": subject, "dataset": dataset, "availability": availability, "source": str(state.get("source") or "unknown"), "checksum": state.get("checksum"), "unavailable_reason": reason, "last_synced_at": timestamp}, ["id"])


def verify_telemetry_coverage(source, session_id: str) -> None:
    def identity(driver, lap):
        if not driver or lap is None:
            raise ValueError(f"Invalid telemetry lap identity in {session_id}")
        try:
            return str(driver), float(lap)
        except (ValueError, TypeError):
            raise ValueError(f"Invalid telemetry lap identity in {session_id}") from None
    expected = Counter(identity(row.get("Driver"), row.get("LapNumber")) for row in source.laps.find({"session_id": session_id}, {"Driver": 1, "LapNumber": 1}))
    actual = Counter(identity(row.get("driver"), row.get("lap")) for row in source.telemetry_laps.find({"session_id": session_id}, {"driver": 1, "lap": 1}))
    if not actual or any(count != 1 for count in actual.values()) or (expected and expected != actual):
        raise ValueError(f"Telemetry coverage is incomplete for {session_id}; refusing to publish available status")


def migrate_operational(db, source, store: ObjectStore) -> dict[str, int]:
    """Archive source operations privately; only compatible admin users activate.

    Source sessions and jobs are preserved but deliberately not activated on
    the target: an operator must create new sessions and inspect old jobs.
    """
    counts = {}
    for collection in sorted(UNMAPPED_OPERATIONAL_COLLECTIONS):
        count = 0
        for document in source[collection].find({}):
            if collection == "admin_users":
                username, password_hash = document.get("username"), document.get("password_hash")
                if not isinstance(username, str) or not username or not isinstance(password_hash, str) or not password_hash.startswith("$argon2"):
                    raise ValueError("Source contains an incompatible administrator account")
                try:
                    extract_parameters(password_hash)
                except Exception:
                    raise ValueError("Source contains an invalid administrator password hash") from None
                existing = db.scalar(select(AdminUser).where(AdminUser.username == username))
                if existing and (existing.password_hash != password_hash or existing.enabled != bool(document.get("enabled", True))):
                    raise ValueError("An existing administrator conflicts with a source account")
                if not existing:
                    db.add(AdminUser(username=username, password_hash=password_hash, enabled=bool(document.get("enabled", True))))
                    db.flush()
            source_key = hashlib.sha256(json_util.dumps(document["_id"], sort_keys=True).encode()).hexdigest()
            record_id = hashlib.sha256(f"{collection}:{source_key}".encode()).hexdigest()
            raw = gzip.compress(json_util.dumps(document, sort_keys=True, separators=(",", ":")).encode(), mtime=0)
            obj = store.put(db, namespace=f"legacy-operations/{collection}", data=raw, content_type="application/gzip")
            fields = {"jobs": ("kind", "status", "attempts", "priority", "progress"), "sync_controls": ("active", "phase", "start", "end"), "backfill_failures": ("run", "phase", "occurrences"), "admin_users": ("username", "enabled"), "admin_sessions": ()}[collection]
            summary = {field: clean(document[field]) for field in fields if field in document}
            upsert(db, LegacyOperationalRecord, {"id": record_id, "collection": collection, "source_key": source_key, "object_id": obj.id, "summary": summary}, ["id"])
            count += 1
        counts[collection] = count
    return counts


def migrate_unscoped_artifacts(db, source, store: ObjectStore) -> int:
    """Preserve generated artifacts without a session as private S3 objects."""
    count = 0
    for document in source.artifacts.find({"session_id": None}):
        ident = str(document["_id"])
        kind = str(document.get("kind") or "unknown")
        if len(ident) > 256 or len(kind) > 64:
            raise ValueError("Unscoped artifact identifier or kind exceeds the target schema limit")
        existing = db.get(Artifact, ident)
        if existing is not None and (existing.session_id is not None or existing.payload.get("encoding") != "gzip-extended-json"):
            raise ValueError("An existing target artifact conflicts with an unscoped source artifact")
        encoded = gzip.compress(json_util.dumps(document, sort_keys=True, separators=(",", ":")).encode(), mtime=0)
        obj = store.put(db, namespace="generated/unscoped", data=encoded, content_type="application/gzip")
        upsert(db, Artifact, {"id": ident, "session_id": None, "kind": kind, "object_id": obj.id, "payload": {"encoding": "gzip-extended-json", "source_id": ident}}, ["id"])
        count += 1
    return count


def migrate_reference(db, source) -> dict[str, int]:
    counts: dict[str, int] = {}
    for doc in source.seasons.find({}):
        year = int(doc.get("year", doc.get("_id")))
        upsert(db, Season, {"year": year, "payload": clean(doc)}, ["year"]); counts["seasons"] = counts.get("seasons", 0) + 1
    for doc in source.circuits.find({}):
        payload = clean(doc); ident = str(doc.get("slug") or doc.get("_id"))
        upsert(db, Circuit, {"id": ident, "external_id": doc.get("external_id"), "name": str(doc.get("name") or ident), "country": doc.get("country"), "payload": payload}, ["id"]); counts["circuits"] = counts.get("circuits", 0) + 1
    for doc in source.events.find({}):
        payload = clean(doc); ident = str(doc.get("id") or doc.get("_id")); season, round_number = int(doc["season"]), int(doc["round"])
        upsert(db, Event, {"id": ident, "season": season, "round_number": round_number, "circuit_id": doc.get("circuit_slug"), "name": str(doc.get("name") or ident), "starts_at": parse_time(doc.get("event_date")), "payload": payload}, ["id"]); counts["events"] = counts.get("events", 0) + 1
    for collection, model, field in (("drivers", Driver, "driverId"), ("constructors", Constructor, "constructorId")):
        for doc in source[collection].find({}):
            ident = str(doc.get("_id")); values = {"id": ident, "season": int(doc["season"]), field.replace("Id", "_id"): str(doc.get(field) or ident), "payload": clean(doc)}
            upsert(db, model, values, ["id"]); counts[collection] = counts.get(collection, 0) + 1
    for doc in source.standings.find({}):
        upsert(db, Standing, {"id": str(doc["_id"]), "season": int(doc["season"]), "round_number": doc.get("round"), "kind": str(doc["kind"]), "payload": clean(doc)}, ["id"])
        counts["standings"] = counts.get("standings", 0) + 1
    for state in source.dataset_status.find({}):
        if re.fullmatch(r"(?:all|\d{4}(?:-\d+)?)", str(state.get("subject", ""))):
            migrate_status(db, state)
            counts["reference_dataset_status"] = counts.get("reference_dataset_status", 0) + 1
    return counts


def migrate_sessions(db, source, store: ObjectStore | None, pilot_session: str | None, pilot_event: str | None = None) -> dict[str, int]:
    counts: dict[str, int] = {}
    query = {"_id": pilot_session} if pilot_session else {"event_id": pilot_event} if pilot_event else {}
    if (pilot_session or pilot_event) and source.sessions.count_documents(query) == 0:
        raise ValueError("Pilot selection matched no sessions; check the supplied ID")
    for doc in source.sessions.find(query):
        ident = str(doc.get("_id")); payload = clean(doc)
        upsert(db, Session, {"id": ident, "event_id": str(doc["event_id"]), "season": int(doc["season"]), "round_number": int(doc["round"]), "code": str(doc["code"]), "starts_at": doc.get("starts_at"), "payload": payload}, ["id"]); counts["sessions"] = counts.get("sessions", 0) + 1
        for artifact in source.artifacts.find({"session_id": ident}):
            upsert(db, Artifact, {"id": str(artifact["_id"]), "session_id": ident, "kind": str(artifact["kind"]), "payload": clean(artifact)}, ["id"])
            counts["artifacts"] = counts.get("artifacts", 0) + 1
        for state in source.dataset_status.find({"subject": ident}):
            if state.get("dataset") == "telemetry" and state.get("availability") == "available" and store is not None:
                verify_telemetry_coverage(source, ident)
            migrate_status(db, state, telemetry_copied=store is not None)
            counts["dataset_status"] = counts.get("dataset_status", 0) + 1
        for collection, kind, identity in (("results", "result", lambda d: str(d.get("DriverNumber") or d.get("Driver") or d.get("Position"))), ("laps", "lap", lambda d: f"{d.get('Driver')}:{d.get('LapNumber')}"), ("strategies", "strategy", lambda d: f"{d.get('Driver')}:{d.get('Stint')}"), ("weather_samples", "weather", lambda d: str(d.get("Time"))), ("race_control_messages", "race-control", lambda d: str(d.get("Time")))):
            for row in source[collection].find({"session_id": ident}):
                data = clean(row); key = str(row.get("_id") or identity(row))
                position = row.get("Position")
                try:
                    position = int(position) if position is not None else None
                except (TypeError, ValueError, OverflowError):
                    position = None
                upsert(db, SessionRecord, {"id": f"{ident}:{kind}:{key}", "session_id": ident, "kind": kind, "identity": key, "position": position, "driver_code": row.get("Driver"), "occurred_at": row.get("Time") if isinstance(row.get("Time"), datetime) else None, "payload": data}, ["id"]); counts[collection] = counts.get(collection, 0) + 1
        if store:
            for telemetry in source.telemetry_laps.find({"session_id": ident}):
                # Extended JSON preserves BSON binary telemetry streams; fixed
                # gzip metadata ensures a retry produces the same object key.
                data = gzip.compress(json_util.dumps(telemetry, sort_keys=True, separators=(",", ":")).encode(), mtime=0)
                obj = store.put(db, namespace=f"telemetry/{ident}", data=data, content_type="application/gzip")
                upsert(db, Artifact, {"id": f"telemetry:{telemetry.get('_id')}", "session_id": ident, "kind": "telemetry-lap", "object_id": obj.id, "payload": {"driver": telemetry.get("driver"), "lap": telemetry.get("lap"), "lap_time": telemetry.get("lap_time")}}, ["id"]); counts["telemetry_laps"] = counts.get("telemetry_laps", 0) + 1
    return counts


def main() -> None:
    parser = argparse.ArgumentParser(description="Migrate MongoDB race data to PostgreSQL and private S3")
    parser.add_argument("--source-db", default=os.getenv("MONGO_SOURCE_DATABASE", "race_data"))
    pilot = parser.add_mutually_exclusive_group()
    pilot.add_argument("--pilot-session", help="Migrate one session")
    pilot.add_argument("--pilot-event", help="Migrate all sessions belonging to one race weekend")
    parser.add_argument("--dry-run", action="store_true")
    parser.add_argument("--skip-s3", action="store_true")
    parser.add_argument("--include-operational", action="store_true", help="Archive legacy operational data and copy compatible administrator accounts")
    parser.add_argument("--verified-event", help="Previously migrated complete weekend to re-verify before a full migration")
    args = parser.parse_args()
    uri = os.getenv("MONGO_SOURCE_URL")
    if not uri:
        raise SystemExit("MONGO_SOURCE_URL must be supplied outside the repository")
    source = MongoClient(uri, tz_aware=True)[args.source_db]
    report = inventory(source)
    if args.dry_run:
        print(json.dumps(report, indent=2)); return
    if args.skip_s3 and not (args.pilot_session or args.pilot_event):
        raise SystemExit("--skip-s3 is limited to pilot diagnostics; a full migration must copy objects.")
    if args.include_operational and (args.pilot_session or args.pilot_event or args.skip_s3):
        raise SystemExit("--include-operational is only supported during a full migration with object storage.")
    if not (args.pilot_session or args.pilot_event) and ((report["unmapped_operational"] and not args.include_operational) or report["unknown_nonempty"] or report["unrecognized_status_subjects"] or report["orphaned_session_statuses"] or report["orphaned_session_documents"]):
        raise SystemExit("Full migration is blocked: source has unmapped data. Run --dry-run and resolve every reported collection before continuing.")
    if not (args.pilot_session or args.pilot_event) and not args.verified_event:
        raise SystemExit("Full migration requires --verified-event identifying a previously migrated complete weekend.")
    require_current_schema(); store = None if args.skip_s3 else ObjectStore()
    if not (args.pilot_session or args.pilot_event):
        from .verify_migration import verify_weekend
        with db_session() as db:
            try:
                pilot_report = verify_weekend(db, source, store, args.verified_event)
            except ValueError as exc:
                raise SystemExit(f"Pilot verification failed: {exc}") from exc
        if not pilot_report["matched"] or not pilot_report["complete_weekend"]:
            print(json.dumps(pilot_report, default=str, indent=2))
            raise SystemExit("Full migration blocked: the pilot weekend did not pass verification.")
    with db_session() as db:
        result = migrate_reference(db, source)
        result.update(migrate_sessions(db, source, store, args.pilot_session, args.pilot_event))
        if not (args.pilot_session or args.pilot_event):
            result["unscoped_artifacts"] = migrate_unscoped_artifacts(db, source, store)
        if args.include_operational:
            result["operational_archived"] = migrate_operational(db, source, store)
    print(json.dumps({"migrated": result, "pilot_session": args.pilot_session, "pilot_event": args.pilot_event}, indent=2, default=str))


if __name__ == "__main__":
    main()
