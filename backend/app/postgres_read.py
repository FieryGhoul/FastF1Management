"""PostgreSQL read endpoints used during the staged API cutover.

These endpoints never contact FastF1. The router is independently testable;
the legacy API remains the default until all routes and workers are migrated.
"""
from datetime import datetime, timedelta, timezone
from typing import Literal

from fastapi import APIRouter, Depends, HTTPException, Query
from sqlalchemy import select
from sqlalchemy.orm import Session as DBSession

from .contracts import driver_role, is_reserve_driver
from .contracts import artifact_key
from .database import Artifact, Circuit, Constructor, DatasetStatus, Driver, Event, Season, Session, SessionRecord, Standing, db_session

router = APIRouter(prefix="/api/v1")


def get_postgres():
    with db_session() as db:
        yield db


def valid_season(year: int) -> None:
    if not 1950 <= year <= datetime.now(timezone.utc).year + 1:
        raise HTTPException(422, "Season is outside the supported range")


@router.get("/seasons")
def seasons(db: DBSession = Depends(get_postgres)):
    current = datetime.now(timezone.utc).year
    synced = list(db.scalars(select(Season.year).order_by(Season.year.desc())))
    return {"data": list(range(current, 1949, -1)), "synced": synced, "default": current, "telemetry_from": 2018}


@router.get("/calendar/{season}")
def calendar(season: int, db: DBSession = Depends(get_postgres)):
    valid_season(season)
    rows = list(db.scalars(select(Event).where(Event.season == season).order_by(Event.round_number)))
    state = db.scalar(select(DatasetStatus).where(DatasetStatus.subject == str(season), DatasetStatus.dataset == "calendar"))
    return {"data": [row.payload for row in rows], "season": season,
            "availability": "available" if rows else "awaiting_data",
            "unavailable_reason": None if rows else "This season has not been imported yet.",
            "source": "PostgreSQL", "updated_at": state.last_synced_at if state else None,
            "job_id": None, "status": None}


@router.get("/events/{season}/{round_number}")
def event(season: int, round_number: int, db: DBSession = Depends(get_postgres)):
    row = db.scalar(select(Event).where(Event.season == season, Event.round_number == round_number))
    if row is None:
        raise HTTPException(404, "Event not found")
    return {"data": row.payload, "availability": "available", "source": "PostgreSQL"}


@router.get("/standings/{season}/{kind}")
def standings(season: int, kind: Literal["drivers", "constructors"], round_number: int | None = Query(None, alias="round"), db: DBSession = Depends(get_postgres)):
    valid_season(season)
    statement = select(Standing).where(Standing.season == season, Standing.kind == kind)
    if round_number is not None:
        statement = statement.where(Standing.round_number == round_number)
    else:
        statement = statement.where(Standing.round_number.is_(None))
    row = db.scalar(statement.order_by(Standing.updated_at.desc()).limit(1))
    return {"data": row.payload.get("data", []) if row else [], "source": "PostgreSQL", "season": season,
            "round": round_number, "availability": "available" if row else "awaiting_data",
            "unavailable_reason": None if row else "Standings have not been imported yet.",
            "updated_at": row.payload.get("synced_at") if row else None, "job_id": None, "status": None}


def driver_document(row: Driver) -> dict:
    document = dict(row.payload)
    document["driverRole"] = driver_role(document)
    document["isReserve"] = is_reserve_driver(document)
    return document


@router.get("/drivers")
def drivers(season: int = Query(default_factory=lambda: datetime.now(timezone.utc).year), db: DBSession = Depends(get_postgres)):
    valid_season(season)
    rows = [driver_document(row) for row in db.scalars(select(Driver).where(Driver.season == season))]
    rows.sort(key=lambda row: (row["isReserve"], str(row.get("driverCode") or row.get("familyName") or "").casefold(), str(row.get("givenName") or "").casefold()))
    return {"data": rows, "season": season, "source": "PostgreSQL", "availability": "available" if rows else "awaiting_data", "unavailable_reason": None if rows else "Drivers have not been imported yet.", "job_id": None, "status": None}


@router.get("/drivers/{driver_id}")
def driver(driver_id: str, season: int = Query(default_factory=lambda: datetime.now(timezone.utc).year), db: DBSession = Depends(get_postgres)):
    row = db.scalar(select(Driver).where(Driver.season == season, Driver.driver_id == driver_id))
    if row is None:
        raise HTTPException(404, "Driver not found")
    return {"data": driver_document(row), "season": season, "source": "PostgreSQL"}


@router.get("/constructors")
def constructors(season: int = Query(default_factory=lambda: datetime.now(timezone.utc).year), db: DBSession = Depends(get_postgres)):
    valid_season(season)
    rows = [row.payload for row in db.scalars(select(Constructor).where(Constructor.season == season))]
    rows.sort(key=lambda row: str(row.get("constructorName") or "").casefold())
    return {"data": rows, "season": season, "source": "PostgreSQL", "availability": "available" if rows else "awaiting_data", "unavailable_reason": None if rows else "Teams have not been imported yet.", "job_id": None, "status": None}


@router.get("/constructors/{constructor_id}")
def constructor(constructor_id: str, season: int = Query(default_factory=lambda: datetime.now(timezone.utc).year), db: DBSession = Depends(get_postgres)):
    row = db.scalar(select(Constructor).where(Constructor.season == season, Constructor.constructor_id == constructor_id))
    if row is None:
        raise HTTPException(404, "Constructor not found")
    return {"data": row.payload, "season": season, "source": "PostgreSQL"}


@router.get("/circuits")
def circuits(season: int | None = None, include_maps: bool = False, db: DBSession = Depends(get_postgres)):
    projection = Circuit.payload if include_maps else Circuit.payload.op("-")("map_data")
    rows = list(db.scalars(select(projection).order_by(Circuit.name)))
    return {"data": rows, "source": "PostgreSQL", "availability": "available" if rows else "awaiting_data"}


@router.get("/circuits/{slug}")
def circuit(slug: str, db: DBSession = Depends(get_postgres)):
    row = db.get(Circuit, slug)
    if row is None:
        raise HTTPException(404, "Circuit not found")
    data = dict(row.payload)
    data.pop("map_data", None)
    events = [event.payload for event in db.scalars(select(Event).where(Event.circuit_id == slug).order_by(Event.season.desc(), Event.round_number.desc()))]
    data.update(events=events, event_count=len(events), session_count=sum(len(event.get("sessions", [])) for event in events))
    return {"data": data, "availability": "available", "source": "PostgreSQL"}


@router.get("/circuits/{slug}/map")
def circuit_map(slug: str, db: DBSession = Depends(get_postgres)):
    row = db.get(Circuit, slug)
    if row is None:
        raise HTTPException(404, "Circuit not found")
    payload = row.payload
    if not payload.get("map_data"):
        return {"availability": "unavailable", "unavailable_reason": "No circuit outline has been imported.", "data": None, "source": "PostgreSQL"}
    return {"availability": "available", "data": payload["map_data"], "source": payload.get("map_source_attribution") or "FastF1 position data", "source_url": payload.get("map_source_url"), "reference_session": payload.get("map_reference_session")}


@router.get("/sessions/{session_id}/{kind}")
def session_artifact(session_id: str, kind: Literal["summary", "results", "laps", "strategy", "weather", "race-control", "track"], db: DBSession = Depends(get_postgres)):
    session = db.get(Session, session_id)
    if session is None:
        raise HTTPException(404, "Session not found")
    now = datetime.now(timezone.utc)
    starts = session.starts_at
    if starts:
        end = starts + timedelta(hours=4 if session.code == "R" else 2)
        state = "scheduled" if now < starts else "in_progress" if now < end else "awaiting_data" if now < end + timedelta(minutes=90) else None
        if state:
            return {"availability": state, "unavailable_reason": "Detailed timing is available after the session.", "data": {"name": session.payload.get("name"), "date": starts.isoformat(), "event": session.payload.get("event_name"), "country": session.payload.get("country"), "location": session.payload.get("location"), "total_laps": None, "drivers": []}, "source": "PostgreSQL / FastF1 schedule", "updated_at": session.payload.get("synced_at")}
    status = db.scalar(select(DatasetStatus).where(DatasetStatus.subject == session_id, DatasetStatus.dataset == kind))
    if status and status.availability != "available":
        return {"availability": status.availability, "unavailable_reason": status.unavailable_reason, "data": [], "source": status.source, "updated_at": status.last_synced_at}
    artifact = db.get(Artifact, artifact_key(session_id, kind, {}))
    if artifact and isinstance(artifact.payload.get("payload"), dict):
        return artifact.payload["payload"]
    record_kind = {"results": "result", "laps": "lap", "strategy": "strategy", "weather": "weather", "race-control": "race-control"}.get(kind)
    if record_kind:
        records = list(db.scalars(select(SessionRecord).where(SessionRecord.session_id == session_id, SessionRecord.kind == record_kind).order_by(SessionRecord.position.asc().nullslast(), SessionRecord.identity)))
        if records:
            return {"availability": "available", "unavailable_reason": None, "data": [record.payload for record in records], "source": "PostgreSQL", "updated_at": status.last_synced_at if status else None}
    if kind == "summary":
        return {"availability": "available", "unavailable_reason": None, "data": {"name": session.payload.get("name"), "date": session.payload.get("starts_at"), "event": session.payload.get("event_name"), "country": session.payload.get("country"), "location": session.payload.get("location"), "total_laps": None, "drivers": []}, "source": "PostgreSQL calendar", "updated_at": session.payload.get("synced_at")}
    if kind == "track":
        event = db.get(Event, session.event_id)
        circuit = db.get(Circuit, event.circuit_id) if event and event.circuit_id else None
        if circuit and circuit.payload.get("map_data"):
            return {"availability": "available", "unavailable_reason": None, "data": circuit.payload["map_data"], "source": "PostgreSQL circuit map"}
    return {"availability": "awaiting_data", "unavailable_reason": "This dataset has not been imported yet.", "data": [], "source": "PostgreSQL"}
