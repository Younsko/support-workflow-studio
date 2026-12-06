from __future__ import annotations

import re
from pathlib import Path
from time import time

import httpx
import pytest
from app import main, runner_auth
from app.control_plane.session_tokens import SessionTokenInvalid
from app.control_plane.store import _RUNNER_ACTION_ROLES
from app.runner_auth import (
    RunnerAuthConfig,
    RunnerAuthConfigurationError,
    required_action,
    required_roles,
)
from app.schemas import CaseRecord, WorkflowResult
from app.store import LocalStore
from app.workflow_api import WorkflowRegistry
from fastapi import HTTPException
from fastapi.testclient import TestClient

_ALL_EXPECTED_ROLES = frozenset(
    {"Owner", "Admin", "Builder", "Operator", "Approver", "Viewer"}
)
_OWNER_ADMIN_EXPECTED_ROLES = frozenset({"Owner", "Admin"})
_BUILDER_EXPECTED_ROLES = frozenset({"Owner", "Admin", "Builder"})
_OPERATOR_EXPECTED_ROLES = frozenset({"Owner", "Admin", "Builder", "Operator"})
_APPROVER_EXPECTED_ROLES = frozenset({"Owner", "Admin", "Approver"})


def _configure_runner_auth(monkeypatch: pytest.MonkeyPatch) -> tuple[str, str]:
    workspace_id = "a" * 32
    runner_id = "b" * 32
    monkeypatch.setenv("SUPPORT_RUNNER_AUTH_ENABLED", "true")
    monkeypatch.setenv("SUPPORT_WORKSPACE_ID", workspace_id)
    monkeypatch.setenv("SUPPORT_RUNNER_ID", runner_id)
    monkeypatch.setenv("SUPPORT_RUNNER_SESSION_ISSUER", "https://control.example")
    monkeypatch.setenv(
        "SUPPORT_RUNNER_SESSION_JWKS_URI",
        "https://control.example/.well-known/runner-session-jwks.json",
    )
    monkeypatch.setenv("SUPPORT_CONTROL_PLANE_API_URL", "https://control.example")
    monkeypatch.setenv("SUPPORT_RUNNER_ALLOWED_HOSTS", "testserver")
    monkeypatch.setenv("SUPPORT_RUNNER_ALLOWED_ORIGINS", "http://localhost:5173")
    monkeypatch.setenv("SUPPORT_RUNNER_AUDIT_HASH_KEY", "test-audit-hash-key-that-is-long-enough")
    return workspace_id, runner_id


def test_runner_auth_is_disabled_by_default(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.delenv("SUPPORT_RUNNER_AUTH_ENABLED", raising=False)

    assert RunnerAuthConfig.from_env() is None


def test_support_app_sets_browser_security_headers(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    monkeypatch.delenv("SUPPORT_RUNNER_AUTH_ENABLED", raising=False)
    monkeypatch.delenv("SUPPORT_WORKFLOW_DATABASE_URL", raising=False)
    monkeypatch.setenv("SUPPORT_WORKFLOW_DB_PATH", str(tmp_path / "state.sqlite3"))
    monkeypatch.setenv("SUPPORT_WORKFLOW_ENV_PATH", str(tmp_path / "settings.env"))
    case = CaseRecord(
        id="SYN-CACHE-01",
        title="Synthetic cache test",
        requester="Demo user",
        channel="Synthetic",
        created_at="2026-11-27T09:00:00Z",
        priority="P3",
        category="Access",
        status="Open",
        body="Synthetic request body used to verify cache controls.",
        impact="One synthetic account",
    )
    run = WorkflowResult(
        id="synthetic-cache-run",
        case_id=case.id,
        status="awaiting_human",
        provider_mode="demo",
        model_name="Synthetic demo",
        started_at="2026-11-27T09:00:00Z",
        elapsed_ms=1,
        score=9.2,
        rounds=1,
        candidate_count=1,
        category="Access",
        urgency="normal",
        confidence=1.0,
        evidence=[],
        plan=[],
        draft="Synthetic private draft for cache testing.",
        reviewer_findings=[],
        stages=[],
    )
    store = LocalStore(tmp_path / "state.sqlite3")
    store.save_case(case)
    store.save_run(run)
    with TestClient(main.app) as client:
        response = client.get("/health/live")
        cases = client.get("/api/cases")
        latest_run = client.get(f"/api/workflows/latest/{case.id}")
        auth_config = client.get("/api/auth/config")

    assert response.status_code == 200
    assert response.headers["x-content-type-options"] == "nosniff"
    assert response.headers["x-frame-options"] == "DENY"
    assert response.headers["referrer-policy"] == "no-referrer"
    assert "script-src 'self'" in response.headers["content-security-policy"]
    assert cases.status_code == 200 and cases.headers["cache-control"] == "no-store"
    assert latest_run.status_code == 200 and latest_run.headers["cache-control"] == "no-store"
    assert latest_run.json()["draft"] == run.draft
    assert auth_config.headers["cache-control"] == "no-store"


def test_runner_auth_configuration_requires_identity_and_explicit_origins(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setenv("SUPPORT_RUNNER_AUTH_ENABLED", "true")
    monkeypatch.delenv("SUPPORT_WORKSPACE_ID", raising=False)
    monkeypatch.delenv("SUPPORT_RUNNER_ID", raising=False)

    with pytest.raises(RunnerAuthConfigurationError, match="requires SUPPORT_WORKSPACE_ID"):
        RunnerAuthConfig.from_env()

    monkeypatch.setenv("SUPPORT_WORKSPACE_ID", "a" * 32)
    monkeypatch.setenv("SUPPORT_RUNNER_ID", "b" * 32)
    monkeypatch.setenv("SUPPORT_RUNNER_SESSION_ISSUER", "http://control.example")
    monkeypatch.setenv("SUPPORT_RUNNER_SESSION_JWKS_URI", "https://control.example/jwks")
    monkeypatch.setenv("SUPPORT_RUNNER_ALLOWED_HOSTS", "runner.example")
    monkeypatch.setenv("SUPPORT_RUNNER_ALLOWED_ORIGINS", "https://ui.example")

    with pytest.raises(RunnerAuthConfigurationError, match="ISSUER must be a clean HTTPS URL"):
        RunnerAuthConfig.from_env()


def test_runner_auth_configuration_rejects_wildcard_hosts_and_insecure_remote_origins(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    _configure_runner_auth(monkeypatch)
    monkeypatch.setenv("SUPPORT_RUNNER_ALLOWED_HOSTS", "*.example.com")
    with pytest.raises(RunnerAuthConfigurationError, match="exact hostnames"):
        RunnerAuthConfig.from_env()

    monkeypatch.setenv("SUPPORT_RUNNER_ALLOWED_HOSTS", "runner.example")
    monkeypatch.setenv("SUPPORT_RUNNER_ALLOWED_ORIGINS", "http://ui.example")
    with pytest.raises(RunnerAuthConfigurationError, match="must use HTTPS"):
        RunnerAuthConfig.from_env()


def test_runner_auth_requires_a_stable_audit_pseudonym_key(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    _configure_runner_auth(monkeypatch)
    config = RunnerAuthConfig.from_env()
    assert config is not None
    assert config.actor_id("oidc-subject") == config.actor_id("oidc-subject")
    assert config.actor_id("oidc-subject") != "oidc-subject"

    monkeypatch.delenv("SUPPORT_RUNNER_AUDIT_HASH_KEY")
    with pytest.raises(RunnerAuthConfigurationError, match="at least 32 UTF-8 bytes"):
        RunnerAuthConfig.from_env()


def test_runner_auth_rejects_remote_http_control_plane_api(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    _configure_runner_auth(monkeypatch)
    monkeypatch.setenv("SUPPORT_CONTROL_PLANE_API_URL", "http://control.example")
    with pytest.raises(RunnerAuthConfigurationError, match="SUPPORT_CONTROL_PLANE_API_URL"):
        RunnerAuthConfig.from_env()


@pytest.mark.parametrize(
    ("variable", "value", "message"),
    [
        (
            "SUPPORT_RUNNER_SESSION_ISSUER",
            "https://@control.example",
            "ISSUER must be a clean HTTPS URL",
        ),
        (
            "SUPPORT_RUNNER_SESSION_JWKS_URI",
            "https://control.example:invalid/jwks",
            "JWKS_URI must be a clean HTTPS URL",
        ),
        (
            "SUPPORT_CONTROL_PLANE_API_URL",
            "https://control.example:70000",
            "SUPPORT_CONTROL_PLANE_API_URL",
        ),
        (
            "SUPPORT_RUNNER_ALLOWED_ORIGINS",
            "https://@ui.example",
            r"clean HTTP\(S\) origins",
        ),
        (
            "SUPPORT_RUNNER_ALLOWED_ORIGINS",
            "https://[invalid/join",
            r"clean HTTP\(S\) origins",
        ),
    ],
)
def test_runner_auth_rejects_ambiguous_or_malformed_urls(
    monkeypatch: pytest.MonkeyPatch,
    variable: str,
    value: str,
    message: str,
) -> None:
    _configure_runner_auth(monkeypatch)
    monkeypatch.setenv(variable, value)

    with pytest.raises(RunnerAuthConfigurationError, match=message):
        RunnerAuthConfig.from_env()


@pytest.mark.parametrize(
    ("method", "path", "expected"),
    [
        ("POST", "/api/auth/runner-handoff/redeem", None),
        ("GET", "/api/cases", {"Owner", "Admin", "Builder", "Operator", "Approver", "Viewer"}),
        ("GET", "/api/cases/page", {"Owner", "Admin", "Builder", "Operator", "Approver", "Viewer"}),
        ("GET", "/api/cases/CASE-123", {"Owner", "Admin", "Builder", "Operator", "Approver", "Viewer"}),
        ("GET", "/api/setup", {"Owner", "Admin"}),
        ("GET", "/api/setup/readiness", {"Owner", "Admin"}),
        ("GET", "/api/retention/preview", {"Owner", "Admin"}),
        ("GET", "/api/retention/policy", {"Owner", "Admin"}),
        ("GET", "/api/retention/policy/events", {"Owner", "Admin"}),
        ("PUT", "/api/retention/policy", {"Owner", "Admin"}),
        ("POST", "/api/retention/purge", {"Owner", "Admin"}),
        ("GET", "/api/health", {"Owner", "Admin", "Builder", "Operator", "Approver", "Viewer"}),
        ("GET", "/api/review/devices", {"Owner", "Admin", "Builder", "Operator", "Approver", "Viewer"}),
        ("POST", "/api/review/devices", {"Owner", "Admin", "Builder", "Operator", "Approver", "Viewer"}),
        ("POST", "/api/review/envelopes", {"Owner", "Admin", "Builder", "Operator", "Approver", "Viewer"}),
        ("POST", "/api/review/devices/bootstrap", {"Owner"}),
        ("POST", "/api/review/devices/10000000-0000-4000-8000-000000000001/approve", {"Owner", "Admin"}),
        ("POST", "/api/review/devices/10000000-0000-4000-8000-000000000001/revoke", {"Owner", "Admin", "Builder", "Operator", "Approver", "Viewer"}),
        ("PUT", "/api/setup", {"Owner", "Admin"}),
        ("POST", "/api/v1/workflows", {"Owner", "Admin", "Builder"}),
        ("POST", "/api/itsm/sync", {"Owner", "Admin", "Builder", "Operator"}),
        ("POST", "/api/workflows/run-1/decision", {"Owner", "Admin", "Approver"}),
        ("POST", "/api/workflows/run-1/publish-ticket-reply", {"Owner", "Admin", "Approver"}),
        ("POST", "/api/workflows/run-1/reconcile-ticket-reply", {"Owner", "Admin", "Approver"}),
        ("POST", "/api/workflows/run-1/simulate-publication", {"Owner", "Admin", "Approver"}),
        ("POST", "/api/setup/runner-audit/resume", {"Owner", "Admin"}),
        ("GET", "/api/unclassified-read", None),
        ("POST", "/api/unclassified-write", None),
    ],
)
def test_runner_routes_use_deny_by_default_role_policies(
    method: str, path: str, expected: set[str] | None
) -> None:
    actual = required_roles(method, path)
    assert actual == (frozenset(expected) if expected is not None else None)


@pytest.mark.parametrize(
    ("method", "path", "expected"),
    [
        ("GET", "/api/auth/config", None),
        ("POST", "/api/auth/runner-handoff/redeem", None),
        ("GET", "/api/health", "read_support_data"),
        ("GET", "/api/review/devices", "read_support_data"),
        ("POST", "/api/review/devices", "read_support_data"),
        ("POST", "/api/review/envelopes", "read_support_data"),
        ("POST", "/api/review/devices/bootstrap", "bootstrap_review_device"),
        ("POST", "/api/review/devices/10000000-0000-4000-8000-000000000001/approve", "approve_review_device"),
        ("POST", "/api/review/devices/10000000-0000-4000-8000-000000000001/revoke", "read_support_data"),
        ("GET", "/api/cases", "read_support_data"),
        ("GET", "/api/cases/page", "read_support_data"),
        ("GET", "/api/cases/CASE-123", "read_support_data"),
        ("POST", "/api/cases", "operate_ticket"),
        ("POST", "/api/itsm/sync", "operate_ticket"),
        ("POST", "/api/workflows", "operate_ticket"),
        ("POST", "/api/workflows/run-1/decision", "approve_draft"),
        ("POST", "/api/workflows/run-1/publish-ticket-reply", "publish_ticket_reply"),
        ("POST", "/api/workflows/run-1/reconcile-ticket-reply", "publish_ticket_reply"),
        ("POST", "/api/workflows/run-1/simulate-publication", "publish_ticket_reply"),
        ("GET", "/api/setup", "read_support_data"),
        ("GET", "/api/retention/preview", "read_support_data"),
        ("GET", "/api/retention/migration-report", "read_support_data"),
        ("GET", "/api/retention/policy", "read_support_data"),
        ("GET", "/api/retention/policy/events", "read_support_data"),
        ("PUT", "/api/retention/policy", "manage_retention_policy"),
        ("POST", "/api/retention/purge", "manage_retention_policy"),
        ("PUT", "/api/setup", "manage_connections"),
        ("POST", "/api/setup/runner-audit/resume", "manage_connections"),
        ("GET", "/api/v1/workflows", "read_support_data"),
        ("POST", "/api/v1/workflows", "edit_workflow"),
        ("POST", "/api/v1/workflows/support-intake/runs", "operate_ticket"),
        ("GET", "/api/workflows/run-1/execution-steps", "read_support_data"),
        ("GET", "/api/v1/runs/run-1/node-events", "read_support_data"),
        ("OPTIONS", "/api/cases", None),
    ],
)
def test_runner_routes_map_to_current_control_plane_actions(
    method: str, path: str, expected: str | None
) -> None:
    assert required_action(method, path) == expected


@pytest.mark.parametrize(
    ("method", "path", "roles", "action"),
    [
        ("GET", "/api/auth/config", None, None),
        ("POST", "/api/auth/runner-handoff/redeem", None, None),
        ("GET", "/api/cases", _ALL_EXPECTED_ROLES, "read_support_data"),
        ("GET", "/api/cases/page", _ALL_EXPECTED_ROLES, "read_support_data"),
        ("GET", "/api/cases/CASE-123", _ALL_EXPECTED_ROLES, "read_support_data"),
        ("GET", "/api/health", _ALL_EXPECTED_ROLES, "read_support_data"),
        ("GET", "/api/review/devices", _ALL_EXPECTED_ROLES, "read_support_data"),
        ("POST", "/api/review/devices", _ALL_EXPECTED_ROLES, "read_support_data"),
        ("POST", "/api/review/envelopes", _ALL_EXPECTED_ROLES, "read_support_data"),
        ("POST", "/api/review/devices/bootstrap", frozenset({"Owner"}), "bootstrap_review_device"),
        ("POST", "/api/review/devices/10000000-0000-4000-8000-000000000001/approve", _OWNER_ADMIN_EXPECTED_ROLES, "approve_review_device"),
        ("POST", "/api/review/devices/10000000-0000-4000-8000-000000000001/revoke", _ALL_EXPECTED_ROLES, "read_support_data"),
        ("GET", "/api/integrations/status", _ALL_EXPECTED_ROLES, "read_support_data"),
        ("GET", "/api/metrics", _ALL_EXPECTED_ROLES, "read_support_data"),
        ("GET", "/api/product-signals", _ALL_EXPECTED_ROLES, "read_support_data"),
        ("GET", "/api/setup", _OWNER_ADMIN_EXPECTED_ROLES, "read_support_data"),
        ("GET", "/api/setup/readiness", _OWNER_ADMIN_EXPECTED_ROLES, "read_support_data"),
        ("GET", "/api/retention/preview", _OWNER_ADMIN_EXPECTED_ROLES, "read_support_data"),
        ("GET", "/api/retention/migration-report", _OWNER_ADMIN_EXPECTED_ROLES, "read_support_data"),
        ("GET", "/api/retention/policy", _OWNER_ADMIN_EXPECTED_ROLES, "read_support_data"),
        ("GET", "/api/retention/policy/events", _OWNER_ADMIN_EXPECTED_ROLES, "read_support_data"),
        ("PUT", "/api/retention/policy", _OWNER_ADMIN_EXPECTED_ROLES, "manage_retention_policy"),
        ("POST", "/api/retention/purge", _OWNER_ADMIN_EXPECTED_ROLES, "manage_retention_policy"),
        ("GET", "/api/v1/workflows", _ALL_EXPECTED_ROLES, "read_support_data"),
        ("GET", "/api/v1/workflows/workflow-id", _ALL_EXPECTED_ROLES, "read_support_data"),
        ("GET", "/api/v1/workflows/workflow-id/audit", _ALL_EXPECTED_ROLES, "read_support_data"),
        ("GET", "/api/workflows/latest/case-id", _ALL_EXPECTED_ROLES, "read_support_data"),
        ("GET", "/api/workflows/run-id/events", _ALL_EXPECTED_ROLES, "read_support_data"),
        ("GET", "/api/workflows/run-id/execution-steps", _ALL_EXPECTED_ROLES, "read_support_data"),
        ("GET", "/api/v1/runs/run-id", _ALL_EXPECTED_ROLES, "read_support_data"),
        ("GET", "/api/v1/runs/run-id/events", _ALL_EXPECTED_ROLES, "read_support_data"),
        ("GET", "/api/v1/runs/run-id/execution-steps", _ALL_EXPECTED_ROLES, "read_support_data"),
        ("POST", "/api/cases", _OPERATOR_EXPECTED_ROLES, "operate_ticket"),
        ("POST", "/api/itsm/sync", _OPERATOR_EXPECTED_ROLES, "operate_ticket"),
        ("POST", "/api/servicenow/sync", _OPERATOR_EXPECTED_ROLES, "operate_ticket"),
        ("POST", "/api/setup/confluence/check", _OWNER_ADMIN_EXPECTED_ROLES, "manage_connections"),
        ("POST", "/api/setup/jira/queues", _OWNER_ADMIN_EXPECTED_ROLES, "manage_connections"),
        ("POST", "/api/setup/jira/workspaces", _OWNER_ADMIN_EXPECTED_ROLES, "manage_connections"),
        ("POST", "/api/setup/model/check", _OWNER_ADMIN_EXPECTED_ROLES, "manage_connections"),
        ("POST", "/api/setup/model-profile/check", _OWNER_ADMIN_EXPECTED_ROLES, "manage_connections"),
        ("POST", "/api/setup/runner-audit/resume", _OWNER_ADMIN_EXPECTED_ROLES, "manage_connections"),
        ("POST", "/api/setup/servicenow/check", _OWNER_ADMIN_EXPECTED_ROLES, "manage_connections"),
        ("POST", "/api/setup/servicenow/groups", _OWNER_ADMIN_EXPECTED_ROLES, "manage_connections"),
        ("POST", "/api/v1/workflows", _BUILDER_EXPECTED_ROLES, "edit_workflow"),
        ("POST", "/api/v1/workflows/workflow-id/fork", _BUILDER_EXPECTED_ROLES, "edit_workflow"),
        ("POST", "/api/v1/workflows/workflow-id/publish", _BUILDER_EXPECTED_ROLES, "edit_workflow"),
        ("POST", "/api/v1/workflows/workflow-id/validate", _BUILDER_EXPECTED_ROLES, "edit_workflow"),
        ("POST", "/api/v1/workflows/workflow-id/runs", _OPERATOR_EXPECTED_ROLES, "operate_ticket"),
        ("POST", "/api/workflows", _OPERATOR_EXPECTED_ROLES, "operate_ticket"),
        ("POST", "/api/workflows/run-id/decision", _APPROVER_EXPECTED_ROLES, "approve_draft"),
        ("POST", "/api/workflows/run-id/publish-ticket-reply", _APPROVER_EXPECTED_ROLES, "publish_ticket_reply"),
        ("POST", "/api/workflows/run-id/reconcile-ticket-reply", _APPROVER_EXPECTED_ROLES, "publish_ticket_reply"),
        ("POST", "/api/workflows/run-id/simulate-publication", _APPROVER_EXPECTED_ROLES, "publish_ticket_reply"),
        ("POST", "/api/v1/runs/run-id/decision", _APPROVER_EXPECTED_ROLES, "approve_draft"),
        ("POST", "/api/v1/runs/run-id/publish", _APPROVER_EXPECTED_ROLES, "publish_ticket_reply"),
        ("POST", "/api/v1/runs/run-id/reconcile-publication", _APPROVER_EXPECTED_ROLES, "publish_ticket_reply"),
        ("PUT", "/api/setup", _OWNER_ADMIN_EXPECTED_ROLES, "manage_connections"),
        ("PUT", "/api/v1/workflows/workflow-id/draft", _BUILDER_EXPECTED_ROLES, "edit_workflow"),
    ],
)
def test_every_runner_api_route_has_its_intended_role_and_freshness_action(
    method: str,
    path: str,
    roles: frozenset[str] | None,
    action: str | None,
) -> None:
    assert required_roles(method, path) == roles
    assert required_action(method, path) == action


@pytest.mark.parametrize("action", sorted(_RUNNER_ACTION_ROLES))
def test_runner_and_control_plane_share_action_role_boundaries(action: str) -> None:
    assert runner_auth.allowed_roles_for_action(action) == _RUNNER_ACTION_ROLES[action]


def test_every_support_api_route_has_an_explicit_role_policy_or_public_exception() -> None:
    public_routes = {
        ("GET", "/api/auth/config"),
        ("GET", "/api/auth/session"),
        ("POST", "/api/auth/runner-handoff/redeem"),
        ("POST", "/api/auth/logout"),
    }
    missing_policies: list[tuple[str, str]] = []
    missing_freshness_actions: list[tuple[str, str]] = []

    for route in main.app.routes:
        path = getattr(route, "path", "")
        if not path.startswith("/api/"):
            continue
        concrete_path = re.sub(r"\{[^/]+\}", "route-id", path)
        for method in getattr(route, "methods", set()):
            if (method, path) in public_routes or method == "OPTIONS":
                continue
            if required_roles(method, concrete_path) is None:
                missing_policies.append((method, path))
            elif required_action(method, concrete_path) is None:
                missing_freshness_actions.append((method, path))

    assert missing_policies == []
    assert missing_freshness_actions == []


def test_authenticated_runner_routes_reject_missing_tokens_and_enforce_roles(
    monkeypatch: pytest.MonkeyPatch, tmp_path
) -> None:
    workspace_id, runner_id = _configure_runner_auth(monkeypatch)
    state_store = LocalStore(tmp_path / "state.sqlite3")
    registry = WorkflowRegistry(tmp_path / "workflows.sqlite3")
    monkeypatch.setattr(main, "configured_store", lambda: state_store)
    monkeypatch.setattr(main, "configured_workflow_registry", lambda: registry)

    def verify(token: str, **kwargs: object) -> dict[str, object]:
        assert kwargs["audience"] == runner_id
        assert kwargs["workspace_id"] == workspace_id
        if token == "invalid":
            raise SessionTokenInvalid("invalid")
        role = {
            "viewer-token": "Viewer",
            "operator-token": "Operator",
            "owner-token": "Owner",
        }.get(token)
        if role is None:
            return {
                "workspace_id": "c" * 32,
                "runner_id": runner_id,
                "role": "Owner",
                "sub": "subject-1",
                "jti": "jti-1",
            }
        return {
            "workspace_id": workspace_id,
            "runner_id": runner_id,
            "role": role,
            "sub": "subject-1",
            "jti": "jti-1",
        }

    monkeypatch.setattr(runner_auth, "verify_workspace_session", verify)
    rechecked: list[tuple[str, str]] = []

    async def recheck_current_role(_config, token, action):
        rechecked.append((token, action))
        return {
            "viewer-token": "Viewer",
            "operator-token": "Operator",
            "owner-token": "Owner",
        }[token]

    monkeypatch.setattr(main, "_recheck_current_workspace_authorization", recheck_current_role)

    with TestClient(main.app) as client:
        public_config = client.get("/api/auth/config")
        assert public_config.status_code == 200
        assert public_config.json() == {
            "enabled": True,
            "workspace_id": workspace_id,
            "runner_id": runner_id,
            "control_plane_api_url": "https://control.example",
        }
        assert "audit_hash_key" not in public_config.text
        assert client.get("/api/cases").status_code == 401
        assert client.get(
            "/api/cases", headers={"Authorization": "Bearer invalid"}
        ).status_code == 401
        assert client.get(
            "/api/cases", headers={"Authorization": "Bearer wrong-workspace"}
        ).status_code == 401

        viewer = {"Authorization": "Bearer viewer-token"}
        assert client.get("/api/cases", headers=viewer).status_code == 200
        health = client.get("/api/health", headers=viewer)
        assert health.status_code == 200
        assert set(health.json()) == {
            "status", "provider_mode", "provider", "model",
            "credentials_configured", "external_ticket_inference_required",
            "private_local_mode", "max_model_calls_per_run",
            "max_model_calls_per_day", "workspace_model_usage",
        }
        assert health.json()["max_model_calls_per_run"] == 24
        assert health.json()["max_model_calls_per_day"] == 500
        assert health.json()["workspace_model_usage"]["available"] is True
        assert health.json()["workspace_model_usage"]["limit"] == 500
        assert client.get("/api/setup", headers=viewer).status_code == 403
        assert client.get(
            "/api/retention/preview?retention_days=90", headers=viewer
        ).status_code == 403
        assert client.post(
            "/api/cases",
            headers=viewer,
            json={
                "title": "Synthetic request",
                "requester": "Demo user",
                "body": "Synthetic test body",
                "impact": "One test account",
            },
        ).status_code == 403

        operator = {"Authorization": "Bearer operator-token"}
        created = client.post(
            "/api/cases",
            headers=operator,
            json={
                "title": "Synthetic request",
                "requester": "Demo user",
                "body": "Synthetic test body",
                "impact": "One test account",
            },
        )
        assert created.status_code == 201
        owner = {"Authorization": "Bearer owner-token"}
        owner_preview = client.get(
            "/api/retention/preview?retention_days=90", headers=owner
        )
        assert owner_preview.status_code == 200
        assert owner_preview.json()["preview_only"] is True
        assert rechecked == [
            ("viewer-token", "read_support_data"),
            ("viewer-token", "read_support_data"),
            ("operator-token", "operate_ticket"),
            ("owner-token", "read_support_data"),
        ]

        async def downgraded_role(_config, _token, action):
            assert action in {"read_support_data", "operate_ticket"}
            return "Viewer"

        monkeypatch.setattr(
            main, "_recheck_current_workspace_authorization", downgraded_role
        )
        assert client.get("/api/cases", headers=operator).status_code == 200
        assert client.get("/api/health", headers=operator).status_code == 200
        assert client.post(
            "/api/cases",
            headers=operator,
            json={
                "title": "Synthetic request",
                "requester": "Demo user",
                "body": "Synthetic test body",
                "impact": "One test account",
            },
        ).status_code == 403

        async def member_revoked(_config, _token, _action):
            raise HTTPException(
                status_code=401, detail="Workspace membership is no longer active."
            )

        monkeypatch.setattr(
            main, "_recheck_current_workspace_authorization", member_revoked
        )
        assert client.get("/api/health", headers=operator).status_code == 401

        async def unavailable(_config, _token, _action):
            raise HTTPException(status_code=503, detail="Control plane unavailable.")

        monkeypatch.setattr(
            main, "_recheck_current_workspace_authorization", unavailable
        )
        assert client.get("/api/cases", headers=operator).status_code == 503
        assert client.get("/api/health", headers=operator).status_code == 503


def test_live_runner_middleware_enforces_the_full_role_matrix_before_handlers(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    workspace_id, runner_id = _configure_runner_auth(monkeypatch)
    monkeypatch.setenv("PRIVATE_LOCAL_MODE", "false")
    roles = {
        f"{role.casefold()}-token": role
        for role in ("Owner", "Admin", "Builder", "Operator", "Approver", "Viewer")
    }
    state_store = LocalStore(tmp_path / "role-matrix.sqlite3")
    monkeypatch.setattr(main, "STATE_STORE", state_store)

    def verify(token: str, **kwargs: object) -> dict[str, object]:
        assert kwargs["audience"] == runner_id
        assert kwargs["workspace_id"] == workspace_id
        return {
            "workspace_id": workspace_id,
            "runner_id": runner_id,
            "role": roles[token],
            "sub": f"subject-{roles[token].casefold()}",
            "jti": token,
        }

    monkeypatch.setattr(runner_auth, "verify_workspace_session", verify)

    async def recheck_current_role(_config, token: str, _action: str) -> str:
        return roles[token]

    monkeypatch.setattr(main, "_recheck_current_workspace_authorization", recheck_current_role)
    expected_roles = {
        "GET /api/cases": _ALL_EXPECTED_ROLES,
        "GET /api/cases/page": _ALL_EXPECTED_ROLES,
        "GET /api/runs/page": _ALL_EXPECTED_ROLES,
        "GET /api/cases/CASE-123": _ALL_EXPECTED_ROLES,
        "GET /api/setup": _OWNER_ADMIN_EXPECTED_ROLES,
        "POST /api/retention/purge": _OWNER_ADMIN_EXPECTED_ROLES,
        "POST /api/setup/confluence/check": _OWNER_ADMIN_EXPECTED_ROLES,
        "POST /api/v1/workflows": _BUILDER_EXPECTED_ROLES,
        "POST /api/workflows": _OPERATOR_EXPECTED_ROLES,
        "POST /api/workflows/missing-run/decision": _APPROVER_EXPECTED_ROLES,
        "POST /api/workflows/missing-run/publish-ticket-reply": _APPROVER_EXPECTED_ROLES,
        "POST /api/workflows/missing-run/simulate-publication": _APPROVER_EXPECTED_ROLES,
    }
    authorized_statuses = {
        "GET /api/cases/CASE-123": 404,
        "POST /api/workflows": 410,
        "POST /api/workflows/missing-run/publish-ticket-reply": 404,
        "POST /api/workflows/missing-run/simulate-publication": 404,
    }
    bodies = {
        "POST /api/retention/purge": {"dry_run": "not-a-bool"},
        "POST /api/setup/confluence/check": {},
        "POST /api/v1/workflows": {},
        "POST /api/workflows": {"case_id": "SUP-4825"},
        "POST /api/workflows/missing-run/decision": {},
    }

    with TestClient(main.app) as client:
        for token, role in roles.items():
            headers = {"Authorization": f"Bearer {token}"}
            for operation, allowed_roles in expected_roles.items():
                method, path = operation.split(" ", maxsplit=1)
                response = client.request(
                    method,
                    path,
                    headers=headers,
                    json=bodies.get(operation),
                )
                if role not in allowed_roles:
                    assert response.status_code == 403, (role, operation, response.text)
                elif operation in authorized_statuses:
                    assert response.status_code == authorized_statuses[operation], (
                        role,
                        operation,
                        response.text,
                    )
                elif method == "GET":
                    assert response.status_code == 200, (role, operation, response.text)
                else:
                    # Invalid request bodies ensure authorized calls reach FastAPI
                    # validation without invoking connector, workflow, or publish work.
                    assert response.status_code == 422, (role, operation, response.text)


def test_runner_rechecks_current_role_for_approval_and_publication(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    _configure_runner_auth(monkeypatch)
    token_roles = {
        "viewer-token": "Viewer",
        "operator-token": "Operator",
        "stale-approver-token": "Approver",
    }
    monkeypatch.setattr(
        runner_auth,
        "verify_workspace_session",
        lambda token, **_kwargs: {
            "workspace_id": "a" * 32,
            "runner_id": "b" * 32,
            "role": token_roles[token],
            "sub": "synthetic-user",
            "jti": token,
        },
    )
    rechecked: list[tuple[str, str]] = []

    async def current_role(_config, token: str, action: str) -> str:
        rechecked.append((token, action))
        if token == "stale-approver-token":
            return "Operator"
        return token_roles[token]

    monkeypatch.setattr(main, "_recheck_current_workspace_authorization", current_role)

    with TestClient(main.app) as client:
        assert client.post(
            "/api/workflows/synthetic-run/decision",
            headers={"Authorization": "Bearer viewer-token"},
            json={"decision": "approve", "expected_version": 0},
        ).status_code == 403
        assert client.post(
            "/api/workflows/synthetic-run/publish-ticket-reply",
            headers={"Authorization": "Bearer operator-token"},
        ).status_code == 403

        stale_approver = {"Authorization": "Bearer stale-approver-token"}
        assert client.post(
            "/api/workflows/synthetic-run/decision",
            headers=stale_approver,
            json={"decision": "approve", "expected_version": 0},
        ).status_code == 403
        assert client.post(
            "/api/workflows/synthetic-run/publish-ticket-reply",
            headers=stale_approver,
        ).status_code == 403

    assert rechecked == [
        ("stale-approver-token", "approve_draft"),
        ("stale-approver-token", "publish_ticket_reply"),
    ]


def test_workflow_minimum_role_is_enforced_through_authenticated_decision_api(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    workspace_id, runner_id = _configure_runner_auth(monkeypatch)
    monkeypatch.setenv("SUPPORT_WORKFLOW_DATABASE_URL", "")
    monkeypatch.setenv("SUPPORT_WORKFLOW_DB_PATH", str(tmp_path / "minimum-role.sqlite3"))
    case = CaseRecord(
        id="SYN-ROLE-API",
        title="Synthetic approval-role test",
        requester="Synthetic requester",
        channel="Synthetic",
        created_at="2026-12-01T10:00:00Z",
        priority="P3",
        category="Access",
        status="Open",
        body="Synthetic request used only to test role authorization.",
        impact="One synthetic user",
    )
    run = WorkflowResult(
        id="c" * 32,
        case_id=case.id,
        status="awaiting_human",
        provider_mode="demo",
        model_name="Synthetic demo",
        started_at="2026-12-01T10:00:00Z",
        elapsed_ms=1,
        score=9.2,
        rounds=1,
        candidate_count=1,
        category="Access",
        urgency="normal",
        confidence=1.0,
        evidence=[],
        plan=[],
        draft="Synthetic response for the approval-role API test.",
        reviewer_findings=[],
        stages=[],
        workflow_id="flow-approval-role",
        workflow_version=1,
        workflow_content_hash="a" * 64,
        approval_required_role="Owner",
    )
    store = LocalStore(tmp_path / "minimum-role.sqlite3")
    store.bind_runner_identity(workspace_id, runner_id)
    store.save_case(case)
    store.save_run(run)
    monkeypatch.setattr(main, "STATE_STORE", store)
    monkeypatch.setattr(main, "RUNS", {})
    token_roles = {"approver-token": "Approver", "admin-token": "Admin", "owner-token": "Owner"}
    monkeypatch.setattr(
        runner_auth,
        "verify_workspace_session",
        lambda token, **_kwargs: {
            "workspace_id": workspace_id,
            "runner_id": runner_id,
            "role": token_roles[token],
            "sub": f"synthetic-{token_roles[token].casefold()}",
            "jti": token,
        },
    )

    async def current_role(_config, token: str, _action: str) -> str:
        return token_roles[token]

    monkeypatch.setattr(main, "_recheck_current_workspace_authorization", current_role)

    with TestClient(main.app) as client:
        for token in ("approver-token", "admin-token"):
            denied = client.post(
                f"/api/workflows/{run.id}/decision",
                headers={"Authorization": f"Bearer {token}"},
                json={"decision": "reject", "expected_version": 0},
            )
            assert denied.status_code == 403
            assert store.load_run(run.id).status == "awaiting_human"

        owner_decision = client.post(
            f"/api/workflows/{run.id}/decision",
            headers={"Authorization": "Bearer owner-token"},
            json={"decision": "reject", "expected_version": 0},
        )
        assert owner_decision.status_code == 200, owner_decision.text
        assert owner_decision.json()["status"] == "rejected"


def test_publish_rechecks_role_after_claim_and_before_jira_write(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    import asyncio

    workspace_id, runner_id = _configure_runner_auth(monkeypatch)
    state_store = LocalStore(tmp_path / "publish-recheck.sqlite3")
    state_store.bind_runner_identity(workspace_id, runner_id)
    case = CaseRecord(
        id="DEMO-SEC-81",
        external_key="DEMO-SEC-81",
        source="jira-service-management",
        title="Synthetic VPN issue",
        requester="Synthetic Requester",
        channel="Jira Service Management",
        created_at="2026-11-30T10:00:00Z",
        priority="P3",
        category="Connectivity",
        status="Open",
        body="Synthetic connectivity issue.",
        impact="One synthetic user",
    )
    latest_details = {
        "summary": case.title,
        "description": case.body,
        "status": case.status,
    }
    run = WorkflowResult(
        id="f" * 32,
        case_id=case.id,
        status="approved",
        provider_mode="demo",
        model_name="Synthetic demo",
        started_at="2026-11-30T10:00:00Z",
        elapsed_ms=1,
        source_snapshot_hash=main._source_snapshot_hash(latest_details, case),
        approval_version=1,
        score=9.4,
        rounds=1,
        candidate_count=1,
        category="Connectivity",
        urgency="normal",
        confidence=1.0,
        evidence=[],
        plan=["Use the approved synthetic troubleshooting guide."],
        draft="Synthetic reviewed reply.",
        reviewer_findings=[],
        stages=[],
    )
    state_store.save_case(case)
    state_store.save_run(run)
    monkeypatch.setattr(main, "STATE_STORE", state_store)
    monkeypatch.setattr(main, "RUNS", {})

    published: list[tuple[str, str]] = []

    class FakeAdapter:
        async def get_request_details(self, _issue_key: str) -> dict[str, object]:
            return latest_details

        async def publish_public_reply(self, issue_key: str, body: str) -> dict[str, str]:
            published.append((issue_key, body))
            return {"id": "synthetic-comment", "public": "True"}

    monkeypatch.setattr(main, "create_itsm_adapter", lambda *_args, **_kwargs: FakeAdapter())
    rechecked_roles = iter(["Approver", "Operator"])
    rechecked_actions: list[str] = []

    async def current_role(_config, _token: str | None, action: str) -> str:
        rechecked_actions.append(action)
        current = next(rechecked_roles)
        allowed = runner_auth.allowed_roles_for_action(action)
        if allowed is None or current not in allowed:
            raise HTTPException(status_code=403, detail="Current role is not authorized.")
        return current

    monkeypatch.setattr(main, "_recheck_current_workspace_authorization", current_role)
    auth_config = RunnerAuthConfig.from_env()
    assert auth_config is not None

    with pytest.raises(HTTPException) as denied:
        asyncio.run(
            main._publish_ticket_reply_locked(
                run.id,
                actor_metadata={"actor_id": "e" * 64, "actor_role": "Approver"},
                runner_auth_config=auth_config,
                runner_session_token="approver-token",
            )
        )

    assert denied.value.status_code == 403
    assert rechecked_actions == ["publish_ticket_reply", "publish_ticket_reply"]
    assert published == []
    saved = state_store.load_run(run.id)
    assert saved is not None
    assert saved.ticket_comment_outcome == "failed"
    assert [event["event_type"] for event in state_store.list_run_events(run.id)] == [
        "publish.attempted",
        "publish.failed",
    ]


def test_approval_audit_records_hmac_actor_without_raw_subject(
    monkeypatch: pytest.MonkeyPatch, tmp_path
) -> None:
    _configure_runner_auth(monkeypatch)
    state_store = LocalStore(tmp_path / "state.sqlite3")
    registry = WorkflowRegistry(tmp_path / "workflows.sqlite3")
    monkeypatch.setattr(main, "configured_store", lambda: state_store)
    monkeypatch.setattr(main, "configured_workflow_registry", lambda: registry)
    subject = "opaque-identity-provider-subject"
    monkeypatch.setattr(
        runner_auth,
        "verify_workspace_session",
        lambda token, **kwargs: {
            "workspace_id": "a" * 32,
            "runner_id": "b" * 32,
            "role": "Approver",
            "sub": subject,
            "jti": "session-token-id",
        },
    )
    async def recheck_approver(*_args, **_kwargs):
        return "Approver"

    monkeypatch.setattr(main, "_recheck_current_workspace_authorization", recheck_approver)
    case = CaseRecord(
        id="SYN-4821",
        title="Synthetic access request",
        requester="Demo user",
        channel="Portal",
        created_at="2026-11-23T12:00:00Z",
        priority="P3",
        category="Access",
        status="Open",
        body="Synthetic request body for the audit test.",
        impact="One synthetic account",
    )
    run = WorkflowResult(
        id="a" * 32,
        case_id=case.id,
        status="awaiting_human",
        provider_mode="demo",
        model_name="Synthetic demo",
        started_at="2026-11-23T12:00:00Z",
        elapsed_ms=1,
        score=9.4,
        rounds=1,
        candidate_count=1,
        category="Access",
        urgency="normal",
        confidence=1.0,
        evidence=[],
        plan=[],
        draft="Synthetic, reviewed draft.",
        reviewer_findings=[],
        stages=[],
    )
    state_store.save_case(case)
    state_store.save_run(run)
    config = RunnerAuthConfig.from_env()
    assert config is not None

    with TestClient(main.app) as client:
        response = client.post(
            f"/api/workflows/{run.id}/decision",
            headers={"Authorization": "Bearer approver-token"},
            json={"decision": "approve", "expected_version": 0},
        )

    assert response.status_code == 200
    events = state_store.list_run_events(run.id)
    assert events[-1]["actor_id"] == config.actor_id(subject)
    assert events[-1]["actor_role"] == "Approver"
    assert subject not in repr(events)


def test_authenticated_runner_rejects_unlisted_host_and_origin(
    monkeypatch: pytest.MonkeyPatch, tmp_path
) -> None:
    _configure_runner_auth(monkeypatch)
    monkeypatch.setattr(main, "configured_store", lambda: LocalStore(tmp_path / "state.sqlite3"))
    monkeypatch.setattr(
        main,
        "configured_workflow_registry",
        lambda: WorkflowRegistry(tmp_path / "workflows.sqlite3"),
    )
    monkeypatch.setattr(
        runner_auth,
        "verify_workspace_session",
        lambda token, **kwargs: {
            "workspace_id": "a" * 32,
            "runner_id": "b" * 32,
            "role": "Owner",
            "sub": "subject-1",
            "jti": "jti-1",
        },
    )
    headers = {"Authorization": "Bearer owner-token"}

    with TestClient(main.app) as client:
        assert client.get("/api/cases", headers={**headers, "Host": "evil.example"}).status_code == 403
        assert client.get(
            "/api/cases",
            headers={**headers, "Origin": "https://evil.example"},
        ).status_code == 403


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("scheme", "expected_status"),
    [("http", 403), ("https", 200)],
)
async def test_remote_authenticated_runner_requires_https(
    monkeypatch: pytest.MonkeyPatch,
    scheme: str,
    expected_status: int,
) -> None:
    _configure_runner_auth(monkeypatch)
    monkeypatch.setenv("SUPPORT_RUNNER_ALLOWED_HOSTS", "runner.example")
    transport = httpx.ASGITransport(
        app=main.app,
        client=("203.0.113.25", 443),
    )
    async with httpx.AsyncClient(
        transport=transport,
        base_url=f"{scheme}://runner.example",
    ) as client:
        response = await client.get("/api/auth/config")

    assert response.status_code == expected_status
    if expected_status == 403:
        assert response.json()["detail"] == "Remote runner requests require HTTPS."
    else:
        assert response.json()["enabled"] is True


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("origin", "expected_status"),
    [("https://ui.example", 200), ("https://evil.example", 403)],
)
async def test_remote_authenticated_runner_allows_only_configured_browser_origins(
    monkeypatch: pytest.MonkeyPatch,
    origin: str,
    expected_status: int,
) -> None:
    _configure_runner_auth(monkeypatch)
    monkeypatch.setenv("SUPPORT_RUNNER_ALLOWED_HOSTS", "runner.example")
    monkeypatch.setenv("SUPPORT_RUNNER_ALLOWED_ORIGINS", "https://ui.example")
    transport = httpx.ASGITransport(
        app=main.app,
        client=("203.0.113.25", 443),
    )
    async with httpx.AsyncClient(
        transport=transport,
        base_url="https://runner.example",
    ) as client:
        response = await client.get("/api/auth/config", headers={"Origin": origin})

    assert response.status_code == expected_status
    if expected_status == 403:
        assert response.json()["detail"] == (
            "The browser origin is not configured for this runner."
        )
    else:
        assert response.json()["enabled"] is True


@pytest.mark.asyncio
async def test_external_write_recheck_fails_closed_and_uses_only_the_runner_token(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from fastapi import HTTPException

    _configure_runner_auth(monkeypatch)
    config = RunnerAuthConfig.from_env()
    assert config is not None

    class FakeResponse:
        status_code = 200

        def json(self):
            return {"authorized": True, "role": "Approver"}

    class FakeClient:
        def __init__(self, **kwargs):
            assert kwargs["follow_redirects"] is False
            assert kwargs["trust_env"] is False

        async def __aenter__(self):
            return self

        async def __aexit__(self, *_args):
            return None

        async def post(self, url, *, headers, json):
            assert url == "https://control.example/api/v1/runner/session/authorize-action"
            assert headers == {"Authorization": "Bearer short-runner-session"}
            assert json == {"action": "publish_ticket_reply"}
            return FakeResponse()

    monkeypatch.setattr(main.httpx, "AsyncClient", FakeClient)
    assert await main._recheck_external_write_authorization(
        config, "short-runner-session"
    ) == "Approver"

    class DeniedResponse(FakeResponse):
        status_code = 403

    class DeniedClient(FakeClient):
        async def post(self, *_args, **_kwargs):
            return DeniedResponse()

    monkeypatch.setattr(main.httpx, "AsyncClient", DeniedClient)
    with pytest.raises(HTTPException) as denied:
        await main._recheck_external_write_authorization(
            config, "short-runner-session"
        )
    assert denied.value.status_code == 403

    class UnavailableResponse(FakeResponse):
        status_code = 503

    class UnavailableClient(FakeClient):
        async def post(self, *_args, **_kwargs):
            return UnavailableResponse()

    monkeypatch.setattr(main.httpx, "AsyncClient", UnavailableClient)
    with pytest.raises(HTTPException) as unavailable:
        await main._recheck_external_write_authorization(
            config, "short-runner-session"
        )
    assert unavailable.value.status_code == 503

    with pytest.raises(HTTPException) as missing_token:
        await main._recheck_external_write_authorization(config, None)
    assert missing_token.value.status_code == 401


def test_runner_redeems_handoff_server_to_server_without_forwarding_bearer(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    workspace_id, runner_id = _configure_runner_auth(monkeypatch)

    class FakeResponse:
        status_code = 200
        is_success = True

        @property
        def headers(self):
            return {}

        @staticmethod
        def json():
            return {
                "access_token": "short-lived-runner-jwt",
                "token_type": "Bearer",
                "expires_at": int(time()) + 120,
                "workspace_id": workspace_id,
                "runner_id": runner_id,
            }

    class FakeClient:
        def __init__(self, **kwargs):
            assert kwargs["follow_redirects"] is False
            assert kwargs["trust_env"] is False

        async def __aenter__(self):
            return self

        async def __aexit__(self, *_args):
            return None

        async def post(self, url, *, headers, json):
            assert url == "https://control.example/api/v1/runner/session/redeem"
            assert headers == {"Cache-Control": "no-store"}
            assert json == {
                "code": "single-use-handoff-code-abcdefghijklmnopqrstuvwxyz123456",
                "workspace_id": workspace_id,
                "runner_id": runner_id,
            }
            return FakeResponse()

    monkeypatch.setattr(main.httpx, "AsyncClient", FakeClient)
    monkeypatch.setattr(
        main,
        "verify_workspace_session",
        lambda token, **kwargs: {
            "sub": "oidc|member",
            "workspace_id": kwargs["workspace_id"],
            "runner_id": kwargs["runner_id"],
            "email": "member@example.test",
            "role": "Approver",
            "exp": int(time()) + 120,
        },
    )
    response = TestClient(main.app).post(
        "/api/auth/runner-handoff/redeem",
        json={"handoff_code": "single-use-handoff-code-abcdefghijklmnopqrstuvwxyz123456"},
    )

    assert response.status_code == 200
    assert response.headers["cache-control"] == "no-store"
    assert "access_token" not in response.json()
    assert response.json()["email"] == "member@example.test"
    assert response.json()["role"] == "Approver"
    cookie = response.headers["set-cookie"]
    assert "__Host-sws-runner-session=short-lived-runner-jwt" in cookie
    assert "HttpOnly" in cookie
    assert "Secure" in cookie
    assert "SameSite=strict" in cookie
    assert "Path=/" in cookie


def test_runner_cookie_session_returns_only_identity_metadata_and_logs_out_exact_origin(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from app.runner_auth import RUNNER_SESSION_COOKIE

    _configure_runner_auth(monkeypatch)
    monkeypatch.setattr(
        main,
        "verify_workspace_session",
        lambda token, **kwargs: {
            "sub": "oidc|member",
            "workspace_id": kwargs["workspace_id"],
            "runner_id": kwargs["runner_id"],
            "email": "member@example.test",
            "role": "Builder",
            "exp": int(time()) + 120,
        },
    )
    client = TestClient(main.app)
    client.cookies.set(RUNNER_SESSION_COOKIE, "short-lived-runner-jwt")

    session = client.get("/api/auth/session")
    assert session.status_code == 200
    assert session.json() == {
        "authenticated": True,
        "email": "member@example.test",
        "role": "Builder",
        "expires_at": session.json()["expires_at"],
        "workspace_id": "a" * 32,
        "runner_id": "b" * 32,
        "member_id": RunnerAuthConfig.from_env().actor_id("oidc|member"),
    }
    assert session.headers["cache-control"] == "no-store"
    assert "access_token" not in session.json()

    rejected_logout = client.post("/api/auth/logout")
    assert rejected_logout.status_code == 403
    logout = client.post("/api/auth/logout", headers={"Origin": "http://localhost:5173"})
    assert logout.status_code == 204
    cookie = logout.headers["set-cookie"]
    assert "__Host-sws-runner-session=\"\"" in cookie
    assert "Max-Age=0" in cookie
    assert "HttpOnly" in cookie
    assert "Secure" in cookie


def test_runner_cookie_auth_is_workspace_scoped_and_requires_origin_for_changes(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from app.runner_auth import RUNNER_SESSION_COOKIE

    workspace_id, runner_id = _configure_runner_auth(monkeypatch)
    authorization_headers: list[str | None] = []

    def authenticate(authorization, *, config):
        authorization_headers.append(authorization)
        assert config.identity.workspace_id == workspace_id
        assert config.identity.runner_id == runner_id
        return {
            "sub": "oidc|member",
            "role": "Viewer",
            "workspace_id": workspace_id,
            "runner_id": runner_id,
        }

    async def recheck(_config, token, action):
        assert token == "cookie-session"
        assert action == "read_support_data"
        return "Viewer"

    monkeypatch.setattr(main, "authenticate_bearer", authenticate)
    monkeypatch.setattr(main, "_recheck_current_workspace_authorization", recheck)
    client = TestClient(main.app)
    client.cookies.set(RUNNER_SESSION_COOKIE, "cookie-session")

    read = client.get("/api/health")
    assert read.status_code == 200
    assert authorization_headers == ["Bearer cookie-session"]

    unsafe_without_origin = client.post("/api/cases", json={})
    assert unsafe_without_origin.status_code == 403
    assert "same-origin" in unsafe_without_origin.json()["detail"]

    unsafe_disallowed_origin = client.post(
        "/api/cases",
        headers={"Origin": "https://attacker.example"},
        json={},
    )
    assert unsafe_disallowed_origin.status_code == 403
    assert "origin is not configured" in unsafe_disallowed_origin.json()["detail"].lower()


def test_approval_required_role_is_enforced_on_publish_reconcile_and_simulate(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    workspace_id, runner_id = _configure_runner_auth(monkeypatch)
    monkeypatch.setenv("SUPPORT_WORKFLOW_DATABASE_URL", "")
    monkeypatch.setenv("SUPPORT_WORKFLOW_DB_PATH", str(tmp_path / "approval-role-pub.sqlite3"))
    demo_case = CaseRecord(
        id="SYN-ROLE-DEMO",
        title="Synthetic approval-role simulate test",
        requester="Synthetic requester",
        channel="Synthetic",
        created_at="2026-12-01T10:00:00Z",
        priority="P3",
        category="Access",
        status="Open",
        body="Synthetic request used only to test simulate-publication role enforcement.",
        impact="One synthetic user",
    )
    jira_case = CaseRecord(
        id="SYN-ROLE-PUB",
        external_key="SYN-ROLE-PUB",
        source="jira-service-management",
        title="Synthetic approval-role publish test",
        requester="Synthetic requester",
        channel="Jira Service Management",
        created_at="2026-12-01T10:00:00Z",
        priority="P3",
        category="Access",
        status="Open",
        body="Synthetic request used only to test publish/reconcile role enforcement.",
        impact="One synthetic user",
    )
    sim_run = WorkflowResult(
        id="d" * 32,
        case_id=demo_case.id,
        status="approved",
        provider_mode="demo",
        model_name="Synthetic demo",
        started_at="2026-12-01T10:00:00Z",
        elapsed_ms=1,
        score=9.4,
        rounds=1,
        candidate_count=1,
        category="Access",
        urgency="normal",
        confidence=1.0,
        evidence=[],
        plan=[],
        draft="Synthetic approved reply for simulate role enforcement.",
        reviewer_findings=[],
        stages=[],
        workflow_id="flow-approval-role-sim",
        workflow_version=1,
        workflow_content_hash="a" * 64,
        execution_mode="synthetic_test",
        approval_required_role="Owner",
        ticket_comment_outcome="not_started",
    )
    pub_run = WorkflowResult(
        id="e" * 32,
        case_id=jira_case.id,
        status="approved",
        provider_mode="demo",
        model_name="Synthetic demo",
        started_at="2026-12-01T10:00:00Z",
        elapsed_ms=1,
        score=9.4,
        rounds=1,
        candidate_count=1,
        category="Access",
        urgency="normal",
        confidence=1.0,
        evidence=[],
        plan=[],
        draft="Synthetic approved reply for publish/reconcile role enforcement.",
        reviewer_findings=[],
        stages=[],
        workflow_id="flow-approval-role-pub",
        workflow_version=1,
        workflow_content_hash="a" * 64,
        approval_required_role="Owner",
        ticket_comment_outcome="unknown",
    )
    store = LocalStore(tmp_path / "approval-role-pub.sqlite3")
    store.bind_runner_identity(workspace_id, runner_id)
    store.save_case(demo_case)
    store.save_case(jira_case)
    store.save_run(sim_run)
    store.save_run(pub_run)
    monkeypatch.setattr(main, "STATE_STORE", store)
    monkeypatch.setattr(main, "RUNS", {})
    token_roles = {"approver-token": "Approver", "admin-token": "Admin", "owner-token": "Owner"}
    monkeypatch.setattr(
        runner_auth,
        "verify_workspace_session",
        lambda token, **_kwargs: {
            "workspace_id": workspace_id,
            "runner_id": runner_id,
            "role": token_roles[token],
            "sub": f"synthetic-{token_roles[token].casefold()}",
            "jti": token,
        },
    )

    async def current_role(_config, token: str, _action: str) -> str:
        return token_roles[token]

    monkeypatch.setattr(main, "_recheck_current_workspace_authorization", current_role)

    with TestClient(main.app) as client:
        for token in ("approver-token", "admin-token"):
            headers = {"Authorization": f"Bearer {token}"}
            assert (
                client.post(f"/api/v1/runs/{pub_run.id}/publish", headers=headers).status_code
                == 403
            )
            assert (
                client.post(
                    f"/api/v1/runs/{pub_run.id}/reconcile-publication",
                    headers=headers,
                    json={"comment_id": "12345", "confirmed_published": True},
                ).status_code
                == 403
            )
            assert (
                client.post(
                    f"/api/workflows/{sim_run.id}/simulate-publication",
                    headers=headers,
                ).status_code
                == 403
            )

        owner_sim = client.post(
            f"/api/workflows/{sim_run.id}/simulate-publication",
            headers={"Authorization": "Bearer owner-token"},
        )
        assert owner_sim.status_code == 200, owner_sim.text
        assert owner_sim.json()["simulated"] is True
