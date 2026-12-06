"""Tier 1 E2E tests for Runner Core (Features 1, 2, 3, 4 — 20 tests)."""

from __future__ import annotations

import subprocess
import uuid

from tests_e2e.conftest import (
    create_and_publish_workflow,
    make_linear_workflow,
    make_routing_workflow,
)
from tests_e2e.harness.processes import REPO_ROOT

# ---------------------------------------------------------------------------
# Feature 1: Git & Workspace Baseline (main f59e32d) + Clean Tree / Docs / Static
# ---------------------------------------------------------------------------


def test_t1_f1_git_branch_is_main_with_f59e32d_ancestor() -> None:
    branch = subprocess.run(
        ["git", "rev-parse", "--abbrev-ref", "HEAD"],
        cwd=str(REPO_ROOT),
        capture_output=True,
        text=True,
        check=True,
    ).stdout.strip()
    assert branch == "main"

    ancestor = subprocess.run(
        ["git", "merge-base", "--is-ancestor", "f59e32d", "HEAD"],
        cwd=str(REPO_ROOT),
        capture_output=True,
        text=True,
        check=False,
    )
    assert ancestor.returncode == 0


def test_t1_f1_git_status_clean_on_e2e_docs_and_no_conflict_markers() -> None:
    diff_check = subprocess.run(
        ["git", "diff", "--check"],
        cwd=str(REPO_ROOT),
        capture_output=True,
        text=True,
        check=False,
    )
    assert diff_check.returncode == 0, diff_check.stdout + diff_check.stderr

    status_lines = subprocess.run(
        ["git", "status", "--porcelain"],
        cwd=str(REPO_ROOT),
        capture_output=True,
        text=True,
        check=True,
    ).stdout.splitlines()
    unmerged_codes = {"UU", "AA", "DD", "AU", "UA", "DU", "UD"}
    assert not any(line[:2] in unmerged_codes for line in status_lines if len(line) >= 2)

    tracked = subprocess.run(
        ["git", "ls-files", "--error-unmatch", "README.md", "docs/operations-recovery.md", "compose.yaml"],
        cwd=str(REPO_ROOT),
        capture_output=True,
        text=True,
        check=False,
    )
    assert tracked.returncode == 0, tracked.stderr


def test_t1_f1_git_remote_origin_and_default_branch_baseline() -> None:
    origin_url = subprocess.run(
        ["git", "remote", "get-url", "origin"],
        cwd=str(REPO_ROOT),
        capture_output=True,
        text=True,
        check=True,
    ).stdout.strip()
    assert "Younsko/support-workflow-studio" in origin_url

    origin_head = subprocess.run(
        ["git", "symbolic-ref", "refs/remotes/origin/HEAD"],
        cwd=str(REPO_ROOT),
        capture_output=True,
        text=True,
        check=True,
    ).stdout.strip()
    assert origin_head == "refs/remotes/origin/codex/clean-public"


def test_t1_f1_readme_and_required_docs_exist() -> None:
    readme = REPO_ROOT / "README.md"
    assert readme.is_file()
    assert len(readme.read_text(encoding="utf-8")) > 200

    for rel_path in (
        "docs/api-v1.md",
        "docs/operations-recovery.md",
        "docs/data-retention-design.md",
        "docs/self-hosted-container.md",
    ):
        doc = REPO_ROOT / rel_path
        assert doc.is_file(), f"Missing doc: {rel_path}"
        assert len(doc.read_text(encoding="utf-8").strip()) > 100


def test_t1_f1_static_frontend_entrypoints_built() -> None:
    static_dir = REPO_ROOT / "backend" / "app" / "static"
    index_html = static_dir / "index.html"
    cp_html = static_dir / "control-plane.html"
    assert index_html.is_file()
    assert cp_html.is_file()
    assert "assets/" in index_html.read_text(encoding="utf-8")
    assert "assets/" in cp_html.read_text(encoding="utf-8")

    assets_dir = static_dir / "assets"
    assert assets_dir.is_dir()
    js_files = list(assets_dir.glob("*.js"))
    css_files = list(assets_dir.glob("*.css"))
    assert len(js_files) >= 2
    assert len(css_files) >= 1


# ---------------------------------------------------------------------------
# Feature 2: Local Build, Install-Guide Launch & Health Probes
# ---------------------------------------------------------------------------


def test_t1_f2_run_demo_launcher_boots_and_serves_health(demo_launcher_factory) -> None:
    demo = demo_launcher_factory()
    import httpx

    with httpx.Client(base_url=demo.base_url, trust_env=False, timeout=10.0) as client:
        live = client.get("/health/live")
        ready = client.get("/health/ready")
        api_health = client.get("/api/health")
    assert live.status_code == 200 and live.json() == {"status": "alive"}
    assert ready.status_code == 200 and ready.json()["status"] == "ready"
    assert api_health.status_code == 200
    assert api_health.json()["provider_mode"] == "demo"


def test_t1_f2_health_live_and_ready_probes(runner) -> None:
    with runner.client() as client:
        live = client.get("/health/live")
        ready = client.get("/health/ready")
    assert live.status_code == 200
    assert live.json() == {"status": "alive"}
    assert ready.status_code == 200
    assert ready.json() == {"status": "ready", "storage": "available"}


def test_t1_f2_api_health_exposes_non_secret_runtime_state(runner) -> None:
    with runner.client() as client:
        resp = client.get("/api/health")
    assert resp.status_code == 200
    data = resp.json()
    assert data["status"] == "ok"
    assert data["provider_mode"] == "demo"
    assert data["private_local_mode"] is False
    assert isinstance(data["max_model_calls_per_run"], int)
    assert isinstance(data["max_model_calls_per_day"], int)
    assert "workspace_model_usage" in data


def test_t1_f2_setup_get_put_and_readiness(runner) -> None:
    with runner.client() as client:
        initial = client.get("/api/setup")
        assert initial.status_code == 200
        assert initial.json()["model_provider"] == "demo"

        saved = client.put(
            "/api/setup",
            json={
                "knowledge_provider": "local",
                "model_provider": "demo",
                "max_model_calls_per_day": 250,
            },
        )
        assert saved.status_code == 200
        assert saved.json()["saved"] is True
        assert saved.json()["max_model_calls_per_day"] == 250

        readiness = client.get("/api/setup/readiness")
        assert readiness.status_code == 200
        check_ids = {item["id"] for item in readiness.json()["checks"]}
        assert check_ids == {
            "jira_queue",
            "approved_knowledge",
            "model_provider",
            "published_workflow_test",
        }


def test_t1_f2_integrations_status_and_static_root_html(runner) -> None:
    with runner.client() as client:
        status_resp = client.get("/api/integrations/status")
        assert status_resp.status_code == 200
        status_json = status_resp.json()
        assert status_json["servicenow_public_reply_enabled"] is False
        assert status_json["github_configured"] is False

        root_resp = client.get("/")
        assert root_resp.status_code == 200
        assert "text/html" in root_resp.headers["content-type"]
        assert root_resp.headers.get("x-content-type-options") == "nosniff"
        assert root_resp.headers.get("x-frame-options") == "DENY"


# ---------------------------------------------------------------------------
# Feature 3: Support Workflow Pipeline & Version Registry
# ---------------------------------------------------------------------------


def test_t1_f3_create_workflow_draft_v1_returns_201_and_etag(runner) -> None:
    wf_id = f"wf-create-{uuid.uuid4().hex[:8]}"
    definition = make_linear_workflow(wf_id)
    with runner.client() as client:
        resp = client.post("/api/v1/workflows", json={"definition": definition})
        assert resp.status_code == 201
        assert resp.headers.get("etag") == '"1"'
        body = resp.json()
        assert body["revision"] == 1
        assert body["saved"] is True
        assert body["definition"]["id"] == wf_id

        listed = client.get("/api/v1/workflows")
        assert listed.status_code == 200
        assert any(item["id"] == wf_id for item in listed.json())


def test_t1_f3_update_draft_with_expected_revision_and_audit(runner) -> None:
    wf_id = f"wf-update-{uuid.uuid4().hex[:8]}"
    definition = make_linear_workflow(wf_id)
    with runner.client() as client:
        created = client.post("/api/v1/workflows", json={"definition": definition}).json()
        updated_def = {**created["definition"], "name": "Updated E2E workflow"}
        put_resp = client.put(
            f"/api/v1/workflows/{wf_id}/draft",
            json={"definition": updated_def, "expected_revision": created["revision"]},
        )
        assert put_resp.status_code == 200
        assert put_resp.json()["revision"] == 2
        assert put_resp.headers.get("etag") == '"2"'

        audit_resp = client.get(f"/api/v1/workflows/{wf_id}/audit")
        assert audit_resp.status_code == 200
        assert len(audit_resp.json()) >= 2


def test_t1_f3_validate_valid_and_invalid_workflow_draft(runner) -> None:
    wf_id = f"wf-val-{uuid.uuid4().hex[:8]}"
    valid_def = make_linear_workflow(wf_id)
    invalid_def = {**valid_def, "name": "Workflow with gsk_1234567890123456789012345"}
    with runner.client() as client:
        ok_resp = client.post(f"/api/v1/workflows/{wf_id}/validate", json=valid_def)
        assert ok_resp.status_code == 200
        assert ok_resp.json()["valid"] is True

        bad_resp = client.post(f"/api/v1/workflows/{wf_id}/validate", json=invalid_def)
        assert bad_resp.status_code == 200
        bad_body = bad_resp.json()
        assert bad_body["valid"] is False
        assert any(issue["code"] == "inline_secret" for issue in bad_body["issues"])


def test_t1_f3_publish_immutable_version_and_remove_draft(runner) -> None:
    wf_id = f"wf-pub-{uuid.uuid4().hex[:8]}"
    definition = make_linear_workflow(wf_id)
    with runner.client() as client:
        published = create_and_publish_workflow(client, definition)
        assert len(published["content_hash"]) == 64
        assert published["definition"]["status"] == "published"

        bundle = client.get(f"/api/v1/workflows/{wf_id}")
        assert bundle.status_code == 200
        bundle_json = bundle.json()
        assert bundle_json["draft"] is None
        assert len(bundle_json["published"]) == 1
        assert bundle_json["published"][0]["definition"]["version"] == 1


def test_t1_f3_fork_v2_and_conditional_n1_n3_plus_routing_execution(runner) -> None:
    wf_id = f"wf-route-{uuid.uuid4().hex[:8]}"
    with runner.client() as client:
        create_and_publish_workflow(client, make_linear_workflow(wf_id))
        forked = client.post(f"/api/v1/workflows/{wf_id}/fork")
        assert forked.status_code == 200
        fork_data = forked.json()
        assert fork_data["definition"]["version"] == 2
        assert fork_data["definition"]["status"] == "draft"

        routing_v2 = make_routing_workflow(wf_id)
        routing_v2["version"] = 2
        put_resp = client.put(
            f"/api/v1/workflows/{wf_id}/draft",
            json={"definition": routing_v2, "expected_revision": fork_data["revision"]},
        )
        assert put_resp.status_code == 200

        pub_v2 = client.post(
            f"/api/v1/workflows/{wf_id}/publish",
            json={"definition": put_resp.json()["definition"], "expected_revision": put_resp.json()["revision"]},
        )
        assert pub_v2.status_code == 200
        v2_hash = pub_v2.json()["content_hash"]

        case_resp = client.post(
            "/api/cases",
            json={
                "title": "Unexpected security prompt for all users",
                "requester": "Security Desk",
                "body": "Multiple employees report an unexpected security prompt and potential phishing alert.",
                "impact": "Entire company potentially affected",
            },
        )
        assert case_resp.status_code == 201
        case_id = case_resp.json()["id"]

        run_resp = client.post(
            f"/api/v1/workflows/{wf_id}/runs",
            json={
                "case_id": case_id,
                "workflow_version": 2,
                "workflow_content_hash": v2_hash,
                "idempotency_key": f"route-{uuid.uuid4().hex[:10]}",
                "execution_mode": "synthetic_test",
                "candidate_count": 1,
            },
        )
        assert run_resp.status_code == 201
        run = run_resp.json()
        assert run["support_level"] == "N3+"
        assert run["workflow_node_statuses"]["agent_n3_plus"] == "completed"
        assert run["workflow_node_statuses"]["agent_n1"] == "skipped"


# ---------------------------------------------------------------------------
# Feature 4: Separate Human Approval & External Publication + Freshness/Idempotency
# ---------------------------------------------------------------------------


def _run_synthetic_to_awaiting_human(client) -> tuple[str, dict]:
    wf_id = f"wf-gate-{uuid.uuid4().hex[:8]}"
    pub = create_and_publish_workflow(client, make_linear_workflow(wf_id))
    case_resp = client.post(
        "/api/cases",
        json={
            "title": "Password reset self-service inquiry",
            "requester": "Alice Tester",
            "body": "How do I reset my password? I can still sign in and do not see an error.",
            "impact": "Single account",
        },
    )
    assert case_resp.status_code == 201
    case_id = case_resp.json()["id"]
    run_resp = client.post(
        f"/api/v1/workflows/{wf_id}/runs",
        json={
            "case_id": case_id,
            "workflow_version": 1,
            "workflow_content_hash": pub["content_hash"],
            "idempotency_key": f"gate-{uuid.uuid4().hex[:10]}",
            "execution_mode": "synthetic_test",
            "candidate_count": 1,
        },
    )
    assert run_resp.status_code == 201
    return wf_id, run_resp.json()


def test_t1_f4_synthetic_case_and_run_reach_awaiting_human(runner) -> None:
    with runner.client() as client:
        _, run = _run_synthetic_to_awaiting_human(client)
    assert run["status"] == "awaiting_human"
    assert run["score"] >= 9.0
    assert run["approval_version"] >= 0
    assert run["ticket_comment_published"] is False


def test_t1_f4_approve_with_expected_version_keeps_external_unwritten(runner) -> None:
    with runner.client() as client:
        _, run = _run_synthetic_to_awaiting_human(client)
        approved = client.post(
            f"/api/v1/runs/{run['id']}/decision",
            json={"decision": "approve", "expected_version": run["approval_version"]},
        )
    assert approved.status_code == 200
    body = approved.json()
    assert body["status"] == "approved"
    assert body["human_decision"] == "Approved by reviewer; not sent"
    assert body["ticket_comment_published"] is False


def test_t1_f4_separate_simulate_publication_records_non_external_event(runner) -> None:
    with runner.client() as client:
        _, run = _run_synthetic_to_awaiting_human(client)
        app_resp = client.post(
            f"/api/v1/runs/{run['id']}/decision",
            json={"decision": "approve", "expected_version": run["approval_version"]},
        )
        assert app_resp.status_code == 200

        sim = client.post(f"/api/workflows/{run['id']}/simulate-publication", json={})
        assert sim.status_code == 200
        sim_body = sim.json()
        assert sim_body["simulated"] is True
        assert sim_body["external_write"] is False
        assert sim_body["event_id"]

        events = client.get(f"/api/v1/runs/{run['id']}/events")
        assert events.status_code == 200
        assert any(ev["event_id"] == sim_body["event_id"] for ev in events.json())


def test_t1_f4_human_edit_increments_version_and_stays_awaiting_human(runner) -> None:
    with runner.client() as client:
        _, run = _run_synthetic_to_awaiting_human(client)
        edited = client.post(
            f"/api/v1/runs/{run['id']}/decision",
            json={
                "decision": "edit",
                "expected_version": run["approval_version"],
                "edited_draft": (
                    "Thank you for reaching out. Please use the approved self-service portal "
                    "(KB-410) to reset your password without sharing your current password or "
                    "recovery code. Let us know if you see an error message."
                ),
            },
        )
    assert edited.status_code == 200
    body = edited.json()
    assert body["status"] == "awaiting_human"
    assert body["human_edited"] is True
    assert body["revision_count"] == 1
    assert body["approval_version"] == run["approval_version"] + 1


def test_t1_f4_human_reject_sets_rejected_status(runner) -> None:
    with runner.client() as client:
        _, run = _run_synthetic_to_awaiting_human(client)
        rejected = client.post(
            f"/api/v1/runs/{run['id']}/decision",
            json={"decision": "reject", "expected_version": run["approval_version"]},
        )
    assert rejected.status_code == 200
    body = rejected.json()
    assert body["status"] == "rejected"
    assert body["human_decision"] == "Rejected by reviewer"
