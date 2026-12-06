from __future__ import annotations

import asyncio
import base64
import logging
import os
import secrets
import ssl
from datetime import UTC, datetime, timedelta
from pathlib import Path
from uuid import uuid4

import httpx
import pytest
from app import http_ssl, main, runner_review_relay
from app.control_plane.api import (
    ReviewRelayEnvelope,
    ReviewRelayRequestCreate,
    ReviewRelayResponseSubmit,
    create_control_plane_app,
    current_principal,
)
from app.control_plane.auth import Principal
from app.control_plane.store import (
    PostgresControlPlaneStore,
    RateLimitExceeded,
    RunnerCredentialInvalid,
    WorkspaceConflict,
    WorkspaceNotFound,
)
from app.review_crypto import (
    PROTOCOL_VERSION,
    ReviewEnvelopeBinding,
    ReviewEnvelopeInvalid,
    canonical_associated_data,
    decrypt_review_envelope_for_test,
)
from app.runner_auth import RunnerAuthConfig
from app.runner_heartbeat import RunnerHeartbeatConfig
from app.schemas import CaseRecord, WorkflowResult
from app.store import LocalStore
from fastapi.testclient import TestClient
from pydantic import ValidationError

TEST_AUDIT_HASH_KEY = b"control-plane-relay-test-audit-key-32b!"


def _b64url(value: bytes) -> str:
    return base64.urlsafe_b64encode(value).decode("ascii").rstrip("=")


def _make_device_keys():
    serialization = pytest.importorskip("cryptography.hazmat.primitives.serialization")
    ec = pytest.importorskip("cryptography.hazmat.primitives.asymmetric.ec")
    ecdh_priv = ec.generate_private_key(ec.SECP256R1())
    sig_priv = ec.generate_private_key(ec.SECP256R1())
    ecdh_pub = ecdh_priv.public_key().public_bytes(
        serialization.Encoding.X962, serialization.PublicFormat.UncompressedPoint
    )
    sig_pub = sig_priv.public_key().public_bytes(
        serialization.Encoding.X962, serialization.PublicFormat.UncompressedPoint
    )
    return ecdh_priv, sig_priv, _b64url(ecdh_pub), _b64url(sig_pub)


def _sign_binding(sig_priv, binding: ReviewEnvelopeBinding) -> str:
    ec = pytest.importorskip("cryptography.hazmat.primitives.asymmetric.ec")
    hashes = pytest.importorskip("cryptography.hazmat.primitives.hashes")
    utils = pytest.importorskip("cryptography.hazmat.primitives.asymmetric.utils")
    der_sig = sig_priv.sign(canonical_associated_data(binding), ec.ECDSA(hashes.SHA256()))
    r_val, s_val = utils.decode_dss_signature(der_sig)
    return _b64url(r_val.to_bytes(32, "big") + s_val.to_bytes(32, "big"))


def _iso_ms(dt: datetime) -> str:
    return dt.astimezone(UTC).isoformat(timespec="milliseconds").replace("+00:00", "Z")


@pytest.fixture
def relay_pg_env():
    dsn = os.getenv("POSTGRES_TEST_URL", "").strip()
    if not dsn:
        pytest.skip("Control-plane relay Postgres tests require POSTGRES_TEST_URL.")
    pytest.importorskip("psycopg")
    store = PostgresControlPlaneStore(dsn, audit_hash_key=TEST_AUDIT_HASH_KEY)
    with store._connect() as connection:
        connection.execute(
            "TRUNCATE TABLE cp_review_relay_rate_limits, cp_review_relay_requests, "
            "cp_audit_events, cp_invitations, cp_memberships, cp_workspaces CASCADE"
        )
    owner = Principal(subject="oidc|relay-owner", email="relay-owner@example.test")
    member = Principal(subject="oidc|relay-viewer", email="relay-viewer@example.test")
    outsider = Principal(subject="oidc|relay-outsider", email="relay-outsider@example.test")
    workspace = store.create_workspace(owner, name="Relay WS", slug=f"relay-{uuid4().hex[:8]}")
    workspace_id = str(workspace["id"])
    now = datetime.now(UTC)
    inv_tok = secrets.token_urlsafe(32)
    inv = store.create_invitation(
        workspace_id, owner, email=member.email, role="Viewer",
        token=inv_tok, expires_at=now + timedelta(hours=2), now=now,
    )
    store.redeem_invitation(str(inv["id"]), inv_tok, member, now=now + timedelta(seconds=1))
    runner_token = secrets.token_urlsafe(32)
    runner = store.create_runner_enrollment(
        workspace_id, owner, name="Relay Runner", token=runner_token, now=now
    )
    return {
        "store": store,
        "workspace_id": workspace_id,
        "runner_id": str(runner["id"]),
        "runner_token": runner_token,
        "owner": owner,
        "member": member,
        "outsider": outsider,
    }


def test_relay_schemas_reject_extra_fields_booleans_and_malformed_crypto() -> None:
    expires_at = _iso_ms(datetime.now(UTC) + timedelta(seconds=60))
    valid_req = {
        "device_id": str(uuid4()),
        "run_id": "run-1",
        "approval_version": 0,
        "source_snapshot_hash": "a" * 64,
        "request_id": "b" * 32,
        "expires_at": expires_at,
        "signature": _b64url(b"\x01" * 64),
    }
    parsed = ReviewRelayRequestCreate.model_validate(valid_req)
    assert parsed.approval_version == 0

    for bad_payload in (
        {**valid_req, "title": "CANARY_PLAINTEXT"},
        {**valid_req, "approval_version": False},
        {**valid_req, "approval_version": True},
        {**valid_req, "approval_version": -1},
        {**valid_req, "signature": "not-a-64-byte-sig" * 5},
    ):
        with pytest.raises(ValidationError):
            ReviewRelayRequestCreate.model_validate(bad_payload)

    valid_env = {
        "protocol_version": PROTOCOL_VERSION,
        "binding": {
            "protocol_version": PROTOCOL_VERSION,
            "workspace_id": "1" * 32,
            "runner_id": "2" * 32,
            "member_id": "3" * 64,
            "device_id": valid_req["device_id"],
            "run_id": "run-1",
            "approval_version": 0,
            "source_snapshot_hash": "a" * 64,
            "request_id": "b" * 32,
            "expires_at": expires_at,
        },
        "ephemeral_public_key": _b64url(b"\x04" + b"\x02" * 64),
        "salt": _b64url(b"\x03" * 32),
        "iv": _b64url(b"\x04" * 12),
        "ciphertext": _b64url(b"\x05" * 32),
    }
    assert ReviewRelayEnvelope.model_validate(valid_env)
    with pytest.raises(ValidationError):
        ReviewRelayEnvelope.model_validate({**valid_env, "ephemeral_public_key": _b64url(b"\x02" * 65)})
    with pytest.raises(ValidationError):
        ReviewRelayEnvelope.model_validate({**valid_env, "ciphertext": "plaintext with spaces"})
    with pytest.raises(ValidationError):
        ReviewRelayResponseSubmit.model_validate(
            {
                "request_id": "b" * 32,
                "status": "rejected",
                "error_status": 403,
                "error_code": "CANARY_CUSTOM_ERROR",
            }
        )


def test_control_plane_store_relay_lifecycle_isolation_leases_rotation_and_purge(
    relay_pg_env: dict[str, object],
) -> None:
    store: PostgresControlPlaneStore = relay_pg_env["store"]  # type: ignore[assignment]
    workspace_id = str(relay_pg_env["workspace_id"])
    runner_id = str(relay_pg_env["runner_id"])
    runner_token = str(relay_pg_env["runner_token"])
    owner: Principal = relay_pg_env["owner"]  # type: ignore[assignment]
    member: Principal = relay_pg_env["member"]  # type: ignore[assignment]
    outsider: Principal = relay_pg_env["outsider"]  # type: ignore[assignment]

    now = datetime.now(UTC)
    req_id = "c" * 32
    device_id = str(uuid4())
    req_exp = now + timedelta(seconds=60)
    sig = _b64url(b"\x11" * 64)

    with pytest.raises(WorkspaceNotFound):
        store.create_review_relay_request(
            workspace_id, runner_id, outsider,
            device_id=device_id, run_id="run-1", approval_version=0,
            source_snapshot_hash="a" * 64, request_id=req_id,
            request_expires_at=req_exp, signature=sig, now=now,
        )

    created = store.create_review_relay_request(
        workspace_id, runner_id, owner,
        device_id=device_id, run_id="run-1", approval_version=0,
        source_snapshot_hash="a" * 64, request_id=req_id,
        request_expires_at=req_exp, signature=sig, now=now,
    )
    assert created["status"] == "pending"

    # Duplicate request_id -> 409 conflict
    with pytest.raises(WorkspaceConflict):
        store.create_review_relay_request(
            workspace_id, runner_id, owner,
            device_id=device_id, run_id="run-1", approval_version=0,
            source_snapshot_hash="a" * 64, request_id=req_id,
            request_expires_at=req_exp, signature=sig, now=now,
        )

    # Another workspace member cannot read owner's relay request (404)
    with pytest.raises(WorkspaceNotFound):
        store.get_review_relay_request(workspace_id, member.subject, req_id, now=now)

    # Claim with 10s lease; second worker gets [] while lease active
    claimed = store.claim_pending_review_relay_requests(
        runner_id, runner_token, lease_owner="1" * 32, lease_seconds=10, now=now
    )
    assert len(claimed) == 1
    assert claimed[0]["approval_version"] == 0
    assert store.claim_pending_review_relay_requests(
        runner_id, runner_token, lease_owner="2" * 32, lease_seconds=10, now=now + timedelta(seconds=5)
    ) == []

    # After lease expires (11s), another worker reclaims it
    reclaimed = store.claim_pending_review_relay_requests(
        runner_id, runner_token, lease_owner="2" * 32, lease_seconds=10, now=now + timedelta(seconds=11)
    )
    assert len(reclaimed) == 1
    assert reclaimed[0]["lease_owner"] == "2" * 32

    # Old lease owner cannot overwrite completion
    envelope = {
        "protocol_version": PROTOCOL_VERSION,
        "binding": {
            "protocol_version": PROTOCOL_VERSION,
            "workspace_id": workspace_id,
            "runner_id": runner_id,
            "member_id": "m" * 64,
            "device_id": device_id,
            "run_id": "run-1",
            "approval_version": 0,
            "source_snapshot_hash": "a" * 64,
            "request_id": req_id,
            "expires_at": _iso_ms(req_exp),
        },
        "ephemeral_public_key": _b64url(b"\x04" + b"\x22" * 64),
        "salt": _b64url(b"\x33" * 32),
        "iv": _b64url(b"\x44" * 12),
        "ciphertext": _b64url(b"\x55" * 32),
    }
    with pytest.raises(WorkspaceConflict):
        store.complete_review_relay_request(
            runner_id, runner_token, req_id,
            status="completed", lease_owner="1" * 32, envelope=envelope, now=now + timedelta(seconds=12),
        )

    # Token rotation overlap accepts previous token during 15-min window
    rotated_token = secrets.token_urlsafe(32)
    store.rotate_runner_credential(
        workspace_id, runner_id, owner, token=rotated_token, now=now + timedelta(seconds=12)
    )
    completed = store.complete_review_relay_request(
        runner_id, runner_token, req_id,
        status="completed", lease_owner="2" * 32, envelope=envelope, now=now + timedelta(seconds=13),
    )
    assert completed["status"] == "completed"

    fetched = store.get_review_relay_request(
        workspace_id, owner.subject, req_id, runner_id=runner_id, now=now + timedelta(seconds=14)
    )
    assert fetched["status"] == "completed"
    assert fetched["envelope"] == envelope

    # Expired request becomes 404 and is purged
    with pytest.raises(WorkspaceNotFound):
        store.get_review_relay_request(
            workspace_id, owner.subject, req_id, now=req_exp + timedelta(seconds=1)
        )
    with store._connect() as connection:
        connection.execute(
            "UPDATE cp_review_relay_requests SET expires_at = clock_timestamp() - interval '1 minute'"
        )
    assert store.purge_expired_review_relay_requests() >= 1

    # Rate limit (30/min) -> RateLimitExceeded
    for idx in range(30):
        store.create_review_relay_request(
            workspace_id, runner_id, member,
            device_id=device_id, run_id="run-rl", approval_version=0,
            source_snapshot_hash="a" * 64, request_id=f"{idx:032x}",
            request_expires_at=now + timedelta(seconds=90), signature=sig, now=now,
        )
    with pytest.raises(RateLimitExceeded):
        store.create_review_relay_request(
            workspace_id, runner_id, member,
            device_id=device_id, run_id="run-rl", approval_version=0,
            source_snapshot_hash="a" * 64, request_id="f" * 32,
            request_expires_at=now + timedelta(seconds=90), signature=sig, now=now,
        )

    # Immediate runner revocation blocks runner relay access
    store.revoke_runner(workspace_id, runner_id, owner, now=now + timedelta(seconds=20))
    with pytest.raises(RunnerCredentialInvalid):
        store.claim_pending_review_relay_requests(
            runner_id, rotated_token, now=now + timedelta(seconds=21)
        )


def test_end_to_end_encrypted_relay_zero_canary_leakage_and_tamper_resistance(
    relay_pg_env: dict[str, object],
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
    caplog: pytest.LogCaptureFixture,
) -> None:
    store: PostgresControlPlaneStore = relay_pg_env["store"]  # type: ignore[assignment]
    workspace_id = str(relay_pg_env["workspace_id"])
    runner_id = str(relay_pg_env["runner_id"])
    runner_token = str(relay_pg_env["runner_token"])
    owner: Principal = relay_pg_env["owner"]  # type: ignore[assignment]
    member: Principal = relay_pg_env["member"]  # type: ignore[assignment]
    outsider: Principal = relay_pg_env["outsider"]  # type: ignore[assignment]

    audit_hash_key = "k" * 40
    monkeypatch.setenv("SUPPORT_RUNNER_AUTH_ENABLED", "true")
    monkeypatch.setenv("SUPPORT_WORKSPACE_ID", workspace_id)
    monkeypatch.setenv("SUPPORT_RUNNER_ID", runner_id)
    monkeypatch.setenv("SUPPORT_RUNNER_SESSION_ISSUER", "https://cp.example.test/runner-sessions")
    monkeypatch.setenv("SUPPORT_RUNNER_SESSION_JWKS_URI", "https://cp.example.test/.well-known/jwks.json")
    monkeypatch.setenv("SUPPORT_CONTROL_PLANE_API_URL", "https://cp.example.test")
    monkeypatch.setenv("SUPPORT_CONTROL_PLANE_RUNNER_TOKEN", runner_token)
    monkeypatch.setenv("SUPPORT_RUNNER_ALLOWED_HOSTS", "127.0.0.1,localhost")
    monkeypatch.setenv("SUPPORT_RUNNER_ALLOWED_ORIGINS", "https://cp.example.test")
    monkeypatch.setenv("SUPPORT_RUNNER_AUDIT_HASH_KEY", audit_hash_key)

    auth_config = RunnerAuthConfig.from_env()
    hb_config = RunnerHeartbeatConfig.from_env()
    assert auth_config is not None and hb_config is not None
    member_id = auth_config.actor_id(owner.subject)

    runner_store = LocalStore(tmp_path / "runner-relay.sqlite3")
    runner_store.bind_runner_identity(workspace_id, runner_id)

    now = datetime.now(UTC)
    device_id = str(uuid4())
    ecdh_priv, sig_priv, ecdh_pub_b64, sig_pub_b64 = _make_device_keys()
    runner_store.create_review_device_bootstrap_token(
        runner_id=runner_id, token="bootstrap-relay-secret-token-0123456789",
        created_at=now, expires_at=now + timedelta(minutes=10),
    )
    runner_store.bootstrap_review_device(
        runner_id=runner_id, token="bootstrap-relay-secret-token-0123456789",
        member_id=member_id, device_id=device_id, request_id="1" * 32,
        ecdh_public_key=ecdh_pub_b64, signing_public_key=sig_pub_b64,
        created_at=now, expires_at=now + timedelta(minutes=10), actor_role="Owner",
    )

    canary = "CANARY_RELAY_PLAINTEXT_MUST_NEVER_LEAK"
    ticket = CaseRecord(
        id="SUP-RELAY-0", title=f"{canary} password reset", requester=f"Alice {canary}",
        channel="email", created_at=now.isoformat(), priority="normal",
        category="Access", status="Open",
        body=f"Ticket body with secret {canary}.", impact="One user",
    )
    run = WorkflowResult(
        id="r" * 32, case_id=ticket.id, status="awaiting_human",
        provider_mode="demo", model_name="Synthetic", started_at=now.isoformat(),
        elapsed_ms=10, source_snapshot_hash="a" * 64, approval_version=0,
        score=9.3, rounds=1, candidate_count=1, category="Access",
        urgency="normal", confidence=0.95, evidence=[], plan=[],
        draft=f"Private draft reply containing {canary}.", reviewer_findings=[], stages=[],
    )
    runner_store.save_case(ticket)
    runner_store.save_run(run)

    monkeypatch.setattr(main, "STATE_STORE", runner_store)
    monkeypatch.setattr(main, "_load_active_case", lambda case_id: ticket if case_id == ticket.id else None)

    async def _noop(*_args):
        return None

    monkeypatch.setattr(main, "_require_current_ticket_snapshot", _noop)

    state = {"principal": owner}
    cp_app = create_control_plane_app(store)
    cp_app.dependency_overrides[current_principal] = lambda: state["principal"]

    caplog.set_level(logging.DEBUG)
    with TestClient(cp_app) as cp_client:
        expires_dt = datetime.now(UTC) + timedelta(seconds=60)
        expires_dt = expires_dt.replace(microsecond=(expires_dt.microsecond // 1000) * 1000)
        binding = ReviewEnvelopeBinding(
            workspace_id=workspace_id, runner_id=runner_id, member_id=member_id,
            device_id=device_id, run_id=run.id, approval_version=0,
            source_snapshot_hash=run.source_snapshot_hash, request_id="e" * 32,
            expires_at=expires_dt,
        )
        req_payload = {
            "device_id": device_id,
            "run_id": run.id,
            "approval_version": 0,
            "source_snapshot_hash": run.source_snapshot_hash,
            "request_id": binding.request_id,
            "expires_at": _iso_ms(expires_dt),
            "signature": _sign_binding(sig_priv, binding),
        }

        submitted = cp_client.post(
            f"/api/v1/workspaces/{workspace_id}/runners/{runner_id}/review-relay/requests",
            json=req_payload,
        )
        assert submitted.status_code == 202, submitted.text
        assert submitted.headers["cache-control"] == "no-store"
        assert submitted.headers["pragma"] == "no-cache"
        assert canary not in submitted.text

        pending_poll = cp_client.get(
            f"/api/v1/workspaces/{workspace_id}/review-relay/requests/{binding.request_id}"
        )
        assert pending_poll.status_code == 202
        assert pending_poll.headers["cache-control"] == "no-store"

        # Outsider and other member get 404
        state["principal"] = outsider
        assert cp_client.get(
            f"/api/v1/workspaces/{workspace_id}/review-relay/requests/{binding.request_id}"
        ).status_code == 404
        state["principal"] = member
        assert cp_client.get(
            f"/api/v1/workspaces/{workspace_id}/runners/{runner_id}/review-relay/requests/{binding.request_id}"
        ).status_code == 404
        state["principal"] = owner

        transport = httpx.ASGITransport(app=cp_app)
        relay_result = asyncio.run(
            runner_review_relay.poll_and_process_relay_once(
                hb_config,
                auth_config,
                envelope_builder=main._generate_review_envelope_for_actor,
                transport=transport,
            )
        )
        assert relay_result == {"status": "processed", "processed": 1}

        for poll_url in (
            f"/api/v1/workspaces/{workspace_id}/review-relay/requests/{binding.request_id}",
            f"/api/v1/workspaces/{workspace_id}/runners/{runner_id}/review-relay/requests/{binding.request_id}",
        ):
            completed_poll = cp_client.get(poll_url)
            assert completed_poll.status_code == 200, completed_poll.text
            assert completed_poll.headers["cache-control"] == "no-store"
            assert completed_poll.headers["pragma"] == "no-cache"
            assert canary not in completed_poll.text
            envelope = completed_poll.json()["envelope"]
            decrypted = decrypt_review_envelope_for_test(
                browser_private_key=ecdh_priv,
                envelope=envelope,
                expected_binding=binding,
            )
            assert decrypted["ticket"]["body"] == ticket.body
            assert decrypted["review"]["draft"] == run.draft
            assert decrypted["review"]["approval_version"] == 0

        # Hostile-relay tampering: tampered ciphertext & tampered AAD fail decryption
        tampered_cipher = bytearray(
            base64.urlsafe_b64decode(envelope["ciphertext"] + "=" * (-len(envelope["ciphertext"]) % 4))
        )
        tampered_cipher[0] ^= 0xFF
        with pytest.raises(ReviewEnvelopeInvalid):
            decrypt_review_envelope_for_test(
                browser_private_key=ecdh_priv,
                envelope={**envelope, "ciphertext": _b64url(bytes(tampered_cipher))},
                expected_binding=binding,
            )
        with pytest.raises(ReviewEnvelopeInvalid):
            decrypt_review_envelope_for_test(
                browser_private_key=ecdh_priv,
                envelope=envelope,
                expected_binding=ReviewEnvelopeBinding(
                    workspace_id=workspace_id, runner_id=runner_id, member_id=member_id,
                    device_id=device_id, run_id=run.id, approval_version=1,
                    source_snapshot_hash=run.source_snapshot_hash, request_id=binding.request_id,
                    expires_at=expires_dt,
                ),
            )

        # Hostile-relay tampering: bad signature rejected 401 without plaintext leak
        bad_sig_req = {
            **req_payload,
            "request_id": "f" * 32,
            "signature": _b64url(b"\x99" * 64),
        }
        assert cp_client.post(
            f"/api/v1/workspaces/{workspace_id}/runners/{runner_id}/review-relay/requests",
            json=bad_sig_req,
        ).status_code == 202
        asyncio.run(
            runner_review_relay.poll_and_process_relay_once(
                hb_config,
                auth_config,
                envelope_builder=main._generate_review_envelope_for_actor,
                transport=transport,
            )
        )
        bad_sig_poll = cp_client.get(
            f"/api/v1/workspaces/{workspace_id}/review-relay/requests/{bad_sig_req['request_id']}"
        )
        assert bad_sig_poll.status_code == 401
        assert bad_sig_poll.json()["error_code"] == "invalid_signature"
        assert canary not in bad_sig_poll.text

        # Runner exception leaks zero raw exception strings to CP
        async def exploding_builder(*_args, **_kwargs):
            raise RuntimeError(f"Secret crash details {canary}")

        err_req_id = "d" * 32
        err_binding = ReviewEnvelopeBinding(
            workspace_id=workspace_id, runner_id=runner_id, member_id=member_id,
            device_id=device_id, run_id=run.id, approval_version=0,
            source_snapshot_hash=run.source_snapshot_hash, request_id=err_req_id,
            expires_at=expires_dt,
        )
        assert cp_client.post(
            f"/api/v1/workspaces/{workspace_id}/runners/{runner_id}/review-relay/requests",
            json={
                **req_payload,
                "request_id": err_req_id,
                "signature": _sign_binding(sig_priv, err_binding),
            },
        ).status_code == 202
        asyncio.run(
            runner_review_relay.poll_and_process_relay_once(
                hb_config,
                auth_config,
                envelope_builder=exploding_builder,
                transport=transport,
            )
        )
        err_poll = cp_client.get(
            f"/api/v1/workspaces/{workspace_id}/review-relay/requests/{err_req_id}"
        )
        assert err_poll.status_code == 500
        assert err_poll.json()["error_code"] == "upstream_error"
        assert canary not in err_poll.text

    # Assert canary never appeared in CP logs or any public Postgres table in CP DB
    assert canary not in caplog.text
    with store._connect() as conn:
        tables = [
            row["tablename"]
            for row in conn.execute(
                "SELECT tablename FROM pg_tables WHERE schemaname='public'"
            ).fetchall()
        ]
        for table in tables:
            rows = conn.execute(f'SELECT row_to_json(t)::text AS row_text FROM "{table}" AS t').fetchall()
            for row in rows:
                assert canary not in (row["row_text"] or ""), f"Canary leaked in table {table}"


def test_ssl_verify_context_honors_ssl_cert_file_even_with_trust_env_false(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    cryptography = pytest.importorskip("cryptography")
    assert cryptography is not None
    from cryptography import x509
    from cryptography.hazmat.primitives import hashes, serialization
    from cryptography.hazmat.primitives.asymmetric import rsa
    from cryptography.x509.oid import NameOID

    key = rsa.generate_private_key(public_exponent=65537, key_size=2048)
    subject = issuer = x509.Name([x509.NameAttribute(NameOID.COMMON_NAME, "Synthetic Test CA")])
    now = datetime.now(UTC)
    cert = (
        x509.CertificateBuilder()
        .subject_name(subject)
        .issuer_name(issuer)
        .public_key(key.public_key())
        .serial_number(x509.random_serial_number())
        .not_valid_before(now - timedelta(days=1))
        .not_valid_after(now + timedelta(days=1))
        .add_extension(x509.BasicConstraints(ca=True, path_length=None), critical=True)
        .sign(key, hashes.SHA256())
    )
    ca_file = tmp_path / "custom-ca.pem"
    ca_file.write_bytes(cert.public_bytes(serialization.Encoding.PEM))

    monkeypatch.setenv("SSL_CERT_FILE", str(ca_file))
    monkeypatch.delenv("SSL_CERT_DIR", raising=False)
    ctx = http_ssl.ssl_verify_context()
    assert isinstance(ctx, ssl.SSLContext)
    # Only our custom CA is loaded when SSL_CERT_FILE points to ca_file
    assert ctx.cert_store_stats()["x509_ca"] == 1

    # Verify httpx.AsyncClient accepts verify=ssl_verify_context() alongside trust_env=False
    client = httpx.AsyncClient(trust_env=False, verify=ctx)
    assert client is not None
    asyncio.run(client.aclose())
