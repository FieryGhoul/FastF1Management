# Measurement record

No production baseline or improvement has been measured yet. Do not use
performance claims or resume bullets until both old and new deployments have
been measured with the same dataset, environment, route mix and load.

The experimental PostgreSQL API exposes `GET /api/v1/admin/metrics` to an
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
