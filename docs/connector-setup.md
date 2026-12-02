# Connector and workspace setup

Support Workflow Studio treats an ITSM system as a source of support requests and, where implemented, a destination for a human-approved reply. A connector must map its provider's records into the shared `CaseRecord` shape. It must preserve the upstream ticket key, source identity, timestamps, requester text, priority, impact and state, while keeping raw untrusted text distinguishable from verified evidence.

## Connector contract

`backend/app/connector_sdk.py` defines the versioned `ITSMAdapter` protocol, and the app routes use it for queue reads, request refreshes, connection checks, and public replies. An adapter owns provider-specific configuration and API details. It implements:

- `validate_connection` — confirm credentials and access without changing a ticket.
- `list_queue_cases` — return a bounded page of normalized open requests.
- `get_request_details` — refresh the exact source ticket before any write.
- `publish_public_reply` — post only the already human-approved response and report a confirmed comment ID or an unknown outcome.

Jira Service Management and ServiceNow are registered with `ITSMConnectorRegistry`; `create_itsm_adapter()` delegates to that explicit registry and rejects every unimplemented provider ID. Jira advertises `workspace_discovery`, `queue_discovery`, `queue_read`, `request_refresh` and `public_reply`. ServiceNow advertises workspace and queue discovery, queue reads, and request refresh only; its public-reply method is deliberately disabled until it has been verified against a test instance. The integration-status endpoint reports capabilities only when the corresponding connector is configured and external ITSM use is enabled. Connector implementations are trusted in-process code; the application does not load tenant-selected plugins.

Each adapter must validate HTTPS endpoints and resource identifiers, set request timeouts, bound pagination and response sizes, treat requester content as untrusted, and avoid logging credentials or ticket bodies. Jira reads retry HTTP 429 responses at most twice only when `Retry-After` is valid and the requested wait is no more than five seconds; longer or missing retry instructions are returned to the caller without an early retry, following Atlassian's [Jira Cloud rate-limit guidance](https://developer.atlassian.com/cloud/jira/platform/rate-limiting/). Writes are never automatically retried: a timed-out or ambiguous write must raise the shared `ITSMOutcomeUnknown` error and be checked in the ITSM before any retry. Connection and read errors should use `ITSMConfigurationError` or `ITSMRequestError` so the common API layer can handle provider failures consistently.

Provider capabilities are explicit. Queue reads and public replies are separate. Connectors must declare whether they can read queues, refresh ticket snapshots, and publish comments. The UI must not show a capability as available until the adapter has a working implementation.

## Current support

Jira Service Management Cloud is the first and only live ITSM adapter. Open **Setup** in the app to enter its site URL, account email and API token, then use **Find service desks** and select a service desk and queue. Discovery is read-only and keeps the submitted token in memory only; final save checks access to the chosen queue before persisting settings. The token is saved only by the local backend in the ignored `.env` file; the setup API never returns it. Service-desk discovery uses Jira's [Get service desks](https://developer.atlassian.com/cloud/jira/service-desk/rest/api-group-servicedesk/) operation; queue discovery uses the same API group and requires service-desk agent access. Manual numeric IDs remain available as a fallback. Use **Sync Jira queue** to refresh the workbench. Public comments require approval of the exact draft and a separate publish action. The publisher refreshes the ticket and rejects changed source content.

For a self-hosted Compose installation, the Jira token may instead be provided in the ignored local file `secrets/jsm_api_token`. Set `JSM_API_TOKEN_FILE=/run/secrets/jsm_api_token` in the host `.env`; Compose mounts `./secrets` read-only at `/run/secrets`. Confluence and ServiceNow credentials can use `secrets/confluence_api_token` and `secrets/servicenow_client_secret` with their corresponding `*_FILE` variables. Leave each direct secret value empty when using a file. The UI does not show file paths or secret values. These optional files are customer-managed mounts on the self-hosted machine; see [self-hosted secret files](self-hosted-container.md#optional-local-secret-files).

Setup accepts either an operator-selected local knowledge directory with its approved-source manifest or a read-only Confluence Cloud site and comma-separated space-key allowlist. For Confluence, enter an API token and click **Check Confluence connection** to perform a bounded read-only site check. That check sends no ticket text, does not run when saving Setup, and does not prove each selected space contains matching pages. Before saving, explicitly approve sending up to eight minimized search terms from ticket text to the selected Confluence site and spaces. Terms are not anonymized. Searches are restricted to current pages in the selected spaces; fetched pages are rechecked for current status and space membership. Page HTML is reduced to bounded text and treated as untrusted evidence. The application never follows Confluence-provided pagination or links and never writes to Confluence. The local prototype stores the token in its ignored `.env` file; this is not the hosted runner secret store.

The UI exposes the auto-triage opt-in, polling interval, per-poll limit and phrase rules for N1 and N3/N3+ provisional routing. Operator phrases add to built-in routing signals, including baseline security and broad-impact cues; tickets that do not match default to N2 investigation. Automatic triage creates drafts only. The same local setup panel can select demo, OpenAI-compatible, Anthropic, or loopback Ollama model settings; Docker deployments can additionally use the explicitly enabled private Compose Ollama service. It validates the configuration without sending a prompt. After saving, **Check model connection** makes a read-only provider catalog request to check endpoint reachability, credentials, and selected-model availability. It sends no prompt or ticket content and does not run inference, so it does not prove that a support workflow can complete successfully. External model use requires consent for the selected provider and endpoint; changing either requires fresh consent and a key scoped to that destination. Model keys are saved to the local ignored `.env` file and never read back to the UI. The canvas resolves local references and can execute a published version only when it matches the supported linear starter sequence, the selected case is linked to its configured ITSM source, and the current connector, knowledge, and model bindings still match. Execution reuses the existing review runtime; human approval and external publication remain separate. ServiceNow currently supports read-only incident intake and draft-only runs; it has no external publish capability and has not been validated against a tenant. Arbitrary graph execution, distributed OAuth installation, a runner-owned managed secret store, and hosted model credential delivery are not implemented; do not treat another provider as available until its adapter is built and verified.

Setup can also configure optional **Council** and **Independent judge** review profiles using separate OpenAI-compatible or Anthropic destinations. **Check model connection** sends only the selected model name and API key for an availability check; it sends no prompt or ticket content and does not run inference. Saving a profile stores its key in the runner's local ignored `.env` file. Each profile has its own explicit consent for ticket content; the profile remains unavailable to workflow inference until its destination-bound key and consent both match. This local runner Setup is not hosted secret delivery.

When a workflow requests a JSON Schema response, the runner passes the schema to OpenAI and Groq chat-completion endpoints, the Anthropic Messages API, and local Ollama. Ollama Cloud currently does not support constrained structured outputs; for that endpoint the runner asks for JSON and applies the application's own parsing and workflow checks. A schema constrains response shape where the provider supports it; it does not verify factual correctness. See the provider documentation for [Anthropic structured outputs](https://platform.claude.com/docs/en/build-with-claude/structured-outputs) and [Ollama structured outputs](https://docs.ollama.com/capabilities/structured-outputs).

Setup also sets a hard per-request prompt-content ceiling (UTF-8 bytes, default 65,536; allowed range 4,096–524,288). The runner checks the combined system instructions and prompt before constructing a provider client, rejecting an oversized request before network activity. This protects against unexpectedly large payloads but does not calculate exact tokens or provider cost.

## Knowledge sources

Jira triage requires either an operator-selected local directory containing approved Markdown or text files and the `.support-workflow-approved-sources.json` allowlist, or the configured Confluence source above. The manifest is version 1 and contains an `approved_sources` array. Every record must include a relative `.md` or `.txt` `path`, `approval_status: "approved"`, a non-empty `owner_ref`, a non-empty ISO 8601 `approved_at` value, and a non-empty `approval_evidence_ref`. For example:

```json
{
  "version": 1,
  "approved_sources": [
    {
      "path": "runbooks/access-reset.md",
      "approval_status": "approved",
      "owner_ref": "support-team",
      "approved_at": "2026-11-27T12:00:00Z",
      "approval_evidence_ref": "change-record-123"
    }
  ]
}
```

The `approved_at` value must be a valid timezone-aware ISO 8601 timestamp. Replace every example value with the real approval record for the source; the example is not evidence of approval. The application reads only allowlisted local files, with limits on file count and size. Choose the source in **Setup**. Knowledge sources are used as evidence, not as permission to perform an external action. Confluence search follows the [official Confluence Cloud Search content API](https://developer.atlassian.com/cloud/confluence/rest/v1/api-group-content/) and Atlassian's [REST API guide](https://developer.atlassian.com/cloud/confluence/using-the-rest-api/).

## Extend the adapter

Implement the connector behind the same normalized provider interface. Add contract tests for connection validation, pagination, field mapping, source snapshot changes, API failure, timeout, duplicate delivery and public-write outcomes. Keep provider credentials in a server-side secret store. Do not add secrets or tenant data to the public repository, browser storage, screenshots, logs, synthetic fixtures or model prompts.

An operator interface for installing and configuring adapters needs to pair provider-specific auth with a local secret store, capability discovery and the same read/write approval boundaries. A generic URL-and-token form alone cannot safely configure unrelated ITSM APIs.
