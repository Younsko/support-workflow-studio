from __future__ import annotations

import json
from datetime import UTC, datetime

import httpx
import pytest
from app import runner_audit_dispatch
from app.runner_audit_dispatch import dispatch_once
from app.runner_heartbeat import RunnerHeartbeatConfig


@pytest.mark.asyncio
async def test_dispatch_loop_refreshes_shared_settings_before_each_cycle(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    class StopLoop(BaseException):
        pass

    refreshed: list[bool] = []

    def refresh() -> None:
        refreshed.append(True)

    async def stop_after_cycle(_delay: float) -> None:
        raise StopLoop

    monkeypatch.setattr(
        runner_audit_dispatch.RunnerHeartbeatConfig,
        "from_env",
        staticmethod(lambda: None),
    )
    monkeypatch.setattr(runner_audit_dispatch.asyncio, "sleep", stop_after_cycle)

    with pytest.raises(StopLoop):
        await runner_audit_dispatch.dispatch_loop(
            lambda: None,
            {"enabled": False},
            refresh_configuration=refresh,
        )

    assert refreshed == [True]


def _config() -> RunnerHeartbeatConfig:
    return RunnerHeartbeatConfig(
        api_url="https://control.example.test",
        runner_id="a" * 32,
        token="synthetic-runner-token-" + "x" * 24,
        interval_seconds=60,
    )


def _event(event_id: str = "b" * 32) -> dict[str, object]:
    return {
        "sequence": 1,
        "event_id": event_id,
        "run_id": "run-1",
        "case_id": "CASE-1",
        "event_type": "decision.approved",
        "occurred_at": "2026-11-26T12:00:00+00:00",
        "from_status": "awaiting_human",
        "to_status": "approved",
        "decision_version": 1,
        "attempts": 2,
        "lease_token": "c" * 32,
        "ticket_body": "must never be delivered",
        "draft": "must never be delivered",
    }


class FakeStore:
    def __init__(self, events: list[dict[str, object]]) -> None:
        self.events = events
        self.acked: list[tuple[str, str, datetime]] = []
        self.released: list[tuple[str, str, str | None]] = []
        self.authorization_paused: list[str] = []

    def claim_run_event_outbox(self, **kwargs):
        self.claim = kwargs
        return self.events

    def acknowledge_run_event_outbox(self, event_id, lease_token, now):
        self.acked.append((event_id, lease_token, now))
        return True

    def release_run_event_outbox(
        self, event_id, lease_token, *, now, available_at, error_code=None,
        pause_authorization=False,
    ):
        assert available_at >= now
        self.released.append((event_id, lease_token, error_code))
        if pause_authorization:
            self.authorization_paused.append(event_id)
        return True


@pytest.mark.asyncio
async def test_dispatch_sends_only_safe_fields_and_acks_server_accepted_id() -> None:
    event = _event()
    store = FakeStore([event])
    captured: list[httpx.Request] = []

    def respond(request: httpx.Request) -> httpx.Response:
        captured.append(request)
        return httpx.Response(200, json={"accepted_event_ids": ["b" * 32]})

    outcome = await dispatch_once(
        _config(), store, transport=httpx.MockTransport(respond)
    )

    assert outcome == {"status": "delivered", "claimed": 1, "delivered": 1, "released": 0}
    assert store.claim["lease_owner"] == "a" * 32
    assert store.acked[0][:2] == ("b" * 32, "c" * 32)
    assert store.released == []
    request = captured[0]
    assert request.method == "POST"
    assert request.url == "https://control.example.test/api/v1/runners/" + "a" * 32 + "/events"
    assert request.headers["x-runner-token"] == _config().token
    payload = json.loads(request.content)
    assert payload == {
        "events": [
            {
                "sequence": 1,
                "event_id": "b" * 32,
                "run_id": "run-1",
                "case_id": "CASE-1",
                "event_type": "decision.approved",
                "occurred_at": "2026-11-26T12:00:00+00:00",
                "from_status": "awaiting_human",
                "to_status": "approved",
                "decision_version": 1,
            }
        ]
    }
    assert b"must never be delivered" not in request.content
    assert b"lease_token" not in request.content
    assert b"attempts" not in request.content


@pytest.mark.asyncio
async def test_dispatch_releases_unaccepted_events_for_idempotent_retry() -> None:
    accepted_id = "b" * 32
    unaccepted_id = "d" * 32
    store = FakeStore([_event(accepted_id), _event(unaccepted_id)])
    transport = httpx.MockTransport(
        lambda _request: httpx.Response(207, json={"accepted_event_ids": [accepted_id]})
    )

    outcome = await dispatch_once(_config(), store, transport=transport)

    assert outcome == {"status": "partial", "claimed": 2, "delivered": 1, "released": 1}
    assert [entry[0] for entry in store.acked] == [accepted_id]
    assert store.released == [(unaccepted_id, "c" * 32, "not_accepted")]


@pytest.mark.asyncio
async def test_dispatch_releases_all_events_on_remote_error_without_leaking_body() -> None:
    store = FakeStore([_event()])
    transport = httpx.MockTransport(
        lambda _request: httpx.Response(503, text="private server error with data")
    )
    timestamp = datetime(2026, 11, 26, tzinfo=UTC)

    outcome = await dispatch_once(_config(), store, transport=transport, now=timestamp)

    assert outcome["status"] == "rejected"
    assert outcome["http_status"] == 503
    assert store.acked == []
    assert store.released == [("b" * 32, "c" * 32, "remote_rejected")]


@pytest.mark.parametrize("status_code", [401, 403])
@pytest.mark.asyncio
async def test_dispatch_pauses_claims_after_runner_authorization_is_revoked(status_code: int) -> None:
    store = FakeStore([_event()])
    transport = httpx.MockTransport(lambda _request: httpx.Response(status_code))

    outcome = await dispatch_once(
        _config(), store, transport=transport,
        now=datetime(2026, 11, 26, tzinfo=UTC),
    )

    assert outcome == {
        "status": "authorization_paused",
        "http_status": status_code,
        "claimed": 1,
        "delivered": 0,
        "released": 1,
        "paused": 1,
    }
    assert store.released == [("b" * 32, "c" * 32, "authorization_denied")]
    assert store.authorization_paused == ["b" * 32]
    assert store.acked == []


@pytest.mark.asyncio
async def test_dispatch_does_not_ack_malformed_or_unknown_server_acknowledgements() -> None:
    for response_body in (
        {"accepted_event_ids": "b" * 32},
        {"accepted_event_ids": ["d" * 32]},
        {"accepted_event_ids": ["b" * 32, "b" * 32]},
    ):
        store = FakeStore([_event()])
        transport = httpx.MockTransport(
            lambda _request, body=response_body: httpx.Response(200, json=body)
        )
        outcome = await dispatch_once(_config(), store, transport=transport)
        assert outcome["status"] == "invalid_response"
        assert store.acked == []
        assert store.released[0][2] == "invalid_response"


@pytest.mark.asyncio
async def test_dispatch_releases_claim_on_transport_failure() -> None:
    store = FakeStore([_event()])

    def fail(_request: httpx.Request) -> httpx.Response:
        raise httpx.ConnectError("sensitive URL/query must not enter outcome")

    outcome = await dispatch_once(
        _config(), store, transport=httpx.MockTransport(fail)
    )

    assert outcome["status"] == "unreachable"
    assert "sensitive" not in repr(outcome)
    assert store.acked == []
    assert store.released[0][2] == "delivery_unreachable"


@pytest.mark.asyncio
async def test_dispatch_filters_unknown_claim_fields_before_sending() -> None:
    store = FakeStore([{**_event(), "unexpected": "private"}])
    requests: list[httpx.Request] = []
    transport = httpx.MockTransport(
        lambda request: requests.append(request) or httpx.Response(200, json={"accepted_event_ids": []})
    )

    outcome = await dispatch_once(_config(), store, transport=transport)

    assert outcome["status"] == "partial"
    assert requests
    sent = json.loads(requests[0].content)["events"][0]
    assert "unexpected" not in sent
    assert "ticket_body" not in sent
    assert store.acked == []
