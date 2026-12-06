from __future__ import annotations

import json
import shutil
import subprocess
from datetime import UTC, datetime, timedelta
from pathlib import Path

import pytest
from app.review_crypto import (
    PROTOCOL_VERSION,
    ReviewEnvelopeBinding,
    ReviewEnvelopeInvalid,
    canonical_associated_data,
    canonical_device_statement,
    create_review_envelope,
    decrypt_review_envelope_for_test,
    verify_device_statement_signature,
    verify_review_request_signature,
)


def make_binding(*, expiry: datetime | None = None) -> ReviewEnvelopeBinding:
    return ReviewEnvelopeBinding(
        workspace_id="workspace-1",
        runner_id="runner-1",
        member_id="member-1",
        device_id="device-1",
        run_id="run-1",
        approval_version=3,
        source_snapshot_hash="a" * 64,
        request_id="b" * 32,
        expires_at=expiry or datetime.now(UTC) + timedelta(seconds=60),
    )


def test_canonical_aad_matches_versioned_browser_array_format() -> None:
    binding = make_binding(expiry=datetime(2026, 11, 30, 1, 2, 3, 123000, tzinfo=UTC))

    assert canonical_associated_data(binding) == json.dumps(
        [
            PROTOCOL_VERSION,
            "workspace-1",
            "runner-1",
            "member-1",
            "device-1",
            "run-1",
            3,
            "a" * 64,
            "b" * 32,
            "2026-11-30T01:02:03.123Z",
        ],
        separators=(",", ":"),
    ).encode("ascii")


def test_binding_rejects_missing_identity_and_malformed_fingerprints() -> None:
    with pytest.raises(ReviewEnvelopeInvalid, match="workspace_id"):
        ReviewEnvelopeBinding(
            workspace_id="",
            runner_id="runner-1",
            member_id="member-1",
            device_id="device-1",
            run_id="run-1",
            approval_version=1,
            source_snapshot_hash="a" * 64,
            request_id="b" * 32,
            expires_at=datetime.now(UTC) + timedelta(seconds=30),
        ).as_fields()

    with pytest.raises(ReviewEnvelopeInvalid, match="fingerprint is invalid"):
        ReviewEnvelopeBinding(
            workspace_id="workspace-1",
            runner_id="runner-1",
            member_id="member-1",
            device_id="device-1",
            run_id="run-1",
            approval_version=1,
            source_snapshot_hash="not-a-fingerprint",
            request_id="b" * 32,
            expires_at=datetime.now(UTC) + timedelta(seconds=30),
        ).as_fields()


def test_python_envelope_round_trip_and_binding_tamper_detection() -> None:
    serialization = pytest.importorskip("cryptography.hazmat.primitives.serialization")
    ec = pytest.importorskip("cryptography.hazmat.primitives.asymmetric.ec")
    device = ec.generate_private_key(ec.SECP256R1())
    public_bytes = device.public_key().public_bytes(
        serialization.Encoding.X962, serialization.PublicFormat.UncompressedPoint
    )
    binding = make_binding()
    envelope = create_review_envelope(
        browser_public_key=public_bytes,
        binding=binding,
        payload={"ticket": "synthetic", "draft": "Private response."},
    )

    assert decrypt_review_envelope_for_test(
        browser_private_key=device,
        envelope=envelope,
        expected_binding=binding,
    ) == {"ticket": "synthetic", "draft": "Private response."}
    with pytest.raises(ReviewEnvelopeInvalid, match="binding does not match"):
        decrypt_review_envelope_for_test(
            browser_private_key=device,
            envelope=envelope,
            expected_binding=make_binding(),
        )


def test_python_to_browser_webcrypto_interoperability() -> None:
    serialization = pytest.importorskip("cryptography.hazmat.primitives.serialization")
    ec = pytest.importorskip("cryptography.hazmat.primitives.asymmetric.ec")
    node = shutil.which("node")
    if node is None:
        pytest.skip("Node.js is required for browser Web Crypto interoperability testing.")

    device = ec.generate_private_key(ec.SECP256R1())
    public_bytes = device.public_key().public_bytes(
        serialization.Encoding.X962, serialization.PublicFormat.UncompressedPoint
    )
    private_bytes = device.private_bytes(
        serialization.Encoding.DER,
        serialization.PrivateFormat.PKCS8,
        serialization.NoEncryption(),
    )
    binding = make_binding()
    envelope = create_review_envelope(
        browser_public_key=public_bytes,
        binding=binding,
        payload={"ticket": "synthetic-only", "draft": "Encrypted with Python."},
    )
    module_url = (Path(__file__).parents[2] / "frontend/src/control-plane/reviewEnvelope.mjs").resolve().as_uri()
    script = f"""
      import {{ webcrypto, createPrivateKey }} from 'node:crypto';
      import {{ decryptReviewEnvelope }} from {json.dumps(module_url)};
      if (!globalThis.crypto) globalThis.crypto = webcrypto;
      let input = '';
      for await (const chunk of process.stdin) input += chunk;
      const value = JSON.parse(input);
      const pkcs8 = Buffer.from(value.private_key, 'base64url');
      const jwk = createPrivateKey({{key: pkcs8, format: 'der', type: 'pkcs8'}}).export({{format: 'jwk'}});
      const privateKey = await crypto.subtle.importKey(
        'jwk', jwk, {{name: 'ECDH', namedCurve: 'P-256'}}, false, ['deriveBits'],
      );
      const clear = await decryptReviewEnvelope({{
        privateKey, envelope: value.envelope, expectedBinding: value.binding,
      }});
      process.stdout.write(JSON.stringify(clear));
    """
    result = subprocess.run(
        [node, "--input-type=module", "-e", script],
        input=json.dumps(
            {
                "private_key": __import__("base64").urlsafe_b64encode(private_bytes)
                .decode("ascii")
                .rstrip("="),
                "envelope": envelope,
                "binding": binding.as_fields(),
            }
        ),
        text=True,
        capture_output=True,
        check=False,
        timeout=10,
    )

    assert result.returncode == 0, result.stderr
    assert json.loads(result.stdout) == {
        "ticket": "synthetic-only",
        "draft": "Encrypted with Python.",
    }


def test_python_verifies_device_approval_signature_from_browser_webcrypto() -> None:
    pytest.importorskip("cryptography.hazmat.primitives.serialization")
    node = shutil.which("node")
    if node is None:
        pytest.skip("Node.js is required for browser Web Crypto interoperability testing.")
    module_url = (Path(__file__).parents[2] / "frontend/src/control-plane/reviewDevices.mjs").resolve().as_uri()
    script = f"""
      import {{ webcrypto }} from 'node:crypto';
      import {{ createReviewDeviceStatement, generateReviewDeviceKeyPair, signReviewDeviceStatement }} from {json.dumps(module_url)};
      if (!globalThis.crypto) globalThis.crypto = webcrypto;
      const device = await generateReviewDeviceKeyPair();
      const target = await generateReviewDeviceKeyPair();
      const statement = await createReviewDeviceStatement({{
        operation: 'approve',
        workspaceId: 'workspace-1',
        runnerId: 'runner-1',
        memberId: 'member-pseudonym',
        deviceId: device.deviceId,
        requestId: 'c'.repeat(32),
        expiresAt: new Date(Date.now() + 300000).toISOString().replace(/\\.\\d{{3}}Z$/, 'Z'),
        ecdhPublicKey: device.ecdhPublicKey,
        signingPublicKey: device.signingPublicKey,
        targetDeviceId: target.deviceId,
        targetEcdhPublicKey: target.ecdhPublicKey,
        targetSigningPublicKey: target.signingPublicKey,
      }});
      const signature = await signReviewDeviceStatement(device.signingPrivateKey, statement);
      process.stdout.write(JSON.stringify({{public_key: device.signingPublicKey, signature, statement}}));
    """
    result = subprocess.run(
        [node, "--input-type=module", "-e", script],
        text=True,
        capture_output=True,
        check=False,
        timeout=10,
    )
    assert result.returncode == 0, result.stderr
    response = json.loads(result.stdout)
    public_key = __import__("base64").urlsafe_b64decode(
        response["public_key"] + "=" * (-len(response["public_key"]) % 4)
    )
    signature = __import__("base64").urlsafe_b64decode(
        response["signature"] + "=" * (-len(response["signature"]) % 4)
    )

    assert canonical_device_statement(response["statement"])
    assert verify_device_statement_signature(
        public_key=public_key,
        signature=signature,
        statement=response["statement"],
    )


def test_python_verifies_private_review_request_signature_from_browser_webcrypto() -> None:
    pytest.importorskip("cryptography.hazmat.primitives.serialization")
    node = shutil.which("node")
    if node is None:
        pytest.skip("Node.js is required for browser Web Crypto interoperability testing.")
    devices_url = (Path(__file__).parents[2] / "frontend/src/control-plane/reviewDevices.mjs").resolve().as_uri()
    envelope_url = (Path(__file__).parents[2] / "frontend/src/control-plane/reviewEnvelope.mjs").resolve().as_uri()
    script = f"""
      import {{ webcrypto }} from 'node:crypto';
      import {{ generateReviewDeviceKeyPair }} from {json.dumps(devices_url)};
      import {{ signReviewEnvelopeRequest }} from {json.dumps(envelope_url)};
      if (!globalThis.crypto) globalThis.crypto = webcrypto;
      const device = await generateReviewDeviceKeyPair();
      const binding = {{
        protocol_version: 'sws-review-v1', workspace_id: 'workspace-1', runner_id: 'runner-1',
        member_id: 'member-1', device_id: device.deviceId, run_id: 'run-1',
        approval_version: 3, source_snapshot_hash: 'a'.repeat(64), request_id: 'b'.repeat(32),
        expires_at: new Date(Date.now() + 60000).toISOString(),
      }};
      const signature = await signReviewEnvelopeRequest({{
        signingPrivateKey: device.signingPrivateKey, binding,
      }});
      process.stdout.write(JSON.stringify({{
        public_key: device.signingPublicKey, signature, binding,
      }}));
    """
    result = subprocess.run(
        [node, "--input-type=module", "-e", script],
        text=True,
        capture_output=True,
        check=False,
        timeout=10,
    )
    assert result.returncode == 0, result.stderr
    response = json.loads(result.stdout)
    public_key = __import__("base64").urlsafe_b64decode(
        response["public_key"] + "=" * (-len(response["public_key"]) % 4)
    )
    signature = __import__("base64").urlsafe_b64decode(
        response["signature"] + "=" * (-len(response["signature"]) % 4)
    )
    binding = ReviewEnvelopeBinding(
        workspace_id=response["binding"]["workspace_id"],
        runner_id=response["binding"]["runner_id"],
        member_id=response["binding"]["member_id"],
        device_id=response["binding"]["device_id"],
        run_id=response["binding"]["run_id"],
        approval_version=response["binding"]["approval_version"],
        source_snapshot_hash=response["binding"]["source_snapshot_hash"],
        request_id=response["binding"]["request_id"],
        expires_at=datetime.fromisoformat(response["binding"]["expires_at"]),
    )
    assert verify_review_request_signature(
        public_key=public_key, signature=signature, binding=binding
    )


def test_review_envelope_binding_accepts_zero_and_rejects_negative_or_bool() -> None:
    serialization = pytest.importorskip("cryptography.hazmat.primitives.serialization")
    ec = pytest.importorskip("cryptography.hazmat.primitives.asymmetric.ec")
    device = ec.generate_private_key(ec.SECP256R1())
    public_bytes = device.public_key().public_bytes(
        serialization.Encoding.X962, serialization.PublicFormat.UncompressedPoint
    )
    now = datetime.now(UTC)
    zero_binding = ReviewEnvelopeBinding(
        workspace_id="workspace-1",
        runner_id="runner-1",
        member_id="member-1",
        device_id="device-1",
        run_id="run-1",
        approval_version=0,
        source_snapshot_hash="a" * 64,
        request_id="b" * 32,
        expires_at=now + timedelta(seconds=60),
    )
    envelope = create_review_envelope(
        browser_public_key=public_bytes,
        binding=zero_binding,
        payload={"ticket": "initial", "draft": "Unedited initial draft."},
    )
    assert decrypt_review_envelope_for_test(
        browser_private_key=device,
        envelope=envelope,
        expected_binding=zero_binding,
    ) == {"ticket": "initial", "draft": "Unedited initial draft."}

    for bad_version in (-1, False, True):
        bad_binding = ReviewEnvelopeBinding(
            workspace_id="workspace-1",
            runner_id="runner-1",
            member_id="member-1",
            device_id="device-1",
            run_id="run-1",
            approval_version=bad_version,  # type: ignore[arg-type]
            source_snapshot_hash="a" * 64,
            request_id="b" * 32,
            expires_at=now + timedelta(seconds=60),
        )
        with pytest.raises(ReviewEnvelopeInvalid, match="approval version"):
            bad_binding.as_fields()
