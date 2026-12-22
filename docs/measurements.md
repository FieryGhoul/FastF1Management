# Measurement record

No production baseline or improvement has been measured yet. Do not use
performance claims or resume bullets until both old and new deployments have
been measured with the same dataset, environment, route mix and load.

The PostgreSQL API exposes `GET /api/v1/admin/metrics` to an
authenticated administrator. It reports p50/p95 latency and response bytes
for each route template, sample counts and HTTP 5xx counts. The measurements
are bounded to the latest 1,000 requests per route in each API process and reset
on restart; they are not cross-process or historical metrics. Route templates,
not query strings or raw URLs, are stored. Response bytes are ASGI body bytes,
before any downstream proxy compression; this is not the full browser page
transfer size. Metrics collection does not include WebSocket messages.

For a comparable baseline, record the deployment revision, test fixture and
race weekend, warm/cold cache state, load generator, concurrency, sample count,
p50/p95 API latency, browser network transfer size and timestamps. Measure
upstream calls per import separately using request instrumentation, not API
response counts. Record import freshness, failed-job recovery and restore time
with the actual test conditions. If any measurement is unavailable, mark it
`not measured` rather than substituting a forecast.

The PostgreSQL worker persists each attempt and exposes the most recent 100 at
`GET /api/v1/admin/jobs/{job_id}/attempts` to authenticated administrators.
The duration covers processing and publication, and the counters observe calls
to the Python requests HTTP adapter and `urllib.request.urlopen`, plus observed
4xx responses (including a separate 429 count), 5xx responses and exceptions. Requests served from requests-cache do
not reach its adapter. These are not exact counts of upstream network requests:
transport-level retries, other HTTP clients and unrelated calls in the worker
process can affect the result. No URLs or credentials are stored in the metrics.
Lease recovery marks an interrupted running attempt abandoned. A crash between
job completion and saving its attempt metrics can leave an attempt marked
running; missing metrics must not be interpreted as zero. This instrumentation
has not yet measured a production import.

On 2026-12-21, an isolated local PostgreSQL database imported the real 2023
season from a fresh temporary FastF1 cache. The completed attempt took 32.751
seconds and observed six requests adapter calls. A subsequent Bahrain race
attempt took 7.684 seconds and observed 18 adapter calls; neither attempt
recorded a 429 or 5xx response. The race attempt nevertheless logged failures
loading FastF1 timing, weather and race-control data, and incorrectly completed
with 20 result rows but those datasets unavailable. It is not a complete race
weekend or a verified migration. The counters do not cover every possible
transport retry or client, and these observations are not rate-limit guarantees.
The worker now rejects incomplete modern-session bundles for retry rather than
publishing them; this favors visible failure for legitimately unavailable data
until a reliable way to distinguish permanent absence is established. Replaying
the stored partial bundle through the updated validator rejected laps, strategy,
weather and race-control, without making another upstream request. A successful
full reimport has not yet been observed.

Two separate diagnostic requests from the local container on the same date
queried Bahrain race session information. The FastF1 primary timing source
returned HTTP 401 and its configured mirror returned HTTP 404. This explains
the missing session information in this environment, but does not establish
why access was denied or whether another environment will behave the same way.
Later worker attempts record observed HTTP error status counts, without URLs,
to assist diagnosis. Counts may include object-store calls as well as FastF1.
The shared 429 cooldown is covered by a local simulated response and database
test; no production rate-limit recovery time has been measured.

The PostgreSQL API reads the current driver portrait index from PostgreSQL;
the scheduler queues a refresh roughly every six hours and the worker fetches
it outside page requests. A failed refresh retains the previous index. The
effect on first-request latency has not yet been measured against a cold
portrait cache.

On 2026-12-21, a local PostgreSQL 16 synthetic comparison loaded 5,000 lap
metadata rows in one transaction and selected the fastest lap for one driver.
Both paths returned the same artifact. After two warm-up runs, 20 alternating
samples gave these local Python/SQL selection timings:

| Selection path | p50 | p95 |
| --- | ---: | ---: |
| Load every session artifact and select in Python | 79.366 ms | 103.384 ms |
| Filter and select one artifact in PostgreSQL | 3.696 ms | 4.589 ms |

The test excluded HTTP, S3 reads, telemetry decoding and browser rendering;
its synthetic fixture was rolled back. It is not a production or complete
race-page latency measurement. No new index was added for this change; test
real workloads and query plans before drawing capacity conclusions.
