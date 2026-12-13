"""Plain-text replies and cleanup of copied chat metadata."""

import re


_DATE_TIME = r"\d{4}-\d{2}-\d{2}[ T]\d{2}:\d{2}(?::\d{2})?"
_TIMESTAMP = rf"(?:\[{_DATE_TIME}\]|\({_DATE_TIME}\))"
_LEADING_TIMESTAMPS = re.compile(rf"^(?:{_TIMESTAMP}\s*)+")
# Some models mark the next bubble with a timestamp instead of a blank line.
_BUBBLE_BREAK = re.compile(rf"\n\s*\n+|\n(?=\s*{_TIMESTAMP})")


def strip_leading_timestamp(text: str) -> str:
    """Drop copied full date/time prefixes, preserving dates in the body."""
    return _LEADING_TIMESTAMPS.sub("", (text or "").strip())


def split_reply_bubbles(raw: str) -> list[str]:
    """Split on blank lines or line-leading timestamps, keeping other newlines."""
    text = (raw or "").replace("\r\n", "\n").replace("\r", "\n").strip()
    return [cleaned for part in _BUBBLE_BREAK.split(text)
            if (cleaned := strip_leading_timestamp(part))]
