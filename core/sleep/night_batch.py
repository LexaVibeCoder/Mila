"""Verified reflection batches. No main-memory or vector writes during generation."""
import hashlib
import json
import math
import uuid
from contextlib import closing
from datetime import datetime, timezone

from core import db


def digest(value):
    encoded = json.dumps(value, ensure_ascii=False, sort_keys=True, separators=(",", ":"))
    return hashlib.sha256(encoded.encode()).hexdigest()


def decode(calls, names):
    if not calls:
        raise ValueError("No tool proposal")
    parsed = []
    for call in calls:
        name = call.function.name
        args = json.loads(call.function.arguments)
        if name not in names or not isinstance(args, dict):
            raise ValueError("Unexpected reflection tool or arguments")
        parsed.append((name, args))
    return parsed


def source_clock(row):
    # Include the whole original, not only the part rendered for the model.
    return digest([row.get(k) for k in ("chunk_id", "user_id", "content", "type", "time_start")])


def read_sources(chat_id, limit=200):
    with closing(db.get_conn()) as conn:
        has_versions = _has_table(conn, "private_original_state")
        rev = ("coalesce((SELECT s.revision FROM private_original_state s WHERE s.chunk_id=c.chunk_id),0)"
               if has_versions else "0")
        rows = conn.execute(f"""
            SELECT c.chunk_id,c.user_id,c.content,c.type,c.time_start,{rev} AS revision
            FROM private_chunks c WHERE c.chat_id=? AND c.type='raw'
            ORDER BY c.time_start DESC, c.chunk_id DESC LIMIT ?
        """, (chat_id, limit)).fetchall()
        return [dict(row) for row in reversed(rows)]


def _has_table(conn, name):
    return conn.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name=?", (name,)).fetchone()


def refs(conn, kind, item_id, chat_id, versions):
    # Old databases without the optional original-provenance schema still get
    # whole-source digest validation. With provenance, links share the write.
    if versions and _has_table(conn, "private_original_refs"):
        from core.memory.originals import link_sources
        link_sources(conn, kind, str(item_id), chat_id, versions)


def summary_versions(chat_id, rows):
    ids = {r["source_chunk_id"] for r in rows if r.get("source_chunk_id")}
    with closing(db.get_conn()) as conn:
        has_versions = _has_table(conn, "private_original_state")
        result = {}
        for cid in ids:
            row = (conn.execute("SELECT revision,deleted FROM private_original_state WHERE chunk_id=?", (cid,)).fetchone()
                   if has_versions else None)
            if row and row["deleted"]:
                raise ValueError("Original already revoked")
            result[cid] = row["revision"] if row else 0
        return result


def _check_sources(conn, payload):
    chat_id = payload["chat_id"]
    for cid, expected in payload["sources"].items():
        row = conn.execute(
            "SELECT chunk_id,user_id,content,type,time_start FROM private_chunks "
            "WHERE chat_id=? AND chunk_id=?", (chat_id, cid)).fetchone()
        if row is None or source_clock(dict(row)) != expected:
            raise ValueError("Original changed after reflection")
    if _has_table(conn, "private_original_state"):
        for cid, expected in payload["versions"].items():
            row = conn.execute("SELECT revision,deleted FROM private_original_state WHERE chunk_id=?", (cid,)).fetchone()
            if (row and row["deleted"]) or (row["revision"] if row else 0) != expected:
                raise ValueError("Original revoked or superseded after reflection")


def fact_snapshot_applied(chat, clock):
    from core.sleep.state import _ensure_sleep_tables
    _ensure_sleep_tables()
    with closing(db.get_conn()) as conn:
        return bool(conn.execute("SELECT 1 FROM sleep_fact_snapshots WHERE chat_id=? AND input_clock=?",
                                 (chat, clock)).fetchone())


def _apply_facts(conn, payload):
    _check_sources(conn, payload)
    if payload.get("input_clock"):
        if not conn.execute("INSERT OR IGNORE INTO sleep_fact_snapshots VALUES (?,?)",
                            (payload["chat_id"], payload["input_clock"])).rowcount:
            return
    from core.groups.publication import _merge_twin
    conn.create_function("memory_key", 1, db._memory_key, deterministic=True)
    for fact in payload["changes"]:
        uid, content = fact["user_id"], fact["content"]
        existing = conn.execute(
            "SELECT mem_id FROM private_memories WHERE user_id=? AND memory_key(content)=? "
            "AND fact_status='current' AND private_origin=1 LIMIT 1", (uid, db._memory_key(content)),
        ).fetchone()
        if existing:
            continue  # duplicate never becomes owned by this transaction
        conn.execute("INSERT OR IGNORE INTO users (user_id) VALUES (?)", (uid,))
        mid = fact["mem_id"]
        # Null faiss_id is the existing durable indexing queue. Never publish a
        # vector for an uncommitted row; reconciliation indexes committed rows.
        conn.execute(
            "INSERT INTO memories (mem_id,user_id,content,importance,tag,time,source_chat_id,type) "
            "VALUES (?,?,?,?,?,?,?,'fact')",
            (mid, uid, content, fact["importance"], "[]", datetime.now(timezone.utc).isoformat(), payload["chat_id"]))
        refs(conn, "fact", mid, payload["chat_id"], {i:payload["versions"][i] for i in fact.get("source_ids",[])})
        _merge_twin(conn, mid)


def _apply_eternal(conn, payload):
    for change in payload["changes"]:
        kind, cid = change["kind"], change["chunk_id"]
        now = datetime.now(timezone.utc).isoformat()
        if kind == "add":
            conn.execute(
                "INSERT INTO mila_memory_chunks(chunk_id,title,content_md,importance,created_at,updated_at,version,is_active) "
                "VALUES(?,?,?,?,?,?,1,1)", (cid, change["title"], change["content_md"], change["importance"], now, now))
        else:
            current = conn.execute("SELECT * FROM mila_memory_chunks WHERE chunk_id=? AND is_active=1", (cid,)).fetchone()
            if current is None or digest(dict(current)) != change["expected"]:
                raise ValueError("Eternal record changed after reflection")
            if kind == "update":
                conn.execute("UPDATE mila_memory_chunks SET title=?,content_md=?,importance=?,version=version+1,updated_at=? "
                             "WHERE chunk_id=?", (change.get("title", current["title"]), change["content_md"],
                                                 change.get("importance", current["importance"]), now, cid))
            elif kind == "delete":
                conn.execute("UPDATE mila_memory_chunks SET is_active=0,version=version+1,updated_at=? WHERE chunk_id=?", (now, cid))
            else:
                raise ValueError("Unexpected Eternal change")


def publish(conn, row):
    p = json.loads(row["payload"])
    if p["kind"] == "eternal":
        _apply_eternal(conn, p)
    elif p["kind"] == "facts":
        _apply_facts(conn, p)
    elif p["kind"] == "summary":
        from core.llm.summary_guard import add_period_prefix
        cur = conn.execute("INSERT INTO sleep_dialog_summary_log (session_id,chat_id,summary_text,messages_removed,created_at) "
                           "VALUES(?,?,?,?,?)", (row["session_id"],p["chat_id"], add_period_prefix(p["summary_text"],p["rows"]),
                                                 len(p["rows"]), datetime.now(timezone.utc).isoformat()))
        refs(conn,"summary_log",cur.lastrowid,p["chat_id"],p["versions"])
    elif p["kind"] != "diary_clock":
        raise ValueError("Unknown night batch")
    conn.execute("UPDATE sleep_transaction_staging SET payload='{}' WHERE id=?", (row["id"],))


def importance(args):
    value = args.get("importance", 0.5)
    if type(value) not in (int, float) or not math.isfinite(value) or not 0 <= value <= 1:
        raise ValueError("Invalid importance")
    return value


def text_arg(args, key):
    value = args.get(key)
    if not isinstance(value, str) or not value.strip():
        raise ValueError("Missing or invalid " + key)
    return value.strip()


def eternal_changes(parsed, chunks):
    changes, targets = [], set()
    for name, args in parsed:
        if name == "add_memory_chunk":
            data = dict(kind="add", chunk_id=str(uuid.uuid4()), title=text_arg(args, "title"),
                        content_md=text_arg(args, "content_md"), importance=importance(args))
        else:
            cid = text_arg(args, "chunk_id")
            if cid not in chunks or cid in targets:
                raise ValueError("Unknown or repeated Eternal target")
            targets.add(cid)
            if name == "update_memory_chunk":
                data = dict(kind="update", chunk_id=cid, expected=digest(chunks[cid]), content_md=text_arg(args, "content_md"))
                if "title" in args:
                    data["title"] = text_arg(args, "title")
                if "importance" in args:
                    data["importance"] = importance(args)
            elif name == "delete_memory_chunk":
                data = dict(kind="delete", chunk_id=cid, expected=digest(chunks[cid]))
            else:
                raise ValueError("Unexpected Eternal proposal")
        changes.append(data)
    return changes
