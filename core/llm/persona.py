"""System prompt assembly for Mila.

Prompt text lives in ``core/llm/prompts/`` grouped by folders:
- persona/      — who Mila is, always included (static, cacheable)
- relationship/ — tier line for the current user (dynamic)
- context/      — header, needs, diary block, session, history note
- diary/        — diary guide (static)
- states/       — behavior for the CURRENT presence state only
  (rest.md / dialog.md / working.md — exactly one is included)

Rule: the model sees only what she needs right now. Rest never sees
dialog JSON rules; dialog never sees rest transition rules beyond
the foreign-notification case.
"""

from contextlib import closing
from datetime import datetime, timedelta, timezone
from functools import lru_cache
from pathlib import Path
from sqlite3 import OperationalError

from core.action_journal import get_journal_context
from core.local_time import now_local
from core.memory.portraits import portrait_context
from core.relationships import incoming_count, relationship_tier
from core.db import get_conn, get_recent_chunks, get_chat_alias
from core.diary.manager import get_today_diary_context
from core.needs.tracker import get_tracker as get_needs_tracker

PROMPTS_DIR = Path(__file__).resolve().parent / "prompts"


def _load(name: str) -> str:
    """Load a prompt fragment by relative path without extension.

    e.g. _load("persona/voice") -> prompts/persona/voice.md.
    Falls back to the old flat layout for backward compat.
    """
    path = PROMPTS_DIR / f"{name}.md"
    if not path.is_file():
        flat = PROMPTS_DIR / f"{name.upper()}.md"
        if flat.is_file():
            path = flat
        else:
            raise FileNotFoundError(f"Prompt fragment not found: {name}")
    return path.read_text(encoding="utf-8").strip()


# Every speaking mode shares this exact prefix. Personal records are turn data.
_STATIC_PERSONA = (
    "persona/identity", "persona/shared", "persona/voice", "persona/prefs",
    "persona/bio", "persona/closeness", "persona/banned", "persona/memory",
    "persona/style", "persona/no_roleplay",
)

# Mapping of old flat names -> new paths (for custom_persona checks etc.)
LEGACY_MAP = {
    "MILA_PREFERENCES": "persona/prefs",
    "MILA_BIO": "persona/bio",
    "IDENTITY": "persona/identity",
    "CLOSENESS_TIERS": "persona/closeness",
    "VOICE_MECHANICS": "persona/voice",
    "BANNED_AI_ISMS": "persona/banned",
    "MEMORY_HONESTY": "persona/memory",
    "STYLE_STABILITY": "persona/style",
    "NO_ROLEPLAY": "persona/no_roleplay",
    "DIARY_GUIDE": "diary/guide",
    "SILENT_MODE": "context/history_note",
    "HEADER": "context/header",
    "NEEDS_BLOCK": "context/needs",
    "DIARY_BLOCK": "context/diary_block",
    "SESSION_BLOCK": "context/session",
    "SESSION_TIME": "context/session_time",
    "RELATIONSHIP_BLOCK": "relationship/block",
    "RELATIONSHIP_FRIEND": "relationship/friend",
    "RELATIONSHIP_ACQUAINTANCE_WARM": "relationship/acq_warm",
    "RELATIONSHIP_ACQUAINTANCE_COLD": "relationship/acq_cold",
    "RELATIONSHIP_STRANGER_COLD": "relationship/stranger",
    "RELATIONSHIP_NEUTRAL": "relationship/neutral",
}

REL_MAP = {
    "RELATIONSHIP_FRIEND": "relationship/friend",
    "RELATIONSHIP_ACQUAINTANCE_WARM": "relationship/acq_warm",
    "RELATIONSHIP_ACQUAINTANCE_COLD": "relationship/acq_cold",
    "RELATIONSHIP_STRANGER_COLD": "relationship/stranger",
    "RELATIONSHIP_NEUTRAL": "relationship/neutral",
}


def load_prompt(name: str) -> str:
    """Public loader with legacy-name support."""
    return _load(LEGACY_MAP.get(name, name))


def _needs_block() -> str:
    try:
        summary = get_needs_tracker().get_needs_summary()
    except Exception:
        return ""
    return _load("context/needs").replace("{needs_summary}", summary)


def build_acting_prompt(*modes: str, target_chat=None, target_topic=None, activity_out=None, include_activity=True) -> str:
    """One trusted activity projection, including the first self-selected group turn."""
    from core.action_journal import append_activity,escape_activity_markers
    clock = _load("context/clock").replace("{now}", now_local().strftime("%Y-%m-%d %H:%M"))
    try:
        journal = get_journal_context(target_chat=target_chat,target_topic=target_topic) if include_activity else ""
    except OperationalError:
        journal = ""
    base="\n\n".join(filter(None,(_get_static_prompt_prefix(),clock,_needs_block(),*map(_load,modes))))
    if activity_out is not None:
        # Budgeting callers receive an independent base and own facts.
        activity_out["self_activity"]=journal
        return escape_activity_markers(base)
    return append_activity(base,journal)


def daily_memory(journal: str | None = None, diary: str | None = None) -> dict[str, str]:
    """Diary remains private data, never a system instruction. Journal is separate."""
    if diary is None:
        try:
            diary = get_today_diary_context()
        except OperationalError:
            diary = ""
    return {"diary": diary} if diary else {}


def private_relationship(user_id: str) -> str:
    """Render the sender's own relationship for a private interruption."""
    return _get_profile_context(user_id)[1]


def _format_time_delta(delta: timedelta) -> str:
    total_minutes = int(delta.total_seconds() // 60)
    days = total_minutes // (60 * 24)
    hours = (total_minutes % (60 * 24)) // 60
    minutes = total_minutes % 60
    if days > 0:
        return f"{days} days {hours} hours {minutes} minutes"
    elif hours > 0:
        return f"{hours} hours {minutes} minutes"
    else:
        return f"{minutes} minutes"


def _get_profile_context(user_id: str, name_override: str | None = None,
                         session_incoming_count: int | None = None) -> tuple[str, str, str]:
    user = {}
    if session_incoming_count is None:
        with closing(get_conn()) as conn:
            profile = conn.execute("SELECT preferred_name, user_name, sentiment, relationship_type "
                                   "FROM users WHERE user_id=?", (user_id,)).fetchone()
            count = incoming_count(conn, user_id)
        user = dict(profile) if profile else {}
    else:
        count = session_incoming_count
    user_name = name_override or user.get("preferred_name") or user.get("user_name") or "user"
    now = now_local().strftime("%Y-%m-%d %H:%M")
    tier = relationship_tier(user.get("sentiment") or 0, user.get("relationship_type"), count)
    relationship = _load(f"relationship/{tier.template}").replace("{user_name}", user_name)
    return user_name, relationship, now


def _get_session_time_info(chat_id: str, my_user_id: str) -> str:
    chunks = get_recent_chunks(chat_id, limit=50)
    now_dt = datetime.now(timezone.utc)
    for chunk in reversed(chunks):
        if chunk.get("user_id") == my_user_id and chunk.get("time_start"):
            last_ai_time_raw = chunk["time_start"]
            try:
                if isinstance(last_ai_time_raw, str):
                    if 'T' in last_ai_time_raw:
                        last_ai_dt = datetime.fromisoformat(last_ai_time_raw)
                    else:
                        last_ai_dt = datetime.strptime(last_ai_time_raw, '%Y-%m-%d %H:%M:%S')
                else:
                    last_ai_dt = last_ai_time_raw
                if isinstance(last_ai_dt, datetime) and last_ai_dt.tzinfo is None:
                    last_ai_dt = last_ai_dt.replace(tzinfo=timezone.utc)
                delta = now_dt - last_ai_dt
                total_seconds = delta.total_seconds()
                if total_seconds < 30:
                    return ""
                formatted = _format_time_delta(delta)
                return _load("context/session_time").replace("{formatted}", formatted)
            except (ValueError, TypeError):
                continue
    return ""


def _get_presence_state() -> dict:
    try:
        from core.presence import get_presence
        return get_presence()
    except Exception:
        return {"state": "rest", "focus_chat_id": None,
                "focus_user_name": None, "note": "", "updated_at": None}


@lru_cache(maxsize=1)
def _get_static_prompt_prefix() -> str:
    return "\n\n---\n\n".join(_load(name) for name in _STATIC_PERSONA)


def _load_state_block(state: str, chat_id: str | None = None) -> str:
    """Exactly one state file. Unknown states fall back to rest."""
    name = state if state in ("rest", "dialog", "working") else "rest"
    text = _load(f"states/{name}")
    return text.replace("{chat_id}", str(chat_id or ""))


def build_main_llm_system_prompt(user_id: str, chat_id: str = None, my_user_id: str = None,
                                 presence: dict | None = None,
                                 journal_context: str | None = None,
                                 notification_chat_id: str | None = None,
                                 notification_user_id: str | None = None,
                                 diary_context_override: str | None = None,
                                 session_incoming_count: int | None = None,
                                 include_portraits: bool = True,
                                 include_live_needs: bool = True,
                                 memory_out: dict[str, str] | None = None) -> str:
    """Assemble the system prompt for one turn.

    ``presence`` is the turn snapshot (see core.delivery.TurnContext). When
    omitted, the current global presence is read (legacy callers/tests).

    ``journal_context`` is the bounded data timeline for the current model request.
    The timeline is one bounded internal system block; it is never a user reply.

    ``diary_context_override`` replaces the real daily diary block (the
    Observatory test chat passes its session diary). ``None`` keeps the real
    diary; an empty string suppresses the block.
    """
    presence_name = (presence or {}).get("user_name")
    user_name, relationship, now = _get_profile_context(user_id, presence_name, session_incoming_count)
    static_prefix = _get_static_prompt_prefix()

    try:
        from Mila_observatory.runtime import runtime_config
        custom_persona = runtime_config.get("persona.custom_text", "")
        if custom_persona:
            static_prefix = custom_persona
    except ImportError:
        pass

    effective_chat_id = chat_id if chat_id not in ("proactive", "system") else None
    header_name = (presence or {}).get("user_name") or user_name
    presence = presence if presence is not None else _get_presence_state()
    if presence.get("state") == "dialog":
        effective_chat_id = presence.get("focus_chat_id") or effective_chat_id
        header_name = presence.get("focus_user_name") or header_name
    # Test chats live only in the Observatory store: their alias comes from
    # the presence snapshot instead of chat_aliases.
    chat_alias = presence.get("chat_alias")
    if not chat_alias and presence.get("state") == "dialog":
        chat_alias = presence.get("focus_chat_alias")
    if not chat_alias:
        chat_alias = get_chat_alias(effective_chat_id) if effective_chat_id else None
    header = (
        _load("context/header")
        .replace("{now}", now)
        .replace("{user_name}", header_name)
        .replace("{chat_id}", chat_alias or "нет текущего чата")
        .replace("{chat_alias}", chat_alias or "нет текущего чата")
    )
    relationship_block = _load("relationship/block").replace("{relationship}", relationship)
    history_note = _load("context/history_note")
    try:
        media_note = _load("context/media_note")
    except Exception:
        media_note = ""

    parts = [static_prefix, history_note]
    if media_note:
        parts.append(media_note)

    # Header before relationship/presence: its text says "see the state block
    # below", so it must not come after the state.
    parts.append(header)
    parts.append(relationship_block)

    # Presence block — location only (where am I + who writes).
    # Behavior rules live in states/{state}.md, not here.
    try:
        from core.presence import format_state_block
        presence_name = presence.get("user_name")
        notification_name = (
            presence_name
            or (_get_profile_context(notification_user_id)[0]
                if notification_user_id else user_name)
        )
        parts.append(format_state_block(
            current_chat_id=str(notification_chat_id or chat_id) if (notification_chat_id or chat_id) else None,
            current_user_name=notification_name,
            presence=presence,
        ))
    except Exception:
        pass

    # State behavior — exactly one file, only what is needed now.
    # The turn snapshot wins over global presence.
    state = presence.get("state") or "rest"
    if state == "dialog":
        parts.append(_load("diary/guide"))
    parts.append(_load_state_block(state, chat_alias))
    if include_portraits:
        try:
            portraits = portrait_context(user_id, effective_chat_id, state, my_user_id)
        except OperationalError:
            portraits = ""
        if portraits:
            parts.append(portraits)
        if state == "dialog" and user_id == effective_chat_id and user_id != my_user_id:
            from core.groups.audience import private_continuation
            from core.groups.tokens import encoded
            try:
                with closing(get_conn()) as conn:
                    shared = private_continuation(conn, user_id)
                if shared:
                    parts.append(_load("groups/continuation") + encoded(shared))
            except OperationalError:
                pass

    # Internal state (fatigue/boredom/social need) belongs with the state
    # blocks, before the action journal.
    if include_live_needs:
        parts.append(_needs_block())

    from core.action_journal import append_activity
    if journal_context is None:
        try:
            journal_context = get_journal_context()
        except OperationalError:
            journal_context = ""
    if memory_out is not None:
        memory_out.update(daily_memory(diary=diary_context_override))
        if diary_context_override is None:
            from core.memory.session_memory import private_context
            try:
                working = private_context(effective_chat_id)
            except OperationalError:
                working = ""
            if working:
                memory_out["working_memory"] = working

    if chat_id and my_user_id:
        session_time = _get_session_time_info(chat_id, my_user_id)
        if session_time:
            parts.append(_load("context/session").replace("{session_time}", session_time))

    return append_activity("\n\n".join(parts).strip(),journal_context)
