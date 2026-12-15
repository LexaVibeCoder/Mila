"""Construct an audience-limited Decisions request strictly before a single event."""

from __future__ import annotations

from contextlib import closing

from core import db
from core.events import GroupEvent
from core.groups import audience, community, inbox
from core.groups.attention import Signal, mentions_account
from core.groups.tokens import count, encoded, shorten
from core.llm.decision import decide_choice
from core.llm.persona import load_prompt
from core.relationships import incoming_count, relationship_tier
from Mila_observatory.runtime import runtime_config

CRITERIA = {
    "ignore": "Пропустить без уведомления",
    "look": "Временно сохранить связь разговора без уведомления",
    "reply": "Показать Миле уведомление",
}
INPUT_LIMIT = 1200
CONVERSATION_GAP = 600


def ongoing(event, history):
    """Friendship alone does not turn a first announcement into an ongoing exchange."""
    return any((r.candidate or r.author_kind == "self" and r.outgoing and not r.service)
               and 0 <= event.sent-r.sent <= CONVERSATION_GAP for r in history)


def _relationships(policy, aliases: dict[str, str], me: str) -> tuple[dict, bool]:
    with closing(db.get_conn()) as conn:
        kind, initiative = community.effective(conn, policy)
        result = {"group": kind}
        for uid, alias in aliases.items():
            if uid == me:
                continue
            row = conn.execute("""
                SELECT sentiment, relationship_type FROM users WHERE user_id=? AND actor_kind='user'
            """, (uid,)).fetchone()
            messages = incoming_count(conn, uid) if row else 0
            if row and (messages or row[0] or row[1] not in ("auto", None)):
                result[alias] = relationship_tier(row[0] or 0, row[1], messages).key
            else:
                result[alias] = "unknown"
        return result, initiative


def build_state(conn, signal: Signal, me, *, anchors: tuple[GroupEvent, ...] = (),
                limit: int = INPUT_LIMIT, history_size: int = 5, album: tuple[GroupEvent, ...] = ()) -> dict:
    """Build only from current, earlier rows. Never include a profile or a Telegram label."""
    event = signal.event
    if not audience.permits_original(conn, signal.policy, event):
        raise ValueError("Stale group event")
    if any(part.key != event.key or part.author_id != event.author_id or part.album_id != event.album_id
           or part.seq > event.seq or not audience.permits_original(conn, signal.policy, part) for part in album):
        raise ValueError("Invalid album")
    first = album[0] if album else event
    history = inbox.timeline(conn, event.key, through=first.seq - 1, before_id=first.message_id,
                             limit=min(5, max(0, history_size)))
    history = [e for e in history if audience.permits_original(conn, signal.policy, e)]
    seen = {e.message_id for e in (*history, *album)}
    parent = inbox.message(conn, event.key, event.parent_id) if event.parent_id else None
    extras = []
    for row in (parent, *anchors):
        if (row and row.key == event.key and row.message_id not in seen and row.seq < event.seq
                and int(row.message_id) < int(event.message_id) and audience.permits_original(conn, signal.policy, row)):
            extras.append(row)
            seen.add(row.message_id)
            if len(extras) == 2:
                break
    own = str(me.id)
    aliases = {own: "Мила"}

    def label(uid):
        if not uid:
            return "?"
        return aliases.setdefault(uid, f"p{len(aliases)}")

    def line(row):
        result = {"sender": label(row.author_id), "text": shorten(row.body, 800)}
        if row.parent_id:
            result["reply_to"] = label(row.parent_author)
        if row.quoted:
            result["quoted"] = True
        if row.forwarded:
            result["forwarded"] = True
        if row != event:
            result["ago_s"] = max(0, event.sent - row.sent)
        if mentions_account(row, me):
            result["mentions"] = ["Мила"]
        return result

    state = {"identity": load_prompt("groups/interests").strip(),
             "initiative": ongoing(first, history), "event": line(event),
             "history": [line(e) for e in history]}
    if len(album) > 1:
        state["event"]["text"] = shorten(" ".join(part.body for part in album), 1000)
    if extras:
        state["anchors"] = [line(e) for e in extras]
    state["relationships"], permitted = _relationships(signal.policy, aliases, own)
    state["initiative"] = permitted and state["initiative"]
    # First shorten the longest text, then drop the farthest context.
    while count(encoded(state)) > limit:
        parts = [*state["history"], *state.get("anchors", []), state["event"]]
        longest = max(parts, key=lambda x: len(x["text"]))
        size = len(longest["text"])
        if size > 80:
            longest["text"] = shorten(longest["text"], max(80, size * 2 // 3))
        elif state["history"]:
            state["history"].pop(0)
        elif state.get("anchors"):
            state["anchors"].pop()
        else:
            raise ValueError("Decision input exceeds limit")
    return state


async def decide(client, signal: Signal, state: dict, *, usage=None) -> str:
    """The group model overrides only the Decisions model ID, never its credentials."""
    if not signal.policy.current() or not signal.policy.permits("liquid"):
        raise PermissionError("Decision access revoked")
    config = runtime_config.get_model_section("decision_llm")
    config["model"] = signal.policy.decision_model
    return await decide_choice(client, config, state, "action", load_prompt("groups/attention"),
                               CRITERIA, usage=usage)
