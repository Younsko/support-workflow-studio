from __future__ import annotations

import asyncio
import os
import random
from dataclasses import dataclass, field
from datetime import UTC, datetime
from email.utils import parsedate_to_datetime
from urllib.parse import urlparse

import httpx

from .connector_sdk import (
    ConnectorRegistrationError,
    ITSMAdapter,
    ITSMConnectorRegistry,
)
from .schemas import CaseRecord
from .secret_sources import read_secret_from_env
from .servicenow import (
    ServiceNowAdapter,
    ServiceNowConfig,
    ServiceNowConfigurationError,
)
from .ticket_snapshot import jira_ticket_fingerprint


class ITSMConfigurationError(RuntimeError):
    pass


class ITSMRequestError(RuntimeError):
    pass


class ITSMOutcomeUnknown(ITSMRequestError):
    """A provider may have accepted a write without confirming its outcome."""


class JiraConfigurationError(ITSMConfigurationError):
    pass


class JiraRequestError(ITSMRequestError):
    pass


class JiraOutcomeUnknown(JiraRequestError, ITSMOutcomeUnknown):
    """Jira may have accepted a write, so the caller must not retry blindly."""


_MAX_JIRA_RESPONSE_BYTES = 1_048_576


@dataclass(frozen=True)
class JiraConfig:
    base_url: str
    email: str
    api_token: str = field(repr=False)
    service_desk_id: str
    queue_id: str

    @classmethod
    def from_env(cls) -> JiraConfig:
        api_token = read_secret_from_env("JSM_API_TOKEN")
        return cls(
            base_url=os.getenv("JSM_BASE_URL", "").strip().rstrip("/"),
            email=os.getenv("JSM_USER_EMAIL", "").strip(),
            api_token=api_token,
            service_desk_id=os.getenv("JSM_SERVICE_DESK_ID", "").strip(),
            queue_id=os.getenv("JSM_QUEUE_ID", "").strip(),
        )

    @property
    def configured(self) -> bool:
        return bool(
            self.auth_configured
            and self.service_desk_id
            and self.queue_id
        )

    @property
    def auth_configured(self) -> bool:
        return bool(self.base_url and self.email and self.api_token)

    def validate(self, require_queue_ids: bool = True) -> None:
        if not self.auth_configured:
            raise JiraConfigurationError("Jira site, account email, and API token are required.")
        parsed = urlparse(self.base_url)
        host = (parsed.hostname or "").lower()
        try:
            port = parsed.port
        except ValueError as exc:
            raise JiraConfigurationError("Jira Cloud URL has an invalid port.") from exc
        if (
            parsed.scheme != "https"
            or parsed.username is not None
            or parsed.password is not None
            or port not in (None, 443)
            or parsed.query
            or parsed.fragment
            or parsed.path not in ("", "/")
        ):
            raise JiraConfigurationError(
                "Jira Cloud URL must be an HTTPS site URL without embedded credentials."
            )
        if host != "atlassian.net" and not host.endswith(".atlassian.net"):
            raise JiraConfigurationError(
                "This connector currently supports Jira Cloud sites on atlassian.net only."
            )
        if require_queue_ids and (
            not self.service_desk_id.isdigit() or not self.queue_id.isdigit()
        ):
            raise JiraConfigurationError(
                "Service desk ID and queue ID must be numeric values from Jira."
            )


def _extract_text(value: object) -> str:
    if isinstance(value, str):
        return value
    if isinstance(value, list):
        return " ".join(filter(None, (_extract_text(item) for item in value)))
    if isinstance(value, dict):
        if isinstance(value.get("text"), str):
            return value["text"]
        ignored_keys = {"type", "version", "attrs"}
        return " ".join(
            filter(
                None,
                (
                    _extract_text(item)
                    for key, item in value.items()
                    if key not in ignored_keys
                ),
            )
        )
    return ""


def _http_client(
    config: JiraConfig, require_queue_ids: bool = True
) -> httpx.AsyncClient:
    config.validate(require_queue_ids=require_queue_ids)
    return httpx.AsyncClient(
        base_url=config.base_url,
        auth=(config.email, config.api_token),
        headers={"Accept": "application/json"},
        timeout=20,
        follow_redirects=False,
    )


def _retry_after_delay(response: object, max_wait: float = 5.0) -> float | None:
    headers = getattr(response, "headers", {})
    retry_after = str(
        headers.get("retry-after", headers.get("Retry-After", ""))
    ).strip()
    if not retry_after:
        return None
    try:
        delay = float(retry_after)
    except ValueError:
        try:
            retry_at = parsedate_to_datetime(retry_after)
            if retry_at.tzinfo is None:
                retry_at = retry_at.replace(tzinfo=UTC)
            delay = (retry_at - datetime.now(UTC)).total_seconds()
        except (TypeError, ValueError, OverflowError):
            return None
    if delay < 0 or delay > max_wait:
        return None
    jitter_limit = min(0.25, max_wait - delay)
    return delay + random.uniform(0.0, jitter_limit)


async def _get_with_rate_limit_retry(
    client: httpx.AsyncClient,
    path: str,
    params: dict[str, str | int] | None = None,
    *,
    max_response_bytes: int = _MAX_JIRA_RESPONSE_BYTES,
) -> httpx.Response:
    """Retry safe reads at most twice and cap the decoded Jira response size."""
    if not 1 <= max_response_bytes <= 10_485_760:
        raise ValueError("max_response_bytes must be between 1 and 10 MiB.")
    for attempt in range(3):
        stream = getattr(client, "stream", None)
        if not callable(stream):
            # Lightweight third-party adapter test doubles may implement only
            # get(); production always uses httpx's streaming API below.
            response = (
                await client.get(path)
                if params is None
                else await client.get(path, params=params)
            )
            content = getattr(response, "content", b"")
            if isinstance(content, bytes) and len(content) > max_response_bytes:
                raise JiraRequestError("Jira response exceeded the supported size limit.")
            if getattr(response, "status_code", 200) == 429 and attempt < 2:
                delay = _retry_after_delay(response)
                if delay is not None:
                    await asyncio.sleep(delay)
                    continue
            return response

        async with stream("GET", path, params=params) as response:
            if response.status_code == 429 and attempt < 2:
                delay = _retry_after_delay(response)
                if delay is not None:
                    retry = True
                else:
                    retry = False
            else:
                retry = False
            if retry:
                # Leave the response context before sleeping/retrying.
                pass
            else:
                response.raise_for_status()
                content_length = response.headers.get("content-length", "")
                if content_length.isdigit() and int(content_length) > max_response_bytes:
                    raise JiraRequestError("Jira response exceeded the supported size limit.")
                chunks: list[bytes] = []
                size = 0
                async for chunk in response.aiter_bytes():
                    size += len(chunk)
                    if size > max_response_bytes:
                        raise JiraRequestError("Jira response exceeded the supported size limit.")
                    chunks.append(chunk)
                bounded_response = httpx.Response(
                    response.status_code,
                    headers=response.headers,
                    content=b"".join(chunks),
                    request=response.request,
                    extensions=response.extensions,
                )
        if retry:
            await asyncio.sleep(delay)
            continue
        return bounded_response
    raise AssertionError("Unreachable Jira read retry state.")


async def _read_bounded_jira_response(
    response: httpx.Response, *, max_response_bytes: int = _MAX_JIRA_RESPONSE_BYTES
) -> httpx.Response:
    content_length = response.headers.get("content-length", "")
    if content_length.isdigit() and int(content_length) > max_response_bytes:
        raise JiraRequestError("Jira response exceeded the supported size limit.")
    chunks: list[bytes] = []
    size = 0
    async for chunk in response.aiter_bytes():
        size += len(chunk)
        if size > max_response_bytes:
            raise JiraRequestError("Jira response exceeded the supported size limit.")
        chunks.append(chunk)
    return httpx.Response(
        response.status_code,
        headers=response.headers,
        content=b"".join(chunks),
        request=response.request,
        extensions=response.extensions,
    )


async def list_service_desks(config: JiraConfig) -> list[dict[str, str]]:
    """List at most 200 service desks the authenticated user can access."""
    results: list[dict[str, str]] = []
    try:
        async with _http_client(config, require_queue_ids=False) as client:
            for start in range(0, 200, 50):
                response = await _get_with_rate_limit_retry(
                    client,
                    "/rest/servicedeskapi/servicedesk",
                    {"start": start, "limit": 50},
                )
                response.raise_for_status()
                payload = response.json()
                if not isinstance(payload, dict) or not isinstance(
                    payload.get("values"), list
                ):
                    raise JiraRequestError(
                        "Jira service desk response has an unsupported shape."
                    )
                values = payload["values"]
                for item in values:
                    if not isinstance(item, dict):
                        continue
                    desk_id = str(item.get("id", "")).strip()
                    if not desk_id.isdigit():
                        continue
                    results.append(
                        {
                            "id": desk_id,
                            "name": str(
                                item.get("projectName") or item.get("projectKey") or desk_id
                            )[:120],
                            "key": str(item.get("projectKey") or "")[:40],
                        }
                    )
                if payload.get("isLastPage") is True or len(values) < 50:
                    break
    except JiraRequestError:
        raise
    except httpx.HTTPStatusError as exc:
        raise JiraRequestError(
            f"Jira service desk discovery failed (HTTP {exc.response.status_code})."
        ) from exc
    except (httpx.HTTPError, ValueError) as exc:
        raise JiraRequestError(
            f"Jira service desk discovery failed: {type(exc).__name__}"
        ) from exc
    return results


async def list_service_desk_queues(
    config: JiraConfig, service_desk_id: str
) -> list[dict[str, str]]:
    """List at most 200 queues in one selected service desk; never fetch counts."""
    safe_id = service_desk_id.strip()
    if not safe_id.isdigit():
        raise JiraConfigurationError("Service desk ID must be numeric.")
    results: list[dict[str, str]] = []
    path = f"/rest/servicedeskapi/servicedesk/{safe_id}/queue"
    try:
        async with _http_client(config, require_queue_ids=False) as client:
            for start in range(0, 200, 50):
                response = await _get_with_rate_limit_retry(
                    client, path, {"start": start, "limit": 50}
                )
                response.raise_for_status()
                payload = response.json()
                if not isinstance(payload, dict) or not isinstance(
                    payload.get("values"), list
                ):
                    raise JiraRequestError(
                        "Jira queue discovery response has an unsupported shape."
                    )
                values = payload["values"]
                for item in values:
                    if not isinstance(item, dict):
                        continue
                    queue_id = str(item.get("id", "")).strip()
                    if not queue_id.isdigit():
                        continue
                    results.append(
                        {
                            "id": queue_id,
                            "name": str(item.get("name") or queue_id)[:120],
                        }
                    )
                if payload.get("isLastPage") is True or len(values) < 50:
                    break
    except JiraConfigurationError:
        raise
    except JiraRequestError:
        raise
    except httpx.HTTPStatusError as exc:
        raise JiraRequestError(
            f"Jira queue discovery failed (HTTP {exc.response.status_code})."
        ) from exc
    except (httpx.HTTPError, ValueError) as exc:
        raise JiraRequestError(
            f"Jira queue discovery failed: {type(exc).__name__}"
        ) from exc
    return results


async def list_queue_cases(
    config: JiraConfig, limit: int = 50, start: int = 0
) -> list[CaseRecord]:
    if not config.configured:
        raise JiraConfigurationError(
            "Jira Service Management connection is not configured."
        )
    safe_limit = max(1, min(50, limit))
    safe_start = max(0, start)
    path = f"/rest/servicedeskapi/servicedesk/{config.service_desk_id}/queue/{config.queue_id}/issue"
    try:
        async with _http_client(config) as client:
            response = await _get_with_rate_limit_retry(
                client, path, {"start": safe_start, "limit": safe_limit}
            )
            response.raise_for_status()
            payload = response.json()
    except httpx.HTTPStatusError as exc:
        raise JiraRequestError(
            f"Jira queue read failed (HTTP {exc.response.status_code})."
        ) from exc
    except (httpx.HTTPError, ValueError) as exc:
        raise JiraRequestError(f"Jira queue read failed: {type(exc).__name__}") from exc

    if not isinstance(payload, dict) or not isinstance(payload.get("values"), list):
        raise JiraRequestError("Jira queue response has an unsupported shape.")

    results: list[CaseRecord] = []
    for item in payload["values"]:
        if not isinstance(item, dict):
            continue
        fields = item.get("fields", {})
        if not isinstance(fields, dict):
            continue
        issue_key = str(item.get("key", "")).strip()
        if not issue_key:
            continue
        reporter = fields.get("reporter") or {}
        priority = fields.get("priority") or {}
        status = fields.get("status") or {}
        issue_type = fields.get("issuetype") or {}
        reporter = reporter if isinstance(reporter, dict) else {}
        priority = priority if isinstance(priority, dict) else {}
        status = status if isinstance(status, dict) else {}
        issue_type = issue_type if isinstance(issue_type, dict) else {}
        created = str(fields.get("created", ""))
        results.append(
            CaseRecord(
                id=issue_key,
                external_key=issue_key,
                source="jira-service-management",
                title=str(fields.get("summary") or issue_key)[:120],
                requester=str(reporter.get("displayName") or "Jira requester")[:80],
                channel="Jira Service Management",
                created_at=created,
                priority=str(priority.get("name") or "Untriaged")[:30],
                category=str(issue_type.get("name") or "Service request")[:80],
                status=str(status.get("name") or "Open")[:50],
                body=_extract_text(fields.get("description"))[:4000],
                impact="Impact not verified",
                tags=["jira-cloud", "external-ticket"],
                source_created_at=fields.get("created"),
                source_updated_at=fields.get("updated"),
                closed_at=fields.get("resolutiondate"),
            )
        )
    return results


async def get_request_details(config: JiraConfig, issue_key: str) -> dict[str, object]:
    if not config.configured:
        raise JiraConfigurationError(
            "Jira Service Management connection is not configured."
        )
    if (
        not issue_key
        or len(issue_key) > 80
        or any(
            char
            not in "abcdefghijklmnopqrstuvwxyzABCDEFGHIJKLMNOPQRSTUVWXYZ0123456789-_"
            for char in issue_key
        )
    ):
        raise JiraConfigurationError("Ticket key contains unsupported characters.")
    try:
        async with _http_client(config) as client:
            response = await _get_with_rate_limit_retry(
                client, f"/rest/servicedeskapi/request/{issue_key}"
            )
            response.raise_for_status()
            payload = response.json()
            issue_response = await _get_with_rate_limit_retry(
                client,
                f"/rest/api/3/issue/{issue_key}",
                {
                    "fields": "summary,description,status,priority,issuetype,reporter,updated,resolutiondate"
                },
            )
            issue_response.raise_for_status()
            issue_payload = issue_response.json()
    except httpx.HTTPStatusError as exc:
        raise JiraRequestError(
            f"Jira ticket read failed (HTTP {exc.response.status_code})."
        ) from exc
    except (httpx.HTTPError, ValueError) as exc:
        raise JiraRequestError(
            f"Jira ticket read failed: {type(exc).__name__}"
        ) from exc
    if not isinstance(payload, dict) or not isinstance(
        payload.get("requestFieldValues"), list
    ):
        raise JiraRequestError("Jira request response has an unsupported shape.")
    request_values = payload["requestFieldValues"]
    summary_value = next(
        (
            item.get("value")
            for item in request_values
            if isinstance(item, dict) and item.get("fieldId") == "summary"
        ),
        issue_key,
    )
    description_value = next(
        (
            item.get("value")
            for item in request_values
            if isinstance(item, dict) and item.get("fieldId") == "description"
        ),
        "",
    )
    fields = issue_payload.get("fields") if isinstance(issue_payload, dict) else None
    if not isinstance(fields, dict):
        raise JiraRequestError("Jira issue details response has an unsupported shape.")
    issue_status = fields.get("status")
    issue_priority = fields.get("priority")
    issue_type = fields.get("issuetype")
    reporter = fields.get("reporter")
    issue_status = issue_status if isinstance(issue_status, dict) else {}
    issue_priority = issue_priority if isinstance(issue_priority, dict) else {}
    issue_type = issue_type if isinstance(issue_type, dict) else {}
    reporter = reporter if isinstance(reporter, dict) else {}
    normalized_summary = str(fields.get("summary") or summary_value)
    normalized_description = _extract_text(
        fields.get("description") if fields.get("description") is not None else description_value
    )
    normalized_status = str(issue_status.get("name") or "")
    status_category = issue_status.get("statusCategory")
    status_category = status_category if isinstance(status_category, dict) else {}
    normalized_priority = str(issue_priority.get("name") or "Untriaged")
    normalized_category = str(issue_type.get("name") or "Service request")
    normalized_requester = str(reporter.get("displayName") or "Jira requester")
    return {
        "summary": normalized_summary[:120],
        "description": normalized_description[:4000],
        "status": normalized_status,
        "status_category": str(status_category.get("key") or ""),
        "priority": normalized_priority[:30],
        "category": normalized_category[:80],
        "requester": normalized_requester[:80],
        "source_snapshot_hash": jira_ticket_fingerprint(
            normalized_summary,
            normalized_description,
            normalized_status,
            normalized_priority,
            normalized_category,
            normalized_requester,
        ),
    }


async def create_public_comment(
    config: JiraConfig, issue_key: str, body: str
) -> dict[str, str]:
    if not config.configured:
        raise JiraConfigurationError(
            "Jira Service Management connection is not configured."
        )
    if not body.strip() or len(body) > 10000:
        raise JiraConfigurationError("Comment must contain 1 to 10,000 characters.")
    if (
        not issue_key
        or len(issue_key) > 80
        or any(
            char
            not in "abcdefghijklmnopqrstuvwxyzABCDEFGHIJKLMNOPQRSTUVWXYZ0123456789-_"
            for char in issue_key
        )
    ):
        raise JiraConfigurationError("Ticket key contains unsupported characters.")
    try:
        async with _http_client(config) as client:
            path = f"/rest/servicedeskapi/request/{issue_key}/comment"
            request_body = {"body": body, "public": True}
            stream = getattr(client, "stream", None)
            if callable(stream):
                async with stream("POST", path, json=request_body) as response:
                    if not 200 <= response.status_code < 300:
                        if 300 <= response.status_code < 400 or response.status_code >= 500:
                            raise JiraOutcomeUnknown(
                                f"Jira returned HTTP {response.status_code}; inspect the ticket before retrying."
                            )
                        raise JiraRequestError(
                            f"Jira rejected the comment (HTTP {response.status_code})."
                        )
                    try:
                        bounded_response = await _read_bounded_jira_response(response)
                        payload = bounded_response.json()
                    except JiraRequestError as exc:
                        raise JiraOutcomeUnknown(
                            "Jira returned an oversized success response; inspect the ticket before retrying."
                        ) from exc
                    except ValueError as exc:
                        raise JiraOutcomeUnknown(
                            "Jira returned an unreadable success response; inspect the ticket before retrying."
                        ) from exc
            else:
                # Lightweight connector test doubles may only provide post().
                response = await client.post(path, json=request_body)
                if not 200 <= response.status_code < 300:
                    if 300 <= response.status_code < 400 or response.status_code >= 500:
                        raise JiraOutcomeUnknown(
                            f"Jira returned HTTP {response.status_code}; inspect the ticket before retrying."
                        )
                    raise JiraRequestError(
                        f"Jira rejected the comment (HTTP {response.status_code})."
                    )
                content = getattr(response, "content", b"")
                if isinstance(content, bytes) and len(content) > _MAX_JIRA_RESPONSE_BYTES:
                    raise JiraOutcomeUnknown(
                        "Jira returned an oversized success response; inspect the ticket before retrying."
                    )
                try:
                    payload = response.json()
                except ValueError as exc:
                    raise JiraOutcomeUnknown(
                        "Jira returned an unreadable success response; inspect the ticket before retrying."
                    ) from exc
    except JiraRequestError:
        raise
    except httpx.HTTPError as exc:
        # A timeout can happen after Jira accepted the public comment.
        raise JiraOutcomeUnknown(
            f"Jira comment outcome may be unknown; inspect the ticket before retrying ({type(exc).__name__})."
        ) from exc
    if (
        not isinstance(payload, dict)
        or not isinstance(payload.get("id"), (str, int))
        or not str(payload.get("id", "")).strip()
        or payload.get("public") is not True
    ):
        raise JiraOutcomeUnknown(
            "Jira did not confirm the comment ID and public visibility; inspect the request before retrying."
        )
    return {"id": str(payload["id"]), "public": "True"}


async def get_request_comment(
    config: JiraConfig, issue_key: str, comment_id: str
) -> dict[str, object] | None:
    """Read one Jira comment for fail-closed publish reconciliation."""
    if not config.configured:
        raise JiraConfigurationError(
            "Jira Service Management connection is not configured."
        )
    if (
        not issue_key
        or len(issue_key) > 80
        or any(
            char
            not in "abcdefghijklmnopqrstuvwxyzABCDEFGHIJKLMNOPQRSTUVWXYZ0123456789-_"
            for char in issue_key
        )
    ):
        raise JiraConfigurationError("Ticket key contains unsupported characters.")
    if not comment_id.isdigit() or len(comment_id) > 128:
        raise JiraConfigurationError("Jira comment ID must be numeric.")
    try:
        async with _http_client(config) as client:
            path = f"/rest/servicedeskapi/request/{issue_key}/comment/{comment_id}"
            stream = getattr(client, "stream", None)
            if callable(stream):
                async with stream("GET", path) as response:
                    if response.status_code == 404:
                        return None
                    if response.status_code != 200:
                        raise JiraRequestError(
                            f"Jira comment lookup failed (HTTP {response.status_code})."
                        )
                    bounded_response = await _read_bounded_jira_response(response)
                    payload = bounded_response.json()
            else:
                response = await client.get(path)
                if response.status_code == 404:
                    return None
                if response.status_code != 200:
                    raise JiraRequestError(
                        f"Jira comment lookup failed (HTTP {response.status_code})."
                    )
                content = getattr(response, "content", b"")
                if isinstance(content, bytes) and len(content) > _MAX_JIRA_RESPONSE_BYTES:
                    raise JiraRequestError("Jira response exceeded the supported size limit.")
                payload = response.json()
    except JiraRequestError:
        raise
    except httpx.HTTPError as exc:
        raise JiraRequestError(
            f"Jira comment lookup could not be completed ({type(exc).__name__})."
        ) from exc
    except ValueError as exc:
        raise JiraRequestError("Jira comment response has an unsupported shape.") from exc
    if (
        not isinstance(payload, dict)
        or str(payload.get("id", "")) != comment_id
        or not isinstance(payload.get("body"), str)
        or not isinstance(payload.get("public"), bool)
    ):
        raise JiraRequestError("Jira comment response has an unsupported shape.")
    created = payload.get("created")
    created_at: datetime | None = None
    if isinstance(created, dict):
        epoch_millis = created.get("epochMillis")
        iso8601 = created.get("iso8601")
        if isinstance(epoch_millis, int) and not isinstance(epoch_millis, bool):
            try:
                created_at = datetime.fromtimestamp(epoch_millis / 1000, UTC)
            except (OverflowError, OSError, ValueError):
                created_at = None
        elif isinstance(iso8601, str):
            try:
                parsed = datetime.fromisoformat(iso8601)
                if parsed.tzinfo is not None:
                    created_at = parsed.astimezone(UTC)
            except ValueError:
                created_at = None
    if created_at is None:
        raise JiraRequestError("Jira comment response has no valid creation time.")
    return {
        "id": comment_id,
        "body": payload["body"],
        "public": payload["public"],
        "created_at": created_at.isoformat(),
    }


@dataclass(frozen=True)
class JiraServiceManagementAdapter:
    """Jira Cloud implementation of the normalized :class:`ITSMAdapter`."""

    config: JiraConfig
    provider_id = "jira-service-management"
    capabilities = frozenset(
        {
            "workspace_discovery",
            "queue_discovery",
            "queue_read",
            "request_refresh",
            "public_reply",
        }
    )

    async def list_workspaces(self) -> list[dict[str, str]]:
        return await list_service_desks(self.config)

    async def list_queues(self, workspace_id: str) -> list[dict[str, str]]:
        return await list_service_desk_queues(self.config, workspace_id)

    async def validate_connection(self) -> int:
        """Verify credentials and queue access with a single bounded read."""
        return len(await list_queue_cases(self.config, limit=1))

    async def list_queue_cases(self, limit: int = 50, start: int = 0) -> list[CaseRecord]:
        return await list_queue_cases(self.config, limit=limit, start=start)

    async def get_request_details(self, issue_key: str) -> dict[str, object]:
        return await get_request_details(self.config, issue_key)

    async def publish_public_reply(self, issue_key: str, body: str) -> dict[str, str]:
        return await create_public_comment(self.config, issue_key, body)

    async def get_request_comment(
        self, issue_key: str, comment_id: str
    ) -> dict[str, object] | None:
        return await get_request_comment(self.config, issue_key, comment_id)


ITSM_CONNECTORS = ITSMConnectorRegistry()


def _create_jira_adapter(configuration: object | None) -> ITSMAdapter:
    if configuration is None:
        return JiraServiceManagementAdapter(JiraConfig.from_env())
    if not isinstance(configuration, JiraConfig):
        raise JiraConfigurationError("Jira connector configuration has an unsupported type.")
    return JiraServiceManagementAdapter(configuration)


def _create_servicenow_adapter(configuration: object | None) -> ITSMAdapter:
    if configuration is None:
        return ServiceNowAdapter(ServiceNowConfig.from_env())
    if not isinstance(configuration, ServiceNowConfig):
        raise ServiceNowConfigurationError(
            "ServiceNow connector configuration has an unsupported type."
        )
    return ServiceNowAdapter(configuration)


ITSM_CONNECTORS.register(
    JiraServiceManagementAdapter.provider_id,
    _create_jira_adapter,
)
ITSM_CONNECTORS.register(ServiceNowAdapter.provider_id, _create_servicenow_adapter)


def create_itsm_adapter(
    provider_id: str, config: object | None = None
) -> ITSMAdapter:
    """Construct a registered, contract-checked provider; unknown names fail closed."""
    try:
        return ITSM_CONNECTORS.create(provider_id, config)
    except ConnectorRegistrationError as exc:
        raise JiraConfigurationError(str(exc)) from exc
