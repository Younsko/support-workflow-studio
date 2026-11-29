<h1 align="center"><img src="docs/media/readme-banner.svg" alt="Support Workflow Studio" width="100%"></h1>

<p align="center"><strong>An open-source studio for designing, running, and governing support automation workflows.</strong><br>
From incoming requests to evidence-based drafts, with a human decision before any external publication.</p>

<p align="center">
  <a href="https://github.com/Younsko/support-workflow-studio/actions/workflows/ci.yml"><img alt="Build and tests" src="https://github.com/Younsko/support-workflow-studio/actions/workflows/ci.yml/badge.svg"></a>
  &nbsp; · &nbsp; <a href="#demo">Demo</a>
  &nbsp; · &nbsp; <a href="#quick-start">Quick start</a>
  &nbsp; · &nbsp; <a href="docs/architecture.md">Architecture</a>
  &nbsp; · &nbsp; <a href="LICENSE">MIT license</a>
</p>

## Demo

This 14-second motion design follows a synthetic support request from intake through triage, approved guidance, agent review, a quality gate, human approval, and a separate Jira publication step. It is an animated product vision, not a screen recording of the current app.

https://github.com/user-attachments/assets/18cb1554-ef74-4db2-bff0-190f19234f6e

[Watch or download the full English demo](motion_demo/support-workflow-demo.mp4) · [Editable OpenMotion source project](motion_demo/Signal-Path-OpenMotion-English.zip)

## Vision

Support Workflow Studio makes support automation understandable and governable. Each step has a clear responsibility, its inputs are visible, and consequential decisions can be reviewed.

Teams should be able to connect an ITSM, approved knowledge sources, and hosted or local models, then shape automations in a visual canvas. The same foundation is intended to support routine level-one requests, specialist investigations, engineering escalations, and more advanced operations workflows.

The product is moving toward team workspaces, durable runs, a customer-controlled runner, a broader connector catalog, chat entry points such as Teams or Slack, and stronger governance. These are roadmap goals; see the [SaaS readiness plan](docs/saas-readiness.md) for what exists today and what remains.

## The support workflow

```mermaid
flowchart LR
    A[Incoming ticket] --> B[Normalize and triage]
    B --> C[Search approved knowledge]
    C --> D[Draft response]
    D --> E[Independent verification]
    E --> F{Quality score ≥ 9/10?}
    F -- No: revise --> D
    F -- Yes --> G[Human approval]
    G --> H[Explicit Jira publication]
```

The runtime prepares a draft from a ticket and available knowledge. Deterministic checks, an independent verifier, and specialist review lanes assess the response. A person can approve, edit, or reject it. Publishing to Jira Service Management is a separate action and rechecks the ticket state before writing.

The canvas can save and publish immutable workflow versions. Today, only the constrained linear starter flow is executable. Run it against Jira after matching the Jira, knowledge, and model connections to the local configuration; unsupported graphs are rejected before external work begins. A separate synthetic test run exercises the published starter flow against local fictional ticket data, bundled knowledge, and the deterministic Demo provider without contacting external services.

## What the prototype includes

- **Visual canvas:** configurable steps, node palette, inspector, validation, version history, and draft creation from a published version.
- **Bounded execution:** strict compilation of the starter flow, configuration and fingerprint checks, immutable version binding, local idempotency keys, and persisted stage timing for published runs.
- **Safe first run:** publish the starter flow and test it with a local synthetic ticket before connecting Jira or a knowledge service. The test mode is pinned to bundled knowledge and the Demo provider; it cannot request a model council or publish an external reply.
- **Support orchestration:** level-one through level-three-plus triage, specialist investigation lanes, an architect/critic/revision loop with a quality threshold, independent verification, and evidence references.
- **Knowledge sources:** an operator-approved local folder or read-only, scope-limited Confluence search with explicit consent.
- **Model providers:** deterministic demo mode, local Ollama, Ollama Cloud through its compatible API, and compatible OpenAI or Anthropic APIs, configured locally with destination-scoped credentials and explicit external-inference consent.
- **Human control:** approve, edit, or reject a draft; re-review edits; and publish to Jira in a separate step. Low-quality drafts are blocked, and uncertain write outcomes are not retried automatically.
- **Retention governance preview:** Owners and admins can save a workspace-scoped, versioned retention proposal and review its metadata-only change history. Enforcement remains disabled; no ticket or run data is deleted or scheduled for deletion.
- **Bilingual application UI:** English and French translations for the application, setup, and workflow canvas.

## Quick start

The demo uses synthetic tickets and a synthetic knowledge base. Python 3.11+ and Node.js 20+ are required.

```sh
git clone https://github.com/Younsko/support-workflow-studio.git
cd support-workflow-studio
python -m venv .venv
.venv/bin/python -m pip install -e .
npm --prefix frontend ci
npm --prefix frontend run build
.venv/bin/python -m uvicorn app.main:app --app-dir backend
```

On Windows, replace `.venv/bin/python` with `.venv\Scripts\python.exe`.
Open [http://127.0.0.1:8000](http://127.0.0.1:8000), select the synthetic sample ticket, and start the workflow. Demo mode needs no model API key or Jira account.

On Windows, an already prepared development environment can start this isolated demo with one command:

```sh
python backend/scripts/run_demo.py
```

It starts with the deterministic Demo provider, clears inherited connector and runner credentials—including mounted-secret file paths—for that process, binds the server to loopback, and stores synthetic state and any settings you later save under the ignored `.local/demo` directory. With the defaults, it makes no Jira, ServiceNow, Confluence, model, or control-plane requests and does not install dependencies. Setup still lets you opt into a connection later; its checks and runs then follow the normal consent and approval rules. It uses port 8000 when available, or automatically chooses the next free loopback port through 8099 and prints the URL. Pass `--port 8018` to pin a port; the launcher will explain if that port is already occupied. For a fresh clone, follow the dependency setup above first.

If you intentionally configure a test connector or model in **Setup**, restart with `python backend/scripts/run_demo.py --use-saved-settings` to load those saved values. This can send ticket text or minimized search terms to the configured service; verify each destination and its consent before running tickets. This option still keeps the demo's SQLite database local and does not enroll a remote runner.

To test the published canvas path without external connections, keep the Demo provider selected, open **Workflows**, validate and publish the starter flow, then choose **Test with sample**. The synthetic run appears in the inbox for human review. After approval, a separate **Simulate publication** action records that final step in the run history; it never writes to Jira, ServiceNow, or another ITSM.

For a local container preview, see the [self-hosted Compose guide](docs/self-hosted-container.md). It binds to loopback and keeps workflow state in a named local volume. An optional Compose overlay can use a separate PostgreSQL volume for a fresh single-host runner; it is not multi-tenant SaaS and does not migrate existing SQLite ticket/run data.

To connect Jira Service Management or a knowledge source, start with the [connector setup guide](docs/connector-setup.md). Keys stay on the local machine in the Git-ignored `.env` file. External model use requires explicit consent to send the data required by the selected provider.

The model setup screen can check a saved provider/model through a read-only catalog request. That check sends no ticket or prompt and does not run inference.

## Design and motion

The application is built with React, TypeScript, and CSS. The visual direction was guided by the **Impeccable** design plugin, with the implementation kept in the project’s own components and styles. The workflow film was composed in code with **OpenMotion** and its Decision Tree template. Its editable source project is included; the user-supplied music track is not part of the source archive.

## Architecture and current limits

Workflow definitions, the support runtime, ITSM adapters, model providers, and the metadata-only control plane are separate parts of the system. Demo records are synthetic. The support application remains a local, single-operator prototype by default, with workflow and run state in SQLite. Its experimental opt-in OIDC flow exchanges the organization sign-in for a short-lived workspace/runner token, enforces a route role matrix, and rechecks current membership, role, and runner status with the control plane on each protected request. Approval/publication audit events record an HMAC-pseudonymous actor ID and role. SQLite and Postgres runtime and workflow-registry rows now carry workspace scope, and scoped store instances isolate reads and writes in shared-database tests; the support runner UI still selects one configured workspace/runner per installation. The separate control-plane console has a workspace selector, but there is no unified hosted router across runner installations. Control-plane outages fail closed on protected routes; request latency and capacity for these checks have not been measured. Jira publication performs an additional authorization recheck immediately before the external write. The standalone control-plane console and API manage workspace membership and runner metadata in a separate database. See the [control-plane foundation notes](docs/control-plane-foundation.md) for setup and the opt-in limits.

This project does not yet claim production SaaS or large-scale readiness. SQLite is the default store; an opt-in Postgres runner database stores runtime state and versioned workflow definitions with workspace-scoped rows. Shared-database isolation is covered by synthetic store tests, but Postgres migrations and concurrency were not run against a live service in this worktree. The Compose package is a local installation preview, not a hosted team service. The enrolled runner can deliver allowlisted workflow lifecycle metadata through a durable at-least-once outbox to the separate control-plane audit view; ticket text, drafts, evidence, and credentials are excluded. Owners and admins can manually rotate runner credentials with a bounded 15-minute overlap; automatic renewal is not implemented. Remaining work includes multi-workspace app routing, distributed API coordination, private data paths, observability, tested backups and restore drills, configured identity-provider and runner deployment tests, and measured load capacity. Per-request authorization adds a control-plane round trip to each protected API operation and is not load-tested. Published-run checkpoints can restore a pending review packet without repeating model calls; human approval and external publication remain separate. Jira publication performs an additional authorization recheck immediately before the external write. The [private browser-to-runner channel design](docs/private-data-channel-design.md) describes its security and key-management gates; the channel itself is not implemented. See the [SaaS readiness plan](docs/saas-readiness.md), [operations and recovery draft](docs/operations-recovery.md), and [threat model](docs/threat-model.md) for details.

## Development

Backend tests use synthetic data:

```sh
python -m pytest backend/tests -q
python -m ruff check backend/app backend/tests
npm --prefix frontend run build
```

For UI development, start FastAPI and run `npm --prefix frontend run dev` in a second terminal. Vite proxies `/api` to the local backend. See the [connector development guide](docs/connector-development.md), [backend tests](backend/tests), and [CI workflow](.github/workflows/ci.yml).

### Workspace console preview

To preview the separate workspace console, start the control-plane API in one terminal:

```sh
cd backend
python -m uvicorn app.control_plane.api:app --host 127.0.0.1 --port 8001
```

Then start its Vite page in another terminal from the repository root:

```sh
npm --prefix frontend run dev:control-plane
```

Open `http://127.0.0.1:5174/control-plane.html`. With no identity-provider configuration, the page shows the setup state; signing in and managing a workspace requires Postgres and the OIDC settings described in the [control-plane notes](docs/control-plane-foundation.md). This preview does not authenticate or authorize the ticket application.

## License

The application code is distributed under the [MIT license](LICENSE). Music credits for the demo are documented in the [motion film notes](motion_demo/README.md).
