"""Consolidate a closed, witnessed visit from its canonical message receipts.

One bounded background request per substantive visit (not per model turn).
Jobs contain no conversations. The SQLite originals remain authoritative.
Groups reuse group_agenda and its evidence/permission checks.
"""
from __future__ import annotations

import asyncio
import hashlib
import json
import logging
import time
from contextlib import closing
from datetime import datetime, date
from dataclasses import dataclass

from pydantic import BaseModel, ConfigDict, Field
from typing import Literal

from core import db
from core.events import ConversationKey
from core.groups import audience
from core.groups.policy import policy_for
from core.groups.tokens import encoded, count
from core.local_time import local_zone
from core.memory import originals, source_trace

MAX_ROWS = 96
MAX_INPUT = 6000
MAX_OUTPUT = 900
MAX_ITEMS = 12
MAX_FAILURES = 3
PAUSE = 15
LOG = logging.getLogger(__name__)


def install(conn):
    # No historical backfill: triggers capture *future* closed visits, including
    # boundaries committed by sleep, idle or group presence directly in SQL.
    conn.execute("""CREATE TABLE IF NOT EXISTS session_memory_jobs(
        generation INTEGER PRIMARY KEY,
        chat_id TEXT NOT NULL REFERENCES chats(chat_id) ON DELETE CASCADE,
        topic_id TEXT, started TEXT NOT NULL, ended TEXT NOT NULL,
        digest TEXT, retry_at REAL NOT NULL DEFAULT 0, failures INTEGER NOT NULL DEFAULT 0)""")
    from core.groups.schema import add_columns
    add_columns(conn,"session_memory_jobs",attempt_digest="TEXT",failed_digest="TEXT",covered="TEXT DEFAULT '[]'")
    conn.execute("""CREATE TABLE IF NOT EXISTS private_working_items(
        id TEXT PRIMARY KEY, chat_id TEXT NOT NULL REFERENCES chats(chat_id) ON DELETE CASCADE,
        generation INTEGER NOT NULL, body TEXT NOT NULL, due TEXT,
        updated TEXT NOT NULL, status TEXT NOT NULL)""")
    conn.execute("CREATE INDEX IF NOT EXISTS idx_private_working_open ON private_working_items(chat_id,status,updated)")
    conn.execute("""CREATE TABLE IF NOT EXISTS private_session_summaries(
        generation INTEGER PRIMARY KEY REFERENCES session_memory_jobs(generation) ON DELETE CASCADE,
        chat_id TEXT NOT NULL REFERENCES chats(chat_id) ON DELETE CASCADE, body TEXT NOT NULL)""")
    conn.execute("""CREATE TABLE IF NOT EXISTS group_session_summaries(
        generation INTEGER PRIMARY KEY REFERENCES session_memory_jobs(generation) ON DELETE CASCADE,
        item_id TEXT NOT NULL REFERENCES group_items(id) ON DELETE CASCADE)""")
    conn.execute("""CREATE TRIGGER IF NOT EXISTS close_private_memory_visit
        AFTER INSERT ON action_journal
        WHEN NEW.kind IN ('state','wake') AND NEW.prev_state='dialog'
        AND NEW.prev_topic_id IS NULL AND NEW.prev_chat_id IS NOT NULL
        AND json_valid(NEW.meta) AND json_type(NEW.meta,'$.prev_generation')='integer'
        AND json_type(NEW.meta,'$.prev_started')='text'
        AND EXISTS(SELECT 1 FROM chats WHERE chat_id=NEW.prev_chat_id AND chat_kind='private')
        BEGIN INSERT OR IGNORE INTO session_memory_jobs(generation,chat_id,started,ended)
        VALUES(json_extract(NEW.meta,'$.prev_generation'),NEW.prev_chat_id,
        json_extract(NEW.meta,'$.prev_started'),NEW.created_at); END""")
    if conn.execute("SELECT 1 FROM sqlite_master WHERE name='group_visits'").fetchone():
        conn.execute("""CREATE TRIGGER IF NOT EXISTS close_group_memory_visit
            AFTER UPDATE OF ended ON group_visits WHEN OLD.ended IS NULL AND NEW.ended IS NOT NULL
            AND EXISTS(SELECT 1 FROM chats WHERE chat_id=NEW.chat_id)
            BEGIN INSERT OR IGNORE INTO session_memory_jobs(generation,chat_id,topic_id,started,ended)
            VALUES(NEW.generation,NEW.chat_id,NEW.topic_id,
                strftime('%Y-%m-%dT%H:%M:%f+00:00',NEW.started,'unixepoch'),
                strftime('%Y-%m-%dT%H:%M:%f+00:00',NEW.ended,'unixepoch')); END""")


def _private_allowed(conn, chat):
    from core.action_journal import _place
    return bool(_place(conn, chat, None))


def _group_policy(conn, chat, topic):
    policy = policy_for(ConversationKey(chat, topic), conn=conn)
    return policy if policy and policy.active and policy.permits("main") else None


@dataclass(frozen=True)
class Source:
    cid: str
    mid: str
    revision: int
    own: bool
    author: str
    text: str
    sent: str


@dataclass(frozen=True)
class Snapshot:
    generation: int
    chat: str
    topic: str | None
    ended: str
    rows: tuple[Source, ...]
    partial: bool
    pending: bool
    digest: str
    covered: tuple[tuple[str,int], ...]


def _snapshot(conn, job):
    chat, topic, gen = job["chat_id"], job["topic_id"], job["generation"]
    policy = _group_policy(conn, chat, topic) if topic is not None else None
    if topic is not None and not policy or topic is None and not _private_allowed(conn,chat):
        return None
    # No time-based guesses about whether a particular message was actually seen.
    # Only the exact read receipt, or own confirmed delivery in this generation.
    rows = conn.execute("""SELECT kind,message_id,meta FROM action_journal
        WHERE activity_generation=? AND chat_id=? AND topic_id IS ?
        AND kind IN ('read','send_message','send_attempt')
        ORDER BY id LIMIT ?""",(gen,chat,topic,MAX_ROWS*3+1)).fetchall()
    partial = len(rows)>MAX_ROWS*3
    pending = False
    wanted = {}
    for r in rows[:MAX_ROWS*3]:
        try:
            meta = json.loads(r["meta"] or "{}")
        except (ValueError,TypeError):
            partial=True
            continue
        if meta.get("speech")=="note": # one-shot is not a visit, even to same chat
            continue
        if r["kind"]=="send_attempt":
            pending |= meta.get("status") in ("pending","unknown")
        elif r["kind"]=="read" and meta.get("read_exact") is not True:
            partial=True
        elif r["message_id"]:
            wanted[r["message_id"]]=r["kind"]=="send_message"
    if policy:
        for r in conn.execute("""SELECT status,confirmed_id,via,activity_revoked FROM group_sends
            WHERE coalesce(activity_generation,generation)=? AND chat_id=? AND topic_id=?
            ORDER BY created LIMIT ?""",(gen,chat,topic,MAX_ROWS+1)):
            if r["via"]=="send_message_brush_off": continue
            if r["status"]=="confirmed" and r["confirmed_id"] and not r["activity_revoked"]:
                wanted[r["confirmed_id"]]=True
            elif r["status"] not in ("failed","confirmed"):
                pending=True
            elif r["activity_revoked"]:
                partial=True
    result=[]
    if len(wanted)>MAX_ROWS:
        partial=True
    # Canonically captured incoming rows during the visit that lack an exact
    # read witness are not safe to treat as a complete one-message exchange.
    if topic is None:
        unseen=conn.execute("""SELECT a.telegram_message_id FROM private_chunks c JOIN message_archive a USING(chunk_id)
            WHERE c.chat_id=? AND a.role='user' AND a.telegram_message_id IS NOT NULL
            AND julianday(c.time_start)>=julianday(?) AND julianday(c.time_start)<=julianday(?)
            LIMIT ?""",(chat,job["started"],job["ended"],MAX_ROWS+1))
        if any(r[0] not in wanted for r in unseen):
            partial=True
    else:
        unseen=conn.execute("""SELECT message_id FROM group_message_meta
            WHERE chat_id=? AND topic_id=? AND generation=? AND outgoing=0 LIMIT ?""",
            (chat,topic,gen,MAX_ROWS+1))
        if any(r[0] not in wanted for r in unseen):
            partial=True
    for mid,own in sorted(wanted.items(),key=lambda item:int(item[0]) if item[0].isdigit() else 0)[-MAX_ROWS:]:
        if policy:
            r=conn.execute("""SELECT m.chunk_id,m.version AS revision,m.author_id AS author,
                m.sent,m.outgoing AS own,c.content,c.kind,m.forwarded,m.quoted,m.automatic,m.service
                FROM group_message_meta m JOIN chunks c USING(chunk_id)
                WHERE m.chat_id=? AND m.topic_id=? AND m.message_id=?""",(chat,topic,mid)).fetchone()
            if not r or not audience.allowed(conn,audience.Audience(policy),"message",r["chunk_id"]):
                partial=True
                continue
            if r["forwarded"] or r["quoted"] or r["automatic"] or r["service"]:
                partial=True
                continue
            sent=datetime.fromtimestamp(r["sent"],local_zone()).isoformat()
        else:
            r=conn.execute("""SELECT c.chunk_id,coalesce(s.revision,0) AS revision,
                c.user_id AS author,c.time_start AS sent,(a.role='assistant') AS own,c.content,c.kind
                FROM private_chunks c JOIN message_archive a USING(chunk_id)
                LEFT JOIN private_original_state s USING(chunk_id)
                WHERE c.chat_id=? AND a.telegram_message_id=? AND a.role IN ('user','assistant')
                AND coalesce(s.deleted,0)=0""",(chat,mid)).fetchone()
            if not r:
                partial=True
                continue
            from core.action_journal import _parse_utc
            dt=_parse_utc(r["sent"])
            if not dt:
                partial=True
                continue
            sent=dt.astimezone(local_zone()).isoformat()
        if bool(r["own"])!=own or r["kind"]!="text" or not r["content"] or not r["author"]:
            partial=True
            continue
        if len(r["content"])>2400:
            partial=True # never claim a truncated original was entirely represented
            continue
        result.append(Source(r["chunk_id"],str(mid),r["revision"],own,r["author"],r["content"],sent))
    while sum(count(row.text) for row in result)>MAX_INPUT and result:
        result.pop(0)
        partial=True
    # Late confirmations get a grace interval. After that, unknown deliveries
    # never prevent confirmed evidence from being consolidated indefinitely.
    from core.action_journal import _parse_utc
    ended=_parse_utc(job["ended"])
    if pending and ended and time.time()-ended.timestamp()>120:
        pending=False
        partial=True
    digest=hashlib.sha256(encoded([[(r.cid,r.revision,r.own,r.text) for r in result],partial,pending,sorted(wanted.items())]).encode()).hexdigest()
    try:
        covered=tuple(tuple(r) for r in json.loads(job["covered"] or "[]"))
    except (ValueError,TypeError):
        covered=()
    return Snapshot(gen,chat,topic,job["ended"],tuple(result),partial,pending,digest,covered)


def _private_refs(conn,item):
    refs=conn.execute("SELECT chunk_id,revision FROM private_original_refs WHERE kind='working_item' AND item_id=?",(item["id"],)).fetchall()
    return refs if refs and all(originals.source_revision(conn,item["chat_id"],r["chunk_id"])==r["revision"] for r in refs) else []


def private_items(conn, *, chat=None):
    if not conn.execute("SELECT 1 FROM sqlite_master WHERE name='private_working_items'").fetchone():
        return []
    result=[]
    for r in conn.execute("""SELECT * FROM private_working_items
        WHERE status='open' AND (? IS NULL OR chat_id=?) ORDER BY coalesce(due,'9999'),updated DESC LIMIT 200""",(chat,chat)):
        if not _private_allowed(conn,r["chat_id"]) or not _private_refs(conn,r):
            continue
        result.append(dict(r))
    return result


def _prior(conn,snapshot):
    if snapshot.topic is None:
        return {f"p{i}":r for i,r in enumerate(private_items(conn,chat=snapshot.chat)[:MAX_ITEMS],1)}
    from core.groups.plans import current
    policy=_group_policy(conn,snapshot.chat,snapshot.topic)
    if not policy:
        return {}
    result={}
    for r in current(conn,policy,limit=MAX_ITEMS):
        if r["own"] and r["kind"]=="plan":
            r={**r,"id":r["item_id"],"updated":datetime.fromtimestamp(r["sent"],local_zone()).isoformat()}
            result[f"p{len(result)+1}"]=r
    return result


class Change(BaseModel):
    model_config=ConfigDict(extra="forbid",strict=True)
    action:Literal["add","update","complete","cancel"]
    item:str|None=None
    text:str=Field(max_length=220)
    due:str|None=None
    evidence:list[str]=Field(min_length=1,max_length=8)


class Extraction(BaseModel):
    model_config=ConfigDict(extra="forbid",strict=True)
    changes:list[Change]=Field(max_length=8)
    summary:str|None=Field(default=None,max_length=360)
    summary_evidence:list[str]=Field(default_factory=list,max_length=MAX_ROWS)


def _packet(snapshot,prior):
    # Only local labels may be returned. Count the whole serialized request,
    # including instructions, old active items, dates, roles and escaping.
    from core.llm.persona import load_prompt
    covered=set(snapshot.covered)
    packet={"messages":[{"id":f"m{i}","speaker":"Мила" if r.own else "участник",
                         "date":r.sent,"text":r.text,"new":(r.cid,r.revision) not in covered}
                        for i,r in enumerate(snapshot.rows,1)],
            "partial":snapshot.partial,
            "open":[{"id":key,"text":r["body"],"due":r["due"]} for key,r in prior.items()]}
    fixed=count(load_prompt("memory/session_memory"))+128
    while fixed+count(encoded(packet))>MAX_INPUT:
        if packet["messages"]:
            packet["messages"].pop(0)
            packet["partial"]=True
        elif packet["open"]:
            packet["open"].pop()
        else:
            raise ValueError("fixed extraction context exceeds budget")
    return packet


def _newer_applied(conn,snapshot):
    return bool(conn.execute("""SELECT 1 FROM session_memory_jobs WHERE chat_id=? AND topic_id IS ?
        AND generation>? AND digest IS NOT NULL LIMIT 1""",(snapshot.chat,snapshot.topic,snapshot.generation)).fetchone())


def _older_waiting(conn,snapshot):
    return bool(conn.execute("""SELECT 1 FROM session_memory_jobs WHERE chat_id=? AND topic_id IS ?
        AND generation<? AND digest IS NULL AND failed_digest IS NULL LIMIT 1""",
        (snapshot.chat,snapshot.topic,snapshot.generation)).fetchone())


def _valid_prior(conn,snapshot,prior):
    if _newer_applied(conn,snapshot):
        return not prior
    return prior==_prior(conn,snapshot)


async def extract(snapshot,prior):
    from core.llm.persona import load_prompt
    prompt=load_prompt("memory/session_memory")
    data=_packet(snapshot,prior)
    if snapshot.topic is None:
        from Mila_observatory.llm_manager import llm_manager
        client=llm_manager.get_main_client()
        with closing(db.get_conn()) as conn:
            job=conn.execute("SELECT * FROM session_memory_jobs WHERE generation=?",(snapshot.generation,)).fetchone()
            if not job or _snapshot(conn,job)!=snapshot or not _valid_prior(conn,snapshot,prior):
                raise ValueError("private source changed")
        answer=await client.generate(messages=[{"role":"user","content":encoded(data)}],
            system_prompt=prompt,max_tokens=MAX_OUTPUT,temperature=0,max_retries=1)
        if answer.get("tool_calls") or answer.get("finish_reason")=="length":
            raise ValueError("invalid extraction")
        text=answer["thoughts"]
    else:
        from core.groups import budget,models
        with closing(db.get_conn()) as conn:
            policy=_group_policy(conn,snapshot.chat,snapshot.topic)
        if not policy:
            raise ValueError("group grant withdrawn")
        async def call(usage):
            with closing(db.get_conn()) as conn:
                job=conn.execute("SELECT * FROM session_memory_jobs WHERE generation=?",(snapshot.generation,)).fetchone()
                if not job or _snapshot(conn,job)!=snapshot or not _valid_prior(conn,snapshot,prior):
                    raise budget.CallDenied("cancelled")
            ans=await models.complete([{"role":"system","content":prompt},{"role":"user","content":encoded(data)}],
                [],usage,limit=MAX_OUTPUT,structured=True)
            if ans.get("tool_calls") or ans.get("finish_reason")=="length":
                raise ValueError("invalid extraction")
            return ans["content"]
        text=await budget.call(policy,"main",call,interactive=False,timeout=45)
    return Extraction.model_validate_json(text)


def _changes(snapshot,prior,result):
    packet=_packet(snapshot,prior)
    visible={m["id"] for m in packet["messages"]}
    visible_items={m["id"] for m in packet["open"]}
    labels={f"m{i}":r for i,r in enumerate(snapshot.rows,1) if f"m{i}" in visible}
    seen=set()
    covered=set(snapshot.covered)
    for change in result.changes:
        if not all(x in labels for x in change.evidence):
            raise ValueError("invalid evidence")
        refs=[labels[x] for x in change.evidence]
        if all((r.cid,r.revision) in covered for r in refs):
            continue  # replay only contributes previously unseen source revisions
        # Only Mila's actual delivered statement can create/update/close her
        # own obligation. A quoted proposal, unconfirmed send or other's
        # instruction is not a promise.
        if not all(r.own for r in refs):
            raise ValueError("non-own obligation")
        if change.action=="add":
            if change.item is not None or not change.text.strip():
                raise ValueError("invalid new item")
        elif not change.item or change.item not in visible_items or change.item in seen:
            raise ValueError("invalid item")
        if change.item:
            seen.add(change.item)
        if change.due:
            from datetime import timedelta
            due=date.fromisoformat(change.due)
            local_day=datetime.fromisoformat(refs[0].sent).date()
            text=" ".join(r.text for r in refs).casefold()
            if ("завтра" in text and "послезавтра" not in text and due!=local_day+timedelta(days=1)
                    or "сегодня" in text and due!=local_day):
                raise ValueError("unanchored date")
            if due.isoformat()!=change.due or due==date.max:
                raise ValueError("invalid date")
        if not change.text.strip() and change.action in ("add","update"):
            raise ValueError("empty item")
        # Never pass delimiter, multiline or arbitrary tool arguments into
        # the trusted context framing.
        if any(c in change.text for c in "<>\r\n") or _sensitive(change.text):
            raise ValueError("unsafe item")
        if change.action in ("add","update"):
            import re
            if re.search(r"(?i)\bне\s+(?:обещаю|обещала|смогу|буду)\b"," ".join(r.text for r in refs)):
                continue  # explicit refusal is not an open obligation
        yield change,refs


def _private_apply(conn,snapshot,prior,change,refs):
    old=prior.get(change.item)
    if old:
        # A late retry of an old session cannot overwrite a newer transition.
        if old["updated"]>snapshot.ended:
            return
        stored=conn.execute("SELECT * FROM private_working_items WHERE id=?",(old["id"],)).fetchone()
        if not stored or dict(stored)!=old or not _private_refs(conn,stored):
            raise ValueError("changed item")
        status={"complete":"completed","cancel":"cancelled"}.get(change.action,"open")
        conn.execute("UPDATE private_working_items SET body=?,due=?,updated=?,status=? WHERE id=?",
                     (change.text.strip() if change.action=="update" else old["body"],
                      change.due if change.action=="update" else old["due"],snapshot.ended,status,old["id"]))
        mid=old["id"]
    else:
        same=conn.execute("""SELECT * FROM private_working_items WHERE chat_id=? AND status='open'
            AND body=? AND due IS ? ORDER BY updated DESC LIMIT 1""",(snapshot.chat,change.text.strip(),change.due)).fetchone()
        if same and _private_refs(conn,same):
            return  # same active promise; do not make independent confirmations mutually dependent
        mid=hashlib.sha256(encoded(["private",snapshot.chat,[r.cid for r in refs],change.text.strip()]).encode()).hexdigest()
        conn.execute("INSERT OR IGNORE INTO private_working_items VALUES(?,?,?,?,?,?,'open')",
                     (mid,snapshot.chat,snapshot.generation,change.text.strip(),change.due,snapshot.ended))
    originals.link_sources(conn,"working_item",mid,snapshot.chat,{r.cid:r.revision for r in refs})


def _group_apply(conn,snapshot,prior,change,refs):
    policy=_group_policy(conn,snapshot.chat,snapshot.topic)
    if not policy:
        raise ValueError("group grant withdrawn")
    old=prior.get(change.item)
    if old and old["sent"]>datetime.fromisoformat(snapshot.ended).timestamp():
        return
    if old and not audience.allowed(conn,audience.Audience(policy),"plan",old["id"]):
        raise ValueError("changed item")
    # Group plans share the existing agenda, with exact topic proofs.
    mid="working."+hashlib.sha256(encoded([snapshot.chat,snapshot.topic,
          [r.mid for r in refs],change.action,change.text.strip(),old["id"] if old else ""]).encode()).hexdigest()
    if conn.execute("SELECT 1 FROM group_items WHERE id=?",(mid,)).fetchone():
        return
    body=(change.text.strip()+(" · "+change.due if change.due else "")) if change.action in ("add","update") else old["body"]
    due=change.due if change.action in ("add","update") else old["due"]
    if not old and conn.execute("""SELECT 1 FROM group_agenda a JOIN group_items i ON i.id=a.item_id
        JOIN memory_evidence e ON e.item_id=i.id AND e.item_kind=i.kind
        WHERE a.chat_id=? AND a.topic_id=? AND a.own=1 AND i.body=? AND e.message_id=?
        AND e.source_version=? AND e.revoked=0""",(snapshot.chat,snapshot.topic,body,refs[0].mid,refs[0].revision)).fetchone():
        return
    status={"complete":"completed","cancel":"cancelled"}.get(change.action,"open")
    if old:
        conn.execute("UPDATE group_items SET status=? WHERE id=?",(status if status!="open" else "superseded",old["id"]))
    conn.execute("""INSERT INTO group_items(id,kind,subject,version,body,created,valid_until,status,replaces)
        VALUES(?,'plan','',1,?,?,NULL,?,?)""",
        (mid,body,time.time(),status,old["id"] if old else None))
    conn.execute("INSERT INTO group_agenda VALUES(?,?,?,?,?,?,?,?)",(mid,snapshot.chat,snapshot.topic,
        refs[0].author,1,change.action,int(datetime.fromisoformat(refs[0].sent).timestamp()),due))
    proof_refs=[(r.mid,r.revision) for r in refs]
    if old:
        # Updating an existing statement must not detach its earlier evidence.
        previous=conn.execute("""SELECT message_id,source_version FROM memory_evidence
            WHERE item_id=? AND item_kind='plan' AND chat_id=? AND topic_id=? AND revoked=0""",
            (old["id"],snapshot.chat,snapshot.topic)).fetchall()
        proof_refs.extend((r[0],r[1]) for r in previous)
    audience.prove(conn,"plan",mid,1,policy.key,proof_refs,scope="topic")
    # Preserve the existing narrow participant continuation contract for an
    # explicit reply by Mila. A generic message to the room grants no DM access.
    if not old and change.action=="add":
        reply=audience.source(conn,policy.key,refs[0].mid,refs[0].revision)
        if reply and reply["parent_id"]:
            addressed=conn.execute("""SELECT author_id,version FROM group_message_meta
                WHERE chat_id=? AND topic_id=? AND message_id=? AND author_kind='user'
                AND NOT (outgoing OR quoted OR forwarded OR automatic)""",
                (*policy.key.ids,reply["parent_id"])).fetchone()
            if addressed and audience.source(conn,policy.key,reply["parent_id"],addressed["version"]):
                audience.prove(conn,"plan",mid,1,policy.key,[*proof_refs,(reply["parent_id"],addressed["version"])],
                               scope="participants",participants=[addressed["author_id"]])



def _safe_line(text):
    """Treat the model's output and exact quotes as untrusted display data."""
    import unicodedata
    text=" ".join("".join(c if not unicodedata.category(c).startswith("C") else " " for c in text).split())
    return text.replace("&","&amp;").replace("<","&lt;").replace(">","&gt;").replace("|","¦")


def _sensitive(text):
    import re
    # This is defense in depth, not a classifier or a proof that text is safe.
    return bool(re.search(r"(?i)sk-[a-z0-9_-]{10,}|(?:bearer|basic)\s+[a-z0-9._~+/-]+=*|"
                          r"(?:пароль|password|api[_ -]?key|access[_ -]?token)\s*[:=]",text))


def _summary(snapshot,result,prior):
    if not any(r.own for r in snapshot.rows):
        return ""
    single=len(snapshot.rows)==1 and snapshot.rows[0].own and not snapshot.partial
    if single and _sensitive(snapshot.rows[0].text):
        return ""
    if single and len(snapshot.rows[0].text)<=160:
        return 'Написала: «'+_safe_line(snapshot.rows[0].text)+'». В этой сессии ответа не было.'
    labels={m["id"] for m in _packet(snapshot,prior)["messages"]}
    if not result.summary or not result.summary_evidence:
        return ""  # the verified technical journal is always the fallback
    if not set(result.summary_evidence)<=labels:
        return ""
    if _sensitive(result.summary):
        return ""
    text=_safe_line(result.summary)
    if not text:
        return ""
    if not text.endswith((".","!","?")):
        text+="."
    if single:
        # The model is told not to summarize the response status; tolerate
        # a model already stating this fact, without writing it twice.
        import re
        if not re.search(r"(?i)ответа? (?:не было|не (?:получила|дождалась))|не (?:получила|дождалась) ответа|"
                         r"не ответил[аи]?|ответ не приш[её]л|без ответа|ответа нет",text):
            text+=" В этой сессии ответа не было."
    return text


def _publish_summary(conn,snapshot,body):
    gen=snapshot.generation
    if snapshot.topic is None:
        conn.execute("DELETE FROM private_original_refs WHERE kind='session_summary' AND item_id=?",(str(gen),))
        conn.execute("DELETE FROM private_session_summaries WHERE generation=?",(gen,))
        if body:
            conn.execute("INSERT INTO private_session_summaries VALUES(?,?,?)",(gen,snapshot.chat,body))
            originals.link_sources(conn,"session_summary",str(gen),snapshot.chat,{r.cid:r.revision for r in snapshot.rows})
    else:
        from core.groups.invalidation import drop_item
        old=conn.execute("SELECT item_id FROM group_session_summaries WHERE generation=?",(gen,)).fetchone()
        if old:
            drop_item(conn,"session_summary",old[0])
        if body:
            policy=_group_policy(conn,snapshot.chat,snapshot.topic)
            if not policy:
                raise ValueError("group grant withdrawn")
            item_id=f"session.{gen}.{snapshot.digest[:24]}"
            conn.execute("""INSERT INTO group_items(id,kind,version,body,created,status)
                VALUES(?,'session_summary',1,?,?,'current')""",(item_id,body,time.time()))
            conn.execute("INSERT INTO group_session_summaries VALUES(?,?)",(gen,item_id))
            audience.prove(conn,"session_summary",item_id,1,policy.key,
                           [(r.mid,r.revision) for r in snapshot.rows],scope="topic")


def dialogue_summary(conn,visit,*,target_chat=None,target_topic=None,owner=False,
                     grants=None,allowed_group=None):
    """Live permission checks; an unknown destination never gets a transcript.
    Group text is allowed only with matching topic and tracked proof grants.
    """
    if visit["state"]!="dialog" or visit["end"] is None or visit.get("generation") is None:
        return ""
    chat,topic,gen=visit.get("chat_id"),visit.get("topic_id"),visit["generation"]
    def unchanged():
        job=conn.execute("SELECT * FROM session_memory_jobs WHERE generation=?",(gen,)).fetchone()
        current=_snapshot(conn,job) if job else None
        return bool(current and not current.pending and current.digest==job["digest"])
    if topic is None:
        if not (owner or target_topic is None and target_chat and _private_allowed(conn,str(target_chat))):
            return ""
        if not _private_allowed(conn,chat):
            return ""
        row=conn.execute("SELECT body FROM private_session_summaries WHERE generation=? AND chat_id=?",(gen,chat)).fetchone()
        refs=conn.execute("SELECT chunk_id,revision FROM private_original_refs WHERE kind='session_summary' AND item_id=?",(str(gen),)).fetchall()
        if not row or not refs or not unchanged() or not all(originals.source_revision(conn,chat,r["chunk_id"])==r["revision"] for r in refs):
            return ""
        source_trace.remember((r["chunk_id"],chat,r["revision"]) for r in refs)
        return row["body"]
    if not owner and (target_chat!=chat or target_topic!=topic or grants is None and allowed_group is None):
        return ""
    policy=_group_policy(conn,chat,topic)
    if not policy:
        return ""
    row=conn.execute("""SELECT i.id,i.body FROM group_session_summaries s JOIN group_items i ON s.item_id=i.id
        WHERE s.generation=? AND i.kind='session_summary'""",(gen,)).fetchone()
    if not row or not unchanged() or not audience.allowed(conn,audience.Audience(policy),"session_summary",row["id"]):
        return ""
    grant=("session_summary",row["id"])
    if allowed_group is not None and grant not in allowed_group:
        return ""
    if grants is not None:
        grants.append(grant)
    return row["body"]


def _retry(conn,gen,*,pending=False,digest=None):
    row=conn.execute("SELECT failures,attempt_digest FROM session_memory_jobs WHERE generation=?",(gen,)).fetchone()
    if not row:
        return
    if pending:
        conn.execute("UPDATE session_memory_jobs SET retry_at=? WHERE generation=?",(time.time()+PAUSE,gen))
        return
    attempts=(row["failures"] if row["attempt_digest"]==digest else 0)+1
    terminal=digest if attempts>=MAX_FAILURES else None
    delay=60 if terminal else min(1800,90*2**(attempts-1))
    conn.execute("""UPDATE session_memory_jobs SET failures=?,attempt_digest=?,failed_digest=?,retry_at=?
        WHERE generation=?""",(attempts,digest,terminal,time.time()+delay,gen))


async def process_once(extractor=extract):
    """Single bounded durable job. No network while holding a write transaction."""
    with closing(db.get_conn()) as conn:
        # Recently closed jobs are reexamined for late ACKs; a matching digest
        # costs only SQLite reads. Older failed jobs remain retryable.
        jobs=conn.execute("""SELECT * FROM session_memory_jobs WHERE retry_at<=? AND
            (digest IS NULL OR julianday(ended)>julianday('now','-1 day')) ORDER BY ended LIMIT 32""",
            (time.time(),)).fetchall()
        job=snapshot=prior=None
        for candidate in jobs:
            current=_snapshot(conn,candidate)
            if current is None or current.pending:
                with conn:
                    _retry(conn,candidate["generation"],pending=True)
                continue
            if current.digest in (candidate["digest"],candidate["failed_digest"]) or _older_waiting(conn,current):
                with conn:
                    conn.execute("UPDATE session_memory_jobs SET retry_at=? WHERE generation=?",(time.time()+60,current.generation))
                continue
            job=candidate; snapshot=current
            # A late older visit can improve its historical summary, but it
            # cannot resurrect an obligation after a later visit applied.
            prior={} if _newer_applied(conn,current) else _prior(conn,current)
            historical=_newer_applied(conn,current)
            break
    if snapshot is None:
        return False
    try:
        # A read-only visit is already described by the deterministic journal.
        result=await extractor(snapshot,prior) if any(r.own for r in snapshot.rows) else Extraction(changes=[])
        changes=[] if historical else list(_changes(snapshot,prior,result))
        summary=_summary(snapshot,result,prior)
        with closing(db.get_conn()) as conn, conn:
            conn.execute("BEGIN IMMEDIATE")
            live=conn.execute("SELECT * FROM session_memory_jobs WHERE generation=?",(snapshot.generation,)).fetchone()
            if not live or _snapshot(conn,live)!=snapshot:
                _retry(conn,snapshot.generation,pending=True)
                return False
            if not historical and (_newer_applied(conn,snapshot) or not _valid_prior(conn,snapshot,prior)):
                _retry(conn,snapshot.generation,pending=True)
                return False
            for change,refs in changes:
                (_group_apply if snapshot.topic is not None else _private_apply)(conn,snapshot,prior,change,refs)
            _publish_summary(conn,snapshot,summary)
            conn.execute("""UPDATE session_memory_jobs SET digest=?,covered=?,failures=0,attempt_digest=NULL,
                failed_digest=NULL,retry_at=? WHERE generation=?""",
                (snapshot.digest,encoded([[r.cid,r.revision] for r in snapshot.rows]),time.time()+60,snapshot.generation))
            return True
    except Exception as exc:
        LOG.warning("Session consolidation deferred (%s)",type(exc).__name__)
        with closing(db.get_conn()) as conn, conn:
            _retry(conn,snapshot.generation,digest=snapshot.digest)
        return False


async def run():
    from core.groups.attention import awake
    while True:
        try:
            if awake():
                await process_once()
        except Exception as exc:
            LOG.warning("Session memory worker deferred (%s)",type(exc).__name__)
        await asyncio.sleep(PAUSE)


def private_context(target_chat):
    """An ordinary private turn shares the account's permitted private agenda.
    Unknown/non-private targets get no private contents.
    """
    from core.action_journal import _place
    with closing(db.get_conn()) as conn:
        # No database schema yet (eg. startup, isolated tests): no memory.
        if not conn.execute("SELECT 1 FROM sqlite_master WHERE name='private_working_items'").fetchone():
            return ""
        conn.execute("BEGIN")
        if not target_chat or not _private_allowed(conn,str(target_chat)):
            return ""
        lines=[]
        from core.local_time import now_local
        today=now_local().date().isoformat()
        for r in private_items(conn):
            alias=_place(conn,r["chat_id"],None)
            refs=_private_refs(conn,r)
            if not alias or not refs:
                continue
            text=f'Личка «{alias}»: {r["body"]}'
            if r["due"]:
                text+=f' · срок {r["due"]}'+(' (просрочено)' if r["due"]<today else '')
            text+=" · обновлено "+r["updated"][:10]
            if count("\n".join(lines+[text]))>1000 or len(lines)>=MAX_ITEMS:
                lines.append("Есть другие открытые дела.")
                break
            lines.append(text)
            source_trace.remember((ref["chunk_id"],r["chat_id"],ref["revision"]) for ref in refs)
        return "\n".join(lines)
