"""Versioned cryptographic envelopes for browser-to-runner review packets.

This module is a primitive for the private review channel, not an API or a
claim that the channel is enabled. Device authorization and replay state must
be enforced by the caller before these functions are used.
"""

from __future__ import annotations

import base64
import json
import re
import secrets
from dataclasses import dataclass
from datetime import UTC, datetime
from typing import Any

PROTOCOL_VERSION = "sws-review-v1"
_HKDF_INFO = b"support-workflow-studio/private-review/sws-review-v1"
_BINDING_FIELDS = (
    "protocol_version",
    "workspace_id",
    "runner_id",
    "member_id",
    "device_id",
    "run_id",
    "approval_version",
    "source_snapshot_hash",
    "request_id",
    "expires_at",
)
_DEVICE_STATEMENT_FIELDS = (
    "protocol_version",
    "operation",
    "workspace_id",
    "runner_id",
    "member_id",
    "device_id",
    "request_id",
    "expires_at",
    "ecdh_key_fingerprint",
    "signing_key_fingerprint",
    "target_device_id",
    "target_ecdh_key_fingerprint",
    "target_signing_key_fingerprint",
)
_HEX_64 = re.compile(r"^[0-9a-f]{64}$")
_HEX_32 = re.compile(r"^[0-9a-f]{32}$")


class ReviewCryptoUnavailable(RuntimeError):
    """The optional cryptography backend is missing from this runner."""


class ReviewEnvelopeInvalid(ValueError):
    """The review envelope or its authenticated binding is invalid."""


@dataclass(frozen=True, slots=True)
class ReviewEnvelopeBinding:
    workspace_id: str
    runner_id: str
    member_id: str
    device_id: str
    run_id: str
    approval_version: int
    source_snapshot_hash: str
    request_id: str
    expires_at: datetime

    def as_fields(self) -> dict[str, str | int]:
        """Return the protocol fields in their canonical semantic form."""
        if (
            isinstance(self.approval_version, bool)
            or not isinstance(self.approval_version, int)
            or self.approval_version < 0
        ):
            raise ReviewEnvelopeInvalid("The review approval version is invalid.")
        for name, value in (
            ("workspace_id", self.workspace_id),
            ("runner_id", self.runner_id),
            ("member_id", self.member_id),
            ("device_id", self.device_id),
            ("run_id", self.run_id),
        ):
            if not value or len(value) > 256 or any(ord(char) < 0x20 for char in value):
                raise ReviewEnvelopeInvalid(f"The review {name} is invalid.")
        if not _HEX_64.fullmatch(self.source_snapshot_hash):
            raise ReviewEnvelopeInvalid("The review source snapshot fingerprint is invalid.")
        if not _HEX_32.fullmatch(self.request_id):
            raise ReviewEnvelopeInvalid("The review request ID is invalid.")
        if self.expires_at.tzinfo is None or self.expires_at.utcoffset() is None:
            raise ReviewEnvelopeInvalid("The review envelope expiry must include a timezone.")
        expiry = self.expires_at.astimezone(UTC)
        return {
            "protocol_version": PROTOCOL_VERSION,
            "workspace_id": self.workspace_id,
            "runner_id": self.runner_id,
            "member_id": self.member_id,
            "device_id": self.device_id,
            "run_id": self.run_id,
            "approval_version": self.approval_version,
            "source_snapshot_hash": self.source_snapshot_hash,
            "request_id": self.request_id,
            "expires_at": expiry.isoformat(timespec="milliseconds").replace("+00:00", "Z"),
        }


def canonical_associated_data(binding: ReviewEnvelopeBinding) -> bytes:
    """Serialize AAD as an ordered JSON array shared with the browser client."""
    fields = binding.as_fields()
    values = [fields[name] for name in _BINDING_FIELDS]
    return json.dumps(values, ensure_ascii=True, separators=(",", ":")).encode("ascii")


def canonical_device_statement(statement: dict[str, object]) -> bytes:
    """Serialize the exact device-registration statement that trusted devices sign."""
    if set(statement) != set(_DEVICE_STATEMENT_FIELDS):
        raise ReviewEnvelopeInvalid("The signed review device statement has invalid fields.")
    if statement.get("protocol_version") != "sws-review-device-v1":
        raise ReviewEnvelopeInvalid("The review device statement version is unsupported.")
    if statement.get("operation") not in {"enroll", "approve"}:
        raise ReviewEnvelopeInvalid("The review device statement operation is invalid.")
    for field in ("workspace_id", "runner_id", "member_id", "device_id"):
        value = statement.get(field)
        if not isinstance(value, str) or not value or len(value) > 256 or any(ord(c) < 0x20 for c in value):
            raise ReviewEnvelopeInvalid(f"The signed review device {field} is invalid.")
    if not isinstance(statement.get("request_id"), str) or not _HEX_32.fullmatch(statement["request_id"]):
        raise ReviewEnvelopeInvalid("The signed review device request ID is invalid.")
    expiry_value = statement.get("expires_at")
    if not isinstance(expiry_value, str) or not expiry_value.endswith("Z"):
        raise ReviewEnvelopeInvalid("The signed review device expiry is invalid.")
    try:
        expiry = datetime.fromisoformat(expiry_value)
    except ValueError as exc:
        raise ReviewEnvelopeInvalid("The signed review device expiry is invalid.") from exc
    if expiry.microsecond != 0 or expiry.astimezone(UTC).isoformat(timespec="seconds").replace("+00:00", "Z") != expiry_value:
        raise ReviewEnvelopeInvalid("The signed review device expiry is not canonical.")
    for field in ("ecdh_key_fingerprint", "signing_key_fingerprint"):
        value = statement.get(field)
        if not isinstance(value, str) or not _HEX_64.fullmatch(value):
            raise ReviewEnvelopeInvalid("The signed review device key fingerprint is invalid.")
    target_device_id = statement.get("target_device_id")
    target_ecdh_fingerprint = statement.get("target_ecdh_key_fingerprint")
    target_signing_fingerprint = statement.get("target_signing_key_fingerprint")
    if statement.get("operation") == "enroll":
        if (target_device_id, target_ecdh_fingerprint, target_signing_fingerprint) != ("", "", ""):
            raise ReviewEnvelopeInvalid("Enrollment statements cannot contain an approval target.")
    elif (
        not isinstance(target_device_id, str)
        or not re.fullmatch(r"[a-f0-9-]{36}", target_device_id)
        or not isinstance(target_ecdh_fingerprint, str)
        or not _HEX_64.fullmatch(target_ecdh_fingerprint)
        or not isinstance(target_signing_fingerprint, str)
        or not _HEX_64.fullmatch(target_signing_fingerprint)
    ):
        raise ReviewEnvelopeInvalid("The signed review approval target is invalid.")
    return json.dumps(
        [statement[field] for field in _DEVICE_STATEMENT_FIELDS],
        ensure_ascii=True,
        separators=(",", ":"),
    ).encode("ascii")


def verify_device_statement_signature(
    *, public_key: bytes, signature: bytes, statement: dict[str, object]
) -> bool:
    """Verify a Web Crypto P-256 ECDSA/SHA-256 signature over the canonical statement."""
    hashes, _, ec, _, _, _ = _crypto_primitives()
    fields = canonical_device_statement(statement)
    expiry = datetime.fromisoformat(str(statement["expires_at"]))
    now = datetime.now(UTC)
    if expiry <= now or (expiry - now).total_seconds() > 86_400:
        return False
    if len(signature) != 64:
        return False
    key = _decode_public_key(public_key)
    try:
        from cryptography.exceptions import InvalidSignature
        from cryptography.hazmat.primitives.asymmetric.utils import encode_dss_signature

        r = int.from_bytes(signature[:32], "big")
        s = int.from_bytes(signature[32:], "big")
        der_signature = encode_dss_signature(r, s)
        key.verify(
            der_signature,
            fields,
            ec.ECDSA(hashes.SHA256()),
        )
    except InvalidSignature:
        return False
    return True


def verify_review_request_signature(
    *, public_key: bytes, signature: bytes, binding: ReviewEnvelopeBinding
) -> bool:
    """Verify the browser's ECDSA proof over the canonical envelope binding."""
    hashes, _, ec, _, _, _ = _crypto_primitives()
    key = _decode_public_key(public_key)
    if len(signature) != 64:
        return False
    try:
        from cryptography.exceptions import InvalidSignature
        from cryptography.hazmat.primitives.asymmetric.utils import encode_dss_signature

        key.verify(
            encode_dss_signature(
                int.from_bytes(signature[:32], "big"), int.from_bytes(signature[32:], "big")
            ),
            canonical_associated_data(binding),
            ec.ECDSA(hashes.SHA256()),
        )
    except InvalidSignature:
        return False
    return True


def decode_review_device_bytes(value: object, exact_length: int) -> bytes:
    """Decode one bounded public key or signature from unpadded base64url."""
    if exact_length not in {64, 65}:
        raise ReviewEnvelopeInvalid("The review device binary field size is unsupported.")
    return _b64url_decode(value, exact_length)


def validate_review_device_public_key(value: bytes) -> None:
    """Reject malformed or off-curve P-256 points before storing device trust."""
    _decode_public_key(value)


def _crypto_primitives() -> tuple[Any, Any, Any, Any, Any, Any]:
    try:
        from cryptography.exceptions import InvalidTag
        from cryptography.hazmat.primitives import hashes, serialization
        from cryptography.hazmat.primitives.asymmetric import ec
        from cryptography.hazmat.primitives.ciphers.aead import AESGCM
        from cryptography.hazmat.primitives.kdf.hkdf import HKDF
    except ImportError as exc:
        raise ReviewCryptoUnavailable(
            "Private review requires the runner's optional cryptography backend."
        ) from exc
    return hashes, serialization, ec, AESGCM, HKDF, InvalidTag


def _decode_public_key(value: bytes) -> Any:
    _, _, ec, _, _, _ = _crypto_primitives()
    if len(value) != 65 or value[0] != 4:
        raise ReviewEnvelopeInvalid("The browser review public key is malformed.")
    try:
        return ec.EllipticCurvePublicKey.from_encoded_point(ec.SECP256R1(), value)
    except ValueError as exc:
        raise ReviewEnvelopeInvalid("The browser review public key is invalid.") from exc


def create_review_envelope(
    *,
    browser_public_key: bytes,
    binding: ReviewEnvelopeBinding,
    payload: dict[str, object],
) -> dict[str, object]:
    """Encrypt one review packet to an approved browser device public key."""
    hashes, serialization, ec, AESGCM, HKDF, _ = _crypto_primitives()
    recipient_key = _decode_public_key(browser_public_key)
    fields = binding.as_fields()
    current = datetime.now(UTC)
    expiry = binding.expires_at.astimezone(UTC)
    if expiry <= current or (expiry - current).total_seconds() > 120:
        raise ReviewEnvelopeInvalid("The review envelope expiry must be within 120 seconds.")
    ephemeral_key = ec.generate_private_key(ec.SECP256R1())
    shared_secret = ephemeral_key.exchange(ec.ECDH(), recipient_key)
    salt = secrets.token_bytes(32)
    iv = secrets.token_bytes(12)
    key = HKDF(
        algorithm=hashes.SHA256(), length=32, salt=salt, info=_HKDF_INFO
    ).derive(shared_secret)
    plaintext = json.dumps(
        payload, ensure_ascii=False, separators=(",", ":"), allow_nan=False
    ).encode("utf-8")
    if len(plaintext) > 1_000_000:
        raise ReviewEnvelopeInvalid("The review packet exceeds the supported size limit.")
    ciphertext = AESGCM(key).encrypt(iv, plaintext, canonical_associated_data(binding))
    public_key = ephemeral_key.public_key().public_bytes(
        serialization.Encoding.X962,
        serialization.PublicFormat.UncompressedPoint,
    )
    return {
        "protocol_version": PROTOCOL_VERSION,
        "binding": fields,
        "ephemeral_public_key": _b64url_encode(public_key),
        "salt": _b64url_encode(salt),
        "iv": _b64url_encode(iv),
        "ciphertext": _b64url_encode(ciphertext),
    }


def decrypt_review_envelope_for_test(
    *,
    browser_private_key: Any,
    envelope: dict[str, object],
    expected_binding: ReviewEnvelopeBinding,
    now: datetime | None = None,
) -> dict[str, object]:
    """Decrypt and validate an envelope; intended for cross-runtime tests."""
    hashes, _, ec, AESGCM, HKDF, InvalidTag = _crypto_primitives()
    if not isinstance(browser_private_key, ec.EllipticCurvePrivateKey) or not isinstance(
        browser_private_key.curve, ec.SECP256R1
    ):
        raise ReviewEnvelopeInvalid("The browser review private key is invalid.")
    expected = expected_binding.as_fields()
    if envelope.get("protocol_version") != PROTOCOL_VERSION:
        raise ReviewEnvelopeInvalid("The review envelope version is unsupported.")
    if envelope.get("binding") != expected:
        raise ReviewEnvelopeInvalid("The review envelope binding does not match.")
    current = (now or datetime.now(UTC)).astimezone(UTC)
    expiry = expected_binding.expires_at.astimezone(UTC)
    if expiry <= current or (expiry - current).total_seconds() > 120:
        raise ReviewEnvelopeInvalid("The review envelope is expired or has an invalid lifetime.")
    ephemeral = _decode_public_key(_b64url_decode(envelope.get("ephemeral_public_key"), 65))
    salt = _b64url_decode(envelope.get("salt"), 32)
    iv = _b64url_decode(envelope.get("iv"), 12)
    ciphertext = _b64url_decode(envelope.get("ciphertext"), max_length=1_500_000)
    shared_secret = browser_private_key.exchange(ec.ECDH(), ephemeral)
    key = HKDF(
        algorithm=hashes.SHA256(), length=32, salt=salt, info=_HKDF_INFO
    ).derive(shared_secret)
    try:
        plaintext = AESGCM(key).decrypt(
            iv, ciphertext, canonical_associated_data(expected_binding)
        )
        value = json.loads(plaintext)
    except (ValueError, UnicodeDecodeError, InvalidTag) as exc:
        raise ReviewEnvelopeInvalid("The review envelope authentication failed.") from exc
    if not isinstance(value, dict):
        raise ReviewEnvelopeInvalid("The decrypted review payload must be an object.")
    return value


def _b64url_encode(value: bytes) -> str:
    return base64.urlsafe_b64encode(value).decode("ascii").rstrip("=")


def _b64url_decode(value: object, exact_length: int | None = None, *, max_length: int = 4096) -> bytes:
    if (
        not isinstance(value, str)
        or not re.fullmatch(r"[A-Za-z0-9_-]+", value)
        or len(value) > ((max_length * 4 + 2) // 3)
    ):
        raise ReviewEnvelopeInvalid("The review envelope contains malformed binary data.")
    try:
        decoded = base64.b64decode(value + "=" * (-len(value) % 4), altchars=b"-_", validate=True)
    except (ValueError, base64.binascii.Error) as exc:
        raise ReviewEnvelopeInvalid("The review envelope contains malformed binary data.") from exc
    if (exact_length is not None and len(decoded) != exact_length) or len(decoded) > max_length:
        raise ReviewEnvelopeInvalid("The review envelope binary field has an invalid size.")
    return decoded
