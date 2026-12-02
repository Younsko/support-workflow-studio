from __future__ import annotations

import asyncio
from datetime import UTC, datetime

import pytest
from app import main, runner_auth
from app.schemas import CaseRecord
from app.servicenow import ServiceNowConfig
from app.store import LocalStore
from fastapi.testclient import TestClient

CLIENT_SECRET = "synthetic-servicenow-oauth-secret"
GROUP_ID = "0123456789abcdef0123456789abcdef"
INCIDENT_ID = "abcdef0123456789abcdef0123456789"


def setup_payload(*, secret: str = CLIENT_SECRET) -> dict[str, str]:
    return {
        "servicenow_base_url": "https://example.service-now.com",
        "servicenow_client_id": "synthetic-client-id",
        "servicenow_client_secret": secret,
        "servicenow_assignment_group_sys_id": GROUP_ID,
        "servicenow_oauth_scope": "incident.read",
        "servicenow_incident_table": "incident",
    }


def test_group_discovery_uses_submitted_credentials_without_persisting_them(
    monkeypatch,
) -> None:
    seen: list[ServiceNowConfig] = []

    class FakeAdapter:
        def __init__(self, config: ServiceNowConfig) -> None:
            seen.append(config)

        async def list_workspaces(self):
            return [{"id": "example.service-now.com", "name": "Example instance"}]

        async def list_queues(self, workspace_id: str):
            assert workspace_id == "example.service-now.com"
            return [{"id": GROUP_ID, "name": "Service Desk"}]

    monkeypatch.setattr(main, "ServiceNowAdapter", FakeAdapter)
    monkeypatch.setattr(main, "_private_local_mode_enabled", lambda: False)
    monkeypatch.delenv("SERVICENOW_CLIENT_SECRET", raising=False)

    response = TestClient(main.app).post(
        "/api/setup/servicenow/groups", json=setup_payload()
    )

    assert response.status_code == 200
    assert response.json() == [{"id": GROUP_ID, "name": "Service Desk"}]
    assert len(seen) == 1 and seen[0].client_secret == CLIENT_SECRET
    assert "SERVICENOW_CLIENT_SECRET" not in __import__("os").environ
    assert CLIENT_SECRET not in response.text


def test_connection_check_accepts_only_a_saved_secret_with_matching_scope(
    monkeypatch,
) -> None:
    seen: list[ServiceNowConfig] = []

    class FakeAdapter:
        def __init__(self, config: ServiceNowConfig) -> None:
            seen.append(config)

        async def validate_connection(self) -> int:
            return 1

    settings = setup_payload(secret="")
    config = ServiceNowConfig(
        base_url=settings["servicenow_base_url"],
        client_id=settings["servicenow_client_id"],
        client_secret=CLIENT_SECRET,
        assignment_group_sys_id=GROUP_ID,
        oauth_scope=settings["servicenow_oauth_scope"],
        incident_table=settings["servicenow_incident_table"],
    )
    monkeypatch.setattr(main, "ServiceNowAdapter", FakeAdapter)
    monkeypatch.setattr(main, "_private_local_mode_enabled", lambda: False)
    monkeypatch.setattr(main, "SETUP_VALIDATION_STATE", {})
    monkeypatch.setenv("SERVICENOW_CLIENT_SECRET", CLIENT_SECRET)
    monkeypatch.setenv("SERVICENOW_BASE_URL", config.base_url)
    monkeypatch.setenv("SERVICENOW_CLIENT_ID", config.client_id)
    monkeypatch.setenv("SERVICENOW_CLIENT_SECRET_SCOPE", config.credential_scope)

    client = TestClient(main.app)
    checked = client.post("/api/setup/servicenow/check", json=settings)

    assert checked.status_code == 200
    assert checked.json() == {"connected": True, "sample_count": 1, "writes_enabled": False}
    assert seen[0].client_secret == CLIENT_SECRET
    assert CLIENT_SECRET not in checked.text
    status = client.get("/api/setup")
    assert status.status_code == 200
    assert status.json()["servicenow_client_secret_configured"] is True
    assert CLIENT_SECRET not in status.text
    assert "servicenow_client_secret" not in status.json()

    monkeypatch.setenv("SERVICENOW_CLIENT_SECRET_SCOPE", "another-instance-scope")
    mismatched = client.post("/api/setup/servicenow/check", json=settings)

    assert mismatched.status_code == 422
    assert "Enter the ServiceNow OAuth client secret" in mismatched.text
    assert len(seen) == 1
    assert client.get("/api/setup").json()["servicenow_client_secret_configured"] is False


def test_setup_save_requires_a_fresh_check_for_the_exact_service_now_binding(
    monkeypatch,
) -> None:
    persisted: list[object] = []
    settings = setup_payload()
    monkeypatch.setattr(main, "SETUP_VALIDATION_STATE", {})
    monkeypatch.setattr(main, "_private_local_mode_enabled", lambda: False)
    monkeypatch.setattr(
        main,
        "_persist_local_setup",
        lambda *args, **kwargs: persisted.append((args, kwargs)),
    )

    response = TestClient(main.app).put("/api/setup", json=settings)

    assert response.status_code == 409
    assert "Check the ServiceNow connection" in response.text
    assert persisted == []


def test_service_now_sync_is_operator_gated_and_private_mode_fails_before_adapter(
    monkeypatch,
) -> None:
    assert runner_auth.required_roles("POST", "/api/servicenow/sync") == frozenset(
        {"Owner", "Admin", "Builder", "Operator"}
    )
    assert runner_auth.required_action("POST", "/api/servicenow/sync") == "operate_ticket"

    class ForbiddenAdapter:
        def __init__(self, _config: ServiceNowConfig) -> None:
            raise AssertionError("private mode must block before connector creation")

    monkeypatch.setattr(main, "ServiceNowAdapter", ForbiddenAdapter)
    monkeypatch.setattr(main, "_private_local_mode_enabled", lambda: True)

    response = TestClient(main.app).post("/api/servicenow/sync")

    assert response.status_code == 403
    assert "disabled while PRIVATE_LOCAL_MODE" in response.text


def test_service_now_manual_sync_returns_conflict_when_another_runner_owns_queue(
    monkeypatch, tmp_path
) -> None:
    store = LocalStore(tmp_path / "servicenow-sync-lease.sqlite3")
    competing_runner = LocalStore(tmp_path / "servicenow-sync-lease.sqlite3")
    monkeypatch.setattr(main, "STATE_STORE", store)
    monkeypatch.setattr(main, "_private_local_mode_enabled", lambda: False)
    monkeypatch.setenv("SERVICENOW_BASE_URL", "https://example.service-now.com")
    monkeypatch.setenv("SERVICENOW_CLIENT_ID", "synthetic-client-id")
    monkeypatch.setenv("SERVICENOW_CLIENT_SECRET", CLIENT_SECRET)
    monkeypatch.setenv("SERVICENOW_ASSIGNMENT_GROUP_SYS_ID", GROUP_ID)

    class ForbiddenAdapter:
        def __init__(self, _config: ServiceNowConfig) -> None:
            raise AssertionError("the losing runner must not issue a duplicate queue read")

    monkeypatch.setattr(main, "ServiceNowAdapter", ForbiddenAdapter)
    claimed = competing_runner.claim_manual_itsm_sync(
        provider_id="servicenow",
        lease_owner="other-runner",
        now=datetime.now(UTC),
    )
    assert claimed["state"] == "acquired"

    with pytest.raises(main.HTTPException) as raised:
        asyncio.run(main.sync_servicenow_queue())

    assert raised.value.status_code == 409
    assert "already running" in str(raised.value.detail)


def test_service_now_sync_stores_only_normalized_read_results(monkeypatch) -> None:
    incident = CaseRecord(
        id="SNOW-INC0012345",
        title="Synthetic incident",
        requester="Synthetic requester",
        channel="ServiceNow",
        created_at="2026-11-26T00:00:00Z",
        priority="High",
        category="Software",
        status="In Progress",
        body="Synthetic incident description",
        impact="Unknown impact",
        tags=["servicenow", "external-ticket"],
        source="servicenow",
        external_key=INCIDENT_ID,
    )
    seen: list[ServiceNowConfig] = []

    class FakeAdapter:
        def __init__(self, config: ServiceNowConfig) -> None:
            seen.append(config)

        async def list_queue_cases(self):
            return [incident]

    monkeypatch.setattr(main, "ServiceNowAdapter", FakeAdapter)
    monkeypatch.setattr(main, "_private_local_mode_enabled", lambda: False)
    monkeypatch.setattr(main, "_save_case", lambda case: None)
    monkeypatch.setattr(main, "CASES", {})
    monkeypatch.setenv("SERVICENOW_BASE_URL", "https://example.service-now.com")
    monkeypatch.setenv("SERVICENOW_CLIENT_ID", "synthetic-client-id")
    monkeypatch.setenv("SERVICENOW_CLIENT_SECRET", CLIENT_SECRET)
    monkeypatch.setenv("SERVICENOW_ASSIGNMENT_GROUP_SYS_ID", GROUP_ID)

    response = TestClient(main.app).post("/api/servicenow/sync")

    assert response.status_code == 200
    assert response.json()[0]["id"] == incident.id
    assert response.json()[0]["source"] == "servicenow"
    assert CLIENT_SECRET not in response.text
    assert seen[0].assignment_group_sys_id == GROUP_ID
    assert main.CASES[incident.id].external_key == INCIDENT_ID
