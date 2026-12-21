"""Transactional PostgreSQL ingestion; never called from a page request."""
import hashlib
import json
from datetime import datetime, timezone

from sqlalchemy import delete, select
from sqlalchemy.dialects.postgresql import insert

from .contracts import artifact_key, driver_role, is_reserve_driver
from .database import Artifact, Constructor, DatasetStatus, Driver, Event, Season, Session, SessionRecord, Standing, utcnow
from .serialization import clean


def upsert(db, model, values, key="id"):
    statement = insert(model).values(**values)
    changes = {getattr(model, name): statement.excluded[getattr(model, name).property.columns[0].name] for name in values if name != key}
    db.execute(statement.on_conflict_do_update(index_elements=[getattr(model, key)], set_=changes))


def parse_time(value):
    if not value:
        return None
    result = value if isinstance(value, datetime) else datetime.fromisoformat(str(value).replace("Z", "+00:00"))
    return result.replace(tzinfo=timezone.utc) if result.tzinfo is None else result.astimezone(timezone.utc)


def fetch_season(adapter, year):
    """Fetch upstream data outside the database transaction."""
    return {"events": adapter.schedule(year), "drivers": adapter.drivers(year), "constructors": adapter.constructors(year), "drivers_standings": adapter.standings(year, "drivers"), "constructors_standings": adapter.standings(year, "constructors")}


def persist_season(db, year, bundle):
    """Publish the entire fetched season and its status atomically."""
    now = utcnow()
    events = bundle["events"]
    upsert(db, Season, {"year": year, "payload": {"year": year, "event_count": len(events), "source": "FastF1", "last_synced_at": now.isoformat()}}, key="year")
    for event in events:
        event_id = str(event["id"])
        upsert(db, Event, {"id": event_id, "season": year, "round_number": int(event["round"]), "name": str(event["name"]), "starts_at": parse_time(event.get("event_date")), "payload": clean(event)})
        for item in event.get("sessions", []):
            session_payload = {**item, "event_id": event_id, "season": year, "round": int(event["round"]), "event_name": event["name"], "country": event.get("country"), "location": event.get("location")}
            upsert(db, Session, {"id": str(item["id"]), "event_id": event_id, "season": year, "round_number": int(event["round"]), "code": str(item["code"]), "starts_at": parse_time(item.get("starts_at")), "payload": clean(session_payload)})
    for source, model, field, column in (("drivers", Driver, "driverId", "driver_id"), ("constructors", Constructor, "constructorId", "constructor_id")):
        for raw in bundle[source]:
            row = dict(raw)
            if source == "drivers":
                row.update(driverRole=driver_role(row), isReserve=is_reserve_driver(row))
            ident = str(row[field])
            upsert(db, model, {"id": f"{year}:{ident}", "season": year, column: ident, "payload": clean({"season": year, **row})})
    for kind in ("drivers", "constructors"):
        data = clean(bundle[f"{kind}_standings"])
        upsert(db, Standing, {"id": f"{year}:latest:{kind}", "season": year, "round_number": None, "kind": kind, "payload": {"season": year, "round": None, "kind": kind, "data": data, "synced_at": now.isoformat()}})
    for dataset in ("calendar", "drivers", "constructors", "drivers_standings", "constructors_standings"):
        upsert(db, DatasetStatus, {"id": f"{year}:{dataset}", "subject": str(year), "dataset": dataset, "availability": "available", "source": "FastF1 Jolpica", "last_synced_at": now})
    return {"events": len(events), "drivers": len(bundle["drivers"]), "constructors": len(bundle["constructors"])}


def persist_session(db, session_id, bundle):
    """Publish a complete session bundle atomically or leave its old data intact."""
    session = db.get(Session, session_id)
    if session is None:
        raise ValueError(f"Unknown session: {session_id}")
    expected = {"summary", "results", "laps", "strategy", "weather", "race-control"}
    if not expected.issubset(bundle):
        raise ValueError("Session bundle is incomplete")
    now = utcnow()
    driver_codes = {row.driver_id: row.payload.get("driverCode") or row.driver_id for row in db.scalars(select(Driver).where(Driver.season == session.season))}
    kinds = {"results": "result", "laps": "lap", "strategy": "strategy", "weather": "weather", "race-control": "race-control"}
    counts = {}
    for kind in sorted(expected):
        envelope = clean(bundle[kind])
        if not isinstance(envelope, dict) or envelope.get("availability") not in {"available", "unavailable"}:
            raise ValueError(f"Invalid session dataset: {kind}")
        previous = db.scalar(select(DatasetStatus).where(DatasetStatus.subject == session_id, DatasetStatus.dataset == kind))
        if previous and previous.availability == "available" and envelope["availability"] != "available":
            raise RuntimeError(f"Refusing to replace available {kind} with unavailable data")
        data = envelope.get("data")
        if kind in kinds and envelope["availability"] == "available" and not isinstance(data, list):
            raise ValueError(f"Expected list for {kind}")
        if isinstance(data, list):
            for row in data:
                driver_id = row.get("DriverId") or row.get("driverId")
                if driver_id and (not row.get("Driver") or row.get("Driver") == driver_id):
                    row["Driver"] = driver_codes.get(str(driver_id), str(driver_id))
        if kind == "summary" and isinstance(data, dict):
            for target, source in (("name", "name"), ("date", "starts_at"), ("event", "event_name"), ("country", "country"), ("location", "location")):
                data[target] = data.get(target) or session.payload.get(source)
        if kind in kinds:
            record_kind = kinds[kind]
            db.execute(delete(SessionRecord).where(SessionRecord.session_id == session_id, SessionRecord.kind == record_kind))
            for index, row in enumerate(data if isinstance(data, list) else []):
                row = dict(row)
                row["session_id"] = session_id
                identity = str(index)
                position = row.get("Position")
                try:
                    position = int(position) if position is not None else None
                except (ValueError, TypeError, OverflowError):
                    position = None
                db.add(SessionRecord(id=f"{session_id}:{record_kind}:{identity}", session_id=session_id, kind=record_kind, identity=identity, position=position, driver_code=row.get("Driver"), payload=row))
            counts[kind] = len(data) if isinstance(data, list) else 0
        artifact_id = artifact_key(session_id, kind, {})
        upsert(db, Artifact, {"id": artifact_id, "session_id": session_id, "kind": kind, "payload": {"session_id": session_id, "kind": kind, "options": {}, "payload": envelope}})
        checksum = hashlib.sha256(json.dumps(data, sort_keys=True, separators=(",", ":"), default=str).encode()).hexdigest()
        upsert(db, DatasetStatus, {"id": f"{session_id}:{kind}", "subject": session_id, "dataset": kind, "availability": envelope["availability"], "source": envelope.get("source") or "FastF1", "unavailable_reason": envelope.get("unavailable_reason"), "checksum": checksum, "last_synced_at": now})
    return counts
