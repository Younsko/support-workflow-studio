# Data retention and deletion design

**Status:** Versioned, Owner/Admin-managed content-retention policy (`enabled` defaulting to `false`, `enforcement` defaulting to `preview_only`, and configurable `retention_days` `1..3650`), aggregate preview, timestamp-coverage reporting, transactional purge (`POST /api/retention/purge` and background purge sweep when `enabled=true` and `enforcement="enforce"`), HMAC-pseudonymized case & run tombstones (`content_purge_tombstones`, `content_purge_run_tombstones`), metadata-only purge audit (`content_purge_events`), fail-closed protections, write fences across save/claim/triage/review/publish paths, process-cache eviction, and durable `monitor_state` scrubbing are implemented in both SQLite and PostgreSQL. Control-plane audit metadata retains separate enforced retention and workspace-scoped case-reference pseudonymization. Backups and configured upstream/model systems remain outside runner purge scope.
**Scope:** Private ticket payloads, workflow runs, review drafts, evidence, checkpoints, audit metadata, runner state, hosted metadata, and backups.  
**Data:** This design uses no customer records.

## Current storage boundary

The runner stores complete ticket records in the `cases` payload and complete workflow results in the `runs` payload. A run result can contain a customer draft, source excerpts, investigation notes, reviewer findings, and model metadata. SQLite/PostgreSQL now have nullable indexed columns for source creation/update/closure and run start/terminal times. JSM offset-aware dates are normalized to UTC. ServiceNow's timezone-free display dates and legacy rows stay `NULL`; they are deliberately not guessed or used as purge cutoffs. A run receives a terminal timestamp only for a confirmed publication, a rejection before any publication attempt, or a failure before publication. Pending approval and unknown/failed publication outcomes remain non-terminal. These columns are retention prerequisites, not a purge feature. The only implemented content TTL is the separately configured private resumable-checkpoint expiry (1–24 hours); it does not remove cases, runs, or audit history.

The Owner/Admin-only runner endpoints provide an aggregate-only, workspace-scoped preview and a versioned saved policy for a 1–3650 day content period. New workspaces default to `enabled: false` with `enforcement: preview_only`; enabling `enforcement: enforce` requires an explicit `retention_days` (`1..3650`) and optimistic version checks (`expected_version`) reject stale edits. Each accepted change appends a workspace-scoped metadata audit event containing the version, `retention_days`, `enabled`, `enforcement`, timestamp, and pseudonymous actor ID when authenticated. Preview returns counts and blocker reasons, never ticket text, drafts, or ticket identifiers. A separate migration report returns active-workspace totals and present/missing counts for indexed date fields, without identifiers or payloads. Missing closure or terminal dates may be expected for open/nonterminal records and do not themselves establish deletion eligibility. New runner audit events use a workspace-scoped HMAC case reference when `SUPPORT_RUNNER_AUDIT_HASH_KEY` is configured; runner startup with that stable key migrates legacy raw references while retaining a per-row reference version. Rows written while the key is unavailable remain raw and are migrated when a valid key is supplied. If a pseudonymous reference cannot be matched with the configured stable key (including across active cases or `content_purge_tombstones`), preview and purge fail closed and protect the workspace's tickets. No configured period is treated as a legal requirement or as a retention-compliance claim.

The control-plane `cp_runner_events` audit mirror and `cp_audit_events` workspace log use a separate Owner/Admin-managed retention period (30–3,650 days, default 365). Expired audit rows are removed by an hourly Postgres worker coordinated with a transaction advisory lock, and by audit reads, retention changes, or incoming runner events. The storage report returns counts and date ranges only. Runner event payload rows may expire, but each runner retains a monotonic sequence watermark; an old outbox retry after purge is acknowledged and discarded rather than inserted as fresh history. Schema migration backfills the watermark from existing event rows. Live PostgreSQL migration, cleanup, and replay tests remain release gates. This policy does not apply to runner-local cases, runs, outboxes, checkpoints, or backups. Runner content retention uses its own workspace-scoped policy (`content_retention_policies`) and purge transaction.

Additional state is needed for safe recovery and duplicate-write prevention:

- `published_run_claims` preserves the idempotency key, run and case references, workflow binding, request fingerprint, and execution state.
- `ticket_reply_claims` preserves whether a publication attempt is in progress or confirmed, plus an external comment ID when present.
- `run_events`, execution steps, and the control-plane outbox preserve content-free stage and decision metadata. They still contain case/run references and may be linkable to a person or ticket.
- SQLite/PostgreSQL backups, the control-plane audit mirror, and configured ITSM, knowledge, and model services are separate copies with separate retention owners.

Deleting a `runs` row alone is therefore not full deletion and can break audit, reconciliation, or idempotency behavior. Deleting a ticket row alone is unsafe while an active or retryable run still needs it. This repository must not claim erasure or retention compliance until every copy and tombstone boundary is defined and exercised.

## Policy model

- An Owner/Admin configures the workspace content-retention policy with `retention_days` (`1..3650`), `enabled` (`bool`, default `false`), and `enforcement` (`"preview_only" | "enforce"`, default `"preview_only"`). Saving `enabled=true` or `enforcement="enforce"` without `retention_days` fails closed (`422`). Do not infer a legal period or describe a configured policy as legal compliance.
- Keep distinct policies for support-content payloads, audit metadata, checkpoint payloads, and backup archives. The checkpoint TTL remains independent.
- A policy applies only to data retained by the runner/control plane. It cannot erase the source ticket, published reply, configured provider logs, exports, or a backup snapshot before that system's own expiry.
- Preview (`GET /api/retention/preview`) and dry-run (`POST /api/retention/purge` with `dry_run=true` or when `enabled=false` or `enforcement="preview_only"`) show eligible, protected, and unclassifiable counts, the retention cutoff, and protection reasons without deleting rows or writing tombstones. Never include ticket text or identifiers in previews, purge audit events, or logs.
- The separate audit-metadata policy defaults to 365 days and is automatically enforced. Do not treat audit metadata retention as content erasure or as a legal-compliance claim.

## Eligibility and fail-closed rules

**Run payloads** are eligible only after a trusted terminal timestamp is older than the workspace cutoff and all of these are true:

1. The run has no pending human decision, active model-review lease, active execution claim, or active recovery checkpoint.
2. No reply attempt is `attempting`, `unknown`, or otherwise awaiting reconciliation. An unknown outcome is protected until a human confirms the ITSM state.
3. An approved or edited draft with no confirmed publication is protected because an operator may still publish it. A confirmed published result, rejection, or terminal failure may become eligible after the retention period.
4. The run is not the target of an active or retryable auto-triage action, and its workflow can no longer resume from retained private checkpoints.
5. If its state, timestamp, source binding, or publication outcome cannot be parsed, the record is **protected and reported as unclassifiable**, never silently purged.

**Ticket payloads** are eligible only when the current source status is a recognized terminal state (resolved, closed, done, completed, or canceled), the source supplies a trustworthy closure timestamp older than the cutoff, no workflow or auto-triage operation can use the ticket, and every associated run is either already eligible or safely retained as a content-free tombstone. A known open/reopened status is protected even when a stale closure timestamp remains. `created_at` alone is not a closure timestamp. Unknown source states and connectors without a trustworthy closure/update timestamp fail closed.

## Purge transaction and tombstones

The runner purge (`purge_expired_content`, exposed via `POST /api/retention/purge` for Owner/Admin and the hourly `_content_retention_purge_loop` coordinated via `claim_periodic_task`) is workspace-scoped and transactional (`BEGIN IMMEDIATE` in SQLite; workspace purge advisory lock plus sorted per-case `pg_advisory_xact_lock` and `FOR UPDATE` in PostgreSQL). It cleans expired checkpoints/review-envelope requests, re-classifies candidates under lock, writes HMAC-pseudonymous case tombstones (`content_purge_tombstones`) and run tombstones (`content_purge_run_tombstones`) before deleting payloads from `cases`, `runs`, `private_run_checkpoints`, `review_envelope_requests`, `ticket_reply_claims`, `published_run_claims`, `model_review_claims`, and `auto_triage_claims`, scrubs purged case IDs from durable `monitor_state`, evicts process-local caches (`CASES`, `RUNS`, `JIRA_SEEN_KEYS`, `JIRA_PENDING_TRIAGE_ATTEMPTS`, `JIRA_LOCAL_TAGS`), and records a content-free summary in `content_purge_events`.

Retained tombstones contain no ticket or draft content (`case:v1:` / `run:v1:` HMAC references bound to `SUPPORT_RUNNER_AUDIT_HASH_KEY` via `key_check`). All write/claim paths (`save_case`, `update_jira_triage_tag`, `claim_published_run`, `checkpoint_published_run_step`, `checkpoint_published_run_node_event`, `checkpoint_published_run_node_events`, `save_run`, `claim_ticket_reply`, `complete_ticket_reply`, `claim_model_review`, `reconcile_model_review_claim`, `claim_auto_triage`, `claim_review_envelope_request`, and `record_synthetic_publication`) fail closed (`ContentPurgeRestoreBlocked` / HTTP `409`) if a tombstone matches or if `SUPPORT_RUNNER_AUDIT_HASH_KEY` is missing or rotated. Preserved `run_events`, `run_event_outbox`, `workflow_execution_steps`, and `workflow_node_events` remain readable after run payload purge.

The purge must update or expire the control-plane metadata mirror under its own workspace and retention policy. The control plane now HMAC-pseudonymizes case references at rest, including legacy rows, but runner-local audit rows and backups still need their own deletion and pseudonymization treatment. Before promising erasure, wait for all immutable backup copies that contain the payload to expire or use a separately reviewed cryptographic-erasure design.

## User interface and operator controls

The Setup/governance interface should let an authorized Owner/Admin:

- choose and review content retention (`enabled` and `enforcement: preview_only|enforce`) and audit-metadata retention (enforced separately);
- preview candidates and blockers without reading private payloads into the control plane;
- run a one-time purge after a clear irreversible-action confirmation;
- inspect the last purge time, counts, policy version, failure state, and retained tombstone reference;
- pause scheduled purges, export a content-free audit record, and restore from a protected backup according to the recovery guide.

Operators must be able to reconcile unknown ITSM writes before changing retention. The UI must explain that purge removes the local retained copy and does not close or delete the upstream ticket or erase data already received by configured providers.

## Required implementation and release tests

- Verify the nullable indexed source-created/source-updated/closed and run-started/terminal columns in both SQLite and PostgreSQL. Legacy rows are left unclassified rather than assigned guessed historical times; add an operator-visible migration report before retention policy can be enabled.
- Persist an Owner/Admin-selected content policy with an explicit disabled state and version. The current aggregate-only preview is parity-tested locally for SQLite; verify PostgreSQL parity and the Owner/Admin route in a live database before release. Separately run the audit-retention migration, scheduled purge, and expired runner-event replay tests against Postgres.
- Implement parity-tested purge methods for both stores, constrained by the selected workspace and policy version.
- Test every status boundary, including `awaiting_human`, approved-but-unpublished, edited-but-unpublished, confirmed publication, rejection, failure, and unknown/attempting publication.
- Race purge against approval, model review, ticket sync, auto-triage, recovery, and publish attempts; no deleted content may be used and no external reply may be duplicated.
- Verify data is absent from cases/runs/checkpoints, local caches after restart, audit mirrors according to their policy, and backups after their expiry; verify retained tombstones cannot reveal the original ticket ID.
- Test preview/execute authorization for every workspace role, duplicate purge retries, transaction rollback, restart recovery, and audit redaction.
- Run migration, concurrency, backup/restore, and purge tests against PostgreSQL before enabling hosted workspaces.

All runner SQLite and PostgreSQL retention, purge, tombstone-fencing, concurrency, backup/restore, and crash-recovery gates above are implemented and exercised in `backend/tests/test_retention_purge.py`, `backend/tests/test_crash_recovery.py`, and `backend/tests/test_backup_drills.py`. Keep backups protected, treat `SUPPORT_RUNNER_AUDIT_HASH_KEY` as required for enforcement, and remember that backups and configured upstream/model systems remain outside runner purge scope.
