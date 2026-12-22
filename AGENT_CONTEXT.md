# Agent context

## Project state

This repository is PostgreSQL/S3 only. The supported local entry point is
`docker-compose.yml`; there is no alternate datastore or migration path.
`backend/app/main.py` is the stable ASGI target and re-exports the PostgreSQL
application.

## Data flow

`postgres_scheduler.py` discovers work and places durable jobs in
`ingestion_jobs`. `postgres_worker.py` takes a PostgreSQL advisory lock before
calling FastF1, persists low-volume data through `postgres_ingestion.py`, and
stores compressed telemetry via `object_store.py`. `postgres_read.py` serves
only persisted data. `postgres_archive.py` advances a user-requested historical
run one durable job at a time.

An active archive is exclusive: `postgres_scheduler.py` pauses routine
current-season session and track discovery until the archive pauses, fails or
completes. This prevents a delayed upstream endpoint from starving a deliberate
backfill. It advances checkpoints every tenth of a second and bypasses the normal
worker refresh gap; `FastF1Adapter` still applies upstream pacing itself.

Compose includes an idempotent `admin-init` service. It creates the configured
administrator only if that username does not already exist; changing an
administrator password is an explicit operational task, not a Compose restart
side effect.

Modern FastF1 imports are preferred. If a load is unavailable or partial, the
worker uses the verified Jolpica dump through `jolpica_dump.py` for published
classifications, laps and pit stops, while FastF1-only datasets remain
explicitly unavailable. Historical data uses that dump directly.
Pre-2018 archive ingestion uses the durable Jolpica source for every scheduled
session. Its classification, lap and pit-stop coverage varies by session, so
those datasets are persisted only where published and otherwise remain
explicitly unavailable. Telemetry is race-only and 2018+ because of source
coverage and storage cost.

For 2023+, `stage_telemetry` uses OpenF1 car data instead of FastF1 because
the Formula 1 timing endpoint may expose laps while withholding car and
position streams. It derives a per-lap distance axis by integrating speed and
persists the source as `OpenF1`. That derived distance supports charts; it is
not GPS-quality track position and must not be used as a track map.

`circuit_layouts.py` indexes a source-attributed, consistent black-outline SVG
layout family into the circuit payload. It stores remote URLs only. The UI uses
`track_svg_url` rather than generic Wikipedia thumbnails, and falls back to a
neutral map placeholder where no verified matching layout exists.

The currently indexed delayed dump has lap rows beginning in 1994 and pit-stop
rows beginning in 2011. Treat these as dump-version observations, not product
guarantees: inspect dataset status rather than inferring availability from a
season alone.

`postgres_worker.py` calls `prepare_historical_dump()` before a pre-2018
session import. Do not remove this: otherwise the adapter falls back to the
paginated compatibility API and cannot provide the full historical dump data.

## Commands

```powershell
docker compose up --build -d
docker compose logs -f migrate api scheduler worker
docker compose down
```

For Python checks use `backend/requirements-test.txt`, then `pytest -q` from
`backend`. Integration tests requiring a real disposable PostgreSQL database
must be explicitly enabled with `F1_TEST_POSTGRES`.

## Important constraints

- Never put AWS credentials, database URLs, cookies or admin passwords in Git.
- The local object store is development-only. AWS uses a private, versioned S3
  bucket and a least-privilege credential mechanism.
- Do not claim a full historical archive exists without checking archive status
  and dataset states. Upstream timing may be delayed, unavailable or rate
  limited.
- Preserve the API’s honest availability states; do not fabricate live data.

## AWS readiness

Before provisioning, follow `docs/aws-lightsail.md`: cost gate, 2/4 GB memory
soak, private bucket, backup/restore rehearsal, secrets delivery and HTTPS.
The systemd backup templates assume the Compose service remains named `api`.
