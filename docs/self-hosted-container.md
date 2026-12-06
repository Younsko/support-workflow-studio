# Self-hosted container preview

This Compose package runs the local support runner on one customer-controlled machine. By default, it is a single-operator local preview bound to `127.0.0.1`. An optional experimental OIDC mode can bind this runner to one control-plane workspace and runner identity, enforce workspace roles on runner APIs, and report metadata-only heartbeats and audit events. The app persists local workflow state in a named Docker volume, runs as a non-root user, drops Linux capabilities, and uses a read-only container filesystem. To preserve the app's loopback-only guard across Docker's local port forwarding, Compose assigns a dedicated private subnet and the API trusts only that network's gateway address when the request Host is still a loopback hostname. Do not publish the app port on another interface. Remote team access requires the optional OIDC mode and a separately secured HTTPS reverse proxy; the runner remains an experimental, one-workspace-per-runner deployment, not a production multi-tenant service.

## Prerequisites

- Docker Engine with the Compose plugin, or Docker Desktop with Compose enabled.
- A machine where local operators can access `http://127.0.0.1:8000`.

If `172.29.241.0/24` conflicts with a local VPN or Docker network, set both `SUPPORT_COMPOSE_SUBNET` and `SUPPORT_TRUSTED_LOCAL_CLIENT_IP` in the shell or Compose `.env` before starting. The trusted address must be the gateway inside the selected subnet; the app accepts only that exact source address and loopback Host names. A different Host header is still rejected.

### Remote HTTPS entry with Caddy

For a one-host team preview, [`deploy/Caddyfile.example`](../deploy/Caddyfile.example) sends the support runner and workspace console through separate HTTPS hostnames while leaving both Compose ports bound to loopback. Run Caddy on the host and replace the example names with DNS records that resolve to it. Caddy provisions and renews certificates automatically when public DNS and ports 80/443 are reachable. See the [Caddy automatic HTTPS requirements](https://caddyserver.com/docs/automatic-https).

Use the matching exact origins in the ignored Compose `.env` file:

```dotenv
CONTROL_PLANE_PUBLIC_URL=https://workspace.example.com
CONTROL_PLANE_OIDC_REDIRECT_URI=https://workspace.example.com/api/v1/auth/callback
CONTROL_PLANE_ALLOWED_ORIGINS=https://workspace.example.com,https://support.example.com
SUPPORT_CONTROL_PLANE_API_URL=https://workspace.example.com
SUPPORT_RUNNER_ALLOWED_HOSTS=support.example.com
SUPPORT_RUNNER_ALLOWED_ORIGINS=https://support.example.com
```

Keep the remaining OIDC issuer, audience, session issuer, and JWKS values consistent with the identity configuration shown by the workspace console. The runner must trust only the actual proxy source addresses through `SUPPORT_TRUSTED_PROXY_IPS`; inspect the source IP seen by each container before enabling remote access, and never set this to `*`. Caddy preserves the incoming `Host` and sets the forwarded host/protocol headers by default; the Compose services trust forwarded headers only from their configured proxy ranges. Keep `Authorization` forwarding intact for runner sessions. Do not enable request-body or query-string logging on either proxy site because authentication callbacks and session actions are sensitive. This example does not add authentication by itself: keep the runner auth configuration enabled and verified before exposing either hostname.

For remote access through a reverse proxy, keep port `8000` bound to loopback and set `SUPPORT_TRUSTED_PROXY_IPS` to the exact IP address or addresses from which Uvicorn receives proxy connections. Its Compose default trusts only the configured network gateway plus IPv4 and IPv6 loopback; when `SUPPORT_TRUSTED_PROXY_IPS` is unset, that gateway follows `SUPPORT_TRUSTED_LOCAL_CLIENT_IP`. If the proxy reaches the runner from a different address, set `SUPPORT_TRUSTED_PROXY_IPS` explicitly; never use `*`. The proxy must overwrite `X-Forwarded-Proto` with `https`, preserve the approved public `Host`, and forward only the required application paths. The browser must use HTTPS, and `SUPPORT_RUNNER_ALLOWED_HOSTS` / `SUPPORT_RUNNER_ALLOWED_ORIGINS` must match the public runner hostname and browser origin. Confirm the actual proxy source IP on the deployment host before enabling remote access. Uvicorn only uses forwarded scheme/client headers from configured trusted proxy addresses ([Uvicorn settings](https://uvicorn.dev/settings/)).

## Start

From the repository directory, start the service:

```powershell
docker compose up --build --detach
```

Open `http://127.0.0.1:8000`. The default provider is deterministic demo mode and the UI serves from the same origin as the API. Configure Jira, approved knowledge, and a model in Setup only after reviewing the data flow and the selected services' access. Do not put credentials in the image, Compose file, or source control.

For Ollama in Docker, use the optional [Ollama Compose overlay](provider-setup.md#local-ollama-in-docker) (see the provider setup guide). It runs Ollama without publishing port 11434 and connects it to the runner through an internal Compose network.

## Run the team control plane on the same host

The optional `compose.control-plane.yaml` adds the separate account, workspace, invitation, runner-metadata, and audit service plus its own PostgreSQL database. The runner database and control-plane database use different Compose services, credentials, and named volumes. Neither database publishes a host port. This is a one-host self-managed deployment example, not the hosted SaaS service or a large-scale deployment.

Before starting the control plane:

1. Copy `.env.example` to the ignored `.env` file and set the `CONTROL_PLANE_*` values for your OIDC provider and public HTTPS origin. Register the exact `CONTROL_PLANE_OIDC_REDIRECT_URI` with that provider. Keep the existing runner values pointed at the same control-plane HTTPS URL and at the exact runner hostname/origin.
2. Set a URL-safe password for `SUPPORT_WORKFLOW_POSTGRES_PASSWORD`. Generate a separate control-plane password and database URL into ignored files; Compose and the application read them as mounted secrets rather than environment values. Generate the control-plane audit key once and keep it stable across restarts and backups:

   ```powershell
   New-Item -ItemType Directory -Force .\secrets | Out-Null
   python -c "from pathlib import Path; import secrets; p=secrets.token_urlsafe(32); Path('secrets/control-plane-postgres-password').write_text(p, encoding='utf-8'); Path('secrets/control-plane-database-url').write_text(f'postgresql://support_control_plane:{p}@support-workflow-control-plane-postgres:5432/support_control_plane', encoding='utf-8'); Path('secrets/control-plane-audit-hash-key').write_text(secrets.token_urlsafe(48), encoding='utf-8')"
   ```

   This command uses the default control-plane database name and user from `.env.example`; update the URL if you customize either value. Use your deployment secret manager instead of local files in production.
3. Generate an RSA private key of at least 2048 bits and save it as `secrets/control-plane-session-signing.pem`. For example, with OpenSSL already available:

   ```powershell
   New-Item -ItemType Directory -Force .\secrets | Out-Null
   openssl genpkey -algorithm RSA -pkeyopt rsa_keygen_bits:3072 -out .\secrets\control-plane-session-signing.pem
   ```

   The Compose service mounts `./secrets` read-only and reads this key through `CONTROL_PLANE_SESSION_SIGNING_PRIVATE_KEY_PEM_FILE`; the public key is published through the control-plane JWKS endpoint. Protect and back up the key separately from the databases.
4. Put a TLS reverse proxy in front of the host ports. Route the portal hostname to `127.0.0.1:8001` and the runner hostname to `127.0.0.1:8000`. Preserve cookies and required headers, redact runner bearer headers from logs, and configure the exact browser origin, runner hostname, and proxy peer values. Set `SUPPORT_TRUSTED_PROXY_IPS` to the exact IP address or addresses from which the two services see proxy traffic; forwarded HTTPS headers are ignored from any other peer. Do not expose either port directly to the internet.

Then start both applications and both isolated databases:

```powershell
docker compose -f compose.yaml -f compose.postgres.yaml -f compose.control-plane.yaml up --build --detach
```

Only configure SMTP (`CONTROL_PLANE_PUBLIC_URL`, `CONTROL_PLANE_MAIL_FROM`, and `CONTROL_PLANE_SMTP_*`) when the mail service is ready to deliver invitations. Keep the password in a deployment secret manager, or save it as `secrets/control-plane-smtp-password` and set `CONTROL_PLANE_SMTP_PASSWORD_FILE=/run/secrets/control-plane-smtp-password`. The application rejects setting both password sources at once. Without SMTP, raw invitation tokens are intentionally unavailable in production mode. The Compose configuration check does not validate OIDC credentials, TLS routing, SMTP delivery, key correctness, backups, or real Jira/Confluence behavior.

## Optional PostgreSQL runner

The default Compose command above uses SQLite for a quick local preview. For a fresh single-host runner with Postgres-backed cases, runs, leases, journals, outbox, monitor state, and workflow definitions, create the two runner database secret files before starting the overlay. The database password stays in a file, and the URL file is read by the runner from `/run/secrets`:

```powershell
New-Item -ItemType Directory -Force .\secrets | Out-Null
python -c "from pathlib import Path; import secrets; p=secrets.token_urlsafe(32); Path('secrets/support-workflow-postgres-password').write_text(p, encoding='utf-8'); Path('secrets/support-workflow-database-url').write_text(f'postgresql://support_workflow:{p}@support-workflow-postgres:5432/support_workflow', encoding='utf-8')"
```

This uses the default database name and user in `.env.example`; change the URL if you customize those non-secret values. Keep `./secrets` outside source control and use a deployment secret manager for production. Then start the overlay:

```powershell
docker compose -f compose.yaml -f compose.postgres.yaml up --build --detach
```

The overlay starts the app only after the database health check succeeds. PostgreSQL has no published host port; it is reachable only over the Compose network. The app and database use persistent named volumes. Protect the ignored `.env` file, Docker access, and both volumes as local production data. The overlay pins the official PostgreSQL image to `17.12-alpine3.24`; see the [official Postgres image](https://hub.docker.com/_/postgres).

This overlay is for a **fresh deployment**. On startup, the app checks the existing SQLite runtime database read-only and refuses the switch if it finds tickets, runs, claims, checkpoints, monitor state, setup proofs, usage records, retention settings, or a runner binding. That check prevents those records from silently disappearing from the active view; it does not migrate them. Only workflow-definition registry content has a one-time import path. Stop the SQLite runner, back it up, and plan a reviewed state migration before switching. Postgres also does not provide encryption at rest, scheduled backups, or production recovery guarantees here. Run the backup and restore drills in the [operations guide](operations-recovery.md), and do not treat this single-host configuration as hosted multi-tenant SaaS.

## Optional local secret files

Compose can read supported API credentials from customer-managed files under the ignored project-local `./secrets/` directory. This is an optional self-hosted file mount; it does not use Docker Swarm secrets or a hosted secret service. Compose bind-mounts `./secrets` read-only at `/run/secrets`. If the directory is absent, Compose's short bind-mount syntax creates an empty host directory, so the deployment remains runnable without secret files. To use a file, set its corresponding `*_FILE` variable in the ignored project `.env` to the path inside the container.

| Credential | Host file | `.env` variable |
| --- | --- | --- |
| Primary model API key | `secrets/model_api_key` | `MODEL_API_KEY_FILE=/run/secrets/model_api_key` |
| Groq API key | `secrets/groq_api_key` | `GROQ_API_KEY_FILE=/run/secrets/groq_api_key` |
| Ollama Cloud API key | `secrets/ollama_api_key` | `OLLAMA_API_KEY_FILE=/run/secrets/ollama_api_key` |
| Runner audit hash key | `secrets/runner-audit-hash-key` | `SUPPORT_RUNNER_AUDIT_HASH_KEY_FILE=/run/secrets/runner-audit-hash-key` |
| Runner Postgres password | `secrets/support-workflow-postgres-password` | Read by Postgres image through `POSTGRES_PASSWORD_FILE` in the Postgres overlay |
| Runner Postgres URL | `secrets/support-workflow-database-url` | Read by runner through `SUPPORT_WORKFLOW_DATABASE_URL_FILE` in the Postgres overlay |
| Council model API key | `secrets/council_api_key` | `COUNCIL_API_KEY_FILE=/run/secrets/council_api_key` |
| Judge model API key | `secrets/judge_api_key` | `JUDGE_API_KEY_FILE=/run/secrets/judge_api_key` |
| Jira Service Management API token | `secrets/jsm_api_token` | `JSM_API_TOKEN_FILE=/run/secrets/jsm_api_token` |
| ServiceNow OAuth client secret | `secrets/servicenow_client_secret` | `SERVICENOW_CLIENT_SECRET_FILE=/run/secrets/servicenow_client_secret` |
| Confluence API token | `secrets/confluence_api_token` | `CONFLUENCE_API_TOKEN_FILE=/run/secrets/confluence_api_token` |

Create only the files you need, with one credential per file. For example, on PowerShell:

```powershell
New-Item -ItemType Directory -Force secrets
Set-Content -NoNewline secrets/model_api_key 'your-key'
```

In the ignored project `.env`, set `MODEL_API_KEY_FILE=/run/secrets/model_api_key` (or uncomment the matching example in `.env.example` when making a local `.env` copy). Then start or recreate the service with `docker compose up --build --detach`. Do not also set the matching value variable (such as `MODEL_API_KEY`) in the host `.env`; a file source and a non-empty value source conflict. Keep credentials out of `.env.example`, Compose output, logs, screenshots, and source control. The root `secrets/` directory is ignored by Git. These mounts are customer-controlled files on the self-hosted machine; protect them with appropriate host filesystem permissions and backups.

The Setup UI never displays secret-file paths or values. A mounted credential is available to the backend only through its configured environment variable and file path. The application reads supported `*_FILE` settings as bounded UTF-8 secrets and removes surrounding whitespace. Changing a file requires recreating the container for a reliable refresh. Other settings remain configured through their documented environment variables or Setup.

## Optional workspace sign-in

In the control-plane **Runners** view, save the runner's public application URL and choose **Generate and copy runner config**. The console uses its public signing issuer/JWKS metadata, derives the exact host and origin allowlists from that URL, and generates a random audit hash key in the browser session. The key is not sent to or stored by the control plane; keep it stable in the runner's ignored `.env` or secret store. The one-time enrollment credential remains separate and is entered after deployment in **Setup → Runner connection**.

The control-plane console can enroll a runner for one workspace. To connect this Compose runner, put the following values in the host project's ignored `.env` file before starting it: `SUPPORT_RUNNER_AUTH_ENABLED=true`, `SUPPORT_WORKSPACE_ID`, `SUPPORT_RUNNER_ID`, `SUPPORT_CONTROL_PLANE_API_URL`, `SUPPORT_RUNNER_SESSION_ISSUER`, `SUPPORT_RUNNER_SESSION_JWKS_URI`, `SUPPORT_RUNNER_ALLOWED_HOSTS`, `SUPPORT_RUNNER_ALLOWED_ORIGINS`, and a stable random `SUPPORT_RUNNER_AUDIT_HASH_KEY` of at least 32 bytes. `compose.yaml` passes these values to the container. The identity issuer, JWKS URI, control-plane API URL, runner hostname, and browser origin must match the deployed HTTPS endpoints. Keep the browser and runner origins explicitly allowlisted. The reverse proxy must forward the `Authorization` header to the runner for validation, redact it from access/error logs, and expose only the intended runner paths.

After creating the runner enrollment in the control-plane console, copy its one-time credential directly into the runner's **Setup → Runner connection** field. The runner stores it in the ignored local settings file and uses it for metadata-only heartbeat and audit delivery. Add the support app's HTTPS origin to the control plane's `CONTROL_PLANE_ALLOWED_ORIGINS`, and allow the identity provider's discovery, token, and JWKS endpoints to be called from the browser origin. Keep `SUPPORT_RUNNER_AUTH_ENABLED` off until all identity and origin settings are correct; an enabled but incomplete configuration fails closed at startup. Each installation is bound to one workspace and runner. This experimental path does not provide hosted multi-tenant routing, centralized secret delivery, or production deployment hardening. Encrypted browser-to-runner review and an opaque control-plane relay are implemented, but they still need validation in an authenticated browser deployment. Credential renewal behavior depends on runner enrollment mode; deployment-injected credentials remain deployment-managed.

The Setup screen writes operator settings to `settings.env` inside the named `workflow-state` volume; SQLite workflow state uses that same volume. The container root filesystem stays read-only. Keep the Docker volume within the intended local trust boundary, back it up before upgrades, and use the documented offline SQLite backup/restore procedure.

## Operate

```powershell
docker compose ps
docker compose logs --tail 100 support-workflow-studio
docker compose stop
docker compose up --detach
```

To build a fresh image after pulling code, run `docker compose build --pull` and then `docker compose up --detach`. Do not remove the named volume during routine upgrades. Removing the Compose project with `docker compose down --volumes` permanently deletes its local workflow state.

## Current limits

- The default Compose command uses SQLite. The optional [`compose.postgres.yaml`](../compose.postgres.yaml) overlay starts a persistent single-host PostgreSQL service for runtime and workflow-definition state; it has not been started or tested against a live engine in this environment.
- The Setup UI persists its credentials in the local Docker volume. They are not included in the image or committed configuration; protect Docker volume access as local secret access.
- The workflow-definition registry uses SQLite by default. If `SUPPORT_WORKFLOW_DATABASE_URL` or its supported file source is configured for a separate runner deployment, the registry is stored in that Postgres database and imports existing SQLite definitions once into an empty registry; the optional Postgres overlay configures the runner from a mounted URL file. The app's caches and monitor locks remain in process.
- With the default settings, the app has no sign-in and is reachable only from the same machine. Do not publish port 8000 on a network interface.
- OIDC authentication, route roles, runner enrollment, heartbeat, and allowlisted audit-metadata delivery are optional experimental features. Audit synchronization sends run/case identifiers and lifecycle decisions, but not ticket text, drafts, evidence, secrets, or outbox lease tokens. End-to-end encrypted review and an opaque control-plane relay are implemented as experimental paths, but authenticated-browser deployment validation remains outstanding. Centralized secret delivery, remote deployment hardening, automated credential renewal, Postgres backup/restore, and production SLOs remain unimplemented.
