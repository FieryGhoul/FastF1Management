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

Run daily `pg_dump --format=custom`, encrypt the output before upload, and keep
at least 30 daily recovery points through an S3 lifecycle rule. Quarterly, or
before a production cutover, restore into a clean PostgreSQL database, run
migrations, start the API, and record the elapsed restore time and row counts.

## Capacity gate

Under normal reads, telemetry downloads and one import, record process RSS,
swap, PostgreSQL connections, cache/disk growth and API p95. Keep at least 25%
RAM and 20% disk free with no sustained swap before approving 2 GB. Do not use
CloudFront until measured external transfer or cache-hit economics justify it.
