import mongomock
import pytest

from app import migrate_mongo
from app.migrate_mongo import inventory


def test_inventory_reports_unknown_and_unmapped_data_without_credentials():
    source = mongomock.MongoClient().race_data
    source.events.insert_one({"_id": "2025-1"})
    source.jobs.insert_one({"_id": "job-1"})
    source.extra_collection.insert_one({"_id": "extra-1"})
    source.artifacts.insert_one({"_id": "global", "kind": "export"})
    source.dataset_status.insert_one({"subject": "unexpected:scope", "dataset": "unknown"})
    source.laps.insert_one({"session_id": "missing-session", "LapNumber": 1})
    report = inventory(source)
    assert report["collections"]["events"] == 1
    assert report["unmapped_operational"] == {"jobs": 1}
    assert report["unknown_nonempty"] == {"extra_collection": 1}
    assert report["artifacts_without_session"] == 1
    assert report["unrecognized_status_subjects"] == 1
    assert report["orphaned_session_documents"] == {"laps": 1}


def test_full_migration_refuses_unmapped_operational_data(monkeypatch):
    client = mongomock.MongoClient()
    client.race_data.admin_users.insert_one({"username": "operator"})
    monkeypatch.setattr(migrate_mongo, "MongoClient", lambda *args, **kwargs: client)
    monkeypatch.setattr(migrate_mongo, "require_current_schema", lambda: pytest.fail("database must not be modified"))
    monkeypatch.setenv("MONGO_SOURCE_URL", "mongodb://unused")
    monkeypatch.setattr("sys.argv", ["migrate_mongo"])
    with pytest.raises(SystemExit, match="Full migration is blocked"):
        migrate_mongo.main()


def test_full_migration_refuses_skipping_objects(monkeypatch):
    client = mongomock.MongoClient()
    monkeypatch.setattr(migrate_mongo, "MongoClient", lambda *args, **kwargs: client)
    monkeypatch.setattr(migrate_mongo, "require_current_schema", lambda: pytest.fail("database must not be modified"))
    monkeypatch.setenv("MONGO_SOURCE_URL", "mongodb://unused")
    monkeypatch.setattr("sys.argv", ["migrate_mongo", "--skip-s3"])
    with pytest.raises(SystemExit, match="limited to pilot"):
        migrate_mongo.main()


def test_full_migration_requires_a_verified_weekend(monkeypatch):
    client = mongomock.MongoClient()
    monkeypatch.setattr(migrate_mongo, "MongoClient", lambda *args, **kwargs: client)
    monkeypatch.setattr(migrate_mongo, "require_current_schema", lambda: pytest.fail("database must not be modified"))
    monkeypatch.setenv("MONGO_SOURCE_URL", "mongodb://unused")
    monkeypatch.setattr("sys.argv", ["migrate_mongo"])
    with pytest.raises(SystemExit, match="requires --verified-event"):
        migrate_mongo.main()


def test_full_migration_refuses_incomplete_pilot_before_writing(monkeypatch):
    from contextlib import nullcontext
    from app import verify_migration
    client = mongomock.MongoClient()
    monkeypatch.setattr(migrate_mongo, "MongoClient", lambda *args, **kwargs: client)
    monkeypatch.setattr(migrate_mongo, "require_current_schema", lambda: None)
    monkeypatch.setattr(migrate_mongo, "ObjectStore", lambda: object())
    monkeypatch.setattr(migrate_mongo, "db_session", lambda: nullcontext(object()))
    monkeypatch.setattr(migrate_mongo, "migrate_reference", lambda *args: pytest.fail("full migration must not begin"))
    monkeypatch.setattr(verify_migration, "verify_weekend", lambda *args: {"matched": True, "complete_weekend": False})
    monkeypatch.setenv("MONGO_SOURCE_URL", "mongodb://unused")
    monkeypatch.setattr("sys.argv", ["migrate_mongo", "--verified-event", "2025-1"])
    with pytest.raises(SystemExit, match="pilot weekend did not pass"):
        migrate_mongo.main()
