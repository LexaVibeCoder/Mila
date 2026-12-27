"""Source metadata for ordinary turn logs. Never stores original text in the ledger."""
import json
from contextlib import closing
from contextvars import ContextVar

from core import db

class SourceList(list):
    """Normal sequence for callers; local provenance stays outside all model messages."""

    def __init__(self, iterable, sources):
        super().__init__(iterable)
        self.sources = sources


active = ContextVar("private_original_trace", default=None)


async def iter_traced(stream, trace):
    """Individual generator steps can run in different task contexts (including aclose)."""
    try:
        while True:
            token = active.set(trace)
            try:
                try:
                    step = await anext(stream)
                except StopAsyncIteration:
                    return
            finally:
                active.reset(token)
            yield step
    finally:
        await stream.aclose()


def remember(rows):
    trace = active.get()
    if trace is not None:
        for cid, chat, revision in rows:
            trace.setdefault(str(cid), [str(chat), int(revision)])


def history(trace, rows):
    if trace is not None and hasattr(rows,"sources"):
        for cid,version in rows.sources.items():
            trace.setdefault(cid,version)
        return
    ids = {m.get("_chunk_id") for m in rows if m.get("_chunk_id")}
    if not ids or trace is None:
        return
    with closing(db.get_conn()) as conn:
        for cid,chat,rev in conn.execute(
                """SELECT c.chunk_id,c.chat_id,coalesce(s.revision,0) FROM private_chunks c
                   LEFT JOIN private_original_state s USING(chunk_id)
                   WHERE c.chunk_id IN (SELECT value FROM json_each(?))""", (json.dumps(list(ids)),)):
            trace.setdefault(cid,[chat,rev])


def valid(conn, trace):
    for cid,(chat,rev) in trace.items():
        row = conn.execute("""SELECT coalesce(s.revision,0) FROM private_chunks c
            LEFT JOIN private_original_state s USING(chunk_id) WHERE c.chunk_id=? AND c.chat_id=?""",
                           (cid,chat)).fetchone()
        if not row or row[0] != rev:
            return False
    return True


def redacted(entry):
    return {**{k:entry[k] for k in ("timestamp","turn_id","user_id","chat_id","success")
               if k in entry},"redacted":True,"redaction_reason":"original_changed"}


def redact_file_for(conn, log_dir, cid):
    import os
    from pathlib import Path
    from uuid import uuid4
    # Called while the same DB write lock used to publish traced logs is held.
    for filename, in conn.execute("SELECT item_id FROM private_original_refs WHERE "
                                 "kind='turn_log' AND chunk_id=?", (cid,)).fetchall():
        if Path(filename).name != filename or not filename.startswith("pipeline_") or not filename.endswith(".json"):
            continue
        path = Path(log_dir)/filename
        if not path.is_symlink() and path.is_file():
            try:
                metadata = redacted(json.loads(path.read_text(encoding="utf-8")))
            except (ValueError,UnicodeError):
                metadata = {"redacted":True,"redaction_reason":"original_changed"}
            temp = path.with_suffix("."+uuid4().hex+".tmp")
            try:
                with temp.open("x", encoding="utf-8") as file:
                    json.dump(metadata,file)
                os.replace(temp,path)
            finally:
                temp.unlink(missing_ok=True)
        conn.execute("DELETE FROM private_original_refs WHERE kind='turn_log' AND item_id=?", (filename,))


def remembered_facts(conn, fact_ids):
    if active.get() is None or not fact_ids:
        return
    ids = json.dumps(list(fact_ids))
    remember(conn.execute("""SELECT r.chunk_id,r.chat_id,r.revision FROM private_original_refs r
        WHERE r.kind='fact' AND r.item_id IN (SELECT value FROM json_each(?))
        UNION SELECT a.chunk_id,a.chat_id,coalesce(s.revision,0) FROM memories m
        JOIN message_archive a ON a.chat_id=m.source_chat_id
           AND m.source_message_id IN (a.chunk_id,a.telegram_message_id)
        LEFT JOIN private_original_state s USING(chunk_id)
        WHERE m.mem_id IN (SELECT value FROM json_each(?))""", (ids,ids)))
