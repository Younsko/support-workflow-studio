from __future__ import annotations

import os
import secrets
from datetime import UTC, datetime, timedelta
from time import time
from types import SimpleNamespace
from uuid import uuid4

import pytest
from app.control_plane import api as control_plane_api
from app.control_plane.api import create_control_plane_app, get_control_plane_store
from app.control_plane.auth import Principal, current_principal
from app.control_plane.session_tokens import (
    SessionSigningConfig,
    issue_workspace_session,
)
from app.control_plane.store import (
    MembershipDenied,
    PostgresControlPlaneStore,
    RateLimitExceeded,
    RunnerSessionGrant,
    RunnerSessionHandoffGrant,
    WorkspaceNotFound,
)
from fastapi import HTTPException
from fastapi.testclient import TestClient
from pydantic import ValidationError
from starlette.requests import Request

TEST_AUDIT_HASH_KEY = b"control-plane-test-audit-key-32-bytes!!"


@pytest.fixture
def persisted_workspace_for_role_api_tests():
    dsn = os.getenv("POSTGRES_TEST_URL", "").strip()
    if not dsn:
        pytest.skip("Control-plane API authorization tests require POSTGRES_TEST_URL.")
    pytest.importorskip("psycopg")
    store = PostgresControlPlaneStore(dsn, audit_hash_key=TEST_AUDIT_HASH_KEY)
    suffix = uuid4().hex[:12]
    owner = Principal(
        subject=f"test-owner-{suffix}", email=f"owner-{suffix}@example.test"
    )
    workspace = store.create_workspace(
        owner, name="Authorization API test", slug=f"api-role-{suffix}"
    )
    workspace_id = str(workspace["id"])
    members: dict[str, Principal] = {}
    for role in ("Builder", "Operator", "Approver", "Viewer"):
        principal = Principal(
            subject=f"test-{role.casefold()}-{suffix}",
            email=f"{role.casefold()}-{suffix}@example.test",
        )
        token = secrets.token_urlsafe(32)
        invitation = store.create_invitation(
            workspace_id,
            owner,
            email=principal.email,
            role=role,
            token=token,
            expires_at=datetime.now(UTC) + timedelta(hours=2),
        )
        store.redeem_invitation(str(invitation["id"]), token, principal)
        members[role] = principal

    pending_token = secrets.token_urlsafe(32)
    pending_invitation = store.create_invitation(
        workspace_id,
        owner,
        email=f"pending-{suffix}@example.test",
        role="Builder",
        token=pending_token,
        expires_at=datetime.now(UTC) + timedelta(hours=2),
    )
    runner = store.create_runner_enrollment(
        workspace_id,
        owner,
        name="Authorization API test runner",
        token=secrets.token_urlsafe(32),
    )
    try:
        yield {
            "store": store,
            "workspace_id": workspace_id,
            "owner": owner,
            "members": members,
            "invitation_id": str(pending_invitation["id"]),
            "runner_id": str(runner["id"]),
        }
    finally:
        # These are uniquely named synthetic test records; clean only this workspace.
        with store._connect() as connection:
            connection.execute("DELETE FROM cp_workspaces WHERE id=%s", (workspace_id,))


def test_control_plane_api_requires_oidc_bearer_before_workspace_access(
    monkeypatch,
) -> None:
    monkeypatch.delenv("CONTROL_PLANE_OIDC_ISSUER", raising=False)
    monkeypatch.delenv("CONTROL_PLANE_OIDC_AUDIENCE", raising=False)
    monkeypatch.delenv("CONTROL_PLANE_OIDC_JWKS_URI", raising=False)

    client = TestClient(create_control_plane_app())
    me = client.get("/api/v1/me")
    create = client.post("/api/v1/workspaces", json={"name": "Support Team"})

    assert me.status_code == 401
    assert create.status_code == 401
    assert client.get("/health/live").status_code == 200
    assert client.get("/docs").status_code == 404


def test_control_plane_readiness_requires_database_oidc_and_session_signing(
    monkeypatch,
) -> None:
    class ReadyStore:
        def check_ready(self) -> None:
            return None

    for name in (
        "CONTROL_PLANE_OIDC_ISSUER",
        "CONTROL_PLANE_OIDC_AUDIENCE",
        "CONTROL_PLANE_OIDC_JWKS_URI",
        "CONTROL_PLANE_OIDC_CLIENT_ID",
        "CONTROL_PLANE_OIDC_REDIRECT_URI",
        "CONTROL_PLANE_ALLOWED_ORIGINS",
        "CONTROL_PLANE_SESSION_ISSUER",
        "CONTROL_PLANE_SESSION_KEY_ID",
        "CONTROL_PLANE_SESSION_SIGNING_PRIVATE_KEY_PEM",
        "CONTROL_PLANE_SESSION_SIGNING_PRIVATE_KEY_PEM_FILE",
    ):
        monkeypatch.delenv(name, raising=False)

    client = TestClient(create_control_plane_app(ReadyStore()))

    assert client.get("/health/live").status_code == 200
    response = client.get("/health/ready")
    assert response.status_code == 503
    assert response.json() == {
        "detail": "Control-plane identity and session signing are not ready."
    }


def test_control_plane_readiness_sanitizes_database_errors(monkeypatch) -> None:
    class FailedStore:
        def check_ready(self) -> None:
            raise RuntimeError("private-database-host-and-password")

    client = TestClient(create_control_plane_app(FailedStore()))

    response = client.get("/health/ready")

    assert response.status_code == 503
    assert response.json() == {"detail": "Control-plane storage is unavailable."}
    assert "private-database-host-and-password" not in response.text


def test_control_plane_readiness_fails_when_session_signing_key_is_invalid(
    monkeypatch,
) -> None:
    class ReadyStore:
        def check_ready(self) -> None:
            return None

    monkeypatch.setattr(
        control_plane_api.OIDCConfig,
        "from_env",
        classmethod(lambda cls: object()),
    )
    monkeypatch.setattr(
        control_plane_api, "_configured_oidc_browser_client", lambda: ("client", "uri")
    )

    def invalid_signing_config(cls):
        raise control_plane_api.SessionTokenConfigurationError(
            "private-key-path-must-not-be-returned"
        )

    monkeypatch.setattr(
        control_plane_api.SessionSigningConfig,
        "from_env",
        classmethod(invalid_signing_config),
    )
    response = TestClient(create_control_plane_app(ReadyStore())).get("/health/ready")

    assert response.status_code == 503
    assert response.json() == {
        "detail": "Control-plane identity and session signing are not ready."
    }
    assert "private-key-path-must-not-be-returned" not in response.text


def test_control_plane_readiness_reports_ready_when_required_dependencies_are_valid(
    monkeypatch,
) -> None:
    class ReadyStore:
        def check_ready(self) -> None:
            return None

    monkeypatch.setattr(
        control_plane_api.OIDCConfig,
        "from_env",
        classmethod(lambda cls: object()),
    )
    monkeypatch.setattr(
        control_plane_api, "_configured_oidc_browser_client", lambda: ("client", "uri")
    )
    monkeypatch.setattr(
        control_plane_api.SessionSigningConfig,
        "from_env",
        classmethod(lambda cls: object()),
    )

    response = TestClient(create_control_plane_app(ReadyStore())).get("/health/ready")

    assert response.status_code == 200
    assert response.json() == {"status": "ready"}


def test_public_auth_config_contains_only_browser_safe_oidc_values(monkeypatch) -> None:
    monkeypatch.setenv("CONTROL_PLANE_OIDC_ISSUER", "https://login.example.test/")
    monkeypatch.setenv("CONTROL_PLANE_OIDC_AUDIENCE", "private-api-audience")
    monkeypatch.setenv("CONTROL_PLANE_OIDC_AUDIENCE_PARAMETER", "resource")
    monkeypatch.setenv(
        "CONTROL_PLANE_OIDC_JWKS_URI", "https://login.example.test/keys"
    )
    monkeypatch.setenv("CONTROL_PLANE_OIDC_CLIENT_ID", "public-browser-client")
    monkeypatch.setenv("CONTROL_PLANE_OIDC_REDIRECT_URI", "https://console.example.test/control-plane.html")
    monkeypatch.setenv("CONTROL_PLANE_ALLOWED_ORIGINS", "https://console.example.test")

    response = TestClient(create_control_plane_app()).get("/api/v1/auth/config")

    assert response.status_code == 200
    assert response.json() == {
        "configured": True,
        "issuer": "https://login.example.test/",
        "audience": "private-api-audience",
        "audience_parameter": "resource",
        "client_id": "public-browser-client",
        "redirect_uri": "https://console.example.test/control-plane.html",
    }
    assert "jwks" not in response.text.casefold()


def test_control_plane_store_requires_a_stable_audit_hash_key(monkeypatch) -> None:
    monkeypatch.setenv("SUPPORT_CONTROL_PLANE_DATABASE_URL", "postgresql://db.invalid/control_plane")
    monkeypatch.delenv("SUPPORT_WORKFLOW_DATABASE_URL", raising=False)
    monkeypatch.delenv("CONTROL_PLANE_AUDIT_HASH_KEY", raising=False)
    monkeypatch.delenv("CONTROL_PLANE_AUDIT_HASH_KEY_FILE", raising=False)
    app = create_control_plane_app()
    request = Request({"type": "http", "app": app, "headers": [], "query_string": b""})

    with pytest.raises(HTTPException) as error:
        get_control_plane_store(request)

    assert error.value.status_code == 503
    assert "pseudonymization" in str(error.value.detail)


def test_control_plane_store_loads_audit_hash_key_from_secret_file(
    monkeypatch, tmp_path
) -> None:
    secret = "stable-audit-key-that-never-enters-compose-environment"
    secret_file = tmp_path / "audit-key"
    secret_file.write_text(secret, encoding="utf-8")
    monkeypatch.setenv(
        "SUPPORT_CONTROL_PLANE_DATABASE_URL",
        "postgresql://db.invalid/control_plane",
    )
    monkeypatch.delenv("SUPPORT_WORKFLOW_DATABASE_URL", raising=False)
    monkeypatch.setenv("CONTROL_PLANE_AUDIT_HASH_KEY_FILE", str(secret_file))
    monkeypatch.delenv("CONTROL_PLANE_AUDIT_HASH_KEY", raising=False)
    captured: dict[str, object] = {}

    class CapturingStore:
        def __init__(self, dsn: str, *, audit_hash_key: bytes) -> None:
            captured["dsn"] = dsn
            captured["audit_hash_key"] = audit_hash_key

    monkeypatch.setattr(control_plane_api, "PostgresControlPlaneStore", CapturingStore)
    app = create_control_plane_app()
    request = Request({"type": "http", "app": app, "headers": [], "query_string": b""})

    store = get_control_plane_store(request)

    assert store is app.state.control_plane_store
    assert captured == {
        "dsn": "postgresql://db.invalid/control_plane",
        "audit_hash_key": secret.encode("utf-8"),
    }


def test_control_plane_store_fails_closed_when_audit_secret_file_is_unavailable(
    monkeypatch, tmp_path
) -> None:
    monkeypatch.setenv(
        "SUPPORT_CONTROL_PLANE_DATABASE_URL",
        "postgresql://db.invalid/control_plane",
    )
    monkeypatch.delenv("SUPPORT_WORKFLOW_DATABASE_URL", raising=False)
    monkeypatch.setenv(
        "CONTROL_PLANE_AUDIT_HASH_KEY_FILE", str(tmp_path / "missing-key")
    )
    monkeypatch.delenv("CONTROL_PLANE_AUDIT_HASH_KEY", raising=False)
    app = create_control_plane_app()
    request = Request({"type": "http", "app": app, "headers": [], "query_string": b""})

    with pytest.raises(HTTPException) as error:
        get_control_plane_store(request)

    assert error.value.status_code == 503
    assert "pseudonymization" in str(error.value.detail)


def test_control_plane_rejects_runner_database_from_secret_file(
    monkeypatch, tmp_path
) -> None:
    runner_dsn_file = tmp_path / "runner-database-url"
    runner_dsn_file.write_text(
        "postgresql://db.invalid/shared?sslmode=disable\n", encoding="utf-8"
    )
    monkeypatch.setenv(
        "SUPPORT_CONTROL_PLANE_DATABASE_URL",
        "postgresql://db.invalid/shared?sslmode=prefer",
    )
    monkeypatch.delenv("SUPPORT_WORKFLOW_DATABASE_URL", raising=False)
    monkeypatch.setenv("SUPPORT_WORKFLOW_DATABASE_URL_FILE", str(runner_dsn_file))
    monkeypatch.setenv("CONTROL_PLANE_AUDIT_HASH_KEY", "a" * 48)
    monkeypatch.delenv("CONTROL_PLANE_AUDIT_HASH_KEY_FILE", raising=False)
    app = create_control_plane_app()
    request = Request({"type": "http", "app": app, "headers": [], "query_string": b""})

    with pytest.raises(HTTPException) as error:
        get_control_plane_store(request)

    assert error.value.status_code == 503
    assert "separate" in str(error.value.detail)
    assert app.state.control_plane_store is None


def test_audit_subject_reference_is_stable_keyed_and_does_not_expose_subject() -> None:
    store = object.__new__(PostgresControlPlaneStore)
    store.audit_hash_key = TEST_AUDIT_HASH_KEY
    subject = "oidc|person@example.test"
    reference = store.audit_subject_reference(subject)
    assert reference == store.audit_subject_reference(subject)
    assert reference.startswith("sub:v1:")
    assert subject not in reference
    other_key_store = object.__new__(PostgresControlPlaneStore)
    other_key_store.audit_hash_key = b"a-different-test-audit-hash-key-32-bytes"
    assert other_key_store.audit_subject_reference(subject) != reference


def test_control_plane_cors_requires_an_explicit_browser_origin(monkeypatch) -> None:
    monkeypatch.setenv("CONTROL_PLANE_ALLOWED_ORIGINS", "https://support.example")
    client = TestClient(create_control_plane_app())

    allowed = client.options(
        "/api/v1/workspaces/aaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaa/runners/bbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbb/session",
        headers={
            "Origin": "https://support.example",
            "Access-Control-Request-Method": "POST",
            "Access-Control-Request-Headers": "authorization,content-type",
        },
    )
    blocked = client.options(
        "/api/v1/workspaces/aaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaa/runners/bbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbb/session",
        headers={
            "Origin": "https://unlisted.example",
            "Access-Control-Request-Method": "POST",
            "Access-Control-Request-Headers": "authorization,content-type",
        },
    )

    assert allowed.status_code == 200
    assert allowed.headers["access-control-allow-origin"] == "https://support.example"
    assert blocked.status_code == 400
    assert "access-control-allow-origin" not in blocked.headers


@pytest.mark.parametrize(
    "origin",
    [
        "*",
        "http://support.example",
        "https://support.example/path",
        "https://@support.example",
        "https://support.example:99999",
        "https://support.example:invalid",
        "https://[invalid]/",
    ],
)
def test_control_plane_cors_rejects_wildcard_and_non_origin_values(
    monkeypatch, origin: str
) -> None:
    monkeypatch.setenv("CONTROL_PLANE_ALLOWED_ORIGINS", origin)
    with pytest.raises(RuntimeError, match="exact HTTPS origins"):
        create_control_plane_app()


def test_control_plane_admin_rate_limit_returns_retry_after(monkeypatch) -> None:
    monkeypatch.setenv("CONTROL_PLANE_ALLOWED_ORIGINS", "https://support.example")
    monkeypatch.setenv("CONTROL_PLANE_ENVIRONMENT", "development")
    monkeypatch.setenv("CONTROL_PLANE_ALLOW_MANUAL_INVITES", "true")
    app = create_control_plane_app()
    app.dependency_overrides[current_principal] = lambda: Principal(
        subject="oidc|owner", email="owner@example.test"
    )

    class StoreStub:
        def create_invitation(self, *_args, **_kwargs):
            raise RateLimitExceeded(47)

    app.dependency_overrides[get_control_plane_store] = lambda: StoreStub()
    response = TestClient(app).post(
        f"/api/v1/workspaces/{'a' * 32}/invitations",
        json={"email": "builder@example.test", "role": "Builder"},
        headers={"Origin": "https://support.example"},
    )

    assert response.status_code == 429
    assert response.headers["retry-after"] == "47"
    assert response.headers["access-control-expose-headers"] == "Retry-After"
    assert response.text == "This workspace action is temporarily rate limited."


def test_control_plane_workspace_create_rate_limit_returns_retry_after() -> None:
    app = create_control_plane_app()
    app.dependency_overrides[current_principal] = lambda: Principal(
        subject="oidc|owner", email="owner@example.test"
    )

    class StoreStub:
        def create_workspace(self, *_args, **_kwargs):
            raise RateLimitExceeded(86400)

    app.dependency_overrides[get_control_plane_store] = lambda: StoreStub()
    response = TestClient(app).post(
        "/api/v1/workspaces", json={"name": "Support Team"}
    )

    assert response.status_code == 429
    assert response.headers["retry-after"] == "86400"
    assert response.text == "This workspace action is temporarily rate limited."


def test_control_plane_runner_handoff_issues_code_and_redeems_it_once(monkeypatch) -> None:
    expires_at = int(time()) + 600
    principal = Principal(
        subject="oidc|handoff-member",
        email="member@example.test",
        expires_at=expires_at,
    )
    workspace_id = "b" * 32
    runner_id = "a" * 32
    generation = "2a0a4c5f-8d6b-4fb3-9a55-04f23ac51f18"
    issued: dict[str, str] = {}

    class StoreStub:
        def create_runner_session_handoff(
            self, actual_workspace, actual_runner, actual_principal, *, code, ttl
        ):
            assert actual_workspace == workspace_id
            assert actual_runner == runner_id
            assert actual_principal.subject == principal.subject
            assert ttl == timedelta(seconds=60)
            issued["code"] = code
            return datetime.now(UTC) + ttl

        def redeem_runner_session_handoff(self, code, *, workspace_id, runner_id):
            assert code == issued["code"]
            assert workspace_id == "b" * 32
            assert runner_id == "a" * 32
            return RunnerSessionHandoffGrant(
                workspace_id=workspace_id,
                runner_id=runner_id,
                subject=principal.subject,
                email=principal.email,
                role="Approver",
                membership_generation=generation,
                identity_expires_at=datetime.fromtimestamp(expires_at, UTC),
            )

    monkeypatch.setattr(
        control_plane_api.SessionSigningConfig,
        "from_env",
        classmethod(lambda _cls: object()),
    )

    def issue_session(actual_principal, **kwargs):
        assert actual_principal.subject == principal.subject
        assert kwargs["workspace_id"] == workspace_id
        assert kwargs["runner_id"] == runner_id
        assert kwargs["role"] == "Approver"
        assert kwargs["membership_generation"] == generation
        return "short-lived-runner-jwt", expires_at

    monkeypatch.setattr(control_plane_api, "issue_workspace_session", issue_session)
    app = create_control_plane_app()
    app.dependency_overrides[current_principal] = lambda: principal
    app.dependency_overrides[get_control_plane_store] = lambda: StoreStub()
    client = TestClient(app)

    handoff = client.post(
        f"/api/v1/workspaces/{workspace_id}/runners/{runner_id}/handoff"
    )
    assert handoff.status_code == 200
    assert handoff.headers["cache-control"] == "no-store"
    assert handoff.json()["handoff_code"] == issued["code"]
    assert "access_token" not in handoff.json()

    redeemed = client.post(
        "/api/v1/runner/session/redeem",
        json={"code": issued["code"], "workspace_id": workspace_id, "runner_id": runner_id},
    )
    assert redeemed.status_code == 200
    assert redeemed.headers["cache-control"] == "no-store"
    assert redeemed.json() == {
        "access_token": "short-lived-runner-jwt",
        "token_type": "Bearer",
        "expires_at": expires_at,
        "workspace_id": workspace_id,
        "runner_id": runner_id,
    }


def test_control_plane_runner_session_rate_limit_returns_retry_after(monkeypatch) -> None:
    app = create_control_plane_app()
    app.dependency_overrides[current_principal] = lambda: Principal(
        subject="oidc|owner", email="owner@example.test", expires_at=int(time()) + 600
    )

    class StoreStub:
        def authorize_runner_session(self, *_args, **_kwargs):
            raise RateLimitExceeded(19)

    app.dependency_overrides[get_control_plane_store] = lambda: StoreStub()
    response = TestClient(app).post(
        f"/api/v1/workspaces/{'b' * 32}/runners/{'a' * 32}/session"
    )

    assert response.status_code == 429
    assert response.headers["retry-after"] == "19"


def test_control_plane_heartbeat_rate_limit_returns_retry_after() -> None:
    app = create_control_plane_app()

    class StoreStub:
        def record_runner_heartbeat(self, *_args, **_kwargs):
            raise RateLimitExceeded(8)

    app.dependency_overrides[get_control_plane_store] = lambda: StoreStub()
    response = TestClient(app).post(
        f"/api/v1/runners/{'a' * 32}/heartbeat",
        headers={"X-Runner-Token": "t" * 43},
    )

    assert response.status_code == 429
    assert response.headers["retry-after"] == "8"


@pytest.mark.parametrize("delivery_enabled", [False, True])
def test_invitation_api_uses_mail_when_configured_without_returning_the_token(
    monkeypatch, delivery_enabled: bool
) -> None:
    from app.control_plane import api as control_api

    for name in (
        "CONTROL_PLANE_PUBLIC_URL",
        "CONTROL_PLANE_MAIL_FROM",
        "CONTROL_PLANE_SMTP_HOST",
        "CONTROL_PLANE_SMTP_PORT",
        "CONTROL_PLANE_SMTP_SECURITY",
        "CONTROL_PLANE_SMTP_USERNAME",
        "CONTROL_PLANE_SMTP_PASSWORD",
        "CONTROL_PLANE_ENVIRONMENT",
        "CONTROL_PLANE_ALLOW_MANUAL_INVITES",
    ):
        monkeypatch.delenv(name, raising=False)
    app = create_control_plane_app()
    app.dependency_overrides[current_principal] = lambda: Principal(
        subject="oidc|owner", email="owner@example.test"
    )
    calls: list[dict[str, object]] = []

    class StoreStub:
        def create_invitation(self, workspace_id, _principal, **kwargs):
            calls.append({"workspace_id": workspace_id, **kwargs})
            return {
                "id": "a" * 32,
                "workspace_id": workspace_id,
                "email": kwargs["email"],
                "role": kwargs["role"],
                "expires_at": kwargs["expires_at"].isoformat(),
                "accepted_at": None,
                "revoked_at": None,
            }

        def get_workspace(self, workspace_id, subject):
            assert subject == "oidc|owner"
            return {"id": workspace_id, "name": "Support Team"}

    app.dependency_overrides[get_control_plane_store] = lambda: StoreStub()
    if delivery_enabled:
        monkeypatch.setenv("CONTROL_PLANE_PUBLIC_URL", "https://support.example")
        monkeypatch.setenv("CONTROL_PLANE_MAIL_FROM", "support@example.test")
        monkeypatch.setenv("CONTROL_PLANE_SMTP_HOST", "mail.example.test")
        monkeypatch.setattr(
            control_api,
            "send_invitation",
            lambda config, **kwargs: calls.append({"mail": kwargs, "host": config.smtp_host}),
        )
    else:
        monkeypatch.setenv("CONTROL_PLANE_ENVIRONMENT", "development")
        monkeypatch.setenv("CONTROL_PLANE_ALLOW_MANUAL_INVITES", "true")

    response = TestClient(app).post(
        f"/api/v1/workspaces/{'a' * 32}/invitations",
        json={"email": "builder@example.test", "role": "Builder"},
    )

    assert response.status_code == 201
    assert response.headers["cache-control"] == "no-store"
    result = response.json()
    assert result["delivery_status"] == ("sent" if delivery_enabled else "manual")
    if delivery_enabled:
        assert "token" not in result
        assert calls[-1]["mail"]["recipient"] == "builder@example.test"
        assert calls[-1]["mail"]["workspace_name"] == "Support Team"
    else:
        assert len(result["token"]) >= 32


def test_invitation_api_fails_closed_without_smtp_outside_explicit_development(
    monkeypatch,
) -> None:
    for name in (
        "CONTROL_PLANE_PUBLIC_URL",
        "CONTROL_PLANE_MAIL_FROM",
        "CONTROL_PLANE_SMTP_HOST",
        "CONTROL_PLANE_SMTP_PORT",
        "CONTROL_PLANE_SMTP_SECURITY",
        "CONTROL_PLANE_SMTP_USERNAME",
        "CONTROL_PLANE_SMTP_PASSWORD",
        "CONTROL_PLANE_ENVIRONMENT",
        "CONTROL_PLANE_ALLOW_MANUAL_INVITES",
    ):
        monkeypatch.delenv(name, raising=False)
    app = create_control_plane_app()
    app.dependency_overrides[current_principal] = lambda: Principal(
        subject="oidc|owner", email="owner@example.test"
    )
    calls: list[object] = []

    class StoreStub:
        def create_invitation(self, *_args, **_kwargs):
            calls.append("created")
            return {}

    app.dependency_overrides[get_control_plane_store] = lambda: StoreStub()
    response = TestClient(app).post(
        f"/api/v1/workspaces/{'a' * 32}/invitations",
        json={"email": "builder@example.test", "role": "Builder"},
    )

    assert response.status_code == 503
    assert response.headers["cache-control"] == "no-store"
    assert calls == []


def test_failed_invitation_delivery_error_is_not_cacheable(monkeypatch) -> None:
    from app.control_plane import api as control_api
    from app.control_plane.invitation_delivery import InvitationDeliveryError

    monkeypatch.setenv("CONTROL_PLANE_PUBLIC_URL", "https://support.example")
    monkeypatch.setenv("CONTROL_PLANE_MAIL_FROM", "support@example.test")
    monkeypatch.setenv("CONTROL_PLANE_SMTP_HOST", "mail.example.test")
    app = create_control_plane_app()
    app.dependency_overrides[current_principal] = lambda: Principal(
        subject="oidc|owner", email="owner@example.test"
    )

    class StoreStub:
        def create_invitation(self, workspace_id, _principal, **kwargs):
            return {
                "id": "a" * 32,
                "workspace_id": workspace_id,
                "email": kwargs["email"],
                "role": kwargs["role"],
                "expires_at": kwargs["expires_at"].isoformat(),
                "accepted_at": None,
                "revoked_at": None,
            }

        def get_workspace(self, workspace_id, _subject):
            return {"id": workspace_id, "name": "Support Team"}

    app.dependency_overrides[get_control_plane_store] = lambda: StoreStub()

    def fail_delivery(_config, **_kwargs):
        raise InvitationDeliveryError("SMTP details must not escape.")

    monkeypatch.setattr(control_api, "send_invitation", fail_delivery)
    response = TestClient(app).post(
        f"/api/v1/workspaces/{'a' * 32}/invitations",
        json={"email": "builder@example.test", "role": "Builder"},
    )

    assert response.status_code == 502
    assert response.headers["cache-control"] == "no-store"
    assert response.headers["pragma"] == "no-cache"
    assert "SMTP details must not escape." not in response.text


def test_runner_session_is_workspace_and_runner_bound_and_non_cacheable(monkeypatch) -> None:
    jwt = pytest.importorskip("jwt")
    pytest.importorskip("cryptography.hazmat.primitives.serialization")
    from cryptography.hazmat.primitives import serialization
    from cryptography.hazmat.primitives.asymmetric import rsa
    from cryptography.hazmat.primitives.serialization import NoEncryption

    private_key = rsa.generate_private_key(public_exponent=65537, key_size=2048)
    private_pem = private_key.private_bytes(
        encoding=serialization.Encoding.PEM,
        format=serialization.PrivateFormat.PKCS8,
        encryption_algorithm=NoEncryption(),
    ).decode("utf-8")
    monkeypatch.setenv("CONTROL_PLANE_SESSION_ISSUER", "https://control.example.test")
    monkeypatch.setenv("CONTROL_PLANE_SESSION_KEY_ID", "test-key-1")
    monkeypatch.setenv("CONTROL_PLANE_SESSION_SIGNING_PRIVATE_KEY_PEM", private_pem)
    monkeypatch.setenv("CONTROL_PLANE_SESSION_PREVIOUS_PUBLIC_KEYS_JSON", "[]")

    expires_at = int(time()) + 600
    app = create_control_plane_app()
    app.dependency_overrides[current_principal] = lambda: Principal(
        subject="oidc|approver", email="approver@example.test", expires_at=expires_at
    )

    class StoreStub:
        def authorize_runner_session(self, workspace_id, runner_id, subject):
            assert workspace_id == "b" * 32
            assert runner_id == "a" * 32
            assert subject == "oidc|approver"
            return RunnerSessionGrant(
                role="Approver",
                membership_generation="2a0a4c5f-8d6b-4fb3-9a55-04f23ac51f18",
            )

    app.dependency_overrides[get_control_plane_store] = lambda: StoreStub()
    response = TestClient(app).post(
        f"/api/v1/workspaces/{'b' * 32}/runners/{'a' * 32}/session",
        json={"role": "Owner", "workspace_id": "c" * 32},
    )

    assert response.status_code == 200
    assert response.headers["cache-control"] == "no-store"
    assert response.headers["pragma"] == "no-cache"
    access_token = response.json()["access_token"]
    claims = jwt.decode(
        access_token,
        private_key.public_key(),
        algorithms=["RS256"],
        issuer="https://control.example.test",
        audience="a" * 32,
    )
    assert claims["sub"] == "oidc|approver"
    assert claims["workspace_id"] == "b" * 32
    assert claims["runner_id"] == "a" * 32
    assert claims["role"] == "Approver"
    assert claims["membership_generation"] == "2a0a4c5f-8d6b-4fb3-9a55-04f23ac51f18"
    assert 0 < claims["exp"] - claims["iat"] <= 180
    assert response.json()["expires_at"] == claims["exp"]
    assert "private" not in TestClient(app).get(
        "/.well-known/runner-session-jwks.json"
    ).text.casefold()
    session_config = TestClient(app).get("/.well-known/runner-session-config.json")
    assert session_config.status_code == 200
    assert session_config.json() == {
        "issuer": "https://control.example.test",
        "jwks_path": "/.well-known/runner-session-jwks.json",
    }
    assert session_config.headers["cache-control"] == "public, max-age=60"


def test_public_runner_session_configuration_exposes_only_verifier_metadata(
    monkeypatch,
) -> None:
    monkeypatch.setattr(
        SessionSigningConfig,
        "from_env",
        classmethod(
            lambda _cls: SimpleNamespace(issuer="https://control.example.test")
        ),
    )

    response = TestClient(create_control_plane_app()).get(
        "/.well-known/runner-session-config.json"
    )

    assert response.status_code == 200
    assert response.json() == {
        "issuer": "https://control.example.test",
        "jwks_path": "/.well-known/runner-session-jwks.json",
    }
    assert response.headers["cache-control"] == "public, max-age=60"


def test_runner_external_write_authorization_rechecks_current_membership(monkeypatch) -> None:
    pytest.importorskip("jwt")
    pytest.importorskip("cryptography.hazmat.primitives.serialization")
    from cryptography.hazmat.primitives import serialization
    from cryptography.hazmat.primitives.asymmetric import rsa
    from cryptography.hazmat.primitives.serialization import NoEncryption

    private_key = rsa.generate_private_key(public_exponent=65537, key_size=2048)
    private_pem = private_key.private_bytes(
        encoding=serialization.Encoding.PEM,
        format=serialization.PrivateFormat.PKCS8,
        encryption_algorithm=NoEncryption(),
    ).decode("utf-8")
    monkeypatch.setenv("CONTROL_PLANE_SESSION_ISSUER", "https://control.example.test")
    monkeypatch.setenv("CONTROL_PLANE_SESSION_KEY_ID", "write-check-key")
    monkeypatch.setenv("CONTROL_PLANE_SESSION_SIGNING_PRIVATE_KEY_PEM", private_pem)
    monkeypatch.setenv("CONTROL_PLANE_SESSION_PREVIOUS_PUBLIC_KEYS_JSON", "[]")
    signing = SessionSigningConfig.from_env()
    principal = Principal("idp|approver", "approver@example.test", expires_at=int(time()) + 600)
    membership_generation = str(uuid4())
    token, _ = issue_workspace_session(
        principal,
        workspace_id="b" * 32,
        runner_id="a" * 32,
        role="Approver",
        membership_generation=membership_generation,
        config=signing,
    )

    class StoreStub:
        def __init__(self, role: str | None) -> None:
            self.role = role
            self.membership_generation = membership_generation
            self.calls: list[tuple[str, str, str, str, str]] = []

        def authorize_runner_action(
            self, workspace_id, runner_id, subject, action, *, membership_generation
        ):
            self.calls.append((workspace_id, runner_id, subject, action, membership_generation))
            if self.role is None or membership_generation != self.membership_generation:
                raise WorkspaceNotFound(workspace_id)
            action_roles = {
                "read_support_data": {"Owner", "Admin", "Builder", "Operator", "Approver", "Viewer"},
                "edit_workflow": {"Owner", "Admin", "Builder"},
                "operate_ticket": {"Owner", "Admin", "Builder", "Operator"},
                "approve_draft": {"Owner", "Admin", "Approver"},
                "manage_connections": {"Owner", "Admin"},
                "publish_ticket_reply": {"Owner", "Admin", "Approver"},
                "bootstrap_review_device": {"Owner"},
                "approve_review_device": {"Owner", "Admin"},
            }
            if action not in action_roles or self.role not in action_roles[action]:
                raise MembershipDenied("Current workspace role cannot perform this action.")
            return self.role

    store = StoreStub("Approver")
    app = create_control_plane_app()
    app.dependency_overrides[get_control_plane_store] = lambda: store
    client = TestClient(app)
    headers = {"Authorization": f"Bearer {token}"}

    allowed = client.post(
        "/api/v1/runner/session/authorize-action",
        json={"action": "publish_ticket_reply"},
        headers=headers,
    )
    assert allowed.status_code == 200
    assert allowed.headers["cache-control"] == "no-store"
    assert allowed.json() == {"authorized": True, "role": "Approver"}
    assert store.calls == [
        (
            "b" * 32,
            "a" * 32,
            "idp|approver",
            "publish_ticket_reply",
            membership_generation,
        )
    ]

    store.role = "Viewer"
    allowed_read = client.post(
        "/api/v1/runner/session/authorize-action",
        json={"action": "read_support_data"},
        headers=headers,
    )
    assert allowed_read.status_code == 200
    denied_action = client.post(
        "/api/v1/runner/session/authorize-action",
        json={"action": "operate_ticket"},
        headers=headers,
    )
    assert denied_action.status_code == 403

    store.role = "Operator"
    downgraded = client.post(
        "/api/v1/runner/session/authorize-action",
        json={"action": "publish_ticket_reply"},
        headers=headers,
    )
    assert downgraded.status_code == 403

    store.role = "Approver"
    store.membership_generation = str(uuid4())
    stale_after_reinvite = client.post(
        "/api/v1/runner/session/authorize-action",
        json={"action": "publish_ticket_reply"},
        headers=headers,
    )
    assert stale_after_reinvite.status_code == 403

    store.role = None
    removed = client.post(
        "/api/v1/runner/session/authorize-action",
        json={"action": "publish_ticket_reply"},
        headers=headers,
    )
    assert removed.status_code == 403

    malformed = client.post(
        "/api/v1/runner/session/authorize-action",
        json={"action": "anything_else"},
        headers=headers,
    )
    assert malformed.status_code == 422

    unsigned = client.post(
        "/api/v1/runner/session/authorize-action",
        json={"action": "publish_ticket_reply"},
    )
    assert unsigned.status_code == 401


def test_audit_limit_is_rejected_at_the_http_boundary() -> None:
    app = create_control_plane_app()
    app.dependency_overrides[current_principal] = lambda: Principal(
        subject="subject-1", email="person@example.test"
    )
    app.dependency_overrides[get_control_plane_store] = lambda: object()
    client = TestClient(app)

    too_small = client.get("/api/v1/workspaces/ws_123/audit?limit=0")
    too_large = client.get("/api/v1/workspaces/ws_123/audit?limit=501")

    assert too_small.status_code == 422
    assert too_large.status_code == 422


def test_runner_event_storage_report_endpoint_is_no_store_and_metadata_only() -> None:
    workspace_id = "a" * 32
    report = {
        "scope": "workspace_audit_metadata",
        "payloads_included": False,
        "retention_policy": "workspace_days",
        "retention_days": 365,
        "row_count": 0,
        "oldest_received_at": None,
        "newest_received_at": None,
        "by_event_type": [],
    }

    class StoreStub:
        def runner_event_storage_report(self, actual_workspace_id, subject):
            assert actual_workspace_id == workspace_id
            assert subject == "subject-1"
            return report

    app = create_control_plane_app()
    app.dependency_overrides[current_principal] = lambda: Principal(
        subject="subject-1", email="person@example.test"
    )
    app.dependency_overrides[get_control_plane_store] = lambda: StoreStub()
    response = TestClient(app).get(
        f"/api/v1/workspaces/{workspace_id}/audit/storage"
    )

    assert response.status_code == 200
    assert response.headers["cache-control"] == "no-store"
    assert response.json() == report


def test_audit_retention_endpoint_validates_and_persists_through_store_contract() -> None:
    workspace_id = "a" * 32

    class StoreStub:
        def set_audit_retention(self, actual_workspace_id, subject, retention_days):
            assert actual_workspace_id == workspace_id
            assert subject == "subject-1"
            assert retention_days == 120
            return {
                "retention_days": retention_days,
                "purged_control_events": 3,
                "purged_runner_events": 4,
            }

    app = create_control_plane_app()
    app.dependency_overrides[current_principal] = lambda: Principal(
        subject="subject-1", email="person@example.test"
    )
    app.dependency_overrides[get_control_plane_store] = lambda: StoreStub()
    client = TestClient(app)
    path = f"/api/v1/workspaces/{workspace_id}/audit/retention"

    invalid = client.patch(path, json={"retention_days": 29})
    valid = client.patch(path, json={"retention_days": 120})

    assert invalid.status_code == 422
    assert valid.status_code == 200
    assert valid.json() == {
        "retention_days": 120,
        "purged_control_events": 3,
        "purged_runner_events": 4,
    }


def test_control_plane_validation_errors_do_not_echo_submitted_tokens() -> None:
    app = create_control_plane_app()
    app.dependency_overrides[current_principal] = lambda: Principal(
        subject="subject-1", email="person@example.test"
    )
    app.dependency_overrides[get_control_plane_store] = lambda: object()
    client = TestClient(app)
    supplied_body_token = "invitation-secret"
    supplied_header_token = "runner-secret"

    invitation = client.post(
        f"/api/v1/invitations/{'a' * 32}/redeem",
        json={"token": supplied_body_token},
    )
    heartbeat = client.post(
        f"/api/v1/runners/{'b' * 32}/heartbeat",
        headers={"X-Runner-Token": supplied_header_token},
    )

    assert invitation.status_code == 422
    assert heartbeat.status_code == 422
    assert invitation.json() == {"detail": "Request validation failed."}
    assert heartbeat.json() == {"detail": "Request validation failed."}
    assert supplied_body_token not in invitation.text
    assert supplied_header_token not in heartbeat.text


def test_runner_enrollment_and_heartbeat_mark_credentials_as_non_cacheable() -> None:
    app = create_control_plane_app()
    app.dependency_overrides[current_principal] = lambda: Principal(
        subject="subject-1", email="person@example.test"
    )

    class StoreStub:
        def __init__(self) -> None:
            self.token: str | None = None

        def create_runner_enrollment(
            self,
            workspace_id: str,
            principal: Principal,
            *,
            name: str,
            token: str,
            expires_at,
            app_url: str | None = None,
        ) -> dict[str, object]:
            self.token = token
            return {
                "id": "a" * 32,
                "workspace_id": workspace_id,
                "name": name,
                "expires_at": expires_at.isoformat(),
                "app_url": app_url,
            }

        def record_runner_heartbeat(
            self, runner_id: str, token: str
        ) -> dict[str, object]:
            assert token == self.token
            return {"runner_id": runner_id, "last_heartbeat_at": "now"}

        def renew_runner_credential(
            self, runner_id: str, current_token: str, proposed_token: str
        ) -> dict[str, object]:
            assert runner_id == "a" * 32
            assert current_token == self.token
            assert len(proposed_token) >= 32
            return {
                "runner_id": runner_id,
                "expires_at": "2027-03-01T00:00:00+00:00",
                "credential_renewed": True,
            }

    store = StoreStub()
    app.dependency_overrides[get_control_plane_store] = lambda: store
    client = TestClient(app)

    enrollment = client.post(
        f"/api/v1/workspaces/{'b' * 32}/runners", json={"name": "Private runner"}
    )
    token = enrollment.json()["token"]
    heartbeat = client.post(
        f"/api/v1/runners/{'a' * 32}/heartbeat",
        headers={"X-Runner-Token": token},
    )

    assert enrollment.status_code == 201
    assert len(token) >= 32
    assert enrollment.headers["cache-control"] == "no-store"
    assert heartbeat.status_code == 200
    assert heartbeat.headers["cache-control"] == "no-store"
    renewed = client.post(
        f"/api/v1/runners/{'a' * 32}/credential/renew",
        headers={
            "X-Runner-Token": token,
            "X-Runner-Pending-Token": secrets.token_urlsafe(32),
        },
    )
    assert renewed.status_code == 200
    assert renewed.headers["cache-control"] == "no-store"
    assert renewed.headers["pragma"] == "no-cache"
    assert renewed.json()["credential_renewed"] is True
    invalid_renewal = client.post(
        f"/api/v1/runners/{'a' * 32}/credential/renew",
        headers={"X-Runner-Token": token, "X-Runner-Pending-Token": "short"},
    )
    assert invalid_renewal.status_code == 422
    invalid_expiry = client.post(
        f"/api/v1/workspaces/{'b' * 32}/runners",
        json={"name": "Too long", "expires_in_days": 91},
    )
    assert invalid_expiry.status_code == 422


def test_runner_credential_rotation_returns_a_one_time_non_cacheable_token() -> None:
    app = create_control_plane_app()
    app.dependency_overrides[current_principal] = lambda: Principal(
        subject="subject-1", email="person@example.test"
    )

    class StoreStub:
        def __init__(self) -> None:
            self.token: str | None = None

        def rotate_runner_credential(
            self,
            workspace_id: str,
            runner_id: str,
            principal: Principal,
            *,
            token: str,
        ) -> dict[str, object]:
            assert workspace_id == "b" * 32
            assert runner_id == "a" * 32
            assert principal.subject == "subject-1"
            self.token = token
            return {
                "id": runner_id,
                "workspace_id": workspace_id,
                "name": "Private runner",
                "expires_at": "2026-12-01T00:00:00+00:00",
                "previous_credential_expires_at": "2026-11-28T12:15:00+00:00",
                "app_url": "https://runner.example.test",
            }

    store = StoreStub()
    app.dependency_overrides[get_control_plane_store] = lambda: store
    response = TestClient(app).post(
        f"/api/v1/workspaces/{'b' * 32}/runners/{'a' * 32}/credential/rotate"
    )

    assert response.status_code == 200
    assert response.headers["cache-control"] == "no-store"
    assert response.headers["pragma"] == "no-cache"
    assert response.json()["token"] == store.token
    assert len(str(store.token)) >= 32


def test_runner_application_url_is_validated_and_admin_update_is_non_cacheable() -> None:
    app = create_control_plane_app()
    app.dependency_overrides[current_principal] = lambda: Principal(
        subject="subject-1", email="person@example.test"
    )

    class StoreStub:
        def set_runner_app_url(
            self,
            workspace_id: str,
            runner_id: str,
            principal: Principal,
            app_url: str | None,
        ) -> dict[str, object]:
            assert workspace_id == "b" * 32
            assert runner_id == "a" * 32
            assert principal.subject == "subject-1"
            return {"id": runner_id, "app_url": app_url}

    app.dependency_overrides[get_control_plane_store] = lambda: StoreStub()
    client = TestClient(app)

    unsafe = client.patch(
        f"/api/v1/workspaces/{'b' * 32}/runners/{'a' * 32}/app-url",
        json={"app_url": "javascript:alert(1)"},
    )
    updated = client.patch(
        f"/api/v1/workspaces/{'b' * 32}/runners/{'a' * 32}/app-url",
        json={"app_url": "https://SUPPORT.example.test/"},
    )
    cleared = client.patch(
        f"/api/v1/workspaces/{'b' * 32}/runners/{'a' * 32}/app-url",
        json={"app_url": ""},
    )

    assert unsafe.status_code == 422
    assert updated.status_code == 200
    assert updated.json()["app_url"] == "https://support.example.test"
    assert updated.headers["cache-control"] == "no-store"
    assert cleared.json()["app_url"] is None


@pytest.mark.parametrize(
    "value",
    [
        "http://support.example.test",
        "https://user:password@support.example.test",
        "https://support.example.test/?token=secret",
        "https://support.example.test/#fragment",
    ],
)
def test_runner_application_url_rejects_non_origin_urls(value: str) -> None:
    from app.control_plane.api import RunnerApplicationUrlUpdate

    with pytest.raises(ValidationError):
        RunnerApplicationUrlUpdate(app_url=value)


def test_runner_application_url_allows_loopback_http_for_development() -> None:
    from app.control_plane.api import RunnerApplicationUrlUpdate

    assert RunnerApplicationUrlUpdate(app_url="http://127.0.0.1:5173/").app_url == (
        "http://127.0.0.1:5173"
    )
    assert RunnerApplicationUrlUpdate(app_url="https://support.example.test/app/").app_url == (
        "https://support.example.test/app"
    )


def test_runner_event_ingest_accepts_only_bounded_metadata_and_returns_ids() -> None:
    app = create_control_plane_app()
    event = {
        "sequence": 7,
        "event_id": "c" * 32,
        "run_id": "run-123",
        "case_id": "SUP-7",
        "event_type": "decision.approved",
        "occurred_at": "2026-11-26T12:00:00+00:00",
        "from_status": "awaiting_human",
        "to_status": "approved",
        "decision_version": 2,
        "actor_id": "d" * 64,
        "actor_role": "Approver",
        "model_calls_delta": 3,
    }

    class StoreStub:
        def __init__(self):
            self.received = None

        def record_runner_events(self, runner_id, token, events):
            self.received = (runner_id, token, events)
            return [item["event_id"] for item in events]

    store = StoreStub()
    app.dependency_overrides[get_control_plane_store] = lambda: store
    client = TestClient(app)
    response = client.post(
        f"/api/v1/runners/{'a' * 32}/events",
        headers={"X-Runner-Token": "t" * 43},
        json={"events": [event]},
    )

    assert response.status_code == 200
    assert response.headers["cache-control"] == "no-store"
    assert response.json() == {"accepted_event_ids": ["c" * 32]}
    assert store.received[0:2] == ("a" * 32, "t" * 43)
    assert store.received[2][0]["run_id"] == "run-123"
    assert store.received[2][0]["model_calls_delta"] == 3
    assert "ticket_body" not in response.text

    simulated_publication = {
        **event,
        "event_id": "e" * 32,
        "event_type": "publish.simulated",
        "from_status": "approved",
        "to_status": "approved",
        "outcome": "simulated",
    }
    simulation_response = client.post(
        f"/api/v1/runners/{'a' * 32}/events",
        headers={"X-Runner-Token": "t" * 43},
        json={"events": [simulated_publication]},
    )
    assert simulation_response.status_code == 200
    assert store.received[2][0]["event_type"] == "publish.simulated"
    assert store.received[2][0]["outcome"] == "simulated"

    private_payloads = (
        ("ticket_body", "private-ticket-body", "private-ticket-body"),
        ("draft", "private-draft-text", "private-draft-text"),
        ("evidence", [{"excerpt": "private-evidence-text"}], "private-evidence-text"),
        ("ticket", {"body": "nested-private-ticket-text"}, "nested-private-ticket-text"),
    )
    rejected_payloads = []
    for field, value, _private_text in private_payloads:
        rejected_payloads.append(
            client.post(
                f"/api/v1/runners/{'a' * 32}/events",
                headers={"X-Runner-Token": "t" * 43},
                json={"events": [{**event, field: value}]},
            )
        )
    oversized = client.post(
        f"/api/v1/runners/{'a' * 32}/events",
        headers={"X-Runner-Token": "t" * 43},
        json={"events": [event] * 101},
    )

    assert all(response.status_code == 422 for response in rejected_payloads)
    assert all(
        private_text not in response.text
        for response, (_, _value, private_text) in zip(
            rejected_payloads, private_payloads, strict=True
        )
    )
    assert store.received[2][0]["event_type"] == "publish.simulated"
    assert oversized.status_code == 422


def test_runner_event_ingestion_rate_limit_returns_retry_after() -> None:
    app = create_control_plane_app()

    class StoreStub:
        def record_runner_events(self, _runner_id, _token, _events):
            raise RateLimitExceeded(73)

    app.dependency_overrides[get_control_plane_store] = lambda: StoreStub()
    client = TestClient(app)
    response = client.post(
        f"/api/v1/runners/{'a' * 32}/events",
        headers={"X-Runner-Token": "t" * 43},
        json={
            "events": [
                {
                    "sequence": 1,
                    "event_id": "c" * 32,
                    "run_id": "run-123",
                    "case_id": "SUP-1",
                    "event_type": "workflow.started",
                    "occurred_at": "2026-11-26T12:00:00+00:00",
                }
            ]
        },
    )

    assert response.status_code == 429
    assert response.headers["retry-after"] == "73"


@pytest.mark.parametrize("role", ["Builder", "Operator", "Approver", "Viewer"])
def test_persisted_non_admin_roles_can_read_workspace_but_cannot_administer_it(
    monkeypatch, persisted_workspace_for_role_api_tests, role: str
) -> None:
    monkeypatch.setenv("CONTROL_PLANE_ENVIRONMENT", "development")
    monkeypatch.setenv("CONTROL_PLANE_ALLOW_MANUAL_INVITES", "true")
    fixture = persisted_workspace_for_role_api_tests
    principal = fixture["members"][role]
    workspace_id = fixture["workspace_id"]
    store = fixture["store"]
    app = create_control_plane_app(store=store)
    app.dependency_overrides[current_principal] = lambda: principal
    client = TestClient(app)

    assert client.get(f"/api/v1/workspaces/{workspace_id}").status_code == 200
    assert client.get(f"/api/v1/workspaces/{workspace_id}/members").status_code == 200
    assert client.get(f"/api/v1/workspaces/{workspace_id}/runners").status_code == 200
    assert client.get(f"/api/v1/workspaces/{workspace_id}/invitations").status_code == 403
    assert client.get(f"/api/v1/workspaces/{workspace_id}/audit").status_code == 403
    assert client.get(f"/api/v1/workspaces/{workspace_id}/audit/storage").status_code == 403

    denied_responses = [
        client.post(
            f"/api/v1/workspaces/{workspace_id}/invitations",
            json={"email": f"new-{role.casefold()}@example.test", "role": "Builder"},
        ),
        client.patch(
            f"/api/v1/workspaces/{workspace_id}/members/{fixture['members']['Builder'].subject}",
            json={"role": "Viewer"},
        ),
        client.delete(
            f"/api/v1/workspaces/{workspace_id}/members/{fixture['members']['Builder'].subject}"
        ),
        client.delete(
            f"/api/v1/workspaces/{workspace_id}/invitations/{fixture['invitation_id']}"
        ),
        client.patch(
            f"/api/v1/workspaces/{workspace_id}/audit/retention",
            json={"retention_days": 90},
        ),
        client.post(
            f"/api/v1/workspaces/{workspace_id}/runners", json={"name": "Denied runner"}
        ),
        client.patch(
            f"/api/v1/workspaces/{workspace_id}/runners/{fixture['runner_id']}/app-url",
            json={"app_url": "https://support.example.test"},
        ),
        client.delete(
            f"/api/v1/workspaces/{workspace_id}/runners/{fixture['runner_id']}"
        ),
    ]

    assert [response.status_code for response in denied_responses] == [403] * 8


def test_runner_event_storage_report_is_workspace_scoped_and_payload_free(
    persisted_workspace_for_role_api_tests,
    request: pytest.FixtureRequest,
) -> None:
    fixture = persisted_workspace_for_role_api_tests
    store: PostgresControlPlaneStore = fixture["store"]
    workspace_id = str(fixture["workspace_id"])
    owner: Principal = fixture["owner"]
    runner_token = secrets.token_urlsafe(32)
    runner = store.create_runner_enrollment(
        workspace_id,
        owner,
        name="Audit report runner",
        token=runner_token,
    )
    store.record_runner_events(
        str(runner["id"]),
        runner_token,
        [
            {
                "sequence": 1,
                "event_id": "1" * 32,
                "run_id": "private-run-id",
                "case_id": "PRIVATE-TICKET-ID",
                "event_type": "workflow.started",
                "model_calls_delta": 4,
                "occurred_at": datetime.now(UTC).isoformat(),
            }
        ],
    )

    other_owner = Principal(subject="test-audit-other-owner", email="other@example.test")
    other_workspace = store.create_workspace(
        other_owner, name="Other audit workspace", slug=f"other-{uuid4().hex[:12]}"
    )
    with store._connect() as connection:
        connection.execute(
            """INSERT INTO cp_audit_events
               (id, workspace_id, actor_subject, event_type, target_type, target_id, occurred_at)
               VALUES (%s, %s, %s, %s, %s, %s, %s)""",
            (
                uuid4().hex,
                other_workspace["id"],
                store.audit_subject_reference(other_owner.subject),
                "isolation.sentinel",
                "test",
                "other-workspace",
                datetime.now(UTC),
            ),
        )

    def remove_other_workspace() -> None:
        with store._connect() as connection:
            connection.execute(
                "DELETE FROM cp_workspaces WHERE id=%s", (other_workspace["id"],)
            )

    request.addfinalizer(remove_other_workspace)
    other_token = secrets.token_urlsafe(32)
    other_runner = store.create_runner_enrollment(
        str(other_workspace["id"]),
        other_owner,
        name="Other runner",
        token=other_token,
    )
    store.record_runner_events(
        str(other_runner["id"]),
        other_token,
        [
            {
                "sequence": 1,
                "event_id": "2" * 32,
                "run_id": "other-run-id",
                "case_id": "OTHER-TICKET-ID",
                "event_type": "publish.succeeded",
                "occurred_at": datetime.now(UTC).isoformat(),
            }
        ],
    )

    app = create_control_plane_app(store=store)
    app.dependency_overrides[current_principal] = lambda: owner
    response = TestClient(app).get(
        f"/api/v1/workspaces/{workspace_id}/audit/storage"
    )

    assert response.status_code == 200, response.text
    audit_response = TestClient(app).get(f"/api/v1/workspaces/{workspace_id}/audit")
    assert audit_response.status_code == 200, audit_response.text
    runner_audit = next(
        item for item in audit_response.json() if item.get("source") == "runner"
    )
    assert runner_audit["model_calls_delta"] == 4
    report = response.json()
    assert report["scope"] == "workspace_audit_metadata"
    assert report["payloads_included"] is False
    assert report["retention_policy"] == "workspace_days"
    assert report["retention_days"] == 365
    assert report["row_count"] == 1
    assert report["control_plane"]["row_count"] > 0
    assert report["control_plane"]["by_event_type"]
    assert [item["event_type"] for item in report["by_event_type"]] == [
        "workflow.started"
    ]
    assert "isolation.sentinel" not in {
        item["event_type"] for item in report["control_plane"]["by_event_type"]
    }
    assert "PRIVATE-TICKET-ID" not in response.text
    assert "private-run-id" not in response.text
    assert "runner_id" not in report and "case_id" not in report


def test_runner_session_authorizes_manage_retention_policy_for_owner_and_blocks_non_admins(
    persisted_workspace_for_role_api_tests,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from cryptography.hazmat.primitives import serialization
    from cryptography.hazmat.primitives.asymmetric import rsa

    fixture = persisted_workspace_for_role_api_tests
    store: PostgresControlPlaneStore = fixture["store"]
    workspace_id = str(fixture["workspace_id"])
    runner_id = str(fixture["runner_id"])
    owner: Principal = fixture["owner"]
    members: dict[str, Principal] = fixture["members"]

    private_key = rsa.generate_private_key(public_exponent=65537, key_size=2048)
    pem = private_key.private_bytes(
        encoding=serialization.Encoding.PEM,
        format=serialization.PrivateFormat.PKCS8,
        encryption_algorithm=serialization.NoEncryption(),
    ).decode("ascii")
    monkeypatch.setenv(
        "CONTROL_PLANE_SESSION_ISSUER", "https://control.example.test/runner-sessions"
    )
    monkeypatch.setenv("CONTROL_PLANE_SESSION_SIGNING_PRIVATE_KEY_PEM", pem)
    monkeypatch.setenv("CONTROL_PLANE_SESSION_KEY_ID", "ret-key-1")
    config = SessionSigningConfig.from_env()

    app = create_control_plane_app(store=store)
    client = TestClient(app)

    exp = int(time()) + 600
    owner_with_exp = Principal(subject=owner.subject, email=owner.email, expires_at=exp)
    owner_grant = store.authorize_runner_session(workspace_id, runner_id, owner.subject)
    owner_tok, _ = issue_workspace_session(
        owner_with_exp,
        workspace_id=workspace_id,
        runner_id=runner_id,
        role=owner_grant.role,
        membership_generation=owner_grant.membership_generation,
        config=config,
    )
    owner_authz = client.post(
        "/api/v1/runner/session/authorize-action",
        headers={"Authorization": f"Bearer {owner_tok}"},
        json={"action": "manage_retention_policy"},
    )
    assert owner_authz.status_code == 200, owner_authz.text
    assert owner_authz.json() == {"authorized": True, "role": "Owner"}

    for role in ("Builder", "Operator", "Approver", "Viewer"):
        principal = members[role]
        principal_with_exp = Principal(
            subject=principal.subject, email=principal.email, expires_at=exp
        )
        grant = store.authorize_runner_session(workspace_id, runner_id, principal.subject)
        tok, _ = issue_workspace_session(
            principal_with_exp,
            workspace_id=workspace_id,
            runner_id=runner_id,
            role=grant.role,
            membership_generation=grant.membership_generation,
            config=config,
        )
        denied = client.post(
            "/api/v1/runner/session/authorize-action",
            headers={"Authorization": f"Bearer {tok}"},
            json={"action": "manage_retention_policy"},
        )
        assert denied.status_code == 403, f"Role {role} should be denied manage_retention_policy"
