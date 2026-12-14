"""Offline context budgeting. Never download a tokenizer during group admission."""

import json
import re

from tiktoken import registry


def encoded(data) -> str:
    """Serialize untrusted fields as values rather than instruction fragments."""
    return json.dumps(data, ensure_ascii=False, separators=(",", ":"), allow_nan=False)


def count(text: str) -> int:
    """Prefer a loaded vocabulary, otherwise use a byte upper bound for byte BPE."""
    encoding = registry.ENCODINGS.get("cl100k_base")
    return len(encoding.encode_ordinary(text)) if encoding else len(text.encode("utf-8"))


def shorten(text: str, length: int) -> str:
    """Keep both ends and a negative clause when truncating a long message."""
    if len(text) <= length:
        return text
    gap = " […] "
    left, right = max(1, length // 3), max(1, length - length // 3 - len(gap))
    negative = re.search(r"(?i)\b(не|нет|никогда|отмена|нельзя|no|not|never)\b", text[left:-right])
    if negative and length >= 60:
        start = left + negative.start()
        clause = text[start:start + length // 3]
        right -= len(clause) + len(gap)
        return text[:left] + gap + clause + gap + text[-right:]
    return text[:left] + gap + text[-right:]
