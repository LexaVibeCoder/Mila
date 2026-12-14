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
