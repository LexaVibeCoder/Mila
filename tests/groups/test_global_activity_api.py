"""Owner-only current activity panel: real read-only projection of synthetic events."""
import httpx
import pytest
from fastapi import FastAPI

from core import db, presence
from core.groups import focus
from Mila_observatory.api import pipeline


@pytest.fixture
async def activity_client(database, monkeypatch):
    monkeypatch.setattr(pipeline.settings, "OBSERVATORY_HOST", "127.0.0.1")
    monkeypatch.setattr(pipeline.settings, "OBSERVATORY_PASSWORD", "")
    app = FastAPI()
    app.include_router(pipeline.router)
    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=app, client=("127.0.0.1", 3456)),
        base_url="http://127.0.0.1/api/pipeline/",
    ) as client:
        yield client


async def test_live_global_activity_local_owner(activity_client, invitation, bot, database):
    db.ensure_chat_exists("201", "Synthetic Private")
    presence.enter_dialog("201", note="UNTRUSTED-NOTE")
    assert focus.enter(bot.groups, bot.groups.notices.take())
    count_before = database.execute("SELECT COUNT(*) FROM action_journal").fetchone()[0]
    result = await activity_client.get("activity")
    assert result.status_code == 200 and result.headers["cache-control"] == "private, no-store"
    payload = result.json()
    assert set(payload) == {"as_of", "entries"}
    text = "\n".join(payload["entries"])
    assert "Открыла чат" in text and "synthetic-private" in text and "alpha" in text
    assert all(value not in text for value in ("Synthetic Private", "UNTRUSTED-NOTE", "line-7", "J-P-", "J-G-"))
    assert database.execute("SELECT COUNT(*) FROM action_journal").fetchone()[0] == count_before


async def test_remote_and_proxy_cannot_read_activity(activity_client, monkeypatch):
    def forbidden_projection():
        raise AssertionError("an unauthorized request must not read the journal")
    monkeypatch.setattr(pipeline, "_current_activity", forbidden_projection)
    for headers in ({"Host": "public.example"}, {"X-Forwarded-For": "192.0.2.1"},
                    {"Forwarded": "for=192.0.2.1"}, {"X-Real-IP": "192.0.2.1"}):
        result = await activity_client.get("activity", headers=headers)
        assert result.status_code == 403 and "entries" not in result.json()
        assert "no-store" in result.headers["cache-control"]
    monkeypatch.setattr(pipeline.settings, "OBSERVATORY_HOST", "0.0.0.0")
    assert (await activity_client.get("activity")).status_code == 403


async def test_authenticated_admin_and_nonlocal_peer(activity_client, monkeypatch):
    app = FastAPI()
    app.include_router(pipeline.router)
    monkeypatch.setattr(pipeline.settings, "OBSERVATORY_HOST", "0.0.0.0")
    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=app, client=("192.0.2.1", 3456)),
        base_url="http://public.example/api/pipeline/",
    ) as remote:
        assert (await remote.get("activity")).status_code == 403
        monkeypatch.setattr(pipeline.settings, "OBSERVATORY_USERNAME", "synthetic-admin")
        monkeypatch.setattr(pipeline.settings, "OBSERVATORY_PASSWORD", "synthetic-password")
        assert (await remote.get("activity")).status_code == 401
        assert (await remote.get("activity", auth=("synthetic-admin", "bad"))).status_code == 401
        result = await remote.get("activity", auth=("synthetic-admin", "synthetic-password"))
        assert result.status_code == 200 and result.headers["cache-control"] == "private, no-store"
        assert isinstance(result.json()["entries"], list)


async def test_owner_api_closed_dialogue_summary(activity_client,database):
    from unittest.mock import AsyncMock
    from core.memory import session_memory
    from core.memory.message_archive import record_message
    from core import action_journal
    db.ensure_chat_exists("201","Synthetic Private")
    presence.enter_dialog("201")
    gen=presence.get_presence()["generation"]
    cid=record_message("201","Синтетическое завершение.",role="assistant",user_id="99",telegram_message_id=100)
    action_journal.record_private_delivery("201",100,"dialog",activity_generation=gen)
    presence.enter_rest()
    extract=AsyncMock(return_value=session_memory.Extraction(changes=[]))
    assert await session_memory.process_once(extract)
    assert extract.await_count==1
    response=await activity_client.get("activity")
    assert response.status_code==200
    assert "Синтетическое завершение." in "\n".join(response.json()["entries"])
    # The API projects on every request; deleting original invalidates text.
    with database:
        database.execute("DELETE FROM chunks WHERE chunk_id=?",(cid,))
    response=await activity_client.get("activity")
    assert "Синтетическое завершение." not in "\n".join(response.json()["entries"])
