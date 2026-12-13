"""Render time cues for Telegram and Observatory without storing them as speech."""

from datetime import datetime, timezone

from core.local_time import local_zone, now_local
from core.replies import strip_leading_timestamp


def _pause_text(minutes: int) -> str:
    if not 11 <= minutes % 100 <= 14:
        if minutes % 10 == 1:
            return f"Прошла {minutes} минута"
        if 2 <= minutes % 10 <= 4:
            return f"Прошло {minutes} минуты"
    return f"Прошло {minutes} минут"


def build_dialog_history(entries: list[dict], *, local_timestamps: bool = False) -> list[dict]:
    """Build the model's view. Only test-chat rows use naive local times."""
    zone = local_zone()
    messages = []
    previous_time = None
    previous_role = None

    def add_time_cues(current: datetime | None, *, before_reply: bool):
        if previous_time is None or current is None:
            return
        if current.date() > previous_time.date():
            messages.append({"role": "system", "content": "Наступил новый день"})
        if before_reply and previous_role == "user":
            # Use elapsed seconds even across daylight saving transitions.
            seconds = current.timestamp() - previous_time.timestamp()
            if seconds > 600:
                messages.append({"role": "system", "content": _pause_text(int(seconds // 60))})

    for entry in entries:
        content = entry.get("content") or ""
        if entry.get("type") == "summary":
            messages.append({"role": "system", "content": f"[Summary previous conversation:]\n{content}"})
            continue

        role = "assistant" if entry.get("role") == "assistant" else "user"
        if role == "assistant":
            # Older replies may already contain a prefix copied from the prompt.
            content = strip_leading_timestamp(content)
        if not content.strip():
            continue

        try:
            current = datetime.fromisoformat(entry.get("created_at") or "")
            if current.tzinfo is None:
                current = current.replace(tzinfo=zone if local_timestamps else timezone.utc)
            current = current.astimezone(zone)
        except (ValueError, TypeError):
            current = None
        add_time_cues(current, before_reply=role == "assistant")
        if role == "user" and current is not None:
            content = f"[{current:%Y-%m-%d %H:%M:%S}] {content}"
        message = {"role": role, "content": content}
        if "source_chunk_id" in entry:
            message["_chunk_id"] = entry["source_chunk_id"]
        messages.append(message)
        previous_role, previous_time = role, current

    # A pending reply has no stored timestamp yet. On later turns the same
    # boundary is reconstructed above using the actual reply time.
    add_time_cues(now_local(), before_reply=True)
    return messages
