"""One bounded background queue for new, explicitly permitted group attachments.

The job lives on the exact inbox row. There is no private/global media cache, archive
scan, reply or wake-up. A terminal provider claim is persisted *before* external I/O:
after an ambiguous timeout/crash we prefer a missing description to another charge.
"""
from __future__ import annotations

import asyncio
import logging
import time
from contextlib import closing
from dataclasses import dataclass

from pytdbot import types as td

from config import settings
from core import db
from core.events import ConversationKey, GroupEvent
from core.groups import audience, budget, forgetting, inbox, models, roster
from core.groups.attention import awake
from core.groups.normalize import normalize, provisional_key
from core.groups.policy import Policy, policy_for
from core.groups.tokens import shorten
from core.llm.persona import load_prompt
from core.local_time import now_local
from core.media import encode_media_part
from core.media_context import ANALYSIS_TIMEOUT, FAMILY, _get_analyzer
from core.tg_adapter import download_media_file

log = logging.getLogger(__name__)
MAX_PENDING = 64
PER_GROUP = 16
LOAD_TIMEOUT = 30
MAX_ATTEMPTS = 2


def valid_source(conn, policy, event):
    return (policy is not None and policy.active and policy.permits("media") and policy.permits("main")
            and event.seq > 0 and event.candidate and not event.forwarded
            and not event.protected_media and event.kind in FAMILY and bool(event.file_id)
            and int(event.message_id) >= policy.first_message
            and event.received > time.time() - inbox.DEFAULTS.seconds
            and audience.permits_original(conn, policy, event)
            and audience.member(conn, event.key.chat_id, event.author_id)
            and forgetting.permitted(conn, event))


def revoke_stored(conn, chat_id):
    conn.execute("UPDATE group_inbox SET media_state='closed',media_result=NULL "
                 "WHERE chat_id=? AND media_state IS NOT NULL AND media_state!='closed'", (str(chat_id),))


def revoke_chat(chat_id):
    """A Telegram protected-content update atomically withdraws pending and ready copies."""
    with closing(db.get_conn()) as conn, conn:
        revoke_stored(conn, chat_id)


def still_displayable(conn, policy, event):
    return valid_source(conn, policy, event) and bool(conn.execute(
        "SELECT 1 FROM group_inbox WHERE seq=? AND media_policy=? "
        "AND media_state IN ('queued','loading','submitted','done')", (event.seq, policy.version)).fetchone())


def enqueue(conn, policy, event):
    """Called ONLY for live admission or an edit of a recent live source."""
    if not valid_source(conn, policy, event) or not policy.current(conn=conn):
        return False
    occupied, local = conn.execute("""
        SELECT count(*), coalesce(sum(chat_id=?),0) FROM group_inbox
        WHERE media_state IN ('queued','loading')
    """, (event.key.chat_id,)).fetchone()
    if occupied >= MAX_PENDING or local >= PER_GROUP:
        return False
    return bool(conn.execute("""
        UPDATE group_inbox SET media_state='queued', media_policy=?, media_due=?
        WHERE seq=? AND media_state IS NULL
    """, (policy.version, time.time(), event.seq)).rowcount)


def descriptions(conn, policy, events):
    """Immediate read only. The temporary result cannot cross a topic or consent epoch."""
    if not policy.active or not policy.permits("media") or not policy.permits("main") or not policy.current(conn=conn):
        return {}
    values = {}
    for event in events:
        if not valid_source(conn, policy, event):
            continue
        row = conn.execute("""
            SELECT media_state,media_result,media_due FROM group_inbox WHERE seq=? AND media_policy=?
        """, (event.seq, policy.version)).fetchone()
        if row:
            state, value, due = row
            if state == "done" and value:
                values[event.ref] = value
            elif state in ("queued", "loading") or state == "submitted" and due > time.time():
                values[event.ref] = "анализируется в фоне; содержимое пока неизвестно"
    return values


@dataclass(frozen=True)
class Job:
    event: GroupEvent
    policy: Policy
    attempt: int


def _claim():
    now = time.time()
    with closing(db.get_conn()) as conn, conn:
        conn.execute("BEGIN IMMEDIATE")
        row = conn.execute("""
            SELECT seq,chat_id,topic_id,message_id,media_policy,media_attempt FROM group_inbox
            WHERE media_state IN ('queued','loading') AND media_due<=? ORDER BY media_due,seq LIMIT 1
        """, (now,)).fetchone()
        if not row:
            return None
        seq, chat, topic, mid, version, attempt = row
        key = ConversationKey(chat, topic)
        policy = policy_for(key, conn=conn)
        event = inbox.message(conn, key, mid)
        if not policy or policy.version != version or not valid_source(conn, policy, event) or attempt >= MAX_ATTEMPTS:
            conn.execute("UPDATE group_inbox SET media_state='closed' WHERE seq=?", (seq,))
            return False
        # Do not download files for a request the current budget already forbids.
        # The authoritative reservation is made again immediately before the model call.
        if budget.availability(conn, chat, policy.options.limits, "media", now_local().date().isoformat(),
                               now)["reason"]:
            conn.execute("UPDATE group_inbox SET media_state='closed' WHERE seq=?", (seq,))
            return False
        conn.execute("UPDATE group_inbox SET media_state='loading', media_attempt=?, media_due=? WHERE seq=?",
                     (attempt + 1, now + LOAD_TIMEOUT + 10, seq))
        return Job(event, policy, attempt + 1)


def _transition(job, expected, state, *, value=None, delay=0, validate=False):
    """CAS lease: a late old coroutine cannot send or publish after a replacement."""
    with closing(db.get_conn()) as conn, conn:
        conn.execute("BEGIN IMMEDIATE")
        if validate and not (awake() and job.policy.current(conn=conn) and valid_source(conn, job.policy, job.event)):
            return False
        return bool(conn.execute("""
            UPDATE group_inbox SET media_state=?,media_result=?,media_due=?
            WHERE seq=? AND media_attempt=? AND media_state=? AND media_policy=?
        """, (state, value, time.time() + delay, job.event.seq, job.attempt, expected,
              job.policy.version)).rowcount)


def _still(job, state):
    with closing(db.get_conn()) as conn:
        return (awake() and job.policy.current(conn=conn) and valid_source(conn, job.policy, job.event)
                and conn.execute("SELECT 1 FROM group_inbox WHERE seq=? AND media_state=? AND media_attempt=?",
                                 (job.event.seq, state, job.attempt)).fetchone() is not None)


async def _remote_source(controller, job, state):
    client = controller.bot.app
    event = job.event
    route = await roster.resolve_route(client, event.key)
    if not route or route.protected_content or route.key != event.key or not _still(job, state):
        return None
    # Do not trust a stale cached TDLib file handle after restart. Resolve the
    # exact Telegram original; mismatching content/edit/forwarding fails closed.
    msg = await client.getMessage(chat_id=int(event.key.chat_id), message_id=int(event.message_id))
    if (not isinstance(msg, td.Message) or str(msg.id) != event.message_id or
            provisional_key(msg) != event.key or msg.sending_state or msg.scheduling_state):
        return None
    original = normalize(event.key, msg, str(controller.bot.me.id))
    if (original.version > event.version or original.protected_media or original.forwarded or
            original.automatic or original.outgoing or original.service or
            (original.author_id, original.sent, original.kind, original.text, original.file_id,
             original.filename, original.mime_type) !=
            (event.author_id, event.sent, event.kind, event.text, event.file_id, event.filename, event.mime_type)
            or not _still(job, state)):
        return None
    return original


async def _part(controller, job):
    client, event = controller.bot.app, job.event
    original = await _remote_source(controller, job, "loading")
    if not original:
        return None
    # Prefer the static preview for stickers; animated/TGS packaging is not portable.
    thumbnail = event.kind == "sticker" and original.thumbnail_id
    path = await download_media_file(client, thumbnail or event.file_id, settings.MAX_MEDIA_MB)
    if not path or not _still(job, "loading"):
        return None
    return await asyncio.to_thread(encode_media_part, path, "photo" if thumbnail else event.kind,
                                   event.filename or "attachment", document_mime=event.mime_type, group_background=True)


async def step(controller):
    """Process at most one source. Safe to drive deterministically without Telegram."""
    if controller.stopped or not awake():
        return False
    job = _claim()
    if not isinstance(job, Job):
        return job is not None
    submitted = False
    try:
        analyzer = _get_analyzer(job.event.kind)
        if not analyzer or analyzer.provider != "api":
            return True
        try:
            async with asyncio.timeout(LOAD_TIMEOUT):
                part = await _part(controller, job)
                if part and not await _remote_source(controller, job, "loading"):
                    part = None
        except (OSError, TimeoutError):
            part = None
        if not part:
            if job.attempt < MAX_ATTEMPTS:
                _transition(job, "loading", "queued", delay=15, validate=True)
            return True
        if controller.stopped or not _transition(job, "loading", "submitted", delay=ANALYSIS_TIMEOUT + 5, validate=True):
            return True
        submitted = True

        async def request(usage):
            if controller.stopped or not _still(job, "submitted") or _get_analyzer(job.event.kind) != analyzer:
                raise budget.CallDenied("cancelled")
            result = await models.complete(
                [{"role": "system", "content": load_prompt("groups/media")},
                 {"role": "user", "content": [part]}], [], usage, analyzer=analyzer, limit=400)
            value = result.get("content")
            return shorten(value.strip(), 300) if isinstance(value, str) else ""

        value = await budget.call(job.policy, "media", request, timeout=ANALYSIS_TIMEOUT,
                                  queued=max(0, time.time() - job.event.received), model=analyzer.model)
        if value and not controller.stopped:
            _transition(job, "submitted", "done", value=value, validate=True)
    except budget.CallDenied:
        pass
    finally:
        _transition(job, "submitted" if submitted else "loading", "closed")
    return True


async def run(controller):
    """One sequential worker, sharing the controller's cancellation/shutdown lifecycle."""
    while not controller.stopped:
        controller.media_ready.clear()
        try:
            if await step(controller):
                await asyncio.sleep(0)
                continue
        except asyncio.CancelledError:
            raise
        except Exception as exc:
            log.warning("Group media worker skipped an item (%s)", type(exc).__name__)
        try:
            await asyncio.wait_for(controller.media_ready.wait(), timeout=10)
        except TimeoutError:
            pass
