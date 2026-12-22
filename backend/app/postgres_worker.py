"""PostgreSQL worker for season and session imports."""
import json
import logging
import threading
import time
from datetime import timedelta

from sqlalchemy import func, select, text

from .config import get_settings
from .database import ArchiveRun, Artifact, IngestionJob, JobAttempt, UpstreamCooldown, claim_job, db_session, engine, recover_stale_jobs, utcnow
from .driver_portraits import get_official_driver_portraits
from .fastf1_adapter import FastF1Adapter
from .import_metrics import observe_import
from .postgres_ingestion import fetch_season, persist_season, persist_session, persist_track, publish_telemetry, stage_telemetry, upsert

logger = logging.getLogger("postgres-worker")
LEASE = timedelta(minutes=15)
WORKER_LOCK_ID = 725583928201
MODERN_DATASETS = ("summary", "results", "laps", "strategy", "weather", "race-control")
RATE_LIMIT_MIN_COOLDOWN_SECONDS = 15 * 60


def record_rate_limit(db, metrics):
    if not metrics.get("http_429"):
        return
    now = utcnow()
    seconds = max(RATE_LIMIT_MIN_COOLDOWN_SECONDS, metrics.get("retry_after_seconds", 0))
    deadline = now + timedelta(seconds=seconds)
    cooldown = db.get(UpstreamCooldown, "http-429", with_for_update=True)
    if cooldown is None:
        db.add(UpstreamCooldown(id="http-429", until=deadline, reason="Observed HTTP 429 during ingestion", updated_at=now))
    else:
        cooldown.until = max(cooldown.until, deadline)
        cooldown.reason, cooldown.updated_at = "Observed HTTP 429 during ingestion", now


def validate_modern_session_bundle(bundle):
    """Do not publish FastF1 partial loads as permanent unavailability."""
    if all(
        dataset.get("source") == "Jolpica CSV database dump"
        for dataset in bundle.values()
    ):
        # The delayed dump is an intentional resilience fallback. It supplies
        # classifications, laps and pit stops where published, and explicitly
        # reports unavailable FastF1-only datasets such as weather/control.
        return
    missing = [kind for kind in MODERN_DATASETS if bundle.get(kind, {}).get("availability") != "available"]
    if missing:
        raise RuntimeError(f"Core session data is unavailable ({', '.join(missing)}); retrying instead of publishing a partial import")
    for kind in ("results", "laps"):
        if not isinstance(bundle[kind].get("data"), list) or not bundle[kind]["data"]:
            raise RuntimeError(f"Core session data is unavailable ({kind} is empty); retrying instead of publishing a partial import")


def heartbeat(job_id, attempt, stop):
    while not stop.wait(60):
        try:
            with db_session() as db:
                job = db.get(IngestionJob, job_id, with_for_update=True)
                if not job or job.status != "running" or job.attempts != attempt:
                    return
                job.lease_until = utcnow() + LEASE
                job.updated_at = utcnow()
        except Exception:
            logger.exception("Job heartbeat failed")


def process_next(adapter, min_interval_seconds=0):
    """Serialize FastF1 work across workers sharing this PostgreSQL database."""
    with engine().connect() as lock_connection:
        acquired = lock_connection.execute(text("SELECT pg_try_advisory_lock(:key)"), {"key": WORKER_LOCK_ID}).scalar_one()
        lock_connection.commit()
        if not acquired:
            return False
        try:
            return _process_next_locked(adapter, max(0, min_interval_seconds))
        finally:
            try:
                lock_connection.execute(text("SELECT pg_advisory_unlock(:key)"), {"key": WORKER_LOCK_ID})
                lock_connection.commit()
            except Exception:
                # Never return a connection with an unknown session lock to the pool.
                lock_connection.invalidate()
                logger.exception("Could not release PostgreSQL worker lock")


def _process_next_locked(adapter, min_interval_seconds):
    with db_session() as db:
        recover_stale_jobs(db, kinds=("season", "session", "telemetry", "track", "portraits"))
        cooldown = db.get(UpstreamCooldown, "http-429")
        if cooldown and cooldown.until > utcnow():
            return False
        # Archive work is intentionally exclusive and the adapter applies its
        # own upstream pacing. Do not add the normal interactive-refresh gap
        # between locally indexed historical jobs.
        archive_active = db.scalar(select(ArchiveRun.id).where(ArchiveRun.status == "running").limit(1)) is not None
        if min_interval_seconds and not archive_active:
            last = db.scalar(select(func.max(IngestionJob.updated_at)).where(IngestionJob.attempts > 0, IngestionJob.status.in_(("queued", "completed", "failed"))))
            if last and utcnow() < last + timedelta(seconds=min_interval_seconds):
                return False
        job = claim_job(db, lease=LEASE, kinds=("season", "session", "telemetry", "track", "portraits"))
        if job is None:
            return False
        job_id, attempt, kind, payload = job.id, job.attempts, job.kind, dict(job.payload)
        attempt_record = JobAttempt(job_id=job_id, attempt=attempt, status="running")
        db.add(attempt_record)
        db.flush()
        attempt_id = attempt_record.id
    stop = threading.Event()
    thread = threading.Thread(target=heartbeat, args=(job_id, attempt, stop), daemon=True)
    thread.start()
    observer = observe_import()
    metrics = observer.__enter__()
    attempt_status = "failed"
    try:
        if kind == "season":
            bundle = fetch_season(adapter, int(payload["season"]))
        elif kind == "session":
            year = int(payload["session_id"].split("-", 1)[0])
            if year < 2018:
                # The verified bulk dump carries complete published laps and
                # pit stops; do not silently degrade archive runs to the
                # paginated compatibility API.
                adapter.prepare_historical_dump()
            bundle = (
                adapter.dump_session_bundle(payload["session_id"])
                if archive_active else adapter.session_bundle(payload["session_id"])
            )
            if year >= 2018:
                validate_modern_session_bundle(bundle)
        elif kind == "track":
            bundle = adapter.session_artifact(payload["session_id"], "track", {})
        elif kind == "portraits":
            bundle = get_official_driver_portraits(allow_stale=False)
            if not bundle:
                raise RuntimeError("Official driver portraits are unavailable")
        else:
            bundle = stage_telemetry(adapter, payload["session_id"])
        with db_session() as db:
            job = db.get(IngestionJob, job_id, with_for_update=True)
            if not job or job.status != "running" or job.attempts != attempt or not job.lease_until or job.lease_until <= utcnow():
                raise RuntimeError("Job lease lost before publication")
            if kind == "season":
                result = persist_season(db, int(payload["season"]), bundle)
            elif kind == "session":
                result = persist_session(db, payload["session_id"], bundle)
            elif kind == "track":
                result = persist_track(db, payload["session_id"], bundle)
            elif kind == "portraits":
                upsert(db, Artifact, {"id": "current:driver-portraits", "kind": "driver-portraits", "payload": {"data": bundle}, "updated_at": utcnow()})
                result = {"portraits": len(bundle)}
            else:
                result = publish_telemetry(db, payload["session_id"], bundle)
            record_rate_limit(db, metrics)
            job.status, job.progress, job.error, job.lease_until, job.updated_at = "completed", 100, None, None, utcnow()
        attempt_status = "completed"
        logger.info(json.dumps({"event": "sync.completed", "job_id": job_id, "result": result}))
    except Exception as exc:
        with db_session() as db:
            job = db.get(IngestionJob, job_id, with_for_update=True)
            record_rate_limit(db, metrics)
            if job and job.status == "running" and job.attempts == attempt:
                job.status = "queued" if attempt < 3 else "failed"
                job.scheduled_for = utcnow() + timedelta(minutes=2 ** attempt)
                statuses = metrics.get("http_error_statuses", {})
                observed = ", ".join(f"{code}: {count}" for code, count in sorted(statuses.items()))
                detail = f" Observed HTTP error responses during this attempt ({observed})." if observed else ""
                job.error, job.lease_until, job.updated_at = str(exc) + detail, None, utcnow()
        logger.exception("PostgreSQL ingestion failed for job %s", job_id)
    finally:
        observer.__exit__(None, None, None)
        stop.set()
        thread.join(timeout=2)
        try:
            with db_session() as db:
                record = db.get(JobAttempt, attempt_id, with_for_update=True)
                if record and record.status == "running":
                    record.status, record.finished_at, record.metrics = attempt_status, utcnow(), dict(metrics)
            logger.info(json.dumps({"event": "ingestion.attempt", "job_id": job_id, "status": attempt_status, "metrics": metrics}))
        except Exception:
            logger.exception("Could not persist ingestion attempt metrics for job %s", job_id)
    return True


def main():
    logging.basicConfig(level=logging.INFO)
    settings = get_settings()
    adapter = FastF1Adapter(settings.fastf1_cache)
    while True:
        if not process_next(adapter, min_interval_seconds=settings.worker_min_job_interval_seconds):
            # The archive scheduler can publish local dump work much faster
            # than ordinary interactive refreshes. Do not add a one-second
            # gap merely because the worker checked just before the next
            # archive checkpoint was committed.
            with db_session() as db:
                archive_active = db.scalar(
                    select(ArchiveRun.id).where(ArchiveRun.status == "running").limit(1)
                ) is not None
            delay = settings.archive_poll_seconds if archive_active else settings.worker_poll_seconds
            time.sleep(max(0.1, delay))


if __name__ == "__main__":
    main()
