from tiktoken import registry
from config import settings
from core.events import GroupEvent, GroupRoute
from core.groups import context, focus, inbox
from core.groups.attention import Signal
from core.groups.tokens import count
from core.llm.turn_memory import ContextBudgetExceeded, context_budget, context_limit, notice_messages, trim_private_history
import pytest

def test_conversation_context_defaults():
    assert settings.MAX_CONTEXT_TOKENS == 40000
    assert "CONTEXT_MAX_TOKENS" not in type(settings).model_fields

def test_private_history_is_bounded_even_without_daily_memory(monkeypatch):
    monkeypatch.delitem(registry.ENCODINGS, 'cl100k_base', raising=False)
    messages = [
        {'role': 'assistant', 'content': 'old ' * 600},
        {'role': 'user', 'content': 'fresh-a'},
        {'role': 'user', 'content': 'fresh-b'},
    ]
    assert trim_private_history(messages, {}, 1, 200) == messages[1:]

def test_group_can_use_more_than_old_6000_token_ceiling(enabled, bot, database, monkeypatch):
    monkeypatch.delitem(registry.ENCODINGS, 'cl100k_base', raising=False)
    with database:
        for i in range(1, 18):
            inbox.accept(database, GroupEvent(enabled.key, str(i), '101', 100+i, f'old-{i:02} ' + 'x'*500))
        line = inbox.accept(database, GroupEvent(enabled.key, '18', '101', 120, 'fresh', mentions=('42',)))
    route = GroupRoute(enabled.key, 'forum', '77', 'alpha', 'topic', can_send=True)
    bot.groups.notify(Signal(enabled, route, line, 'mention'))
    with database:
        database.execute('UPDATE group_notices SET ready=0')
    visit = focus.enter(bot.groups, bot.groups.notices.take())
    data = context.build(database, visit, visit.entry_seq, bot.me, system='system', memory={})
    assert len(data.seen) == 18
    assert sum(count(m['content']) for m in data.messages) > 6000
    assert sum(count(m['content']) for m in data.messages) < 40000
    assert 'fresh' in data.messages[-1]['content']

def test_lower_model_budget_remains_respected(runtime, monkeypatch):
    monkeypatch.setattr(settings, "MAX_CONTEXT_TOKENS", 40000)
    from Mila_observatory.runtime import runtime_config
    runtime_config.set("pipeline.max_context_tokens", 8192)
    assert context_limit() == 8192
    assert context_budget("system", [], 2048) < 8192 - 2048

def test_full_budget_reserves_system_tools_and_output(runtime, monkeypatch):
    monkeypatch.delitem(registry.ENCODINGS, "cl100k_base", raising=False)
    monkeypatch.setattr(settings, "MAX_CONTEXT_TOKENS", 40000)
    from Mila_observatory.runtime import runtime_config
    runtime_config.set("pipeline.max_context_tokens", 40000)
    system = "x" * 1000
    tools = [{"function": {"name": "example", "description": "y" * 500}}]
    space = context_budget(system, tools, 2048)
    assert 40000 - 2048 - 1000 - 500 - 500 < space < 40000 - 2048 - 1000 - 500
    history = [{"role": "assistant", "content": "old " * 12000},
               {"role": "user", "content": "live"}]
    assert trim_private_history(history, {}, 1, space) == history[1:]

def test_refuse_oversized_protected_tail_with_and_without_memory(monkeypatch):
    monkeypatch.delitem(registry.ENCODINGS, "cl100k_base", raising=False)
    for memory in ({}, {"diary": "entry"}):
        with pytest.raises(ContextBudgetExceeded):
            trim_private_history([{"role": "user", "content": "x"*300}], memory, 0, 200)

def test_notice_respects_smaller_explicit_cap(runtime, monkeypatch):
    monkeypatch.delitem(registry.ENCODINGS, "cl100k_base", raising=False)
    from Mila_observatory.runtime import runtime_config
    runtime_config.set("pipeline.max_context_tokens", 1000)
    monkeypatch.setattr("core.llm.persona.daily_memory", lambda: {})
    with pytest.raises(ContextBudgetExceeded):
        notice_messages("s"*600, {"text":"fresh"}, [])

@pytest.mark.asyncio
async def test_real_test_chat_builder_bounds_long_text_without_diary(runtime, database, monkeypatch):
    from core.test_chat import store, runner
    from core.pipeline import ThinkPipeline
    from core.llm.turn_memory import message_cost
    from core.groups.tokens import encoded
    from Mila_observatory.runtime import runtime_config

    monkeypatch.delitem(registry.ENCODINGS, "cl100k_base", raising=False)
    runtime_config.set("pipeline.max_context_tokens", 40000)
    session = store.create_session(user_name="Тест контекста")
    sid = session["session_id"]
    store.append_message(sid, "user", "old-marker-" + "x" * 50000)
    captured = []
    class Fake:
        model = "test"
        default_temperature = 0.7
        default_reasoning_effort = None
        async def generate(self, **kw):
            captured.append(kw)
            return {"thoughts": "ok", "tool_calls": None, "finish_reason": "stop", "reasoning": ""}
    monkeypatch.setattr(ThinkPipeline, "main_llm", property(lambda self: Fake()))
    result = await runner.run_turn(sid, "current-marker")
    assert result["messages"][-1]["content"] == "ok"
    req = captured[0]
    assert "current-marker" in str(req["messages"])
    assert "old-marker-" not in str(req["messages"])
    assert count(req["system_prompt"]) + count(encoded(req["tools"])) + sum(
        message_cost(m) for m in req["messages"]) + req["max_tokens"] + 128 <= 40000
    assert req["max_tokens"] == 2048
