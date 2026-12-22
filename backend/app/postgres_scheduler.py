"""Schedule current-season imports using PostgreSQL; no FastF1 page requests."""
import json
import logging
import time
from datetime import timedelta

from sqlalchemy import func, select

from .config import get_settings
from .database import ArchiveRun, Artifact, Circuit, DatasetStatus, Event, IngestionJob, Session, SessionRecord, db_session, queue_job, utcnow
from .postgres_archive import CORE, advance_archive

logger = logging.getLogger("postgres-scheduler")


def needs_refresh(state, now, interval):
    return state is None or state.last_synced_at is None or now - state.last_synced_at >= interval


def queue_unless_failed(db, kind, key, payload, priority=0):
    latest = db.scalar(select(IngestionJob).where(IngestionJob.key == key).order_by(IngestionJob.created_at.desc()).limit(1))
    # Exhausted work needs operator attention; do not silently reset attempts.
    if latest and latest.status == "failed":
        return False
    if latest and latest.status in {"queued", "running"}:
        return False
    queue_job(db, kind, key, payload, priority=priority)
    return True


def schedule_once(db, now=None):
    now = now or utcnow()
    sessions = list(db.scalars(select(Session).where(Session.season == now.year, Session.starts_at.is_not(None)).order_by(Session.starts_at.desc())))
    near_event = any(abs((session.starts_at - now).total_seconds()) <= 36 * 3600 for session in sessions)
    calendar = db.scalar(select(DatasetStatus).where(DatasetStatus.subject == str(now.year), DatasetStatus.dataset == "calendar"))
    counts = {"season": 0, "session": 0, "track": 0, "portraits": 0}
    portraits = db.get(Artifact, "current:driver-portraits")
    if portraits is None or now - portraits.updated_at >= timedelta(hours=6):
        counts["portraits"] += int(queue_unless_failed(db, "portraits", "portraits:current", {}))
    pending = {kind: db.scalar(select(func.count()).select_from(IngestionJob).where(IngestionJob.kind == kind, IngestionJob.status.in_(("queued", "running")))) or 0 for kind in ("session", "track")}
    if needs_refresh(calendar, now, timedelta(minutes=5) if near_event else timedelta(hours=6)):
        counts["season"] += int(queue_unless_failed(db, "season", f"season:{now.year}", {"season": now.year}))
    # An operator-requested archive is intentionally exclusive. Without this
    # gate, routine current-season jobs can continually outrank archive work
    # when an upstream session endpoint is delayed or unavailable.
    archive_active = db.scalar(select(ArchiveRun.id).where(ArchiveRun.status == "running").limit(1)) is not None
    if archive_active:
        counts["archive_active"] = 1
        counts["archive"] = int(advance_archive(db, now))
        return counts
    track_events = set()
    for session in sessions:
        end = session.starts_at + timedelta(hours=4 if session.code == "R" else 2)
        if now < end + timedelta(minutes=30):
            continue
        state = db.scalar(select(DatasetStatus).where(DatasetStatus.subject == session.id, DatasetStatus.dataset == "summary"))
        incomplete = False
        if state is not None and session.season >= 2018:
            states = {row.dataset: row.availability for row in db.scalars(select(DatasetStatus).where(DatasetStatus.subject == session.id, DatasetStatus.dataset.in_(CORE)))}
            incomplete = any(states.get(name) != "available" for name in CORE)
            if not incomplete:
                present = set(db.scalars(select(SessionRecord.kind).where(SessionRecord.session_id == session.id, SessionRecord.kind.in_(("result", "lap"))).distinct()))
                incomplete = not {"result", "lap"}.issubset(present)
        # A finished session receives refreshes for 24 hours; older sessions
        # are imported only if no completion marker exists.
        if pending["session"] < 5 and (state is None or incomplete or (now < end + timedelta(hours=24) and needs_refresh(state, now, timedelta(hours=2)))):
            added = int(queue_unless_failed(db, "session", f"session:{session.id}", {"session_id": session.id}))
            counts["session"] += added
            pending["session"] += added
        if pending["track"] < 1 and session.season >= 2018 and session.code in {"R", "Q", "S"} and session.event_id not in track_events:
            event = db.get(Event, session.event_id)
            circuit = db.get(Circuit, event.circuit_id) if event and event.circuit_id else None
            if circuit and not circuit.payload.get("map_data"):
                added = int(queue_unless_failed(db, "track", f"track:{session.id}", {"session_id": session.id}))
                counts["track"] += added
                pending["track"] += added
                track_events.add(session.event_id)
    counts["archive"] = int(advance_archive(db, now))
    return counts


def main():
    logging.basicConfig(level=logging.INFO)
    while True:
        delay = get_settings().scheduler_poll_seconds
        try:
            with db_session() as db:
                counts = schedule_once(db)
            if counts.get("archive_active"):
                delay = get_settings().archive_poll_seconds
            # Archive advancement can deliberately run several times per
            # second. Avoid turning that high-throughput local replay into
            # noisy container logs; routine scheduling remains observable.
            if any(value for key, value in counts.items() if key not in {"archive_active", "archive"}):
                logger.info(json.dumps({"event": "scheduler.queued", **counts}))
        except Exception:
            logger.exception("PostgreSQL scheduler cycle failed")
        time.sleep(max(0.1, delay))


if __name__ == "__main__":
    main()
