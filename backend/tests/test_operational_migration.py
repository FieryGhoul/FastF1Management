import gzip
import hashlib
import os

import mongomock
import pytest
from argon2 import PasswordHasher
from bson import json_util
from sqlalchemy.orm import Session as DBSession

from app.database import AdminSession, AdminUser, Artifact, IngestionJob, LegacyOperationalRecord, S3Object, engine, init_database
from app.migrate_mongo import migrate_operational, migrate_unscoped_artifacts, require_current_schema

pytestmark = pytest.mark.skipif(not os.getenv("F1_TEST_POSTGRES"), reason="requires a disposable PostgreSQL database")


def test_archives_source_without_activating_old_sessions_or_jobs():
    require_current_schema()
    class Store:
        def __init__(self):
            self.objects = {}

        def put(self, db, *, namespace, data, content_type):
            checksum = hashlib.sha256(data).hexdigest()
            key = f"test/{namespace}/{checksum}"
            row = db.query(S3Object).filter_by(object_key=key).one_or_none()
            if not row:
                row = S3Object(bucket="test", object_key=key, sha256=checksum, byte_size=len(data), content_type=content_type)
                db.add(row)
                db.flush()
            self.objects[row.id] = data
            return row

    source = mongomock.MongoClient().race_data
    source.admin_users.insert_one({"_id": "old-admin", "username": "legacy-integration", "password_hash": PasswordHasher().hash("local-test-password"), "enabled": True})
    source.admin_sessions.insert_one({"_id": "old-session", "user_id": "old-admin", "csrf_token": "sensitive-value"})
    source.jobs.insert_one({"_id": "old-job", "kind": "session", "status": "running", "payload": {"secret": "do-not-index"}})
    store = Store()
    init_database()
    with DBSession(engine()) as db:
        try:
            for _ in range(2):
                counts = migrate_operational(db, source, store)
                assert counts["admin_users"] == counts["admin_sessions"] == counts["jobs"] == 1
            assert db.query(AdminUser).filter_by(username="legacy-integration").count() == 1
            assert db.query(AdminSession).count() == 0
            assert db.query(IngestionJob).filter_by(key="old-job").count() == 0
            archived = db.query(LegacyOperationalRecord).filter_by(collection="admin_sessions").one()
            assert "sensitive-value" not in str(archived.summary)
            assert json_util.loads(gzip.decompress(store.objects[archived.object_id]))["csrf_token"] == "sensitive-value"
            assert db.query(LegacyOperationalRecord).filter_by(collection="jobs").one().summary == {"kind": "session", "status": "running"}
            assert db.query(LegacyOperationalRecord).count() == 3
        finally:
            db.rollback()


def test_existing_administrator_is_not_overwritten():
    source = mongomock.MongoClient().race_data
    source.admin_users.insert_one({"_id": "source", "username": "legacy-conflict", "password_hash": PasswordHasher().hash("old-password-value"), "enabled": True})
    init_database()
    with DBSession(engine()) as db:
        try:
            original_hash = PasswordHasher().hash("new-password-value")
            db.add(AdminUser(username="legacy-conflict", password_hash=original_hash, enabled=True))
            db.flush()
            with pytest.raises(ValueError, match="conflicts"):
                migrate_operational(db, source, None)
            assert db.query(AdminUser).filter_by(username="legacy-conflict").one().password_hash == original_hash
        finally:
            db.rollback()


def test_unscoped_generated_artifacts_are_preserved_and_retry_safe():
    from app.verify_migration import verify_unscoped_artifacts
    class Store:
        def __init__(self):
            self.objects = {}

        def put(self, db, *, namespace, data, content_type):
            checksum = hashlib.sha256(data).hexdigest()
            key = f"test/{namespace}/{checksum}"
            row = db.query(S3Object).filter_by(object_key=key).one_or_none()
            if not row:
                row = S3Object(bucket="test", object_key=key, sha256=checksum, byte_size=len(data), content_type=content_type)
                db.add(row)
                db.flush()
            self.objects[row.id] = data
            return row

        def read(self, row):
            return self.objects[row.id]

    source = mongomock.MongoClient().race_data
    source.artifacts.insert_many([{"_id": "unscoped-one", "kind": "export", "data": b"binary data"}, {"_id": "unscoped-two", "kind": "report", "session_id": None, "payload": {"value": 1}}])
    store = Store()
    init_database()
    with DBSession(engine()) as db:
        try:
            assert migrate_unscoped_artifacts(db, source, store) == 2
            assert migrate_unscoped_artifacts(db, source, store) == 2
            row = db.get(Artifact, "unscoped-one")
            assert row.session_id is None and row.kind == "export"
            decoded = json_util.loads(gzip.decompress(store.objects[row.object_id]))
            assert decoded["data"] == b"binary data"
            assert db.query(Artifact).filter(Artifact.id.in_(("unscoped-one", "unscoped-two"))).count() == 2
            assert verify_unscoped_artifacts(db, source, store)["matched"] is True
            original = store.objects[row.object_id]
            store.objects[row.object_id] = b"corrupt"
            assert verify_unscoped_artifacts(db, source, store)["matched"] is False
            store.objects[row.object_id] = original
            db.add(Artifact(id="unscoped-three", kind="existing", payload={}))
            db.flush()
            source.artifacts.insert_one({"_id": "unscoped-three", "kind": "export"})
            with pytest.raises(ValueError, match="conflicts"):
                migrate_unscoped_artifacts(db, source, store)
        finally:
            db.rollback()
