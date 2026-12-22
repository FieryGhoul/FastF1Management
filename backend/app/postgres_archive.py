"""Bounded, restartable archive scheduling for the PostgreSQL worker."""
from datetime import timedelta

from sqlalchemy import func, select

from .database import ArchiveRun, Circuit, DatasetStatus, Event, IngestionJob, Session, SessionRecord, queue_job, utcnow

CORE = ("summary", "results", "laps", "strategy", "weather", "race-control")
SEASON_DATASETS = ("calendar", "drivers", "constructors", "circuits", "drivers_standings", "constructors_standings")


def advance_archive(db, now=None):
    """Advance one durable run by at most one queued job per scheduler pass."""
    now = now or utcnow()
    run = db.scalar(select(ArchiveRun).where(ArchiveRun.status == "running").with_for_update(skip_locked=True).limit(1))
    if run is None:
        return False
    # Avoid growing the backlog while any supported import is queued/running.
    pending = db.scalar(select(func.count()).select_from(IngestionJob).where(IngestionJob.status.in_(("queued", "running")), IngestionJob.kind.in_(("season", "session", "track", "telemetry"))))
    if pending:
        return False

    def request(kind, subject, payload):
        key = f"{kind}:{subject}"
        latest = db.scalar(select(IngestionJob).where(IngestionJob.key == key).order_by(IngestionJob.created_at.desc(), IngestionJob.id.desc()).limit(1))
        already_requested = run.phase == kind and run.subject == str(subject)
        run.subject, run.phase, run.updated_at = str(subject), kind, now
        if latest and (latest.status == "failed" or (latest.status == "completed" and already_requested)):
            run.status = "failed"
            run.error = f"{key}: latest job is {latest.status}, but required data is missing; inspect the job before restarting."
            return False
        queue_job(db, kind, key, payload, priority=-10)
        return True

    year = run.current_year
    season_states = {row.dataset: row.availability for row in db.scalars(select(DatasetStatus).where(DatasetStatus.subject == str(year), DatasetStatus.dataset.in_(SEASON_DATASETS)))}
    if any(season_states.get(name) != "available" for name in SEASON_DATASETS):
        return request("season", str(year), {"season": year})
    if run.include_telemetry:
        sessions = list(db.scalars(select(Session).where(Session.season == year).order_by(Session.round_number, Session.starts_at, Session.code)))
        if not sessions:
            run.status, run.error, run.updated_at = "failed", f"Season {year} has no stored sessions to verify.", now
            return False
        for session in sessions:
            if session.starts_at is None:
                run.status, run.error, run.updated_at = "failed", f"{session.id} has no start time; cannot determine completion.", now
                return False
            end = session.starts_at + timedelta(hours=4 if session.code == "R" else 2, minutes=90)
            if now < end:
                continue
            state_rows = list(db.scalars(select(DatasetStatus).where(DatasetStatus.subject == session.id)))
            states = {row.dataset: row.availability for row in state_rows}
            dump_fallback = year >= 2018 and any(
                row.source == "Jolpica CSV database dump" for row in state_rows
            )
            if dump_fallback and session.code.upper() == "R":
                # These race artifacts are FastF1-only. Record the fallback
                # limitation instead of repeatedly attempting an unavailable
                # upstream load or silently omitting their status.
                for dataset, reason in (
                    ("telemetry", "Telemetry requires a reachable FastF1 timing source."),
                    ("track", "Track geometry requires a reachable FastF1 timing source."),
                ):
                    if not any(row.dataset == dataset for row in state_rows):
                        db.add(DatasetStatus(
                            id=f"{session.id}:{dataset}", subject=session.id,
                            dataset=dataset, availability="unavailable",
                            source="Jolpica CSV database dump",
                            unavailable_reason=reason, last_synced_at=now,
                        ))
            valid_states = ("available", "unavailable") if year < 2018 or dump_fallback else ("available",)
            core_missing = any(states.get(name) not in valid_states for name in CORE)
            if year < 2018:
                results_state = db.scalar(select(DatasetStatus).where(DatasetStatus.subject == session.id, DatasetStatus.dataset == "results"))
                # A compatibility-API result is useful as a fallback, but an
                # active archive must replay every historical session once the
                # verified dump is available so published classifications and
                # timing rows are not omitted.
                core_missing = core_missing or results_state is None or results_state.source != "Jolpica CSV database dump"
            if year >= 2018 and not core_missing and not dump_fallback:
                present = set(db.scalars(select(SessionRecord.kind).where(SessionRecord.session_id == session.id, SessionRecord.kind.in_(("result", "lap"))).distinct()))
                core_missing = not {"result", "lap"}.issubset(present)
            if core_missing:
                return request("session", session.id, {"session_id": session.id})
            if year >= 2018 and session.code.upper() == "R" and not dump_fallback:
                if states.get("telemetry") not in ("available", "unavailable"):
                    if states.get("laps") != "available":
                        run.status, run.error, run.updated_at = "failed", f"{session.id} has no available lap summaries to verify telemetry.", now
                        return False
                    return request("telemetry", session.id, {"session_id": session.id})
                event = db.get(Event, session.event_id)
                circuit = db.get(Circuit, event.circuit_id) if event and event.circuit_id else None
                if circuit is None:
                    run.status, run.error, run.updated_at = "failed", f"{session.id} has no linked circuit for its track outline.", now
                    return False
                if not circuit.payload.get("map_data"):
                    return request("track", session.id, {"session_id": session.id})
    if year >= run.end_year:
        run.status, run.phase, run.subject, run.updated_at = "completed", "completed", None, now
    else:
        run.current_year, run.phase, run.subject, run.updated_at = year + 1, "season", str(year + 1), now
    return False
