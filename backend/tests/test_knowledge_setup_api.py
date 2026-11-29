from __future__ import annotations

import json

from app import main
from fastapi.testclient import TestClient


def _write_approved_knowledge(directory) -> None:
    (directory / "runbook.md").write_text(
        "# Synthetic runbook\nApproved sample guidance.", encoding="utf-8"
    )
    (directory / ".support-workflow-approved-sources.json").write_text(
        json.dumps(
            {
                "version": 1,
                "approved_sources": [
                    {
                        "path": "runbook.md",
                        "approval_status": "approved",
                        "owner_ref": "synthetic-test-owner",
                        "approved_at": "2026-11-27T12:00:00Z",
                        "approval_evidence_ref": "synthetic-test-record",
                    }
                ],
            }
        ),
        encoding="utf-8",
    )


def test_knowledge_folder_check_validates_candidate_without_saving_it(tmp_path, monkeypatch) -> None:
    _write_approved_knowledge(tmp_path)
    monkeypatch.setenv("KNOWLEDGE_PROVIDER", "confluence")
    monkeypatch.setenv("KNOWLEDGE_DIR", "C:/configured/current-folder")
    monkeypatch.setenv("SUPPORT_RUNNER_AUTH_ENABLED", "false")

    response = TestClient(main.app).post(
        "/api/setup/knowledge/check", json={"knowledge_dir": str(tmp_path)}
    )

    assert response.status_code == 200
    assert response.json() == {"status": "ready", "source_count": 1}
    assert "Approved sample guidance" not in response.text
    assert main.os.environ["KNOWLEDGE_DIR"] == "C:/configured/current-folder"


def test_knowledge_folder_check_reports_missing_or_invalid_candidates(tmp_path, monkeypatch) -> None:
    monkeypatch.setenv("KNOWLEDGE_PROVIDER", "local")
    monkeypatch.setenv("SUPPORT_RUNNER_AUTH_ENABLED", "false")
    client = TestClient(main.app)

    missing = client.post(
        "/api/setup/knowledge/check",
        json={"knowledge_dir": str(tmp_path / "does-not-exist")},
    )
    invalid = client.post(
        "/api/setup/knowledge/check", json={"knowledge_dir": str(tmp_path)}
    )

    assert missing.status_code == 200
    assert missing.json() == {"status": "directory_missing", "source_count": 0}
    assert invalid.status_code == 200
    assert invalid.json() == {"status": "manifest_invalid", "source_count": 0}


def test_knowledge_folder_check_rejects_blank_or_control_character_paths(monkeypatch) -> None:
    monkeypatch.setenv("KNOWLEDGE_PROVIDER", "local")
    monkeypatch.setenv("SUPPORT_RUNNER_AUTH_ENABLED", "false")
    client = TestClient(main.app)

    blank = client.post("/api/setup/knowledge/check", json={"knowledge_dir": "  "})
    control_character = client.post(
        "/api/setup/knowledge/check", json={"knowledge_dir": "C:/support/\x00runbooks"}
    )

    assert blank.status_code == 422
    assert control_character.status_code == 422


def test_setup_reports_file_managed_secrets_without_disclosing_paths_or_values(
    tmp_path, monkeypatch
) -> None:
    secret_path = tmp_path / "private-secret-file"
    secret_value = "synthetic-mounted-token"
    secret_path.write_text(secret_value, encoding="utf-8")
    monkeypatch.delenv("JSM_API_TOKEN", raising=False)
    monkeypatch.setenv("JSM_API_TOKEN_FILE", str(secret_path))
    monkeypatch.setenv("SUPPORT_RUNNER_AUTH_ENABLED", "false")

    response = TestClient(main.app).get("/api/setup")

    assert response.status_code == 200
    assert response.json()["jira_token_managed_by_file"] is True
    assert response.json()["jira_token_configured"] is True
    assert secret_value not in response.text
    assert str(secret_path) not in response.text


def test_setup_rejects_browser_replacement_for_file_managed_secret(
    tmp_path, monkeypatch
) -> None:
    secret_path = tmp_path / "private-secret-file"
    secret_path.write_text("synthetic-mounted-token", encoding="utf-8")
    monkeypatch.setenv("JSM_API_TOKEN", "synthetic-environment-secret")
    monkeypatch.setenv("JSM_API_TOKEN_FILE", str(secret_path))
    monkeypatch.setenv("SUPPORT_RUNNER_AUTH_ENABLED", "false")

    response = TestClient(main.app).put(
        "/api/setup", json={"jira_api_token": "replacement-token"}
    )

    assert response.status_code == 409
    assert "replacement-token" not in response.text
    assert "synthetic-environment-secret" not in response.text
    assert str(secret_path) not in response.text


def test_setup_fails_closed_without_disclosing_conflicting_secret_sources(
    tmp_path, monkeypatch
) -> None:
    secret_path = tmp_path / "private-secret-file"
    secret_value = "synthetic-mounted-token"
    secret_path.write_text(secret_value, encoding="utf-8")
    monkeypatch.setenv("JSM_API_TOKEN", "synthetic-environment-token")
    monkeypatch.setenv("JSM_API_TOKEN_FILE", str(secret_path))
    monkeypatch.setenv("SUPPORT_RUNNER_AUTH_ENABLED", "false")

    response = TestClient(main.app).get("/api/setup")

    assert response.status_code == 503
    assert secret_value not in response.text
    assert "synthetic-environment-token" not in response.text
    assert str(secret_path) not in response.text
