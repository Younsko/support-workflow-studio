# Data retention and deletion design

**Status:** A versioned, Owner/Admin-managed proposed period and aggregate timestamp-coverage report are available per runner workspace; enforcement and ticket/run purge are not implemented.  
**Scope:** Private ticket payloads, workflow runs, review drafts, evidence, checkpoints, audit metadata, runner state, hosted metadata, and backups.  
**Data:** This design uses no customer records.

## Current storage boundary

The runner stores complete ticket records in the `cases` payload and complete workflow results in the `runs` payload. A run result can contain a customer draft, source excerpts, investigation notes, reviewer findings, and model metadata. SQLite/PostgreSQL now have nullable indexed columns for source creation/update/closure and run start/terminal times. JSM offset-aware dates are normalized to UTC. ServiceNow's timezone-free display dates and legacy rows stay `NULL`; they are deliberately not guessed or used as purge cutoffs. A run receives a terminal timestamp only for a confirmed publication, a rejection before any publication attempt, or a failure before publication. Pending approval and unknown/failed publication outcomes remain non-terminal. These columns are retention prerequisites, not a purge feature. The only implemented content TTL is the separately configured private resumable-checkpoint expiry (1–24 hours); it does not remove cases, runs, or audit history.

The Owner/Admin-only runner endpoints provide an aggregate-only, workspace-scoped preview and a versioned saved proposal for a 1–3650 day content period. The proposal is always returned as `enabled: false` with `enforcement: preview_only`; saving it never schedules or performs deletion. Optimistic version checks reject stale edits. Each accepted change appends a workspace-scoped metadata audit event containing the version, proposed period, timestamp, and pseudonymous actor ID when authenticated. Preview returns counts and blocker reasons, never ticket text, drafts, or ticket identifiers. A separate migration report returns active-workspace totals and present/missing counts for indexed date fields, without identifiers or payloads. Missing closure or terminal dates may be expected for open/nonterminal records and do not themselves establish deletion eligibility. Audit references that still contain raw case IDs are reported as protected pending pseudonymization. No configured period is treated as a legal requirement or as a retention-compliance claim.

The control-plane `cp_runner_events` audit mirror is a separate, currently unbounded store: its ingest limiter permits up to 1,000 events per runner per hour, or **8.76 million rows per runner per year at the configured ceiling**. It has no expiry or purge method today. The content-retention proposal above does not govern this table. A dedicated audit-metadata policy must define the accountability period and the event-ID/replay-protection horizon before any purge is enabled; until then, document storage growth as an operational risk and do not delete these rows automatically.

Additional state is needed for safe recovery and duplicate-write prevention:

- `published_run_claims` preserves the idempotency key, run and case references, workflow binding, request fingerprint, and execution state.
- `ticket_reply_claims` preserves whether a publication attempt is in progress or confirmed, plus an external comment ID when present.
- `run_events`, execution steps, and the control-plane outbox preserve content-free stage and decision metadata. They still contain case/run references and may be linkable to a person or ticket.
- SQLite/PostgreSQL backups, the control-plane audit mirror, and configured ITSM, knowledge, and model services are separate copies with separate retention owners.

Deleting a `runs` row alone is therefore not full deletion and can break audit, reconciliation, or idempotency behavior. Deleting a ticket row alone is unsafe while an active or retryable run still needs it. This repository must not claim erasure or retention compliance until every copy and tombstone boundary is defined and exercised.

## Policy model

- A proposed content-retention period can be saved by an Owner/Admin, but **enforcement remains disabled** until the complete purge design and its gates are implemented. Do not infer a legal period or describe a configured proposal as legal compliance.
- Keep distinct policies for support-content payloads, audit metadata, checkpoint payloads, and backup archives. The checkpoint TTL remains independent.
- A policy applies only to data retained by the runner/control plane. It cannot erase the source ticket, published reply, configured provider logs, exports, or a backup snapshot before that system's own expiry.
- The current preview accepts a proposed content period without persisting it. Before policy-setting is implemented, keep the preview-only state explicit. Show eligible, protected, and unclassifiable counts, retention cutoff, and the reasons data is protected. Never include ticket text in the preview or its logs.
- No automatic purge is enabled by default. Enabling a scheduled purge requires an explicit Owner/Admin action, a visible policy and last-run state, an audit event, and an operational recovery path.

## Eligibility and fail-closed rules

**Run payloads** are eligible only after a trusted terminal timestamp is older than the workspace cutoff and all of these are true:

1. The run has no pending human decision, active model-review lease, active execution claim, or active recovery checkpoint.
2. No reply attempt is `attempting`, `unknown`, or otherwise awaiting reconciliation. An unknown outcome is protected until a human confirms the ITSM state.
3. An approved or edited draft with no confirmed publication is protected because an operator may still publish it. A confirmed published result, rejection, or terminal failure may become eligible after the retention period.
4. The run is not the target of an active or retryable auto-triage action, and its workflow can no longer resume from retained private checkpoints.
5. If its state, timestamp, source binding, or publication outcome cannot be parsed, the record is **protected and reported as unclassifiable**, never silently purged.

**Ticket payloads** are eligible only after the source supplies a trustworthy closed/resolved timestamp older than the cutoff, no workflow or auto-triage operation can use the ticket, and every associated run is either already eligible or safely retained as a content-free tombstone. `created_at` alone is not a closure timestamp. Unknown source states and connectors without a trustworthy closure/update timestamp fail closed.

## Purge transaction and tombstones

The runner purge will be workspace-scoped and transactional. It will lock and recheck candidate rows, leases, reply claims, and source state at commit time so a concurrent approval or publish cannot race the purge. The purge removes ticket and run content payloads, including private checkpoints and content-bearing retry material, while preserving the minimum recovery records needed to prevent duplicate external writes and reconcile confirmed outcomes.

Retained tombstones must contain no ticket or draft content. Any case reference needed to stop a later sync from silently re-importing deleted content must be a workspace-keyed HMAC pseudonym, not a plain hash or the raw source ID. Key rotation must preserve matching behavior or explicitly expire the tombstone only after the duplicate-write safety horizon. Audit consumers need an explicit `content_purged` state instead of treating a missing payload as a failed run.

The purge must update or expire the control-plane metadata mirror under its own workspace and retention policy. Audit rows kept for accountability must have a documented expiry and pseudonymization rule; retaining raw case IDs indefinitely would defeat content-erasure expectations. Before promising erasure, wait for all immutable backup copies that contain the payload to expire or use a separately reviewed cryptographic-erasure design.

## User interface and operator controls

The Setup/governance interface should let an authorized Owner/Admin:

- choose and review content and metadata retention periods, with an explicit disabled state;
- preview candidates and blockers without reading private payloads into the control plane;
- run a one-time purge after a clear irreversible-action confirmation;
- inspect the last purge time, counts, policy version, failure state, and retained tombstone reference;
- pause scheduled purges, export a content-free audit record, and restore from a protected backup according to the recovery guide.

Operators must be able to reconcile unknown ITSM writes before changing retention. The UI must explain that purge removes the local retained copy and does not close or delete the upstream ticket or erase data already received by configured providers.

## Required implementation and release tests

- Verify the nullable indexed source-created/source-updated/closed and run-started/terminal columns in both SQLite and PostgreSQL. Legacy rows are left unclassified rather than assigned guessed historical times; add an operator-visible migration report before retention policy can be enabled.
- Persist an Owner/Admin-selected content policy with an explicit disabled state and version. The current aggregate-only preview is parity-tested locally for SQLite; verify PostgreSQL parity and the Owner/Admin route in a live database before release.
- Implement parity-tested purge methods for both stores, constrained by the selected workspace and policy version.
- Test every status boundary, including `awaiting_human`, approved-but-unpublished, edited-but-unpublished, confirmed publication, rejection, failure, and unknown/attempting publication.
- Race purge against approval, model review, ticket sync, auto-triage, recovery, and publish attempts; no deleted content may be used and no external reply may be duplicated.
- Verify data is absent from cases/runs/checkpoints, local caches after restart, audit mirrors according to their policy, and backups after their expiry; verify retained tombstones cannot reveal the original ticket ID.
- Test preview/execute authorization for every workspace role, duplicate purge retries, transaction rollback, restart recovery, and audit redaction.
- Run migration, concurrency, backup/restore, and purge tests against PostgreSQL before enabling hosted workspaces.

Until these gates pass, use synthetic tickets, keep backups protected, and treat current checkpoint expiry as the only implemented content-retention control.
