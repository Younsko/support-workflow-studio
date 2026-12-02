# Support runner API v1

The runner exposes an OpenAPI document at `/openapi.json` and an interactive API reference at `/docs`. The routes below provide a versioned interface for starting and following published support workflows.

Remote requests require a valid workspace runner session. The runner checks the caller's current workspace membership, role, and runner status on protected requests. Browser sessions are established through the control-plane sign-in and runner handoff; this is not a general-purpose machine-token issuance flow. Do not copy browser cookies into unattended integrations.

## Start a published workflow

`POST /api/v1/workflows/{workflow_id}/runs` starts one run for the exact published version and content hash supplied by the caller. The request returns the run result with its run ID. The `idempotency_key` must be unique for the intended attempt; retries with the same key cannot create a second external action.

```json
{
  "case_id": "JSM-123",
  "workflow_version": 3,
  "workflow_content_hash": "<64-character-published-hash>",
  "idempotency_key": "support-case-JSM-123-v3-attempt-1",
  "execution_mode": "live",
  "candidate_count": 1,
  "include_model_council": false
}
```

Use the deterministic `demo` provider and `execution_mode: "synthetic_test"` to validate a published workflow without contacting an ITSM or remote knowledge source. A synthetic test may call only the configured primary model, with synthetic ticket content, if an external model has been explicitly configured and approved.

## Read a run

Use the run ID returned at start:

- `GET /api/v1/runs/page?limit=50` returns a bounded page of the active workspace's run history, newest first. `limit` accepts 1–100. Add `case_id=...` to restrict the history to one ticket. Pass the opaque `next_cursor` as `cursor` to fetch the next page; the cursor remains stable when new runs arrive.
- `GET /api/v1/runs/{run_id}` returns the current run state.
- `GET /api/v1/runs/{run_id}/events` returns content-free lifecycle events.
- `GET /api/v1/runs/{run_id}/execution-steps` returns content-free stage status and timing.

For authenticated remote browser sessions, private ticket and draft fields are omitted from ordinary run responses. The approved browser review channel retrieves private content separately.

Run history is ordered by start time and run ID. The cursor is versioned and opaque; clients should store and return it without decoding it. Invalid or unsupported cursors return `422`. The legacy `/api/runs/page` alias is available to the current UI.

## Human decision and separate publication

`POST /api/v1/runs/{run_id}/decision` accepts one of `approve`, `edit`, or `reject`. Approve and edit requests must include the `expected_version` shown with the current draft. An edit also includes `edited_draft`; the runner rechecks ticket freshness and runs the required review before accepting it.

```json
{
  "decision": "approve",
  "expected_version": 2
}
```

Only an authorized approver can call the external write route, and only after approval and the quality gate:

- `POST /api/v1/runs/{run_id}/publish` publishes the approved Jira reply. It rechecks current authorization and the reviewed Jira snapshot immediately before the write.
- `POST /api/v1/runs/{run_id}/reconcile-publication` records an authorized human's confirmation of a Jira reply whose write result was uncertain. It does not send another reply.

The reconciliation body is:

```json
{
  "comment_id": "10042",
  "confirmed_published": true
}
```

Expected failures include `401` for a missing or invalid session, `403` for an insufficient role or missing consent, `404` for an unknown run or workflow version, and `409` when the ticket, draft, workflow version, or idempotency state has changed. Inspect the returned error and current run state before retrying a write.

The legacy `POST /api/workflows` run route remains available only for unauthenticated, local SQLite use. It returns `410 Gone` when runner authentication or PostgreSQL storage is configured because it lacks the immutable workflow binding and durable idempotency reservation required for shared or multi-process execution. Use `POST /api/v1/workflows/{id}/runs` with a published workflow and an idempotency key. Other legacy run-review routes remain available for existing local data; new integrations should use the versioned routes above.
