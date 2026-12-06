from __future__ import annotations

import asyncio
import os
import sqlite3
import subprocess
import sys
import threading
import time
from concurrent.futures import ThreadPoolExecutor
from datetime import UTC, datetime, timedelta
from pathlib import Path
from uuid import uuid4

import pytest
from app import main
from app.fixtures import demo_cases
from app.schemas import CaseRecord, DecisionRequest, WorkflowResult
from app.store import (
    LOCAL_WORKSPACE_ID,
    MAX_REVIEW_ENVELOPE_REQUESTS_PER_MINUTE,
    ContentPurgeRestoreBlocked,
    LocalStore,
    RetentionPolicyVersionConflict,
    ReviewEnvelopeRateLimitExceeded,
    WorkflowStateStore,
    WorkspaceModelCallQuotaExceeded,
    _insert_case_purge_tombstone,
    _retention_preview_from_metadata,
    configured_store,
    decode_run_page_cursor,
    runner_case_reference,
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


def test_run_history_pages_are_stable_workspace_scoped_and_bounded(tmp_path) -> None:
    database = tmp_path / "run-pages.sqlite3"
    store = LocalStore(database)
    other_workspace = LocalStore(database)
    other_workspace.bind_runner_identity("1" * 32, "2" * 32)
    start = datetime(2026, 12, 1, 10, 0, tzinfo=UTC)
    runs = [
        _minimal_run("RUN-PAGE-A").model_copy(update={
            "started_at": (start + timedelta(minutes=1)).isoformat(),
        }),
        _minimal_run("RUN-PAGE-B").model_copy(update={
            "started_at": (start + timedelta(minutes=2)).isoformat(),
        }),
        _minimal_run("RUN-PAGE-C").model_copy(update={
            "started_at": (start + timedelta(minutes=2)).isoformat(),
        }),
        _minimal_run("RUN-PAGE-OLD"),
    ]
    for run in (runs[0], runs[3], runs[2], runs[1]):
        store.save_run(run)
    with store._connect() as connection:
        connection.execute(
            "UPDATE runs SET started_at=NULL WHERE workspace_id=? AND id=?",
            (store.workspace_id, "RUN-PAGE-OLD"),
        )
        connection.commit()

    first = store.load_runs_page(limit=2)
    assert [item.id for item in first.items] == ["RUN-PAGE-C", "RUN-PAGE-B"]
    assert first.next_cursor is not None
    after_started_at, after_id = decode_run_page_cursor(first.next_cursor)
    second = store.load_runs_page(
        limit=2,
        after_started_at=after_started_at,
        after_id=after_id,
    )
    assert [item.id for item in second.items] == ["RUN-PAGE-A", "RUN-PAGE-OLD"]
    assert second.next_cursor is None
    assert [item.id for item in other_workspace.load_runs_page(limit=2).items] == []
    with pytest.raises(ValueError, match="page size"):
        store.load_runs_page(limit=101)
    for run_id, minute in (("RUN-PAGE-OTHER-A", 3), ("RUN-PAGE-OTHER-B", 2)):
        store.save_run(_minimal_run(run_id).model_copy(update={
            "case_id": "SUP-OTHER",
            "started_at": (start + timedelta(minutes=minute)).isoformat(),
        }))
    other_workspace.save_run(_minimal_run("RUN-PAGE-OTHER-WS").model_copy(update={
        "case_id": "SUP-OTHER",
        "started_at": (start + timedelta(minutes=4)).isoformat(),
    }))
    filtered = store.load_runs_page(limit=1, case_id="SUP-OTHER")
    assert [item.id for item in filtered.items] == ["RUN-PAGE-OTHER-A"]
    assert filtered.next_cursor is not None
    case_started_at, case_run_id = decode_run_page_cursor(filtered.next_cursor)
    filtered_next = store.load_runs_page(
        limit=1,
        after_started_at=case_started_at,
        after_id=case_run_id,
        case_id="SUP-OTHER",
    )
    assert [item.id for item in filtered_next.items] == ["RUN-PAGE-OTHER-B"]
    assert [
        item.id for item in other_workspace.load_runs_page(limit=10, case_id="SUP-OTHER").items
    ] == ["RUN-PAGE-OTHER-WS"]
    with pytest.raises(ValueError, match="case identifier"):
        store.load_runs_page(limit=10, case_id="../SUP-OTHER")


def test_run_metrics_snapshot_aggregates_without_returning_run_payloads(tmp_path) -> None:
    store = LocalStore(tmp_path / "run-metrics.sqlite3")
    approved_live = _minimal_run("RUN-LIVE-APPROVED").model_copy(update={
        "provider_mode": "live",
        "status": "approved",
        "elapsed_ms": 100,
        "model_calls": 3,
        "model_input_tokens": 17,
        "model_output_tokens": 11,
        "model_usage_unreported_attempts": 1,
        "human_edited": True,
        "ticket_comment_published": True,
    })
    rejected_demo = _minimal_run("RUN-DEMO-REJECTED").model_copy(update={
        "status": "rejected",
        "elapsed_ms": 300,
        "score": 8.0,
    })
    store.save_run(approved_live)
    store.save_run(rejected_demo)
    with store._connect() as connection:
        connection.execute(
            "UPDATE runs SET payload=json_remove(payload,'$.model_usage_unreported_attempts') "
            "WHERE workspace_id=? AND id=?",
            (store.workspace_id, approved_live.id),
        )

    snapshot = store.load_run_metrics_snapshot()

    assert snapshot.workflow_runs == 2
    assert snapshot.live_model_runs == 1
    assert snapshot.live_model_calls == 3
    assert snapshot.live_model_input_tokens == 17
    assert snapshot.live_model_output_tokens == 11
    assert snapshot.live_model_usage_unreported_attempts == 3
    assert snapshot.drafts_passing_gate == 1
    assert snapshot.reviewer_approved_runs == 1
    assert snapshot.reviewer_edited_runs == 1
    assert snapshot.reviewer_rejected_runs == 1
    assert snapshot.public_replies_published == 1
    assert snapshot.median_triage_ms == 200


def test_empty_run_metrics_snapshot_has_zero_counts_and_no_median(tmp_path) -> None:
    snapshot = LocalStore(tmp_path / "empty-run-metrics.sqlite3").load_run_metrics_snapshot()

    assert snapshot.workflow_runs == 0
    assert snapshot.live_model_runs == 0
    assert snapshot.median_triage_ms is None


def test_active_store_keeps_only_a_bounded_recent_run_cache(
    tmp_path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(main, "STATE_STORE", LocalStore(tmp_path / "bounded-cache.sqlite3"))
    monkeypatch.setattr(main, "RUNS", {})

    for index in range(main.RUN_CACHE_LIMIT + 20):
        main._cache_run(_minimal_run(f"RUN-CACHE-{index:03d}"))

    assert len(main.RUNS) == main.RUN_CACHE_LIMIT
    assert "RUN-CACHE-000" not in main.RUNS
    assert f"RUN-CACHE-{main.RUN_CACHE_LIMIT + 19:03d}" in main.RUNS


def test_run_lookup_projections_are_workspace_scoped_and_ignore_failed_signal_runs(
    tmp_path,
) -> None:
    store = LocalStore(tmp_path / "run-projections.sqlite3")
    store.bind_runner_identity("a" * 32, "b" * 32)
    current = _minimal_run("RUN-CURRENT").model_copy(update={
        "case_id": "CASE-PROJECTION",
        "started_at": "2026-01-02T00:00:00+00:00",
        "category": "Connectivity",
        "confidence": 0.8,
        "execution_mode": "synthetic_test",
        "workflow_id": "FLOW-PROJECTION",
        "workflow_version": 4,
        "workflow_content_hash": "c" * 64,
    })
    failed = current.model_copy(update={
        "id": "RUN-FAILED-LATER",
        "started_at": "2026-01-03T00:00:00+00:00",
        "status": "failed",
        "category": "Wrong category",
    })
    other = current.model_copy(update={
        "id": "RUN-OTHER-CASE",
        "case_id": "CASE-OTHER",
        "started_at": "2026-01-04T00:00:00+00:00",
        "category": "Connectivity",
        "confidence": 0.9,
    })
    for run in (current, failed, other):
        store.save_run(run)

    assert store.has_run_for_case("CASE-PROJECTION") is True
    assert store.has_run_for_case("CASE-MISSING") is False
    assert store.has_ready_synthetic_workflow_run(
        "FLOW-PROJECTION", 4, "c" * 64
    ) is True
    assert store.has_ready_synthetic_workflow_run(
        "FLOW-PROJECTION", 4, "d" * 64
    ) is False
    assert {
        item.case_id: (item.category, item.confidence)
        for item in store.load_latest_product_signal_candidates()
    } == {
        "CASE-PROJECTION": ("Connectivity", 0.8),
        "CASE-OTHER": ("Connectivity", 0.9),
    }

    other_workspace = LocalStore(store.path)
    other_workspace.bind_runner_identity("d" * 32, "e" * 32)
    assert other_workspace.has_run_for_case("CASE-PROJECTION") is False
    assert other_workspace.load_latest_product_signal_candidates() == []


def test_product_signal_api_uses_compact_durable_run_projection(
    tmp_path, monkeypatch: pytest.MonkeyPatch
) -> None:
    store = LocalStore(tmp_path / "product-signals.sqlite3")
    for case_id in ("CASE-SIGNAL-1", "CASE-SIGNAL-2"):
        store.save_case(demo_cases()[0].model_copy(update={
            "id": case_id,
            "title": f"Synthetic {case_id}",
        }))
    runs = (
        _minimal_run("RUN-SIGNAL-OLD").model_copy(update={
            "case_id": "CASE-SIGNAL-1",
            "started_at": "2026-01-01T00:00:00+00:00",
            "category": "Legacy category",
        }),
        _minimal_run("RUN-SIGNAL-CURRENT").model_copy(update={
            "case_id": "CASE-SIGNAL-1",
            "started_at": "2026-01-02T00:00:00+00:00",
            "category": "Connectivity",
        }),
        _minimal_run("RUN-SIGNAL-FAILED").model_copy(update={
            "case_id": "CASE-SIGNAL-1",
            "started_at": "2026-01-03T00:00:00+00:00",
            "status": "failed",
            "category": "Failed category",
        }),
        _minimal_run("RUN-SIGNAL-OTHER").model_copy(update={
            "case_id": "CASE-SIGNAL-2",
            "started_at": "2026-01-02T00:00:00+00:00",
            "category": "Connectivity",
            "confidence": 0.75,
        }),
    )
    for run in runs:
        store.save_run(run)
    monkeypatch.setattr(main, "STATE_STORE", store)
    monkeypatch.setattr(
        store, "load_runs", lambda: pytest.fail("Do not deserialize full run history")
    )
    monkeypatch.setattr(
        store, "load_cases", lambda: pytest.fail("Do not deserialize all ticket payloads")
    )

    signals = asyncio.run(main.product_signals())

    assert len(signals) == 1
    assert signals[0]["category"] == "Connectivity"
    assert [item["id"] for item in signals[0]["cases"]] == [
        "CASE-SIGNAL-1", "CASE-SIGNAL-2"
    ]


def test_case_pages_are_stable_bounded_searchable_and_workspace_scoped(tmp_path) -> None:
    store = LocalStore(tmp_path / "case-pages.sqlite3")
    store.bind_runner_identity("a" * 32, "b" * 32)
    for case_id, title in (
        ("CASE-001", "Password reset"),
        ("CASE-002", "Network access"),
        ("CASE-003", "Password reset follow-up"),
    ):
        store.save_case(demo_cases()[0].model_copy(update={"id": case_id, "title": title}))

    first = store.load_cases_page(limit=2)
    second = store.load_cases_page(limit=2, after_id=first.next_cursor)
    matches = store.load_cases_page(limit=10, query="password")

    assert [case.id for case in first.items] == ["CASE-003", "CASE-002"]
    assert first.next_cursor == "CASE-002"
    assert [case.id for case in second.items] == ["CASE-001"]
    assert second.next_cursor is None
    assert {case.id for case in matches.items} == {"CASE-001", "CASE-003"}
    assert store.load_case_metrics_snapshot().total_cases == 3
    assert store.load_cases_by_ids(["CASE-001", "MISSING"]).keys() == {"CASE-001"}

    other_workspace = LocalStore(store.path)
    other_workspace.bind_runner_identity("f" * 32, "1" * 32)
    assert other_workspace.load_cases_page(limit=100).items == []
    assert other_workspace.load_case_metrics_snapshot().total_cases == 0


def test_case_page_api_keeps_demo_fixtures_and_returns_only_requested_page(
    tmp_path, monkeypatch: pytest.MonkeyPatch
) -> None:
    store = LocalStore(tmp_path / "case-page-api.sqlite3")
    store.save_case(demo_cases()[0].model_copy(update={
        "id": "CASE-API-001",
        "title": "Synthetic API ticket",
    }))
    monkeypatch.setattr(main, "STATE_STORE", store)

    pages = [asyncio.run(main.list_cases_page(limit=3, cursor=None, q=None))]
    while pages[-1].next_cursor is not None:
        pages.append(asyncio.run(
            main.list_cases_page(limit=3, cursor=pages[-1].next_cursor, q=None)
        ))
    ids = [case.id for page in pages for case in page.items]

    assert "CASE-API-001" in ids
    assert {case.id for case in demo_cases()} <= set(ids)
    assert len(ids) == len(set(ids))
    assert asyncio.run(main.get_case("CASE-API-001")).title == "Synthetic API ticket"
    with pytest.raises(main.HTTPException) as missing:
        asyncio.run(main.get_case("CASE-API-MISSING"))
    assert missing.value.status_code == 404
    assert store.load_case_metrics_snapshot(demo_cases()).total_cases == (
        1 + len(demo_cases())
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
    assert {"runs_retention_terminal", "runs_by_case_latest"} <= run_indexes


def test_sqlite_load_latest_run_for_case_is_workspace_scoped_and_uses_start_time(tmp_path) -> None:
    database = tmp_path / "latest-run.sqlite3"
    first_workspace = LocalStore(database)
    first_workspace.bind_runner_identity("1" * 32, "2" * 32)
    other_workspace = LocalStore(database)
    other_workspace.bind_runner_identity("3" * 32, "4" * 32)
    case_id = "CASE-LATEST-1"

    older = _minimal_run("RUN-OLDER")
    older.case_id = case_id
    older.started_at = "2026-11-29T10:00:00+00:00"
    newer = _minimal_run("RUN-NEWER")
    newer.case_id = case_id
    newer.started_at = "2026-11-29T11:00:00+00:00"
    hidden = _minimal_run("RUN-OTHER-WORKSPACE")
    hidden.case_id = case_id
    hidden.started_at = "2026-11-29T12:00:00+00:00"
    first_workspace.save_run(older)
    first_workspace.save_run(newer)
    other_workspace.save_run(hidden)

    assert first_workspace.load_latest_run_for_case(case_id) == newer
    assert other_workspace.load_latest_run_for_case(case_id) == hidden
    assert first_workspace.load_latest_run_for_case("CASE-NOT-FOUND") is None

    with first_workspace._connect() as connection:
        plan = connection.execute(
            "EXPLAIN QUERY PLAN SELECT payload FROM runs WHERE workspace_id=? "
            "AND json_extract(payload,'$.case_id')=? "
            "ORDER BY started_at DESC NULLS LAST,id DESC LIMIT 1",
            (first_workspace.workspace_id, case_id),
        ).fetchall()
    assert any("runs_by_case_latest" in row[3] for row in plan)


def test_sqlite_retention_preview_is_aggregate_only_workspace_scoped_and_fail_closed(
    tmp_path, monkeypatch
) -> None:
    monkeypatch.delenv("SUPPORT_RUNNER_AUDIT_HASH_KEY", raising=False)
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
            status="Resolved",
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
        case("CASE-REOPENED", closed_at=old).model_copy(update={"status": "Reopened"}),
        case("CASE-UNKNOWN-STATE", closed_at=old).model_copy(update={"status": "Awaiting QA"}),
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
    assert preview["tickets"]["protected"] == 4
    assert preview["tickets"]["unclassifiable"] == 2
    assert preview["runs"]["eligible"] == 1
    assert preview["runs"]["protected"] == 1
    assert preview["runs"]["unclassifiable"] == 0
    assert preview["tickets"]["reasons"]["audit_reference_needs_pseudonymization"] == 1
    assert preview["tickets"]["reasons"]["auto_triage_active_or_retryable"] == 1
    assert preview["tickets"]["reasons"]["source_ticket_not_closed"] == 1
    assert preview["tickets"]["reasons"]["source_ticket_state_unrecognized"] == 1
    assert "PRIVATE SYNTHETIC TITLE" not in repr(preview)
    assert "PRIVATE SYNTHETIC BODY" not in repr(preview)
    assert isolated_preview["tickets"]["eligible"] == 0
    assert isolated_preview["runs"]["eligible"] == 0


def test_sqlite_retention_preview_accepts_hmac_audit_refs_only_with_the_stable_key(
    tmp_path, monkeypatch
) -> None:
    audit_key = "runner-audit-key-for-retention-tests-32-bytes"
    monkeypatch.setenv("SUPPORT_RUNNER_AUDIT_HASH_KEY", audit_key)
    store = LocalStore(tmp_path / "retention-hmac-preview.sqlite3")
    now = datetime.now(UTC)
    old = now - timedelta(days=120)
    case = CaseRecord(
        id="CASE-HMAC-RETENTION",
        title="Synthetic closed request",
        requester="Synthetic requester",
        channel="Test",
        created_at=old.isoformat(),
        priority="Normal",
        category="General",
        status="Resolved",
        body="Synthetic body",
        impact="One synthetic user",
        closed_at=old,
    )
    store.save_case(case)
    store.append_run_event("RUN-HMAC-RETENTION", case.id, "workflow.started", {})

    with store._connect() as connection:
        persisted_reference = connection.execute(
            "SELECT case_id FROM run_events WHERE workspace_id=? AND run_id=?",
            (store.workspace_id, "RUN-HMAC-RETENTION"),
        ).fetchone()[0]
    expected_reference = runner_case_reference(
        audit_key.encode("utf-8"), store.workspace_id, case.id
    )
    assert persisted_reference == expected_reference
    assert case.id not in persisted_reference
    assert store.preview_content_retention(90, now)["tickets"]["eligible"] == 1

    monkeypatch.delenv("SUPPORT_RUNNER_AUDIT_HASH_KEY")
    without_key = store.preview_content_retention(90, now)
    assert without_key["tickets"]["protected"] == 1
    assert without_key["tickets"]["reasons"]["audit_reference_key_unavailable"] == 1


def test_sqlite_purge_tombstone_blocks_reimport_and_is_workspace_scoped(
    tmp_path, monkeypatch
) -> None:
    key = "runner-audit-key-for-purge-tombstone-tests-32-bytes"
    monkeypatch.setenv("SUPPORT_RUNNER_AUDIT_HASH_KEY", key)
    database = tmp_path / "purge-tombstone.sqlite3"
    store = LocalStore(database)
    other_workspace = LocalStore(database)
    other_workspace.workspace_id = "workspace-other"
    case = CaseRecord(
        id="JSM-RETIRED-CASE",
        title="Synthetic retired request",
        requester="Synthetic requester",
        channel="Jira Service Management",
        created_at=datetime.now(UTC).isoformat(),
        priority="Normal",
        category="General",
        status="Resolved",
        body="Synthetic body",
        impact="One synthetic user",
    )
    with store._connect() as connection:
        _insert_case_purge_tombstone(
            connection,
            workspace_id=store.workspace_id,
            case_id=case.id,
            key=key.encode(),
            policy_version=1,
            purged_at=datetime.now(UTC),
            placeholder="?",
        )

    with pytest.raises(ContentPurgeRestoreBlocked, match="cannot be restored"):
        store.save_case(case)
    with pytest.raises(ContentPurgeRestoreBlocked, match="cannot be restored"):
        store.update_jira_triage_tag(
            case.id, "studio-triage-reviewed", True, fallback_case=case
        )

    other_workspace.save_case(case)
    assert case.id not in store.load_cases()
    assert case.id in other_workspace.load_cases()


def test_sqlite_purge_tombstone_blocks_new_runs_and_checkpoint_recovery(
    tmp_path, monkeypatch
) -> None:
    key = "runner-audit-key-for-purge-tombstone-tests-32-bytes"
    monkeypatch.setenv("SUPPORT_RUNNER_AUDIT_HASH_KEY", key)
    store = LocalStore(tmp_path / "purge-tombstone-run-fence.sqlite3")
    run = _minimal_run("RUN-PURGED-CASE")
    now = datetime.now(UTC)
    claim = store.claim_published_run(
        idempotency_key="request-purged-case",
        proposed_run_id=run.id,
        case_id=run.case_id,
        workflow_id="support-intake",
        workflow_version=1,
        workflow_content_hash="a" * 64,
        request_fingerprint="b" * 64,
        lease_owner="worker-purge-test",
        now=now,
    )
    assert claim["state"] == "acquired"

    with store._connect() as connection:
        _insert_case_purge_tombstone(
            connection,
            workspace_id=store.workspace_id,
            case_id=run.case_id,
            key=key.encode(),
            policy_version=1,
            purged_at=now,
            placeholder="?",
        )
        connection.commit()

    with pytest.raises(ContentPurgeRestoreBlocked, match="cannot be restored"):
        store.claim_published_run(
            idempotency_key="new-request-purged-case",
            proposed_run_id="RUN-PURGED-CASE-2",
            case_id=run.case_id,
            workflow_id="support-intake",
            workflow_version=1,
            workflow_content_hash="a" * 64,
            request_fingerprint="c" * 64,
            lease_owner="worker-purge-test-2",
            now=now,
        )
    with pytest.raises(ContentPurgeRestoreBlocked, match="cannot be restored"):
        store.save_run(run)
    with pytest.raises(ContentPurgeRestoreBlocked, match="cannot be restored"):
        store.checkpoint_published_run_step(
            idempotency_key="request-purged-case",
            lease_owner="worker-purge-test",
            run_id=run.id,
            attempt=int(claim["attempt"]),
            ordinal=0,
            stage_id="triage",
            status="complete",
            elapsed_ms=1,
            recorded_at=now,
        )

    assert run.id not in store.load_runs()
    with store._connect() as connection:
        assert connection.execute(
            "SELECT COUNT(*) FROM workflow_execution_steps WHERE workspace_id=? AND run_id=?",
            (store.workspace_id, run.id),
        ).fetchone()[0] == 0
        assert connection.execute(
            "SELECT COUNT(*) FROM private_run_checkpoints WHERE workspace_id=? AND run_id=?",
            (store.workspace_id, run.id),
        ).fetchone()[0] == 0


@pytest.mark.parametrize("replacement_key", [None, "different-runner-audit-key-that-is-at-least-32-bytes"])
def test_sqlite_purge_tombstone_fails_closed_when_stable_key_is_missing_or_changed(
    tmp_path, monkeypatch, replacement_key: str | None
) -> None:
    original_key = "runner-audit-key-for-purge-tombstone-tests-32-bytes"
    monkeypatch.setenv("SUPPORT_RUNNER_AUDIT_HASH_KEY", original_key)
    store = LocalStore(tmp_path / f"purge-tombstone-key-{replacement_key is None}.sqlite3")
    case = CaseRecord(
        id="JSM-RETIRED-CASE",
        title="Synthetic retired request",
        requester="Synthetic requester",
        channel="Test",
        created_at=datetime.now(UTC).isoformat(),
        priority="Normal",
        category="General",
        status="Resolved",
        body="Synthetic body",
        impact="One synthetic user",
    )
    with store._connect() as connection:
        _insert_case_purge_tombstone(
            connection,
            workspace_id=store.workspace_id,
            case_id=case.id,
            key=original_key.encode(),
            policy_version=1,
            purged_at=datetime.now(UTC),
            placeholder="?",
        )

    if replacement_key is None:
        monkeypatch.delenv("SUPPORT_RUNNER_AUDIT_HASH_KEY")
    else:
        monkeypatch.setenv("SUPPORT_RUNNER_AUDIT_HASH_KEY", replacement_key)
    with pytest.raises(ContentPurgeRestoreBlocked, match="stable audit key|audit key changed"):
        store.save_case(case)
    assert case.id not in store.load_cases()


def test_retention_classification_keeps_eligible_ids_private_from_preview() -> None:
    now = datetime.now(UTC)
    old = now - timedelta(days=120)
    classification = _retention_preview_from_metadata(
        cases=[
            {"id": "CASE-NO-RUN", "status": "Resolved", "closed_at": old.isoformat()},
            {"id": "CASE-WITH-RUN", "status": "Resolved", "closed_at": old.isoformat()},
        ],
        runs=[
            {
                "id": "RUN-TERMINAL",
                "case_id": "CASE-WITH-RUN",
                "status": "rejected",
                "ticket_comment_outcome": "not_started",
                "ticket_comment_published": False,
                "terminal_at": old.isoformat(),
            }
        ],
        protected_run_ids=set(),
        active_case_ids=set(),
        audited_case_ids=set(),
        retention_days=90,
        now=now,
    )

    assert classification.eligible_case_ids == frozenset(
        {"CASE-NO-RUN", "CASE-WITH-RUN"}
    )
    assert classification.eligible_run_ids == frozenset({"RUN-TERMINAL"})
    ticket_preview = classification.preview["tickets"]
    run_preview = classification.preview["runs"]
    assert isinstance(ticket_preview, dict) and ticket_preview["eligible"] == 2
    assert isinstance(run_preview, dict) and run_preview["eligible"] == 1
    assert "CASE-NO-RUN" not in repr(classification.preview)
    assert "RUN-TERMINAL" not in repr(classification.preview)


def test_sqlite_store_migrates_legacy_audit_case_ids_when_stable_key_is_configured(
    tmp_path, monkeypatch
) -> None:
    database = tmp_path / "legacy-runner-audit.sqlite3"
    monkeypatch.delenv("SUPPORT_RUNNER_AUDIT_HASH_KEY", raising=False)
    store = LocalStore(database)
    case = CaseRecord(
        id="case:v1:" + "a" * 64,
        title="Synthetic migration case",
        requester="Synthetic requester",
        channel="Test",
        created_at=datetime.now(UTC).isoformat(),
        priority="Normal",
        category="General",
        status="Open",
        body="Synthetic body",
        impact="One synthetic user",
    )
    previously_hashed_case = case.model_copy(update={
        "id": "CASE-PREVIOUSLY-HASHED",
        "title": "Synthetic prior HMAC case",
    })
    store.save_case(case)
    store.append_run_event("RUN-LEGACY-AUDIT", case.id, "workflow.started", {})
    store.save_case(previously_hashed_case)
    store.append_run_event("RUN-PREVIOUSLY-HASHED", previously_hashed_case.id, "workflow.started", {})
    audit_key = "runner-audit-key-for-retention-tests-32-bytes"
    prior_hmac = runner_case_reference(
        audit_key.encode("utf-8"), store.workspace_id, previously_hashed_case.id
    )
    with store._connect() as connection:
        connection.execute(
            "UPDATE run_events SET case_id=? WHERE workspace_id=? AND run_id=?",
            (prior_hmac, store.workspace_id, "RUN-PREVIOUSLY-HASHED"),
        )
        connection.execute("DROP INDEX run_events_case_reference_migration")
        connection.execute("ALTER TABLE run_events DROP COLUMN case_ref_version")

    monkeypatch.setenv("SUPPORT_RUNNER_AUDIT_HASH_KEY", audit_key)
    LocalStore(database)

    with store._connect() as connection:
        rows = {
            str(row["run_id"]): row
            for row in connection.execute(
                "SELECT run_id,case_id,case_ref_version FROM run_events WHERE workspace_id=? AND run_id IN (?,?)",
                (store.workspace_id, "RUN-LEGACY-AUDIT", "RUN-PREVIOUSLY-HASHED"),
            ).fetchall()
        }
    migrated = rows["RUN-LEGACY-AUDIT"]
    assert migrated["case_id"] == runner_case_reference(
        audit_key.encode("utf-8"), store.workspace_id, case.id
    )
    assert migrated["case_ref_version"] == 1
    assert case.id not in migrated["case_id"]
    preserved = rows["RUN-PREVIOUSLY-HASHED"]
    assert preserved["case_id"] == prior_hmac
    assert preserved["case_ref_version"] == 1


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
            "enabled": False,
            "enforcement": "preview_only",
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


def test_versioned_run_history_endpoint_returns_bounded_cursor_pages(tmp_path, monkeypatch) -> None:
    store = LocalStore(tmp_path / "run-history-api.sqlite3")
    baseline = datetime(2026, 12, 1, 10, 0, tzinfo=UTC)
    for run_id, minute in (
        ("RUN-API-A", 1),
        ("RUN-API-B", 2),
        ("RUN-API-C", 2),
    ):
        run = _minimal_run(run_id).model_copy(update={
            "started_at": (baseline + timedelta(minutes=minute)).isoformat(),
            **({"case_id": "SUP-OTHER"} if run_id == "RUN-API-B" else {}),
        })
        store.save_run(run)
    monkeypatch.setattr(main, "STATE_STORE", store)
    client = TestClient(main.app)

    first = client.get("/api/v1/runs/page?limit=2")
    assert first.status_code == 200
    assert [item["id"] for item in first.json()["items"]] == ["RUN-API-C", "RUN-API-B"]
    cursor = first.json()["next_cursor"]
    assert isinstance(cursor, str)
    second = client.get("/api/v1/runs/page", params={"limit": 2, "cursor": cursor})
    assert second.status_code == 200
    assert [item["id"] for item in second.json()["items"]] == ["RUN-API-A"]
    assert second.json()["next_cursor"] is None
    assert client.get("/api/v1/runs/page?cursor=not-a-cursor").status_code == 422
    filtered = client.get("/api/v1/runs/page", params={"case_id": "SUP-OTHER"})
    assert filtered.status_code == 200
    assert [item["id"] for item in filtered.json()["items"]] == ["RUN-API-B"]
    assert client.get("/api/v1/runs/page?case_id=%2Fbad").status_code == 422
    monkeypatch.setattr(main, "_private_browser_request", lambda _request: True)
    private = client.get("/api/v1/runs/page?limit=1")
    assert private.status_code == 200
    private_run = private.json()["items"][0]
    assert private_run["id"] == "RUN-API-C"
    assert private_run["case_id"] == "SUP-4821"
    assert private_run["status"] == "awaiting_human"
    assert private_run["draft"] == ""
    assert private_run["evidence"] == []
    assert private_run["stages"] == []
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


def test_workflow_approval_role_blocks_underprivileged_human_decision(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    run = _minimal_run("RUN-ROLE-DECISION").model_copy(
        update={"approval_required_role": "Admin"}
    )
    monkeypatch.setattr(main, "STATE_STORE", None)
    monkeypatch.setattr(main, "RUNS", {run.id: run})
    monkeypatch.setattr(
        main,
        "_load_active_case",
        lambda _case_id: (_ for _ in ()).throw(AssertionError("case loaded before role check")),
    )

    with pytest.raises(main.HTTPException) as response:
        asyncio.run(
            main._decide_locked(
                run.id,
                DecisionRequest(decision="approve", expected_version=0),
                actor_metadata={"actor_id": "approver-1", "actor_role": "Approver"},
            )
        )

    assert response.value.status_code == 403
    assert main.RUNS[run.id].status == "awaiting_human"


def test_workflow_approval_role_blocks_underprivileged_publication(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    run = _minimal_run("RUN-ROLE-PUBLISH").model_copy(
        update={"status": "approved", "approval_required_role": "Owner"}
    )
    monkeypatch.setattr(main, "STATE_STORE", None)
    monkeypatch.setattr(main, "RUNS", {run.id: run})

    with pytest.raises(main.HTTPException) as response:
        asyncio.run(
            main._publish_ticket_reply_locked(
                run.id,
                actor_metadata={"actor_id": "admin-1", "actor_role": "Admin"},
            )
        )

    assert response.value.status_code == 403
    assert main.RUNS[run.id].ticket_comment_published is False


@pytest.mark.parametrize(
    ("minimum_role", "actor_role", "allowed"),
    [
        ("Approver", "Approver", True),
        ("Approver", "Admin", True),
        ("Approver", "Owner", True),
        ("Approver", "Operator", False),
        ("Admin", "Approver", False),
        ("Admin", "Admin", True),
        ("Admin", "Owner", True),
        ("Owner", "Admin", False),
        ("Owner", "Owner", True),
        ("Owner", "Viewer", False),
    ],
)
def test_workflow_approval_role_enforces_minimum_role_matrix(
    minimum_role: str, actor_role: str, allowed: bool
) -> None:
    run = _minimal_run("RUN-ROLE-MATRIX").model_copy(
        update={"approval_required_role": minimum_role}
    )

    if allowed:
        main._enforce_run_approval_role(
            run, {"actor_id": "member-1", "actor_role": actor_role}
        )
    else:
        with pytest.raises(main.HTTPException) as response:
            main._enforce_run_approval_role(
                run, {"actor_id": "member-1", "actor_role": actor_role}
            )
        assert response.value.status_code == 403


def test_workflow_approval_role_allows_local_single_operator_mode() -> None:
    run = _minimal_run("RUN-ROLE-LOCAL").model_copy(
        update={"approval_required_role": "Owner"}
    )

    main._enforce_run_approval_role(run, None)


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


def test_runner_heartbeat_status_is_shared_and_workspace_scoped(tmp_path, monkeypatch) -> None:
    database = tmp_path / "runner-status.sqlite3"
    first = LocalStore(database)
    second = LocalStore(database)
    other_workspace = LocalStore(database)
    first.bind_runner_identity("1" * 32, "2" * 32)
    second.bind_runner_identity("1" * 32, "3" * 32)
    other_workspace.bind_runner_identity("4" * 32, "5" * 32)
    status = {
        "enabled": True,
        "status": "healthy",
        "last_attempt_at": "2026-12-01T10:00:00+00:00",
        "last_success_at": "2026-12-01T10:00:00+00:00",
        "interval_seconds": 60,
        "last_error": None,
    }

    first.save_runner_status("heartbeat", status)
    assert second.load_runner_status("heartbeat") == status
    assert other_workspace.load_runner_status("heartbeat") == {}

    monkeypatch.setattr(main, "STATE_STORE", second)
    monkeypatch.setattr(main, "RUNNER_HEARTBEAT_STATE", main.initial_heartbeat_state())
    assert main._runner_heartbeat_status() == status
    with pytest.raises(ValueError, match="Unsupported runner status ID"):
        first.save_runner_status("jira", status)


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


def test_manual_itsm_sync_lease_serializes_runners_without_changing_poll_schedule(
    tmp_path,
) -> None:
    database = tmp_path / "manual-itsm-sync.sqlite3"
    first = LocalStore(database)
    second = LocalStore(database)
    other_workspace = LocalStore(database)
    first.bind_runner_identity("1" * 32, "2" * 32)
    second.bind_runner_identity("1" * 32, "3" * 32)
    other_workspace.bind_runner_identity("4" * 32, "5" * 32)
    now = datetime.now(UTC)

    assert first.claim_manual_itsm_sync(
        provider_id="jira-service-management",
        lease_owner="manual-one",
        now=now,
    )["state"] == "acquired"
    assert second.claim_manual_itsm_sync(
        provider_id="jira-service-management",
        lease_owner="manual-two",
        now=now,
    )["state"] == "busy"
    assert second.claim_jira_monitor_cycle(
        lease_owner="poller-blocked",
        now=now,
        interval_seconds=60,
    )["state"] == "busy"
    assert second.renew_manual_itsm_sync(
        provider_id="jira-service-management",
        lease_owner="manual-two",
        now=now,
    ) is False
    assert first.renew_manual_itsm_sync(
        provider_id="jira-service-management",
        lease_owner="manual-one",
        now=now,
    ) is True
    assert first.release_manual_itsm_sync(
        provider_id="jira-service-management",
        lease_owner="manual-one",
    ) is True

    assert second.claim_jira_monitor_cycle(
        lease_owner="poller-next",
        now=now,
        interval_seconds=60,
    )["state"] == "acquired"
    assert first.claim_manual_itsm_sync(
        provider_id="jira-service-management",
        lease_owner="manual-during-schedule",
        now=now,
    )["state"] == "busy"
    assert second.finish_jira_monitor_cycle(
        lease_owner="poller-next",
        now=now,
        interval_seconds=60,
    ) is True

    assert first.claim_manual_itsm_sync(
        provider_id="jira-service-management",
        lease_owner="manual-while-not-due",
        now=now,
    )["state"] == "acquired"
    assert other_workspace.claim_manual_itsm_sync(
        provider_id="jira-service-management",
        lease_owner="other-workspace",
        now=now,
    )["state"] == "acquired"
    assert second.claim_manual_itsm_sync(
        provider_id="servicenow",
        lease_owner="servicenow-one",
        now=now,
    )["state"] == "acquired"
    assert first.claim_manual_itsm_sync(
        provider_id="servicenow",
        lease_owner="servicenow-two",
        now=now,
    )["state"] == "busy"


def test_manual_jira_sync_rejects_when_the_scheduled_poller_owns_the_queue(
    monkeypatch, tmp_path
) -> None:
    store = LocalStore(tmp_path / "manual-jira-sync-api.sqlite3")
    competing_poller = LocalStore(tmp_path / "manual-jira-sync-api.sqlite3")
    monkeypatch.setattr(main, "STATE_STORE", store)
    monkeypatch.setattr(main, "_private_local_mode_enabled", lambda: False)

    class FakeJiraConfig:
        @classmethod
        def from_env(cls):
            return object()

    class ForbiddenAdapter:
        def __init__(self, *_args, **_kwargs) -> None:
            raise AssertionError("manual sync must not read while the poller owns Jira")

    monkeypatch.setattr(main, "JiraConfig", FakeJiraConfig)
    monkeypatch.setattr(main, "create_itsm_adapter", ForbiddenAdapter)
    claim = competing_poller.claim_jira_monitor_cycle(
        lease_owner="scheduled-poller",
        now=datetime.now(UTC),
        interval_seconds=60,
    )
    assert claim["state"] == "acquired"

    with pytest.raises(main.HTTPException) as raised:
        asyncio.run(main.sync_itsm_queue())

    assert raised.value.status_code == 409
    assert "already running" in str(raised.value.detail)


def test_periodic_task_claim_coordinates_heartbeat_workers(tmp_path) -> None:
    database = tmp_path / "periodic-task.sqlite3"
    first = LocalStore(database)
    second = LocalStore(database)
    now = datetime.now(UTC)

    assert first.claim_periodic_task(
        task_id="runner-heartbeat",
        lease_owner="worker-one",
        now=now,
        interval_seconds=60,
        lease_seconds=15,
    )["state"] == "acquired"
    assert second.claim_periodic_task(
        task_id="runner-heartbeat",
        lease_owner="worker-two",
        now=now,
        interval_seconds=60,
        lease_seconds=15,
    )["state"] == "busy"
    assert first.finish_periodic_task(
        task_id="runner-heartbeat",
        lease_owner="worker-one",
        now=now,
        interval_seconds=60,
    ) is True
    assert second.claim_periodic_task(
        task_id="runner-heartbeat",
        lease_owner="worker-two",
        now=now + timedelta(seconds=1),
        interval_seconds=60,
        lease_seconds=15,
    )["state"] == "not_due"
    assert second.claim_periodic_task(
        task_id="runner-heartbeat",
        lease_owner="worker-two",
        now=now + timedelta(seconds=61),
        interval_seconds=60,
        lease_seconds=15,
    )["state"] == "acquired"
    assert first.claim_periodic_task(
        task_id="runner-heartbeat-crash",
        lease_owner="worker-one",
        now=now,
        interval_seconds=60,
        lease_seconds=15,
    )["state"] == "acquired"
    assert second.claim_periodic_task(
        task_id="runner-heartbeat-crash",
        lease_owner="worker-two",
        now=now + timedelta(seconds=16),
        interval_seconds=60,
        lease_seconds=15,
    )["state"] == "not_due"
    assert second.claim_periodic_task(
        task_id="runner-heartbeat-crash",
        lease_owner="worker-two",
        now=now + timedelta(seconds=61),
        interval_seconds=60,
        lease_seconds=15,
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
    monkeypatch.setattr(
        reader,
        "load_runs",
        lambda: pytest.fail("Metrics must not materialize full run payloads"),
    )
    monkeypatch.setattr(
        reader,
        "load_cases",
        lambda: pytest.fail("Metrics must not materialize full case payloads"),
    )
    metrics = asyncio.run(main.workspace_metrics())
    assert metrics.workflow_runs == 1
    assert metrics.drafts_passing_gate == 1
    assert metrics.median_triage_seconds == 0.0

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


def test_ticket_reply_claim_cannot_resurrect_a_missing_durable_run(tmp_path) -> None:
    database = tmp_path / "missing-publish-run.sqlite3"
    store = LocalStore(database)
    run = _minimal_run("RUN-MISSING-PUBLISH")
    run.status = "approved"
    run.approval_version = 1
    store.save_run(run)
    attempted = run.model_copy(deep=True)
    attempted.ticket_comment_outcome = "unknown"
    audit_event = (
        run.id,
        run.case_id,
        "publish.attempted",
        {"outcome": "unknown"},
    )
    with sqlite3.connect(database) as connection:
        connection.execute(
            "DELETE FROM runs WHERE workspace_id=? AND id=?",
            (store.workspace_id, run.id),
        )

    with pytest.raises(ValueError, match="durable workflow run.*missing"):
        store.claim_ticket_reply(
            run_id=run.id,
            case_id=run.case_id,
            request_fingerprint="e" * 64,
            now=datetime.now(UTC),
            run=attempted,
            audit_event=audit_event,
        )

    assert store.load_run(run.id) is None
    assert store.get_ticket_reply_claim(
        run_id=run.id,
        case_id=run.case_id,
        request_fingerprint="e" * 64,
    ) is None
    assert store.list_run_events(run.id) == []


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


def test_setup_file_changes_refresh_worker_environment_and_preserve_external_secrets(
    tmp_path, monkeypatch: pytest.MonkeyPatch
) -> None:
    env_path = tmp_path / "settings.env"
    env_path.write_text(
        "MODEL_NAME=old-model\nMODEL_API_KEY=old-ui-key\nJSM_API_TOKEN=old-file-key\n",
        encoding="utf-8",
    )
    monkeypatch.setenv("SUPPORT_WORKFLOW_ENV_PATH", str(env_path))
    monkeypatch.setenv("MODEL_NAME", "old-model")
    monkeypatch.setenv("MODEL_API_KEY", "old-ui-key")
    monkeypatch.setenv("JSM_API_TOKEN", "deployment-key")
    monkeypatch.setattr(main, "_PROCESS_ENVIRONMENT_KEYS_AT_STARTUP", frozenset({"JSM_API_TOKEN"}))
    monkeypatch.setattr(
        main,
        "_SETUP_FILE_ENV_KEYS",
        {"MODEL_NAME", "MODEL_API_KEY", "JSM_API_TOKEN"},
    )
    monkeypatch.setattr(main, "_SETUP_FILE_SIGNATURE", main._setup_env_file_signature(env_path))

    replacement = tmp_path / "settings.next"
    replacement.write_text(
        "MODEL_NAME=new-model\nMODEL_API_KEY=new-ui-key\n", encoding="utf-8"
    )
    os.replace(replacement, env_path)
    main._refresh_setup_environment_from_file()

    assert os.environ["MODEL_NAME"] == "new-model"
    assert os.environ["MODEL_API_KEY"] == "new-ui-key"
    assert os.environ["JSM_API_TOKEN"] == "deployment-key"

    replacement.write_text("MODEL_NAME=latest-model\n", encoding="utf-8")
    os.replace(replacement, env_path)
    main._refresh_setup_environment_from_file()

    assert os.environ["MODEL_NAME"] == "latest-model"
    assert "MODEL_API_KEY" not in os.environ
    assert os.environ["JSM_API_TOKEN"] == "deployment-key"


def test_http_middleware_refreshes_changed_setup_before_handling_request(
    tmp_path, monkeypatch: pytest.MonkeyPatch
) -> None:
    env_path = tmp_path / "settings.env"
    env_path.write_text("MODEL_NAME=before-update\n", encoding="utf-8")
    monkeypatch.setenv("SUPPORT_WORKFLOW_ENV_PATH", str(env_path))
    monkeypatch.setenv("MODEL_NAME", "before-update")
    monkeypatch.setattr(main, "_PROCESS_ENVIRONMENT_KEYS_AT_STARTUP", frozenset())
    monkeypatch.setattr(main, "_SETUP_FILE_ENV_KEYS", {"MODEL_NAME"})
    monkeypatch.setattr(main, "_SETUP_FILE_SIGNATURE", main._setup_env_file_signature(env_path))
    monkeypatch.setattr(main.RunnerAuthConfig, "from_env", staticmethod(lambda: None))

    replacement = tmp_path / "settings.next"
    replacement.write_text("MODEL_NAME=after-update\n", encoding="utf-8")
    os.replace(replacement, env_path)
    request = Request(
        {
            "type": "http",
            "http_version": "1.1",
            "method": "GET",
            "scheme": "http",
            "path": "/health/live",
            "raw_path": b"/health/live",
            "query_string": b"",
            "headers": [],
            "client": ("testclient", 43100),
            "server": ("127.0.0.1", 8000),
        }
    )

    async def read_runtime_setting(_request: Request) -> Response:
        return Response(os.environ["MODEL_NAME"])

    response = asyncio.run(main.require_local_client(request, read_runtime_setting))

    assert response.body == b"after-update"


def test_setup_file_updates_are_serialized_between_runner_processes(tmp_path) -> None:
    env_path = tmp_path / "settings.env"
    env_path.write_text("BASE_SETTING=preserved\n", encoding="utf-8")
    start_path = tmp_path / "start-writes"
    backend_path = Path(__file__).resolve().parents[1]
    child_code = """
import os
import time
from pathlib import Path
from app import main

original_copy = main.shutil.copy2
def delayed_copy(source, destination, *args, **kwargs):
    result = original_copy(source, destination, *args, **kwargs)
    time.sleep(0.2)
    return result
main.shutil.copy2 = delayed_copy
Path(os.environ['SETUP_READY_PATH']).touch()
start = Path(os.environ['SETUP_START_PATH'])
while not start.exists():
    time.sleep(0.005)
main._persist_local_setup(
    {os.environ['SETUP_KEY']: os.environ['SETUP_VALUE']}, '', False
)
"""
    processes: list[subprocess.Popen[str]] = []
    for suffix in ("A", "B"):
        child_environment = {
            key: os.environ[key]
            for key in ("PATH", "PATHEXT", "SYSTEMROOT", "TEMP", "TMP")
            if os.environ.get(key)
        }
        child_environment.update(
            {
                "SUPPORT_WORKFLOW_ENV_PATH": str(env_path),
                "SETUP_READY_PATH": str(tmp_path / f"ready-{suffix}"),
                "SETUP_START_PATH": str(start_path),
                "SETUP_KEY": f"WORKER_{suffix}",
                "SETUP_VALUE": f"value-{suffix.lower()}",
                "PYTHONPATH": os.pathsep.join(
                    value
                    for value in (str(backend_path), child_environment.get("PYTHONPATH", ""))
                    if value
                ),
            }
        )
        processes.append(
            subprocess.Popen(
                [sys.executable, "-c", child_code],
                env=child_environment,
                stdout=subprocess.PIPE,
                stderr=subprocess.PIPE,
                text=True,
            )
        )

    deadline = time.monotonic() + 30
    while time.monotonic() < deadline:
        if all((tmp_path / f"ready-{suffix}").exists() for suffix in ("A", "B")):
            break
        if any(process.poll() is not None for process in processes):
            break
        time.sleep(0.01)
    else:
        for process in processes:
            process.kill()
        pytest.fail("Setup worker processes did not reach the concurrent-write barrier.")

    start_path.touch()
    for process in processes:
        _stdout, stderr = process.communicate(timeout=30)
        assert process.returncode == 0, stderr

    from dotenv import dotenv_values

    saved = dotenv_values(env_path)
    assert saved == {
        "BASE_SETTING": "preserved",
        "WORKER_A": "value-a",
        "WORKER_B": "value-b",
    }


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


def test_published_run_claim_serializes_different_requests_for_the_same_case(tmp_path) -> None:
    store = LocalStore(tmp_path / "case-run-claim.sqlite3")
    now = datetime.now(UTC)
    first = store.claim_published_run(
        idempotency_key="case-run-first",
        proposed_run_id="RUN-CASERUN01",
        case_id="JSM-128",
        workflow_id="support-intake",
        workflow_version=1,
        workflow_content_hash="a" * 64,
        request_fingerprint="b" * 64,
        lease_owner="worker-first",
        now=now,
    )
    assert first["state"] == "acquired"

    competing = store.claim_published_run(
        idempotency_key="case-run-second",
        proposed_run_id="RUN-CASERUN02",
        case_id="JSM-128",
        workflow_id="support-intake",
        workflow_version=1,
        workflow_content_hash="c" * 64,
        request_fingerprint="d" * 64,
        lease_owner="worker-second",
        now=now + timedelta(seconds=1),
    )
    assert competing == {"state": "case_in_progress"}

    unrelated = store.claim_published_run(
        idempotency_key="case-run-unrelated",
        proposed_run_id="RUN-CASERUN03",
        case_id="JSM-129",
        workflow_id="support-intake",
        workflow_version=1,
        workflow_content_hash="e" * 64,
        request_fingerprint="f" * 64,
        lease_owner="worker-third",
        now=now + timedelta(seconds=1),
    )
    assert unrelated["state"] == "acquired"


def test_concurrent_published_run_claims_allow_only_one_worker_per_case(tmp_path) -> None:
    store = LocalStore(tmp_path / "concurrent-case-run-claim.sqlite3")
    now = datetime.now(UTC)
    contenders = 8
    barrier = threading.Barrier(contenders)

    def claim(index: int) -> dict[str, object]:
        barrier.wait(timeout=5)
        return store.claim_published_run(
            idempotency_key=f"parallel-case-run-{index}",
            proposed_run_id=f"RUN-PARALLEL{index:02d}",
            case_id="JSM-130",
            workflow_id="support-intake",
            workflow_version=1,
                workflow_content_hash=f"{'abcdef01'[index]}" * 64,
                request_fingerprint=f"{'12345678'[index]}" * 64,
            lease_owner=f"worker-parallel-{index}",
            now=now,
        )

    with ThreadPoolExecutor(max_workers=contenders) as executor:
        results = list(executor.map(claim, range(contenders)))

    assert sum(result["state"] == "acquired" for result in results) == 1
    assert sum(result["state"] == "case_in_progress" for result in results) == contenders - 1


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
    node_event = {
        "idempotency_key": binding["idempotency_key"],
        "run_id": str(original["run_id"]),
        "attempt": 2,
        "sequence": 1,
        "node_id": "triage",
        "node_type": "support.triage",
        "status": "completed",
        "reason_code": None,
        "output_size_bytes": 64,
        "output_sha256": "a" * 64,
        "recorded_at": now + timedelta(seconds=7),
    }
    assert store.checkpoint_published_run_node_event(
        **node_event, lease_owner="worker-old"
    ) is False
    assert store.list_workflow_node_events(str(original["run_id"])) == []

    assert store.checkpoint_published_run_step(
        **{**checkpoint, "attempt": 2},
        lease_owner="worker-new",
    ) is True
    assert store.checkpoint_published_run_node_event(
        **node_event, lease_owner="worker-new"
    ) is True
    steps = store.list_execution_steps(str(original["run_id"]))
    assert len(steps) == 1
    assert steps[0]["attempt"] == 2
    assert steps[0]["stage_id"] == "intake"
    node_events = store.list_workflow_node_events(str(original["run_id"]))
    assert len(node_events) == 1
    assert node_events[0]["node_id"] == "triage"
    assert node_events[0]["status"] == "completed"
    assert "payload" not in node_events[0]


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


def test_configuration_audit_and_checkpoint_retention_commit_or_rollback_together(
    tmp_path,
) -> None:
    store = LocalStore(tmp_path / "audit-retention-atomic.sqlite3")
    now = datetime.now(UTC)
    updated_at = now - timedelta(hours=2)
    existing_expiry = updated_at + timedelta(hours=24)
    with sqlite3.connect(store.path) as connection:
        connection.execute(
            """INSERT INTO private_run_checkpoints(
                   workspace_id, run_id, stage_id, binding_fingerprint,
                   source_snapshot_hash, payload, updated_at, expires_at
               ) VALUES (?, 'retention-atomic-run', 'design', ?, ?, '{}', ?, ?)""",
            (
                store.workspace_id,
                "c" * 64,
                "d" * 64,
                updated_at.isoformat(),
                existing_expiry.isoformat(),
            ),
        )
        connection.execute(
            """CREATE TRIGGER fail_configuration_audit
               BEFORE INSERT ON configuration_audit_events
               BEGIN SELECT RAISE(ABORT, 'synthetic audit failure'); END"""
        )

    with pytest.raises(sqlite3.IntegrityError, match="synthetic audit failure"):
        store.append_configuration_audit_event(["retention"], retention_hours=1)

    with sqlite3.connect(store.path) as connection:
        expiry_after_failure = connection.execute(
            "SELECT expires_at FROM private_run_checkpoints WHERE workspace_id=? AND run_id=?",
            (store.workspace_id, "retention-atomic-run"),
        ).fetchone()[0]
        failed_audit_count = connection.execute(
            "SELECT COUNT(*) FROM configuration_audit_events WHERE workspace_id=?",
            (store.workspace_id,),
        ).fetchone()[0]
        connection.execute("DROP TRIGGER fail_configuration_audit")

    assert datetime.fromisoformat(expiry_after_failure) == existing_expiry
    assert failed_audit_count == 0

    store.append_configuration_audit_event(["retention"], retention_hours=1)
    with sqlite3.connect(store.path) as connection:
        remaining_checkpoint_count = connection.execute(
            "SELECT COUNT(*) FROM private_run_checkpoints WHERE workspace_id=? AND run_id=?",
            (store.workspace_id, "retention-atomic-run"),
        ).fetchone()[0]
        audit_count = connection.execute(
            "SELECT COUNT(*) FROM configuration_audit_events WHERE workspace_id=?",
            (store.workspace_id,),
        ).fetchone()[0]
    assert remaining_checkpoint_count == 0
    assert audit_count == 1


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
    usage_payload = {
        **payload,
        "schema_version": 2,
        "model_input_tokens": 120,
        "model_output_tokens": 18,
        "model_usage_unreported_attempts": 0,
    }
    assert _serialize_private_checkpoint(usage_payload) is not None
    with pytest.raises(ValueError):
        _serialize_private_checkpoint({**usage_payload, "model_input_tokens": True})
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


def test_configuration_audit_events_are_redacted_and_workspace_scoped(tmp_path) -> None:
    database = tmp_path / "configuration-audit.sqlite3"
    owner_store = LocalStore(database)
    owner_store.bind_runner_identity("a" * 32, "b" * 32)
    other_store = LocalStore(database)
    other_store.bind_runner_identity("c" * 32, "d" * 32)

    event = owner_store.append_configuration_audit_event(
        ["model", "jira", "model"],
        {"actor_id": "e" * 64, "actor_role": "Admin"},
        datetime(2026, 11, 30, tzinfo=UTC),
    )

    assert event["changed_scopes"] == ["jira", "model"]
    assert event["actor_role"] == "Admin"
    assert "api_key" not in str(event).casefold()
    assert other_store.list_configuration_audit_events() == []
    assert owner_store.list_configuration_audit_events() == [event]
    with pytest.raises(ValueError):
        owner_store.append_configuration_audit_event(
            ["model"], {"actor_id": "e" * 64, "secret": "must-not-be-accepted"}
        )


def test_review_device_bootstrap_enrollment_approval_and_revocation_are_durable(tmp_path) -> None:
    database = tmp_path / "review-device-registry.sqlite3"
    store = LocalStore(database)
    store.bind_runner_identity("a" * 32, "b" * 32)
    runner_id = "b" * 32
    owner_id = "c" * 64
    member_id = "d" * 64
    owner_device = "10000000-0000-4000-8000-000000000001"
    member_device = "10000000-0000-4000-8000-000000000002"
    now = datetime.now(UTC)
    expiry = now + timedelta(minutes=5)
    key = "A" * 87

    with pytest.raises(ValueError, match="runner binding"):
        store.create_review_device_bootstrap_token(
            runner_id="f" * 32, token="one-time-bootstrap-token-value-123456",
            created_at=now, expires_at=now + timedelta(minutes=10),
        )
    store.create_review_device_bootstrap_token(
        runner_id=runner_id, token="one-time-bootstrap-token-value-123456",
        created_at=now, expires_at=now + timedelta(minutes=10),
    )
    bootstrapped = store.bootstrap_review_device(
        runner_id=runner_id, token="one-time-bootstrap-token-value-123456",
        member_id=owner_id, device_id=owner_device, request_id="1" * 32,
        ecdh_public_key=key, signing_public_key=key,
        created_at=now, expires_at=expiry, actor_role="Owner",
    )
    assert bootstrapped["status"] == "approved"
    assert bootstrapped["device_id"] == owner_device
    assert bootstrapped["member_id"] == owner_id
    with pytest.raises(ValueError, match="invalid or expired"):
        store.bootstrap_review_device(
            runner_id=runner_id, token="one-time-bootstrap-token-value-123456",
            member_id=owner_id, device_id="10000000-0000-4000-8000-000000000003",
            request_id="2" * 32, ecdh_public_key=key, signing_public_key=key,
            created_at=now, expires_at=expiry, actor_role="Owner",
        )

    pending = store.enroll_review_device(
        runner_id=runner_id, member_id=member_id, device_id=member_device,
        request_id="3" * 32, ecdh_public_key=key, signing_public_key=key,
        created_at=now, expires_at=expiry, actor_role="Viewer",
    )
    assert pending["status"] == "pending"
    with pytest.raises(PermissionError, match="Owner or Admin"):
        store.approve_review_device(
            runner_id=runner_id, device_id=member_device, request_id="3" * 32,
            approver_device_id=owner_device, approver_member_id=owner_id,
            approver_role="Viewer", now=now,
        )
    approved = store.approve_review_device(
        runner_id=runner_id, device_id=member_device, request_id="3" * 32,
        approver_device_id=owner_device, approver_member_id=owner_id,
        approver_role="Admin", now=now,
    )
    assert approved["status"] == "approved"
    assert approved["approved_by_device_id"] == owner_device
    assert len(store.list_review_devices(runner_id=runner_id)) == 2
    assert [row["device_id"] for row in store.list_review_devices(runner_id=runner_id, member_id=member_id)] == [member_device]

    with pytest.raises(PermissionError, match="cannot revoke"):
        store.revoke_review_device(
            runner_id=runner_id, device_id=owner_device, actor_member_id=member_id,
            actor_role="Viewer", now=now,
        )
    revoked = store.revoke_review_device(
        runner_id=runner_id, device_id=member_device, actor_member_id=member_id,
        actor_role="Viewer", now=now,
    )
    assert revoked["status"] == "revoked"
    events = store.list_configuration_audit_events()
    assert sorted(event["changed_scopes"][0] for event in events) == sorted([
        "review.device.revoked", "review.device.approved",
        "review.device.enrollment_requested", "review.device.bootstrapped",
    ])
    approval = next(event for event in events if event["changed_scopes"] == ["review.device.approved"])
    assert approval["actor_role"] == "Admin"


@pytest.mark.parametrize("status", ["awaiting_human", "approved", "edited"])
def test_review_envelope_request_ids_are_durable_and_replay_safe(tmp_path, status: str) -> None:
    store = LocalStore(tmp_path / "review-envelope-requests.sqlite3")
    store.bind_runner_identity("a" * 32, "b" * 32)
    now = datetime.now(UTC)
    member_id = "c" * 64
    device_id = "10000000-0000-4000-8000-000000000001"
    expires_at = now + timedelta(minutes=20)
    store.create_review_device_bootstrap_token(
        runner_id="b" * 32, token="review-envelope-test-bootstrap-token",
        created_at=now, expires_at=now + timedelta(minutes=10),
    )
    store.bootstrap_review_device(
        runner_id="b" * 32, token="review-envelope-test-bootstrap-token",
        member_id=member_id, device_id=device_id, request_id="e" * 32,
        ecdh_public_key="A" * 87, signing_public_key="A" * 87,
        created_at=now, expires_at=expires_at, actor_role="Owner",
    )
    run = _minimal_run("c" * 32).model_copy(
        update={"status": status, "approval_version": 2, "source_snapshot_hash": "a" * 64}
    )
    store.save_run(run)
    binding = {
        "runner_id": "b" * 32,
        "member_id": member_id,
        "device_id": device_id,
        "run_id": "c" * 32,
        "request_id": "d" * 32,
        "approval_version": 2,
        "source_snapshot_hash": "a" * 64,
        "expires_at": now + timedelta(seconds=90),
        "now": now,
    }

    assert store.claim_review_envelope_request(**binding)
    assert not store.claim_review_envelope_request(**binding)

    for index in range(1, MAX_REVIEW_ENVELOPE_REQUESTS_PER_MINUTE):
        assert store.claim_review_envelope_request(
            **{**binding, "request_id": f"{index:032x}"}
        )
    with pytest.raises(ReviewEnvelopeRateLimitExceeded) as limited:
        store.claim_review_envelope_request(
            **{**binding, "request_id": f"{MAX_REVIEW_ENVELOPE_REQUESTS_PER_MINUTE:032x}"}
        )
    assert limited.value.retry_after_seconds > 0

    late = now + timedelta(seconds=100)
    assert store.claim_review_envelope_request(
        **{**binding, "expires_at": late + timedelta(seconds=90), "now": late}
    )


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


def test_workflow_node_events_are_content_free_and_validate_output_fingerprints(
    tmp_path,
) -> None:
    database_path = tmp_path / "node-events.sqlite3"
    store = LocalStore(database_path)
    now = datetime.now(UTC)
    store.record_workflow_node_event(
        run_id="RUN-NODE-EVENTS",
        attempt=1,
        sequence=0,
        node_id="knowledge",
        node_type="knowledge.search",
        status="completed",
        reason_code=None,
        output_size_bytes=128,
        output_sha256="b" * 64,
        recorded_at=now,
    )

    events = LocalStore(database_path).list_workflow_node_events("RUN-NODE-EVENTS")
    assert len(events) == 1
    assert events[0]["node_id"] == "knowledge"
    assert events[0]["status"] == "completed"
    assert events[0]["output_size_bytes"] == 128
    assert events[0]["output_sha256"] == "b" * 64
    assert "body" not in events[0] and "payload" not in events[0]

    with pytest.raises(ValueError, match="fingerprint"):
        store.record_workflow_node_event(
            run_id="RUN-NODE-EVENTS",
            attempt=1,
            sequence=1,
            node_id="knowledge",
            node_type="knowledge.search",
            status="completed",
            reason_code=None,
            output_size_bytes=128,
            output_sha256="not-a-fingerprint",
            recorded_at=now,
        )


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


def test_monitor_status_write_preserves_the_shared_checkpoint_and_workspace_scope(
    tmp_path,
) -> None:
    database = tmp_path / "monitor-status-merge.sqlite3"
    store = LocalStore(database)
    store.bind_runner_identity("1" * 32, "2" * 32)
    store.save_monitor_state(
        {
            "seen_keys": ["SUP-KEEP"],
            "pending_attempts": {"SUP-KEEP": 2},
            "local_tags": {"SUP-KEEP": ["studio-triage-retry-pending"]},
            "monitor_baselined": True,
        }
    )

    store.save_monitor_status(
        {
            "enabled": False,
            "last_error": "credentials unavailable",
            "retry_pending_count": 1,
        }
    )

    assert store.load_monitor_state() == {
        "seen_keys": ["SUP-KEEP"],
        "pending_attempts": {"SUP-KEEP": 2},
        "local_tags": {"SUP-KEEP": ["studio-triage-retry-pending"]},
        "monitor_baselined": True,
        "monitor_status": {
            "enabled": False,
            "last_error": "credentials unavailable",
            "retry_pending_count": 1,
        },
    }

    def write_status(generation: int) -> None:
        store.save_monitor_status(
            {"enabled": True, "last_error": f"worker-{generation}"}
        )

    with ThreadPoolExecutor(max_workers=8) as workers:
        list(workers.map(write_status, range(32)))
    concurrent_checkpoint = store.load_monitor_state()
    assert concurrent_checkpoint["seen_keys"] == ["SUP-KEEP"]
    assert concurrent_checkpoint["pending_attempts"] == {"SUP-KEEP": 2}
    assert concurrent_checkpoint["monitor_status"]["last_error"].startswith("worker-")

    other_workspace = LocalStore(database)
    other_workspace.bind_runner_identity("3" * 32, "4" * 32)
    other_workspace.save_monitor_status({"enabled": True})
    assert other_workspace.load_monitor_state() == {"monitor_status": {"enabled": True}}
    assert store.load_monitor_state()["seen_keys"] == ["SUP-KEEP"]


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


def test_jira_queue_sync_preserves_triage_tags_written_by_another_worker(
    tmp_path, monkeypatch
) -> None:
    store = LocalStore(tmp_path / "state.sqlite3")
    persisted = demo_cases()[0].model_copy(
        update={"tags": ["network", "studio-triage-retry-pending"]}
    )
    store.save_case(persisted)
    checkpoint_only = demo_cases()[1]
    store.save_monitor_state(
        {
            "local_tags": {
                persisted.id: ["studio-triage-retry-pending"],
                checkpoint_only.id: ["studio-triage-paused-knowledge"],
            }
        }
    )
    monkeypatch.setattr(main, "STATE_STORE", store)
    monkeypatch.setattr(main, "JIRA_LOCAL_TAGS", {})
    monkeypatch.setattr(main, "JIRA_MONITOR_LOCK", asyncio.Lock())
    remote = persisted.model_copy(update={"tags": ["network"]})

    class FakeAdapter:
        async def list_queue_cases(self):
            return [remote, checkpoint_only.model_copy(update={"tags": []})]

    monkeypatch.setattr(main.JiraConfig, "from_env", lambda: None)
    monkeypatch.setattr(main, "create_itsm_adapter", lambda *_args, **_kwargs: FakeAdapter())

    result = asyncio.run(main.sync_itsm_queue())

    assert result[0].tags == ["network", "studio-triage-retry-pending"]
    assert store.load_case(persisted.id).tags == ["network", "studio-triage-retry-pending"]
    assert result[1].tags == ["studio-triage-paused-knowledge"]
    assert store.load_case(checkpoint_only.id).tags == ["studio-triage-paused-knowledge"]


def test_concurrent_jira_tag_updates_and_queue_refreshes_do_not_lose_worker_tags(
    tmp_path,
) -> None:
    database = tmp_path / "jira-tag-race.sqlite3"
    first_worker = LocalStore(database)
    second_worker = LocalStore(database)
    case = demo_cases()[0].model_copy(
        update={"id": "JSM-TAG-RACE", "tags": ["network"]}
    )
    first_worker.save_case(case)
    source_refresh = case.model_copy(update={"title": "Refreshed by Jira"})

    def perform(operation: tuple[str, str | int]) -> None:
        kind, value = operation
        if kind == "tag":
            store = first_worker if value == "studio-triage-retry-pending" else second_worker
            store.update_jira_triage_tag(case.id, str(value), True)
        else:
            second_worker.save_case(source_refresh)

    with ThreadPoolExecutor(max_workers=8) as workers:
        list(
            workers.map(
                perform,
                [
                    operation
                    for index in range(16)
                    for operation in (
                        ("tag", "studio-triage-retry-pending"),
                        ("refresh", index),
                        ("tag", "studio-triage-failed"),
                        ("refresh", index),
                    )
                ],
            )
        )

    stored = first_worker.load_case(case.id)
    assert stored is not None
    assert stored.title == "Refreshed by Jira"
    assert stored.tags == [
        "network",
        "studio-triage-failed",
        "studio-triage-retry-pending",
    ]

    first_worker.update_jira_triage_tag(
        case.id, "studio-triage-retry-pending", False
    )
    second_worker.save_case(source_refresh)
    stored_after_clear = first_worker.load_case(case.id)
    assert stored_after_clear is not None
    assert stored_after_clear.tags == ["network", "studio-triage-failed"]


def test_jira_local_tag_update_uses_durable_case_instead_of_stale_worker_cache(
    tmp_path, monkeypatch
) -> None:
    store = LocalStore(tmp_path / "jira-tag-cache.sqlite3")
    case = demo_cases()[0].model_copy(update={"tags": ["network"]})
    store.save_case(case)
    monkeypatch.setattr(main, "STATE_STORE", store)
    monkeypatch.setattr(
        main,
        "JIRA_LOCAL_TAGS",
        {case.id: {"studio-triage-stale-worker"}},
    )

    main._tag_local_case(case.id, "studio-triage-retry-pending", True)

    persisted = store.load_case(case.id)
    assert persisted is not None
    assert persisted.tags == ["network", "studio-triage-retry-pending"]
    assert main.JIRA_LOCAL_TAGS[case.id] == {"studio-triage-retry-pending"}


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
