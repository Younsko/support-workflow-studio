"""Tier 1 E2E tests for Connectors & Model Providers (Features 5, 6, 7 — 15 tests)."""

from __future__ import annotations

import json
import uuid
from pathlib import Path

import pytest

from tests_e2e.conftest import (
    create_and_publish_workflow,
    create_approved_local_kb,
    make_linear_workflow,
)
from tests_e2e.harness.mock_servers import MockModelServer

# ---------------------------------------------------------------------------
# Feature 5: ITSM Connectors (JSM Cloud & ServiceNow Read-Only)
# ---------------------------------------------------------------------------


def test_t1_f5_jsm_discovery_workspaces_and_queues(runner_factory, mock_proxy) -> None:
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
        assert desks.json() == [{"id": "10", "name": "IT Support Desk", "key": "SUP"}]

        queues = client.post(
            "/api/setup/jira/queues",
            json={
                "jira_base_url": "https://mock-jira.atlassian.net",
                "jira_email": "ops@example.test",
                "jira_api_token": "jira-token-123",
                "service_desk_id": "10",
            },
        )
        assert queues.status_code == 200, queues.text
        assert queues.json() == [{"id": "42", "name": "All open"}]


def test_t1_f5_jsm_setup_persist_and_itsm_sync(runner_factory, mock_proxy) -> None:
    runner = runner_factory(extra_env={"HTTPS_PROXY": mock_proxy.proxy_url})
    with runner.client() as client:
        saved = client.put(
            "/api/setup",
            json={
                "jira_base_url": "https://mock-jira.atlassian.net",
                "jira_email": "ops@example.test",
                "jira_api_token": "jira-token-123",
                "jira_service_desk_id": "10",
                "jira_queue_id": "42",
                "knowledge_provider": "local",
                "model_provider": "demo",
            },
        )
        assert saved.status_code == 200, saved.text
        assert saved.json()["jira_connected"] is True

        synced = client.post("/api/itsm/sync")
        assert synced.status_code == 200, synced.text
        ids = [c["id"] for c in synced.json()]
        assert "SUP-101" in ids


def test_t1_f5_jsm_full_run_approve_and_separate_publish_posts_comment(
    runner_factory, mock_proxy, tmp_path: Path
) -> None:
    kb_dir = create_approved_local_kb(tmp_path / "kb_jsm")
    runner = runner_factory(extra_env={"HTTPS_PROXY": mock_proxy.proxy_url})
    with runner.client() as client:
        setup_resp = client.put(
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
        assert setup_resp.status_code == 200, setup_resp.text
        sync_resp = client.post("/api/itsm/sync")
        assert sync_resp.status_code == 200

        wf_id = f"wf-jsm-{uuid.uuid4().hex[:8]}"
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
                "idempotency_key": f"jsm-run-{uuid.uuid4().hex[:10]}",
                "execution_mode": "live",
                "candidate_count": 1,
            },
        )
        assert run_resp.status_code == 201, run_resp.text
        run = run_resp.json()
        assert run["status"] == "awaiting_human"
        assert run["score"] >= 9.0

        approved = client.post(
            f"/api/v1/runs/{run['id']}/decision",
            json={"decision": "approve", "expected_version": run["approval_version"]},
        )
        assert approved.status_code == 200, approved.text
        assert len(mock_proxy.state.jsm_issues["SUP-101"].comments) == 0

        published = client.post(f"/api/v1/runs/{run['id']}/publish", json={})
        assert published.status_code == 200, published.text
        pub_body = published.json()
        assert pub_body["published"] is True
        assert pub_body["public"] is True
        assert pub_body["comment_id"]

    comments = mock_proxy.state.jsm_issues["SUP-101"].comments
    assert len(comments) == 1
    assert comments[0]["id"] == pub_body["comment_id"]
    assert comments[0]["body"] == run["draft"]


def test_t1_f5_servicenow_group_discovery_and_check(runner_factory, mock_proxy) -> None:
    runner = runner_factory(extra_env={"HTTPS_PROXY": mock_proxy.proxy_url})
    with runner.client() as client:
        groups = client.post(
            "/api/setup/servicenow/groups",
            json={
                "servicenow_base_url": "https://mock-sn.service-now.com",
                "servicenow_client_id": "sn-client-1",
                "servicenow_client_secret": "sn-secret-1",
            },
        )
        assert groups.status_code == 200, groups.text
        assert groups.json() == [
            {"id": "0123456789abcdef0123456789abcdef", "name": "Support Tier 2"}
        ]

        check = client.post(
            "/api/setup/servicenow/check",
            json={
                "servicenow_base_url": "https://mock-sn.service-now.com",
                "servicenow_client_id": "sn-client-1",
                "servicenow_client_secret": "sn-secret-1",
                "servicenow_assignment_group_sys_id": "0123456789abcdef0123456789abcdef",
            },
        )
        assert check.status_code == 200, check.text
        assert check.json() == {"connected": True, "sample_count": 1, "writes_enabled": False}


def test_t1_f5_servicenow_setup_and_sync_approval_only(
    runner_factory, mock_proxy, tmp_path: Path
) -> None:
    kb_dir = create_approved_local_kb(tmp_path / "kb_sn")
    runner = runner_factory(extra_env={"HTTPS_PROXY": mock_proxy.proxy_url})
    with runner.client() as client:
        check = client.post(
            "/api/setup/servicenow/check",
            json={
                "servicenow_base_url": "https://mock-sn.service-now.com",
                "servicenow_client_id": "sn-client-1",
                "servicenow_client_secret": "sn-secret-1",
                "servicenow_assignment_group_sys_id": "0123456789abcdef0123456789abcdef",
            },
        )
        assert check.status_code == 200

        saved = client.put(
            "/api/setup",
            json={
                "servicenow_base_url": "https://mock-sn.service-now.com",
                "servicenow_client_id": "sn-client-1",
                "servicenow_client_secret": "sn-secret-1",
                "servicenow_assignment_group_sys_id": "0123456789abcdef0123456789abcdef",
                "knowledge_provider": "local",
                "knowledge_dir": str(kb_dir),
                "model_provider": "demo",
            },
        )
        assert saved.status_code == 200, saved.text
        assert saved.json()["servicenow_connected"] is True

        synced = client.post("/api/servicenow/sync")
        assert synced.status_code == 200, synced.text
        assert any(c["id"] == "SNOW-INC0010001" for c in synced.json())

        wf_id = f"wf-sn-{uuid.uuid4().hex[:8]}"
        pub = create_and_publish_workflow(
            client,
            make_linear_workflow(
                wf_id,
                connection_ref="servicenow",
                publish_operation="approval_only",
                knowledge_source_ref="local-approved-knowledge",
            ),
        )
        run_resp = client.post(
            f"/api/v1/workflows/{wf_id}/runs",
            json={
                "case_id": "SNOW-INC0010001",
                "workflow_version": 1,
                "workflow_content_hash": pub["content_hash"],
                "idempotency_key": f"sn-run-{uuid.uuid4().hex[:10]}",
                "execution_mode": "live",
                "candidate_count": 1,
            },
        )
        assert run_resp.status_code == 201, run_resp.text
        assert run_resp.json()["status"] == "awaiting_human"
    assert mock_proxy.state.sn_post_attempts == 0


# ---------------------------------------------------------------------------
# Feature 6: Knowledge Connectors (Local Approved Folder & Confluence Cloud)
# ---------------------------------------------------------------------------


def test_t1_f6_local_knowledge_default_fallback_kb(runner) -> None:
    with runner.client() as client:
        wf_id = f"wf-kb-def-{uuid.uuid4().hex[:8]}"
        pub = create_and_publish_workflow(client, make_linear_workflow(wf_id))
        case_resp = client.post(
            "/api/cases",
            json={
                "title": "VPN connection drops frequently",
                "requester": "Dev User",
                "body": "My corporate VPN connection drops every few minutes on laptop.",
                "impact": "Remote work slowed",
            },
        )
        assert case_resp.status_code == 201
        run_resp = client.post(
            f"/api/v1/workflows/{wf_id}/runs",
            json={
                "case_id": case_resp.json()["id"],
                "workflow_version": 1,
                "workflow_content_hash": pub["content_hash"],
                "idempotency_key": f"kb-def-{uuid.uuid4().hex[:10]}",
                "execution_mode": "synthetic_test",
                "candidate_count": 1,
            },
        )
        assert run_resp.status_code == 201
        ev_ids = [item["id"] for item in run_resp.json()["evidence"]]
        assert any(eid.startswith("KB-") for eid in ev_ids)


def test_t1_f6_local_approved_folder_check_and_retrieval(
    runner_factory, mock_proxy, tmp_path: Path
) -> None:
    kb_dir = tmp_path / "approved_kb"
    kb_dir.mkdir(parents=True)
    (kb_dir / "vpn_guide.md").write_text(
        "# VPN Sleep Recovery\nVerify normal connectivity and collect exact timestamps without sharing credentials.",
        encoding="utf-8",
    )
    (kb_dir / ".support-workflow-approved-sources.json").write_text(
        json.dumps(
            {
                "version": 1,
                "approved_sources": [
                    {
                        "path": "vpn_guide.md",
                        "approval_status": "approved",
                        "owner_ref": "kb-owner@example.test",
                        "approved_at": "2026-12-01T00:00:00Z",
                        "approval_evidence_ref": "SEC-APP-42",
                    }
                ],
            }
        ),
        encoding="utf-8",
    )

    runner = runner_factory(extra_env={"HTTPS_PROXY": mock_proxy.proxy_url})
    with runner.client() as client:
        chk = client.post("/api/setup/knowledge/check", json={"knowledge_dir": str(kb_dir)})
        assert chk.status_code == 200, chk.text
        assert chk.json() == {"status": "ready", "source_count": 1}

        saved = client.put(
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
        assert saved.status_code == 200, saved.text
        client.post("/api/itsm/sync")

        wf_id = f"wf-local-{uuid.uuid4().hex[:8]}"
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
                "idempotency_key": f"local-kb-{uuid.uuid4().hex[:10]}",
                "execution_mode": "live",
                "candidate_count": 1,
            },
        )
        assert run_resp.status_code == 201, run_resp.text
        ev_ids = [item["id"] for item in run_resp.json()["evidence"]]
        assert any(eid.startswith("LOCAL-") for eid in ev_ids)


def test_t1_f6_confluence_check_via_proxy(runner_factory, mock_proxy) -> None:
    runner = runner_factory(extra_env={"HTTPS_PROXY": mock_proxy.proxy_url})
    with runner.client() as client:
        resp = client.post(
            "/api/setup/confluence/check",
            json={
                "confluence_base_url": "https://mock-conf.atlassian.net",
                "confluence_email": "ops@example.test",
                "confluence_api_token": "conf-token-123",
                "confluence_space_keys": "SUP",
            },
        )
    assert resp.status_code == 200, resp.text
    assert resp.json() == {"site_reachable": True, "result_count": 1}


def _setup_confluence_and_run(runner_factory, mock_proxy) -> dict:
    runner = runner_factory(extra_env={"HTTPS_PROXY": mock_proxy.proxy_url})
    with runner.client() as client:
        chk = client.post(
            "/api/setup/confluence/check",
            json={
                "confluence_base_url": "https://mock-conf.atlassian.net",
                "confluence_email": "ops@example.test",
                "confluence_api_token": "conf-token-123",
                "confluence_space_keys": "SUP",
            },
        )
        assert chk.status_code == 200
        saved = client.put(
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
        )
        assert saved.status_code == 200, saved.text
        client.post("/api/itsm/sync")

        wf_id = f"wf-conf-{uuid.uuid4().hex[:8]}"
        pub = create_and_publish_workflow(
            client,
            make_linear_workflow(
                wf_id,
                connection_ref="jira-service-management",
                publish_operation="public_reply",
                knowledge_source_ref="confluence-approved-knowledge",
            ),
        )
        run_resp = client.post(
            f"/api/v1/workflows/{wf_id}/runs",
            json={
                "case_id": "SUP-101",
                "workflow_version": 1,
                "workflow_content_hash": pub["content_hash"],
                "idempotency_key": f"conf-run-{uuid.uuid4().hex[:10]}",
                "execution_mode": "live",
                "candidate_count": 1,
            },
        )
        assert run_resp.status_code == 201, run_resp.text
        return run_resp.json()


def test_t1_f6_confluence_bounded_search_keyword_minimization(
    runner_factory, mock_proxy
) -> None:
    mock_proxy.state.jsm_issues["SUP-101"].description = (
        "Contact private.person@secret-corp.example about UUID "
        "12345678-1234-1234-1234-1234567890ab for corporate VPN sleep disconnects "
        "laptop network gateway latency troubleshooting recovery."
    )
    _setup_confluence_and_run(runner_factory, mock_proxy)
    ticket_cqls = [c for c in mock_proxy.state.confluence_search_cqls if 'text ~ "' in c]
    assert len(ticket_cqls) >= 1
    cql = ticket_cqls[-1]
    assert 'space IN ("SUP")' in cql
    assert "private.person" not in cql
    assert "12345678" not in cql
    terms = cql.count('text ~ "')
    assert 1 <= terms <= 8


def test_t1_f6_confluence_evidence_metadata_in_run(runner_factory, mock_proxy) -> None:
    run = _setup_confluence_and_run(runner_factory, mock_proxy)
    conf_ev = [item for item in run["evidence"] if item["id"] == "CONF-1001"]
    assert len(conf_ev) == 1
    assert conf_ev[0]["category"] == "confluence"
    assert conf_ev[0]["source_version"] == "1"
    assert conf_ev[0]["space_key"] == "SUP"
    assert conf_ev[0]["last_modified"]


# ---------------------------------------------------------------------------
# Feature 7: Model Providers (Demo, Ollama, OpenAI-Compatible, Quotas, PRIVATE_LOCAL_MODE)
# ---------------------------------------------------------------------------


def test_t1_f7_demo_provider_run_makes_zero_external_model_calls(
    runner, mock_model_server
) -> None:
    with runner.client() as client:
        wf_id = f"wf-demo-{uuid.uuid4().hex[:8]}"
        pub = create_and_publish_workflow(client, make_linear_workflow(wf_id))
        case_resp = client.post(
            "/api/cases",
            json={
                "title": "Password reset question",
                "requester": "User One",
                "body": "How do I reset my password without losing access?",
                "impact": "One account",
            },
        )
        run_resp = client.post(
            f"/api/v1/workflows/{wf_id}/runs",
            json={
                "case_id": case_resp.json()["id"],
                "workflow_version": 1,
                "workflow_content_hash": pub["content_hash"],
                "idempotency_key": f"demo-{uuid.uuid4().hex[:10]}",
                "execution_mode": "synthetic_test",
                "candidate_count": 1,
            },
        )
        assert run_resp.status_code == 201
        assert run_resp.json()["provider_mode"] == "demo"
        assert run_resp.json()["model_calls"] == 0
    assert len(mock_model_server.calls) == 0


def test_t1_f7_openai_compatible_check_and_live_run(
    runner_factory, mock_model_server, mock_proxy, tmp_path: Path
) -> None:
    kb_dir = create_approved_local_kb(tmp_path / "kb_oai")
    runner = runner_factory(extra_env={"HTTPS_PROXY": mock_proxy.proxy_url})
    with runner.client(timeout=120) as client:
        chk = client.post(
            "/api/setup/model/check",
            json={
                "model_provider": "openai-compatible",
                "model_name": "mock-gpt",
                "model_base_url": mock_model_server.openai_base_url,
                "model_api_key": "test-openai-key",
            },
        )
        assert chk.status_code == 200, chk.text
        assert chk.json()["status"] == "ready"
        assert chk.json()["inference_sent"] is False

        saved = client.put(
            "/api/setup",
            json={
                "jira_base_url": "https://mock-jira.atlassian.net",
                "jira_email": "ops@example.test",
                "jira_api_token": "jira-token-123",
                "jira_service_desk_id": "10",
                "jira_queue_id": "42",
                "knowledge_provider": "local",
                "knowledge_dir": str(kb_dir),
                "model_provider": "openai-compatible",
                "model_name": "mock-gpt",
                "model_base_url": mock_model_server.openai_base_url,
                "model_api_key": "test-openai-key",
                "external_model_disclosure_accepted": True,
            },
        )
        assert saved.status_code == 200, saved.text
        client.post("/api/itsm/sync")

        wf_id = f"wf-oai-{uuid.uuid4().hex[:8]}"
        pub = create_and_publish_workflow(
            client,
            make_linear_workflow(
                wf_id,
                connection_ref="jira-service-management",
                publish_operation="public_reply",
                knowledge_source_ref="local-approved-knowledge",
                provider="openai-compatible",
                model_ref="openai-compatible:mock-gpt",
            ),
        )
        run_resp = client.post(
            f"/api/v1/workflows/{wf_id}/runs",
            json={
                "case_id": "SUP-101",
                "workflow_version": 1,
                "workflow_content_hash": pub["content_hash"],
                "idempotency_key": f"oai-{uuid.uuid4().hex[:10]}",
                "execution_mode": "live",
                "candidate_count": 1,
            },
        )
        assert run_resp.status_code == 201, run_resp.text
        run = run_resp.json()
        assert run["provider_mode"] == "live"
        assert run["model_calls"] > 0
        assert run["score"] >= 9.0
    assert any(c["path"] == "/v1/chat/completions" for c in mock_model_server.calls)


def test_t1_f7_ollama_local_check_and_private_local_mode_run(runner_factory) -> None:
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
            health = client.get("/api/health")
            assert health.status_code == 200
            assert health.json()["private_local_mode"] is True
            assert health.json()["provider"] == "ollama-local"

            chk = client.post(
                "/api/setup/model/check",
                json={
                    "model_provider": "ollama-local",
                    "model_name": "llama3.2:latest",
                    "model_base_url": "http://127.0.0.1:11434",
                },
            )
            assert chk.status_code == 200, chk.text
            assert chk.json()["status"] == "ready"

            wf_id = f"wf-ollama-{uuid.uuid4().hex[:8]}"
            pub = create_and_publish_workflow(
                client,
                make_linear_workflow(
                    wf_id,
                    provider="ollama-local",
                    model_ref="ollama-local:llama3.2:latest",
                ),
            )
            case_resp = client.post(
                "/api/cases",
                json={
                    "title": "VPN issue in private mode",
                    "requester": "Private User",
                    "body": "My VPN disconnects when laptop wakes from sleep.",
                    "impact": "Single user",
                },
            )
            run_resp = client.post(
                f"/api/v1/workflows/{wf_id}/runs",
                json={
                    "case_id": case_resp.json()["id"],
                    "workflow_version": 1,
                    "workflow_content_hash": pub["content_hash"],
                    "idempotency_key": f"ollama-{uuid.uuid4().hex[:10]}",
                    "execution_mode": "synthetic_test",
                    "candidate_count": 1,
                },
            )
            assert run_resp.status_code == 201, run_resp.text
            assert run_resp.json()["provider_mode"] == "live"
            assert run_resp.json()["model_calls"] > 0
        assert any(c["path"] == "/api/chat" for c in ollama_mock.calls)
    finally:
        ollama_mock.close()


def test_t1_f7_quota_config_persists_in_health(runner) -> None:
    with runner.client() as client:
        saved = client.put(
            "/api/setup",
            json={
                "knowledge_provider": "local",
                "model_provider": "demo",
                "max_model_calls_per_run": 18,
                "max_model_calls_per_day": 123,
            },
        )
        assert saved.status_code == 200, saved.text
        health = client.get("/api/health").json()
    assert health["max_model_calls_per_run"] == 18
    assert health["max_model_calls_per_day"] == 123
    assert health["workspace_model_usage"]["limit"] == 123


def test_t1_f7_secondary_model_profile_check(runner_factory, mock_proxy) -> None:
    runner = runner_factory(extra_env={"HTTPS_PROXY": mock_proxy.proxy_url})
    with runner.client() as client:
        resp = client.post(
            "/api/setup/model-profile/check",
            json={
                "id": "council",
                "provider": "openai-compatible",
                "model": "mock-secondary",
                "base_url": "https://mock-model.openai.test/v1",
                "api_key": "sec-key-123",
            },
        )
    assert resp.status_code == 200, resp.text
    body = resp.json()
    assert body["status"] == "ready"
    assert body["model_available"] is True
    assert body["inference_sent"] is False
