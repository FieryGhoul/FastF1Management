"""Production ASGI application backed by PostgreSQL and S3."""

from .postgres_main import app

__all__ = ["app"]
