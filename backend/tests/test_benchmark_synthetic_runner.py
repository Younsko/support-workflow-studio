from __future__ import annotations

import os

import pytest
from scripts.benchmark_synthetic_runner import run_benchmark


@pytest.mark.parametrize(
    ("request_count", "client_workers"),
    [(0, 1), (2, 0), (2, 3), (1001, 1)],
)
def test_benchmark_rejects_invalid_workload_sizes(
    request_count: int, client_workers: int
) -> None:
    with pytest.raises(ValueError):
        run_benchmark(request_count, client_workers)


def test_synthetic_runner_benchmark_reports_restart_recovery(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setenv("JSM_API_TOKEN", "synthetic-test-secret")
    monkeypatch.setenv("OLLAMA_API_KEY_FILE", "C:/synthetic-test-secret-path")

    result = run_benchmark(request_count=2, client_workers=2)

    assert result["scope"] == "single local Uvicorn worker; synthetic tickets; demo provider; SQLite"
    assert result["load"]["http_status_counts"] == {"201": 2}  # type: ignore[index]
    assert result["recovery"]["replayed_completed_run_after_server_restart_with_cache_reset"] is True  # type: ignore[index]
    assert result["recovery"]["resumed_interrupted_run_from_checkpoint_after_restart"] is True  # type: ignore[index]
    assert result["recovery"]["interrupted_run_http_status"] == 503  # type: ignore[index]
    assert result["recovery"]["workflow_started_events_for_replayed_run"] == 1  # type: ignore[index]
    assert result["recovery"]["resumed_run_attempt_count"] == 2  # type: ignore[index]
    assert result["guardrails"]["external_model_calls"] == 0  # type: ignore[index]
    assert os.environ["JSM_API_TOKEN"] == "synthetic-test-secret"
    assert os.environ["OLLAMA_API_KEY_FILE"] == "C:/synthetic-test-secret-path"
