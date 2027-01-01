"""Fit separate diary data and internal activity facts without sacrificing live input."""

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
        def fit(key,value):
            if key!="working_memory":
                return _recent(value,size)
            # Agenda is ordered by urgency, not chronology. Never split a
            # record's content or discard urgent entries in favor of old ones.
            lines=[]
            for line in value.splitlines():
                if len("\n".join(lines+[line,"Есть другие открытые дела."]))>size:
                    break
                lines.append(line)
            return "\n".join(lines+["Есть другие открытые дела."]) if lines else ""
        recent = {key: fit(key,value) for key, value in memory.items()}
        candidate = {**packet, "private_memory": recent}
        if count(encoded(candidate)) <= limit:
            if all(recent.values()):
                best = candidate
            low = size + 1
        else:
            high = size - 1
    return best


def fit_system_activity(base: str, activity: str | None, limit: int) -> str:
    """Fit whole records over a separate base. Never strip arbitrary header text."""
    from core.action_journal import append_activity,escape_activity_markers
    base=escape_activity_markers(base)
    lines=activity.splitlines() if activity else []
    while lines:
        candidate=append_activity(base,'\n'.join(lines))
        if count(candidate)<=limit:
            return candidate
        lines.pop(0)
    return base


def fit_private_activity(base, activity, messages, removable, tools, reply_tokens):
    """Keep the complete protected tail; the system journal uses only spare room."""
    from core.action_journal import escape_activity_markers
    base=escape_activity_markers(base)
    protected=sum(message_cost(m) for m in messages[min(removable,len(messages)):])
    cap=count(base)+max(0,context_budget(base,tools,reply_tokens)-protected)
    return fit_system_activity(base,activity,cap)


def refresh_group_activity(messages: list, base: str | None, *, policy=None, grants=()) -> list:
    """Revalidate previously granted content; an unknown destination sees metadata only."""
    from core.llm.persona import get_journal_context
    from core.action_journal import ACTIVITY_BEGIN,ACTIVITY_HEADER,ACTIVITY_END,escape_activity_markers
    result=list(messages)
    if base is None or not result or result[0].get('role') not in ('system','developer'):
        return result
    system=result[0].get('content')
    base=escape_activity_markers(base)
    prefix=base.rstrip()+('\n\n' if base.strip() else '')+ACTIVITY_BEGIN+'\n'+ACTIVITY_HEADER+'\n'
    if not isinstance(system,str) or not system.startswith(prefix) or not system.endswith('\n'+ACTIVITY_END):
        return result  # no owned/reserved block, or shadow mode
    try:
        if policy is None:
            activity=get_journal_context()
        else:
            activity=get_journal_context(target_chat=policy.key.chat_id,target_topic=policy.key.topic_id,
                include_dialogue=True,allowed_group=set(grants))
    except Exception:
        activity=''
    result[0]={**result[0],'content':fit_system_activity(base,activity,count(system))}
    return result


def notice_messages(system: str, packet: dict, tools: list, *, private=False, activity=None) -> list:
    """Reserve the notification and its permitted actions before fitting daily records."""
    from core.llm.persona import daily_memory

    from core.action_journal import escape_activity_markers
    base=escape_activity_markers(system)
    limit=context_budget(base,tools,512)
    mandatory=count(encoded(packet))+10
    if mandatory>limit:
        raise ContextBudgetExceeded("notification")
    system=fit_system_activity(base,activity,count(base)+limit-mandatory)
    limit=context_budget(system,tools,512)
    data=with_memory(packet,daily_memory() if private else {},limit-10)
    return [{"role": "system", "content": system},
            {"role": "user", "content": encoded(data)}]


def trim_private_history(messages: list, memory: dict, removable: int, limit: int) -> list:
    """Make room for personal notes without dropping live input or tool results."""
    costs = [message_cost(message) for message in messages]
    free = limit - sum(costs)
    requested={}
    if memory: requested['private_memory']=memory
    required = count(encoded(requested)) + 10 if requested else 0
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
