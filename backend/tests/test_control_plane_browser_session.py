from __future__ import annotations

# ruff: noqa: B008
from datetime import UTC, datetime, timedelta

import pytest
from app.control_plane import api as control_api
from app.control_plane import auth
from app.control_plane.api import create_control_plane_app
from app.control_plane.auth import CONTROL_PLANE_SESSION_COOKIE, Principal
from fastapi import Depends
from fastapi.testclient import TestClient


@pytest.fixture
def verified_identity(monkeypatch):
    monkeypatch.setenv("CONTROL_PLANE_OIDC_ISSUER", "https://identity.example.test/")
    monkeypatch.setenv("CONTROL_PLANE_OIDC_AUDIENCE", "support-workflow-api")
    monkeypatch.setenv(
        "CONTROL_PLANE_OIDC_JWKS_URI", "https://identity.example.test/.well-known/jwks.json"
    )
    monkeypatch.setenv("CONTROL_PLANE_OIDC_CLIENT_ID", "support-browser-client")
    monkeypatch.setenv(
        "CONTROL_PLANE_OIDC_REDIRECT_URI", "https://control.example.test/control-plane.html"
    )
    monkeypatch.setenv("CONTROL_PLANE_ALLOWED_ORIGINS", "https://control.example.test")
    principal = Principal(
        subject="provider|reviewer-1",
        email="reviewer@example.test",
        expires_at=int((datetime.now(UTC) + timedelta(minutes=5)).timestamp()),
    )
    monkeypatch.setattr(control_api, "verify_access_token", lambda token, config: principal)
    monkeypatch.setattr(auth, "verify_access_token", lambda token, config: principal)
    monkeypatch.setattr(
        control_api,
        "verify_id_token",
        lambda token, config, *, client_id, expected_nonce: (principal.subject, principal.expires_at),
    )
    return principal


def install_oidc_response(monkeypatch, *, id_expiry=None, discovery_updates=None):
    class FakeResponse:
        def __init__(self, body):
            self.body = body
            self.is_success = True

        def json(self):
            return self.body

    class FakeAsyncClient:
        def __init__(self, **kwargs):
            assert kwargs["trust_env"] is False
            assert kwargs["follow_redirects"] is False

        async def __aenter__(self):
            return self

        async def __aexit__(self, *_args):
            return None

        async def get(self, url):
            assert url == "https://identity.example.test/.well-known/openid-configuration"
            return FakeResponse({
                "issuer": "https://identity.example.test/",
                "token_endpoint": "https://identity.example.test/oauth/token",
                "jwks_uri": "https://identity.example.test/.well-known/jwks.json",
                **(discovery_updates or {}),
            })

        async def post(self, url, *, data, headers):
            assert url == "https://identity.example.test/oauth/token"
            assert data["redirect_uri"] == "https://control.example.test/control-plane.html"
            assert data["code_verifier"].startswith("A")
            assert headers["Content-Type"] == "application/x-www-form-urlencoded"
            return FakeResponse({"access_token": "server-only-access-token", "id_token": "server-only-id-token"})

    monkeypatch.setattr(control_api.httpx, "AsyncClient", FakeAsyncClient)
    if id_expiry is not None:
        principal = Principal(
            subject="provider|reviewer-1",
            email="reviewer@example.test",
            expires_at=id_expiry,
        )
        monkeypatch.setattr(
            control_api,
            "verify_id_token",
            lambda token, config, *, client_id, expected_nonce: (principal.subject, id_expiry),
        )


def test_browser_callback_exchanges_code_server_side_and_sets_secure_http_only_cookie(
    monkeypatch, verified_identity,
):
    install_oidc_response(monkeypatch)
    client = TestClient(create_control_plane_app(), base_url="https://control.example.test")

    response = client.post(
        "/api/v1/auth/callback",
        headers={"Origin": "https://control.example.test"},
        json={"code": "authorization-code-value", "code_verifier": "A" * 48, "nonce": "B" * 43},
    )

    assert response.status_code == 200, response.text
    assert response.json() == {"authenticated": True}
    cookie = response.headers["set-cookie"]
    assert f"{CONTROL_PLANE_SESSION_COOKIE}=server-only-access-token" in cookie
    assert "HttpOnly" in cookie
    assert "Secure" in cookie
    assert "SameSite=strict" in cookie
    assert "Path=/" in cookie
    max_age = next(int(part.removeprefix("Max-Age=")) for part in cookie.split("; ") if part.startswith("Max-Age="))
    assert 30 < max_age <= 300
    assert response.headers["cache-control"] == "no-store"
    session = client.get("/api/v1/auth/session")
    assert session.json() == {
        "authenticated": True,
        "subject": verified_identity.subject,
        "email": verified_identity.email,
    }
    assert session.headers["cache-control"] == "no-store"

    logout = client.post("/api/v1/auth/logout", headers={"Origin": "https://control.example.test"})

    assert logout.status_code == 204
    assert f"{CONTROL_PLANE_SESSION_COOKIE}=\"\"" in logout.headers["set-cookie"]
    assert "Max-Age=0" in logout.headers["set-cookie"]


@pytest.mark.parametrize("origin", [None, "https://attacker.example.test"])
def test_cookie_authenticated_unsafe_methods_reject_missing_or_cross_origin(origin, verified_identity):
    app = create_control_plane_app()

    @app.post("/test/cookie-write")
    def protected_write(principal: Principal = Depends(auth.current_principal)):
        return {"subject": principal.subject}

    client = TestClient(app, base_url="https://control.example.test")
    client.cookies.set(CONTROL_PLANE_SESSION_COOKIE, "signed-provider-access-token-value")
    headers = {} if origin is None else {"Origin": origin}

    response = client.post("/test/cookie-write", headers=headers)

    assert response.status_code == 403


def test_cookie_authenticated_unsafe_method_accepts_exact_same_origin(verified_identity):
    app = create_control_plane_app()

    @app.post("/test/cookie-write")
    def protected_write(principal: Principal = Depends(auth.current_principal)):
        return {"subject": principal.subject}

    client = TestClient(app, base_url="https://control.example.test")
    client.cookies.set(CONTROL_PLANE_SESSION_COOKIE, "signed-provider-access-token-value")

    response = client.post(
        "/test/cookie-write", headers={"Origin": "https://control.example.test"}
    )

    assert response.status_code == 200
    assert response.json() == {"subject": verified_identity.subject}


def test_cookie_origin_uses_configured_public_origin_behind_proxy(monkeypatch, verified_identity):
    monkeypatch.setenv("CONTROL_PLANE_ALLOWED_ORIGINS", "https://UI.example.test:443/")
    app = create_control_plane_app()

    @app.post("/test/cookie-write")
    def protected_write(principal: Principal = Depends(auth.current_principal)):
        return {"subject": principal.subject}

    client = TestClient(app, base_url="https://internal-control-plane")
    client.cookies.set(CONTROL_PLANE_SESSION_COOKIE, "signed-provider-access-token-value")

    response = client.post(
        "/test/cookie-write", headers={"Origin": "https://ui.example.test"}
    )

    assert response.status_code == 200
    assert response.json() == {"subject": verified_identity.subject}


def test_browser_callback_rejects_cross_origin(verified_identity):
    client = TestClient(create_control_plane_app(), base_url="https://control.example.test")

    response = client.post(
        "/api/v1/auth/callback",
        headers={"Origin": "https://attacker.example.test"},
        json={"code": "authorization-code-value", "code_verifier": "A" * 48, "nonce": "B" * 43},
    )

    assert response.status_code == 403
    assert CONTROL_PLANE_SESSION_COOKIE not in response.headers.get("set-cookie", "")


def test_browser_callback_rejects_token_near_expiry(monkeypatch, verified_identity):
    near_expiry = Principal(
        subject=verified_identity.subject,
        email=verified_identity.email,
        expires_at=int((datetime.now(UTC) + timedelta(seconds=10)).timestamp()),
    )
    monkeypatch.setattr(control_api, "verify_access_token", lambda token, config: near_expiry)
    install_oidc_response(monkeypatch, id_expiry=near_expiry.expires_at)
    client = TestClient(create_control_plane_app(), base_url="https://control.example.test")

    response = client.post(
        "/api/v1/auth/callback",
        headers={"Origin": "https://control.example.test"},
        json={"code": "authorization-code-value", "code_verifier": "A" * 48, "nonce": "B" * 43},
    )

    assert response.status_code == 401
    assert CONTROL_PLANE_SESSION_COOKIE not in response.headers.get("set-cookie", "")


@pytest.mark.parametrize(
    "discovery_updates",
    [
        {"issuer": "https://attacker.example.test/"},
        {"jwks_uri": "https://attacker.example.test/keys"},
        {"token_endpoint": "http://identity.example.test/oauth/token"},
    ],
)
def test_browser_callback_rejects_untrusted_or_inconsistent_provider_metadata(
    monkeypatch, verified_identity, discovery_updates
):
    install_oidc_response(monkeypatch, discovery_updates=discovery_updates)
    client = TestClient(create_control_plane_app(), base_url="https://control.example.test")

    response = client.post(
        "/api/v1/auth/callback",
        headers={"Origin": "https://control.example.test"},
        json={"code": "authorization-code-value", "code_verifier": "A" * 48, "nonce": "B" * 43},
    )

    assert response.status_code == 503
    assert CONTROL_PLANE_SESSION_COOKIE not in response.headers.get("set-cookie", "")


def test_browser_callback_rejects_access_and_id_tokens_for_different_subjects(
    monkeypatch, verified_identity
):
    install_oidc_response(monkeypatch)
    monkeypatch.setattr(
        control_api,
        "verify_id_token",
        lambda token, config, *, client_id, expected_nonce: ("provider|different-user", verified_identity.expires_at),
    )
    client = TestClient(create_control_plane_app(), base_url="https://control.example.test")

    response = client.post(
        "/api/v1/auth/callback",
        headers={"Origin": "https://control.example.test"},
        json={"code": "authorization-code-value", "code_verifier": "A" * 48, "nonce": "B" * 43},
    )

    assert response.status_code == 401
    assert CONTROL_PLANE_SESSION_COOKIE not in response.headers.get("set-cookie", "")


def test_browser_callback_rejects_plain_http_for_non_loopback_host(verified_identity):
    client = TestClient(create_control_plane_app(), base_url="http://control.example.test")

    response = client.post(
        "/api/v1/auth/callback",
        headers={"Origin": "http://control.example.test"},
        json={"code": "authorization-code-value", "code_verifier": "A" * 48, "nonce": "B" * 43},
    )

    assert response.status_code == 403
    assert CONTROL_PLANE_SESSION_COOKIE not in response.headers.get("set-cookie", "")
