from __future__ import annotations

import asyncio
import hashlib
import json
import os
import re
from collections.abc import Callable
from dataclasses import dataclass
from datetime import UTC, datetime
from ipaddress import ip_address
from urllib.parse import quote, urlparse

import httpx

from .secret_sources import read_secret_from_env

_MAX_MODEL_RESPONSE_BYTES = 1_048_576


async def _read_bounded_json(response: httpx.Response) -> object:
    """Read a provider response with a strict wire-byte ceiling."""
    headers = response.headers
    content_length = str(headers.get("content-length", "")).strip()
    if content_length:
        if not content_length.isdecimal():
            raise ProviderError("Model returned an invalid response length.")
        if int(content_length) > _MAX_MODEL_RESPONSE_BYTES:
            raise ProviderError("Model response exceeded the configured size limit.")

    content_encoding = str(headers.get("content-encoding", "identity")).strip().lower()
    if content_encoding not in {"", "identity"}:
        raise ProviderError("Model response used an unsupported content encoding.")

    body = bytearray()
    async for chunk in response.aiter_raw(chunk_size=64 * 1024):
        if len(body) + len(chunk) > _MAX_MODEL_RESPONSE_BYTES:
            raise ProviderError("Model response exceeded the configured size limit.")
        body.extend(chunk)
    try:
        return json.loads(body)
    except (UnicodeDecodeError, json.JSONDecodeError, RecursionError) as exc:
        raise ProviderError("Model returned an invalid JSON response.") from exc


def model_destination_scope(provider: str, base_url: str) -> str:
    """Return a stable, non-secret binding for credentials and data consent."""
    destination = base_url.strip().rstrip("/")
    if provider == "anthropic":
        destination = "https://api.anthropic.com/v1/messages"
    return hashlib.sha256(f"{provider}\0{destination}".encode()).hexdigest()


def _max_model_calls_per_run() -> int:
    try:
        configured = int(os.getenv("MAX_MODEL_CALLS_PER_RUN", "24"))
    except ValueError:
        return 1
    return max(1, min(40, configured))


def _max_model_calls_per_day() -> int:
    try:
        configured = int(os.getenv("MAX_MODEL_CALLS_PER_DAY", "500"))
    except ValueError:
        return 1
    return max(1, min(10_000, configured))


@dataclass(frozen=True)
class ProviderConfig:
    provider: str
    model: str
    api_key: str
    base_url: str
    timeout: float
    max_calls: int
    external_ticket_consent: bool | None = None
    max_calls_per_day: int = 500

    @classmethod
    def from_env(cls) -> ProviderConfig:
        explicit_provider = os.getenv("MODEL_PROVIDER", "").strip().lower()
        groq_key = os.getenv("GROQ_API_KEY", "").strip()
        provider = explicit_provider or "demo"
        base_url = os.getenv("MODEL_BASE_URL", "").strip().rstrip("/")
        if provider == "openai-compatible" and not base_url and groq_key:
            base_url = "https://api.groq.com/openai/v1"
        groq_endpoint = (urlparse(base_url).hostname or "").casefold() == "api.groq.com"
        api_key = read_secret_from_env("MODEL_API_KEY")
        ollama_cloud_key = os.getenv("OLLAMA_API_KEY", "").strip()
        if (
            not api_key
            and provider == "openai-compatible"
            and (urlparse(base_url).hostname or "").casefold() == "ollama.com"
        ):
            api_key = ollama_cloud_key
        model_key_is_configured = bool(api_key)
        if not api_key and provider == "openai-compatible" and groq_endpoint:
            api_key = groq_key
        key_scope = os.getenv("MODEL_API_KEY_SCOPE", "").strip()
        if model_key_is_configured and key_scope != model_destination_scope(
            provider, base_url
        ):
            api_key = ""
        model = os.getenv("MODEL_NAME", "").strip()
        if not model:
            model = (
                "openai/gpt-oss-20b"
                if provider == "openai-compatible" and groq_endpoint
                else "Synthetic workflow model"
            )
        return cls(
            provider=provider,
            model=model,
            api_key=api_key,
            base_url=base_url,
            timeout=float(os.getenv("MODEL_TIMEOUT_SECONDS", "30")),
            max_calls=_max_model_calls_per_run(),
            max_calls_per_day=_max_model_calls_per_day(),
        )

    @property
    def live(self) -> bool:
        if self.provider == "ollama-local":
            return bool(
                self.model
                and is_ollama_local_endpoint(
                    self.base_url,
                    allow_compose_service=ollama_compose_endpoint_enabled(),
                )
            )
        return self.provider in {"openai-compatible", "anthropic"} and bool(
            self.api_key
        )

    @property
    def requires_external_ticket_consent(self) -> bool:
        return self.provider == "anthropic" or (
            self.provider == "openai-compatible"
            and not _is_loopback_endpoint(self.base_url)
        )

    @property
    def external_ticket_inference_allowed(self) -> bool:
        if self.external_ticket_consent is not None:
            return self.external_ticket_consent
        accepted = os.getenv(
            "ALLOW_EXTERNAL_TICKET_INFERENCE", "false"
        ).strip().lower() in {
            "1",
            "true",
            "yes",
        }
        consent_scope = os.getenv("MODEL_CONSENT_SCOPE", "").strip()
        return accepted and consent_scope == model_destination_scope(
            self.provider, self.base_url
        )

    @classmethod
    def council_profile(cls) -> ProviderConfig | None:
        return cls._scoped_secondary_profile("COUNCIL", max_calls=2)

    @classmethod
    def judge_profile(cls) -> ProviderConfig | None:
        return cls._scoped_secondary_profile("JUDGE", max_calls=1)

    @classmethod
    def agent_profile(cls, profile_id: str) -> ProviderConfig | None:
        """Resolve a named runner-side model profile without exposing its secret.

        Workflow definitions store only this stable identifier. The concrete
        endpoint and credential are resolved on the runner after the workflow
        version is compiled, so secrets never become part of workflow metadata.
        """
        profiles = {
            "primary": cls.from_env(),
            "council": cls.council_profile(),
            "judge": cls.judge_profile(),
        }
        profile = profiles.get(profile_id)
        return profile if profile is not None and (profile.live or profile.provider == "demo") else None

    @classmethod
    def public_agent_profiles(cls) -> list[dict[str, str]]:
        """Return only safe model labels and stable refs for UI configuration."""
        public: list[dict[str, str]] = []
        for profile_id in ("primary", "council", "judge"):
            profile = cls.agent_profile(profile_id)
            if profile is None:
                continue
            public.append({
                "id": profile_id,
                "provider": profile.provider,
                "model": profile.model,
            })
        return public

    @classmethod
    def _scoped_secondary_profile(
        cls, prefix: str, *, max_calls: int
    ) -> ProviderConfig | None:
        provider = os.getenv(f"{prefix}_PROVIDER", "").strip().lower()
        model = os.getenv(f"{prefix}_MODEL", "").strip()
        api_key = read_secret_from_env(f"{prefix}_API_KEY")
        base_url = os.getenv(f"{prefix}_BASE_URL", "").strip().rstrip("/")
        if not provider or not model or not api_key:
            return None
        scope = model_destination_scope(provider, base_url)
        if os.getenv(f"{prefix}_API_KEY_SCOPE", "").strip() != scope:
            return None
        probe = cls(
            provider=provider,
            model=model,
            api_key=api_key,
            base_url=base_url,
            timeout=float(os.getenv("MODEL_TIMEOUT_SECONDS", "30")),
            max_calls=max_calls,
        )
        consent = True
        if probe.requires_external_ticket_consent:
            consent = (
                os.getenv(f"ALLOW_{prefix}_EXTERNAL_TICKET_INFERENCE", "false")
                .strip()
                .lower()
                in {"1", "true", "yes"}
                and os.getenv(f"{prefix}_CONSENT_SCOPE", "").strip() == scope
            )
            if not consent:
                return None
        return cls(
            provider=provider,
            model=model,
            api_key=api_key,
            base_url=base_url,
            timeout=probe.timeout,
            max_calls=max_calls,
            external_ticket_consent=consent,
        )


class ProviderError(RuntimeError):
    pass


async def check_provider_connection(config: ProviderConfig) -> dict[str, object]:
    """Check provider and selected-model availability without sending a prompt."""
    checked_at = datetime.now(UTC).isoformat()
    result: dict[str, object] = {
        "provider": config.provider,
        "model": config.model,
        "checked_at": checked_at,
        "endpoint_reachable": False,
        "model_available": False,
        "inference_sent": False,
        "ticket_content_sent": False,
    }
    if config.provider == "demo":
        return {**result, "status": "ready", "endpoint_reachable": True, "model_available": True}
    if config.provider == "ollama-local":
        if not is_ollama_local_endpoint(
            config.base_url,
            allow_compose_service=ollama_compose_endpoint_enabled(),
        ) or not config.model:
            return {**result, "status": "misconfigured"}
        url = f"{config.base_url.rstrip('/')}/api/tags"
        headers: dict[str, str] = {}
        trust_env = False
    elif config.provider == "anthropic":
        if not config.api_key or not config.model:
            return {**result, "status": "not_configured"}
        url = f"https://api.anthropic.com/v1/models/{quote(config.model, safe='')}"
        headers = {
            "x-api-key": config.api_key,
            "anthropic-version": os.getenv("ANTHROPIC_API_VERSION", "2023-06-01"),
        }
        trust_env = True
    elif config.provider == "openai-compatible":
        if not config.api_key or not config.model or not config.base_url:
            return {**result, "status": "not_configured"}
        parsed = urlparse(config.base_url)
        host = (parsed.hostname or "").casefold()
        try:
            address = ip_address(host) if host else None
        except ValueError:
            address = None
        loopback = bool(address and address.is_loopback) or host == "localhost"
        try:
            port = parsed.port
        except ValueError:
            return {**result, "status": "misconfigured"}
        if (
            parsed.username
            or parsed.password
            or parsed.query
            or parsed.fragment
            or not parsed.netloc
            or (parsed.scheme != "https" and not (parsed.scheme == "http" and loopback))
            or (parsed.scheme == "https" and port not in (None, 443))
        ):
            return {**result, "status": "misconfigured"}
        url = f"{config.base_url.rstrip('/')}/models/{quote(config.model, safe='')}"
        headers = {"Authorization": f"Bearer {config.api_key}"}
        trust_env = True
    else:
        return {**result, "status": "not_supported"}

    try:
        async with httpx.AsyncClient(
            timeout=config.timeout,
            trust_env=trust_env,
            follow_redirects=False,
        ) as client, client.stream(
            "GET",
            url,
            headers={**headers, "Accept-Encoding": "identity"},
        ) as response:
            if response.status_code == 404:
                return {**result, "status": "model_unavailable", "endpoint_reachable": True}
            if response.status_code in {401, 403}:
                return {**result, "status": "credentials_rejected", "endpoint_reachable": True}
            if response.is_error:
                return {
                    **result,
                    "status": "provider_error",
                    "endpoint_reachable": True,
                    "http_status": response.status_code,
                }
            payload = await _read_bounded_json(response)
        model_id = payload.get("id") if isinstance(payload, dict) else None
        if config.provider == "ollama-local":
            _validate_local_ollama_model(payload, config.model)
            model_available = True
        else:
            model_available = model_id == config.model
        return {
            **result,
            "status": "ready" if model_available else "model_unavailable",
            "endpoint_reachable": True,
            "model_available": model_available,
        }
    except httpx.HTTPError as exc:
        return {**result, "status": "unreachable", "error_type": type(exc).__name__}
    except (ValueError, KeyError, ProviderError):
        return {**result, "status": "invalid_response", "endpoint_reachable": True}


def _is_loopback_endpoint(base_url: str) -> bool:
    parsed = urlparse(base_url)
    if parsed.scheme != "http" or not parsed.hostname:
        return False
    try:
        address = ip_address(parsed.hostname)
    except ValueError:
        return parsed.hostname.lower() == "localhost"
    return address.is_loopback


def ollama_compose_endpoint_enabled() -> bool:
    """Whether the isolated Compose Ollama service is explicitly enabled."""
    return os.getenv("SUPPORT_OLLAMA_COMPOSE_ENDPOINT_ENABLED", "").strip().casefold() == "true"


def is_ollama_local_endpoint(
    base_url: str, *, allow_compose_service: bool = False
) -> bool:
    try:
        parsed = urlparse(base_url)
        host = (parsed.hostname or "").casefold()
        port = parsed.port
        is_loopback = _is_loopback_endpoint(base_url)
        is_compose_service = (
            allow_compose_service
            and host == "ollama"
            and port == 11434
            and parsed.scheme == "http"
        )
        return (is_loopback or is_compose_service) and (
            not parsed.username
            and not parsed.password
            and not parsed.query
            and not parsed.fragment
            and parsed.path in {"", "/"}
            and (port in (None, 80, 11434) if is_loopback else port == 11434)
        )
    except ValueError:
        return False


def _ollama_text(response_json: object) -> str:
    if not isinstance(response_json, dict):
        raise ProviderError("Model returned an invalid response shape.")
    message = response_json.get("message")
    if not isinstance(message, dict) or not isinstance(message.get("content"), str):
        raise ProviderError("Model returned an invalid response shape.")
    return message["content"]


def _validate_local_ollama_model(response_json: object, requested_model: str) -> None:
    if not isinstance(response_json, dict):
        raise ProviderError("Ollama local model list has an invalid response shape.")
    models = response_json.get("models")
    if not isinstance(models, list):
        raise ProviderError("Ollama local model list has an invalid response shape.")
    for model in models:
        if not isinstance(model, dict) or model.get("name") != requested_model:
            continue
        # Ollama Cloud model tags are represented by a tiny metadata stub in
        # /api/tags; rejecting small entries prevents a local daemon from
        # silently routing ticket prompts to its cloud service.
        size = model.get("size")
        if isinstance(size, int) and size >= 16 * 1024 * 1024:
            return
        break
    raise ProviderError(
        "The selected Ollama model is not present as a local model; remote/cloud model tags are refused."
    )


def _anthropic_text(response_json: object) -> str:
    if not isinstance(response_json, dict):
        raise ProviderError("Model returned an invalid response shape.")
    parts = response_json.get("content")
    if not isinstance(parts, list):
        raise ProviderError("Model returned an invalid response shape.")
    return "\n".join(
        part["text"]
        for part in parts
        if isinstance(part, dict)
        and part.get("type") == "text"
        and isinstance(part.get("text"), str)
    )


def configured_output_token_limit() -> int:
    try:
        value = int(os.getenv("MODEL_MAX_OUTPUT_TOKENS", "2048"))
    except ValueError:
        value = 2048
    return max(128, min(2048, value))


def configured_model_input_limit_bytes() -> int:
    try:
        value = int(os.getenv("MODEL_MAX_INPUT_BYTES", "65536"))
    except ValueError:
        value = 65536
    return max(4096, min(524288, value))


def _rate_limit_delay(response: object, attempt: int) -> float:
    headers = getattr(response, "headers", {})
    reset = str(headers.get("x-ratelimit-reset-tokens", "")).strip()
    retry_after = str(headers.get("retry-after", "")).strip()
    candidate = reset or retry_after
    match = re.fullmatch(r"(\d+(?:\.\d+)?)\s*(ms|s|m)?", candidate, re.IGNORECASE)
    if match:
        amount = float(match.group(1))
        unit = (match.group(2) or "s").lower()
        delay = (
            amount / 1000 if unit == "ms" else amount * 60 if unit == "m" else amount
        )
    else:
        delay = float(2**attempt)
    return max(0.5, min(60.0, delay + attempt * 0.25))


async def _post_with_rate_limit_retry(
    client: httpx.AsyncClient,
    url: str,
    *,
    headers: dict[str, str],
    json: dict[str, object],
    reserve_retry: Callable[[], None] | None = None,
) -> object:
    request_body = json
    rate_limit_retries = 0
    schema_retries = 0
    retry_pending = False
    for _ in range(5):
        if retry_pending:
            if reserve_retry is not None:
                reserve_retry()
            retry_pending = False
        async with client.stream(
            "POST",
            url,
            headers={**headers, "Accept-Encoding": "identity"},
            json=request_body,
        ) as response:
            status = response.status_code
            if status == 429 and rate_limit_retries < 2:
                await asyncio.sleep(_rate_limit_delay(response, rate_limit_retries))
                rate_limit_retries += 1
                retry_pending = True
                continue
            if status == 400 and schema_retries < 2:
                try:
                    body = await _read_bounded_json(response)
                    error = body.get("error", {}) if isinstance(body, dict) else {}
                    invalid_schema_output = (
                        isinstance(error, dict)
                        and error.get("code") == "json_validate_failed"
                        and isinstance(request_body.get("response_format"), dict)
                        and request_body["response_format"].get("type") == "json_schema"
                    )
                except (ProviderError, TypeError, ValueError):
                    invalid_schema_output = False
                if invalid_schema_output:
                    retry_body = dict(request_body)
                    messages = request_body.get("messages")
                    if isinstance(messages, list):
                        retry_messages = [
                            dict(item) for item in messages if isinstance(item, dict)
                        ]
                        if retry_messages and isinstance(
                            retry_messages[0].get("content"), str
                        ):
                            retry_messages[0]["content"] += (
                                " Return every required field in the response schema; "
                                "include empty arrays instead of omitting fields."
                            )
                        retry_body["messages"] = retry_messages
                    request_body = retry_body
                    schema_retries += 1
                    retry_pending = True
                    continue
            response.raise_for_status()
            return await _read_bounded_json(response)
    raise ProviderError("Model retry budget was exhausted.")


def _openai_compatible_text(response_json: object) -> str:
    if not isinstance(response_json, dict):
        raise ProviderError("Model returned an invalid response shape.")
    choices = response_json.get("choices")
    if not isinstance(choices, list) or not choices or not isinstance(choices[0], dict):
        raise ProviderError("Model returned an invalid response shape.")
    message = choices[0].get("message")
    if not isinstance(message, dict) or not isinstance(message.get("content"), str):
        raise ProviderError("Model returned an invalid response shape.")
    return message["content"]


def _json_schema_prompt_instruction(response_format: dict[str, object] | None) -> str:
    if not isinstance(response_format, dict) or response_format.get("type") != "json_schema":
        return ""
    wrapper = response_format.get("json_schema")
    schema = wrapper.get("schema") if isinstance(wrapper, dict) else None
    if not isinstance(schema, dict):
        return ""
    serialized = json.dumps(schema, ensure_ascii=True, separators=(",", ":"))
    return (
        " Return exactly one JSON object conforming to this JSON Schema. Include every "
        "required field, add no other properties, and do not include Markdown or commentary. "
        "The application validates the response against the schema: "
        f"{serialized}"
    )


def _safe_usage_count(value: object) -> int | None:
    if (
        not isinstance(value, int)
        or isinstance(value, bool)
        or value < 0
        or value > 1_000_000_000
    ):
        return None
    return value


def _report_usage(
    response_json: object,
    callback: Callable[[int | None, int | None], None] | None,
    *,
    provider: str,
) -> None:
    if callback is None:
        return
    if not isinstance(response_json, dict):
        callback(None, None)
        return
    if provider == "ollama-local":
        input_tokens = response_json.get("prompt_eval_count")
        output_tokens = response_json.get("eval_count")
    else:
        usage = response_json.get("usage")
        if not isinstance(usage, dict):
            callback(None, None)
            return
    if provider == "anthropic":
        input_tokens = usage.get("input_tokens")
        output_tokens = usage.get("output_tokens")
    elif provider != "ollama-local":
        input_tokens = usage.get("prompt_tokens")
        output_tokens = usage.get("completion_tokens")
    callback(_safe_usage_count(input_tokens), _safe_usage_count(output_tokens))


async def generate(
    config: ProviderConfig,
    system: str,
    prompt: str,
    response_format: dict[str, object] | None = None,
    reserve_retry: Callable[[], None] | None = None,
    on_usage: Callable[[int | None, int | None], None] | None = None,
) -> str:
    if (
        config.requires_external_ticket_consent
        and not config.external_ticket_inference_allowed
    ):
        raise ProviderError(
            "External ticket inference is not approved for this model destination."
        )
    if not config.live:
        return ""
    schema_prompt_instruction = ""
    if config.provider == "openai-compatible" and response_format:
        try:
            host = (urlparse(config.base_url).hostname or "").casefold()
        except ValueError:
            host = ""
        if host not in {"api.openai.com", "api.groq.com"}:
            schema_prompt_instruction = _json_schema_prompt_instruction(response_format)
            if schema_prompt_instruction:
                system = system + schema_prompt_instruction
    prompt_content_bytes = len(system.encode("utf-8")) + len(prompt.encode("utf-8"))
    max_input_bytes = configured_model_input_limit_bytes()
    if prompt_content_bytes > max_input_bytes:
        raise ProviderError(
            "Model request exceeded the configured prompt-content size limit; no provider request was sent."
        )
    if config.provider == "ollama-local" and not is_ollama_local_endpoint(
        config.base_url,
        allow_compose_service=ollama_compose_endpoint_enabled(),
    ):
        raise ProviderError(
            "The ollama-local provider only allows an HTTP loopback endpoint."
        )
    if config.provider == "openai-compatible":
        parsed = urlparse(config.base_url)
        try:
            host = parsed.hostname or ""
            try:
                address = ip_address(host) if host else None
            except ValueError:
                # DNS names are valid remote providers; only literal addresses
                # need IP classification for the loopback HTTP exception.
                address = None
            loopback = bool(address and address.is_loopback) or host == "localhost"
            port = parsed.port
        except ValueError as exc:
            raise ProviderError("Model endpoint URL is invalid.") from exc
        if (
            parsed.username
            or parsed.password
            or parsed.query
            or parsed.fragment
            or not parsed.netloc
            or (parsed.scheme != "https" and not (parsed.scheme == "http" and loopback))
            or (parsed.scheme == "https" and port not in (None, 443))
        ):
            raise ProviderError(
                "Model endpoint must use HTTPS, or HTTP on a local loopback host, without credentials, query, or fragment."
            )
    try:
        async with httpx.AsyncClient(
            timeout=config.timeout,
            trust_env=config.provider != "ollama-local",
            follow_redirects=False,
        ) as client:
            if config.provider == "ollama-local":
                ollama_request: dict[str, object] = {
                    "model": config.model,
                    "stream": False,
                    "messages": [
                        {"role": "system", "content": system},
                        {"role": "user", "content": prompt},
                    ],
                    "options": {
                        "temperature": 0.2,
                        "num_predict": configured_output_token_limit(),
                    },
                }
                if response_format:
                    if response_format.get("type") == "json_schema":
                        schema_wrapper = response_format.get("json_schema")
                        schema = (
                            schema_wrapper.get("schema")
                            if isinstance(schema_wrapper, dict)
                            else None
                        )
                        if isinstance(schema, dict):
                            ollama_request["format"] = schema
                    else:
                        ollama_request["format"] = "json"
                async with client.stream(
                    "GET",
                    f"{config.base_url.rstrip('/')}/api/tags",
                    headers={"Accept-Encoding": "identity"},
                ) as model_list:
                    model_list.raise_for_status()
                    _validate_local_ollama_model(
                        await _read_bounded_json(model_list), config.model
                    )
                async with client.stream(
                    "POST",
                    f"{config.base_url.rstrip('/')}/api/chat",
                    headers={
                        "content-type": "application/json",
                        "Accept-Encoding": "identity",
                    },
                    json=ollama_request,
                ) as response:
                    response.raise_for_status()
                    response_json = await _read_bounded_json(response)
                    _report_usage(response_json, on_usage, provider="ollama-local")
                    return _ollama_text(response_json)
            if config.provider == "anthropic":
                anthropic_request: dict[str, object] = {
                    "model": config.model,
                    "max_tokens": configured_output_token_limit(),
                    "system": system,
                    "messages": [{"role": "user", "content": prompt}],
                }
                if response_format and response_format.get("type") == "json_schema":
                    schema_wrapper = response_format.get("json_schema")
                    schema = (
                        schema_wrapper.get("schema")
                        if isinstance(schema_wrapper, dict)
                        else None
                    )
                    if isinstance(schema, dict):
                        anthropic_request["output_config"] = {
                            "format": {"type": "json_schema", "schema": schema}
                        }
                response = await _post_with_rate_limit_retry(
                    client,
                    "https://api.anthropic.com/v1/messages",
                    headers={
                        "x-api-key": config.api_key,
                        "anthropic-version": os.getenv(
                            "ANTHROPIC_API_VERSION", "2023-06-01"
                        ),
                        "content-type": "application/json",
                    },
                    json=anthropic_request,
                    reserve_retry=reserve_retry,
                )
                _report_usage(response, on_usage, provider="anthropic")
                return _anthropic_text(response)

            if config.provider == "openai-compatible" and config.base_url:
                request_body: dict[str, object] = {
                    "model": config.model,
                    "messages": [
                        {"role": "system", "content": system},
                        {"role": "user", "content": prompt},
                    ],
                    "temperature": 0.2,
                }
                host = (urlparse(config.base_url).hostname or "").casefold()
                if host == "api.groq.com":
                    request_body["max_completion_tokens"] = configured_output_token_limit()
                    if config.model.startswith("openai/gpt-oss-"):
                        request_body["reasoning_effort"] = os.getenv(
                            "GROQ_REASONING_EFFORT", "low"
                        )
                        request_body["reasoning_format"] = "hidden"
                else:
                    request_body["max_tokens"] = configured_output_token_limit()
                if response_format:
                    if host == "ollama.com":
                        if not schema_prompt_instruction:
                            messages = request_body.get("messages")
                            if (
                                isinstance(messages, list)
                                and messages
                                and isinstance(messages[0], dict)
                            ):
                                messages[0]["content"] = (
                                    str(messages[0].get("content", ""))
                                    + " Return only one valid JSON object matching the requested fields. "
                                    "Do not add Markdown fences or commentary; the application validates the response."
                                )
                    elif response_format.get("type") == "json_schema" and host not in {
                        "api.openai.com",
                        "api.groq.com",
                    }:
                        request_body["response_format"] = {"type": "json_object"}
                    else:
                        request_body["response_format"] = response_format
                response = await _post_with_rate_limit_retry(
                    client,
                    f"{config.base_url}/chat/completions",
                    headers={"Authorization": f"Bearer {config.api_key}"},
                    json=request_body,
                    reserve_retry=reserve_retry,
                )
                _report_usage(response, on_usage, provider="openai-compatible")
                return _openai_compatible_text(response)
    except (httpx.HTTPError, KeyError, ValueError) as exc:
        raise ProviderError(f"Model request failed: {type(exc).__name__}") from exc
    raise ProviderError(
        "Provider is not configured. Use demo mode or set provider, model, endpoint, and key."
    )
