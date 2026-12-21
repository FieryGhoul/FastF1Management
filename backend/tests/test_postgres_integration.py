"""Integration checks against an explicitly supplied disposable PostgreSQL database."""
import os
from datetime import timedelta

import pytest
from sqlalchemy import delete

from app.database import IngestionJob, claim_job, db_session, init_database, recover_stale_jobs, utcnow
from app.migrate_mongo import migrate_reference, migrate_sessions
from app.database import Artifact, DatasetStatus, SessionRecord, Standing
import mongomock


pytestmark = pytest.mark.skipif(not os.getenv("F1_TEST_POSTGRES"), reason="requires a disposable PostgreSQL database")


def test_job_claim_and_expired_lease_recovery():
    init_database()
    key = "integration-test:lease-recovery"
    with db_session() as db:
        db.execute(delete(IngestionJob).where(IngestionJob.key == key))
        db.add(IngestionJob(kind="test", key=key, payload={}, priority=100000))
    try:
        with db_session() as db:
            job = claim_job(db, lease=timedelta(seconds=-1))
            assert job is not None and job.key == key
            assert job.status == "running" and job.attempts == 1
        with db_session() as db:
            assert recover_stale_jobs(db) >= 1
        with db_session() as db:
            job = claim_job(db)
            assert job is not None and job.key == key
            assert job.attempts == 2 and job.lease_until > utcnow()
    finally:
        with db_session() as db:
            db.execute(delete(IngestionJob).where(IngestionJob.key == key))


def test_migration_retries_preserve_session_records():
    init_database()
    source = mongomock.MongoClient().race_data
    source.seasons.insert_one({"_id": 2098, "year": 2098})
    source.circuits.insert_one({"_id": "integration-circuit", "name": "Test"})
    source.events.insert_one({"_id": "2098-1", "id": "2098-1", "season": 2098, "round": 1, "name": "Test", "circuit_slug": "integration-circuit"})
    source.sessions.insert_one({"_id": "2098-1-R", "event_id": "2098-1", "season": 2098, "round": 1, "code": "R", "starts_at": "2098-03-01T14:00:00+00:00"})
    source.sessions.insert_one({"_id": "2098-1-Q", "event_id": "2098-1", "season": 2098, "round": 1, "code": "Q"})
    source.standings.insert_one({"_id": "2098:latest:drivers", "season": 2098, "round": None, "kind": "drivers", "data": [{"position": 1}]})
    source.artifacts.insert_one({"_id": "test:2098-1-R:summary", "session_id": "2098-1-R", "kind": "summary", "payload": {"data": {"name": "Race"}}})
    source.dataset_status.insert_one({"subject": "2098-1-R", "dataset": "summary", "availability": "available", "source": "test", "last_synced_at": utcnow()})
    source.race_control_messages.insert_many([
        {"_id": "message-a", "session_id": "2098-1-R", "Time": "00:01", "Message": "One"},
        {"_id": "message-b", "session_id": "2098-1-R", "Time": "00:01", "Message": "Two"},
    ])
    # Roll back the entire fixture so this test never changes retained data.
    from app.database import engine
    from sqlalchemy.orm import Session as DBSession
    with DBSession(engine()) as db:
        try:
            for _ in range(2):
                migrate_reference(db, source)
                counts = migrate_sessions(db, source, None, None, "2098-1")
                assert counts["sessions"] == 2
            assert db.query(SessionRecord).filter_by(session_id="2098-1-R").count() == 2
            assert db.query(Standing).filter_by(season=2098).one().payload["data"][0]["position"] == 1
            assert db.query(Artifact).filter_by(session_id="2098-1-R").one().payload["payload"]["data"]["name"] == "Race"
            assert db.query(DatasetStatus).filter_by(subject="2098-1-R").one().availability == "available"
            with pytest.raises(ValueError, match="matched no sessions"):
                migrate_sessions(db, source, None, None, "missing")
        finally:
            db.rollback()
