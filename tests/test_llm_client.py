"""Request options and retry behavior for LLMClient."""

import asyncio
import json
from types import SimpleNamespace
from unittest.mock import AsyncMock

import httpx
import openai
import pytest

from core.llm.client import LLMClient, LLMRequestError, _reasoning_kwargs


def test_openai_compatible_uses_flat_reasoning_effort():
    kwargs = _reasoning_kwargs("http://127.0.0.1:1234/v1", "low", None)
    assert kwargs == {"reasoning_effort": "low"}


def test_none_is_sent_explicitly():
    # Important for models that reason by default (e.g. gpt-5.x).
    kwargs = _reasoning_kwargs("https://api.openai.com/v1", "none", None)
    assert kwargs == {"reasoning_effort": "none"}


def test_openrouter_uses_nested_extra_body():
    kwargs = _reasoning_kwargs("https://openrouter.ai/api/v1", "medium", None)
    assert kwargs == {"extra_body": {"reasoning": {"effort": "medium"}}}


def test_openrouter_merges_existing_extra_body():
    kwargs = _reasoning_kwargs(
        "https://openrouter.ai/api/v1", "high",
        {"reasoning": {"exclude": True}, "other": 1},
    )
    assert kwargs["extra_body"] == {
        "reasoning": {"exclude": True, "effort": "high"},
        "other": 1,
    }


def test_extra_body_is_forwarded_without_reasoning():
    kwargs = _reasoning_kwargs(
        "http://127.0.0.1:8080/v1", None,
        {"chat_template_kwargs": {"enable_thinking": True}},
    )
    assert kwargs == {
        "extra_body": {"chat_template_kwargs": {"enable_thinking": True}},
    }


def test_empty_options_produce_no_kwargs():
    assert _reasoning_kwargs("http://127.0.0.1:9/v1", None, {}) == {}
    assert _reasoning_kwargs("http://127.0.0.1:9/v1", "", None) == {}


def test_client_stores_and_reconfigures_reasoning():
    client = LLMClient(
        api_base="http://127.0.0.1:9/v1",
        reasoning_effort="low",
        extra_body={"a": 1},
    )
    assert client.default_reasoning_effort == "low"
    assert client.default_extra_body == {"a": 1}

    client.reconfigure(reasoning_effort="high", extra_body={"b": 2})
    assert client.default_reasoning_effort == "high"
    assert client.default_extra_body == {"b": 2}


def test_runtime_defaults_to_reasoning_none():
    from Mila_observatory.runtime import runtime_config

    assert runtime_config.get("llm.reasoning_effort") == "none"
    assert runtime_config.get("night_llm.reasoning_effort") == "none"


@pytest.mark.parametrize("status", [401, 403])
@pytest.mark.parametrize("reconfigured", [False, True])
async def test_authorization_error_never_retries_even_with_audio(
    status, reconfigured, monkeypatch, caplog, capsys,
):
    client = LLMClient()
    if reconfigured:
        await client.client.close()
        client.reconfigure(api_base="http://127.0.0.1:9/v1")
    assert client.client.max_retries == 0
    request = httpx.Request("POST", "http://127.0.0.1:9/v1/chat/completions")
    failure = openai.APIStatusError(
        "provider-private-detail", body=None,
        response=httpx.Response(status, request=request),
    )
    create = AsyncMock(side_effect=failure)
    monkeypatch.setattr(client.client.chat.completions, "create", create)
    async with client.client:
        with pytest.raises(LLMRequestError, match=f"HTTP {status}") as exc:
            await client.generate([{"role": "user", "content": [
                {"type": "input_audio", "input_audio": {"data": "AA==", "format": "wav"}},
            ]}])

    create.assert_awaited_once()
    assert exc.value.authentication_failed
    assert exc.value.diagnostics["attempts"][0]["http_status"] == status
    assert "provider-private-detail" not in caplog.text + capsys.readouterr().out
    assert any(record.levelname == "ERROR" for record in caplog.records)


@pytest.mark.parametrize("status", [429, 503, None])
async def test_transient_provider_failure_retries_with_delay(status, monkeypatch):
    request = httpx.Request("POST", "http://127.0.0.1:9/v1/chat/completions")
    if status is None:
        failure = openai.APITimeoutError(request)
    else:
        failure = openai.APIStatusError(
            "provider error", body=None,
            response=httpx.Response(status, request=request, headers={"Retry-After": "4"}),
        )
    message = SimpleNamespace(role="assistant", content="alpha reply")
    response = SimpleNamespace(choices=[SimpleNamespace(message=message, finish_reason="stop")])
    create = AsyncMock(side_effect=[failure, response])
    client = LLMClient()
    monkeypatch.setattr(client.client.chat.completions, "create", create)
    sleep = AsyncMock()
    monkeypatch.setattr(asyncio, "sleep", sleep)

    async with client.client:
        result = await client.generate([])

    assert result["thoughts"] == "alpha reply"
    attempts = result["provider"]["attempts"]
    assert len(attempts) == 2
    assert attempts[0]["http_status"] == status
    assert attempts[1]["outcome"] == "ok"
    assert create.await_count == 2
    sleep.assert_awaited_once()
    minimum = 2 if status is None else 4
    assert minimum <= sleep.await_args.args[0] <= minimum + 0.5


async def test_audio_fallback_is_recorded_in_attempts(monkeypatch):
    request = httpx.Request("POST", "http://127.0.0.1:9/v1/chat/completions")
    failure = openai.APIStatusError(
        "audio rejected", body=None, response=httpx.Response(415, request=request),
    )
    message = SimpleNamespace(role="assistant", content="alpha reply")
    response = SimpleNamespace(choices=[SimpleNamespace(message=message, finish_reason="stop")])
    create = AsyncMock(side_effect=[failure, response])
    client = LLMClient()
    monkeypatch.setattr(client.client.chat.completions, "create", create)
    monkeypatch.setattr(asyncio, "sleep", AsyncMock())
    messages = [{"role": "user", "content": [
        {"type": "text", "text": "alpha"},
        {"type": "input_audio", "input_audio": {"data": "AA==", "format": "wav"}},
    ]}]

    async with client.client:
        result = await client.generate(messages)

    attempts = result["provider"]["attempts"]
    assert attempts[0]["http_status"] == 415
    assert attempts[0]["audio_stripped"] is False
    assert attempts[1]["audio_stripped"] is True
    fallback = create.await_args_list[1].kwargs["messages"]
    assert fallback[0]["content"] == [{"type": "text", "text": "alpha"}]


@pytest.mark.parametrize("effort,expected,extra", [
    ("none", "minimal", {}), ("none", "minimal", {"other": 123, "reasoning": {"enabled": False, "exclude": True}}),
    ("high", "high", {"other": 123, "reasoning": {"enabled": False, "exclude": True}}),
])
async def test_muse_main_client_through_runtime_uses_required_reasoning(effort, expected, extra, monkeypatch):
    """Use actual Model Playground → runtime manager → OpenAI SDK HTTP path."""
    from Mila_observatory import llm_manager as module
    from Mila_observatory.llm_manager import LLMManager

    requests = []
    model = "meta/muse-ember-1.1"

    def serve(request):
        assert request.url.host == "openrouter.ai"
        assert request.url.path == "/api/v1/chat/completions"
        body = json.loads(request.content)
        requests.append(body)
        reasoning = body.get("reasoning", {})
        # Simulates the previously reproduced provider restriction, not a live call.
        if reasoning.get("effort") in (None, "none") or reasoning.get("enabled") is False:
            return httpx.Response(400, json={"error": {"message": "reasoning required"}})
        return httpx.Response(200, json={"id": "synthetic", "model": model, "choices": [
            {"index": 0, "message": {"role": "assistant", "content": "ok"}, "finish_reason": "stop"},
        ]})

    original = openai.AsyncOpenAI
    monkeypatch.setattr(openai, "AsyncOpenAI", lambda **kw: original(
        http_client=httpx.AsyncClient(transport=httpx.MockTransport(serve)), **kw))
    section = {"provider": "api", "model": model, "api_base": "https://openrouter.ai/api/v1",
               "reasoning_effort": effort, "extra_body": extra}
    monkeypatch.setattr(module, "runtime_config", SimpleNamespace(
        get=lambda name, default=None: section if name == "llm" else default))
    monkeypatch.setattr(LLMManager, "_instance", None)
    manager = LLMManager()
    initial = manager._main_client.client
    result = await manager.test_query("synthetic")
    assert manager._main_client.effective_reasoning_effort == expected
    await manager._main_client.client.close()
    await initial.close()
    assert result["success"] is True
    assert len(requests) == 1
    assert requests[0]["reasoning"] == {**extra.get("reasoning", {}), "enabled": True, "effort": expected}
    assert requests[0].get("other") == extra.get("other") and requests[0]["max_tokens"] == 500
    assert section["reasoning_effort"] == effort
    assert not extra or extra["reasoning"]["enabled"] is False


@pytest.mark.parametrize("model,base,effort,extra,expected", [
    ("meta/muse-ember-1.1", "https://openrouter.ai/api/v1", None, None,
     {"extra_body": {"reasoning": {"effort": "minimal", "enabled": True}}}),
    ("meta/muse-ember-1.1", "https://openrouter.ai/api/v1", None,
     {"reasoning": {"effort": "high", "exclude": True}},
     {"extra_body": {"reasoning": {"effort": "high", "exclude": True, "enabled": True}}}),
    ("meta/muse-ember-1.1", "https://openrouter.ai/api/v1", None,
     {"reasoning": {"max_tokens": 256, "enabled": True}},
     {"extra_body": {"reasoning": {"max_tokens": 256, "enabled": True}}}),
    ("deepseek/test", "https://openrouter.ai/api/v1", "none", None,
     {"extra_body": {"reasoning": {"effort": "none"}}}),
    ("meta/muse-ember-1.1", "https://openrouter.ai.example.invalid/v1", "none", None,
     {"reasoning_effort": "none"}),
    ("meta/muse-ember-1.1", "https://api.example.invalid/v1", "none", None,
     {"reasoning_effort": "none"}),
])
def test_model_specific_reasoning_options(model, base, effort, extra, expected):
    assert _reasoning_kwargs(base, effort, extra, model=model) == expected


async def test_other_muse_http400_remains_terminal(monkeypatch):
    client = LLMClient(model="meta/muse-ember-1.1", api_base="https://openrouter.ai/api/v1",
                       reasoning_effort="none")
    request = httpx.Request("POST", "https://openrouter.ai/api/v1/chat/completions")
    failure = openai.APIStatusError("other private diagnostic", body=None,
                                    response=httpx.Response(400, request=request))
    create = AsyncMock(side_effect=failure)
    monkeypatch.setattr(client.client.chat.completions, "create", create)
    async with client.client:
        with pytest.raises(LLMRequestError, match="HTTP 400"):
            await client.generate([{"role": "user", "content": "test"}])
    create.assert_awaited_once()
    assert create.await_args.kwargs["extra_body"]["reasoning"] == {"effort": "minimal", "enabled": True}


async def test_switching_model_does_not_keep_muse_reasoning():
    client = LLMClient(model="meta/muse-ember-1.1", api_base="https://openrouter.ai/api/v1",
                       reasoning_effort="none")
    async with client.client:
        assert client.effective_reasoning_effort == "minimal"
        assert client.default_reasoning_effort == "none"
        client.reconfigure(model="deepseek/test", reasoning_effort="none")
        assert client.effective_reasoning_effort == "none"
        assert client._reasoning_options() == {"extra_body": {"reasoning": {"effort": "none"}}}
        client.reconfigure(model="meta/muse-ember-1.1", provider="chatgpt")
        assert client.effective_reasoning_effort == "none"
