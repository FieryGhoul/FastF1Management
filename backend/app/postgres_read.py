"""PostgreSQL read endpoints used during the staged API cutover.

These endpoints never contact FastF1. The router is independently testable;
the legacy API remains the default until all routes and workers are migrated.
"""
import gzip
import json
import math
from datetime import datetime, timedelta, timezone
from typing import Literal

import numpy as np
from fastapi import APIRouter, Depends, HTTPException, Query
from sqlalchemy import Numeric, case, cast, func, select
from sqlalchemy.orm import Session as DBSession

from .contracts import driver_role, is_reserve_driver
from .contracts import artifact_key
from .database import Artifact, Circuit, Constructor, DatasetStatus, Driver, Event, IngestionJob, S3Object, Season, Session, SessionRecord, Standing, db_session, queue_job
from .object_store import ObjectStore
from .serialization import merged_telemetry_points, telemetry_points

router = APIRouter(prefix="/api/v1")


def get_postgres():
    with db_session() as db:
        yield db


def valid_season(year: int) -> None:
    if not 1950 <= year <= datetime.now(timezone.utc).year + 1:
        raise HTTPException(422, "Season is outside the supported range")


def queue_on_demand(db, kind, key, payload, *, priority):
    """Keep exhausted jobs visible instead of recreating them on every GET."""
    latest = db.scalar(select(IngestionJob).where(IngestionJob.key == key).order_by(IngestionJob.created_at.desc(), IngestionJob.id.desc()).limit(1))
    if latest and latest.status == "failed":
        return latest
    return queue_job(db, kind, key, payload, priority=priority)


def missing_season_job(db, season: int, missing: bool):
    if missing and season <= datetime.now(timezone.utc).year:
        return queue_on_demand(db, "season", f"season:{season}", {"season": season}, priority=100)
    return None


@router.get("/jobs/{job_id}")
def job_status(job_id: str, db: DBSession = Depends(get_postgres)):
    job = db.get(IngestionJob, job_id)
    if job is None:
        raise HTTPException(404, "Job not found")
    return {"id": job.id, "kind": job.kind, "status": job.status, "progress": job.progress, "error": job.error, "updated_at": job.updated_at}


@router.get("/seasons")
def seasons(db: DBSession = Depends(get_postgres)):
    current = datetime.now(timezone.utc).year
    synced = list(db.scalars(select(Season.year).order_by(Season.year.desc())))
    return {"data": list(range(current, 1949, -1)), "synced": synced, "default": current, "telemetry_from": 2018}


@router.get("/calendar/{season}")
def calendar(season: int, db: DBSession = Depends(get_postgres)):
    valid_season(season)
    rows = list(db.scalars(select(Event).where(Event.season == season).order_by(Event.round_number)))
    job = missing_season_job(db, season, not rows)
    state = db.scalar(select(DatasetStatus).where(DatasetStatus.subject == str(season), DatasetStatus.dataset == "calendar"))
    return {"data": [row.payload for row in rows], "season": season,
            "availability": "available" if rows else "awaiting_data",
            "unavailable_reason": None if rows else "This season has not been imported yet.",
            "source": "PostgreSQL", "updated_at": state.last_synced_at if state else None,
            "job_id": job.id if job else None, "status": job.status if job else None}


@router.get("/live")
def live(db: DBSession = Depends(get_postgres)):
    now = datetime.now(timezone.utc)
    events = list(db.scalars(select(Event).where(Event.season == now.year).order_by(Event.round_number)))
    schedule = []
    for event in events:
        for session in event.payload.get("sessions", []):
            value = session.get("starts_at")
            if not value:
                continue
            try:
                starts = datetime.fromisoformat(str(value).replace("Z", "+00:00"))
                starts = starts.replace(tzinfo=timezone.utc) if starts.tzinfo is None else starts.astimezone(timezone.utc)
            except (ValueError, TypeError):
                continue
            schedule.append((event, session, starts))
    schedule.sort(key=lambda item: item[2])
    upcoming = next((item for item in schedule if item[2] >= now), None)
    recent = next((item for item in reversed(schedule) if item[2] < now), None)
    active = next((item for item in schedule if item[2] <= now <= item[2] + timedelta(hours=3)), None)
    chosen = active or upcoming
    return {"state": "in_progress" if active else "scheduled" if upcoming else "off_season", "honest_live": True, "message": "FastF1 publishes detailed timing after sessions; this view never fabricates live timing.", "event": chosen[0].payload if chosen else None, "session": chosen[1] if chosen else None, "recent_session": recent[1] if recent else None, "checked_at": now.isoformat(), "source": "PostgreSQL"}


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
    job = missing_season_job(db, season, row is None and round_number is None)
    return {"data": row.payload.get("data", []) if row else [], "source": "PostgreSQL", "season": season,
            "round": round_number, "availability": "available" if row else "awaiting_data",
            "unavailable_reason": None if row else "Standings have not been imported yet.",
            "updated_at": row.payload.get("synced_at") if row else None, "job_id": job.id if job else None, "status": job.status if job else None}


def driver_document(row: Driver) -> dict:
    document = dict(row.payload)
    document["driverRole"] = driver_role(document)
    document["isReserve"] = is_reserve_driver(document)
    return document


@router.get("/drivers")
def drivers(season: int = Query(default_factory=lambda: datetime.now(timezone.utc).year), db: DBSession = Depends(get_postgres)):
    valid_season(season)
    rows = [driver_document(row) for row in db.scalars(select(Driver).where(Driver.season == season))]
    job = missing_season_job(db, season, not rows)
    rows.sort(key=lambda row: (row["isReserve"], str(row.get("driverCode") or row.get("familyName") or "").casefold(), str(row.get("givenName") or "").casefold()))
    return {"data": rows, "season": season, "source": "PostgreSQL", "availability": "available" if rows else "awaiting_data", "unavailable_reason": None if rows else "Drivers have not been imported yet.", "job_id": job.id if job else None, "status": job.status if job else None}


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
    job = missing_season_job(db, season, not rows)
    rows.sort(key=lambda row: str(row.get("constructorName") or "").casefold())
    return {"data": rows, "season": season, "source": "PostgreSQL", "availability": "available" if rows else "awaiting_data", "unavailable_reason": None if rows else "Teams have not been imported yet.", "job_id": job.id if job else None, "status": job.status if job else None}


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


@router.get("/sessions/{session_id}/availability")
def session_availability(session_id: str, db: DBSession = Depends(get_postgres)):
    session = db.get(Session, session_id)
    if session is None:
        raise HTTPException(404, "Session not found")
    states = {row.dataset: row.availability for row in db.scalars(select(DatasetStatus).where(DatasetStatus.subject == session_id))}
    present = set(db.scalars(select(SessionRecord.kind).where(SessionRecord.session_id == session_id).distinct()))
    def dataset_available(dataset, record_kind):
        return record_kind in present and states.get(dataset, "available") == "available"
    event = db.get(Event, session.event_id)
    circuit = db.get(Circuit, event.circuit_id) if event and event.circuit_id else None
    available = {"Overview": True, "Results": dataset_available("results", "result"), "Laps": dataset_available("laps", "lap"), "Telemetry": session.season >= 2018, "Strategy": dataset_available("strategy", "strategy"), "Weather": dataset_available("weather", "weather"), "Race Control": dataset_available("race-control", "race-control"), "Track": bool(circuit and circuit.payload.get("map_data"))}
    return {"availability": "available", "data": {"session_code": session.code, "tabs": [name for name, enabled in available.items() if enabled], "datasets": available}, "source": "PostgreSQL"}


@router.get("/sessions/{session_id}/drivers")
def session_drivers(session_id: str, db: DBSession = Depends(get_postgres)):
    session = db.get(Session, session_id)
    if session is None:
        raise HTTPException(404, "Session not found")
    records = list(db.scalars(select(SessionRecord).where(SessionRecord.session_id == session_id, SessionRecord.kind.in_(("result", "lap")))))
    by_code = {str(row.payload["Abbreviation"]).upper(): row.payload for row in records if row.kind == "result" and row.payload.get("Abbreviation")}
    telemetry_state = db.scalar(select(DatasetStatus).where(DatasetStatus.subject == session_id, DatasetStatus.dataset == "telemetry"))
    telemetry_codes = set()
    if telemetry_state and telemetry_state.availability == "available":
        telemetry_codes = {str(row.payload.get("driver")).upper() for row in db.scalars(select(Artifact).where(Artifact.session_id == session_id, Artifact.kind == "telemetry-lap", Artifact.object_id.is_not(None))) if row.payload.get("driver")}
    codes = set(by_code) | telemetry_codes
    drivers_by_code = {str(row.payload.get("driverCode")).upper(): row.payload for row in db.scalars(select(Driver).where(Driver.season == session.season)) if row.payload.get("driverCode")}
    laps = [row.payload for row in records if row.kind == "lap" and str(row.payload.get("Driver", "")).upper() in codes and isinstance(row.payload.get("LapTime"), (int, float)) and row.payload["LapTime"] > 0]
    fastest = str(min(laps, key=lambda row: row["LapTime"]).get("Driver", "")).upper() if laps else ""
    rows = []
    for code in codes:
        result, driver = by_code.get(code, {}), drivers_by_code.get(code, {})
        full_name = result.get("FullName") or " ".join(filter(None, [driver.get("givenName"), driver.get("familyName")])) or code
        rows.append({"code": code, "full_name": full_name, "driver_number": result.get("DriverNumber") or driver.get("driverNumber"), "team_name": result.get("TeamName"), "telemetry_available": code in telemetry_codes, "is_default": code == fastest})
    rows.sort(key=lambda row: (str(row["full_name"]), row["code"]))
    return {"availability": "available" if rows else "awaiting_data", "unavailable_reason": None if rows else "The session driver list is not available yet.", "data": rows, "source": "PostgreSQL"}


@router.get("/sessions/{session_id}/telemetry")
def telemetry(session_id: str, drivers: str = "", laps: str = Query("fastest", max_length=16), channels: str = "all", stream: Literal["merged", "car", "position"] = "merged", db: DBSession = Depends(get_postgres)):
    session = db.get(Session, session_id)
    if session is None:
        raise HTTPException(404, "Session not found")
    if session.season < 2018:
        return {"availability": "unavailable", "unavailable_reason": "Telemetry is available from 2018 onward.", "data": None, "source": "PostgreSQL / S3"}
    if session.starts_at and datetime.now(timezone.utc) < session.starts_at + timedelta(hours=4 if session.code == "R" else 2, minutes=90):
        now = datetime.now(timezone.utc)
        end = session.starts_at + timedelta(hours=4 if session.code == "R" else 2)
        state_name = "scheduled" if now < session.starts_at else "in_progress" if now < end else "awaiting_data"
        return {"availability": state_name, "unavailable_reason": "Detailed timing is available after the session.", "data": None, "source": "PostgreSQL / FastF1 schedule"}
    selection = laps.strip().lower()
    if selection != "fastest" and (not selection.isdigit() or int(selection) < 1):
        raise HTTPException(422, "Lap must be 'fastest' or a positive number")
    state = db.scalar(select(DatasetStatus).where(DatasetStatus.subject == session_id, DatasetStatus.dataset == "telemetry"))
    if state is None or state.availability != "available":
        job = None
        # An earlier FastF1-only archive may have recorded this as unavailable.
        # Re-queue it when a caller asks: the worker can now use OpenF1 for
        # eligible historical sessions, while queue_job deduplicates requests.
        if state is None or state.availability == "unavailable":
            lap_state = db.scalar(select(DatasetStatus).where(DatasetStatus.subject == session_id, DatasetStatus.dataset == "laps"))
            kind = "telemetry" if lap_state and lap_state.availability == "available" else "session"
            job = queue_on_demand(db, kind, f"{kind}:{session_id}", {"session_id": session_id}, priority=200)
        return {"availability": state.availability if state else "awaiting_data", "unavailable_reason": state.unavailable_reason if state else "Telemetry ingestion is not complete for this session.", "data": None, "source": state.source if state else "PostgreSQL", "updated_at": state.last_synced_at if state else None, "job_id": job.id if job else None, "status": job.status if job else None}
    base = select(Artifact).where(Artifact.session_id == session_id, Artifact.kind == "telemetry-lap", Artifact.object_id.is_not(None))
    # Source metadata can contain missing or non-numeric times. Keep those
    # last, rather than failing the whole request when casting JSON values.
    time_value = case((func.jsonb_typeof(Artifact.payload["lap_time"]) == "number", cast(Artifact.payload["lap_time"].astext, Numeric)), else_=None)
    valid_time = case((time_value > 0, time_value), else_=None)
    ordering = (valid_time.asc().nullslast(), Artifact.id.asc())
    requested = [value.strip().upper() for value in drivers.split(",") if value.strip()][:2]
    if not requested:
        fastest = db.scalar(base.order_by(*ordering).limit(1))
        if fastest:
            requested = [str(fastest.payload.get("driver") or "").upper()]
    selected_channels = [item.strip() for item in channels.split(",") if item.strip() and len(item.strip()) <= 64][:64]
    all_channels = channels.strip().lower() in {"", "all", "*"}
    traces, available = [], set()
    store = None
    for code in requested:
        query = base.where(func.upper(Artifact.payload["driver"].astext) == code)
        if selection != "fastest":
            lap_value = case((func.jsonb_typeof(Artifact.payload["lap"]) == "number", cast(Artifact.payload["lap"].astext, Numeric)), else_=None)
            query = query.where(lap_value == int(selection))
        row = db.scalar(query.order_by(*ordering).limit(1))
        if row is None:
            continue
        obj = db.get(S3Object, row.object_id)
        if obj is None:
            raise HTTPException(503, "Telemetry object metadata is missing")
        if store is None:
            store = ObjectStore()
        document = json.loads(gzip.decompress(store.read(obj)))
        points = merged_telemetry_points(document) if stream == "merged" else telemetry_points(document, stream)
        for point in points:
            available.update(point.keys())
        stride = max(1, math.ceil(len(points) / 1500))
        keys = list(dict.fromkeys(["Distance", "Time", *selected_channels]))
        sampled = [{key: value for key, value in point.items() if all_channels or key in keys} for point in points[::stride]]
        count_key = "point_count" if stream == "merged" else f"{stream}_point_count"
        traces.append({"driver": code, "lap": document.get("lap"), "lap_time": document.get("lap_time"), "point_count": document.get(count_key, len(points)), "returned_point_count": len(sampled), "points": sampled})
    if not traces:
        return {"availability": "unavailable", "unavailable_reason": "No stored telemetry matches the selected driver and lap.", "data": None, "source": "PostgreSQL / S3"}
    if stream == "merged" and len(traces) == 2:
        reference = [(point.get("Distance"), point.get("Time")) for point in traces[0]["points"] if point.get("Distance") is not None and point.get("Time") is not None]
        if reference:
            for point in traces[1]["points"]:
                if point.get("Distance") is not None and point.get("Time") is not None:
                    point["Delta"] = point["Time"] - float(np.interp(point["Distance"], [p[0] for p in reference], [p[1] for p in reference]))
    returned = sorted(available) if all_channels else [channel for channel in selected_channels if channel in available]
    if stream == "merged" and len(traces) == 2:
        returned.append("Delta")
    source = " / ".join(part for part in (state.source, "PostgreSQL", "S3") if part)
    return {"availability": "available", "unavailable_reason": None, "data": {"stream": stream, "channels": returned, "available_channels": sorted(available), "traces": traces}, "source": source, "updated_at": state.last_synced_at}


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
    pending = None
    if session.starts_at and now >= session.starts_at + timedelta(hours=4 if session.code == "R" else 2, minutes=90):
        pending = queue_on_demand(db, "session", f"session:{session_id}", {"session_id": session_id}, priority=100)
    if kind == "summary":
        return {"availability": "available", "unavailable_reason": None, "data": {"name": session.payload.get("name"), "date": session.payload.get("starts_at"), "event": session.payload.get("event_name"), "country": session.payload.get("country"), "location": session.payload.get("location"), "total_laps": None, "drivers": []}, "source": "PostgreSQL calendar", "updated_at": session.payload.get("synced_at")}
    if kind == "track":
        event = db.get(Event, session.event_id)
        circuit = db.get(Circuit, event.circuit_id) if event and event.circuit_id else None
        if circuit and circuit.payload.get("map_data"):
            return {"availability": "available", "unavailable_reason": None, "data": circuit.payload["map_data"], "source": "PostgreSQL circuit map"}
    return {"availability": "awaiting_data", "unavailable_reason": "This dataset has not been imported yet.", "data": [], "source": "PostgreSQL", "job_id": pending.id if pending else None, "status": pending.status if pending else None}
