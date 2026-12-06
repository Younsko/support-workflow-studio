from __future__ import annotations

import os
import secrets
from datetime import UTC, datetime, timedelta

import pytest
from app.control_plane.api import create_control_plane_app, current_principal
from app.control_plane.auth import Principal
from app.control_plane.store import PostgresControlPlaneStore
from fastapi.testclient import TestClient

TEST_AUDIT_HASH_KEY = b"control-plane-test-audit-key-32-bytes!!"


@pytest.fixture
def control_store() -> PostgresControlPlaneStore:
    dsn = os.getenv("POSTGRES_TEST_URL", "").strip()
    if not dsn:
        pytest.skip("Control-plane API security tests require POSTGRES_TEST_URL.")
    pytest.importorskip("psycopg")
    store = PostgresControlPlaneStore(dsn, audit_hash_key=TEST_AUDIT_HASH_KEY)
    with store._connect() as connection:
        connection.execute(
            "TRUNCATE TABLE cp_audit_events, cp_invitations, cp_memberships, cp_workspaces CASCADE"
        )
    return store


def _principal(subject: str, *, email: str | None = None) -> Principal:
    return Principal(subject=subject, email=email or f"{subject.split('|')[-1]}@example.test")


def _new_workspace(client: TestClient, name: str) -> str:
    response = client.post(
        "/api/v1/workspaces",
        json={"name": name, "slug": name.casefold().replace(" ", "-")},
    )
    assert response.status_code == 201, response.text
    return str(response.json()["id"])


def _add_member(
    store: PostgresControlPlaneStore,
    workspace_id: str,
    owner: Principal,
    member: Principal,
    role: str,
) -> None:
    now = datetime.now(UTC)
    token = secrets.token_urlsafe(32)
    invitation = store.create_invitation(
        workspace_id,
        owner,
        email=member.email,
        role=role,
        token=token,
        expires_at=now + timedelta(hours=2),
        now=now,
    )
    store.redeem_invitation(
        str(invitation["id"]), token, member, now=now + timedelta(seconds=1)
    )


@pytest.fixture
def authenticated_client(
    control_store: PostgresControlPlaneStore,
    monkeypatch: pytest.MonkeyPatch,
):
    monkeypatch.setenv("CONTROL_PLANE_ENVIRONMENT", "development")
    monkeypatch.setenv("CONTROL_PLANE_ALLOW_MANUAL_INVITES", "true")
    monkeypatch.setenv("CONTROL_PLANE_ALLOWED_ORIGINS", "")
    for name in (
        "CONTROL_PLANE_PUBLIC_URL",
        "CONTROL_PLANE_MAIL_FROM",
        "CONTROL_PLANE_SMTP_HOST",
        "CONTROL_PLANE_SMTP_USERNAME",
        "CONTROL_PLANE_SMTP_PASSWORD",
        "CONTROL_PLANE_SMTP_PORT",
    ):
        monkeypatch.setenv(name, "")
    state = {"principal": _principal("oidc|owner")}
    app = create_control_plane_app(control_store)
    app.dependency_overrides[current_principal] = lambda: state["principal"]
    with TestClient(app) as client:
        yield client, state


def test_workspace_routes_do_not_expose_another_tenant(
    control_store: PostgresControlPlaneStore,
    authenticated_client: tuple[TestClient, dict[str, Principal]],
) -> None:
    client, state = authenticated_client
    tenant_a_owner = state["principal"]
    tenant_a_id = _new_workspace(client, "Tenant A")

    tenant_b_owner = _principal("oidc|owner-b")
    state["principal"] = tenant_b_owner
    tenant_b_id = _new_workspace(client, "Tenant B")
    runner_response = client.post(
        f"/api/v1/workspaces/{tenant_b_id}/runners",
        json={"name": "Tenant B runner"},
    )
    assert runner_response.status_code == 201, runner_response.text
    invitation_token = secrets.token_urlsafe(32)
    now = datetime.now(UTC)
    invitation = control_store.create_invitation(
        tenant_b_id,
        tenant_b_owner,
        email="new-member@example.test",
        role="Viewer",
        token=invitation_token,
        expires_at=now + timedelta(hours=2),
        now=now,
    )

    state["principal"] = tenant_a_owner
    assert control_store.get_workspace(tenant_a_id, tenant_a_owner.subject) is not None
    runner_id = runner_response.json()["id"]
    routes = (
        ("GET", f"/api/v1/workspaces/{tenant_b_id}"),
        ("GET", f"/api/v1/workspaces/{tenant_b_id}/members"),
        ("GET", f"/api/v1/workspaces/{tenant_b_id}/invitations"),
        ("GET", f"/api/v1/workspaces/{tenant_b_id}/runners"),
        ("GET", f"/api/v1/workspaces/{tenant_b_id}/audit"),
        ("DELETE", f"/api/v1/workspaces/{tenant_b_id}/invitations/{invitation['id']}"),
        ("DELETE", f"/api/v1/workspaces/{tenant_b_id}/runners/{runner_id}"),
    )

    for method, path in routes:
        response = client.request(method, path)
        assert response.status_code == 404, f"{method} {path}: {response.status_code} {response.text}"


def test_viewer_cannot_manage_members_invitations_runners_or_audit(
    control_store: PostgresControlPlaneStore,
    authenticated_client: tuple[TestClient, dict[str, Principal]],
) -> None:
    client, state = authenticated_client
    owner = state["principal"]
    workspace_id = _new_workspace(client, "Support Team")

    viewer = _principal("oidc|viewer")
    target = _principal("oidc|builder")
    _add_member(control_store, workspace_id, owner, viewer, "Viewer")
    _add_member(control_store, workspace_id, owner, target, "Builder")

    invitation_token = secrets.token_urlsafe(32)
    now = datetime.now(UTC)
    invitation = control_store.create_invitation(
        workspace_id,
        owner,
        email="pending@example.test",
        role="Operator",
        token=invitation_token,
        expires_at=now + timedelta(hours=2),
        now=now,
    )
    state["principal"] = owner
    runner_response = client.post(
        f"/api/v1/workspaces/{workspace_id}/runners",
        json={"name": "Support runner"},
    )
    assert runner_response.status_code == 201, runner_response.text
    runner_id = runner_response.json()["id"]

    state["principal"] = viewer
    assert client.get(f"/api/v1/workspaces/{workspace_id}/runners").status_code == 200
    denied = (
        client.post(
            f"/api/v1/workspaces/{workspace_id}/invitations",
            json={"email": "another@example.test", "role": "Builder"},
        ),
        client.get(f"/api/v1/workspaces/{workspace_id}/invitations"),
        client.delete(
            f"/api/v1/workspaces/{workspace_id}/invitations/{invitation['id']}"
        ),
        client.patch(
            f"/api/v1/workspaces/{workspace_id}/members/{target.subject}",
            json={"role": "Operator"},
        ),
        client.delete(f"/api/v1/workspaces/{workspace_id}/members/{target.subject}"),
        client.get(f"/api/v1/workspaces/{workspace_id}/audit"),
        client.post(
            f"/api/v1/workspaces/{workspace_id}/runners",
            json={"name": "Unauthorized runner"},
        ),
        client.patch(
            f"/api/v1/workspaces/{workspace_id}/runners/{runner_id}/app-url",
            json={"app_url": "https://support.example.test"},
        ),
        client.delete(f"/api/v1/workspaces/{workspace_id}/runners/{runner_id}"),
    )
    assert [response.status_code for response in denied] == [403] * len(denied)


def test_admin_cannot_grant_or_remove_owner_or_admin_via_http(
    control_store: PostgresControlPlaneStore,
    authenticated_client: tuple[TestClient, dict[str, Principal]],
) -> None:
    client, state = authenticated_client
    owner = state["principal"]
    workspace_id = _new_workspace(client, "Admin policy")

    admin = _principal("oidc|admin")
    _add_member(control_store, workspace_id, owner, admin, "Admin")
    state["principal"] = admin

    invite_owner = client.post(
        f"/api/v1/workspaces/{workspace_id}/invitations",
        json={"email": "future-owner@example.test", "role": "Owner"},
    )
    promote_owner = client.patch(
        f"/api/v1/workspaces/{workspace_id}/members/{owner.subject}",
        json={"role": "Builder"},
    )
    remove_owner = client.delete(
        f"/api/v1/workspaces/{workspace_id}/members/{owner.subject}"
    )

    assert invite_owner.status_code == 403
    assert promote_owner.status_code == 403
    assert remove_owner.status_code == 403

    allowed_builder_invite = client.post(
        f"/api/v1/workspaces/{workspace_id}/invitations",
        json={"email": "builder@example.test", "role": "Builder"},
    )
    assert allowed_builder_invite.status_code == 201, allowed_builder_invite.text


def test_cross_tenant_mutations_and_runner_handoff_or_action_mismatches_fail_closed(
    control_store: PostgresControlPlaneStore,
    authenticated_client: tuple[TestClient, dict[str, Principal]],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from app.control_plane.store import RunnerHandoffInvalid
    from cryptography.hazmat.primitives import serialization
    from cryptography.hazmat.primitives.asymmetric import rsa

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
    monkeypatch.setenv("CONTROL_PLANE_SESSION_KEY_ID", "sec-key-1")

    client, state = authenticated_client
    tenant_a_owner = state["principal"]
    tenant_a_id = _new_workspace(client, "Tenant Isolation A")
    runner_a = client.post(
        f"/api/v1/workspaces/{tenant_a_id}/runners",
        json={"name": "Tenant A runner"},
    ).json()

    tenant_b_owner = _principal("oidc|isolation-b")
    state["principal"] = tenant_b_owner
    tenant_b_id = _new_workspace(client, "Tenant Isolation B")
    runner_b = client.post(
        f"/api/v1/workspaces/{tenant_b_id}/runners",
        json={"name": "Tenant B runner"},
    ).json()
    member_b = _principal("oidc|isolation-member-b")
    _add_member(control_store, tenant_b_id, tenant_b_owner, member_b, "Viewer")

    # Tenant A owner attempts PATCH and POST mutations on Tenant B -> all 404
    now = datetime.now(UTC)
    owner_with_exp = Principal(
        subject=tenant_a_owner.subject,
        email=tenant_a_owner.email,
        expires_at=int((now + timedelta(minutes=10)).timestamp()),
    )
    state["principal"] = owner_with_exp
    mutations = (
        ("PATCH", f"/api/v1/workspaces/{tenant_b_id}/members/{member_b.subject}", {"role": "Builder"}),
        ("PATCH", f"/api/v1/workspaces/{tenant_b_id}/runners/{runner_b['id']}/app-url", {"app_url": "https://b.example.test"}),
        ("PATCH", f"/api/v1/workspaces/{tenant_b_id}/audit/retention", {"retention_days": 90}),
        ("POST", f"/api/v1/workspaces/{tenant_b_id}/runners", {"name": "Rogue runner"}),
        ("POST", f"/api/v1/workspaces/{tenant_b_id}/runners/{runner_b['id']}/credential/rotate", None),
        ("POST", f"/api/v1/workspaces/{tenant_b_id}/runners/{runner_b['id']}/session", None),
        ("POST", f"/api/v1/workspaces/{tenant_b_id}/runners/{runner_b['id']}/handoff", None),
        (
            "POST",
            f"/api/v1/workspaces/{tenant_b_id}/runners/{runner_b['id']}/review-relay/requests",
            {
                "device_id": "10000000-0000-4000-8000-000000000001",
                "run_id": "run-1",
                "approval_version": 0,
                "source_snapshot_hash": "a" * 64,
                "request_id": "b" * 32,
                "expires_at": (datetime.now(UTC) + timedelta(seconds=60)).isoformat(timespec="milliseconds").replace("+00:00", "Z"),
                "signature": "A" * 86,
            },
        ),
    )
    for method, path, payload in mutations:
        resp = client.request(method, path, json=payload)
        assert resp.status_code == 404, f"{method} {path}: {resp.status_code} {resp.text}"

    # Cross-workspace / cross-runner handoff redemption fails closed (RunnerHandoffInvalid -> 401)
    handoff_code = secrets.token_urlsafe(32)
    control_store.create_runner_session_handoff(
        tenant_a_id, str(runner_a["id"]), owner_with_exp, code=handoff_code, now=now
    )
    with pytest.raises(RunnerHandoffInvalid):
        control_store.redeem_runner_session_handoff(
            handoff_code, workspace_id=tenant_b_id, runner_id=str(runner_a["id"]), now=now
        )
    with pytest.raises(RunnerHandoffInvalid):
        control_store.redeem_runner_session_handoff(
            handoff_code, workspace_id=tenant_a_id, runner_id=str(runner_b["id"]), now=now
        )
    redeem_http = client.post(
        "/api/v1/runner/session/redeem",
        json={
            "code": handoff_code,
            "workspace_id": tenant_b_id,
            "runner_id": str(runner_b["id"]),
        },
    )
    assert redeem_http.status_code == 401

    # authorize_runner_action rejects cross-workspace/cross-runner mismatch (WorkspaceNotFound)
    from app.control_plane.store import WorkspaceNotFound

    grant_a = control_store.authorize_runner_session(
        tenant_a_id, str(runner_a["id"]), tenant_a_owner.subject, now=now
    )
    with pytest.raises(WorkspaceNotFound):
        control_store.authorize_runner_action(
            tenant_b_id,
            str(runner_a["id"]),
            tenant_a_owner.subject,
            "read_support_data",
            membership_generation=grant_a.membership_generation,
            now=now,
        )
    with pytest.raises(WorkspaceNotFound):
        control_store.authorize_runner_action(
            tenant_a_id,
            str(runner_b["id"]),
            tenant_a_owner.subject,
            "read_support_data",
            membership_generation=grant_a.membership_generation,
            now=now,
        )
