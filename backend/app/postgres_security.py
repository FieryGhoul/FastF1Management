"""PostgreSQL admin authentication for the staged application cutover."""
import hashlib
import secrets
from datetime import timedelta
from pathlib import Path

from argon2 import PasswordHasher
from fastapi import APIRouter, Cookie, Depends, Header, HTTPException, Request, Response
from sqlalchemy import delete, func, select
from sqlalchemy.orm import Session as DBSession

from .config import get_settings
from .database import AdminSession, AdminUser, Artifact, Circuit, DatasetStatus, IngestionJob, JobAttempt, Season, queue_job, utcnow
from .metrics import metrics
from .postgres_read import get_postgres

COOKIE_NAME = "race_admin_session"
hasher = PasswordHasher()
router = APIRouter(prefix="/api/v1/admin")
login_attempts = {}


def digest(value: str) -> str:
    return hashlib.sha256(value.encode()).hexdigest()


def create_admin(db, username: str, password: str):
    if not username or len(password) < 12 or password == "change-me":
        raise ValueError("Provide an administrator username and a password of at least 12 characters")
    if db.scalar(select(AdminUser).where(AdminUser.username == username)):
        raise ValueError("Administrator already exists")
    user = AdminUser(username=username, password_hash=hasher.hash(password), enabled=True)
    db.add(user)
    db.flush()
    return user


def active_session(raw: str | None = Cookie(None, alias=COOKIE_NAME), db: DBSession = Depends(get_postgres)):
    if not raw:
        raise HTTPException(401, "Admin authentication required")
    session = db.get(AdminSession, digest(raw))
    if not session or session.expires_at <= utcnow():
        raise HTTPException(401, "Session expired")
    user = db.get(AdminUser, session.user_id)
    if not user or not user.enabled:
        raise HTTPException(401, "Admin account disabled")
    return session, user


def require_csrf(auth=Depends(active_session), csrf: str | None = Header(None, alias="X-CSRF-Token")):
    if not csrf or not secrets.compare_digest(auth[0].csrf_hash, digest(csrf)):
        raise HTTPException(403, "Invalid CSRF token")
    return auth


@router.post("/login")
def login(request: Request, response: Response, credentials: dict, db: DBSession = Depends(get_postgres)):
    now = utcnow()
    address = request.client.host if request.client else "unknown"
    cutoff = now - timedelta(minutes=15)
    # Limit the map to recent failures so abandoned IPs do not accumulate.
    for key in list(login_attempts):
        login_attempts[key] = [attempt for attempt in login_attempts[key] if attempt > cutoff]
        if not login_attempts[key]:
            del login_attempts[key]
    attempts = login_attempts.get(address, [])
    if len(attempts) >= 5:
        raise HTTPException(429, "Too many login attempts. Try again later.")
    user = db.scalar(select(AdminUser).where(AdminUser.username == str(credentials.get("username", "")), AdminUser.enabled.is_(True)))
    try:
        valid = user is not None and hasher.verify(user.password_hash, str(credentials.get("password", "")))
    except Exception:
        valid = False
    if not valid:
        login_attempts.setdefault(address, []).append(now)
        raise HTTPException(401, "Invalid credentials")
    login_attempts.pop(address, None)
    raw, csrf = secrets.token_urlsafe(32), secrets.token_urlsafe(24)
    settings = get_settings()
    db.execute(delete(AdminSession).where(AdminSession.expires_at <= now))
    db.add(AdminSession(id=digest(raw), user_id=user.id, csrf_hash=digest(csrf), expires_at=now + timedelta(days=settings.session_days)))
    response.set_cookie(COOKIE_NAME, raw, httponly=True, secure=settings.cookie_secure, samesite="lax", max_age=settings.session_days * 86400, path="/")
    return {"authenticated": True, "username": user.username, "csrf_token": csrf}


@router.get("/me")
def me(auth=Depends(active_session)):
    return {"authenticated": True, "username": auth[1].username}


@router.post("/logout")
def logout(response: Response, auth=Depends(require_csrf), db: DBSession = Depends(get_postgres)):
    db.delete(auth[0])
    response.delete_cookie(COOKIE_NAME, path="/")
    return {"authenticated": False}


@router.post("/sync")
def sync(payload: dict, auth=Depends(require_csrf), db: DBSession = Depends(get_postgres)):
    kind = payload.get("kind", "season")
    if kind == "season":
        try:
            season = int(payload["season"])
        except (KeyError, TypeError, ValueError):
            raise HTTPException(422, "A valid season is required")
        if not 1950 <= season <= utcnow().year + 1:
            raise HTTPException(422, "Season is outside the supported range")
        subject = str(season)
        job_payload = {"season": season}
    elif kind in {"session", "telemetry", "track"}:
        subject = str(payload.get("session_id") or "")
        if not subject or len(subject) > 96:
            raise HTTPException(422, "A session ID is required")
        job_payload = {"session_id": subject}
    else:
        raise HTTPException(422, "This job type is not yet supported by the PostgreSQL worker")
    job = queue_job(db, kind, f"{kind}:{subject}", job_payload, priority=100)
    return {"job_id": job.id, "status": job.status}


@router.post("/jobs/{job_id}/retry")
def retry_job(job_id: str, auth=Depends(require_csrf), db: DBSession = Depends(get_postgres)):
    job = db.get(IngestionJob, job_id, with_for_update=True)
    if not job:
        raise HTTPException(404, "Job not found")
    if job.status != "failed":
        raise HTTPException(409, "Only failed jobs can be retried")
    active = db.scalar(select(IngestionJob.id).where(IngestionJob.key == job.key, IngestionJob.status.in_(("queued", "running"))))
    if active:
        raise HTTPException(409, "An active job already exists for this item")
    job.status, job.progress, job.attempts, job.error, job.scheduled_for, job.lease_until, job.updated_at = "queued", 0, 0, None, utcnow(), None, utcnow()
    return {"job_id": job.id, "status": job.status}


@router.get("/jobs")
def jobs(auth=Depends(active_session), db: DBSession = Depends(get_postgres)):
    rows = db.scalars(select(IngestionJob).order_by(IngestionJob.created_at.desc()).limit(50))
    return {"data": [{"id": row.id, "kind": row.kind, "key": row.key, "status": row.status, "progress": row.progress, "error": row.error, "attempts": row.attempts, "updated_at": row.updated_at} for row in rows]}


@router.get("/metrics")
def request_metrics(auth=Depends(active_session)):
    return metrics.snapshot()


@router.get("/jobs/{job_id}/attempts")
def job_attempts(job_id: str, auth=Depends(active_session), db: DBSession = Depends(get_postgres)):
    if not db.get(IngestionJob, job_id):
        raise HTTPException(404, "Job not found")
    rows = db.scalars(select(JobAttempt).where(JobAttempt.job_id == job_id).order_by(JobAttempt.started_at.desc()).limit(100))
    return {"data": [{"id": row.id, "attempt": row.attempt, "status": row.status, "started_at": row.started_at, "finished_at": row.finished_at, "metrics": row.metrics} for row in rows]}


@router.get("/cache")
def cache(auth=Depends(active_session)):
    path = Path(get_settings().fastf1_cache)
    size = sum(item.stat().st_size for item in path.rglob("*") if item.is_file()) if path.exists() else 0
    return {"path": str(path.resolve()), "size_bytes": size}


@router.get("/archive")
def archive(auth=Depends(active_session), db: DBSession = Depends(get_postgres)):
    count = lambda query: db.scalar(query) or 0
    return {
        "active": False, "phase": "not_supported", "subject": None, "position": 0, "total": 0, "failures": 0,
        "timing": {"active": False, "phase": "not_supported", "subject": None, "position": 0, "total": 0, "counts": {}, "failures": 0, "recent_sessions_per_hour": None, "estimated_seconds_remaining": None, "rate_sample_size": 0},
        "coverage": {
            "seasons": count(select(func.count()).select_from(Season)),
            "circuits": count(select(func.count()).select_from(Circuit)),
            "maps": count(select(func.count()).select_from(Circuit).where(Circuit.payload["map_data"].astext.is_not(None))),
            "telemetry_sessions": count(select(func.count()).select_from(DatasetStatus).where(DatasetStatus.dataset == "telemetry", DatasetStatus.availability == "available")),
            "telemetry_laps": count(select(func.count()).select_from(Artifact).where(Artifact.kind == "telemetry-lap", Artifact.object_id.is_not(None))),
            "raw_stream_laps": None, "outdated_telemetry_laps": None,
        },
    }


@router.put("/circuits/{slug}")
def update_circuit(slug: str, payload: dict, auth=Depends(require_csrf), db: DBSession = Depends(get_postgres)):
    row = db.get(Circuit, slug, with_for_update=True)
    if row is None:
        raise HTTPException(404, "Circuit not found")
    fields = ("length_km", "race_laps", "lap_record", "first_grand_prix", "circuit_type", "locality", "source_url", "source_attribution")
    row.payload = {**row.payload, **{key: payload[key] for key in fields if key in payload}}
    row.updated_at = utcnow()
    return {"data": row.payload}
