"""Private Telegram originals: stable identity, invalidation and source revisions.

SQLite is authoritative. Corrections never create a new incoming notification.
Only existing private archive identities are eligible; groups have their own
versioned evidence subsystem. Tombstones have no original text.
"""
import json
from contextlib import closing
from pathlib import Path

from core import db
from core.context import buffer


def init_schema(conn):
    conn.execute("""CREATE TABLE IF NOT EXISTS private_original_state(
        chat_id TEXT NOT NULL, telegram_message_id TEXT NOT NULL, chunk_id TEXT NOT NULL UNIQUE,
        revision INTEGER NOT NULL, deleted INTEGER NOT NULL, PRIMARY KEY(chat_id, telegram_message_id))""")
    conn.execute("""CREATE TABLE IF NOT EXISTS private_original_refs(
        kind TEXT NOT NULL, item_id TEXT NOT NULL, chat_id TEXT NOT NULL,
        chunk_id TEXT NOT NULL, revision INTEGER NOT NULL,
        PRIMARY KEY(kind,item_id,chat_id,chunk_id))""")
    conn.execute("CREATE INDEX IF NOT EXISTS private_original_refs_origin ON private_original_refs(chunk_id)")


def source_revision(conn, chat_id, chunk_id):
    """Current revision, or None when the private original is absent or withdrawn."""
    if _exists(conn, "private_original_state"):
        row = conn.execute("""SELECT coalesce(s.revision,0) FROM private_chunks c
            LEFT JOIN private_original_state s USING(chunk_id)
            WHERE c.chat_id=? AND c.chunk_id=? AND coalesce(s.deleted,0)=0""",
                           (str(chat_id),chunk_id)).fetchone()
    else:
        row = conn.execute("SELECT 0 FROM private_chunks WHERE chat_id=? AND chunk_id=?",
                           (str(chat_id),chunk_id)).fetchone()
    return row[0] if row is not None else None


def link_sources(conn, kind, item_id, chat_id, source_ids):
    """Call inside the writer's transaction. Mapping values are expected versions."""
    if not conn.in_transaction:
        raise ValueError("link_sources requires the destination write transaction")
    versions = source_ids if isinstance(source_ids, dict) else dict.fromkeys(source_ids)
    for cid, expected in versions.items():
        revision = source_revision(conn, chat_id, cid)
        if revision is None or (expected is not None and revision != expected):
            raise ValueError("Original missing or revised")
        conn.execute("INSERT OR REPLACE INTO private_original_refs VALUES(?,?,?,?,?)",
                     (kind, str(item_id), chat_id, cid, revision))


def _exists(conn, name, schema="main"):
    return conn.execute(f"SELECT 1 FROM {schema}.sqlite_master WHERE type='table' AND name=?",
                        (name,)).fetchone() is not None


def _invalidate_facts(conn, chat, mid, cid):
    from core.groups.corrections import detach_private
    facts = conn.execute("""SELECT mem_id,faiss_id FROM memories WHERE private_origin=1 AND
        ((source_chat_id=? AND source_message_id IN (?,?)) OR mem_id IN
        (SELECT item_id FROM private_original_refs WHERE kind='fact' AND chunk_id=?))""",
                         (chat, mid, cid, cid)).fetchall()
    if facts and _exists(conn,"user_portraits"):
        ids = {x[0] for x in facts}
        for user,raw in conn.execute("SELECT user_id,items_json FROM user_portraits").fetchall():
            items = json.loads(raw)
            kept = [item for item in items if not ids.intersection(item.get("facts", {}))]
            if len(kept) != len(items):
                conn.execute("UPDATE user_portraits SET items_json=?,inputs_json='{}' WHERE user_id=?",
                             (json.dumps(kept, ensure_ascii=False),user))
    for fact, _ in facts:
        # Keep independent group evidence, never turn a private edit into a group correction.
        detach_private(conn, fact)
        conn.execute("DELETE FROM memories WHERE mem_id=?", (fact,))
        conn.execute("DELETE FROM private_original_refs WHERE kind='fact' AND item_id=?", (fact,))
    return [v for _, v in facts if v is not None]


def _invalidate_refs(conn, cid):
    for kind, item_id in conn.execute(
            "SELECT kind,item_id FROM private_original_refs WHERE chunk_id=?", (cid,)).fetchall():
        if kind == "summary_log":
            conn.execute("UPDATE sleep_dialog_summary_log SET summary_text=NULL,rolled_back=1 WHERE id=?", (item_id,))
        elif kind == "working_item":
            conn.execute("UPDATE private_working_items SET status='withdrawn',body='' WHERE id=?", (item_id,))
        elif kind == "session_summary":
            conn.execute("DELETE FROM private_session_summaries WHERE generation=?", (item_id,))
        elif kind == "journal":
            # Keep the action, not the superseded quote (possibly a multi-bubble note).
            conn.execute("UPDATE action_journal SET text='' WHERE id=?", (item_id,))
        conn.execute("DELETE FROM private_original_refs WHERE kind=? AND item_id=?", (kind, item_id))


def _update_buffer(conn, chat, cid, body, kind, tokens):
    table = buffer._table_name(chat)
    if not _exists(conn, table, "ctx"):
        return
    if _exists(conn, "private_summary_sources", "ctx"):
        affected = [row[0] for row in conn.execute(
            "SELECT summary_id FROM ctx.private_summary_sources WHERE chat_id=? AND chunk_id=?", (chat,cid))]
        for sid in affected:
            # Drop the obsolete summary, not the other originals it compressed.
            # Only identity/order metadata is staged; content is re-read from SQLite.
            for src,rid,role,ts in conn.execute(
                    "SELECT chunk_id,row_id,role,created_at FROM ctx.private_summary_sources "
                    "WHERE chat_id=? AND summary_id=?", (chat,sid)).fetchall():
                original = conn.execute("SELECT content,kind,token_count FROM private_chunks "
                                        "WHERE chat_id=? AND chunk_id=?", (chat,src)).fetchone()
                if original and (src != cid or body is not None):
                    text,k,n = (body,kind,tokens) if src == cid else original
                    conn.execute(f"INSERT OR IGNORE INTO ctx.[{table}](id,type,content,source_chunk_id,"
                                 "role,created_at,kind,token_count) VALUES(?,'message',?,?,?,?,?,?)",
                                 (rid,text,src,role or "",ts,k,n or 0))
            conn.execute(f"DELETE FROM ctx.[{table}] WHERE type='summary' AND id=?", (sid,))
            conn.execute("DELETE FROM ctx.private_summary_sources WHERE chat_id=? AND summary_id=?", (chat,sid))
    if body is None:
        conn.execute(f"DELETE FROM ctx.[{table}] WHERE type='message' AND source_chunk_id=?", (cid,))
    else:
        conn.execute(f"UPDATE ctx.[{table}] SET content=?,kind=?,token_count=? "
                     "WHERE type='message' AND source_chunk_id=?", (body,kind,tokens,cid))
        # Some old versions saved one buffer row per duplicate callback.
        conn.execute(f"DELETE FROM ctx.[{table}] WHERE type='message' AND source_chunk_id=? AND id!="
                     f"(SELECT min(id) FROM ctx.[{table}] WHERE type='message' AND source_chunk_id=?)", (cid,cid))


def mutate(chat, mid, notification=None):
    """Replace/withdraw a known private original and invalidate linked projections atomically.

    Returns (chunk_id, replacement_or_None, removed_chunk_vectors, removed_fact_vectors).
    Callers discard stale generation and prune detached vectors after commit.
    """
    chat,mid = str(chat),str(mid)
    body = (notification.placeholder_text() or f"[{notification.kind}]") if notification else None
    kind = notification.kind if notification else None
    with closing(db.get_conn()) as conn, conn:
        has_ctx = Path(buffer.CONTEXT_DB_PATH).is_file()
        if has_ctx:
            conn.execute("ATTACH DATABASE ? AS ctx", (buffer.CONTEXT_DB_PATH,))
        conn.execute("BEGIN IMMEDIATE")
        row = conn.execute("""SELECT c.*,a.telegram_message_id,s.revision FROM message_archive a
            JOIN private_chunks c USING(chunk_id) LEFT JOIN private_original_state s USING(chunk_id)
            WHERE a.chat_id=? AND a.telegram_message_id=?""", (chat,mid)).fetchone()
        if not row:
            if notification is None:
                from core.action_journal import revoke_private_source
                revoke_private_source(conn,chat,mid)
            return None
        cid = row["chunk_id"]
        media = conn.execute("SELECT file_id,media_key,local_path FROM media_assets WHERE chunk_id=?", (cid,)).fetchone()
        if (body is not None and body == row["content"] and kind == row["kind"]
                and (media[0] if media else None) == notification.file_id):
            return None
        tokens = buffer.count_tokens(body) if body else 0
        conn.execute("""INSERT INTO private_original_state VALUES(?,?,?,?,?)
            ON CONFLICT(chat_id,telegram_message_id) DO UPDATE SET revision=excluded.revision,
            deleted=excluded.deleted""", (chat,mid,cid,(row["revision"] or 0)+1,int(body is None)))
        fact_ids = _invalidate_facts(conn,chat,mid,cid)
        from core.memory import source_trace
        from config import settings
        source_trace.redact_file_for(conn,settings.LOG_DIR,cid)
        _invalidate_refs(conn,cid)
        if has_ctx:
            _update_buffer(conn,chat,cid,body,kind,tokens)
        if _exists(conn,"sleep_message_queue") and any(
                r[1]=="source_chunk_id" for r in conn.execute("PRAGMA table_info(sleep_message_queue)")):
            if body is not None:
                conn.execute("UPDATE sleep_message_queue SET content=? WHERE source_chunk_id=?", (body,cid))
            else:
                conn.execute("DELETE FROM sleep_message_queue WHERE source_chunk_id=?", (cid,))
        if media:
            # Generated album descriptions may quote any of its captions.
            conn.execute("UPDATE media_assets SET description=NULL,retired=0,retry_at=0 "
                         "WHERE chat_id=? AND media_key=?", (chat,media[1]))
        conn.execute("DELETE FROM media_assets WHERE chunk_id=?", (cid,))
        if body is None:
            conn.execute("DELETE FROM chunks WHERE chunk_id=?", (cid,))
        else:
            conn.execute("""UPDATE chunks SET content=?,kind=?,token_count=?,faiss_id=NULL,
                llm_full_response=NULL,media_path=NULL WHERE chunk_id=?""", (body,kind,tokens,cid))
        return cid,body, ([] if row["faiss_id"] is None else [row["faiss_id"]]),fact_ids


def prune_vectors(indexer, table, ids):
    if not ids:
        return
    vector = indexer.vector if table == "memories" else indexer.chunk_vector
    with vector.locked_index(), closing(db.get_conn()) as conn:
        # IDs can be legitimately reused; never remove a live mapping.
        used = {r[0] for r in conn.execute(
            f"SELECT faiss_id FROM {table} WHERE faiss_id IN (SELECT value FROM json_each(?))",
            (json.dumps(ids),))}
        if vector.remove_ids(set(ids)-used, persist=False):
            vector._write_locked()


def refreshed_batch(chat, pending):
    """Do not put a drained stale message back after a mid-generation edit/delete."""
    ids = [str(x[0]) for x in pending if isinstance(x,tuple) and x[0]]
    if not ids:
        return pending
    with closing(db.get_conn()) as conn:
        changed = dict(conn.execute("""SELECT s.telegram_message_id,c.content FROM private_original_state s
            LEFT JOIN private_chunks c USING(chunk_id) WHERE s.chat_id=? AND
            s.telegram_message_id IN (SELECT value FROM json_each(?))""", (chat,json.dumps(ids))))
    return [((x[0],changed[str(x[0])]) if isinstance(x,tuple) and str(x[0]) in changed else x)
            for x in pending if not (isinstance(x,tuple) and str(x[0]) in changed and changed[str(x[0])] is None)]


def withdrawn(chat, mid):
    with closing(db.get_conn()) as conn:
        return bool(conn.execute("SELECT 1 FROM private_original_state WHERE chat_id=? AND telegram_message_id=? AND deleted",
                                 (str(chat),str(mid))).fetchone())


def remember_withdrawn(chat,mid):
    """Only invoked after verification that an in-flight new message belongs to a private dialog."""
    from uuid import uuid4
    with closing(db.get_conn()) as conn, conn:
        conn.execute("INSERT OR IGNORE INTO private_original_state VALUES(?,?,?,?,1)",
                     (str(chat),str(mid),uuid4().hex,1))
