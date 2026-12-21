"""Integration checks against an explicitly supplied disposable PostgreSQL database."""
import os
from datetime import timedelta

import pytest
from sqlalchemy import delete

from app.database import IngestionJob, claim_job, db_session, init_database, recover_stale_jobs, utcnow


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
