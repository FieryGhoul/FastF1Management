"""Transactional PostgreSQL ingestion; never called from a page request."""
from datetime import datetime, timezone

from sqlalchemy.dialects.postgresql import insert

from .contracts import driver_role, is_reserve_driver
from .database import Constructor, DatasetStatus, Driver, Event, Season, Session, Standing, utcnow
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
