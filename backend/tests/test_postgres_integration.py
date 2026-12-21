"""Integration checks against an explicitly supplied disposable PostgreSQL database."""
import os
from datetime import timedelta

import pytest
from sqlalchemy import delete

from app.database import IngestionJob, JobAttempt, claim_job, db_session, init_database, queue_job, recover_stale_jobs, utcnow
from app.migrate_mongo import migrate_reference, migrate_sessions
from app.database import Artifact, DatasetStatus, SessionRecord, Standing
import mongomock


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
            db.add(JobAttempt(job_id=job.id, attempt=1, status="running"))
        with db_session() as db:
            assert recover_stale_jobs(db) >= 1
        with db_session() as db:
            job = claim_job(db)
            assert job is not None and job.key == key
            assert job.attempts == 2 and job.lease_until > utcnow()
            assert db.query(JobAttempt).filter_by(job_id=job.id).one().status == "abandoned"
    finally:
        with db_session() as db:
            db.execute(delete(IngestionJob).where(IngestionJob.key == key))


def test_migration_retries_preserve_session_records():
    from app.verify_migration import verify_reference, verify_weekend
    init_database()
    source = mongomock.MongoClient().race_data
    source.seasons.insert_one({"_id": 2098, "year": 2098})
    source.circuits.insert_one({"_id": "integration-circuit", "name": "Test"})
    source.drivers.insert_one({"_id": "2098:test", "season": 2098, "driverId": "test"})
    source.constructors.insert_one({"_id": "2098:team", "season": 2098, "constructorId": "team"})
    source.events.insert_one({"_id": "2098-1", "id": "2098-1", "season": 2098, "round": 1, "name": "Test", "circuit_slug": "integration-circuit", "event_date": "2098-03-01T14:00:00Z"})
    source.sessions.insert_one({"_id": "2098-1-R", "event_id": "2098-1", "season": 2098, "round": 1, "code": "R", "starts_at": "2098-03-01T14:00:00+00:00"})
    source.sessions.insert_one({"_id": "2098-1-Q", "event_id": "2098-1", "season": 2098, "round": 1, "code": "Q"})
    source.standings.insert_one({"_id": "2098:latest:drivers", "season": 2098, "round": None, "kind": "drivers", "data": [{"position": 1}]})
    source.artifacts.insert_one({"_id": "test:2098-1-R:summary", "session_id": "2098-1-R", "kind": "summary", "payload": {"data": {"name": "Race"}}})
    source.dataset_status.insert_one({"subject": "2098-1-R", "dataset": "summary", "availability": "available", "source": "test", "last_synced_at": utcnow()})
    source.dataset_status.insert_one({"subject": "2098-1-R", "dataset": "telemetry", "availability": "available", "source": "test", "last_synced_at": utcnow()})
    source.dataset_status.insert_one({"subject": "2098", "dataset": "calendar", "availability": "available", "source": "test", "last_synced_at": utcnow()})
    source.race_control_messages.insert_many([
        {"_id": "message-a", "session_id": "2098-1-R", "Time": "00:01", "Message": "One"},
        {"_id": "message-b", "session_id": "2098-1-R", "Time": "00:01", "Message": "Two"},
    ])
    # Roll back the entire fixture so this test never changes retained data.
    from app.database import engine
    from sqlalchemy.orm import Session as DBSession
    with DBSession(engine()) as db:
        try:
            for _ in range(2):
                migrate_reference(db, source)
                counts = migrate_sessions(db, source, None, None, "2098-1")
                assert counts["sessions"] == 2
            assert db.query(SessionRecord).filter_by(session_id="2098-1-R").count() == 2
            assert db.query(Standing).filter_by(season=2098).one().payload["data"][0]["position"] == 1
            assert db.query(Artifact).filter_by(session_id="2098-1-R").one().payload["payload"]["data"]["name"] == "Race"
            assert db.query(DatasetStatus).filter_by(subject="2098-1-R", dataset="summary").one().availability == "available"
            assert db.query(DatasetStatus).filter_by(subject="2098-1-R", dataset="telemetry").one().availability == "awaiting_data"
            assert db.query(DatasetStatus).filter_by(subject="2098", dataset="calendar").one().availability == "available"
            from app.database import Event
            assert db.get(Event, "2098-1").starts_at.year == 2098
            report = verify_reference(db, source)
            ids = {"2098", "integration-circuit", "2098-1", "2098:test", "2098:team", "2098:latest:drivers", "2098:calendar"}
            assert not [m for m in report["mismatches"] if m["identity"] in ids]
            event_row = db.get(Event, "2098-1")
            event_row.name = "tampered"
            db.flush()
            assert any(m["identity"] == "2098-1" and m["reason"] == "indexed columns differ" for m in verify_reference(db, source)["mismatches"])
            event_row.name = "Test"
            db.flush()
            with pytest.raises(ValueError, match="Telemetry coverage is incomplete"):
                migrate_sessions(db, source, object(), "2098-1-R")
            report = verify_weekend(db, source, None, "2098-1")
            assert report["matched"] is False
            assert any(item["dataset"] == "telemetry" for item in report["mismatches"])
            source.dataset_status.update_one({"subject": "2098-1-R", "dataset": "telemetry"}, {"$set": {"availability": "awaiting_data"}})
            assert verify_weekend(db, source, None, "2098-1")["matched"] is True
            record = db.query(SessionRecord).filter_by(session_id="2098-1-R").first()
            record.payload = {**record.payload, "Message": "tampered"}
            db.flush()
            assert verify_weekend(db, source, None, "2098-1")["matched"] is False
            with pytest.raises(ValueError, match="matched no sessions"):
                migrate_sessions(db, source, None, None, "missing")
        finally:
            db.rollback()


def test_weekend_completeness_requires_terminal_datasets_and_race_results():
    from sqlalchemy.orm import Session as DBSession
    from app.database import engine
    from app.verify_migration import verify_weekend

    source = mongomock.MongoClient(tz_aware=True).race_data
    source.seasons.insert_one({"_id": 2021, "year": 2021})
    source.events.insert_one({"_id": "2021-88", "id": "2021-88", "season": 2021, "round": 88, "name": "Test", "sessions": [{"id": "2021-88-R", "code": "R"}]})
    source.sessions.insert_one({"_id": "2021-88-R", "event_id": "2021-88", "season": 2021, "round": 88, "code": "R", "starts_at": "2021-01-01T12:00:00Z"})
    source.results.insert_one({"_id": "r1", "session_id": "2021-88-R", "Position": 1})
    for dataset in ("summary", "results", "laps", "strategy", "weather", "race-control", "telemetry"):
        source.dataset_status.insert_one({"subject": "2021-88-R", "dataset": dataset, "availability": "available" if dataset in {"summary", "results"} else "unavailable", "source": "test", "last_synced_at": utcnow()})
    init_database()
    with DBSession(engine()) as db:
        try:
            migrate_reference(db, source)
            migrate_sessions(db, source, None, None, "2021-88")
            report = verify_weekend(db, source, None, "2021-88")
            assert report["matched"] is True and report["complete_weekend"] is True
            source.results.delete_many({})
            report = verify_weekend(db, source, None, "2021-88")
            assert report["complete_weekend"] is False
            assert any("classification" in issue for issue in report["completeness_issues"])
        finally:
            db.rollback()


def test_postgres_read_routes_use_imported_records(monkeypatch):
    import gzip
    from bson import json_util
    from fastapi import FastAPI
    from fastapi.testclient import TestClient
    from sqlalchemy.orm import Session as DBSession
    from app.database import S3Object, engine
    from app import postgres_read
    from app.postgres_read import get_postgres, router
    from app.contracts import artifact_key

    init_database()
    source = mongomock.MongoClient().race_data
    source.seasons.insert_one({"_id": 2020, "year": 2020})
    source.circuits.insert_one({"_id": "preview-track", "slug": "preview-track", "name": "Preview Track", "map_data": {"points": [{"X": 1, "Y": 2}]}})
    source.events.insert_one({"_id": "2020-99", "id": "2020-99", "season": 2020, "round": 99, "name": "Test Grand Prix", "circuit_slug": "preview-track", "sessions": []})
    source.drivers.insert_one({"_id": "2020:preview", "season": 2020, "driverId": "preview", "driverCode": "TST"})
    source.constructors.insert_one({"_id": "2020:team", "season": 2020, "constructorId": "team", "constructorName": "Test Team"})
    source.sessions.insert_one({"_id": "2020-99-R", "event_id": "2020-99", "season": 2020, "round": 99, "code": "R", "name": "Race"})
    source.results.insert_one({"_id": "result-1", "session_id": "2020-99-R", "Abbreviation": "TST", "FullName": "Test Driver", "Position": 1})
    source.laps.insert_one({"_id": "lap-1", "session_id": "2020-99-R", "Driver": "TST", "LapNumber": 1, "LapTime": 90000})
    source.artifacts.insert_one({"_id": artifact_key("2020-99-R", "results", {}), "session_id": "2020-99-R", "kind": "results", "payload": {"availability": "available", "data": [{"Position": 1}]}})
    source.dataset_status.insert_one({"subject": "2020-99-R", "dataset": "results", "availability": "available", "source": "test", "last_synced_at": utcnow()})
    source.standings.insert_one({"_id": "2020:latest:drivers", "season": 2020, "round": None, "kind": "drivers", "data": [{"position": 1}]})
    with DBSession(engine()) as db:
        try:
            migrate_reference(db, source)
            migrate_sessions(db, source, None, "2020-99-R")
            telemetry_data = gzip.compress(json_util.dumps({"driver": "TST", "lap": 2, "lap_time": 90000, "points": [{"Time": i, "Distance": i, "Speed": 100} for i in range(1600)]}).encode(), mtime=0)
            class FakeStore:
                seen = []
                def read(self, row):
                    self.seen.append(row.id)
                    return telemetry_data
            monkeypatch.setattr(postgres_read, "ObjectStore", FakeStore)
            obj = S3Object(id="test-object", bucket="test", object_key="test-object", sha256="0" * 64, byte_size=len(telemetry_data), content_type="application/gzip")
            db.add(obj)
            db.add_all([S3Object(id=f"test-object-{suffix}", bucket="test", object_key=f"test-object-{suffix}", sha256="0" * 64, byte_size=len(telemetry_data), content_type="application/gzip") for suffix in ("slower", "invalid", "other")])
            db.flush()
            db.add(Artifact(id="test-telemetry", session_id="2020-99-R", kind="telemetry-lap", object_id=obj.id, payload={"driver": "TST", "lap": 2, "lap_time": 90000}))
            db.add_all([
                Artifact(id="test-telemetry-slower", session_id="2020-99-R", kind="telemetry-lap", object_id="test-object-slower", payload={"driver": "TST", "lap": 1, "lap_time": 95000}),
                Artifact(id="test-telemetry-invalid", session_id="2020-99-R", kind="telemetry-lap", object_id="test-object-invalid", payload={"driver": "TST", "lap": 3, "lap_time": "invalid"}),
                Artifact(id="test-telemetry-other", session_id="2020-99-R", kind="telemetry-lap", object_id="test-object-other", payload={"driver": "OTH", "lap": 1, "lap_time": None}),
            ])
            db.add(DatasetStatus(id="test-telemetry-status", subject="2020-99-R", dataset="telemetry", availability="available", source="test", last_synced_at=utcnow()))
            db.flush()
            app = FastAPI()
            app.include_router(router)
            app.dependency_overrides[get_postgres] = lambda: db
            with TestClient(app) as client:
                assert 2020 in client.get("/api/v1/seasons").json()["synced"]
                live = client.get("/api/v1/live").json()
                assert live["source"] == "PostgreSQL" and live["honest_live"] is True
                assert client.get("/api/v1/calendar/2020").json()["data"][0]["name"] == "Test Grand Prix"
                assert client.get("/api/v1/events/2020/99").json()["data"]["id"] == "2020-99"
                assert client.get("/api/v1/events/2020/98").status_code == 404
                assert client.get("/api/v1/standings/2020/drivers").json()["data"] == [{"position": 1}]
                assert client.get("/api/v1/standings/2020/drivers?round=1").json()["availability"] == "awaiting_data"
                queued = client.get("/api/v1/calendar/1999").json()
                assert queued["status"] == "queued"
                assert client.get("/api/v1/calendar/1999").json()["job_id"] == queued["job_id"]
                assert client.get(f"/api/v1/jobs/{queued['job_id']}").json()["status"] == "queued"
                assert client.get("/api/v1/drivers?season=2020").json()["data"][0]["driverRole"] == "race"
                assert client.get("/api/v1/drivers/preview?season=2020").json()["data"]["driverCode"] == "TST"
                assert client.get("/api/v1/constructors/team?season=2020").json()["data"]["constructorName"] == "Test Team"
                assert "map_data" not in client.get("/api/v1/circuits").json()["data"][0]
                assert client.get("/api/v1/circuits/preview-track").json()["data"]["event_count"] == 1
                assert client.get("/api/v1/circuits/preview-track/map").json()["data"]["points"][0]["X"] == 1
                assert client.get("/api/v1/sessions/2020-99-R/results").json()["data"] == [{"Position": 1}]
                assert client.get("/api/v1/sessions/2020-99-R/summary").json()["data"]["name"] == "Race"
                available = client.get("/api/v1/sessions/2020-99-R/availability").json()["data"]
                assert {"Results", "Laps", "Telemetry", "Track"}.issubset(set(available["tabs"]))
                roster = client.get("/api/v1/sessions/2020-99-R/drivers").json()["data"]
                test_driver = next(row for row in roster if row["code"] == "TST")
                assert test_driver["full_name"] == "Test Driver" and test_driver["telemetry_available"] and test_driver["is_default"]
                telemetry = client.get("/api/v1/sessions/2020-99-R/telemetry?drivers=TST&laps=2&channels=Speed").json()
                assert telemetry["availability"] == "available"
                assert telemetry["data"]["traces"][0]["returned_point_count"] == 800
                assert telemetry["data"]["traces"][0]["points"][0]["Speed"] == 100
                assert client.get("/api/v1/sessions/2020-99-R/telemetry?drivers=tst&laps=fastest").json()["availability"] == "available"
                assert client.get("/api/v1/sessions/2020-99-R/telemetry?drivers=TST&laps=3").json()["availability"] == "available"
                assert client.get("/api/v1/sessions/2020-99-R/telemetry?drivers=TST&laps=5").json()["availability"] == "unavailable"
                assert client.get("/api/v1/sessions/2020-99-R/telemetry").json()["availability"] == "available"
                assert FakeStore.seen == ["test-object", "test-object", "test-object-invalid", "test-object"]
                comparison = client.get("/api/v1/sessions/2020-99-R/telemetry?drivers=TST,OTH&laps=fastest").json()
                assert [trace["driver"] for trace in comparison["data"]["traces"]] == ["TST", "OTH"]
                assert FakeStore.seen[-2:] == ["test-object", "test-object-other"]
                assert client.get("/api/v1/sessions/2020-99-R/telemetry?laps=0").status_code == 422
                status = db.query(DatasetStatus).filter_by(subject="2020-99-R", dataset="results").one()
                status.availability = "awaiting_data"
                db.flush()
                assert client.get("/api/v1/sessions/2020-99-R/results").json()["data"] == []
        finally:
            db.rollback()


def test_season_worker_publishes_data_and_completes_job(monkeypatch):
    from app.database import Circuit, Constructor, Driver, Event, S3Object, Season, Session, Standing
    from app.postgres_worker import process_next

    class Adapter:
        def schedule(self, year):
            return [{"id": f"{year}-1", "round": 1, "name": "Worker Test Grand Prix", "country": "Testland", "location": "Worker Test", "sessions": [{"id": f"{year}-1-R", "code": "R", "starts_at": "2002-01-01T12:00:00Z"}, {"id": f"{year}-1-Q", "code": "Q", "starts_at": "2002-01-01T10:00:00Z"}]}]
        def circuits(self, year):
            return [{"circuitId": "worker-test-circuit", "circuitName": "Worker Test Circuit", "country": "Testland", "locality": "Worker Test"}]
        def drivers(self, year):
            return [{"driverId": "worker-test", "driverCode": "TST"}]
        def constructors(self, year):
            return [{"constructorId": "worker-test", "constructorName": "Test"}]
        def standings(self, year, kind):
            return [{"position": 1}]
        def session_bundle(self, session_id):
            return {kind: {"availability": "available", "source": "test", "data": ({"name": "Race"} if kind == "summary" else [{"DriverId": "worker-test", "LapNumber": 1}] if kind == "laps" else [{"Position": 1}] if kind == "results" else [])} for kind in ("summary", "results", "laps", "strategy", "weather", "race-control")}
        def iter_session_telemetry_laps(self, session_id):
            yield {"driver": "TST", "lap": 1, "lap_time": 90000, "car_points": [{"Time": 0, "Speed": 200}], "position_points": [{"Time": 0, "Distance": 0}]}
        def session_artifact(self, session_id, kind, options):
            assert kind == "track"
            return {"availability": "available", "source": "test", "data": {"points": [{"X": 3, "Y": 4}]}}

    year = 2199
    key = "integration-test:season-worker"
    init_database()
    with db_session() as db:
        first = queue_job(db, "season", key, {"season": year}, priority=100000)
        second = queue_job(db, "season", key, {"season": year}, priority=100001)
        assert first.id == second.id and second.priority == 100001
    try:
        assert process_next(Adapter()) is True
        with db_session() as db:
            job = db.query(IngestionJob).filter_by(key=key).one()
            assert job.status == "completed" and job.attempts == 1
            attempt = db.query(JobAttempt).filter_by(job_id=job.id).one()
            assert attempt.status == "completed" and attempt.metrics["requests_adapter_calls"] == 0
            assert db.get(Season, year).payload["event_count"] == 1
            assert db.get(Session, f"{year}-1-R").event_id == f"{year}-1"
            assert db.get(Event, f"{year}-1").circuit_id == "worker-test-circuit"
            circuit = db.get(Circuit, "worker-test-circuit")
            circuit.payload = {**circuit.payload, "map_data": {"points": [{"X": 1}]}, "length_km": 4.2}
            assert db.query(DatasetStatus).filter_by(subject=str(year), dataset="calendar").one().availability == "available"
        with db_session() as db:
            queue_job(db, "season", key, {"season": year}, priority=100000)
        assert process_next(Adapter()) is True
        with db_session() as db:
            assert db.get(Circuit, "worker-test-circuit").payload["length_km"] == 4.2
            assert db.get(Circuit, "worker-test-circuit").payload["map_data"]["points"][0]["X"] == 1
        session_id = f"{year}-1-R"
        with db_session() as db:
            queue_job(db, "track", f"track:{session_id}", {"session_id": session_id}, priority=100000)
        assert process_next(Adapter()) is True
        with db_session() as db:
            assert db.get(Circuit, "worker-test-circuit").payload["map_data"]["points"][0]["X"] == 3
        for _ in range(2):
            with db_session() as db:
                queue_job(db, "session", f"session:{session_id}", {"session_id": session_id}, priority=100000)
            assert process_next(Adapter()) is True
        with db_session() as db:
            assert db.query(SessionRecord).filter_by(session_id=session_id, kind="lap").count() == 1
            assert db.query(SessionRecord).filter_by(session_id=session_id, kind="lap").one().payload["Driver"] == "TST"
        class FailedAdapter(Adapter):
            def session_bundle(self, session_id):
                import requests
                requests.get("https://example.invalid/session", timeout=1)
                result = super().session_bundle(session_id)
                result["laps"] = {"availability": "unavailable", "source": "test", "data": []}
                return result
        with db_session() as db:
            queue_job(db, "session", f"session:{session_id}", {"session_id": session_id}, priority=100000)
        import requests
        def unauthorized(*args, **kwargs):
            response = requests.Response()
            response.status_code = 401
            response._content = b""
            return response
        with monkeypatch.context() as patcher:
            patcher.setattr(requests.adapters.HTTPAdapter, "send", unauthorized)
            assert process_next(FailedAdapter()) is True
        with db_session() as db:
            retry = db.query(IngestionJob).filter_by(key=f"session:{session_id}", status="queued").one()
            assert "401: 1" in retry.error
            assert db.query(JobAttempt).filter_by(job_id=retry.id).one().metrics["http_error_statuses"] == {"401": 1}
            assert db.query(SessionRecord).filter_by(session_id=session_id, kind="lap").count() == 1
            assert db.query(DatasetStatus).filter_by(subject=session_id, dataset="laps").one().availability == "available"
            retry.scheduled_for = utcnow()
        class CoreUnavailableAdapter(Adapter):
            def session_bundle(self, session_id):
                result = super().session_bundle(session_id)
                result["results"] = {"availability": "unavailable", "source": "test", "data": []}
                return result
        assert process_next(CoreUnavailableAdapter()) is True
        with db_session() as db:
            retry = db.query(IngestionJob).filter_by(key=f"session:{session_id}", status="queued").one()
            assert retry.attempts == 2 and "Core session data is unavailable" in retry.error
            assert [a.status for a in db.query(JobAttempt).filter_by(job_id=retry.id).order_by(JobAttempt.started_at).all()] == ["failed", "failed"]
            assert db.query(DatasetStatus).filter_by(subject=session_id, dataset="results").one().availability == "available"
        moto_server = pytest.importorskip("moto.server")
        import boto3
        import gzip
        from bson import json_util
        from app.config import get_settings
        from app.object_store import ObjectStore
        from app.serialization import telemetry_points
        server = moto_server.ThreadedMotoServer(ip_address="127.0.0.1", port=0, verbose=False)
        server.start()
        try:
            host, port = server.get_host_and_port()
            monkeypatch.setenv("S3_ENDPOINT_URL", f"http://{host}:{port}")
            monkeypatch.setenv("S3_REGION", "us-east-1")
            monkeypatch.setenv("S3_BUCKET", "f1-integration-test")
            monkeypatch.setenv("AWS_ACCESS_KEY_ID", "test")
            monkeypatch.setenv("AWS_SECRET_ACCESS_KEY", "test")
            get_settings.cache_clear()
            boto3.client("s3", endpoint_url=f"http://{host}:{port}", region_name="us-east-1").create_bucket(Bucket="f1-integration-test")
            for _ in range(2):
                with db_session() as db:
                    queue_job(db, "telemetry", f"telemetry:{session_id}", {"session_id": session_id}, priority=100001)
                assert process_next(Adapter()) is True
            with db_session() as db:
                row = db.query(Artifact).filter_by(session_id=session_id, kind="telemetry-lap").one()
                document = json_util.loads(gzip.decompress(ObjectStore().read(db.get(S3Object, row.object_id))))
                assert telemetry_points(document, "car")[0]["Speed"] == 200
                assert db.query(DatasetStatus).filter_by(subject=session_id, dataset="telemetry").one().availability == "available"
            from fastapi.testclient import TestClient
            from app.postgres_main import app
            qualifying_id = f"{year}-1-Q"
            with db_session() as db:
                queue_job(db, "session", f"session:{qualifying_id}", {"session_id": qualifying_id}, priority=100001)
            assert process_next(Adapter())
            with TestClient(app) as client:
                assert "Telemetry" in client.get(f"/api/v1/sessions/{qualifying_id}/availability").json()["data"]["tabs"]
                response = client.get(f"/api/v1/sessions/{qualifying_id}/telemetry?drivers=TST").json()
                assert response["status"] == "queued"
            assert process_next(Adapter())
            with TestClient(app) as client:
                result = client.get(f"/api/v1/sessions/{qualifying_id}/telemetry?drivers=TST").json()
                assert result["availability"] == "available"
                assert result["data"]["traces"][0]["points"][0]["Speed"] == 200
        finally:
            server.stop()
            get_settings.cache_clear()
    finally:
        with db_session() as db:
            db.execute(delete(IngestionJob).where(IngestionJob.key == key))
            db.execute(delete(IngestionJob).where(IngestionJob.key == f"session:{year}-1-R"))
            db.execute(delete(IngestionJob).where(IngestionJob.key == f"telemetry:{year}-1-R"))
            db.execute(delete(IngestionJob).where(IngestionJob.key == f"track:{year}-1-R"))
            db.execute(delete(IngestionJob).where(IngestionJob.key.in_((f"session:{year}-1-Q", f"telemetry:{year}-1-Q"))))
            db.execute(delete(DatasetStatus).where(DatasetStatus.subject == str(year)))
            db.execute(delete(DatasetStatus).where(DatasetStatus.subject == f"{year}-1-R"))
            db.execute(delete(DatasetStatus).where(DatasetStatus.subject == f"{year}-1-Q"))
            db.execute(delete(SessionRecord).where(SessionRecord.session_id == f"{year}-1-R"))
            db.execute(delete(SessionRecord).where(SessionRecord.session_id == f"{year}-1-Q"))
            db.execute(delete(Artifact).where(Artifact.session_id == f"{year}-1-R"))
            db.execute(delete(Artifact).where(Artifact.session_id == f"{year}-1-Q"))
            db.execute(delete(S3Object).where(S3Object.object_key.like(f"race-data/telemetry/{year}-1-R/%")))
            db.execute(delete(S3Object).where(S3Object.object_key.like(f"race-data/telemetry/{year}-1-Q/%")))
            for model in (Session, Event, Driver, Constructor, Standing):
                db.execute(delete(model).where(model.season == year))
            db.execute(delete(Season).where(Season.year == year))
            db.execute(delete(Circuit).where(Circuit.id == "worker-test-circuit"))


def test_scheduler_waits_for_session_and_deduplicates_jobs():
    from datetime import datetime, timezone
    from sqlalchemy.orm import Session as DBSession
    from app.database import Event, Season, Session, engine
    from app.postgres_scheduler import schedule_once

    now = datetime(2197, 4, 1, 12, tzinfo=timezone.utc)
    init_database()
    with DBSession(engine()) as db:
        try:
            db.add(Season(year=2197, payload={}))
            db.flush()
            db.add(Event(id="2197-1", season=2197, round_number=1, name="Test", payload={}))
            db.flush()
            db.add_all([
                Session(id="2197-1-R", event_id="2197-1", season=2197, round_number=1, code="R", starts_at=now - timedelta(hours=5), payload={}),
                Session(id="2197-1-Q", event_id="2197-1", season=2197, round_number=1, code="Q", starts_at=now + timedelta(hours=1), payload={}),
            ])
            db.add_all([Session(id=f"2197-1-T{index}", event_id="2197-1", season=2197, round_number=1, code=f"T{index}", starts_at=now - timedelta(hours=6 + index), payload={}) for index in range(10)])
            db.flush()
            schedule_once(db, now)
            schedule_once(db, now)
            assert db.query(IngestionJob).filter_by(key="session:2197-1-R").count() == 1
            assert db.query(IngestionJob).filter_by(key="session:2197-1-Q").count() == 0
            assert db.query(IngestionJob).filter_by(key="season:2197").count() == 1
            assert db.query(IngestionJob).filter_by(key="portraits:current", status="queued").count() == 1
            assert db.query(IngestionJob).filter_by(kind="session", status="queued").count() == 5
        finally:
            db.rollback()


def test_empty_refresh_does_not_replace_previous_season_or_results():
    from sqlalchemy.orm import Session as DBSession
    from app.database import engine
    from app.postgres_ingestion import persist_season, persist_session

    year, session_id = 2196, "2196-1-R"
    bundle = {
        "events": [{"id": "2196-1", "round": 1, "name": "Test", "sessions": [{"id": session_id, "code": "R"}]}],
        "drivers": [{"driverId": "test"}], "constructors": [{"constructorId": "test"}], "circuits": [],
        "drivers_standings": [{"position": 1}], "constructors_standings": [{"position": 1}],
    }
    datasets = {kind: {"availability": "available", "source": "test", "data": ({"name": "Race"} if kind == "summary" else [{"Position": 1}] if kind == "results" else [])} for kind in ("summary", "results", "laps", "strategy", "weather", "race-control")}
    init_database()
    with DBSession(engine()) as db:
        try:
            persist_season(db, year, bundle)
            persist_session(db, session_id, datasets)
            db.flush()
            for invalid in ({**bundle, "events": []}, {**bundle, "drivers": []}, {**bundle, "drivers_standings": []}):
                with pytest.raises(ValueError):
                    with db.begin_nested():
                        persist_season(db, year, invalid)
            empty_results = {**datasets, "results": {**datasets["results"], "data": []}}
            with pytest.raises(ValueError, match="existing results"):
                with db.begin_nested():
                    persist_session(db, session_id, empty_results)
            assert db.query(SessionRecord).filter_by(session_id=session_id, kind="result").count() == 1
            assert db.get(Standing, f"{year}:latest:drivers").payload["data"] == [{"position": 1}]
        finally:
            db.rollback()


def test_scheduler_requeues_old_partial_modern_session():
    from datetime import datetime, timezone
    from sqlalchemy.orm import Session as DBSession
    from app.database import Event, Season, Session, engine
    from app.postgres_scheduler import schedule_once

    now = datetime(2191, 4, 10, 12, tzinfo=timezone.utc)
    init_database()
    with DBSession(engine()) as db:
        try:
            db.execute(delete(IngestionJob))
            db.add(Season(year=2191, payload={}))
            db.flush()
            db.add(Event(id="2191-1", season=2191, round_number=1, name="Test", payload={}))
            db.flush()
            db.add(Session(id="2191-1-R", event_id="2191-1", season=2191, round_number=1, code="R", starts_at=now - timedelta(days=3), payload={}))
            db.add(DatasetStatus(id="2191-1-R:summary", subject="2191-1-R", dataset="summary", availability="available", source="test", last_synced_at=now - timedelta(days=3)))
            db.add(DatasetStatus(id="2191-1-R:laps", subject="2191-1-R", dataset="laps", availability="unavailable", source="test", last_synced_at=now - timedelta(days=3)))
            db.flush()
            schedule_once(db, now)
            assert db.query(IngestionJob).filter_by(key="session:2191-1-R", status="queued").count() == 1
        finally:
            db.rollback()


def test_on_demand_reads_do_not_recreate_exhausted_jobs():
    from sqlalchemy.orm import Session as DBSession
    from app.database import engine
    from app.postgres_read import queue_on_demand

    init_database()
    with DBSession(engine()) as db:
        try:
            failed = IngestionJob(kind="session", key="integration-test:exhausted", payload={}, status="failed", attempts=3)
            db.add(failed)
            db.flush()
            for _ in range(3):
                assert queue_on_demand(db, "session", failed.key, {}, priority=100).id == failed.id
            assert db.query(IngestionJob).filter_by(key=failed.key).count() == 1
            failed.status = "queued"
            db.flush()
            assert queue_on_demand(db, "session", failed.key, {}, priority=200).priority == 200
        finally:
            db.rollback()


def test_archive_scheduler_checkpoints_and_stops_on_failure():
    from sqlalchemy.orm import Session as DBSession
    from app.database import ArchiveRun, engine
    from app.postgres_archive import advance_archive
    from app.postgres_ingestion import persist_season

    init_database()
    with DBSession(engine()) as db:
        try:
            db.execute(delete(ArchiveRun))
            db.execute(delete(IngestionJob))
            run = ArchiveRun(start_year=2193, end_year=2194, current_year=2193, include_telemetry=False, status="running", phase="season")
            db.add(run)
            db.flush()
            assert advance_archive(db)
            db.flush()
            job = db.query(IngestionJob).filter_by(key="season:2193").one()
            assert not advance_archive(db)  # waits rather than duplicating the job
            job.status = "completed"
            bundle = {"events": [{"id": "2193-1", "round": 1, "name": "Test", "sessions": []}], "drivers": [], "constructors": [], "circuits": [], "drivers_standings": [], "constructors_standings": []}
            persist_season(db, 2193, bundle)
            db.flush()
            assert not advance_archive(db)
            assert run.current_year == 2194 and run.status == "running"
            assert advance_archive(db)
            db.flush()
            second = db.query(IngestionJob).filter_by(key="season:2194").one()
            second.status = "failed"
            db.flush()
            assert not advance_archive(db)
            assert run.status == "failed" and "season:2194" in run.error
            assert db.query(IngestionJob).filter_by(key="season:2194").count() == 1
        finally:
            db.rollback()


def test_full_archive_schedules_session_telemetry_and_track_in_order():
    from sqlalchemy.orm import Session as DBSession
    from app.database import ArchiveRun, Circuit, Event, engine
    from app.postgres_archive import CORE, advance_archive
    from app.postgres_ingestion import persist_season

    init_database()
    with DBSession(engine()) as db:
        try:
            db.execute(delete(ArchiveRun))
            db.execute(delete(IngestionJob))
            bundle = {"events": [{"id": "2192-1", "round": 1, "name": "Test", "sessions": [{"id": "2192-1-R", "code": "R", "starts_at": "2020-01-01T00:00:00Z"}]}], "drivers": [], "constructors": [], "circuits": [], "drivers_standings": [], "constructors_standings": []}
            persist_season(db, 2192, bundle)
            db.add(Circuit(id="archive-test", name="Test", payload={}))
            db.flush()
            db.get(Event, "2192-1").circuit_id = "archive-test"
            run = ArchiveRun(start_year=2192, end_year=2192, current_year=2192, include_telemetry=True, status="running", phase="season")
            db.add_all([run, IngestionJob(kind="session", key="session:2192-1-R", payload={"session_id": "2192-1-R"}, status="completed")])
            db.flush()
            assert advance_archive(db)
            db.flush()
            assert db.query(IngestionJob).filter_by(key="session:2192-1-R").count() == 2
            job = db.query(IngestionJob).filter_by(key="session:2192-1-R", status="queued").one()
            job.status = "completed"
            for dataset in CORE:
                db.add(DatasetStatus(id=f"2192-1-R:{dataset}", subject="2192-1-R", dataset=dataset, availability="available", source="test"))
            for kind in ("result", "lap"):
                db.add(SessionRecord(id=f"2192-1-R:{kind}:1", session_id="2192-1-R", kind=kind, identity="1", payload={}))
            db.flush()
            assert advance_archive(db)
            db.flush()
            db.query(IngestionJob).filter_by(key="telemetry:2192-1-R").one().status = "completed"
            db.add(DatasetStatus(id="2192-1-R:telemetry", subject="2192-1-R", dataset="telemetry", availability="unavailable", source="test"))
            db.flush()
            assert advance_archive(db)
            db.flush()
            db.query(IngestionJob).filter_by(key="track:2192-1-R").one().status = "completed"
            db.get(Circuit, "archive-test").payload = {"map_data": {"points": [{"X": 1}]}}
            db.flush()
            assert not advance_archive(db)
            assert run.status == "completed"
        finally:
            db.rollback()


def test_portraits_import_serves_stored_data_and_preserves_it_on_failure(monkeypatch):
    from fastapi.testclient import TestClient
    from app.database import Artifact
    from app.postgres_main import app
    from app.postgres_worker import process_next

    key = "integration-test:portraits"
    artifact_id = "current:driver-portraits"
    init_database()
    with db_session() as db:
        existing = db.get(Artifact, artifact_id)
        old = (existing.kind, existing.payload, existing.updated_at) if existing else None
        queue_job(db, "portraits", key, {}, priority=1000000)
    try:
        rows = [{"full_name": "Test Driver", "image_url": "https://example.test/image.webp", "season": 2020}]
        monkeypatch.setattr("app.postgres_worker.get_official_driver_portraits", lambda **kwargs: rows)
        assert process_next(object())
        with TestClient(app) as client:
            assert client.get("/api/v1/driver-portraits/current").json()["data"] == rows
        with db_session() as db:
            queue_job(db, "portraits", key, {}, priority=1000000)
        def fail(**kwargs):
            raise RuntimeError("upstream unavailable")
        monkeypatch.setattr("app.postgres_worker.get_official_driver_portraits", fail)
        assert process_next(object())
        with TestClient(app) as client:
            assert client.get("/api/v1/driver-portraits/current").json()["data"] == rows
        with db_session() as db:
            assert db.query(IngestionJob).filter_by(key=key, status="queued").count() == 1
    finally:
        with db_session() as db:
            db.execute(delete(IngestionJob).where(IngestionJob.key == key))
            artifact = db.get(Artifact, artifact_id)
            if old:
                artifact.kind, artifact.payload, artifact.updated_at = old
            elif artifact:
                db.delete(artifact)


def test_worker_lock_and_cooldown_prevent_concurrent_or_rapid_imports():
    from sqlalchemy import text
    from app.database import engine
    from app.postgres_worker import WORKER_LOCK_ID, process_next

    init_database()
    queued_key, completed_key = "test:serialized-queued", "test:serialized-completed"
    with db_session() as db:
        db.add(IngestionJob(kind="season", key=queued_key, payload={"season": 2020}, priority=100001))
        db.add(IngestionJob(kind="season", key=completed_key, payload={"season": 2020}, status="completed", attempts=1, updated_at=utcnow()))
    try:
        with engine().connect() as connection:
            assert connection.execute(text("SELECT pg_try_advisory_lock(:key)"), {"key": WORKER_LOCK_ID}).scalar_one()
            connection.commit()
            try:
                assert process_next(object()) is False
            finally:
                connection.execute(text("SELECT pg_advisory_unlock(:key)"), {"key": WORKER_LOCK_ID})
                connection.commit()
        assert process_next(object(), min_interval_seconds=60) is False
        with db_session() as db:
            assert db.query(IngestionJob).filter_by(key=queued_key).one().attempts == 0
    finally:
        with db_session() as db:
            db.execute(delete(IngestionJob).where(IngestionJob.key.in_((queued_key, completed_key))))


def test_postgres_admin_authentication_and_csrf():
    from fastapi import FastAPI
    from fastapi.testclient import TestClient
    from sqlalchemy.orm import Session as DBSession
    from app.database import AdminSession, engine
    from app.postgres_read import get_postgres
    from app.postgres_security import create_admin, login_attempts, router

    init_database()
    with DBSession(engine()) as db:
        try:
            create_admin(db, "integration-admin", "a-strong-local-password")
            app = FastAPI()
            app.include_router(router)
            app.dependency_overrides[get_postgres] = lambda: db
            login_attempts.clear()
            with TestClient(app) as client:
                assert client.get("/api/v1/admin/me").status_code == 401
                assert client.get("/api/v1/admin/jobs/no-such-job/attempts").status_code == 401
                assert client.post("/api/v1/admin/login", json={"username": "integration-admin", "password": "incorrect"}).status_code == 401
                login = client.post("/api/v1/admin/login", json={"username": "integration-admin", "password": "a-strong-local-password"})
                assert login.status_code == 200 and "HttpOnly" in login.headers["set-cookie"]
                assert client.get("/api/v1/admin/me").json()["username"] == "integration-admin"
                assert "per-process" in client.get("/api/v1/admin/metrics").json()["scope"]
                assert client.post("/api/v1/admin/sync", json={"kind": "season", "season": 2020}).status_code == 403
                token = login.json()["csrf_token"]
                queued = client.post("/api/v1/admin/sync", headers={"X-CSRF-Token": token}, json={"kind": "season", "season": 2020})
                assert queued.status_code == 200
                assert client.get("/api/v1/admin/jobs").json()["data"][0]["id"] == queued.json()["job_id"]
                assert client.get(f"/api/v1/admin/jobs/{queued.json()['job_id']}/attempts").json() == {"data": []}
                assert client.get("/api/v1/admin/jobs/no-such-job/attempts").status_code == 404
                assert client.get("/api/v1/admin/archive").json()["phase"] == "idle"
                started = client.post("/api/v1/admin/sync", headers={"X-CSRF-Token": token}, json={"kind": "backfill", "start": 2000, "end": 2001, "include_telemetry": False})
                assert started.status_code == 200
                assert client.get("/api/v1/admin/archive").json()["active"] is True
                assert client.post("/api/v1/admin/sync", headers={"X-CSRF-Token": token}, json={"kind": "backfill", "start": 2000, "end": 2001}).status_code == 409
                assert client.post("/api/v1/admin/archive/pause").status_code == 403
                assert client.post("/api/v1/admin/archive/pause", headers={"X-CSRF-Token": token}).json()["status"] == "paused"
                assert client.get("/api/v1/admin/archive").json()["active"] is False
                assert client.post("/api/v1/admin/sync", headers={"X-CSRF-Token": token}, json={"kind": "backfill"}).status_code == 422
                assert client.post("/api/v1/admin/logout").status_code == 403
                assert client.post("/api/v1/admin/logout", headers={"X-CSRF-Token": login.json()["csrf_token"]}).status_code == 200
                db.flush()
                assert db.query(AdminSession).count() == 0
                assert client.get("/api/v1/admin/me").status_code == 401
        finally:
            db.rollback()
            login_attempts.clear()


def test_postgres_api_starts_without_mongodb():
    from fastapi.testclient import TestClient
    from app.postgres_main import app
    from app.metrics import metrics
    with TestClient(app) as client:
        assert client.get("/api/v1/health").json()["status"] == "ok"
        assert client.get("/api/v1/ready").json()["database"] == "postgresql"
        assert client.get("/api/v1/admin/metrics").status_code == 401
        assert metrics.snapshot()["routes"]["GET /api/v1/health"]["samples"] >= 1
