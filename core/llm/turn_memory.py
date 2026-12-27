"""Fit the same daily memories into private and group turns, outside instructions."""

from config import settings
from core.groups.tokens import count, encoded


class ContextBudgetExceeded(ValueError):
    """Mandatory conversational sources cannot fit; never send an oversized request."""


def context_limit() -> int:
    """The application ceiling; a lower explicitly configured model budget still wins."""
    limit = settings.MAX_CONTEXT_TOKENS
    try:
        from Mila_observatory.runtime import runtime_config

        configured = runtime_config.get("pipeline.max_context_tokens")
    except ImportError:
        configured = None
    if isinstance(configured, int) and not isinstance(configured, bool) and configured > 0:
        limit = min(limit, configured)
    return limit


def context_budget(system: str, tools: list, reply_tokens: int) -> int:
    """Space for conversational messages after the instructions, tools and reply."""
    return context_limit() - count(system) - count(encoded(tools)) - reply_tokens - 128


def message_cost(message: dict) -> int:
    body = message.get("content")
    if isinstance(body, list):
        # Native media has its own admission limits; count text, never base64.
        body = "\n".join(part.get("text", "") for part in body if isinstance(part, dict))
    return count(body or "") + 10


def _recent(text: str, size: int) -> str:
    """Keep whole recent records when possible, marking a partial last record."""
    if len(text) <= size:
        return text
    if size < 4:
        return ""
    last = text.rsplit("\n", 1)[-1]
    if len(last) > size - 2:
        return last[:size - 1] + "…"
    return "…\n" + text[-(size - 1):].split("\n", 1)[-1]


def with_memory(packet: dict, memory: dict, limit: int) -> dict:
    """Reserve space for both sources. A short source gives its spare space to the other."""
    if not memory:
        return packet
    full = {**packet, "private_memory": memory}
    if count(encoded(full)) <= limit:
        return full
    # Sizes are in characters only for selecting candidates. Check the actual
    # wire representation, including escaping, against the offline token budget.
    low, high, best = 1, max(map(len, memory.values())), packet
    while low <= high:
        size = (low + high) // 2
        recent = {key: _recent(value, size) for key, value in memory.items()}
        candidate = {**packet, "private_memory": recent}
        if count(encoded(candidate)) <= limit:
            if all(recent.values()):
                best = candidate
            low = size + 1
        else:
            high = size - 1
    return best


def notice_messages(system: str, packet: dict, tools: list) -> list:
    """Reserve the notification and its permitted actions before fitting daily records."""
    from core.llm.persona import daily_memory

    limit = context_budget(system, tools, 512)
    if count(encoded(packet)) + 10 > limit:
        raise ContextBudgetExceeded("notification")
    data = with_memory(packet, daily_memory(), limit - 10)
    return [{"role": "system", "content": system},
            {"role": "user", "content": encoded(data)}]


def trim_private_history(messages: list, memory: dict, removable: int, limit: int) -> list:
    """Make room for personal notes without dropping live input or tool results."""
    costs = [message_cost(message) for message in messages]
    free = limit - sum(costs)
    required = count(encoded({"private_memory": memory})) + 10 if memory else 0
    start = 0
    while start < min(removable, len(messages)) and free < required:
        free += costs[start]
        start += 1
    if free < 0:
        raise ContextBudgetExceeded("required private sources")
    # Keep the protected tail even when journal/diary are empty or too large.
    if not memory:
        return messages[start:]
    packet = with_memory({}, memory, free - 10)
    if not packet:
        return messages[start:]
    return [{"role": "user", "content": encoded(packet)}, *messages[start:]]
