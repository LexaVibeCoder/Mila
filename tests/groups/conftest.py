"""Synthetic group database and Telegram stubs."""
from contextlib import closing
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest
from pytdbot import types as td

from core import db
from core.events import ConversationKey, GroupRoute
from core.groups.schema import bind_route


@pytest.fixture
def database(tmp_path, monkeypatch):
    from core.context import buffer
    monkeypatch.setattr(buffer, "CONTEXT_DB_PATH", str(tmp_path / "context.db"))
    monkeypatch.setattr(db, "DB_PATH", str(tmp_path / "mila.db"))
    db.init_db()
    with closing(db.get_conn()) as conn:
        yield conn


@pytest.fixture
def group(database):
    key = ConversationKey("-10", "3")
    with database:
        bind_route(database, GroupRoute(key, "forum", "77", "alpha", "topic", True))
    return key


@pytest.fixture
def forum():
    chat = td.Chat(id=-10, type=td.ChatTypeSupergroup(supergroup_id=77),
                   permissions=td.ChatPermissions(can_send_basic_messages=True))
    group = td.Supergroup(id=77, status=td.ChatMemberStatusMember(), is_forum=True)
    topic = td.ForumTopic(info=td.ForumTopicInfo(chat_id=-10, forum_topic_id=3, name="topic"))
    return SimpleNamespace(
        getChat=AsyncMock(return_value=chat),
        getSupergroup=AsyncMock(return_value=group),
        getForumTopic=AsyncMock(return_value=topic),
    )


@pytest.fixture
def runtime(tmp_path, monkeypatch):
    from Mila_observatory import runtime as module

    monkeypatch.setattr(module, "RUNTIME_CONFIG_PATH", str(tmp_path / "test-config.json"))
    monkeypatch.setattr(module.RuntimeConfig, "_instance", None)
    instance = module.RuntimeConfig()
    monkeypatch.setattr(module, "runtime_config", instance)
    return instance


@pytest.fixture
def enabled(runtime, group):
    from core.groups.policy import GroupOptions, configure_group, policy_for

    runtime.set_group_defaults({"mode": "active", "external": True})
    configure_group(group.chat_id, GroupOptions(mode="active", topics=[group.topic_id],
                                               providers=["main", "liquid", "night"]))
    return policy_for(group)


@pytest.fixture
def bot(forum):
    from core.bot import MilaUserbot
    from core.groups.controller import GroupController
    from core.queue import MessageCoordinate

    bot = MilaUserbot.__new__(MilaUserbot)
    bot.me = td.User(id=42, usernames=td.Usernames(active_usernames=["test_account"]))
    bot.app = forum
    bot.messages = MessageCoordinate(bot)
    bot.groups = GroupController(bot)
    bot.handle_text_message = AsyncMock()
    forum.getUser = AsyncMock(return_value=td.User(
        id=101, type=td.UserTypeRegular(), first_name="user-1"))
    return bot


@pytest.fixture
def telegram():
    def message(mid=1, **overrides):
        args = dict(chat_id=-10, sender_id=td.MessageSenderUser(user_id=101), date=123,
                    content=td.MessageText(text=td.FormattedText(text="alpha")),
                    topic_id=td.MessageTopicForum(forum_topic_id=3))
        return td.Message(id=mid, **{**args, **overrides})

    return message


@pytest.fixture
def invitation(enabled, bot, database):
    """One direct invitation ready for selection, without waiting on timers."""
    from time import time
    from core.events import GroupEvent
    from core.groups import inbox
    from core.groups.attention import Signal

    route = GroupRoute(enabled.key, "forum", "77", "alpha", "topic", can_send=True)
    with database:
        event = inbox.accept(database, GroupEvent(enabled.key, "7", "101", 123, "line-7",
                             author_name="actor", mentions=("42",)), now=time()-4)
    signal = Signal(enabled, route, event, "mention")
    assert bot.groups.notices.enqueue(signal) == "queued"
    with database:
        database.execute("UPDATE group_notices SET ready=0")
    return signal


@pytest.fixture
def originals(enabled, database, bot):
    """Factory for synthetic displayed originals, shared across memory tests."""
    from core.events import GroupEvent
    from core.groups import archive, inbox, members

    def save(mid, text="alpha", *, author="101", key=None, at=None, generation=1, **fields):
        key = key or enabled.key
        own = author == "42"
        with database:
            row = inbox.accept(database, GroupEvent(
                key, str(mid), author, at if at is not None else int(mid), text,
                author_kind="self" if own else "user", outgoing=own, **fields))
            members.observe_sender(database, row)
            archive.save(database, row, bot.me, generation=generation)
        return row
    return save


@pytest.fixture
async def api(database, runtime):
    """Call the group router via ASGI in the test process without opening a network port."""
    import httpx
    from fastapi import FastAPI
    from Mila_observatory.api.groups import router

    app = FastAPI()
    app.include_router(router)
    async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app),
                                 base_url="http://test/api/groups") as client:
        yield client
