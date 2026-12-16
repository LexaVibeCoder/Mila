"""Private, person, group and stop operations have separate boundaries."""
import pytest
from fastapi import HTTPException

from core import db
from core.chat_activity import try_chat_lock
from core.chat_deletion import ChatDeletionConflict, clear_group, delete_chat, disable_group
from core.sleep import state
from Mila_observatory.api import users


@pytest.fixture
def member(group, database):
    db.ensure_user_exists("101", "alpha")
    db.ensure_chat_exists("101")
    db.add_chunk("101", "101", "private")
    db.add_chunk(group.chat_id, "101", "group")
    with database:
        database.execute("INSERT INTO chat_members(chat_id, user_id) VALUES (?, '101')", (group.chat_id,))
        database.execute("INSERT INTO group_access(chat_id, mode) VALUES (?, 'active')", (group.chat_id,))
    return group


async def test_profile_cannot_delete_group(member, database):
    profile = users._user_detail("101")
    assert [r.chat_id for r in profile.chats] == ["101"]
    assert [r.content for r in profile.recent_messages] == ["private"]
    with pytest.raises(HTTPException) as exc:
        await users.delete_user_chat("101", member.chat_id)
    assert exc.value.status_code == 404
    assert delete_chat("101", "101")
    assert database.execute("SELECT role FROM chat_members").fetchone()
    assert database.execute("SELECT content FROM chunks").fetchone()[0] == "group"


def test_clear_and_stop_have_different_effects(member, database):
    assert disable_group(member.chat_id)
    assert database.execute("SELECT mode FROM group_access").fetchone()[0] == "off"
    assert database.execute("SELECT COUNT(*) FROM chunks").fetchone()[0] == 2
    assert not clear_group("101")
    state._ensure_sleep_tables()
    with database:
        database.execute("UPDATE sleep_state SET state='sleeping'")
    with pytest.raises(ChatDeletionConflict):
        clear_group(member.chat_id)
    with database:
        database.execute("UPDATE sleep_state SET state='awake'")
    with try_chat_lock(member.chat_id), pytest.raises(ChatDeletionConflict):
        clear_group(member.chat_id)
    assert clear_group(member.chat_id)
    assert not database.execute("SELECT 1 FROM group_profiles").fetchone()
    assert database.execute("SELECT content FROM chunks").fetchone()[0] == "private"
    assert db.get_user_info("101")
