"""Subprocess managers and CLI helpers for opaque-box E2E tests."""

from __future__ import annotations

import contextlib
import os
import secrets
import socket
import ssl
import subprocess
import sys
import time
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any
from urllib.parse import urlsplit, urlunsplit

import httpx
from cryptography.hazmat.primitives import serialization
from cryptography.hazmat.primitives.asymmetric import rsa

from .tls_ca import EphemeralTLSBundle

REPO_ROOT = Path(__file__).resolve().parents[2]
BACKEND_DIR = REPO_ROOT / "backend"


def python_executable() -> str:
    venv_py = REPO_ROOT / ".venv" / "Scripts" / "python.exe"
    if venv_py.exists():
        return str(venv_py)
    venv_unix = REPO_ROOT / ".venv" / "bin" / "python"
    if venv_unix.exists():
        return str(venv_unix)
    return sys.executable


def free_tcp_port() -> int:
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as sock:
        sock.bind(("127.0.0.1", 0))
        return int(sock.getsockname()[1])


def clean_subprocess_env(
    extra_env: dict[str, str] | None = None,
    *,
    tls_bundle: EphemeralTLSBundle | None = None,
) -> dict[str, str]:
    """Build a clean child environment without inheriting host app secrets or proxies."""
    keep_keys = (
        "PATH",
        "SYSTEMROOT",
        "COMSPEC",
        "PATHEXT",
        "WINDIR",
        "TEMP",
        "TMP",
        "USERPROFILE",
        "HOME",
        "LANG",
        "LC_ALL",
        "OS",
        "PROCESSOR_ARCHITECTURE",
        "NUMBER_OF_PROCESSORS",
    )
    env = {k: os.environ[k] for k in keep_keys if k in os.environ}
    env["PYTHONUTF8"] = "1"
    env["NO_PROXY"] = "127.0.0.1,localhost"
    env["no_proxy"] = "127.0.0.1,localhost"

    py_paths: list[str] = []
    if tls_bundle is not None:
        py_paths.append(str(tls_bundle.sitecustomize_dir))
        env["SSL_CERT_FILE"] = str(tls_bundle.ca_bundle_pem)
        env["SWS_E2E_CA_BUNDLE"] = str(tls_bundle.ca_bundle_pem)
    py_paths.append(str(BACKEND_DIR))
    env["PYTHONPATH"] = os.pathsep.join(py_paths)

    if extra_env:
        env.update(extra_env)
    return env


def wait_for_http_ready(
    url: str,
    *,
    timeout_seconds: float = 20.0,
    ca_bundle: Path | None = None,
    proc: subprocess.Popen[str] | None = None,
) -> None:
    deadline = time.monotonic() + timeout_seconds
    verify: ssl.SSLContext | bool = (
        ssl.create_default_context(cafile=str(ca_bundle)) if ca_bundle is not None else True
    )
    last_error = ""
    while time.monotonic() < deadline:
        if proc is not None and proc.poll() is not None:
            raise RuntimeError(f"Process exited prematurely with code {proc.returncode}")
        try:
            with httpx.Client(verify=verify, trust_env=False, timeout=1.5) as client:
                resp = client.get(url)
                if resp.status_code == 200:
                    return
                last_error = f"HTTP {resp.status_code}: {resp.text[:200]}"
        except httpx.HTTPError as exc:
            last_error = f"{type(exc).__name__}: {exc}"
        time.sleep(0.15)
    raise TimeoutError(f"Timed out waiting for {url} ({last_error})")


def _terminate_process(proc: subprocess.Popen[str] | None) -> None:
    if proc is None or proc.poll() is not None:
        return
    proc.terminate()
    try:
        proc.wait(timeout=6)
    except subprocess.TimeoutExpired:
        proc.kill()
        proc.wait(timeout=4)


@dataclass
class RunnerProcess:
    work_dir: Path
    db_path: Path
    env_path: Path
    port: int
    use_https: bool = False
    tls_bundle: EphemeralTLSBundle | None = None
    extra_env: dict[str, str] = field(default_factory=dict)
    proc: subprocess.Popen[str] | None = None
    log_path: Path = field(init=False)
    _log_fh: Any = field(default=None, init=False, repr=False)

    def __post_init__(self) -> None:
        self.work_dir.mkdir(parents=True, exist_ok=True)
        self.log_path = self.work_dir / "runner.log"

    @property
    def base_url(self) -> str:
        scheme = "https" if self.use_https else "http"
        return f"{scheme}://127.0.0.1:{self.port}"

    def client(self, *, timeout: float = 30.0) -> httpx.Client:
        verify: ssl.SSLContext | bool = (
            ssl.create_default_context(cafile=str(self.tls_bundle.ca_bundle_pem))
            if self.use_https and self.tls_bundle
            else True
        )
        return httpx.Client(
            base_url=self.base_url,
            verify=verify,
            trust_env=False,
            timeout=timeout,
        )

    def start(self, *, extra_env: dict[str, str] | None = None) -> None:
        if self.proc is not None and self.proc.poll() is None:
            return
        merged = {
            "SUPPORT_WORKFLOW_DB_PATH": str(self.db_path),
            "SUPPORT_WORKFLOW_ENV_PATH": str(self.env_path),
            **self.extra_env,
            **(extra_env or {}),
        }
        env = clean_subprocess_env(merged, tls_bundle=self.tls_bundle)
        cmd = [
            python_executable(),
            "-m",
            "uvicorn",
            "app.main:app",
            "--app-dir",
            str(BACKEND_DIR),
            "--host",
            "127.0.0.1",
            "--port",
            str(self.port),
        ]
        if self.use_https:
            assert self.tls_bundle is not None
            cmd.extend(
                [
                    "--ssl-certfile",
                    str(self.tls_bundle.leaf_chain_pem),
                    "--ssl-keyfile",
                    str(self.tls_bundle.leaf_key_pem),
                ]
            )
        self._log_fh = self.log_path.open("a", encoding="utf-8")
        self.proc = subprocess.Popen(
            cmd,
            cwd=str(REPO_ROOT),
            env=env,
            stdout=self._log_fh,
            stderr=subprocess.STDOUT,
            text=True,
        )
        try:
            wait_for_http_ready(
                f"{self.base_url}/health/ready",
                ca_bundle=self.tls_bundle.ca_bundle_pem if self.tls_bundle else None,
                proc=self.proc,
            )
        except Exception:
            self.stop()
            raise

    def stop(self) -> None:
        _terminate_process(self.proc)
        self.proc = None
        if self._log_fh is not None:
            self._log_fh.close()
            self._log_fh = None

    def kill(self) -> None:
        if self.proc is not None and self.proc.poll() is None:
            self.proc.kill()
            self.proc.wait(timeout=5)
        self.proc = None
        if self._log_fh is not None:
            self._log_fh.close()
            self._log_fh = None

    def restart(self, *, new_port: bool = False, extra_env: dict[str, str] | None = None) -> None:
        self.stop()
        if new_port:
            self.port = free_tcp_port()
        self.start(extra_env=extra_env)

    def read_logs(self) -> str:
        if not self.log_path.exists():
            return ""
        return self.log_path.read_text(encoding="utf-8", errors="replace")


@dataclass
class DemoLauncherProcess:
    state_dir: Path
    port: int
    proc: subprocess.Popen[str] | None = None
    log_path: Path = field(init=False)
    _log_fh: Any = field(default=None, init=False, repr=False)

    def __post_init__(self) -> None:
        self.state_dir.mkdir(parents=True, exist_ok=True)
        self.log_path = self.state_dir / "run_demo.log"

    @property
    def base_url(self) -> str:
        return f"http://127.0.0.1:{self.port}"

    def start(self) -> None:
        env = clean_subprocess_env()
        cmd = [
            python_executable(),
            str(REPO_ROOT / "backend" / "scripts" / "run_demo.py"),
            "--port",
            str(self.port),
            "--state-directory",
            str(self.state_dir),
        ]
        self._log_fh = self.log_path.open("w", encoding="utf-8")
        self.proc = subprocess.Popen(
            cmd,
            cwd=str(REPO_ROOT),
            env=env,
            stdout=self._log_fh,
            stderr=subprocess.STDOUT,
            text=True,
        )
        try:
            wait_for_http_ready(f"{self.base_url}/health/ready", proc=self.proc)
        except Exception:
            self.stop()
            raise

    def stop(self) -> None:
        _terminate_process(self.proc)
        self.proc = None
        if self._log_fh is not None:
            self._log_fh.close()
            self._log_fh = None


def postgres_base_url() -> str | None:
    return (
        os.environ.get("E2E_POSTGRES_URL", "").strip()
        or os.environ.get("POSTGRES_TEST_URL", "").strip()
        or None
    )


def create_isolated_postgres_db(admin_dsn: str, db_name: str) -> str:
    import psycopg

    parsed = urlsplit(admin_dsn)
    admin_db_dsn = urlunsplit((parsed.scheme, parsed.netloc, "/postgres", parsed.query, ""))
    with psycopg.connect(admin_db_dsn, autocommit=True) as conn:
        conn.execute(f'CREATE DATABASE "{db_name}"')
    return urlunsplit((parsed.scheme, parsed.netloc, f"/{db_name}", parsed.query, ""))


def drop_isolated_postgres_db(admin_dsn: str, db_name: str) -> None:
    import psycopg

    parsed = urlsplit(admin_dsn)
    admin_db_dsn = urlunsplit((parsed.scheme, parsed.netloc, "/postgres", parsed.query, ""))
    with psycopg.connect(admin_db_dsn, autocommit=True) as conn:
        conn.execute(
            "SELECT pg_terminate_backend(pid) FROM pg_stat_activity WHERE datname = %s AND pid <> pg_backend_pid()",
            (db_name,),
        )
        conn.execute(f'DROP DATABASE IF EXISTS "{db_name}"')


@dataclass
class ControlPlaneProcess:
    work_dir: Path
    port: int
    tls_bundle: EphemeralTLSBundle
    oidc_issuer: str
    oidc_jwks_uri: str
    oidc_client_id: str
    oidc_audience: str
    admin_postgres_url: str
    db_name: str = field(init=False)
    db_url: str = field(init=False)
    proc: subprocess.Popen[str] | None = None
    log_path: Path = field(init=False)
    _log_fh: Any = field(default=None, init=False, repr=False)

    def __post_init__(self) -> None:
        self.work_dir.mkdir(parents=True, exist_ok=True)
        self.log_path = self.work_dir / "control_plane.log"
        self.db_name = f"sws_e2e_cp_{secrets.token_hex(6)}"
        self.db_url = create_isolated_postgres_db(self.admin_postgres_url, self.db_name)

    @property
    def base_url(self) -> str:
        return f"https://127.0.0.1:{self.port}"

    def client(self, *, timeout: float = 30.0) -> httpx.Client:
        return httpx.Client(
            base_url=self.base_url,
            verify=ssl.create_default_context(cafile=str(self.tls_bundle.ca_bundle_pem)),
            trust_env=False,
            timeout=timeout,
        )

    def start(self) -> None:
        signing_key = rsa.generate_private_key(public_exponent=65537, key_size=2048)
        signing_pem = self.work_dir / "cp-session-signing.pem"
        signing_pem.write_bytes(
            signing_key.private_bytes(
                serialization.Encoding.PEM,
                serialization.PrivateFormat.PKCS8,
                serialization.NoEncryption(),
            )
        )
        audit_key_file = self.work_dir / "cp-audit-hash.key"
        audit_key_file.write_text(secrets.token_hex(32), encoding="utf-8")
        db_url_file = self.work_dir / "cp-db-url.txt"
        db_url_file.write_text(self.db_url, encoding="utf-8")

        env = clean_subprocess_env(
            {
                "SUPPORT_CONTROL_PLANE_DATABASE_URL_FILE": str(db_url_file),
                "CONTROL_PLANE_AUDIT_HASH_KEY_FILE": str(audit_key_file),
                "CONTROL_PLANE_OIDC_ISSUER": self.oidc_issuer,
                "CONTROL_PLANE_OIDC_AUDIENCE": self.oidc_audience,
                "CONTROL_PLANE_OIDC_JWKS_URI": self.oidc_jwks_uri,
                "CONTROL_PLANE_OIDC_CLIENT_ID": self.oidc_client_id,
                "CONTROL_PLANE_OIDC_REDIRECT_URI": f"{self.base_url}/control-plane.html",
                "CONTROL_PLANE_ALLOWED_ORIGINS": self.base_url,
                "CONTROL_PLANE_SESSION_ISSUER": f"{self.base_url}/runner-sessions",
                "CONTROL_PLANE_SESSION_KEY_ID": "cp-e2e-key-1",
                "CONTROL_PLANE_SESSION_SIGNING_PRIVATE_KEY_PEM_FILE": str(signing_pem),
                "CONTROL_PLANE_ENVIRONMENT": "development",
                "CONTROL_PLANE_ALLOW_MANUAL_INVITES": "true",
            },
            tls_bundle=self.tls_bundle,
        )
        cmd = [
            python_executable(),
            "-m",
            "uvicorn",
            "app.control_plane.api:app",
            "--app-dir",
            str(BACKEND_DIR),
            "--host",
            "127.0.0.1",
            "--port",
            str(self.port),
            "--ssl-certfile",
            str(self.tls_bundle.leaf_chain_pem),
            "--ssl-keyfile",
            str(self.tls_bundle.leaf_key_pem),
        ]
        self._log_fh = self.log_path.open("a", encoding="utf-8")
        self.proc = subprocess.Popen(
            cmd,
            cwd=str(REPO_ROOT),
            env=env,
            stdout=self._log_fh,
            stderr=subprocess.STDOUT,
            text=True,
        )
        try:
            wait_for_http_ready(
                f"{self.base_url}/health/ready",
                ca_bundle=self.tls_bundle.ca_bundle_pem,
                proc=self.proc,
            )
        except Exception:
            self.stop()
            raise

    def stop(self) -> None:
        _terminate_process(self.proc)
        self.proc = None
        if self._log_fh is not None:
            self._log_fh.close()
            self._log_fh = None

    def close(self) -> None:
        self.stop()
        with contextlib.suppress(OSError, RuntimeError):
            drop_isolated_postgres_db(self.admin_postgres_url, self.db_name)

    def read_logs(self) -> str:
        if not self.log_path.exists():
            return ""
        return self.log_path.read_text(encoding="utf-8", errors="replace")


def run_cli(
    module: str,
    args: list[str],
    *,
    extra_env: dict[str, str] | None = None,
    tls_bundle: EphemeralTLSBundle | None = None,
    cwd: Path | None = None,
) -> subprocess.CompletedProcess[str]:
    env = clean_subprocess_env(extra_env, tls_bundle=tls_bundle)
    return subprocess.run(
        [python_executable(), "-m", module, *args],
        cwd=str(cwd or REPO_ROOT),
        env=env,
        capture_output=True,
        text=True,
        timeout=30,
        check=False,
    )
