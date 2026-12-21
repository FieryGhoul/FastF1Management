"""PostgreSQL worker for season and session imports."""
import json
import logging
import threading
import time
from datetime import timedelta

from .config import get_settings
from .database import IngestionJob, claim_job, db_session, recover_stale_jobs, utcnow
from .fastf1_adapter import FastF1Adapter
from .postgres_ingestion import fetch_season, persist_season, persist_session, persist_track, publish_telemetry, stage_telemetry

logger = logging.getLogger("postgres-worker")
LEASE = timedelta(minutes=15)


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


def process_next(adapter):
    with db_session() as db:
        recover_stale_jobs(db, kinds=("season", "session", "telemetry", "track"))
        job = claim_job(db, lease=LEASE, kinds=("season", "session", "telemetry", "track"))
        if job is None:
            return False
        job_id, attempt, kind, payload = job.id, job.attempts, job.kind, dict(job.payload)
    stop = threading.Event()
    thread = threading.Thread(target=heartbeat, args=(job_id, attempt, stop), daemon=True)
    thread.start()
    try:
        if kind == "season":
            bundle = fetch_season(adapter, int(payload["season"]))
        elif kind == "session":
            bundle = adapter.session_bundle(payload["session_id"])
        elif kind == "track":
            bundle = adapter.session_artifact(payload["session_id"], "track", {})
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
            else:
                result = publish_telemetry(db, payload["session_id"], bundle)
            job.status, job.progress, job.error, job.lease_until, job.updated_at = "completed", 100, None, None, utcnow()
        logger.info(json.dumps({"event": "sync.completed", "job_id": job_id, "result": result}))
    except Exception as exc:
        with db_session() as db:
            job = db.get(IngestionJob, job_id, with_for_update=True)
            if job and job.status == "running" and job.attempts == attempt:
                job.status = "queued" if attempt < 3 else "failed"
                job.scheduled_for = utcnow() + timedelta(minutes=2 ** attempt)
                job.error, job.lease_until, job.updated_at = str(exc), None, utcnow()
        logger.exception("PostgreSQL ingestion failed for job %s", job_id)
    finally:
        stop.set()
        thread.join(timeout=2)
    return True


def main():
    logging.basicConfig(level=logging.INFO)
    settings = get_settings()
    adapter = FastF1Adapter(settings.fastf1_cache)
    while True:
        if not process_next(adapter):
            time.sleep(settings.worker_poll_seconds)


if __name__ == "__main__":
    main()
