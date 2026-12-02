"""Start the loopback-only synthetic demo; saved services need explicit opt-in."""

from __future__ import annotations

import argparse
import os
import socket
import subprocess
import sys
from collections.abc import Mapping
from pathlib import Path

BACKEND_DIRECTORY = Path(__file__).resolve().parents[1]
if str(BACKEND_DIRECTORY) not in sys.path:
    sys.path.insert(0, str(BACKEND_DIRECTORY))

from scripts.synthetic_environment import remove_secret_environment

_CLEARED_ENVIRONMENT = (
    "MODEL_API_KEY",
    "MODEL_API_KEY_FILE",
    "MODEL_BASE_URL",
    "MODEL_API_KEY_SCOPE",
    "MODEL_NAME",
    "GROQ_API_KEY",
    "GROQ_API_KEY_FILE",
    "ANTHROPIC_API_KEY",
    "ANTHROPIC_API_KEY_FILE",
    "OLLAMA_API_KEY",
    "OLLAMA_API_KEY_FILE",
    "ALLOW_EXTERNAL_TICKET_INFERENCE",
    "MODEL_CONSENT_SCOPE",
    "PRIVATE_LOCAL_MODE",
    "SUPPORT_WORKFLOW_DATABASE_URL",
    "SUPPORT_RUNNER_AUTH_ENABLED",
    "SUPPORT_CONTROL_PLANE_RUNNER_TOKEN",
    "SUPPORT_RUNNER_AUDIT_HASH_KEY",
    "SUPPORT_CONTROL_PLANE_API_URL",
    "SUPPORT_WORKSPACE_ID",
    "SUPPORT_RUNNER_ID",
    "JSM_BASE_URL",
    "JSM_USER_EMAIL",
    "JSM_API_TOKEN",
    "JSM_API_TOKEN_FILE",
    "JSM_SERVICE_DESK_ID",
    "JSM_QUEUE_ID",
    "JSM_AUTO_TRIAGE_NEW_TICKETS",
    "SERVICENOW_BASE_URL",
    "SERVICENOW_CLIENT_ID",
    "SERVICENOW_CLIENT_SECRET",
    "SERVICENOW_CLIENT_SECRET_FILE",
    "SERVICENOW_ASSIGNMENT_GROUP_SYS_ID",
    "SERVICENOW_OAUTH_SCOPE",
    "CONFLUENCE_BASE_URL",
    "CONFLUENCE_USER_EMAIL",
    "CONFLUENCE_API_TOKEN",
    "CONFLUENCE_API_TOKEN_FILE",
    "CONFLUENCE_API_TOKEN_SCOPE",
    "CONFLUENCE_SPACE_KEYS",
    "CONFLUENCE_TICKET_SEARCH_ALLOWED",
    "CONFLUENCE_SEARCH_CONSENT_SCOPE",
    "COUNCIL_PROVIDER",
    "COUNCIL_MODEL",
    "COUNCIL_API_KEY",
    "COUNCIL_API_KEY_FILE",
    "COUNCIL_BASE_URL",
    "COUNCIL_API_KEY_SCOPE",
    "ALLOW_COUNCIL_EXTERNAL_TICKET_INFERENCE",
    "COUNCIL_CONSENT_SCOPE",
    "JUDGE_PROVIDER",
    "JUDGE_MODEL",
    "JUDGE_API_KEY",
    "JUDGE_API_KEY_FILE",
    "JUDGE_BASE_URL",
    "JUDGE_API_KEY_SCOPE",
    "ALLOW_JUDGE_EXTERNAL_TICKET_INFERENCE",
    "JUDGE_CONSENT_SCOPE",
)


def build_demo_environment(
    repository_root: Path,
    source_environment: Mapping[str, str],
    *,
    use_saved_settings: bool,
    state_directory: Path | None = None,
) -> tuple[dict[str, str], bool]:
    demo_state_directory = state_directory or repository_root / ".local" / "demo"
    demo_state_directory.mkdir(parents=True, exist_ok=True)

    environment = dict(source_environment)
    remove_secret_environment(environment)
    for name in _CLEARED_ENVIRONMENT:
        environment[name] = ""
    environment.update(
        {
            "MODEL_PROVIDER": "demo",
            "ALLOW_EXTERNAL_TICKET_INFERENCE": "false",
            "KNOWLEDGE_PROVIDER": "local",
            "KNOWLEDGE_DIR": "",
            "JSM_AUTO_TRIAGE_NEW_TICKETS": "false",
            "PRIVATE_LOCAL_MODE": "false",
            "SUPPORT_RUNNER_AUTH_ENABLED": "false",
            "SUPPORT_WORKFLOW_DATABASE_URL": "",
            "SUPPORT_WORKFLOW_ENV_PATH": str(demo_state_directory / "settings.env"),
            "SUPPORT_WORKFLOW_DB_PATH": str(demo_state_directory / "state.sqlite3"),
        }
    )
    settings_path = demo_state_directory / "settings.env"
    using_saved_settings = False
    if use_saved_settings and settings_path.is_file():
        from dotenv import dotenv_values

        saved_settings = {
            name: value
            for name, value in dotenv_values(settings_path).items()
            if value is not None
        }
        environment.update(saved_settings)
        environment.update(
            {
                "PRIVATE_LOCAL_MODE": "false",
                "SUPPORT_RUNNER_AUTH_ENABLED": "false",
                "SUPPORT_CONTROL_PLANE_RUNNER_TOKEN": "",
                "SUPPORT_CONTROL_PLANE_API_URL": "",
                "SUPPORT_WORKSPACE_ID": "",
                "SUPPORT_RUNNER_ID": "",
                "SUPPORT_WORKFLOW_DATABASE_URL": "",
                "JSM_AUTO_TRIAGE_NEW_TICKETS": "false",
                "SUPPORT_WORKFLOW_DB_PATH": str(demo_state_directory / "state.sqlite3"),
                "SUPPORT_WORKFLOW_ENV_PATH": str(settings_path),
            }
        )
        using_saved_settings = bool(saved_settings)

    return environment, using_saved_settings


def project_python(repository_root: Path, current_executable: Path) -> Path:
    """Prefer an already-created project environment without creating or installing one."""
    virtual_environment = repository_root / ".venv"
    candidates = (
        virtual_environment / "Scripts" / "python.exe",
        virtual_environment / "bin" / "python",
    )
    for candidate in candidates:
        if candidate.is_file() and candidate.resolve() != current_executable.resolve():
            return candidate
    return current_executable


def bind_loopback_socket(port: int) -> socket.socket | None:
    """Reserve the demo loopback port so another process cannot take it."""
    server_socket = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
    try:
        server_socket.bind(("127.0.0.1", port))
        # Uvicorn receives this already-bound socket instead of creating one
        # from host/port. Put it into listening state before handing it over.
        server_socket.listen(socket.SOMAXCONN)
    except OSError:
        server_socket.close()
        return None
    return server_socket


def select_demo_socket(
    requested_port: int, *, auto_fallback: bool
) -> socket.socket | None:
    """Reserve a loopback socket on the requested or next available port."""
    ports = (
        range(requested_port, min(requested_port + 100, 65536))
        if auto_fallback
        else (requested_port,)
    )
    return next(
        (server_socket for port in ports if (server_socket := bind_loopback_socket(port))),
        None,
    )


def main() -> int:
    repository_root = Path(__file__).resolve().parents[2]
    selected_python = project_python(repository_root, Path(sys.executable))
    if selected_python.resolve() != Path(sys.executable).resolve():
        return subprocess.run(
            [str(selected_python), str(Path(__file__).resolve()), *sys.argv[1:]],
            cwd=repository_root,
            check=False,
        ).returncode

    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument(
        "--port",
        type=int,
        default=None,
        help="Loopback port to use (default: 8000; if occupied, the launcher selects the next free port).",
    )
    parser.add_argument(
        "--use-saved-settings",
        action="store_true",
        help="Load settings.env from the selected state directory; this can enable external requests.",
    )
    parser.add_argument(
        "--state-directory",
        type=Path,
        default=None,
        help="Use a separate directory for demo settings and SQLite data (default: .local/demo).",
    )
    args = parser.parse_args()
    requested_port = 8000 if args.port is None else args.port
    if not 1 <= requested_port <= 65535:
        parser.error("--port must be between 1 and 65535")
    listener = select_demo_socket(requested_port, auto_fallback=args.port is None)
    if listener is None:
        if args.port is None:
            parser.error("No free loopback port was found between 8000 and 8099.")
        parser.error(f"Loopback port {requested_port} is already in use; choose another with --port.")
    port = int(listener.getsockname()[1])
    if port != requested_port:
        print(
            f"Loopback port {requested_port} is unavailable; using {port} instead.",
            flush=True,
        )

    environment, using_saved_settings = build_demo_environment(
        repository_root,
        os.environ,
        use_saved_settings=args.use_saved_settings,
        state_directory=(
            args.state_directory.resolve()
            if args.state_directory is not None
            else None
        ),
    )
    if args.use_saved_settings and not using_saved_settings:
        print("No saved demo settings were found; starting in Demo mode.", flush=True)

    print(f"Starting the synthetic demo at http://127.0.0.1:{port}", flush=True)
    print(f"Demo database: {environment['SUPPORT_WORKFLOW_DB_PATH']}", flush=True)
    print(
        (
            "Saved settings are active; they can enable external requests. Review each destination and consent before running tickets."
            if using_saved_settings
            else "No ITSM, remote knowledge, model, or control-plane connection is enabled."
        ),
        flush=True,
    )
    print("Press Ctrl+C to stop the local server.", flush=True)
    try:
        os.environ.update(environment)
        import uvicorn

        backend_directory = str(repository_root / "backend")
        if backend_directory not in sys.path:
            sys.path.insert(0, backend_directory)
        from app.main import app

        config = uvicorn.Config(
            app,
            host="127.0.0.1",
            port=port,
        )
        uvicorn.Server(config).run(sockets=[listener])
        return 0
    finally:
        listener.close()


if __name__ == "__main__":
    raise SystemExit(main())
