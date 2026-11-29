from __future__ import annotations

from datetime import UTC, datetime
from types import SimpleNamespace

import pytest
from app import execution_plan, main
from app.execution_plan import compile_published_workflow
from app.providers import ProviderConfig
from app.schemas import CaseRecord, DecisionRequest, RunRequest
from app.servicenow import ServiceNowConfig
from app.workflow_definitions import PublishedWorkflow, publish_workflow
from test_execution_plan_servicenow import service_now_starter


def _service_now_case() -> CaseRecord:
    return CaseRecord(
        id="SNOW-INC10001",
        title="VPN disconnects",
        requester="Example User",
        channel="ServiceNow",
        created_at=datetime.now(UTC).isoformat(),
        priority="3 - Moderate",
        category="Network",
        status="In Progress",
        body="VPN disconnects after sleep.",
        impact="One user",
        source="servicenow",
        external_key="a" * 32,
    )


@pytest.fixture
def service_now_runtime(monkeypatch: pytest.MonkeyPatch) -> tuple[ProviderConfig, PublishedWorkflow]:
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
    provider = ProviderConfig(
        provider="demo",
        model="Synthetic workflow model",
        api_key="",
        base_url="",
        timeout=1,
        max_calls=24,
    )
    monkeypatch.setattr(execution_plan, "knowledge_status", lambda: {"mode": "local", "available": True})
    published = publish_workflow(service_now_starter())
    return provider, published


@pytest.mark.asyncio
async def test_published_service_now_run_refreshes_incident_before_model_work(
    monkeypatch: pytest.MonkeyPatch,
    service_now_runtime: tuple[ProviderConfig, PublishedWorkflow],
) -> None:
    provider, published = service_now_runtime
    case = _service_now_case()
    refreshed = {
        "summary": "VPN disconnects after sleep",
        "description": "VPN disconnects after sleep on managed laptop.",
        "status": "In Progress",
        "source_snapshot_hash": "b" * 64,
    }
    reads: list[str] = []

    class Adapter:
        async def get_request_details(self, sys_id: str) -> dict[str, object]:
            reads.append(sys_id)
            return refreshed

    class ReachedModel(Exception):
        pass

    async def stop_before_model(*args: object, **kwargs: object) -> object:
        assert kwargs["source_snapshot_hash"] == "b" * 64
        assert args[0].title == refreshed["summary"]
        raise ReachedModel

    monkeypatch.setattr(main, "STATE_STORE", None)
    monkeypatch.setattr(main, "CASES", {case.id: case})
    monkeypatch.setattr(main, "_load_active_case", lambda case_id: case if case_id == case.id else None)
    monkeypatch.setattr(main, "_save_case", lambda _case: None)
    monkeypatch.setattr(main, "_private_local_mode_enabled", lambda: False)
    monkeypatch.setattr(main, "knowledge_status", lambda: {"mode": "local", "configured": True, "available": True})
    monkeypatch.setattr(main, "create_itsm_adapter", lambda provider_id: Adapter() if provider_id == "servicenow" else None)
    monkeypatch.setattr(main.ProviderConfig, "from_env", classmethod(lambda cls: provider))
    monkeypatch.setattr(main, "run_workflow", stop_before_model)
    plan = compile_published_workflow(
        published,
        expected_version=published.version,
        expected_content_hash=published.content_hash,
        provider=provider,
    )

    with pytest.raises(ReachedModel):
        await main._start_workflow_locked(
            RunRequest(case_id=case.id, candidate_count=1),
            execution_plan=plan,
            published_snapshot=published,
        )

    assert reads == [case.external_key]


@pytest.mark.asyncio
async def test_published_service_now_flow_rejects_a_ticket_from_another_source(
    monkeypatch: pytest.MonkeyPatch,
    service_now_runtime: tuple[ProviderConfig, PublishedWorkflow],
) -> None:
    provider, published = service_now_runtime
    wrong_source = _service_now_case().model_copy(
        update={"source": "demo", "external_key": None}
    )
    monkeypatch.setattr(main, "_load_active_case", lambda _case_id: wrong_source)
    plan = compile_published_workflow(
        published,
        expected_version=published.version,
        expected_content_hash=published.content_hash,
        provider=provider,
    )

    with pytest.raises(main.HTTPException) as caught:
        await main._start_workflow_locked(
            RunRequest(case_id=wrong_source.id, candidate_count=1),
            execution_plan=plan,
            published_snapshot=published,
        )

    assert caught.value.status_code == 409
    assert "selected ticket" in caught.value.detail


@pytest.mark.asyncio
async def test_approval_blocks_when_service_now_incident_changed_after_draft(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    case = _service_now_case()
    result = SimpleNamespace(source_snapshot_hash="c" * 64)

    class Adapter:
        async def get_request_details(self, _sys_id: str) -> dict[str, object]:
            return {
                "summary": case.title,
                "description": case.body,
                "status": "Resolved",
                "source_snapshot_hash": "d" * 64,
            }

    monkeypatch.setattr(main, "create_itsm_adapter", lambda _provider_id: Adapter())
    with pytest.raises(main.HTTPException) as caught:
        await main._require_current_ticket_snapshot(result, case)
    assert caught.value.status_code == 409


@pytest.mark.asyncio
async def test_fresh_service_now_draft_can_receive_human_approval(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    case = _service_now_case()
    snapshot_hash = "e" * 64
    run = SimpleNamespace(
        id="RUN-SNOW-APPROVE",
        case_id=case.id,
        status="awaiting_human",
        source_snapshot_hash=snapshot_hash,
        approval_version=0,
        score=9.5,
        draft="Approved response",
        stages=[SimpleNamespace(id="human-approval-0", status="pending", detail="")],
        human_decision=None,
    )

    class Adapter:
        async def get_request_details(self, _sys_id: str) -> dict[str, object]:
            return {
                "summary": case.title,
                "description": case.body,
                "status": case.status,
                "source_snapshot_hash": snapshot_hash,
            }

    monkeypatch.setattr(main, "STATE_STORE", None)
    monkeypatch.setattr(main, "RUNS", {run.id: run})
    monkeypatch.setattr(main, "_load_active_case", lambda _case_id: case)
    monkeypatch.setattr(main, "create_itsm_adapter", lambda _provider_id: Adapter())

    approved = await main._decide_locked(
        run.id,
        DecisionRequest(decision="approve", expected_version=0),
    )

    assert approved.status == "approved"
    assert approved.human_decision == "Approved by reviewer; not sent"


@pytest.mark.asyncio
async def test_public_reply_remains_blocked_for_approved_service_now_case(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    case = _service_now_case()
    run = SimpleNamespace(
        id="RUN-SNOW",
        case_id=case.id,
        status="approved",
        score=9,
        draft="Approved answer",
        ticket_comment_published=False,
    )
    monkeypatch.setattr(main, "STATE_STORE", None)
    monkeypatch.setattr(main, "RUNS", {run.id: run})
    monkeypatch.setattr(main, "_load_active_case", lambda _case_id: case)

    with pytest.raises(main.HTTPException) as caught:
        await main._publish_ticket_reply_locked(run.id)

    assert caught.value.status_code == 409
    assert "not linked to a Jira" in caught.value.detail
