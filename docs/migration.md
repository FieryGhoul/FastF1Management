# MongoDB to PostgreSQL/S3 migration

The migration command is a work in progress and is not ready for production:
it does not yet migrate or verify every collection. Do not use it for cutover.
It is intentionally credential-free in source control. Set
`MONGO_SOURCE_URL` as a read-only source URI and `DATABASE_URL` outside Git.
Set normal AWS credentials and `S3_BUCKET` when copying telemetry.

For a new, empty PostgreSQL database, initialize the versioned schema with
`python -m alembic upgrade head` from `backend`. The earlier experimental
`create_all` databases have no revision history; do not stamp or upgrade one
until its actual schema has been compared and a migration path prepared.

For local development only, `POSTGRES_READ_PREVIEW=true` switches the seasons,
calendar, event, live state, standings, driver, team, circuit, session availability, driver roster, session artifact and telemetry read endpoints to PostgreSQL/S3. The rest of the
application still requires MongoDB. Missing season data is queued in PostgreSQL;
the experimental season/session/track/telemetry worker can be started with
`python -m app.postgres_worker`; run `python -m app.postgres_scheduler` in a
separate process to enqueue current-season refreshes and operator-requested
archive runs. Do not enable this mode in production.

In the PostgreSQL preview, opening the telemetry tab for a completed 2018+
session requests a background import if none exists. This includes practice,
qualifying and sprint sessions; it stores the session's lap telemetry in S3,
so importing additional sessions increases object storage and request costs.
The scheduler does not automatically import non-race telemetry. The worker
requires the extracted lap identities to match the stored lap summaries before
publishing, and leaves earlier telemetry in place if publication fails. Real
non-race sessions still need production-data validation before cutover.

Workers using the same PostgreSQL database serialize imports with a database
advisory lock. The default `WORKER_MIN_JOB_INTERVAL_SECONDS=30` adds a pause
between completed or failed job attempts, including after restarts. This limits
job starts, not individual FastF1/Jolpica HTTP calls, and does not coordinate
other applications or workers using another database. It is not evidence of
compliance with an upstream rate limit; measure actual upstream calls and
respect the providers' published limits before production use. The previously
created local preview backlog remains paused and is not automatically removed.
On-demand page reads return the latest failed job instead of repeatedly creating
new work after its retries are exhausted; an administrator can retry it.
Season imports reject empty schedules and preserve existing standings and
rosters when their refresh is empty. Session imports reject an empty dataset
if records for that dataset already exist. These checks reduce accidental data
loss but cannot detect every plausible partial upstream response.
For 2018+ sessions, the worker also requires every core dataset to load and
requires nonempty results and laps before publication. A genuinely cancelled
or permanently unavailable session may therefore exhaust its retries and need
operator review. Full archive runs reimport older partial modern sessions rather
than treating unavailable status markers as proof of completion. The current
season scheduler also queues incomplete modern sessions, subject to its
existing queue cap and exhausted-job safeguards.

The experimental `uvicorn app.postgres_main:app` entry point uses PostgreSQL
without connecting to MongoDB and includes PostgreSQL admin authentication and
supported job operations. An authenticated operator can start a historical
season index or a full timing archive from Operations. Runs retain their current
year in PostgreSQL; the scheduler queues at most one new archive job and waits
until existing import jobs finish. Full runs include past session summaries,
race telemetry from 2018, and race track outlines where needed. Upcoming
sessions are skipped, unavailable datasets remain explicitly unavailable, and
a missing session time, missing circuit link or exhausted job stops the run for
operator review. Pause stops new archive jobs but does not cancel jobs already
queued or running. To continue, resolve and retry any failed job, then start the
run again; already imported datasets are reused. Progress represents completed
years, not a claim that upstream or source data is complete. Independent
circuit catalog sync and full archive auditing remain incomplete. This workflow
has been tested with local fixtures only, not a real historical archive. After
running Alembic, a local test administrator can be initialized using
`ADMIN_USERNAME` and an `ADMIN_PASSWORD` of at least 12 characters, then
`python -m app.create_postgres_admin`. Never place those values in Git.

```powershell
cd backend
$env:MONGO_SOURCE_URL = 'mongodb+srv://readonly:...'
$env:DATABASE_URL = 'postgresql+psycopg://...'
python -m app.migrate_mongo --dry-run
python -m app.migrate_mongo --pilot-event 2025-1
python -m app.verify_migration --event 2025-1
python -m app.migrate_mongo --verified-event 2025-1 --include-operational
python -m app.verify_migration --reference
```

`--dry-run` inventories collection counts and identifier relationships. The current pilot attempts all sessions in one event,
its results/laps/strategy/weather/race-control rows and compressed telemetry
objects. It can be rerun: primary keys, natural unique constraints and
checksum-addressed S3 keys make the operation idempotent.

The dry run also flags non-empty operational and unknown collections, counts
unscoped artifacts, and reports status subjects the importer does not recognize. A full run is
blocked while unknown or unhandled data is present, because skipping it could lose data;
`--skip-s3` is restricted to pilot diagnostics. See the
[static collection and route inventory](mongodb-inventory.md). The inventory
has not yet been checked against production credentials or data.

For a full migration containing operational records, `--include-operational`
archives original BSON documents in private, server-side encrypted S3 objects
under `<S3_PREFIX>/legacy-operations/` and stores a limited non-secret index in
PostgreSQL. These archives can contain password hashes and CSRF tokens; restrict
access to migration and recovery operators and do not expose them through the
application. Compatible administrator accounts retain their password hashes;
conflicting existing accounts cause the transaction to fail. Existing sessions
are deliberately not activated and users must sign in again. Historical jobs,
backfill checkpoints and failures are retained as archives, not automatically
executed or displayed in the current admin UI. Their recovery and independent
verification are required before cutover. S3 uploads made before a database
transaction fails can remain as unreferenced objects.

Unscoped generated artifacts are copied as private S3 objects under
`<S3_PREFIX>/generated/unscoped/`, with references in PostgreSQL. After the
full run, use `python -m app.verify_migration --unscoped-artifacts` to compare
counts and source/object contents. These archived files are not yet exposed by
a new application download UI.

When `--skip-s3` is used for local diagnostics, available telemetry is marked
`awaiting_data` rather than falsely marked available. With S3 enabled, the
tool refuses to publish an available telemetry marker if its source objects
are absent or their driver/lap identities do not match the stored lap archive.

Before full migration, compare collection/row counts, sample checksums, all
public API responses for the selected weekend, and telemetry chart data. Keep
the old deployment intact and do not change DNS until the new service passes
these checks. Rollback means routing traffic back to the old deployment; no
Mongo data is modified by this command.

The verification command is read-only and exits nonzero on mismatches or an
incomplete weekend. A full migration requires `--verified-event` and repeats
this check against the current source and destination before making changes.
It requires the stored session IDs to match the source event schedule, a past
race with a classification, terminal statuses for the six core datasets, and
a terminal telemetry status for races since 2018. "Complete" is relative to
the source's recorded schedule; it does not prove the source itself contains
every upstream session or dataset. The check
compares event and session payloads, session record identities and values,
artifact payloads, status timestamps/checksums, and telemetry object contents
and counts. Run it against a quiescent or consistent source snapshot; changes
while it runs can produce misleading comparisons. This check does not verify
all operational collections, reference data, UI behavior, or upstream source
completeness and cannot by itself approve cutover.

After a full migration, `--reference` compares source and target seasons,
circuits, events, drivers, constructors, standings and reference-level dataset
statuses, including JSON payloads, indexed fields and unexpected target rows.
Run it with imports stopped and a consistent source snapshot. It does not
verify session records, operational archives, UI behavior or whether the
source itself is complete.
