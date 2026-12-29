"""Unified incoming event (notification) model.

Every Telegram update becomes a Notification — not a direct order to reply.
Mila sees the notification (state + last messages + this event) and decides
herself: enter dialog & answer, or stay silent in the current state.

Notification metadata identifies Telegram files. The media layer decides when
the model gets an attachment or its saved description.
"""

from __future__ import annotations

from dataclasses import dataclass, field
from typing import Optional


@dataclass(frozen=True, slots=True, order=True)
class ConversationKey:
    """A plain group has one conversation. A forum has one per explicit topic."""

    chat_id: str
    topic_id: str = "0"

    def __post_init__(self):
        if not self.chat_id or not isinstance(self.chat_id, str):
            raise ValueError("Missing chat ID")
        if not isinstance(self.topic_id, str) or not self.topic_id.isdecimal():
            raise ValueError("Missing topic ID")

    @property
    def ids(self) -> tuple[str, str]:
        return (self.chat_id, self.topic_id)


@dataclass(frozen=True, slots=True)
class GroupRoute:
    """Telegram-confirmed identity and permissions, before local policy."""

    key: ConversationKey
    kind: str
    telegram_group_id: str
    title: str = ""
    topic_name: str = ""
    can_send: bool = False
    member_count: int = 0
    upgraded_from: str | None = None
    slow_mode: bool = False
    protected_content: bool = False


@dataclass
class Notification:
    kind: str  # text | photo | voice | video | sticker | ...
    chat_id: str
    user_id: str
    text: str = ""  # message text or caption (may be empty for media)
    message_id: int = 0
    sender_name: str = "Unknown"
    chat_name: str = "Личный чат"
    # TDLib file ID. None for text.
    file_id: Optional[int] = None
    album_id: int = 0
    thumbnail_file_id: Optional[int] = None
    # Extra human-readable hint, e.g. sticker emoji / set name
    extra_hint: str = ""

    def placeholder_text(self) -> str:
        """Text representation stored in chunks / context buffer.

        The archive keeps this original caption separately from generated descriptions.
        """
        caption = (self.text or "").strip()
        if self.kind == "text":
            return caption
        if self.kind == "photo":
            return f"[фото{(': ' + caption) if caption else ''}]"
        if self.kind == "voice":
            return f"[голосовое сообщение{(': ' + caption) if caption else ''}]"
        if self.kind == "video":
            return f"[видео{(': ' + caption) if caption else ''}]"
        if self.kind == "video_note":
            return "[видеосообщение-кружок]"
        if self.kind == "sticker":
            hint = f" {self.extra_hint}" if self.extra_hint else ""
            return f"[стикер{hint}]"
        if self.kind == "animation":
            return f"[гифка{(': ' + caption) if caption else ''}]"
        if self.kind == "audio":
            return f"[аудио{(': ' + caption) if caption else ''}]"
        if self.kind == "document":
            return f"[файл{(': ' + caption) if caption else ''}]"
        return f"[сообщение типа {self.kind}{(': ' + caption) if caption else ''}]"

    def llm_event_line(self) -> str:
        """One-line description injected into the LLM context for this event."""
        from core.db import get_chat_alias

        who = self.sender_name or "Unknown"
        alias = get_chat_alias(self.chat_id) or "неизвестный чат"
        return (
            f"[уведомление] Личка · {alias} ({who}): "
            f"{self.placeholder_text() or '(без текста)'}"
        )


@dataclass(frozen=True, slots=True)
class GroupEvent:
    """One version of an original message. seq is arrival order, not Telegram order."""

    key: ConversationKey
    message_id: str
    author_id: str
    sent: int
    text: str = ""
    version: int = 0
    seq: int = 0
    received: float = 0
    author_kind: str = "user"  # user, self, bot, chat, unknown
    author_name: str = ""
    kind: str = "text"
    file_id: int | None = None
    thumbnail_id: int | None = None
    album_id: str = ""
    parent_id: str = ""
    parent_author: str = ""
    mentions: tuple[str, ...] = ()
    usernames: tuple[str, ...] = ()
    quoted: bool = False
    forwarded: bool = False
    automatic: bool = False
    outgoing: bool = False
    service: str = ""
    audience_version: int = 0
    filename: str = ""
    mime_type: str = ""
    protected_media: bool = False

    @property
    def candidate(self) -> bool:
        """Only a participant's own non-service event can start a turn."""
        return (self.author_kind == "user" and bool(self.author_id) and not self.outgoing
                and not self.service and not self.automatic and bool(self.body))

    @property
    def body(self) -> str:
        """Preserve captions while making unavailable media explicit."""
        return self.text if self.kind == "text" else f"[{self.kind}] {self.text}".strip()

    @property
    def ref(self) -> tuple[str, int]:
        return self.message_id, self.version
