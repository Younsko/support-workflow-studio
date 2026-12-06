from __future__ import annotations

import hashlib
import os
import re
import socket
import sqlite3
import subprocess
import sys
import time
from pathlib import Path
from types import SimpleNamespace
from urllib.parse import urlsplit
from uuid import uuid4

import httpx
import psycopg
import pytest
from app import postgres_backup
from app.postgres_store import PostgresStore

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


def _clean_env(
    *,
    db_path: Path,
    env_path: Path,
    postgres_url: str | None = None,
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
    env["no_proxy"] = "127.0.0.1,localhost"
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


def _wait_ready(base_url: str, proc: subprocess.Popen[bytes], log_path: Path) -> None:
    deadline = time.monotonic() + 45
    last_err = "not started"
    with httpx.Client(trust_env=False, timeout=2.0) as client:
        while time.monotonic() < deadline:
            if proc.poll() is not None:
                logs = log_path.read_text(encoding="utf-8", errors="replace")
                raise RuntimeError(
                    f"Server exited early ({proc.returncode}): {logs[-3000:]}"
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


def _stop_proc(proc: subprocess.Popen[bytes]) -> None:
    if proc.poll() is not None:
        return
    proc.terminate()
    try:
        proc.wait(timeout=10)
    except subprocess.TimeoutExpired:
        proc.kill()
        proc.wait(timeout=5)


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
        "name": "Backup drill synthetic workflow",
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


# ---------------------------------------------------------------------------
# Docker-mode unit tests for app.postgres_backup
# ---------------------------------------------------------------------------


def test_docker_container_validation_rejects_invalid_names(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(postgres_backup.shutil, "which", lambda name: f"/usr/bin/{name}")
    service_file = tmp_path / "pg_service.conf"
    service_file.write_text("[runner-backup]\nhost=127.0.0.1\n", encoding="utf-8")
    monkeypatch.setenv("PGSERVICEFILE", str(service_file))
    for bad_name in ("", "   ", "bad;rm -rf /", "-leading-dash", "space name"):
        with pytest.raises(ValueError, match="Docker container name"):
            postgres_backup.create_postgres_backup(
                "runner-backup",
                tmp_path / "out.dump",
                docker_container=bad_name,
            )


def test_docker_mode_missing_docker_binary_raises(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(postgres_backup.shutil, "which", lambda _name: None)
    with pytest.raises(RuntimeError, match="Docker CLI is required"):
        postgres_backup.create_postgres_backup(
            "runner-backup",
            tmp_path / "out.dump",
            docker_container="sws-m2-pg17",
        )


def test_docker_mode_rejects_missing_or_symlinked_pgservicefile(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(postgres_backup.shutil, "which", lambda name: f"/usr/bin/{name}")
    monkeypatch.delenv("PGSERVICEFILE", raising=False)
    monkeypatch.setenv("HOME", str(tmp_path))
    with pytest.raises(ValueError, match="PGSERVICEFILE"):
        postgres_backup.create_postgres_backup(
            "runner-backup",
            tmp_path / "out.dump",
            docker_container="sws-m2-pg17",
        )

    real_file = tmp_path / "real_service.conf"
    real_file.write_text("[runner-backup]\nhost=127.0.0.1\n", encoding="utf-8")
    sym_file = tmp_path / "sym_service.conf"
    try:
        sym_file.symlink_to(real_file)
    except OSError:
        pytest.skip("Symlink creation requires elevated privileges on this Windows host")
    monkeypatch.setenv("PGSERVICEFILE", str(sym_file))
    with pytest.raises(ValueError, match="symlink"):
        postgres_backup.create_postgres_backup(
            "runner-backup",
            tmp_path / "out.dump",
            docker_container="sws-m2-pg17",
        )


def test_create_postgres_backup_docker_mode_streams_credentials_without_leaking_secrets(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(postgres_backup.shutil, "which", lambda name: f"/usr/bin/{name}")
    service_file = tmp_path / "pg_service.conf"
    service_file.write_text("[runner-backup]\nhost=127.0.0.1\ndbname=app\nuser=postgres\n", encoding="utf-8")
    pgpass_file = tmp_path / "pgpass.conf"
    pgpass_file.write_text("127.0.0.1:5432:*:postgres:super-secret-pg-pass\n", encoding="utf-8")
    monkeypatch.setenv("PGSERVICEFILE", str(service_file))
    monkeypatch.setenv("PGPASSFILE", str(pgpass_file))

    calls: list[tuple[list[str], bytes | str | None, dict[str, str] | None]] = []
    payload = b"PGDMP-SYNTHETIC-ARCHIVE-PAYLOAD"

    def fake_run(cmd, **kwargs):
        calls.append((list(cmd), kwargs.get("input"), kwargs.get("env")))
        cmd_str = " ".join(cmd)
        assert "super-secret-pg-pass" not in cmd_str
        if "mktemp -d" in cmd_str:
            return SimpleNamespace(returncode=0, stdout="/tmp/sws-pgbackup.xyz123\n", stderr="")
        if "pg_dump" in cmd_str:
            assert "--format=custom" in cmd_str
            return SimpleNamespace(returncode=0, stdout="", stderr="")
        if "pg_restore" in cmd_str and "--list" in cmd_str:
            return SimpleNamespace(returncode=0, stdout="", stderr="")
        if "cat /tmp/sws-pgbackup.xyz123/archive.dump" in cmd_str:
            out_handle = kwargs.get("stdout")
            if hasattr(out_handle, "write"):
                out_handle.write(payload)
            return SimpleNamespace(returncode=0, stdout=payload, stderr="")
        if "rm -rf" in cmd_str:
            return SimpleNamespace(returncode=0, stdout="", stderr="")
        if "cat >" in cmd_str:
            assert "umask 077" in cmd_str
            return SimpleNamespace(returncode=0, stdout="", stderr="")
        raise AssertionError(f"Unexpected docker command: {cmd}")

    monkeypatch.setattr(postgres_backup.subprocess, "run", fake_run)
    backups_dir = tmp_path / "backups"
    backups_dir.mkdir(parents=True, exist_ok=True)
    dest = backups_dir / "backup.dump"
    created, digest = postgres_backup.create_postgres_backup(
        "runner-backup",
        dest,
        docker_container="sws-m2-pg17",
    )
    assert created == dest
    assert dest.read_bytes() == payload
    assert digest == hashlib.sha256(payload).hexdigest()
    # Verify both service and pgpass files were streamed via stdin, and cleanup ran.
    stdin_blobs = [inp for _, inp, _ in calls if isinstance(inp, bytes)]
    assert any(b"super-secret-pg-pass" in blob for blob in stdin_blobs)
    assert any("rm -rf" in " ".join(cmd) for cmd, _, _ in calls)


def test_restore_postgres_backup_docker_mode_guards_and_cleans_up_on_failure(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(postgres_backup.shutil, "which", lambda name: f"/usr/bin/{name}")
    archive = tmp_path / "backup.dump"
    archive.write_bytes(b"PGDMP-DATA")
    good_sha = hashlib.sha256(b"PGDMP-DATA").hexdigest()

    service_file = tmp_path / "pg_service.conf"
    service_file.write_text("[runner-restore]\nhost=127.0.0.1\n", encoding="utf-8")
    monkeypatch.setenv("PGSERVICEFILE", str(service_file))
    monkeypatch.delenv("PGPASSFILE", raising=False)
    monkeypatch.setenv("HOME", str(tmp_path))

    docker_invocations: list[list[str]] = []

    def fake_run(cmd, **kwargs):
        docker_invocations.append(list(cmd))
        cmd_str = " ".join(cmd)
        if "mktemp -d" in cmd_str:
            return SimpleNamespace(returncode=0, stdout="/tmp/sws-pgbackup.restore1\n", stderr="")
        if "psql" in cmd_str:
            return SimpleNamespace(returncode=0, stdout="ready\n", stderr="")
        if "pg_restore" in cmd_str and "--list" in cmd_str:
            return SimpleNamespace(returncode=0, stdout="", stderr="")
        if "pg_restore" in cmd_str:
            assert "--single-transaction" in cmd_str
            assert "--no-owner" in cmd_str
            assert "--no-privileges" in cmd_str
            return SimpleNamespace(returncode=1, stdout="", stderr="simulated restore failure")
        return SimpleNamespace(returncode=0, stdout="", stderr="")

    monkeypatch.setattr(postgres_backup.subprocess, "run", fake_run)

    # Checksum mismatch must fail BEFORE invoking docker.
    with pytest.raises(RuntimeError, match="SHA-256 did not match"):
        postgres_backup.restore_postgres_backup(
            "runner-restore",
            "support_restore_drill",
            archive,
            expected_sha256="0" * 64,
            confirm_empty_target=True,
            confirm_trusted_archive=True,
            docker_container="sws-m2-pg17",
        )
    assert docker_invocations == []

    # Failing pg_restore still cleans up container temp directory.
    with pytest.raises(RuntimeError, match="rolled back"):
        postgres_backup.restore_postgres_backup(
            "runner-restore",
            "support_restore_drill",
            archive,
            expected_sha256=good_sha,
            confirm_empty_target=True,
            confirm_trusted_archive=True,
            docker_container="sws-m2-pg17",
        )
    assert any("rm -rf" in " ".join(cmd) for cmd in docker_invocations)


def test_cli_parses_docker_container_flag() -> None:
    parser = postgres_backup._parser()
    create_args = parser.parse_args(["create", "out.dump", "--service", "svc", "--docker-container", "pg17"])
    assert create_args.docker_container == "pg17"
    restore_args = parser.parse_args(
        [
            "restore",
            "in.dump",
            "--service",
            "svc",
            "--expected-database",
            "db",
            "--expected-sha256",
            "0" * 64,
            "--docker-container",
            "pg17",
        ]
    )
    assert restore_args.docker_container == "pg17"


# ---------------------------------------------------------------------------
# Live SQLite online backup & restore drill
# ---------------------------------------------------------------------------


def test_sqlite_online_backup_and_restore_drill_resumes_workflow(tmp_path: Path) -> None:
    db_path = tmp_path / "runner.sqlite3"
    backups_dir = tmp_path / "backups"
    backups_dir.mkdir(parents=True, exist_ok=True)
    backup_path = backups_dir / "runner-live.sqlite3"
    env_path = tmp_path / ".env"
    log_1 = tmp_path / "runner1.log"
    log_2 = tmp_path / "runner2.log"
    port_1 = _free_port()
    base_url_1 = f"http://127.0.0.1:{port_1}"
    env_1 = _clean_env(db_path=db_path, env_path=env_path)

    proc_1 = subprocess.Popen(
        [sys.executable, "-m", "uvicorn", "app.main:app", "--host", "127.0.0.1", "--port", str(port_1), "--log-level", "warning"],
        cwd=str(_BACKEND_DIR),
        env=env_1,
        stdout=log_1.open("wb"),
        stderr=subprocess.STDOUT,
    )
    proc_2: subprocess.Popen[bytes] | None = None
    workflow_id = f"wf-sqlite-drill-{uuid4().hex[:8]}"
    idempotency_key = f"sqlite-drill-{uuid4().hex[:8]}"
    try:
        _wait_ready(base_url_1, proc_1, log_1)
        with httpx.Client(base_url=base_url_1, trust_env=False, timeout=20.0) as client:
            case_resp = client.post(
                "/api/cases",
                json={
                    "title": "Password reset fails after MFA setup",
                    "requester": "SQLite drill requester",
                    "body": "How do I reset my password? I can still sign in.",
                    "impact": "Single synthetic test user",
                },
            )
            assert case_resp.status_code == 201, case_resp.text
            case_id = case_resp.json()["id"]

            created_wf = client.post(
                "/api/v1/workflows",
                json={"definition": _workflow_definition(workflow_id)},
            )
            assert created_wf.status_code == 201, created_wf.text
            pub_wf = client.post(
                f"/api/v1/workflows/{workflow_id}/publish",
                json={
                    "definition": created_wf.json()["definition"],
                    "expected_revision": created_wf.json()["revision"],
                },
            )
            assert pub_wf.status_code == 200, pub_wf.text
            content_hash = pub_wf.json()["content_hash"]

            run_payload = {
                "case_id": case_id,
                "workflow_version": 1,
                "workflow_content_hash": content_hash,
                "idempotency_key": idempotency_key,
                "execution_mode": "synthetic_test",
                "candidate_count": 1,
            }
            run_resp = client.post(f"/api/v1/workflows/{workflow_id}/runs", json=run_payload)
            assert run_resp.status_code == 201, run_resp.text
            run_id = run_resp.json()["id"]
            assert run_resp.json()["status"] == "awaiting_human"
            assert run_resp.json()["score"] >= 9.0

        # Online backup WHILE Runner 1 is actively running.
        backup_cmd = subprocess.run(
            [sys.executable, "-m", "app.backup", "create", str(backup_path), "--source", str(db_path)],
            cwd=str(_BACKEND_DIR),
            env=env_1,
            capture_output=True,
            text=True,
            check=True,
        )
        assert "Verified backup created:" in backup_cmd.stdout
        assert backup_path.is_file()
        with sqlite3.connect(backup_path) as conn:
            assert conn.execute("PRAGMA integrity_check").fetchone()[0] == "ok"

        # Mutate live database AFTER backup so restore visibly reverts state.
        with httpx.Client(base_url=base_url_1, trust_env=False, timeout=20.0) as client:
            post_backup_case = client.post(
                "/api/cases",
                json={
                    "title": "Post-backup synthetic ticket",
                    "requester": "Post-backup requester",
                    "body": "Created after backup and should disappear on restore.",
                    "impact": "Temporary post-backup mutation",
                },
            )
            assert post_backup_case.status_code == 201, post_backup_case.text
            post_backup_case_id = post_backup_case.json()["id"]

        _stop_proc(proc_1)

        # Negative guard: restore without --replace refuses to overwrite existing DB.
        no_replace = subprocess.run(
            [sys.executable, "-m", "app.backup", "restore", str(backup_path), "--destination", str(db_path)],
            cwd=str(_BACKEND_DIR),
            env=env_1,
            capture_output=True,
            text=True,
            check=False,
        )
        assert no_replace.returncode != 0
        assert "Restore target exists" in (no_replace.stdout + no_replace.stderr)

        # Restore with --replace creates safety copy and verifies integrity.
        replaced = subprocess.run(
            [sys.executable, "-m", "app.backup", "restore", str(backup_path), "--destination", str(db_path), "--replace"],
            cwd=str(_BACKEND_DIR),
            env=env_1,
            capture_output=True,
            text=True,
            check=True,
        )
        assert "Verified backup restored:" in replaced.stdout
        assert list(tmp_path.glob("runner.sqlite3.pre-restore-*"))
        with sqlite3.connect(db_path) as conn:
            assert conn.execute("PRAGMA integrity_check").fetchone()[0] == "ok"

        # Restart Runner 2 on restored DB and complete the paused run.
        port_2 = _free_port()
        base_url_2 = f"http://127.0.0.1:{port_2}"
        proc_2 = subprocess.Popen(
            [sys.executable, "-m", "uvicorn", "app.main:app", "--host", "127.0.0.1", "--port", str(port_2), "--log-level", "warning"],
            cwd=str(_BACKEND_DIR),
            env=env_1,
            stdout=log_2.open("wb"),
            stderr=subprocess.STDOUT,
        )
        _wait_ready(base_url_2, proc_2, log_2)
        with httpx.Client(base_url=base_url_2, trust_env=False, timeout=20.0) as client:
            cases_payload = client.get("/api/cases").json()
            case_ids = {item["id"] for item in cases_payload}
            assert case_id in case_ids
            assert post_backup_case_id not in case_ids

            restored_run = client.get(f"/api/v1/runs/{run_id}").json()
            assert restored_run["status"] == "awaiting_human"
            events = client.get(f"/api/v1/runs/{run_id}/events").json()
            assert sum(1 for ev in events if ev["event_type"] == "workflow.started") == 1

            replay = client.post(f"/api/v1/workflows/{workflow_id}/runs", json=run_payload)
            assert replay.status_code == 201
            assert replay.json()["id"] == run_id

            approve = client.post(
                f"/api/v1/runs/{run_id}/decision",
                json={"decision": "approve", "expected_version": restored_run["approval_version"]},
            )
            assert approve.status_code == 200, approve.text
            pub = client.post(f"/api/workflows/{run_id}/simulate-publication", json={})
            assert pub.status_code == 200, pub.text
            assert pub.json()["external_write"] is False
            assert pub.json()["simulated"] is True
    finally:
        _stop_proc(proc_1)
        if proc_2 is not None:
            _stop_proc(proc_2)


# ---------------------------------------------------------------------------
# Live Docker Postgres 17 backup & restore drill
# ---------------------------------------------------------------------------


def test_postgres_docker_backup_and_restore_drill_resumes_workflow(tmp_path: Path) -> None:
    source_dsn = os.getenv("POSTGRES_TEST_URL", "").strip()
    container = os.getenv("SUPPORT_POSTGRES_DRILL_CONTAINER", "").strip()
    restore_dsn = os.getenv("SUPPORT_POSTGRES_DRILL_RESTORE_URL", "").strip()
    if not (source_dsn and container and restore_dsn):
        pytest.skip(
            "POSTGRES_TEST_URL, SUPPORT_POSTGRES_DRILL_CONTAINER, and "
            "SUPPORT_POSTGRES_DRILL_RESTORE_URL are required for the live Docker Postgres backup drill"
        )

    _truncate_pg(source_dsn)
    _truncate_pg(restore_dsn)

    db_path = tmp_path / "workflows.sqlite3"
    env_path = tmp_path / ".env"
    log_1 = tmp_path / "pg_runner1.log"
    log_2 = tmp_path / "pg_runner2.log"
    backups_dir = tmp_path / "backups"
    backups_dir.mkdir(parents=True, exist_ok=True)
    archive_path = backups_dir / "pg-drill.dump"

    src_parts = urlsplit(source_dsn)
    dst_parts = urlsplit(restore_dsn)
    src_db = src_parts.path.lstrip("/")
    dst_db = dst_parts.path.lstrip("/")
    src_user = src_parts.username or "postgres"
    dst_user = dst_parts.username or "postgres"
    password = src_parts.password or dst_parts.password or ""

    service_file = tmp_path / "pg_service.conf"
    service_file.write_text(
        f"[runner-backup]\nhost=127.0.0.1\nport=5432\ndbname={src_db}\nuser={src_user}\n\n"
        f"[runner-restore]\nhost=127.0.0.1\nport=5432\ndbname={dst_db}\nuser={dst_user}\n",
        encoding="utf-8",
    )
    pgpass_file = tmp_path / "pgpass.conf"
    pgpass_file.write_text(f"127.0.0.1:5432:*:{src_user}:{password}\n", encoding="utf-8")

    port_1 = _free_port()
    base_url_1 = f"http://127.0.0.1:{port_1}"
    env_1 = _clean_env(db_path=db_path, env_path=env_path, postgres_url=source_dsn)
    env_1["PGSERVICEFILE"] = str(service_file)
    env_1["PGPASSFILE"] = str(pgpass_file)

    proc_1 = subprocess.Popen(
        [sys.executable, "-m", "uvicorn", "app.main:app", "--host", "127.0.0.1", "--port", str(port_1), "--log-level", "warning"],
        cwd=str(_BACKEND_DIR),
        env=env_1,
        stdout=log_1.open("wb"),
        stderr=subprocess.STDOUT,
    )
    proc_2: subprocess.Popen[bytes] | None = None
    workflow_id = f"wf-pg-drill-{uuid4().hex[:8]}"
    idempotency_key = f"pg-drill-{uuid4().hex[:8]}"
    try:
        _wait_ready(base_url_1, proc_1, log_1)
        with httpx.Client(base_url=base_url_1, trust_env=False, timeout=25.0) as client:
            case_resp = client.post(
                "/api/cases",
                json={
                    "title": "Password reset fails after MFA setup",
                    "requester": "Postgres drill requester",
                    "body": "How do I reset my password? I can still sign in.",
                    "impact": "Enterprise synthetic workspace",
                },
            )
            assert case_resp.status_code == 201, case_resp.text
            case_id = case_resp.json()["id"]

            created_wf = client.post(
                "/api/v1/workflows",
                json={"definition": _workflow_definition(workflow_id)},
            )
            assert created_wf.status_code == 201, created_wf.text
            pub_wf = client.post(
                f"/api/v1/workflows/{workflow_id}/publish",
                json={
                    "definition": created_wf.json()["definition"],
                    "expected_revision": created_wf.json()["revision"],
                },
            )
            assert pub_wf.status_code == 200, pub_wf.text
            content_hash = pub_wf.json()["content_hash"]

            run_payload = {
                "case_id": case_id,
                "workflow_version": 1,
                "workflow_content_hash": content_hash,
                "idempotency_key": idempotency_key,
                "execution_mode": "synthetic_test",
                "candidate_count": 1,
            }
            run_resp = client.post(f"/api/v1/workflows/{workflow_id}/runs", json=run_payload)
            assert run_resp.status_code == 201, run_resp.text
            run_id = run_resp.json()["id"]
            assert run_resp.json()["status"] == "awaiting_human"
            assert run_resp.json()["score"] >= 9.0

        _stop_proc(proc_1)

        backup_cmd = subprocess.run(
            [
                sys.executable,
                "-m",
                "app.postgres_backup",
                "create",
                str(archive_path),
                "--service",
                "runner-backup",
                "--docker-container",
                container,
            ],
            cwd=str(_BACKEND_DIR),
            env=env_1,
            capture_output=True,
            text=True,
            check=True,
        )
        assert archive_path.is_file() and archive_path.stat().st_size > 0
        sha_match = re.search(r"SHA-256:\s*([0-9a-f]{64})", backup_cmd.stdout)
        assert sha_match is not None, backup_cmd.stdout
        archive_sha = sha_match.group(1)
        assert archive_sha == hashlib.sha256(archive_path.read_bytes()).hexdigest()

        # Negative guards via CLI using the real container.
        bad_sha = subprocess.run(
            [
                sys.executable,
                "-m",
                "app.postgres_backup",
                "restore",
                str(archive_path),
                "--service",
                "runner-restore",
                "--expected-database",
                dst_db,
                "--expected-sha256",
                "0" * 64,
                "--confirm-empty-target",
                "--confirm-trusted-archive",
                "--docker-container",
                container,
            ],
            cwd=str(_BACKEND_DIR),
            env=env_1,
            capture_output=True,
            text=True,
            check=False,
        )
        assert bad_sha.returncode != 0
        assert "SHA-256 did not match" in (bad_sha.stdout + bad_sha.stderr)

        no_confirm = subprocess.run(
            [
                sys.executable,
                "-m",
                "app.postgres_backup",
                "restore",
                str(archive_path),
                "--service",
                "runner-restore",
                "--expected-database",
                dst_db,
                "--expected-sha256",
                archive_sha,
                "--docker-container",
                container,
            ],
            cwd=str(_BACKEND_DIR),
            env=env_1,
            capture_output=True,
            text=True,
            check=False,
        )
        assert no_confirm.returncode != 0
        assert "confirm-empty-target" in (no_confirm.stdout + no_confirm.stderr)

        non_empty_target = subprocess.run(
            [
                sys.executable,
                "-m",
                "app.postgres_backup",
                "restore",
                str(archive_path),
                "--service",
                "runner-backup",
                "--expected-database",
                src_db,
                "--expected-sha256",
                archive_sha,
                "--confirm-empty-target",
                "--confirm-trusted-archive",
                "--docker-container",
                container,
            ],
            cwd=str(_BACKEND_DIR),
            env=env_1,
            capture_output=True,
            text=True,
            check=False,
        )
        assert non_empty_target.returncode != 0
        assert "not verified as the named empty database" in (non_empty_target.stdout + non_empty_target.stderr)

        # Drop schema objects in the restore target so pg_restore sees an empty target DB.
        with PostgresStore(restore_dsn)._connect() as conn:
            conn.execute("DROP SCHEMA public CASCADE; CREATE SCHEMA public;")

        restore_cmd = subprocess.run(
            [
                sys.executable,
                "-m",
                "app.postgres_backup",
                "restore",
                str(archive_path),
                "--service",
                "runner-restore",
                "--expected-database",
                dst_db,
                "--expected-sha256",
                archive_sha,
                "--confirm-empty-target",
                "--confirm-trusted-archive",
                "--docker-container",
                container,
            ],
            cwd=str(_BACKEND_DIR),
            env=env_1,
            capture_output=True,
            text=True,
            check=True,
        )
        assert f"PostgreSQL archive restored to verified database: {dst_db}" in restore_cmd.stdout

        # Start Runner 2 against the restored Postgres database and finish the paused run.
        port_2 = _free_port()
        base_url_2 = f"http://127.0.0.1:{port_2}"
        env_2 = _clean_env(db_path=db_path, env_path=env_path, postgres_url=restore_dsn)
        proc_2 = subprocess.Popen(
            [sys.executable, "-m", "uvicorn", "app.main:app", "--host", "127.0.0.1", "--port", str(port_2), "--log-level", "warning"],
            cwd=str(_BACKEND_DIR),
            env=env_2,
            stdout=log_2.open("wb"),
            stderr=subprocess.STDOUT,
        )
        _wait_ready(base_url_2, proc_2, log_2)
        with httpx.Client(base_url=base_url_2, trust_env=False, timeout=25.0) as client:
            cases_payload = client.get("/api/cases").json()
            assert any(item["id"] == case_id for item in cases_payload)
            restored_run = client.get(f"/api/v1/runs/{run_id}").json()
            assert restored_run["status"] == "awaiting_human"
            events = client.get(f"/api/v1/runs/{run_id}/events").json()
            assert sum(1 for ev in events if ev["event_type"] == "workflow.started") == 1

            replay = client.post(f"/api/v1/workflows/{workflow_id}/runs", json=run_payload)
            assert replay.status_code == 201
            assert replay.json()["id"] == run_id

            approve = client.post(
                f"/api/v1/runs/{run_id}/decision",
                json={"decision": "approve", "expected_version": restored_run["approval_version"]},
            )
            assert approve.status_code == 200, approve.text
            pub = client.post(f"/api/workflows/{run_id}/simulate-publication", json={})
            assert pub.status_code == 200, pub.text
            assert pub.json()["external_write"] is False
            assert pub.json()["simulated"] is True
    finally:
        _stop_proc(proc_1)
        if proc_2 is not None:
            _stop_proc(proc_2)
        _truncate_pg(source_dsn)
        try:
            _truncate_pg(restore_dsn)
        except psycopg.Error:
            # If the test aborted before schema creation/restore on restore_dsn, recreate empty schema cleanly.
            with PostgresStore(restore_dsn)._connect() as conn:
                conn.execute("DROP SCHEMA IF EXISTS public CASCADE; CREATE SCHEMA public;")
