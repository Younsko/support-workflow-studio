"""OIDC access-token validation for the metadata-only control plane."""

# FastAPI dependency calls in defaults are its standard injection syntax.
# ruff: noqa: B008

from __future__ import annotations

import hmac
import ipaddress
import os
import re
from dataclasses import dataclass
from functools import lru_cache
from typing import Any
from urllib.parse import urlsplit

from fastapi import Depends, HTTPException, Request
from fastapi.security import HTTPAuthorizationCredentials, HTTPBearer


class AuthenticationError(ValueError):
    """The supplied token is invalid or does not identify a verified user."""


class AuthenticationUnavailable(RuntimeError):
    """The configured identity provider could not be reached to verify a token."""


@dataclass(frozen=True, slots=True)
class OIDCConfig:
    issuer: str
    audience: str
    jwks_uri: str

    @classmethod
    def from_env(cls) -> OIDCConfig:
        # OIDC issuer identifiers are exact strings; a trailing slash can be
        # significant and must match the token's `iss` claim byte-for-byte.
        issuer = os.getenv("CONTROL_PLANE_OIDC_ISSUER", "").strip()
        audience = os.getenv("CONTROL_PLANE_OIDC_AUDIENCE", "").strip()
        jwks_uri = os.getenv("CONTROL_PLANE_OIDC_JWKS_URI", "").strip()
        if not issuer or not audience or not jwks_uri:
            raise RuntimeError(
                "The control-plane OIDC issuer, audience, and JWKS URI must be configured."
            )
        for value, label in ((issuer, "issuer"), (jwks_uri, "JWKS URI")):
            try:
                parsed = urlsplit(value)
                port = parsed.port
            except ValueError as exc:
                raise RuntimeError(
                    f"The control-plane OIDC {label} must be a clean HTTPS URL without credentials."
                ) from exc
            if (
                parsed.scheme != "https"
                or not parsed.hostname
                or parsed.username is not None
                or parsed.password is not None
                or (port is not None and not 1 <= port <= 65535)
                or parsed.query
                or parsed.fragment
            ):
                raise RuntimeError(
                    f"The control-plane OIDC {label} must be an HTTPS URL without credentials."
                )
        if len(audience) > 256:
            raise RuntimeError("The control-plane OIDC audience is too long.")
        return cls(issuer=issuer, audience=audience, jwks_uri=jwks_uri)


@dataclass(frozen=True, slots=True)
class Principal:
    subject: str
    email: str
    expires_at: int | None = None


@lru_cache(maxsize=4)
def _jwks_client(uri: str) -> Any:
    try:
        import jwt
    except ImportError as exc:
        raise RuntimeError(
            "OIDC validation requires the optional 'control-plane' package extra."
        ) from exc
    return jwt.PyJWKClient(uri, cache_jwk_set=True, lifespan=300, timeout=5)


def verify_access_token(
    token: str,
    config: OIDCConfig,
    *,
    jwks_client: Any | None = None,
) -> Principal:
    if not token or len(token) > 16_384:
        raise AuthenticationError("Bearer token is invalid.")
    try:
        import jwt
    except ImportError as exc:
        raise RuntimeError(
            "OIDC validation requires the optional 'control-plane' package extra."
        ) from exc
    client = jwks_client or _jwks_client(config.jwks_uri)
    try:
        signing_key = client.get_signing_key_from_jwt(token)
        claims = jwt.decode(
            token,
            signing_key.key,
            algorithms=["RS256"],
            issuer=config.issuer,
            audience=config.audience,
            leeway=30,
            options={"require": ["iss", "aud", "sub", "exp", "iat"]},
        )
    except jwt.PyJWKClientConnectionError as exc:
        raise AuthenticationUnavailable(
            "The identity provider key service is unavailable."
        ) from exc
    except jwt.PyJWTError as exc:
        raise AuthenticationError("Bearer token is invalid.") from exc

    subject = claims.get("sub")
    email = claims.get("email")
    if (
        not isinstance(subject, str)
        or not 1 <= len(subject) <= 255
        or not re.fullmatch(r"[A-Za-z0-9._:@|+-]+", subject)
        or not isinstance(email, str)
        or len(email) > 254
        or not re.fullmatch(r"[^\s@]+@[^\s@]+\.[^\s@]+", email)
        or claims.get("email_verified") is not True
    ):
        raise AuthenticationError("A verified email and stable subject are required.")
    return Principal(
        subject=subject,
        email=email.strip().casefold(),
        expires_at=int(claims["exp"]),
    )


def verify_id_token(
    token: str,
    config: OIDCConfig,
    *,
    client_id: str,
    expected_nonce: str,
    jwks_client: Any | None = None,
) -> tuple[str, int]:
    """Validate the authorization-code ID token and bind it to its login request."""
    if (
        not token
        or len(token) > 16_384
        or not client_id
        or len(client_id) > 256
        or not re.fullmatch(r"[A-Za-z0-9_-]{32,128}", expected_nonce)
    ):
        raise AuthenticationError("ID token is invalid.")
    try:
        import jwt
    except ImportError as exc:
        raise RuntimeError(
            "OIDC validation requires the optional 'control-plane' package extra."
        ) from exc
    client = jwks_client or _jwks_client(config.jwks_uri)
    try:
        signing_key = client.get_signing_key_from_jwt(token)
        claims = jwt.decode(
            token,
            signing_key.key,
            algorithms=["RS256"],
            issuer=config.issuer,
            audience=client_id,
            leeway=30,
            options={"require": ["iss", "aud", "sub", "exp", "iat", "nonce"]},
        )
    except jwt.PyJWKClientConnectionError as exc:
        raise AuthenticationUnavailable(
            "The identity provider key service is unavailable."
        ) from exc
    except jwt.PyJWTError as exc:
        raise AuthenticationError("ID token is invalid.") from exc

    subject = claims.get("sub")
    audiences = claims.get("aud")
    audience_values = audiences if isinstance(audiences, list) else [audiences]
    authorized_party = claims.get("azp")
    if (
        not isinstance(subject, str)
        or not 1 <= len(subject) <= 255
        or not re.fullmatch(r"[A-Za-z0-9._:@|+-]+", subject)
        or not isinstance(claims.get("exp"), int)
        or isinstance(claims.get("exp"), bool)
        or not isinstance(claims.get("iat"), int)
        or isinstance(claims.get("iat"), bool)
        or client_id not in audience_values
        or (authorized_party is not None and authorized_party != client_id)
        or (len(audience_values) > 1 and authorized_party != client_id)
        or not isinstance(claims.get("nonce"), str)
        or not hmac.compare_digest(claims["nonce"], expected_nonce)
    ):
        raise AuthenticationError("ID token is invalid or does not match this login.")
    return subject, claims["exp"]


_bearer = HTTPBearer(auto_error=False, scheme_name="OIDC bearer token")
CONTROL_PLANE_SESSION_COOKIE = "__Host-sws-control-plane-session"
_UNSAFE_METHODS = frozenset({"POST", "PUT", "PATCH", "DELETE"})


def require_same_origin(request: Request) -> None:
    """Reject cross-site or origin-less cookie-authenticated mutations."""
    origin = request.headers.get("origin")
    if not origin:
        raise HTTPException(status_code=403, detail="A same-origin request is required.")
    def normalized(value: str, *, allow_root_path: bool = False) -> str | None:
        try:
            parsed = urlsplit(value)
            port = parsed.port
        except ValueError:
            return None
        scheme = parsed.scheme.casefold()
        hostname = parsed.hostname
        try:
            loopback = hostname.casefold() == "localhost" or ipaddress.ip_address(hostname).is_loopback if hostname else False
        except ValueError:
            loopback = False
        if (
            scheme not in {"https", "http"}
            or not hostname
            or (scheme != "https" and not (scheme == "http" and loopback))
            or parsed.username is not None
            or parsed.password is not None
            or parsed.path not in ({"", "/"} if allow_root_path else {""})
            or parsed.query
            or parsed.fragment
            or (port is not None and not 1 <= port <= 65535)
        ):
            return None
        hostname = hostname.casefold()
        if ":" in hostname:
            hostname = f"[{hostname}]"
        default_port = (scheme == "https" and port == 443) or (scheme == "http" and port == 80)
        authority = hostname if port is None or default_port else f"{hostname}:{port}"
        return f"{scheme}://{authority}"

    normalized_origin = normalized(origin)
    if normalized_origin is None:
        raise HTTPException(status_code=403, detail="A same-origin request is required.")
    configured = {
        normalized_value
        for value in os.getenv("CONTROL_PLANE_ALLOWED_ORIGINS", "").split(",")
        if value.strip()
        and (normalized_value := normalized(value.strip(), allow_root_path=True)) is not None
    }
    expected_origin = normalized(f"{request.url.scheme}://{request.url.netloc}")
    if (configured and normalized_origin not in configured) or (not configured and normalized_origin != expected_origin):
        raise HTTPException(status_code=403, detail="A same-origin request is required.")


def current_principal(
    request: Request,
    credentials: HTTPAuthorizationCredentials | None = Depends(_bearer),
) -> Principal:
    bearer = credentials.credentials if credentials is not None and credentials.scheme.casefold() == "bearer" else None
    cookie_token = request.cookies.get(CONTROL_PLANE_SESSION_COOKIE)
    if bearer is None and cookie_token and request.method.upper() in _UNSAFE_METHODS:
        require_same_origin(request)
    token = bearer or cookie_token
    if token is None:
        raise HTTPException(
            status_code=401,
            detail="Sign-in is required.",
            headers={"WWW-Authenticate": "Bearer"},
        )
    try:
        return verify_access_token(token, OIDCConfig.from_env())
    except AuthenticationUnavailable as exc:
        raise HTTPException(status_code=503, detail=str(exc)) from exc
    except AuthenticationError as exc:
        raise HTTPException(
            status_code=401,
            detail=str(exc),
            headers={"WWW-Authenticate": "Bearer"},
        ) from exc
