from __future__ import annotations

import os
from datetime import UTC, datetime, timedelta

import httpx
import pytest
from app import runner_heartbeat
from app.runner_heartbeat import (
    RunnerHeartbeatConfig,
    RunnerHeartbeatConfigurationError,
    heartbeat_once,
    initial_heartbeat_state,
)


def _configure(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("SUPPORT_CONTROL_PLANE_API_URL", "https://control.example.test")
    monkeypatch.setenv("SUPPORT_RUNNER_ID", "a" * 32)
    monkeypatch.setenv("SUPPORT_CONTROL_PLANE_RUNNER_TOKEN", "test-runner-token-" + "x" * 32)
    monkeypatch.delenv("SUPPORT_CONTROL_PLANE_RUNNER_TOKEN_PENDING", raising=False)


def test_heartbeat_is_opt_in(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.delenv("SUPPORT_CONTROL_PLANE_RUNNER_TOKEN", raising=False)

    assert RunnerHeartbeatConfig.from_env() is None


@pytest.mark.asyncio
async def test_heartbeat_loop_refreshes_shared_settings_before_each_cycle(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    class StopLoop(BaseException):
        pass

    refreshed: list[bool] = []
    persisted: list[dict[str, object]] = []

    def refresh() -> None:
        refreshed.append(True)

    async def stop_after_cycle(_delay: float) -> None:
        raise StopLoop

    async def persist_status(status: dict[str, object]) -> None:
        persisted.append(status)

    monkeypatch.setattr(
        runner_heartbeat.RunnerHeartbeatConfig,
        "from_env",
        staticmethod(lambda: None),
    )
    monkeypatch.setattr(runner_heartbeat.asyncio, "sleep", stop_after_cycle)

    with pytest.raises(StopLoop):
        await runner_heartbeat.heartbeat_loop(
            initial_heartbeat_state(),
            refresh_configuration=refresh,
            persist_status=persist_status,
        )

    assert refreshed == [True]
    assert persisted == [initial_heartbeat_state()]


@pytest.mark.asyncio
async def test_heartbeat_loop_uses_shared_claim_and_releases_it(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    class StopLoop(BaseException):
        pass

    config = RunnerHeartbeatConfig("https://control.example.test", "a" * 32, "x" * 32, 60)
    calls: list[tuple[str, int]] = []
    persisted: list[dict[str, object]] = []

    async def claim(interval: int) -> bool:
        calls.append(("claim", interval))
        return True

    async def finish(interval: int) -> None:
        calls.append(("finish", interval))

    async def heartbeat(_config, _state) -> None:
        calls.append(("heartbeat", _config.interval_seconds))

    async def stop_after_cycle(_delay: float) -> None:
        raise StopLoop

    async def persist_status(status: dict[str, object]) -> None:
        persisted.append(status)

    monkeypatch.setattr(
        runner_heartbeat.RunnerHeartbeatConfig,
        "from_env",
        staticmethod(lambda: config),
    )
    monkeypatch.setattr(runner_heartbeat, "heartbeat_once", heartbeat)
    monkeypatch.setattr(runner_heartbeat.asyncio, "sleep", stop_after_cycle)

    with pytest.raises(StopLoop):
        await runner_heartbeat.heartbeat_loop(
            initial_heartbeat_state(),
            claim_periodic_task=claim,
            finish_periodic_task=finish,
            persist_status=persist_status,
        )

    assert calls == [("claim", 60), ("heartbeat", 60), ("finish", 60)]
    assert persisted == [initial_heartbeat_state()]


@pytest.mark.asyncio
async def test_heartbeat_loop_skips_worker_when_another_instance_owns_the_cycle(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    class StopLoop(BaseException):
        pass

    config = RunnerHeartbeatConfig("https://control.example.test", "a" * 32, "x" * 32, 60)
    sent = False
    persisted: list[dict[str, object]] = []

    async def claim(_interval: int) -> bool:
        return False

    async def heartbeat(_config, _state) -> None:
        nonlocal sent
        sent = True

    async def stop_after_cycle(_delay: float) -> None:
        raise StopLoop

    async def persist_status(status: dict[str, object]) -> None:
        persisted.append(status)

    monkeypatch.setattr(
        runner_heartbeat.RunnerHeartbeatConfig,
        "from_env",
        staticmethod(lambda: config),
    )
    monkeypatch.setattr(runner_heartbeat, "heartbeat_once", heartbeat)
    monkeypatch.setattr(runner_heartbeat.asyncio, "sleep", stop_after_cycle)
    state = initial_heartbeat_state()

    with pytest.raises(StopLoop):
        await runner_heartbeat.heartbeat_loop(
            state,
            claim_periodic_task=claim,
            persist_status=persist_status,
        )

    assert sent is False
    assert state["status"] == "coordinated"
    assert state["enabled"] is True
    assert persisted == []


@pytest.mark.parametrize(
    ("name", "value"),
    [
        ("SUPPORT_CONTROL_PLANE_API_URL", "http://control.example.test"),
        ("SUPPORT_CONTROL_PLANE_API_URL", "https://control.example.test/path"),
        ("SUPPORT_CONTROL_PLANE_API_URL", "https://control.example.test:invalid"),
        ("SUPPORT_RUNNER_ID", "not-a-runner-id"),
        ("SUPPORT_CONTROL_PLANE_RUNNER_TOKEN", "token-with-newline\r\nInjected: true"),
        ("SUPPORT_RUNNER_HEARTBEAT_INTERVAL_SECONDS", "10"),
        ("SUPPORT_RUNNER_HEARTBEAT_INTERVAL_SECONDS", "many"),
    ],
)
def test_heartbeat_rejects_invalid_settings(
    monkeypatch: pytest.MonkeyPatch, name: str, value: str
) -> None:
    _configure(monkeypatch)
    monkeypatch.setenv(name, value)

    with pytest.raises(RunnerHeartbeatConfigurationError):
        RunnerHeartbeatConfig.from_env()


@pytest.mark.asyncio
async def test_heartbeat_sends_only_runner_metadata_and_hides_credential(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    _configure(monkeypatch)
    config = RunnerHeartbeatConfig.from_env()
    assert config is not None
    observed: list[httpx.Request] = []

    def respond(request: httpx.Request) -> httpx.Response:
        observed.append(request)
        return httpx.Response(
            200,
            json={
                "runner_id": "a" * 32,
                "last_heartbeat_at": datetime.now(UTC).isoformat(),
            },
        )

    state = initial_heartbeat_state()
    await heartbeat_once(config, state, transport=httpx.MockTransport(respond))

    assert state["status"] == "healthy"
    assert state["enabled"] is True
    assert "test-runner-token" not in repr(state)
    assert len(observed) == 1
    assert observed[0].method == "POST"
    assert observed[0].url == "https://control.example.test/api/v1/runners/" + "a" * 32 + "/heartbeat"
    assert observed[0].headers["x-runner-token"] == config.token
    assert observed[0].content == b""


@pytest.mark.asyncio
async def test_heartbeat_renews_enrollment_with_durable_pending_credential(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    _configure(monkeypatch)
    config = RunnerHeartbeatConfig.from_env()
    assert config is not None
    observed: list[httpx.Request] = []
    persisted: list[str] = []
    promoted: list[str] = []

    def respond(request: httpx.Request) -> httpx.Response:
        observed.append(request)
        if request.url.path.endswith("/heartbeat"):
            return httpx.Response(
                200,
                json={
                    "runner_id": config.runner_id,
                    "last_heartbeat_at": datetime.now(UTC).isoformat(),
                    "credential_renewal_due": True,
                },
            )
        assert request.url.path.endswith("/credential/renew")
        assert request.headers["x-runner-token"] == config.token
        assert request.headers["x-runner-pending-token"]
        return httpx.Response(
            200,
            json={
                "runner_id": config.runner_id,
                "expires_at": (datetime.now(UTC) + timedelta(days=90)).isoformat(),
                "credential_renewed": True,
            },
        )

    def persist(token: str) -> None:
        persisted.append(token)
        monkeypatch.setenv("SUPPORT_CONTROL_PLANE_RUNNER_TOKEN_PENDING", token)

    def promote(token: str) -> None:
        promoted.append(token)
        monkeypatch.setenv("SUPPORT_CONTROL_PLANE_RUNNER_TOKEN", token)
        monkeypatch.delenv("SUPPORT_CONTROL_PLANE_RUNNER_TOKEN_PENDING")

    state = initial_heartbeat_state()
    await heartbeat_once(
        config,
        state,
        transport=httpx.MockTransport(respond),
        persist_pending_credential=persist,
        promote_pending_credential=promote,
    )

    assert state["status"] == "healthy"
    assert state["credential_renewed"] is True
    assert len(observed) == 2
    assert len(persisted) == 1
    assert promoted == persisted
    assert persisted[0] not in repr(state)
    assert persisted[0] not in repr(observed[0].headers)
    assert observed[1].headers["x-runner-pending-token"] == persisted[0]


@pytest.mark.asyncio
async def test_heartbeat_retries_renewal_with_same_pending_credential_after_timeout(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    _configure(monkeypatch)
    config = RunnerHeartbeatConfig.from_env()
    assert config is not None
    pending = "pending-runner-token-" + "y" * 32
    monkeypatch.setenv("SUPPORT_CONTROL_PLANE_RUNNER_TOKEN_PENDING", pending)
    calls = 0
    heartbeats = 0

    def respond(request: httpx.Request) -> httpx.Response:
        nonlocal calls, heartbeats
        if request.url.path.endswith("/heartbeat"):
            heartbeats += 1
            return httpx.Response(
                200,
                json={
                    "runner_id": config.runner_id,
                    "last_heartbeat_at": datetime.now(UTC).isoformat(),
                    # The first renewal response may have been lost after the
                    # server already extended enrollment. Pending state must
                    # still force an idempotent retry during token overlap.
                    "credential_renewal_due": heartbeats == 1,
                },
            )
        calls += 1
        if calls == 1:
            return httpx.Response(503)
        assert request.headers["x-runner-pending-token"] == pending
        return httpx.Response(
            200,
            json={
                "runner_id": config.runner_id,
                "expires_at": (datetime.now(UTC) + timedelta(days=90)).isoformat(),
                "credential_renewed": True,
            },
        )

    transport = httpx.MockTransport(respond)
    state = initial_heartbeat_state()
    await heartbeat_once(
        config,
        state,
        transport=transport,
        promote_pending_credential=lambda token: monkeypatch.setenv(
            "SUPPORT_CONTROL_PLANE_RUNNER_TOKEN", token
        ),
    )
    assert state["status"] == "renewal_pending"
    assert os.getenv("SUPPORT_CONTROL_PLANE_RUNNER_TOKEN_PENDING") == pending

    await heartbeat_once(
        config,
        state,
        transport=transport,
        promote_pending_credential=lambda token: monkeypatch.setenv(
            "SUPPORT_CONTROL_PLANE_RUNNER_TOKEN", token
        ),
    )
    assert state["status"] == "healthy"
    assert state["credential_renewed"] is True
    assert calls == 2


@pytest.mark.asyncio
async def test_heartbeat_marks_revoked_credentials_without_retrying(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    _configure(monkeypatch)
    config = RunnerHeartbeatConfig.from_env()
    assert config is not None
    state = initial_heartbeat_state()
    transport = httpx.MockTransport(lambda _request: httpx.Response(401))

    await heartbeat_once(config, state, transport=transport)

    assert state["status"] == "credential_rejected"
    assert state["last_error"] == "The runner credential was rejected; reconnect this runner."
    assert "test-runner-token" not in repr(state)


@pytest.mark.parametrize(
    "body",
    [
        {"runner_id": "b" * 32, "last_heartbeat_at": "2026-11-23T00:00:00Z"},
        {"runner_id": "a" * 32, "last_heartbeat_at": "not-a-timestamp"},
        {"runner_id": "a" * 32},
        ["unexpected", "shape"],
    ],
)
@pytest.mark.asyncio
async def test_heartbeat_rejects_success_responses_for_another_or_invalid_runner(
    monkeypatch: pytest.MonkeyPatch,
    body: object,
) -> None:
    _configure(monkeypatch)
    config = RunnerHeartbeatConfig.from_env()
    assert config is not None
    state = initial_heartbeat_state()
    transport = httpx.MockTransport(lambda _request: httpx.Response(200, json=body))

    await heartbeat_once(config, state, transport=transport)

    assert state["status"] == "unavailable"
    assert state["last_success_at"] is None
    assert state["last_error"] == "Control plane returned an invalid heartbeat response."


@pytest.mark.parametrize("offset", [timedelta(minutes=-6), timedelta(minutes=6)])
@pytest.mark.asyncio
async def test_heartbeat_rejects_stale_or_future_server_timestamps(
    monkeypatch: pytest.MonkeyPatch,
    offset: timedelta,
) -> None:
    _configure(monkeypatch)
    config = RunnerHeartbeatConfig.from_env()
    assert config is not None
    timestamp = datetime.now(UTC) + offset
    state = initial_heartbeat_state()
    transport = httpx.MockTransport(
        lambda _request: httpx.Response(
            200,
            json={
                "runner_id": config.runner_id,
                "last_heartbeat_at": timestamp.isoformat(),
            },
        )
    )

    await heartbeat_once(config, state, transport=transport)

    assert state["status"] == "unavailable"
    assert state["last_success_at"] is None
    assert state["last_error"] == "Control plane returned an invalid heartbeat response."
