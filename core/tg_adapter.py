"""Shared TDLib (pytdbot) helpers.

Isolates all pytdbot-specific details so the rest of the codebase
(pipeline, db, sleep) works with plain Python types.
Python 3.11 compatible.
"""

from __future__ import annotations

import asyncio
import logging
import mimetypes
import os
from dataclasses import dataclass
from contextlib import contextmanager, ExitStack
from datetime import datetime, timezone
from typing import Awaitable, Callable, Optional

from pytdbot import types

from core.events import ConversationKey, GroupRoute, Notification


async def set_online(client, online: bool) -> bool:
    """Set the account's online option and report whether TDLib accepted it."""
    try:
        async with asyncio.timeout(5):
            result = await client.setOption(
                name="online", value=types.OptionValueBoolean(value=online),
            )
        return isinstance(result, types.Ok)
    except Exception as exc:
        print(f"[TG] Could not set online={online}: {type(exc).__name__}")
        return False


async def mark_chat_read(
    client, chat_id: int, message_id: int | None = None, *,
    still_focused: Callable[[], bool] | None = None,
    activity_generation: int | None = None,
    exact_read: bool = False,
) -> bool:
    """Advance the private chat's inbox marker through a message or the latest one."""
    from core.action_journal import current_generation,record_activity_async
    gen=activity_generation if activity_generation is not None else current_generation()
    exact=bool(exact_read and message_id is not None)
    try:
        with ExitStack() as stack:
            async with asyncio.timeout(5):
                checked_empty=False
                verified_empty=False
                if message_id is None:
                    chat=await client.getChat(chat_id=chat_id)
                    if isinstance(chat,types.Error):
                        return False
                    checked_empty=not chat.unread_count
                    verified_empty=(isinstance(chat,types.Chat) and chat.id==chat_id and isinstance(chat.type,types.ChatTypePrivate)
                                    and type(chat.unread_count) is int and chat.unread_count==0)
                    if not checked_empty:
                        last=chat.last_message
                        if last is None or last.sending_state is not None:
                            history=await client.getChatHistory(chat_id=chat_id,limit=100)
                            if isinstance(history,types.Error):
                                return False
                            last=next((msg for msg in history.messages if msg.sending_state is None),None)
                        if last is None:
                            return False
                        message_id=last.id
                if not checked_empty:
                    if still_focused is not None and not still_focused():
                        return False
                    from core.action_journal import private_read_witness
                    stack.enter_context(private_read_witness(chat_id,message_id))
                    result=await client.viewMessages(chat_id=chat_id,message_ids=[message_id],source=types.MessageSourceNotification(),force_read=True)
            if checked_empty:
                if verified_empty and still_focused is not None and still_focused():
                    await record_activity_async('empty_check',chat_id,activity_generation=gen,empty_reason='telegram')
                return True
            confirmed=isinstance(result,types.Ok)
            if confirmed:
                await record_activity_async('read',chat_id,message_id=message_id,activity_generation=gen,exact_read=exact)
            return confirmed
    except Exception as exc:
        print(f"[TG] Could not mark chat read: {type(exc).__name__}")
        return False


@dataclass
class NormalizedMessage:
    chat_id: str
    user_id: str
    text: str
    message_id: int = 0
    sender_name: str = "Unknown"
    chat_name: str = "Личный чат"


def is_text_message(message: types.Message) -> bool:
    """True for plain text messages (replaces pyrogram filters.text)."""
    return isinstance(message.content, types.MessageText) and bool(
        (message.text or "").strip()
    )


async def get_chat(client, chat_id: int) -> types.Chat | None:
    """Resolve chat metadata, retrying once on transient TDLib failures."""
    for attempt in range(2):
        try:
            chat = await client.getChat(chat_id=chat_id)
        except Exception as e:
            if attempt == 0:
                await asyncio.sleep(1.0)
                continue
            print(f"[TG] getChat failed: {type(e).__name__}")
            return None
        if isinstance(chat, types.Error):
            # Rate-limited / transient: retry once.
            msg = f"{chat.code} {chat.message}".lower()
            transient = chat.code == 429 or "timeout" in msg or "temporary" in msg or "flood" in msg
            if transient and attempt == 0:
                await asyncio.sleep(1.5)
                continue
            if attempt == 0 and chat.code not in (404, 400):
                # Unknown error shape — one retry before failing closed.
                await asyncio.sleep(1.0)
                continue
            return None
        return chat if getattr(chat, "id", chat_id) == chat_id else None
    return None


async def get_private_chat(client, chat_id: int) -> types.Chat | None:
    """Resolve a 1-1 chat only."""
    chat = await get_chat(client, chat_id)
    return chat if isinstance(getattr(chat, "type", None), types.ChatTypePrivate) else None


async def group_route(client, chat, message) -> GroupRoute | None:
    """Reject channels, missing membership and unverified forum destinations."""
    if not chat or chat.id != message.chat_id or getattr(message, "is_channel_post", False):
        return None
    try:
        async with asyncio.timeout(5):
            return await _resolve_group(client, chat, message)
    except Exception as exc:
        logging.getLogger(__name__).debug("Group lookup failed (%s)", type(exc).__name__)
        return None


async def _resolve_group(client, chat, message) -> GroupRoute | None:
    info = chat.type
    if isinstance(info, types.ChatTypeBasicGroup):
        group = await client.getBasicGroup(basic_group_id=info.basic_group_id)
        if (not isinstance(group, types.BasicGroup) or group.id != info.basic_group_id
                or not group.is_active or group.upgraded_to_supergroup_id):
            return None
        kind = "basic_group"
    elif isinstance(info, types.ChatTypeSupergroup) and not info.is_channel:
        group = await client.getSupergroup(supergroup_id=info.supergroup_id)
        if (not isinstance(group, types.Supergroup) or group.id != info.supergroup_id
                or group.is_channel or group.is_direct_messages_group or group.is_broadcast_group):
            return None
        kind = "forum" if group.is_forum else "supergroup"
    else:
        return None
    status = group.status
    if isinstance(status, (types.ChatMemberStatusCreator, types.ChatMemberStatusRestricted)):
        if not status.is_member:
            return None
    elif not isinstance(status, (types.ChatMemberStatusAdministrator, types.ChatMemberStatusMember)):
        return None
    admin = isinstance(status, (types.ChatMemberStatusCreator, types.ChatMemberStatusAdministrator))
    allowed = admin or bool(getattr(chat.permissions, "can_send_basic_messages", False))
    if isinstance(status, types.ChatMemberStatusRestricted):
        allowed = allowed and bool(getattr(status.permissions, "can_send_basic_messages", False))
    topic_id, name = 0, ""
    topic = getattr(message, "topic_id", None)
    if kind == "forum":
        if not isinstance(topic, types.MessageTopicForum) or not (topic.forum_topic_id or 0) > 0:
            return None
        topic_id = topic.forum_topic_id
        result = await client.getForumTopic(chat_id=chat.id, forum_topic_id=topic_id)
        details = getattr(result, "info", None)
        if (not details or details.chat_id != chat.id or details.forum_topic_id != topic_id
                or details.is_closed or details.is_hidden):
            return None
        name = details.name
    elif topic is not None and not isinstance(topic, types.MessageTopicThread):
        return None
    content = getattr(message, "content", None)
    predecessor = (str(content.basic_group_id) if isinstance(content, types.MessageChatUpgradeFrom)
                   and content.basic_group_id else None)
    return GroupRoute(ConversationKey(str(chat.id), str(topic_id)), kind, str(group.id),
                      chat.title or "", name or "", bool(allowed and not getattr(
                          group, "paid_message_star_count", 0)), group.member_count or 0, predecessor,
                      bool(not admin and getattr(group, "is_slow_mode_enabled", False)),
                      bool(getattr(chat, "has_protected_content", False)))


async def resolve_sender_name(client, message: types.Message) -> str:
    from_id = message.from_id
    if not from_id:
        return "Unknown"
    user = await client.getUser(user_id=from_id)
    if isinstance(user, types.Error):
        return "Unknown"
    name = (user.first_name or "").strip()
    if user.last_name:
        name = (name + " " + user.last_name).strip()
    return name or "Unknown"


async def resolve_chat_name(client, message: types.Message) -> str:
    chat = await client.getChat(chat_id=message.chat_id)
    if isinstance(chat, types.Error):
        return "Личный чат"
    if isinstance(chat.type, types.ChatTypePrivate):
        # For private chats the sender name is more informative.
        sender_name = await resolve_sender_name(client, message)
        return sender_name if sender_name != "Unknown" else (chat.title or "Личный чат")
    return chat.title or "Личный чат"


async def normalize_message(client, message: types.Message) -> NormalizedMessage:
    text = (message.text or "").strip()
    sender_name = await resolve_sender_name(client, message)
    chat_name = await resolve_chat_name(client, message)
    return NormalizedMessage(
        chat_id=str(message.chat_id),
        user_id=str(message.from_id or message.chat_id),
        text=text,
        message_id=message.id,
        sender_name=sender_name,
        chat_name=chat_name,
    )


async def send_text(
    client, chat_id: int, text: str, *, disable_web_page_preview: bool = False,
    before_retry: Callable[[], Awaitable[bool]] | None = None,
) -> types.Message:
    """Return the Telegram message confirmed by TDLib, raising on failure."""
    import random
    last_error: Exception | None = None
    for attempt in range(3):
        if attempt and before_retry is not None and not await before_retry():
            raise RuntimeError("interrupted")
        res = await client.sendTextMessage(
            chat_id=chat_id, text=text, disable_web_page_preview=disable_web_page_preview,
        )
        if not isinstance(res, types.Error):
            return res
        msg = f"{res.code} {res.message}"
        low = msg.lower()
        last_error = RuntimeError(f"TDLib sendTextMessage failed: {msg}")
        retryable = res.code == 429 or "flood" in low or "retry" in low or "timeout" in low or "temporary" in low or res.code >= 500
        if retryable and attempt < 2:
            # Honor flood wait when TDLib reports it (e.g. "retry after 3").
            wait = 1.5 * (2 ** attempt) + random.uniform(0, 0.5)
            try:
                import re
                m = re.search(r"retry after (\d+)", low)
                if m:
                    wait = min(max(int(m.group(1)), 1), 30) + random.uniform(0, 0.5)
            except Exception:
                pass
            print(f"[TG] send retry in {wait:.1f}s ({msg})")
            await asyncio.sleep(wait)
            continue
        raise last_error
    if last_error:
        raise last_error


# A prelude promises to precede a tool effect. Unlike ordinary replies, a
# pending TDLib response isn't enough, and ambiguity is never retried. Register
# before sending so a fast success update cannot race the request response.
_prelude_waiters: dict[tuple[int, int], tuple[dict, asyncio.Event]] = {}


# Causal attribution for the personal activity journal only. Ordinary delivery
# still returns immediately and follows its existing retry policy. Keep a
# bounded rendezvous for an ACK which beats sendMessage's return.
_activity_waiters = {}


def _activity_date(message):
    date=getattr(message,'date',None)
    return datetime.fromtimestamp(date,timezone.utc) if date else None


class _PrivateActivity:
    def __init__(self,chat_id,via):
        self.chat_id=chat_id
        self.via=via
        self.acks={}
        self.pending=set()
        self.attempt_id=None
        self.activity_generation=None

    def capture(self,message):
        # Only the actual response from our call, never observed outgoing history.
        if (not isinstance(message,types.Message) or message.chat_id!=self.chat_id or not message.is_outgoing
                or not message.id or message.scheduling_state):
            return
        from core.action_journal import record_private_delivery,settle_private_delivery
        try:
            if isinstance(message.sending_state,types.MessageSendingStatePending):
                if message.id in self.pending:
                    return
                self.pending.add(message.id)
                record_private_delivery(self.chat_id,message.id,self.via,pending=True,activity_generation=self.activity_generation,attempt_id=self.attempt_id)
                if message.id in self.acks:
                    final=self.acks[message.id]
                    settle_private_delivery(self.chat_id,message.id,message_id=final.id if final else None,
                                            now=_activity_date(final) if final else None)
            elif message.sending_state is None:
                record_private_delivery(self.chat_id,message.id,self.via,now=_activity_date(message),activity_generation=self.activity_generation,attempt_id=self.attempt_id)
        except Exception as exc:
            logging.getLogger(__name__).warning("Private activity write failed (%s)",type(exc).__name__)


@contextmanager
def private_activity_capture(client,chat_id,via):
    key=(id(client),chat_id)
    capture=_PrivateActivity(chat_id,via)
    # Delivery already owns chat_activity; keep the outer owner's attribution if
    # an unexpected nested caller uses the same client and chat.
    if key in _activity_waiters:
        yield _activity_waiters[key]
        return
    from core.action_journal import begin_private_attempt
    capture.attempt_id,capture.activity_generation=begin_private_attempt(chat_id,via)
    _activity_waiters[key]=capture
    try:
        yield capture
    finally:
        _activity_waiters.pop(key,None)


def _settle_activity_ack(client,update,failed):
    message=update.message
    if not isinstance(message,types.Message) or not update.old_message_id or not message.is_outgoing:
        return
    if not failed and (not message.id or message.sending_state is not None or message.scheduling_state):
        return
    capture=_activity_waiters.get((id(client),message.chat_id))
    final=None if failed else message
    if capture is not None and len(capture.acks)<16:
        capture.acks[update.old_message_id]=final
    # Persisted exact response mapping also survives task cancellation/restart.
    # No mapping => manual/unrelated outgoing event, never an activity row.
    try:
        from core.action_journal import settle_private_delivery
        settle_private_delivery(message.chat_id,update.old_message_id,message_id=final.id if final else None,
                                now=_activity_date(final) if final else None)
    except Exception as exc:
        logging.getLogger(__name__).warning("Private activity acknowledgement failed (%s)",type(exc).__name__)


def note_prelude_ack(client, update, *, failed=False):
    _settle_activity_ack(client,update,failed)
    message = update.message
    if not isinstance(message,types.Message) or not update.old_message_id or not message.is_outgoing:
        return
    waiter = _prelude_waiters.get((id(client), message.chat_id))
    if waiter is None:
        return
    receipts, ready = waiter
    if len(receipts) < 16:
        receipts[update.old_message_id] = None if failed else message
        ready.set()


async def send_confirmed_prelude(client, chat_id: int, text: str, *, timeout=12):
    """One attempt, exact private chat/temporary ID acknowledgement or abort."""
    key = (id(client), chat_id)
    if key in _prelude_waiters:
        raise RuntimeError('prelude already pending')
    receipts, ready = {}, asyncio.Event()
    _prelude_waiters[key] = (receipts, ready)
    try:
        async with asyncio.timeout(timeout):
            message = await client.sendTextMessage(chat_id=chat_id, text=text,
                                                   disable_web_page_preview=False)
            if (not isinstance(message, types.Message) or message.chat_id != chat_id
                    or not message.is_outgoing or not message.id or message.scheduling_state):
                raise RuntimeError('prelude delivery unconfirmed')
            capture=_activity_waiters.get(key)
            if capture is not None:
                capture.capture(message)
            if isinstance(message.sending_state, types.MessageSendingStatePending):
                temporary_id = message.id
                while temporary_id not in receipts:
                    ready.clear()
                    await ready.wait()
                message = receipts[temporary_id]
            if (not isinstance(message, types.Message) or message.chat_id != chat_id
                    or not message.is_outgoing or message.id <= 0 or message.scheduling_state
                    or message.sending_state is not None):
                raise RuntimeError('prelude delivery unconfirmed')
            return message
    finally:
        _prelude_waiters.pop(key, None)


async def notify_pipeline_error(client, own_user_id: int, error: str, *,
                                title: str = "Ошибка пайплайна Mila") -> bool:
    """Send a diagnostic to the logged-in account's Saved Messages and confirm delivery."""
    try:
        # The live turn holds the global lock, so a Telegram outage must not
        # keep the queue waiting through backoff for an operational alert.
        async with asyncio.timeout(10):
            chat = await client.createPrivateChat(user_id=own_user_id, force=True)
            if isinstance(chat, types.Error):
                raise RuntimeError(f"createPrivateChat failed (TDLib {chat.code})")
            if not isinstance(chat.type, types.ChatTypePrivate) or chat.type.user_id != own_user_id:
                raise RuntimeError("TDLib returned a different chat for Saved Messages")
            # Stay below Telegram's text limit even for non-BMP characters.
            detail = error if len(error) <= 1900 else error[:1900] + "…"
            await send_text(
                client, chat.id, f"{title}\n{detail}",
                disable_web_page_preview=True,
            )
            return True
    except Exception as exc:
        logging.getLogger(__name__).warning(
            "Pipeline alert to Saved Messages failed (%s)", type(exc).__name__,
        )
        return False


async def send_typing(client, chat_id: int) -> None:
    res = await client.sendChatAction(
        chat_id=chat_id,
        action=types.ChatActionTyping(),
    )
    if isinstance(res, types.Error):
        # Typing is best-effort; ignore rate limits / closed chats.
        pass


# ------------------------------------------------------------------
# Multimodal notifications. Identity is extracted before downloading bytes.
# ------------------------------------------------------------------

def _content_attr(content, *names):
    """Duck-typed getattr: works across pytdbot versions."""
    for n in names:
        v = getattr(content, n, None)
        if v is not None:
            return v
    if isinstance(content, dict):
        for n in names:
            if n in content:
                return content[n]
    return None


def _formatted_text_to_str(ft) -> str:
    if ft is None:
        return ""
    if isinstance(ft, str):
        return ft.strip()
    t = getattr(ft, "text", None)
    if isinstance(t, str):
        return t.strip()
    if isinstance(ft, dict):
        return str(ft.get("text", "") or "").strip()
    return ""


def classify_message_content(message) -> tuple[str, str, Optional[int], str]:
    """Return (kind, caption, file_id, extra_hint). Never raises."""
    try:
        content = getattr(message, "content", None)
        if content is None:
            return "unsupported", "", None, ""
        cname = type(content).__name__
        if isinstance(content, dict):
            cname = str(content.get("@type", cname))
        low = cname.lower()

        # Plain text
        if "messagetext" in low:
            txt = getattr(message, "text", "") or _formatted_text_to_str(
                _content_attr(content, "text"))
            return "text", (txt or "").strip(), None, ""

        # Photo: content.photo.sizes[-1].photo (File) + caption
        if "messagephoto" in low:
            photo = _content_attr(content, "photo")
            caption = _formatted_text_to_str(_content_attr(content, "caption"))
            fid = _pick_biggest_photo_file_id(photo)
            return "photo", caption, fid, ""

        # Voice note: content.voice_note.voice (File)
        if "messagevoicenote" in low:
            vn = _content_attr(content, "voice_note", "voiceNote", "voice")
            caption = _formatted_text_to_str(_content_attr(content, "caption"))
            fid = _extract_file_id(vn, ("voice", "file", "audio"))
            return "voice", caption, fid, ""

        if "messagevideonote" in low:
            note = _content_attr(content, "video_note")
            return "video_note", "", _extract_file_id(note, ("video",)), ""
        if "messagevideo" in low:
            caption = _formatted_text_to_str(_content_attr(content, "caption"))
            video = _content_attr(content, "video")
            return "video", caption, _extract_file_id(video, ("video",)), ""
        if "messagesticker" in low:
            st = _content_attr(content, "sticker")
            emoji = ""
            set_name = ""
            if st is not None:
                emoji = getattr(st, "emoji", "") or (st.get("emoji", "") if isinstance(st, dict) else "")
                set_name = getattr(st, "set_name", "") or (st.get("set_name", "") if isinstance(st, dict) else "")
            hint = " ".join(x for x in [emoji, f"({set_name})" if set_name else ""] if x).strip()
            return "sticker", "", _extract_file_id(st, ("sticker",)), hint
        if "messageanimation" in low:
            caption = _formatted_text_to_str(_content_attr(content, "caption"))
            animation = _content_attr(content, "animation")
            return "animation", caption, _extract_file_id(animation, ("animation",)), ""
        if "messageaudio" in low:
            caption = _formatted_text_to_str(_content_attr(content, "caption"))
            audio = _content_attr(content, "audio")
            return "audio", caption, _extract_file_id(audio, ("audio",)), ""
        if "messagedocument" in low:
            caption = _formatted_text_to_str(_content_attr(content, "caption"))
            document = _content_attr(content, "document")
            mime = str(_content_attr(document, "mime_type") or "").lower()
            name = str(_content_attr(document, "file_name") or "")
            mime = mime if mime not in ("", "application/octet-stream") else mimetypes.guess_type(name)[0] or ""
            kinds = {"image": "photo", "audio": "audio", "video": "video"}
            kind = "animation" if mime == "image/gif" else kinds.get(mime.partition("/")[0], "document")
            return kind, caption, _extract_file_id(document, ("document",)), name
        caption = _formatted_text_to_str(_content_attr(content, "caption"))
        return "unsupported", caption, None, ""
    except Exception:
        return "unsupported", "", None, ""


def _pick_biggest_photo_file_id(photo) -> Optional[int]:
    try:
        if photo is None:
            return None
        sizes = getattr(photo, "sizes", None)
        if isinstance(photo, dict):
            sizes = photo.get("sizes", [])
        if not sizes:
            return None
        biggest = max(sizes, key=lambda s: (
            (getattr(s, "width", 0) or (s.get("width", 0) if isinstance(s, dict) else 0)) *
            (getattr(s, "height", 0) or (s.get("height", 0) if isinstance(s, dict) else 0))
        ))
        inner = getattr(biggest, "photo", None)
        if isinstance(biggest, dict):
            inner = biggest.get("photo", {})
        return _extract_file_id(inner, ("photo", "file"))
    except Exception:
        return None


def _extract_file_id(obj, keys=("file",)) -> Optional[int]:
    try:
        if obj is None:
            return None
        if isinstance(obj, int):
            return obj
        for k in keys:
            v = getattr(obj, k, None) if not isinstance(obj, dict) else obj.get(k)
            if isinstance(v, int) and v:
                return v
            if v is not None and not isinstance(v, (str, bytes)):
                fid = getattr(v, "id", None) if not isinstance(v, dict) else v.get("id")
                if isinstance(fid, int) and fid:
                    return fid
        direct = getattr(obj, "id", None) if not isinstance(obj, dict) else obj.get("id")
        if isinstance(direct, int) and direct:
            return direct
        return None
    except Exception:
        return None


async def normalize_event(client, message) -> Notification:
    """Build a Notification for ANY private message. Never drops, never raises."""
    try:
        sender_name = await resolve_sender_name(client, message)
    except Exception:
        sender_name = "Unknown"
    try:
        chat_name = await resolve_chat_name(client, message)
    except Exception:
        chat_name = "Личный чат"
    kind, caption, file_id, hint = classify_message_content(message)
    from_id = getattr(message, "from_id", None) or getattr(message, "sender_id", None)
    if isinstance(from_id, dict):
        from_id = from_id.get("user_id", getattr(message, "chat_id", 0))
    try:
        user_id = str(int(from_id)) if from_id else str(message.chat_id)
    except (TypeError, ValueError):
        user_id = str(getattr(message, "chat_id", "?"))
    # Text fallback for caption-less text messages
    if kind == "text" and not caption:
        try:
            caption = (getattr(message, "text", "") or "").strip()
        except Exception:
            caption = ""
    return Notification(
        kind=kind,
        chat_id=str(getattr(message, "chat_id", "?")),
        user_id=user_id,
        text=caption,
        message_id=int(getattr(message, "id", 0) or 0),
        sender_name=sender_name,
        chat_name=chat_name,
        file_id=file_id,
        album_id=int(getattr(message, "media_album_id", 0) or 0),
        thumbnail_file_id=sticker_thumbnail_file_id(message) if kind == "sticker" else None,
        extra_hint=hint,
    )


def sticker_thumbnail_file_id(message) -> Optional[int]:
    """Return the TDLib preview for stickers that need a format fallback."""
    sticker = _content_attr(getattr(message, "content", None), "sticker")
    return _extract_file_id(_content_attr(sticker, "thumbnail"), ("file",))


async def download_media_file(client, file_id: int | None, max_mb: int = 20) -> Optional[str]:
    """Get a size-bounded local path from TDLib for the supplied file ID."""
    if not file_id:
        return None
    try:
        res = await client.downloadFile(
            file_id=int(file_id), priority=16, limit=max_mb * 1024 * 1024 + 1, synchronous=True)
        if isinstance(res, types.Error):
            print(f"[Media] downloadFile failed: {res.code}")
            return None
        local_file = _content_attr(res, "local")
        local = _content_attr(local_file, "path")
        if not local or not os.path.isfile(local):
            return None
        if (_content_attr(res, "size") or 0) > max_mb * 1024 * 1024 \
                or os.path.getsize(local) > max_mb * 1024 * 1024 \
                or _content_attr(local_file, "is_downloading_completed") is False:
            return None
        return local
    except Exception as e:
        print(f"[Media] download error: {type(e).__name__}")
        return None


# ------------------------------------------------------------------
# Peer typing (updateChatAction) helpers.
#
# TDLib emits updateChatAction(chat_id, sender_id, action) whenever the
# peer starts/stops typing, recording, uploading, etc.
# We treat any non-cancel action as "user is typing" and ChatActionCancel
# (or expiry) as "stopped".
# ------------------------------------------------------------------

def _td_type_name(obj) -> str:
    """Best-effort TDLib type name without importing internals."""
    t = type(obj).__name__
    get_type = getattr(obj, "getType", None)
    if callable(get_type):
        try:
            return str(get_type())
        except Exception:
            return t
    # pytdbot objects often carry "@type".
    at = getattr(obj, "_type", None) or getattr(obj, "type", None)
    if isinstance(at, str):
        return at
    return t


def is_cancel_action(action) -> bool:
    """True if the chat action means 'peer stopped' (ChatActionCancel)."""
    if action is None:
        return True
    name = _td_type_name(action).lower()
    return "cancel" in name


def is_typing_like_action(action) -> bool:
    """
    True for any live peer activity: typing, recording, uploading, playing, etc.
    False for cancel / None.
    """
    if action is None:
        return False
    return not is_cancel_action(action)


def extract_sender_user_id(sender_id) -> int | None:
    """
    Extract a numeric user id from a MessageSender object.

    Returns None for channel/chat senders (MessageSenderChat) or unknown shapes.
    Duck-typed so it keeps working across pytdbot versions.
    """
    if sender_id is None:
        return None
    # MessageSenderUser(user_id=...)
    uid = getattr(sender_id, "user_id", None)
    if isinstance(uid, int) and uid:
        return uid
    # Fallbacks for dict-like / differently named fields.
    if isinstance(sender_id, dict):
        uid = sender_id.get("user_id")
        if isinstance(uid, int) and uid:
            return uid
    name = _td_type_name(sender_id).lower()
    if "user" in name and isinstance(uid, int):
        return uid
    return None


def parse_chat_action_update(update) -> tuple[int | None, int | None, object]:
    """
    Parse an UpdateChatAction into (chat_id, sender_user_id, action).

    Never raises — returns (None, None, None) on unexpected shapes.
    """
    try:
        chat_id = getattr(update, "chat_id", None)
        if not isinstance(chat_id, int):
            return None, None, None
        sender_id = getattr(update, "sender_id", None)
        action = getattr(update, "action", None)
        return chat_id, extract_sender_user_id(sender_id), action
    except Exception:
        return None, None, None


@dataclass(frozen=True, slots=True)
class GroupSendResult:
    """A temporary ID is not a receipt. Unknown outcomes must never be retried blindly."""
    status: str
    temporary_id: str = ""
    confirmed_id: str = ""
    retry_after: float = 0


def group_topic(route: GroupRoute):
    """Fail closed if a selected topic cannot be represented by this TDLib."""
    if not route.can_send or not int(route.key.chat_id):
        raise ValueError("Group not writable")
    topic = int(route.key.topic_id)
    if route.kind == "forum" and 0 < topic < 2**31:
        return types.MessageTopicForum(forum_topic_id=topic)
    if route.kind in ("basic_group", "supergroup") and topic == 0:
        return None
    raise ValueError("Unsupported conversation")


def group_send_error(error) -> GroupSendResult:
    """Honor FLOOD_WAIT/SLOWMODE_WAIT or Retry After without exposing server text."""
    import re
    code = getattr(error, "code", 0) or 0
    wait = re.search(r"(?:flood_wait|slowmode_wait|retry after)[_ :]*(\d+)",
                     getattr(error, "message", "") or "", re.I)
    if wait or code == 429:
        return GroupSendResult("rate_limited", retry_after=max(1, int(wait[1])) if wait else 60)
    return GroupSendResult("failed" if 400 <= code < 500 else "unknown")


def group_send_result(message, key: ConversationKey, parent_id: str = "") -> GroupSendResult:
    """Validate acknowledgements in the exact destination, including native replies."""
    from core.groups.normalize import provisional_key

    if isinstance(message, types.Error):
        return group_send_error(message)
    if (not isinstance(message, types.Message) or not message.id or
            provisional_key(message) != key or message.scheduling_state):
        return GroupSendResult("unknown")
    if parent_id:
        reply = message.reply_to
        if (not isinstance(reply, types.MessageReplyToMessage) or str(reply.message_id) != parent_id
                or reply.chat_id not in (0, message.chat_id)):
            return GroupSendResult("unknown")
    state = message.sending_state
    if isinstance(state, types.MessageSendingStatePending):
        return GroupSendResult("pending", temporary_id=str(message.id))
    if isinstance(state, types.MessageSendingStateFailed):
        error = group_send_error(state.error)
        delay = max(state.retry_after or 0, error.retry_after)
        return GroupSendResult("rate_limited" if delay else "failed", retry_after=delay)
    if state is None and message.id > 0:
        return GroupSendResult("confirmed", confirmed_id=str(message.id))
    return GroupSendResult("unknown")


async def send_group_text(client, route: GroupRoute, text: str, *, parent_id: str = "",
                          sending_id: int = 0) -> GroupSendResult:
    """One typed send. Never drop a parent or a forum topic to retry a call."""
    import inspect
    try:
        if not text.strip() or len(text) > 4096 or (parent_id and not 0 < int(parent_id) < 2**63):
            return GroupSendResult("invalid_target")
        kwargs = dict(
            chat_id=int(route.key.chat_id), topic_id=group_topic(route),
            reply_to=types.InputMessageReplyToMessage(message_id=int(parent_id)) if parent_id else None,
            options=types.MessageSendOptions(sending_id=sending_id),
            input_message_content=types.InputMessageText(
                text=types.FormattedText(text=text, entities=[]),
                link_preview_options=types.LinkPreviewOptions(is_disabled=True)),
        )
        send = client.sendMessage
        inspect.signature(send).bind(**kwargs)
    except (AttributeError, ValueError, TypeError):
        return GroupSendResult("invalid_target")
    try:
        async with asyncio.timeout(30):
            message = await send(**kwargs)
        return group_send_result(message, route.key, parent_id)
    except Exception:
        return GroupSendResult("unknown")


async def group_typing(client, route: GroupRoute) -> GroupSendResult:
    """Signal typing only within the selected topic, without a plain-chat retry."""
    try:
        async with asyncio.timeout(4):
            res = await client.sendChatAction(chat_id=int(route.key.chat_id), topic_id=group_topic(route),
                                              action=types.ChatActionTyping())
        if isinstance(res, types.Error):
            return group_send_error(res)
        return GroupSendResult("ok" if isinstance(res, types.Ok) else "unknown")
    except Exception:
        return GroupSendResult("unknown")


async def mark_group_read(client, key: ConversationKey, events, *, current, activity_generation=None, verify_empty=False) -> bool:
    """Advance one topic only through the incoming IDs in a frozen display."""
    from core.groups.normalize import provisional_key
    from core.action_journal import current_generation,record_activity_async
    gen=activity_generation if activity_generation is not None else current_generation()

    try:
        if not events or any(e.key != key for e in events) or not current():
            return False
        chat_id = int(key.chat_id)
        async with asyncio.timeout(5):
            if key.topic_id != "0":
                topic = int(key.topic_id)
                state = await client.getForumTopic(chat_id=chat_id, forum_topic_id=topic)
                if (not isinstance(state, types.ForumTopic) or not state.info or state.info.is_closed
                        or state.info.is_hidden or state.info.forum_topic_id != topic or state.info.chat_id != chat_id):
                    return False
                source = types.MessageSourceForumTopicHistory()
            else:
                state = await client.getChat(chat_id=chat_id)
                if (not isinstance(state, types.Chat) or state.id != chat_id
                        or not isinstance(state.type, (types.ChatTypeBasicGroup, types.ChatTypeSupergroup))):
                    return False
                source = types.MessageSourceChatHistory()
            # Telegram advances the inbox through the highest displayed ID. Older
            # backlog, a pending outgoing or a newer arrival must not veto this batch.
            boundary = max(0, state.last_read_inbox_message_id or 0)
            selected = sorted({int(e.message_id) for e in events
                               if not e.outgoing and boundary < int(e.message_id) < 2**63})[-100:]
            if not selected or not current():
                if verify_empty and not selected and type(state.unread_count) is int and state.unread_count==0 and current():
                    await record_activity_async('empty_check',key.chat_id,topic_id=key.topic_id,activity_generation=gen,empty_reason='telegram')
                return False
            page = await client.getMessages(chat_id=chat_id, message_ids=selected)
            if (not isinstance(page, types.Messages) or len(page.messages or ()) != len(selected)
                    or not current()):
                return False
            for mid, item in zip(selected, page.messages):
                if (not isinstance(item, types.Message) or item.id != mid or provisional_key(item) != key
                        or item.is_outgoing or item.is_channel_post or item.sending_state or item.scheduling_state):
                    return False
            # Recheck membership and group type, including a regular group converted
            # into a forum. Never retry a forum read using the global chat source.
            chat = state if key.topic_id == "0" else await client.getChat(chat_id=chat_id)
            route = await group_route(client, chat, page.messages[-1])
            if not route or route.key != key or not current():
                return False
            result = await client.viewMessages(chat_id=chat_id, message_ids=selected,
                                               source=source, force_read=True)
            confirmed=isinstance(result,types.Ok)
        if confirmed:
            from core.action_journal import record_activity_async
            await record_activity_async('read',key.chat_id,topic_id=key.topic_id,message_ids=selected,activity_generation=gen,exact_read=True)
        return confirmed
    except Exception as exc:
        logging.getLogger(__name__).debug("Group read deferred (%s)", type(exc).__name__)
        return False
