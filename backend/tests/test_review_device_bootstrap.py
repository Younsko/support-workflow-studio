from __future__ import annotations

import json
from datetime import UTC, datetime, timedelta
from types import SimpleNamespace

from app import review_device_bootstrap


def test_bootstrap_cli_binds_runner_and_outputs_one_short_lived_token(monkeypatch, capsys) -> None:
    identity = SimpleNamespace(workspace_id="a" * 32, runner_id="b" * 32)
    calls: dict[str, object] = {}

    class StoreStub:
        def bind_runner_identity(self, workspace_id: str, runner_id: str) -> None:
            calls["identity"] = (workspace_id, runner_id)

        def create_review_device_bootstrap_token(self, **values: object) -> None:
            calls["bootstrap"] = values

    monkeypatch.setattr(review_device_bootstrap.RunnerIdentity, "from_env", lambda: identity)
    monkeypatch.setattr(review_device_bootstrap, "configured_store", StoreStub)
    monkeypatch.setattr(review_device_bootstrap.secrets, "token_urlsafe", lambda _length: "T" * 64)

    assert review_device_bootstrap.main() == 0
    captured = capsys.readouterr()
    payload = json.loads(captured.out)
    assert payload["token"] == "T" * 64
    assert calls["identity"] == (identity.workspace_id, identity.runner_id)
    bootstrap = calls["bootstrap"]
    assert bootstrap["runner_id"] == identity.runner_id
    assert bootstrap["token"] == payload["token"]
    created_at = bootstrap["created_at"]
    expires_at = bootstrap["expires_at"]
    assert isinstance(created_at, datetime) and isinstance(expires_at, datetime)
    assert created_at.tzinfo is UTC and expires_at - created_at == timedelta(minutes=10)
    assert payload["expires_at"] == expires_at.isoformat()
    assert "Use this token once" in captured.err


def test_bootstrap_cli_fails_without_runner_identity(monkeypatch, capsys) -> None:
    monkeypatch.setattr(review_device_bootstrap.RunnerIdentity, "from_env", lambda: None)
    assert review_device_bootstrap.main() == 2
    captured = capsys.readouterr()
    assert captured.out == ""
    assert "SUPPORT_WORKSPACE_ID" in captured.err
