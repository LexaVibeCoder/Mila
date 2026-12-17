"""Revoke proofs synchronously with a source change, independent of vector maintenance."""
from __future__ import annotations

import asyncio
import logging
import time
from contextlib import closing

from core import db
from core.events import GroupEvent
from core.groups import bookmarks, inbox, notices
from core.groups.policy import read_options

DAY = 86400
REVIEW_DAYS = 30


def archived(conn, key, mid):
    """Reconstruct only the identity needed to replace a previously displayed message."""
    row = conn.execute("""
        SELECT * FROM group_message_meta WHERE chat_id=? AND topic_id=? AND message_id=?
    """, (*key.ids, mid)).fetchone()
    if row:
        return GroupEvent(key, mid, row["author_id"], row["sent"], version=row["version"],
                          author_kind=row["author_kind"], parent_id=row["parent_id"],
                          parent_author=row["parent_author"], forwarded=bool(row["forwarded"]),
                          outgoing=bool(row["outgoing"]), automatic=bool(row["automatic"]),
                          audience_version=row["audience_version"])


def _discard_vector(conn, kind, item_id, *, chat=None, topic=None):
    # A recalled item can be outside the visible batch. Retract its saved
    # context too, including when a single audience loses its last proof.
    conn.execute("""
        DELETE FROM group_turn_details
        WHERE (? IS NULL OR (chat_id=? AND topic_id=?)) AND EXISTS (
            SELECT 1 FROM json_each(grants)
            WHERE json_extract(value,'$[0]')=? AND json_extract(value,'$[1]')=?)
    """, (chat, chat, topic, kind, item_id))
    for table in ("group_vectors", "group_index_jobs"):
        sql = f"DELETE FROM {table} WHERE kind=? AND item_id=?"
        args = [kind, item_id]
        if chat is not None:
            sql += " AND chat_id=? AND topic_id=?"
            args.extend((chat, topic))
        conn.execute(sql, args)


def drop_item(conn, kind, item_id):
    """Remove a group-only derivative. A separate private confirmation survives."""
    _discard_vector(conn, kind, item_id)
    conn.execute("DELETE FROM memory_evidence WHERE item_kind=? AND item_id=?", (kind, item_id))
    if kind == "fact":
        for (pid,) in conn.execute("SELECT item_id FROM group_portrait_inputs WHERE mem_id=?",
                                   (item_id,)).fetchall():
            drop_item(conn, "portrait", pid)
        conn.execute("DELETE FROM memories WHERE mem_id=? AND private_origin=0", (item_id,))
        conn.execute("UPDATE memories SET replaces_id=NULL WHERE replaces_id=?", (item_id,))
    else:
        conn.execute("DELETE FROM group_items WHERE id=? AND kind=?", (item_id, kind))
        conn.execute("UPDATE group_items SET replaces=NULL WHERE replaces=?", (item_id,))


def revoke_proofs(conn, proofs):
    """One broken link invalidates the entire proof, never an unrelated independent proof."""
    touched = set()
    for proof in set(proofs):
        touched.update(tuple(row) for row in conn.execute("""
            SELECT DISTINCT item_kind,item_id,chat_id,topic_id FROM memory_evidence WHERE proof=?
        """, (proof,)))
        conn.execute("DELETE FROM memory_evidence WHERE proof=?", (proof,))
    for kind, item, chat, topic in touched:
        if not conn.execute("""
            SELECT 1 FROM memory_evidence WHERE item_kind=? AND item_id=? AND chat_id=?
            AND topic_id=? AND revoked=0
        """, (kind, item, chat, topic)).fetchone():
            _discard_vector(conn, kind, item, chat=chat, topic=topic)
        if not conn.execute("SELECT 1 FROM memory_evidence WHERE item_kind=? AND item_id=? AND revoked=0",
                            (kind, item)).fetchone():
            drop_item(conn, kind, item)


def retire_episode(conn, episode_id):
    """Release every covered sibling for re-segmentation. Never revive a superseded plan."""
    for kind, item in conn.execute("SELECT kind,id FROM group_items WHERE episode_id=?", (episode_id,)).fetchall():
        drop_item(conn, kind, item)
    conn.execute("DELETE FROM group_progress WHERE item_id=?", (episode_id,))
    conn.execute("DELETE FROM group_episode_retry WHERE episode_id=?", (episode_id,))
    conn.execute("UPDATE group_episodes SET previous_id=NULL,gap=1 WHERE previous_id=?", (episode_id,))
    conn.execute("DELETE FROM group_episodes WHERE id=?", (episode_id,))


def _discard_original(conn, chat, mid, *, keep_original=False):
    conn.execute("""
        DELETE FROM group_turn_details WHERE chat_id=? AND EXISTS(
            SELECT 1 FROM json_each(sources) WHERE json_extract(value,'$[0]')=?)
    """, (chat, mid))
    row = conn.execute("SELECT chunk_id FROM group_message_meta WHERE chat_id=? AND message_id=?",
                       (chat, mid)).fetchone()
    if row:
        _discard_vector(conn, "message", row[0])
        if keep_original:
            conn.execute("DELETE FROM group_exchanges WHERE incoming=? OR outgoing=?", (row[0], row[0]))
        else:
            conn.execute("DELETE FROM chunks WHERE chunk_id=?", (row[0],))
    for (nid,) in conn.execute("SELECT id FROM group_notices WHERE chat_id=? AND message_id=?",
                               (chat, mid)).fetchall():
        notices._drop(conn, nid)
    for table in ("group_missed", "group_night_sources", "group_seen"):
        conn.execute(f"DELETE FROM {table} WHERE chat_id=? AND message_id=?", (chat, mid))


def revoke(conn, chat, mid, *, keep_original=False):
    """For a known edit or deletion, not planned archive expiry."""
    episodes = [r[0] for r in conn.execute("""
        SELECT episode_id FROM group_episode_sources WHERE chat_id=? AND message_id=?
    """, (chat, mid))]
    for eid in episodes:
        retire_episode(conn, eid)
    if episodes:
        conn.execute("DELETE FROM group_assessment WHERE chat_id=?", (chat,))
        conn.execute("UPDATE group_profiles SET group_class='unknown' WHERE chat_id=?", (chat,))
        conn.execute("DELETE FROM group_progress WHERE chat_id=? AND task='classification'", (chat,))
    proofs = [r[0] for r in conn.execute("SELECT proof FROM memory_evidence WHERE chat_id=? AND message_id=?",
                                        (chat, mid))]
    revoke_proofs(conn, proofs)
    _discard_original(conn, chat, mid, keep_original=keep_original)
    # A staged candidate can contain a paraphrase. Redact only operations using this source.
    if conn.execute("SELECT 1 FROM sqlite_master WHERE name='sleep_transaction_staging'").fetchone():
        conn.execute("""
            UPDATE sleep_transaction_staging SET payload='{"retired":true}'
            WHERE applied=0 AND target_table='group_reflection' AND json_valid(payload) AND (
                (operation_type='fragment' AND json_extract(payload,'$.fragment.chat')=?
                AND EXISTS (SELECT 1 FROM json_each(payload,'$.fragment.rows')
                    WHERE json_extract(value,'$[0]')=?))
                OR (operation_type='classification' AND target_id=?))
        """, (chat, mid, chat))


def known(conn, chat, mid):
    """An ID can outlive the short incoming buffer or an operator's change of mode."""
    for table in ("group_message_meta", "memory_evidence", "group_episode_sources", "group_missed"):
        row = conn.execute(f"SELECT topic_id FROM {table} WHERE chat_id=? AND message_id=?",
                           (chat, mid)).fetchone()
        if row:
            return row[0]
    return None


def _expire(conn, chat, mid, now):
    """Keep only already approved, time-limited evidence, with no copy of raw content."""
    proofs = set()
    for row in conn.execute("""
        SELECT * FROM memory_evidence WHERE chat_id=? AND message_id=? AND retained=0
    """, (chat, mid)).fetchall():
        kind, item = row["item_kind"], row["item_id"]
        accepted = (not row["revoked"] and row["scope"] != "sensitive"
                    and (row["valid_until"] is None or row["valid_until"] > now))
        if kind == "fact":
            accepted = accepted and conn.execute("""
                SELECT 1 FROM memories WHERE mem_id=? AND revision=? AND fact_status='current'
                AND (confidence_verified=1 OR private_origin=1)
            """, (item, row["item_version"])).fetchone()
        else:
            accepted = accepted and conn.execute("""
                SELECT 1 FROM group_items WHERE id=? AND version=? AND status IN ('open','current')
                AND (valid_until IS NULL OR valid_until>?)
            """, (item, row["item_version"], now)).fetchone()
        if not accepted:
            proofs.add(row["proof"])
        else:
            until = min(row["valid_until"] or float("inf"), now+REVIEW_DAYS*DAY)
            conn.execute("""
                UPDATE memory_evidence SET retained=1,valid_until=?
                WHERE proof=? AND chat_id=? AND message_id=?
            """, (until, row["proof"], chat, mid))
    revoke_proofs(conn, proofs)
    _discard_original(conn, chat, mid)
    conn.execute("DELETE FROM group_inbox WHERE chat_id=? AND message_id=?", (chat, mid))
    conn.execute("""
        UPDATE group_episode_sources SET covered=0 WHERE chat_id=? AND message_id=?
    """, (chat, mid))


def prune(conn, *, now=None, limit=100):
    """A bounded maintenance pass. In-flight sources are exempt until their lease ends."""
    now = time.time() if now is None else now
    total = 0
    for access in conn.execute("SELECT * FROM group_access").fetchall():
        chat = access["chat_id"]
        cutoff = now - read_options(access).archive_days * DAY
        for (mid,) in conn.execute("""
            SELECT message_id FROM group_message_meta m WHERE chat_id=? AND shown<=?
            AND NOT EXISTS (SELECT 1 FROM group_holds h WHERE h.chat_id=m.chat_id
                AND h.message_id=m.message_id AND h.until>?)
            AND NOT EXISTS (SELECT 1 FROM group_night_sources s WHERE s.chunk_id=m.chunk_id)
            ORDER BY shown LIMIT ?
        """, (chat, cutoff, now, limit-total)).fetchall():
            _expire(conn, chat, mid, now)
            total += 1
        if total >= limit:
            break
    expired = [r[0] for r in conn.execute("SELECT proof FROM memory_evidence WHERE valid_until<=? LIMIT ?",
                                         (now, limit))]
    revoke_proofs(conn, expired)
    conn.execute("DELETE FROM group_observations WHERE last_seen<?", (now-14*DAY,))
    conn.execute("DELETE FROM group_missed WHERE received<?", (now-12*3600,))
    for eid, in conn.execute("""
        SELECT id FROM group_episodes e WHERE NOT EXISTS (
            SELECT 1 FROM group_episode_sources s JOIN group_message_meta m
            ON m.chat_id=s.chat_id AND m.message_id=s.message_id WHERE s.episode_id=e.id)
        AND NOT EXISTS (SELECT 1 FROM group_items i WHERE i.episode_id=e.id) LIMIT ?
    """, (limit,)).fetchall():
        retire_episode(conn, eid)
    return total


def maintain():
    from core.groups import audit
    with closing(db.get_conn()) as conn, conn:
        conn.execute("BEGIN IMMEDIATE")
        audit.prune(conn, time.time())
        inbox.prune(conn)
        bookmarks.prune(conn)
        return prune(conn)


async def run(controller):
    while not controller.stopped:
        try:
            if await asyncio.to_thread(maintain) == 100:
                await asyncio.sleep(.2)
                continue
        except Exception as exc:
            logging.getLogger(__name__).error("Archive maintenance deferred (%s)", type(exc).__name__)
        await asyncio.sleep(600)
