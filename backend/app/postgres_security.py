"""PostgreSQL admin authentication for the staged application cutover."""
import hashlib
import secrets
from datetime import timedelta

from argon2 import PasswordHasher
from fastapi import APIRouter, Cookie, Depends, Header, HTTPException, Request, Response
from sqlalchemy import delete, select
from sqlalchemy.orm import Session as DBSession

from .config import get_settings
from .database import AdminSession, AdminUser, utcnow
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
