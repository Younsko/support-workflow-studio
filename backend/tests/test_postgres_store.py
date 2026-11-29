from __future__ import annotations

import os
from concurrent.futures import ThreadPoolExecutor
from contextlib import contextmanager
from datetime import UTC, datetime, timedelta

import pytest
from app.fixtures import demo_cases
from app.postgres_store import PostgresStore
from app.schemas import WorkflowResult
from app.store import (
    LOCAL_WORKSPACE_ID,
    WorkspaceModelCallQuotaExceeded,
    configured_store,
)


@pytest.fixture
def store() -> PostgresStore:
    dsn = os.getenv("POSTGRES_TEST_URL", "").strip()
    if not dsn:
        pytest.skip("Postgres integration tests require POSTGRES_TEST_URL.")
    pytest.importorskip("psycopg")
    value = PostgresStore(dsn)
    with value._connect() as connection:
        connection.execute(
            """TRUNCATE TABLE cases, runs, published_run_claims,
                workflow_execution_steps, private_run_checkpoints, ticket_reply_claims,
                run_event_outbox, run_events,
                monitor_state, runner_identity, runner_bindings, auto_triage_claims,
                monitor_cycle_claims, setup_validation_checks, setup_model_validation_drafts,
                workspace_model_usage,
                content_retention_policies, content_retention_policy_events,
                workspace_scope_adoptions RESTART IDENTITY CASCADE"""
        )
    return value


def test_postgres_setup_validation_proofs_are_workspace_scoped(store: PostgresStore) -> None:
    checked_at = datetime.now(UTC)
    fingerprint = "c" * 64
    store.save_setup_validation("confluence", fingerprint, checked_at)

    assert store.load_setup_validation("confluence") == {
        "fingerprint": fingerprint,
        "checked_at": checked_at,
    }
    store.clear_setup_validation("confluence")
    assert store.load_setup_validation("confluence") is None


def test_postgres_unsaved_model_validation_proof_is_workspace_scoped(store: PostgresStore) -> None:
    store.workspace_id = "a" * 32
    other_workspace = PostgresStore(store.dsn)
    other_workspace.workspace_id = "b" * 32
    checked_at = datetime.now(UTC)
    fingerprint = "e" * 64

    store.save_model_draft_validation(fingerprint, checked_at)

    assert store.load_model_draft_validation() == {
        "fingerprint": fingerprint,
        "checked_at": checked_at,
    }
    assert other_workspace.load_model_draft_validation() is None
    store.clear_model_draft_validation()
    assert store.load_model_draft_validation() is None


def test_postgres_workspace_daily_model_call_quota_is_atomic(store: PostgresStore) -> None:
    now = datetime.now(UTC)
    assert store.reserve_workspace_model_calls(count=2, limit=2, now=now) == 2
    assert store.workspace_model_calls_today(now) == 2
    with pytest.raises(WorkspaceModelCallQuotaExceeded):
        store.reserve_workspace_model_calls(count=1, limit=2, now=now)


def test_postgres_daily_model_call_quota_never_overshoots_under_worker_contention(
    store: PostgresStore,
) -> None:
    now = datetime.now(UTC)

    def reserve(_: int) -> bool:
        try:
            store.reserve_workspace_model_calls(count=1, limit=5, now=now)
            return True
        except WorkspaceModelCallQuotaExceeded:
            return False

    with ThreadPoolExecutor(max_workers=16) as pool:
        accepted = list(pool.map(reserve, range(16)))

    assert sum(accepted) == 5
    assert store.workspace_model_calls_today(now) == 5


def _run(run_id: str, case_id: str) -> WorkflowResult:
    return WorkflowResult(
        id=run_id,
        case_id=case_id,
        status="awaiting_human",
        provider_mode="demo",
        model_name="Synthetic demo",
        started_at=datetime.now(UTC).isoformat(),
        elapsed_ms=12,
        score=9.2,
        rounds=1,
        candidate_count=1,
        category="Connectivity",
        urgency="normal",
        confidence=0.9,
        evidence=[],
        plan=["Verify the reported behavior with the approved guide."],
        draft="A reviewed synthetic reply.",
        reviewer_findings=[],
        stages=[],
    )


def _claim(store: PostgresStore, *, now: datetime, owner: str = "worker-one") -> dict[str, object]:
    return store.claim_published_run(
        idempotency_key="request-001",
        proposed_run_id="RUN-00112233",
        case_id="JSM-123",
        workflow_id="support-intake",
        workflow_version=2,
        workflow_content_hash="a" * 64,
        request_fingerprint="b" * 64,
        lease_owner=owner,
        now=now,
        lease_seconds=10,
    )


def _expire_published_run_lease(store: PostgresStore, idempotency_key: str) -> None:
    """Expire a claim using database time so tests do not rely on worker clocks."""
    with store._connect() as connection:
        connection.execute(
            "UPDATE published_run_claims "
            "SET lease_until=clock_timestamp() - INTERVAL '1 second' "
            "WHERE workspace_id=%s AND idempotency_key=%s",
            (store.workspace_id, idempotency_key),
        )


def _expire_auto_triage_lease(store: PostgresStore, case_id: str) -> None:
    with store._connect() as connection:
        connection.execute(
            "UPDATE auto_triage_claims "
            "SET lease_until=clock_timestamp() - INTERVAL '1 second' "
            "WHERE workspace_id=%s AND case_id=%s",
            (store.workspace_id, case_id),
        )


def _expire_model_review_lease(store: PostgresStore, run_id: str) -> None:
    with store._connect() as connection:
        connection.execute(
            "UPDATE model_review_claims "
            "SET lease_until=clock_timestamp() - INTERVAL '1 second' "
            "WHERE workspace_id=%s AND run_id=%s",
            (store.workspace_id, run_id),
        )


def _make_jira_monitor_poll_due(store: PostgresStore) -> None:
    with store._connect() as connection:
        connection.execute(
            "UPDATE monitor_cycle_claims "
            "SET next_poll_at=clock_timestamp() - INTERVAL '1 second' "
            "WHERE workspace_id=%s AND id='jira-queue'",
            (store.workspace_id,),
        )


def _make_outbox_event_due(store: PostgresStore, event_id: str) -> None:
    with store._connect() as connection:
        connection.execute(
            "UPDATE run_event_outbox "
            "SET available_at=clock_timestamp() - INTERVAL '1 second' "
            "WHERE workspace_id=%s AND event_id=%s",
            (store.workspace_id, event_id),
        )


def test_postgres_schema_is_repeatable_and_cases_runs_survive_reopen(store: PostgresStore) -> None:
    case = demo_cases()[0]
    run = _run("RUN-CASE1234", case.id)
    store.save_case(case)
    store.save_run(run)

    reopened = PostgresStore(store.dsn)

    assert reopened.check_ready() is None
    assert reopened.load_cases()[case.id] == case
    assert reopened.load_runs()[run.id] == run
    with reopened._connect() as connection:
        versions = connection.execute(
            "SELECT version FROM support_schema_migrations ORDER BY version"
        ).fetchall()
    assert [row["version"] for row in versions] == [1, 2, 3, 4, 5, 6, 7]


def test_postgres_retention_metadata_is_indexed_and_preserves_pending_approval(
    store: PostgresStore,
) -> None:
    case = demo_cases()[0].model_copy(
        update={
            "source_created_at": datetime(2026, 11, 26, 6, 30, tzinfo=UTC),
            "source_updated_at": datetime(2026, 11, 26, 6, 45, tzinfo=UTC),
            "closed_at": datetime(2026, 11, 26, 7, 0, tzinfo=UTC),
        }
    )
    pending = _run("RUN-PG-PENDING-RETENTION", case.id)
    rejected = _run("RUN-PG-REJECTED-RETENTION", case.id)
    rejected.status = "rejected"
    store.save_case(case)
    store.save_run(pending)
    store.save_run(rejected)

    with store._connect() as connection:
        case_row = connection.execute(
            "SELECT source_created_at,source_updated_at,closed_at FROM cases WHERE workspace_id=%s AND id=%s",
            (store.workspace_id, case.id),
        ).fetchone()
        pending_row = connection.execute(
            "SELECT started_at,terminal_at FROM runs WHERE workspace_id=%s AND id=%s",
            (store.workspace_id, pending.id),
        ).fetchone()
        rejected_row = connection.execute(
            "SELECT terminal_at FROM runs WHERE workspace_id=%s AND id=%s",
            (store.workspace_id, rejected.id),
        ).fetchone()
        indexes = {
            row["indexname"]
            for row in connection.execute(
                "SELECT indexname FROM pg_indexes WHERE schemaname=current_schema()"
            ).fetchall()
        }

    assert case_row["source_created_at"] == case.source_created_at
    assert case_row["source_updated_at"] == case.source_updated_at
    assert case_row["closed_at"] == case.closed_at
    assert pending_row["started_at"] is not None
    assert pending_row["terminal_at"] is None
    assert rejected_row["terminal_at"] is not None
    assert {"cases_retention_closed", "cases_retention_created", "runs_retention_terminal"} <= indexes


def test_postgres_retention_preview_is_aggregate_only_and_workspace_scoped(
    store: PostgresStore,
) -> None:
    store.bind_runner_identity("5" * 32, "6" * 32)
    now = datetime.now(UTC)
    old = now - timedelta(days=120)
    base_case = demo_cases()[0]

    def save_case(case_id: str, closed_at: datetime | None) -> None:
        store.save_case(
            base_case.model_copy(
                update={
                    "id": case_id,
                    "title": "PRIVATE POSTGRES PREVIEW TITLE",
                    "body": "PRIVATE POSTGRES PREVIEW BODY",
                    "closed_at": closed_at,
                }
            )
        )

    save_case("CASE-PG-ELIGIBLE", old)
    save_case("CASE-PG-UNKNOWN", None)
    save_case("CASE-PG-PENDING", old)
    save_case("CASE-PG-ACTIVE", old)
    save_case("CASE-PG-AUDIT", old)
    save_case("CASE-PG-OLD-RUN", old)

    pending = _run("RUN-PG-PENDING-PREVIEW", "CASE-PG-PENDING")
    store.save_run(pending)
    old_rejection = _run("RUN-PG-REJECTED-PREVIEW", "CASE-PG-OLD-RUN")
    old_rejection.status = "rejected"
    store.save_run(old_rejection)
    old_rejection.terminal_at = old
    with store._connect() as connection:
        connection.execute(
            "UPDATE runs SET terminal_at=%s,payload=%s WHERE workspace_id=%s AND id=%s",
            (old, store._jsonb(old_rejection.model_dump(mode="json")), store.workspace_id, old_rejection.id),
        )
    store.claim_auto_triage(
        case_id="CASE-PG-ACTIVE", lease_owner="worker-pg-preview", now=now
    )
    store.append_run_event("RUN-PG-AUDIT-PREVIEW", "CASE-PG-AUDIT", "workflow.started", {})

    preview = store.preview_content_retention(90, now)

    assert preview["tickets"]["eligible"] == 2
    assert preview["tickets"]["protected"] == 3
    assert preview["tickets"]["unclassifiable"] == 1
    assert preview["runs"]["eligible"] == 1
    assert preview["runs"]["protected"] == 1
    assert preview["runs"]["unclassifiable"] == 0
    assert "PRIVATE POSTGRES PREVIEW TITLE" not in repr(preview)
    assert "PRIVATE POSTGRES PREVIEW BODY" not in repr(preview)
    other_workspace = PostgresStore(store.dsn)
    other_workspace.bind_runner_identity("8" * 32, "9" * 32)
    other_preview = other_workspace.preview_content_retention(90, now)
    assert other_preview["tickets"]["eligible"] == 0
    assert other_preview["runs"]["eligible"] == 0


def test_postgres_retention_metadata_report_is_workspace_scoped_and_content_free(
    store: PostgresStore,
) -> None:
    store.bind_runner_identity("5" * 32, "6" * 32)
    base = demo_cases()[0]
    store.save_case(base.model_copy(update={
        "id": "CASE-PG-METADATA-PRIVATE",
        "title": "PRIVATE POSTGRES MIGRATION TITLE",
        "body": "PRIVATE POSTGRES MIGRATION BODY",
        "source_created_at": datetime.now(UTC),
        "source_updated_at": None,
        "closed_at": None,
    }))
    store.save_run(_run("RUN-PG-METADATA-PRIVATE", "CASE-PG-METADATA-PRIVATE"))

    report = store.retention_metadata_report()
    other_workspace = PostgresStore(store.dsn)
    other_workspace.bind_runner_identity("8" * 32, "9" * 32)
    isolated_report = other_workspace.retention_metadata_report()

    assert report["tickets"]["total"] == 1
    assert report["tickets"]["source_created_at_present"] == 1
    assert report["tickets"]["source_updated_at_missing"] == 1
    assert report["tickets"]["closed_at_missing"] == 1
    assert report["runs"]["total"] == 1
    assert isolated_report["tickets"]["total"] == 0
    assert isolated_report["runs"]["total"] == 0
    assert "CASE-PG-METADATA-PRIVATE" not in repr(report)
    assert "PRIVATE POSTGRES MIGRATION TITLE" not in repr(report)
    assert "PRIVATE POSTGRES MIGRATION BODY" not in repr(report)


def test_postgres_content_retention_policy_is_disabled_versioned_and_workspace_scoped(
    store: PostgresStore,
) -> None:
    other = PostgresStore(store.dsn)
    other.workspace_id = "workspace-other"
    assert store.load_content_retention_policy()["version"] == 0
    saved = store.save_content_retention_policy(
        retention_days=90,
        expected_version=0,
        updated_at=datetime.now(UTC),
        updated_by="b" * 64,
    )
    assert saved["enabled"] is False
    assert saved["enforcement"] == "preview_only"
    assert saved["retention_days"] == 90
    assert saved["version"] == 1
    assert other.load_content_retention_policy()["retention_days"] is None
    assert store.load_content_retention_policy_events()[0]["retention_days"] == 90
    assert other.load_content_retention_policy_events() == []


def test_postgres_model_review_claim_commits_usage_and_audit_event(store: PostgresStore) -> None:
    run = _run("RUN-MODEL-REVIEW", "CASE-MODEL-REVIEW")
    store.save_run(run)
    now = datetime.now(UTC)
    assert store.claim_model_review(
        run_id=run.id,
        expected_approval_version=run.approval_version,
        reserved_calls=4,
        max_calls=4,
        lease_owner="worker-review",
        now=now,
    )
    assert store.reconcile_model_review_claim(
        run.id, now + timedelta(days=365)
    )[0] == "active"
    concurrent_approval = run.model_copy(deep=True)
    concurrent_approval.status = "approved"
    assert not store.save_run(
        concurrent_approval,
        expected_status="awaiting_human",
        expected_approval_version=run.approval_version,
    )
    edited = store.load_run(run.id)
    assert edited is not None
    edited.approval_version += 1
    edited.model_calls = 4
    edited.draft = "A reviewed synthetic edit."

    assert store.save_run(
        edited,
        expected_status="awaiting_human",
        expected_approval_version=run.approval_version,
        audit_event=(run.id, run.case_id, "draft.edited", {
            "from_status": "awaiting_human",
            "to_status": "awaiting_human",
            "decision_version": edited.approval_version,
            "model_calls_delta": 4,
        }),
        model_review_claim=("worker-review", 4),
    )

    assert store.load_run(run.id).model_calls == 4
    assert store.list_run_events(run.id)[0]["model_calls_delta"] == 4
    assert store.reconcile_model_review_claim(run.id, now)[0] == "none"


def test_postgres_model_review_expiry_uses_database_clock(store: PostgresStore) -> None:
    run = _run("RUN-MODEL-CLOCK", "CASE-MODEL-CLOCK")
    store.save_run(run)
    now = datetime.now(UTC)
    assert store.claim_model_review(
        run_id=run.id,
        expected_approval_version=run.approval_version,
        reserved_calls=2,
        max_calls=4,
        lease_owner="worker-clock",
        now=now - timedelta(days=365),
    )
    _expire_model_review_lease(store, run.id)

    state, reconciled = store.reconcile_model_review_claim(
        run.id, now - timedelta(days=365)
    )

    assert state == "expired"
    assert reconciled is not None and reconciled.model_calls == 2


def test_postgres_compare_and_save_accepts_only_one_concurrent_decision(
    store: PostgresStore,
) -> None:
    original = _run("RUN-PG-CAS123", "JSM-PG-CAS")
    store.save_run(original)
    approved = original.model_copy(deep=True)
    approved.status = "approved"
    rejected = original.model_copy(deep=True)
    rejected.status = "rejected"

    def decide(candidate: WorkflowResult) -> bool:
        return store.save_run(
            candidate,
            expected_status="awaiting_human",
            expected_approval_version=original.approval_version,
        )

    with ThreadPoolExecutor(max_workers=2) as executor:
        outcomes = list(executor.map(decide, (approved, rejected)))

    assert sorted(outcomes) == [False, True]
    assert store.load_run(original.id).status in {"approved", "rejected"}


def test_postgres_store_allows_multiple_workspace_bindings(
    store: PostgresStore,
) -> None:
    workspace_id = "9" * 32
    runner_id = "a" * 32
    store.bind_runner_identity(workspace_id, runner_id)
    PostgresStore(store.dsn).bind_runner_identity(workspace_id, runner_id)
    second_identity = PostgresStore(store.dsn)
    second_identity.bind_runner_identity("b" * 32, "c" * 32)

    assert store.workspace_id == workspace_id
    assert second_identity.workspace_id == "b" * 32


def test_postgres_app_startup_loads_only_the_bound_workspace_data(
    store: PostgresStore, monkeypatch: pytest.MonkeyPatch
) -> None:
    from app import main
    from fastapi.testclient import TestClient

    owner_workspace_id = "9" * 32
    owner_runner_id = "a" * 32
    other_workspace_id = "b" * 32
    other_runner_id = "c" * 32
    owner_case = demo_cases()[0]
    other_case = owner_case.model_copy(update={"title": "Workspace two synthetic request"})
    owner_store = PostgresStore(store.dsn)
    owner_store.bind_runner_identity(owner_workspace_id, owner_runner_id)
    owner_store.save_case(owner_case)
    other_store = PostgresStore(store.dsn)
    other_store.bind_runner_identity(other_workspace_id, other_runner_id)
    other_store.save_case(other_case)

    class ScopedRegistryStub:
        def bind_runner_identity(self, _workspace_id: str, _runner_id: str) -> None:
            return None

    monkeypatch.setenv("SUPPORT_RUNNER_AUTH_ENABLED", "false")
    monkeypatch.setattr(main, "configured_store", lambda: PostgresStore(store.dsn))
    monkeypatch.setattr(main, "configured_workflow_registry", lambda: ScopedRegistryStub())
    monkeypatch.setattr(main, "STATE_STORE", None)
    monkeypatch.setattr(main, "CASES", {})
    monkeypatch.setattr(main, "RUNS", {})

    monkeypatch.setenv("SUPPORT_WORKSPACE_ID", owner_workspace_id)
    monkeypatch.setenv("SUPPORT_RUNNER_ID", owner_runner_id)
    with TestClient(main.app):
        assert main.CASES[owner_case.id] == owner_case
        assert len(main.CASES) == 1

    monkeypatch.setattr(main, "CASES", {})
    monkeypatch.setattr(main, "RUNS", {})
    monkeypatch.setenv("SUPPORT_WORKSPACE_ID", other_workspace_id)
    monkeypatch.setenv("SUPPORT_RUNNER_ID", other_runner_id)
    with TestClient(main.app):
        assert main.CASES[other_case.id] == other_case
        assert len(main.CASES) == 1

    assert owner_store.load_case(owner_case.id) == owner_case
    assert other_store.load_case(owner_case.id) == other_case


def test_postgres_runtime_rows_are_scoped_across_shared_workspace_database(
    store: PostgresStore,
) -> None:
    workspace_one = PostgresStore(store.dsn)
    workspace_two = PostgresStore(store.dsn)
    workspace_one.bind_runner_identity("1" * 32, "a" * 32)
    workspace_two.bind_runner_identity("2" * 32, "b" * 32)
    case_one = demo_cases()[0]
    case_two = case_one.model_copy(update={"title": "Another workspace's case"})
    workspace_one.save_case(case_one)
    workspace_two.save_case(case_two)
    assert workspace_one.load_case(case_one.id) == case_one
    assert workspace_two.load_case(case_one.id) == case_two
    assert len(workspace_one.load_cases()) == len(workspace_two.load_cases()) == 1

    run_one = _run("RUN-SHARED-001", case_one.id)
    run_two = run_one.model_copy(update={"draft": "A draft in another workspace."})
    workspace_one.save_run(run_one)
    workspace_two.save_run(run_two)
    assert workspace_one.load_run(run_one.id) == run_one
    assert workspace_two.load_run(run_one.id) == run_two
    assert workspace_one.claim_model_review(
        run_id=run_one.id,
        expected_approval_version=run_one.approval_version,
        reserved_calls=1,
        max_calls=4,
        lease_owner="review-owner-1",
        now=datetime.now(UTC),
    )
    assert workspace_two.claim_model_review(
        run_id=run_two.id,
        expected_approval_version=run_two.approval_version,
        reserved_calls=1,
        max_calls=4,
        lease_owner="review-owner-2",
        now=datetime.now(UTC),
    )

    common_claim = {
        "idempotency_key": "same-idempotency-key",
        "proposed_run_id": "RUN-CLAIM-SAME",
        "case_id": case_one.id,
        "workflow_id": "support-intake",
        "workflow_version": 1,
        "workflow_content_hash": "a" * 64,
        "request_fingerprint": "b" * 64,
        "lease_owner": "claim-owner",
        "now": datetime.now(UTC),
    }
    assert workspace_one.claim_published_run(**common_claim)["state"] == "acquired"
    assert workspace_two.claim_published_run(**common_claim)["state"] == "acquired"

    for scoped_store in (workspace_one, workspace_two):
        scoped_store.record_execution_step(
            run_id="RUN-SHARED-001",
            attempt=1,
            ordinal=0,
            stage_id="intake",
            status="complete",
            elapsed_ms=1,
        )
        scoped_store.append_run_event(
            "RUN-SHARED-001", case_one.id, "workflow.started"
        )
        scoped_store.save_monitor_state({"workspace": scoped_store.workspace_id})
        assert scoped_store.claim_ticket_reply(
            run_id="RUN-SHARED-001",
            case_id=case_one.id,
            request_fingerprint="c" * 64,
            now=datetime.now(UTC),
        )["state"] == "acquired"

    assert len(workspace_one.list_execution_steps("RUN-SHARED-001")) == 1
    assert len(workspace_two.list_execution_steps("RUN-SHARED-001")) == 1
    event_one = workspace_one.list_run_events("RUN-SHARED-001")[0]
    event_two = workspace_two.list_run_events("RUN-SHARED-001")[0]
    assert event_one["event_id"] != event_two["event_id"]
    assert workspace_one.load_monitor_state() == {"workspace": workspace_one.workspace_id}
    assert workspace_two.load_monitor_state() == {"workspace": workspace_two.workspace_id}

    outbox_one = workspace_one.claim_run_event_outbox(
        lease_owner="dispatcher-one", now=datetime.now(UTC)
    )[0]
    outbox_two = workspace_two.claim_run_event_outbox(
        lease_owner="dispatcher-two", now=datetime.now(UTC)
    )[0]
    assert not workspace_two.acknowledge_run_event_outbox(
        outbox_one["event_id"], outbox_one["lease_token"], datetime.now(UTC)
    )
    assert workspace_one.acknowledge_run_event_outbox(
        outbox_one["event_id"], outbox_one["lease_token"], datetime.now(UTC)
    )
    assert workspace_two.acknowledge_run_event_outbox(
        outbox_two["event_id"], outbox_two["lease_token"], datetime.now(UTC)
    )


def test_postgres_auto_triage_claims_are_atomic_expiring_and_workspace_scoped(
    store: PostgresStore,
) -> None:
    with store._connect() as connection:
        assert connection.execute(
            "SELECT 1 FROM support_schema_migrations WHERE version=5"
        ).fetchone() is not None
    first = store
    second = PostgresStore(store.dsn)
    other_workspace = PostgresStore(store.dsn)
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
    assert first.claim_auto_triage(
        case_id="JSM-CLAIM-1",
        lease_owner="clock-ahead",
        now=now + timedelta(days=365),
        lease_seconds=5,
    )["state"] == "in_progress"
    with first._connect() as connection:
        active = connection.execute(
            "SELECT lease_owner FROM auto_triage_claims WHERE workspace_id=%s AND case_id=%s",
            (first.workspace_id, "JSM-CLAIM-1"),
        ).fetchone()
    assert active is not None
    original_owner = str(active["lease_owner"])

    _expire_auto_triage_lease(first, "JSM-CLAIM-1")
    expired = now - timedelta(days=365)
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


def test_postgres_auto_triage_renewal_and_run_commit_are_owner_fenced(
    store: PostgresStore,
) -> None:
    first = store
    second = PostgresStore(store.dsn)
    now = datetime.now(UTC)
    assert first.claim_auto_triage(
        case_id="JSM-RENEW-1", lease_owner="worker-old", now=now, lease_seconds=5
    )["state"] == "acquired"
    assert first.renew_auto_triage(
        case_id="JSM-RENEW-1",
        lease_owner="worker-old",
        now=now + timedelta(seconds=3),
        lease_seconds=20,
    )
    assert second.claim_auto_triage(
        case_id="JSM-RENEW-1", lease_owner="worker-new", now=now + timedelta(seconds=6)
    )["state"] == "in_progress"

    _expire_auto_triage_lease(first, "JSM-RENEW-1")
    assert not first.release_auto_triage(
        case_id="JSM-RENEW-1", lease_owner="worker-old", now=now, completed=True
    )
    assert second.claim_auto_triage(
        case_id="JSM-RENEW-1", lease_owner="worker-new", now=now - timedelta(days=365)
    )["state"] == "acquired"
    assert not first.renew_auto_triage(
        case_id="JSM-RENEW-1", lease_owner="worker-old", now=now
    )

    stale_run = _run("RUN-AUTO-TRIAGE-STALE", "JSM-RENEW-1")
    assert not first.save_run(
        stale_run, auto_triage_claim=("JSM-RENEW-1", "worker-old")
    )
    assert first.load_run(stale_run.id) is None

    current_run = _run("RUN-AUTO-TRIAGE-CURRENT", "JSM-RENEW-1")
    assert second.save_run(
        current_run, auto_triage_claim=("JSM-RENEW-1", "worker-new")
    )
    assert first.load_run(current_run.id) is not None
    assert first.claim_auto_triage(
        case_id="JSM-RENEW-1", lease_owner="worker-third", now=now
    )["state"] == "completed"


def test_postgres_first_bind_emits_adoption_updates_for_monitor_claim_tables(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    statements: list[tuple[str, tuple[object, ...]]] = []

    class Cursor:
        def __init__(self, query: str) -> None:
            self.query = query

        def fetchone(self):
            return None

    class Connection:
        def execute(self, query: str, params: tuple[object, ...] = ()) -> Cursor:
            statements.append((" ".join(query.split()), params))
            return Cursor(query)

    connection = Connection()

    @contextmanager
    def fake_connection():
        yield connection

    store = object.__new__(PostgresStore)
    store.dsn = "postgresql://synthetic"
    store.workspace_id = LOCAL_WORKSPACE_ID
    monkeypatch.setattr(store, "_connect", fake_connection)

    workspace_id = "6" * 32
    store.bind_runner_identity(workspace_id, "7" * 32)

    adoption_updates = {
        query.split()[1]: params
        for query, params in statements
        if query.startswith("UPDATE ") and "workspace_id=%s" in query
    }
    assert adoption_updates["auto_triage_claims"] == (
        workspace_id,
        LOCAL_WORKSPACE_ID,
    )
    assert adoption_updates["monitor_cycle_claims"] == (
        workspace_id,
        LOCAL_WORKSPACE_ID,
    )
    assert store.workspace_id == workspace_id


def test_postgres_first_runner_binding_adopts_monitor_claims(store: PostgresStore) -> None:
    now = datetime.now(UTC)
    assert store.claim_auto_triage(
        case_id="JSM-LEGACY-1", lease_owner="legacy-worker", now=now
    )["state"] == "acquired"
    assert store.release_auto_triage(
        case_id="JSM-LEGACY-1",
        lease_owner="legacy-worker",
        now=now,
        completed=False,
    ) is True
    assert store.claim_jira_monitor_cycle(
        lease_owner="legacy-poller", now=now, interval_seconds=60
    )["state"] == "acquired"
    assert store.finish_jira_monitor_cycle(
        lease_owner="legacy-poller", now=now, interval_seconds=60
    ) is True

    store.bind_runner_identity("6" * 32, "7" * 32)

    assert store.claim_auto_triage(
        case_id="JSM-LEGACY-1", lease_owner="current-worker", now=now
    ) == {
        "state": "acquired",
        "attempt": 2,
        "lease_owner": "current-worker",
    }
    assert store.claim_jira_monitor_cycle(
        lease_owner="current-poller",
        now=now + timedelta(seconds=1),
        interval_seconds=60,
    )["state"] == "not_due"


def test_postgres_jira_monitor_cycle_is_single_owner_and_scheduled_per_workspace(
    store: PostgresStore,
) -> None:
    first = store
    second = PostgresStore(store.dsn)
    other_workspace = PostgresStore(store.dsn)
    first.bind_runner_identity("1" * 32, "2" * 32)
    second.bind_runner_identity("1" * 32, "3" * 32)
    other_workspace.bind_runner_identity("4" * 32, "5" * 32)
    now = datetime.now(UTC)

    assert first.claim_jira_monitor_cycle(
        lease_owner="poller-one", now=now, interval_seconds=60
    )["state"] == "acquired"
    assert second.claim_jira_monitor_cycle(
        lease_owner="poller-two", now=now + timedelta(days=365), interval_seconds=60
    )["state"] == "busy"
    assert second.renew_jira_monitor_cycle(
        lease_owner="poller-two", now=now
    ) is False
    assert first.renew_jira_monitor_cycle(
        lease_owner="poller-one", now=now + timedelta(days=365)
    ) is True
    assert first.finish_jira_monitor_cycle(
        lease_owner="poller-one", now=now, interval_seconds=60
    ) is True
    assert second.claim_jira_monitor_cycle(
        lease_owner="poller-two", now=now, interval_seconds=60
    )["state"] == "not_due"
    _make_jira_monitor_poll_due(second)
    assert second.claim_jira_monitor_cycle(
        lease_owner="poller-two", now=now - timedelta(days=365), interval_seconds=60
    )["state"] == "acquired"
    assert other_workspace.claim_jira_monitor_cycle(
        lease_owner="other-space", now=now, interval_seconds=60
    )["state"] == "acquired"


def test_postgres_legacy_runner_rows_are_adopted_once_by_original_workspace(
    store: PostgresStore,
) -> None:
    legacy_workspace = "d" * 32
    legacy_runner = "e" * 32
    legacy_case = demo_cases()[0]
    with store._connect() as connection:
        connection.execute(
            """DROP TABLE IF EXISTS support_schema_migrations, cases, runs,
                published_run_claims, model_review_claims, workflow_execution_steps,
                private_run_checkpoints, run_events, run_event_outbox, monitor_state,
                ticket_reply_claims, runner_identity, runner_bindings,
                content_retention_policies, content_retention_policy_events,
                workspace_scope_adoptions CASCADE"""
        )
        connection.execute(
            """CREATE TABLE support_schema_migrations (
                version INTEGER PRIMARY KEY, applied_at TIMESTAMPTZ NOT NULL DEFAULT now()
            )"""
        )
        connection.execute(
            """INSERT INTO support_schema_migrations(version)
               VALUES (1), (2), (3)"""
        )
        connection.execute(
            "CREATE TABLE cases(id TEXT PRIMARY KEY, payload JSONB NOT NULL)"
        )
        connection.execute(
            """CREATE TABLE runner_identity(
                singleton SMALLINT PRIMARY KEY CHECK(singleton=1),
                workspace_id TEXT NOT NULL, runner_id TEXT NOT NULL
            )"""
        )
        connection.execute(
            "INSERT INTO runner_identity(singleton, workspace_id, runner_id) VALUES (1, %s, %s)",
            (legacy_workspace, legacy_runner),
        )
        connection.execute(
            "INSERT INTO cases(id, payload) VALUES (%s, %s)",
            (legacy_case.id, store._jsonb(legacy_case.model_dump(mode="json"))),
        )

    migrated = PostgresStore(store.dsn)
    migrated.bind_runner_identity(legacy_workspace, legacy_runner)
    assert migrated.load_case(legacy_case.id) == legacy_case

    another_workspace = PostgresStore(store.dsn)
    another_workspace.bind_runner_identity("f" * 32, "0" * 31 + "1")
    assert another_workspace.load_case(legacy_case.id) is None


def test_postgres_ticket_reply_claim_serializes_workers_and_replays_success(
    store: PostgresStore,
) -> None:
    now = datetime.now(UTC)
    args = {
        "run_id": "RUN-PG-REPLY123",
        "case_id": "JSM-PG-123",
        "request_fingerprint": "d" * 64,
        "now": now,
    }

    def claim(_index: int) -> str:
        result = PostgresStore(store.dsn).claim_ticket_reply(**args)
        return str(result["state"])

    with ThreadPoolExecutor(max_workers=8) as pool:
        states = list(pool.map(claim, range(16)))

    assert states.count("acquired") == 1
    assert states.count("unknown") == 15
    store.complete_ticket_reply(
        run_id=args["run_id"],
        request_fingerprint=args["request_fingerprint"],
        comment_id="pg-comment-123",
    )
    assert store.claim_ticket_reply(**args) == {
        "state": "published",
        "comment_id": "pg-comment-123",
    }


def test_postgres_ticket_reply_attempt_and_audit_are_saved_with_claim(
    store: PostgresStore,
) -> None:
    now = datetime.now(UTC)
    run = _run("RUN-PG-ATTEMPT1", "CASE-PG-ATTEMPT1")
    run.status = "approved"
    run.approval_version = 1
    store.save_run(run)
    request_fingerprint = "f" * 64
    attempted = run.model_copy(deep=True)
    attempted.ticket_comment_outcome = "unknown"
    audit_event = (
        run.id,
        run.case_id,
        "publish.attempted",
        {"outcome": "unknown"},
    )

    assert store.claim_ticket_reply(
        run_id=run.id,
        case_id=run.case_id,
        request_fingerprint=request_fingerprint,
        now=now,
        run=attempted,
        audit_event=audit_event,
    ) == {"state": "acquired"}
    assert store.load_run(run.id).ticket_comment_outcome == "unknown"
    assert store.list_run_events(run.id)[0]["event_type"] == "publish.attempted"
    assert store.get_ticket_reply_claim(
        run_id=run.id,
        case_id=run.case_id,
        request_fingerprint=request_fingerprint,
    ) == {
        "state": "attempting",
        "attempted_at": now.isoformat(),
        "comment_id": None,
    }

    assert store.claim_ticket_reply(
        run_id=run.id,
        case_id=run.case_id,
        request_fingerprint=request_fingerprint,
        now=now,
        run=attempted,
        audit_event=audit_event,
    ) == {"state": "unknown"}
    assert [event["event_type"] for event in store.list_run_events(run.id)] == [
        "publish.attempted"
    ]


def test_postgres_late_publish_outcome_cannot_overwrite_a_newer_success(
    store: PostgresStore,
) -> None:
    run = _run("RUN-PG-LATE-OUTCOME", "CASE-PG-LATE-OUTCOME")
    run.ticket_comment_published = True
    run.ticket_comment_id = "92002"
    run.ticket_comment_outcome = "published"
    store.save_run(run)

    stale_failure = run.model_copy(deep=True)
    stale_failure.ticket_comment_published = False
    stale_failure.ticket_comment_id = None
    stale_failure.ticket_comment_outcome = "failed"

    assert store.save_run(
        stale_failure, expected_ticket_comment_outcome="unknown"
    ) is False
    current = store.load_run(run.id)
    assert current is not None
    assert current.ticket_comment_published is True
    assert current.ticket_comment_id == "92002"
    assert current.ticket_comment_outcome == "published"


def test_postgres_ticket_reply_claim_run_and_success_event_commit_atomically(
    store: PostgresStore,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    now = datetime.now(UTC)
    run = _run("RUN-PG-ATOMIC1", "CASE-PG-ATOMIC1")
    run.status = "approved"
    run.ticket_comment_published = False
    run.ticket_comment_id = None
    run.ticket_comment_outcome = "unknown"
    store.save_run(run)
    args = {
        "run_id": run.id,
        "case_id": run.case_id,
        "request_fingerprint": "e" * 64,
        "now": now,
    }
    assert store.claim_ticket_reply(**args) == {"state": "acquired"}
    audit_event = (
        run.id,
        run.case_id,
        "publish.succeeded",
        {"outcome": "published"},
    )
    published_run = run.model_copy(deep=True)
    published_run.ticket_comment_published = True
    published_run.ticket_comment_id = "pg-comment-atomic"
    published_run.ticket_comment_outcome = "published"
    original_insert_run_event = store._insert_run_event

    def fail_success_event(connection, **kwargs):
        if kwargs["event_type"] == "publish.succeeded":
            raise OSError("synthetic audit insert failure")
        return original_insert_run_event(connection, **kwargs)

    monkeypatch.setattr(store, "_insert_run_event", fail_success_event)
    with pytest.raises(OSError, match="synthetic audit insert failure"):
        store.complete_ticket_reply(
            run_id=run.id,
            request_fingerprint=args["request_fingerprint"],
            comment_id="pg-comment-atomic",
            run=published_run,
            audit_event=audit_event,
        )

    assert store.claim_ticket_reply(**args) == {"state": "unknown"}
    assert store.load_run(run.id).ticket_comment_published is False
    assert store.list_run_events(run.id) == []

    monkeypatch.setattr(store, "_insert_run_event", original_insert_run_event)
    store.complete_ticket_reply(
        run_id=run.id,
        request_fingerprint=args["request_fingerprint"],
        comment_id="pg-comment-atomic",
        run=published_run,
        audit_event=audit_event,
    )

    assert store.claim_ticket_reply(**args) == {
        "state": "published",
        "comment_id": "pg-comment-atomic",
    }
    assert store.load_run(run.id).ticket_comment_published is True
    assert store.list_run_events(run.id)[0]["event_type"] == "publish.succeeded"


def test_postgres_step_checkpoint_renews_lease_and_fences_old_owner(
    store: PostgresStore,
) -> None:
    now = datetime.now(UTC)
    original = _claim(store, now=now, owner="checkpoint-old")
    _expire_published_run_lease(store, "request-001")
    reclaimed = store.claim_published_run(
        idempotency_key="request-001",
        proposed_run_id="RUN-IGNORED9",
        case_id="JSM-123",
        workflow_id="support-intake",
        workflow_version=2,
        workflow_content_hash="a" * 64,
        request_fingerprint="b" * 64,
        lease_owner="checkpoint-new",
        now=now - timedelta(days=365),
        lease_seconds=30,
    )
    checkpoint = {
        "idempotency_key": "request-001",
        "run_id": original["run_id"],
        "ordinal": 0,
        "stage_id": "intake",
        "status": "complete",
        "elapsed_ms": 20,
        "recorded_at": now + timedelta(seconds=12),
    }

    assert reclaimed["attempt"] == 2
    assert store.checkpoint_published_run_step(
        **checkpoint,
        attempt=1,
        lease_owner="checkpoint-old",
    ) is False
    assert store.list_execution_steps(str(original["run_id"])) == []
    assert store.checkpoint_published_run_step(
        **checkpoint,
        attempt=2,
        lease_owner="checkpoint-new",
    ) is True
    steps = store.list_execution_steps(str(original["run_id"]))
    assert len(steps) == 1
    assert steps[0]["attempt"] == 2
    assert steps[0]["stage_id"] == "intake"


def test_postgres_private_run_checkpoint_is_binding_scoped_and_not_in_step_listing(
    store: PostgresStore,
) -> None:
    now = datetime.now(UTC)
    binding_fingerprint = "c" * 64
    source_snapshot_hash = "d" * 64
    claim = store.claim_published_run(
        idempotency_key="request-private-checkpoint",
        proposed_run_id="RUN-PRIVATE2",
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
    with store._connect() as connection:
        ttl_hours = connection.execute(
            """SELECT EXTRACT(EPOCH FROM (expires_at - updated_at)) / 3600 AS ttl_hours
               FROM private_run_checkpoints WHERE workspace_id=%s AND run_id=%s""",
            (store.workspace_id, claim["run_id"]),
        ).fetchone()["ttl_hours"]
    assert float(ttl_hours) == pytest.approx(3)
    assert store.load_published_run_checkpoint(
        str(claim["run_id"]),
        binding_fingerprint=binding_fingerprint,
        source_snapshot_hash=source_snapshot_hash,
        now=now + timedelta(days=365),
    ) == payload
    assert store.load_published_run_checkpoint(
        str(claim["run_id"]),
        binding_fingerprint="f" * 64,
        source_snapshot_hash=source_snapshot_hash,
        now=now,
    ) is None
    assert "payload" not in store.list_execution_steps(str(claim["run_id"]))[0]
    assert store.load_published_run_checkpoint(
        str(claim["run_id"]),
        binding_fingerprint=binding_fingerprint,
        source_snapshot_hash="a" * 64,
        now=now,
    ) is None
    store.save_run(
        _run(str(claim["run_id"]), "JSM-126"),
        execution_claim=("request-private-checkpoint", "worker-current"),
    )
    assert store.load_published_run_checkpoint(
        str(claim["run_id"]),
        binding_fingerprint=binding_fingerprint,
        source_snapshot_hash=source_snapshot_hash,
        now=now,
    ) is None


def test_postgres_private_checkpoint_expiry_cleanup_is_workspace_scoped(
    store: PostgresStore,
) -> None:
    store.workspace_id = "a" * 32
    with store._connect() as connection:
        connection.cursor().executemany(
            """INSERT INTO private_run_checkpoints(
                   workspace_id, run_id, stage_id, binding_fingerprint,
                   source_snapshot_hash, payload, updated_at, expires_at
               ) VALUES (%s, %s, 'design', %s, %s, '{}'::jsonb,
                         clock_timestamp(), clock_timestamp() + %s)""",
            [
                (store.workspace_id, "expired-run", "c" * 64, "d" * 64, timedelta(seconds=-1)),
                (store.workspace_id, "current-run", "c" * 64, "d" * 64, timedelta(hours=1)),
                ("b" * 32, "other-workspace-run", "c" * 64, "d" * 64, timedelta(seconds=-1)),
            ],
        )

    assert store.delete_expired_private_run_checkpoints(datetime.now(UTC)) == 1
    with store._connect() as connection:
        remaining = connection.execute(
            "SELECT workspace_id, run_id FROM private_run_checkpoints ORDER BY run_id"
        ).fetchall()
    assert [(row["workspace_id"], row["run_id"]) for row in remaining] == [
        ("b" * 32, "other-workspace-run"),
        (store.workspace_id, "current-run"),
    ]


def test_postgres_private_checkpoint_retention_shortens_and_purges_workspace_rows(
    store: PostgresStore,
) -> None:
    store.workspace_id = "a" * 32
    with store._connect() as connection:
        connection.cursor().executemany(
            """INSERT INTO private_run_checkpoints(
                   workspace_id, run_id, stage_id, binding_fingerprint,
                   source_snapshot_hash, payload, updated_at, expires_at
               ) VALUES (%s, %s, 'design', %s, %s, '{}'::jsonb,
                         clock_timestamp() - %s, clock_timestamp() + INTERVAL '24 hours')""",
            [
                (store.workspace_id, "expired-after-shortening", "c" * 64, "d" * 64, timedelta(hours=2)),
                (store.workspace_id, "still-current", "c" * 64, "d" * 64, timedelta(minutes=30)),
                ("b" * 32, "other-workspace", "c" * 64, "d" * 64, timedelta(hours=2)),
            ],
        )

    assert store.update_private_run_checkpoint_retention(1) == 1
    with store._connect() as connection:
        rows = connection.execute(
            """SELECT workspace_id, run_id,
                      EXTRACT(EPOCH FROM (expires_at - updated_at)) / 3600 AS ttl_hours
               FROM private_run_checkpoints ORDER BY run_id"""
        ).fetchall()
    assert [(row["workspace_id"], row["run_id"]) for row in rows] == [
        ("b" * 32, "other-workspace"),
        (store.workspace_id, "still-current"),
    ]
    assert float(rows[1]["ttl_hours"]) == 1
    assert store.update_private_run_checkpoint_retention(24) == 0
    with store._connect() as connection:
        retained_ttl = connection.execute(
            """SELECT EXTRACT(EPOCH FROM (expires_at - updated_at)) / 3600 AS ttl_hours
               FROM private_run_checkpoints WHERE workspace_id=%s AND run_id=%s""",
            (store.workspace_id, "still-current"),
        ).fetchone()["ttl_hours"]
    assert float(retained_ttl) == 1


def test_configured_store_selects_postgres_when_url_is_set(
    store: PostgresStore, monkeypatch: pytest.MonkeyPatch, tmp_path
) -> None:
    monkeypatch.setenv("SUPPORT_WORKFLOW_DATABASE_URL", store.dsn)
    monkeypatch.setenv(
        "SUPPORT_WORKFLOW_DB_PATH", str(tmp_path / "empty-runtime.sqlite3")
    )

    assert isinstance(configured_store(), PostgresStore)


def test_postgres_run_claims_are_idempotent_and_fenced(store: PostgresStore) -> None:
    now = datetime.now(UTC)
    first = _claim(store, now=now - timedelta(days=365), owner="worker-one")
    assert first["state"] == "acquired"
    assert _claim(
        store, now=now + timedelta(days=365), owner="worker-two"
    )["state"] == "in_progress"

    _expire_published_run_lease(store, "request-001")
    reclaimed = _claim(store, now=now - timedelta(days=365), owner="worker-two")
    assert reclaimed["run_id"] == first["run_id"]
    assert reclaimed["attempt"] == 2
    assert store.renew_published_run_claim(
        "request-001", "worker-two", now + timedelta(seconds=12), lease_seconds=20
    )
    assert not store.renew_published_run_claim(
        "request-001", "worker-one", now + timedelta(seconds=12), lease_seconds=20
    )

    run = _run(str(first["run_id"]), "JSM-123")
    store.record_execution_step(
        run_id=run.id,
        attempt=2,
        ordinal=0,
        stage_id="triage",
        status="complete",
        elapsed_ms=12,
        recorded_at=now,
    )
    store.save_run(
        run,
        audit_event=(
            run.id,
            run.case_id,
            "decision.approved",
            {"to_status": "approved", "actor_id": "a" * 64, "actor_role": "Approver"},
        ),
        execution_claim=("request-001", "worker-two"),
    )
    assert _claim(store, now=now + timedelta(seconds=13), owner="worker-three")["state"] == "completed"
    assert store.list_execution_steps(run.id)[0]["attempt"] == 2
    events = store.list_run_events(run.id)
    assert len(events) == 1
    assert events[0]["actor_id"] == "a" * 64
    assert events[0]["actor_role"] == "Approver"
    assert store.run_event_outbox_counts() == {"pending": 1, "leased": 0, "delivered": 0, "paused": 0}


def test_postgres_model_call_budget_upgrade_fails_closed_for_incomplete_legacy_runs(
    store: PostgresStore,
) -> None:
    now = datetime.now(UTC)
    claim = store.claim_published_run(
        idempotency_key="legacy-budget-checkpoint",
        proposed_run_id="RUN-LEGACYBUDGET",
        case_id="JSM-127",
        workflow_id="support-intake",
        workflow_version=1,
        workflow_content_hash="3" * 64,
        request_fingerprint="4" * 64,
        lease_owner="worker-old",
        now=now,
        lease_seconds=30,
    )
    store.fail_published_run_claim(
        "legacy-budget-checkpoint", "worker-old", now
    )
    with store._connect() as connection:
        connection.execute(
            """INSERT INTO private_run_checkpoints(
                   workspace_id, run_id, stage_id, binding_fingerprint,
                   source_snapshot_hash, payload, updated_at, expires_at
               ) VALUES (%s, %s, 'design', %s, %s, %s, clock_timestamp(),
                         clock_timestamp() + INTERVAL '24 hours')""",
            (
                store.workspace_id,
                claim["run_id"],
                "5" * 64,
                "6" * 64,
                store._jsonb({"stage_id": "design", "model_calls": 5}),
            ),
        )
        connection.execute("ALTER TABLE published_run_claims DROP COLUMN model_calls_reserved")

    PostgresStore(store.dsn)

    with store._connect() as connection:
        migrated = connection.execute(
            "SELECT model_calls_reserved FROM published_run_claims "
            "WHERE workspace_id=%s AND idempotency_key=%s",
            (store.workspace_id, "legacy-budget-checkpoint"),
        ).fetchone()
    assert migrated is not None
    assert migrated["model_calls_reserved"] == 40


def test_postgres_model_call_budget_survives_retry_and_fences_old_workers(
    store: PostgresStore,
) -> None:
    now = datetime.now(UTC)
    claim = store.claim_published_run(
        idempotency_key="request-model-budget",
        proposed_run_id="RUN-MODELBUDGET",
        case_id="JSM-126",
        workflow_id="support-intake",
        workflow_version=1,
        workflow_content_hash="1" * 64,
        request_fingerprint="2" * 64,
        lease_owner="worker-old",
        now=now,
        lease_seconds=30,
    )
    assert claim["model_calls_reserved"] == 0
    assert store.reserve_published_run_model_call(
        idempotency_key="request-model-budget",
        lease_owner="worker-old",
        attempt=1,
        max_calls=3,
        now=now,
    ) == 1
    assert store.reserve_published_run_model_call(
        idempotency_key="request-model-budget",
        lease_owner="worker-old",
        attempt=1,
        max_calls=3,
        now=now,
    ) == 2

    store.fail_published_run_claim("request-model-budget", "worker-old", now)
    retry = store.claim_published_run(
        idempotency_key="request-model-budget",
        proposed_run_id="RUN-IGNORED-BUDGET",
        case_id="JSM-126",
        workflow_id="support-intake",
        workflow_version=1,
        workflow_content_hash="1" * 64,
        request_fingerprint="2" * 64,
        lease_owner="worker-new",
        now=now,
        lease_seconds=30,
    )
    assert retry["attempt"] == 2
    assert retry["run_id"] == claim["run_id"]
    assert retry["model_calls_reserved"] == 2

    with pytest.raises(ValueError, match="lease was lost"):
        store.reserve_published_run_model_call(
            idempotency_key="request-model-budget",
            lease_owner="worker-old",
            attempt=1,
            max_calls=3,
            now=now,
        )
    assert store.reserve_published_run_model_call(
        idempotency_key="request-model-budget",
        lease_owner="worker-new",
        attempt=2,
        max_calls=3,
        now=now,
    ) == 3
    with pytest.raises(RuntimeError, match="model-call limit"):
        store.reserve_published_run_model_call(
            idempotency_key="request-model-budget",
            lease_owner="worker-new",
            attempt=2,
            max_calls=3,
            now=now,
        )


def test_postgres_concurrent_model_call_reservations_cannot_exceed_budget(
    store: PostgresStore,
) -> None:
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


def test_postgres_outbox_claim_is_multi_worker_safe_and_tokens_are_fenced(store: PostgresStore) -> None:
    case = demo_cases()[0]
    run = _run("RUN-OUTBOX123", case.id)
    store.save_run(
        run,
        audit_event=(run.id, case.id, "workflow.started", {"to_status": "awaiting_human"}),
    )
    now = datetime.now(UTC)

    def claim(owner: str) -> list[dict[str, object]]:
        return store.claim_run_event_outbox(
            lease_owner=owner, now=now, limit=1, lease_seconds=30
        )

    with ThreadPoolExecutor(max_workers=2) as pool:
        results = list(pool.map(claim, ["worker-a", "worker-b"]))
    claimed = [event for batch in results for event in batch]
    assert len(claimed) == 1
    event = claimed[0]
    assert event["attempts"] == 1
    token = str(event["lease_token"])
    assert store.acknowledge_run_event_outbox(
        str(event["event_id"]), token, now + timedelta(seconds=1)
    )
    assert not store.acknowledge_run_event_outbox(
        str(event["event_id"]), token, now + timedelta(seconds=2)
    )
    assert store.run_event_outbox_counts() == {"pending": 0, "leased": 0, "delivered": 1, "paused": 0}


def test_postgres_outbox_release_retries_without_persisting_sensitive_errors(store: PostgresStore) -> None:
    run = _run("RUN-RELEASE123", demo_cases()[0].id)
    store.save_run(
        run,
        audit_event=(run.id, run.case_id, "workflow.started", {"to_status": "awaiting_human"}),
    )
    now = datetime.now(UTC)
    event = store.claim_run_event_outbox(lease_owner="worker-a", now=now)[0]

    assert store.release_run_event_outbox(
        str(event["event_id"]),
        str(event["lease_token"]),
        now=now + timedelta(seconds=1),
        available_at=now + timedelta(seconds=20),
        error_code="remote_unavailable",
    )
    assert store.claim_run_event_outbox(
        lease_owner="worker-b", now=now + timedelta(seconds=10)
    ) == []
    _make_outbox_event_due(store, str(event["event_id"]))
    retried = store.claim_run_event_outbox(
        lease_owner="worker-b", now=now - timedelta(days=365)
    )
    assert len(retried) == 1
    assert retried[0]["attempts"] == 2
    assert "error" not in retried[0]


def test_postgres_outbox_pauses_and_resumes_after_authorization_repair(store: PostgresStore) -> None:
    run = _run("RUN-AUTH-PAUSE", demo_cases()[0].id)
    event = store.append_run_event(run.id, run.case_id, "workflow.started", {})
    now = datetime.now(UTC)
    claim = store.claim_run_event_outbox(lease_owner="worker-a", now=now)[0]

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
    assert store.claim_run_event_outbox(
        lease_owner="worker-b", now=now + timedelta(days=31)
    ) == []

    assert store.resume_authorization_blocked_run_event_outbox(now + timedelta(days=31)) == 1
    resumed = store.claim_run_event_outbox(
        lease_owner="worker-b", now=now + timedelta(days=31)
    )
    assert len(resumed) == 1
    assert resumed[0]["event_id"] == event["event_id"]
    assert store.run_event_outbox_counts() == {
        "pending": 0, "leased": 1, "delivered": 0, "paused": 0,
    }

