from __future__ import annotations

import pytest
from app import execution_plan
from app.execution_plan import ExecutionPlanError, compile_published_workflow
from app.providers import ProviderConfig
from app.servicenow import ServiceNowConfig
from app.workflow_definitions import publish_workflow
from test_execution_plan import starter


@pytest.fixture
def service_now_bindings(monkeypatch: pytest.MonkeyPatch) -> ProviderConfig:
    config = ServiceNowConfig(
        base_url="https://example.service-now.com",
        client_id="oauth-client",
        client_secret="synthetic-secret",
        assignment_group_sys_id="a" * 32,
    )
    monkeypatch.setenv("SERVICENOW_BASE_URL", config.base_url)
    monkeypatch.setenv("SERVICENOW_CLIENT_ID", config.client_id)
    monkeypatch.setenv("SERVICENOW_CLIENT_SECRET", config.client_secret)
    monkeypatch.setenv("SERVICENOW_ASSIGNMENT_GROUP_SYS_ID", config.assignment_group_sys_id)
    monkeypatch.setenv("SERVICENOW_INCIDENT_TABLE", config.incident_table)
    monkeypatch.setenv("SERVICENOW_CLIENT_SECRET_SCOPE", config.credential_scope)
    monkeypatch.setattr(
        execution_plan,
        "knowledge_status",
        lambda: {"mode": "local", "available": True},
    )
    return ProviderConfig(
        provider="demo",
        model="Synthetic workflow model",
        api_key="",
        base_url="",
        timeout=1,
        max_calls=24,
    )


def service_now_starter():
    definition = starter()
    nodes = [
        node.model_copy(
            update={
                "config": (
                    {"connection_ref": "servicenow"}
                    if node.type == "ticket.trigger"
                    else {"connection_ref": "servicenow", "operation": "approval_only"}
                    if node.type == "itsm.publish"
                    else node.config
                )
            }
        )
        for node in definition.nodes
    ]
    return definition.model_copy(update={"nodes": nodes})


def test_compiles_servicenow_as_approval_only(service_now_bindings: ProviderConfig) -> None:
    published = publish_workflow(service_now_starter())

    plan = compile_published_workflow(
        published,
        expected_version=published.version,
        expected_content_hash=published.content_hash,
        provider=service_now_bindings,
    )

    assert plan.itsm_provider == "servicenow"
    assert plan.node_ids[0] == "node-0"


def test_service_now_workflow_cannot_compile_as_public_reply(
    service_now_bindings: ProviderConfig,
) -> None:
    definition = service_now_starter()
    publish_node = next(node for node in definition.nodes if node.type == "itsm.publish")
    unsafe = publish_node.model_copy(
        update={"config": {"connection_ref": "servicenow", "operation": "public_reply"}}
    )
    definition = definition.model_copy(
        update={
            "nodes": [unsafe if node.id == publish_node.id else node for node in definition.nodes]
        }
    )

    with pytest.raises(ValueError, match="unsafe_publish_operation"):
        publish_workflow(definition)


def test_service_now_plan_requires_secret_scope_bound_to_connection(
    service_now_bindings: ProviderConfig,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setenv("SERVICENOW_CLIENT_SECRET_SCOPE", "0" * 64)
    published = publish_workflow(service_now_starter())

    with pytest.raises(ExecutionPlanError, match="credential is not bound"):
        compile_published_workflow(
            published,
            expected_version=published.version,
            expected_content_hash=published.content_hash,
            provider=service_now_bindings,
        )
