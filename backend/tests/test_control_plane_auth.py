from __future__ import annotations

from datetime import UTC, datetime, timedelta
from types import SimpleNamespace

import pytest
from app.control_plane.auth import (
    AuthenticationError,
    OIDCConfig,
    Principal,
    verify_access_token,
    verify_id_token,
)


def test_oidc_configuration_preserves_exact_issuer_identifier(monkeypatch) -> None:
    monkeypatch.setenv("CONTROL_PLANE_OIDC_ISSUER", "https://identity.example.test/")
    monkeypatch.setenv("CONTROL_PLANE_OIDC_AUDIENCE", "support-workflow-api")
    monkeypatch.setenv(
        "CONTROL_PLANE_OIDC_JWKS_URI",
        "https://identity.example.test/.well-known/jwks.json",
    )

    config = OIDCConfig.from_env()

    assert config.issuer == "https://identity.example.test/"


@pytest.mark.parametrize(
    "issuer",
    [
        "https://identity.example.test/?tenant=x",
        "https://identity.example.test/#fragment",
        "https://@identity.example.test",
        "https://identity.example.test:99999",
        "https://identity.example.test:invalid",
        "https://[invalid]/",
    ],
)
def test_oidc_configuration_rejects_malformed_issuer_urls(monkeypatch, issuer: str) -> None:
    monkeypatch.setenv("CONTROL_PLANE_OIDC_ISSUER", issuer)
    monkeypatch.setenv("CONTROL_PLANE_OIDC_AUDIENCE", "support-workflow-api")
    monkeypatch.setenv(
        "CONTROL_PLANE_OIDC_JWKS_URI",
        "https://identity.example.test/.well-known/jwks.json",
    )

    with pytest.raises(RuntimeError, match="issuer must be .*HTTPS URL"):
        OIDCConfig.from_env()


@pytest.fixture
def signing_material():
    jwt = pytest.importorskip("jwt")
    rsa = pytest.importorskip("cryptography.hazmat.primitives.asymmetric.rsa")
    key = rsa.generate_private_key(public_exponent=65537, key_size=2048)
    now = datetime.now(UTC)
    claims = {
        "iss": "https://identity.example.test/",
        "aud": "support-workflow-api",
        "sub": "provider|user-123",
        "email": "Reviewer@example.test",
        "email_verified": True,
        "iat": int(now.timestamp()),
        "exp": int((now + timedelta(minutes=5)).timestamp()),
    }
    token = jwt.encode(claims, key, algorithm="RS256", headers={"kid": "test-key"})
    resolver = SimpleNamespace(
        get_signing_key_from_jwt=lambda _: SimpleNamespace(key=key.public_key())
    )
    config = OIDCConfig(
        issuer="https://identity.example.test/",
        audience="support-workflow-api",
        jwks_uri="https://identity.example.test/.well-known/jwks.json",
    )
    return jwt, key, claims, token, resolver, config


def test_oidc_verifier_accepts_signed_token_with_exact_issuer_audience_and_verified_email(
    signing_material,
) -> None:
    _, _, _, token, resolver, config = signing_material

    principal = verify_access_token(token, config, jwks_client=resolver)

    assert principal == Principal(
        subject="provider|user-123",
        email="reviewer@example.test",
        expires_at=signing_material[2]["exp"],
    )


@pytest.mark.parametrize(
    "claim_updates",
    [
        {"aud": "another-service"},
        {"iss": "https://other.example.test"},
        {"email_verified": False},
        {"email": "not-an-email"},
    ],
)
def test_oidc_verifier_rejects_wrong_audience_issuer_or_unverified_identity(
    signing_material, claim_updates: dict[str, object]
) -> None:
    jwt, key, claims, _, resolver, config = signing_material
    token = jwt.encode(
        {**claims, **claim_updates}, key, algorithm="RS256", headers={"kid": "test-key"}
    )

    with pytest.raises(AuthenticationError):
        verify_access_token(token, config, jwks_client=resolver)


def test_oidc_verifier_rejects_expired_token(signing_material) -> None:
    jwt, key, claims, _, resolver, config = signing_material
    expired = jwt.encode(
        {**claims, "exp": int((datetime.now(UTC) - timedelta(minutes=2)).timestamp())},
        key,
        algorithm="RS256",
        headers={"kid": "test-key"},
    )

    with pytest.raises(AuthenticationError):
        verify_access_token(expired, config, jwks_client=resolver)


def test_oidc_verifier_rejects_tokens_with_unapproved_algorithm(
    signing_material,
) -> None:
    jwt, key, claims, _, resolver, config = signing_material
    token = jwt.encode(claims, key, algorithm="RS384", headers={"kid": "test-key"})

    with pytest.raises(AuthenticationError):
        verify_access_token(token, config, jwks_client=resolver)


def test_oidc_id_token_verifier_binds_client_and_nonce(signing_material) -> None:
    jwt, key, claims, _, resolver, config = signing_material
    now = int(datetime.now(UTC).timestamp())
    id_claims = {
        "iss": config.issuer,
        "aud": "support-browser-client",
        "sub": claims["sub"],
        "iat": now,
        "exp": now + 300,
        "nonce": "N" * 43,
    }
    token = jwt.encode(id_claims, key, algorithm="RS256", headers={"kid": "test-key"})

    assert verify_id_token(
        token,
        config,
        client_id="support-browser-client",
        expected_nonce="N" * 43,
        jwks_client=resolver,
    ) == (claims["sub"], now + 300)

    with pytest.raises(AuthenticationError):
        verify_id_token(
            token,
            config,
            client_id="another-browser-client",
            expected_nonce="N" * 43,
            jwks_client=resolver,
        )
    with pytest.raises(AuthenticationError):
        verify_id_token(
            token,
            config,
            client_id="support-browser-client",
            expected_nonce="X" * 43,
            jwks_client=resolver,
        )


def test_oidc_id_token_verifier_rejects_wrong_authorized_party(signing_material) -> None:
    jwt, key, claims, _, resolver, config = signing_material
    now = int(datetime.now(UTC).timestamp())
    token = jwt.encode(
        {
            "iss": config.issuer,
            "aud": ["support-browser-client", "another-client"],
            "azp": "another-client",
            "sub": claims["sub"],
            "iat": now,
            "exp": now + 300,
            "nonce": "N" * 43,
        },
        key,
        algorithm="RS256",
        headers={"kid": "test-key"},
    )

    with pytest.raises(AuthenticationError):
        verify_id_token(
            token,
            config,
            client_id="support-browser-client",
            expected_nonce="N" * 43,
            jwks_client=resolver,
        )
