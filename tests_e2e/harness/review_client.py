"""Independent WebCrypto-equivalent Python client for Private Review E2E tests.

Uses only the standard ``cryptography`` library (zero imports from ``app.*``).
"""

from __future__ import annotations

import base64
import hashlib
import json
import secrets
import uuid
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from typing import Any

from cryptography.hazmat.primitives import hashes, serialization
from cryptography.hazmat.primitives.asymmetric import ec
from cryptography.hazmat.primitives.asymmetric.utils import decode_dss_signature
from cryptography.hazmat.primitives.ciphers.aead import AESGCM
from cryptography.hazmat.primitives.kdf.hkdf import HKDF

PROTOCOL_VERSION = "sws-review-v1"
DEVICE_PROTOCOL_VERSION = "sws-review-device-v1"
HKDF_INFO = b"support-workflow-studio/private-review/sws-review-v1"


def b64u_encode(data: bytes) -> str:
    return base64.urlsafe_b64encode(data).rstrip(b"=").decode("ascii")


def b64u_decode(value: str) -> bytes:
    padding = "=" * (-len(value) % 4)
    return base64.urlsafe_b64decode(value + padding)


@dataclass(frozen=True, slots=True)
class ReviewDeviceIdentity:
    device_id: str
    ecdh_private_key: ec.EllipticCurvePrivateKey
    signing_private_key: ec.EllipticCurvePrivateKey
    ecdh_public_bytes: bytes
    signing_public_bytes: bytes
    ecdh_public_b64u: str
    signing_public_b64u: str
    ecdh_fingerprint: str
    signing_fingerprint: str

    @classmethod
    def generate(cls, *, device_id: str | None = None) -> ReviewDeviceIdentity:
        ecdh_priv = ec.generate_private_key(ec.SECP256R1())
        sign_priv = ec.generate_private_key(ec.SECP256R1())
        ecdh_pub_bytes = ecdh_priv.public_key().public_bytes(
            serialization.Encoding.X962,
            serialization.PublicFormat.UncompressedPoint,
        )
        sign_pub_bytes = sign_priv.public_key().public_bytes(
            serialization.Encoding.X962,
            serialization.PublicFormat.UncompressedPoint,
        )
        return cls(
            device_id=device_id or str(uuid.uuid4()),
            ecdh_private_key=ecdh_priv,
            signing_private_key=sign_priv,
            ecdh_public_bytes=ecdh_pub_bytes,
            signing_public_bytes=sign_pub_bytes,
            ecdh_public_b64u=b64u_encode(ecdh_pub_bytes),
            signing_public_b64u=b64u_encode(sign_pub_bytes),
            ecdh_fingerprint=hashlib.sha256(ecdh_pub_bytes).hexdigest(),
            signing_fingerprint=hashlib.sha256(sign_pub_bytes).hexdigest(),
        )

    def sign_raw_p1363(self, message: bytes) -> str:
        der_sig = self.signing_private_key.sign(message, ec.ECDSA(hashes.SHA256()))
        r, s = decode_dss_signature(der_sig)
        raw = r.to_bytes(32, "big") + s.to_bytes(32, "big")
        return b64u_encode(raw)

    def build_enroll_payload(
        self,
        *,
        workspace_id: str,
        runner_id: str,
        member_id: str,
        request_id: str | None = None,
        ttl_seconds: int = 600,
        bootstrap_token: str | None = None,
    ) -> dict[str, Any]:
        req_id = request_id or secrets.token_hex(16)
        expires_at = (
            (datetime.now(UTC) + timedelta(seconds=ttl_seconds))
            .isoformat(timespec="seconds")
            .replace("+00:00", "Z")
        )
        statement = [
            DEVICE_PROTOCOL_VERSION,
            "enroll",
            workspace_id,
            runner_id,
            member_id,
            self.device_id,
            req_id,
            expires_at,
            self.ecdh_fingerprint,
            self.signing_fingerprint,
            "",
            "",
            "",
        ]
        stmt_bytes = json.dumps(statement, ensure_ascii=True, separators=(",", ":")).encode("ascii")
        payload: dict[str, Any] = {
            "device_id": self.device_id,
            "request_id": req_id,
            "expires_at": expires_at,
            "ecdh_public_key": self.ecdh_public_b64u,
            "signing_public_key": self.signing_public_b64u,
            "signature": self.sign_raw_p1363(stmt_bytes),
        }
        if bootstrap_token is not None:
            payload["token"] = bootstrap_token
        return payload

    def build_approve_payload(
        self,
        *,
        workspace_id: str,
        runner_id: str,
        member_id: str,
        target_device_id: str,
        target_request_id: str,
        target_ecdh_public_key: str,
        target_signing_public_key: str,
        ttl_seconds: int = 600,
    ) -> dict[str, Any]:
        expires_at = (
            (datetime.now(UTC) + timedelta(seconds=ttl_seconds))
            .isoformat(timespec="seconds")
            .replace("+00:00", "Z")
        )
        target_ecdh_fp = hashlib.sha256(b64u_decode(target_ecdh_public_key)).hexdigest()
        target_sign_fp = hashlib.sha256(b64u_decode(target_signing_public_key)).hexdigest()
        statement = [
            DEVICE_PROTOCOL_VERSION,
            "approve",
            workspace_id,
            runner_id,
            member_id,
            self.device_id,
            target_request_id,
            expires_at,
            self.ecdh_fingerprint,
            self.signing_fingerprint,
            target_device_id,
            target_ecdh_fp,
            target_sign_fp,
        ]
        stmt_bytes = json.dumps(statement, ensure_ascii=True, separators=(",", ":")).encode("ascii")
        return {
            "approver_device_id": self.device_id,
            "request_id": target_request_id,
            "expires_at": expires_at,
            "signature": self.sign_raw_p1363(stmt_bytes),
        }

    def build_envelope_request(
        self,
        *,
        workspace_id: str,
        runner_id: str,
        member_id: str,
        run_id: str,
        approval_version: int,
        source_snapshot_hash: str,
        request_id: str | None = None,
        ttl_seconds: int = 90,
    ) -> tuple[dict[str, Any], bytes]:
        req_id = request_id or secrets.token_hex(16)
        expires_at = (
            (datetime.now(UTC) + timedelta(seconds=ttl_seconds))
            .isoformat(timespec="milliseconds")
            .replace("+00:00", "Z")
        )
        aad_list = [
            PROTOCOL_VERSION,
            workspace_id,
            runner_id,
            member_id,
            self.device_id,
            run_id,
            approval_version,
            source_snapshot_hash,
            req_id,
            expires_at,
        ]
        aad_bytes = json.dumps(aad_list, ensure_ascii=True, separators=(",", ":")).encode("ascii")
        body = {
            "device_id": self.device_id,
            "run_id": run_id,
            "approval_version": approval_version,
            "source_snapshot_hash": source_snapshot_hash,
            "request_id": req_id,
            "expires_at": expires_at,
            "signature": self.sign_raw_p1363(aad_bytes),
        }
        return body, aad_bytes

    def decrypt_envelope(
        self,
        envelope: dict[str, Any],
        *,
        expected_binding: dict[str, Any] | None = None,
    ) -> dict[str, Any]:
        if envelope.get("protocol_version") != PROTOCOL_VERSION:
            raise ValueError(f"Unsupported envelope protocol_version: {envelope.get('protocol_version')}")
        binding = envelope["binding"]
        if expected_binding is not None and binding != expected_binding:
            raise ValueError("Envelope binding mismatch.")
        aad_list = [
            binding["protocol_version"],
            binding["workspace_id"],
            binding["runner_id"],
            binding["member_id"],
            binding["device_id"],
            binding["run_id"],
            binding["approval_version"],
            binding["source_snapshot_hash"],
            binding["request_id"],
            binding["expires_at"],
        ]
        aad_bytes = json.dumps(aad_list, ensure_ascii=True, separators=(",", ":")).encode("ascii")

        eph_pub_bytes = b64u_decode(envelope["ephemeral_public_key"])
        eph_pub = ec.EllipticCurvePublicKey.from_encoded_point(ec.SECP256R1(), eph_pub_bytes)
        shared_secret = self.ecdh_private_key.exchange(ec.ECDH(), eph_pub)
        aes_key = HKDF(
            algorithm=hashes.SHA256(),
            length=32,
            salt=b64u_decode(envelope["salt"]),
            info=HKDF_INFO,
        ).derive(shared_secret)
        plaintext = AESGCM(aes_key).decrypt(
            b64u_decode(envelope["iv"]),
            b64u_decode(envelope["ciphertext"]),
            aad_bytes,
        )
        return json.loads(plaintext.decode("utf-8"))
