"""Versioned group access. An operator must enable both the account and the chat."""

from __future__ import annotations

import json
import sqlite3
import time
from contextlib import closing, nullcontext
from dataclasses import dataclass
from typing import Literal

from pydantic import BaseModel, ConfigDict, Field, field_validator, model_validator

from core import db
from core.events import ConversationKey, GroupRoute

Mode = Literal["off", "shadow", "active"]
Provider = Literal["liquid", "main", "night", "embeddings", "reranker", "media"]


class Limits(BaseModel):
    """Optional daily caps: None is unbounded, zero deliberately stops requests."""

    model_config = ConfigDict(extra="forbid", strict=True, allow_inf_nan=False)
    liquid: int | None = Field(default=None, ge=0, le=100000)
    main: int | None = Field(default=None, ge=0, le=10000)
    night: int | None = Field(default=None, ge=0, le=10000)
    embeddings: int | None = Field(default=None, ge=0, le=10000)
    reranker: int | None = Field(default=None, ge=0, le=10000)
    media: int | None = Field(default=None, ge=0, le=10000)
    usd: float | None = Field(default=None, ge=0, le=10000)


class GroupDefaults(BaseModel):
    """Upper bound on what explicitly configured groups may do."""

    model_config = ConfigDict(extra="forbid", strict=True)
    mode: Mode = "off"
    external: bool = False
    auto_add: bool = False
    decision_model: str = Field(default="liquid/d1.3-ultra", min_length=1, max_length=160,
                                pattern=r"^[a-zA-Z0-9._:/-]+$")


class GroupOptions(BaseModel):
    """Operator settings, separate from data observed in Telegram."""

    model_config = ConfigDict(extra="forbid", strict=True, allow_inf_nan=False)
    mode: Mode = "off"
    topics: list[str] = Field(default_factory=lambda: ["0"], max_length=256)
    providers: list[Provider] = Field(default_factory=list, max_length=6)
    initiative: bool = False
    sends_per_minute: int | None = Field(default=None, ge=0, le=60)
    mute_until: float = Field(default=0, ge=0, le=253402300799)
    limits: Limits = Field(default_factory=Limits)
    archive_days: int = Field(default=30, ge=1, le=365)
    diagnostic_days: int = Field(default=7, ge=1, le=90)

    @model_validator(mode="before")
    @classmethod
    def discard_legacy_journal_switch(cls, value):
        """Old rows and clients may send this retired flag. It never disables logging."""
        if isinstance(value, dict) and isinstance(value.get("journal_details"), bool):
            return {k: v for k, v in value.items() if k != "journal_details"}
        return value

    @field_validator("topics")
    @classmethod
    def validate_topics(cls, values: list[str]) -> list[str]:
        if any(not t.isascii() or not t.isdecimal() or len(t) > 10 or
               str(int(t)) != t or int(t) > 2147483647 for t in values):
            raise ValueError("Invalid forum topic")
        return list(dict.fromkeys(values))


@dataclass(frozen=True, slots=True)
class Policy:
    """Snapshot for a single operation. Compare again after every await."""

    key: ConversationKey
    mode: Mode
    version: str
    muted: bool
    providers: frozenset[str]
    options: GroupOptions
    decision_model: str
    first_message: int = 0  # Verified auto-enrollment boundary; manual groups have no cutoff.

    @property
    def active(self) -> bool:
        return self.mode == "active" and not self.muted

    def permits(self, provider: Provider) -> bool:
        """Shadow can simulate decisions, never archive or process nightly data."""
        return (not self.muted and provider in self.providers and
                (self.mode == "active" or self.mode == "shadow" and provider in ("liquid", "main")))

    def current(self, *, conn=None, now: float | None = None) -> bool:
        """Even toggling off and back on invalidates this snapshot."""
        return self == policy_for(self.key, conn=conn, now=now)


def group_defaults() -> tuple[GroupDefaults, str]:
    """Fail closed if a file replacement is unreadable or has invalid settings."""
    from Mila_observatory.runtime import runtime_config

    try:
        values, version = runtime_config.group_defaults()
        return GroupDefaults.model_validate(values), version
    except (ValueError, TypeError, OSError, AttributeError):
        return GroupDefaults(), "disabled"


def participation_options(topic: str = "0") -> GroupOptions:
    """Initial explicitly added group, with optional services disabled unless selected."""
    return GroupOptions(mode="active", topics=[topic], providers=["liquid", "main"], initiative=True)


def discovery_version(key: ConversationKey, sent: int) -> str | None:
    """Only unconfigured groups may enter Telegram membership verification."""
    defaults, version = group_defaults()
    if not defaults.auto_add or defaults.mode != "active":
        return None
    from Mila_observatory.runtime import runtime_config

    since = runtime_config.get("group_auto_since")
    # TDLib can replay a queued update on reconnect. A message older than the
    # last explicit opt-in (or in the same one-second clock bucket) cannot enroll a group.
    if type(since) is not int or type(sent) is not int or sent <= since:
        return None
    with closing(db.get_conn()) as conn:
        return None if conn.execute(
            "SELECT 1 FROM group_access WHERE chat_id=?", (key.chat_id,)).fetchone() else version


def admit_discovered(route: GroupRoute, message_id: str, expected: str) -> Policy | None:
    """Register only a verified incoming route. Stops and explicit topic lists always win."""
    from core.groups.schema import bind_route

    if route.kind not in {"basic_group", "supergroup", "forum"} or not message_id.isdecimal():
        return None
    chat, topic = route.key.ids
    with closing(db.get_conn()) as conn, conn:
        conn.execute("BEGIN IMMEDIATE")
        defaults, current = group_defaults()
        if not (defaults.mode == "active" and defaults.auto_add and current == expected):
            return None
        # A concurrent *first* auto-enrollment may share its verified route.
        # A manual edit, removal or restoration is a different authorization epoch.
        existing = conn.execute("SELECT version,auto_first_message,removed_at FROM group_access WHERE chat_id=?",
                                (chat,)).fetchone()
        if existing:
            if existing["version"] != 1 or not existing["auto_first_message"] or existing["removed_at"] is not None:
                return None
            return policy_for(route.key, conn=conn)
        if conn.execute("SELECT 1 FROM sqlite_master WHERE name='chat_deletion_cleanup'").fetchone() and conn.execute(
                "SELECT 1 FROM chat_deletion_cleanup WHERE chat_id=?", (chat,)).fetchone():
            return None
        # bind_route rejects a private/stale identity and rolls back both records on error.
        bind_route(conn, route)
        options = participation_options(topic)
        conn.execute("INSERT INTO group_access(chat_id, mode, options, auto_first_message) VALUES(?,?,?,?)",
                     (chat, options.mode, options.model_dump_json(exclude={"mode"}), message_id))
        return policy_for(route.key, conn=conn)


def configure_group(chat_id: str, options: GroupOptions, *, expected_version: int | None = None) -> int:
    """Save explicit pre-authorization, without adding a chat or a participant."""
    if (not chat_id or not chat_id.lstrip("-").isascii() or not chat_id.lstrip("-").isdecimal()
            or len(chat_id) > 20 or str(int(chat_id)) != chat_id or not 0 < abs(int(chat_id)) < 2**63):
        raise ValueError("Invalid chat ID")
    with closing(db.get_conn()) as conn, conn:
        conn.execute("BEGIN IMMEDIATE")
        if conn.execute("SELECT 1 FROM chats WHERE chat_id=? AND chat_kind='private'", (chat_id,)).fetchone():
            raise ValueError("Private chat")
        if (options.mode != "off" and conn.execute(
                "SELECT 1 FROM sqlite_master WHERE name='chat_deletion_cleanup'").fetchone()
                and conn.execute("SELECT 1 FROM chat_deletion_cleanup WHERE chat_id=?",
                                 (chat_id,)).fetchone()):
            raise ValueError("Group cleanup is pending")
        row = conn.execute("SELECT * FROM group_access WHERE chat_id=?", (chat_id,)).fetchone()
        if row and row["removed_at"] is not None:
            raise ValueError("Group removed")
        if expected_version is not None and (row["version"] if row else 0) != expected_version:
            raise ValueError("Access changed")
        if row:
            from core.groups import focus
            reason = "muted" if options.mute_until > time.time() else "policy_changed"
            old = read_options(row)
            # Do not destroy history on a settings edit. If visibility narrowed,
            # only still-authorized topics receive the new read epoch.
            scope = tuple(options.topics) if set(old.providers) <= set(options.providers) else ()
            _, epoch = group_defaults()
            version = row["version"]
            focus.revoke(conn, chat_id, reason, journal_versions=(f"{epoch}:{version}", f"{epoch}:{version+1}"),
                         readable_topics=scope)
        return conn.execute("""
            INSERT INTO group_access(chat_id, mode, options) VALUES(?,?,?)
            ON CONFLICT(chat_id) DO UPDATE SET mode=excluded.mode, options=excluded.options,
                version=version+1 RETURNING version
        """, (chat_id, options.mode, options.model_dump_json(exclude={"mode"}))).fetchone()[0]


def remove_group(chat_id: str, expected_version: int) -> int:
    """Hide a group and revoke live access; retain its identity, settings and journal.

    Keeping the disabled registry row also fences auto-enrollment. No Telegram
    operation or destructive history cleanup belongs to this operator action.
    """
    from core.groups import focus

    with closing(db.get_conn()) as conn, conn:
        conn.execute("BEGIN IMMEDIATE")
        row = conn.execute("""
            SELECT a.* FROM group_access a LEFT JOIN chats c USING(chat_id)
            WHERE a.chat_id=? AND (c.chat_kind IS NULL OR c.chat_kind!='private')
        """, (chat_id,)).fetchone()
        if not row:
            raise KeyError("Unknown group")
        if row["version"] != expected_version:
            raise ValueError("Access changed")
        if row["removed_at"] is not None:
            raise KeyError("Group removed")
        _, epoch = group_defaults()
        version = row["version"]
        focus.revoke(conn, chat_id, "removed",
                     journal_versions=(f"{epoch}:{version}", f"{epoch}:{version+1}"))
        conn.execute("""
            UPDATE group_access SET removed_at=?, removed_mode=mode, mode='off', version=version+1
            WHERE chat_id=? AND version=?
        """, (time.time(), chat_id, version))
        return version+1


def restore_group(chat_id: str, expected_version: int) -> int:
    """Explicit, versioned restoration of the previous mode and unchanged settings."""
    from core.groups import focus

    with closing(db.get_conn()) as conn, conn:
        conn.execute("BEGIN IMMEDIATE")
        row = conn.execute("""
            SELECT a.* FROM group_access a LEFT JOIN chats c USING(chat_id)
            WHERE a.chat_id=? AND (c.chat_kind IS NULL OR c.chat_kind!='private')
        """, (chat_id,)).fetchone()
        if not row or row["removed_at"] is None:
            raise KeyError("Unknown removed group")
        if row["version"] != expected_version:
            raise ValueError("Access changed")
        if conn.execute("SELECT 1 FROM sqlite_master WHERE name='chat_deletion_cleanup'").fetchone() and conn.execute(
                "SELECT 1 FROM chat_deletion_cleanup WHERE chat_id=?", (chat_id,)).fetchone():
            raise ValueError("Group cleanup pending")
        # Fail closed on malformed stored settings, rather than broadening permissions.
        options = GroupOptions(mode=row["removed_mode"], **json.loads(row["options"]))
        _, epoch = group_defaults()
        focus.revoke(conn, chat_id, "policy_changed",
                     journal_versions=(f"{epoch}:{expected_version}", f"{epoch}:{expected_version+1}"))
        conn.execute("""
            UPDATE group_access SET removed_at=NULL, removed_mode=NULL, mode=?, version=version+1
            WHERE chat_id=? AND version=?
        """, (options.mode, chat_id, expected_version))
        return expected_version+1


def resume_topic(key: ConversationKey, expected_version: int) -> int:
    """Release a topic-level stop only on an explicit, current operator decision."""
    from core.groups import focus

    with closing(db.get_conn()) as conn, conn:
        conn.execute("BEGIN IMMEDIATE")
        if not conn.execute("DELETE FROM group_boundaries WHERE chat_id=? AND topic_id=?", key.ids).rowcount:
            raise ValueError("No restriction")
        row = conn.execute("UPDATE group_access SET version=version+1 WHERE chat_id=? AND version=? AND removed_at IS NULL "
                           "RETURNING version", (key.chat_id, expected_version)).fetchone()
        if not row:
            raise ValueError("Access changed")
        _, epoch = group_defaults()
        focus.revoke(conn, key.chat_id, "policy_changed",
                     journal_versions=(f"{epoch}:{expected_version}", f"{epoch}:{row[0]}"))
        return row[0]


def read_options(row) -> GroupOptions:
    """Deserialize only validated permissions. Old or corrupt rows cannot enable access."""
    try:
        return GroupOptions(mode=row["mode"], **json.loads(row["options"]))
    except (TypeError, ValueError):
        return GroupOptions()


def policy_for(key: ConversationKey, *, conn: sqlite3.Connection | None = None,
               now: float | None = None) -> Policy | None:
    """Resolve the most restrictive policy, before recording any group event."""
    defaults, version = group_defaults()
    if defaults.mode == "off":
        return None
    with closing(db.get_conn()) if conn is None else nullcontext(conn) as current:
        row = current.execute("SELECT * FROM group_access WHERE chat_id=?", (key.chat_id,)).fetchone()
        boundary = current.execute("SELECT changed FROM group_boundaries WHERE chat_id=? AND topic_id=?",
                                   key.ids).fetchone()
    if not row or row["removed_at"] is not None:
        return None
    options = read_options(row)
    if options.mode == "off" or key.topic_id not in options.topics:
        return None
    mode = "shadow" if "shadow" in (defaults.mode, options.mode) else "active"
    if boundary:
        version = f"{version}:stop:{boundary[0]}"
    muted = bool(boundary) or options.mute_until > (time.time() if now is None else now)
    return Policy(key, mode, f"{version}:{row['version']}", muted,
                  frozenset(options.providers if defaults.external else ()), options,
                  defaults.decision_model, int(row['auto_first_message'] or 0))


def known_group_topics(conn):
    """Only bound routes under active configuration; callers recheck per-topic policy."""
    defaults, _ = group_defaults()
    if defaults.mode != "active" or not defaults.external:
        return []
    return conn.execute("""
        SELECT c.chat_id,t.topic_id,t.name,a.alias,c.chat_kind,p.telegram_group_id,c.chat_name FROM chats c
        JOIN group_profiles p USING(chat_id) JOIN group_topics t USING(chat_id)
        JOIN chat_aliases a USING(chat_id) JOIN group_access g USING(chat_id)
        WHERE c.chat_kind IN ('basic_group','supergroup','forum') AND g.mode='active' AND g.removed_at IS NULL
        AND NOT EXISTS (SELECT 1 FROM group_profiles n WHERE n.migrated_from=c.chat_id)
        ORDER BY a.alias,t.topic_id
    """).fetchall()


def visible_group_aliases() -> list[str]:
    """Known, active, main-authorized groups for private orientation only."""
    with closing(db.get_conn()) as conn:
        aliases = set()
        for row in known_group_topics(conn):
            if row["alias"] in aliases:
                continue
            policy = policy_for(ConversationKey(row["chat_id"], row["topic_id"]), conn=conn)
            if policy and policy.active and policy.permits("main"):
                aliases.add(row["alias"])
        return sorted(aliases)
