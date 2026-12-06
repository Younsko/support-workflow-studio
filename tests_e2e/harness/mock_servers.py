"""Local protocol-compliant HTTP/HTTPS mock servers and TLS CONNECT proxy."""

from __future__ import annotations

import base64
import json
import re
import ssl
import threading
import time
import uuid
from dataclasses import dataclass, field
from datetime import UTC, datetime
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from typing import Any
from urllib.parse import parse_qs, unquote, urlsplit

import jwt
from cryptography.hazmat.primitives.asymmetric import rsa

from .tls_ca import EphemeralTLSBundle


def _b64u_uint(value: int) -> str:
    raw = value.to_bytes((value.bit_length() + 7) // 8 or 1, "big")
    return base64.urlsafe_b64encode(raw).rstrip(b"=").decode("ascii")


def _rsa_jwk(private_key: rsa.RSAPrivateKey, kid: str) -> dict[str, str]:
    pub_nums = private_key.public_key().public_numbers()
    return {
        "kty": "RSA",
        "use": "sig",
        "alg": "RS256",
        "kid": kid,
        "n": _b64u_uint(pub_nums.n),
        "e": _b64u_uint(pub_nums.e),
    }


@dataclass
class MockJSMIssue:
    key: str
    summary: str
    description: str
    status: str = "Open"
    status_category: str = "new"
    priority: str = "High"
    issuetype: str = "Service request"
    reporter: str = "Alice Reporter"
    created: str = "2026-12-01T10:00:00.000+0000"
    updated: str = "2026-12-01T10:05:00.000+0000"
    resolutiondate: str | None = None
    comments: list[dict[str, Any]] = field(default_factory=list)


@dataclass
class MockConfluencePage:
    page_id: str
    title: str
    space_key: str
    body_html: str
    version_number: int = 1
    when: str = "2026-12-01T09:00:00.000Z"


@dataclass
class MockServiceNowIncident:
    sys_id: str
    number: str
    short_description: str
    description: str
    assignment_group_sys_id: str
    assignment_group_name: str = "Support Tier 2"
    state: str = "Open"
    priority: str = "2 - High"
    category: str = "Network"
    caller_name: str = "Bob Caller"
    sys_created_on: str = "2026-12-01 08:00:00"
    sys_updated_on: str = "2026-12-01 08:05:00"


class MockUpstreamState:
    """Thread-safe programmable state for JSM, Confluence, and ServiceNow mocks."""

    def __init__(self) -> None:
        self.lock = threading.Lock()
        self.recorded_requests: list[dict[str, Any]] = []

        # JSM state
        self.jsm_desks: list[dict[str, str]] = [
            {"id": "10", "projectKey": "SUP", "projectName": "IT Support Desk"}
        ]
        self.jsm_queues: dict[str, list[dict[str, str]]] = {
            "10": [{"id": "42", "name": "All open"}]
        }
        self.jsm_issues: dict[str, MockJSMIssue] = {
            "SUP-101": MockJSMIssue(
                key="SUP-101",
                summary="VPN disconnects after sleep on laptop",
                description="My corporate VPN disconnects whenever my laptop wakes from sleep.",
            )
        }
        self.jsm_comment_seq = 5000
        self.jsm_post_behavior = "ok"
        self.jsm_get_rate_limit_remaining = 0

        # Confluence state
        self.confluence_pages: dict[str, MockConfluencePage] = {
            "1001": MockConfluencePage(
                page_id="1001",
                title="Corporate VPN Wake Recovery Guide",
                space_key="SUP",
                body_html="<p>When the VPN client disconnects after sleep, verify normal network availability and escalate persistent errors to tier 2.</p>",
            )
        }
        self.confluence_search_cqls: list[str] = []

        # ServiceNow state
        self.sn_client_id = "sn-client-1"
        self.sn_client_secret = "sn-secret-1"
        self.sn_access_token = "sn-oauth-token-1"
        self.sn_force_401_once = False
        self.sn_groups: list[dict[str, str]] = [
            {
                "sys_id": "0123456789abcdef0123456789abcdef",
                "name": "Support Tier 2",
            }
        ]
        self.sn_incidents: dict[str, MockServiceNowIncident] = {
            "aaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaa": MockServiceNowIncident(
                sys_id="aaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaa",
                number="INC0010001",
                short_description="Email client fails SSO refresh",
                description="Users report recurring SSO token refresh prompt in desktop mail client.",
                assignment_group_sys_id="0123456789abcdef0123456789abcdef",
            )
        }
        self.sn_post_attempts = 0
        self.model_require_api_key: str | None = None


def _read_http_request(conn: ssl.SSLSocket) -> tuple[str, str, dict[str, str], bytes] | None:
    buf = bytearray()
    while b"\r\n\r\n" not in buf:
        chunk = conn.recv(65536)
        if not chunk:
            return None
        buf.extend(chunk)
        if len(buf) > 2 * 1024 * 1024:
            raise ValueError("Request headers too large")
    header_end = buf.index(b"\r\n\r\n")
    raw_head = bytes(buf[:header_end]).decode("latin-1")
    rest = bytearray(buf[header_end + 4 :])
    lines = raw_head.split("\r\n")
    req_line = lines[0].split(" ", 2)
    if len(req_line) < 2:
        return None
    method, target = req_line[0].upper(), req_line[1]
    headers: dict[str, str] = {}
    for line in lines[1:]:
        if ":" in line:
            k, v = line.split(":", 1)
            headers[k.strip().lower()] = v.strip()
    content_length = int(headers.get("content-length", "0") or "0")
    while len(rest) < content_length:
        chunk = conn.recv(min(65536, content_length - len(rest)))
        if not chunk:
            break
        rest.extend(chunk)
    return method, target, headers, bytes(rest[:content_length])


def _write_http_response(
    conn: ssl.SSLSocket,
    status: int,
    payload: object,
    *,
    reason: str = "OK",
    extra_headers: dict[str, str] | None = None,
) -> None:
    body = json.dumps(payload).encode("utf-8") if not isinstance(payload, bytes) else payload
    headers = {
        "Content-Type": "application/json",
        "Content-Length": str(len(body)),
        "Connection": "close",
    }
    if extra_headers:
        headers.update(extra_headers)
    head = f"HTTP/1.1 {status} {reason}\r\n" + "".join(
        f"{k}: {v}\r\n" for k, v in headers.items()
    ) + "\r\n"
    conn.sendall(head.encode("latin-1") + body)


class MockITSMAndKnowledgeProxy:
    """HTTPS CONNECT proxy routing *.atlassian.net and *.service-now.com to local state."""

    def __init__(self, tls_bundle: EphemeralTLSBundle) -> None:
        self.state = MockUpstreamState()
        self._tls_bundle = tls_bundle
        self._ssl_ctx = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)
        self._ssl_ctx.load_cert_chain(
            certfile=str(tls_bundle.leaf_chain_pem),
            keyfile=str(tls_bundle.leaf_key_pem),
        )
        state = self.state
        ssl_ctx = self._ssl_ctx

        class _ProxyHandler(BaseHTTPRequestHandler):
            protocol_version = "HTTP/1.1"

            def log_message(self, format: str, *args: object) -> None:
                return

            def do_CONNECT(self) -> None:
                host, _, port_str = self.path.partition(":")
                host_l = host.lower()
                if port_str != "443" or not (
                    host_l.endswith((".atlassian.net", ".service-now.com", ".openai.test"))
                    or host_l in {"api.groq.com", "ollama.com"}
                ):
                    self.send_error(403, "Forbidden CONNECT target")
                    return
                self.wfile.write(b"HTTP/1.1 200 Connection Established\r\n\r\n")
                self.wfile.flush()
                tls_conn: ssl.SSLSocket | None = None
                try:
                    tls_conn = ssl_ctx.wrap_socket(self.connection, server_side=True)
                    req = _read_http_request(tls_conn)
                    if req is None:
                        return
                    method, target, headers, body = req
                    self._dispatch_tunneled(tls_conn, host_l, method, target, headers, body)
                except (OSError, ssl.SSLError, TimeoutError):
                    pass
                finally:
                    if tls_conn is not None:
                        try:
                            tls_conn.close()
                        except OSError:
                            pass
                    self.close_connection = True

            def _dispatch_tunneled(
                self,
                conn: ssl.SSLSocket,
                host: str,
                method: str,
                target: str,
                headers: dict[str, str],
                body: bytes,
            ) -> None:
                parsed = urlsplit(target)
                path = unquote(parsed.path)
                query = parse_qs(parsed.query)
                with state.lock:
                    state.recorded_requests.append(
                        {
                            "host": host,
                            "method": method,
                            "path": path,
                            "query": query,
                            "authorization": headers.get("authorization", ""),
                            "body": body.decode("utf-8", errors="replace"),
                        }
                    )

                if host.endswith(".atlassian.net"):
                    if path.startswith("/wiki/rest/api/"):
                        self._handle_confluence(conn, method, path, query)
                    else:
                        self._handle_jsm(conn, method, path, query, body)
                    return

                if host.endswith(".service-now.com"):
                    self._handle_servicenow(conn, method, path, query, headers, body)
                    return

                if host.endswith(".openai.test") or host in {"api.groq.com", "ollama.com"}:
                    with state.lock:
                        req_key = state.model_require_api_key
                    if req_key is not None and headers.get("authorization", "") != f"Bearer {req_key}":
                        _write_http_response(conn, 401, {"error": "unauthorized"}, reason="Unauthorized")
                        return
                    m_model = re.fullmatch(r"/(?:openai/)?v1/models/(.+)", path)
                    if method == "GET" and m_model:
                        _write_http_response(
                            conn, 200, {"id": m_model.group(1), "object": "model"}
                        )
                        return
                    _write_http_response(conn, 404, {"error": "not found"}, reason="Not Found")
                    return

                _write_http_response(conn, 404, {"error": "unknown host"}, reason="Not Found")

            def _handle_jsm(
                self,
                conn: ssl.SSLSocket,
                method: str,
                path: str,
                query: dict[str, list[str]],
                body: bytes,
            ) -> None:
                with state.lock:
                    if method == "GET" and state.jsm_get_rate_limit_remaining > 0:
                        state.jsm_get_rate_limit_remaining -= 1
                        _write_http_response(
                            conn,
                            429,
                            {"message": "rate limited"},
                            reason="Too Many Requests",
                            extra_headers={"Retry-After": "0"},
                        )
                        return

                    if method == "GET" and path == "/rest/servicedeskapi/servicedesk":
                        _write_http_response(
                            conn, 200, {"values": state.jsm_desks, "isLastPage": True}
                        )
                        return

                    m_queue = re.fullmatch(r"/rest/servicedeskapi/servicedesk/([^/]+)/queue", path)
                    if method == "GET" and m_queue:
                        desk_id = m_queue.group(1)
                        queues = state.jsm_queues.get(desk_id, [])
                        _write_http_response(conn, 200, {"values": queues, "isLastPage": True})
                        return

                    m_issues = re.fullmatch(
                        r"/rest/servicedeskapi/servicedesk/([^/]+)/queue/([^/]+)/issue", path
                    )
                    if method == "GET" and m_issues:
                        limit = int((query.get("limit") or ["50"])[0])
                        values = []
                        for issue in list(state.jsm_issues.values())[:limit]:
                            values.append(
                                {
                                    "key": issue.key,
                                    "fields": {
                                        "summary": issue.summary,
                                        "description": issue.description,
                                        "status": {
                                            "name": issue.status,
                                            "statusCategory": {"key": issue.status_category},
                                        },
                                        "priority": {"name": issue.priority},
                                        "issuetype": {"name": issue.issuetype},
                                        "reporter": {"displayName": issue.reporter},
                                        "created": issue.created,
                                        "updated": issue.updated,
                                        "resolutiondate": issue.resolutiondate,
                                    },
                                }
                            )
                        _write_http_response(conn, 200, {"values": values, "isLastPage": True})
                        return

                    m_req = re.fullmatch(r"/rest/servicedeskapi/request/([^/]+)", path)
                    if method == "GET" and m_req:
                        issue = state.jsm_issues.get(m_req.group(1))
                        if issue is None:
                            _write_http_response(conn, 404, {"error": "not found"}, reason="Not Found")
                            return
                        _write_http_response(
                            conn,
                            200,
                            {
                                "issueKey": issue.key,
                                "requestFieldValues": [
                                    {"fieldId": "summary", "value": issue.summary},
                                    {"fieldId": "description", "value": issue.description},
                                ],
                            },
                        )
                        return

                    m_issue_v3 = re.fullmatch(r"/rest/api/3/issue/([^/]+)", path)
                    if method == "GET" and m_issue_v3:
                        issue = state.jsm_issues.get(m_issue_v3.group(1))
                        if issue is None:
                            _write_http_response(conn, 404, {"error": "not found"}, reason="Not Found")
                            return
                        _write_http_response(
                            conn,
                            200,
                            {
                                "key": issue.key,
                                "fields": {
                                    "summary": issue.summary,
                                    "description": issue.description,
                                    "status": {
                                        "name": issue.status,
                                        "statusCategory": {"key": issue.status_category},
                                    },
                                    "priority": {"name": issue.priority},
                                    "issuetype": {"name": issue.issuetype},
                                    "reporter": {"displayName": issue.reporter},
                                    "updated": issue.updated,
                                    "resolutiondate": issue.resolutiondate,
                                },
                            },
                        )
                        return

                    m_comment_get = re.fullmatch(
                        r"/rest/servicedeskapi/request/([^/]+)/comment/([^/]+)", path
                    )
                    if method == "GET" and m_comment_get:
                        issue = state.jsm_issues.get(m_comment_get.group(1))
                        cid = m_comment_get.group(2)
                        if issue is None:
                            _write_http_response(conn, 404, {"error": "not found"}, reason="Not Found")
                            return
                        found = next((c for c in issue.comments if str(c["id"]) == cid), None)
                        if found is None:
                            _write_http_response(conn, 404, {"error": "not found"}, reason="Not Found")
                            return
                        _write_http_response(conn, 200, found)
                        return

                    m_comment_post = re.fullmatch(
                        r"/rest/servicedeskapi/request/([^/]+)/comment", path
                    )
                    if method == "POST" and m_comment_post:
                        issue = state.jsm_issues.get(m_comment_post.group(1))
                        if issue is None:
                            _write_http_response(conn, 404, {"error": "not found"}, reason="Not Found")
                            return
                        behavior = state.jsm_post_behavior
                        payload = json.loads(body.decode("utf-8"))
                        if behavior in {"ok", "500_after_accept", "timeout_after_accept"}:
                            state.jsm_comment_seq += 1
                            cid = str(state.jsm_comment_seq)
                            comment_obj = {
                                "id": cid,
                                "body": str(payload.get("body", "")),
                                "public": bool(payload.get("public")),
                                "created": {
                                    "iso8601": datetime.now(UTC).isoformat(),
                                },
                            }
                            issue.comments.append(comment_obj)
                            if behavior == "ok":
                                _write_http_response(conn, 201, comment_obj, reason="Created")
                                return
                            if behavior == "500_after_accept":
                                _write_http_response(
                                    conn, 500, {"error": "upstream 500"}, reason="Internal Server Error"
                                )
                                return
                            if behavior == "timeout_after_accept":
                                conn.close()
                                return
                        if behavior == "500":
                            _write_http_response(
                                conn, 500, {"error": "upstream 500"}, reason="Internal Server Error"
                            )
                            return
                        if behavior == "400":
                            _write_http_response(
                                conn, 400, {"error": "bad comment"}, reason="Bad Request"
                            )
                            return
                        if behavior == "timeout":
                            conn.close()
                            return
                        _write_http_response(conn, 502, {"error": "unknown"}, reason="Bad Gateway")
                        return

                _write_http_response(conn, 404, {"error": "unhandled JSM route"}, reason="Not Found")

            def _handle_confluence(
                self,
                conn: ssl.SSLSocket,
                method: str,
                path: str,
                query: dict[str, list[str]],
            ) -> None:
                with state.lock:
                    if method == "GET" and path == "/wiki/rest/api/search":
                        cql = (query.get("cql") or [""])[0]
                        state.confluence_search_cqls.append(cql)
                        results = [
                            {"content": {"id": page.page_id}}
                            for page in state.confluence_pages.values()
                            if f'"{page.space_key}"' in cql
                        ]
                        _write_http_response(conn, 200, {"results": results})
                        return

                    m_content = re.fullmatch(r"/wiki/rest/api/content/(\d+)", path)
                    if method == "GET" and m_content:
                        page = state.confluence_pages.get(m_content.group(1))
                        if page is None:
                            _write_http_response(conn, 404, {"error": "not found"}, reason="Not Found")
                            return
                        _write_http_response(
                            conn,
                            200,
                            {
                                "id": page.page_id,
                                "type": "page",
                                "status": "current",
                                "title": page.title,
                                "space": {"key": page.space_key},
                                "version": {"number": page.version_number, "when": page.when},
                                "body": {"storage": {"value": page.body_html}},
                            },
                        )
                        return

                _write_http_response(
                    conn, 404, {"error": "unhandled Confluence route"}, reason="Not Found"
                )

            def _handle_servicenow(
                self,
                conn: ssl.SSLSocket,
                method: str,
                path: str,
                query: dict[str, list[str]],
                headers: dict[str, str],
                body: bytes,
            ) -> None:
                with state.lock:
                    if method == "POST" and path == "/oauth_token.do":
                        form = parse_qs(body.decode("utf-8"))
                        cid = (form.get("client_id") or [""])[0]
                        csec = (form.get("client_secret") or [""])[0]
                        if cid != state.sn_client_id or csec != state.sn_client_secret:
                            _write_http_response(
                                conn, 401, {"error": "invalid_client"}, reason="Unauthorized"
                            )
                            return
                        _write_http_response(
                            conn,
                            200,
                            {
                                "access_token": state.sn_access_token,
                                "token_type": "Bearer",
                                "expires_in": 1800,
                            },
                        )
                        return

                    if method != "GET":
                        state.sn_post_attempts += 1
                        _write_http_response(
                            conn, 405, {"error": "write not allowed"}, reason="Method Not Allowed"
                        )
                        return

                    if state.sn_force_401_once:
                        state.sn_force_401_once = False
                        state.sn_access_token = f"{state.sn_access_token}-refreshed"
                        _write_http_response(
                            conn, 401, {"error": "token expired"}, reason="Unauthorized"
                        )
                        return

                    auth = headers.get("authorization", "")
                    if auth != f"Bearer {state.sn_access_token}":
                        _write_http_response(conn, 401, {"error": "unauthorized"}, reason="Unauthorized")
                        return

                    if path == "/api/now/table/sys_user_group":
                        _write_http_response(conn, 200, {"result": state.sn_groups})
                        return

                    m_table = re.fullmatch(r"/api/now/table/([a-zA-Z0-9_]+)", path)
                    if m_table:
                        rows = []
                        for inc in state.sn_incidents.values():
                            rows.append(
                                {
                                    "sys_id": inc.sys_id,
                                    "number": inc.number,
                                    "short_description": inc.short_description,
                                    "description": inc.description,
                                    "state": inc.state,
                                    "priority": inc.priority,
                                    "category": inc.category,
                                    "caller_id": {"display_value": inc.caller_name, "value": "caller1"},
                                    "assignment_group": {
                                        "display_value": inc.assignment_group_name,
                                        "value": inc.assignment_group_sys_id,
                                    },
                                    "sys_created_on": inc.sys_created_on,
                                    "sys_updated_on": inc.sys_updated_on,
                                }
                            )
                        _write_http_response(conn, 200, {"result": rows})
                        return

                    m_single = re.fullmatch(r"/api/now/table/([a-zA-Z0-9_]+)/([a-f0-9]{32})", path)
                    if m_single:
                        inc = state.sn_incidents.get(m_single.group(2).lower())
                        if inc is None:
                            _write_http_response(conn, 404, {"error": "not found"}, reason="Not Found")
                            return
                        _write_http_response(
                            conn,
                            200,
                            {
                                "result": {
                                    "sys_id": inc.sys_id,
                                    "number": {"display_value": inc.number, "value": inc.number},
                                    "short_description": {
                                        "display_value": inc.short_description,
                                        "value": inc.short_description,
                                    },
                                    "description": {
                                        "display_value": inc.description,
                                        "value": inc.description,
                                    },
                                    "state": {"display_value": inc.state, "value": inc.state},
                                    "priority": {"display_value": inc.priority, "value": inc.priority},
                                    "assignment_group": {
                                        "display_value": inc.assignment_group_name,
                                        "value": inc.assignment_group_sys_id,
                                    },
                                }
                            },
                        )
                        return

                _write_http_response(
                    conn, 404, {"error": "unhandled ServiceNow route"}, reason="Not Found"
                )

        self._server = ThreadingHTTPServer(("127.0.0.1", 0), _ProxyHandler)
        self._thread = threading.Thread(target=self._server.serve_forever, daemon=True)
        self._thread.start()

    @property
    def port(self) -> int:
        return int(self._server.server_address[1])

    @property
    def proxy_url(self) -> str:
        return f"http://127.0.0.1:{self.port}"

    def close(self) -> None:
        self._server.shutdown()
        self._server.server_close()
        self._thread.join(timeout=3)


class MockModelServer:
    """Plain HTTP mock for OpenAI-compatible (/v1/*) and Ollama (/api/*) endpoints."""

    def __init__(self, *, port: int = 0) -> None:
        self.lock = threading.Lock()
        self.calls: list[dict[str, Any]] = []
        self.available_models: set[str] = {"mock-gpt", "mock-secondary", "mock-judge", "llama3.2:latest"}
        self.ollama_model_size: int = 20 * 1024 * 1024
        self.review_score: float = 9.3
        self.plan_critic_score: float = 9.4
        self.draft_override: str | None = None
        self.require_api_key: str | None = None
        self.error_on_chat_status: int | None = None

        parent = self

        class _ModelHandler(BaseHTTPRequestHandler):
            protocol_version = "HTTP/1.1"

            def log_message(self, format: str, *args: object) -> None:
                return

            def _send_json(self, status: int, data: object) -> None:
                raw = json.dumps(data).encode("utf-8")
                self.send_response(status)
                self.send_header("Content-Type", "application/json")
                self.send_header("Content-Length", str(len(raw)))
                self.send_header("Connection", "close")
                self.end_headers()
                self.wfile.write(raw)

            def do_GET(self) -> None:
                path = urlsplit(self.path).path
                if path == "/api/tags":
                    with parent.lock:
                        models = [
                            {"name": name, "size": parent.ollama_model_size}
                            for name in sorted(parent.available_models)
                        ]
                    self._send_json(200, {"models": models})
                    return

                m_model = re.fullmatch(r"/v1/models/(.+)", path)
                if m_model:
                    with parent.lock:
                        if parent.require_api_key is not None:
                            auth = self.headers.get("Authorization", "")
                            if auth != f"Bearer {parent.require_api_key}":
                                self._send_json(401, {"error": "unauthorized"})
                                return
                        model_name = unquote(m_model.group(1))
                        if model_name not in parent.available_models:
                            self._send_json(404, {"error": "model not found"})
                            return
                    self._send_json(200, {"id": model_name, "object": "model"})
                    return

                self._send_json(404, {"error": "not found"})

            def do_POST(self) -> None:
                path = urlsplit(self.path).path
                length = int(self.headers.get("Content-Length", "0") or "0")
                raw = self.rfile.read(length)
                payload = json.loads(raw.decode("utf-8"))
                with parent.lock:
                    parent.calls.append({"path": path, "body": payload})
                    if parent.error_on_chat_status is not None:
                        self._send_json(parent.error_on_chat_status, {"error": "injected error"})
                        return
                    if path == "/v1/chat/completions" and parent.require_api_key is not None:
                        auth = self.headers.get("Authorization", "")
                        if auth != f"Bearer {parent.require_api_key}":
                            self._send_json(401, {"error": "unauthorized"})
                            return
                    content = parent._build_response_content(payload)

                if path == "/v1/chat/completions":
                    self._send_json(
                        200,
                        {
                            "id": "chatcmpl-e2e-mock",
                            "object": "chat.completion",
                            "choices": [
                                {
                                    "index": 0,
                                    "message": {"role": "assistant", "content": content},
                                    "finish_reason": "stop",
                                }
                            ],
                            "usage": {
                                "prompt_tokens": 64,
                                "completion_tokens": 32,
                                "total_tokens": 96,
                            },
                        },
                    )
                    return

                if path == "/api/chat":
                    self._send_json(
                        200,
                        {
                            "model": payload.get("model", "llama3.2:latest"),
                            "message": {"role": "assistant", "content": content},
                            "done": True,
                            "prompt_eval_count": 48,
                            "eval_count": 24,
                        },
                    )
                    return

                self._send_json(404, {"error": "not found"})

        self._server = ThreadingHTTPServer(("127.0.0.1", port), _ModelHandler)
        self._thread = threading.Thread(target=self._server.serve_forever, daemon=True)
        self._thread.start()

    def _build_response_content(self, payload: dict[str, Any]) -> str:
        messages = payload.get("messages") or []
        system_msg = str(messages[0].get("content", "")) if messages else ""
        user_msg = str(messages[-1].get("content", "")) if messages else ""

        # Extract first evidence ID if present
        ev_match = re.search(r'"id"\s*:\s*"([^"]+)"', user_msg)
        first_ev = ev_match.group(1) if ev_match else "KB-001"

        schema_name = ""
        resp_fmt = payload.get("response_format")
        if isinstance(resp_fmt, dict):
            js = resp_fmt.get("json_schema")
            if isinstance(js, dict):
                schema_name = str(js.get("name", ""))
        if not schema_name:
            if "support_classification" in system_msg or "Classify the support request" in system_msg:
                schema_name = "support_classification"
            elif "support_investigation" in system_msg or "independent read-only support investigator" in system_msg:
                schema_name = "support_investigation"
            elif "plan_critic_review" in system_msg or "Score the plan from 0 to 10" in system_msg or "Score the proposed support plan" in system_msg:
                schema_name = "plan_critic_review"
            elif "support_verification" in system_msg or "read-only verifier" in system_msg:
                schema_name = "support_verification"
            elif "support_specialist_review" in system_msg or "Assess only this dimension" in system_msg:
                schema_name = "support_specialist_review"
            elif "support_council_judgement" in system_msg or "blind, independent evaluator" in system_msg:
                schema_name = "support_council_judgement"

        if schema_name == "support_classification":
            return json.dumps(
                {
                    "category": "Connectivity",
                    "urgency": "High",
                    "confidence": 0.91,
                    "unknowns": ["Exact error message and timestamp remain unconfirmed."],
                }
            )
        if schema_name == "support_investigation":
            return json.dumps(
                {
                    "finding": f"Reported symptoms match guidance in {first_ev}.",
                    "evidence_ids": [first_ev] if ev_match else [],
                    "unknowns": ["Whether normal connectivity works has not been confirmed."],
                }
            )
        if schema_name == "plan_critic_review":
            return json.dumps(
                {
                    "score": self.plan_critic_score,
                    "findings": ["Plan is grounded in approved evidence and preserves safety boundaries."],
                    "missing_checks": [],
                }
            )
        if schema_name == "support_verification":
            return json.dumps(
                {
                    "findings": ["Draft cites approved evidence and makes no unsupported claims."],
                }
            )
        if schema_name == "support_specialist_review":
            return json.dumps(
                {
                    "score": self.review_score,
                    "verdict": "Pass" if self.review_score >= 9.0 else "Revise",
                    "findings": ["Reviewed against lane criteria."],
                }
            )
        if schema_name == "support_council_judgement":
            return json.dumps(
                {
                    "scores": [
                        {"option": "A", "score": 9.2, "rationale": "Grounded.", "criteria": ["Evidence"]},
                        {"option": "B", "score": 8.7, "rationale": "Clear.", "criteria": ["Clarity"]},
                    ]
                }
            )
        if "support workflow architect" in system_msg or "Revise the plan using the critic" in system_msg:
            return (
                f"1. Reference approved guidance {first_ev} without extrapolating unverified steps.\n"
                "2. Ask the requester whether normal connectivity is currently available.\n"
                "3. State clearly that root cause remains unconfirmed pending diagnostic details.\n"
                "4. Escalate persistent impact to a support specialist for human review."
            )
        if "Propose a short support-response strategy" in system_msg:
            return f"Cite {first_ev}, clarify unresolved facts, avoid unsupported changes, and ask one safe follow-up question."

        if self.draft_override is not None:
            return self.draft_override
        return (
            f"Thank you for reporting this issue. Based on our approved guidance ({first_ev}), "
            "the root cause is not yet confirmed. Could you let us know whether normal network "
            "connectivity is currently available and share the approximate time this started? "
            "Our support team will review your details carefully."
        )

    @property
    def port(self) -> int:
        return int(self._server.server_address[1])

    @property
    def openai_base_url(self) -> str:
        return f"http://127.0.0.1:{self.port}/v1"

    @property
    def ollama_base_url(self) -> str:
        return f"http://127.0.0.1:{self.port}"

    def close(self) -> None:
        self._server.shutdown()
        self._server.server_close()
        self._thread.join(timeout=3)


class MockOIDCServer:
    """Real HTTPS OIDC IdP mock (+ optional Runner-Auth Control Plane stub for PG-free F12)."""

    def __init__(
        self,
        tls_bundle: EphemeralTLSBundle,
        *,
        client_id: str = "sws-e2e-browser-client",
        audience: str = "support-workflow-api",
    ) -> None:
        self.lock = threading.Lock()
        self.client_id = client_id
        self.audience = audience
        self.oidc_private_key = rsa.generate_private_key(public_exponent=65537, key_size=2048)
        self.oidc_kid = "oidc-e2e-key-1"
        self.runner_session_private_key = rsa.generate_private_key(public_exponent=65537, key_size=2048)
        self.runner_session_kid = "runner-stub-key-1"

        self.codes: dict[str, dict[str, Any]] = {}
        self.refresh_tokens: dict[str, dict[str, Any]] = {}
        self.authorized_runner_actions: list[dict[str, Any]] = []
        self.reject_runner_actions = False
        self.runner_heartbeat_requests: list[dict[str, Any]] = []

        parent = self
        ssl_ctx = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)
        ssl_ctx.load_cert_chain(
            certfile=str(tls_bundle.leaf_chain_pem),
            keyfile=str(tls_bundle.leaf_key_pem),
        )

        class _OIDCHandler(BaseHTTPRequestHandler):
            protocol_version = "HTTP/1.1"

            def log_message(self, format: str, *args: object) -> None:
                return

            def _send_json(self, status: int, data: object) -> None:
                raw = json.dumps(data).encode("utf-8")
                self.send_response(status)
                self.send_header("Content-Type", "application/json")
                self.send_header("Content-Length", str(len(raw)))
                self.send_header("Connection", "close")
                self.end_headers()
                self.wfile.write(raw)

            def do_GET(self) -> None:
                path = urlsplit(self.path).path
                if path == "/.well-known/openid-configuration":
                    self._send_json(
                        200,
                        {
                            "issuer": parent.issuer,
                            "jwks_uri": parent.jwks_uri,
                            "token_endpoint": parent.token_endpoint,
                            "authorization_endpoint": f"{parent.issuer}/authorize",
                        },
                    )
                    return
                if path == "/jwks.json":
                    self._send_json(
                        200, {"keys": [_rsa_jwk(parent.oidc_private_key, parent.oidc_kid)]}
                    )
                    return
                if path == "/.well-known/runner-session-jwks.json":
                    self._send_json(
                        200,
                        {
                            "keys": [
                                _rsa_jwk(
                                    parent.runner_session_private_key,
                                    parent.runner_session_kid,
                                )
                            ]
                        },
                    )
                    return
                self._send_json(404, {"error": "not found"})

            def do_POST(self) -> None:
                path = urlsplit(self.path).path
                length = int(self.headers.get("Content-Length", "0") or "0")
                raw = self.rfile.read(length)
                if path == "/token":
                    form = parse_qs(raw.decode("utf-8"))
                    grant_type = (form.get("grant_type") or [""])[0]
                    if grant_type == "authorization_code":
                        code = (form.get("code") or [""])[0]
                        with parent.lock:
                            entry = parent.codes.pop(code, None)
                        if entry is None:
                            self._send_json(400, {"error": "invalid_grant"})
                            return
                        access_tok, id_tok, refresh_tok = parent._mint_tokens(entry)
                        resp: dict[str, Any] = {
                            "access_token": access_tok,
                            "id_token": id_tok,
                            "token_type": "Bearer",
                        }
                        if refresh_tok is not None:
                            resp["refresh_token"] = refresh_tok
                            resp["refresh_expires_in"] = 3600
                        self._send_json(200, resp)
                        return

                    if grant_type == "refresh_token":
                        rtok = (form.get("refresh_token") or [""])[0]
                        with parent.lock:
                            entry = parent.refresh_tokens.pop(rtok, None)
                        if entry is None:
                            self._send_json(401, {"error": "invalid_grant"})
                            return
                        access_tok, _id_tok, new_rtok = parent._mint_tokens(entry)
                        resp = {
                            "access_token": access_tok,
                            "token_type": "Bearer",
                        }
                        if new_rtok is not None:
                            resp["refresh_token"] = new_rtok
                            resp["refresh_expires_in"] = 3600
                        self._send_json(200, resp)
                        return

                    self._send_json(400, {"error": "unsupported_grant_type"})
                    return

                if path == "/api/v1/runner/session/authorize-action":
                    auth = self.headers.get("Authorization", "")
                    token = auth.partition(" ")[2].strip()
                    payload = json.loads(raw.decode("utf-8"))
                    with parent.lock:
                        parent.authorized_runner_actions.append(payload)
                        if parent.reject_runner_actions:
                            self._send_json(403, {"detail": "revoked"})
                            return
                    try:
                        claims = jwt.decode(
                            token,
                            parent.runner_session_private_key.public_key(),
                            algorithms=["RS256"],
                            options={"verify_aud": False},
                        )
                    except jwt.PyJWTError:
                        self._send_json(401, {"detail": "invalid session"})
                        return
                    self._send_json(200, {"authorized": True, "role": claims["role"]})
                    return

                m_hb = re.fullmatch(r"/api/v1/runners/([^/]+)/heartbeat", path)
                if m_hb:
                    runner_id = m_hb.group(1)
                    runner_tok = self.headers.get("X-Runner-Token", "")
                    with parent.lock:
                        parent.runner_heartbeat_requests.append(
                            {
                                "action": "heartbeat",
                                "runner_id": runner_id,
                                "runner_token": runner_tok,
                            }
                        )
                    self._send_json(
                        200,
                        {
                            "runner_id": runner_id,
                            "last_heartbeat_at": datetime.now(UTC).isoformat(),
                            "credential_renewal_due": False,
                        },
                    )
                    return

                m_renew = re.fullmatch(r"/api/v1/runners/([^/]+)/credential/renew", path)
                if m_renew:
                    runner_id = m_renew.group(1)
                    runner_tok = self.headers.get("X-Runner-Token", "")
                    pending_tok = self.headers.get("X-Runner-Pending-Token", "")
                    with parent.lock:
                        parent.runner_heartbeat_requests.append(
                            {
                                "action": "renew",
                                "runner_id": runner_id,
                                "runner_token": runner_tok,
                                "pending_token": pending_tok,
                            }
                        )
                    self._send_json(
                        200,
                        {
                            "runner_id": runner_id,
                            "credential_renewed": False,
                            "expires_at": datetime.now(UTC).isoformat(),
                        },
                    )
                    return

                self._send_json(404, {"error": "not found"})

        self._server = ThreadingHTTPServer(("127.0.0.1", 0), _OIDCHandler)
        self._server.socket = ssl_ctx.wrap_socket(self._server.socket, server_side=True)
        self._thread = threading.Thread(target=self._server.serve_forever, daemon=True)
        self._thread.start()

    @property
    def port(self) -> int:
        return int(self._server.server_address[1])

    @property
    def issuer(self) -> str:
        return f"https://127.0.0.1:{self.port}"

    @property
    def jwks_uri(self) -> str:
        return f"{self.issuer}/jwks.json"

    @property
    def token_endpoint(self) -> str:
        return f"{self.issuer}/token"

    @property
    def runner_session_issuer(self) -> str:
        return f"{self.issuer}/runner-sessions"

    @property
    def runner_session_jwks_uri(self) -> str:
        return f"{self.issuer}/.well-known/runner-session-jwks.json"

    def issue_auth_code(
        self,
        *,
        subject: str,
        email: str,
        nonce: str,
        email_verified: bool = True,
        ttl_seconds: int = 300,
        with_refresh: bool = True,
    ) -> str:
        code = f"code-{uuid.uuid4().hex}"
        with self.lock:
            self.codes[code] = {
                "subject": subject,
                "email": email,
                "nonce": nonce,
                "email_verified": email_verified,
                "ttl_seconds": ttl_seconds,
                "with_refresh": with_refresh,
            }
        return code

    def mint_access_token(
        self,
        *,
        subject: str,
        email: str,
        email_verified: bool = True,
        ttl_seconds: int = 300,
    ) -> str:
        now = int(time.time())
        claims = {
            "iss": self.issuer,
            "aud": self.audience,
            "sub": subject,
            "email": email,
            "email_verified": email_verified,
            "iat": now,
            "exp": now + ttl_seconds,
        }
        return jwt.encode(
            claims,
            self.oidc_private_key,
            algorithm="RS256",
            headers={"kid": self.oidc_kid, "typ": "JWT"},
        )

    def _mint_tokens(self, entry: dict[str, Any]) -> tuple[str, str, str | None]:
        now = int(time.time())
        ttl = int(entry["ttl_seconds"])
        access_tok = self.mint_access_token(
            subject=entry["subject"],
            email=entry["email"],
            email_verified=entry["email_verified"],
            ttl_seconds=ttl,
        )
        id_claims = {
            "iss": self.issuer,
            "aud": self.client_id,
            "sub": entry["subject"],
            "nonce": entry["nonce"],
            "iat": now,
            "exp": now + ttl,
        }
        id_tok = jwt.encode(
            id_claims,
            self.oidc_private_key,
            algorithm="RS256",
            headers={"kid": self.oidc_kid, "typ": "JWT"},
        )
        refresh_tok: str | None = None
        if entry.get("with_refresh"):
            refresh_tok = f"rtok-{uuid.uuid4().hex}"
            self.refresh_tokens[refresh_tok] = dict(entry)
        return access_tok, id_tok, refresh_tok

    def mint_runner_session_jwt(
        self,
        *,
        subject: str,
        email: str,
        workspace_id: str,
        runner_id: str,
        role: str,
        membership_generation: str | None = None,
        ttl_seconds: int = 120,
    ) -> str:
        now = int(time.time())
        claims = {
            "iss": self.runner_session_issuer,
            "sub": subject,
            "email": email,
            "aud": runner_id,
            "workspace_id": workspace_id,
            "runner_id": runner_id,
            "role": role,
            "membership_generation": membership_generation or str(uuid.uuid4()),
            "iat": now,
            "nbf": now,
            "exp": now + min(180, ttl_seconds),
            "jti": uuid.uuid4().hex,
        }
        return jwt.encode(
            claims,
            self.runner_session_private_key,
            algorithm="RS256",
            headers={"kid": self.runner_session_kid, "typ": "JWT"},
        )

    def close(self) -> None:
        self._server.shutdown()
        self._server.server_close()
        self._thread.join(timeout=3)
