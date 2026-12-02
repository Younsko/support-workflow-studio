"""Exercise published-run idempotency and concurrent runs across two processes.

This CI smoke check uses one synthetic ticket and the deterministic demo
provider. It does not configure or call a live ITSM, knowledge, or model
service, and it never approves or publishes a reply.
"""

from __future__ import annotations

import argparse
import json
import math
import os
import platform
import socket
import subprocess
import sys
import tempfile
import threading
import time
from collections import Counter
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from typing import Any
from urllib.error import HTTPError, URLError
from urllib.request import Request, urlopen
from uuid import uuid4

ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(ROOT / "backend"))

from scripts.synthetic_environment import remove_secret_environment

START_TIMEOUT_SECONDS = 60
REQUEST_TIMEOUT_SECONDS = 30


def _percentile(values: list[float], percentile: float) -> float:
    ordered = sorted(values)
    if not ordered:
        raise ValueError("At least one request duration is required.")
    index = max(0, min(len(ordered) - 1, math.ceil(percentile * len(ordered)) - 1))
    return ordered[index]


def _port() -> int:
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as listener:
        listener.bind(("127.0.0.1", 0))
        return int(listener.getsockname()[1])


def _request(
    base: str,
    path: str,
    *,
    payload: dict[str, Any] | None = None,
    timeout: int = REQUEST_TIMEOUT_SECONDS,
) -> tuple[int, Any]:
    body = json.dumps(payload).encode() if payload is not None else None
    request = Request(
        f"{base}{path}",
        data=body,
        headers={"Content-Type": "application/json"} if body is not None else {},
        method="POST" if body is not None else "GET",
    )
    try:
        with urlopen(request, timeout=timeout) as response:
            return response.status, json.loads(response.read())
    except HTTPError as exc:
        response_body = exc.read()
        try:
            payload = json.loads(response_body)
        except (json.JSONDecodeError, UnicodeDecodeError):
            payload = {
                "error": "non_json_http_error",
                "reason": str(exc.reason),
                "content_type": exc.headers.get("Content-Type"),
                "body_bytes": len(response_body),
            }
        return exc.code, payload


def _definition(workflow_id: str) -> dict[str, Any]:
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
        {"connection_ref": "synthetic-ticket-source"},
        {},
        {"source_ref": "synthetic-approved-knowledge"},
        {
            "role": "Support analyst",
            "instructions": "Draft a response grounded in approved sources.",
            "provider": "demo",
            "model_ref": "demo:Synthetic workflow model",
            "allowed_tools": ["knowledge.search"],
        },
        {},
        {"required_role": "Approver"},
        {
            "connection_ref": "synthetic-ticket-source",
            "operation": "simulate_only",
        },
    )
    nodes = [
        {
            "id": f"node-{index}",
            "type": node_type,
            "name": node_type,
            "config": configs[index],
        }
        for index, node_type in enumerate(node_types)
    ]
    return {
        "id": workflow_id,
        "name": "CI multi-process idempotency smoke",
        "version": 1,
        "status": "draft",
        "trigger_node_id": "node-0",
        "nodes": nodes,
        "connections": [
            {"id": f"edge-{index}", "source": f"node-{index}", "target": f"node-{index + 1}"}
            for index in range(len(nodes) - 1)
        ],
    }


def _wait_ready(
    base: str,
    process: subprocess.Popen[bytes],
    *,
    log_path: Path,
    database_url: str,
) -> None:
    deadline = time.monotonic() + START_TIMEOUT_SECONDS
    last_error = "runner process exited before readiness"
    while time.monotonic() < deadline:
        if process.poll() is not None:
            logs = log_path.read_text(encoding="utf-8", errors="replace")
            if database_url:
                logs = logs.replace(database_url, "[redacted database URL]")
            raise RuntimeError(
                f"runner process exited with status {process.returncode}: {logs[-4000:]}"
            )
        try:
            status, _ = _request(base, "/health/ready", timeout=2)
            if status == 200:
                return
            last_error = f"health endpoint returned HTTP {status}"
        except (OSError, URLError, TimeoutError) as exc:
            last_error = str(exc)
        time.sleep(0.25)
    raise RuntimeError(f"runner did not become ready: {last_error}")


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument(
        "--sqlite",
        action="store_true",
        help="Use one temporary shared SQLite file for local two-process validation.",
    )
    parser.add_argument(
        "--load-requests",
        type=int,
        default=32,
        help="Number of independent synthetic runs in the load check (1–256).",
    )
    parser.add_argument(
        "--load-clients",
        type=int,
        default=8,
        help="Concurrent HTTP clients in the load check (1–64).",
    )
    args = parser.parse_args()
    if not 1 <= args.load_requests <= 256:
        parser.error("--load-requests must be from 1 to 256")
    if not 1 <= args.load_clients <= 64:
        parser.error("--load-clients must be from 1 to 64")
    database_url = "" if args.sqlite else os.getenv("POSTGRES_TEST_URL", "").strip()
    if not args.sqlite and not database_url:
        raise RuntimeError("POSTGRES_TEST_URL is required for this smoke check.")

    workspace_id = uuid4().hex
    runner_id = uuid4().hex
    workflow_id = f"ci-{uuid4().hex}"
    case_title = "Synthetic calendar sync support request"
    ports = (_port(), _port())
    processes: list[subprocess.Popen[bytes]] = []
    log_files = []

    with tempfile.TemporaryDirectory(prefix="sws-postgres-multiworker-") as raw:
        root = Path(raw)
        empty_env = root / "settings.env"
        empty_env.write_text("", encoding="utf-8")
        base_environment = os.environ.copy()
        remove_secret_environment(base_environment)
        base_environment.update(
            {
                "PYTHONPATH": str(ROOT / "backend")
                + os.pathsep
                + base_environment.get("PYTHONPATH", ""),
                "SUPPORT_WORKFLOW_ENV_PATH": str(empty_env),
                "SUPPORT_WORKSPACE_ID": workspace_id,
                "SUPPORT_RUNNER_ID": runner_id,
                "SUPPORT_RUNNER_AUTH_ENABLED": "false",
                "PRIVATE_LOCAL_MODE": "false",
                "MODEL_PROVIDER": "demo",
                "MODEL_NAME": "Synthetic workflow model",
                "KNOWLEDGE_PROVIDER": "confluence",
                "ALLOW_EXTERNAL_TICKET_INFERENCE": "false",
            }
        )
        if database_url:
            base_environment["SUPPORT_WORKFLOW_DATABASE_URL"] = database_url
        else:
            base_environment.pop("SUPPORT_WORKFLOW_DATABASE_URL", None)
            base_environment["SUPPORT_WORKFLOW_DB_PATH"] = str(root / "shared.sqlite3")
        try:
            for index, port in enumerate(ports):
                environment = base_environment.copy()
                environment["SUPPORT_WORKFLOW_DB_PATH"] = str(
                    root / ("shared.sqlite3" if args.sqlite else f"runner-{index}.sqlite3")
                )
                log_path = root / f"runner-{index}.log"
                log_file = log_path.open("wb")
                log_files.append(log_file)
                process = subprocess.Popen(
                    [
                        sys.executable,
                        "-m",
                        "uvicorn",
                        "app.main:app",
                        "--host",
                        "127.0.0.1",
                        "--port",
                        str(port),
                        "--log-level",
                        "error",
                    ],
                    cwd=ROOT / "backend",
                    env=environment,
                    stdout=log_file,
                    stderr=subprocess.STDOUT,
                )
                processes.append(process)
                _wait_ready(
                    f"http://127.0.0.1:{port}",
                    process,
                    log_path=log_path,
                    database_url=database_url,
                )
                log_file.close()

            bases = [f"http://127.0.0.1:{port}" for port in ports]
            definition = _definition(workflow_id)
            status, saved = _request(
                bases[0],
                "/api/v1/workflows",
                payload={"definition": definition},
            )
            assert status == 201 and saved["revision"] == 1, saved
            status, published = _request(
                bases[0],
                f"/api/v1/workflows/{workflow_id}/publish",
                payload={"definition": definition, "expected_revision": 1},
            )
            assert status == 200, published
            content_hash = published["content_hash"]

            status, case = _request(
                bases[0],
                "/api/cases",
                payload={
                    "title": case_title,
                    "requester": "Synthetic CI User",
                    "body": "Calendar sync stopped after a recent application update.",
                    "impact": "One fictional user is affected.",
                },
            )
            assert status == 201 and case["source"] == "demo", case

            run_request = {
                "case_id": case["id"],
                "workflow_version": 1,
                "workflow_content_hash": content_hash,
                "idempotency_key": f"ci-multiworker-{uuid4().hex}",
                "candidate_count": 1,
                "execution_mode": "synthetic_test",
            }
            barrier = threading.Barrier(2)

            def start_on(base: str) -> tuple[int, Any]:
                barrier.wait(timeout=10)
                return _request(
                    base,
                    f"/api/v1/workflows/{workflow_id}/runs",
                    payload=run_request,
                )

            with ThreadPoolExecutor(max_workers=2) as pool:
                first, second = list(pool.map(start_on, bases))
            responses = (first, second)
            assert all(status in {201, 409} for status, _ in responses), responses
            initial_results = [body for status, body in responses if status == 201]
            run_id = initial_results[0]["id"] if initial_results else None

            if run_id is None:
                status, replay = _request(
                    bases[0],
                    f"/api/v1/workflows/{workflow_id}/runs",
                    payload=run_request,
                )
                assert status == 201, replay
                run_id = replay["id"]

            assert all(
                body.get("id") == run_id
                for status, body in responses
                if status == 201
            ), responses
            status, events = _request(bases[1], f"/api/workflows/{run_id}/events")
            assert status == 200, events
            started_events = [
                event for event in events if event.get("event_type") == "workflow.started"
            ]
            assert len(started_events) == 1, events
            status, saved_run = _request(
                bases[1], f"/api/workflows/latest/{case['id']}"
            )
            assert status == 200, saved_run
            assert saved_run["status"] == "awaiting_human", saved_run
            assert saved_run["provider_mode"] == "demo", saved_run
            assert saved_run["model_calls"] == 0, saved_run
            assert saved_run["ticket_comment_published"] is False, saved_run

            independent_cases = []
            for index in range(2):
                status, independent_case = _request(
                    bases[index],
                    "/api/cases",
                    payload={
                        "title": f"Synthetic independent worker request {index + 1}",
                        "requester": f"Synthetic CI User {index + 1}",
                        "body": f"A fictional support issue for independent worker {index + 1}.",
                        "impact": "One synthetic user is affected.",
                    },
                )
                assert status == 201 and independent_case["source"] == "demo", independent_case
                independent_cases.append(independent_case)

            independent_requests = [
                {
                    "case_id": independent_case["id"],
                    "workflow_version": 1,
                    "workflow_content_hash": content_hash,
                    "idempotency_key": f"ci-independent-{uuid4().hex}",
                    "candidate_count": 1,
                    "execution_mode": "synthetic_test",
                }
                for independent_case in independent_cases
            ]
            independent_barrier = threading.Barrier(2)

            def start_independent(index: int) -> tuple[int, Any]:
                independent_barrier.wait(timeout=10)
                return _request(
                    bases[index],
                    f"/api/v1/workflows/{workflow_id}/runs",
                    payload=independent_requests[index],
                )

            with ThreadPoolExecutor(max_workers=2) as pool:
                independent_responses = list(pool.map(start_independent, range(2)))
            assert all(status == 201 for status, _ in independent_responses), independent_responses
            independent_run_ids = [body["id"] for _, body in independent_responses]
            assert len(set(independent_run_ids)) == 2, independent_responses
            for index, run_id in enumerate(independent_run_ids):
                other_process = bases[1 - index]
                status, independent_run = _request(
                    other_process, f"/api/v1/runs/{run_id}"
                )
                assert status == 200 and independent_run["id"] == run_id, independent_run
                assert independent_run["status"] == "awaiting_human", independent_run
                assert independent_run["model_calls"] == 0, independent_run
                assert independent_run["ticket_comment_published"] is False, independent_run
                status, independent_events = _request(
                    other_process, f"/api/v1/runs/{run_id}/events"
                )
                assert status == 200, independent_events
                assert sum(
                    event.get("event_type") == "workflow.started"
                    for event in independent_events
                ) == 1, independent_events

            decision_run_id = independent_run_ids[0]
            status, decision_run = _request(
                bases[1], f"/api/v1/runs/{decision_run_id}"
            )
            assert status == 200 and decision_run["status"] == "awaiting_human", decision_run
            decision_request = {
                "decision": "reject",
                "expected_version": decision_run["approval_version"],
            }
            decision_barrier = threading.Barrier(2)

            def reject_on(base: str) -> tuple[int, Any]:
                decision_barrier.wait(timeout=10)
                return _request(
                    base,
                    f"/api/v1/runs/{decision_run_id}/decision",
                    payload=decision_request,
                )

            with ThreadPoolExecutor(max_workers=2) as pool:
                decision_responses = list(pool.map(reject_on, bases))
            assert sorted(status for status, _ in decision_responses) == [200, 409], decision_responses
            status, decided_run = _request(
                bases[1], f"/api/v1/runs/{decision_run_id}"
            )
            assert status == 200 and decided_run["status"] == "rejected", decided_run
            assert decided_run["ticket_comment_published"] is False, decided_run
            status, decision_events = _request(
                bases[0], f"/api/v1/runs/{decision_run_id}/events"
            )
            assert status == 200, decision_events
            assert sum(
                event.get("event_type") == "decision.rejected"
                for event in decision_events
            ) == 1, decision_events

            load_cases = []
            for index in range(args.load_requests):
                status, load_case = _request(
                    bases[index % len(bases)],
                    "/api/cases",
                    payload={
                        "title": f"Synthetic load request {index + 1}",
                        "requester": f"Synthetic load user {index + 1}",
                        "body": "A fictional support issue for runner load measurement.",
                        "impact": "One synthetic user is affected.",
                    },
                )
                assert status == 201 and load_case["source"] == "demo", load_case
                load_cases.append(load_case)

            load_payloads = [
                {
                    "case_id": case["id"],
                    "workflow_version": 1,
                    "workflow_content_hash": content_hash,
                    "idempotency_key": f"ci-load-{uuid4().hex}",
                    "candidate_count": 1,
                    "execution_mode": "synthetic_test",
                }
                for case in load_cases
            ]
            client_count = min(args.load_clients, args.load_requests)
            load_start = threading.Event()

            def submit_load(index: int) -> tuple[int, float, Any]:
                if not load_start.wait(timeout=30):
                    raise TimeoutError("Synthetic load start signal was not released.")
                started = time.perf_counter()
                status, body = _request(
                    bases[index % len(bases)],
                    f"/api/v1/workflows/{workflow_id}/runs",
                    payload=load_payloads[index],
                    timeout=REQUEST_TIMEOUT_SECONDS * 4,
                )
                return status, (time.perf_counter() - started) * 1000, body

            with ThreadPoolExecutor(max_workers=client_count) as pool:
                futures = [
                    pool.submit(submit_load, index)
                    for index in range(args.load_requests)
                ]
                load_started = time.perf_counter()
                load_start.set()
                load_results = [
                    future.result(timeout=REQUEST_TIMEOUT_SECONDS * 4 + 30)
                    for future in futures
                ]
            load_elapsed = time.perf_counter() - load_started
            load_status_counts = dict(Counter(str(status) for status, _, _ in load_results))
            load_durations = [duration for _, duration, _ in load_results]
            load_runs = [body for status, _, body in load_results if status == 201]
            load_run_ids = [
                str(body["id"])
                for body in load_runs
                if isinstance(body, dict) and body.get("id")
            ]
            if (
                load_status_counts != {"201": args.load_requests}
                or len(load_run_ids) != args.load_requests
                or len(set(load_run_ids)) != args.load_requests
            ):
                raise RuntimeError(
                    "Multi-worker synthetic load did not produce one successful distinct run per ticket: "
                    f"{load_status_counts}"
                )
            if any(
                body.get("status") != "awaiting_human"
                or body.get("ticket_comment_published") is not False
                or body.get("model_calls") != 0
                for body in load_runs
            ):
                raise RuntimeError("A synthetic load run escaped its human-review gate.")
            multiworker_load = {
                "scope": (
                    "two runner processes; shared SQLite; synthetic tickets; deterministic demo provider"
                    if args.sqlite
                    else "two runner processes; shared PostgreSQL; synthetic tickets; deterministic demo provider"
                ),
                "environment": {
                    "platform": platform.platform(),
                    "python": platform.python_version(),
                    "logical_cpu_count": os.cpu_count(),
                    "uvicorn_workers_per_process": 1,
                },
                "shared_store": "SQLite (local smoke)" if args.sqlite else "PostgreSQL",
                "requests": args.load_requests,
                "concurrent_http_clients": client_count,
                "runner_processes": len(bases),
                "wall_seconds": round(load_elapsed, 3),
                "throughput_runs_per_second": round(args.load_requests / load_elapsed, 2),
                "latency_ms": {
                    "p50": round(_percentile(load_durations, 0.50), 2),
                    "p95": round(_percentile(load_durations, 0.95), 2),
                    "max": round(max(load_durations), 2),
                },
                "http_status_counts": load_status_counts,
                "completed_synthetic_runs": len(load_run_ids),
                "awaiting_human_review": len(load_runs),
                "external_model_calls": 0,
                "public_replies": 0,
                "capacity_claim": "none; this synthetic measurement is not a production capacity or SLO claim",
            }

            print(
                json.dumps(
                    {
                        "runner_processes": 2,
                        "shared_store": "SQLite (local smoke)" if args.sqlite else "PostgreSQL",
                        "concurrent_same_key_requests": [status for status, _ in responses],
                        "single_run_id_observed_by_both": True,
                        "workflow_started_events": len(started_events),
                        "run_status": saved_run["status"],
                        "model_calls": saved_run["model_calls"],
                        "external_publication": saved_run["ticket_comment_published"],
                        "concurrent_distinct_ticket_requests": [
                            status for status, _ in independent_responses
                        ],
                        "distinct_run_ids": len(set(independent_run_ids)) == 2,
                        "both_runs_and_audits_visible_from_other_process": True,
                        "both_runs_stopped_for_human_review": all(
                            body["status"] == "awaiting_human"
                            and body["ticket_comment_published"] is False
                            for _, body in independent_responses
                        ),
                        "concurrent_human_rejections": [
                            status for status, _ in decision_responses
                        ],
                        "single_durable_human_decision": decided_run["status"] == "rejected"
                        and sum(
                            event.get("event_type") == "decision.rejected"
                            for event in decision_events
                        ) == 1,
                        "human_decision_published_externally": decided_run[
                            "ticket_comment_published"
                        ],
                        "multiworker_load": multiworker_load,
                        "external_services_used": False,
                    },
                    indent=2,
                )
            )
        finally:
            failed = sys.exc_info()[0] is not None
            for process in reversed(processes):
                if process.poll() is None:
                    process.terminate()
            for process in reversed(processes):
                try:
                    process.wait(timeout=10)
                except subprocess.TimeoutExpired:
                    process.kill()
                    process.wait(timeout=5)
            if failed:
                print("Runner logs captured before smoke-test cleanup:", file=sys.stderr)
                for index, _log_file in enumerate(log_files):
                    log_path = root / f"runner-{index}.log"
                    if not log_path.exists():
                        continue
                    logs = log_path.read_text(encoding="utf-8", errors="replace")
                    if database_url:
                        logs = logs.replace(database_url, "[redacted database URL]")
                    if logs.strip():
                        print(f"--- runner {index + 1} ---", file=sys.stderr)
                        print(logs[-6000:], file=sys.stderr)
            for log_file in log_files:
                log_file.close()


if __name__ == "__main__":
    main()
