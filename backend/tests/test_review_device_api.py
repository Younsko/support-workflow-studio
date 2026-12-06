from __future__ import annotations

import asyncio
import base64
from datetime import UTC, datetime, timedelta
from uuid import uuid4

import pytest
from app import main
from app.review_crypto import (
    ReviewEnvelopeBinding,
    canonical_associated_data,
    decrypt_review_envelope_for_test,
)
from app.schemas import CaseRecord, WorkflowResult
from app.store import LocalStore, ReviewEnvelopeRateLimitExceeded
from fastapi.testclient import TestClient

_ACTOR = {
    "workspace_id": "a" * 32,
    "runner_id": "b" * 32,
    "actor_id": "c" * 64,
    "role": "Viewer",
}
_DEVICE_ID = "10000000-0000-4000-8000-000000000001"
_APPROVER_DEVICE_ID = "10000000-0000-4000-8000-000000000002"
_KEY = "A" * 87
_SIGNATURE = "B" * 86


def _expiry() -> str:
    return (
        (datetime.now(UTC) + timedelta(minutes=5))
        .replace(microsecond=0)
        .isoformat()
        .replace("+00:00", "Z")
    )


class _ReviewStore:
    def __init__(self) -> None:
        self.calls: list[tuple[str, dict[str, object]]] = []

    def list_review_devices(self, *, runner_id: str, member_id: str | None = None):
        self.calls.append(("list", {"runner_id": runner_id, "member_id": member_id}))
        return []

    def enroll_review_device(self, **values):
        self.calls.append(("enroll", values))
        return {"device_id": values["device_id"], "status": "pending"}

    def get_review_device(self, *, runner_id: str, device_id: str):
        if device_id == _DEVICE_ID:
            return {
                "device_id": device_id,
                "request_id": "d" * 32,
                "status": "pending",
                "ecdh_public_key": _KEY,
                "signing_public_key": _KEY,
            }
        if device_id == _APPROVER_DEVICE_ID:
            return {
                "device_id": device_id,
                "member_id": _ACTOR["actor_id"],
                "status": "approved",
                "ecdh_public_key": _KEY,
                "signing_public_key": _KEY,
            }
        return None

    def approve_review_device(self, **values):
        self.calls.append(("approve", values))
        return {"device_id": values["device_id"], "status": "approved"}

    def load_run(self, _run_id: str):
        return _review_run()

    def claim_review_envelope_request(self, **values):
        self.calls.append(("claim_envelope", values))
        return True


def _registration_body() -> dict[str, str]:
    return {
        "device_id": _DEVICE_ID,
        "request_id": "e" * 32,
        "expires_at": _expiry(),
        "ecdh_public_key": _KEY,
        "signing_public_key": _KEY,
        "signature": _SIGNATURE,
    }


def _review_run() -> WorkflowResult:
    return WorkflowResult(
        id="f" * 32, case_id="SUP-4821", status="awaiting_human",
        provider_mode="demo", model_name="Synthetic", started_at=_expiry(),
        elapsed_ms=0, source_snapshot_hash="a" * 64, approval_version=2,
        score=9.2, rounds=1, candidate_count=1, category="Access",
        urgency="normal", confidence=0.9, evidence=[], plan=[], draft="Synthetic reviewed reply.",
        reviewer_findings=[], stages=[],
    )


def test_remote_run_projection_removes_private_content_but_local_projection_is_unchanged() -> None:
    run = _review_run().model_copy(update={
        "evidence": [{"id": "KB-PRIVATE", "title": "Private source", "excerpt": "Ticket-derived excerpt"}],
        "plan": ["Private investigation step"],
        "plan_reviews": [{"findings": ["Private plan finding"]}],
        "draft": "Private customer reply",
        "verifier_findings": ["Private verifier finding"],
        "reviewer_findings": [{"lane": "Private reviewer", "findings": ["Private finding"]}],
        "work_lanes": [{"finding": "Private investigation"}],
        "council_options": [{"proposal": "Private proposal"}],
        "stages": [{"detail": "Private stage detail"}],
        "human_decision": "Private decision note",
    })

    assert main._run_for_browser(run, private=False) is run
    remote = main._run_for_browser(run, private=True)
    assert remote.draft == ""
    assert remote.evidence == []
    assert remote.plan == []
    assert remote.plan_reviews == []
    assert remote.verifier_findings == []
    assert remote.reviewer_findings == []
    assert remote.work_lanes == []
    assert remote.council_options == []
    assert remote.stages == []
    assert remote.human_decision is None
    assert remote.score == 0
    assert remote.category == ""
    assert remote.urgency == ""
    assert remote.support_level is None
    assert remote.support_route_reason == ""
    assert remote.confidence == 0
    assert remote.id == run.id
    assert remote.approval_version == run.approval_version


def test_remote_case_projection_removes_ticket_content_while_local_projection_is_unchanged(monkeypatch) -> None:
    case = CaseRecord(
        id="SUP-4821", title="Private subject", requester="Private person",
        channel="email", created_at=_expiry(), priority="High",
        category="Private category", status="Open", body="Private body",
        impact="Private impact", tags=["sensitive-tag"], source="jira-service-management",
        external_key="SEC-4821",
    )

    assert main._case_for_browser(case, private=False) is case
    remote = main._case_for_browser(case, private=True)
    assert remote.title == ""
    assert remote.requester == ""
    assert remote.category == ""
    assert remote.body == ""
    assert remote.impact == ""
    assert remote.tags == []
    assert remote.external_key is None
    assert remote.id == case.id
    assert remote.status == case.status
    assert remote.priority == case.priority

    monkeypatch.setattr(main, "_private_browser_request", lambda request: request is True)
    monkeypatch.setattr(main, "_case_snapshot", lambda: {case.id: case})
    listed = asyncio.run(main.list_cases(True))
    assert listed == [remote]


def test_private_browser_does_not_receive_ticket_derived_product_signals(monkeypatch) -> None:
    monkeypatch.setattr(main, "_private_browser_request", lambda request: request is True)

    assert asyncio.run(main.product_signals(True)) == []


def test_run_event_timeline_uses_a_direct_durable_lookup(monkeypatch) -> None:
    class EventStore:
        def load_run(self, run_id: str):
            return _review_run() if run_id == _review_run().id else None

        def list_run_events(self, run_id: str):
            return [{"run_id": run_id, "event_type": "workflow.started"}]

    monkeypatch.setattr(main, "STATE_STORE", EventStore())
    monkeypatch.setattr(main, "_run_snapshot", lambda: pytest.fail("timeline must not load every run"))

    events = asyncio.run(main.workflow_run_events(_review_run().id))
    assert events == [{"run_id": _review_run().id, "event_type": "workflow.started"}]


def test_latest_workflow_uses_a_direct_workspace_store_lookup(monkeypatch) -> None:
    run = _review_run()

    class LatestRunStore:
        def load_latest_run_for_case(self, case_id: str):
            return run if case_id == run.case_id else None

    monkeypatch.setattr(main, "STATE_STORE", LatestRunStore())
    monkeypatch.setattr(main, "_run_snapshot", lambda: pytest.fail("latest run must not scan all runs"))

    assert asyncio.run(main.latest_workflow(run.case_id)) == run


def _envelope_request() -> dict[str, object]:
    return {
        "device_id": _DEVICE_ID,
        "run_id": "f" * 32,
        "approval_version": 2,
        "source_snapshot_hash": "a" * 64,
        "request_id": "c" * 32,
        "expires_at": (datetime.now(UTC) + timedelta(seconds=60)).isoformat(timespec="milliseconds").replace("+00:00", "Z"),
        "signature": _SIGNATURE,
    }


def test_review_device_endpoints_bind_identity_and_mark_responses_private(monkeypatch) -> None:
    store = _ReviewStore()
    monkeypatch.setattr(main, "STATE_STORE", store)
    monkeypatch.setattr(main, "_review_device_actor", lambda _request: dict(_ACTOR))
    monkeypatch.setattr(main, "validate_review_device_public_key", lambda _key: None)
    monkeypatch.setattr(main, "_verify_review_device_signature", lambda **_kwargs: None)
    client = TestClient(main.app)

    listed = client.get("/api/review/devices")
    assert listed.status_code == 200
    assert listed.headers["cache-control"] == "no-store"
    assert store.calls[-1] == ("list", {"runner_id": _ACTOR["runner_id"], "member_id": _ACTOR["actor_id"]})

    enrolled = client.post("/api/review/devices", json=_registration_body())
    assert enrolled.status_code == 202
    assert enrolled.headers["cache-control"] == "no-store"
    assert enrolled.json()["device"]["status"] == "pending"
    name, enrollment = store.calls[-1]
    assert name == "enroll"
    assert enrollment["member_id"] == _ACTOR["actor_id"]
    assert enrollment["runner_id"] == _ACTOR["runner_id"]
    assert enrollment["actor_role"] == "Viewer"


def test_review_device_approval_requires_trusted_approver_and_current_request(monkeypatch) -> None:
    store = _ReviewStore()
    monkeypatch.setattr(main, "STATE_STORE", store)
    monkeypatch.setattr(main, "_review_device_actor", lambda _request: {**_ACTOR, "role": "Admin"})
    monkeypatch.setattr(main, "validate_review_device_public_key", lambda _key: None)
    verified: list[dict[str, object]] = []
    monkeypatch.setattr(main, "_verify_review_device_signature", lambda **kwargs: verified.append(kwargs))
    client = TestClient(main.app)
    response = client.post(
        f"/api/review/devices/{_DEVICE_ID}/approve",
        json={
            "approver_device_id": _APPROVER_DEVICE_ID,
            "request_id": "d" * 32,
            "expires_at": _expiry(),
            "signature": _SIGNATURE,
        },
    )
    assert response.status_code == 200
    assert response.headers["cache-control"] == "no-store"
    assert verified[0]["statement"]["operation"] == "approve"
    assert verified[0]["statement"]["device_id"] == _APPROVER_DEVICE_ID
    name, approval = store.calls[-1]
    assert name == "approve"
    assert approval["approver_device_id"] == _APPROVER_DEVICE_ID
    assert approval["approver_role"] == "Admin"

    stale = client.post(
        f"/api/review/devices/{_DEVICE_ID}/approve",
        json={
            "approver_device_id": _APPROVER_DEVICE_ID,
            "request_id": "f" * 32,
            "expires_at": _expiry(),
            "signature": _SIGNATURE,
        },
    )
    assert stale.status_code == 409


def test_review_device_endpoints_reject_requests_without_authenticated_actor(monkeypatch) -> None:
    monkeypatch.setattr(main, "STATE_STORE", _ReviewStore())
    client = TestClient(main.app)
    response = client.get("/api/review/devices")
    assert response.status_code == 401


@pytest.mark.parametrize("status", ["awaiting_human", "approved", "edited"])
def test_private_review_envelope_checks_binding_freshness_and_durable_replay(monkeypatch, status: str) -> None:
    store = _ReviewStore()
    store.load_run = lambda _run_id: _review_run().model_copy(update={"status": status})
    monkeypatch.setattr(main, "STATE_STORE", store)
    monkeypatch.setattr(main, "_review_device_actor", lambda _request: dict(_ACTOR))
    case_reads: list[str] = []
    monkeypatch.setattr(main, "_load_active_case", lambda case_id: case_reads.append(case_id) or CaseRecord(
        id="SUP-4821", title="Synthetic title", requester="User", channel="email",
        created_at=_expiry(), priority="normal", category="Access", status="Open",
        body="Synthetic ticket content for encrypted review.", impact="One user",
    ))
    monkeypatch.setattr(main, "_require_current_ticket_snapshot", lambda *_args: _async_noop())
    monkeypatch.setattr(main, "decode_review_device_bytes", lambda value, _length: value.encode())
    monkeypatch.setattr(main, "verify_review_request_signature", lambda **_kwargs: True)
    encrypted: list[dict[str, object]] = []
    monkeypatch.setattr(main, "create_review_envelope", lambda **values: encrypted.append(values) or {"protocol_version": "sws-review-v1"})
    store.get_review_device = lambda **_kwargs: {
        "device_id": _DEVICE_ID, "member_id": _ACTOR["actor_id"],
        "status": "approved", "signing_public_key": _KEY, "ecdh_public_key": _KEY,
    }
    client = TestClient(main.app)

    response = client.post("/api/review/envelopes", json=_envelope_request())
    assert response.status_code == 200
    assert response.headers["cache-control"] == "no-store"
    assert response.headers["pragma"] == "no-cache"
    assert response.json() == {"envelope": {"protocol_version": "sws-review-v1"}}
    assert encrypted[0]["payload"]["ticket"]["body"] == "Synthetic ticket content for encrypted review."
    assert encrypted[0]["payload"]["review"]["draft"] == "Synthetic reviewed reply."
    assert encrypted[0]["payload"]["review"]["status"] == status
    name, claim = store.calls[-1]
    assert name == "claim_envelope"
    assert claim["member_id"] == _ACTOR["actor_id"]
    assert claim["run_id"] == "f" * 32
    assert case_reads == ["SUP-4821", "SUP-4821"]

    store.claim_review_envelope_request = lambda **_values: False
    replay = client.post("/api/review/envelopes", json=_envelope_request())
    assert replay.status_code == 409
    assert case_reads == ["SUP-4821", "SUP-4821"]
    assert len(encrypted) == 1

    def rate_limited(**_values):
        raise ReviewEnvelopeRateLimitExceeded(7)

    store.claim_review_envelope_request = rate_limited
    throttled = client.post("/api/review/envelopes", json=_envelope_request())
    assert throttled.status_code == 429
    assert throttled.headers["retry-after"] == "7"
    assert case_reads == ["SUP-4821", "SUP-4821"]
    assert len(encrypted) == 1


async def _async_noop() -> None:
    return None


def test_private_review_endpoint_encrypts_the_exact_review_for_approved_device(monkeypatch, tmp_path) -> None:
    serialization = pytest.importorskip("cryptography.hazmat.primitives.serialization")
    ec = pytest.importorskip("cryptography.hazmat.primitives.asymmetric.ec")
    hashes = pytest.importorskip("cryptography.hazmat.primitives.hashes")
    utils = pytest.importorskip("cryptography.hazmat.primitives.asymmetric.utils")

    actor = {**_ACTOR, "role": "Owner"}
    store = LocalStore(tmp_path / "private-review-endpoint.sqlite3")
    store.bind_runner_identity(actor["workspace_id"], actor["runner_id"])
    now = datetime.now(UTC)
    device_id = str(uuid4())
    ecdh_private_key = ec.generate_private_key(ec.SECP256R1())
    signing_private_key = ec.generate_private_key(ec.SECP256R1())
    ecdh_public_bytes = ecdh_private_key.public_key().public_bytes(
        serialization.Encoding.X962, serialization.PublicFormat.UncompressedPoint
    )
    signing_public_bytes = signing_private_key.public_key().public_bytes(
        serialization.Encoding.X962, serialization.PublicFormat.UncompressedPoint
    )
    encode = lambda value: base64.urlsafe_b64encode(value).decode("ascii").rstrip("=")
    store.create_review_device_bootstrap_token(
        runner_id=actor["runner_id"], token="private-review-endpoint-one-time-bootstrap",
        created_at=now, expires_at=now + timedelta(minutes=10),
    )
    store.bootstrap_review_device(
        runner_id=actor["runner_id"], token="private-review-endpoint-one-time-bootstrap",
        member_id=actor["actor_id"], device_id=device_id, request_id="1" * 32,
        ecdh_public_key=encode(ecdh_public_bytes), signing_public_key=encode(signing_public_bytes),
        created_at=now, expires_at=now + timedelta(minutes=20), actor_role="Owner",
    )
    run = WorkflowResult(
        id="f" * 32, case_id="SUP-4821", status="awaiting_human",
        provider_mode="demo", model_name="Synthetic", started_at=now.isoformat(),
        elapsed_ms=0, source_snapshot_hash="a" * 64, approval_version=2,
        score=9.2, rounds=1, candidate_count=1, category="Access",
        urgency="normal", confidence=0.9, evidence=[], plan=[],
        draft="Synthetic reviewed reply only.", reviewer_findings=[], stages=[],
    )
    store.save_run(run)
    ticket = CaseRecord(
        id="SUP-4821", title="Fictional access request", requester="Synthetic user",
        channel="email", created_at=now.isoformat(), priority="normal", category="Access",
        status="Open", body="Synthetic ticket body for encryption verification.", impact="One fictional user",
    )
    expires_at = (now + timedelta(seconds=60)).isoformat(timespec="milliseconds").replace("+00:00", "Z")
    binding = ReviewEnvelopeBinding(
        workspace_id=actor["workspace_id"], runner_id=actor["runner_id"],
        member_id=actor["actor_id"], device_id=device_id, run_id=run.id,
        approval_version=run.approval_version, source_snapshot_hash=run.source_snapshot_hash,
        request_id="2" * 32, expires_at=datetime.fromisoformat(expires_at),
    )
    der_signature = signing_private_key.sign(
        canonical_associated_data(binding), ec.ECDSA(hashes.SHA256())
    )
    r_value, s_value = utils.decode_dss_signature(der_signature)
    signature = encode(r_value.to_bytes(32, "big") + s_value.to_bytes(32, "big"))
    monkeypatch.setattr(main, "STATE_STORE", store)
    monkeypatch.setattr(main, "_review_device_actor", lambda _request: dict(actor))
    monkeypatch.setattr(main, "_load_active_case", lambda _case_id: ticket)
    monkeypatch.setattr(main, "_require_current_ticket_snapshot", lambda *_args: _async_noop())
    client = TestClient(main.app)

    response = client.post("/api/review/envelopes", json={
        "device_id": device_id, "run_id": run.id,
        "approval_version": run.approval_version,
        "source_snapshot_hash": run.source_snapshot_hash,
        "request_id": binding.request_id, "expires_at": expires_at,
        "signature": signature,
    })

    assert response.status_code == 200
    body = response.json()
    assert "Synthetic ticket body" not in str(body)
    assert "Synthetic reviewed reply" not in str(body)
    envelope = body["envelope"]
    clear = decrypt_review_envelope_for_test(
        browser_private_key=ecdh_private_key, envelope=envelope, expected_binding=binding,
    )
    assert clear["ticket"]["body"] == ticket.body
    assert clear["review"]["draft"] == run.draft

    replay = client.post("/api/review/envelopes", json={
        "device_id": device_id, "run_id": run.id,
        "approval_version": run.approval_version,
        "source_snapshot_hash": run.source_snapshot_hash,
        "request_id": binding.request_id, "expires_at": expires_at,
        "signature": signature,
    })
    assert replay.status_code == 409


def test_private_review_envelope_accepts_approval_version_zero_and_rejects_negative_or_bool(
    monkeypatch, tmp_path
) -> None:
    serialization = pytest.importorskip("cryptography.hazmat.primitives.serialization")
    ec = pytest.importorskip("cryptography.hazmat.primitives.asymmetric.ec")
    hashes = pytest.importorskip("cryptography.hazmat.primitives.hashes")
    utils = pytest.importorskip("cryptography.hazmat.primitives.asymmetric.utils")

    actor = {**_ACTOR, "role": "Owner"}
    store = LocalStore(tmp_path / "private-review-v0.sqlite3")
    store.bind_runner_identity(actor["workspace_id"], actor["runner_id"])
    now = datetime.now(UTC)
    device_id = str(uuid4())
    ecdh_private_key = ec.generate_private_key(ec.SECP256R1())
    signing_private_key = ec.generate_private_key(ec.SECP256R1())
    ecdh_public_bytes = ecdh_private_key.public_key().public_bytes(
        serialization.Encoding.X962, serialization.PublicFormat.UncompressedPoint
    )
    signing_public_bytes = signing_private_key.public_key().public_bytes(
        serialization.Encoding.X962, serialization.PublicFormat.UncompressedPoint
    )
    encode = lambda value: base64.urlsafe_b64encode(value).decode("ascii").rstrip("=")
    store.create_review_device_bootstrap_token(
        runner_id=actor["runner_id"], token="v0-bootstrap-token-0123456789abcdef",
        created_at=now, expires_at=now + timedelta(minutes=10),
    )
    store.bootstrap_review_device(
        runner_id=actor["runner_id"], token="v0-bootstrap-token-0123456789abcdef",
        member_id=actor["actor_id"], device_id=device_id, request_id="1" * 32,
        ecdh_public_key=encode(ecdh_public_bytes), signing_public_key=encode(signing_public_bytes),
        created_at=now, expires_at=now + timedelta(minutes=20), actor_role="Owner",
    )
    run = WorkflowResult(
        id="9" * 32, case_id="SUP-V0", status="awaiting_human",
        provider_mode="demo", model_name="Synthetic", started_at=now.isoformat(),
        elapsed_ms=0, source_snapshot_hash="a" * 64, approval_version=0,
        score=9.2, rounds=1, candidate_count=1, category="Access",
        urgency="normal", confidence=0.9, evidence=[], plan=[],
        draft="Unedited awaiting_human draft.", reviewer_findings=[], stages=[],
    )
    store.save_run(run)
    ticket = CaseRecord(
        id="SUP-V0", title="Version zero case", requester="Synthetic user",
        channel="email", created_at=now.isoformat(), priority="normal", category="Access",
        status="Open", body="Initial body.", impact="One user",
    )
    expires_at = (now + timedelta(seconds=60)).isoformat(timespec="milliseconds").replace("+00:00", "Z")
    binding = ReviewEnvelopeBinding(
        workspace_id=actor["workspace_id"], runner_id=actor["runner_id"],
        member_id=actor["actor_id"], device_id=device_id, run_id=run.id,
        approval_version=0, source_snapshot_hash=run.source_snapshot_hash,
        request_id="3" * 32, expires_at=datetime.fromisoformat(expires_at),
    )
    der_signature = signing_private_key.sign(
        canonical_associated_data(binding), ec.ECDSA(hashes.SHA256())
    )
    r_value, s_value = utils.decode_dss_signature(der_signature)
    signature = encode(r_value.to_bytes(32, "big") + s_value.to_bytes(32, "big"))
    monkeypatch.setattr(main, "STATE_STORE", store)
    monkeypatch.setattr(main, "_review_device_actor", lambda _request: dict(actor))
    monkeypatch.setattr(main, "_load_active_case", lambda _case_id: ticket)
    monkeypatch.setattr(main, "_require_current_ticket_snapshot", lambda *_args: _async_noop())
    client = TestClient(main.app)

    ok_resp = client.post("/api/review/envelopes", json={
        "device_id": device_id, "run_id": run.id,
        "approval_version": 0, "source_snapshot_hash": run.source_snapshot_hash,
        "request_id": binding.request_id, "expires_at": expires_at,
        "signature": signature,
    })
    assert ok_resp.status_code == 200, ok_resp.text
    clear = decrypt_review_envelope_for_test(
        browser_private_key=ecdh_private_key,
        envelope=ok_resp.json()["envelope"],
        expected_binding=binding,
    )
    assert clear["review"]["approval_version"] == 0

    for bad_version in (-1, False, True):
        bad_resp = client.post("/api/review/envelopes", json={
            "device_id": device_id, "run_id": run.id,
            "approval_version": bad_version,
            "source_snapshot_hash": run.source_snapshot_hash,
            "request_id": "4" * 32, "expires_at": expires_at,
            "signature": signature,
        })
        assert bad_resp.status_code == 422


def test_review_device_revoke_cross_member_matrix_and_bootstrap_conflict(
    monkeypatch, tmp_path
) -> None:
    store = LocalStore(tmp_path / "device-revoke-matrix.sqlite3")
    store.bind_runner_identity(_ACTOR["workspace_id"], _ACTOR["runner_id"])
    now = datetime.now(UTC)
    owner_actor = {**_ACTOR, "actor_id": "1" * 64, "role": "Owner"}
    admin_actor = {**_ACTOR, "actor_id": "2" * 64, "role": "Admin"}
    viewer_a = {**_ACTOR, "actor_id": "3" * 64, "role": "Viewer"}
    viewer_b = {**_ACTOR, "actor_id": "4" * 64, "role": "Viewer"}

    owner_dev = str(uuid4())
    viewer_a_dev = str(uuid4())
    viewer_b_dev = str(uuid4())
    store.create_review_device_bootstrap_token(
        runner_id=_ACTOR["runner_id"], token="matrix-bootstrap-token-0123456789abc",
        created_at=now, expires_at=now + timedelta(minutes=10),
    )
    store.bootstrap_review_device(
        runner_id=_ACTOR["runner_id"], token="matrix-bootstrap-token-0123456789abc",
        member_id=owner_actor["actor_id"], device_id=owner_dev, request_id="1" * 32,
        ecdh_public_key=_KEY, signing_public_key=_KEY,
        created_at=now, expires_at=now + timedelta(minutes=10), actor_role="Owner",
    )
    for dev_id, mem_id, req_hex in (
        (viewer_a_dev, viewer_a["actor_id"], "2" * 32),
        (viewer_b_dev, viewer_b["actor_id"], "3" * 32),
    ):
        store.enroll_review_device(
            runner_id=_ACTOR["runner_id"], member_id=mem_id,
            device_id=dev_id, request_id=req_hex,
            ecdh_public_key=_KEY, signing_public_key=_KEY,
            created_at=now, expires_at=now + timedelta(minutes=10), actor_role="Viewer",
        )
        store.approve_review_device(
            runner_id=_ACTOR["runner_id"], device_id=dev_id, request_id=req_hex,
            approver_device_id=owner_dev, approver_member_id=owner_actor["actor_id"],
            approver_role="Owner", now=now,
        )

    current_actor = {"value": viewer_a}
    monkeypatch.setattr(main, "STATE_STORE", store)
    monkeypatch.setattr(main, "_review_device_actor", lambda _request: dict(current_actor["value"]))
    monkeypatch.setattr(main, "validate_review_device_public_key", lambda _key: None)
    monkeypatch.setattr(main, "_verify_review_device_signature", lambda **_kwargs: None)
    client = TestClient(main.app)

    # Viewer A cannot revoke Viewer B's device -> 403
    assert client.post(f"/api/review/devices/{viewer_b_dev}/revoke").status_code == 403
    # Viewer A can revoke own device -> 200
    own_revoke = client.post(f"/api/review/devices/{viewer_a_dev}/revoke")
    assert own_revoke.status_code == 200
    assert own_revoke.json()["device"]["status"] == "revoked"
    # Admin can revoke Viewer B's device -> 200
    current_actor["value"] = admin_actor
    admin_revoke = client.post(f"/api/review/devices/{viewer_b_dev}/revoke")
    assert admin_revoke.status_code == 200
    assert admin_revoke.json()["device"]["status"] == "revoked"

    # Bootstrap fails with 409 when an approved device already exists
    current_actor["value"] = owner_actor
    with pytest.raises(ValueError, match="already trusted"):
        store.create_review_device_bootstrap_token(
            runner_id=_ACTOR["runner_id"], token="matrix-bootstrap-token-second-0123456",
            created_at=now, expires_at=now + timedelta(minutes=10),
        )
    second_boot = client.post(
        "/api/review/devices/bootstrap",
        json={
            "device_id": str(uuid4()),
            "request_id": "4" * 32,
            "expires_at": _expiry(),
            "ecdh_public_key": _KEY,
            "signing_public_key": _KEY,
            "signature": _SIGNATURE,
            "token": "matrix-bootstrap-token-0123456789abc",
        },
    )
    assert second_boot.status_code == 409
