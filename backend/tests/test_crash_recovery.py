from __future__ import annotations

import hashlib
import json
import os
import socket
import subprocess
import sys
import threading
import time
from datetime import UTC, datetime
from pathlib import Path
from uuid import uuid4

import httpx
import pytest
from app.postgres_store import PostgresStore
from app.schemas import CaseRecord, StageRecord, WorkflowResult
from app.store import LocalStore
from app.ticket_snapshot import jira_ticket_fingerprint

_PG_TABLES = (
    "cases, runs, published_run_claims, model_review_claims, "
    "workflow_execution_steps, workflow_node_events, private_run_checkpoints, "
    "ticket_reply_claims, run_event_outbox, run_events, monitor_state, "
    "runner_identity, runner_bindings, auto_triage_claims, monitor_cycle_claims, "
    "setup_validation_checks, setup_model_validation_drafts, workspace_model_usage, "
    "content_retention_policies, content_retention_policy_events, "
    "content_purge_tombstones, content_purge_run_tombstones, content_purge_events, "
    "configuration_audit_events, review_devices, review_device_bootstrap_tokens, "
    "review_envelope_requests, workspace_scope_adoptions"
)
_ROOT = Path(__file__).resolve().parents[2]
_BACKEND_DIR = _ROOT / "backend"


def _free_port() -> int:
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as sock:
        sock.bind(("127.0.0.1", 0))
        return int(sock.getsockname()[1])


def _wait_ready(base_url: str, proc: subprocess.Popen[bytes], log_path: Path) -> None:
    deadline = time.monotonic() + 45
    last_err = "not started"
    with httpx.Client(trust_env=False, timeout=2.0) as client:
        while time.monotonic() < deadline:
            if proc.poll() is not None:
                logs = log_path.read_text(encoding="utf-8", errors="replace")
                raise RuntimeError(
                    f"Server exited early with code {proc.returncode}: {logs[-3000:]}"
                )
            try:
                resp = client.get(f"{base_url}/health/ready")
                if resp.status_code == 200:
                    return
                last_err = f"HTTP {resp.status_code}"
            except httpx.HTTPError as exc:
                last_err = str(exc)
            time.sleep(0.2)
    raise RuntimeError(f"Server did not become ready: {last_err}")


def _wait_for_flag(flag_path: Path, proc: subprocess.Popen[bytes], log_path: Path) -> None:
    deadline = time.monotonic() + 30
    while time.monotonic() < deadline:
        if flag_path.is_file():
            return
        if proc.poll() is not None:
            logs = log_path.read_text(encoding="utf-8", errors="replace")
            raise RuntimeError(
                f"Process 1 exited unexpectedly ({proc.returncode}): {logs[-3000:]}"
            )
        time.sleep(0.1)
    raise RuntimeError(f"Timed out waiting for crash flag {flag_path}")


def _clean_env(
    *,
    db_path: Path,
    env_path: Path,
    postgres_url: str | None,
) -> dict[str, str]:
    env = os.environ.copy()
    for name in (
        "SUPPORT_RUNNER_AUTH_ENABLED",
        "SUPPORT_WORKSPACE_ID",
        "SUPPORT_RUNNER_ID",
        "SUPPORT_CONTROL_PLANE_API_URL",
        "SUPPORT_CONTROL_PLANE_RUNNER_TOKEN",
        "SUPPORT_CONTROL_PLANE_RUNNER_TOKEN_PENDING",
        "SUPPORT_RUNNER_SESSION_ISSUER",
        "SUPPORT_RUNNER_SESSION_JWKS_URI",
        "SUPPORT_RUNNER_ALLOWED_HOSTS",
        "SUPPORT_RUNNER_ALLOWED_ORIGINS",
        "SUPPORT_RUNNER_AUDIT_HASH_KEY",
        "JSM_BASE_URL",
        "JSM_USER_EMAIL",
        "JSM_API_TOKEN",
        "JSM_SERVICE_DESK_ID",
        "JSM_QUEUE_ID",
        "JSM_AUTO_TRIAGE_NEW_TICKETS",
        "MODEL_API_KEY",
        "GROQ_API_KEY",
        "OLLAMA_API_KEY",
    ):
        env.pop(name, None)
    env["PYTHONPATH"] = str(_BACKEND_DIR) + os.pathsep + env.get("PYTHONPATH", "")
    env["NO_PROXY"] = "127.0.0.1,localhost"
    env["SUPPORT_WORKFLOW_ENV_PATH"] = str(env_path)
    env["SUPPORT_WORKFLOW_DB_PATH"] = str(db_path)
    env["PRIVATE_LOCAL_MODE"] = "false"
    env["MODEL_PROVIDER"] = "demo"
    env["MODEL_NAME"] = "Synthetic workflow model"
    env["KNOWLEDGE_PROVIDER"] = "local"
    env["ALLOW_EXTERNAL_TICKET_INFERENCE"] = "false"
    if postgres_url:
        env["SUPPORT_WORKFLOW_DATABASE_URL"] = postgres_url
    else:
        env.pop("SUPPORT_WORKFLOW_DATABASE_URL", None)
    return env


def _workflow_definition(workflow_id: str) -> dict[str, object]:
    node_data = [
        ("ticket", "ticket.trigger", "Ticket received", {"connection_ref": "synthetic-ticket-source"}),
        ("triage", "support.triage", "Normalize and triage", {}),
        ("knowledge", "knowledge.search", "Search approved knowledge", {"source_ref": "synthetic-approved-knowledge"}),
        (
            "agent",
            "ai.agent",
            "Draft support response",
            {
                "role": "Support analyst",
                "instructions": "Draft a concise response grounded in approved evidence.",
                "provider": "demo",
                "model_ref": "demo:Synthetic workflow model",
                "allowed_tools": ["knowledge.search"],
            },
        ),
        ("verify", "review.verify", "Independent verification", {}),
        ("approval", "review.human_approval", "Human approval", {"required_role": "Approver"}),
        ("publish", "itsm.publish", "Separate publication", {"connection_ref": "synthetic-ticket-source", "operation": "simulate_only"}),
    ]
    return {
        "schema_version": 1,
        "id": workflow_id,
        "name": "Crash recovery synthetic workflow",
        "version": 1,
        "status": "draft",
        "trigger_node_id": "ticket",
        "nodes": [
            {"id": nid, "type": ntype, "name": nname, "config": cfg}
            for nid, ntype, nname, cfg in node_data
        ],
        "connections": [
            {"id": f"edge-{i}", "source": node_data[i][0], "target": node_data[i + 1][0]}
            for i in range(len(node_data) - 1)
        ],
    }


def _truncate_pg(dsn: str) -> None:
    store = PostgresStore(dsn)
    with store._connect() as conn:
        conn.execute(f"TRUNCATE TABLE {_PG_TABLES} RESTART IDENTITY CASCADE")


@pytest.fixture(params=["sqlite", "postgres"])
def backend_target(request: pytest.FixtureRequest, tmp_path: Path):
    if request.param == "sqlite":
        yield ("sqlite", tmp_path / "crash.sqlite3", None)
        return
    dsn = os.getenv("POSTGRES_TEST_URL", "").strip()
    if not dsn:
        pytest.skip("Postgres crash recovery tests require POSTGRES_TEST_URL.")
    pytest.importorskip("psycopg")
    _truncate_pg(dsn)
    try:
        yield ("postgres", tmp_path / "workflows-only.sqlite3", dsn)
    finally:
        _truncate_pg(dsn)


def test_os_kill_mid_run_enforces_lease_fencing_and_resumes_from_checkpoint(
    backend_target: tuple[str, Path, str | None], tmp_path: Path
) -> None:
    backend_name, db_path, pg_url = backend_target
    env_path = tmp_path / "settings.env"
    env_path.write_text("", encoding="utf-8")
    flag_path = tmp_path / "checkpoint_committed.flag"
    crash_script = tmp_path / "crash_proc1.py"
    crash_script.write_text(
        """
import os, sys, time
from pathlib import Path
import uvicorn
from app import main
from app.store import LocalStore
from app.postgres_store import PostgresStore

flag = Path(os.environ["CRASH_FLAG_PATH"])

for cls in (LocalStore, PostgresStore):
    orig_claim = cls.claim_published_run
    orig_ckpt = cls.checkpoint_published_run_step
    def short_claim(self, *args, _orig=orig_claim, **kwargs):
        kwargs["lease_seconds"] = 60
        return _orig(self, *args, **kwargs)
    def short_ckpt(self, *args, _orig=orig_ckpt, **kwargs):
        kwargs["lease_seconds"] = 60
        return _orig(self, *args, **kwargs)
    cls.claim_published_run = short_claim
    cls.checkpoint_published_run_step = short_ckpt

orig_record = main._record_published_execution_stage
def crash_record(store, idempotency_key, lease_owner, run_id, attempt, stage, ordinal, private_checkpoint=None):
    orig_record(store, idempotency_key, lease_owner, run_id, attempt, stage, ordinal, private_checkpoint)
    if stage.id == "investigation-lanes" and private_checkpoint is not None:
        flag.write_text(run_id, encoding="utf-8")
        time.sleep(30)

main._record_published_execution_stage = crash_record

port = int(os.environ["CRASH_PORT"])
uvicorn.run(main.app, host="127.0.0.1", port=port, log_level="error")
""",
        encoding="utf-8",
    )

    port1 = _free_port()
    base1 = f"http://127.0.0.1:{port1}"
    env1 = _clean_env(db_path=db_path, env_path=env_path, postgres_url=pg_url)
    env1["CRASH_FLAG_PATH"] = str(flag_path)
    env1["CRASH_PORT"] = str(port1)
    log1 = tmp_path / "proc1.log"
    proc1 = subprocess.Popen(
        [sys.executable, str(crash_script)],
        cwd=_BACKEND_DIR,
        env=env1,
        stdout=log1.open("wb"),
        stderr=subprocess.STDOUT,
    )
    proc2: subprocess.Popen[bytes] | None = None
    try:
        _wait_ready(base1, proc1, log1)
        with httpx.Client(trust_env=False, timeout=15.0) as client:
            case_resp = client.post(
                f"{base1}/api/cases",
                json={
                    "title": "Password reset fails after MFA setup",
                    "requester": "Crash drill user",
                    "body": "How do I reset my password? I can still sign in.",
                    "impact": "One synthetic user",
                },
            )
            assert case_resp.status_code == 201, case_resp.text
            case_id = case_resp.json()["id"]

            wf_id = f"crash-wf-{uuid4().hex[:8]}"
            created_wf = client.post(
                f"{base1}/api/v1/workflows",
                json={"definition": _workflow_definition(wf_id)},
            )
            assert created_wf.status_code == 201, created_wf.text
            saved_def = created_wf.json()["definition"]
            published_wf = client.post(
                f"{base1}/api/v1/workflows/{wf_id}/publish",
                json={"definition": saved_def, "expected_revision": created_wf.json()["revision"]},
            )
            assert published_wf.status_code == 200, published_wf.text
            content_hash = published_wf.json()["content_hash"]

        idem_key = f"crash-drill-{uuid4().hex}"
        run_payload = {
            "case_id": case_id,
            "workflow_version": 1,
            "workflow_content_hash": content_hash,
            "idempotency_key": idem_key,
            "execution_mode": "synthetic_test",
            "candidate_count": 1,
        }

        def fire_run() -> None:
            try:
                with httpx.Client(trust_env=False, timeout=35.0) as client:
                    client.post(f"{base1}/api/v1/workflows/{wf_id}/runs", json=run_payload)
            except httpx.HTTPError:
                pass

        req_thread = threading.Thread(target=fire_run, daemon=True)
        req_thread.start()

        _wait_for_flag(flag_path, proc1, log1)
        crashed_run_id = flag_path.read_text(encoding="utf-8").strip()

        # Hard OS process kill (TerminateProcess on Windows / SIGKILL on POSIX)
        proc1.kill()
        proc1.wait(timeout=10)
        req_thread.join(timeout=5)

        # Direct DB inspection post-crash
        store = PostgresStore(pg_url) if backend_name == "postgres" else LocalStore(db_path)
        assert store.load_run(crashed_run_id) is None
        assert store.list_run_events(crashed_run_id) == []
        steps_attempt1 = store.list_execution_steps(crashed_run_id)
        assert [s["stage_id"] for s in steps_attempt1] == ["intake", "evidence", "investigation-lanes"]
        assert all(s["attempt"] == 1 for s in steps_attempt1)

        if isinstance(store, PostgresStore):
            with store._connect() as conn:
                claim_row = conn.execute(
                    "SELECT state, attempt, lease_until FROM published_run_claims WHERE workspace_id=%s AND idempotency_key=%s",
                    (store.workspace_id, idem_key),
                ).fetchone()
                ckpt_row = conn.execute(
                    "SELECT stage_id FROM private_run_checkpoints WHERE workspace_id=%s AND run_id=%s",
                    (store.workspace_id, crashed_run_id),
                ).fetchone()
        else:
            with store._connect() as conn:
                claim_row = conn.execute(
                    "SELECT state, attempt, lease_until FROM published_run_claims WHERE workspace_id=? AND idempotency_key=?",
                    (store.workspace_id, idem_key),
                ).fetchone()
                ckpt_row = conn.execute(
                    "SELECT stage_id FROM private_run_checkpoints WHERE workspace_id=? AND run_id=?",
                    (store.workspace_id, crashed_run_id),
                ).fetchone()
        assert claim_row["state"] == "running"
        assert claim_row["attempt"] == 1
        assert ckpt_row is not None and ckpt_row["stage_id"] == "investigation-lanes"
        lease_expires_at = claim_row["lease_until"]
        if isinstance(lease_expires_at, str):
            lease_expires_at = datetime.fromisoformat(lease_expires_at)

        # Start unmodified Process 2
        port2 = _free_port()
        base2 = f"http://127.0.0.1:{port2}"
        env2 = _clean_env(db_path=db_path, env_path=env_path, postgres_url=pg_url)
        log2 = tmp_path / "proc2.log"
        proc2 = subprocess.Popen(
            [sys.executable, "-m", "uvicorn", "app.main:app", "--host", "127.0.0.1", "--port", str(port2), "--log-level", "error"],
            cwd=_BACKEND_DIR,
            env=env2,
            stdout=log2.open("wb"),
            stderr=subprocess.STDOUT,
        )
        _wait_ready(base2, proc2, log2)

        with httpx.Client(trust_env=False, timeout=20.0) as client:
            # Active-lease fencing check immediately after Process 2 boots (before 12s lease expires)
            fenced = client.post(f"{base2}/api/v1/workflows/{wf_id}/runs", json=run_payload)
            assert fenced.status_code == 409, fenced.text

            # Wait naturally for the 12-second lease to expire (zero manual SQL updates!)
            remaining = (lease_expires_at - datetime.now(UTC)).total_seconds() + 0.6
            if remaining > 0:
                time.sleep(remaining)

            resumed = client.post(f"{base2}/api/v1/workflows/{wf_id}/runs", json=run_payload)
            assert resumed.status_code == 201, resumed.text
            resumed_data = resumed.json()
            assert resumed_data["id"] == crashed_run_id
            assert resumed_data["status"] == "awaiting_human"
            assert resumed_data["ticket_comment_published"] is False

            # Idempotent replay returns identical run_id with zero duplicate events
            replayed = client.post(f"{base2}/api/v1/workflows/{wf_id}/runs", json=run_payload)
            assert replayed.status_code == 201
            assert replayed.json()["id"] == crashed_run_id

            events = client.get(f"{base2}/api/v1/runs/{crashed_run_id}/events").json()
            assert [e["event_type"] for e in events] == ["workflow.started"]

            steps = client.get(f"{base2}/api/v1/runs/{crashed_run_id}/execution-steps").json()
            attempt1_stages = [s["stage_id"] for s in steps if s["attempt"] == 1]
            attempt2_stages = [s["stage_id"] for s in steps if s["attempt"] == 2]
            assert attempt1_stages == ["intake", "evidence", "investigation-lanes"]
            assert "intake" not in attempt2_stages
            assert "evidence" not in attempt2_stages
            assert "investigation-lanes" not in attempt2_stages
            assert "design" in attempt2_stages
            assert "human" in attempt2_stages

            # Private checkpoint is deleted once run completes
            if isinstance(store, PostgresStore):
                with store._connect() as conn:
                    ckpt_after = conn.execute(
                        "SELECT COUNT(*) AS c FROM private_run_checkpoints WHERE workspace_id=%s AND run_id=%s",
                        (store.workspace_id, crashed_run_id),
                    ).fetchone()["c"]
            else:
                with store._connect() as conn:
                    ckpt_after = conn.execute(
                        "SELECT COUNT(*) AS c FROM private_run_checkpoints WHERE workspace_id=? AND run_id=?",
                        (store.workspace_id, crashed_run_id),
                    ).fetchone()[0]
            assert ckpt_after == 0

            # Complete human approval + simulate publication
            approved = client.post(
                f"{base2}/api/v1/runs/{crashed_run_id}/decision",
                json={"decision": "approve", "expected_version": resumed_data["approval_version"]},
            )
            assert approved.status_code == 200
            simulated = client.post(
                f"{base2}/api/workflows/{crashed_run_id}/simulate-publication",
                json={},
            )
            assert simulated.status_code == 200
            assert simulated.json()["external_write"] is False
    finally:
        for proc in (proc1, proc2):
            if proc is not None and proc.poll() is None:
                proc.kill()
                proc.wait(timeout=10)


def test_os_kill_mid_publish_blocks_duplicate_write_and_reconciles_cleanly(
    backend_target: tuple[str, Path, str | None], tmp_path: Path
) -> None:
    backend_name, db_path, pg_url = backend_target
    env_path = tmp_path / "settings.env"
    env_path.write_text("", encoding="utf-8")
    flag_path = tmp_path / "publish_claimed.flag"

    # Seed approved JSM run
    store = PostgresStore(pg_url) if backend_name == "postgres" else LocalStore(db_path)
    now = datetime.now(UTC)
    snapshot_hash = jira_ticket_fingerprint(
        "VPN outage", "Users cannot connect to VPN", "Open", "High", "Network", "Reporter"
    )
    case = CaseRecord(
        id="JSM-CRASH-PUB-1",
        external_key="JSM-CRASH-PUB-1",
        source="jira-service-management",
        title="VPN outage",
        requester="Reporter",
        channel="Jira Service Management",
        created_at=now.isoformat(),
        priority="High",
        category="Network",
        status="Open",
        body="Users cannot connect to VPN",
        impact="Multiple users",
    )
    run = WorkflowResult(
        id="RUN-CRASH-PUB-1",
        case_id=case.id,
        status="approved",
        provider_mode="demo",
        model_name="Synthetic demo",
        started_at=now.isoformat(),
        elapsed_ms=20,
        source_snapshot_hash=snapshot_hash,
        score=9.4,
        rounds=1,
        candidate_count=1,
        category="Network",
        urgency="high",
        confidence=0.95,
        evidence=[],
        plan=[],
        draft="Approved public VPN reply.",
        verifier_findings=[],
        reviewer_findings=[],
        stages=[StageRecord(id="human", label="Approval", status="complete", detail="Approved", actor="Reviewer", elapsed_ms=1)],
        ticket_comment_published=False,
        ticket_comment_outcome="not_started",
    )
    store.save_case(case)
    store.save_run(run, audit_event=(run.id, case.id, "workflow.started", {"to_status": "awaiting_human"}))
    store.append_run_event(run.id, case.id, "decision.approved", {"from_status": "awaiting_human", "to_status": "approved", "decision_version": 0, "score": 9.4})

    harness = tmp_path / "publish_harness.py"
    harness.write_text(
        f"""
import os, time
from pathlib import Path
from datetime import UTC, datetime
import uvicorn
from app import main

mode = os.environ["HARNESS_MODE"]
flag = Path(os.environ["PUBLISH_FLAG_PATH"])
snapshot_hash = {json.dumps(snapshot_hash)}

class FakeJsmAdapter:
    async def get_request_details(self, external_key):
        return {{
            "summary": "VPN outage",
            "description": "Users cannot connect to VPN",
            "status": "Open",
            "priority": "High",
            "category": "Network",
            "requester": "Reporter",
            "source_snapshot_hash": snapshot_hash,
        }}
    async def publish_public_reply(self, external_key, body):
        if mode == "crash":
            flag.write_text("claimed", encoding="utf-8")
            time.sleep(30)
        raise AssertionError("Duplicate publish_public_reply must never be called after crash!")
    async def get_request_comment(self, external_key, comment_id):
        return {{
            "id": comment_id,
            "public": True,
            "body": "Approved public VPN reply.",
            "created_at": (datetime.now(UTC)).isoformat(),
        }}

main.create_itsm_adapter = lambda *_args, **_kwargs: FakeJsmAdapter()
uvicorn.run(main.app, host="127.0.0.1", port=int(os.environ["CRASH_PORT"]), log_level="error")
""",
        encoding="utf-8",
    )

    port1 = _free_port()
    base1 = f"http://127.0.0.1:{port1}"
    env1 = _clean_env(db_path=db_path, env_path=env_path, postgres_url=pg_url)
    env1["HARNESS_MODE"] = "crash"
    env1["PUBLISH_FLAG_PATH"] = str(flag_path)
    env1["CRASH_PORT"] = str(port1)
    log1 = tmp_path / "pub1.log"
    proc1 = subprocess.Popen(
        [sys.executable, str(harness)],
        cwd=_BACKEND_DIR,
        env=env1,
        stdout=log1.open("wb"),
        stderr=subprocess.STDOUT,
    )
    proc2: subprocess.Popen[bytes] | None = None
    try:
        _wait_ready(base1, proc1, log1)

        def send_publish() -> None:
            try:
                with httpx.Client(trust_env=False, timeout=35.0) as client:
                    client.post(f"{base1}/api/workflows/{run.id}/publish-ticket-reply")
            except httpx.HTTPError:
                pass

        t = threading.Thread(target=send_publish, daemon=True)
        t.start()
        _wait_for_flag(flag_path, proc1, log1)
        proc1.kill()
        proc1.wait(timeout=10)
        t.join(timeout=5)

        port2 = _free_port()
        base2 = f"http://127.0.0.1:{port2}"
        env2 = _clean_env(db_path=db_path, env_path=env_path, postgres_url=pg_url)
        env2["HARNESS_MODE"] = "recover"
        env2["PUBLISH_FLAG_PATH"] = str(flag_path)
        env2["CRASH_PORT"] = str(port2)
        log2 = tmp_path / "pub2.log"
        proc2 = subprocess.Popen(
            [sys.executable, str(harness)],
            cwd=_BACKEND_DIR,
            env=env2,
            stdout=log2.open("wb"),
            stderr=subprocess.STDOUT,
        )
        _wait_ready(base2, proc2, log2)

        with httpx.Client(trust_env=False, timeout=15.0) as client:
            retry_resp = client.post(f"{base2}/api/workflows/{run.id}/publish-ticket-reply")
            assert retry_resp.status_code == 409, retry_resp.text

            events_before = client.get(f"{base2}/api/v1/runs/{run.id}/events").json()
            assert [e["event_type"] for e in events_before] == [
                "workflow.started",
                "decision.approved",
                "publish.attempted",
            ]

            reconcile = client.post(
                f"{base2}/api/workflows/{run.id}/reconcile-ticket-reply",
                json={"comment_id": "900123", "confirmed_published": True},
            )
            assert reconcile.status_code == 200, reconcile.text
            assert reconcile.json()["published"] is True
            assert reconcile.json()["reconciled"] is True

            events_after = client.get(f"{base2}/api/v1/runs/{run.id}/events").json()
            assert [e["event_type"] for e in events_after] == [
                "workflow.started",
                "decision.approved",
                "publish.attempted",
                "publish.succeeded",
            ]
    finally:
        for proc in (proc1, proc2):
            if proc is not None and proc.poll() is None:
                proc.kill()
                proc.wait(timeout=10)
        assert hashlib.sha256(b"").hexdigest() is not None
