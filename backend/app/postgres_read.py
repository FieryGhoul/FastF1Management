"""PostgreSQL read endpoints used during the staged API cutover.

These endpoints never contact FastF1. The router is independently testable;
the legacy API remains the default until all routes and workers are migrated.
"""
from datetime import datetime, timezone
from typing import Literal

from fastapi import APIRouter, Depends, HTTPException, Query
from sqlalchemy import select
from sqlalchemy.orm import Session as DBSession

from .database import DatasetStatus, Event, Season, Standing, db_session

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
