# MongoDB inventory from repository code

This is a static code inventory, not a statement about an inaccessible
production database. Run `python -m app.migrate_mongo --dry-run` with a
read-only source URI to enumerate the actual collection names and counts;
unexpected non-empty collections and currently unmapped operational data are
reported. Full migration refuses to run while those items remain unresolved.

| Collection | Existing consumers and dependent API behavior | Current migration handling |
| --- | --- | --- |
| seasons | Scheduler, archive audit, `/seasons` | PostgreSQL `seasons` |
| events | Calendar, live, event detail, circuit history, scheduler | PostgreSQL `events` |
| sessions | Event/session availability, live, maps, scheduler, archive | PostgreSQL `sessions` |
| drivers | Driver directory/details, telemetry roster, ingestion | PostgreSQL `drivers` |
| constructors | Team directory/details, ingestion | PostgreSQL `constructors` |
| circuits | Circuit directory/details/maps, event linking, admin editor | PostgreSQL `circuits` |
| standings | Driver/team standings, archive/backfill | PostgreSQL `standings` |
| results | Session results and driver roster, audit | PostgreSQL `session_records` |
| laps | Lap views, telemetry selection and coverage, audit | PostgreSQL `session_records` |
| strategies | Session strategy, audit | PostgreSQL `session_records` |
| weather_samples | Session weather, audit | PostgreSQL `session_records` |
| race_control_messages | Session race control, audit | PostgreSQL `session_records` |
| telemetry_laps | Session telemetry/driver roster, retention, archive audit | Private object storage plus PostgreSQL `artifacts` and `s3_objects` |
| artifacts | Session datasets and generated views, audit | Session artifacts copied to PostgreSQL; artifacts without a session are not yet migrated |
| dataset_status | Availability, freshness, scheduler and archive views | Known season/event/session subjects copied; other subject forms are not yet migrated |
| jobs | Public job polling, admin jobs/retry, worker, scheduler, websocket | Not yet migrated; non-empty collection blocks full migration |
| sync_controls | Archive/backfill coordination, admin archive status | Not yet migrated; non-empty collection blocks full migration |
| backfill_failures | Historical loaders, admin archive status, audit | Not yet migrated; non-empty collection blocks full migration |
| admin_users | Admin login and account bootstrap | Not yet migrated; non-empty collection blocks full migration |
| admin_sessions | Admin login/session/CSRF/logout | Not yet migrated; non-empty collection blocks full migration |

Query behavior is distributed across `backend/app/main.py`, `ingestion.py`,
`worker.py`, `scheduler.py`, `security.py`, `backfill.py`,
`timing_backfill.py`, `audit_archive.py`, and the telemetry/circuit helpers.
The static inventory does not prove that production has no extra collections,
indexes, document variants, external consumers, or credentials embedded in
data. The dry run reads collection counts and identifiers needed to detect
orphaned records; it does not mutate the source.
