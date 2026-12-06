"""Tier 1 E2E tests for Persistence, Backup/Restore, Retention & Secrets Hygiene (Features 8, 9, 10, 14 — 20 tests)."""

from __future__ import annotations

import hashlib
import re
import secrets
import shutil
import sqlite3
import subprocess
import uuid
from pathlib import Path

import pytest

from tests_e2e.conftest import (
    create_and_publish_workflow,
    create_approved_local_kb,
    make_linear_workflow,
)
from tests_e2e.harness.mock_servers import MockJSMIssue
from tests_e2e.harness.processes import (
    REPO_ROOT,
    create_isolated_postgres_db,
    drop_isolated_postgres_db,
    run_cli,
)


def _create_case_and_run(client, *, execution_mode: str = "synthetic_test", case_id: str | None = None, wf_id: str | None = None, content_hash: str | None = None, idempotency_key: str | None = None) -> tuple[str, str, dict]:
    if wf_id is None or content_hash is None:
        wf_id = f"wf-ops-{uuid.uuid4().hex[:8]}"
        pub = create_and_publish_workflow(client, make_linear_workflow(wf_id))
        content_hash = pub["content_hash"]
    if case_id is None:
        case_resp = client.post(
            "/api/cases",
            json={
                "title": "VPN connectivity issue for persistence check",
                "requester": "Ops Tester",
                "body": "My VPN disconnects after laptop sleep and shows timeout error.",
                "impact": "Single user",
            },
        )
        assert case_resp.status_code == 201, case_resp.text
        case_id = case_resp.json()["id"]
    run_resp = client.post(
        f"/api/v1/workflows/{wf_id}/runs",
        json={
            "case_id": case_id,
            "workflow_version": 1,
            "workflow_content_hash": content_hash,
            "idempotency_key": idempotency_key or f"ops-{uuid.uuid4().hex[:10]}",
            "execution_mode": execution_mode,
            "candidate_count": 1,
        },
    )
    assert run_resp.status_code == 201, run_resp.text
    return wf_id, content_hash, run_resp.json()


# ---------------------------------------------------------------------------
# Feature 8: Persistence, Crash Recovery & Durable Execution (SQLite + Postgres)
# ---------------------------------------------------------------------------


def test_t1_f8_sqlite_durable_run_persists_across_kill_and_restart(runner) -> None:
    with runner.client() as client:
        wf_id, _, run = _create_case_and_run(client)

    runner.kill()
    runner.start()

    with runner.client() as client:
        fetched_run = client.get(f"/api/v1/runs/{run['id']}")
        assert fetched_run.status_code == 200
        assert fetched_run.json()["id"] == run["id"]
        assert fetched_run.json()["draft"] == run["draft"]

        fetched_case = client.get(f"/api/cases/{run['case_id']}")
        assert fetched_case.status_code == 200
        assert fetched_case.json()["id"] == run["case_id"]

        fetched_wf = client.get(f"/api/v1/workflows/{wf_id}")
        assert fetched_wf.status_code == 200


def test_t1_f8_idempotent_run_replay_returns_stored_result_without_reexecution(
    runner, mock_model_server
) -> None:
    with runner.client() as client:
        client.put(
            "/api/setup",
            json={
                "knowledge_provider": "local",
                "model_provider": "openai-compatible",
                "model_name": "mock-gpt",
                "model_base_url": mock_model_server.openai_base_url,
                "model_api_key": "idem-key",
                "external_model_disclosure_accepted": True,
            },
        )
        wf_id = f"wf-idem-{uuid.uuid4().hex[:8]}"
        pub = create_and_publish_workflow(
            client,
            make_linear_workflow(
                wf_id,
                provider="openai-compatible",
                model_ref="openai-compatible:mock-gpt",
            ),
        )
        case_resp = client.post(
            "/api/cases",
            json={
                "title": "Password reset idempotency test",
                "requester": "User Idem",
                "body": "How do I reset my password safely via self service?",
                "impact": "Single account",
            },
        )
        case_id = case_resp.json()["id"]
        idem_key = f"idem-{uuid.uuid4().hex[:12]}"
        payload = {
            "case_id": case_id,
            "workflow_version": 1,
            "workflow_content_hash": pub["content_hash"],
            "idempotency_key": idem_key,
            "execution_mode": "synthetic_test",
            "candidate_count": 1,
        }
        first = client.post(f"/api/v1/workflows/{wf_id}/runs", json=payload)
        assert first.status_code == 201, first.text
        calls_after_first = len(mock_model_server.calls)
        assert calls_after_first > 0

        second = client.post(f"/api/v1/workflows/{wf_id}/runs", json=payload)
        assert second.status_code == 201, second.text
        assert second.json()["id"] == first.json()["id"]
        assert second.json()["started_at"] == first.json()["started_at"]
        assert len(mock_model_server.calls) == calls_after_first


def test_t1_f8_execution_steps_and_node_events_survive_restart(runner) -> None:
    with runner.client() as client:
        _, _, run = _create_case_and_run(client)
        steps_before = client.get(f"/api/v1/runs/{run['id']}/execution-steps").json()
        nodes_before = client.get(f"/api/v1/runs/{run['id']}/node-events").json()
        assert len(steps_before) >= 1
        assert len(nodes_before) >= 1

    runner.restart()
    with runner.client() as client:
        steps_after = client.get(f"/api/v1/runs/{run['id']}/execution-steps").json()
        nodes_after = client.get(f"/api/v1/runs/{run['id']}/node-events").json()
        assert steps_after == steps_before
        assert nodes_after == nodes_before


def test_t1_f8_runs_pagination_metrics_and_product_signals(runner) -> None:
    with runner.client() as client:
        wf_id = f"wf-page-{uuid.uuid4().hex[:8]}"
        pub = create_and_publish_workflow(client, make_linear_workflow(wf_id))
        for _ in range(3):
            _create_case_and_run(client, wf_id=wf_id, content_hash=pub["content_hash"])

        page1 = client.get("/api/runs/page?limit=2")
        assert page1.status_code == 200
        p1 = page1.json()
        assert len(p1["items"]) == 2
        assert p1["next_cursor"]

        page2 = client.get(f"/api/runs/page?limit=2&cursor={p1['next_cursor']}")
        assert page2.status_code == 200
        assert len(page2.json()["items"]) >= 1

        metrics = client.get("/api/metrics")
        assert metrics.status_code == 200
        assert metrics.json()["workflow_runs"] >= 3

        signals = client.get("/api/product-signals")
        assert signals.status_code == 200
        assert isinstance(signals.json(), list)


@pytest.mark.requires_postgres
def test_t1_f8_postgres_store_readiness_and_durable_run(
    runner_factory, postgres_dsn: str
) -> None:
    db_name = f"sws_e2e_run_{secrets.token_hex(6)}"
    pg_url = create_isolated_postgres_db(postgres_dsn, db_name)
    try:
        runner = runner_factory(extra_env={"SUPPORT_WORKFLOW_DATABASE_URL": pg_url})
        with runner.client() as client:
            ready = client.get("/health/ready")
            assert ready.status_code == 200
            _, _, run = _create_case_and_run(client)

        runner.restart()
        with runner.client() as client:
            fetched = client.get(f"/api/v1/runs/{run['id']}")
            assert fetched.status_code == 200
            assert fetched.json()["id"] == run["id"]
    finally:
        drop_isolated_postgres_db(postgres_dsn, db_name)


# ---------------------------------------------------------------------------
# Feature 9: Backup & Restore (app.backup & app.postgres_backup CLIs)
# ---------------------------------------------------------------------------


def test_t1_f9_sqlite_backup_create_produces_valid_sqlite_file(
    runner, tmp_path: Path
) -> None:
    with runner.client() as client:
        _create_case_and_run(client)
    runner.stop()

    backup_file = tmp_path / "backups" / "state-backup.sqlite3"
    backup_file.parent.mkdir(parents=True, exist_ok=True)
    res = run_cli(
        "app.backup",
        ["create", str(backup_file), "--source", str(runner.db_path), "--sqlite-only"],
    )
    assert res.returncode == 0, res.stderr
    assert backup_file.is_file()

    with sqlite3.connect(backup_file) as conn:
        check = conn.execute("PRAGMA integrity_check").fetchone()
    assert check is not None and check[0] == "ok"


def test_t1_f9_sqlite_backup_restore_to_clean_path_and_boot_runner(
    runner_factory, tmp_path: Path
) -> None:
    r1 = runner_factory()
    with r1.client() as client:
        wf_id, _, run = _create_case_and_run(client)
    r1.stop()

    backup_file = tmp_path / "clean-backup.sqlite3"
    create_res = run_cli(
        "app.backup",
        ["create", str(backup_file), "--source", str(r1.db_path), "--sqlite-only"],
    )
    assert create_res.returncode == 0, create_res.stderr

    restored_db = tmp_path / "restored" / "state.sqlite3"
    restored_db.parent.mkdir(parents=True, exist_ok=True)
    restore_res = run_cli(
        "app.backup",
        ["restore", str(backup_file), "--destination", str(restored_db), "--sqlite-only"],
    )
    assert restore_res.returncode == 0, restore_res.stderr
    assert restored_db.is_file()

    r2 = runner_factory(db_path=restored_db)
    with r2.client() as client:
        assert client.get(f"/api/v1/runs/{run['id']}").status_code == 200
        assert client.get(f"/api/v1/workflows/{wf_id}").status_code == 200


def test_t1_f9_sqlite_backup_restore_replace_creates_pre_restore_safety_copy(
    runner, tmp_path: Path
) -> None:
    with runner.client() as client:
        _create_case_and_run(client)
    runner.stop()

    backup_file = tmp_path / "replace-src.sqlite3"
    assert (
        run_cli(
            "app.backup",
            ["create", str(backup_file), "--source", str(runner.db_path), "--sqlite-only"],
        ).returncode
        == 0
    )

    dest_dir = tmp_path / "target_dir"
    dest_dir.mkdir()
    target_db = dest_dir / "state.sqlite3"
    shutil.copy2(backup_file, target_db)

    res = run_cli(
        "app.backup",
        ["restore", str(backup_file), "--destination", str(target_db), "--replace", "--sqlite-only"],
    )
    assert res.returncode == 0, res.stderr
    safety_copies = list(dest_dir.glob("state.sqlite3.pre-restore-*"))
    assert len(safety_copies) == 1


def test_t1_f9_sqlite_backup_create_while_runner_alive_online_consistency(
    runner_factory, tmp_path: Path
) -> None:
    r1 = runner_factory()
    with r1.client() as client:
        _, _, run = _create_case_and_run(client)

    online_backup = tmp_path / "online-backup.sqlite3"
    res = run_cli(
        "app.backup",
        ["create", str(online_backup), "--source", str(r1.db_path), "--sqlite-only"],
    )
    assert res.returncode == 0, res.stderr

    restored_db = tmp_path / "online-restored.sqlite3"
    assert (
        run_cli(
            "app.backup",
            ["restore", str(online_backup), "--destination", str(restored_db), "--sqlite-only"],
        ).returncode
        == 0
    )
    r2 = runner_factory(db_path=restored_db)
    with r2.client() as client:
        got = client.get(f"/api/v1/runs/{run['id']}")
        assert got.status_code == 200
        assert got.json()["id"] == run["id"]


def test_t1_f9_postgres_backup_cli_interface(tmp_path: Path) -> None:
    help_res = run_cli("app.postgres_backup", ["--help"])
    assert help_res.returncode == 0
    assert "create" in help_res.stdout and "restore" in help_res.stdout

    missing_res = run_cli(
        "app.postgres_backup",
        [
            "restore",
            str(tmp_path / "missing.dump"),
            "--service",
            "sws-test",
            "--expected-database",
            "sws_db",
            "--expected-sha256",
            "0" * 64,
            "--confirm-empty-target",
            "--confirm-trusted-archive",
        ],
    )
    assert missing_res.returncode != 0


# ---------------------------------------------------------------------------
# Feature 10: Transactional Ticket & Run Content Retention & Purge
# ---------------------------------------------------------------------------


def test_t1_f10_get_retention_policy_defaults(runner) -> None:
    with runner.client() as client:
        resp = client.get("/api/retention/policy")
    assert resp.status_code == 200
    body = resp.json()
    assert "version" in body
    assert "retention_days" in body
    assert body["enforcement"] in {"preview_only", "enforce"}
    assert isinstance(body["enabled"], bool)


def test_t1_f10_put_retention_policy_versioned_update(runner) -> None:
    with runner.client() as client:
        initial = client.get("/api/retention/policy").json()
        updated = client.put(
            "/api/retention/policy",
            json={"retention_days": 90, "expected_version": initial["version"]},
        )
        assert updated.status_code == 200, updated.text
        body = updated.json()
        assert body["retention_days"] == 90
        assert body["version"] == initial["version"] + 1

        stale = client.put(
            "/api/retention/policy",
            json={"retention_days": 30, "expected_version": initial["version"]},
        )
        assert stale.status_code == 409


def test_t1_f10_get_retention_preview_counts(runner) -> None:
    with runner.client() as client:
        _create_case_and_run(client)
        preview = client.get("/api/retention/preview?retention_days=30")
    assert preview.status_code == 200, preview.text
    body = preview.json()
    assert body["preview_only"] is True
    assert body["scope"] == "ticket_and_run_payloads"
    assert body["retention_days"] == 30
    assert {"eligible", "protected", "unclassifiable"} <= set(body["tickets"])
    assert {"eligible", "protected", "unclassifiable"} <= set(body["runs"])
    assert body["runs"]["protected"] >= 1


def test_t1_f10_get_retention_migration_report_and_policy_events(runner) -> None:
    with runner.client() as client:
        _create_case_and_run(client)
        report = client.get("/api/retention/migration-report")
        assert report.status_code == 200, report.text
        rep_body = report.json()
        assert "tickets" in rep_body and "runs" in rep_body

        events_before = client.get("/api/retention/policy/events?limit=10")
        assert events_before.status_code == 200, events_before.text
        assert isinstance(events_before.json(), list)


@pytest.mark.m2_contract
def test_t1_f10_m2_retention_enforce_and_purge_preserves_hmac_audit(
    runner_factory, mock_proxy, tmp_path: Path
) -> None:
    canary_title = "CANARY_EXPIRED_T1_F10_TITLE"
    canary_body = "CANARY_EXPIRED_T1_F10_BODY"
    mock_proxy.state.jsm_issues["SUP-M2-OLD"] = MockJSMIssue(
        key="SUP-M2-OLD",
        summary=canary_title,
        description=canary_body,
        status="Resolved",
        status_category="done",
        created="2020-01-01T00:00:00.000+0000",
        updated="2020-01-02T00:00:00.000+0000",
        resolutiondate="2020-01-02T00:00:00.000+0000",
    )
    kb_dir = create_approved_local_kb(tmp_path / "kb_t1_m2")
    audit_key = "m2-t1-audit-hash-key-at-least-32-bytes"
    runner = runner_factory(
        extra_env={
            "HTTPS_PROXY": mock_proxy.proxy_url,
            "SUPPORT_RUNNER_AUDIT_HASH_KEY": audit_key,
        }
    )
    with runner.client() as client:
        assert (
            client.put(
                "/api/setup",
                json={
                    "jira_base_url": "https://mock-jira.atlassian.net",
                    "jira_email": "ops@example.test",
                    "jira_api_token": "jira-token-123",
                    "jira_service_desk_id": "10",
                    "jira_queue_id": "42",
                    "knowledge_provider": "local",
                    "knowledge_dir": str(kb_dir),
                    "model_provider": "demo",
                },
            ).status_code
            == 200
        )
        synced = client.post("/api/itsm/sync")
        assert synced.status_code == 200, synced.text
        assert {"SUP-101", "SUP-M2-OLD"} <= {item["id"] for item in synced.json()}

        wf_id = f"wf-t1m2-{uuid.uuid4().hex[:8]}"
        pub = create_and_publish_workflow(
            client,
            make_linear_workflow(
                wf_id,
                connection_ref="jira-service-management",
                publish_operation="public_reply",
                knowledge_source_ref="local-approved-knowledge",
            ),
        )
        run_resp = client.post(
            f"/api/v1/workflows/{wf_id}/runs",
            json={
                "case_id": "SUP-101",
                "workflow_version": 1,
                "workflow_content_hash": pub["content_hash"],
                "idempotency_key": f"t1m2-{uuid.uuid4().hex[:10]}",
                "execution_mode": "live",
                "candidate_count": 1,
            },
        )
        assert run_resp.status_code == 201, run_resp.text
        active_run = run_resp.json()
        assert active_run["status"] == "awaiting_human"

        policy = client.get("/api/retention/policy").json()
        put_resp = client.put(
            "/api/retention/policy",
            json={
                "retention_days": 30,
                "expected_version": policy["version"],
                "enforcement": "enforce",
                "enabled": True,
            },
        )
        assert put_resp.status_code == 200, put_resp.text
        assert put_resp.json()["enforcement"] == "enforce"

        purge_resp = client.post("/api/retention/purge", json={})
        assert purge_resp.status_code == 200, purge_resp.text
        purge_body = purge_resp.json()
        assert purge_body["executed"] is True
        assert purge_body["deleted_cases"] >= 1
        assert purge_body["tombstones_written"] >= 1

        # Expired case deleted while active awaiting_human run and its case stay protected
        assert client.get("/api/cases/SUP-M2-OLD").status_code == 404
        assert client.get("/api/cases/SUP-101").status_code == 200
        assert client.get(f"/api/v1/runs/{active_run['id']}").status_code == 200

        # Pseudonymous HMAC audit metadata & retention policy events remain intact without plaintext
        run_events_resp = client.get(f"/api/v1/runs/{active_run['id']}/events")
        assert run_events_resp.status_code == 200, run_events_resp.text
        run_events = run_events_resp.json()
        assert len(run_events) >= 1
        assert all(ev["case_id"].startswith("case:v1:") for ev in run_events)
        assert all("SUP-101" not in ev["case_id"] for ev in run_events)

        policy_events_resp = client.get("/api/retention/policy/events?limit=10")
        assert policy_events_resp.status_code == 200, policy_events_resp.text
        policy_events = policy_events_resp.json()
        assert len(policy_events) >= 1
        assert policy_events[0]["enforcement"] == "enforce"
        assert policy_events[0]["enabled"] is True

        for payload_text in (purge_resp.text, run_events_resp.text, policy_events_resp.text):
            assert canary_title not in payload_text
            assert canary_body not in payload_text


# ---------------------------------------------------------------------------
# Feature 14: Secrets Hygiene, Frontend Checks, Static Scans
# ---------------------------------------------------------------------------


def test_t1_f14_existing_file_secrets_load_correctly(
    runner_factory, mock_model_server, tmp_path: Path
) -> None:
    model_secret = "canary-file-model-secret-xyz987"
    mock_model_server.require_api_key = model_secret
    model_key_file = tmp_path / "model_api_key.txt"
    model_key_file.write_text(model_secret + "\n", encoding="utf-8")

    base_url = mock_model_server.openai_base_url.rstrip("/")
    scope = hashlib.sha256(f"openai-compatible\0{base_url}".encode()).hexdigest()
    runner = runner_factory(
        extra_env={
            "MODEL_PROVIDER": "openai-compatible",
            "MODEL_NAME": "mock-gpt",
            "MODEL_BASE_URL": base_url,
            "MODEL_API_KEY_FILE": str(model_key_file),
            "MODEL_API_KEY_SCOPE": scope,
        }
    )
    with runner.client() as client:
        chk = client.post(
            "/api/setup/model/check",
            json={
                "model_provider": "openai-compatible",
                "model_name": "mock-gpt",
                "model_base_url": mock_model_server.openai_base_url,
            },
        )
    assert chk.status_code == 200, chk.text
    assert chk.json()["status"] == "ready"


def test_t1_f14_setup_reports_managed_by_file_without_exposing_secret(
    runner_factory, tmp_path: Path
) -> None:
    canary_model = "CANARY_SECRET_MODEL_VALUE_DO_NOT_LEAK"
    canary_jsm = "CANARY_SECRET_JSM_VALUE_DO_NOT_LEAK"
    model_file = tmp_path / "model.key"
    jsm_file = tmp_path / "jsm.key"
    model_file.write_text(canary_model + "\n", encoding="utf-8")
    jsm_file.write_text(canary_jsm + "\n", encoding="utf-8")

    runner = runner_factory(
        extra_env={
            "MODEL_API_KEY_FILE": str(model_file),
            "JSM_API_TOKEN_FILE": str(jsm_file),
        }
    )
    with runner.client() as client:
        setup_resp = client.get("/api/setup")
        assert setup_resp.status_code == 200
        body = setup_resp.json()
        assert body["model_api_key_managed_by_file"] is True
        assert body["jira_token_managed_by_file"] is True
        assert canary_model not in setup_resp.text
        assert canary_jsm not in setup_resp.text

    logs = runner.read_logs()
    assert canary_model not in logs
    assert canary_jsm not in logs


def test_t1_f14_frontend_unit_tests_and_i18n_check_pass() -> None:
    fe_dir = REPO_ROOT / "frontend"
    unit_res = subprocess.run(
        ["node", "scripts/run-unit-tests.mjs"],
        cwd=str(fe_dir),
        capture_output=True,
        text=True,
        timeout=60,
        check=False,
    )
    assert unit_res.returncode == 0, unit_res.stdout + unit_res.stderr

    i18n_res = subprocess.run(
        ["node", "scripts/check-i18n.mjs"],
        cwd=str(fe_dir),
        capture_output=True,
        text=True,
        timeout=60,
        check=False,
    )
    assert i18n_res.returncode == 0, i18n_res.stdout + i18n_res.stderr


def test_t1_f14_static_secret_hygiene_scan_ci_and_env_example() -> None:
    secret_patterns = [
        re.compile(r"\b(?:sk-(?:proj-|ant-)?[A-Za-z0-9_-]{20,}|gsk_[A-Za-z0-9]{20,})\b"),
        re.compile(r"\b(?:gh[pousr]_[A-Za-z0-9]{20,}|github_pat_[A-Za-z0-9_]{20,})\b"),
        re.compile(r"\bAKIA[0-9A-Z]{16}\b"),
        re.compile(r"-----BEGIN (?:RSA |EC |OPENSSH )?PRIVATE KEY-----"),
    ]
    targets = [
        REPO_ROOT / "compose.yaml",
        REPO_ROOT / "compose.control-plane.yaml",
        REPO_ROOT / ".github" / "workflows" / "ci.yml",
        REPO_ROOT / ".env.example",
    ]
    targets.extend((REPO_ROOT / "backend" / "app").rglob("*.py"))

    for path in targets:
        if not path.is_file():
            continue
        text = path.read_text(encoding="utf-8", errors="replace")
        for pat in secret_patterns:
            match = pat.search(text)
            assert match is None, f"Potential secret pattern found in {path}: {match.group(0)}"


@pytest.mark.m5_contract
def test_t1_f14_m5_expanded_file_secrets_and_compose_postgres(
    runner_factory, mock_proxy, mock_oidc_server, tmp_path: Path
) -> None:
    compose_pg = (REPO_ROOT / "compose.postgres.yaml").read_text(encoding="utf-8")
    assert "POSTGRES_PASSWORD_FILE" in compose_pg
    assert "SUPPORT_WORKFLOW_DATABASE_URL_FILE" in compose_pg
    assert "${SUPPORT_WORKFLOW_POSTGRES_PASSWORD" not in compose_pg

    audit_key = "a" * 40
    groq_key = "gsk_mock_file_secret_value_123456"
    audit_key_file = tmp_path / "audit_hash_key.txt"
    audit_key_file.write_text(audit_key + "\n", encoding="utf-8")
    groq_key_file = tmp_path / "groq_key.txt"
    groq_key_file.write_text(groq_key + "\n", encoding="utf-8")

    mock_proxy.state.model_require_api_key = groq_key
    runner = runner_factory(
        extra_env={
            "HTTPS_PROXY": mock_proxy.proxy_url,
            "MODEL_PROVIDER": "openai-compatible",
            "MODEL_NAME": "openai/gpt-oss-20b",
            "SUPPORT_RUNNER_AUDIT_HASH_KEY_FILE": str(audit_key_file),
            "GROQ_API_KEY_FILE": str(groq_key_file),
        }
    )
    with runner.client() as client:
        assert client.get("/health/ready").status_code == 200
        # GROQ_API_KEY_FILE must be loaded by ProviderConfig.from_env() and sent to api.groq.com
        chk = client.post("/api/setup/model/check")
        assert chk.status_code == 200, chk.text
        assert chk.json()["status"] == "ready", chk.text
        assert any(
            req["host"] == "api.groq.com"
            and req["method"] == "GET"
            and req["authorization"] == f"Bearer {groq_key}"
            for req in mock_proxy.state.recorded_requests
        )

        # SUPPORT_RUNNER_AUDIT_HASH_KEY_FILE must be loaded by store.py for enforce purge (otherwise 409)
        pol = client.get("/api/retention/policy").json()
        assert (
            client.put(
                "/api/retention/policy",
                json={
                    "retention_days": 30,
                    "expected_version": pol["version"],
                    "enabled": True,
                    "enforcement": "enforce",
                },
            ).status_code
            == 200
        )
        purge = client.post("/api/retention/purge", json={})
        assert purge.status_code == 200, purge.text

        setup_resp = client.get("/api/setup")
        health_resp = client.get("/api/health")
        for secret in (audit_key, groq_key):
            assert secret not in setup_resp.text
            assert secret not in health_resp.text
            assert secret not in runner.read_logs()

    # SUPPORT_RUNNER_AUDIT_HASH_KEY_FILE must also work in runner_auth.py when auth is enabled
    auth_runner = runner_factory(
        use_https=True,
        extra_env={
            "SUPPORT_RUNNER_AUTH_ENABLED": "true",
            "SUPPORT_WORKSPACE_ID": secrets.token_hex(16),
            "SUPPORT_RUNNER_ID": secrets.token_hex(16),
            "SUPPORT_RUNNER_SESSION_ISSUER": mock_oidc_server.runner_session_issuer,
            "SUPPORT_RUNNER_SESSION_JWKS_URI": mock_oidc_server.runner_session_jwks_uri,
            "SUPPORT_CONTROL_PLANE_API_URL": mock_oidc_server.issuer,
            "SUPPORT_RUNNER_ALLOWED_HOSTS": "127.0.0.1,localhost",
            "SUPPORT_RUNNER_ALLOWED_ORIGINS": "https://127.0.0.1",
            "SUPPORT_RUNNER_AUDIT_HASH_KEY_FILE": str(audit_key_file),
        },
    )
    with auth_runner.client() as auth_client:
        assert auth_client.get("/health/ready").status_code == 200
    assert audit_key not in auth_runner.read_logs()
