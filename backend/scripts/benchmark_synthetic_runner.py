"""Measure the local runner's synthetic HTTP path without external services.

This is a small repeatable baseline, not a production capacity test. It starts
one Uvicorn worker against a temporary SQLite database, sends concurrent
published-workflow requests using the deterministic demo provider, then restarts
the app server with durable storage, replays a completed idempotency key, and
resumes a second synthetic run from a durable checkpoint after an injected
mid-run failure and expired worker lease.
"""

from __future__ import annotations

import argparse
import json
import math
import os
import platform
import socket
import sys
import tempfile
import threading
import time
from concurrent.futures import ThreadPoolExecutor
from contextlib import closing
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any, Self

REPOSITORY_ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(REPOSITORY_ROOT / "backend"))

from scripts.synthetic_environment import remove_secret_environment

SERVER_START_TIMEOUT_SECONDS = 60
SERVER_STOP_TIMEOUT_SECONDS = 30


def _percentile(values: list[float], percent: float) -> float:
    ordered = sorted(values)
    index = max(0, min(len(ordered) - 1, math.ceil(percent * len(ordered)) - 1))
    return ordered[index]


def _unused_loopback_port() -> int:
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as listener:
        listener.bind(("127.0.0.1", 0))
        return int(listener.getsockname()[1])


def _definition():
    from app.workflow_definitions import (
        WorkflowConnection,
        WorkflowDefinition,
        WorkflowNode,
    )

    node_types = (
        "ticket.trigger",
        "support.triage",
        "knowledge.search",
        "ai.agent",
        "review.verify",
        "review.human_approval",
        "itsm.publish",
    )
    configs: tuple[dict[str, object], ...] = (
        {"connection_ref": "jira-service-management"},
        {},
        {"source_ref": "local-approved-knowledge"},
        {
            "role": "Support analyst",
            "instructions": "Draft a response grounded in approved sources.",
            "provider": "demo",
            "model_ref": "demo:Synthetic benchmark model",
            "allowed_tools": ["knowledge.search"],
        },
        {},
        {"required_role": "Approver"},
        {"connection_ref": "jira-service-management", "operation": "public_reply"},
    )
    nodes = [
        WorkflowNode(
            id=f"benchmark-node-{index}",
            type=node_type,
            name=node_type,
            config=configs[index],
        )
        for index, node_type in enumerate(node_types)
    ]
    return WorkflowDefinition(
        id="synthetic-benchmark-flow",
        name="Synthetic benchmark flow",
        version=1,
        status="draft",
        trigger_node_id=nodes[0].id,
        nodes=nodes,
        connections=[
            WorkflowConnection(
                id=f"benchmark-edge-{index}",
                source=nodes[index].id,
                target=nodes[index + 1].id,
            )
            for index in range(len(nodes) - 1)
        ],
    )


class _Server:
    def __init__(self, app: Any) -> None:
        import uvicorn

        self.port = _unused_loopback_port()
        self.server = uvicorn.Server(
            uvicorn.Config(
                app,
                host="127.0.0.1",
                port=self.port,
                log_level="error",
                access_log=False,
            )
        )
        self.thread = threading.Thread(target=self.server.run, daemon=True)

    def __enter__(self) -> Self:
        import httpx

        self.thread.start()
        deadline = time.monotonic() + SERVER_START_TIMEOUT_SECONDS
        url = f"http://127.0.0.1:{self.port}/health/live"
        while time.monotonic() < deadline and self.thread.is_alive():
            try:
                if httpx.get(url, timeout=0.5).status_code == 200:
                    return self
            except httpx.HTTPError:
                time.sleep(0.05)
        self.stop()
        raise RuntimeError("The local synthetic benchmark server did not become ready.")

    def stop(self) -> None:
        self.server.should_exit = True
        self.thread.join(timeout=SERVER_STOP_TIMEOUT_SECONDS)
        if self.thread.is_alive():
            self.server.force_exit = True
            raise RuntimeError("The local synthetic benchmark server did not stop cleanly.")

    def __exit__(self, *_exc: object) -> None:
        self.stop()


def run_benchmark(request_count: int = 12, client_workers: int = 4) -> dict[str, object]:
    if not 1 <= request_count <= 1000:
        raise ValueError("request_count must be between 1 and 1000.")
    if not 1 <= client_workers <= min(64, request_count):
        raise ValueError("client_workers must be between 1 and min(64, request_count).")

    import httpx
    from app import main
    from app import workflow as workflow_runtime
    from app.fixtures import demo_cases
    from app.store import LocalStore
    from app.workflow_api import WorkflowRegistry

    settings = {
        "SUPPORT_WORKFLOW_DB_PATH": None,
        "SUPPORT_WORKFLOW_ENV_PATH": None,
        "SUPPORT_WORKFLOW_DATABASE_URL": "",
        "SUPPORT_RUNNER_AUTH_ENABLED": "false",
        "SUPPORT_WORKSPACE_ID": "",
        "SUPPORT_RUNNER_ID": "",
        "PRIVATE_LOCAL_MODE": "false",
        "MODEL_PROVIDER": "demo",
        "MODEL_NAME": "Synthetic benchmark model",
        "KNOWLEDGE_PROVIDER": "confluence",
    }
    removed_secret_environment = remove_secret_environment(os.environ)
    previous_settings = {key: os.environ.get(key) for key in settings}
    previous_globals = {
        "STATE_STORE": main.STATE_STORE,
        "CASES": main.CASES,
        "RUNS": main.RUNS,
        "WORKFLOW_LOCKS": main.WORKFLOW_LOCKS,
        "configured_workflow_registry": main.configured_workflow_registry,
        "create_itsm_adapter": main.create_itsm_adapter,
        "retrieve_configured": workflow_runtime.retrieve_configured,
        "record_published_execution_stage": main._record_published_execution_stage,
    }

    try:
        with tempfile.TemporaryDirectory(prefix="sws-synthetic-benchmark-") as raw_dir:
            root = Path(raw_dir)
            settings["SUPPORT_WORKFLOW_DB_PATH"] = str(root / "runner.sqlite3")
            settings["SUPPORT_WORKFLOW_ENV_PATH"] = str(root / "settings.env")
            for key, value in settings.items():
                if value is None:
                    os.environ.pop(key, None)
                else:
                    os.environ[key] = value
            (root / "settings.env").write_text("", encoding="utf-8")

            registry = WorkflowRegistry(root / "workflows.sqlite3")
            definition = _definition()
            registry.save_draft(definition, expected_revision=None)
            published = registry.publish_draft(definition, expected_revision=1)
            store = LocalStore(root / "runner.sqlite3")
            template = demo_cases()[0]
            cases = [
                template.model_copy(update={"id": f"BENCH-SYN-{index:04d}"})
                for index in range(request_count)
            ]
            for case in cases:
                store.save_case(case)

            main.STATE_STORE = store
            main.CASES = {case.id: case for case in cases}
            main.RUNS = {}
            main.WORKFLOW_LOCKS = {}
            main.configured_workflow_registry = lambda: registry

            def deny_external_access(*_args: object, **_kwargs: object) -> None:
                raise AssertionError("Synthetic benchmark attempted external service access.")

            main.create_itsm_adapter = deny_external_access
            workflow_runtime.retrieve_configured = deny_external_access
            base_payloads = [
                {
                    "case_id": case.id,
                    "workflow_version": published.version,
                    "workflow_content_hash": published.content_hash,
                    "idempotency_key": f"synthetic-benchmark-{index:04d}",
                    "execution_mode": "synthetic_test",
                    "candidate_count": 1,
                }
                for index, case in enumerate(cases)
            ]

            def send(index: int) -> tuple[int, float, str | None]:
                started = time.perf_counter()
                with httpx.Client(timeout=120) as client:
                    response = client.post(
                        f"http://127.0.0.1:{server.port}/api/v1/workflows/{definition.id}/runs",
                        json=base_payloads[index],
                    )
                duration = (time.perf_counter() - started) * 1000
                if response.status_code != 201:
                    return response.status_code, duration, None
                return response.status_code, duration, response.json().get("id")

            with _Server(main.app) as server:
                load_started = time.perf_counter()
                with ThreadPoolExecutor(max_workers=client_workers) as pool:
                    results = list(pool.map(send, range(request_count)))
                load_elapsed = time.perf_counter() - load_started
            status_counts: dict[str, int] = {}
            durations: list[float] = []
            run_ids: list[str] = []
            for status, duration, run_id in results:
                status_counts[str(status)] = status_counts.get(str(status), 0) + 1
                durations.append(duration)
                if run_id is not None:
                    run_ids.append(run_id)
            if len(run_ids) != request_count:
                raise RuntimeError(f"Only {len(run_ids)} of {request_count} synthetic requests succeeded.")

            # Simulate an app-server restart by reopening durable storage and
            # discarding process-local case, run, and lock dictionaries.
            recovered_store = LocalStore(root / "runner.sqlite3")
            recovered_registry = WorkflowRegistry(root / "workflows.sqlite3")
            main.STATE_STORE = recovered_store
            main.CASES = recovered_store.load_cases()
            main.RUNS = recovered_store.load_runs()
            main.WORKFLOW_LOCKS = {}
            main.configured_workflow_registry = lambda: recovered_registry
            recovery_payload = base_payloads[0]
            with _Server(main.app) as server:
                started = time.perf_counter()
                with httpx.Client(timeout=30) as client:
                    replay = client.post(
                        f"http://127.0.0.1:{server.port}/api/v1/workflows/{definition.id}/runs",
                        json=recovery_payload,
                    )
                recovery_ms = (time.perf_counter() - started) * 1000
            replayed_run = replay.json() if replay.status_code == 201 else {}
            replay_run_id = replayed_run.get("id")
            event_types = [
                event.get("event_type")
                for event in recovered_store.list_run_events(str(run_ids[0]))
            ]
            recovery_verified = (
                replay.status_code == 201
                and replay_run_id == run_ids[0]
                and event_types.count("workflow.started") == 1
                and len(recovered_store.load_runs()) == request_count
            )

            # Exercise recovery after a durable private stage checkpoint, with
            # a stale worker lease and a fresh app-server cache after restart.
            interrupted_case = template.model_copy(
                update={"id": "BENCH-INTERRUPTED-0001"}
            )
            recovered_store.save_case(interrupted_case)
            main.CASES[interrupted_case.id] = interrupted_case
            interrupted_payload = {
                "case_id": interrupted_case.id,
                "workflow_version": published.version,
                "workflow_content_hash": published.content_hash,
                "idempotency_key": "synthetic-benchmark-interrupted-0001",
                "execution_mode": "synthetic_test",
                "candidate_count": 1,
            }
            original_record_stage = main._record_published_execution_stage
            interruption = {"injected": False}

            def checkpoint_then_interrupt(*args: object, **kwargs: object) -> None:
                original_record_stage(*args, **kwargs)
                stage = args[5] if len(args) > 5 else None
                checkpoint = args[7] if len(args) > 7 else None
                if (
                    not interruption["injected"]
                    and getattr(stage, "id", None) == "investigation-lanes"
                    and checkpoint is not None
                ):
                    interruption["injected"] = True
                    raise main.HTTPException(
                        status_code=503,
                        detail="Synthetic interruption after durable checkpoint.",
                    )

            main._record_published_execution_stage = checkpoint_then_interrupt
            try:
                with _Server(main.app) as server, httpx.Client(timeout=30) as client:
                    interrupted = client.post(
                            f"http://127.0.0.1:{server.port}/api/v1/workflows/{definition.id}/runs",
                            json=interrupted_payload,
                        )
            finally:
                main._record_published_execution_stage = original_record_stage
            if interrupted.status_code != 503 or not interruption["injected"]:
                raise RuntimeError(
                    "The synthetic run did not stop after its durable investigation checkpoint."
                )

            # A hard process exit cannot release its lease. Move the durable
            # claim past expiry to represent recovery by a new worker.
            expired_at = (datetime.now(UTC) - timedelta(seconds=1)).isoformat()
            with closing(recovered_store._connect()) as connection:
                connection.execute(
                    "UPDATE published_run_claims SET state='running',lease_until=?,updated_at=? "
                    "WHERE workspace_id=? AND idempotency_key=?",
                    (
                        expired_at,
                        expired_at,
                        recovered_store.workspace_id,
                        interrupted_payload["idempotency_key"],
                    ),
                )
                connection.commit()

            restarted_store = LocalStore(root / "runner.sqlite3")
            main.STATE_STORE = restarted_store
            main.CASES = restarted_store.load_cases()
            main.RUNS = restarted_store.load_runs()
            main.WORKFLOW_LOCKS = {}
            restarted_registry = WorkflowRegistry(root / "workflows.sqlite3")
            main.configured_workflow_registry = lambda: restarted_registry
            with _Server(main.app) as server, httpx.Client(timeout=60) as client:
                resumed = client.post(
                        f"http://127.0.0.1:{server.port}/api/v1/workflows/{definition.id}/runs",
                        json=interrupted_payload,
                    )
            resumed_run = resumed.json() if resumed.status_code == 201 else {}
            resumed_run_id = resumed_run.get("id")
            resumed_events = (
                restarted_store.list_run_events(str(resumed_run_id))
                if resumed_run_id
                else []
            )
            resumed_steps = (
                restarted_store.list_execution_steps(str(resumed_run_id))
                if resumed_run_id
                else []
            )
            resumed_stage_ids = [
                stage.get("id") for stage in resumed_run.get("stages", [])
            ]
            interrupted_resume_verified = (
                resumed.status_code == 201
                and resumed_run_id is not None
                and resumed_run.get("status") == "awaiting_human"
                and resumed_run.get("ticket_comment_published") is False
                and resumed_stage_ids.count("investigation-lanes") == 1
                and resumed_stage_ids.count("intake") == 1
                and sum(event.get("event_type") == "workflow.started" for event in resumed_events) == 1
                and any(
                    step.get("attempt") == 1
                    and step.get("stage_id") == "investigation-lanes"
                    for step in resumed_steps
                )
                and not any(
                    step.get("attempt") == 2 and step.get("stage_id") == "intake"
                    for step in resumed_steps
                )
            )

            summary = {
                "scope": "single local Uvicorn worker; synthetic tickets; demo provider; SQLite",
                "environment": {
                    "platform": platform.platform(),
                    "python": platform.python_version(),
                    "processor": platform.processor() or "unavailable",
                    "logical_cpu_count": os.cpu_count(),
                },
                "load": {
                    "requests": request_count,
                    "http_client_workers": client_workers,
                    "uvicorn_workers": 1,
                    "wall_seconds": round(load_elapsed, 3),
                    "throughput_runs_per_second": round(request_count / load_elapsed, 2),
                    "http_status_counts": status_counts,
                    "latency_ms": {
                        "p50": round(_percentile(durations, 0.50), 2),
                        "p95": round(_percentile(durations, 0.95), 2),
                        "max": round(max(durations), 2),
                    },
                    "queue_delay": "not instrumented separately; included in HTTP latency",
                },
                "recovery": {
                    "replayed_completed_run_after_server_restart_with_cache_reset": recovery_verified,
                    "same_run_id": replay_run_id == run_ids[0],
                    "workflow_started_events_for_replayed_run": event_types.count("workflow.started"),
                    "replay_http_status": replay.status_code,
                    "replay_latency_ms": round(recovery_ms, 2),
                    "resumed_interrupted_run_from_checkpoint_after_restart": interrupted_resume_verified,
                    "interrupted_run_http_status": interrupted.status_code,
                    "resumed_run_http_status": resumed.status_code,
                    "resumed_run_id": resumed_run_id,
                    "resumed_run_stage_ids": resumed_stage_ids,
                    "resumed_run_attempt_count": max(
                        (int(step.get("attempt", 0)) for step in resumed_steps),
                        default=0,
                    ),
                    "total_durable_runs": len(restarted_store.load_runs()),
                },
                "guardrails": {
                    "external_itsm_calls": 0,
                    "remote_knowledge_calls": 0,
                    "external_model_calls": 0,
                    "public_replies": 0,
                    "human_review_required": True,
                },
                "capacity_claim": "none; this baseline does not measure multi-process, Postgres, live-provider, or hosted-control-plane capacity",
            }
            if not recovery_verified or not interrupted_resume_verified:
                raise RuntimeError("A synthetic durable run recovery check failed.")
            return summary
    finally:
        for key, previous in previous_settings.items():
            if previous is None:
                os.environ.pop(key, None)
            else:
                os.environ[key] = previous
        os.environ.update(removed_secret_environment)
        main.STATE_STORE = previous_globals["STATE_STORE"]
        main.CASES = previous_globals["CASES"]
        main.RUNS = previous_globals["RUNS"]
        main.WORKFLOW_LOCKS = previous_globals["WORKFLOW_LOCKS"]
        main.configured_workflow_registry = previous_globals["configured_workflow_registry"]
        main.create_itsm_adapter = previous_globals["create_itsm_adapter"]
        workflow_runtime.retrieve_configured = previous_globals["retrieve_configured"]
        main._record_published_execution_stage = previous_globals[
            "record_published_execution_stage"
        ]


def main_cli() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--requests", type=int, default=12, help="Synthetic workflows to run (1–1000).")
    parser.add_argument("--workers", type=int, default=4, help="Concurrent HTTP clients (1–64).")
    args = parser.parse_args()
    print(json.dumps(run_benchmark(args.requests, args.workers), indent=2))


if __name__ == "__main__":
    main_cli()
