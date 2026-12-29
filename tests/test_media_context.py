from contextlib import closing
from unittest.mock import AsyncMock, Mock

import pytest

from core import db
from core.events import Notification
from core.media_context import MediaContext, _group_rows, register_media
from core.memory.message_archive import order_context_messages, record_message

CHAT = "chat-1"


def add_media(message_id, kind="photo", album=0, chat_id=CHAT):
    notification = Notification(kind, chat_id, "user-1", text=f"sample {message_id}",
                                message_id=message_id, file_id=message_id + 100, album_id=album)
    chunk = record_message(chat_id, notification.placeholder_text(), role="user",
                           kind=kind, telegram_message_id=message_id)
    register_media(notification, chunk)
    return {"role": "user", "content": notification.placeholder_text(), "_chunk_id": chunk}


async def mock_part(row):
    return "synthetic-path", {"type": "image_url", "image_url": {"url": str(row["message_id"])}}


def attached(messages):
    return [msg["content"][1]["image_url"]["url"]
            for msg in messages if isinstance(msg["content"], list)]


async def test_large_album_opens_in_telegram_order_and_is_analyzed_as_one_group(sleep_env, monkeypatch):
    from core import media_context

    first = add_media(1)
    second = add_media(2)
    album = [add_media(number, album=123) for number in (9, 7, 8, 6)]
    service = MediaContext(None)
    service._part = AsyncMock(side_effect=mock_part)
    messages, retire = await service.prepare(CHAT, [first, second, *album],
                                             [msg["_chunk_id"] for msg in album])

    assert attached(messages) == ["1", "2", "6", "7", "8", "9"]
    assert "фото 1/4" in messages[2]["content"][0]["text"]
    assert retire == set()

    next_photo = add_media(10)
    history = [first, second, *album, next_photo]
    messages, retire = await service.prepare(CHAT, history, [next_photo["_chunk_id"]])
    assert attached(messages) == ["1", "2", "6", "7", "8", "9", "10"]
    assert retire == {first["_chunk_id"]}
    assert _group_rows(CHAT, first["_chunk_id"])[0]["retired"] == 0
    service.finish_turn({CHAT: retire})
    messages, _ = await service.prepare(CHAT, history)
    assert attached(messages) == ["2", "6", "7", "8", "9", "10"]

    # The shared description contains all album photos in their original order.
    monkeypatch.setattr(media_context, "_get_analyzer", lambda kind: ("fake-model", "", ""))

    async def describe(kind, parts, question):
        assert kind == "photo"
        assert [part["image_url"]["url"] for part in parts if part["type"] == "image_url"] == ["6", "7", "8", "9"]
        return "alpha album description"

    service._request = AsyncMock(side_effect=describe)
    service.finish_turn({CHAT: {"album-123"}})
    await service._schedule(CHAT, "album-123")
    messages, _ = await service.prepare(CHAT, album)
    assert sum("alpha album description" in msg["content"] for msg in messages) == 1
    assert all(not isinstance(msg["content"], list) for msg in messages)


async def test_media_expires_after_ten_real_messages_on_both_sides(sleep_env):
    photo = add_media(1)
    service = MediaContext(None)
    service._part = AsyncMock(side_effect=mock_part)
    for number in range(10, 1, -1):
        record_message(CHAT, "alpha", role="assistant" if number % 2 else "user",
                       telegram_message_id=number)
    record_message("chat-2", "beta", role="user", telegram_message_id=100)
    messages, _ = await service.prepare(CHAT, [photo])
    assert attached(messages) == ["1"]

    record_message(CHAT, "alpha", role="assistant", telegram_message_id=11)
    messages, _ = await service.prepare(CHAT, [photo])
    assert attached(messages) == []
    assert _group_rows(CHAT, photo["_chunk_id"])[0]["retired"] == 1


async def test_non_native_media_is_described_and_inspect_keeps_chat_scope(sleep_env, monkeypatch):
    from core import media_context

    audio = add_media(1, "audio")
    key = audio["_chunk_id"]
    monkeypatch.setattr(media_context, "_get_analyzer", lambda kind: ("fake-audio", "", ""))
    service = MediaContext(None)
    service._describe = AsyncMock(side_effect=lambda rows, question="": "alpha answer" if question else "alpha description")
    messages, _ = await service.prepare(CHAT, [audio], [key])
    assert "alpha description" in messages[0]["content"]

    assert "alpha description" in (await service.inspect(CHAT, key))[0]
    assert "alpha answer" in (await service.inspect(CHAT, key, "alpha question"))[0]
    assert "недоступно" in (await service.inspect("chat-2", key))[0]
    assert (await service.inspect_result(CHAT,key)).ok
    assert not (await service.inspect_result("chat-2",key)).ok

    assert service._describe.await_count == 2
    assert _group_rows(CHAT, key)[0]["description"] == "alpha description"


def test_context_reader_restores_order_for_separately_received_photos(sleep_env):
    photos = [add_media(3), add_media(2)]
    entries = [{"source_chunk_id": photo["_chunk_id"]} for photo in photos]
    assert order_context_messages(CHAT, entries) == list(reversed(entries))


def test_cache_expires_with_description_and_identity_unchanged(sleep_env, tmp_path):
    import time
    from core.media_context import CACHE_TTL

    key = add_media(1)["_chunk_id"]
    folder = sleep_env.media_dir / "context"
    folder.mkdir(parents=True)
    path = folder / "alpha.jpg"
    path.write_bytes(b"alpha image")
    with closing(db.get_conn()) as conn, conn:
        conn.execute("""UPDATE media_assets SET local_path=?, cached_at=?, retired=1, description=?
                        WHERE chunk_id=?""", (str(path), time.time() - CACHE_TTL - 1, "alpha description", key))
    MediaContext(Mock())._maintenance()
    assert not path.exists()
    row, = _group_rows(CHAT, key)
    assert (row["local_path"], row["message_id"], row["description"]) == (None, 1, "alpha description")


async def test_pipeline_retries_rejected_native_media_with_description(sleep_env, monkeypatch):
    from core import media_context, pipeline
    from core.delivery import TurnContext
    from core.llm.client import LLMRequestError

    photo = add_media(1)
    key = photo["_chunk_id"]
    monkeypatch.setattr(media_context, "_get_analyzer", lambda kind: ("fake-model", "", ""))
    monkeypatch.setattr(pipeline, "get_journal_context", lambda **kwargs: "")
    monkeypatch.setattr(pipeline, "build_main_llm_system_prompt", lambda *args, **kwargs: "test system")

    class MainLLM:
        default_temperature = 0.3

        def __init__(self):
            self.inputs = []

        async def generate(self, *, messages, **settings):
            self.inputs.append(messages)
            assert all(set(msg) == {"role", "content"} for msg in messages)
            if len(self.inputs) == 1:
                assert attached(messages) == ["1"]
                assert settings["allow_audio_fallback"] is False
                raise LLMRequestError(415)
            assert "alpha description" in messages[0]["content"]
            return {"thoughts": "alpha response"}

    llm = MainLLM()
    monkeypatch.setattr(pipeline.ThinkPipeline, "main_llm", property(lambda _: llm))
    runner = pipeline.ThinkPipeline(None, None, "user-1", CHAT)
    runner.media_context = MediaContext(None)
    runner.media_context._part = AsyncMock(side_effect=mock_part)
    runner.media_context._describe = AsyncMock(return_value="alpha description")
    turn = TurnContext(turn_id="alpha", chat_id=CHAT, user_id="user-1",
                       presence={"state": "dialog", "focus_chat_id": CHAT})
    steps = [step async for step in runner._run_stream(
        "alpha", [photo], {"fresh_ids": [key]}, turn=turn,
    )]

    assert len(llm.inputs) == 2
    assert steps[-1]["texts"] == ["alpha response"]
    assert _group_rows(CHAT, key)[0]["description"] == "alpha description"


@pytest.mark.parametrize(("content_type", "field", "file_field", "expected"), [
    ("messageVoiceNote", "voice_note", "voice", "voice"),
    ("messageAudio", "audio", "audio", "audio"),
    ("messageVideo", "video", "video", "video"),
    ("messageVideoNote", "video_note", "video", "video_note"),
    ("messageAnimation", "animation", "animation", "animation"),
    ("messageSticker", "sticker", "sticker", "sticker"),
    ("messageDocument", "document", "document", "document"),
])
def test_telegram_kind_has_its_own_download_id(content_type, field, file_field, expected):
    from types import SimpleNamespace
    from core.tg_adapter import classify_message_content

    message = SimpleNamespace(content={"@type": content_type, field: {file_field: {"id": 81}}})
    assert classify_message_content(message)[::2] == (expected, 81)


async def test_video_uses_its_own_visual_model_and_separate_soundtrack_analysis(sleep_env, monkeypatch):
    from core import media_context

    video = add_media(1, "video")
    rows = _group_rows(CHAT, video["_chunk_id"])
    monkeypatch.setattr(media_context, "_get_analyzer", lambda kind: (kind + "-model", "", ""))
    audio_part = {"type": "input_audio", "input_audio": {"format": "mp3", "data": "AA=="}}
    monkeypatch.setattr(media_context, "video_audio_part", lambda path: audio_part)
    service = MediaContext(None)
    service._part = AsyncMock(return_value=("synthetic-path", {"type": "video_url"}))
    service._request = AsyncMock(side_effect=["alpha visual", "alpha sound"])

    assert await service._describe(rows) == "alpha visual\nЗвук: alpha sound"
    assert service._request.await_args_list[-1].args == ("audio", [audio_part], "")


async def test_explicit_media_tool_is_journaled_only_on_actual_success(sleep_env, monkeypatch):
    import json
    from types import SimpleNamespace
    from core import action_journal,pipeline,media_context
    from core.delivery import TurnContext
    from core import presence
    chat='10001'
    db.ensure_chat_exists(chat,'Alpha')
    presence.enter_dialog(chat)
    key=add_media(1,"audio",chat_id=chat)["_chunk_id"]
    service=MediaContext(None)
    monkeypatch.setattr(media_context,'_get_analyzer',lambda kind:('fake-audio','',''))
    service._describe=AsyncMock(side_effect=['synthetic-description-canary',None])
    runner=pipeline.ThinkPipeline(None,None,'user-1',chat)
    runner.media_context=service
    calls=[]
    class MainLLM:
        default_temperature=.2
        async def generate(self,**kwargs):
            calls.append(kwargs)
            if len(calls)<=2:
                params={'media_id':key,'question':'valid detail' if len(calls)==1 else 'missing detail'}
                tc=SimpleNamespace(function=SimpleNamespace(name='inspect_media',arguments=json.dumps(params)))
                return {'thoughts':'','tool_calls':[tc],'finish_reason':'tool_calls'}
            return {'thoughts':'','tool_calls':None,'finish_reason':'stop'}
    monkeypatch.setattr(pipeline.ThinkPipeline,'main_llm',property(lambda _:MainLLM()))
    monkeypatch.setattr(pipeline,'build_main_llm_system_prompt',lambda *a,**k:'system')
    turn=TurnContext('media',chat,'user-1',presence.get_presence())
    steps=[step async for step in runner._run_stream('',[],None,turn=turn)]
    statuses=[s['action']['status'] for s in steps if s['kind']=='action' and s['action']['type']=='inspect_media']
    assert statuses==['inspected','error']
    assert action_journal.get_journal_context().lower().count('открыла медиа')==1
    assert 'canary' not in action_journal.get_journal_context()
