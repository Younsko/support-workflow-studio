# Production readiness

This repository is a local prototype with synthetic examples. It can poll an operator-configured Jira Service Management queue, perform review-only triage, and publish a reply only after separate human approval and a publish action. A loopback-only Docker Compose package supports the single-operator runner. A separate experimental OIDC control plane now provides account identity, workspace membership, roles, invitations, runner metadata, and metadata audit APIs, but the runner is still bound to one workspace per installation and the hosted SaaS trust, storage, and operations model is incomplete.

The current product direction is a hosted team control plane paired with an open-source runner on a customer-controlled host, for support teams of about 5–50 people. Start EU-first, use Jira Service Management plus Confluence for the synthetic-data pilot, and let customers bring model API credentials or use local Ollama. The vendor identity, legal basis, retention periods, and concrete SLOs remain undecided.

Before using real requests in a hosted or shared deployment, define and verify:

- Ticket source, approved read and write actions, and the exact customer-send policy.
- Identity provider, reviewer roles, tenant isolation, and audit access.
- Hosting region, network egress, encryption, backups, and recovery.
- Data classification, retention, deletion, residency, and model-provider terms. The current runner only expires private resume checkpoints; review the [retention design and purge gates](data-retention-design.md) before proposing any ticket/run deletion policy.
- Volumes, concurrency, latency targets, availability objectives, and usage budgets.
- Escalation ownership, business-hours policy, and severity matrix.
- Knowledge ownership, review cadence, source freshness, and conflict resolution.
- Any code-change target, allowed paths, test environment, branch protection, and CI requirements.

The local SQLite file preserves prototype state across restarts but is not a shared authenticated store. The optional Postgres runner store and OIDC bridge are experimental and do not provide shared multi-tenant execution storage or a production browser-to-runner private data path. A real deployment requires verified tenant boundaries, access controls, threat modeling, privacy review, approved model providers, and evaluation against representative cases. Automated code commits are outside the current prototype; add them only with a separate approval and verified tests.

## Local SQLite backup and restore

The single-host prototype includes a standard-library backup command. It uses SQLite's online backup API to capture a consistent snapshot, checks the copy with `PRAGMA integrity_check`, publishes it atomically without overwriting an existing backup, and applies owner-only file permissions on non-Windows hosts. Keep backups in a protected location and apply the host's normal access controls on Windows.

```powershell
$env:PYTHONPATH = "backend"
python -m app.backup create C:\secure-backups\support-workflow-2026-11-23.sqlite3
```

Restore only while the application is stopped. A new target is created by default; replacing a database requires `--replace`, first creates a timestamped pre-restore safety copy beside the target, and then atomically swaps in the verified snapshot.

```powershell
$env:PYTHONPATH = "backend"
python -m app.backup restore C:\secure-backups\support-workflow-2026-11-23.sqlite3
python -m app.backup restore C:\secure-backups\support-workflow-2026-11-23.sqlite3 --replace
```

These commands cover the local SQLite deployment only. For PostgreSQL, `python -m app.postgres_backup create` creates and verifies a custom-format dump; `restore` requires a trusted-archive confirmation and a pre-provisioned empty database whose name and contents pass a preflight check. Both use libpq service names instead of password-bearing DSNs in process arguments. The helper does not encrypt archives or automate schedules, and neither backup nor restore has been exercised against a live PostgreSQL service. See the [draft operations and recovery guide](operations-recovery.md) for setup and isolated restore steps. Add scheduled encrypted backups, post-restore application checks, live restore drills, retention, and recovery objectives before a customer pilot.

When `SUPPORT_WORKFLOW_DATABASE_URL` is set, the SQLite CLI refuses to run against its default path because that file may be stale and is not the active runtime database. Use `app.postgres_backup` with a configured libpq service for a PostgreSQL archive. Pass `--sqlite-only` only when you intentionally want to back up or restore a separate SQLite database while Postgres is active; this does not back up or restore Postgres.
