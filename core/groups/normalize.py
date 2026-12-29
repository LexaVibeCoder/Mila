"""Translate TDLib structures into plain, immutable events without fetching media."""

from __future__ import annotations

import asyncio
import re
from dataclasses import replace
from types import SimpleNamespace

from pytdbot import types as td

from core.events import ConversationKey, GroupEvent
from core.tg_adapter import classify_message_content, sticker_thumbnail_file_id


def provisional_key(message) -> ConversationKey | None:
    """Only for the allow list. A subsequent Telegram lookup must confirm the route."""
    topic = getattr(message, "topic_id", None)
    if isinstance(topic, td.MessageTopicForum):
        if not topic.forum_topic_id or topic.forum_topic_id < 1:
            return None
        return ConversationKey(str(message.chat_id), str(topic.forum_topic_id))
    if topic is None or isinstance(topic, td.MessageTopicThread):
        return ConversationKey(str(message.chat_id))
    return None


def _entities(content) -> tuple[tuple, tuple, bool]:
    formatted = content.text if isinstance(content, td.MessageText) else getattr(content, "caption", None)
    if not isinstance(formatted, td.FormattedText):
        return (), (), False
    entities = formatted.entities or []
    quoted = [(e.offset, e.offset + e.length) for e in entities if isinstance(
        e.type, (td.TextEntityTypeBlockQuote, td.TextEntityTypeExpandableBlockQuote))]
    raw = (formatted.text or "").encode("utf-16-le")
    names, ids = [], []
    for entity in entities:
        start, end = entity.offset, entity.offset + entity.length
        if start < 0 or start >= end or end * 2 > len(raw):
            continue
        if any(start < b and end > a for a, b in quoted):
            continue
        if isinstance(entity.type, td.TextEntityTypeMentionName) and entity.type.user_id:
            ids.append(str(entity.type.user_id))
        if isinstance(entity.type, td.TextEntityTypeMention):
            try:
                # Offsets are UTF-16 code units, not Python code points.
                token = raw[start * 2:end * 2].decode("utf-16-le")
            except UnicodeDecodeError:
                continue
            if token.startswith("@") and token[1:].isascii() and token[1:].replace("_", "").isalnum():
                names.append(token[1:].casefold())
    return tuple(dict.fromkeys(ids)), tuple(dict.fromkeys(names)), bool(quoted)


def with_content(event: GroupEvent, content) -> GroupEvent:
    """Normalize original and edited captions through the same parser."""
    message = SimpleNamespace(content=content)
    kind, text, file_id, hint = classify_message_content(message)
    document = content.get("document") if isinstance(content, dict) else getattr(content, "document", None)

    def field(name):
        return document.get(name) if isinstance(document, dict) else getattr(document, name, None)

    filename = str(field("file_name") or "").replace("\\", "/").rsplit("/", 1)[-1]
    filename = "".join(c for c in filename if c.isprintable()).strip()[:160]
    mime = str(field("mime_type") or "").lower()
    mime = mime if re.fullmatch(r"[a-z0-9][a-z0-9.+-]{0,40}/[a-z0-9][a-z0-9.+-]{0,80}", mime) else ""
    mentions, usernames, quote = _entities(content)
    return replace(event, kind=kind, text=text or (hint if kind == "sticker" else ""),
                   file_id=file_id, filename=filename, mime_type=mime, thumbnail_id=sticker_thumbnail_file_id(message),
                   mentions=mentions, usernames=usernames, quoted=quote,
                   service=type(content).__name__ if kind == "unsupported" else "")


def normalize(key: ConversationKey, message, my_id: str) -> GroupEvent:
    """Never infer a human sender from a group or a forwarded origin."""
    sender = message.sender_id
    if isinstance(sender, td.MessageSenderUser) and sender.user_id:
        uid = str(sender.user_id)
        kind = "self" if uid == my_id else "unknown"
    elif isinstance(sender, td.MessageSenderChat):
        uid, kind = str(sender.chat_id), "chat"
    else:
        uid, kind = "", "unknown"
    reply = getattr(message, "reply_to", None)
    parent = ""
    if isinstance(reply, td.MessageReplyToMessage) and reply.chat_id == message.chat_id and reply.message_id:
        parent = str(reply.message_id)
    forward = getattr(message, "forward_info", None)
    origin = getattr(forward, "origin", None)
    event = GroupEvent(
        key, str(message.id), uid, int(message.date or 0),
        version=int(getattr(message, "edit_date", 0) or 0), author_kind=kind,
        album_id=str(getattr(message, "media_album_id", None) or ""), parent_id=parent,
        forwarded=bool(forward or getattr(message, "import_info", None)),
        automatic=isinstance(origin, td.MessageOriginChannel) or bool(getattr(message, "via_bot_user_id", 0)),
        outgoing=bool(message.is_outgoing),
        protected_media=bool(getattr(message, "can_be_saved", None) is not True or
                             getattr(message, "self_destruct_type", None) or
                             getattr(message.content, "is_secret", False)),
    )
    event = with_content(event, message.content)
    return replace(event, quoted=event.quoted or bool(getattr(reply, "quote", None)))


async def identify(client, event: GroupEvent) -> GroupEvent:
    """Only a successful Telegram user lookup can upgrade an unknown sender."""
    if event.author_kind != "unknown" or not event.author_id:
        return event
    try:
        async with asyncio.timeout(3):
            user = await client.getUser(user_id=int(event.author_id))
    except Exception:
        return event
    if not isinstance(user, td.User) or str(user.id) != event.author_id:
        return event
    name = " ".join(part for part in (user.first_name, user.last_name) if part)
    if isinstance(user.type, td.UserTypeRegular):
        return replace(event, author_kind="user", author_name=name)
    if isinstance(user.type, td.UserTypeBot):
        return replace(event, author_kind="bot", author_name=name)
    return event
