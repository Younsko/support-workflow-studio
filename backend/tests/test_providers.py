from __future__ import annotations

import asyncio
import json
from typing import Self

import pytest
from app import providers
from app.providers import ProviderConfig, ProviderError


class FakeResponse:
    def __init__(self, payload: object) -> None:
        self.payload = payload
        self.status_code = 200
        self.headers = {"content-type": "application/json"}
        self.is_error = False

    def raise_for_status(self) -> None:
        return None

    def json(self) -> object:
        return self.payload

    async def aiter_raw(self, chunk_size: int | None = None):
        body = json.dumps(self.payload).encode()
        for offset in range(0, len(body), chunk_size or len(body) or 1):
            yield body[offset : offset + (chunk_size or len(body) or 1)]


class FakeResponseContext:
    def __init__(self, response: FakeResponse) -> None:
        self.response = response

    async def __aenter__(self) -> FakeResponse:
        return self.response

    async def __aexit__(self, *_args: object) -> None:
        return None


class MockBodyStream(providers.httpx.AsyncByteStream):
    def __init__(self, body: bytes) -> None:
        self.body = body

    async def __aiter__(self):
        yield self.body

    async def aclose(self) -> None:
        return None


class FakeAsyncClient:
    def __init__(
        self,
        *,
        response: FakeResponse,
        timeout: float,
        model_response: FakeResponse | None = None,
        **_kwargs: object,
    ) -> None:
        self.response = response
        self.model_response = model_response
        self.timeout = timeout
        self.request: dict[str, object] | None = None
        self.model_list_request: dict[str, object] | None = None

    async def __aenter__(self) -> Self:
        return self

    async def __aexit__(self, *_args: object) -> None:
        return None

    async def post(
        self, url: str, *, headers: dict[str, str], json: dict[str, object]
    ) -> FakeResponse:
        self.request = {"url": url, "headers": headers, "json": json}
        return self.response

    def stream(
        self,
        method: str,
        url: str,
        *,
        headers: dict[str, str],
        json: dict[str, object] | None = None,
    ) -> FakeResponseContext:
        request = {"url": url, "headers": headers, "json": json}
        response = self.response
        if method == "GET":
            self.model_list_request = {"url": url}
            response = self.model_response or self.response
        else:
            self.request = request
        return FakeResponseContext(response)

    async def get(self, url: str) -> FakeResponse:
        self.model_list_request = {"url": url}
        return self.model_response or self.response


def test_groq_requires_explicit_provider(monkeypatch) -> None:
    for name in ("MODEL_PROVIDER", "MODEL_NAME", "MODEL_API_KEY", "MODEL_BASE_URL"):
        monkeypatch.delenv(name, raising=False)
    monkeypatch.setenv("GROQ_API_KEY", "synthetic-groq-key")

    config = ProviderConfig.from_env()

    assert not config.live
    monkeypatch.setenv("MODEL_PROVIDER", "openai-compatible")
    config = ProviderConfig.from_env()
    assert config.provider == "openai-compatible"
    assert config.model == "openai/gpt-oss-20b"
    assert config.base_url == "https://api.groq.com/openai/v1"
    assert config.api_key == "synthetic-groq-key"
    assert config.live is True


def test_explicit_demo_mode_overrides_groq_key(monkeypatch) -> None:
    monkeypatch.setenv("MODEL_PROVIDER", "demo")
    monkeypatch.setenv("GROQ_API_KEY", "synthetic-groq-key")

    config = ProviderConfig.from_env()

    assert config.provider == "demo"
    assert config.live is False


def test_model_call_cap_is_bounded_and_malformed_configuration_fails_closed(monkeypatch) -> None:
    monkeypatch.setenv("MODEL_PROVIDER", "demo")
    monkeypatch.setenv("MAX_MODEL_CALLS_PER_RUN", "1000")
    assert ProviderConfig.from_env().max_calls == 40

    monkeypatch.setenv("MAX_MODEL_CALLS_PER_RUN", "not-a-number")
    assert ProviderConfig.from_env().max_calls == 1


def test_model_input_size_cap_is_bounded_and_malformed_configuration_uses_default(monkeypatch) -> None:
    monkeypatch.setenv("MODEL_MAX_INPUT_BYTES", "2048")
    assert providers.configured_model_input_limit_bytes() == 4096

    monkeypatch.setenv("MODEL_MAX_INPUT_BYTES", "900000")
    assert providers.configured_model_input_limit_bytes() == 524288

    monkeypatch.setenv("MODEL_MAX_INPUT_BYTES", "32768")
    assert providers.configured_model_input_limit_bytes() == 32768

    monkeypatch.setenv("MODEL_MAX_INPUT_BYTES", "not-a-number")
    assert providers.configured_model_input_limit_bytes() == 65536


def test_generate_rejects_oversized_prompt_before_network_request(monkeypatch) -> None:
    monkeypatch.setenv("MODEL_MAX_INPUT_BYTES", "4096")
    config = ProviderConfig(
        provider="openai-compatible",
        model="synthetic-model",
        api_key="synthetic-key",
        base_url="https://llm.example/v1",
        timeout=1,
        max_calls=1,
        external_ticket_consent=True,
    )
    client_created = False

    def unexpected_client(**_kwargs: object) -> FakeAsyncClient:
        nonlocal client_created
        client_created = True
        raise AssertionError("Oversized prompt must be rejected before creating a provider client.")

    monkeypatch.setattr(providers.httpx, "AsyncClient", unexpected_client)
    with pytest.raises(ProviderError, match="prompt-content size limit; no provider request was sent"):
        asyncio.run(providers.generate(config, "s" * 2048, "t" * 2049))
    assert client_created is False


def test_groq_key_is_not_sent_to_another_compatible_host(monkeypatch) -> None:
    monkeypatch.setenv("MODEL_PROVIDER", "openai-compatible")
    monkeypatch.setenv("MODEL_BASE_URL", "https://llm.example/v1")
    monkeypatch.setenv("GROQ_API_KEY", "synthetic-groq-key")
    monkeypatch.delenv("MODEL_API_KEY", raising=False)

    config = ProviderConfig.from_env()

    assert config.base_url == "https://llm.example/v1"
    assert config.api_key == ""
    assert config.live is False


def test_ollama_cloud_key_requires_a_destination_scope(monkeypatch) -> None:
    monkeypatch.setenv("MODEL_PROVIDER", "openai-compatible")
    monkeypatch.setenv("MODEL_BASE_URL", "https://ollama.com/v1")
    monkeypatch.setenv("MODEL_NAME", "synthetic-cloud-model")
    monkeypatch.delenv("MODEL_API_KEY", raising=False)
    monkeypatch.setenv("OLLAMA_API_KEY", "synthetic-ollama-cloud-key")
    monkeypatch.delenv("MODEL_API_KEY_SCOPE", raising=False)

    unscoped = ProviderConfig.from_env()
    assert unscoped.api_key == ""
    assert unscoped.live is False

    scope = providers.model_destination_scope(
        "openai-compatible", "https://ollama.com/v1"
    )
    monkeypatch.setenv("MODEL_API_KEY_SCOPE", scope)
    monkeypatch.setenv("ALLOW_EXTERNAL_TICKET_INFERENCE", "true")
    monkeypatch.setenv("MODEL_CONSENT_SCOPE", scope)
    scoped = ProviderConfig.from_env()

    assert scoped.api_key == "synthetic-ollama-cloud-key"
    assert scoped.live is True
    assert scoped.requires_external_ticket_consent is True
    assert scoped.external_ticket_inference_allowed is True


def test_saved_model_key_and_consent_are_rejected_after_endpoint_change(
    monkeypatch,
) -> None:
    monkeypatch.setenv("MODEL_PROVIDER", "openai-compatible")
    monkeypatch.setenv("MODEL_NAME", "synthetic-model")
    monkeypatch.setenv("MODEL_BASE_URL", "https://api.groq.com/openai/v1")
    monkeypatch.setenv("MODEL_API_KEY", "synthetic-key-for-groq")
    scope = providers.model_destination_scope(
        "openai-compatible", "https://api.groq.com/openai/v1"
    )
    monkeypatch.setenv("MODEL_API_KEY_SCOPE", scope)
    monkeypatch.setenv("ALLOW_EXTERNAL_TICKET_INFERENCE", "true")
    monkeypatch.setenv("MODEL_CONSENT_SCOPE", scope)

    monkeypatch.setenv("MODEL_BASE_URL", "https://api.openai.com/v1")
    config = ProviderConfig.from_env()

    assert config.api_key == ""
    assert config.live is False
    assert config.external_ticket_inference_allowed is False

    monkeypatch.setenv("MODEL_API_KEY", "synthetic-key-for-openai")
    monkeypatch.setenv(
        "MODEL_API_KEY_SCOPE",
        providers.model_destination_scope(
            "openai-compatible", "https://api.openai.com/v1"
        ),
    )
    consent_only_stale = ProviderConfig.from_env()
    assert consent_only_stale.api_key == "synthetic-key-for-openai"
    assert consent_only_stale.live is True
    assert consent_only_stale.external_ticket_inference_allowed is False


def test_legacy_unscoped_model_key_and_consent_fail_closed(monkeypatch) -> None:
    monkeypatch.setenv("MODEL_PROVIDER", "openai-compatible")
    monkeypatch.setenv("MODEL_NAME", "synthetic-model")
    monkeypatch.setenv("MODEL_BASE_URL", "https://api.groq.com/openai/v1")
    monkeypatch.setenv("MODEL_API_KEY", "legacy-unscoped-synthetic-key")
    monkeypatch.delenv("MODEL_API_KEY_SCOPE", raising=False)
    monkeypatch.setenv("ALLOW_EXTERNAL_TICKET_INFERENCE", "true")
    monkeypatch.delenv("MODEL_CONSENT_SCOPE", raising=False)

    config = ProviderConfig.from_env()

    assert config.api_key == ""
    assert config.live is False
    assert config.external_ticket_inference_allowed is False


@pytest.mark.parametrize(
    ("prefix", "profile_factory"),
    [
        ("COUNCIL", ProviderConfig.council_profile),
        ("JUDGE", ProviderConfig.judge_profile),
    ],
)
def test_secondary_model_profiles_require_scoped_credentials_and_consent(
    monkeypatch, prefix, profile_factory
) -> None:
    provider = "openai-compatible"
    endpoint = "https://models.example/v1"
    scope = providers.model_destination_scope(provider, endpoint)
    monkeypatch.setenv(f"{prefix}_PROVIDER", provider)
    monkeypatch.setenv(f"{prefix}_MODEL", "synthetic-review-model")
    monkeypatch.setenv(f"{prefix}_API_KEY", "synthetic-profile-key")
    monkeypatch.setenv(f"{prefix}_BASE_URL", endpoint)

    assert profile_factory() is None

    monkeypatch.setenv(f"{prefix}_API_KEY_SCOPE", scope)
    monkeypatch.setenv(f"ALLOW_{prefix}_EXTERNAL_TICKET_INFERENCE", "true")
    monkeypatch.setenv(f"{prefix}_CONSENT_SCOPE", "stale-synthetic-scope")
    assert profile_factory() is None

    monkeypatch.setenv(f"{prefix}_CONSENT_SCOPE", scope)
    profile = profile_factory()
    assert profile is not None
    assert profile.live is True
    assert profile.external_ticket_inference_allowed is True


def test_agent_profile_lookup_is_runner_local_and_public_metadata_never_contains_keys(monkeypatch) -> None:
    monkeypatch.setenv("MODEL_PROVIDER", "demo")
    monkeypatch.setenv("MODEL_NAME", "Synthetic model")
    monkeypatch.setenv("COUNCIL_PROVIDER", "openai-compatible")
    monkeypatch.setenv("COUNCIL_MODEL", "synthetic-council")
    monkeypatch.setenv("COUNCIL_BASE_URL", "https://models.example/v1")
    monkeypatch.setenv("COUNCIL_API_KEY", "synthetic-council-secret")
    scope = providers.model_destination_scope(
        "openai-compatible", "https://models.example/v1"
    )
    monkeypatch.setenv("COUNCIL_API_KEY_SCOPE", scope)
    monkeypatch.setenv("ALLOW_COUNCIL_EXTERNAL_TICKET_INFERENCE", "true")
    monkeypatch.setenv("COUNCIL_CONSENT_SCOPE", scope)

    assert ProviderConfig.agent_profile("primary").provider == "demo"
    council = ProviderConfig.agent_profile("council")
    assert council is not None and council.model == "synthetic-council"
    assert ProviderConfig.agent_profile("missing") is None
    assert ProviderConfig.public_agent_profiles() == [
        {"id": "primary", "provider": "demo", "model": "Synthetic model"},
        {"id": "council", "provider": "openai-compatible", "model": "synthetic-council"},
    ]
    assert "synthetic-council-secret" not in str(ProviderConfig.public_agent_profiles())


def test_generate_rejects_external_profile_without_destination_consent(
    monkeypatch,
) -> None:
    profile = ProviderConfig(
        provider="openai-compatible",
        model="synthetic-model",
        api_key="synthetic-key",
        base_url="https://models.example/v1",
        timeout=1,
        max_calls=1,
    )
    monkeypatch.setenv("ALLOW_EXTERNAL_TICKET_INFERENCE", "true")
    monkeypatch.setenv("MODEL_CONSENT_SCOPE", "different-synthetic-destination")

    with pytest.raises(ProviderError, match="not approved for this model destination"):
        asyncio.run(providers.generate(profile, "system", "synthetic ticket"))


def test_openai_compatible_request_and_response_shape(monkeypatch) -> None:
    monkeypatch.setenv("MODEL_MAX_OUTPUT_TOKENS", "768")
    response = FakeResponse({
        "choices": [{"message": {"content": "Draft text"}}],
        "usage": {"prompt_tokens": 31, "completion_tokens": 12},
    })
    client = FakeAsyncClient(response=response, timeout=9)
    monkeypatch.setattr(providers.httpx, "AsyncClient", lambda **kwargs: client)
    config = ProviderConfig(
        provider="openai-compatible",
        model="synthetic-model",
        api_key="synthetic-secret",
        base_url="https://llm.example/v1",
        timeout=9,
        max_calls=4,
        external_ticket_consent=True,
    )

    usage: list[tuple[int | None, int | None]] = []
    result = asyncio.run(
        providers.generate(config, "System", "Prompt", on_usage=lambda i, o: usage.append((i, o)))
    )

    assert result == "Draft text"
    assert usage == [(31, 12)]
    assert client.timeout == 9
    assert client.request == {
        "url": "https://llm.example/v1/chat/completions",
        "headers": {
            "Authorization": "Bearer synthetic-secret",
            "Accept-Encoding": "identity",
        },
        "json": {
            "model": "synthetic-model",
            "messages": [
                {"role": "system", "content": "System"},
                {"role": "user", "content": "Prompt"},
            ],
            "temperature": 0.2,
            "max_tokens": 768,
        },
    }


def test_ollama_cloud_omits_unsupported_structured_output_format(monkeypatch) -> None:
    response = FakeResponse({"choices": [{"message": {"content": '{"ok": true}'}}]})
    client = FakeAsyncClient(response=response, timeout=9)
    monkeypatch.setattr(providers.httpx, "AsyncClient", lambda **kwargs: client)
    config = ProviderConfig(
        provider="openai-compatible",
        model="synthetic-cloud-model",
        api_key="synthetic-cloud-key",
        base_url="https://ollama.com/v1",
        timeout=9,
        max_calls=4,
        external_ticket_consent=True,
    )

    output_schema = {
        "type": "object",
        "properties": {"ok": {"type": "boolean"}},
        "required": ["ok"],
        "additionalProperties": False,
    }
    result = asyncio.run(
        providers.generate(
            config,
            "Return JSON.",
            "Analyze a synthetic request.",
            response_format={
                "type": "json_schema",
                "json_schema": {"name": "result", "schema": output_schema},
            },
        )
    )

    assert result == '{"ok": true}'
    assert client.request is not None
    body = client.request["json"]
    assert isinstance(body, dict)
    assert "response_format" not in body
    messages = body["messages"]
    assert isinstance(messages, list)
    system_message = messages[0]
    assert isinstance(system_message, dict)
    assert "application validates the response" in system_message["content"]
    assert json.dumps(output_schema, ensure_ascii=True, separators=(",", ":")) in system_message["content"]


def test_generic_openai_compatible_provider_gets_schema_in_prompt_and_json_mode(monkeypatch) -> None:
    response = FakeResponse({"choices": [{"message": {"content": '{"ok":true}'}}]})
    client = FakeAsyncClient(response=response, timeout=9)
    monkeypatch.setattr(providers.httpx, "AsyncClient", lambda **kwargs: client)
    config = ProviderConfig(
        provider="openai-compatible",
        model="synthetic-model",
        api_key="synthetic-key",
        base_url="https://models.example/v1",
        timeout=9,
        max_calls=4,
        external_ticket_consent=True,
    )
    output_schema = {
        "type": "object",
        "properties": {"ok": {"type": "boolean"}},
        "required": ["ok"],
        "additionalProperties": False,
    }

    result = asyncio.run(
        providers.generate(
            config,
            "Classify this request.",
            "Synthetic request only.",
            response_format={
                "type": "json_schema",
                "json_schema": {"name": "result", "schema": output_schema},
            },
        )
    )

    assert result == '{"ok":true}'
    assert client.request is not None
    body = client.request["json"]
    assert isinstance(body, dict)
    assert body["response_format"] == {"type": "json_object"}
    messages = body["messages"]
    assert isinstance(messages, list)
    system_message = messages[0]
    assert isinstance(system_message, dict)
    assert json.dumps(output_schema, ensure_ascii=True, separators=(",", ":")) in system_message["content"]


def test_openai_compatible_sends_json_schema_to_openai(monkeypatch) -> None:
    response = FakeResponse({"choices": [{"message": {"content": '{"ok":true}'}}]})
    client = FakeAsyncClient(response=response, timeout=9)
    monkeypatch.setattr(providers.httpx, "AsyncClient", lambda **kwargs: client)
    config = ProviderConfig(
        provider="openai-compatible",
        model="synthetic-model",
        api_key="synthetic-key",
        base_url="https://api.openai.com/v1",
        timeout=9,
        max_calls=4,
        external_ticket_consent=True,
    )
    output_schema = {
        "name": "result",
        "strict": True,
        "schema": {
            "type": "object",
            "properties": {"ok": {"type": "boolean"}},
            "required": ["ok"],
            "additionalProperties": False,
        },
    }

    result = asyncio.run(
        providers.generate(
            config,
            "Return a JSON object.",
            "Check the synthetic request.",
            response_format={"type": "json_schema", "json_schema": output_schema},
        )
    )

    assert result == '{"ok":true}'
    assert client.request is not None
    assert client.request["json"]["response_format"] == {
        "type": "json_schema",
        "json_schema": output_schema,
    }


def test_openai_compatible_retries_rate_limit_once(monkeypatch) -> None:
    class RateResponse(FakeResponse):
        def __init__(
            self, payload: object, status_code: int, headers: dict[str, str]
        ) -> None:
            super().__init__(payload)
            self.status_code = status_code
            self.headers = headers
            self.is_error = status_code >= 400

        def raise_for_status(self) -> None:
            if self.status_code >= 400:
                raise AssertionError(f"unexpected HTTP status {self.status_code}")

    class RetryClient(FakeAsyncClient):
        def __init__(self) -> None:
            super().__init__(
                response=RateResponse(
                    {"choices": [{"message": {"content": "Draft text"}}]},
                    200,
                    {},
                ),
                timeout=5,
            )
            self.responses = [
                RateResponse(
                    {"error": {"type": "rate_limit_exceeded"}},
                    429,
                    {"x-ratelimit-reset-tokens": "0.5s"},
                ),
                self.response,
            ]
            self.calls = 0

        async def post(
            self, url: str, *, headers: dict[str, str], json: dict[str, object]
        ):
            self.request = {"url": url, "headers": headers, "json": json}
            response = self.responses[self.calls]
            self.calls += 1
            return response

        def stream(
            self,
            method: str,
            url: str,
            *,
            headers: dict[str, str],
            json: dict[str, object] | None = None,
        ) -> FakeResponseContext:
            self.request = {"url": url, "headers": headers, "json": json}
            response = self.responses[self.calls]
            self.calls += 1
            return FakeResponseContext(response)

    client = RetryClient()
    sleeps: list[float] = []

    async def fake_sleep(seconds: float) -> None:
        sleeps.append(seconds)

    monkeypatch.setattr(providers.httpx, "AsyncClient", lambda **kwargs: client)
    monkeypatch.setattr(providers.asyncio, "sleep", fake_sleep)
    reserved_retries: list[bool] = []
    config = ProviderConfig(
        provider="openai-compatible",
        model="synthetic-model",
        api_key="synthetic-secret",
        base_url="https://llm.example/v1",
        timeout=5,
        max_calls=4,
        external_ticket_consent=True,
    )

    assert asyncio.run(
        providers.generate(
            config,
            "System",
            "Prompt",
            reserve_retry=lambda: reserved_retries.append(True),
        )
    ) == "Draft text"
    assert client.calls == 2
    assert sleeps == [0.5]
    assert reserved_retries == [True]


def test_anthropic_request_extracts_only_text_blocks(monkeypatch) -> None:
    response = FakeResponse(
        {
            "content": [
                {"type": "text", "text": "First"},
                {"type": "tool_use", "id": "synthetic-tool"},
                {"type": "text", "text": "Second"},
            ],
            "usage": {"input_tokens": 27, "output_tokens": 14},
        }
    )
    client = FakeAsyncClient(response=response, timeout=11)
    monkeypatch.setattr(providers.httpx, "AsyncClient", lambda **kwargs: client)
    monkeypatch.setenv("ANTHROPIC_API_VERSION", "2023-06-01")
    config = ProviderConfig(
        provider="anthropic",
        model="synthetic-claude",
        api_key="synthetic-secret",
        base_url="",
        timeout=11,
        max_calls=4,
        external_ticket_consent=True,
    )

    usage: list[tuple[int | None, int | None]] = []
    result = asyncio.run(
        providers.generate(config, "System", "Prompt", on_usage=lambda i, o: usage.append((i, o)))
    )

    assert result == "First\nSecond"
    assert usage == [(27, 14)]
    assert client.request == {
        "url": "https://api.anthropic.com/v1/messages",
        "headers": {
            "x-api-key": "synthetic-secret",
            "anthropic-version": "2023-06-01",
            "content-type": "application/json",
            "Accept-Encoding": "identity",
        },
        "json": {
            "model": "synthetic-claude",
            "max_tokens": 2048,
            "system": "System",
            "messages": [{"role": "user", "content": "Prompt"}],
        },
    }


def test_anthropic_receives_native_json_schema_output_config(monkeypatch) -> None:
    response = FakeResponse(
        {"content": [{"type": "text", "text": '{"score":9,"findings":[],"missing_checks":[]}'}]}
    )
    client = FakeAsyncClient(response=response, timeout=11)
    monkeypatch.setattr(providers.httpx, "AsyncClient", lambda **kwargs: client)
    config = ProviderConfig(
        provider="anthropic",
        model="synthetic-claude",
        api_key="synthetic-secret",
        base_url="",
        timeout=11,
        max_calls=4,
        external_ticket_consent=True,
    )
    schema = {
        "type": "object",
        "properties": {"score": {"type": "number"}},
        "required": ["score"],
        "additionalProperties": False,
    }

    result = asyncio.run(
        providers.generate(
            config,
            "Review the plan.",
            "Synthetic plan.",
            response_format={
                "type": "json_schema",
                "json_schema": {"name": "plan_review", "strict": True, "schema": schema},
            },
        )
    )

    assert result == '{"score":9,"findings":[],"missing_checks":[]}'
    assert client.request is not None
    assert client.request["json"]["output_config"] == {
        "format": {"type": "json_schema", "schema": schema}
    }


def test_local_ollama_receives_json_schema_format(monkeypatch) -> None:
    response = FakeResponse({"message": {"content": '{"score":9}'}})
    model_response = FakeResponse(
        {"models": [{"name": "synthetic-local", "size": 1024 * 1024 * 64}]}
    )
    client = FakeAsyncClient(
        response=response, model_response=model_response, timeout=5
    )
    monkeypatch.setattr(providers.httpx, "AsyncClient", lambda **kwargs: client)
    config = ProviderConfig(
        provider="ollama-local",
        model="synthetic-local",
        api_key="",
        base_url="http://127.0.0.1:11434",
        timeout=5,
        max_calls=4,
        external_ticket_consent=False,
    )
    schema = {
        "type": "object",
        "properties": {"score": {"type": "number"}},
        "required": ["score"],
        "additionalProperties": False,
    }

    result = asyncio.run(
        providers.generate(
            config,
            "Review the plan.",
            "Synthetic plan.",
            response_format={
                "type": "json_schema",
                "json_schema": {"name": "plan_review", "strict": True, "schema": schema},
            },
        )
    )

    assert result == '{"score":9}'
    assert client.request is not None
    assert client.request["json"]["format"] == schema


def test_provider_usage_missing_or_malformed_is_reported_as_unknown() -> None:
    reports: list[tuple[int | None, int | None]] = []

    providers._report_usage(
        {"choices": [{"message": {"content": "synthetic"}}]},
        lambda input_tokens, output_tokens: reports.append((input_tokens, output_tokens)),
        provider="openai-compatible",
    )
    providers._report_usage(
        {"usage": {"prompt_tokens": True, "completion_tokens": -1}},
        lambda input_tokens, output_tokens: reports.append((input_tokens, output_tokens)),
        provider="openai-compatible",
    )

    assert reports == [(None, None), (None, None)]


def test_local_openai_compatible_endpoint_is_allowed(monkeypatch) -> None:
    response = FakeResponse({"choices": [{"message": {"content": "Local draft"}}]})
    client = FakeAsyncClient(response=response, timeout=5)
    monkeypatch.setattr(providers.httpx, "AsyncClient", lambda **kwargs: client)
    config = ProviderConfig(
        provider="openai-compatible",
        model="local-model",
        api_key="local-placeholder",
        base_url="http://127.0.0.1:11434/v1",
        timeout=5,
        max_calls=4,
    )

    assert asyncio.run(providers.generate(config, "System", "Prompt")) == "Local draft"
    assert client.request is not None
    assert client.request["url"] == "http://127.0.0.1:11434/v1/chat/completions"


def test_ollama_local_native_api_needs_no_key_or_external_consent(monkeypatch) -> None:
    monkeypatch.setenv("MODEL_MAX_OUTPUT_TOKENS", "512")
    response = FakeResponse(
        {
            "message": {"role": "assistant", "content": "Local draft"},
            "prompt_eval_count": 44,
            "eval_count": 9,
        }
    )
    model_response = FakeResponse(
        {"models": [{"name": "installed-model", "size": 1_000_000_000}]}
    )
    client = FakeAsyncClient(
        response=response, model_response=model_response, timeout=5
    )
    monkeypatch.setattr(providers.httpx, "AsyncClient", lambda **kwargs: client)
    config = ProviderConfig(
        provider="ollama-local",
        model="installed-model",
        api_key="",
        base_url="http://127.0.0.1:11434",
        timeout=5,
        max_calls=4,
    )

    assert config.live is True
    assert config.requires_external_ticket_consent is False
    usage: list[tuple[int | None, int | None]] = []
    assert asyncio.run(
        providers.generate(config, "System", "Prompt", on_usage=lambda i, o: usage.append((i, o)))
    ) == "Local draft"
    assert usage == [(44, 9)]
    assert client.model_list_request == {"url": "http://127.0.0.1:11434/api/tags"}
    assert client.request == {
        "url": "http://127.0.0.1:11434/api/chat",
        "headers": {
            "content-type": "application/json",
            "Accept-Encoding": "identity",
        },
        "json": {
            "model": "installed-model",
            "stream": False,
            "messages": [
                {"role": "system", "content": "System"},
                {"role": "user", "content": "Prompt"},
            ],
            "options": {"temperature": 0.2, "num_predict": 512},
        },
    }


def test_ollama_local_rejects_remote_endpoint(monkeypatch) -> None:
    response = FakeResponse({"message": {"role": "assistant", "content": "No"}})
    client = FakeAsyncClient(response=response, timeout=5)
    monkeypatch.setattr(providers.httpx, "AsyncClient", lambda **kwargs: client)
    config = ProviderConfig(
        provider="ollama-local",
        model="installed-model",
        api_key="",
        base_url="https://ollama.example",
        timeout=5,
        max_calls=4,
    )

    assert config.live is False
    assert asyncio.run(providers.generate(config, "System", "Prompt")) == ""
    assert client.request is None


def test_ollama_local_refuses_cloud_model_stub_before_prompt(monkeypatch) -> None:
    response = FakeResponse({"message": {"role": "assistant", "content": "No"}})
    model_response = FakeResponse(
        {"models": [{"name": "cloud-model:cloud", "size": 384}]}
    )
    client = FakeAsyncClient(
        response=response, model_response=model_response, timeout=5
    )
    monkeypatch.setattr(providers.httpx, "AsyncClient", lambda **kwargs: client)
    config = ProviderConfig(
        provider="ollama-local",
        model="cloud-model:cloud",
        api_key="",
        base_url="http://127.0.0.1:11434",
        timeout=5,
        max_calls=4,
    )

    with pytest.raises(ProviderError, match="remote/cloud model tags are refused"):
        asyncio.run(providers.generate(config, "synthetic", "synthetic prompt"))
    assert client.model_list_request is not None
    assert client.request is None


def test_local_openai_compatible_does_not_require_external_ticket_consent() -> None:
    config = ProviderConfig(
        provider="openai-compatible",
        model="local-model",
        api_key="local-placeholder",
        base_url="http://localhost:11434/v1",
        timeout=5,
        max_calls=4,
    )

    assert config.requires_external_ticket_consent is False


def test_openai_compatible_rejects_malformed_response(monkeypatch) -> None:
    response = FakeResponse({"choices": []})
    client = FakeAsyncClient(response=response, timeout=5)
    monkeypatch.setattr(providers.httpx, "AsyncClient", lambda **kwargs: client)
    config = ProviderConfig(
        provider="openai-compatible",
        model="synthetic-model",
        api_key="synthetic-secret",
        base_url="https://llm.example/v1",
        timeout=5,
        max_calls=4,
        external_ticket_consent=True,
    )

    with pytest.raises(ProviderError, match="invalid response shape"):
        asyncio.run(providers.generate(config, "System", "Prompt"))


def test_openai_compatible_rejects_remote_plain_http_before_request(
    monkeypatch,
) -> None:
    response = FakeResponse({"choices": [{"message": {"content": "Must not run"}}]})
    client = FakeAsyncClient(response=response, timeout=5)
    monkeypatch.setattr(providers.httpx, "AsyncClient", lambda **kwargs: client)
    config = ProviderConfig(
        provider="openai-compatible",
        model="synthetic-model",
        api_key="synthetic-secret",
        base_url="http://llm.example/v1",
        timeout=5,
        max_calls=4,
        external_ticket_consent=True,
    )

    with pytest.raises(ProviderError, match="must use HTTPS"):
        asyncio.run(providers.generate(config, "System", "Prompt"))
    assert client.request is None


def test_provider_connection_check_reads_selected_model_without_inference(monkeypatch) -> None:
    class CatalogResponse(FakeResponse):
        def __init__(self):
            super().__init__({"id": "synthetic-model"})

    class CatalogClient:
        def __init__(self, **kwargs):
            self.options = kwargs
            self.request = None

        async def __aenter__(self):
            return self

        async def __aexit__(self, *_args):
            return None

        def stream(self, method, url, *, headers, json=None):
            self.request = {"url": url, "headers": headers}
            return FakeResponseContext(CatalogResponse())

    fake = CatalogClient()
    monkeypatch.setattr(providers.httpx, "AsyncClient", lambda **kwargs: fake)
    config = ProviderConfig(
        provider="openai-compatible",
        model="synthetic-model",
        api_key="synthetic-secret",
        base_url="https://llm.example/v1",
        timeout=5,
        max_calls=4,
    )

    result = asyncio.run(providers.check_provider_connection(config))

    assert result["status"] == "ready"
    assert result["inference_sent"] is False
    assert result["ticket_content_sent"] is False
    assert fake.request == {
        "url": "https://llm.example/v1/models/synthetic-model",
        "headers": {
            "Authorization": "Bearer synthetic-secret",
            "Accept-Encoding": "identity",
        },
    }


def test_provider_connection_check_demo_never_opens_http_client(monkeypatch) -> None:
    monkeypatch.setattr(
        providers.httpx,
        "AsyncClient",
        lambda **_kwargs: (_ for _ in ()).throw(AssertionError("unexpected HTTP")),
    )
    result = asyncio.run(
        providers.check_provider_connection(
            ProviderConfig(
                provider="demo",
                model="Synthetic workflow model",
                api_key="",
                base_url="",
                timeout=5,
                max_calls=1,
            )
        )
    )
    assert result["status"] == "ready"
    assert result["inference_sent"] is False


def test_provider_connection_check_anthropic_uses_model_metadata_only(monkeypatch) -> None:
    class CatalogResponse(FakeResponse):
        def __init__(self):
            super().__init__({"id": "claude-synthetic"})

    class CatalogClient:
        async def __aenter__(self):
            return self

        async def __aexit__(self, *_args):
            return None

        def stream(self, method, url, *, headers, json=None):
            self.request = {"url": url, "headers": headers}
            return FakeResponseContext(CatalogResponse())

    client = CatalogClient()
    monkeypatch.setattr(providers.httpx, "AsyncClient", lambda **_kwargs: client)
    config = ProviderConfig(
        provider="anthropic",
        model="claude-synthetic",
        api_key="synthetic-secret",
        base_url="",
        timeout=5,
        max_calls=1,
    )

    result = asyncio.run(providers.check_provider_connection(config))

    assert result["status"] == "ready"
    assert result["ticket_content_sent"] is False
    assert client.request == {
        "url": "https://api.anthropic.com/v1/models/claude-synthetic",
        "headers": {
            "x-api-key": "synthetic-secret",
            "anthropic-version": "2023-06-01",
            "Accept-Encoding": "identity",
        },
    }
    assert "synthetic-secret" not in repr(result)


def test_provider_connection_check_ollama_uses_only_loopback_catalog(monkeypatch) -> None:
    class CatalogResponse(FakeResponse):
        def __init__(self):
            super().__init__({"models": [{"name": "installed-model", "size": 20_000_000}]})

    class CatalogClient:
        def __init__(self, **kwargs):
            self.options = kwargs

        async def __aenter__(self):
            return self

        async def __aexit__(self, *_args):
            return None

        def stream(self, method, url, *, headers, json=None):
            self.request = {"url": url, "headers": headers}
            return FakeResponseContext(CatalogResponse())

    client = CatalogClient()
    options: dict[str, object] = {}

    def make_client(**kwargs):
        options.update(kwargs)
        return client

    monkeypatch.setattr(providers.httpx, "AsyncClient", make_client)
    config = ProviderConfig(
        provider="ollama-local",
        model="installed-model",
        api_key="",
        base_url="http://127.0.0.1:11434",
        timeout=5,
        max_calls=1,
    )

    result = asyncio.run(providers.check_provider_connection(config))

    assert result["status"] == "ready"
    assert result["ticket_content_sent"] is False
    assert options["trust_env"] is False
    assert client.request == {
        "url": "http://127.0.0.1:11434/api/tags",
            "headers": {"Accept-Encoding": "identity"},
    }


def test_ollama_endpoint_allows_only_explicit_private_compose_service(monkeypatch) -> None:
    monkeypatch.delenv("SUPPORT_OLLAMA_COMPOSE_ENDPOINT_ENABLED", raising=False)
    assert providers.is_ollama_local_endpoint("http://127.0.0.1:11434")
    assert not providers.is_ollama_local_endpoint("http://ollama:11434")
    assert providers.is_ollama_local_endpoint(
        "http://ollama:11434", allow_compose_service=True
    )
    for endpoint in (
        "http://ollama.evil.test:11434",
        "http://ollama:80",
        "http://ollama:11434/api",
        "http://user:pass@ollama:11434",
        "http://ollama:11434/?next=outside",
        "http://[invalid:11434",
    ):
        assert not providers.is_ollama_local_endpoint(
            endpoint, allow_compose_service=True
        )


def test_provider_connection_check_allows_explicit_compose_ollama_catalog(monkeypatch) -> None:
    monkeypatch.setenv("SUPPORT_OLLAMA_COMPOSE_ENDPOINT_ENABLED", "true")
    requested = []

    class CatalogClient:
        async def __aenter__(self):
            return self

        async def __aexit__(self, *_args):
            return None

        def stream(self, method, url, *, headers, json=None):
            requested.append((method, url, headers, json))
            return FakeResponseContext(
                FakeResponse({"models": [{"name": "installed-model", "size": 20_000_000}]})
            )

    monkeypatch.setattr(providers.httpx, "AsyncClient", lambda **_kwargs: CatalogClient())
    config = ProviderConfig(
        provider="ollama-local",
        model="installed-model",
        api_key="",
        base_url="http://ollama:11434",
        timeout=5,
        max_calls=1,
    )

    result = asyncio.run(providers.check_provider_connection(config))

    assert result["status"] == "ready"
    assert result["inference_sent"] is False
    assert result["ticket_content_sent"] is False
    assert requested == [
        ("GET", "http://ollama:11434/api/tags", {"Accept-Encoding": "identity"}, None)
    ]


def test_provider_response_refuses_declared_oversize_without_reading(monkeypatch) -> None:
    class TrackingResponse(FakeResponse):
        def __init__(self) -> None:
            super().__init__({"id": "synthetic"})
            self.headers = {"content-length": "33", "content-type": "application/json"}
            self.read_started = False

        async def aiter_raw(self, chunk_size: int | None = None):
            self.read_started = True
            yield b"{}"

    monkeypatch.setattr(providers, "_MAX_MODEL_RESPONSE_BYTES", 32)
    response = TrackingResponse()

    with pytest.raises(ProviderError, match="size limit"):
        asyncio.run(providers._read_bounded_json(response))

    assert response.read_started is False


def test_provider_response_stops_after_streamed_body_crosses_limit(monkeypatch) -> None:
    class ChunkedResponse(FakeResponse):
        def __init__(self) -> None:
            super().__init__({})
            self.headers = {"content-type": "application/json"}
            self.yielded: list[bytes] = []

        async def aiter_raw(self, chunk_size: int | None = None):
            for chunk in (b"1234", b"5678", b"9", b"must-not-read"):
                self.yielded.append(chunk)
                yield chunk

    monkeypatch.setattr(providers, "_MAX_MODEL_RESPONSE_BYTES", 8)
    response = ChunkedResponse()

    with pytest.raises(ProviderError, match="size limit"):
        asyncio.run(providers._read_bounded_json(response))

    assert response.yielded == [b"1234", b"5678", b"9"]


def test_provider_response_rejects_deeply_nested_json() -> None:
    class NestedJsonResponse(FakeResponse):
        def __init__(self) -> None:
            super().__init__({})
            self.headers = {"content-type": "application/json"}

        async def aiter_raw(self, chunk_size: int | None = None):
            yield b"[" * 10_000 + b"0" + b"]" * 10_000

    with pytest.raises(ProviderError, match="invalid JSON"):
        asyncio.run(providers._read_bounded_json(NestedJsonResponse()))


def test_generation_fails_closed_on_oversized_provider_response(monkeypatch) -> None:
    response = FakeResponse({"choices": [{"message": {"content": "Draft"}}]})
    response.headers = {
        "content-length": str(providers._MAX_MODEL_RESPONSE_BYTES + 1),
        "content-type": "application/json",
    }
    client = FakeAsyncClient(response=response, timeout=5)
    monkeypatch.setattr(providers.httpx, "AsyncClient", lambda **kwargs: client)
    config = ProviderConfig(
        provider="openai-compatible",
        model="synthetic-model",
        api_key="synthetic-key",
        base_url="https://llm.example/v1",
        timeout=5,
        max_calls=1,
        external_ticket_consent=True,
    )

    with pytest.raises(ProviderError, match="size limit"):
        asyncio.run(providers.generate(config, "System", "Prompt"))


@pytest.mark.parametrize(
    "headers, message",
    [
        (
            {"content-length": str(providers._MAX_MODEL_RESPONSE_BYTES + 1)},
            "size limit",
        ),
        ({"content-encoding": "gzip"}, "content encoding"),
    ],
)
def test_httpx_stream_rejects_oversized_or_compressed_model_responses(
    monkeypatch, headers: dict[str, str], message: str
) -> None:
    real_async_client = providers.httpx.AsyncClient
    transport = providers.httpx.MockTransport(
        lambda _request: providers.httpx.Response(
            200,
            headers={"content-type": "application/json", **headers},
            stream=MockBodyStream(b'{"choices":[{"message":{"content":"draft"}}]}'),
        )
    )
    monkeypatch.setattr(
        providers.httpx,
        "AsyncClient",
        lambda **kwargs: real_async_client(transport=transport, **kwargs),
    )
    config = ProviderConfig(
        provider="openai-compatible",
        model="synthetic-model",
        api_key="synthetic-key",
        base_url="https://llm.example/v1",
        timeout=5,
        max_calls=1,
        external_ticket_consent=True,
    )

    with pytest.raises(ProviderError, match=message):
        asyncio.run(providers.generate(config, "System", "Prompt"))


def test_httpx_stream_parses_a_bounded_model_response(monkeypatch) -> None:
    real_async_client = providers.httpx.AsyncClient
    transport = providers.httpx.MockTransport(
        lambda _request: providers.httpx.Response(
            200,
            headers={"content-type": "application/json"},
            stream=MockBodyStream(
                b'{"choices":[{"message":{"content":"bounded draft"}}]}'
            ),
        )
    )
    monkeypatch.setattr(
        providers.httpx,
        "AsyncClient",
        lambda **kwargs: real_async_client(transport=transport, **kwargs),
    )
    config = ProviderConfig(
        provider="openai-compatible",
        model="synthetic-model",
        api_key="synthetic-key",
        base_url="https://llm.example/v1",
        timeout=5,
        max_calls=1,
        external_ticket_consent=True,
    )

    assert asyncio.run(providers.generate(config, "System", "Prompt")) == "bounded draft"


def test_provider_connection_check_marks_oversized_catalog_as_invalid(monkeypatch) -> None:
    real_async_client = providers.httpx.AsyncClient
    transport = providers.httpx.MockTransport(
        lambda _request: providers.httpx.Response(
            200,
            headers={
                "content-type": "application/json",
                "content-length": str(providers._MAX_MODEL_RESPONSE_BYTES + 1),
            },
            stream=MockBodyStream(b'{"id":"synthetic-model"}'),
        )
    )
    monkeypatch.setattr(
        providers.httpx,
        "AsyncClient",
        lambda **kwargs: real_async_client(transport=transport, **kwargs),
    )
    config = ProviderConfig(
        provider="openai-compatible",
        model="synthetic-model",
        api_key="synthetic-key",
        base_url="https://llm.example/v1",
        timeout=5,
        max_calls=1,
    )

    result = asyncio.run(providers.check_provider_connection(config))

    assert result["status"] == "invalid_response"
    assert result["endpoint_reachable"] is True
    assert result["inference_sent"] is False
    assert result["ticket_content_sent"] is False
