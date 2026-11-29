"""Read-only ServiceNow Table API connector.

The first ServiceNow slice deliberately supports incident intake and refresh
only. Public reply writes stay disabled until they have been verified against a
ServiceNow test instance with its customer's journal-field ACLs and behavior.
"""

from __future__ import annotations

import asyncio
import hashlib
import json
import os
import re
import time
from dataclasses import dataclass, field
from urllib.parse import urlparse

import httpx

from .schemas import CaseRecord
from .secret_sources import read_secret_from_env

_SYS_ID = re.compile(r"^[a-fA-F0-9]{32}$")
_TABLE = re.compile(r"^[a-z][a-z0-9_]{0,63}$")
_MAX_RESPONSE_BYTES = 1_048_576
_INCIDENT_FIELDS = (
    "sys_id,number,short_description,description,state,priority,category,"
    "sys_created_on,sys_updated_on,resolved_at,closed_at,caller_id,assignment_group"
)


class ServiceNowConfigurationError(RuntimeError):
    pass


class ServiceNowRequestError(RuntimeError):
    pass


@dataclass(frozen=True, slots=True)
class ServiceNowConfig:
    base_url: str
    client_id: str
    client_secret: str = field(repr=False)
    assignment_group_sys_id: str = ""
    oauth_scope: str = ""
    incident_table: str = "incident"

    @classmethod
    def from_env(cls) -> ServiceNowConfig:
        client_secret = read_secret_from_env("SERVICENOW_CLIENT_SECRET")
        return cls(
            base_url=os.getenv("SERVICENOW_BASE_URL", "").strip().rstrip("/"),
            client_id=os.getenv("SERVICENOW_CLIENT_ID", "").strip(),
            client_secret=client_secret,
            assignment_group_sys_id=os.getenv(
                "SERVICENOW_ASSIGNMENT_GROUP_SYS_ID", ""
            ).strip(),
            oauth_scope=os.getenv("SERVICENOW_OAUTH_SCOPE", "").strip(),
            incident_table=os.getenv("SERVICENOW_INCIDENT_TABLE", "incident").strip(),
        )

    @property
    def auth_configured(self) -> bool:
        return bool(self.base_url and self.client_id and self.client_secret)

    @property
    def configured(self) -> bool:
        return self.auth_configured and bool(_SYS_ID.fullmatch(self.assignment_group_sys_id))

    @property
    def instance_id(self) -> str:
        return (urlparse(self.base_url).hostname or "").lower()

    @property
    def credential_scope(self) -> str:
        binding = json.dumps(
            [self.base_url.rstrip("/").lower(), self.client_id.strip()],
            separators=(",", ":"),
        )
        return hashlib.sha256(binding.encode("utf-8")).hexdigest()

    def validate(self, *, require_assignment_group: bool = True) -> None:
        if not self.auth_configured:
            raise ServiceNowConfigurationError(
                "ServiceNow instance URL and OAuth client credentials are required."
            )
        parsed = urlparse(self.base_url)
        host = (parsed.hostname or "").lower()
        try:
            port = parsed.port
        except ValueError as exc:
            raise ServiceNowConfigurationError(
                "ServiceNow instance URL has an invalid port."
            ) from exc
        if (
            parsed.scheme != "https"
            or not host.endswith(".service-now.com")
            or host == "service-now.com"
            or parsed.username is not None
            or parsed.password is not None
            or port not in (None, 443)
            or parsed.path not in ("", "/")
            or parsed.query
            or parsed.fragment
        ):
            raise ServiceNowConfigurationError(
                "ServiceNow URL must be an HTTPS instance hostname under service-now.com without credentials or a path."
            )
        if not _TABLE.fullmatch(self.incident_table):
            raise ServiceNowConfigurationError(
                "ServiceNow incident table must be a simple table name."
            )
        if require_assignment_group and not _SYS_ID.fullmatch(
            self.assignment_group_sys_id
        ):
            raise ServiceNowConfigurationError(
                "Choose a valid ServiceNow assignment group before reading incidents."
            )
        if len(self.oauth_scope) > 500 or any(
            ord(character) < 32 for character in self.oauth_scope
        ):
            raise ServiceNowConfigurationError("ServiceNow OAuth scope is invalid.")


async def _bounded_json_response(
    client: httpx.AsyncClient,
    method: str,
    path: str,
    *,
    params: dict[str, str] | None = None,
    data: dict[str, str] | None = None,
    headers: dict[str, str] | None = None,
    max_bytes: int = _MAX_RESPONSE_BYTES,
) -> tuple[int, object]:
    async with client.stream(
        method, path, params=params, data=data, headers=headers
    ) as response:
        content_length = response.headers.get("content-length", "")
        if content_length.isdigit() and int(content_length) > max_bytes:
            raise ServiceNowRequestError("ServiceNow response exceeded the size limit.")
        chunks: list[bytes] = []
        size = 0
        async for chunk in response.aiter_bytes():
            size += len(chunk)
            if size > max_bytes:
                raise ServiceNowRequestError("ServiceNow response exceeded the size limit.")
            chunks.append(chunk)
        raw = b"".join(chunks)
        if not 200 <= response.status_code < 300:
            raise ServiceNowRequestError(
                f"ServiceNow request failed (HTTP {response.status_code})."
            )
        try:
            return response.status_code, json.loads(raw) if raw else {}
        except (UnicodeDecodeError, json.JSONDecodeError) as exc:
            raise ServiceNowRequestError(
                "ServiceNow returned an invalid JSON response."
            ) from exc


class ServiceNowAdapter:
    """Operator-configured OAuth client for read-only incident intake."""

    provider_id = "servicenow"
    capabilities = frozenset(
        {"workspace_discovery", "queue_discovery", "queue_read", "request_refresh"}
    )

    def __init__(self, config: ServiceNowConfig) -> None:
        self.config = config
        self._access_token = ""
        self._token_expires_at = 0.0
        self._token_lock = asyncio.Lock()

    async def _token(self, *, force_refresh: bool = False) -> str:
        self.config.validate(require_assignment_group=False)
        if (
            not force_refresh
            and self._access_token
            and time.monotonic() < self._token_expires_at
        ):
            return self._access_token
        async with self._token_lock:
            if (
                not force_refresh
                and self._access_token
                and time.monotonic() < self._token_expires_at
            ):
                return self._access_token
            data = {
                "grant_type": "client_credentials",
                "client_id": self.config.client_id,
                "client_secret": self.config.client_secret,
            }
            if self.config.oauth_scope:
                data["scope"] = self.config.oauth_scope
            try:
                async with httpx.AsyncClient(
                    base_url=self.config.base_url,
                    timeout=20,
                    follow_redirects=False,
                ) as client:
                    _, payload = await _bounded_json_response(
                        client,
                        "POST",
                        "/oauth_token.do",
                        data=data,
                        headers={
                            "Accept": "application/json",
                            "Content-Type": "application/x-www-form-urlencoded",
                        },
                        max_bytes=65_536,
                    )
            except ServiceNowRequestError:
                raise
            except httpx.HTTPError as exc:
                raise ServiceNowRequestError(
                    f"ServiceNow OAuth request failed ({type(exc).__name__})."
                ) from exc
            if not isinstance(payload, dict):
                raise ServiceNowRequestError(
                    "ServiceNow OAuth response has an unsupported shape."
                )
            token = payload.get("access_token")
            if not isinstance(token, str) or not token or len(token) > 8192:
                raise ServiceNowRequestError(
                    "ServiceNow OAuth response did not contain a valid access token."
                )
            try:
                lifetime = int(payload.get("expires_in", 1800))
            except (TypeError, ValueError) as exc:
                raise ServiceNowRequestError(
                    "ServiceNow OAuth response contained an invalid token lifetime."
                ) from exc
            if not 30 <= lifetime <= 86_400:
                raise ServiceNowRequestError(
                    "ServiceNow OAuth token lifetime is outside the supported range."
                )
            self._access_token = token
            self._token_expires_at = time.monotonic() + max(1, lifetime - 30)
            return token

    async def _get_json(
        self, path: str, *, params: dict[str, str], retry_auth: bool = True
    ) -> object:
        self.config.validate(require_assignment_group=False)
        token = await self._token()
        try:
            async with httpx.AsyncClient(
                base_url=self.config.base_url,
                timeout=20,
                follow_redirects=False,
                headers={
                    "Accept": "application/json",
                    "Authorization": f"Bearer {token}",
                },
            ) as client:
                _, payload = await _bounded_json_response(
                    client, "GET", path, params=params
                )
            return payload
        except ServiceNowRequestError as exc:
            if retry_auth and str(exc) == "ServiceNow request failed (HTTP 401).":
                self._access_token = ""
                self._token_expires_at = 0
                return await self._get_json(path, params=params, retry_auth=False)
            raise
        except httpx.HTTPError as exc:
            raise ServiceNowRequestError(
                f"ServiceNow request failed ({type(exc).__name__})."
            ) from exc

    async def list_workspaces(self) -> list[dict[str, str]]:
        await self._token()
        return [{"id": self.config.instance_id, "name": self.config.instance_id}]

    async def list_queues(self, workspace_id: str) -> list[dict[str, str]]:
        if workspace_id.lower() != self.config.instance_id:
            raise ServiceNowConfigurationError(
                "The selected workspace does not match this ServiceNow instance."
            )
        payload = await self._get_json(
            "/api/now/table/sys_user_group",
            params={
                "sysparm_fields": "sys_id,name",
                "sysparm_display_value": "true",
                "sysparm_query": "active=true^ORDERBYname",
                "sysparm_limit": "200",
                "sysparm_offset": "0",
            },
        )
        rows = _result_rows(payload)
        return [
            {"id": str(row["sys_id"])[:32], "name": _display(row.get("name"))[:120]}
            for row in rows
            if _SYS_ID.fullmatch(str(row.get("sys_id", "")))
        ]

    async def validate_connection(self) -> int:
        self.config.validate()
        return len(await self.list_queue_cases(limit=1, start=0))

    async def list_queue_cases(self, limit: int = 50, start: int = 0) -> list[CaseRecord]:
        self.config.validate()
        safe_limit = max(1, min(50, int(limit)))
        safe_start = max(0, min(100_000, int(start)))
        payload = await self._get_json(
            f"/api/now/table/{self.config.incident_table}",
            params={
                "sysparm_fields": _INCIDENT_FIELDS,
                "sysparm_display_value": "true",
                "sysparm_query": (
                    f"assignment_group={self.config.assignment_group_sys_id}"
                    "^active=true^ORDERBYDESCsys_updated_on"
                ),
                "sysparm_limit": str(safe_limit),
                "sysparm_offset": str(safe_start),
            },
        )
        cases: list[CaseRecord] = []
        for row in _result_rows(payload):
            sys_id = str(row.get("sys_id", ""))
            number = _display(row.get("number"))
            if not _SYS_ID.fullmatch(sys_id) or not number:
                continue
            cases.append(
                CaseRecord(
                    id=f"SNOW-{number[:94]}",
                    external_key=sys_id.lower(),
                    source="servicenow",
                    title=_display(row.get("short_description"))[:120] or number,
                    requester=_display(row.get("caller_id"))[:80] or "ServiceNow requester",
                    channel="ServiceNow",
                    created_at=_display(row.get("sys_created_on"))[:64],
                    priority=_display(row.get("priority"))[:30] or "Untriaged",
                    category=_display(row.get("category"))[:80] or "Incident",
                    status=_display(row.get("state"))[:50] or "Open",
                    body=_display(row.get("description"))[:4000],
                    impact="Impact not verified",
                    tags=["servicenow", "external-ticket"],
                    source_created_at=_raw_value(row.get("sys_created_on")),
                    source_updated_at=_raw_value(row.get("sys_updated_on")),
                    closed_at=_raw_value(row.get("closed_at") or row.get("resolved_at")),
                )
            )
        return cases

    async def get_request_details(self, issue_key: str) -> dict[str, object]:
        if not _SYS_ID.fullmatch(issue_key):
            raise ServiceNowConfigurationError(
                "ServiceNow record ID must be a 32-character sys_id."
            )
        payload = await self._get_json(
            f"/api/now/table/{self.config.incident_table}/{issue_key.lower()}",
            params={
                "sysparm_fields": _INCIDENT_FIELDS,
                "sysparm_display_value": "all",
            },
        )
        if not isinstance(payload, dict) or not isinstance(payload.get("result"), dict):
            raise ServiceNowRequestError(
                "ServiceNow incident response has an unsupported shape."
            )
        row = payload["result"]
        if str(row.get("sys_id", "")).lower() != issue_key.lower():
            raise ServiceNowRequestError(
                "ServiceNow returned a different incident than the requested record."
            )
        assignment_group = _raw_value(row.get("assignment_group"))
        if (
            not _SYS_ID.fullmatch(assignment_group)
            or assignment_group.lower() != self.config.assignment_group_sys_id.lower()
        ):
            raise ServiceNowConfigurationError(
                "ServiceNow incident is outside the selected assignment group. Sync the queue before continuing."
            )
        summary = _display(row.get("short_description"))[:120]
        description = _display(row.get("description"))[:4000]
        status = _display(row.get("state"))[:50]
        priority = _display(row.get("priority"))[:30]
        fingerprint_payload = json.dumps(
            [
                summary,
                description,
                status,
                priority,
                assignment_group.lower(),
            ],
            ensure_ascii=False,
            separators=(",", ":"),
        )
        return {
            "summary": summary,
            "description": description,
            "status": status,
            "priority": priority,
            "source_snapshot_hash": hashlib.sha256(
                fingerprint_payload.encode("utf-8")
            ).hexdigest(),
        }

    async def publish_public_reply(self, issue_key: str, body: str) -> dict[str, str]:
        del issue_key, body
        raise ServiceNowConfigurationError(
            "ServiceNow public replies are disabled until they are verified against a test instance."
        )


def _result_rows(payload: object) -> list[dict[str, object]]:
    if not isinstance(payload, dict) or not isinstance(payload.get("result"), list):
        raise ServiceNowRequestError(
            "ServiceNow table response has an unsupported shape."
        )
    return [row for row in payload["result"] if isinstance(row, dict)]


def _display(value: object) -> str:
    if isinstance(value, str):
        return value.strip()
    if isinstance(value, dict):
        display = value.get("display_value")
        if isinstance(display, str):
            return display.strip()
    return ""


def _raw_value(value: object) -> str:
    if isinstance(value, dict):
        raw = value.get("value")
        if isinstance(raw, str):
            return raw.strip()
    if isinstance(value, str):
        return value.strip()
    return ""

