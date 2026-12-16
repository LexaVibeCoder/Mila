"""Non-plaintext cutoffs for preventing profile resurrection after a user deletion."""
from __future__ import annotations

import hashlib
import hmac
import json
import time
from contextlib import closing

from core import db
from core.groups import focus, inbox, invalidation
from core.groups.schema import add_columns
from core.groups.tokens import encoded


def install(conn):
    add_columns(conn, "group_message_meta", redacted="INTEGER NOT NULL DEFAULT 0")
    conn.executescript("""
        CREATE TABLE IF NOT EXISTS group_forget_key (
            id INTEGER PRIMARY KEY CHECK(id=1), salt BLOB NOT NULL
        );
        INSERT OR IGNORE INTO group_forget_key VALUES(1,randomblob(32));
        CREATE TABLE IF NOT EXISTS group_forget_cutoff (
            marker BLOB PRIMARY KEY, through INTEGER NOT NULL, returned INTEGER NOT NULL DEFAULT 0
        );
        CREATE TABLE IF NOT EXISTS group_forgotten_sources (
            chat_id TEXT NOT NULL, marker BLOB NOT NULL, PRIMARY KEY(chat_id,marker)
        );
    """)


def _token(conn, *parts):
    salt = conn.execute("SELECT salt FROM group_forget_key WHERE id=1").fetchone()[0]
    return hmac.digest(salt, encoded(parts).encode(), hashlib.sha256)


def cutoff(conn, peer):
    if not peer or not conn.execute("SELECT 1 FROM group_forget_cutoff LIMIT 1").fetchone():
        return None
    return conn.execute("SELECT * FROM group_forget_cutoff WHERE marker=?",
                        (_token(conn, "person", peer),)).fetchone()


def known(conn, chat, mid):
    if not mid or not conn.execute("SELECT 1 FROM group_forgotten_sources WHERE chat_id=? LIMIT 1",
                                  (chat,)).fetchone():
        return False
    return bool(conn.execute("SELECT 1 FROM group_forgotten_sources WHERE chat_id=? AND marker=?",
                             (chat, _token(conn, "source", chat, mid))).fetchone())


def permitted(conn, event):
    """Reject delayed originals, historical fetches, and direct quoted links across the fence."""
    if known(conn, event.key.chat_id, event.message_id):
        return False
    if (event.quoted or event.forwarded) and known(conn, event.key.chat_id, event.parent_id):
        return False
    boundary = cutoff(conn, event.author_id)
    return not boundary or event.sent > boundary["through"]


def contact(conn, peer, sent):
    boundary = cutoff(conn, peer)
    if not boundary:
        return True
    if not sent or sent <= boundary["through"]:
        return False
    conn.execute("UPDATE group_forget_cutoff SET returned=1 WHERE marker=?", (boundary["marker"],))
    return True


def private_contact(peer, sent):
    with closing(db.get_conn()) as conn, conn:
        return contact(conn, peer, sent)


def affected(conn, peer):
    return {row[0] for row in conn.execute("""
        SELECT chat_id FROM chat_members JOIN group_profiles USING(chat_id) WHERE user_id=:peer
        UNION SELECT chat_id FROM group_message_meta WHERE author_id=:peer OR parent_author=:peer
        UNION SELECT chat_id FROM group_inbox WHERE author_id=:peer OR json_extract(payload,'$.parent_author')=:peer
            OR EXISTS (SELECT 1 FROM json_each(payload,'$.mentions') WHERE value=:peer)
        UNION SELECT chat_id FROM memory_evidence WHERE author_id=:peer
        UNION SELECT chat_id FROM group_assessment WHERE EXISTS (SELECT 1 FROM json_each(roster) WHERE value=:peer)
    """, {"peer": peer})}


def _hide_quote(conn, chat, mid):
    """Keep the other person's original locally, but do not expose or re-extract its quoted context."""
    invalidation.revoke(conn, chat, mid, keep_original=True)
    conn.execute("""
        UPDATE group_message_meta SET redacted=1,parent_id='',parent_author=''
        WHERE chat_id=? AND message_id=?
    """, (chat, mid))
    conn.execute("DELETE FROM group_inbox WHERE chat_id=? AND message_id=?", (chat, mid))
    conn.execute("INSERT OR IGNORE INTO group_forgotten_sources VALUES(?,?)",
                 (chat, _token(conn, "source", chat, mid)))


def _group(conn, chat, peer):
    authored = {r[0] for r in conn.execute("""
        SELECT message_id FROM group_message_meta WHERE chat_id=:chat AND author_id=:peer
        UNION SELECT message_id FROM group_inbox WHERE chat_id=:chat AND author_id=:peer
        UNION SELECT message_id FROM memory_evidence WHERE chat_id=:chat AND author_id=:peer
        UNION SELECT message_id FROM group_missed WHERE chat_id=:chat AND author=:peer
    """, {"chat": chat, "peer": peer})}
    replies = list(conn.execute("""
        SELECT message_id,quoted OR forwarded FROM group_message_meta WHERE chat_id=:chat
        AND (parent_author=:peer OR parent_id IN (SELECT value FROM json_each(:source)))
        UNION SELECT message_id,json_extract(payload,'$.quoted') OR json_extract(payload,'$.forwarded')
        FROM group_inbox WHERE chat_id=:chat
        AND (json_extract(payload,'$.parent_author')=:peer OR parent_id IN (SELECT value FROM json_each(:source)))
    """, {"chat": chat, "peer": peer, "source": encoded(sorted(authored))}))
    for mid, quoted in replies:
        if mid in authored:
            continue
        if quoted:
            _hide_quote(conn, chat, mid)
            continue
        conn.execute("UPDATE group_message_meta SET parent_id='',parent_author='',direct=0 "
                     "WHERE chat_id=? AND message_id=?", (chat, mid))
        conn.execute("UPDATE group_inbox SET parent_id='',payload=json_set(payload,'$.parent_author','') "
                     "WHERE chat_id=? AND message_id=?", (chat, mid))
    for (mid, payload) in conn.execute("""
        SELECT message_id,payload FROM group_inbox WHERE chat_id=?
        AND EXISTS(SELECT 1 FROM json_each(payload,'$.mentions') WHERE value=?)
    """, (chat, peer)).fetchall():
        meta = json.loads(payload)
        meta["mentions"] = [uid for uid in meta["mentions"] if uid != peer]
        conn.execute("UPDATE group_inbox SET payload=? WHERE chat_id=? AND message_id=?",
                     (encoded(meta), chat, mid))
    for mid in authored:
        conn.execute("INSERT OR IGNORE INTO group_forgotten_sources VALUES(?,?)",
                     (chat, _token(conn, "source", chat, mid)))
        inbox.remove(conn, chat, mid)
    conn.execute("UPDATE group_sends SET parent_id='' WHERE chat_id=? "
                 "AND parent_id IN (SELECT value FROM json_each(?))", (chat, encoded(sorted(authored))))
    for row in conn.execute("""
        SELECT id FROM group_episodes WHERE chat_id=? AND EXISTS(
            SELECT 1 FROM json_each(participants) WHERE value=?)
    """, (chat, peer)).fetchall():
        invalidation.retire_episode(conn, row[0])
    conn.execute("DELETE FROM group_assessment WHERE chat_id=?", (chat,))
    conn.execute("UPDATE group_profiles SET group_class='unknown',roster_complete=0 WHERE chat_id=?", (chat,))
    conn.execute("DELETE FROM group_progress WHERE chat_id=? AND task='classification'", (chat,))
    # These capabilities may include a card, a cached nickname, or an in-flight model answer.
    focus.revoke(conn, chat, "forgotten")
    conn.execute("UPDATE group_access SET version=version+1 WHERE chat_id=?", (chat,))


def forget(conn, peer, chats):
    """Called under the same write transaction and chat leases as private profile deletion."""
    conn.execute("INSERT OR REPLACE INTO group_forget_cutoff VALUES(?,?,0)",
                 (_token(conn, "person", peer), int(time.time())))
    for chat in chats:
        _group(conn, chat, peer)
    proofs = [row[0] for row in conn.execute("""
        SELECT proof FROM memory_evidence WHERE author_id=? OR
        EXISTS (SELECT 1 FROM json_each(participants) WHERE value=?)
    """, (peer, peer))]
    invalidation.revoke_proofs(conn, proofs)
    for kind, item in conn.execute("SELECT kind,id FROM group_items WHERE subject=?", (peer,)).fetchall():
        invalidation.drop_item(conn, kind, item)
    for (mid,) in conn.execute("SELECT mem_id FROM memories WHERE user_id=?", (peer,)).fetchall():
        invalidation.drop_item(conn, "fact", mid)
    conn.execute("DELETE FROM group_exchanges WHERE peer=?", (peer,))
    conn.execute("DELETE FROM group_observations WHERE user_id=?", (peer,))
    conn.execute("DELETE FROM group_night_cards WHERE user_id=?", (peer,))
    conn.execute("DELETE FROM group_cooldowns WHERE kind='author' AND subject=?", (peer,))
    conn.execute("DELETE FROM group_bookmarks WHERE NOT EXISTS (SELECT 1 FROM group_inbox i "
                 "WHERE i.chat_id=group_bookmarks.chat_id AND i.message_id=group_bookmarks.focus_id)")
    conn.execute("UPDATE group_access_epoch SET revision=revision+1")
