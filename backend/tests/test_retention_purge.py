from __future__ import annotations

import os
from concurrent.futures import ThreadPoolExecutor
from datetime import UTC, datetime, timedelta
from pathlib import Path
from unittest.mock import AsyncMock

import pytest
from app import main, workflow_api
from app.fixtures import demo_cases
from app.postgres_store import PostgresStore
from app.schemas import CaseRecord, StageRecord, WorkflowResult
from app.store import (
    ContentPurgeRestoreBlocked,
    LocalStore,
    RetentionPolicyVersionConflict,
    runner_case_reference,
    runner_run_reference,
)
from app.workflow_api import WorkflowRegistry
from app.workflow_definitions import (
    WorkflowConnection,
    WorkflowDefinition,
    WorkflowNode,
)
from fastapi.testclient import TestClient

_AUDIT_KEY = "retention-purge-test-audit-key-at-least-32-bytes"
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


def _make_case(
    case_id: str,
    *,
    status: str = "Resolved",
    closed_at: datetime | None,
    source: str = "jira-service-management",
    external_key: str | None = None,
) -> CaseRecord:
    created = closed_at or datetime.now(UTC)
    return CaseRecord(
        id=case_id,
        external_key=external_key or case_id,
        source=source,
        title="PRIVATE SYNTHETIC TICKET TITLE",
        requester="Synthetic User",
        channel="Jira Service Management" if source == "jira-service-management" else "Test",
        created_at=created.isoformat(),
        priority="Normal",
        category="Access",
        status=status,
        body="PRIVATE SYNTHETIC TICKET BODY",
        impact="One synthetic user",
        source_created_at=created,
        source_updated_at=created,
        closed_at=closed_at,
    )


def _make_run(
    run_id: str,
    case_id: str,
    *,
    status: str = "approved",
    published: bool = True,
    outcome: str = "published",
    comment_id: str | None = "comment-1",
    started_at: datetime | None = None,
    source_snapshot_hash: str | None = None,
) -> WorkflowResult:
    started = started_at or datetime.now(UTC) - timedelta(days=150)
    return WorkflowResult(
        id=run_id,
        case_id=case_id,
        status=status,
        provider_mode="demo",
        model_name="Synthetic demo",
        started_at=started.isoformat(),
        elapsed_ms=25,
        source_snapshot_hash=source_snapshot_hash or ("e" * 64),
        score=9.5,
        rounds=1,
        candidate_count=1,
        category="Access",
        urgency="normal",
        confidence=0.95,
        evidence=[],
        plan=[],
        draft="Synthetic approved draft reply.",
        verifier_findings=[],
        reviewer_findings=[],
        stages=[
            StageRecord(
                id="intake",
                label="Intake",
                status="complete",
                detail="Done",
                actor="Triage",
                elapsed_ms=5,
            )
        ],
        ticket_comment_published=published,
        ticket_comment_id=comment_id if published else None,
        ticket_comment_outcome=outcome,
        workflow_id="flow-retention-test",
        workflow_version=1,
        workflow_content_hash="a" * 64,
        execution_mode="synthetic_test",
    )


def _backdate_run_terminal_at(store: LocalStore | PostgresStore, run: WorkflowResult, terminal_at: datetime) -> None:
    updated = run.model_copy(update={"terminal_at": terminal_at})
    if isinstance(store, PostgresStore):
        with store._connect() as connection:
            connection.execute(
                "UPDATE runs SET terminal_at=%s, payload=%s WHERE workspace_id=%s AND id=%s",
                (terminal_at, store._jsonb(updated.model_dump(mode="json")), store.workspace_id, run.id),
            )
    else:
        with store._connect() as connection:
            connection.execute(
                "UPDATE runs SET terminal_at=?, payload=? WHERE workspace_id=? AND id=?",
                (terminal_at.isoformat(), updated.model_dump_json(), store.workspace_id, run.id),
            )
            connection.commit()


def _truncate_pg(dsn: str) -> None:
    store = PostgresStore(dsn)
    with store._connect() as connection:
        connection.execute(f"TRUNCATE TABLE {_PG_TABLES} RESTART IDENTITY CASCADE")


@pytest.fixture(params=["sqlite", "postgres"])
def state_store(request: pytest.FixtureRequest, tmp_path: Path, monkeypatch: pytest.MonkeyPatch):
    monkeypatch.setenv("SUPPORT_RUNNER_AUDIT_HASH_KEY", _AUDIT_KEY)
    if request.param == "sqlite":
        yield LocalStore(tmp_path / "retention-purge.sqlite3")
        return

    dsn = os.getenv("POSTGRES_TEST_URL", "").strip()
    if not dsn:
        pytest.skip("Postgres integration tests require POSTGRES_TEST_URL.")
    pytest.importorskip("psycopg")
    _truncate_pg(dsn)
    store = PostgresStore(dsn)
    try:
        yield store
    finally:
        _truncate_pg(dsn)


def test_policy_crud_validation_and_dry_run_preservation(
    state_store: LocalStore | PostgresStore, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(main, "STATE_STORE", state_store)
    monkeypatch.setattr(main, "CASES", {})
    monkeypatch.setattr(main, "RUNS", {})

    with pytest.raises(ValueError, match="Retention days must be configured"):
        state_store.save_content_retention_policy(
            retention_days=None,
            expected_version=0,
            updated_at=datetime.now(UTC),
            updated_by=None,
            enabled=True,
            enforcement="preview_only",
        )
    with pytest.raises(ValueError, match="Retention days must be configured"):
        state_store.save_content_retention_policy(
            retention_days=None,
            expected_version=0,
            updated_at=datetime.now(UTC),
            updated_by=None,
            enabled=False,
            enforcement="enforce",
        )

    now = datetime.now(UTC)
    old = now - timedelta(days=120)
    case = _make_case("CASE-DRYRUN", closed_at=old)
    state_store.save_case(case)

    client = TestClient(main.app)
    try:
        assert client.get("/api/retention/preview").status_code == 422
        assert client.post("/api/retention/purge").status_code == 422

        invalid_enable = client.put(
            "/api/retention/policy",
            json={"retention_days": None, "expected_version": 0, "enabled": True, "enforcement": "enforce"},
        )
        assert invalid_enable.status_code == 422

        saved_preview = client.put(
            "/api/retention/policy",
            json={"retention_days": 90, "expected_version": 0, "enabled": False, "enforcement": "preview_only"},
        )
        assert saved_preview.status_code == 200
        assert saved_preview.json()["enabled"] is False
        assert saved_preview.json()["enforcement"] == "preview_only"
        assert saved_preview.json()["version"] == 1

        preview_from_policy = client.get("/api/retention/preview")
        assert preview_from_policy.status_code == 200
        assert preview_from_policy.json()["tickets"]["eligible"] == 1

        dry_disabled = client.post("/api/retention/purge").json()
        assert dry_disabled["executed"] is False
        assert dry_disabled["dry_run"] is True
        assert dry_disabled["deleted_cases"] == 0
        assert case.id in state_store.load_cases()

        saved_enabled_preview = client.put(
            "/api/retention/policy",
            json={"retention_days": 90, "expected_version": 1, "enabled": True, "enforcement": "preview_only"},
        )
        assert saved_enabled_preview.status_code == 200
        dry_preview_only = client.post("/api/retention/purge").json()
        assert dry_preview_only["executed"] is False
        assert dry_preview_only["dry_run"] is True
        assert case.id in state_store.load_cases()

        enforced = client.put(
            "/api/retention/policy",
            json={"retention_days": 90, "expected_version": 2, "enabled": True, "enforcement": "enforce"},
        )
        assert enforced.status_code == 200
        assert enforced.json()["enabled"] is True
        assert enforced.json()["enforcement"] == "enforce"
        assert enforced.json()["version"] == 3

        events = client.get("/api/retention/policy/events").json()
        assert [(e["version"], e["enabled"], e["enforcement"]) for e in events] == [
            (3, True, "enforce"),
            (2, True, "preview_only"),
            (1, False, "preview_only"),
        ]

        conflict = client.post("/api/retention/purge", json={"expected_policy_version": 1})
        assert conflict.status_code == 409

        explicit_dry = client.post("/api/retention/purge", json={"dry_run": True, "expected_policy_version": 3})
        assert explicit_dry.status_code == 200
        assert explicit_dry.json()["executed"] is False
        assert explicit_dry.json()["dry_run"] is True
        assert case.id in state_store.load_cases()
    finally:
        client.close()


def test_purge_fail_closed_protections_across_all_active_and_unclassifiable_states(
    state_store: LocalStore | PostgresStore,
) -> None:
    now = datetime.now(UTC)
    old = now - timedelta(days=120)

    state_store.save_content_retention_policy(
        retention_days=90,
        expected_version=0,
        updated_at=now,
        updated_by=None,
        enabled=True,
        enforcement="enforce",
    )

    protected_cases = {
        "CASE-AWAITING": _make_case("CASE-AWAITING", closed_at=old),
        "CASE-APPROVED-UNPUB": _make_case("CASE-APPROVED-UNPUB", closed_at=old),
        "CASE-EDITED-UNPUB": _make_case("CASE-EDITED-UNPUB", closed_at=old),
        "CASE-REPLY-UNKNOWN": _make_case("CASE-REPLY-UNKNOWN", closed_at=old),
        "CASE-REPLY-FAILED": _make_case("CASE-REPLY-FAILED", closed_at=old),
        "CASE-MODEL-REVIEW": _make_case("CASE-MODEL-REVIEW", closed_at=old),
        "CASE-ORPHAN-CLAIM": _make_case("CASE-ORPHAN-CLAIM", closed_at=old),
        "CASE-TRIAGE": _make_case("CASE-TRIAGE", closed_at=old),
        "CASE-REOPENED": _make_case("CASE-REOPENED", status="Reopened", closed_at=old),
        "CASE-NO-CLOSED-AT": _make_case("CASE-NO-CLOSED-AT", closed_at=None),
        "CASE-RECENT": _make_case("CASE-RECENT", closed_at=now - timedelta(days=10)),
        "CASE-UNEXPIRED-CKPT": _make_case("CASE-UNEXPIRED-CKPT", closed_at=old),
        "CASE-REVIEW-ENV": _make_case("CASE-REVIEW-ENV", closed_at=old),
    }
    for case in protected_cases.values():
        state_store.save_case(case)

    eligible_case = _make_case("CASE-ELIGIBLE-ONLY", closed_at=old)
    state_store.save_case(eligible_case)
    eligible_run = _make_run("RUN-ELIGIBLE-ONLY", eligible_case.id, status="approved", published=True, outcome="published")
    state_store.save_run(eligible_run)
    _backdate_run_terminal_at(state_store, eligible_run, old)

    # Active / unpublished / failed runs
    state_store.save_run(_make_run("RUN-AWAITING", "CASE-AWAITING", status="awaiting_human", published=False, outcome="not_started"))
    state_store.save_run(_make_run("RUN-APP-UNPUB", "CASE-APPROVED-UNPUB", status="approved", published=False, outcome="not_started"))
    state_store.save_run(_make_run("RUN-EDIT-UNPUB", "CASE-EDITED-UNPUB", status="edited", published=False, outcome="not_started"))

    unknown_run = _make_run("RUN-UNKNOWN", "CASE-REPLY-UNKNOWN", status="approved", published=False, outcome="unknown")
    state_store.save_run(unknown_run)
    state_store.claim_ticket_reply(run_id=unknown_run.id, case_id="CASE-REPLY-UNKNOWN", request_fingerprint="b" * 64, now=now)

    failed_reply = _make_run("RUN-FAILED-REPLY", "CASE-REPLY-FAILED", status="approved", published=False, outcome="failed")
    state_store.save_run(failed_reply)

    model_review_run = _make_run("RUN-MODEL-REVIEW", "CASE-MODEL-REVIEW", status="awaiting_human", published=False, outcome="not_started")
    state_store.save_run(model_review_run)
    assert state_store.claim_model_review(
        run_id=model_review_run.id,
        expected_approval_version=0,
        reserved_calls=0,
        max_calls=10,
        lease_owner="reviewer-1",
        now=now,
    )

    # Orphan active published_run_claim without a runs row
    state_store.claim_published_run(
        idempotency_key="orphan-claim-key",
        proposed_run_id="RUN-ORPHAN-CLAIM",
        case_id="CASE-ORPHAN-CLAIM",
        workflow_id="wf-1",
        workflow_version=1,
        workflow_content_hash="a" * 64,
        request_fingerprint="c" * 64,
        lease_owner="worker-orphan",
        now=now,
    )

    state_store.claim_auto_triage(case_id="CASE-TRIAGE", lease_owner="triage-1", now=now)

    # Case with terminal old run PLUS unexpired private checkpoint
    ckpt_run = _make_run("RUN-UNEXPIRED-CKPT", "CASE-UNEXPIRED-CKPT", status="rejected", published=False, outcome="not_started")
    ckpt_claim = state_store.claim_published_run(
        idempotency_key="ckpt-claim-key",
        proposed_run_id=ckpt_run.id,
        case_id="CASE-UNEXPIRED-CKPT",
        workflow_id="wf-1",
        workflow_version=1,
        workflow_content_hash="a" * 64,
        request_fingerprint="c" * 64,
        lease_owner="worker-ckpt",
        now=now,
    )
    state_store.checkpoint_published_run_step(
        idempotency_key="ckpt-claim-key",
        lease_owner="worker-ckpt",
        run_id=ckpt_run.id,
        attempt=int(ckpt_claim["attempt"]),
        ordinal=0,
        stage_id="investigation-lanes",
        status="complete",
        elapsed_ms=10,
        recorded_at=now,
        private_checkpoint={
            "schema_version": 2,
            "stage_id": "investigation-lanes",
            "binding_fingerprint": "c" * 64,
            "source_snapshot_hash": "e" * 64,
            "model_calls": 0,
            "model_input_tokens": 0,
            "model_output_tokens": 0,
            "model_usage_unreported_attempts": 0,
            "category": "Access",
            "urgency": "normal",
            "confidence": 0.9,
            "support_level": "N1",
            "support_route_reason": "Default",
            "evidence": [],
            "work_lanes": [],
            "stages": [],
        },
        private_checkpoint_retention_hours=24,
    )
    state_store.save_run(ckpt_run)
    _backdate_run_terminal_at(state_store, ckpt_run, old)
    # Re-insert or extend unexpired checkpoint to verify checkpoint table alone protects
    if isinstance(state_store, PostgresStore):
        with state_store._connect() as conn:
            conn.execute(
                "INSERT INTO private_run_checkpoints(workspace_id,run_id,stage_id,binding_fingerprint,source_snapshot_hash,payload,updated_at,expires_at) "
                "VALUES (%s,%s,'design',%s,%s,%s,%s,%s) "
                "ON CONFLICT (workspace_id, run_id) DO UPDATE SET expires_at = EXCLUDED.expires_at",
                (state_store.workspace_id, ckpt_run.id, "c" * 64, "e" * 64, state_store._jsonb({"ok": True}), now, now + timedelta(hours=2)),
            )
    else:
        with state_store._connect() as conn:
            conn.execute(
                "INSERT INTO private_run_checkpoints(workspace_id,run_id,stage_id,binding_fingerprint,source_snapshot_hash,payload,updated_at,expires_at) "
                "VALUES (?,?, 'design', ?, ?, ?, ?, ?) "
                "ON CONFLICT (workspace_id, run_id) DO UPDATE SET expires_at = excluded.expires_at",
                (state_store.workspace_id, ckpt_run.id, "c" * 64, "e" * 64, '{"ok":true}', now.isoformat(), (now + timedelta(hours=2)).isoformat()),
            )
            conn.commit()

    # Unexpired review_envelope_request protects run & case
    env_run = _make_run("RUN-REVIEW-ENV", "CASE-REVIEW-ENV", status="approved", published=True, outcome="published")
    state_store.save_run(env_run)
    _backdate_run_terminal_at(state_store, env_run, old)
    if isinstance(state_store, PostgresStore):
        with state_store._connect() as conn:
            conn.execute(
                "INSERT INTO review_envelope_requests(workspace_id,runner_id,device_id,run_id,request_id,created_at,expires_at) "
                "VALUES (%s,%s,%s,%s,%s,%s,%s)",
                (state_store.workspace_id, "r" * 32, "10000000-0000-4000-8000-000000000001", env_run.id, "a" * 32, now, now + timedelta(seconds=60)),
            )
    else:
        with state_store._connect() as conn:
            conn.execute(
                "INSERT INTO review_envelope_requests(workspace_id,runner_id,device_id,run_id,request_id,created_at,expires_at) "
                "VALUES (?,?,?,?,?,?,?)",
                (state_store.workspace_id, "r" * 32, "10000000-0000-4000-8000-000000000001", env_run.id, "a" * 32, now.isoformat(), (now + timedelta(seconds=60)).isoformat()),
            )
            conn.commit()

    result = state_store.purge_expired_content(now=now)
    assert result["executed"] is True
    assert result["deleted_cases"] == 1
    assert result["deleted_runs"] == 1
    assert result["purged_case_ids"] == (eligible_case.id,)
    assert result["purged_run_ids"] == (eligible_run.id,)

    remaining_cases = state_store.load_cases()
    assert set(remaining_cases) == set(protected_cases)
    assert eligible_case.id not in remaining_cases
    assert eligible_run.id not in state_store.load_runs()


def test_sequential_multi_purge_preserves_subsequent_previews_and_audit_trail(
    state_store: LocalStore | PostgresStore, monkeypatch: pytest.MonkeyPatch
) -> None:
    now = datetime.now(UTC)
    old = now - timedelta(days=120)
    state_store.save_content_retention_policy(
        retention_days=90,
        expected_version=0,
        updated_at=now,
        updated_by=None,
        enabled=True,
        enforcement="enforce",
    )

    case_a = _make_case("CASE-SEQ-A", closed_at=old)
    case_b = _make_case("CASE-SEQ-B", closed_at=now - timedelta(days=20))
    state_store.save_case(case_a)
    state_store.save_case(case_b)
    run_a = _make_run("RUN-SEQ-A", case_a.id, status="approved", published=True, outcome="published")
    run_b = _make_run("RUN-SEQ-B", case_b.id, status="approved", published=True, outcome="published")
    state_store.save_run(
        run_a,
        audit_event=(run_a.id, case_a.id, "workflow.started", {"to_status": "approved"}),
    )
    state_store.record_execution_step(
        run_id=run_a.id, attempt=1, ordinal=0, stage_id="intake", status="complete", elapsed_ms=10, recorded_at=old
    )
    state_store.record_workflow_node_event(
        run_id=run_a.id, attempt=1, sequence=1, node_id="n1", node_type="ticket.trigger", status="completed",
        reason_code=None, output_size_bytes=12, output_sha256="a" * 64, recorded_at=old,
    )
    state_store.save_run(
        run_b,
        audit_event=(run_b.id, case_b.id, "workflow.started", {"to_status": "approved"}),
    )
    _backdate_run_terminal_at(state_store, run_a, old)
    _backdate_run_terminal_at(state_store, run_b, now - timedelta(days=20))

    # First purge: only CASE-SEQ-A and RUN-SEQ-A are eligible
    first = state_store.purge_expired_content(now=now)
    assert first["deleted_cases"] == 1
    assert first["deleted_runs"] == 1

    # Critical Regression Check: Preview after first purge MUST NOT report audit_reference_key_unavailable!
    future = now + timedelta(days=80)
    next_preview = state_store.preview_content_retention(90, future)
    assert "audit_reference_key_unavailable" not in next_preview["tickets"]["reasons"]
    assert next_preview["tickets"]["eligible"] == 1
    assert next_preview["runs"]["eligible"] == 1

    second = state_store.purge_expired_content(now=future)
    assert second["deleted_cases"] == 1
    assert second["deleted_runs"] == 1
    assert state_store.load_cases() == {}
    assert state_store.load_runs() == {}

    # Preserved metadata-only audit records remain readable via API even after runs are purged
    monkeypatch.setattr(main, "STATE_STORE", state_store)
    client = TestClient(main.app)
    try:
        events_resp = client.get(f"/api/v1/runs/{run_a.id}/events")
        assert events_resp.status_code == 200
        assert len(events_resp.json()) == 1
        assert events_resp.json()[0]["case_id"] == runner_case_reference(
            _AUDIT_KEY.encode("utf-8"), state_store.workspace_id, case_a.id
        )
        steps_resp = client.get(f"/api/v1/runs/{run_a.id}/execution-steps")
        assert steps_resp.status_code == 200
        assert len(steps_resp.json()) == 1
        assert client.get("/api/v1/runs/RUN-DOES-NOT-EXIST/events").status_code == 404
        assert client.get("/api/v1/runs/RUN-DOES-NOT-EXIST/execution-steps").status_code == 404
    finally:
        client.close()

    purge_events = state_store.load_content_purge_events()
    assert len(purge_events) == 2
    assert state_store.list_workflow_node_events(run_a.id)
    assert state_store.run_event_outbox_counts()["pending"] == 2


def test_run_only_purge_fences_purged_run_while_preserving_active_case(
    state_store: LocalStore | PostgresStore,
) -> None:
    now = datetime.now(UTC)
    old = now - timedelta(days=120)
    state_store.save_content_retention_policy(
        retention_days=90,
        expected_version=0,
        updated_at=now,
        updated_by=None,
        enabled=True,
        enforcement="enforce",
    )

    active_case = _make_case("CASE-STILL-OPEN", status="Open", closed_at=None)
    state_store.save_case(active_case)
    old_run = _make_run("RUN-OLD-TERMINAL", active_case.id, status="rejected", published=False, outcome="not_started")
    state_store.save_run(old_run)
    _backdate_run_terminal_at(state_store, old_run, old)

    result = state_store.purge_expired_content(now=now)
    assert result["deleted_cases"] == 0
    assert result["deleted_runs"] == 1
    assert result["purged_run_ids"] == (old_run.id,)
    assert active_case.id in state_store.load_cases()
    assert not state_store.is_case_purged(active_case.id)

    # Late mutations targeting the purged old_run fail closed
    with pytest.raises(ContentPurgeRestoreBlocked):
        state_store.save_run(old_run)
    with pytest.raises(ContentPurgeRestoreBlocked):
        state_store.claim_ticket_reply(
            run_id=old_run.id,
            case_id=active_case.id,
            request_fingerprint="b" * 64,
            now=now,
        )
    with pytest.raises(ContentPurgeRestoreBlocked):
        state_store.complete_ticket_reply(
            run_id=old_run.id,
            request_fingerprint="b" * 64,
            comment_id="c-1",
        )
    with pytest.raises(ContentPurgeRestoreBlocked):
        state_store.claim_model_review(
            run_id=old_run.id,
            expected_approval_version=0,
            reserved_calls=0,
            max_calls=10,
            lease_owner="rev-1",
            now=now,
        )
    with pytest.raises(ContentPurgeRestoreBlocked):
        state_store.reconcile_model_review_claim(old_run.id, now)

    # A NEW run on the still-active case succeeds!
    fresh_run = _make_run("RUN-FRESH-ON-ACTIVE", active_case.id, status="awaiting_human", published=False, outcome="not_started")
    assert state_store.save_run(fresh_run) is True


def test_purge_evicts_caches_scrubs_monitor_state_filters_demo_and_fences_all_writes(
    state_store: LocalStore | PostgresStore, monkeypatch: pytest.MonkeyPatch
) -> None:
    now = datetime.now(UTC)
    old = now - timedelta(days=120)
    state_store.save_content_retention_policy(
        retention_days=90,
        expected_version=0,
        updated_at=now,
        updated_by=None,
        enabled=True,
        enforcement="enforce",
    )

    demo_fixture = demo_cases()[0].model_copy(
        update={"status": "Resolved", "closed_at": old, "source_created_at": old, "source_updated_at": old}
    )
    jsm_case = _make_case("JSM-PURGE-CACHE", closed_at=old)
    state_store.save_case(demo_fixture)
    state_store.save_case(jsm_case)
    run = _make_run("RUN-PURGE-CACHE", jsm_case.id, status="approved", published=True, outcome="published")
    state_store.save_run(run)
    _backdate_run_terminal_at(state_store, run, old)

    state_store.save_monitor_state(
        {
            "seen_keys": [jsm_case.id, "KEEP-ME"],
            "pending_attempts": {jsm_case.id: 2, "KEEP-ME": 1},
            "local_tags": {jsm_case.id: ["studio-triage-retry-pending"], "KEEP-ME": ["studio-triage-paused-knowledge"]},
            "monitor_status": {"retry_pending_count": 2},
        }
    )

    monkeypatch.setattr(main, "STATE_STORE", state_store)
    monkeypatch.setattr(main, "CASES", {jsm_case.id: jsm_case, demo_fixture.id: demo_fixture})
    monkeypatch.setattr(main, "RUNS", {run.id: run})
    monkeypatch.setattr(main, "JIRA_SEEN_KEYS", {jsm_case.id, "KEEP-ME"})
    monkeypatch.setattr(main, "JIRA_PENDING_TRIAGE_ATTEMPTS", {jsm_case.id: 2, "KEEP-ME": 1})
    monkeypatch.setattr(main, "JIRA_LOCAL_TAGS", {jsm_case.id: {"studio-triage-retry-pending"}, "KEEP-ME": {"studio-triage-paused-knowledge"}})
    monkeypatch.setitem(main.JIRA_MONITOR_STATE, "retry_pending_count", 2)

    client = TestClient(main.app)
    try:
        purge_resp = client.post("/api/retention/purge")
        assert purge_resp.status_code == 200
        payload = purge_resp.json()
        assert payload["executed"] is True
        assert payload["deleted_cases"] == 2
        assert payload["deleted_runs"] == 1
        assert "purged_case_ids" not in payload
        assert "purged_run_ids" not in payload
        assert jsm_case.id not in purge_resp.text
        assert run.id not in purge_resp.text

        # Process-local caches evicted
        assert jsm_case.id not in main.CASES
        assert demo_fixture.id not in main.CASES
        assert run.id not in main.RUNS
        assert main.JIRA_SEEN_KEYS == {"KEEP-ME"}
        assert main.JIRA_PENDING_TRIAGE_ATTEMPTS == {"KEEP-ME": 1}
        assert list(main.JIRA_LOCAL_TAGS) == ["KEEP-ME"]
        assert main.JIRA_MONITOR_STATE["retry_pending_count"] == 1

        # Durable monitor_state scrubbed
        mon = state_store.load_monitor_state()
        assert mon["seen_keys"] == ["KEEP-ME"]
        assert mon["pending_attempts"] == {"KEEP-ME": 1}
        assert mon["local_tags"] == {"KEEP-ME": ["studio-triage-paused-knowledge"]}
        assert mon["monitor_status"]["retry_pending_count"] == 1

        # Purged demo fixture is NOT resurrected by demo_cases() fallback
        assert client.get(f"/api/cases/{demo_fixture.id}").status_code == 404
        assert demo_fixture.id not in {item["id"] for item in client.get("/api/cases").json()}
        assert demo_fixture.id not in {item["id"] for item in client.get("/api/cases/page").json()["items"]}

        # Sync endpoint skips purged JSM case without restoring or caching it
        fake_adapter = AsyncMock()
        fake_adapter.list_queue_cases.return_value = [jsm_case]
        monkeypatch.setattr(main, "create_itsm_adapter", lambda *_args, **_kwargs: fake_adapter)
        sync_resp = client.post("/api/itsm/sync")
        assert sync_resp.status_code == 200
        assert sync_resp.json() == []
        assert jsm_case.id not in main.CASES
        assert jsm_case.id not in state_store.load_cases()
    finally:
        client.close()

    # Every store write fence rejects purged case/run
    with pytest.raises(ContentPurgeRestoreBlocked):
        state_store.save_case(jsm_case)
    with pytest.raises(ContentPurgeRestoreBlocked):
        state_store.update_jira_triage_tag(jsm_case.id, "studio-triage-failed", True, fallback_case=jsm_case)
    with pytest.raises(ContentPurgeRestoreBlocked):
        state_store.claim_published_run(
            idempotency_key="late-key",
            proposed_run_id="RUN-LATE-PURGED",
            case_id=jsm_case.id,
            workflow_id="wf-1",
            workflow_version=1,
            workflow_content_hash="a" * 64,
            request_fingerprint="b" * 64,
            lease_owner="worker-late",
            now=now,
        )
    with pytest.raises(ContentPurgeRestoreBlocked):
        state_store.claim_auto_triage(case_id=jsm_case.id, lease_owner="triage-late", now=now)
    with pytest.raises(ContentPurgeRestoreBlocked):
        state_store.claim_ticket_reply(run_id=run.id, case_id=jsm_case.id, request_fingerprint="b" * 64, now=now)
    with pytest.raises(ContentPurgeRestoreBlocked):
        state_store.complete_ticket_reply(run_id=run.id, request_fingerprint="b" * 64, comment_id="c-late")
    with pytest.raises(ContentPurgeRestoreBlocked):
        state_store.record_synthetic_publication(run.id, jsm_case.id, 0)
    with pytest.raises(ContentPurgeRestoreBlocked):
        state_store.append_run_event(run.id, jsm_case.id, "workflow.started", {"to_status": "approved"})

    # Verify HMAC run tombstone matches expected reference
    run_ref = runner_run_reference(_AUDIT_KEY.encode("utf-8"), state_store.workspace_id, run.id)
    assert run_ref.startswith("run:v1:")
    assert RetentionPolicyVersionConflict is not None


def test_postgres_concurrent_purge_vs_reply_claim_serializes_cleanly(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    dsn = os.getenv("POSTGRES_TEST_URL", "").strip()
    if not dsn:
        pytest.skip("Postgres concurrency test requires POSTGRES_TEST_URL.")
    pytest.importorskip("psycopg")
    monkeypatch.setenv("SUPPORT_RUNNER_AUDIT_HASH_KEY", _AUDIT_KEY)
    _truncate_pg(dsn)
    store = PostgresStore(dsn)
    try:
        now = datetime.now(UTC)
        old = now - timedelta(days=120)
        store.save_content_retention_policy(
            retention_days=90,
            expected_version=0,
            updated_at=now,
            updated_by=None,
            enabled=True,
            enforcement="enforce",
        )
        for i in range(4):
            cid = f"CASE-RACE-{i}"
            rid = f"RUN-RACE-{i}"
            store.save_case(_make_case(cid, closed_at=old))
            run = _make_run(rid, cid, status="approved", published=True, outcome="published")
            store.save_run(run)
            _backdate_run_terminal_at(store, run, old)

        def run_purge():
            return PostgresStore(dsn).purge_expired_content(now=now)

        def run_claim(idx: int):
            try:
                return PostgresStore(dsn).claim_ticket_reply(
                    run_id=f"RUN-RACE-{idx}",
                    case_id=f"CASE-RACE-{idx}",
                    request_fingerprint="b" * 64,
                    now=now,
                )
            except ContentPurgeRestoreBlocked:
                return {"state": "blocked_by_purge"}

        with ThreadPoolExecutor(max_workers=5) as pool:
            f_purge = pool.submit(run_purge)
            f_claims = [pool.submit(run_claim, i) for i in range(4)]
            purge_res = f_purge.result()
            claim_res = [f.result() for f in f_claims]

        remaining_cases = store.load_cases()
        for i in range(4):
            cid = f"CASE-RACE-{i}"
            if cid in purge_res["purged_case_ids"]:
                assert claim_res[i]["state"] == "blocked_by_purge"
                assert cid not in remaining_cases
            else:
                assert claim_res[i]["state"] == "acquired"
                assert cid in remaining_cases
    finally:
        _truncate_pg(dsn)


def test_purge_requires_audit_key_protects_raw_audit_and_blocks_rotated_key(
    state_store: LocalStore | PostgresStore, monkeypatch: pytest.MonkeyPatch
) -> None:
    now = datetime.now(UTC)
    old = now - timedelta(days=120)
    state_store.save_content_retention_policy(
        retention_days=90,
        expected_version=0,
        updated_at=now,
        updated_by=None,
        enabled=True,
        enforcement="enforce",
    )

    raw_audit_case = _make_case("CASE-RAW-AUDIT", closed_at=old)
    eligible_case = _make_case("CASE-KEY-CHECK", closed_at=old)
    state_store.save_case(raw_audit_case)
    state_store.save_case(eligible_case)
    raw_run = _make_run("RUN-RAW-AUDIT", raw_audit_case.id, status="approved", published=True, outcome="published")
    eligible_run = _make_run("RUN-KEY-CHECK", eligible_case.id, status="approved", published=True, outcome="published")
    state_store.save_run(raw_run)
    state_store.save_run(eligible_run)
    _backdate_run_terminal_at(state_store, raw_run, old)
    _backdate_run_terminal_at(state_store, eligible_run, old)

    # Temporarily remove audit hash key: raw event (case_ref_version=0) protects raw_audit_case,
    # AND enforced purge fails closed with 409 / ContentPurgeRestoreBlocked.
    monkeypatch.delenv("SUPPORT_RUNNER_AUDIT_HASH_KEY", raising=False)
    state_store.append_run_event(raw_run.id, raw_audit_case.id, "workflow.started", {"to_status": "approved"})

    with pytest.raises(ContentPurgeRestoreBlocked):
        state_store.purge_expired_content(now=now)

    monkeypatch.setattr(main, "STATE_STORE", state_store)
    client = TestClient(main.app)
    try:
        assert client.post("/api/retention/purge").status_code == 409
    finally:
        client.close()

    # Restore original key: raw_audit_case still has case_ref_version=0 so it stays protected,
    # while eligible_case is purged and writes tombstones bound to _AUDIT_KEY.
    monkeypatch.setenv("SUPPORT_RUNNER_AUDIT_HASH_KEY", _AUDIT_KEY)
    purged = state_store.purge_expired_content(now=now)
    assert purged["purged_case_ids"] == (eligible_case.id,)
    assert raw_audit_case.id in state_store.load_cases()

    # Rotating the audit key after tombstones exist blocks subsequent purge and restore.
    monkeypatch.setenv("SUPPORT_RUNNER_AUDIT_HASH_KEY", "rotated-audit-hash-key-at-least-32-bytes")
    with pytest.raises(ContentPurgeRestoreBlocked):
        state_store.purge_expired_content(now=now)
    with pytest.raises(ContentPurgeRestoreBlocked):
        state_store.save_case(eligible_case)


def test_checkpoint_and_node_event_fenced_after_run_purge(
    state_store: LocalStore | PostgresStore,
) -> None:
    now = datetime.now(UTC)
    old = now - timedelta(days=120)
    state_store.save_content_retention_policy(
        retention_days=90,
        expected_version=0,
        updated_at=now,
        updated_by=None,
        enabled=True,
        enforcement="enforce",
    )

    active_case = _make_case("CASE-CKPT-FENCE", status="Open", closed_at=None)
    state_store.save_case(active_case)
    old_run = _make_run("RUN-CKPT-FENCE", active_case.id, status="rejected", published=False, outcome="not_started")
    state_store.save_run(old_run)
    _backdate_run_terminal_at(state_store, old_run, old)

    purged = state_store.purge_expired_content(now=now)
    assert purged["purged_run_ids"] == (old_run.id,)

    with pytest.raises(ContentPurgeRestoreBlocked):
        state_store.checkpoint_published_run_step(
            idempotency_key="late-ckpt-key",
            lease_owner="worker-late",
            run_id=old_run.id,
            attempt=1,
            ordinal=0,
            stage_id="intake",
            status="complete",
            elapsed_ms=5,
            recorded_at=now,
        )
    with pytest.raises(ContentPurgeRestoreBlocked):
        state_store.checkpoint_published_run_node_event(
            idempotency_key="late-ckpt-key",
            lease_owner="worker-late",
            run_id=old_run.id,
            attempt=1,
            sequence=0,
            node_id="n1",
            node_type="ticket.trigger",
            status="completed",
            reason_code=None,
            output_size_bytes=0,
            output_sha256="a" * 64,
            recorded_at=now,
        )
    with pytest.raises(ContentPurgeRestoreBlocked):
        state_store.checkpoint_published_run_node_events(
            idempotency_key="late-ckpt-key",
            lease_owner="worker-late",
            events=[
                {
                    "run_id": old_run.id,
                    "attempt": 1,
                    "sequence": 0,
                    "node_id": "n1",
                    "node_type": "ticket.trigger",
                    "status": "completed",
                    "reason_code": None,
                    "output_size_bytes": 0,
                    "output_sha256": "a" * 64,
                    "recorded_at": now,
                }
            ],
        )
    with pytest.raises(ContentPurgeRestoreBlocked):
        state_store.record_execution_step(
            run_id=old_run.id,
            attempt=1,
            ordinal=0,
            stage_id="intake",
            status="complete",
            elapsed_ms=5,
            recorded_at=now,
        )
    with pytest.raises(ContentPurgeRestoreBlocked):
        state_store.record_workflow_node_event(
            run_id=old_run.id,
            attempt=1,
            sequence=0,
            node_id="n1",
            node_type="ticket.trigger",
            status="completed",
            reason_code=None,
            output_size_bytes=0,
            output_sha256="a" * 64,
            recorded_at=now,
        )
    with pytest.raises(ContentPurgeRestoreBlocked):
        state_store.append_run_event(
            old_run.id,
            active_case.id,
            "workflow.started",
            {"to_status": "rejected"},
        )


def test_demo_case_workflow_run_does_not_block_real_case_retention_purge(
    state_store: LocalStore | PostgresStore, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("MODEL_PROVIDER", "demo")
    monkeypatch.setenv("MODEL_NAME", "Synthetic workflow model")
    monkeypatch.setenv("SUPPORT_RUNNER_AUTH_ENABLED", "false")
    monkeypatch.setenv("PRIVATE_LOCAL_MODE", "false")

    registry = WorkflowRegistry(tmp_path / "workflows.sqlite3")
    monkeypatch.setattr(workflow_api, "configured_workflow_registry", lambda: registry)
    monkeypatch.setattr(main, "configured_workflow_registry", lambda: registry)
    monkeypatch.setattr(main, "STATE_STORE", state_store)
    monkeypatch.setattr(main, "CASES", {})
    monkeypatch.setattr(main, "RUNS", {})

    types = [
        "ticket.trigger",
        "support.triage",
        "knowledge.search",
        "ai.agent",
        "review.verify",
        "review.human_approval",
        "itsm.publish",
    ]
    configs = [
        {"connection_ref": "synthetic-ticket-source"},
        {},
        {"source_ref": "synthetic-approved-knowledge"},
        {
            "role": "Support analyst",
            "instructions": "Draft from approved support sources.",
            "provider": "demo",
            "model_ref": "demo:Synthetic workflow model",
            "allowed_tools": ["knowledge.search"],
        },
        {},
        {"required_role": "Approver"},
        {"connection_ref": "synthetic-ticket-source", "operation": "simulate_only"},
    ]
    nodes = [
        WorkflowNode(id=f"node-{index}", type=node_type, name=node_type, config=configs[index])
        for index, node_type in enumerate(types)
    ]
    definition = WorkflowDefinition(
        id="flow-demo-retention",
        name="Demo retention workflow",
        version=1,
        status="draft",
        trigger_node_id=nodes[0].id,
        nodes=nodes,
        connections=[
            WorkflowConnection(id=f"edge-{index}", source=nodes[index].id, target=nodes[index + 1].id)
            for index in range(len(nodes) - 1)
        ],
    )

    client = TestClient(main.app)
    try:
        created = client.post("/api/v1/workflows", json={"definition": definition.model_dump(mode="json")})
        assert created.status_code == 201
        saved_definition = created.json()["definition"]

        validated = client.post(f"/api/v1/workflows/{definition.id}/validate", json=saved_definition)
        assert validated.status_code == 200
        assert validated.json()["valid"] is True

        published = client.post(
            f"/api/v1/workflows/{definition.id}/publish",
            json={"definition": saved_definition, "expected_revision": 1},
        )
        assert published.status_code == 200
        content_hash = published.json()["content_hash"]

        executed = client.post(
            f"/api/v1/workflows/{definition.id}/runs",
            json={
                "case_id": "SUP-4821",
                "workflow_version": 1,
                "workflow_content_hash": content_hash,
                "idempotency_key": "demo-retention-run-1",
                "execution_mode": "synthetic_test",
                "candidate_count": 1,
            },
        )
        assert executed.status_code == 201, executed.text

        now = datetime.now(UTC)
        expired_case = _make_case("JSM-EXPIRED-AFTER-DEMO", closed_at=now - timedelta(days=120))
        state_store.save_case(expired_case)

        policy_resp = client.put(
            "/api/retention/policy",
            json={"retention_days": 90, "expected_version": 0, "enabled": True, "enforcement": "enforce"},
        )
        assert policy_resp.status_code == 200

        preview_resp = client.get("/api/retention/preview")
        assert preview_resp.status_code == 200
        preview = preview_resp.json()
        assert "audit_reference_key_unavailable" not in preview["tickets"]["reasons"]
        assert preview["tickets"]["eligible"] == 1
        assert preview["tickets"]["reasons"]["source_ticket_not_closed"] == 1

        purge_resp = client.post("/api/retention/purge")
        assert purge_resp.status_code == 200
        assert purge_resp.json()["deleted_cases"] == 1

        remaining = state_store.load_cases()
        assert expired_case.id not in remaining
        assert "SUP-4821" in remaining
    finally:
        client.close()


def test_run_only_purge_plus_key_rotation_fails_closed_on_preview_and_purge(
    state_store: LocalStore | PostgresStore, monkeypatch: pytest.MonkeyPatch
) -> None:
    now = datetime.now(UTC)
    old = now - timedelta(days=120)
    state_store.save_content_retention_policy(
        retention_days=90,
        expected_version=0,
        updated_at=now,
        updated_by=None,
        enabled=True,
        enforcement="enforce",
    )

    open_case = _make_case("CASE-RUN-TOMB-OPEN", status="Open", closed_at=None)
    state_store.save_case(open_case)
    old_run = _make_run("RUN-TOMB-ONLY-1", open_case.id, status="rejected", published=False, outcome="not_started")
    state_store.save_run(old_run)
    _backdate_run_terminal_at(state_store, old_run, old)

    purged = state_store.purge_expired_content(now=now)
    assert purged["deleted_cases"] == 0
    assert purged["deleted_runs"] == 1

    # Add a closed expired case and another expired run, then rotate the audit key.
    closed_case = _make_case("CASE-AFTER-RUN-TOMB", closed_at=old)
    state_store.save_case(closed_case)
    second_old_run = _make_run("RUN-TOMB-ONLY-2", open_case.id, status="rejected", published=False, outcome="not_started")
    state_store.save_run(second_old_run)
    _backdate_run_terminal_at(state_store, second_old_run, old)

    monkeypatch.setenv("SUPPORT_RUNNER_AUDIT_HASH_KEY", "rotated-run-tombstone-key-at-least-32-bytes")

    preview = state_store.preview_content_retention(90, now)
    assert preview["tickets"]["eligible"] == 0
    assert preview["tickets"]["reasons"]["audit_reference_key_unavailable"] == 1
    assert preview["runs"]["eligible"] == 0
    assert preview["runs"]["reasons"]["audit_reference_key_unavailable"] == 1

    with pytest.raises(ContentPurgeRestoreBlocked):
        state_store.purge_expired_content(now=now)
