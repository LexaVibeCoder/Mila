"""Group ChatGPT requests use the plan transport, never a private conversation or API fallback."""
import json
from unittest.mock import Mock

import httpx
import pytest

from config import settings
from core import db
from core.groups import analysis, audit, budget, dispatch, focus, models
from core.llm import chatgpt


@pytest.fixture
def plan(runtime, monkeypatch):
    monkeypatch.setattr(settings, "LLM_API_KEY", "")
    runtime.update({"provider": "chatgpt", "model": "alpha", "fallback_id": "unused",
                    "api_base": "https://example.invalid", "extra_body": {"private": "canary"},
                    "reasoning_effort": "low"}, prefix="llm")
    runtime.set("saved_models", [{"id": "unused", "api_base": "https://backup.invalid", "model": "beta"}])
    access = Mock(return_value=("test", "synthetic"))
    monkeypatch.setattr(chatgpt.auth, "access", access)
    monkeypatch.setattr(chatgpt.auth, "pause", Mock())
    return access


def transport(monkeypatch, response):
    original = httpx.AsyncClient
    requests = []

    def serve(request):
        assert str(request.url) == "https://api.openai.com/v1/responses"
        assert request.headers["authorization"] == "Bearer synthetic"
        body = json.loads(request.content)
        requests.append(body)
        output = response(body)
        result = {"output": output, "usage": {"input_tokens": 15, "output_tokens": 3}}
        event = {"type": "response.completed", "response": result}
        return httpx.Response(200, text="data: " + json.dumps(event) + "\n\n")

    monkeypatch.setattr(chatgpt.httpx, "AsyncClient",
                        lambda **opts: original(transport=httpx.MockTransport(serve), **opts))
    return requests


async def test_notification_and_visit_are_isolated(plan, invitation, bot, database, monkeypatch):
    db.ensure_chat_exists("201")
    db.add_chunk("201", "201", "private-canary")

    def respond(body):
        if len(requests) == 1:
            alias = json.loads(body["input"][-1]["content"])["chat_alias"]
            return [
                {"type": "message", "phase": "commentary", "content": [{"type": "output_text", "text": "working"}]},
                {"type": "function_call", "name": "enter_dialog", "namespace": "mila",
                 "call_id": "call-1", "arguments": json.dumps({"chat_alias": alias, "note": "intent"})},
            ]
        return [{"type": "message", "content": [{"type": "output_text", "text": ""}]}]

    requests = transport(monkeypatch, respond)
    assert await dispatch.dispatch(bot.groups)
    assert focus.active() and focus.active().key == invitation.event.key
    assert await bot.groups.dialog.step() == 0
    assert focus.active().seen_seq == invitation.event.seq
    assert len(requests) == 2 and plan.call_count == 2
    for body in requests:
        assert body["model"] == "alpha" and body["reasoning"] == {"effort": "low"}
        assert body["stream"] is True and body["store"] is False
        assert body["input"][0]["role"] == "developer"
        assert body["tools"][0]["name"] == "mila" and body["tool_choice"] == "auto"
        assert not {"temperature", "max_tokens", "max_output_tokens", "previous_response_id",
                    "conversation", "private"} & body.keys()
        assert "private-canary" not in str(body)
    rows = database.execute("SELECT status,model,input_tokens,output_tokens,cost FROM group_calls")
    assert [tuple(row) for row in rows] == [("ok", "alpha", 15, 3, None)] * 2


async def test_main_analysis_uses_json_mode(plan, enabled, monkeypatch):
    capture = Mock()
    monkeypatch.setattr(audit, "request", capture)
    requests = transport(monkeypatch, lambda _: [
        {"type": "message", "content": [{"type": "output_text", "text": '{"approved":[0]}'}]}])
    result = await analysis.ask(enabled, "verify", {"items": ["sample"]}, analysis.Verdict)
    assert result.approved == [0]
    capture.assert_not_called()
    assert requests[0]["text"] == {"format": {"type": "json_object"}}
    assert "tools" not in requests[0] and "response_format" not in requests[0]


@pytest.mark.parametrize("status,expected", [(401, "access_denied"), (403, "access_denied"),
                                             (429, "rate_limited"), (503, "provider_error")])
async def test_no_fallback_or_silent_turn(plan, invitation, bot, database, status, expected, monkeypatch):
    requests = transport(monkeypatch, lambda _: [])
    reason = {429: "limit", 503: "unavailable"}.get(status, "")
    plan.side_effect = chatgpt.ChatGPTError("sensitive diagnostic", status, retry_after=70, reason=reason)
    assert await dispatch.dispatch(bot.groups)
    assert plan.call_count == 1 and not focus.active() and not requests
    assert database.execute("SELECT status FROM group_calls").fetchone()[0] == expected
    assert database.execute("SELECT reason FROM group_log WHERE stage='choice'").fetchone()[0] == expected
    assert not database.execute("SELECT 1 FROM group_seen").fetchone()
    if status == 429:
        with pytest.raises(budget.CallDenied, match="provider_pause"):
            await budget.call(invitation.policy, "main", Mock())


async def test_refusal_is_not_a_public_reply(plan, monkeypatch):
    transport(monkeypatch, lambda _: [
        {"type": "message", "content": [{"type": "refusal", "refusal": "test refusal"}]}])
    with pytest.raises(budget.CallDenied, match="invalid_response"):
        await models.complete([{"role": "user", "content": "test"}], [], Mock())


async def test_main_grant_required_and_night_not_enabled(plan, enabled, runtime):
    runtime.set_group_defaults({"mode": "active", "external": False})
    with pytest.raises(budget.CallDenied, match="access_denied"):
        await budget.call(enabled, "main", lambda usage: models.complete([], [], usage))
    runtime.set("night_llm.provider", "chatgpt")
    with pytest.raises(budget.CallDenied, match="unsupported_provider"):
        await models.complete([], [], Mock(), night=True)
    plan.assert_not_called()


async def test_journal_uses_only_the_current_semantic_request(plan, runtime, monkeypatch):
    from core.tools.executor import notification_tools

    capture = Mock()
    monkeypatch.setattr(audit, "request", capture)
    messages = [{"role": "system", "content": "task"}, {"role": "user", "content": "example"}]
    tools = notification_tools("sample", writable=True)

    def serve(request):
        body = json.loads(request.content)
        assert models.QUIET_STOP in body["messages"][0]["content"]
        capture.assert_called_once_with(body["messages"], tools, model="deepseek/test", max_tokens=50,
                                        temperature=0.2, reasoning_effort="low")
        return httpx.Response(200, json={"choices": [{"message": {"content": ""}, "finish_reason": "stop"}]})

    monkeypatch.setattr(settings, "LLM_API_KEY", "synthetic-api")
    runtime.update({"provider": "api", "model": "deepseek/test", "temperature": 0.2,
                    "api_base": "https://openrouter.ai/api/v1"}, prefix="llm")
    async with httpx.AsyncClient(transport=httpx.MockTransport(serve)) as client:
        await models.complete(messages, tools, Mock(), limit=50, client=client)
    plan.assert_not_called()

    capture.reset_mock()
    runtime.update({"provider": "chatgpt", "model": "alpha", "reasoning_effort": "none"}, prefix="llm")
    transport(monkeypatch, lambda _: [])
    await models.complete(messages, tools, Mock())
    capture.assert_called_once_with(messages, tools, model="alpha", reasoning_effort=None)


@pytest.mark.parametrize("night,structured,effort,expected", [
    (False, False, "none", "minimal"), (False, True, "high", "high"),
    (True, True, "none", "minimal"),
])
async def test_muse_group_api_uses_mandatory_reasoning_without_private_extra_body(
    runtime, monkeypatch, night, structured, effort, expected,
):
    monkeypatch.setattr(settings, "LLM_API_KEY", "synthetic")
    monkeypatch.setattr("config.get_night_llm_api_key", lambda: "synthetic")
    model = "meta/muse-ember-1.1"
    prefix = "night_llm" if night else "llm"
    runtime.update({"provider": "api", "model": model, "api_base": "https://openrouter.ai/api/v1",
                    "reasoning_effort": effort, "extra_body": {"private": "canary"}}, prefix=prefix)
    messages = [{"role": "system", "content": "task"}, {"role": "user", "content": "example"}]
    tools = []
    capture = Mock()
    monkeypatch.setattr(audit, "request", capture)
    requests = []

    def serve(request):
        body = json.loads(request.content)
        requests.append(body)
        if body.get("reasoning", {}).get("effort") in (None, "none"):
            return httpx.Response(400, json={"error": {"message": "reasoning required"}})
        return httpx.Response(200, json={"choices": [{"message": {"content": "ok"}, "finish_reason": "stop"}]})

    async with httpx.AsyncClient(transport=httpx.MockTransport(serve)) as client:
        await models.complete(messages, tools, Mock(), limit=50, client=client, night=night, structured=structured)
    assert len(requests) == 1
    assert requests[0]["reasoning"] == {"effort": expected, "enabled": True}
    assert "private" not in requests[0] and requests[0]["max_tokens"] == 50
    if not night and not structured:
        capture.assert_called_once_with(messages, tools, model=model, max_tokens=50,
                                        temperature=settings.MAIN_LLM_TEMPERATURE, reasoning_effort=expected)
