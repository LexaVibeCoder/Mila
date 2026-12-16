"""Membership is never an implicit private conversation."""
from pytdbot import types as td

from core import db
from core.events import ConversationKey, GroupRoute
from core.groups.members import Member, member_row, observe
from core.groups.schema import bind_route
from Mila_observatory.api import users


async def test_sender_before_any_attention_and_private_profile_after(bot, telegram, enabled, database):
    observed = []

    async def decide(policy, route, event):
        observed.append(dict(member_row(database, route.key.chat_id, event.author_id)))

    bot.groups.on_candidate = decide
    await bot.handle_new_message(bot.app, telegram())
    assert observed[0]["public_name"] == "user-1"
    assert observed[0]["observed_via"] == "message"
    assert observed[0]["relationship_type"] == "auto"
    assert observed[0]["sentiment"] == 0
    assert not db.get_available_chats()
    assert not db.ensure_user_exists("101", "another")
    db.ensure_chat_exists("101")
    assert [r["chat_id"] for r in db.get_available_chats()] == ["101"]
    assert database.execute("SELECT COUNT(*) FROM users").fetchone()[0] == 1


def test_independent_names_shared_identity_and_manual_tier(database, group):
    db.ensure_user_exists("101", "private-name")
    with database:
        database.execute("UPDATE users SET preferred_name='nickname', relationship_type='friend'")
        bind_route(database, GroupRoute(ConversationKey("-20"), "basic_group", "22"))
        for uid in ("101", "102"):
            observe(database, group.chat_id, Member(uid, "alpha", role="admin"), source="roster", observed=2)
        observe(database, "-20", Member("101", "beta"), source="message")
        observe(database, group.chat_id, Member("101", "new-name"), source="message", observed=3)
        assert not observe(database, group.chat_id, Member("101", "old"), source="roster", observed=1)
    first = member_row(database, group.chat_id, "101")
    assert first["first_seen"] == 2 and first["role"] == "admin"
    assert first["public_name"] == "new-name" and "preferred_name" not in first.keys()
    other = member_row(database, "-20", "101")
    assert other["public_name"] == "beta" and other["relationship_type"] == "friend"
    assert member_row(database, group.chat_id, "102")["relationship_type"] == "auto"
    assert db.get_user_info("101")["user_name"] == "private-name"
    assert database.execute("SELECT COUNT(*) FROM users").fetchone()[0] == 2


async def test_self_and_bots_are_separate_and_anonymous_has_no_user(bot, telegram, enabled, database):
    bot.app.getUser.return_value = td.User(id=101, type=td.UserTypeBot(), first_name="bot-1")
    await bot.handle_new_message(bot.app, telegram())
    await bot.handle_new_message(bot.app, telegram(2, sender_id=td.MessageSenderChat(chat_id=-38)))
    await bot.handle_new_message(bot.app, telegram(3, is_outgoing=True, sender_id=td.MessageSenderUser(user_id=42)))
    assert not db.get_user_info("-38")
    assert member_row(database, "-10", "101")["member_kind"] == "bot"
    assert member_row(database, "-10", "42")["member_kind"] == "self"
    assert not (await users.list_users(search=None, sort="name")).items
