from __future__ import annotations

from datetime import UTC, datetime
from urllib.parse import parse_qs

import httpx
import pytest
from app.connector_sdk import ITSMAdapter
from app.itsm import create_itsm_adapter
from app.servicenow import (
    ServiceNowAdapter,
    ServiceNowConfig,
    ServiceNowConfigurationError,
)

SYS_ID = "0123456789abcdef0123456789abcdef"
SECOND_SYS_ID = "abcdef0123456789abcdef0123456789"


def config(**updates: str) -> ServiceNowConfig:
    values = {
        "base_url": "https://example.service-now.com",
        "client_id": "synthetic-client-id",
        "client_secret": "synthetic-client-secret",
        "assignment_group_sys_id": SYS_ID,
        "oauth_scope": "incident_read",
    }
    values.update(updates)
    return ServiceNowConfig(**values)


def attach_transport(monkeypatch, handler):
    original = httpx.AsyncClient

    def factory(*, base_url: str, **kwargs):
        return original(
            base_url=base_url,
            transport=httpx.MockTransport(handler),
            **kwargs,
        )

    monkeypatch.setattr("app.servicenow.httpx.AsyncClient", factory)


def oauth_response(token: str = "synthetic-access-token") -> httpx.Response:
    return httpx.Response(
        200,
        json={"access_token": token, "token_type": "Bearer", "expires_in": 1800},
    )


def test_service_now_config_accepts_only_instance_root_and_sys_id() -> None:
    config().validate()
    assert "synthetic-client-secret" not in repr(config())

    with pytest.raises(ServiceNowConfigurationError, match="HTTPS instance hostname"):
        config(base_url="http://example.service-now.com").validate()
    with pytest.raises(ServiceNowConfigurationError, match="HTTPS instance hostname"):
        config(base_url="https://example.service-now.com/path").validate()
    with pytest.raises(ServiceNowConfigurationError, match="assignment group"):
        config(assignment_group_sys_id="assignment_group=anything").validate()
    with pytest.raises(ServiceNowConfigurationError, match="table name"):
        config(incident_table="incident/sys_user").validate()


def test_registry_constructs_read_only_service_now_adapter() -> None:
    adapter = create_itsm_adapter("servicenow", config())

    assert isinstance(adapter, ITSMAdapter)
    assert isinstance(adapter, ServiceNowAdapter)
    assert adapter.provider_id == "servicenow"
    assert "public_reply" not in adapter.capabilities


@pytest.mark.asyncio
async def test_connection_check_lists_instance_and_assignment_groups(monkeypatch) -> None:
    requests: list[httpx.Request] = []

    def handler(request: httpx.Request) -> httpx.Response:
        requests.append(request)
        if request.url.path == "/oauth_token.do":
            assert parse_qs(request.content.decode())["grant_type"] == ["client_credentials"]
            assert parse_qs(request.content.decode())["scope"] == ["incident_read"]
            return oauth_response()
        assert request.headers["authorization"] == "Bearer synthetic-access-token"
        return httpx.Response(
            200,
            json={"result": [{"sys_id": SYS_ID, "name": "Service Desk"}]},
        )

    attach_transport(monkeypatch, handler)
    adapter = ServiceNowAdapter(config())

    workspaces = await adapter.list_workspaces()
    groups = await adapter.list_queues("example.service-now.com")

    assert workspaces == [
        {"id": "example.service-now.com", "name": "example.service-now.com"}
    ]
    assert groups == [{"id": SYS_ID, "name": "Service Desk"}]
    assert len([request for request in requests if request.url.path == "/oauth_token.do"]) == 1
    assert requests[-1].url.path == "/api/now/table/sys_user_group"
    assert requests[-1].url.params["sysparm_limit"] == "200"


@pytest.mark.asyncio
async def test_reads_bounded_incident_queue_and_normalizes_records(monkeypatch) -> None:
    requests: list[httpx.Request] = []

    def handler(request: httpx.Request) -> httpx.Response:
        requests.append(request)
        if request.url.path == "/oauth_token.do":
            return oauth_response()
        return httpx.Response(
            200,
            json={
                "result": [
                    {
                        "sys_id": SECOND_SYS_ID,
                        "number": "INC0012345",
                        "short_description": {"display_value": "Mailbox unavailable"},
                        "description": "Synthetic incident description",
                        "state": {"display_value": "In Progress"},
                        "priority": {"display_value": "2 - High"},
                        "category": {"display_value": "Software"},
                        "caller_id": {"display_value": "Synthetic User"},
                        "sys_created_on": {
                            "value": "2026-11-26 08:30:00",
                            "display_value": "2026-11-26 08:30:00",
                        },
                        "sys_updated_on": {
                            "value": "2026-11-26 08:45:00",
                            "display_value": "2026-11-26 08:45:00",
                        },
                        "resolved_at": {
                            "value": "2026-11-26T09:00:00+00:00",
                            "display_value": "2026-11-26 09:00:00",
                        },
                    }
                ]
            },
        )

    attach_transport(monkeypatch, handler)
    adapter = ServiceNowAdapter(config())

    cases = await adapter.list_queue_cases(limit=500, start=-1)

    assert len(cases) == 1
    assert cases[0].id == "SNOW-INC0012345"
    assert cases[0].external_key == SECOND_SYS_ID
    assert cases[0].source == "servicenow"
    assert cases[0].requester == "Synthetic User"
    assert cases[0].priority == "2 - High"
    # Local display timestamps without an offset are unsafe as retention cutoffs.
    assert cases[0].source_created_at is None
    assert cases[0].source_updated_at is None
    assert cases[0].closed_at == datetime(2026, 11, 26, 9, 0, tzinfo=UTC)
    assert requests[-1].url.params["sysparm_limit"] == "50"
    assert requests[-1].url.params["sysparm_offset"] == "0"
    assert requests[-1].url.params["sysparm_query"] == (
        f"assignment_group={SYS_ID}^active=true^ORDERBYDESCsys_updated_on"
    )
    assert "Authorization" not in str(cases[0].model_dump())


@pytest.mark.asyncio
async def test_refresh_requires_exact_requested_sys_id_and_returns_snapshot_hash(monkeypatch) -> None:
    requested = SECOND_SYS_ID

    def handler(request: httpx.Request) -> httpx.Response:
        if request.url.path == "/oauth_token.do":
            return oauth_response()
        return httpx.Response(
            200,
            json={
                "result": {
                    "sys_id": requested,
                    "short_description": "Synthetic title",
                    "description": "Synthetic body",
                    "state": "In Progress",
                    "priority": "2",
                    "assignment_group": {"value": SYS_ID, "display_value": "Service Desk"},
                }
            },
        )

    attach_transport(monkeypatch, handler)
    adapter = ServiceNowAdapter(config())

    details = await adapter.get_request_details(requested)

    assert details["summary"] == "Synthetic title"
    assert details["description"] == "Synthetic body"
    assert details["status"] == "In Progress"
    assert details["source_snapshot_hash"]
    with pytest.raises(ServiceNowConfigurationError, match="32-character sys_id"):
        await adapter.get_request_details("INC0012345")


@pytest.mark.asyncio
async def test_refresh_rejects_incident_moved_out_of_selected_assignment_group(monkeypatch) -> None:
    def handler(request: httpx.Request) -> httpx.Response:
        if request.url.path == "/oauth_token.do":
            return oauth_response()
        assert request.url.params["sysparm_display_value"] == "all"
        return httpx.Response(
            200,
            json={
                "result": {
                    "sys_id": SECOND_SYS_ID,
                    "short_description": "Synthetic title",
                    "description": "Synthetic body",
                    "state": "In Progress",
                    "priority": "2",
                    "assignment_group": {
                        "value": SECOND_SYS_ID,
                        "display_value": "Other Service Desk",
                    },
                }
            },
        )

    attach_transport(monkeypatch, handler)
    adapter = ServiceNowAdapter(config())

    with pytest.raises(ServiceNowConfigurationError, match="outside the selected assignment group"):
        await adapter.get_request_details(SECOND_SYS_ID)


@pytest.mark.asyncio
async def test_priority_change_updates_servicenow_snapshot_fingerprint(monkeypatch) -> None:
    priority = "2"

    def handler(request: httpx.Request) -> httpx.Response:
        if request.url.path == "/oauth_token.do":
            return oauth_response()
        return httpx.Response(
            200,
            json={
                "result": {
                    "sys_id": SECOND_SYS_ID,
                    "short_description": "Synthetic title",
                    "description": "Synthetic body",
                    "state": "In Progress",
                    "priority": priority,
                    "assignment_group": {"value": SYS_ID, "display_value": "Service Desk"},
                }
            },
        )

    attach_transport(monkeypatch, handler)
    adapter = ServiceNowAdapter(config())

    initial = await adapter.get_request_details(SECOND_SYS_ID)
    priority = "1"
    changed = await adapter.get_request_details(SECOND_SYS_ID)

    assert initial["priority"] == "2"
    assert changed["priority"] == "1"
    assert initial["source_snapshot_hash"] != changed["source_snapshot_hash"]


@pytest.mark.asyncio
async def test_safe_read_refreshes_expired_access_token_once(monkeypatch) -> None:
    api_authorizations: list[str] = []
    token_count = 0

    def handler(request: httpx.Request) -> httpx.Response:
        nonlocal token_count
        if request.url.path == "/oauth_token.do":
            token_count += 1
            return oauth_response(f"access-{token_count}")
        api_authorizations.append(request.headers["authorization"])
        if len(api_authorizations) == 1:
            return httpx.Response(401, json={"error": "expired"})
        return httpx.Response(200, json={"result": []})

    attach_transport(monkeypatch, handler)
    adapter = ServiceNowAdapter(config())

    assert await adapter.list_queue_cases(limit=1) == []
    assert token_count == 2
    assert api_authorizations == ["Bearer access-1", "Bearer access-2"]


@pytest.mark.asyncio
async def test_public_reply_is_fail_closed_and_never_sends_a_write(monkeypatch) -> None:
    requests: list[httpx.Request] = []

    def handler(request: httpx.Request) -> httpx.Response:
        requests.append(request)
        if request.url.path == "/oauth_token.do":
            return oauth_response()
        return httpx.Response(200, json={"result": []})

    attach_transport(monkeypatch, handler)
    adapter = ServiceNowAdapter(config())

    with pytest.raises(ServiceNowConfigurationError, match="public replies are disabled"):
        await adapter.publish_public_reply(SECOND_SYS_ID, "Synthetic reply")

    assert requests == []


@pytest.mark.asyncio
async def test_unexpected_service_now_workspace_fails_before_network(monkeypatch) -> None:
    def fail_network(*_args, **_kwargs):
        raise AssertionError("unexpected network request")

    attach_transport(monkeypatch, fail_network)
    adapter = ServiceNowAdapter(config())

    with pytest.raises(ServiceNowConfigurationError, match="does not match"):
        await adapter.list_queues("another-instance.service-now.com")
