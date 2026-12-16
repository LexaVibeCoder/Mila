"""Short, synchronous SQLite scopes, with a separate volatile database for shadow."""

import sqlite3
from contextlib import closing, contextmanager

from core import db
from core.groups import bookmarks, inbox, notices
from core.groups.policy import Policy


class Stores:
    """Shadow buffers never share tables, IDs or foreign keys with live conversations."""

    def __init__(self):
        self.shadow: dict[str, tuple[str, sqlite3.Connection]] = {}
        self.policies: dict[str, Policy] = {}
        self._next_prune = 0

    @contextmanager
    def open(self, policy: Policy, *, write: bool = False):
        """Do not await in this scope. Check current permissions in the transaction."""
        if policy.mode == "shadow":
            chat = policy.key.chat_id
            previous = self.shadow.get(chat)
            if not previous or previous[0] != policy.version:
                if previous:
                    previous[1].close()
                conn = sqlite3.connect(":memory:")
                conn.row_factory = sqlite3.Row
                conn.execute("PRAGMA foreign_keys=ON")
                inbox.install(conn)
                bookmarks.install(conn)
                notices.install(conn)
                self.shadow[chat] = (policy.version, conn)
                self.policies[chat] = policy
            conn = self.shadow[chat][1]
            with conn:
                yield conn
        else:
            with closing(db.get_conn()) as conn, conn:
                if write:
                    conn.execute("BEGIN IMMEDIATE")
                yield conn

    def discard_stale(self, conn):
        """Release volatile buffers after a cross-process settings change."""
        for chat, policy in list(self.policies.items()):
            if not policy.current(conn=conn):
                self.shadow.pop(chat)[1].close()
                del self.policies[chat]

    def prune(self, now):
        """Quiet shadow groups must age out even when no new event triggers admission."""
        if now < self._next_prune:
            return
        self._next_prune = now + 60
        for chat, (_, conn) in list(self.shadow.items()):
            with conn:
                conn.execute("DELETE FROM group_notices WHERE expires<=?", (now,))
                conn.execute("DELETE FROM group_cooldowns WHERE until<=?", (now,))
                bookmarks.prune(conn, now)
                inbox.prune(conn, now=now)
            if not conn.execute("SELECT 1 FROM group_receipts UNION ALL SELECT 1 FROM group_inbox LIMIT 1").fetchone():
                self.shadow.pop(chat)[1].close()
                del self.policies[chat]

    def close(self):
        """Discard all volatile data on shutdown."""
        for _, connection in self.shadow.values():
            connection.close()
        self.shadow.clear()
        self.policies.clear()
