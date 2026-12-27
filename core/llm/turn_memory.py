"""Fit the same daily memories into private and group turns, outside instructions."""

from config import settings
from core.groups.tokens import count, encoded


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

    limit = settings.MAX_CONTEXT_TOKENS - count(system) - count(encoded(tools)) - 512 - 128
    data = with_memory(packet, daily_memory(), limit)
    return [{"role": "system", "content": system},
            {"role": "user", "content": encoded(data)}]


def trim_private_history(messages: list, memory: dict, removable: int, limit: int) -> list:
    """Make room for personal notes without dropping live input or tool results."""
    if not memory:
        return messages

    def cost(message):
        body = message["content"]
        if isinstance(body, list):
            body = "\n".join(part.get("text", "") for part in body if isinstance(part, dict))
        return count(body or "") + 10

    costs = [cost(m) for m in messages]
    free = limit - sum(costs) - 10
    required = count(encoded({"private_memory": memory}))
    start = 0
    while start < removable and free < required:
        free += costs[start]
        start += 1
    packet = with_memory({}, memory, free)
    if not packet:
        return messages[start:]
    return [{"role": "user", "content": encoded(packet)}, *messages[start:]]
