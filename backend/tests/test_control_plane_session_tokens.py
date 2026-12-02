from __future__ import annotations

import base64
import json
from time import time
from types import SimpleNamespace

import pytest
from app.control_plane.auth import Principal
from app.control_plane.session_tokens import (
    SESSION_TTL_SECONDS,
    SessionSigningConfig,
    SessionTokenConfigurationError,
    SessionTokenInvalid,
    _session_signing_private_key_pem,
    _validate_session_lifetime,
    issue_workspace_session,
    verify_workspace_session,
    verify_workspace_session_with_signing_config,
)


def _base64url_integer(value: int) -> str:
    raw = value.to_bytes((value.bit_length() + 7) // 8, "big")
    return base64.urlsafe_b64encode(raw).rstrip(b"=").decode("ascii")


def test_session_signing_key_can_come_from_bounded_secret_file(
    monkeypatch, tmp_path
) -> None:
    secret_file = tmp_path / "runner-session-signing-key.pem"
    secret_file.write_text("\nprivate key material\n", encoding="utf-8")
    monkeypatch.setenv("CONTROL_PLANE_SESSION_SIGNING_PRIVATE_KEY_PEM", "")
    monkeypatch.setenv(
        "CONTROL_PLANE_SESSION_SIGNING_PRIVATE_KEY_PEM_FILE", str(secret_file)
    )

    assert _session_signing_private_key_pem() == "private key material"


def test_session_signing_key_rejects_conflicting_secret_sources(monkeypatch, tmp_path) -> None:
    secret_file = tmp_path / "runner-session-signing-key.pem"
    secret_file.write_text("private key material", encoding="utf-8")
    monkeypatch.setenv("CONTROL_PLANE_SESSION_SIGNING_PRIVATE_KEY_PEM", "inline secret")
    monkeypatch.setenv(
        "CONTROL_PLANE_SESSION_SIGNING_PRIVATE_KEY_PEM_FILE", str(secret_file)
    )

    with pytest.raises(SessionTokenConfigurationError, match="source is invalid") as error:
        _session_signing_private_key_pem()
    assert "inline secret" not in str(error.value)
    assert str(secret_file) not in str(error.value)


def test_session_signing_key_rejects_unreadable_secret_file_without_disclosing_path(
    monkeypatch, tmp_path
) -> None:
    secret_file = tmp_path / "missing-signing-key.pem"
    monkeypatch.setenv("CONTROL_PLANE_SESSION_SIGNING_PRIVATE_KEY_PEM", "")
    monkeypatch.setenv(
        "CONTROL_PLANE_SESSION_SIGNING_PRIVATE_KEY_PEM_FILE", str(secret_file)
    )

    with pytest.raises(SessionTokenConfigurationError, match="source is invalid") as error:
        _session_signing_private_key_pem()
    assert str(secret_file) not in str(error.value)


@pytest.mark.parametrize(
    "lifetime",
    [1, 45, SESSION_TTL_SECONDS],
)
def test_runner_session_lifetime_accepts_only_short_valid_windows(lifetime: int) -> None:
    _validate_session_lifetime({"iat": 1_000, "exp": 1_000 + lifetime})


@pytest.mark.parametrize(
    "claims",
    [
        {"iat": 1_000, "exp": 1_000 + SESSION_TTL_SECONDS + 1},
        {"iat": 1_000, "exp": 1_000},
        {"iat": True, "exp": 1_001},
        {"iat": 1_000, "exp": False},
        {"iat": "1000", "exp": 1_001},
    ],
)
def test_runner_session_lifetime_rejects_invalid_or_overlong_claims(
    claims: dict[str, object],
) -> None:
    with pytest.raises(SessionTokenInvalid, match="lifetime"):
        _validate_session_lifetime(claims)


@pytest.fixture
def session_material(monkeypatch):
    jwt = pytest.importorskip("jwt")
    rsa = pytest.importorskip("cryptography.hazmat.primitives.asymmetric.rsa")
    serialization = pytest.importorskip("cryptography.hazmat.primitives.serialization")
    from cryptography.hazmat.primitives.serialization import NoEncryption

    key = rsa.generate_private_key(public_exponent=65537, key_size=2048)
    pem = key.private_bytes(
        encoding=serialization.Encoding.PEM,
        format=serialization.PrivateFormat.PKCS8,
        encryption_algorithm=NoEncryption(),
    ).decode("utf-8")
    monkeypatch.setenv("CONTROL_PLANE_SESSION_ISSUER", "https://control.example.test")
    monkeypatch.setenv("CONTROL_PLANE_SESSION_KEY_ID", "active-key")
    monkeypatch.setenv("CONTROL_PLANE_SESSION_SIGNING_PRIVATE_KEY_PEM", pem)
    monkeypatch.setenv("CONTROL_PLANE_SESSION_PREVIOUS_PUBLIC_KEYS_JSON", "[]")
    return jwt, key, SessionSigningConfig.from_env()


def test_workspace_session_is_short_lived_and_bound_to_workspace_and_runner(
    session_material,
) -> None:
    _, key, config = session_material
    now = int(time())
    principal = Principal(
        "idp|approver", "approver@example.test", expires_at=now + 600
    )
    token, expires_at = issue_workspace_session(
        principal,
        workspace_id="b" * 32,
        runner_id="a" * 32,
        role="Approver",
        membership_generation="2a0a4c5f-8d6b-4fb3-9a55-04f23ac51f18",
        config=config,
        now=now,
    )
    resolver = SimpleNamespace(
        get_signing_key_from_jwt=lambda _: SimpleNamespace(key=key.public_key())
    )

    claims = verify_workspace_session(
        token,
        issuer=config.issuer,
        jwks_uri="https://control.example.test/.well-known/runner-session-jwks.json",
        audience="a" * 32,
        workspace_id="b" * 32,
        runner_id="a" * 32,
        jwks_client=resolver,
    )

    assert claims["sub"] == principal.subject
    assert claims["role"] == "Approver"
    assert claims["membership_generation"] == "2a0a4c5f-8d6b-4fb3-9a55-04f23ac51f18"
    assert claims["exp"] == expires_at
    assert claims["exp"] - claims["iat"] == 180
    assert claims["jti"]
    locally_verified = verify_workspace_session_with_signing_config(
        token, config=config
    )
    assert locally_verified["sub"] == principal.subject
    with pytest.raises(SessionTokenInvalid):
        verify_workspace_session_with_signing_config(
            token,
            config=config,
            audience="d" * 32,
        )
    with pytest.raises(SessionTokenInvalid):
        verify_workspace_session(
            token,
            issuer=config.issuer,
            jwks_uri="https://control.example.test/.well-known/runner-session-jwks.json",
            audience="a" * 32,
            workspace_id="c" * 32,
            runner_id="a" * 32,
            jwks_client=resolver,
        )
    with pytest.raises(SessionTokenInvalid):
        verify_workspace_session(
            token,
            issuer=config.issuer,
            jwks_uri="https://control.example.test/.well-known/runner-session-jwks.json",
            audience="d" * 32,
            workspace_id="b" * 32,
            runner_id="a" * 32,
            jwks_client=resolver,
        )


def test_workspace_session_expiry_cannot_outlive_identity_token(session_material) -> None:
    _, _, config = session_material
    now = int(time())
    token, expires_at = issue_workspace_session(
        Principal("idp|operator", "operator@example.test", expires_at=now + 45),
        workspace_id="b" * 32,
        runner_id="a" * 32,
        role="Operator",
        membership_generation="2a0a4c5f-8d6b-4fb3-9a55-04f23ac51f18",
        config=config,
        now=now,
    )
    assert token
    assert expires_at == now + 45


def test_previous_public_key_overlap_is_supported_and_private_keys_are_rejected(
    monkeypatch, session_material
) -> None:
    _, _, _ = session_material
    rsa = pytest.importorskip("cryptography.hazmat.primitives.asymmetric.rsa")
    previous = rsa.generate_private_key(public_exponent=65537, key_size=2048)
    numbers = previous.public_key().public_numbers()
    old_jwk = {
        "kty": "RSA",
        "use": "sig",
        "alg": "RS256",
        "kid": "previous-key",
        "n": _base64url_integer(numbers.n),
        "e": _base64url_integer(numbers.e),
    }
    monkeypatch.setenv(
        "CONTROL_PLANE_SESSION_PREVIOUS_PUBLIC_KEYS_JSON", json.dumps([old_jwk])
    )

    rotated = SessionSigningConfig.from_env()

    assert [key["kid"] for key in rotated.public_jwks] == ["active-key", "previous-key"]
    assert all("d" not in key for key in rotated.public_jwks)
    monkeypatch.setenv(
        "CONTROL_PLANE_SESSION_PREVIOUS_PUBLIC_KEYS_JSON",
        json.dumps([{**old_jwk, "d": "must-not-be-public"}]),
    )
    with pytest.raises(SessionTokenConfigurationError):
        SessionSigningConfig.from_env()


def test_workspace_session_requires_identity_expiry(session_material) -> None:
    _, _, config = session_material
    now = int(time())
    with pytest.raises(SessionTokenInvalid):
        issue_workspace_session(
            Principal("idp|operator", "operator@example.test"),
            workspace_id="b" * 32,
            runner_id="a" * 32,
            role="Operator",
            membership_generation="2a0a4c5f-8d6b-4fb3-9a55-04f23ac51f18",
            config=config,
            now=now,
        )
