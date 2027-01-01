"""A bounded, versioned view of a single group topic, independent of private history."""
from __future__ import annotations

import asyncio
import hashlib
import json
from collections import Counter
from contextlib import closing
from dataclasses import dataclass, field
from datetime import datetime

from pytdbot import types as td

from config import settings
from core import db
from core.events import GroupEvent
from core.groups import audience, bookmarks, community, inbox, media_worker, plans, roster
from core.groups.attention import awake, mentions_account
from core.groups.focus import Visit
from core.groups.schema import group_label
from core.groups.liquid import CONVERSATION_GAP
from core.groups.normalize import normalize, provisional_key
from core.groups.tokens import count, encoded, shorten
from core.llm.persona import build_acting_prompt, load_prompt
from core.llm.turn_memory import context_budget, with_memory, fit_system_activity
from core.local_time import local_zone
from core.media_context import FAMILY, LIMITS, MAX_AGE_MESSAGES


class ContextOverflow(ValueError):
    """The model cannot see the required sources within its actual budget."""


class ContextChanged(ValueError):
    """An entry or a displayed revision vanished before use."""


@dataclass(frozen=True)
class GroupContext:
    visit: Visit
    through: int
    seen: tuple[GroupEvent, ...]
    labels: dict[str, GroupEvent]
    messages: list[dict]
    new: tuple[GroupEvent, ...]
    media: tuple[GroupEvent, ...]
    grants: tuple[tuple[str, str], ...] = ()

    lookups: list[tuple[str, str]] = field(default_factory=list)
    attempts: list[dict] = field(default_factory=list, compare=False, repr=False)

    described: tuple[GroupEvent, ...] = field(default=(), compare=False, repr=False)
    activity_base: str | None = field(default=None, compare=False, repr=False)

    @property
    def permissions(self):
        return self.grants + tuple(self.lookups)

    def valid(self, conn):
        """Check exact displayed revisions, including their retained parents."""
        return (self.visit.current(conn)
                and (self.visit.anchor_id or not self.visit.initial or community.effective(conn, self.visit.policy)[1])
                and all(audience.permits_original(conn, self.visit.policy, e) for e in self.seen)
                and all(media_worker.still_displayable(conn, self.visit.policy, e) for e in self.described)
                and all(audience.allowed(conn, audience.Audience(self.visit.policy), kind, item)
                        for kind, item in self.permissions))


def speaker(event: GroupEvent) -> str:
    """Stable local label even for two equal or changing display names."""
    if event.author_kind == "self":
        return "Мила"
    raw = (event.key.chat_id, event.author_kind, event.author_id or event.message_id)
    return "u" + hashlib.blake2s(encoded(raw).encode(), digest_size=5).hexdigest()


def _direct(event, me) -> bool:
    return event.candidate and (mentions_account(event, me) or
                                not event.forwarded and event.parent_author == str(me.id))


def _sources(conn, visit, through, me):
    rows = [e for e in inbox.timeline(conn, visit.key, through=through)
            if int(e.message_id) >= visit.policy.first_message and audience.permits_original(conn, visit.policy, e)]
    by_id = {row.message_id: row for row in rows}
    initial = visit.initial
    anchor = by_id.get(visit.anchor_id) if initial else None
    if initial and visit.anchor_id and not anchor:
        raise ContextChanged("invitation")
    pins = {r[0] for r in conn.execute(
        "SELECT message_id FROM group_holds WHERE owner=? AND chat_id=?", (visit.owner, visit.key.chat_id))}
    if initial and anchor:
        fresh = [row for row in rows if row.message_id in pins or row.seq >= anchor.seq]
    elif initial:
        # Self-selected entry: existing lines are context, not a new message or invitation.
        fresh = [row for row in rows if row.seq > visit.entry_seq]
    else:
        fresh = [row for row in rows if row.seq > visit.seen_seq]
    selected = {row.message_id: row for row in [*rows[-25:], *fresh]}
    mandatory = {row.message_id for row in fresh}
    protect = set(mandatory)
    preferred = set()
    if initial and anchor:
        for row in bookmarks.anchors(conn, anchor):
            if row.seq <= through and audience.permits_original(conn, visit.policy, row):
                selected[row.message_id] = row
                preferred.add(row.message_id)
        last = next((e for e in reversed(rows) if e.author_kind == "self" and e.outgoing), None)
        if last:
            selected[last.message_id] = last
    if initial and not anchor and rows:
        protect.add(next((event for event in reversed(rows) if event.candidate and not event.forwarded and not event.quoted),rows[-1]).message_id)
    for event in list(selected.values()):
        current = event
        for _ in range(4):
            if not current.parent_id:
                break
            parent = by_id.get(current.parent_id) or inbox.message(conn, visit.key, current.parent_id)
            if (not parent or parent.seq > through or int(parent.message_id) >= int(current.message_id)
                    or not audience.permits_original(conn, visit.policy, parent)):
                break
            selected[parent.message_id] = parent
            if event in fresh and (event == anchor or _direct(event, me)):
                protect.add(parent.message_id)
            current = parent
    return rows, sorted(selected.values(), key=lambda e: int(e.message_id)), fresh, protect, preferred


def _cards(conn, policy, events, grants):
    result = {}
    for event in events:
        label = speaker(event)
        if label in result or event.author_kind == "self":
            continue
        row = conn.execute("""
            SELECT public_name,role FROM chat_members WHERE chat_id=? AND user_id=? AND member_kind=?
        """, (policy.key.chat_id, event.author_id, event.author_kind)).fetchone()
        result[label] = {"name": shorten((row[0] if row else None) or event.author_name or label, 60),
                         "role": (row[1] if row else event.author_kind)}
        if len(result) <= 6 and event.author_kind == "user":
            result[label].update(audience.card(conn, audience.Audience(policy),
                                               event.author_id, grants=grants))
    return result


def memory_header(conn, policy, ordered, grants):
    """Render the same permitted cards and current plans for a turn and a local preview."""
    profile = conn.execute("""
        SELECT chat_name, name FROM chats JOIN group_profiles USING(chat_id)
        JOIN group_topics USING(chat_id) WHERE chat_id=? AND topic_id=?
    """, policy.key.ids).fetchone()
    if not profile:
        raise ContextChanged("route")
    summaries = plans.brief(conn, policy, grants)
    kind, initiative = community.effective(conn, policy)
    return {"chat_label": group_label(conn, policy.key.chat_id, profile[0]),
            "group": shorten(profile[0] or "", 100), "topic": shorten(profile[1], 70),
            "type": kind, "initiative": initiative,
            "people": _cards(conn, policy, ordered, grants),
            "summaries": summaries}


def _render(visit, rows, selected, new, header, descriptions, length, me):
    indexes = {event.message_id: i for i, event in enumerate(rows)}
    by_id = {e.message_id: f"m{i}" for i, e in enumerate(selected, 1)}
    labels = {label: item for label, item in zip(by_id.values(), selected)}
    visible = {speaker(e) for e in selected}
    cards = {k: v for k, v in header["people"].items() if k in visible}
    messages = [{"role": "user", "content": encoded({**header, "people": cards})}]
    prev = None
    for event in selected:
        item = {"at": datetime.fromtimestamp(event.sent, local_zone()).strftime("%d.%m %H:%M"),
                "ref": by_id[event.message_id], "by": speaker(event),
                "to": by_id.get(event.parent_id, "родитель недоступен") if event.parent_id else "всем",
                "text": shorten(event.body, length)}
        if event.message_id in new:
            item["new"] = True
        if parent := labels.get(item["to"]):
            item["reply_to"] = speaker(parent)
        if mentions_account(event, me):
            item["mentions_me"] = True
        if visit.initial and event.message_id == visit.anchor_id:
            item["invitation"] = True
        if prev is not None and (event.sent-prev.sent > CONVERSATION_GAP or
                indexes.get(event.message_id, -2) != indexes.get(prev.message_id, -2)+1):
            item["gap_before"] = "пропуск"
        if event.forwarded:
            item["forwarded"] = True
        if event.quoted:
            item["quoted"] = True
        if event.kind in FAMILY:
            item["media"] = shorten(descriptions.get(event.ref, "не просмотрено"), min(300, length))
        own = event.author_kind == "self" and event.outgoing and not event.service
        if own:
            # A JSON assistant turn teaches the model to emit another timeline row.
            # Keep its address visible without making it an example of public speech.
            text = item.pop("text")
            messages.append({"role": "user", "content": encoded({**item, "text_follows": True})})
            messages.append({"role": "assistant", "content": text})
        else:
            messages.append({"role": "user", "content": encoded(item)})
        prev = event
    return messages, labels


def _media(events):
    used = Counter()
    for event in reversed(events[-MAX_AGE_MESSAGES:]):
        family = FAMILY.get(event.kind)
        if family and event.file_id and used[family] < LIMITS[family] and not event.forwarded:
            used[family] += 1
            yield event


def build(conn, visit: Visit, through: int, me, *, tools=(), limit=None, descriptions=None,
          memory=None, system=None, entry_note="", activity=None) -> GroupContext:
    """Protect the question, direct parents and the whole new batch before older context."""
    if not visit.current(conn):
        raise ContextChanged("focus")
    rows, selected, fresh, protected, preferred = _sources(conn, visit, through, me)
    priority = sorted(selected, key=lambda e: (e.message_id != visit.anchor_id, not _direct(e, me), -e.seq))
    grants = []
    header = memory_header(conn, visit.policy, priority, grants)
    if visit.initial and entry_note:
        header["entry_note"] = entry_note
    independent_entry = not visit.anchor_id and visit.initial
    if independent_entry:
        if not header['initiative']:
            raise ContextChanged('initiative withdrawn')
        header['entry'] = 'Ты сама открыла группу. Старые реплики дают контекст.'
        if not selected:
            header['entry'] += ' Доступных реплик пока нет; не выдумывай разговор или обращения.'
    if system is None:
        packet={}
        system = build_acting_prompt("groups/dialog", "groups/grounding", target_chat=visit.key.chat_id,
                                     target_topic=visit.key.topic_id, activity_out=packet)
        activity=packet.get("self_activity")
    # The journal is an internal system fact block, never a message from a
    # participant. A personal diary/private conversation stays outside groups.
    from core.action_journal import escape_activity_markers, activity_content
    memory = {}
    base=escape_activity_markers(system)
    if visit.policy.active and activity is not None:
        from core.llm.persona import get_journal_context
        activity=get_journal_context(target_chat=visit.key.chat_id,target_topic=visit.key.topic_id,
                                     conn=conn,include_dialogue=True,grants=grants)
    activity=activity or ""
    reply_tokens=min(1024,settings.MAIN_LLM_MAX_TOKENS)
    base_budget=context_budget(base,tools,reply_tokens)
    base_available=min(base_budget,limit) if limit is not None else base_budget
    system=fit_system_activity(base,activity,count(base)+max(0,base_available))
    def remaining(prompt):
        budget=context_budget(prompt,tools,reply_tokens)
        available=base_available-max(0,count(prompt)-count(base))
        return budget,min(budget,available)
    budget,available=remaining(system)
    memory_cost = count(encoded({"private_memory": memory})) if memory else 0
    length = 1200
    # Own receipts and service rows give context but cannot start another decision.
    fresh = tuple(e for e in fresh if e.candidate)
    if not visit.initial and not fresh:
        # A participant may have withdrawn the only new line during the route lookup.
        # Do not let the previously answered tail trigger another read or generation.
        raise ContextChanged("no new input")
    new = {e.message_id for e in fresh}
    if descriptions is None:
        # A reply can point back to a visible attachment older than the native-media tail.
        parents = {event.parent_id for event in selected if event.parent_id}
        media = {event.seq: event for event in _media(selected)}
        media.update((event.seq, event) for event in selected if event.kind in FAMILY and event.message_id in parents)
        descriptions = media_worker.descriptions(conn, visit.policy, media.values())
    while selected or independent_entry:
        messages, labels = _render(visit, rows, selected, new, header, descriptions or {}, length, me)
        cost = sum(count(m["content"]) + 10 for m in messages)
        if cost <= available and (cost + memory_cost <= budget
                                  or all(e.message_id in protected for e in selected)):
            # Keep the current batch and direct reply chain addressable even on a busy day.
            if memory:
                packet = json.loads(messages[0]["content"])
                room = budget - cost + count(messages[0]["content"])
                messages[0]["content"] = encoded(with_memory(packet, memory, room))
            return GroupContext(visit, through, tuple(selected), labels,
                                [{"role": "system", "content": system}, *messages],
                                fresh, tuple(_media(selected)), tuple(grants),
                                described=tuple(e for e in selected if e.ref in descriptions),activity_base=base)
        if header["summaries"]:
            header["summaries"].pop(0)
        elif len(header["people"]) > 6:
            header["people"].popitem()
        elif victim := min((e for e in selected if e.message_id not in protected),
                           key=lambda e: e.message_id in preferred, default=None):
            selected.remove(victim)
        elif activity_content(system):
            system=fit_system_activity(base,activity_content(system),count(base)+max(0,base_available-cost))
            budget,available=remaining(system)
        elif length > 96:
            length = max(96, length//2)
        else:
            break
    raise ContextOverflow("required sources")


async def _fetch_parents(controller, visit, through):
    """One bounded lookup on entry. Backfilled originals cannot trigger a new turn."""
    with closing(db.get_conn()) as conn, conn:
        if not visit.current(conn) or not visit.initial:
            return
        rows, selected, _, _, _ = _sources(conn, visit, through, controller.bot.me)
        known = {e.message_id for e in [*rows, *selected]}
        missing = list(dict.fromkeys(e.parent_id for e in reversed(selected) if e.parent_id and
                       int(e.parent_id) >= visit.policy.first_message and e.parent_id not in known and
                       not inbox.deleted(conn, visit.key, e.parent_id)))[:8]
        if not missing or not conn.execute("UPDATE group_visits SET fetched=1 WHERE generation=? AND fetched=0",
                                           (visit.generation,)).rowcount:
            return
    try:
        async with asyncio.timeout(4):
            route = await roster.resolve_route(controller.bot.app, visit.key)
            if not route or not visit.current() or not awake():
                return
            result = await controller.bot.app.getMessages(chat_id=int(visit.key.chat_id),
                                                          message_ids=list(map(int, missing)))
    except Exception:
        return
    if not isinstance(result, td.Messages):
        return
    with closing(db.get_conn()) as conn, conn:
        conn.execute("BEGIN IMMEDIATE")
        if not visit.current(conn) or not awake():
            return
        for msg in (result.messages or [])[:8]:
            if (not isinstance(msg, td.Message) or provisional_key(msg) != visit.key or
                    str(msg.id) not in missing or msg.sending_state or msg.scheduling_state or
                    inbox.deleted(conn, visit.key, str(msg.id)) or inbox.message(conn, visit.key, str(msg.id))):
                continue
            event = normalize(visit.key, msg, str(controller.bot.me.id))
            saved = inbox.accept(conn, event)
            if saved:
                # Historical references are outside the positive, monotonic arrival stream.
                conn.execute("UPDATE group_inbox SET seq=(SELECT min(0,min(seq))-1 FROM group_inbox) WHERE seq=?",
                             (saved.seq,))


async def prepare(controller, visit, through, *, tools=()) -> GroupContext:
    """Resolve missing parents once; media reads use only already available local results."""
    if visit.initial and visit.anchor_id:
        await _fetch_parents(controller, visit, through)
    activity={}
    snapshot = {"system": build_acting_prompt("groups/dialog", "groups/grounding", target_chat=visit.key.chat_id,
                                              target_topic=visit.key.topic_id, activity_out=activity),
                "entry_note": controller.dialog.entry_note(visit), "activity":activity.get("self_activity")}
    with closing(db.get_conn()) as conn:
        if callable(tools):
            # Reserve space for all possible labels and one repair hint before choosing media.
            draft = build(conn, visit, through, controller.bot.me, **snapshot)
            tools = [*tools(draft), load_prompt("groups/refresh")]
        return build(conn, visit, through, controller.bot.me, tools=tools, **snapshot)
