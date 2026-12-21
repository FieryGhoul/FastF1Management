from types import SimpleNamespace

import pytest

from app import backup


def test_database_url_is_not_passed_in_argv_environment_is_separate():
    env = backup.database_env("postgresql+psycopg://operator:secret@db.internal:5433/race")
    assert env["PGHOST"] == "db.internal"
    assert env["PGPORT"] == "5433"
    assert env["PGDATABASE"] == "race"
    assert env["PGPASSWORD"] == "secret"
    with pytest.raises(ValueError):
        backup.database_env("sqlite:///local.db")


def test_restore_rejects_source_database_and_non_backup_keys(monkeypatch):
    monkeypatch.setattr(backup, "ObjectStore", lambda: SimpleNamespace(prefix="private"))
    monkeypatch.setattr(backup, "get_settings", lambda: SimpleNamespace(database_url="postgresql://user:pass@db:5432/race"))
    with pytest.raises(ValueError, match="backup prefix"):
        backup.restore("telemetry/other", "postgresql://user:pass@db/empty")
    with pytest.raises(ValueError, match="must differ"):
        backup.restore("private/backups/postgres/example.dump", "postgresql://user:pass@db/race")
