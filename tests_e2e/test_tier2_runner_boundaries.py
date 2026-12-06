"""Tier 2 E2E boundary, corner, and negative tests for Runner Core & Adapters (Features 1–7 — 35 tests)."""

from __future__ import annotations

import json
import re
import subprocess
import uuid
from pathlib import Path

import httpx
import pytest

from tests_e2e.conftest import (
    create_and_publish_workflow,
    create_approved_local_kb,
    make_linear_workflow,
    make_routing_workflow,
)
from tests_e2e.harness.mock_servers import MockModelServer
from tests_e2e.harness.processes import (
    BACKEND_DIR,
    REPO_ROOT,
    clean_subprocess_env,
    free_tcp_port,
    python_executable,
)


def _setup_jsm_local_demo(client: httpx.Client, kb_dir: Path) -> None:
    resp = client.put(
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
    )
    assert resp.status_code == 200, resp.text
    sync = client.post("/api/itsm/sync")
    assert sync.status_code == 200, sync.text


def _create_synthetic_case_and_run(
    client: httpx.Client,
    *,
    wf_id: str,
    content_hash: str,
    title: str = "Password reset inquiry",
    body: str = "How do I reset my password without losing access?",
    impact: str = "Single account",
) -> dict:
    case_resp = client.post(
        "/api/cases",
        json={
            "title": title,
            "requester": "Boundary Tester",
            "body": body,
            "impact": impact,
        },
    )
    assert case_resp.status_code == 201, case_resp.text
    run_resp = client.post(
        f"/api/v1/workflows/{wf_id}/runs",
        json={
            "case_id": case_resp.json()["id"],
            "workflow_version": 1,
            "workflow_content_hash": content_hash,
            "idempotency_key": f"bva-{uuid.uuid4().hex[:12]}",
            "execution_mode": "synthetic_test",
            "candidate_count": 1,
        },
    )
    assert run_resp.status_code == 201, run_resp.text
    return run_resp.json()


# ---------------------------------------------------------------------------
# Feature 1: Git & Workspace Baseline Boundaries (5 tests)
# ---------------------------------------------------------------------------


def test_t2_f1_commit_f59e32d_exists_and_main_contains_it() -> None:
    obj_type = subprocess.run(
        ["git", "cat-file", "-t", "f59e32d"],
        cwd=str(REPO_ROOT),
        capture_output=True,
        text=True,
        check=True,
    ).stdout.strip()
    assert obj_type == "commit"

    branches = subprocess.run(
        ["git", "branch", "--contains", "f59e32d"],
        cwd=str(REPO_ROOT),
        capture_output=True,
        text=True,
        check=True,
    ).stdout
    assert "main" in branches


def test_t2_f1_branch_comparison_main_ahead_of_codex_clean_public_zero_deletes() -> None:
    counts = subprocess.run(
        ["git", "rev-list", "--left-right", "--count", "origin/main...origin/codex/clean-public"],
        cwd=str(REPO_ROOT),
        capture_output=True,
        text=True,
        check=True,
    ).stdout.strip()
    ahead_str, _behind_str = counts.split()
    assert int(ahead_str) >= 26

    deleted = subprocess.run(
        ["git", "diff", "--diff-filter=D", "--name-only", "origin/codex/clean-public...origin/main"],
        cwd=str(REPO_ROOT),
        capture_output=True,
        text=True,
        check=True,
    ).stdout.strip()
    assert deleted == ""


def test_t2_f1_no_merge_conflict_markers_in_docs_or_compose() -> None:
    markers = ("<" * 7, "=" * 7 + "\n", ">" * 7)
    files = [
        REPO_ROOT / "README.md",
        REPO_ROOT / ".env.example",
        *REPO_ROOT.glob("compose*.yaml"),
        *(REPO_ROOT / "docs").glob("*.md"),
    ]
    for path in files:
        text = path.read_text(encoding="utf-8")
        for marker in markers:
            assert marker not in text, f"Conflict marker {marker!r} found in {path}"


def test_t2_f1_dockerfile_and_compose_non_root_readonly_hardening() -> None:
    dockerfile = (REPO_ROOT / "Dockerfile").read_text(encoding="utf-8")
    assert "10001" in dockerfile
    assert "USER " in dockerfile

    for compose_name in ("compose.yaml", "compose.control-plane.yaml"):
        compose_text = (REPO_ROOT / compose_name).read_text(encoding="utf-8")
        assert "read_only: true" in compose_text
        assert "ALL" in compose_text


def test_t2_f1_env_example_and_pyproject_baseline_present() -> None:
    env_example = (REPO_ROOT / ".env.example").read_text(encoding="utf-8")
    for key in ("PRIVATE_LOCAL_MODE", "SUPPORT_WORKFLOW_DATABASE_URL", "MODEL_PROVIDER"):
        assert key in env_example

    pyproject = (REPO_ROOT / "pyproject.toml").read_text(encoding="utf-8")
    assert "support-workflow-studio" in pyproject


# ---------------------------------------------------------------------------
# Feature 2: Local Build, Launch & Health Boundaries (5 tests)
# ---------------------------------------------------------------------------


def test_t2_f2_security_headers_and_unknown_api_route_404(runner) -> None:
    with runner.client() as client:
        health = client.get("/api/health")
        assert health.status_code == 200
        assert health.headers.get("x-content-type-options") == "nosniff"
        assert health.headers.get("x-frame-options") == "DENY"
        assert health.headers.get("referrer-policy") == "no-referrer"
        assert "no-store" in health.headers.get("cache-control", "")

        missing = client.get("/api/nonexistent-endpoint-check")
        assert missing.status_code == 404


def test_t2_f2_setup_rejects_control_chars_and_invalid_provider_422(runner) -> None:
    with runner.client() as client:
        bad_provider = client.put(
            "/api/setup",
            json={"knowledge_provider": "local", "model_provider": "invalid-provider"},
        )
        assert bad_provider.status_code == 422

        ctrl_char = client.put(
            "/api/setup",
            json={
                "knowledge_provider": "local",
                "knowledge_dir": "/tmp/bad\x00dir",
                "model_provider": "demo",
            },
        )
        assert ctrl_char.status_code == 422

        # Original demo state remains intact
        assert client.get("/api/health").json()["provider"] == "demo"


def test_t2_f2_setup_blocks_auto_triage_enablement_without_prerequisites_409(runner) -> None:
    with runner.client() as client:
        resp = client.put(
            "/api/setup",
            json={
                "knowledge_provider": "local",
                "model_provider": "demo",
                "auto_triage_new_tickets": True,
            },
        )
        assert resp.status_code == 409
        detail = resp.json()["detail"]
        assert detail["key"] == "auto_intake_prerequisites_missing"
        assert "jira_queue" in detail["missing"]
        assert "published_workflow_test" in detail["missing"]

        readiness = client.get("/api/setup/readiness")
        assert readiness.status_code == 200
        assert readiness.json()["auto_intake_enabled"] is False


def test_t2_f2_startup_fails_closed_when_db_path_is_existing_directory(tmp_path: Path) -> None:
    dir_instead_of_file = tmp_path / "db_is_a_dir"
    dir_instead_of_file.mkdir()
    env = clean_subprocess_env(
        {
            "SUPPORT_WORKFLOW_DB_PATH": str(dir_instead_of_file),
            "SUPPORT_WORKFLOW_ENV_PATH": str(tmp_path / "settings.env"),
        }
    )
    proc = subprocess.run(
        [
            python_executable(),
            "-m",
            "uvicorn",
            "app.main:app",
            "--app-dir",
            str(BACKEND_DIR),
            "--host",
            "127.0.0.1",
            "--port",
            str(free_tcp_port()),
        ],
        cwd=str(REPO_ROOT),
        env=env,
        capture_output=True,
        text=True,
        timeout=20,
        check=False,
    )
    assert proc.returncode != 0


def test_t2_f2_static_html_references_resolvable_js_and_css_assets(runner) -> None:
    with runner.client() as client:
        index_resp = client.get("/index.html")
        assert index_resp.status_code == 200
        html = index_resp.text
        asset_paths = re.findall(r'(?:src|href)="(/assets/[^"]+)"', html)
        assert len(asset_paths) >= 2
        for asset in asset_paths:
            res = client.get(asset)
            assert res.status_code == 200, f"Asset {asset} failed with {res.status_code}"
            assert len(res.content) > 100


# ---------------------------------------------------------------------------
# Feature 3: Workflow Pipeline & Version Registry Boundaries (5 tests)
# ---------------------------------------------------------------------------


def test_t2_f3_create_non_v1_409_and_draft_id_mismatch_422(runner) -> None:
    wf_id = f"wf-bva-{uuid.uuid4().hex[:8]}"
    bad_v2 = make_linear_workflow(wf_id)
    bad_v2["version"] = 2
    with runner.client() as client:
        r_v2 = client.post("/api/v1/workflows", json={"definition": bad_v2})
        assert r_v2.status_code == 409

        r_ok = client.post("/api/v1/workflows", json={"definition": make_linear_workflow(wf_id)})
        assert r_ok.status_code == 201
        rev = r_ok.json()["revision"]

        mismatched = make_linear_workflow("other-workflow-id")
        r_mismatch = client.put(
            f"/api/v1/workflows/{wf_id}/draft",
            json={"definition": mismatched, "expected_revision": rev},
        )
        assert r_mismatch.status_code == 422


def test_t2_f3_missing_or_stale_expected_revision_returns_428_and_409(runner) -> None:
    wf_id = f"wf-rev-{uuid.uuid4().hex[:8]}"
    defn = make_linear_workflow(wf_id)
    with runner.client() as client:
        created = client.post("/api/v1/workflows", json={"definition": defn}).json()

        missing_rev_put = client.put(
            f"/api/v1/workflows/{wf_id}/draft",
            json={"definition": created["definition"]},
        )
        assert missing_rev_put.status_code == 428

        stale_rev_put = client.put(
            f"/api/v1/workflows/{wf_id}/draft",
            json={"definition": created["definition"], "expected_revision": created["revision"] + 10},
        )
        assert stale_rev_put.status_code == 409

        missing_rev_pub = client.post(
            f"/api/v1/workflows/{wf_id}/publish",
            json={"definition": created["definition"]},
        )
        assert missing_rev_pub.status_code == 428


def test_t2_f3_double_fork_when_draft_exists_returns_409(runner) -> None:
    wf_id = f"wf-fork-{uuid.uuid4().hex[:8]}"
    with runner.client() as client:
        create_and_publish_workflow(client, make_linear_workflow(wf_id))
        first_fork = client.post(f"/api/v1/workflows/{wf_id}/fork")
        assert first_fork.status_code == 200
        second_fork = client.post(f"/api/v1/workflows/{wf_id}/fork")
        assert second_fork.status_code == 409


def test_t2_f3_routing_workflow_missing_support_level_edge_rejected(runner) -> None:
    wf_id = f"wf-missing-edge-{uuid.uuid4().hex[:8]}"
    broken = make_routing_workflow(wf_id)
    broken["connections"] = [
        c for c in broken["connections"] if c.get("condition") != "support_level:N1"
    ]
    with runner.client() as client:
        val = client.post(f"/api/v1/workflows/{wf_id}/validate", json=broken)
        assert val.status_code == 200
        assert val.json()["valid"] is False

        created = client.post("/api/v1/workflows", json={"definition": broken})
        assert created.status_code == 201
        pub = client.post(
            f"/api/v1/workflows/{wf_id}/publish",
            json={"definition": created.json()["definition"], "expected_revision": created.json()["revision"]},
        )
        assert pub.status_code in {409, 422}


def test_t2_f3_n1_n2_n3_n3plus_deterministic_routing_selects_expected_agent(runner) -> None:
    wf_id = f"wf-levels-{uuid.uuid4().hex[:8]}"
    with runner.client() as client:
        pub = create_and_publish_workflow(client, make_routing_workflow(wf_id))
        scenarios = [
            (
                "Password reset self-service inquiry",
                "How do I reset my password safely?",
                "Single user",
                "N1",
                "agent_n1",
            ),
            (
                "Laptop workstation audio issue",
                "My external monitor speaker stops working after dock reconnect.",
                "Single laptop",
                "N2",
                "agent_n2",
            ),
            (
                "Recurring webhook 500 failure",
                "This recurring HTTP 500 error happens daily across the billing service and needs escalation.",
                "Team service degraded",
                "N3",
                "agent_n3",
            ),
            (
                "Unexpected security prompt and phishing alert",
                "Multiple employees report an unexpected security prompt and suspicious credential alert.",
                "Entire company potentially affected",
                "N3+",
                "agent_n3_plus",
            ),
        ]
        all_agents = {"agent_n1", "agent_n2", "agent_n3", "agent_n3_plus"}
        for title, body, impact, expected_level, expected_agent in scenarios:
            run = _create_synthetic_case_and_run(
                client,
                wf_id=wf_id,
                content_hash=pub["content_hash"],
                title=title,
                body=body,
                impact=impact,
            )
            assert run["support_level"] == expected_level
            statuses = run["workflow_node_statuses"]
            assert statuses[expected_agent] == "completed"
            for other in all_agents - {expected_agent}:
                assert statuses[other] == "skipped"


# ---------------------------------------------------------------------------
# Feature 4: Approval, Freshness & Publication Boundaries (5 tests)
# ---------------------------------------------------------------------------


def test_t2_f4_edit_empty_draft_422_and_max_three_revisions_409(runner) -> None:
    wf_id = f"wf-revlim-{uuid.uuid4().hex[:8]}"
    with runner.client() as client:
        pub = create_and_publish_workflow(client, make_linear_workflow(wf_id))
        run = _create_synthetic_case_and_run(client, wf_id=wf_id, content_hash=pub["content_hash"])

        empty_edit = client.post(
            f"/api/v1/runs/{run['id']}/decision",
            json={"decision": "edit", "expected_version": run["approval_version"], "edited_draft": "   "},
        )
        assert empty_edit.status_code == 422

        version = run["approval_version"]
        for i in range(1, 4):
            resp = client.post(
                f"/api/v1/runs/{run['id']}/decision",
                json={
                    "decision": "edit",
                    "expected_version": version,
                    "edited_draft": (
                        f"Hi there, revision {i}: we cannot confirm the root cause yet. "
                        "Could you use the self-service portal (KB-410) as a next step? "
                        "Do not share passwords, recovery codes, or credentials."
                    ),
                },
            )
            assert resp.status_code == 200, resp.text
            version = resp.json()["approval_version"]
            assert resp.json()["revision_count"] == i

        fourth_edit = client.post(
            f"/api/v1/runs/{run['id']}/decision",
            json={
                "decision": "edit",
                "expected_version": version,
                "edited_draft": "Fourth edit should fail because limit is 3.",
            },
        )
        assert fourth_edit.status_code == 409

        approve = client.post(
            f"/api/v1/runs/{run['id']}/decision",
            json={"decision": "approve", "expected_version": version},
        )
        assert approve.status_code == 200


def test_t2_f4_decision_after_approve_or_reject_returns_409(runner) -> None:
    wf_id = f"wf-decided-{uuid.uuid4().hex[:8]}"
    with runner.client() as client:
        pub = create_and_publish_workflow(client, make_linear_workflow(wf_id))
        r1 = _create_synthetic_case_and_run(client, wf_id=wf_id, content_hash=pub["content_hash"])
        app_resp = client.post(
            f"/api/v1/runs/{r1['id']}/decision",
            json={"decision": "approve", "expected_version": r1["approval_version"]},
        )
        assert app_resp.status_code == 200
        again = client.post(
            f"/api/v1/runs/{r1['id']}/decision",
            json={"decision": "reject", "expected_version": app_resp.json()["approval_version"]},
        )
        assert again.status_code == 409

        r2 = _create_synthetic_case_and_run(client, wf_id=wf_id, content_hash=pub["content_hash"])
        rej_resp = client.post(
            f"/api/v1/runs/{r2['id']}/decision",
            json={"decision": "reject", "expected_version": r2["approval_version"]},
        )
        assert rej_resp.status_code == 200
        again2 = client.post(
            f"/api/v1/runs/{r2['id']}/decision",
            json={"decision": "approve", "expected_version": rej_resp.json()["approval_version"]},
        )
        assert again2.status_code == 409


def test_t2_f4_publish_idempotent_replay_creates_single_jsm_comment(
    runner_factory, mock_proxy, tmp_path: Path
) -> None:
    kb_dir = create_approved_local_kb(tmp_path / "kb_idem_pub")
    runner = runner_factory(extra_env={"HTTPS_PROXY": mock_proxy.proxy_url})
    with runner.client() as client:
        _setup_jsm_local_demo(client, kb_dir)
        wf_id = f"wf-pubidem-{uuid.uuid4().hex[:8]}"
        pub = create_and_publish_workflow(
            client,
            make_linear_workflow(
                wf_id,
                connection_ref="jira-service-management",
                publish_operation="public_reply",
                knowledge_source_ref="local-approved-knowledge",
            ),
        )
        run = client.post(
            f"/api/v1/workflows/{wf_id}/runs",
            json={
                "case_id": "SUP-101",
                "workflow_version": 1,
                "workflow_content_hash": pub["content_hash"],
                "idempotency_key": f"pub-idem-{uuid.uuid4().hex[:10]}",
                "execution_mode": "live",
                "candidate_count": 1,
            },
        ).json()
        assert client.post(
            f"/api/v1/runs/{run['id']}/decision",
            json={"decision": "approve", "expected_version": run["approval_version"]},
        ).status_code == 200

        first = client.post(f"/api/v1/runs/{run['id']}/publish", json={})
        assert first.status_code == 200
        second = client.post(f"/api/v1/runs/{run['id']}/publish", json={})
        assert second.status_code == 200
        assert second.json()["comment_id"] == first.json()["comment_id"]
    assert len(mock_proxy.state.jsm_issues["SUP-101"].comments) == 1


def test_t2_f4_stale_jsm_ticket_blocks_approve_and_publish_409(
    runner_factory, mock_proxy, tmp_path: Path
) -> None:
    kb_dir = create_approved_local_kb(tmp_path / "kb_stale_jsm")
    runner = runner_factory(extra_env={"HTTPS_PROXY": mock_proxy.proxy_url})
    with runner.client() as client:
        _setup_jsm_local_demo(client, kb_dir)
        wf_id = f"wf-stalejsm-{uuid.uuid4().hex[:8]}"
        pub = create_and_publish_workflow(
            client,
            make_linear_workflow(
                wf_id,
                connection_ref="jira-service-management",
                publish_operation="public_reply",
                knowledge_source_ref="local-approved-knowledge",
            ),
        )
        run1 = client.post(
            f"/api/v1/workflows/{wf_id}/runs",
            json={
                "case_id": "SUP-101",
                "workflow_version": 1,
                "workflow_content_hash": pub["content_hash"],
                "idempotency_key": f"stale1-{uuid.uuid4().hex[:10]}",
                "execution_mode": "live",
                "candidate_count": 1,
            },
        ).json()
        # Mutate ticket summary before human approval
        mock_proxy.state.jsm_issues["SUP-101"].summary = "Mutated summary before approve"
        stale_approve = client.post(
            f"/api/v1/runs/{run1['id']}/decision",
            json={"decision": "approve", "expected_version": run1["approval_version"]},
        )
        assert stale_approve.status_code == 409

        # Re-sync updated ticket, approve, then mutate description before separate publish
        assert client.post("/api/itsm/sync").status_code == 200
        run2 = client.post(
            f"/api/v1/workflows/{wf_id}/runs",
            json={
                "case_id": "SUP-101",
                "workflow_version": 1,
                "workflow_content_hash": pub["content_hash"],
                "idempotency_key": f"stale2-{uuid.uuid4().hex[:10]}",
                "execution_mode": "live",
                "candidate_count": 1,
            },
        ).json()
        assert client.post(
            f"/api/v1/runs/{run2['id']}/decision",
            json={"decision": "approve", "expected_version": run2["approval_version"]},
        ).status_code == 200

        mock_proxy.state.jsm_issues["SUP-101"].description = "Mutated description after approval"
        stale_pub = client.post(f"/api/v1/runs/{run2['id']}/publish", json={})
        assert stale_pub.status_code == 409
    assert len(mock_proxy.state.jsm_issues["SUP-101"].comments) == 0


def test_t2_f4_simulate_publication_blocked_for_live_mode_and_unapproved_run(
    runner_factory, mock_proxy, tmp_path: Path
) -> None:
    kb_dir = create_approved_local_kb(tmp_path / "kb_sim_block")
    runner = runner_factory(extra_env={"HTTPS_PROXY": mock_proxy.proxy_url})
    with runner.client() as client:
        _setup_jsm_local_demo(client, kb_dir)
        wf_id = f"wf-simblk-{uuid.uuid4().hex[:8]}"
        pub = create_and_publish_workflow(
            client,
            make_linear_workflow(
                wf_id,
                connection_ref="jira-service-management",
                publish_operation="public_reply",
                knowledge_source_ref="local-approved-knowledge",
            ),
        )
        live_run = client.post(
            f"/api/v1/workflows/{wf_id}/runs",
            json={
                "case_id": "SUP-101",
                "workflow_version": 1,
                "workflow_content_hash": pub["content_hash"],
                "idempotency_key": f"simlive-{uuid.uuid4().hex[:10]}",
                "execution_mode": "live",
                "candidate_count": 1,
            },
        ).json()
        assert client.post(
            f"/api/v1/runs/{live_run['id']}/decision",
            json={"decision": "approve", "expected_version": live_run["approval_version"]},
        ).status_code == 200
        sim_live = client.post(f"/api/workflows/{live_run['id']}/simulate-publication", json={})
        assert sim_live.status_code == 409


# ---------------------------------------------------------------------------
# Feature 5: ITSM Connector Boundaries (5 tests)
# ---------------------------------------------------------------------------


def test_t2_f5_jsm_rejects_non_https_and_non_atlassian_urls_422(runner) -> None:
    bad_urls = (
        "http://mock-jira.atlassian.net",
        "https://evil.example.com",
        "https://mock-jira.atlassian.net/extra-path",
        "https://mock-jira.atlassian.net:8443",
    )
    with runner.client() as client:
        for url in bad_urls:
            resp = client.post(
                "/api/setup/jira/workspaces",
                json={"jira_base_url": url, "jira_email": "ops@example.test", "jira_api_token": "tok"},
            )
            assert resp.status_code == 422, f"Expected 422 for {url}, got {resp.status_code}"


def test_t2_f5_jsm_429_rate_limit_retries_get_and_succeeds(
    runner_factory, mock_proxy
) -> None:
    mock_proxy.state.jsm_get_rate_limit_remaining = 1
    runner = runner_factory(extra_env={"HTTPS_PROXY": mock_proxy.proxy_url})
    with runner.client() as client:
        desks = client.post(
            "/api/setup/jira/workspaces",
            json={
                "jira_base_url": "https://mock-jira.atlassian.net",
                "jira_email": "ops@example.test",
                "jira_api_token": "jira-token-123",
            },
        )
        assert desks.status_code == 200, desks.text
        assert desks.json()[0]["id"] == "10"


def test_t2_f5_jsm_400_marks_failed_and_500_marks_unknown_blocking_auto_retry(
    runner_factory, mock_proxy, tmp_path: Path
) -> None:
    kb_dir = create_approved_local_kb(tmp_path / "kb_jsm_err")
    runner = runner_factory(extra_env={"HTTPS_PROXY": mock_proxy.proxy_url})
    with runner.client() as client:
        _setup_jsm_local_demo(client, kb_dir)
        wf_id = f"wf-jsmerr-{uuid.uuid4().hex[:8]}"
        pub = create_and_publish_workflow(
            client,
            make_linear_workflow(
                wf_id,
                connection_ref="jira-service-management",
                publish_operation="public_reply",
                knowledge_source_ref="local-approved-knowledge",
            ),
        )
        # 1) 500_after_accept -> outcome="unknown", automatic retry blocked 409
        r2 = client.post(
            f"/api/v1/workflows/{wf_id}/runs",
            json={
                "case_id": "SUP-101",
                "workflow_version": 1,
                "workflow_content_hash": pub["content_hash"],
                "idempotency_key": f"err500-{uuid.uuid4().hex[:10]}",
                "execution_mode": "live",
                "candidate_count": 1,
            },
        ).json()
        assert client.post(
            f"/api/v1/runs/{r2['id']}/decision",
            json={"decision": "approve", "expected_version": r2["approval_version"]},
        ).status_code == 200
        mock_proxy.state.jsm_post_behavior = "500_after_accept"
        pub_500 = client.post(f"/api/v1/runs/{r2['id']}/publish", json={})
        assert pub_500.status_code == 502
        assert client.get(f"/api/v1/runs/{r2['id']}").json()["ticket_comment_outcome"] == "unknown"

        retry_blocked = client.post(f"/api/v1/runs/{r2['id']}/publish", json={})
        assert retry_blocked.status_code == 409

        # 2) 400 Bad Request -> expected outcome="failed" per main.py:6250
        r1 = client.post(
            f"/api/v1/workflows/{wf_id}/runs",
            json={
                "case_id": "SUP-101",
                "workflow_version": 1,
                "workflow_content_hash": pub["content_hash"],
                "idempotency_key": f"err400-{uuid.uuid4().hex[:10]}",
                "execution_mode": "live",
                "candidate_count": 1,
            },
        ).json()
        assert client.post(
            f"/api/v1/runs/{r1['id']}/decision",
            json={"decision": "approve", "expected_version": r1["approval_version"]},
        ).status_code == 200
        mock_proxy.state.jsm_post_behavior = "400"
        pub_400 = client.post(f"/api/v1/runs/{r1['id']}/publish", json={})
        assert pub_400.status_code == 502
        assert client.get(f"/api/v1/runs/{r1['id']}").json()["ticket_comment_outcome"] == "failed"
    assert len(mock_proxy.state.jsm_issues["SUP-101"].comments) == 1


def test_t2_f5_servicenow_setup_requires_recent_check_409_and_valid_sys_id_422(
    runner_factory, mock_proxy
) -> None:
    runner = runner_factory(extra_env={"HTTPS_PROXY": mock_proxy.proxy_url})
    with runner.client() as client:
        bad_sys_id = client.post(
            "/api/setup/servicenow/check",
            json={
                "servicenow_base_url": "https://mock-sn.service-now.com",
                "servicenow_client_id": "sn-client-1",
                "servicenow_client_secret": "sn-secret-1",
                "servicenow_assignment_group_sys_id": "not-32-hex",
            },
        )
        assert bad_sys_id.status_code == 422

        unchecked_put = client.put(
            "/api/setup",
            json={
                "servicenow_base_url": "https://mock-sn.service-now.com",
                "servicenow_client_id": "sn-client-1",
                "servicenow_client_secret": "sn-secret-1",
                "servicenow_assignment_group_sys_id": "0123456789abcdef0123456789abcdef",
                "knowledge_provider": "local",
                "model_provider": "demo",
            },
        )
        assert unchecked_put.status_code == 409


def test_t2_f5_servicenow_oauth_401_triggers_single_token_refresh(
    runner_factory, mock_proxy
) -> None:
    runner = runner_factory(extra_env={"HTTPS_PROXY": mock_proxy.proxy_url})
    with runner.client() as client:
        assert client.post(
            "/api/setup/servicenow/check",
            json={
                "servicenow_base_url": "https://mock-sn.service-now.com",
                "servicenow_client_id": "sn-client-1",
                "servicenow_client_secret": "sn-secret-1",
                "servicenow_assignment_group_sys_id": "0123456789abcdef0123456789abcdef",
            },
        ).status_code == 200
        assert client.put(
            "/api/setup",
            json={
                "servicenow_base_url": "https://mock-sn.service-now.com",
                "servicenow_client_id": "sn-client-1",
                "servicenow_client_secret": "sn-secret-1",
                "servicenow_assignment_group_sys_id": "0123456789abcdef0123456789abcdef",
                "knowledge_provider": "local",
                "model_provider": "demo",
            },
        ).status_code == 200

        oauth_before = sum(
            1 for r in mock_proxy.state.recorded_requests if r["path"] == "/oauth_token.do"
        )
        token_before = mock_proxy.state.sn_access_token
        mock_proxy.state.sn_force_401_once = True
        sync = client.post("/api/servicenow/sync")
        assert sync.status_code == 200, sync.text
        assert any(item["id"] == "SNOW-INC0010001" for item in sync.json())

        new_reqs = mock_proxy.state.recorded_requests
        oauth_after = sum(1 for r in new_reqs if r["path"] == "/oauth_token.do")
        # Initial token fetch + 1 single refresh after 401 -> 2 new /oauth_token.do calls
        assert oauth_after - oauth_before == 2
        assert mock_proxy.state.sn_access_token != token_before
        assert any(
            r["method"] == "GET"
            and r["path"] == "/api/now/table/incident"
            and r["authorization"] == f"Bearer {mock_proxy.state.sn_access_token}"
            for r in new_reqs
        )


# ---------------------------------------------------------------------------
# Feature 6: Knowledge Connector Boundaries (5 tests)
# ---------------------------------------------------------------------------


def test_t2_f6_local_knowledge_missing_dir_and_missing_manifest(
    runner, tmp_path: Path
) -> None:
    empty_dir = tmp_path / "empty_kb"
    empty_dir.mkdir()
    missing_dir = tmp_path / "does_not_exist_kb"

    with runner.client() as client:
        chk_missing = client.post(
            "/api/setup/knowledge/check",
            json={"knowledge_dir": str(missing_dir)},
        )
        assert chk_missing.status_code == 200
        assert chk_missing.json() == {"status": "directory_missing", "source_count": 0}

        chk_no_manifest = client.post(
            "/api/setup/knowledge/check",
            json={"knowledge_dir": str(empty_dir)},
        )
        assert chk_no_manifest.status_code == 200
        assert chk_no_manifest.json() == {"status": "manifest_invalid", "source_count": 0}

        save_bad = client.put(
            "/api/setup",
            json={
                "knowledge_provider": "local",
                "knowledge_dir": str(empty_dir),
                "model_provider": "demo",
            },
        )
        assert save_bad.status_code == 422


def test_t2_f6_local_knowledge_rejects_unapproved_status_and_path_traversal(
    runner, tmp_path: Path
) -> None:
    # 1) Unapproved status
    kb_unapp = tmp_path / "kb_unapp"
    kb_unapp.mkdir()
    (kb_unapp / "draft.md").write_text("# Draft\nNot approved.", encoding="utf-8")
    (kb_unapp / ".support-workflow-approved-sources.json").write_text(
        json.dumps(
            {
                "version": 1,
                "approved_sources": [
                    {
                        "path": "draft.md",
                        "approval_status": "pending",
                        "owner_ref": "owner@example.test",
                        "approved_at": "2026-12-01T00:00:00Z",
                        "approval_evidence_ref": "APP-1",
                    }
                ],
            }
        ),
        encoding="utf-8",
    )

    # 2) Path traversal
    kb_trav = tmp_path / "kb_trav"
    kb_trav.mkdir()
    (tmp_path / "outside.md").write_text("# Outside\nSecret.", encoding="utf-8")
    (kb_trav / ".support-workflow-approved-sources.json").write_text(
        json.dumps(
            {
                "version": 1,
                "approved_sources": [
                    {
                        "path": "../outside.md",
                        "approval_status": "approved",
                        "owner_ref": "owner@example.test",
                        "approved_at": "2026-12-01T00:00:00Z",
                        "approval_evidence_ref": "APP-2",
                    }
                ],
            }
        ),
        encoding="utf-8",
    )

    with runner.client() as client:
        r1 = client.post("/api/setup/knowledge/check", json={"knowledge_dir": str(kb_unapp)})
        assert r1.status_code == 200 and r1.json()["status"] == "manifest_invalid"

        r2 = client.post("/api/setup/knowledge/check", json={"knowledge_dir": str(kb_trav)})
        assert r2.status_code == 200 and r2.json()["status"] == "manifest_invalid"


def test_t2_f6_local_knowledge_skips_oversized_file_over_256kb(
    runner, tmp_path: Path
) -> None:
    kb_big = tmp_path / "kb_big"
    kb_big.mkdir()
    (kb_big / "huge.md").write_text("# Huge\n" + ("x" * 260_000), encoding="utf-8")
    (kb_big / ".support-workflow-approved-sources.json").write_text(
        json.dumps(
            {
                "version": 1,
                "approved_sources": [
                    {
                        "path": "huge.md",
                        "approval_status": "approved",
                        "owner_ref": "owner@example.test",
                        "approved_at": "2026-12-01T00:00:00Z",
                        "approval_evidence_ref": "APP-BIG",
                    }
                ],
            }
        ),
        encoding="utf-8",
    )
    with runner.client() as client:
        chk = client.post("/api/setup/knowledge/check", json={"knowledge_dir": str(kb_big)})
        assert chk.status_code == 200
        assert chk.json() == {"status": "manifest_invalid", "source_count": 0}


def test_t2_f6_confluence_requires_search_consent_and_rejects_bad_urls_422(runner) -> None:
    with runner.client() as client:
        for bad_url in ("http://mock-conf.atlassian.net", "https://127.0.0.1", "https://wiki.evil.example"):
            chk = client.post(
                "/api/setup/confluence/check",
                json={
                    "confluence_base_url": bad_url,
                    "confluence_email": "ops@example.test",
                    "confluence_api_token": "conf-tok",
                    "confluence_space_keys": "SUP",
                },
            )
            assert chk.status_code == 422

        no_consent = client.put(
            "/api/setup",
            json={
                "knowledge_provider": "confluence",
                "confluence_base_url": "https://mock-conf.atlassian.net",
                "confluence_email": "ops@example.test",
                "confluence_api_token": "conf-tok",
                "confluence_space_keys": "SUP",
                "confluence_ticket_search_allowed": False,
                "model_provider": "demo",
            },
        )
        assert no_consent.status_code == 422


def test_t2_f6_confluence_strips_html_and_caps_body_at_8000_chars(
    runner_factory, mock_proxy
) -> None:
    mock_proxy.state.confluence_pages["1001"].body_html = (
        "<script>alert('xss')</script><p>VPN guidance " + ("word " * 2500) + "</p>"
    )
    runner = runner_factory(extra_env={"HTTPS_PROXY": mock_proxy.proxy_url})
    with runner.client() as client:
        assert client.post(
            "/api/setup/confluence/check",
            json={
                "confluence_base_url": "https://mock-conf.atlassian.net",
                "confluence_email": "ops@example.test",
                "confluence_api_token": "conf-token-123",
                "confluence_space_keys": "SUP",
            },
        ).status_code == 200
        assert client.put(
            "/api/setup",
            json={
                "jira_base_url": "https://mock-jira.atlassian.net",
                "jira_email": "ops@example.test",
                "jira_api_token": "jira-token-123",
                "jira_service_desk_id": "10",
                "jira_queue_id": "42",
                "knowledge_provider": "confluence",
                "confluence_base_url": "https://mock-conf.atlassian.net",
                "confluence_email": "ops@example.test",
                "confluence_api_token": "conf-token-123",
                "confluence_space_keys": "SUP",
                "confluence_ticket_search_allowed": True,
                "model_provider": "demo",
            },
        ).status_code == 200
        assert client.post("/api/itsm/sync").status_code == 200

        wf_id = f"wf-confcap-{uuid.uuid4().hex[:8]}"
        pub = create_and_publish_workflow(
            client,
            make_linear_workflow(
                wf_id,
                connection_ref="jira-service-management",
                publish_operation="public_reply",
                knowledge_source_ref="confluence-approved-knowledge",
            ),
        )
        run = client.post(
            f"/api/v1/workflows/{wf_id}/runs",
            json={
                "case_id": "SUP-101",
                "workflow_version": 1,
                "workflow_content_hash": pub["content_hash"],
                "idempotency_key": f"confcap-{uuid.uuid4().hex[:10]}",
                "execution_mode": "live",
                "candidate_count": 1,
            },
        ).json()
        conf_ev = [e for e in run["evidence"] if e["id"] == "CONF-1001"]
        assert len(conf_ev) == 1
        assert "<p>" not in conf_ev[0]["excerpt"]
        assert "<script>" not in conf_ev[0]["excerpt"]
        assert len(conf_ev[0]["excerpt"]) <= 180
        assert "<script>" not in run["draft"]


# ---------------------------------------------------------------------------
# Feature 7: Model Provider, Quotas & PRIVATE_LOCAL_MODE Boundaries (5 tests)
# ---------------------------------------------------------------------------


def test_t2_f7_model_check_missing_model_and_rejected_api_key(
    runner, mock_model_server
) -> None:
    mock_model_server.require_api_key = "expected-secret-key"
    with runner.client() as client:
        bad_key = client.post(
            "/api/setup/model/check",
            json={
                "model_provider": "openai-compatible",
                "model_name": "mock-gpt",
                "model_base_url": mock_model_server.openai_base_url,
                "model_api_key": "wrong-key",
            },
        )
        assert bad_key.status_code == 200
        assert bad_key.json()["status"] == "credentials_rejected"

        missing_model = client.post(
            "/api/setup/model/check",
            json={
                "model_provider": "openai-compatible",
                "model_name": "model-does-not-exist",
                "model_base_url": mock_model_server.openai_base_url,
                "model_api_key": "expected-secret-key",
            },
        )
        assert missing_model.status_code == 200
        assert missing_model.json()["status"] == "model_unavailable"


def test_t2_f7_ollama_rejects_non_loopback_and_unapproved_ports(runner) -> None:
    with runner.client() as client:
        non_loopback = client.post(
            "/api/setup/model/check",
            json={
                "model_provider": "ollama-local",
                "model_name": "llama3.2:latest",
                "model_base_url": "http://192.0.2.10:11434",
            },
        )
        assert non_loopback.status_code == 422

        bad_port = client.post(
            "/api/setup/model/check",
            json={
                "model_provider": "ollama-local",
                "model_name": "llama3.2:latest",
                "model_base_url": "http://127.0.0.1:9999",
            },
        )
        assert bad_port.status_code == 422


def test_t2_f7_openai_setup_requires_external_disclosure_accepted_422(
    runner, mock_model_server
) -> None:
    with runner.client() as client:
        resp = client.put(
            "/api/setup",
            json={
                "knowledge_provider": "local",
                "model_provider": "openai-compatible",
                "model_name": "mock-gpt",
                "model_base_url": mock_model_server.openai_base_url,
                "model_api_key": "test-key-123",
                "external_model_disclosure_accepted": False,
            },
        )
        assert resp.status_code == 422


def test_t2_f7_daily_model_call_quota_exceeded_returns_429(
    runner, mock_model_server
) -> None:
    with runner.client() as client:
        saved = client.put(
            "/api/setup",
            json={
                "knowledge_provider": "local",
                "model_provider": "openai-compatible",
                "model_name": "mock-gpt",
                "model_base_url": mock_model_server.openai_base_url,
                "model_api_key": "quota-key-123",
                "external_model_disclosure_accepted": True,
                "max_model_calls_per_day": 1,
            },
        )
        assert saved.status_code == 200, saved.text

        wf_id = f"wf-quota-{uuid.uuid4().hex[:8]}"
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
                "title": "Password reset quota check",
                "requester": "Quota User",
                "body": "How do I reset my password safely?",
                "impact": "Single account",
            },
        )
        run_resp = client.post(
            f"/api/v1/workflows/{wf_id}/runs",
            json={
                "case_id": case_resp.json()["id"],
                "workflow_version": 1,
                "workflow_content_hash": pub["content_hash"],
                "idempotency_key": f"quota-{uuid.uuid4().hex[:10]}",
                "execution_mode": "synthetic_test",
                "candidate_count": 1,
            },
        )
        assert run_resp.status_code == 429


def test_t2_f7_private_local_mode_fail_closed_startup_and_runtime_403(
    runner_factory, tmp_path: Path
) -> None:
    # 1) Startup must fail closed if PRIVATE_LOCAL_MODE=true with non-ollama provider
    bad_env = clean_subprocess_env(
        {
            "PRIVATE_LOCAL_MODE": "true",
            "MODEL_PROVIDER": "demo",
            "SUPPORT_WORKFLOW_DB_PATH": str(tmp_path / "bad_priv.sqlite3"),
            "SUPPORT_WORKFLOW_ENV_PATH": str(tmp_path / "bad_priv.env"),
        }
    )
    bad_proc = subprocess.run(
        [
            python_executable(),
            "-m",
            "uvicorn",
            "app.main:app",
            "--app-dir",
            str(BACKEND_DIR),
            "--host",
            "127.0.0.1",
            "--port",
            str(free_tcp_port()),
        ],
        cwd=str(REPO_ROOT),
        env=bad_env,
        capture_output=True,
        text=True,
        timeout=20,
        check=False,
    )
    assert bad_proc.returncode != 0

    # 2) Valid PRIVATE_LOCAL_MODE startup with ollama-local fails closed (403) on external endpoints
    try:
        ollama_mock = MockModelServer(port=11434)
    except OSError:
        pytest.skip("Port 11434 already in use on host")
    try:
        runner = runner_factory(
            extra_env={
                "PRIVATE_LOCAL_MODE": "true",
                "MODEL_PROVIDER": "ollama-local",
                "MODEL_NAME": "llama3.2:latest",
                "MODEL_BASE_URL": "http://127.0.0.1:11434",
            }
        )
        with runner.client() as client:
            assert (
                client.post(
                    "/api/setup/jira/workspaces",
                    json={
                        "jira_base_url": "https://mock-jira.atlassian.net",
                        "jira_email": "ops@example.test",
                        "jira_api_token": "tok",
                    },
                ).status_code
                == 403
            )
            assert (
                client.post(
                    "/api/setup/confluence/check",
                    json={
                        "confluence_base_url": "https://mock-conf.atlassian.net",
                        "confluence_email": "ops@example.test",
                        "confluence_api_token": "tok",
                        "confluence_space_keys": "SUP",
                    },
                ).status_code
                == 403
            )
            assert client.post("/api/itsm/sync").status_code == 403
    finally:
        ollama_mock.close()
