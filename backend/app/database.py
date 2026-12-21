"""PostgreSQL persistence primitives shared by the API, scheduler and worker.

The application deliberately keeps telemetry bytes out of PostgreSQL.  JSON fields
hold only source-shaped, low-volume records while large content is addressed by an
immutable S3 object row.
"""
from __future__ import annotations

import uuid
from contextlib import contextmanager
from datetime import datetime, timedelta, timezone
from typing import Generator

from sqlalchemy import Boolean, DateTime, ForeignKey, Index, Integer, String, Text, UniqueConstraint, create_engine, select, text
from sqlalchemy.dialects.postgresql import JSONB
from sqlalchemy.dialects.postgresql import insert as pg_insert
from sqlalchemy.orm import DeclarativeBase, Mapped, mapped_column, relationship, sessionmaker

from .config import get_settings


def utcnow() -> datetime:
    return datetime.now(timezone.utc)


class Base(DeclarativeBase):
    pass


class Timestamped:
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utcnow, nullable=False)
    updated_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utcnow, onupdate=utcnow, nullable=False)


class Season(Base, Timestamped):
    __tablename__ = "seasons"
    year: Mapped[int] = mapped_column(Integer, primary_key=True)
    payload: Mapped[dict] = mapped_column(JSONB, default=dict, nullable=False)


class Circuit(Base, Timestamped):
    __tablename__ = "circuits"
    id: Mapped[str] = mapped_column(String(128), primary_key=True)
    external_id: Mapped[str | None] = mapped_column(String(128), unique=True)
    name: Mapped[str] = mapped_column(String(255), nullable=False)
    country: Mapped[str | None] = mapped_column(String(128))
    payload: Mapped[dict] = mapped_column(JSONB, default=dict, nullable=False)


class Event(Base, Timestamped):
    __tablename__ = "events"
    id: Mapped[str] = mapped_column(String(64), primary_key=True)
    season: Mapped[int] = mapped_column(ForeignKey("seasons.year"), nullable=False)
    round_number: Mapped[int] = mapped_column("round", Integer, nullable=False)
    circuit_id: Mapped[str | None] = mapped_column(ForeignKey("circuits.id"))
    name: Mapped[str] = mapped_column(String(255), nullable=False)
    starts_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    payload: Mapped[dict] = mapped_column(JSONB, default=dict, nullable=False)
    __table_args__ = (UniqueConstraint("season", "round", name="uq_events_season_round"), Index("ix_events_circuit_season", "circuit_id", "season"))


class Session(Base, Timestamped):
    __tablename__ = "sessions"
    id: Mapped[str] = mapped_column(String(96), primary_key=True)
    event_id: Mapped[str] = mapped_column(ForeignKey("events.id"), nullable=False)
    season: Mapped[int] = mapped_column(Integer, nullable=False)
    round_number: Mapped[int] = mapped_column(Integer, nullable=False)
    code: Mapped[str] = mapped_column(String(16), nullable=False)
    starts_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    payload: Mapped[dict] = mapped_column(JSONB, default=dict, nullable=False)
    __table_args__ = (UniqueConstraint("season", "round_number", "code", name="uq_sessions_natural"), Index("ix_sessions_event_starts", "event_id", "starts_at"))


class Driver(Base, Timestamped):
    __tablename__ = "drivers"
    id: Mapped[str] = mapped_column(String(128), primary_key=True)
    season: Mapped[int] = mapped_column(Integer, nullable=False)
    driver_id: Mapped[str] = mapped_column(String(64), nullable=False)
    payload: Mapped[dict] = mapped_column(JSONB, default=dict, nullable=False)
    __table_args__ = (UniqueConstraint("season", "driver_id", name="uq_drivers_season_driver"),)


class Constructor(Base, Timestamped):
    __tablename__ = "constructors"
    id: Mapped[str] = mapped_column(String(128), primary_key=True)
    season: Mapped[int] = mapped_column(Integer, nullable=False)
    constructor_id: Mapped[str] = mapped_column(String(64), nullable=False)
    payload: Mapped[dict] = mapped_column(JSONB, default=dict, nullable=False)
    __table_args__ = (UniqueConstraint("season", "constructor_id", name="uq_constructors_season_constructor"),)


class Standing(Base, Timestamped):
    __tablename__ = "standings"
    id: Mapped[str] = mapped_column(String(128), primary_key=True)
    season: Mapped[int] = mapped_column(ForeignKey("seasons.year"), nullable=False)
    round_number: Mapped[int | None] = mapped_column(Integer)
    kind: Mapped[str] = mapped_column(String(32), nullable=False)
    payload: Mapped[dict] = mapped_column(JSONB, default=dict, nullable=False)
    __table_args__ = (Index("ix_standings_season_kind_round", "season", "kind", "round_number"),)


class SessionRecord(Base, Timestamped):
    """Generic low-volume result, lap, strategy, weather and control rows."""
    __tablename__ = "session_records"
    id: Mapped[str] = mapped_column(String(160), primary_key=True)
    session_id: Mapped[str] = mapped_column(ForeignKey("sessions.id"), nullable=False)
    kind: Mapped[str] = mapped_column(String(32), nullable=False)
    identity: Mapped[str] = mapped_column(String(128), nullable=False)
    position: Mapped[int | None] = mapped_column(Integer)
    driver_code: Mapped[str | None] = mapped_column(String(16))
    occurred_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    payload: Mapped[dict] = mapped_column(JSONB, default=dict, nullable=False)
    __table_args__ = (UniqueConstraint("session_id", "kind", "identity", name="uq_session_record_identity"), Index("ix_session_records_kind", "session_id", "kind", "position"))


class S3Object(Base, Timestamped):
    __tablename__ = "s3_objects"
    id: Mapped[str] = mapped_column(String(36), primary_key=True, default=lambda: str(uuid.uuid4()))
    bucket: Mapped[str] = mapped_column(String(255), nullable=False)
    object_key: Mapped[str] = mapped_column(String(1024), nullable=False, unique=True)
    sha256: Mapped[str] = mapped_column(String(64), nullable=False)
    byte_size: Mapped[int] = mapped_column(Integer, nullable=False)
    content_type: Mapped[str] = mapped_column(String(128), nullable=False)
    schema_version: Mapped[int] = mapped_column(Integer, nullable=False, default=1)
    source_updated_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))


class Artifact(Base, Timestamped):
    __tablename__ = "artifacts"
    id: Mapped[str] = mapped_column(String(256), primary_key=True)
    session_id: Mapped[str | None] = mapped_column(ForeignKey("sessions.id"))
    kind: Mapped[str] = mapped_column(String(64), nullable=False)
    object_id: Mapped[str | None] = mapped_column(ForeignKey("s3_objects.id"))
    payload: Mapped[dict] = mapped_column(JSONB, default=dict, nullable=False)
    __table_args__ = (Index("ix_artifacts_session_kind", "session_id", "kind"),)


class DatasetStatus(Base, Timestamped):
    __tablename__ = "dataset_status"
    id: Mapped[str] = mapped_column(String(256), primary_key=True)
    subject: Mapped[str] = mapped_column(String(160), nullable=False)
    dataset: Mapped[str] = mapped_column(String(64), nullable=False)
    availability: Mapped[str] = mapped_column(String(32), nullable=False)
    source: Mapped[str] = mapped_column(String(128), nullable=False)
    checksum: Mapped[str | None] = mapped_column(String(64))
    unavailable_reason: Mapped[str | None] = mapped_column(Text)
    last_synced_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utcnow, nullable=False)
    __table_args__ = (UniqueConstraint("subject", "dataset", name="uq_dataset_subject"), Index("ix_dataset_lookup", "dataset", "availability"))


class AdminUser(Base, Timestamped):
    __tablename__ = "admin_users"
    id: Mapped[str] = mapped_column(String(36), primary_key=True, default=lambda: str(uuid.uuid4()))
    username: Mapped[str] = mapped_column(String(128), nullable=False, unique=True)
    password_hash: Mapped[str] = mapped_column(Text, nullable=False)
    enabled: Mapped[bool] = mapped_column(Boolean, nullable=False, default=True)


class AdminSession(Base):
    __tablename__ = "admin_sessions"
    id: Mapped[str] = mapped_column(String(64), primary_key=True)
    user_id: Mapped[str] = mapped_column(ForeignKey("admin_users.id", ondelete="CASCADE"), nullable=False)
    csrf_hash: Mapped[str] = mapped_column(String(64), nullable=False)
    expires_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False, index=True)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utcnow, nullable=False)


class LegacyOperationalRecord(Base, Timestamped):
    """Index for private source documents retained during migration."""
    __tablename__ = "legacy_operational_records"
    id: Mapped[str] = mapped_column(String(64), primary_key=True)
    collection: Mapped[str] = mapped_column(String(64), nullable=False)
    source_key: Mapped[str] = mapped_column(String(64), nullable=False)
    object_id: Mapped[str] = mapped_column(ForeignKey("s3_objects.id"), nullable=False)
    summary: Mapped[dict] = mapped_column(JSONB, default=dict, nullable=False)
    __table_args__ = (UniqueConstraint("collection", "source_key", name="uq_legacy_operational_source"), Index("ix_legacy_operational_collection", "collection"))


class IngestionJob(Base, Timestamped):
    __tablename__ = "ingestion_jobs"
    id: Mapped[str] = mapped_column(String(36), primary_key=True, default=lambda: str(uuid.uuid4()))
    kind: Mapped[str] = mapped_column(String(64), nullable=False)
    key: Mapped[str] = mapped_column(String(256), nullable=False)
    payload: Mapped[dict] = mapped_column(JSONB, default=dict, nullable=False)
    status: Mapped[str] = mapped_column(String(16), default="queued", nullable=False)
    priority: Mapped[int] = mapped_column(Integer, default=0, nullable=False)
    attempts: Mapped[int] = mapped_column(Integer, default=0, nullable=False)
    progress: Mapped[int] = mapped_column(Integer, default=0, nullable=False)
    scheduled_for: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utcnow, nullable=False)
    lease_until: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    error: Mapped[str | None] = mapped_column(Text)
    __table_args__ = (
        Index("uq_job_active_key", "key", unique=True, postgresql_where=text("status IN ('queued', 'running')")),
        Index("ix_job_claim", "status", "priority", "scheduled_for", "created_at"),
        Index("ix_job_last_attempt", "updated_at", postgresql_where=text("attempts > 0 AND status IN ('queued', 'completed', 'failed')")),
    )


class JobAttempt(Base):
    __tablename__ = "job_attempts"
    id: Mapped[str] = mapped_column(String(36), primary_key=True, default=lambda: str(uuid.uuid4()))
    job_id: Mapped[str] = mapped_column(ForeignKey("ingestion_jobs.id", ondelete="CASCADE"), nullable=False, index=True)
    attempt: Mapped[int] = mapped_column(Integer, nullable=False)
    status: Mapped[str] = mapped_column(String(16), nullable=False, default="running")
    started_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utcnow, nullable=False)
    finished_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    metrics: Mapped[dict] = mapped_column(JSONB, default=dict, nullable=False)


class ArchiveRun(Base, Timestamped):
    __tablename__ = "archive_runs"
    id: Mapped[str] = mapped_column(String(36), primary_key=True, default=lambda: str(uuid.uuid4()))
    start_year: Mapped[int] = mapped_column(Integer, nullable=False)
    end_year: Mapped[int] = mapped_column(Integer, nullable=False)
    current_year: Mapped[int] = mapped_column(Integer, nullable=False)
    include_telemetry: Mapped[bool] = mapped_column(Boolean, nullable=False, default=False)
    status: Mapped[str] = mapped_column(String(16), nullable=False, default="running")
    phase: Mapped[str] = mapped_column(String(32), nullable=False, default="season")
    subject: Mapped[str | None] = mapped_column(String(128))
    error: Mapped[str | None] = mapped_column(Text)
    __table_args__ = (Index("uq_archive_active", text("(true)"), unique=True, postgresql_where=text("status = 'running'")),)


_engine = None
_SessionLocal = None


def engine():
    global _engine, _SessionLocal
    if _engine is None:
        _engine = create_engine(get_settings().database_url, pool_pre_ping=True, pool_size=5, max_overflow=2)
        _SessionLocal = sessionmaker(_engine, expire_on_commit=False)
    return _engine


def init_database() -> None:
    Base.metadata.create_all(engine())


def queue_job(db, kind: str, key: str, payload: dict, *, priority: int = 0) -> IngestionJob:
    """Atomically deduplicate pending work, including concurrent requests."""
    statement = pg_insert(IngestionJob).values(kind=kind, key=key, payload=payload, priority=priority)
    statement = statement.on_conflict_do_nothing(index_elements=[IngestionJob.key], index_where=text("status IN ('queued', 'running')")).returning(IngestionJob.id)
    job_id = db.execute(statement).scalar_one_or_none()
    if job_id:
        return db.get(IngestionJob, job_id)
    job = db.execute(select(IngestionJob).where(IngestionJob.key == key, IngestionJob.status.in_(("queued", "running"))).with_for_update()).scalar_one()
    job.priority = max(job.priority, priority)
    return job


@contextmanager
def db_session() -> Generator:
    session = _SessionLocal or sessionmaker(engine(), expire_on_commit=False)
    with session() as db:
        try:
            yield db
            db.commit()
        except Exception:
            db.rollback()
            raise


def claim_job(db, lease: timedelta = timedelta(minutes=15), kinds: tuple[str, ...] | None = None) -> IngestionJob | None:
    now = utcnow()
    query = select(IngestionJob).where(IngestionJob.status == "queued", IngestionJob.scheduled_for <= now)
    if kinds is not None:
        query = query.where(IngestionJob.kind.in_(kinds))
    job = db.execute(query.order_by(IngestionJob.priority.desc(), IngestionJob.scheduled_for, IngestionJob.created_at).with_for_update(skip_locked=True).limit(1)).scalar_one_or_none()
    if job:
        job.status, job.attempts, job.lease_until, job.updated_at = "running", job.attempts + 1, now + lease, now
    return job


def recover_stale_jobs(db, kinds: tuple[str, ...] | None = None) -> int:
    now = utcnow()
    query = select(IngestionJob).where(IngestionJob.status == "running", IngestionJob.lease_until < now)
    if kinds is not None:
        query = query.where(IngestionJob.kind.in_(kinds))
    rows = db.execute(query.with_for_update(skip_locked=True)).scalars()
    count = 0
    for job in rows:
        attempts = db.execute(select(JobAttempt).where(JobAttempt.job_id == job.id, JobAttempt.status == "running").with_for_update()).scalars()
        for attempt in attempts:
            attempt.status, attempt.finished_at = "abandoned", now
        job.status, job.progress, job.scheduled_for, job.error, job.lease_until = "queued", 0, now, "Recovered after worker lease expired.", None
        count += 1
    return count
