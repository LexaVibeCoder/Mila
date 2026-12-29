"""Remove local chats and forget Observatory peers by their stored identity."""

import json
import logging
import sqlite3
import time
from contextlib import ExitStack, closing
from datetime import datetime, timezone
from pathlib import Path

from config import settings
from core import db
from core.chat_activity import try_chat_lock
from core.context import buffer
from core.memory.indexer import get_indexer
from core.pipeline_logs import pipeline_log_files

logger = logging.getLogger(__name__)

USER_CHATS = """
    SELECT chat_id FROM chats WHERE chat_kind='private' AND chat_id!='' AND (
        chat_id=:user_id
        OR chat_id IN (SELECT chat_id FROM chunks WHERE user_id=:user_id)
        OR chat_id IN (SELECT chat_id FROM chat_members WHERE user_id=:user_id)
        OR chat_id IN (SELECT source_chat_id FROM memories WHERE user_id=:user_id)
    )
"""

_CHAT_TABLES = (
    "chat_aliases", "chat_mutes", "chat_members", "media_logs", "media_assets",
    "group_index_jobs", "group_episode_retry", "group_episodes", "group_vectors", "group_progress",
    "group_missed", "group_reviewed", "group_observations", "group_night_topics", "group_forgotten_sources",
    "group_message_meta", "group_seen", "group_visits", "group_sends", "group_send_pause", "group_log",
    "group_notices", "group_cooldowns", "group_calls", "group_inbox", "group_receipts", "group_bookmarks",
    "private_original_refs", "private_original_state", "private_activity_pending",
    "message_archive", "relationship_pending", "sleep_message_queue", "sleep_dialog_summary_log",
)
_MEDIA = (("chunks", "media_path"), ("media_logs", "file_path"), ("media_assets", "local_path"))
_CHAT_IDS = "SELECT value FROM json_each(:chat_ids)"
_MEMORY_SCOPE = f"source_chat_id IN ({_CHAT_IDS}) OR user_id=:forgotten_user"


class ChatDeletionConflict(Exception):
    """Deletion would conflict with sleep recovery or an ambiguous legacy buffer."""


class ChatCleanupError(Exception):
    """A committed deletion has pending file or index cleanup."""


def peer_exists(conn: sqlite3.Connection, user_id: str) -> bool:
    """Check whether a profile or history still identifies the peer."""
    return conn.execute(f"""
        SELECT 1 FROM users WHERE user_id=:user_id UNION ALL SELECT 1 FROM ({USER_CHATS}) LIMIT 1
    """, {"user_id": user_id}).fetchone() is not None


def _private_chats(conn: sqlite3.Connection, user_id: str, own_id: str | None) -> set[str]:
    # Telegram private chat IDs equal the peer ID. Only infer older opaque IDs
    # when history identifies one peer and no other profile owns that ID.
    rows = conn.execute("""
        WITH linked AS (
            SELECT chat_id FROM chunks WHERE user_id=:user_id
            UNION SELECT chat_id FROM chat_members WHERE user_id=:user_id
        )
        SELECT linked.chat_id FROM linked JOIN chats USING (chat_id)
        WHERE chat_kind='private' AND linked.chat_id NOT IN ('system', 'proactive')
          AND ltrim(linked.chat_id, '-') GLOB '*[^0-9]*'
          AND NOT EXISTS (SELECT 1 FROM users u WHERE u.user_id=linked.chat_id AND u.user_id!=:user_id)
          AND NOT EXISTS (SELECT 1 FROM chunks c WHERE c.chat_id=linked.chat_id
                          AND c.user_id NOT IN ('', :user_id, :own_id))
          AND NOT EXISTS (SELECT 1 FROM chat_members m WHERE m.chat_id=linked.chat_id
                          AND m.user_id NOT IN ('', :user_id, :own_id))
    """, {"user_id": user_id, "own_id": own_id or ""})
    targets = {row["chat_id"] for row in rows}
    if not conn.execute("SELECT 1 FROM chats WHERE chat_id=? AND chat_kind!='private'", (user_id,)).fetchone():
        targets.add(user_id)
    return targets


def _purge_portrait_items(conn, chat_ids: set[str], params: dict) -> None:
    source_facts = {
        row[0] for row in conn.execute(f"SELECT mem_id FROM memories WHERE {_MEMORY_SCOPE}", params)
    }
    rows = conn.execute(f"""
        SELECT user_id, items_json FROM user_portraits WHERE user_id IS NOT :forgotten_user
        AND (user_id IN ({_CHAT_IDS}) OR user_id IN (SELECT user_id FROM memories WHERE {_MEMORY_SCOPE}))
    """, params).fetchall()
    for row in rows:
        from_chat = row["user_id"] in chat_ids
        items = json.loads(row["items_json"])
        kept = [item for item in items if not (
            (from_chat and not item.get("manual")) or source_facts.intersection(item.get("facts", {}))
        )]
        if from_chat or kept != items:
            conn.execute(
                "UPDATE user_portraits SET items_json=?, inputs_json=?, updated_at=? WHERE user_id=?",
                (json.dumps(kept, ensure_ascii=False), "{}", datetime.now(timezone.utc).isoformat(), row["user_id"]),
            )


def _purge_group(conn, chat_id, tables):
    """Revoke one origin. A matching claim in another audience keeps its own proofs."""
    from core.groups import focus, invalidation

    focus.revoke(conn, chat_id, "cleared")
    conn.execute("UPDATE group_access SET mode='off',options='{}',version=version+1 WHERE chat_id=?",
                 (chat_id,))
    if "sleep_transaction_staging" in tables:
        conn.execute("""
            DELETE FROM sleep_transaction_staging WHERE target_table='group_reflection' AND (
                target_id=? OR target_id IN (SELECT id FROM group_episodes WHERE chat_id=?)
                OR CASE WHEN json_valid(payload) THEN json_extract(payload,'$.fragment.chat')=?
                    OR json_extract(payload,'$.group.chat')=? END)
        """, (chat_id, chat_id, chat_id, chat_id))
    proofs = [r[0] for r in conn.execute("SELECT DISTINCT proof FROM memory_evidence WHERE chat_id=?", (chat_id,))]
    invalidation.revoke_proofs(conn, proofs)
    for (eid,) in conn.execute("SELECT id FROM group_episodes WHERE chat_id=?", (chat_id,)).fetchall():
        invalidation.retire_episode(conn, eid)
    conn.execute("UPDATE group_access_epoch SET revision=revision+1")


def _detach_private_source(conn, params):
    """Drop private disclosure and its vector, without destroying an independent group fact."""
    conn.execute(f"""
        UPDATE memories SET private_origin=0,source_chat_id=NULL,source_message_id=NULL,faiss_id=NULL,
            confidence_source='group',confidence_verified=1,tag='[]'
        WHERE source_chat_id IN ({_CHAT_IDS}) AND private_origin=1 AND manually_edited=0
        AND EXISTS (SELECT 1 FROM memory_evidence e WHERE e.item_kind='fact' AND e.item_id=memories.mem_id
            AND e.item_version=memories.revision AND e.revoked=0)
    """, params)


def _delete_rows(user_id: str, chat_id: str | None, own_id: str | None = None, *,
                 group: bool = False) -> sqlite3.Row | None:
    forgetting = chat_id is None
    job_id = f"/peer/{user_id}" if forgetting else chat_id
    with ExitStack() as locks, closing(db.get_conn()) as conn, conn:
        has_context = not group and Path(buffer.CONTEXT_DB_PATH).is_file()
        if has_context:
            conn.execute("ATTACH DATABASE ? AS chat_context", (buffer.CONTEXT_DB_PATH,))
        conn.execute("BEGIN IMMEDIATE")
        tables = {row[0] for row in conn.execute("SELECT name FROM main.sqlite_master WHERE type='table'")}
        if "chat_deletion_cleanup" in tables:
            pending = conn.execute(
                "SELECT * FROM chat_deletion_cleanup WHERE chat_id=? AND user_id=?", (job_id, user_id),
            ).fetchone()
            if pending:
                return pending
        if group:
            known = conn.execute("""
                SELECT 1 FROM group_access a LEFT JOIN chats c USING(chat_id)
                WHERE a.chat_id=? AND (c.chat_kind IS NULL OR c.chat_kind!='private')
                AND (c.chat_kind IS NOT NULL OR a.mode!='off' OR a.options!='{}'
                     OR EXISTS(SELECT 1 FROM group_log WHERE chat_id=a.chat_id))
            """, (chat_id,)).fetchone()
        elif forgetting:
            known = peer_exists(conn, user_id)
        else:
            known = conn.execute(
                f"SELECT 1 FROM ({USER_CHATS}) WHERE chat_id=:chat_id",
                {"user_id": user_id, "chat_id": chat_id},
            ).fetchone()
        if not known:
            return None
        if "sleep_state" in tables and conn.execute(
            "SELECT 1 FROM sleep_state WHERE id=1 AND state!='awake'"
        ).fetchone():
            raise ChatDeletionConflict("Удаление доступно после завершения сна или восстановления.")

        chat_ids = _private_chats(conn, user_id, own_id) if chat_id is None else {chat_id}
        from core.groups import forgetting as group_forgetting
        memberships = group_forgetting.affected(conn, user_id) if forgetting else set()
        for target in sorted(chat_ids | memberships):
            if not locks.enter_context(try_chat_lock(target, deleting=True)):
                raise ChatDeletionConflict("Мила сейчас обрабатывает этот чат. Повторите удаление позже.")
        params = {"chat_ids": json.dumps(sorted(chat_ids)), "forgotten_user": user_id if forgetting else None}
        chat_scope = f"chat_id IN ({_CHAT_IDS})"
        if has_context:
            context_tables = {buffer._table_name(target) for target in chat_ids}
            other_chats = conn.execute(f"SELECT chat_id FROM chats WHERE chat_id NOT IN ({_CHAT_IDS})", params)
            if any(buffer._table_name(row[0]) in context_tables for row in other_chats):
                raise ChatDeletionConflict("У нескольких чатов общий буфер. Удаление остановлено.")
            if conn.execute("SELECT 1 FROM chat_context.sqlite_master WHERE name='private_summary_sources'").fetchone():
                conn.execute(f"DELETE FROM chat_context.private_summary_sources WHERE {chat_scope}", params)
            for table in context_tables:
                conn.execute(f"DROP TABLE IF EXISTS chat_context.[{table}]")

        vectors = {
            name: [row[0] for row in conn.execute(
                f"SELECT DISTINCT faiss_id FROM {name} WHERE ({scope}) AND faiss_id IS NOT NULL", params,
            )]
            for name, scope in (("memories", _MEMORY_SCOPE), ("chunks", chat_scope))
        }
        media = {row[0] for name, column in _MEDIA for row in conn.execute(
            f"SELECT {column} FROM {name} WHERE {chat_scope} AND {column}!=''", params,
        )}
        _purge_portrait_items(conn, chat_ids, params)
        if forgetting:
            group_forgetting.forget(conn, user_id, memberships)
        elif group:
            _purge_group(conn, chat_id, tables)
        else:
            _detach_private_source(conn, params)
        for name in _CHAT_TABLES:
            if name in tables:
                conn.execute(f"DELETE FROM {name} WHERE {chat_scope}", params)
        if "sleep_transaction_staging" in tables:
            # Applied rows outlive the night for diagnostics and can hold copies of the original messages.
            conn.execute(f"""
                DELETE FROM sleep_transaction_staging WHERE applied=1 AND (
                    target_table IN (SELECT 'context_buffer.chat_' || value FROM json_each(:chat_ids))
                    OR (target_table='memories' AND (
                        target_id IN (SELECT mem_id FROM memories WHERE {_MEMORY_SCOPE})
                        OR CASE WHEN json_valid(payload) THEN
                            json_extract(payload, '$.source_chat_id') IN ({_CHAT_IDS})
                            OR json_extract(payload, '$.user_id')=:forgotten_user END
                    ))
                    OR (target_table='user_portraits' AND target_id IN ({_CHAT_IDS}))
                    OR (target_table IN ('users', 'relationships') AND target_id=:forgotten_user)
                )
            """, params)
        if "presence_state" in tables:
            conn.execute(
                "UPDATE presence_state SET state='rest', focus_chat_id=NULL, focus_user_name=NULL, "
                "generation=generation+1, focus_topic_id=NULL, last_contact=NULL, "
                f"note='', updated_at=:now WHERE focus_chat_id IN ({_CHAT_IDS})",
                {**params, "now": datetime.now(timezone.utc).isoformat()},
            )
        if "action_journal" in tables:
            conn.execute(f"DELETE FROM action_journal WHERE {chat_scope}", params)
            conn.execute(f"""
                UPDATE action_journal SET prev_chat_id=NULL, prev_chat_name=NULL, prev_chat_alias=NULL,
                    prev_duration_seconds=NULL, prev_topic_id=NULL WHERE prev_chat_id IN ({_CHAT_IDS})
            """, params)
        conn.execute(f"DELETE FROM memories WHERE {_MEMORY_SCOPE}", params)
        conn.execute(f"DELETE FROM chunks WHERE {chat_scope}", params)
        conn.execute(f"DELETE FROM chats WHERE {chat_scope}", params)
        if forgetting:
            _delete_profile(conn, user_id, tables)

        # Commit the cleanup inputs with the deletion so an I/O failure can be retried.
        conn.execute("""CREATE TABLE IF NOT EXISTS chat_deletion_cleanup (
            chat_id TEXT PRIMARY KEY, user_id TEXT NOT NULL, cutoff_ns INTEGER NOT NULL,
            media TEXT NOT NULL, vectors TEXT NOT NULL, chat_ids TEXT
        )""")
        if not any(row["name"] == "chat_ids" for row in conn.execute("PRAGMA table_info(chat_deletion_cleanup)")):
            conn.execute("ALTER TABLE chat_deletion_cleanup ADD COLUMN chat_ids TEXT")
        return conn.execute(
            "INSERT INTO chat_deletion_cleanup (chat_id, user_id, cutoff_ns, media, vectors, chat_ids) "
            "VALUES (?, ?, ?, ?, ?, ?) RETURNING *",
            (job_id, user_id, time.time_ns(), json.dumps(sorted(media)), json.dumps(vectors),
             params["chat_ids"] if forgetting else None),
        ).fetchone()


def _delete_profile(conn: sqlite3.Connection, user_id: str, tables: set[str]) -> None:
    # Keep shared chat history, but remove the association with the forgotten profile.
    for name in ("chunks", "media_logs"):
        conn.execute(f"UPDATE {name} SET user_id=NULL WHERE user_id=?", (user_id,))
    for name in ("chat_members", "user_attitude_history", "relationship_progress", "sleep_message_queue"):
        if name in tables:
            conn.execute(f"DELETE FROM {name} WHERE user_id=?", (user_id,))
    conn.execute("DELETE FROM users WHERE user_id=?", (user_id,))


def _resolve_parent(path: Path) -> Path:
    return path.parent.resolve() / path.name


def _remove_media(paths: list[str]) -> None:
    if not paths:
        return
    # Stored references can point at downloaded TDLib files. Only Mila's own copies are managed here.
    roots = [Path(root).resolve() for root in (settings.MEDIA_DIR, settings.PHOTOS_DIR)]
    tdlib_roots = [Path(root).resolve() for root in (settings.TD_FILES_DIRECTORY, "data/tdlib", "data/tdlib_test_bot")]
    candidates = set()
    for raw in paths:
        path = _resolve_parent(Path(raw))
        if any(root in path.parents for root in roots) and not any(root in path.parents for root in tdlib_roots):
            candidates.update((path, path.with_suffix(".wav")))
    with closing(db.get_conn()) as conn:
        remaining = {Path(row[0]) for table, column in _MEDIA for row in conn.execute(
            f"SELECT DISTINCT {column} FROM {table} WHERE {column}!=''",
        )}
    referenced = {_resolve_parent(path) for path in remaining} | {path.resolve() for path in remaining}
    referenced |= {path.with_suffix(".wav") for path in referenced}
    for path in candidates - referenced:
        path.unlink(missing_ok=True)


def _finish_cleanup(job: sqlite3.Row) -> None:
    job_id = job["chat_id"]
    saved_chats = job["chat_ids"] if "chat_ids" in job.keys() else None
    chat_ids = set(json.loads(saved_chats)) if saved_chats else {job_id}
    for table, ids in json.loads(job["vectors"]).items():
        if not ids:
            continue
        indexer = get_indexer()
        vector = indexer.vector if table == "memories" else indexer.chunk_vector
        with vector.locked_index(), closing(db.get_conn()) as conn:
            # Legacy chunks may share a vector. Retries must also respect reused IDs.
            used = {row[0] for row in conn.execute(
                f"SELECT faiss_id FROM {table} WHERE faiss_id IN (SELECT value FROM json_each(?))",
                (json.dumps(ids),),
            )}
            if vector.remove_ids(set(ids) - used, persist=False):
                vector._write_locked()
    _remove_media(json.loads(job["media"]))
    for mtime, path in pipeline_log_files(settings.LOG_DIR):
        if mtime > job["cutoff_ns"] or path.is_symlink():
            continue
        try:
            entry = json.loads(path.read_text(encoding="utf-8"))
        except (FileNotFoundError, json.JSONDecodeError, UnicodeDecodeError):
            continue
        if not isinstance(entry, dict):
            continue
        proactive = entry.get("proactive")
        delivery = proactive.get("delivery") if isinstance(proactive, dict) else None
        target = delivery.get("target") if isinstance(delivery, dict) else None
        logged_chat = str(entry.get("chat_id") or "")
        legacy_peer_log = saved_chats and not logged_chat and str(entry.get("user_id")) == job["user_id"]
        if legacy_peer_log or chat_ids.intersection(entry.get('source_chats') or ()) or chat_ids.intersection((logged_chat, str(entry.get("reply_chat_id")), str(target))):
            path.unlink(missing_ok=True)
    with closing(db.get_conn()) as conn, conn:
        conn.execute("DELETE FROM chat_deletion_cleanup WHERE chat_id=? AND cutoff_ns=?",
                     (job_id, job["cutoff_ns"]))


def _complete_deletion(job: sqlite3.Row | None) -> bool:
    if job is None:
        return False
    try:
        if "chat_ids" in job.keys() and job["chat_ids"]:
            # Finish earlier chat-only deletions even if their chat rows are already gone.
            with closing(db.get_conn()) as conn:
                previous = conn.execute("""
                    SELECT * FROM chat_deletion_cleanup
                    WHERE user_id=? AND cutoff_ns<? AND chat_ids IS NULL
                """, (job["user_id"], job["cutoff_ns"])).fetchall()
            for chat_job in previous:
                _finish_cleanup(chat_job)
        _finish_cleanup(job)
    except Exception as exc:
        logger.exception("Could not finish chat deletion")
        raise ChatCleanupError from exc
    return True


def delete_chat(user_id: str, chat_id: str) -> bool:
    """Remove a private chat belonging to this user, or resume its pending cleanup."""
    return _complete_deletion(_delete_rows(user_id, chat_id))


def clear_group(chat_id: str) -> bool:
    """Explicitly clear one group and resume its own pending file cleanup."""
    return _complete_deletion(_delete_rows("/group", chat_id, group=True))


def disable_group(chat_id: str) -> bool:
    """Revoke future processing without deleting membership or history."""
    from core.groups import focus
    with closing(db.get_conn()) as conn, conn:
        conn.execute("BEGIN IMMEDIATE")
        from core.groups.policy import group_defaults
        row = conn.execute("SELECT version FROM group_access WHERE chat_id=? AND removed_at IS NULL", (chat_id,)).fetchone()
        if not row:
            return False
        _, epoch = group_defaults()
        focus.revoke(conn, chat_id, "disabled", journal_versions=(f"{epoch}:{row[0]}", f"{epoch}:{row[0]+1}"))
        return bool(conn.execute(
            "UPDATE group_access SET mode='off', version=version+1 WHERE chat_id=?", (chat_id,),
        ).rowcount)


def delete_peer(user_id: str) -> bool:
    """Forget the peer and erase their private history in one database operation."""
    own_id = db.get_bot_user_id()
    if user_id == own_id or user_id == "test-user" or user_id.startswith("test-user:"):
        return False
    return _complete_deletion(_delete_rows(user_id, None, own_id))


def recover_chat_deletions() -> None:
    """Retry file and index cleanup interrupted after the SQLite commit."""
    with closing(db.get_conn()) as conn:
        if not conn.execute("SELECT 1 FROM sqlite_master WHERE name='chat_deletion_cleanup'").fetchone():
            return
        jobs = conn.execute("SELECT * FROM chat_deletion_cleanup").fetchall()
    for job in jobs:
        try:
            _finish_cleanup(job)
        except Exception:
            logger.exception("Could not finish chat deletion")
