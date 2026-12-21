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
3. An AWS identity and credential delivery mechanism restricted to the
   required bucket prefixes and operations. This is not resolved yet: do not
   assume a Lightsail instance can use an EC2 instance profile. The Lightsail
   [CreateInstances API](https://docs.aws.amazon.com/lightsail/2016-11-28/api-reference/API_CreateInstances.html)
   does not offer an instance-profile parameter. Evaluate a short-lived
   credential approach such as [IAM Roles Anywhere](https://docs.aws.amazon.com/rolesanywhere/latest/userguide/introduction.html)
   against its certificate management and cost, and compare an EC2 instance
   profile setup. Confirm the selected mechanism works from each container
   before deployment. Do not store credentials in Git or container images.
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
returned bucket, key, digest, size and duration in operator logs. Example
systemd units in [`deploy/systemd`](../deploy/systemd) run that command daily
in the running `api` container, record its output in the journal and catch up
after downtime. They are templates, not installed or tested on a Linux host.
After the production Compose file and credential mechanism are ready:

1. Install the repository at `/opt/race-data` or edit `WorkingDirectory` in
   the service. Create `/etc/race-data/backup.env` with `F1_PROJECT=race-data`
   and `F1_COMPOSE_FILE=/absolute/path/to/the/approved/compose.yml`. The file
   must not contain secrets. The selected Compose service must be named `api`
   and already be running; an unavailable container makes the backup fail.
2. Install both unit files in `/etc/systemd/system`, then run
   `systemctl daemon-reload` and `systemctl enable --now race-data-backup.timer`.
3. Run `systemctl start race-data-backup.service`, check its exit status and
   `journalctl -u race-data-backup.service`, and verify the resulting object.
   Check `systemctl list-timers race-data-backup.timer` and arrange an external
   alert for failed or missing backups. The timer does not provide alerting.

Grant backup upload and restore read permissions for the backup prefix and
configure a 30-day S3 lifecycle rule after cost review. The backup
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
Another local run on the same date exercised the container command used by the
service template: a 68,417-byte dump restored in 0.333 seconds into a new
empty database. Alembic revision `81448da65a70` and counts matched for
seasons (1), events (23), sessions (115), jobs (139), and attempts (0).
This verifies that command and selected counts only; it does not verify the
systemd timer, every row, S3 telemetry, or production restore time.

## Capacity gate

Under normal reads, telemetry downloads and one import, record process RSS,
swap, PostgreSQL connections, cache/disk growth and API p95. Keep at least 25%
RAM and 20% disk free with no sustained swap before approving 2 GB. Do not use
CloudFront until measured external transfer or cache-hit economics justify it.
