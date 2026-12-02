# Connector development guide

This guide describes the current adapter boundary and the requirements for adding a connector. The repository currently ships Jira Service Management Cloud and a read-only ServiceNow incident connector. The visual workflow definition API is local. A fail-closed compiler connects the supported linear starter or N1/N2/N3/N3+ routed topology, with optional deterministic ticket normalization and shared agent nodes, to the existing ticket runtime; it does not yet dispatch arbitrary graphs or execute connector nodes as independent workers.

## ServiceNow adapter status

Setup includes a read-only ServiceNow connection. Operators can discover active assignment groups, verify a selected group with a bounded sample read, save the local connection, and sync incidents into the inbox. The published starter workflow can now bind to ServiceNow and produce a human-reviewed draft: it refreshes the selected incident before drafting and again before approval, confirms each fresh snapshot still belongs to the configured assignment group, and fingerprints the incident's summary, description, status, priority, and raw assignment-group ID. The terminal workflow node is `approval_only`; ServiceNow updates and public replies remain disabled. The connector uses the Table API and OAuth client-credentials flow. It restricts the instance URL to an HTTPS `*.service-now.com` host, incident table names to a safe identifier, assignment-group IDs and record IDs to 32-character `sys_id` values, and response bodies to 1 MiB. OAuth client secrets and access tokens stay in the runner process; responses and error messages do not expose them.

The integration is not yet verified against a customer test instance. It deliberately does not advertise or perform public replies or incident updates. Verify the connection and field access against a test instance before treating it as production-ready. The OAuth client credentials flow and Table API behaviors follow ServiceNow's [client credentials grant workflow](https://www.servicenow.com/docs/r/zurich/platform-security/authentication/client-credentials-grant-workflow.html) and [REST API reference](https://www.servicenow.com/docs/r/yokohama/api-reference/rest-api-explorer/c_RESTAPI.html).

## Jira review snapshot

Before drafting, approval, and publication, the Jira adapter reads the JSM request and retrieves the bounded fields used in review (summary, description, status, priority, issue type, and reporter) through Jira Cloud REST API v3. Its snapshot fingerprint includes all six fields before display truncation, so a change to priority, category, or requester invalidates an earlier review. These Jira operations have not yet been verified against a customer test instance; confirm the configured account can read all selected fields before treating the adapter as production-ready. See Atlassian's [Jira Service Management request API](https://developer.atlassian.com/cloud/jira/service-desk/rest/api-group-request/) and [Jira Cloud issue API](https://developer.atlassian.com/cloud/jira/platform/rest/v3/api-group-issues/).

## Current contracts

The versioned connector contracts are in `backend/app/connector_sdk.py` (`CONNECTOR_SDK_VERSION = "1.0"`). They are part of this repository's Python package; they are not yet published as a separate SDK distribution. `ITSMAdapter` describes normalized ticket operations, and `KnowledgeSourceAdapter` describes read-only connection checks and evidence search. `ConfluenceAdapter` implements the knowledge contract. Knowledge evidence keeps the existing normalized fields, so a new source does not require changing the workflow document format.

`ITSMConnectorRegistry` and `KnowledgeSourceRegistry` build only explicitly registered, trusted in-process adapters. Both reject duplicate or invalid provider IDs, unknown providers, provider identity mismatches, and capabilities outside their SDK vocabulary. The knowledge registry requires read-only `search` capability and rejects write capabilities. `backend/app/itsm.py` registers Jira Service Management and ServiceNow, while `backend/app/knowledge.py` registers Confluence Cloud and exposes `create_knowledge_adapter()`. Connector code is operator-supplied Python; workspaces cannot register or load code, and there is no automatic plugin discovery.

An ITSM implementation declares a stable `provider_id` and only the capabilities it actually implements, then provides:

| Method | Contract |
| --- | --- |
| `list_workspaces()` | Return bounded, operator-visible service desks, projects, or workspaces. |
| `list_queues(workspace_id)` | Return only queues available to the configured identity in the selected workspace. |
| `validate_connection()` | Perform a bounded read and return the number of records checked. Never write a ticket. |
| `list_queue_cases(limit, start)` | Return normalized `CaseRecord` objects and honor bounded pagination. |
| `get_request_details(issue_key)` | Refresh the exact request before any decision or publish action. |
| `publish_public_reply(issue_key, body)` | Publish only an approved reply and confirm the provider's reply ID and public visibility. |

The supported ITSM capability IDs are `workspace_discovery`, `queue_discovery`, `queue_read`, `request_refresh`, and `public_reply`. Keep a connector's credentials out of `CaseRecord`, workflow definitions, user-facing error text, logs, and audit metadata.

Knowledge adapters implement `KnowledgeSourceAdapter` with a stable `provider_id`, a `frozenset` of `connection_check`, `search`, and `versioned_evidence` capabilities as applicable, an async `check_connection()` method that does not send ticket content, and an async `search(ticket_text)` method that returns bounded evidence records. Register a provider factory with `KnowledgeSourceRegistry`; the host application must also add its reviewed setup and consent path before enabling that provider. A registry entry by itself does not expose a connector in the Setup UI or make it production-ready.

## Failure behavior

- Raise `ITSMConfigurationError` when required configuration or permissions are missing.
- Raise `ITSMRequestError` for a provider response known to have failed.
- Raise `ITSMOutcomeUnknown` (or a provider-specific subclass) when a write might have succeeded but its result cannot be confirmed. The caller must inspect the ticket and must not retry blindly.
- Do not retry non-idempotent writes automatically. Bounded retries are appropriate only for safe reads or provider-documented idempotent operations.
- Disable redirects for requests carrying credentials. Use HTTPS for remote providers and reject URL credentials, unexpected ports, query strings, and fragments.
- Return sanitized, bounded errors. Avoid including response bodies, authorization headers, tokens, or full ticket contents.

## How to add an ITSM connector

1. Add a provider-specific configuration type with secret fields excluded from representation and serialization.
2. Implement `ITSMAdapter` and declare the exact capabilities the connector supports. Do not advertise queue reads, refresh, or public replies unless each operation is implemented and verified.
3. Register an ITSM provider with `ITSMConnectorRegistry`, or a read-only knowledge provider with `KnowledgeSourceRegistry`; unknown names must continue to fail closed. Do not load tenant-selected Python modules or arbitrary entry points.
4. Add synthetic HTTP fixtures and contract tests for bounded pagination, malformed responses, unauthorized access, rate limits, stale source data, public/private reply visibility, and uncertain write outcomes.
5. Keep connection discovery read-only. Test least-privilege scopes and document the vendor role needed for each capability.
6. Add setup UI and documentation only after the adapter and its tests pass. Live validation must use a test tenant with synthetic tickets.

## Knowledge and model connectors

Knowledge retrieval supports an operator-selected local folder and a read-only, scope-limited Confluence Cloud adapter. New remote sources should implement `KnowledgeSourceAdapter`, return the existing evidence shape, state their read-only capabilities, and keep source identity/version metadata for review. Confluence search sends up to eight minimized ticket terms only after explicit consent bound to the site and space selection. It caps result and response sizes, uses fixed API paths, rejects redirects, validates server-returned content IDs, rechecks page status and space, and preserves version metadata in evidence. Search terms may still include sensitive words; they are not anonymized. The interface contract does not yet provide hosted secret delivery, tenant isolation, webhook freshness, or a production approval registry. Model providers are adapters in `backend/app/providers.py`, but credentials are local configuration rather than runner-scoped secret references.

## Before a connector is production-ready

- Confirm current vendor documentation, API versions, data residency, rate limits, and least-privilege permissions.
- Define request timeouts, retry rules, pagination limits, duplicate detection, and webhook replay handling.
- Bind approvals to an immutable ticket and draft snapshot. Re-fetch the ticket immediately before external writes.
- Provide reconciliation for timeouts after a write, audit the actor and operation, and prove secrets are redacted from logs.
- Run a synthetic test-tenant pilot and record the tested API behavior and limitations.
