"""Real group ingress + durable queue + context; only Telegram and paid model are fakes."""
import asyncio
import base64
import json
from dataclasses import replace
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest
from pytdbot import types as td

from core.events import GroupRoute
from core.groups import context, focus, inbox, media_worker as worker
from core.groups.attention import Signal
from core.groups.policy import configure_group, policy_for


@pytest.fixture
def rig(enabled, database, bot, telegram, tmp_path, monkeypatch):
    cfg = enabled.options.model_copy(update={"providers": ["main", "media"]})
    configure_group(enabled.key.chat_id, cfg)
    policy = policy_for(enabled.key)
    monkeypatch.setattr(bot.groups, "on_candidate", AsyncMock())
    observed = {}
    file = tmp_path / "synthetic.bin"
    file.write_bytes(b"synthetic document")
    download = AsyncMock(return_value=str(file))
    api = AsyncMock(return_value={"content": "Синтетическое вложение: текст."})
    monkeypatch.setattr(worker, "download_media_file", download)
    monkeypatch.setattr(worker.models, "complete", api)
    monkeypatch.setattr(worker, "_get_analyzer", lambda _: SimpleNamespace(model="fake", provider="api"))
    bot.app.getMessage = AsyncMock(side_effect=lambda chat_id, message_id: observed[message_id])

    async def put(mid=123, *, content=None, **kwargs):
        if content is None:
            content = td.MessageDocument(document=td.Document(file_name="../отчёт", mime_type="text/plain",
                                                               document=td.File(id=77)))
        msg = telegram(mid, content=content, **{"can_be_saved": True, **kwargs})
        observed[mid] = msg
        await bot.groups.resolve(bot.app, msg)
        return inbox.message(database, policy.key, str(mid))

    return SimpleNamespace(put=put, download=download, api=api, policy=policy, cfg=cfg,
                           observed=observed, ctl=bot.groups, db=database, bot=bot, file=file)


def state(rig):
    return rig.db.execute("SELECT media_state FROM group_inbox ORDER BY seq DESC LIMIT 1").fetchone()[0]


def enter(rig, event):
    route = GroupRoute(rig.policy.key, "forum", "77", "alpha", "topic", can_send=True)
    signal = Signal(rig.policy, route, event, "background")
    assert rig.ctl.notices.enqueue(signal) == "queued"
    with rig.db:
        rig.db.execute("UPDATE group_notices SET ready=0")
    return focus.enter(rig.ctl, rig.ctl.notices.take())


async def test_ingress_does_not_wait_and_result_appears_on_later_context(rig):
    event = await rig.put()
    assert state(rig) == "queued" and event.filename == "отчёт"
    rig.api.assert_not_awaited()
    rig.download.assert_not_awaited()
    visit = enter(rig, event)
    started, release = asyncio.Event(), asyncio.Event()

    async def inspect(messages, tools, usage, **kw):
        part = messages[1]["content"][0]
        assert part["type"] == "text" and json.loads(part["text"]) == {
            "filename": "отчёт", "mime_type": "text/plain", "truncated": False,
            "document_text": "synthetic document"}
        assert len(messages) == 2 and tools == [] and "alpha" not in str(messages)
        started.set()
        await release.wait()
        return {"content": "Синтетическое описание"}

    rig.api.side_effect = inspect
    task = asyncio.create_task(worker.step(rig.ctl))
    try:
        await asyncio.wait_for(started.wait(), 2)
        assert not await worker.step(rig.ctl)  # a second consumer cannot duplicate this request
        data = await asyncio.wait_for(context.prepare(rig.ctl, visit, event.seq), 1)
        assert "анализируется в фоне" in str(data.messages) and "Синтетическое описание" not in str(data.messages)
    finally:
        release.set()
        await task
    await rig.put()  # redelivery does not replay
    data = await context.prepare(rig.ctl, visit, event.seq)
    assert state(rig) == "done" and "Синтетическое описание" in str(data.messages)
    assert data.valid(rig.db) and rig.api.await_count == 1 and not await worker.step(rig.ctl)
    assert rig.db.execute("SELECT provider,status FROM group_calls").fetchone()[:] == ("media", "ok")
    rig.ctl.on_candidate.assert_awaited_once()  # completion itself did not trigger a turn


@pytest.mark.parametrize("op", ["edit", "delete", "disable", "roster", "block", "sleep"])
async def test_change_during_provider_call_discards_result(rig, op):
    event = await rig.put()
    async def mutate(*a, **k):
        with rig.db:
            if op == "edit":
                rig.ctl.edit(SimpleNamespace(chat_id=-10, message_id=123,
                                             new_content=td.MessageText(text=td.FormattedText(text="замена"))))
            elif op == "delete":
                inbox.remove(rig.db, event.key.chat_id, event.message_id)
            elif op == "disable":
                configure_group(event.key.chat_id, rig.cfg.model_copy(update={"providers": ["main"]}))
            elif op == "roster":
                rig.db.execute("UPDATE group_profiles SET audience_version=audience_version+1")
            elif op == "block":
                rig.db.execute("UPDATE users SET relationship_type='blocked' WHERE user_id=?", (event.author_id,))
            else:
                rig.db.execute("UPDATE presence_state SET state='sleep' WHERE id=1")
        return {"content": "DO_NOT_PUBLISH"}
    rig.api.side_effect = mutate
    await worker.step(rig.ctl)
    assert not rig.db.execute("SELECT 1 FROM group_inbox WHERE media_result IS NOT NULL").fetchone()
    assert rig.api.await_count == 1 and not await worker.step(rig.ctl)


async def test_eligibility_limits_and_no_backfill(rig):
    configure_group("-10", rig.cfg.model_copy(update={"providers": ["main"]}))
    await rig.put(20)
    assert state(rig) is None
    configure_group("-10", rig.cfg)
    assert not await worker.step(rig.ctl)  # old source is not scheduled on enabling media
    await rig.put(21, can_be_saved=False)
    assert state(rig) is None
    await rig.put(22, is_outgoing=True)
    assert state(rig) is None
    for mid in range(23, 23 + worker.PER_GROUP + 5):
        await rig.put(mid)
    assert rig.db.execute("SELECT count(*) FROM group_inbox WHERE media_state='queued'").fetchone()[0] == worker.PER_GROUP
    rig.api.assert_not_awaited()


async def test_duplicate_timeout_and_before_provider_download_retry(rig):
    event = await rig.put()
    rig.download.side_effect = [None, str(rig.file)]
    await worker.step(rig.ctl)
    assert state(rig) == "queued" and not await worker.step(rig.ctl)
    rig.api.assert_not_awaited()
    with rig.db:
        rig.db.execute("UPDATE group_inbox SET media_due=0")
    rig.api.side_effect = TimeoutError()
    await worker.step(rig.ctl)
    assert state(rig) == "closed" and not await worker.step(rig.ctl)
    await rig.put()
    assert rig.download.await_count == 2 and rig.api.await_count == 1


async def test_other_topic_and_changed_remote_original_never_opened(rig):
    event = await rig.put()
    rig.observed[123].topic_id = td.MessageTopicForum(forum_topic_id=99)
    await worker.step(rig.ctl)
    from core.events import ConversationKey
    other = replace(rig.policy, key=ConversationKey("-10", "99"))
    assert not worker.descriptions(rig.db, other, [event])
    rig.download.assert_not_awaited()
    rig.api.assert_not_awaited()


async def test_provider_caps_still_apply(rig):
    configure_group("-10", rig.cfg.model_copy(update={
        "limits": rig.cfg.limits.model_copy(update={"media": 0})}))
    await rig.put()
    await worker.step(rig.ctl)
    rig.api.assert_not_awaited()
    assert state(rig) == "closed"
    rig.download.assert_not_awaited()


@pytest.mark.parametrize("kind,make", [
    ("voice", lambda f: td.MessageVoiceNote(voice_note=td.VoiceNote(voice=f))),
    ("audio", lambda f: td.MessageAudio(audio=td.Audio(audio=f))),
    ("photo", lambda f: td.MessagePhoto(photo=td.Photo(sizes=[td.PhotoSize(photo=f, width=8, height=8)]))),
    ("video", lambda f: td.MessageVideo(video=td.Video(video=f))),
    ("video_note", lambda f: td.MessageVideoNote(video_note=td.VideoNote(video=f))),
    ("animation", lambda f: td.MessageAnimation(animation=td.Animation(animation=f))),
    ("sticker", lambda f: td.MessageSticker(sticker=td.Sticker(sticker=f, thumbnail=td.Thumbnail(file=td.File(id=99))))),
])
async def test_formats_go_through_received_file_not_a_caption(rig, monkeypatch, kind, make):
    # The per-format codec has its own tests. Here verify the real intake routes
    # bytes to the matching encoder/provider; documents above use the real encoder.
    encoded = []
    def encode(path, k, name, **kwargs):
        assert path == str(rig.file)
        encoded.append(k)
        return {"type": "synthetic_codec", "data": "encoded-bytes"}
    monkeypatch.setattr(worker, "encode_media_part", encode)
    event = await rig.put(content=make(td.File(id=77)))
    assert event.kind == kind
    assert await worker.step(rig.ctl)
    assert encoded == ["photo" if kind == "sticker" else kind]
    assert rig.download.await_args.args[1] == (99 if kind == "sticker" else 77)
    assert rig.api.await_args.args[0][1]["content"] == [{"type": "synthetic_codec", "data": "encoded-bytes"}]
    assert state(rig) == "done"


async def test_durable_claims_on_restart_and_after_edits(rig):
    event = await rig.put()
    with rig.db:  # previous process died before submitting any request
        rig.db.execute("UPDATE group_inbox SET media_state='loading',media_attempt=1,media_due=0")
    assert await worker.step(rig.ctl) and state(rig) == "done"
    with rig.db:  # previous process died after sending but before storing an answer
        rig.db.execute("UPDATE group_inbox SET media_state='submitted',media_due=0,media_result=NULL")
    assert not await worker.step(rig.ctl)
    assert not worker.descriptions(rig.db, rig.policy, [event])
    fresh = td.MessageDocument(document=td.Document(file_name="v2.txt", document=td.File(id=81)))
    rig.ctl.edit(SimpleNamespace(chat_id=-10, message_id=123, new_content=fresh))
    rig.observed[123].content = fresh
    assert state(rig) == "queued" and await worker.step(rig.ctl)
    assert rig.download.await_count == 2 and rig.download.await_args.args[1] == 81 and state(rig) == "done"


async def test_real_synthetic_ogg_reaches_audio_provider_without_wav_sidecar(rig, tmp_path):
    import shutil
    import subprocess
    if not shutil.which("ffmpeg"):
        pytest.skip("local ffmpeg unavailable")
    path = tmp_path / "voice.ogg"
    # Synthetic silence, no mic, Telegram or network access.
    subprocess.run(["ffmpeg", "-v", "error", "-f", "lavfi", "-i", "anullsrc=r=16000:cl=mono",
                    "-t", "0.12", "-c:a", "libopus", str(path)], timeout=5, check=True)
    rig.download.return_value = str(path)
    await rig.put(content=td.MessageVoiceNote(voice_note=td.VoiceNote(voice=td.File(id=77))))
    assert await worker.step(rig.ctl)
    part = rig.api.await_args.args[0][1]["content"][0]
    assert part["type"] == "input_audio" and part["input_audio"]["format"] == "mp3"
    assert len(base64.b64decode(part["input_audio"]["data"])) > 300
    assert not list(tmp_path.glob("*.wav"))


async def test_telegram_protection_during_download_blocks_provider(rig):
    event = await rig.put()
    async def protect(*args, **kwargs):
        rig.bot.app.getChat.return_value.has_protected_content = True
        return str(rig.file)
    rig.download.side_effect = protect
    assert await worker.step(rig.ctl)
    rig.api.assert_not_awaited()
    assert state(rig) == "closed" and not worker.descriptions(rig.db, rig.policy, [event])


async def test_telegram_protection_revokes_prepared_context_and_finished_results(rig):
    event = await rig.put()
    visit = enter(rig, event)
    await worker.step(rig.ctl)
    old = await context.prepare(rig.ctl, visit, event.seq)
    assert old.valid(rig.db)
    worker.revoke_chat(event.key.chat_id)
    assert not old.valid(rig.db) and not worker.descriptions(rig.db, rig.policy, [event])
    fresh = await context.prepare(rig.ctl, visit, event.seq)
    assert "не просмотрено" in str(fresh.messages)


async def test_binary_document_is_actual_file_and_not_only_its_title(rig):
    rig.file.write_bytes(b"%PDF-1.6\nsynthetic")
    await rig.put(content=td.MessageDocument(document=td.Document(file_name=r"dir\brief.pdf", mime_type="application/pdf",
                                                                  document=td.File(id=77))))
    await worker.step(rig.ctl)
    part = rig.api.await_args.args[0][1]["content"][0]
    assert part["type"] == "file" and part["file"]["filename"] == "brief.pdf"
    assert part["file"]["file_data"] == "data:application/pdf;base64," + base64.b64encode(rig.file.read_bytes()).decode()


async def test_utf8_document_sample_bounded_and_marked(rig):
    rig.file.write_text("я" * 8000, encoding="utf-8")
    await rig.put()
    await worker.step(rig.ctl)
    value = json.loads(rig.api.await_args.args[0][1]["content"][0]["text"])
    assert value["truncated"] and value["document_text"] == "я" * 6000
