from __future__ import annotations

import asyncio
import sqlite3
from concurrent.futures import ThreadPoolExecutor
from datetime import UTC, datetime, timedelta
from uuid import uuid4

import pytest
from app import main
from app.fixtures import demo_cases
from app.schemas import CaseRecord, DecisionRequest, WorkflowResult
from app.store import (
    LOCAL_WORKSPACE_ID,
    LocalStore,
    RetentionPolicyVersionConflict,
    WorkflowStateStore,
    WorkspaceModelCallQuotaExceeded,
    configured_store,
)
from fastapi.testclient import TestClient
from starlette.requests import Request
from starlette.responses import Response


def _minimal_run(run_id: str | None = None) -> WorkflowResult:
    return WorkflowResult(
        id=run_id or uuid4().hex,
        case_id="SUP-4821",
        status="awaiting_human",
        provider_mode="demo",
        model_name="Synthetic demo",
        started_at=datetime.now(UTC).isoformat(),
        elapsed_ms=0,
        score=9.1,
        rounds=1,
        candidate_count=1,
        category="Connectivity",
        urgency="normal",
        confidence=1.0,
        evidence=[],
        plan=[],
        draft="Synthetic draft content that must not enter the audit log.",
        reviewer_findings=[],
        stages=[],
    )


def test_case_retention_dates_accept_only_offset_aware_source_values() -> None:
    case = CaseRecord(
        id="DATE-1",
        title="Synthetic case",
        requester="Synthetic requester",
        channel="Test",
        created_at="legacy source string",
        priority="Normal",
        category="General",
        status="Open",
        body="Synthetic body",
        impact="One synthetic user",
        source_created_at="2026-11-26T08:30:00+02:00",
        source_updated_at="2026-11-26T06:45:00Z",
        closed_at="2026-11-26 08:30:00",  # ServiceNow local display time is ambiguous.
    )

    assert case.source_created_at == datetime(2026, 11, 26, 6, 30, tzinfo=UTC)
    assert case.source_updated_at == datetime(2026, 11, 26, 6, 45, tzinfo=UTC)
    assert case.closed_at is None


def test_run_terminal_date_rejects_naive_or_malformed_values() -> None:
    run_payload = _minimal_run().model_dump(mode="json")
    run_payload["terminal_at"] = "2026-11-26T08:30:00"
    run = WorkflowResult.model_validate(run_payload)
    assert run.terminal_at is None
    run_payload["terminal_at"] = "not a timestamp"
    malformed = WorkflowResult.model_validate(run_payload)
    assert malformed.terminal_at is None


def test_sqlite_retention_metadata_is_indexed_and_human_pending_runs_stay_protected(tmp_path) -> None:
    store = LocalStore(tmp_path / "retention.sqlite3")
    case = CaseRecord(
        id="DATE-CASE",
        title="Synthetic case",
        requester="Synthetic requester",
        channel="Test",
        created_at="legacy source string",
        priority="Normal",
        category="General",
        status="Resolved",
        body="Synthetic body",
        impact="One synthetic user",
        source_created_at=datetime(2026, 11, 26, 6, 30, tzinfo=UTC),
        source_updated_at=datetime(2026, 11, 26, 6, 45, tzinfo=UTC),
        closed_at=datetime(2026, 11, 26, 7, 0, tzinfo=UTC),
    )
    store.save_case(case)
    pending = _minimal_run("RUN-PENDING-RETENTION")
    store.save_run(pending)
    rejected = _minimal_run("RUN-REJECTED-RETENTION")
    rejected.status = "rejected"
    store.save_run(rejected)
    first_terminal_at = rejected.terminal_at
    assert first_terminal_at is not None
    store.save_run(rejected)
    unresolved = _minimal_run("RUN-UNKNOWN-RETENTION")
    unresolved.status = "rejected"
    unresolved.ticket_comment_outcome = "unknown"
    store.save_run(unresolved)

    with store._connect() as connection:
        row = connection.execute(
            "SELECT source_created_at,source_updated_at,closed_at FROM cases WHERE workspace_id=? AND id=?",
            (store.workspace_id, case.id),
        ).fetchone()
        pending_row = connection.execute(
            "SELECT started_at,terminal_at FROM runs WHERE workspace_id=? AND id=?",
            (store.workspace_id, pending.id),
        ).fetchone()
        rejected_row = connection.execute(
            "SELECT terminal_at FROM runs WHERE workspace_id=? AND id=?",
            (store.workspace_id, rejected.id),
        ).fetchone()
        unresolved_row = connection.execute(
            "SELECT terminal_at FROM runs WHERE workspace_id=? AND id=?",
            (store.workspace_id, unresolved.id),
        ).fetchone()
        case_indexes = {
            record[1] for record in connection.execute("PRAGMA index_list(cases)").fetchall()
        }
        run_indexes = {
            record[1] for record in connection.execute("PRAGMA index_list(runs)").fetchall()
        }

    assert row["source_created_at"] == "2026-11-26T06:30:00+00:00"
    assert row["source_updated_at"] == "2026-11-26T06:45:00+00:00"
    assert row["closed_at"] == "2026-11-26T07:00:00+00:00"
    assert pending_row["started_at"] is not None
    assert pending_row["terminal_at"] is None
    assert rejected_row["terminal_at"] is not None
    assert rejected_row["terminal_at"] == first_terminal_at.isoformat()
    assert unresolved_row["terminal_at"] is None
    assert {"cases_retention_closed", "cases_retention_created"} <= case_indexes
    assert "runs_retention_terminal" in run_indexes


def test_sqlite_retention_preview_is_aggregate_only_workspace_scoped_and_fail_closed(tmp_path) -> None:
    database = tmp_path / "retention-preview.sqlite3"
    store = LocalStore(database)
    other_workspace = LocalStore(database)
    other_workspace.workspace_id = "workspace-other"
    now = datetime.now(UTC)
    old = now - timedelta(days=120)

    def case(case_id: str, *, closed_at: datetime | None) -> CaseRecord:
        return CaseRecord(
            id=case_id,
            title="PRIVATE SYNTHETIC TITLE",
            requester="Synthetic requester",
            channel="Test",
            created_at=old.isoformat(),
            priority="Normal",
            category="General",
            status="Resolved" if closed_at else "Open",
            body="PRIVATE SYNTHETIC BODY",
            impact="One synthetic user",
            closed_at=closed_at,
        )

    for value in (
        case("CASE-ELIGIBLE", closed_at=old),
        case("CASE-UNCLASSIFIED", closed_at=None),
        case("CASE-PENDING", closed_at=old),
        case("CASE-RETRY", closed_at=old),
        case("CASE-AUDITED", closed_at=old),
        case("CASE-OLD-RUN", closed_at=old),
    ):
        store.save_case(value)

    pending = _minimal_run("RUN-PENDING-PREVIEW")
    pending.case_id = "CASE-PENDING"
    store.save_run(pending)
    old_rejection = _minimal_run("RUN-REJECTED-PREVIEW")
    old_rejection.case_id = "CASE-OLD-RUN"
    old_rejection.status = "rejected"
    store.save_run(old_rejection)
    old_terminal = now - timedelta(days=120)
    old_rejection.terminal_at = old_terminal
    with store._connect() as connection:
        connection.execute(
            "UPDATE runs SET terminal_at=?, payload=? WHERE workspace_id=? AND id=?",
            (old_terminal.isoformat(), old_rejection.model_dump_json(), store.workspace_id, old_rejection.id),
        )
    store.claim_auto_triage(
        case_id="CASE-RETRY", lease_owner="worker-preview", now=now
    )
    store.append_run_event("RUN-AUDIT-PREVIEW", "CASE-AUDITED", "workflow.started", {})

    preview = store.preview_content_retention(90, now)
    isolated_preview = other_workspace.preview_content_retention(90, now)

    assert preview["preview_only"] is True
    assert preview["tickets"]["eligible"] == 2
    assert preview["tickets"]["protected"] == 3
    assert preview["tickets"]["unclassifiable"] == 1
    assert preview["runs"]["eligible"] == 1
    assert preview["runs"]["protected"] == 1
    assert preview["runs"]["unclassifiable"] == 0
    assert preview["tickets"]["reasons"]["audit_reference_needs_pseudonymization"] == 1
    assert preview["tickets"]["reasons"]["auto_triage_active_or_retryable"] == 1
    assert "PRIVATE SYNTHETIC TITLE" not in repr(preview)
    assert "PRIVATE SYNTHETIC BODY" not in repr(preview)
    assert isolated_preview["tickets"]["eligible"] == 0
    assert isolated_preview["runs"]["eligible"] == 0


def test_sqlite_retention_metadata_report_is_workspace_scoped_and_content_free(tmp_path) -> None:
    database = tmp_path / "retention-metadata-report.sqlite3"
    store = LocalStore(database)
    other_workspace = LocalStore(database)
    other_workspace.workspace_id = "workspace-other"
    now = datetime.now(UTC)

    for case_id, timestamps in (
        (
            "CASE-PRIVATE-ALL-DATES",
            {"source_created_at": now, "source_updated_at": now, "closed_at": now},
        ),
        (
            "CASE-PRIVATE-MISSING-DATES",
            {"source_created_at": None, "source_updated_at": None, "closed_at": None},
        ),
    ):
        store.save_case(
            CaseRecord(
                id=case_id,
                title="PRIVATE MIGRATION REPORT TITLE",
                requester="Private requester",
                channel="Test",
                created_at=now.isoformat(),
                priority="Normal",
                category="General",
                status="Resolved" if timestamps["closed_at"] else "Open",
                body="PRIVATE MIGRATION REPORT BODY",
                impact="Private impact",
                **timestamps,
            )
        )
    pending = _minimal_run("RUN-PRIVATE-PENDING-METADATA")
    store.save_run(pending)
    rejected = _minimal_run("RUN-PRIVATE-TERMINAL-METADATA")
    rejected.status = "rejected"
    store.save_run(rejected)

    report = store.retention_metadata_report()
    isolated_report = other_workspace.retention_metadata_report()

    assert report["scope"] == "active_workspace"
    assert datetime.fromisoformat(str(report["generated_at"])).tzinfo
    assert report["tickets"] == {
        "total": 2,
        "source_created_at_present": 1,
        "source_created_at_missing": 1,
        "source_updated_at_present": 1,
        "source_updated_at_missing": 1,
        "closed_at_present": 1,
        "closed_at_missing": 1,
    }
    assert report["runs"] == {
        "total": 2,
        "started_at_present": 2,
        "started_at_missing": 0,
        "terminal_at_present": 1,
        "terminal_at_missing": 1,
    }
    assert isolated_report["tickets"]["total"] == 0
    assert isolated_report["runs"]["total"] == 0
    assert "CASE-PRIVATE" not in repr(report)
    assert "RUN-PRIVATE" not in repr(report)
    assert "PRIVATE MIGRATION REPORT" not in repr(report)


def test_content_retention_policy_is_disabled_versioned_and_workspace_scoped(tmp_path) -> None:
    database = tmp_path / "retention-policy.sqlite3"
    store = LocalStore(database)
    other = LocalStore(database)
    other.workspace_id = "workspace-other"

    assert store.load_content_retention_policy() == {
        "enabled": False,
        "retention_days": None,
        "version": 0,
        "updated_at": None,
        "updated_by": None,
        "enforcement": "preview_only",
    }
    saved = store.save_content_retention_policy(
        retention_days=90,
        expected_version=0,
        updated_at=datetime.now(UTC),
        updated_by="a" * 64,
    )
    assert saved["enabled"] is False
    assert saved["enforcement"] == "preview_only"
    assert saved["retention_days"] == 90
    assert saved["version"] == 1
    first_event = store.load_content_retention_policy_events()
    assert first_event == [
        {
            "version": 1,
            "retention_days": 90,
            "occurred_at": saved["updated_at"],
            "actor_id": "a" * 64,
        }
    ]
    assert other.load_content_retention_policy()["retention_days"] is None
    assert other.load_content_retention_policy_events() == []
    with pytest.raises(RetentionPolicyVersionConflict):
        store.save_content_retention_policy(
            retention_days=30,
            expected_version=0,
            updated_at=datetime.now(UTC),
            updated_by=None,
        )
    cleared = store.save_content_retention_policy(
        retention_days=None,
        expected_version=1,
        updated_at=datetime.now(UTC),
        updated_by=None,
    )
    assert cleared["retention_days"] is None
    assert cleared["version"] == 2
    assert [event["version"] for event in store.load_content_retention_policy_events()] == [2, 1]


def test_content_retention_policy_api_is_versioned_and_never_enables_deletion(
    tmp_path, monkeypatch
) -> None:
    store = LocalStore(tmp_path / "retention-policy-api.sqlite3")
    monkeypatch.setattr(main, "STATE_STORE", store)
    client = TestClient(main.app)

    assert client.get("/api/retention/policy").json()["enforcement"] == "preview_only"
    response = client.put(
        "/api/retention/policy",
        json={"retention_days": 120, "expected_version": 0},
    )
    assert response.status_code == 200
    assert response.json()["retention_days"] == 120
    assert response.json()["enabled"] is False
    assert response.json()["version"] == 1
    assert response.json()["enforcement"] == "preview_only"
    assert client.get("/api/retention/policy/events").json()[0]["retention_days"] == 120
    stale = client.put(
        "/api/retention/policy",
        json={"retention_days": 30, "expected_version": 0},
    )
    assert stale.status_code == 409
    assert client.get("/api/retention/policy").json()["retention_days"] == 120
    assert client.put(
        "/api/retention/policy",
        json={"retention_days": 0, "expected_version": 1},
    ).status_code == 422
    client.close()


def test_setup_validation_proofs_are_durable_shared_and_workspace_scoped(tmp_path, monkeypatch) -> None:
    database = tmp_path / "state.sqlite3"
    first_worker = LocalStore(database)
    second_worker = LocalStore(database)
    first_worker.workspace_id = "workspace-one"
    second_worker.workspace_id = "workspace-one"
    third_workspace = LocalStore(database)
    third_workspace.workspace_id = "workspace-two"
    checked_at = datetime.now(UTC)
    fingerprint = "a" * 64

    first_worker.save_setup_validation("jira", fingerprint, checked_at)

    assert second_worker.load_setup_validation("jira") == {
        "fingerprint": fingerprint,
        "checked_at": checked_at,
    }
    monkeypatch.setattr(main, "STATE_STORE", second_worker)
    monkeypatch.setattr(main, "SETUP_VALIDATION_STATE", {})
    assert main._load_setup_validation("jira")["fingerprint"] == fingerprint
    assert third_workspace.load_setup_validation("jira") is None
    second_worker.clear_setup_validation("jira")
    assert first_worker.load_setup_validation("jira") is None


def test_unsaved_model_validation_proofs_are_durable_and_workspace_scoped(tmp_path) -> None:
    database = tmp_path / "model-draft-proof.sqlite3"
    first_worker = LocalStore(database)
    second_worker = LocalStore(database)
    first_worker.workspace_id = "workspace-one"
    second_worker.workspace_id = "workspace-one"
    third_workspace = LocalStore(database)
    third_workspace.workspace_id = "workspace-two"
    checked_at = datetime.now(UTC)
    fingerprint = "d" * 64

    first_worker.save_model_draft_validation(fingerprint, checked_at)

    assert second_worker.load_model_draft_validation() == {
        "fingerprint": fingerprint,
        "checked_at": checked_at,
    }
    assert third_workspace.load_model_draft_validation() is None
    second_worker.clear_model_draft_validation()
    assert first_worker.load_model_draft_validation() is None


def test_setup_validation_proofs_reject_invalid_types_and_fingerprints(tmp_path) -> None:
    store = LocalStore(tmp_path / "state.sqlite3")

    with pytest.raises(ValueError):
        store.save_setup_validation("unknown", "a" * 64, datetime.now(UTC))
    with pytest.raises(ValueError):
        store.save_setup_validation("jira", "not-a-digest", datetime.now(UTC))
    with pytest.raises(ValueError):
        store.load_setup_validation("unknown")


def test_setup_validation_match_is_fingerprint_bound_and_expires(monkeypatch) -> None:
    now = datetime.now(UTC)
    fresh = {"fingerprint": "b" * 64, "checked_at": now - timedelta(minutes=29)}
    expired = {"fingerprint": "b" * 64, "checked_at": now - timedelta(minutes=31)}
    future = {"fingerprint": "b" * 64, "checked_at": now + timedelta(seconds=1)}

    assert main._validation_proof_matches(fresh, "b" * 64, now=now)
    assert not main._validation_proof_matches(fresh, "c" * 64, now=now)
    assert not main._validation_proof_matches(expired, "b" * 64, now=now)
    assert not main._validation_proof_matches(future, "b" * 64, now=now)


def test_workspace_daily_model_call_quota_is_atomic_scoped_and_resets_at_utc_day(tmp_path) -> None:
    database = tmp_path / "usage.sqlite3"
    first_worker = LocalStore(database)
    second_worker = LocalStore(database)
    first_worker.workspace_id = "workspace-one"
    second_worker.workspace_id = "workspace-one"
    other_workspace = LocalStore(database)
    other_workspace.workspace_id = "workspace-two"
    now = datetime(2026, 11, 27, 23, 59, tzinfo=UTC)

    assert first_worker.reserve_workspace_model_calls(count=2, limit=3, now=now) == 2
    assert second_worker.reserve_workspace_model_calls(count=1, limit=3, now=now) == 3
    assert second_worker.workspace_model_calls_today(now) == 3
    with pytest.raises(main.WorkspaceModelCallQuotaExceeded):
        first_worker.reserve_workspace_model_calls(count=1, limit=3, now=now)
    assert other_workspace.workspace_model_calls_today(now) == 0
    next_day = now + timedelta(minutes=1)
    assert first_worker.workspace_model_calls_today(next_day) == 0
    assert first_worker.reserve_workspace_model_calls(count=1, limit=3, now=next_day) == 1


def test_workspace_daily_model_call_quota_never_overshoots_under_sqlite_contention(tmp_path) -> None:
    database = tmp_path / "concurrent-usage.sqlite3"
    workers = [LocalStore(database) for _ in range(16)]
    for worker in workers:
        worker.workspace_id = "concurrent-workspace"
    now = datetime(2026, 11, 27, 12, 0, tzinfo=UTC)

    def reserve(worker: LocalStore) -> bool:
        try:
            worker.reserve_workspace_model_calls(count=1, limit=5, now=now)
            return True
        except WorkspaceModelCallQuotaExceeded:
            return False

    with ThreadPoolExecutor(max_workers=len(workers)) as pool:
        accepted = list(pool.map(reserve, workers))

    assert sum(accepted) == 5
    assert workers[0].workspace_model_calls_today(now) == 5


def test_published_run_daily_quota_and_run_reservation_commit_together(tmp_path) -> None:
    store = LocalStore(tmp_path / "published-usage.sqlite3")
    now = datetime.now(UTC)
    claim = store.claim_published_run(
        idempotency_key="daily-limit-run",
        proposed_run_id="RUN-DAILYLIMIT",
        case_id="JSM-DAILYLIMIT",
        workflow_id="support-intake",
        workflow_version=1,
        workflow_content_hash="d" * 64,
        request_fingerprint="e" * 64,
        lease_owner="daily-worker",
        now=now,
    )
    assert claim["state"] == "acquired"
    call_args = {
        "idempotency_key": "daily-limit-run",
        "lease_owner": "daily-worker",
        "attempt": 1,
        "max_calls": 10,
        "max_daily_calls": 1,
        "now": now,
    }

    assert store.reserve_published_run_model_call(**call_args) == 1
    with pytest.raises(main.WorkspaceModelCallQuotaExceeded):
        store.reserve_published_run_model_call(**call_args)
    assert store.workspace_model_calls_today(now) == 1
    assert store.load_run("RUN-DAILYLIMIT") is None


def test_model_review_claim_serializes_workers_and_commits_usage_with_edit(tmp_path) -> None:
    store = LocalStore(tmp_path / "state.sqlite3")
    run = _minimal_run("RUN-REVIEW-CLAIM")
    store.save_run(run)
    now = datetime.now(UTC)
    claim_args = {
        "run_id": run.id,
        "expected_approval_version": run.approval_version,
        "reserved_calls": 4,
        "max_calls": 4,
        "now": now,
    }

    with ThreadPoolExecutor(max_workers=2) as pool:
        claimed = list(pool.map(
            lambda owner: store.claim_model_review(**claim_args, lease_owner=owner),
            ("worker-one", "worker-two"),
        ))

    assert sum(claimed) == 1
    owner = "worker-one" if claimed[0] else "worker-two"
    concurrent_approval = run.model_copy(deep=True)
    concurrent_approval.status = "approved"
    assert not store.save_run(
        concurrent_approval,
        expected_status="awaiting_human",
        expected_approval_version=run.approval_version,
    )
    latest = store.load_run(run.id)
    assert latest is not None
    latest.approval_version += 1
    latest.draft = "A reviewed synthetic edit."
    latest.model_calls = 4
    assert store.save_run(
        latest,
        expected_status="awaiting_human",
        expected_approval_version=run.approval_version,
        audit_event=(run.id, run.case_id, "draft.edited", {
            "from_status": "awaiting_human",
            "to_status": "awaiting_human",
            "decision_version": latest.approval_version,
            "model_calls_delta": 4,
        }),
        model_review_claim=(owner, 4),
    )
    assert store.load_run(run.id).model_calls == 4
    assert store.list_run_events(run.id)[0]["model_calls_delta"] == 4
    assert store.reconcile_model_review_claim(run.id, now)[0] == "none"


def test_expired_model_review_claim_is_accounted_as_unknown(tmp_path) -> None:
    store = LocalStore(tmp_path / "state.sqlite3")
    run = _minimal_run("RUN-REVIEW-EXPIRED")
    store.save_run(run)
    now = datetime.now(UTC)
    assert store.claim_model_review(
        run_id=run.id,
        expected_approval_version=run.approval_version,
        reserved_calls=4,
        max_calls=4,
        lease_owner="worker-one",
        now=now,
        lease_seconds=1,
    )

    state, reconciled = store.reconcile_model_review_claim(
        run.id, now + timedelta(seconds=2)
    )

    assert state == "expired"
    assert reconciled is not None and reconciled.model_calls == 4
    event = store.list_run_events(run.id)[0]
    assert event["event_type"] == "model.review_unknown"
    assert event["model_calls_delta"] == 4


def test_private_local_mode_rejects_postgres_storage(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("PRIVATE_LOCAL_MODE", "true")
    monkeypatch.setenv(
        "SUPPORT_WORKFLOW_DATABASE_URL",
        "postgresql://user:placeholder@db.example/database",
    )

    with pytest.raises(RuntimeError, match="PRIVATE_LOCAL_MODE refuses Postgres storage"):
        configured_store()


def test_configured_store_refuses_to_hide_existing_sqlite_runtime_records(
    tmp_path, monkeypatch: pytest.MonkeyPatch
) -> None:
    database = tmp_path / "existing-runner.sqlite3"
    sqlite_store = LocalStore(database)
    case = demo_cases()[0]
    sqlite_store.save_case(case)
    run = _minimal_run("RUN-POSTGRES-SWITCH-GUARD")
    sqlite_store.save_run(run)

    monkeypatch.setenv("SUPPORT_WORKFLOW_DB_PATH", str(database))
    monkeypatch.setenv(
        "SUPPORT_WORKFLOW_DATABASE_URL",
        "postgresql://user:placeholder@db.example/database",
    )

    with pytest.raises(RuntimeError, match="cases, runs"):
        configured_store()

    reopened = LocalStore(database)
    assert reopened.load_case(case.id) == case
    assert reopened.load_run(run.id) == run


def test_configured_store_refuses_postgres_when_sqlite_preflight_cannot_read_file(
    tmp_path, monkeypatch: pytest.MonkeyPatch
) -> None:
    database = tmp_path / "unreadable-runner.sqlite3"
    database.write_bytes(b"not a SQLite database")
    monkeypatch.setenv("SUPPORT_WORKFLOW_DB_PATH", str(database))
    monkeypatch.setenv(
        "SUPPORT_WORKFLOW_DATABASE_URL",
        "postgresql://user:placeholder@db.example/database",
    )

    with pytest.raises(RuntimeError, match="Could not inspect the existing SQLite runtime database"):
        configured_store()


def test_local_store_compare_and_save_accepts_only_one_concurrent_decision(tmp_path) -> None:
    database = tmp_path / "state.sqlite3"
    store = LocalStore(database)
    original = _minimal_run("RUN-CAS-001")
    assert store.save_run(original)

    accepted = original.model_copy(deep=True)
    accepted.status = "approved"
    rejected = original.model_copy(deep=True)
    rejected.status = "rejected"

    def decide(candidate: WorkflowResult) -> bool:
        return LocalStore(database).save_run(
            candidate,
            expected_status="awaiting_human",
            expected_approval_version=original.approval_version,
        )

    with ThreadPoolExecutor(max_workers=2) as executor:
        outcomes = list(executor.map(decide, (accepted, rejected)))

    assert sorted(outcomes) == [False, True]
    assert LocalStore(database).load_run(original.id).status in {"approved", "rejected"}


def test_decision_reads_durable_run_instead_of_a_stale_worker_cache(
    tmp_path, monkeypatch: pytest.MonkeyPatch
) -> None:
    store = LocalStore(tmp_path / "state.sqlite3")
    original = _minimal_run("RUN-CACHE-001")
    store.save_run(original)
    accepted = original.model_copy(deep=True)
    accepted.status = "approved"
    assert store.save_run(
        accepted,
        expected_status="awaiting_human",
        expected_approval_version=original.approval_version,
    )
    monkeypatch.setattr(main, "STATE_STORE", store)
    monkeypatch.setitem(main.RUNS, original.id, original)

    with pytest.raises(main.HTTPException) as response:
        asyncio.run(
            main._decide_locked(
                original.id,
                DecisionRequest(decision="reject", expected_version=0),
            )
        )

    assert response.value.status_code == 409
    assert main.RUNS[original.id].status == "approved"


def test_local_store_instances_bind_distinct_workspace_scopes(tmp_path) -> None:
    database = tmp_path / "state.sqlite3"
    first = LocalStore(database)
    second = LocalStore(database)
    first_workspace = "1" * 32
    first_runner = "2" * 32
    second_workspace = "3" * 32
    second_runner = "4" * 32

    first.bind_runner_identity(first_workspace, first_runner)
    second.bind_runner_identity(second_workspace, second_runner)

    assert first.workspace_id == first_workspace
    assert second.workspace_id == second_workspace
    with first._connect() as connection:
        bindings = {
            (row["workspace_id"], row["runner_id"])
            for row in connection.execute("SELECT workspace_id,runner_id FROM runner_identity")
        }
    assert bindings == {
        (first_workspace, first_runner),
        (second_workspace, second_runner),
    }
    with pytest.raises(ValueError, match="control-plane resource IDs"):
        first.bind_runner_identity("workspace", first_runner)
    with pytest.raises(ValueError, match="control-plane resource IDs"):
        first.bind_runner_identity(LOCAL_WORKSPACE_ID, first_runner)


def test_shared_local_database_isolates_runtime_records_and_claims_by_workspace(tmp_path) -> None:
    database = tmp_path / "shared-runtime.sqlite3"
    first = LocalStore(database)
    second = LocalStore(database)
    first.bind_runner_identity("1" * 32, "2" * 32)
    second.bind_runner_identity("3" * 32, "4" * 32)

    case_a = demo_cases()[0]
    case_b = case_a.model_copy(update={"title": "Workspace B synthetic case"})
    first.save_case(case_a)
    second.save_case(case_b)
    assert first.load_case(case_a.id) == case_a
    assert second.load_case(case_b.id) == case_b
    assert first.load_cases() == {case_a.id: case_a}
    assert second.load_cases() == {case_b.id: case_b}

    run_a = _minimal_run("RUN-SHARED")
    run_a.case_id = case_a.id
    run_a.draft = "Workspace A draft"
    run_b = run_a.model_copy(deep=True)
    run_b.draft = "Workspace B draft"
    first.save_run(run_a)
    second.save_run(run_b)
    assert first.load_run(run_a.id).draft == "Workspace A draft"
    assert second.load_run(run_b.id).draft == "Workspace B draft"

    now = datetime.now(UTC)
    claim_args = {
        "idempotency_key": "same-idempotency-key",
        "proposed_run_id": "RUN-SHARED-CLAIM",
        "case_id": case_a.id,
        "workflow_id": "support-intake",
        "workflow_version": 1,
        "workflow_content_hash": "a" * 64,
        "request_fingerprint": "b" * 64,
        "lease_owner": "worker-one",
        "now": now,
    }
    assert first.claim_published_run(**claim_args)["state"] == "acquired"
    assert second.claim_published_run(**claim_args)["state"] == "acquired"
    checkpoint_a = {
        "schema_version": 1, "stage_id": "investigation-lanes",
        "binding_fingerprint": "c" * 64, "source_snapshot_hash": "d" * 64,
        "model_calls": 0, "category": "Workspace A", "urgency": "normal",
        "confidence": 1.0, "support_level": "N1", "support_route_reason": "",
        "evidence": [], "work_lanes": [], "stages": [],
    }
    checkpoint_b = {**checkpoint_a, "category": "Workspace B"}
    for store, checkpoint in ((first, checkpoint_a), (second, checkpoint_b)):
        assert store.checkpoint_published_run_step(
            idempotency_key=claim_args["idempotency_key"], lease_owner="worker-one",
            run_id=claim_args["proposed_run_id"], attempt=1, ordinal=0,
            stage_id="investigation-lanes", status="complete", elapsed_ms=1,
            recorded_at=now, private_checkpoint=checkpoint,
        )
    checkpoint_lookup = {
        "binding_fingerprint": "c" * 64,
        "source_snapshot_hash": "d" * 64,
        "now": now,
    }
    assert first.load_published_run_checkpoint(
        claim_args["proposed_run_id"], **checkpoint_lookup
    )["category"] == "Workspace A"
    assert second.load_published_run_checkpoint(
        claim_args["proposed_run_id"], **checkpoint_lookup
    )["category"] == "Workspace B"
    assert first.claim_ticket_reply(
        run_id="RUN-SHARED-CLAIM", case_id=case_a.id,
        request_fingerprint="c" * 64, now=now,
    ) == {"state": "acquired"}
    assert second.claim_ticket_reply(
        run_id="RUN-SHARED-CLAIM", case_id=case_a.id,
        request_fingerprint="d" * 64, now=now,
    ) == {"state": "acquired"}

    first.record_execution_step(
        run_id="RUN-SHARED", attempt=1, ordinal=0, stage_id="intake",
        status="complete", elapsed_ms=10, recorded_at=now,
    )
    second.record_execution_step(
        run_id="RUN-SHARED", attempt=1, ordinal=0, stage_id="review",
        status="review", elapsed_ms=20, recorded_at=now,
    )
    assert first.list_execution_steps("RUN-SHARED")[0]["stage_id"] == "intake"
    assert second.list_execution_steps("RUN-SHARED")[0]["stage_id"] == "review"

    event_a = first.append_run_event("RUN-SHARED", case_a.id, "workflow.started")
    event_b = second.append_run_event("RUN-SHARED", case_a.id, "workflow.started")
    shared_event_id = "event-shared-across-workspaces"
    with sqlite3.connect(database) as connection:
        for workspace_id in ("1" * 32, "3" * 32):
            connection.execute(
                "UPDATE run_events SET event_id=? WHERE workspace_id=?",
                (shared_event_id, workspace_id),
            )
            connection.execute(
                "UPDATE run_event_outbox SET event_id=? WHERE workspace_id=?",
                (shared_event_id, workspace_id),
            )
        connection.commit()
    event_a["event_id"] = shared_event_id
    event_b["event_id"] = shared_event_id
    assert event_a["sequence"] == event_b["sequence"] == 1
    assert first.list_run_events("RUN-SHARED") == [event_a]
    assert second.list_run_events("RUN-SHARED") == [event_b]
    assert first.run_event_outbox_counts() == {"pending": 1, "leased": 0, "delivered": 0, "paused": 0}
    assert second.run_event_outbox_counts() == {"pending": 1, "leased": 0, "delivered": 0, "paused": 0}
    dispatch_now = datetime.now(UTC) + timedelta(seconds=1)
    outbox_a = first.claim_run_event_outbox(lease_owner="worker-one", now=dispatch_now)
    outbox_b = second.claim_run_event_outbox(lease_owner="worker-one", now=dispatch_now)
    assert [item["event_id"] for item in outbox_a] == [event_a["event_id"]]
    assert [item["event_id"] for item in outbox_b] == [event_b["event_id"]]

    first.save_monitor_state({"cursor": "workspace-a"})
    second.save_monitor_state({"cursor": "workspace-b"})
    assert first.load_monitor_state() == {"cursor": "workspace-a"}
    assert second.load_monitor_state() == {"cursor": "workspace-b"}


def test_auto_triage_claim_is_atomic_expiring_bounded_and_workspace_scoped(tmp_path) -> None:
    database = tmp_path / "auto-triage-claims.sqlite3"
    first = LocalStore(database)
    second = LocalStore(database)
    other_workspace = LocalStore(database)
    first.bind_runner_identity("1" * 32, "2" * 32)
    second.bind_runner_identity("1" * 32, "3" * 32)
    other_workspace.bind_runner_identity("4" * 32, "5" * 32)
    now = datetime.now(UTC)

    def acquire(index: int) -> str:
        result = first.claim_auto_triage(
            case_id="JSM-CLAIM-1",
            lease_owner=f"worker-{index}",
            now=now,
            lease_seconds=5,
        )
        return str(result["state"])

    with ThreadPoolExecutor(max_workers=4) as pool:
        outcomes = list(pool.map(acquire, range(4)))
    assert outcomes.count("acquired") == 1
    assert outcomes.count("in_progress") == 3

    with first._connect() as connection:
        active = connection.execute(
            "SELECT lease_owner FROM auto_triage_claims WHERE workspace_id=? AND case_id=?",
            (first.workspace_id, "JSM-CLAIM-1"),
        ).fetchone()
    assert active is not None
    original_owner = str(active["lease_owner"])
    assert second.claim_auto_triage(
        case_id="JSM-CLAIM-1", lease_owner="too-early", now=now
    )["state"] == "in_progress"
    expired = now + timedelta(seconds=6)
    reacquired = second.claim_auto_triage(
        case_id="JSM-CLAIM-1", lease_owner="new-owner", now=expired
    )
    assert reacquired == {
        "state": "acquired",
        "attempt": 2,
        "lease_owner": "new-owner",
    }
    assert first.release_auto_triage(
        case_id="JSM-CLAIM-1",
        lease_owner=original_owner,
        now=expired,
        completed=True,
    ) is False
    assert second.release_auto_triage(
        case_id="JSM-CLAIM-1",
        lease_owner="new-owner",
        now=expired,
        completed=True,
    ) is True
    assert first.claim_auto_triage(
        case_id="JSM-CLAIM-1", lease_owner="after-complete", now=expired
    )["state"] == "completed"
    assert other_workspace.claim_auto_triage(
        case_id="JSM-CLAIM-1", lease_owner="other-space", now=now
    )["attempt"] == 1

    bounded = first.claim_auto_triage(
        case_id="JSM-CLAIM-2", lease_owner="last-attempt", now=now, max_attempts=1
    )
    assert bounded["attempt"] == 1
    assert first.release_auto_triage(
        case_id="JSM-CLAIM-2",
        lease_owner="last-attempt",
        now=now,
        completed=False,
        max_attempts=1,
    ) is True
    assert first.claim_auto_triage(
        case_id="JSM-CLAIM-2", lease_owner="past-limit", now=now, max_attempts=1
    )["state"] == "exhausted"

    paused = first.claim_auto_triage(
        case_id="JSM-CLAIM-QUOTA", lease_owner="quota-worker", now=now
    )
    assert paused["attempt"] == 1
    assert first.release_auto_triage(
        case_id="JSM-CLAIM-QUOTA",
        lease_owner="quota-worker",
        now=now,
        completed=False,
        defer_for_quota=True,
    )
    next_day = now + timedelta(days=1)
    assert first.claim_auto_triage(
        case_id="JSM-CLAIM-QUOTA", lease_owner="next-day-worker", now=next_day
    ) == {
        "state": "acquired",
        "attempt": 1,
        "lease_owner": "next-day-worker",
    }


def test_auto_triage_renewal_and_run_commit_are_owner_fenced(tmp_path) -> None:
    database = tmp_path / "auto-triage-renewal.sqlite3"
    first = LocalStore(database)
    second = LocalStore(database)
    now = datetime.now(UTC)
    assert first.claim_auto_triage(
        case_id="JSM-RENEW-1", lease_owner="worker-old", now=now, lease_seconds=5
    )["state"] == "acquired"

    assert first.renew_auto_triage(
        case_id="JSM-RENEW-1",
        lease_owner="worker-old",
        now=now + timedelta(seconds=3),
        lease_seconds=10,
    )
    assert second.claim_auto_triage(
        case_id="JSM-RENEW-1",
        lease_owner="worker-new",
        now=now + timedelta(seconds=6),
    )["state"] == "in_progress"

    expired = now + timedelta(seconds=14)
    assert not first.release_auto_triage(
        case_id="JSM-RENEW-1",
        lease_owner="worker-old",
        now=expired,
        completed=True,
    )
    reacquired = second.claim_auto_triage(
        case_id="JSM-RENEW-1", lease_owner="worker-new", now=expired
    )
    assert reacquired["state"] == "acquired"
    assert not first.renew_auto_triage(
        case_id="JSM-RENEW-1", lease_owner="worker-old", now=expired
    )

    stale_run = _minimal_run("RUN-AUTO-TRIAGE-STALE")
    assert not first.save_run(
        stale_run, auto_triage_claim=("JSM-RENEW-1", "worker-old")
    )
    assert first.load_run(stale_run.id) is None

    current_run = _minimal_run("RUN-AUTO-TRIAGE-CURRENT")
    assert second.save_run(
        current_run, auto_triage_claim=("JSM-RENEW-1", "worker-new")
    )
    assert first.load_run(current_run.id) is not None
    assert first.claim_auto_triage(
        case_id="JSM-RENEW-1", lease_owner="worker-third", now=expired
    )["state"] == "completed"


def test_jira_monitor_cycle_is_single_owner_and_scheduled_per_workspace(tmp_path) -> None:
    database = tmp_path / "monitor-cycle.sqlite3"
    first = LocalStore(database)
    second = LocalStore(database)
    other_workspace = LocalStore(database)
    first.bind_runner_identity("1" * 32, "2" * 32)
    second.bind_runner_identity("1" * 32, "3" * 32)
    other_workspace.bind_runner_identity("4" * 32, "5" * 32)
    now = datetime.now(UTC)

    assert first.claim_jira_monitor_cycle(
        lease_owner="poller-one", now=now, interval_seconds=60
    )["state"] == "acquired"
    assert second.claim_jira_monitor_cycle(
        lease_owner="poller-two", now=now, interval_seconds=60
    )["state"] == "busy"
    assert second.renew_jira_monitor_cycle(
        lease_owner="poller-two", now=now
    ) is False
    assert first.renew_jira_monitor_cycle(lease_owner="poller-one", now=now) is True
    assert first.finish_jira_monitor_cycle(
        lease_owner="poller-one", now=now, interval_seconds=60
    ) is True
    assert second.claim_jira_monitor_cycle(
        lease_owner="poller-two", now=now, interval_seconds=60
    )["state"] == "not_due"
    assert second.claim_jira_monitor_cycle(
        lease_owner="poller-two",
        now=now + timedelta(seconds=61),
        interval_seconds=60,
    )["state"] == "acquired"
    assert other_workspace.claim_jira_monitor_cycle(
        lease_owner="other-space", now=now, interval_seconds=60
    )["state"] == "acquired"


def test_jira_monitor_loop_claims_and_finishes_a_durable_poll_cycle(
    tmp_path, monkeypatch: pytest.MonkeyPatch
) -> None:
    store = LocalStore(tmp_path / "monitor-loop.sqlite3")
    monkeypatch.setattr(main, "STATE_STORE", store)
    monkeypatch.setattr(main, "_monitor_interval_seconds", lambda: 15)
    store.save_monitor_state({"seen_keys": ["DURABLE-SEEN-CASE"]})
    monkeypatch.setattr(main, "JIRA_SEEN_KEYS", {"STALE-WORKER-CASE"})
    completed = asyncio.Event()

    async def poll_once() -> None:
        assert main.JIRA_SEEN_KEYS == {"DURABLE-SEEN-CASE"}
        completed.set()

    monkeypatch.setattr(main, "_poll_jira_once", poll_once)

    async def run_monitor_once() -> None:
        task = asyncio.create_task(main._jira_monitor_loop())
        try:
            await asyncio.wait_for(completed.wait(), timeout=1)
            for _ in range(5):
                with store._connect() as connection:
                    claim = connection.execute(
                        "SELECT lease_owner,next_poll_at FROM monitor_cycle_claims "
                        "WHERE workspace_id=? AND id='jira-queue'",
                        (store.workspace_id,),
                    ).fetchone()
                if claim is not None and claim["lease_owner"] is None:
                    assert claim["next_poll_at"] is not None
                    return
                await asyncio.sleep(0.01)
            raise AssertionError("monitor cycle did not persist its next poll time")
        finally:
            task.cancel()
            with pytest.raises(asyncio.CancelledError):
                await task

    asyncio.run(run_monitor_once())


def test_jira_monitor_persists_lease_failure_status(tmp_path, monkeypatch) -> None:
    store = LocalStore(tmp_path / "monitor-lease-error.sqlite3")
    store.save_monitor_state(
        {"monitor_status": {"enabled": True, "last_error": None}}
    )
    monkeypatch.setattr(main, "STATE_STORE", store)
    monkeypatch.setattr(main, "_monitor_interval_seconds", lambda: 15)
    monkeypatch.setattr(
        store,
        "claim_jira_monitor_cycle",
        lambda **_kwargs: (_ for _ in ()).throw(ValueError("synthetic store failure")),
    )

    class StopMonitor(Exception):
        pass

    async def stop_after_failure(_delay: float) -> None:
        raise StopMonitor()

    monkeypatch.setattr(asyncio, "sleep", stop_after_failure)

    with pytest.raises(StopMonitor):
        asyncio.run(main._jira_monitor_loop())

    status = main._load_jira_monitor_status()
    assert status["enabled"] is False
    assert status["last_error"] == "Jira monitor lease failed (ValueError)."


def test_api_read_projections_reload_active_workspace_from_durable_store(
    tmp_path, monkeypatch: pytest.MonkeyPatch
) -> None:
    database = tmp_path / "api-projections.sqlite3"
    writer = LocalStore(database)
    reader = LocalStore(database)
    writer.bind_runner_identity("1" * 32, "2" * 32)
    reader.bind_runner_identity("1" * 32, "3" * 32)
    case = demo_cases()[0].model_copy(
        update={"id": "LAB-PERSISTED-CASE", "title": "Persisted workspace case"}
    )
    writer.save_case(case)
    run = _minimal_run("RUN-PROJECTION")
    run.case_id = case.id
    writer.save_run(run)

    stale_case = case.model_copy(update={"title": "Stale private cache copy"})
    monkeypatch.setattr(main, "STATE_STORE", reader)
    monkeypatch.setattr(main, "CASES", {stale_case.id: stale_case})
    monkeypatch.setattr(main, "RUNS", {})

    cases = asyncio.run(main.list_cases())
    assert any(item.id == case.id and item.title == case.title for item in cases)
    assert not any(item.title == stale_case.title for item in cases)
    assert asyncio.run(main.latest_workflow(case.id)) == run
    metrics = asyncio.run(main.workspace_metrics())
    assert metrics.workflow_runs == 1

    other_workspace = LocalStore(database)
    other_workspace.bind_runner_identity("4" * 32, "5" * 32)
    monkeypatch.setattr(main, "STATE_STORE", other_workspace)
    other_cases = asyncio.run(main.list_cases())
    assert not any(item.id == case.id for item in other_cases)
    assert main._load_active_case(case.id) is None
    with pytest.raises(main.HTTPException) as response:
        asyncio.run(main.latest_workflow(case.id))
    assert response.value.status_code == 404


def test_legacy_local_rows_are_adopted_once_by_first_runner_binding(tmp_path) -> None:
    database = tmp_path / "legacy-local.sqlite3"
    legacy_case = demo_cases()[0]
    with sqlite3.connect(database) as connection:
        connection.execute("CREATE TABLE cases (id TEXT PRIMARY KEY, payload TEXT NOT NULL)")
        connection.execute(
            "INSERT INTO cases(id,payload) VALUES (?,?)",
            (legacy_case.id, legacy_case.model_dump_json()),
        )

    local = LocalStore(database)
    assert local.workspace_id == LOCAL_WORKSPACE_ID
    assert local.load_case(legacy_case.id) == legacy_case

    first = LocalStore(database)
    first.bind_runner_identity("5" * 32, "6" * 32)
    assert first.load_case(legacy_case.id) == legacy_case

    second = LocalStore(database)
    second.bind_runner_identity("7" * 32, "8" * 32)
    assert second.load_cases() == {}
    assert first.load_case(legacy_case.id) == legacy_case


def test_reserved_local_binding_does_not_block_authenticated_adoption(tmp_path) -> None:
    database = tmp_path / "reserved-local-binding.sqlite3"
    local_case = demo_cases()[0]
    local = LocalStore(database)
    local.save_case(local_case)
    with sqlite3.connect(database) as connection:
        # Older installations may have persisted the reserved local binding.
        connection.execute(
            "INSERT INTO runner_identity(workspace_id,runner_id) VALUES (?,?)",
            (LOCAL_WORKSPACE_ID, "a" * 32),
        )
        connection.commit()

    authenticated = LocalStore(database)
    authenticated.bind_runner_identity("b" * 32, "c" * 32)

    assert authenticated.load_case(local_case.id) == local_case
    with sqlite3.connect(database) as connection:
        assert connection.execute(
            "SELECT source_workspace_id, target_workspace_id FROM workspace_scope_adoptions"
        ).fetchone() == (LOCAL_WORKSPACE_ID, "b" * 32)


def test_rebinding_does_not_adopt_later_reserved_local_rows(tmp_path) -> None:
    database = tmp_path / "one-time-adoption.sqlite3"
    first_case = demo_cases()[0]
    later_case = first_case.model_copy(
        update={"id": "SUP-LATER-LOCAL", "title": "Remains in reserved local scope"}
    )
    authenticated = LocalStore(database)
    authenticated.bind_runner_identity("d" * 32, "e" * 32)
    authenticated.save_case(first_case)

    local = LocalStore(database)
    local.save_case(later_case)
    authenticated.bind_runner_identity("d" * 32, "e" * 32)

    assert authenticated.load_case(first_case.id) == first_case
    assert authenticated.load_case(later_case.id) is None
    assert local.load_case(later_case.id) == later_case
    with sqlite3.connect(database) as connection:
        assert connection.execute(
            "SELECT target_workspace_id FROM workspace_scope_adoptions WHERE source_workspace_id=?",
            (LOCAL_WORKSPACE_ID,),
        ).fetchone() == ("d" * 32,)


def test_legacy_workspace_binding_keeps_old_rows_in_original_scope(tmp_path) -> None:
    database = tmp_path / "legacy-bound.sqlite3"
    legacy_case = demo_cases()[0]
    workspace_id = "9" * 32
    runner_id = "a" * 32
    with sqlite3.connect(database) as connection:
        connection.execute(
            "CREATE TABLE runner_identity (singleton INTEGER PRIMARY KEY, workspace_id TEXT NOT NULL, runner_id TEXT NOT NULL)"
        )
        connection.execute(
            "INSERT INTO runner_identity(singleton,workspace_id,runner_id) VALUES (1,?,?)",
            (workspace_id, runner_id),
        )
        connection.execute("CREATE TABLE cases (id TEXT PRIMARY KEY, payload TEXT NOT NULL)")
        connection.execute(
            "INSERT INTO cases(id,payload) VALUES (?,?)",
            (legacy_case.id, legacy_case.model_dump_json()),
        )

    local = LocalStore(database)
    assert local.load_cases() == {}
    old_workspace = LocalStore(database)
    old_workspace.bind_runner_identity(workspace_id, runner_id)
    assert old_workspace.load_case(legacy_case.id) == legacy_case
    with sqlite3.connect(database) as connection:
        assert connection.execute(
            "SELECT target_workspace_id FROM workspace_scope_adoptions WHERE source_workspace_id=?",
            (LOCAL_WORKSPACE_ID,),
        ).fetchone() == (workspace_id,)

    another_workspace = LocalStore(database)
    another_workspace.bind_runner_identity("b" * 32, "c" * 32)
    assert another_workspace.load_cases() == {}
    assert old_workspace.load_case(legacy_case.id) == legacy_case


def test_ticket_reply_claim_allows_one_attempt_and_recovers_published_result(tmp_path) -> None:
    database = tmp_path / "state.sqlite3"
    store = LocalStore(database)
    now = datetime.now(UTC)
    args = {
        "run_id": "RUN-REPLY123",
        "case_id": "JSM-123",
        "request_fingerprint": "a" * 64,
        "now": now,
    }

    assert store.claim_ticket_reply(**args) == {"state": "acquired"}
    assert LocalStore(database).claim_ticket_reply(**args) == {"state": "unknown"}

    store.complete_ticket_reply(
        run_id=args["run_id"],
        request_fingerprint=args["request_fingerprint"],
        comment_id="comment-123",
    )
    assert store.claim_ticket_reply(**args) == {
        "state": "published",
        "comment_id": "comment-123",
    }

    with pytest.raises(ValueError, match="different Jira reply claim"):
        store.claim_ticket_reply(**{**args, "request_fingerprint": "b" * 64})


def test_ticket_reply_claim_serializes_competing_processes(tmp_path) -> None:
    database = tmp_path / "state.sqlite3"
    now = datetime.now(UTC)

    def claim(_index: int) -> str:
        result = LocalStore(database).claim_ticket_reply(
            run_id="RUN-RACE123",
            case_id="JSM-456",
            request_fingerprint="c" * 64,
            now=now,
        )
        return str(result["state"])

    from concurrent.futures import ThreadPoolExecutor

    with ThreadPoolExecutor(max_workers=8) as pool:
        states = list(pool.map(claim, range(16)))

    assert states.count("acquired") == 1
    assert states.count("unknown") == 15


def test_runner_identity_is_bound_at_application_startup(
    monkeypatch: pytest.MonkeyPatch, tmp_path
) -> None:
    from app.workflow_api import WorkflowRegistry

    state_store = LocalStore(tmp_path / "runner-state.sqlite3")
    workflow_registry = WorkflowRegistry(tmp_path / "runner-workflows.sqlite3")
    workspace_id = "4" * 32
    runner_id = "5" * 32
    monkeypatch.setenv("SUPPORT_WORKSPACE_ID", workspace_id)
    monkeypatch.setenv("SUPPORT_RUNNER_ID", runner_id)
    monkeypatch.setattr(main, "configured_store", lambda: state_store)
    monkeypatch.setattr(main, "configured_workflow_registry", lambda: workflow_registry)

    with TestClient(main.app):
        pass

    with sqlite3.connect(state_store.path) as connection:
        assert connection.execute(
            "SELECT workspace_id, runner_id FROM runner_identity WHERE workspace_id=? AND runner_id=?",
            (workspace_id, runner_id),
        ).fetchone() == (workspace_id, runner_id)
    with sqlite3.connect(workflow_registry.path) as connection:
        assert connection.execute(
            "SELECT workspace_id, runner_id FROM workflow_runner_identity WHERE workspace_id=? AND runner_id=?",
            (workspace_id, runner_id),
        ).fetchone() == (workspace_id, runner_id)


def test_runner_startup_scopes_shared_runtime_database(
    monkeypatch: pytest.MonkeyPatch, tmp_path
) -> None:
    from app.workflow_api import WorkflowRegistry

    database = tmp_path / "runner-state.sqlite3"
    state_store = LocalStore(database)
    owner_workspace_id = "1" * 32
    owner_runner_id = "2" * 32
    state_store.bind_runner_identity(owner_workspace_id, owner_runner_id)
    owner_case = demo_cases()[0]
    state_store.save_case(owner_case)
    owner_run = _minimal_run("RUN-OWNER123")
    state_store.save_run(owner_run)
    workflow_registry = WorkflowRegistry(tmp_path / "runner-workflows.sqlite3")
    workspace_id = "3" * 32
    runner_id = "4" * 32
    monkeypatch.setenv("SUPPORT_WORKSPACE_ID", workspace_id)
    monkeypatch.setenv("SUPPORT_RUNNER_ID", runner_id)
    monkeypatch.setenv("SUPPORT_RUNNER_AUTH_ENABLED", "false")
    monkeypatch.setattr(main, "configured_store", lambda: state_store)
    monkeypatch.setattr(main, "configured_workflow_registry", lambda: workflow_registry)
    monkeypatch.setattr(main, "CASES", {})
    monkeypatch.setattr(main, "RUNS", {})

    with TestClient(main.app):
        assert main.CASES == {}
        assert main.RUNS == {}

    assert main.STATE_STORE is None
    assert main.CASES == {}
    assert main.RUNS == {}
    other_workspace_reader = LocalStore(database)
    other_workspace_reader.bind_runner_identity(workspace_id, runner_id)
    assert other_workspace_reader.load_cases() == {}
    assert other_workspace_reader.load_runs() == {}
    owner_reader = LocalStore(database)
    owner_reader.bind_runner_identity(owner_workspace_id, owner_runner_id)
    assert owner_reader.load_cases()[owner_case.id] == owner_case
    assert owner_reader.load_runs()[owner_run.id] == owner_run


def test_configured_environment_file_uses_persistent_override(
    monkeypatch: pytest.MonkeyPatch, tmp_path
) -> None:
    target = tmp_path / "runtime" / "settings.env"
    monkeypatch.setenv("SUPPORT_WORKFLOW_ENV_PATH", str(target))

    assert main._configured_env_path() == target


async def test_local_client_guard_accepts_only_configured_compose_gateway(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setenv("SUPPORT_TRUSTED_LOCAL_CLIENT_IP", "172.29.241.1")

    def request_from(address: str, host: str = "127.0.0.1:8000") -> Request:
        return Request(
            {
                "type": "http",
                "http_version": "1.1",
                "method": "GET",
                "scheme": "http",
                "path": "/health/live",
                "raw_path": b"/health/live",
                "query_string": b"",
                "headers": [(b"host", host.encode("ascii"))],
                "client": (address, 43100),
                "server": ("127.0.0.1", 8000),
            }
        )

    async def endpoint(_: Request) -> Response:
        return Response(status_code=204)

    trusted = await main.require_local_client(request_from("172.29.241.1"), endpoint)
    other_container = await main.require_local_client(
        request_from("172.29.241.2"), endpoint
    )
    trusted_with_remote_host = await main.require_local_client(
        request_from("172.29.241.1", host="support.example.com"), endpoint
    )

    assert trusted.status_code == 204
    assert other_container.status_code == 403
    assert trusted_with_remote_host.status_code == 403


def test_published_run_claim_is_idempotent_and_completed_with_saved_run(tmp_path) -> None:
    store = LocalStore(tmp_path / "state.sqlite3")
    now = datetime.now(UTC)
    binding = {
        "idempotency_key": "request-1",
        "case_id": "JSM-123",
        "workflow_id": "support-intake",
        "workflow_version": 3,
        "workflow_content_hash": "a" * 64,
        "request_fingerprint": "c" * 64,
    }
    first = store.claim_published_run(
        **binding,
        proposed_run_id="RUN-A1B2C3D4",
        lease_owner="worker-a",
        now=now,
        lease_seconds=30,
    )
    assert first["state"] == "acquired"
    assert store.claim_published_run(
        **binding,
        proposed_run_id="RUN-IGNORED1",
        lease_owner="worker-b",
        now=now + timedelta(seconds=5),
        lease_seconds=30,
    )["state"] == "in_progress"
    with pytest.raises(ValueError, match="different case, workflow, or request options"):
        store.claim_published_run(
            **{**binding, "request_fingerprint": "d" * 64},
            proposed_run_id="RUN-IGNORED4",
            lease_owner="worker-b",
            now=now + timedelta(seconds=5),
        )

    run = _minimal_run("RUN-A1B2C3D4")
    run.case_id = "JSM-123"
    run.workflow_id = "support-intake"
    run.workflow_version = 3
    run.workflow_content_hash = "a" * 64
    store.save_run(run, execution_claim=("request-1", "worker-a"))

    cached = store.claim_published_run(
        **binding,
        proposed_run_id="RUN-IGNORED2",
        lease_owner="worker-c",
        now=now + timedelta(seconds=10),
    )
    assert cached["state"] == "completed"
    assert cached["run_id"] == run.id
    assert store.load_runs()[run.id].workflow_content_hash == "a" * 64


def test_expired_published_run_lease_can_be_reclaimed_with_fencing(tmp_path) -> None:
    store = LocalStore(tmp_path / "state.sqlite3")
    now = datetime.now(UTC)
    binding = {
        "idempotency_key": "request-2",
        "case_id": "JSM-124",
        "workflow_id": "support-intake",
        "workflow_version": 1,
        "workflow_content_hash": "b" * 64,
        "request_fingerprint": "e" * 64,
    }
    original = store.claim_published_run(
        **binding,
        proposed_run_id="RUN-01020304",
        lease_owner="worker-old",
        now=now,
        lease_seconds=5,
    )
    reclaimed = store.claim_published_run(
        **binding,
        proposed_run_id="RUN-IGNORED3",
        lease_owner="worker-new",
        now=now + timedelta(seconds=6),
        lease_seconds=30,
    )
    assert original["run_id"] == reclaimed["run_id"]
    assert reclaimed["attempt"] == 2
    assert store.renew_published_run_claim(
        "request-2", "worker-new", now + timedelta(seconds=7)
    ) is True
    with pytest.raises(ValueError, match="lease was lost"):
        store.save_run(_minimal_run("RUN-01020304"), execution_claim=("request-2", "worker-old"))
    store.fail_published_run_claim("request-2", "worker-new", now + timedelta(seconds=8))


def test_published_run_model_call_reservations_survive_retry_and_fence_old_workers(
    tmp_path,
) -> None:
    store = LocalStore(tmp_path / "model-call-budget.sqlite3")
    now = datetime.now(UTC)
    binding = {
        "idempotency_key": "request-model-budget",
        "case_id": "JSM-126",
        "workflow_id": "support-intake",
        "workflow_version": 1,
        "workflow_content_hash": "1" * 64,
        "request_fingerprint": "2" * 64,
    }
    first = store.claim_published_run(
        **binding,
        proposed_run_id="RUN-MODELBUDGET",
        lease_owner="worker-old",
        now=now,
        lease_seconds=5,
    )
    assert first["model_calls_reserved"] == 0
    assert store.reserve_published_run_model_call(
        idempotency_key=binding["idempotency_key"],
        lease_owner="worker-old",
        attempt=1,
        max_calls=3,
        now=now + timedelta(seconds=1),
    ) == 1
    assert store.reserve_published_run_model_call(
        idempotency_key=binding["idempotency_key"],
        lease_owner="worker-old",
        attempt=1,
        max_calls=3,
        now=now + timedelta(seconds=2),
    ) == 2

    store.fail_published_run_claim(
        binding["idempotency_key"], "worker-old", now + timedelta(seconds=3)
    )
    retry = store.claim_published_run(
        **binding,
        proposed_run_id="RUN-IGNORED-BUDGET",
        lease_owner="worker-new",
        now=now + timedelta(seconds=4),
        lease_seconds=30,
    )
    assert retry["attempt"] == 2
    assert retry["run_id"] == first["run_id"]
    assert retry["model_calls_reserved"] == 2

    with pytest.raises(ValueError, match="lease was lost"):
        store.reserve_published_run_model_call(
            idempotency_key=binding["idempotency_key"],
            lease_owner="worker-old",
            attempt=1,
            max_calls=3,
            now=now + timedelta(seconds=5),
        )
    assert store.reserve_published_run_model_call(
        idempotency_key=binding["idempotency_key"],
        lease_owner="worker-new",
        attempt=2,
        max_calls=3,
        now=now + timedelta(seconds=5),
    ) == 3
    with pytest.raises(RuntimeError, match="model-call limit"):
        store.reserve_published_run_model_call(
            idempotency_key=binding["idempotency_key"],
            lease_owner="worker-new",
            attempt=2,
            max_calls=3,
            now=now + timedelta(seconds=6),
        )


def test_concurrent_published_run_reservations_cannot_exceed_the_budget(tmp_path) -> None:
    store = LocalStore(tmp_path / "concurrent-model-call-budget.sqlite3")
    now = datetime.now(UTC)
    store.claim_published_run(
        idempotency_key="request-concurrent-budget",
        proposed_run_id="RUN-CONCBUDGET",
        case_id="JSM-128",
        workflow_id="support-intake",
        workflow_version=1,
        workflow_content_hash="7" * 64,
        request_fingerprint="8" * 64,
        lease_owner="concurrent-worker",
        now=now,
        lease_seconds=30,
    )

    def reserve(_index: int) -> int | None:
        try:
            return store.reserve_published_run_model_call(
                idempotency_key="request-concurrent-budget",
                lease_owner="concurrent-worker",
                attempt=1,
                max_calls=5,
                now=datetime.now(UTC),
            )
        except RuntimeError:
            return None

    with ThreadPoolExecutor(max_workers=8) as pool:
        results = list(pool.map(reserve, range(20)))

    successful = sorted(value for value in results if value is not None)
    assert successful == [1, 2, 3, 4, 5]
    assert sum(value is None for value in results) == 15


def test_published_step_checkpoint_renews_lease_and_fences_old_owner(tmp_path) -> None:
    store = LocalStore(tmp_path / "state.sqlite3")
    now = datetime.now(UTC)
    binding = {
        "idempotency_key": "request-step-fence",
        "case_id": "JSM-125",
        "workflow_id": "support-intake",
        "workflow_version": 1,
        "workflow_content_hash": "f" * 64,
        "request_fingerprint": "e" * 64,
    }
    original = store.claim_published_run(
        **binding,
        proposed_run_id="RUN-FENCE123",
        lease_owner="worker-old",
        now=now,
        lease_seconds=5,
    )
    reclaimed = store.claim_published_run(
        **binding,
        proposed_run_id="RUN-IGNORED5",
        lease_owner="worker-new",
        now=now + timedelta(seconds=6),
        lease_seconds=30,
    )

    checkpoint = {
        "idempotency_key": binding["idempotency_key"],
        "run_id": original["run_id"],
        "attempt": 1,
        "ordinal": 0,
        "stage_id": "intake",
        "status": "complete",
        "elapsed_ms": 20,
        "recorded_at": now + timedelta(seconds=7),
    }
    assert reclaimed["attempt"] == 2
    assert store.checkpoint_published_run_step(
        **checkpoint,
        lease_owner="worker-old",
    ) is False
    assert store.list_execution_steps(str(original["run_id"])) == []

    assert store.checkpoint_published_run_step(
        **{**checkpoint, "attempt": 2},
        lease_owner="worker-new",
    ) is True
    steps = store.list_execution_steps(str(original["run_id"]))
    assert len(steps) == 1
    assert steps[0]["attempt"] == 2
    assert steps[0]["stage_id"] == "intake"


def test_private_resume_checkpoint_is_bound_hidden_and_removed_on_completion(tmp_path) -> None:
    store = LocalStore(tmp_path / "state.sqlite3")
    now = datetime.now(UTC)
    binding_fingerprint = "c" * 64
    source_snapshot_hash = "d" * 64
    claim = store.claim_published_run(
        idempotency_key="request-private-checkpoint",
        proposed_run_id="RUN-PRIVATE1",
        case_id="JSM-126",
        workflow_id="support-intake",
        workflow_version=1,
        workflow_content_hash="e" * 64,
        request_fingerprint=binding_fingerprint,
        lease_owner="worker-current",
        now=now,
    )
    payload: dict[str, object] = {
        "schema_version": 1,
        "stage_id": "investigation-lanes",
        "binding_fingerprint": binding_fingerprint,
        "source_snapshot_hash": source_snapshot_hash,
        "model_calls": 4,
        "category": "Connectivity",
        "urgency": "Normal",
        "confidence": 0.8,
        "support_level": "N2",
        "support_route_reason": "Synthetic reason",
        "evidence": [],
        "work_lanes": [],
        "stages": [],
    }
    assert store.checkpoint_published_run_step(
        idempotency_key="request-private-checkpoint",
        lease_owner="worker-current",
        run_id=str(claim["run_id"]),
        attempt=1,
        ordinal=2,
        stage_id="investigation-lanes",
        status="complete",
        elapsed_ms=25,
        recorded_at=now,
        private_checkpoint=payload,
        private_checkpoint_retention_hours=3,
    )
    with sqlite3.connect(store.path) as connection:
        expiry = connection.execute(
            "SELECT expires_at FROM private_run_checkpoints WHERE workspace_id=? AND run_id=?",
            (store.workspace_id, claim["run_id"]),
        ).fetchone()[0]
    assert datetime.fromisoformat(expiry) == now + timedelta(hours=3)
    assert store.load_published_run_checkpoint(
        str(claim["run_id"]),
        binding_fingerprint=binding_fingerprint,
        source_snapshot_hash=source_snapshot_hash,
        now=now,
    ) == payload
    assert store.load_published_run_checkpoint(
        str(claim["run_id"]),
        binding_fingerprint="f" * 64,
        source_snapshot_hash=source_snapshot_hash,
        now=now,
    ) is None
    assert store.load_published_run_checkpoint(
        str(claim["run_id"]),
        binding_fingerprint=binding_fingerprint,
        source_snapshot_hash="a" * 64,
        now=now,
    ) is None
    step = store.list_execution_steps(str(claim["run_id"]))[0]
    assert set(step) == {
        "run_id",
        "attempt",
        "ordinal",
        "stage_id",
        "status",
        "elapsed_ms",
        "recorded_at",
    }
    store.save_run(
        _minimal_run(str(claim["run_id"])),
        execution_claim=("request-private-checkpoint", "worker-current"),
    )
    assert store.load_published_run_checkpoint(
        str(claim["run_id"]),
        binding_fingerprint=binding_fingerprint,
        source_snapshot_hash=source_snapshot_hash,
        now=now,
    ) is None


def test_private_run_checkpoint_expiry_cleanup_is_workspace_scoped(tmp_path) -> None:
    store = LocalStore(tmp_path / "checkpoint-expiry.sqlite3")
    store.workspace_id = "a" * 32
    now = datetime(2026, 11, 26, tzinfo=UTC)
    expired = (now - timedelta(seconds=1)).isoformat()
    current = (now + timedelta(hours=1)).isoformat()
    checkpoint_rows = [
        (store.workspace_id, "expired-run", expired),
        (store.workspace_id, "current-run", current),
        ("b" * 32, "other-workspace-run", expired),
    ]
    with sqlite3.connect(store.path) as connection:
        connection.executemany(
            """INSERT INTO private_run_checkpoints(
                   workspace_id, run_id, stage_id, binding_fingerprint,
                   source_snapshot_hash, payload, updated_at, expires_at
               ) VALUES (?, ?, 'design', ?, ?, '{}', ?, ?)""",
            [
                (workspace_id, run_id, "c" * 64, "d" * 64, now.isoformat(), expires_at)
                for workspace_id, run_id, expires_at in checkpoint_rows
            ],
        )

    assert store.delete_expired_private_run_checkpoints(now) == 1
    with sqlite3.connect(store.path) as connection:
        remaining = connection.execute(
            "SELECT workspace_id, run_id FROM private_run_checkpoints ORDER BY run_id"
        ).fetchall()
    assert remaining == [(store.workspace_id, "current-run"), ("b" * 32, "other-workspace-run")]


def test_private_run_checkpoint_retention_shortens_and_purges_only_current_workspace(tmp_path) -> None:
    store = LocalStore(tmp_path / "checkpoint-retention.sqlite3")
    store.workspace_id = "a" * 32
    now = datetime.now(UTC)
    checkpoint_rows = [
        (store.workspace_id, "expired-after-shortening", now - timedelta(hours=2)),
        (store.workspace_id, "still-current", now - timedelta(minutes=30)),
        ("b" * 32, "other-workspace", now - timedelta(hours=2)),
    ]
    with sqlite3.connect(store.path) as connection:
        connection.executemany(
            """INSERT INTO private_run_checkpoints(
                   workspace_id, run_id, stage_id, binding_fingerprint,
                   source_snapshot_hash, payload, updated_at, expires_at
               ) VALUES (?, ?, 'design', ?, ?, '{}', ?, ?)""",
            [
                (
                    workspace_id,
                    run_id,
                    "c" * 64,
                    "d" * 64,
                    updated_at.isoformat(),
                    (updated_at + timedelta(hours=24)).isoformat(),
                )
                for workspace_id, run_id, updated_at in checkpoint_rows
            ],
        )

    assert store.update_private_run_checkpoint_retention(1) == 1
    with sqlite3.connect(store.path) as connection:
        remaining = connection.execute(
            "SELECT workspace_id, run_id, expires_at FROM private_run_checkpoints ORDER BY run_id"
        ).fetchall()
    assert [(workspace_id, run_id) for workspace_id, run_id, _ in remaining] == [
        ("b" * 32, "other-workspace"),
        (store.workspace_id, "still-current"),
    ]
    current_expiry = datetime.fromisoformat(remaining[1][2])
    assert current_expiry == checkpoint_rows[1][2] + timedelta(hours=1)
    assert store.update_private_run_checkpoint_retention(24) == 0
    with sqlite3.connect(store.path) as connection:
        unchanged_expiry = connection.execute(
            "SELECT expires_at FROM private_run_checkpoints WHERE workspace_id=? AND run_id=?",
            (store.workspace_id, "still-current"),
        ).fetchone()[0]
    assert datetime.fromisoformat(unchanged_expiry) == current_expiry


@pytest.mark.parametrize("retention_hours", [0, 25])
def test_private_run_checkpoint_retention_rejects_out_of_range_values(
    tmp_path, retention_hours: int
) -> None:
    store = LocalStore(tmp_path / f"checkpoint-retention-{retention_hours}.sqlite3")
    with pytest.raises(ValueError, match="1 to 24 hours"):
        store.update_private_run_checkpoint_retention(retention_hours)


def test_private_design_checkpoint_has_a_separate_bounded_schema() -> None:
    from app.store import _serialize_private_checkpoint

    payload: dict[str, object] = {
        "schema_version": 1,
        "stage_id": "design",
        "binding_fingerprint": "a" * 64,
        "source_snapshot_hash": "b" * 64,
        "model_calls": 4,
        "category": "Connectivity",
        "urgency": "Normal",
        "confidence": 0.8,
        "support_level": "N2",
        "support_route_reason": "Synthetic route",
        "evidence": [],
        "work_lanes": [],
        "stages": [],
        "council_options": [],
        "council_judge_complete": False,
        "plan": ["Use approved guidance and confirm the reported details."],
        "plan_reviews": [],
        "plan_revision_count": 0,
        "plan_score": 9.1,
        "rounds": 0,
    }
    serialized = _serialize_private_checkpoint(payload)
    assert serialized is not None
    with pytest.raises(ValueError):
        _serialize_private_checkpoint({**payload, "unexpected": "field"})
    final_review_payload = {
        **payload,
        "stage_id": "human",
        "reviewer_findings": [],
        "draft": "A bounded synthetic draft.",
        "verifier_findings": [],
        "score": 9.1,
        "revision_count": 0,
        "candidate_count": 1,
        "elapsed_ms": 500,
        "started_at": datetime.now(UTC).isoformat(),
    }
    assert _serialize_private_checkpoint(final_review_payload) is not None


def test_old_published_claim_schema_migrates_request_fingerprint_and_fails_closed(tmp_path) -> None:
    database = tmp_path / "legacy-state.sqlite3"
    with sqlite3.connect(database) as connection:
        connection.execute(
            """CREATE TABLE published_run_claims (
                idempotency_key TEXT PRIMARY KEY,
                run_id TEXT NOT NULL UNIQUE,
                case_id TEXT NOT NULL,
                workflow_id TEXT NOT NULL,
                workflow_version INTEGER NOT NULL,
                workflow_content_hash TEXT NOT NULL,
                state TEXT NOT NULL CHECK(state IN ('running', 'completed', 'failed')),
                lease_owner TEXT,
                lease_until TEXT,
                attempt INTEGER NOT NULL,
                updated_at TEXT NOT NULL
            )"""
        )
        connection.execute(
            """INSERT INTO published_run_claims (
                idempotency_key, run_id, case_id, workflow_id, workflow_version,
                workflow_content_hash, state, attempt, updated_at
            ) VALUES ('legacy-request', 'RUN-LEGACY1', 'SUP-4821', 'support-intake', 1, ?, 'failed', 1, ?)""",
            ("a" * 64, datetime.now(UTC).isoformat()),
        )

    LocalStore(database)

    with sqlite3.connect(database) as connection:
        columns = {row[1] for row in connection.execute("PRAGMA table_info(published_run_claims)")}
        migrated = connection.execute(
            "SELECT request_fingerprint, model_calls_reserved FROM published_run_claims WHERE idempotency_key='legacy-request'"
        ).fetchone()
    assert "request_fingerprint" in columns
    assert "model_calls_reserved" in columns
    assert migrated == ("", 40)


def test_published_claim_budget_migration_recovers_or_fails_closed(tmp_path) -> None:
    database = tmp_path / "legacy-call-budget.sqlite3"
    now = datetime.now(UTC)
    with sqlite3.connect(database) as connection:
        connection.row_factory = sqlite3.Row
        connection.execute(
            """CREATE TABLE published_run_claims (
                workspace_id TEXT NOT NULL,
                idempotency_key TEXT NOT NULL,
                run_id TEXT NOT NULL,
                case_id TEXT NOT NULL,
                workflow_id TEXT NOT NULL,
                workflow_version INTEGER NOT NULL,
                workflow_content_hash TEXT NOT NULL,
                request_fingerprint TEXT NOT NULL,
                state TEXT NOT NULL,
                lease_owner TEXT,
                lease_until TEXT,
                attempt INTEGER NOT NULL,
                updated_at TEXT NOT NULL,
                PRIMARY KEY(workspace_id, idempotency_key),
                UNIQUE(workspace_id, run_id)
            )"""
        )
        connection.execute(
            """CREATE TABLE private_run_checkpoints (
                workspace_id TEXT NOT NULL,
                run_id TEXT NOT NULL,
                stage_id TEXT NOT NULL,
                binding_fingerprint TEXT NOT NULL,
                source_snapshot_hash TEXT NOT NULL,
                payload TEXT NOT NULL,
                updated_at TEXT NOT NULL,
                expires_at TEXT NOT NULL,
                PRIMARY KEY(workspace_id, run_id)
            )"""
        )
        common = (
            LOCAL_WORKSPACE_ID,
            "support-intake",
            1,
            "a" * 64,
            "b" * 64,
            "failed",
            1,
            now.isoformat(),
        )
        connection.execute(
            """INSERT INTO published_run_claims (
                workspace_id, idempotency_key, run_id, case_id, workflow_id,
                workflow_version, workflow_content_hash, request_fingerprint,
                state, attempt, updated_at
            ) VALUES (?, 'legacy-checkpoint', 'RUN-LEGACYCP', 'SUP-1', ?, ?, ?, ?, ?, ?, ?)""",
            (common[0], common[1], *common[2:]),
        )
        connection.execute(
            """INSERT INTO published_run_claims (
                workspace_id, idempotency_key, run_id, case_id, workflow_id,
                workflow_version, workflow_content_hash, request_fingerprint,
                state, attempt, updated_at
            ) VALUES (?, 'legacy-unknown', 'RUN-LEGACYUNK', 'SUP-2', ?, ?, ?, ?, ?, ?, ?)""",
            (common[0], common[1], *common[2:]),
        )
        connection.execute(
            """INSERT INTO private_run_checkpoints (
                workspace_id, run_id, stage_id, binding_fingerprint,
                source_snapshot_hash, payload, updated_at, expires_at
            ) VALUES (?, 'RUN-LEGACYCP', 'design', ?, ?, ?, ?, ?)""",
            (
                LOCAL_WORKSPACE_ID,
                "c" * 64,
                "d" * 64,
                '{"model_calls":5}',
                now.isoformat(),
                (now + timedelta(days=1)).isoformat(),
            ),
        )

    LocalStore(database)

    with sqlite3.connect(database) as connection:
        migrated = dict(
            connection.execute(
                "SELECT idempotency_key, model_calls_reserved FROM published_run_claims"
            ).fetchall()
        )
    assert migrated == {"legacy-checkpoint": 40, "legacy-unknown": 40}


def test_execution_step_checkpoints_persist_without_ticket_content(tmp_path) -> None:
    store = LocalStore(tmp_path / "state.sqlite3")
    timestamp = datetime.now(UTC)

    store.record_execution_step(
        run_id="RUN-STEP1234",
        attempt=2,
        ordinal=0,
        stage_id="intake",
        status="complete",
        elapsed_ms=125,
        recorded_at=timestamp,
    )
    store.record_execution_step(
        run_id="RUN-STEP1234",
        attempt=2,
        ordinal=1,
        stage_id="knowledge",
        status="complete",
        elapsed_ms=40,
        recorded_at=timestamp,
    )

    steps = store.list_execution_steps("RUN-STEP1234")
    assert [(step["attempt"], step["ordinal"], step["stage_id"]) for step in steps] == [
        (2, 0, "intake"),
        (2, 1, "knowledge"),
    ]
    assert all("payload" not in step and "detail" not in step for step in steps)


def test_local_state_survives_reload_and_keeps_human_decision(tmp_path, monkeypatch) -> None:
    monkeypatch.setenv("MODEL_PROVIDER", "demo")
    store = LocalStore(tmp_path / "state.sqlite3")
    monkeypatch.setattr(main, "STATE_STORE", store)
    main.CASES.clear()
    main.CASES.update({case.id: case for case in demo_cases()})
    main.RUNS.clear()
    client = TestClient(main.app)

    ticket = client.post(
        "/api/cases",
        json={
            "title": "VPN disconnects after sign-in",
            "requester": "Synthetic Requester",
            "body": "My VPN disconnects during work. I can still access the web. Please help.",
            "impact": "One person affected",
        },
    )
    assert ticket.status_code == 201
    second_ticket = client.post(
        "/api/cases",
        json={
            "title": "Password reset confirmation",
            "requester": "Synthetic Requester",
            "body": "A second fictional request for concurrent-safe local IDs.",
            "impact": "One synthetic user",
        },
    )
    assert second_ticket.status_code == 201
    assert second_ticket.json()["id"] != ticket.json()["id"]
    run_response = client.post(
        "/api/workflows", json={"case_id": "SUP-4825", "candidate_count": 1}
    )
    assert run_response.status_code == 201
    run = run_response.json()
    decision = client.post(
        f"/api/workflows/{run['id']}/decision",
        json={"decision": "approve", "expected_version": run["approval_version"]},
    )
    assert decision.status_code == 200

    main.CASES.clear()
    main.RUNS.clear()
    main.CASES.update(store.load_cases())
    main.RUNS.update(store.load_runs())

    assert ticket.json()["id"] in main.CASES
    restored = client.get(f"/api/workflows/latest/{run['case_id']}")
    assert restored.status_code == 200
    assert restored.json()["id"] == run["id"]
    assert restored.json()["status"] == "approved"
    assert restored.json()["ticket_comment_published"] is False
    events_response = client.get(f"/api/workflows/{run['id']}/events")
    assert events_response.status_code == 200
    events = events_response.json()
    assert [event["event_type"] for event in events] == [
        "workflow.started",
        "decision.approved",
    ]
    assert events[0]["to_status"] == "awaiting_human"
    assert events[1]["to_status"] == "approved"
    assert "body" not in str(events).lower()
    assert "draft" not in str(events).lower()
    monkeypatch.setattr(main, "STATE_STORE", None)


def test_jira_monitor_checkpoint_survives_restart(tmp_path, monkeypatch) -> None:
    store = LocalStore(tmp_path / "state.sqlite3")
    monitor_status = {
        "enabled": True,
        "last_poll_at": "2026-11-22T10:06:00+00:00",
        "last_error": "Auto-triage paused for synthetic readiness test.",
        "new_cases_seen": 3,
        "auto_triaged_count": 1,
        "auto_triage_deferred": 2,
        "retry_pending_count": 1,
        "page_cap_reached": False,
        "auto_triage_enabled": True,
    }
    checkpoint = {
        "seen_keys": ["SUP-100", "SUP-101"],
        "pending_attempts": {"SUP-101": 2},
        "local_tags": {"SUP-101": ["studio-triage-retry-pending"]},
        "monitor_baselined": True,
        "monitor_baseline_at": "2026-11-22T10:00:00+00:00",
        "auto_triage_baseline_at": "2026-11-22T10:05:00+00:00",
        "auto_triage_was_enabled": True,
        "monitor_status": monitor_status,
    }
    store.save_monitor_state(checkpoint)

    monkeypatch.setattr(main, "JIRA_SEEN_KEYS", set())
    monkeypatch.setattr(main, "JIRA_PENDING_TRIAGE_ATTEMPTS", {})
    monkeypatch.setattr(main, "JIRA_LOCAL_TAGS", {})
    monkeypatch.setattr(main, "JIRA_MONITOR_BASELINED", False)
    monkeypatch.setattr(main, "JIRA_MONITOR_BASELINE_AT", None)
    monkeypatch.setattr(main, "JIRA_AUTO_TRIAGE_BASELINE_AT", None)
    monkeypatch.setattr(main, "JIRA_AUTO_TRIAGE_WAS_ENABLED", False)

    main._restore_monitor_checkpoint(store.load_monitor_state())

    assert main.JIRA_SEEN_KEYS == {"SUP-100", "SUP-101"}
    assert main.JIRA_PENDING_TRIAGE_ATTEMPTS == {"SUP-101": 2}
    assert main.JIRA_LOCAL_TAGS["SUP-101"] == {"studio-triage-retry-pending"}
    assert main.JIRA_MONITOR_BASELINED is True
    assert main.JIRA_MONITOR_BASELINE_AT.isoformat() == checkpoint["monitor_baseline_at"]
    assert main.JIRA_AUTO_TRIAGE_BASELINE_AT.isoformat() == checkpoint["auto_triage_baseline_at"]
    assert main.JIRA_AUTO_TRIAGE_WAS_ENABLED is True
    assert main.JIRA_MONITOR_STATE == monitor_status


def test_jira_monitor_health_projection_reads_durable_workspace_snapshot_without_mutation(
    tmp_path, monkeypatch
) -> None:
    database = tmp_path / "monitor-health.sqlite3"
    writer = LocalStore(database)
    writer.bind_runner_identity("1" * 32, "2" * 32)
    durable_status = {
        "enabled": True,
        "last_poll_at": "2026-11-27T08:12:00+00:00",
        "last_error": None,
        "new_cases_seen": 4,
        "auto_triaged_count": 2,
        "auto_triage_deferred": 1,
        "retry_pending_count": 3,
        "page_cap_reached": True,
        "auto_triage_enabled": True,
        "ticket_body": "must not be projected",
    }
    monkeypatch.setattr(main, "STATE_STORE", writer)
    monkeypatch.setattr(main, "JIRA_MONITOR_STATE", dict(durable_status))
    main._save_monitor_checkpoint()

    reader = LocalStore(database)
    reader.bind_runner_identity("1" * 32, "2" * 32)
    stale_worker_status = {
        "enabled": False,
        "last_poll_at": None,
        "last_error": "stale worker",
        "new_cases_seen": 0,
        "auto_triaged_count": 0,
        "auto_triage_deferred": 0,
        "retry_pending_count": 0,
        "page_cap_reached": False,
        "auto_triage_enabled": False,
    }
    monkeypatch.setattr(main, "STATE_STORE", reader)
    monkeypatch.setattr(main, "JIRA_MONITOR_STATE", stale_worker_status)

    projection = main._load_jira_monitor_status()

    assert projection == {
        key: value for key, value in durable_status.items() if key != "ticket_body"
    }
    assert main.JIRA_MONITOR_STATE == stale_worker_status


def test_monitor_health_projection_bounds_and_sanitizes_untrusted_checkpoint_values() -> None:
    projection = main._validated_monitor_status(
        {
            "enabled": 1,
            "last_poll_at": "x" * 65,
            "last_error": "safe" * 200,
            "new_cases_seen": -1,
            "auto_triaged_count": True,
            "auto_triage_deferred": 2,
            "retry_pending_count": 3,
            "page_cap_reached": "true",
            "auto_triage_enabled": True,
            "ticket_body": "unapproved field",
        }
    )

    assert projection == {
        "enabled": False,
        "last_poll_at": None,
        "last_error": None,
        "new_cases_seen": 0,
        "auto_triaged_count": 0,
        "auto_triage_deferred": 2,
        "retry_pending_count": 3,
        "page_cap_reached": False,
        "auto_triage_enabled": True,
    }


@pytest.mark.parametrize("private_mode", [False, True])
def test_jira_monitor_disabled_transition_is_saved_without_replacing_checkpoint(
    tmp_path, monkeypatch, private_mode
) -> None:
    store = LocalStore(tmp_path / "monitor-disabled.sqlite3")
    store.save_monitor_state(
        {
            "seen_keys": ["SUP-SAVED"],
            "pending_attempts": {"SUP-SAVED": 1},
            "local_tags": {},
            "monitor_baselined": True,
            "monitor_baseline_at": "2026-11-27T08:00:00+00:00",
            "auto_triage_baseline_at": None,
            "auto_triage_was_enabled": False,
            "monitor_status": {"enabled": True, "last_error": None},
        }
    )
    monkeypatch.setattr(main, "STATE_STORE", store)
    monkeypatch.setattr(main, "JIRA_MONITOR_STATE", {"enabled": True, "last_error": None})
    monkeypatch.setattr(main, "_private_local_mode_enabled", lambda: private_mode)
    for name in (
        "JSM_BASE_URL",
        "JSM_USER_EMAIL",
        "JSM_API_TOKEN",
        "JSM_SERVICE_DESK_ID",
        "JSM_QUEUE_ID",
    ):
        monkeypatch.delenv(name, raising=False)

    asyncio.run(main._poll_jira_once())

    checkpoint = store.load_monitor_state()
    assert checkpoint["seen_keys"] == ["SUP-SAVED"]
    assert checkpoint["pending_attempts"] == {"SUP-SAVED": 1}
    assert checkpoint["monitor_status"]["enabled"] is False
    assert main._load_jira_monitor_status()["enabled"] is False


def test_jira_monitor_refresh_replaces_stale_worker_snapshots(tmp_path, monkeypatch) -> None:
    store = LocalStore(tmp_path / "state.sqlite3")
    persisted_case = demo_cases()[0]
    store.save_case(persisted_case)
    store.save_monitor_state(
        {
            "seen_keys": ["SUP-FROM-STORE"],
            "pending_attempts": {"SUP-FROM-STORE": 1},
            "local_tags": {persisted_case.id: ["studio-triage-retry-pending"]},
            "monitor_baselined": True,
            "monitor_baseline_at": "2026-11-22T10:00:00+00:00",
            "auto_triage_baseline_at": None,
            "auto_triage_was_enabled": False,
        }
    )

    stale_case = demo_cases()[1].model_copy(update={"id": "STALE-WORKER-CASE"})
    monkeypatch.setattr(main, "CASES", {stale_case.id: stale_case})
    monkeypatch.setattr(main, "JIRA_SEEN_KEYS", {"SUP-FROM-OLD-WORKER"})
    monkeypatch.setattr(main, "JIRA_PENDING_TRIAGE_ATTEMPTS", {"STALE-WORKER-CASE": 3})
    monkeypatch.setattr(
        main, "JIRA_LOCAL_TAGS", {"STALE-WORKER-CASE": {"studio-triage-stale"}}
    )

    main._refresh_jira_monitor_snapshot(store)

    assert stale_case.id not in main.CASES
    assert persisted_case.id in main.CASES
    assert main.JIRA_SEEN_KEYS == {"SUP-FROM-STORE"}
    assert main.JIRA_PENDING_TRIAGE_ATTEMPTS == {"SUP-FROM-STORE": 1}
    assert main.JIRA_LOCAL_TAGS[persisted_case.id] == {"studio-triage-retry-pending"}
    assert "STALE-WORKER-CASE" not in main.JIRA_LOCAL_TAGS


def test_bad_jira_monitor_checkpoint_defaults_to_empty_state(tmp_path) -> None:
    store = LocalStore(tmp_path / "state.sqlite3")
    with store._connect() as connection:
        connection.execute(
            "INSERT INTO monitor_state(workspace_id,id,payload) VALUES (?, 'jira', '[]')",
            (store.workspace_id,),
        )
        connection.commit()
    assert store.load_monitor_state() == {}


def test_run_audit_events_survive_reopen_in_stable_order_without_content(tmp_path) -> None:
    database = tmp_path / "state.sqlite3"
    store = LocalStore(database)
    run_id = uuid4().hex
    first = store.append_run_event(
        run_id,
        "SUP-4821",
        "workflow.started",
        {"to_status": "awaiting_human", "score": 9.1},
    )
    second = store.append_run_event(
        run_id,
        "SUP-4821",
        "decision.approved",
        {"from_status": "awaiting_human", "to_status": "approved", "decision_version": 0},
    )

    reopened = LocalStore(database)
    events = reopened.list_run_events(run_id)

    assert [event["event_id"] for event in events] == [first["event_id"], second["event_id"]]
    assert [event["sequence"] for event in events] == sorted(
        [event["sequence"] for event in events]
    )
    assert events[0]["sequence"] < events[1]["sequence"]
    assert all(datetime.fromisoformat(event["occurred_at"]).tzinfo for event in events)
    assert events[1]["to_status"] == "approved"
    assert "draft" not in events[0]
    with reopened._connect() as connection:
        persisted = connection.execute(
            "SELECT * FROM run_events WHERE run_id = ? ORDER BY sequence", (run_id,)
        ).fetchall()
    serialized_rows = repr([tuple(row) for row in persisted])
    assert "Synthetic draft content" not in serialized_rows
    assert "api_key" not in serialized_rows.lower()


def test_run_audit_persists_pseudonymous_actor_and_role(tmp_path) -> None:
    store = LocalStore(tmp_path / "state.sqlite3")
    actor_id = "a" * 64
    event = store.append_run_event(
        uuid4().hex,
        "SUP-4821",
        "decision.approved",
        {"actor_id": actor_id, "actor_role": "Approver"},
    )
    assert event["actor_id"] == actor_id
    assert event["actor_role"] == "Approver"


def test_run_audit_schema_migrates_existing_database(tmp_path) -> None:
    database = tmp_path / "legacy-state.sqlite3"
    with sqlite3.connect(database) as connection:
        connection.execute(
            """CREATE TABLE run_events (
                sequence INTEGER PRIMARY KEY AUTOINCREMENT,
                event_id TEXT NOT NULL UNIQUE,
                run_id TEXT NOT NULL,
                case_id TEXT NOT NULL,
                event_type TEXT NOT NULL,
                occurred_at TEXT NOT NULL,
                from_status TEXT,
                to_status TEXT,
                decision_version INTEGER,
                score REAL,
                outcome TEXT
            )"""
        )
    LocalStore(database)
    with sqlite3.connect(database) as connection:
        columns = {row[1] for row in connection.execute("PRAGMA table_info(run_events)")}
    assert {"actor_id", "actor_role"} <= columns


@pytest.mark.parametrize(
    "metadata",
    [
        {"draft": "private ticket reply"},
        {"body": "private ticket body"},
        {"api_key": "secret"},
        {"token": "secret"},
        {"score": "high"},
        {"actor_id": "person@example.com"},
        {"actor_role": "SuperAdmin"},
    ],
)
def test_run_audit_rejects_content_and_secret_shaped_metadata(tmp_path, metadata) -> None:
    store = LocalStore(tmp_path / "state.sqlite3")

    with pytest.raises(ValueError):
        store.append_run_event(uuid4().hex, "SUP-4821", "workflow.started", metadata)


def test_run_audit_rejects_unknown_event_type_and_unsafe_identifiers(tmp_path) -> None:
    store = LocalStore(tmp_path / "state.sqlite3")
    with pytest.raises(ValueError):
        store.append_run_event(uuid4().hex, "SUP-4821", "custom.secret", {})
    with pytest.raises(ValueError):
        store.append_run_event("secret run identifier", "SUP-4821", "workflow.started", {})
    with pytest.raises(ValueError):
        store.append_run_event(uuid4().hex, "customer body with spaces", "workflow.started", {})


def test_save_run_can_atomically_append_a_metadata_event(tmp_path) -> None:
    store = LocalStore(tmp_path / "state.sqlite3")
    run = _minimal_run()

    store.save_run(
        run,
        audit_event=(
            run.id,
            run.case_id,
            "workflow.started",
            {"to_status": "awaiting_human", "score": run.score},
        ),
    )

    assert store.load_runs()[run.id].id == run.id
    assert store.list_run_events(run.id)[0]["event_type"] == "workflow.started"


def test_save_run_rolls_back_run_when_optional_event_insert_fails(tmp_path, monkeypatch) -> None:
    store = LocalStore(tmp_path / "state.sqlite3")
    run = _minimal_run()

    def fail_insert(*_args, **_kwargs):
        raise RuntimeError("simulated audit write failure")

    monkeypatch.setattr(store, "_insert_run_event", fail_insert)
    with pytest.raises(RuntimeError, match="simulated audit write failure"):
        store.save_run(
            run,
            audit_event=(run.id, run.case_id, "workflow.started", {}),
        )

    assert run.id not in store.load_runs()
    assert store.list_run_events(run.id) == []
    assert store.run_event_outbox_counts() == {"pending": 0, "leased": 0, "delivered": 0, "paused": 0}


def test_run_event_outbox_is_transactional_and_owner_fenced(tmp_path) -> None:
    store = LocalStore(tmp_path / "state.sqlite3")
    run = _minimal_run()
    store.save_run(
        run,
        audit_event=(run.id, run.case_id, "workflow.started", {"to_status": "awaiting_human"}),
    )
    now = datetime.now(UTC) + timedelta(seconds=1)

    events = store.claim_run_event_outbox(lease_owner="dispatcher-a", now=now)
    assert len(events) == 1
    event = events[0]
    event_id = event["event_id"]
    assert event["event_type"] == "workflow.started"
    assert event["attempts"] == 1
    assert "draft" not in event
    assert store.run_event_outbox_counts() == {"pending": 0, "leased": 1, "delivered": 0, "paused": 0}
    assert not store.acknowledge_run_event_outbox(event_id, "0" * 32, now + timedelta(seconds=1))
    assert store.acknowledge_run_event_outbox(
        event_id, event["lease_token"], now + timedelta(seconds=1)
    )
    assert not store.acknowledge_run_event_outbox(
        event_id, event["lease_token"], now + timedelta(seconds=2)
    )
    assert store.run_event_outbox_counts() == {"pending": 0, "leased": 0, "delivered": 1, "paused": 0}


def test_run_event_outbox_pauses_auth_denied_events_until_operator_resume(tmp_path) -> None:
    store = LocalStore(tmp_path / "state.sqlite3")
    run = _minimal_run()
    event = store.append_run_event(
        run.id, run.case_id, "workflow.started", {"to_status": "awaiting_human"}
    )
    now = datetime.now(UTC) + timedelta(seconds=1)
    claim = store.claim_run_event_outbox(lease_owner="dispatcher-a", now=now)[0]

    assert store.release_run_event_outbox(
        str(event["event_id"]),
        str(claim["lease_token"]),
        now=now,
        available_at=now + timedelta(days=30),
        error_code="authorization_denied",
        pause_authorization=True,
    )
    assert store.run_event_outbox_counts() == {
        "pending": 0, "leased": 0, "delivered": 0, "paused": 1,
    }
    restarted_store = LocalStore(tmp_path / "state.sqlite3")
    assert restarted_store.run_event_outbox_counts() == {
        "pending": 0, "leased": 0, "delivered": 0, "paused": 1,
    }
    assert restarted_store.claim_run_event_outbox(
        lease_owner="dispatcher-b", now=now + timedelta(days=31)
    ) == []

    assert restarted_store.resume_authorization_blocked_run_event_outbox(now + timedelta(days=31)) == 1
    resumed = restarted_store.claim_run_event_outbox(
        lease_owner="dispatcher-b", now=now + timedelta(days=31)
    )
    assert len(resumed) == 1
    assert resumed[0]["event_id"] == event["event_id"]
    assert restarted_store.run_event_outbox_counts() == {
        "pending": 0, "leased": 1, "delivered": 0, "paused": 0,
    }


def test_run_event_outbox_reclaims_expired_lease_and_releases_for_retry(tmp_path) -> None:
    store = LocalStore(tmp_path / "state.sqlite3")
    run = _minimal_run()
    event = store.append_run_event(run.id, run.case_id, "decision.approved", {"to_status": "approved"})
    event_id = event["event_id"]
    now = datetime.now(UTC) + timedelta(seconds=1)

    first = store.claim_run_event_outbox(
        lease_owner="worker-old", now=now, lease_seconds=1
    )[0]
    assert first["attempts"] == 1
    reclaimed = store.claim_run_event_outbox(
        lease_owner="worker-old", now=now + timedelta(seconds=2)
    )[0]
    assert reclaimed["attempts"] == 2
    assert first["lease_token"] != reclaimed["lease_token"]
    assert not store.acknowledge_run_event_outbox(
        event_id, first["lease_token"], now + timedelta(seconds=2)
    )
    retry_at = now + timedelta(seconds=8)
    assert store.release_run_event_outbox(
        event_id,
        reclaimed["lease_token"],
        now=now + timedelta(seconds=3),
        available_at=retry_at,
        error_code="transport_unavailable",
    )
    assert store.claim_run_event_outbox(
        lease_owner="worker-next", now=now + timedelta(seconds=7)
    ) == []
    retried = store.claim_run_event_outbox(
        lease_owner="worker-next", now=retry_at
    )[0]
    assert retried["attempts"] == 3


def test_run_event_outbox_rejects_sensitive_error_codes_and_expired_release(tmp_path) -> None:
    store = LocalStore(tmp_path / "state.sqlite3")
    event = store.append_run_event(uuid4().hex, "SUP-4821", "workflow.started", {})
    event_id = event["event_id"]
    now = datetime.now(UTC) + timedelta(seconds=1)
    first_claim = store.claim_run_event_outbox(
        lease_owner="worker-a", now=now, lease_seconds=1
    )[0]

    with pytest.raises(ValueError, match="non-sensitive"):
        store.release_run_event_outbox(
            event_id, first_claim["lease_token"], now=now,
            available_at=now + timedelta(seconds=2), error_code="ticket body: secret",
        )
    assert not store.release_run_event_outbox(
        event_id,
        first_claim["lease_token"],
        now=now + timedelta(seconds=2),
        available_at=now + timedelta(seconds=3),
        error_code="timeout",
    )


def test_local_store_readiness_probe_checks_database_connection(tmp_path, monkeypatch) -> None:
    import sqlite3

    store = LocalStore(tmp_path / "ready.sqlite3")
    store.check_ready()

    def unavailable():
        raise sqlite3.OperationalError("storage unavailable")

    monkeypatch.setattr(store, "_connect", unavailable)
    with pytest.raises(sqlite3.OperationalError, match="storage unavailable"):
        store.check_ready()


def test_sqlite_implementation_satisfies_workflow_state_store_contract(tmp_path) -> None:
    store = LocalStore(tmp_path / "state.sqlite3")

    assert isinstance(store, WorkflowStateStore)
