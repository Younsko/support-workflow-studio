from __future__ import annotations

import socket
from pathlib import Path

from scripts.run_demo import (
    bind_loopback_socket,
    build_demo_environment,
    project_python,
    select_demo_socket,
)


def test_default_demo_port_uses_the_next_available_loopback_port(
    monkeypatch,
) -> None:
    checked: list[int] = []

    class FakeSocket:
        def __init__(self, port: int) -> None:
            self.port = port
            self.closed = False

        def getsockname(self) -> tuple[str, int]:
            return "127.0.0.1", self.port

        def close(self) -> None:
            self.closed = True

    def reserve(port: int) -> FakeSocket | None:
        checked.append(port)
        return FakeSocket(port) if port == 8002 else None

    monkeypatch.setattr("scripts.run_demo.bind_loopback_socket", reserve)

    selected = select_demo_socket(8000, auto_fallback=True)
    assert selected is not None
    assert selected.getsockname() == ("127.0.0.1", 8002)
    assert checked == [8000, 8001, 8002]
    selected.close()
    assert selected.closed


def test_loopback_socket_is_listening_before_handoff_to_uvicorn() -> None:
    listener = bind_loopback_socket(0)
    assert listener is not None
    try:
        assert listener.getsockopt(socket.SOL_SOCKET, socket.SO_ACCEPTCONN) == 1
    finally:
        listener.close()


def test_explicit_demo_port_fails_instead_of_silently_selecting_another(
    monkeypatch,
) -> None:
    checked: list[int] = []

    def unavailable(port: int) -> None:
        checked.append(port)

    monkeypatch.setattr("scripts.run_demo.bind_loopback_socket", unavailable)

    assert select_demo_socket(8018, auto_fallback=False) is None
    assert checked == [8018]


def test_demo_launcher_reuses_existing_project_virtual_environment(
    tmp_path: Path,
) -> None:
    environment_python = tmp_path / ".venv" / "Scripts" / "python.exe"
    environment_python.parent.mkdir(parents=True)
    environment_python.touch()

    assert project_python(tmp_path, tmp_path / "system-python.exe") == environment_python


def test_demo_launcher_falls_back_to_current_python_when_no_environment_exists(
    tmp_path: Path,
) -> None:
    current_python = tmp_path / "system-python.exe"

    assert project_python(tmp_path, current_python) == current_python


def test_demo_launcher_clears_inherited_connections_and_uses_local_state(
    tmp_path: Path,
) -> None:
    state_directory = tmp_path / ".local" / "demo"
    environment, saved_settings_loaded = build_demo_environment(
        tmp_path,
        {
            "MODEL_PROVIDER": "anthropic",
            "MODEL_API_KEY": "synthetic-inherited-key",
            "MODEL_API_KEY_FILE": "/run/secrets/model_api_key",
            "GROQ_API_KEY_FILE": "/run/secrets/groq_api_key",
            "ANTHROPIC_API_KEY_FILE": "/run/secrets/anthropic_api_key",
            "OLLAMA_API_KEY_FILE": "/run/secrets/ollama_api_key",
            "JSM_BASE_URL": "https://example.atlassian.net",
            "JSM_API_TOKEN": "synthetic-inherited-token",
            "JSM_API_TOKEN_FILE": "/run/secrets/jsm_api_token",
            "CONFLUENCE_API_TOKEN": "synthetic-confluence-token",
            "CONFLUENCE_API_TOKEN_FILE": "/run/secrets/confluence_api_token",
            "SERVICENOW_CLIENT_SECRET_FILE": "/run/secrets/servicenow_client_secret",
            "COUNCIL_API_KEY_FILE": "/run/secrets/council_api_key",
            "JUDGE_API_KEY_FILE": "/run/secrets/judge_api_key",
            "KNOWLEDGE_DIR": "C:/private/knowledge",
            "SUPPORT_CONTROL_PLANE_RUNNER_TOKEN": "synthetic-runner-token",
            "SUPPORT_RUNNER_AUDIT_HASH_KEY": "synthetic-audit-secret",
            "GITHUB_TOKEN": "synthetic-github-token",
            "AWS_SESSION_TOKEN": "synthetic-aws-session-token",
        },
        use_saved_settings=False,
    )

    assert not saved_settings_loaded
    assert environment["MODEL_PROVIDER"] == "demo"
    assert environment["MODEL_API_KEY"] == ""
    assert environment["MODEL_API_KEY_FILE"] == ""
    for name in (
        "GROQ_API_KEY_FILE",
        "ANTHROPIC_API_KEY_FILE",
        "OLLAMA_API_KEY_FILE",
        "CONFLUENCE_API_TOKEN_FILE",
        "SERVICENOW_CLIENT_SECRET_FILE",
        "COUNCIL_API_KEY_FILE",
        "JUDGE_API_KEY_FILE",
        "SUPPORT_RUNNER_AUDIT_HASH_KEY",
    ):
        assert environment[name] == ""
    assert environment["JSM_BASE_URL"] == ""
    assert environment["JSM_API_TOKEN"] == ""
    assert environment["JSM_API_TOKEN_FILE"] == ""
    assert environment["CONFLUENCE_API_TOKEN"] == ""
    assert environment["KNOWLEDGE_DIR"] == ""
    assert environment["SUPPORT_CONTROL_PLANE_RUNNER_TOKEN"] == ""
    assert "GITHUB_TOKEN" not in environment
    assert "AWS_SESSION_TOKEN" not in environment
    assert environment["SUPPORT_WORKFLOW_DATABASE_URL"] == ""
    assert environment["SUPPORT_RUNNER_AUTH_ENABLED"] == "false"
    assert Path(environment["SUPPORT_WORKFLOW_DB_PATH"]) == state_directory / "state.sqlite3"
    assert Path(environment["SUPPORT_WORKFLOW_ENV_PATH"]) == state_directory / "settings.env"


def test_demo_launcher_can_use_a_separate_state_directory(
    tmp_path: Path,
) -> None:
    state_directory = tmp_path / "isolated-demo-run"

    environment, saved_settings_loaded = build_demo_environment(
        tmp_path / "repository",
        {},
        use_saved_settings=False,
        state_directory=state_directory,
    )

    assert not saved_settings_loaded
    assert state_directory.is_dir()
    assert Path(environment["SUPPORT_WORKFLOW_DB_PATH"]) == state_directory / "state.sqlite3"
    assert Path(environment["SUPPORT_WORKFLOW_ENV_PATH"]) == state_directory / "settings.env"


def test_demo_launcher_requires_explicit_opt_in_to_saved_connectors(
    tmp_path: Path,
) -> None:
    state_directory = tmp_path / ".local" / "demo"
    state_directory.mkdir(parents=True)
    (state_directory / "settings.env").write_text(
        "MODEL_PROVIDER=openai-compatible\n"
        "MODEL_API_KEY=synthetic-saved-key\n"
        "JSM_BASE_URL=https://sandbox.atlassian.net\n"
        "JSM_API_TOKEN=synthetic-saved-token\n"
        "SUPPORT_WORKFLOW_DATABASE_URL=postgresql://ignored.example/demo\n",
        encoding="utf-8",
    )

    safe_environment, safe_mode_loaded = build_demo_environment(
        tmp_path, {}, use_saved_settings=False
    )
    connected_environment, saved_settings_loaded = build_demo_environment(
        tmp_path, {}, use_saved_settings=True
    )

    assert not safe_mode_loaded
    assert safe_environment["MODEL_PROVIDER"] == "demo"
    assert safe_environment["MODEL_API_KEY"] == ""
    assert safe_environment["JSM_API_TOKEN"] == ""
    assert saved_settings_loaded
    assert connected_environment["MODEL_PROVIDER"] == "openai-compatible"
    assert connected_environment["MODEL_API_KEY"] == "synthetic-saved-key"
    assert connected_environment["JSM_BASE_URL"] == "https://sandbox.atlassian.net"
    assert connected_environment["JSM_API_TOKEN"] == "synthetic-saved-token"
    assert connected_environment["SUPPORT_WORKFLOW_DATABASE_URL"] == ""
    assert Path(connected_environment["SUPPORT_WORKFLOW_DB_PATH"]) == state_directory / "state.sqlite3"
    assert connected_environment["SUPPORT_RUNNER_AUTH_ENABLED"] == "false"


def test_demo_launcher_profile_serves_only_synthetic_cases(
    tmp_path: Path, monkeypatch
) -> None:
    environment, saved_settings_loaded = build_demo_environment(
        tmp_path,
        {},
        use_saved_settings=False,
    )
    for name in (
        "MODEL_PROVIDER",
        "MODEL_API_KEY",
        "MODEL_BASE_URL",
        "GROQ_API_KEY",
        "ANTHROPIC_API_KEY",
        "OLLAMA_API_KEY",
        "ALLOW_EXTERNAL_TICKET_INFERENCE",
        "PRIVATE_LOCAL_MODE",
        "SUPPORT_WORKFLOW_DATABASE_URL",
        "SUPPORT_WORKFLOW_DB_PATH",
        "SUPPORT_WORKFLOW_ENV_PATH",
        "SUPPORT_RUNNER_AUTH_ENABLED",
        "SUPPORT_CONTROL_PLANE_RUNNER_TOKEN",
        "SUPPORT_CONTROL_PLANE_API_URL",
        "JSM_BASE_URL",
        "JSM_API_TOKEN",
        "JSM_AUTO_TRIAGE_NEW_TICKETS",
        "SERVICENOW_BASE_URL",
        "SERVICENOW_CLIENT_SECRET",
        "CONFLUENCE_BASE_URL",
        "CONFLUENCE_API_TOKEN",
    ):
        monkeypatch.setenv(name, environment[name])

    from app.main import app
    from fastapi.testclient import TestClient

    with TestClient(app) as client:
        health = client.get("/api/health")
        cases = client.get("/api/cases")

    assert not saved_settings_loaded
    assert health.status_code == 200
    assert health.json()["provider"] == "demo"
    assert health.json()["provider_mode"] == "demo"
    assert cases.status_code == 200
    assert cases.json()
    assert all(case["source"] == "demo" for case in cases.json())


def test_synthetic_workflow_smoke_is_repeatable_on_the_same_store(
    tmp_path: Path, monkeypatch, capsys
) -> None:
    environment, _ = build_demo_environment(
        tmp_path,
        {},
        use_saved_settings=False,
        state_directory=tmp_path / ".local" / "demo",
    )
    for name in (
        "MODEL_PROVIDER",
        "MODEL_API_KEY",
        "MODEL_BASE_URL",
        "GROQ_API_KEY",
        "ANTHROPIC_API_KEY",
        "OLLAMA_API_KEY",
        "ALLOW_EXTERNAL_TICKET_INFERENCE",
        "PRIVATE_LOCAL_MODE",
        "SUPPORT_WORKFLOW_DATABASE_URL",
        "SUPPORT_WORKFLOW_DB_PATH",
        "SUPPORT_WORKFLOW_ENV_PATH",
        "SUPPORT_RUNNER_AUTH_ENABLED",
        "JSM_BASE_URL",
        "JSM_API_TOKEN",
        "SERVICENOW_BASE_URL",
        "SERVICENOW_CLIENT_SECRET",
        "CONFLUENCE_BASE_URL",
        "CONFLUENCE_API_TOKEN",
    ):
        monkeypatch.setenv(name, environment[name])

    import scripts.smoke_demo_workflow as smoke
    from app.main import app
    from fastapi.testclient import TestClient

    run_case_ids: list[str] = []
    with TestClient(app) as client:
        def request_json(
            base_url: str,
            path: str,
            *,
            method: str = "GET",
            body: object | None = None,
            expected: int = 200,
        ) -> object:
            response = client.request(method, path, json=body)
            assert response.status_code == expected, response.text
            if method == "POST" and path.endswith("/runs"):
                assert isinstance(body, dict)
                run_case_ids.append(str(body["case_id"]))
            return response.json()

        monkeypatch.setattr(smoke, "request_json", request_json)
        smoke.run_smoke("http://testserver")
        smoke.run_smoke("http://testserver")

    assert len(run_case_ids) == 2
    assert len(set(run_case_ids)) == 2
    assert capsys.readouterr().out.count("Packaged runner smoke passed") == 2
