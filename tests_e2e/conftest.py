"""Shared pytest fixtures and opaque-box helpers for Support Workflow Studio E2E tests."""

from __future__ import annotations

import json
import secrets
from collections.abc import Callable, Iterator
from pathlib import Path
from typing import Any

import httpx
import pytest

from tests_e2e.harness.mock_servers import (
    MockITSMAndKnowledgeProxy,
    MockModelServer,
    MockOIDCServer,
)
from tests_e2e.harness.processes import (
    ControlPlaneProcess,
    DemoLauncherProcess,
    RunnerProcess,
    free_tcp_port,
    postgres_base_url,
)
from tests_e2e.harness.tls_ca import EphemeralTLSBundle, create_ephemeral_tls_bundle


def create_approved_local_kb(directory: Path) -> Path:
    directory.mkdir(parents=True, exist_ok=True)
    (directory / "support_runbook.md").write_text(
        "# Approved Support Runbook\n"
        "For VPN disconnects or SSO refresh issues, verify whether normal network connectivity "
        "is available and ask for approximate time without requesting passwords, passcodes, "
        "or recovery codes. Escalate recurring errors to Tier 2.\n",
        encoding="utf-8",
    )
    (directory / ".support-workflow-approved-sources.json").write_text(
        json.dumps(
            {
                "version": 1,
                "approved_sources": [
                    {
                        "path": "support_runbook.md",
                        "approval_status": "approved",
                        "owner_ref": "kb-owner@example.test",
                        "approved_at": "2026-12-01T00:00:00Z",
                        "approval_evidence_ref": "KB-APP-100",
                    }
                ],
            }
        ),
        encoding="utf-8",
    )
    return directory


def make_linear_workflow(
    workflow_id: str,
    *,
    name: str = "E2E linear support workflow",
    connection_ref: str = "synthetic-ticket-source",
    publish_operation: str = "simulate_only",
    knowledge_source_ref: str = "synthetic-approved-knowledge",
    provider: str = "demo",
    model_ref: str = "demo:Synthetic workflow model",
    required_role: str = "Approver",
    include_normalize: bool = False,
) -> dict[str, Any]:
    nodes_spec: list[tuple[str, str, str, dict[str, Any]]] = [
        ("ticket", "ticket.trigger", "Ticket received", {"connection_ref": connection_ref}),
    ]
    if include_normalize:
        nodes_spec.append(("normalize", "ticket.normalize", "Normalize ticket", {}))
    nodes_spec.extend(
        [
            ("triage", "support.triage", "Support triage", {}),
            (
                "knowledge",
                "knowledge.search",
                "Search approved knowledge",
                {"source_ref": knowledge_source_ref},
            ),
            (
                "agent",
                "ai.agent",
                "Draft support response",
                {
                    "role": "Support analyst",
                    "instructions": "Draft a concise grounded reply and state unknowns clearly.",
                    "provider": provider,
                    "model_ref": model_ref,
                    "allowed_tools": ["knowledge.search"],
                },
            ),
            ("verify", "review.verify", "Independent verification", {}),
            ("approval", "review.human_approval", "Human approval", {"required_role": required_role}),
            (
                "publish",
                "itsm.publish",
                "Separate publication action",
                {"connection_ref": connection_ref, "operation": publish_operation},
            ),
        ]
    )
    return {
        "schema_version": 1,
        "id": workflow_id,
        "name": name,
        "version": 1,
        "status": "draft",
        "trigger_node_id": "ticket",
        "nodes": [
            {"id": nid, "type": ntype, "name": nname, "config": cfg}
            for nid, ntype, nname, cfg in nodes_spec
        ],
        "connections": [
            {
                "id": f"edge-{i}",
                "source": nodes_spec[i][0],
                "target": nodes_spec[i + 1][0],
            }
            for i in range(len(nodes_spec) - 1)
        ],
    }


def make_routing_workflow(
    workflow_id: str,
    *,
    name: str = "E2E N1-N3+ routing workflow",
    connection_ref: str = "synthetic-ticket-source",
    publish_operation: str = "simulate_only",
    knowledge_source_ref: str = "synthetic-approved-knowledge",
    provider: str = "demo",
    model_ref: str = "demo:Synthetic workflow model",
) -> dict[str, Any]:
    nodes = [
        {"id": "ticket", "type": "ticket.trigger", "name": "Trigger", "config": {"connection_ref": connection_ref}},
        {"id": "triage", "type": "support.triage", "name": "Triage", "config": {}},
        {"id": "knowledge", "type": "knowledge.search", "name": "Knowledge", "config": {"source_ref": knowledge_source_ref}},
        {
            "id": "agent_n1",
            "type": "ai.agent",
            "name": "N1 Agent",
            "config": {
                "role": "Tier 1 specialist",
                "instructions": "Answer routine requests concisely using approved knowledge.",
                "provider": provider,
                "model_ref": model_ref,
                "allowed_tools": ["knowledge.search"],
            },
        },
        {
            "id": "agent_n2",
            "type": "ai.agent",
            "name": "N2 Agent",
            "config": {
                "role": "Tier 2 specialist",
                "instructions": "Investigate technical scope and ask confirming questions.",
                "provider": provider,
                "model_ref": model_ref,
                "allowed_tools": ["knowledge.search"],
            },
        },
        {
            "id": "agent_n3",
            "type": "ai.agent",
            "name": "N3 Agent",
            "config": {
                "role": "Tier 3 specialist",
                "instructions": "Assess recurring issues and capture reproduction details.",
                "provider": provider,
                "model_ref": model_ref,
                "allowed_tools": ["knowledge.search"],
            },
        },
        {
            "id": "agent_n3_plus",
            "type": "ai.agent",
            "name": "N3+ Escalation Agent",
            "config": {
                "role": "Security & outage specialist",
                "instructions": "Prioritize containment boundaries and escalate to human review.",
                "provider": provider,
                "model_ref": model_ref,
                "allowed_tools": ["knowledge.search"],
            },
        },
        {"id": "verify", "type": "review.verify", "name": "Verify", "config": {}},
        {"id": "approval", "type": "review.human_approval", "name": "Human gate", "config": {"required_role": "Approver"}},
        {
            "id": "publish",
            "type": "itsm.publish",
            "name": "Publish",
            "config": {"connection_ref": connection_ref, "operation": publish_operation},
        },
    ]
    connections = [
        {"id": "e1", "source": "ticket", "target": "triage"},
        {"id": "e2", "source": "triage", "target": "knowledge"},
        {"id": "e3", "source": "knowledge", "target": "agent_n1", "condition": "support_level:N1"},
        {"id": "e4", "source": "knowledge", "target": "agent_n2", "condition": "support_level:N2"},
        {"id": "e5", "source": "knowledge", "target": "agent_n3", "condition": "support_level:N3"},
        {"id": "e6", "source": "knowledge", "target": "agent_n3_plus", "condition": "support_level:N3+"},
        {"id": "e7", "source": "agent_n1", "target": "verify"},
        {"id": "e8", "source": "agent_n2", "target": "verify"},
        {"id": "e9", "source": "agent_n3", "target": "verify"},
        {"id": "e10", "source": "agent_n3_plus", "target": "verify"},
        {"id": "e11", "source": "verify", "target": "approval"},
        {"id": "e12", "source": "approval", "target": "publish"},
    ]
    return {
        "schema_version": 1,
        "id": workflow_id,
        "name": name,
        "version": 1,
        "status": "draft",
        "trigger_node_id": "ticket",
        "nodes": nodes,
        "connections": connections,
    }


def create_and_publish_workflow(
    client: httpx.Client,
    definition: dict[str, Any],
    *,
    headers: dict[str, str] | None = None,
) -> dict[str, Any]:
    wf_id = definition["id"]
    create_resp = client.post(
        "/api/v1/workflows",
        json={"definition": definition},
        headers=headers,
    )
    assert create_resp.status_code == 201, create_resp.text
    created = create_resp.json()
    pub_resp = client.post(
        f"/api/v1/workflows/{wf_id}/publish",
        json={"definition": created["definition"], "expected_revision": created["revision"]},
        headers=headers,
    )
    assert pub_resp.status_code == 200, pub_resp.text
    return pub_resp.json()


@pytest.fixture(scope="session")
def tls_bundle(tmp_path_factory: pytest.TempPathFactory) -> EphemeralTLSBundle:
    return create_ephemeral_tls_bundle(tmp_path_factory.mktemp("e2e_tls"))


@pytest.fixture
def mock_proxy(tls_bundle: EphemeralTLSBundle) -> Iterator[MockITSMAndKnowledgeProxy]:
    proxy = MockITSMAndKnowledgeProxy(tls_bundle)
    try:
        yield proxy
    finally:
        proxy.close()


@pytest.fixture
def mock_model_server() -> Iterator[MockModelServer]:
    server = MockModelServer(port=0)
    try:
        yield server
    finally:
        server.close()


@pytest.fixture
def mock_oidc_server(tls_bundle: EphemeralTLSBundle) -> Iterator[MockOIDCServer]:
    server = MockOIDCServer(tls_bundle)
    try:
        yield server
    finally:
        server.close()


@pytest.fixture
def runner_factory(
    tmp_path: Path, tls_bundle: EphemeralTLSBundle
) -> Iterator[Callable[..., RunnerProcess]]:
    created: list[RunnerProcess] = []
    counter = 0

    def _spawn(
        *,
        extra_env: dict[str, str] | None = None,
        use_https: bool = False,
        db_path: Path | None = None,
        env_path: Path | None = None,
        with_tls_bundle: bool = True,
    ) -> RunnerProcess:
        nonlocal counter
        counter += 1
        work_dir = tmp_path / f"runner_{counter}"
        work_dir.mkdir(parents=True, exist_ok=True)
        proc = RunnerProcess(
            work_dir=work_dir,
            db_path=db_path or (work_dir / "state.sqlite3"),
            env_path=env_path or (work_dir / "settings.env"),
            port=free_tcp_port(),
            use_https=use_https,
            tls_bundle=tls_bundle if (with_tls_bundle or use_https) else None,
            extra_env=extra_env or {},
        )
        proc.start()
        created.append(proc)
        return proc

    try:
        yield _spawn
    finally:
        for proc in reversed(created):
            proc.stop()


@pytest.fixture
def runner(runner_factory: Callable[..., RunnerProcess]) -> RunnerProcess:
    return runner_factory()


@pytest.fixture
def demo_launcher_factory(tmp_path: Path) -> Iterator[Callable[[], DemoLauncherProcess]]:
    created: list[DemoLauncherProcess] = []
    counter = 0

    def _spawn() -> DemoLauncherProcess:
        nonlocal counter
        counter += 1
        state_dir = tmp_path / f"demo_state_{counter}"
        proc = DemoLauncherProcess(state_dir=state_dir, port=free_tcp_port())
        proc.start()
        created.append(proc)
        return proc

    try:
        yield _spawn
    finally:
        for proc in reversed(created):
            proc.stop()


@pytest.fixture(scope="session")
def postgres_dsn() -> str:
    dsn = postgres_base_url()
    if not dsn:
        pytest.skip("Postgres unavailable: set POSTGRES_TEST_URL or E2E_POSTGRES_URL")
    return dsn


@pytest.fixture
def control_plane(
    tmp_path: Path,
    tls_bundle: EphemeralTLSBundle,
    mock_oidc_server: MockOIDCServer,
    postgres_dsn: str,
) -> Iterator[ControlPlaneProcess]:
    cp_dir = tmp_path / f"cp_{secrets.token_hex(4)}"
    cp = ControlPlaneProcess(
        work_dir=cp_dir,
        port=free_tcp_port(),
        tls_bundle=tls_bundle,
        oidc_issuer=mock_oidc_server.issuer,
        oidc_jwks_uri=mock_oidc_server.jwks_uri,
        oidc_client_id=mock_oidc_server.client_id,
        oidc_audience=mock_oidc_server.audience,
        admin_postgres_url=postgres_dsn,
    )
    cp.start()
    try:
        yield cp
    finally:
        cp.close()
