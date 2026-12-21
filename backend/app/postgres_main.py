"""Experimental PostgreSQL-only API entry point; not production ready."""
import asyncio
from datetime import datetime, timezone

from fastapi import FastAPI, HTTPException, WebSocket, WebSocketDisconnect
from fastapi.middleware.cors import CORSMiddleware
from sqlalchemy import func, select, text

from .config import get_settings
from .database import Artifact, IngestionJob, db_session
from .metrics import RequestMetricsMiddleware
from .postgres_read import router as read_router
from .postgres_security import router as admin_router

settings = get_settings()
app = FastAPI(title=settings.app_name, version="3.0-preview", docs_url="/api/docs")
app.add_middleware(CORSMiddleware, allow_origins=settings.frontend_origins, allow_credentials=True, allow_methods=["GET", "POST", "PUT", "DELETE"], allow_headers=["Content-Type", "X-CSRF-Token"])
app.add_middleware(RequestMetricsMiddleware)
app.include_router(read_router)
app.include_router(admin_router)


@app.get("/api/v1/health")
def health():
    return {"status": "ok", "service": settings.app_name, "time": datetime.now(timezone.utc).isoformat()}


@app.get("/api/v1/ready")
def ready():
    try:
        with db_session() as db:
            db.execute(text("SELECT 1"))
    except Exception as exc:
        raise HTTPException(503, "PostgreSQL is unavailable") from exc
    return {"status": "ready", "database": "postgresql"}


@app.get("/api/v1/driver-portraits/current")
def driver_portraits():
    with db_session() as db:
        artifact = db.get(Artifact, "current:driver-portraits")
        rows = artifact.payload.get("data", []) if artifact else []
        updated_at = artifact.updated_at if artifact else None
    return {"data": rows, "availability": "available" if rows else "awaiting_data", "unavailable_reason": None if rows else "Official driver portraits have not been imported yet.", "source": "Formula 1", "updated_at": updated_at}


@app.websocket("/api/v1/updates")
async def updates(websocket: WebSocket):
    await websocket.accept()
    previous = None
    initialized = False
    try:
        while True:
            with db_session() as db:
                latest = db.scalar(select(func.max(IngestionJob.updated_at)).where(IngestionJob.status == "completed"))
            if initialized and latest is not None and (previous is None or latest > previous):
                await websocket.send_json({"event": "sync.completed"})
            previous = latest
            initialized = True
            try:
                message = await asyncio.wait_for(websocket.receive(), timeout=5)
                if message["type"] == "websocket.disconnect":
                    return
            except TimeoutError:
                pass
    except WebSocketDisconnect:
        return
