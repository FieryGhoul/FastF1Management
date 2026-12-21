"""PostgreSQL custom-format backups to private object storage.

Restore is deliberately limited to a separately specified empty database.
Database passwords are passed to client utilities via environment, not argv.
"""
import argparse
import hashlib
import json
import os
import subprocess
import tempfile
import time
import uuid
from datetime import datetime, timezone
from pathlib import Path

import psycopg
from sqlalchemy.engine import make_url

from .config import get_settings
from .object_store import ObjectStore


def database_env(url: str) -> dict[str, str]:
    parsed = make_url(url)
    if parsed.get_backend_name() != "postgresql" or not parsed.database:
        raise ValueError("A PostgreSQL database URL with a database name is required")
    env = os.environ.copy()
    # Do not accidentally reuse libpq credentials from a different database.
    for key in ("PGHOST", "PGPORT", "PGUSER", "PGPASSWORD", "PGDATABASE", "PGSSLMODE", "PGSERVICE", "PGSERVICEFILE"):
        env.pop(key, None)
    for key, value in (("PGHOST", parsed.host), ("PGPORT", parsed.port), ("PGUSER", parsed.username), ("PGPASSWORD", parsed.password), ("PGDATABASE", parsed.database), ("PGSSLMODE", parsed.query.get("sslmode"))):
        if value is not None:
            env[key] = str(value)
    env["PGCONNECT_TIMEOUT"] = "10"
    return env


def file_sha256(path: Path) -> str:
    digest = hashlib.sha256()
    with path.open("rb") as source:
        for chunk in iter(lambda: source.read(1024 * 1024), b""):
            digest.update(chunk)
    return digest.hexdigest()


def backup() -> dict:
    started = time.monotonic()
    settings = get_settings()
    store = ObjectStore()
    key = f"{store.prefix}/backups/postgres/{datetime.now(timezone.utc):%Y/%m/%dT%H%M%SZ}-{uuid.uuid4().hex}.dump"
    with tempfile.TemporaryDirectory(prefix="f1-backup-") as tmp:
        path = Path(tmp) / "database.dump"
        subprocess.run(["pg_dump", "--format=custom", "--no-owner", "--no-acl", "--file", str(path)], env=database_env(settings.database_url), check=True)
        checksum = file_sha256(path)
        size = path.stat().st_size
        store.client.upload_file(str(path), store.bucket, key, ExtraArgs={"ServerSideEncryption": "AES256", "ContentType": "application/octet-stream", "Metadata": {"sha256": checksum}})
        head = store.client.head_object(Bucket=store.bucket, Key=key)
        if head.get("ContentLength") != size or head.get("Metadata", {}).get("sha256") != checksum:
            raise RuntimeError("Backup upload verification failed")
    return {"bucket": store.bucket, "key": key, "sha256": checksum, "bytes": size, "elapsed_seconds": round(time.monotonic() - started, 3)}


def restore(key: str, target_url: str) -> dict:
    started = time.monotonic()
    store = ObjectStore()
    if not key.startswith(f"{store.prefix}/backups/postgres/"):
        raise ValueError("Restore key must be within the configured PostgreSQL backup prefix")
    source = make_url(get_settings().database_url)
    target = make_url(target_url)
    if (source.host, source.port or 5432, source.database) == (target.host, target.port or 5432, target.database):
        raise ValueError("Restore target must differ from the application database")
    env = database_env(target_url)
    connection_args = {"host": env.get("PGHOST"), "port": env.get("PGPORT"), "user": env.get("PGUSER"), "password": env.get("PGPASSWORD"), "dbname": env["PGDATABASE"], "connect_timeout": 10}
    if env.get("PGSSLMODE"):
        connection_args["sslmode"] = env["PGSSLMODE"]
    with psycopg.connect(**{key: value for key, value in connection_args.items() if value is not None}) as connection:
        with connection.cursor() as cursor:
            cursor.execute("SELECT EXISTS (SELECT 1 FROM pg_class c JOIN pg_namespace n ON n.oid = c.relnamespace WHERE n.nspname NOT IN ('pg_catalog', 'information_schema') AND n.nspname NOT LIKE 'pg_toast%%' AND n.nspname NOT LIKE 'pg_temp_%%' AND c.relkind IN ('r','p','v','m','S','f'))")
            if cursor.fetchone()[0]:
                raise ValueError("Restore target is not empty")
    head = store.client.head_object(Bucket=store.bucket, Key=key)
    expected = head.get("Metadata", {}).get("sha256")
    if not expected or len(expected) != 64:
        raise ValueError("Backup is missing its SHA-256 metadata")
    with tempfile.TemporaryDirectory(prefix="f1-restore-") as tmp:
        path = Path(tmp) / "database.dump"
        store.client.download_file(store.bucket, key, str(path))
        if file_sha256(path) != expected or path.stat().st_size != head["ContentLength"]:
            raise ValueError("Backup checksum or size mismatch")
        subprocess.run(["pg_restore", "--no-owner", "--no-acl", "--exit-on-error", "--single-transaction", "--dbname", env["PGDATABASE"], str(path)], env=env, check=True)
    return {"bucket": store.bucket, "key": key, "sha256": expected, "elapsed_seconds": round(time.monotonic() - started, 3)}


def main():
    parser = argparse.ArgumentParser(description="Back up PostgreSQL to private S3 or restore into an empty database")
    sub = parser.add_subparsers(dest="command", required=True)
    sub.add_parser("backup")
    restore_parser = sub.add_parser("restore")
    restore_parser.add_argument("--key", required=True)
    args = parser.parse_args()
    if args.command == "backup":
        result = backup()
    else:
        target = os.getenv("RESTORE_DATABASE_URL")
        if not target:
            parser.error("RESTORE_DATABASE_URL must identify a separate empty database")
        result = restore(args.key, target)
    print(json.dumps(result))


if __name__ == "__main__":
    main()
