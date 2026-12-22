"""Transactional PostgreSQL ingestion; never called from a page request."""
import hashlib
import gzip
import json
from collections import Counter
from datetime import datetime, timezone

from sqlalchemy import delete, select
from sqlalchemy.dialects.postgresql import insert

from .circuit_matching import circuit_match_score, country_variants
from .contracts import artifact_key, driver_role, is_reserve_driver
from .database import Artifact, Circuit, Constructor, DatasetStatus, Driver, Event, Season, Session, SessionRecord, Standing, db_session, utcnow
from .fastf1_adapter import slugify
from .object_store import ObjectStore
from .serialization import TELEMETRY_POINTS_ENCODING, TELEMETRY_SCHEMA_VERSION, clean, compact_car_points, compact_distance_points, compress_telemetry_points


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
    return {"events": adapter.schedule(year), "drivers": adapter.drivers(year), "constructors": adapter.constructors(year), "circuits": adapter.circuits(year), "drivers_standings": adapter.standings(year, "drivers"), "constructors_standings": adapter.standings(year, "constructors")}


def persist_season(db, year, bundle):
    """Publish the entire fetched season and its status atomically."""
    now = utcnow()
    events = bundle["events"]
    if not events:
        raise ValueError("Refusing to publish an empty season schedule")
    for name, model in (("drivers", Driver), ("constructors", Constructor)):
        if not bundle[name] and db.scalar(select(model.id).where(model.season == year).limit(1)):
            raise ValueError(f"Refusing to mark an empty {name} roster as refreshed")
    for kind in ("drivers", "constructors"):
        previous = db.get(Standing, f"{year}:latest:{kind}")
        if previous and previous.payload.get("data") and not bundle[f"{kind}_standings"]:
            raise ValueError(f"Refusing to replace existing {kind} standings with empty data")
    upsert(db, Season, {"year": year, "payload": {"year": year, "event_count": len(events), "source": "FastF1", "last_synced_at": now.isoformat()}}, key="year")
    for raw in bundle["circuits"]:
        external_id = str(raw.get("circuitId") or slugify(raw.get("circuitName", "circuit")))
        circuit_id = slugify(external_id)
        existing = db.get(Circuit, circuit_id)
        payload = dict(existing.payload) if existing else {}
        payload.update({"slug": circuit_id, "external_id": external_id, "name": raw.get("circuitName") or external_id, "country": raw.get("country") or "Unknown", "locality": raw.get("locality"), "latitude": raw.get("lat"), "longitude": raw.get("long"), "source_url": raw.get("circuitUrl") or payload.get("source_url")})
        upsert(db, Circuit, {"id": circuit_id, "external_id": external_id, "name": payload["name"], "country": payload["country"], "payload": clean(payload)})
    circuits = list(db.scalars(select(Circuit)))
    for event in events:
        event_id = str(event["id"])
        candidates = [c for c in circuits if c.country in country_variants(event.get("country"))]
        target = f"{event.get('location', '')} {event.get('name', '')}"
        ranked = sorted(((circuit_match_score(c.payload, target), c) for c in candidates), key=lambda pair: pair[0], reverse=True)
        existing_event = db.get(Event, event_id)
        circuit_id = ranked[0][1].id if ranked and ranked[0][0] >= 55 else existing_event.circuit_id if existing_event else None
        event_payload = {**event, "circuit_slug": circuit_id}
        upsert(db, Event, {"id": event_id, "season": year, "round_number": int(event["round"]), "circuit_id": circuit_id, "name": str(event["name"]), "starts_at": parse_time(event.get("event_date")), "payload": clean(event_payload)})
        for item in event.get("sessions", []):
            session_payload = {**item, "event_id": event_id, "season": year, "round": int(event["round"]), "event_name": event["name"], "country": event.get("country"), "location": event.get("location"), "circuit_slug": circuit_id}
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
    for dataset in ("calendar", "drivers", "constructors", "circuits", "drivers_standings", "constructors_standings"):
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
        if kind in kinds and envelope["availability"] == "available" and not data:
            existing = db.scalar(select(SessionRecord.id).where(SessionRecord.session_id == session_id, SessionRecord.kind == kinds[kind]).limit(1))
            if existing:
                raise ValueError(f"Refusing to replace existing {kind} with empty data")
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


def persist_track(db, session_id, envelope):
    session = db.get(Session, session_id)
    event = db.get(Event, session.event_id) if session else None
    circuit = db.get(Circuit, event.circuit_id, with_for_update=True) if event and event.circuit_id else None
    if not circuit:
        raise ValueError(f"No linked circuit for session {session_id}")
    envelope = clean(envelope)
    if envelope.get("availability") != "available" or not envelope.get("data"):
        raise ValueError("No track outline returned by the source")
    circuit.payload = {**circuit.payload, "map_data": envelope["data"], "map_reference_session": session_id, "map_source_attribution": envelope.get("source") or "FastF1"}
    circuit.updated_at = utcnow()
    ident = artifact_key(session_id, "track", {})
    upsert(db, Artifact, {"id": ident, "session_id": session_id, "kind": "track", "payload": {"session_id": session_id, "kind": "track", "options": {}, "payload": envelope}})
    upsert(db, DatasetStatus, {"id": f"{session_id}:track", "subject": session_id, "dataset": "track", "availability": "available", "source": envelope.get("source") or "FastF1", "last_synced_at": utcnow()})
    return {"circuit": circuit.id}


def stage_telemetry(adapter, session_id):
    """Upload immutable lap objects without holding a long DB transaction."""
    with db_session() as db:
        session = db.get(Session, session_id)
        if session is None or session.season < 2018:
            raise ValueError("Telemetry requires a known session from 2018 onward")
    store = ObjectStore()
    staged, seen = [], set()
    # Formula 1's protected timing stream can be unavailable to FastF1 while
    # OpenF1 remains able to provide its independently archived car samples.
    # Choose before staging objects so a failed primary source never leaves a
    # mixed telemetry import.
    year = int(session_id.split("-", 1)[0])
    # Prefer the independently archived OpenF1 stream where it is available.
    # A FastF1 session can expose lap timing even when its car/position feeds
    # have failed, which otherwise leads to a very slow empty extraction.
    source_laps = (
        adapter.iter_openf1_telemetry_laps(session_id)
        if year >= 2023 else adapter.iter_session_telemetry_laps(session_id)
    )
    for source in source_laps:
        item = dict(source)
        driver, lap = str(item.get("driver") or ""), item.get("lap")
        if not driver or lap is None or (driver, lap) in seen:
            raise ValueError("Telemetry contains a missing or duplicate driver/lap identity")
        seen.add((driver, lap))
        merged = item.pop("points", [])
        car = compact_car_points(item.pop("car_points", []) or merged)
        position = compact_distance_points(item.pop("position_points", [])) or compact_distance_points(merged)
        for stream, points in (("car", car), ("position", position)):
            item[f"{stream}_points_compressed"] = compress_telemetry_points(points)
            item[f"{stream}_points_encoding"] = TELEMETRY_POINTS_ENCODING
            item[f"{stream}_point_count"] = len(points)
        item.update(_id=f"{session_id}:{driver}:{lap}", session_id=session_id, schema_version=TELEMETRY_SCHEMA_VERSION, distance_normalized=True)
        data = gzip.compress(json.dumps(clean(item), sort_keys=True, separators=(",", ":")).encode(), mtime=0)
        with db_session() as db:
            obj = store.put(db, namespace=f"telemetry/{session_id}", data=data, content_type="application/gzip", schema_version=TELEMETRY_SCHEMA_VERSION)
            staged.append({"id": f"telemetry:{item['_id']}", "object_id": obj.id, "driver": driver, "lap": lap, "lap_time": clean(item.get("lap_time")), "source": item.get("source") or "FastF1"})
    return staged


def publish_telemetry(db, session_id, staged):
    """Publish all staged lap references together, after matching timing laps."""
    if db.get(Session, session_id) is None:
        raise ValueError(f"Unknown session: {session_id}")
    expected = Counter((str(row.payload.get("Driver")), float(row.payload.get("LapNumber"))) for row in db.scalars(select(SessionRecord).where(SessionRecord.session_id == session_id, SessionRecord.kind == "lap")))
    actual = Counter((str(row["driver"]), float(row["lap"])) for row in staged)
    if expected and actual != expected:
        raise ValueError("Telemetry driver/lap identities do not match stored timing laps")
    previous = db.scalar(select(DatasetStatus).where(DatasetStatus.subject == session_id, DatasetStatus.dataset == "telemetry"))
    if not staged and previous and previous.availability == "available":
        raise ValueError("Refusing to replace available telemetry with an empty import")
    db.execute(delete(Artifact).where(Artifact.session_id == session_id, Artifact.kind == "telemetry-lap"))
    for item in staged:
        upsert(db, Artifact, {"id": item["id"], "session_id": session_id, "kind": "telemetry-lap", "object_id": item["object_id"], "payload": {"driver": item["driver"], "lap": item["lap"], "lap_time": item["lap_time"]}})
    sources = sorted({str(item.get("source") or "FastF1") for item in staged})
    upsert(db, DatasetStatus, {"id": f"{session_id}:telemetry", "subject": session_id, "dataset": "telemetry", "availability": "available" if staged else "unavailable", "source": " / ".join(sources) if sources else "FastF1", "unavailable_reason": None if staged else "No telemetry laps were published for this session.", "last_synced_at": utcnow()})
    return {"telemetry_laps": len(staged)}
