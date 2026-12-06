# Operations and recovery guide (draft)

**Status:** Draft for operator review; synthetic SQLite backup/crash-recovery drills pass locally, but no live Postgres or production restore drill has been performed.
**Audience:** The person operating a local installation or the experimental control-plane service.
**Owner:** Not assigned.
**Last source review:** 2026-12-06.
**Data classification:** Runner database backups may contain ticket-derived content, workflow drafts, run history, and audit metadata. Operator settings and credentials are stored separately from the database, including in `settings.env` for the Compose preview. Control-plane database backups contain membership and authentication metadata. Treat each backup as sensitive and restrict it to the same or stronger access boundary as the source.

This guide describes what must be preserved and how to plan a recovery. It does not establish production recovery time or recovery point objectives. Set those objectives, retention periods, encryption, backup cadence, access policy, and escalation ownership before using customer data.

## Storage inventory

| Store | Configuration | Contents | Current recovery status |
| --- | --- | --- | --- |
| Local runner SQLite | `SUPPORT_WORKFLOW_DB_PATH`; default `state.sqlite3` | Cases, workflow definitions, runs, audit/checkpoint state | A verified offline SQLite backup command exists in `production-readiness.md`. Operator settings and secrets are stored separately; pair a database restore with the separately protected configuration needed to reconnect services. The self-hosted Compose volume also contains `settings.env`. |
| Optional runner Postgres | `SUPPORT_WORKFLOW_DATABASE_URL` | Durable cases, run state, published-run/per-ticket auto-triage/Jira cycle leases, stage journal, outbox, monitor checkpoints, and workflow definitions after selecting Postgres | `python -m app.postgres_backup create ...` creates and verifies a custom-format archive; `restore ...` can restore a trusted archive into a verified empty database using one transaction. Both require PostgreSQL client tools and have not been exercised against a live service. Preserve the SQLite source used during the one-time registry import until the Postgres backup is verified. |
| Control-plane Postgres | `SUPPORT_CONTROL_PLANE_DATABASE_URL` | Accounts, workspaces, memberships, invitations, runner metadata, rate-limit records, and metadata audit events | The same `app.postgres_backup` create and guarded restore commands apply. Live recovery has not been exercised. |
| Deployment secrets | Secret manager or the local Compose volume | OIDC configuration, session-signing key, database access, SMTP credentials, Jira/model credentials | Back up or re-issue through the approved secret-management process. Do not store secrets beside an unencrypted database dump. |

The application intentionally requires the runner and control-plane databases to be separate. Preserve that separation when taking and restoring backups. A runner Postgres dump does not include local operator settings/secrets, and existing workflow definitions remain in SQLite until the application is configured to select Postgres and imports them into an empty registry. The SQLite backup CLI refuses to run while Postgres is configured unless `--sqlite-only` explicitly selects the separate SQLite database. Stop the prior runner before switching; if the retained SQLite registry changes after import, startup fails closed so the two copies can be reconciled explicitly.

## Before a recovery

1. Confirm the incident owner and decide whether this is a read-only investigation, a runner restore, or a control-plane restore.
2. Stop external ticket processing and publication. Preserve logs and the current databases for investigation; do not overwrite the only copy.
3. Identify the last known-good backup and record its creation time, source database, PostgreSQL major version, and checksum.
4. Confirm that the restore target is isolated from production and that required application secrets are available through the approved secret manager.
5. Restore to a new database or file first. Do not point the live app at it until checks pass.

## PostgreSQL backup and restore outline

The repository command below creates and verifies a custom-format archive and restores it only to a pre-existing isolated database that passes an empty-target check. Neither path has been exercised against a live PostgreSQL service. PostgreSQL documents that `pg_dump` produces a consistent snapshot and that custom-format archives can be inspected and restored with `pg_restore`. Use a dedicated least-privilege database operator identity and a protected password file or service definition; do not place database passwords in command history or backup paths.

Configure a named connection in `pg_service.conf` and a restrictive `PGPASSFILE`; the command passes only the service name to client processes, never a DSN. Create a unique archive for **each** PostgreSQL database:

```powershell
$env:PGSERVICEFILE = "C:\secure-config\pg_service.conf"
$env:PGPASSFILE = "C:\secure-config\pgpass.conf"
$env:PYTHONPATH = "backend"
python -m app.postgres_backup create --service control-plane-backup "D:\secure-backups\control-plane-2026-11-27.dump"
python -m app.postgres_backup create --service runner-backup "D:\secure-backups\runner-2026-11-27.dump"
```

The command refuses to overwrite a destination, stages the dump in that directory, asks `pg_restore --list` to verify the archive, and prints its SHA-256 for the operator to record separately. It suppresses PostgreSQL client output so credentials or server diagnostics are not copied into application logs. It does not encrypt the archive, schedule backups, or back up deployment secrets. Protect `pg_service.conf`, `PGPASSFILE`, each archive, and its checksum record according to the deployment policy. Also back up the runner’s SQLite workflow registry and its separate settings/secrets using the approved local process.

For a restore drill, provision an empty, isolated database owned by the intended application role, and define a separate libpq service for it. Retrieve the SHA-256 from the independently protected record made when that exact archive was created. The restore requires that expected checksum and refuses a mismatch before connecting to the target. A checksum verifies content identity only when the expected value is trusted separately; it is not a signature. The command also checks the connected database name and refuses if it finds user relations, routines, types, schemas, event triggers, publications, subscriptions, default privileges, or large objects; it never creates, drops, or cleans a database. It requires both confirmations because a restore executes SQL from the archive source. Replace the service, expected database name, checksum, and archive path only after confirming the target is isolated:

```powershell
$env:PGSERVICEFILE = "C:\secure-config\pg_service.conf"
$env:PGPASSFILE = "C:\secure-config\pgpass.conf"
$env:PYTHONPATH = "backend"
$expectedSha256 = "<64-character checksum from the protected backup record>"
python -m app.postgres_backup restore --service control-plane-restore --expected-database control_plane_restore_drill --expected-sha256 $expectedSha256 --confirm-empty-target --confirm-trusted-archive "D:\secure-backups\control-plane-2026-11-27.dump"
if ($LASTEXITCODE -ne 0) { throw "Restore failed; keep the service stopped and investigate the isolated target." }
```

The restore checks the archive against the supplied checksum before inspection and rechecks it immediately before execution. It uses `pg_restore --exit-on-error --single-transaction --no-owner --no-privileges`, and returns a generic failure if it rolls back. A single transaction prevents a partial database restore, but it can hold many locks and may not suit very large archives; use the managed provider's restore process when that limit is material. The empty-target preflight is not a substitute for provisioning an isolated database, stopping other writers, and reviewing the archive source. PostgreSQL warns that restoring a dump executes SQL authored by source database superusers.

The command outline must be adapted to the actual managed database provider, major-version policy, TLS settings, role grants, and secret manager. For production-scale recovery, use the provider’s point-in-time recovery or continuous-archiving mechanism where the agreed RPO requires it; a periodic logical dump alone does not provide a zero-data-loss guarantee.

## Validation after isolated restore

1. Confirm the database target, schema migration state, expected table set, and database ownership before starting a service.
2. Start the service against the isolated database with production writes and ticket polling disabled.
3. Verify `/health/ready` for the control plane and runner health endpoints for the runner. Confirm logs contain no credentials, ticket text, or draft bodies.
4. For the control plane, verify a test identity can read its own workspace and cannot access a different workspace. Confirm invitation, role change, runner revocation, and audit behavior with synthetic accounts.
5. For the runner, verify workflow definitions and synthetic run state are present. Perform a non-publishing dry run; confirm no external Jira write occurs.
6. Record duration, failed checks, restored timestamp, and follow-up actions. Do not claim a recovery objective until a complete drill is timed and repeated.

## Recovery limits and escalation

- No scheduled backup job, encryption-at-rest policy, retention automation, post-restore application verification job, or recovery SLO is delivered by this repository.
- The Postgres backup/restore helper is unit-tested with mocked client tools only. Provider failover, point-in-time recovery, restore permissions, and a complete live restore drill remain unvalidated.
- If an external publish had an unknown outcome, reconcile the ticket in the ITSM before retrying. Do not use a restored run state as evidence that an external write did or did not happen.
- Keep the runner stopped if approval state, Jira state, database integrity, or secret rotation cannot be confirmed. Escalate to the deployment owner before reconnecting external write credentials.

## References

- [PostgreSQL 17 `pg_dump` documentation](https://www.postgresql.org/docs/17/app-pgdump.html)
- [PostgreSQL 17 `pg_restore` documentation](https://www.postgresql.org/docs/17/app-pgrestore.html)
- [Local SQLite backup and restore procedure](production-readiness.md#local-sqlite-backup-and-restore)
