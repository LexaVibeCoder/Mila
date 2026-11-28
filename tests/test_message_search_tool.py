"""Public search tool routes archive queries and preserves source attribution."""

import json

from core.tools.executor import ToolExecutor, get_tool_definitions


async def test_archive_search_routes_globally_and_deduplicates(monkeypatch):
    from core.memory import indexer, message_archive

    executor = ToolExecutor(None, object(), "user-1", "chat-1")
    fake_indexer = object()
    monkeypatch.setattr(indexer, "get_indexer", lambda **kwargs: fake_indexer)

    async def search(actual_indexer, chat_id, query, *, limit):
        assert actual_indexer is fake_indexer
        assert chat_id is None and query == "alpha"
        return [{"message_id": "chunk-1", "chat_id": "chat-2", "chat_alias": "beta",
                 "content": "alpha\nquote", "user_id": "user-2", "role": "user",
                 "created_at": "2021-01-01", "source": "telegram"}]

    monkeypatch.setattr(message_archive, "search_messages", search)
    call = {"action_type": "search_memory", "params": {"source": "messages", "query": "alpha"}}
    first = await executor.execute_action(call)
    quote, = json.loads(first["context_addon"])
    assert (quote["chat"], quote["sender"], quote["text"]) == ("beta", "user-2", "alpha\nquote")
    assert (await executor.execute_action(call))["results"] == []


async def test_archive_search_in_sandbox_never_opens_live_index(monkeypatch):
    from core.memory import indexer

    def unexpected(**kwargs):
        raise AssertionError("accessed live index")

    monkeypatch.setattr(indexer, "get_indexer", unexpected)
    executor = ToolExecutor(None, None, "test-user:alpha", "chat-1", sandbox=True)
    result = await executor.execute_action({
        "action_type": "search_memory", "params": {"source": "messages", "query": "alpha"}})
    assert result["status"] == "searched" and result["results"] == []


def test_search_tool_advertises_message_archive():
    tool = next(t["function"] for t in get_tool_definitions("dialog")
                if t["function"]["name"] == "search_memory")
    assert "messages" in tool["parameters"]["properties"]["source"]["enum"]
    assert tool["parameters"]["required"] == ["query"]
