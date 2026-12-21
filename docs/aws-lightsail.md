# AWS deployment runbook

This application is designed for one Lightsail Linux instance in `ap-south-1`
with PostgreSQL, FastAPI worker/scheduler, Nginx and a persistent FastF1 cache
on the instance disk. S3 stores telemetry, artifacts and encrypted backups.

## Pre-provisioning gate

Do not create resources until the AWS Billing console records: account plan,
credit balance, credit expiry, eligible services, Mumbai availability and a
current Pricing Calculator estimate. Record every item as credit-covered,
always-free, or billable. The 2 GB instance is only approved after the local
memory soak described below; otherwise use 4 GB and update the cost worksheet.

## Resource list

1. Lightsail Linux instance and attached static IP.
2. One private S3 bucket with Block Public Access enabled and versioning enabled.
3. One instance IAM role restricted to the bucket prefix `race-data/*` for
   `GetObject`, `PutObject`, `ListBucket` (prefix condition) and no deletes.
4. A DNS record and Let’s Encrypt certificate. Domain registration is optional
   and must be priced separately.

Do not create RDS, NAT Gateway, CloudFront, a load balancer, Redis or a managed
queue for the initial deployment.

## Host hardening

- Allow inbound 80/443; restrict SSH to the operator address or Lightsail SSH.
- Bind PostgreSQL to loopback/private Docker networking only; never expose 5432.
- Run containers as non-root, use a secrets-only `.env` readable by the deploy
  account, and rotate the administrator password before launch.
- Nginx terminates HTTPS and proxies `/api`; S3 objects remain private and are
  read by the API or short-lived presigned links only.

## Backup and recovery

The experimental backup utility uses PostgreSQL 16 `pg_dump` in custom format,
uploads to `<S3_PREFIX>/backups/postgres/` with S3 SSE-S3 encryption, and stores
a SHA-256 digest in object metadata. It creates a temporary local dump, which
is removed after upload; ensure the host disk is protected and has enough free
space. The application image contains PostgreSQL 16 utilities; confirm tool
compatibility before changing the PostgreSQL server major version.

From the backend container, run `python -m app.backup backup`. Record the
returned bucket, key, digest, size and duration in operator logs. Configure a
daily systemd timer or cron job when deploying; this repository does not yet
install one. Grant backup upload and restore read permissions for the backup
prefix and configure a 30-day S3 lifecycle rule after cost review. The backup
is not encrypted before upload: TLS in transit, SSE-S3 at rest, and host disk
protection are required.

Restore only into a separately created, isolated, empty database. Set
`RESTORE_DATABASE_URL` through the operator's secret mechanism and run
`python -m app.backup restore --key <recorded-object-key>` in the backend
container. The utility verifies object length/digest, rejects non-empty or
matching configured source databases, and uses a single restore transaction.
It does not protect against another client writing to the target concurrently;
keep the restore target isolated. If the restored database contains S3 object
references, the corresponding telemetry objects must also still exist.

Local verification on 2026-12-21: a 63,583-byte dump was restored from the
local S3 emulator into a separate PostgreSQL 16 database in 0.339 seconds.
Alembic revision and counts matched for seasons (1), events (23), sessions
(115), and jobs (137). A second restore into that non-empty target was rejected.
This is a small local fixture, not an AWS restore-time estimate or a complete
data-integrity audit. The first trial used PostgreSQL 17 utilities against a
PostgreSQL 16 server and failed; the replacement dump used version 16 tools.

## Capacity gate

Under normal reads, telemetry downloads and one import, record process RSS,
swap, PostgreSQL connections, cache/disk growth and API p95. Keep at least 25%
RAM and 20% disk free with no sustained swap before approving 2 GB. Do not use
CloudFront until measured external transfer or cache-hit economics justify it.
