# Race Data

Formula 1 schedule, results, timing, circuit and telemetry application built
with React, FastAPI, PostgreSQL, S3-compatible object storage and FastF1.

## Architecture

```text
FastF1 + OpenF1 + Jolpica historical dump
              |
 scheduler -> PostgreSQL job queue -> worker -> PostgreSQL metadata
                                           -> private S3 telemetry objects

React -> FastAPI read API -> PostgreSQL / S3
```

The API never calls upstream sources in a browser request. The scheduler queues
work, the worker serializes expensive FastF1 loads with a PostgreSQL advisory
lock, and the API serves only published data. Large telemetry streams are gzip
objects in S3; PostgreSQL stores their checksums, schema versions and lookup
metadata.

## Local start

Copy `.env.example` to `.env`, replace `POSTGRES_PASSWORD` and the admin
password, then run:

```powershell
docker compose up --build -d
```

Open `http://localhost:8080`; API documentation is at
`http://localhost:8000/api/docs`; pgAdmin is at `http://localhost:5050`. The normal stack includes PostgreSQL, a local
S3-compatible development store, migrations, API, scheduler, worker and web
application. The local object store is only for development; use an AWS S3
bucket before deployment.

pgAdmin is bound to `127.0.0.1`, so it is accessible only on this computer.
Sign in with `PGADMIN_EMAIL` and `PGADMIN_PASSWORD`, then register a server
with host `postgres`, port `5432`, maintenance database `race_data`, username
`race`, and the value of `POSTGRES_PASSWORD`. Browse the `public` schema to
inspect imported records; telemetry payloads are indexed in `artifacts` and
their compressed bytes are held in the local S3-compatible object store.

On a fresh database, Compose creates the configured administrator once. The
default local password exists only to make first boot usable; set a unique
password in `.env` before exposing the application anywhere.

To watch initialization:

```powershell
docker compose logs -f migrate api scheduler worker
```

The scheduler imports the current season automatically. Sign in through the
Operations page and start a bounded archive run to import older seasons. A run
is checkpointed in PostgreSQL and resumes after restarts. While it is active,
routine current-season session discovery pauses so that unavailable upstream
sessions cannot starve the requested archive; archive checkpoints poll every
tenth of a second while normal scheduling remains at one minute. Use telemetry only
for 2018+ race sessions: it is much larger than metadata.

## Data sources and completeness

- FastF1 provides modern schedules, session results, laps, weather, race
  control, track geometry and race telemetry where published.
- OpenF1 supplies the on-demand car-telemetry fallback for 2023 onward when
  FastF1's protected timing stream is unavailable. The worker integrates
  sampled speed within each lap to provide the charts' distance axis; responses
  identify OpenF1 as their source.
- Circuit pages use one consistent black-outline SVG track-layout family. A
  circuit without a verified matching layout keeps the neutral map placeholder
  instead of showing a generic logo or an incorrect circuit.
- The verified Jolpica CSV dump supplies historical session classifications
  when FastF1 has no data. Lap and pit-stop rows are stored where that delayed
  dump publishes them; unavailable coverage remains explicit in dataset status.
- If a modern FastF1 load is unavailable or partial, the worker falls back to
  the same verified dump for its published classifications, laps and pit stops.
  FastF1-only weather, race-control and track data remain explicitly
  unavailable until their preferred source can be reached. Telemetry has the
  OpenF1 fallback for 2023 onward; 2018-2022 remains dependent on FastF1.
- Pre-2018 archive runs import every scheduled session from the dump. Coverage
  differs by session and era; unavailable source data stays explicit.
- The app marks every dataset as `available`, `awaiting_data` or `unavailable`;
  it never manufactures live timing or missing telemetry.

Upstream access can fail or publish data late. Failed jobs retry twice with
exponential delay. HTTP 429 results create a shared cooldown. Inspect failed
jobs before retrying rather than treating an incomplete FastF1 response as
complete data.

The worker automatically downloads and indexes the Jolpica dump before the
first pre-2018 session job. The verified ZIP and SQLite index live beside the
FastF1 cache, so they survive normal Compose restarts.

## Verification

```powershell
cd backend
python -m venv .venv
.\.venv\Scripts\Activate.ps1
pip install -r requirements-test.txt
pytest -q

cd ..\frontend
npm ci
npm run lint
npm run build

cd ..
docker compose config
```

## Pre-AWS handoff

Read [the AWS runbook](docs/aws-lightsail.md),
[the measurement record](docs/measurements.md), and
[the agent context](AGENT_CONTEXT.md). Do not provision AWS resources until
the local stack has passed the capacity and backup/restore gates in the runbook.
