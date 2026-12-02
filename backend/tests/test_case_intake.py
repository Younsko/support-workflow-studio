from __future__ import annotations

from app import main
from app.store import LocalStore
from fastapi.testclient import TestClient


def test_local_ticket_intake_trims_fields_and_persists_case(tmp_path, monkeypatch) -> None:
    store = LocalStore(tmp_path / "intake.sqlite3")
    monkeypatch.setattr(main, "STATE_STORE", store)
    monkeypatch.setattr(main, "CASES", {})
    monkeypatch.setenv("SUPPORT_RUNNER_AUTH_ENABLED", "false")

    response = TestClient(main.app).post(
        "/api/cases",
        json={
            "title": "  Email access is unavailable  ",
            "requester": "  Sample User  ",
            "body": "  Sign-in fails with a synthetic error message.  ",
            "impact": "  One test account  ",
        },
    )

    assert response.status_code == 201, response.text
    case = response.json()
    assert case["title"] == "Email access is unavailable"
    assert case["requester"] == "Sample User"
    assert case["body"] == "Sign-in fails with a synthetic error message."
    assert case["impact"] == "One test account"
    assert case["source"] == "demo"
    assert case["tags"] == ["synthetic-lab"]
    persisted = LocalStore(tmp_path / "intake.sqlite3").load_case(case["id"])
    assert persisted is not None
    assert persisted.body == case["body"]


def test_local_ticket_intake_rejects_whitespace_only_required_fields(monkeypatch) -> None:
    monkeypatch.setenv("SUPPORT_RUNNER_AUTH_ENABLED", "false")
    client = TestClient(main.app)

    response = client.post(
        "/api/cases",
        json={
            "title": "    ",
            "requester": "  ",
            "body": "               ",
            "impact": "  ",
        },
    )

    assert response.status_code == 422


def test_remote_ticket_intake_redacts_content_from_runner_json_response(
    tmp_path, monkeypatch
) -> None:
    store = LocalStore(tmp_path / "private-intake.sqlite3")
    monkeypatch.setattr(main, "STATE_STORE", store)
    monkeypatch.setattr(main, "CASES", {})
    monkeypatch.setattr(main, "_private_browser_request", lambda _request: True)
    monkeypatch.setenv("SUPPORT_RUNNER_AUTH_ENABLED", "false")

    response = TestClient(main.app).post(
        "/api/cases",
        json={
            "title": "Private synthetic access issue",
            "requester": "Synthetic User",
            "body": "This synthetic request contains private test content.",
            "impact": "Synthetic account only",
        },
    )

    assert response.status_code == 201, response.text
    case = response.json()
    assert case["title"] == ""
    assert case["requester"] == ""
    assert case["body"] == ""
    assert case["impact"] == ""
    assert case["external_key"] is None
    assert "private test content" not in response.text
    persisted = store.load_case(case["id"])
    assert persisted is not None
    assert persisted.body == "This synthetic request contains private test content."
