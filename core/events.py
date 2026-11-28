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
            f"[уведомление] чат {alias} ({who}): "
            f"{self.placeholder_text() or '(без текста)'}"
        )
