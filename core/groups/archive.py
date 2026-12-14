"""One original per Telegram ID shared by the read ledger and canonical archive."""
from __future__ import annotations

import time
from contextlib import closing

from core import db
from core.events import GroupEvent
from core.groups import exchanges, inbox
from core.groups.attention import mentions_account
from core.groups.tokens import count
from core.memory.message_archive import record_message


def install(conn):
    """Metadata carries source versions and participation, never another copy of text."""
    conn.executescript("""
        CREATE TABLE IF NOT EXISTS group_message_meta (
            read_seq INTEGER PRIMARY KEY AUTOINCREMENT,
            chat_id TEXT NOT NULL, topic_id TEXT NOT NULL, message_id TEXT NOT NULL,
            chunk_id TEXT NOT NULL UNIQUE REFERENCES chunks(chunk_id) ON DELETE CASCADE,
            author_id TEXT NOT NULL, author_kind TEXT NOT NULL, parent_id TEXT NOT NULL,
            parent_author TEXT NOT NULL, version INTEGER NOT NULL, sent INTEGER NOT NULL,
            shown REAL NOT NULL, generation INTEGER, direct INTEGER NOT NULL, outgoing INTEGER NOT NULL,
            forwarded INTEGER NOT NULL, quoted INTEGER NOT NULL, automatic INTEGER NOT NULL,
            service INTEGER NOT NULL, turn_id TEXT, UNIQUE(chat_id,message_id)
        );
        CREATE INDEX IF NOT EXISTS idx_group_reads ON group_message_meta(chat_id,topic_id,read_seq);
        CREATE INDEX IF NOT EXISTS idx_group_authors ON group_message_meta(author_id,read_seq);
        CREATE INDEX IF NOT EXISTS idx_group_parent ON group_message_meta(chat_id,topic_id,parent_id);
        CREATE INDEX IF NOT EXISTS idx_group_age ON group_message_meta(chat_id,shown);
    """)


def save(conn, event, me, *, generation=None, now=None) -> str | None:
    """Archive a displayed revision or a confirmed outgoing in the caller's transaction."""
    chat, topic = event.key.ids
    own = event.outgoing and event.author_kind == "self" and event.author_id == str(me.id)
    if not inbox.current(conn, event) or event.outgoing and not own or not event.body.strip():
        return None
    existing = conn.execute("""
        SELECT chunk_id,version,topic_id FROM group_message_meta WHERE chat_id=? AND message_id=?
    """, (chat, event.message_id)).fetchone()
    if existing and (existing["topic_id"] != topic or existing["version"] > event.version):
        return None
    chunk = record_message(chat, event.body, role="assistant" if own else "user", kind=event.kind,
                           user_id=event.author_id if event.author_kind in ("user", "self", "bot") else None,
                           created_at=event.sent, telegram_message_id=event.message_id,
                           token_count=count(event.body), transaction=conn)
    if not chunk:
        return None
    if existing and existing["version"] < event.version:
        conn.execute("UPDATE chunks SET content=?,kind=?,token_count=?,faiss_id=NULL WHERE chunk_id=?",
                     (event.body, event.kind, count(event.body), chunk))
    direct = event.candidate and not event.forwarded and (
        mentions_account(event, me) or event.parent_author == str(me.id))
    receipt = conn.execute("""
        SELECT turn_id FROM group_sends WHERE chat_id=? AND topic_id=? AND confirmed_id=? AND status='confirmed'
    """, (chat, topic, event.message_id)).fetchone() if own else None
    conn.execute("""
        INSERT INTO group_message_meta(chat_id,topic_id,message_id,chunk_id,author_id,author_kind,
            parent_id,parent_author,version,sent,shown,generation,direct,outgoing,forwarded,quoted,
            automatic,service,turn_id,audience_version)
        VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)
        ON CONFLICT(chat_id,message_id) DO UPDATE SET
            version=excluded.version,direct=excluded.direct,parent_author=excluded.parent_author,
            quoted=excluded.quoted,forwarded=excluded.forwarded,
            author_kind=excluded.author_kind,turn_id=coalesce(group_message_meta.turn_id,excluded.turn_id),
            generation=coalesce(group_message_meta.generation,excluded.generation)
    """, (chat, topic, event.message_id, chunk, event.author_id, event.author_kind, event.parent_id,
          event.parent_author, event.version, event.sent, time.time() if now is None else now,
          generation, direct, own, event.forwarded, event.quoted, event.automatic, bool(event.service),
          receipt[0] if receipt else None, event.audience_version))
    conn.execute("UPDATE group_inbox SET body=NULL, chunk_id=? WHERE seq=?", (chunk, event.seq))
    exchanges.observe(conn, event.key, event.message_id)
    return chunk


def confirmed(controller, plan, part: int, message_id: str):
    """Record an immediately confirmed result even if the TDLib update arrives later."""
    if not message_id:
        return
    me = controller.bot.me
    with closing(db.get_conn()) as conn, conn:
        conn.execute("BEGIN IMMEDIATE")
        if not plan.policy.active or not plan.policy.current(conn=conn):
            return
        event = inbox.message(conn, plan.key, message_id)
        if not event:
            parent = plan.parent if not part else None
            event = inbox.accept(conn, GroupEvent(plan.key, message_id, str(me.id), int(time.time()),
                                 plan.parts[part], author_kind="self", outgoing=True,
                                 parent_id=parent.message_id if parent else "",
                                 parent_author=parent.author_id if parent else ""))
        if event and event.outgoing:
            save(conn, event, me, generation=plan.focus[-1] if not plan.notice else None)
