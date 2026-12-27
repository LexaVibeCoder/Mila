"""Persistent portraits and their projections for recall, prompts and Observatory."""

import hashlib
import json
import re
from contextlib import closing

from core.db import get_bot_user_id, get_conn
from core.local_time import now_local

MAX_ITEMS = 6
MAX_ITEM_LENGTH = 220
RECENT_LIMIT = 10


def fact_digest(content: str) -> str:
    """Fingerprint the source text so edits invalidate derived items."""
    return hashlib.sha256(content.encode()).hexdigest()


def active_items(conn, items: list[dict], user_id: str, today: str) -> list[dict]:
    """Drop expired items and any item whose cited fact changed or disappeared."""
    fact_ids = {fact_id for item in items for fact_id in item["facts"]}
    current = {}
    if fact_ids:
        current = {
            row["mem_id"]: fact_digest(row["content"] or "")
            for row in conn.execute(
                "SELECT mem_id, content FROM private_memories WHERE user_id=? AND (type='fact' OR type IS NULL) "
                "AND mem_id IN (SELECT value FROM json_each(?))",
                (user_id, json.dumps(sorted(fact_ids))),
            )
        }
    return [
        item for item in items
        if (not item["expires_on"] or item["expires_on"] >= today)
        and all(current.get(key) == digest for key, digest in item["facts"].items())
    ]


def apply_portrait(conn, user_id: str, payload: dict) -> bool:
    """Publish a portrait unless it changed after the generator read it."""
    if "expected_updated_at" in payload:
        current = conn.execute(
            "SELECT updated_at FROM user_portraits WHERE user_id=?", (user_id,),
        ).fetchone()
        if (current["updated_at"] if current else None) != payload["expected_updated_at"]:
            return False
    conn.execute(
        """INSERT INTO user_portraits(user_id, items_json, inputs_json, updated_at)
           VALUES (?, ?, ?, ?)
           ON CONFLICT(user_id) DO UPDATE SET items_json=excluded.items_json,
               inputs_json=excluded.inputs_json, updated_at=excluded.updated_at""",
        (user_id, json.dumps(payload["items"], ensure_ascii=False),
         json.dumps(payload["inputs"], ensure_ascii=False), payload["updated_at"]),
    )
    return True


_PORTRAIT_SELECT = """
    SELECT p.*, coalesce(nullif(u.preferred_name,''), nullif(u.user_name,''),
                         nullif(c.chat_name,''), u.user_id) AS display_name,
           a.alias AS chat_alias
    FROM user_portraits p JOIN users u ON u.user_id=p.user_id
    LEFT JOIN chats c ON c.chat_id=p.user_id
    LEFT JOIN chat_aliases a ON a.chat_id=p.user_id
"""


def _render(conn, row, today: str) -> dict | None:
    items = active_items(conn, json.loads(row["items_json"]), row["user_id"], today)
    if not items:
        return None
    from core.memory.source_trace import remembered_facts
    remembered_facts(conn,{fid for item in items for fid in item.get("facts",{})})
    return {
        "user_id": row["user_id"],
        "display_name": row["display_name"],
        "chat_alias": row["chat_alias"],
        "portrait": "\n".join(f"- {item['text']}" for item in items),
        "card": items[0]["text"],
        "items": [item["text"] for item in items],
        "updated_at": row["updated_at"],
        "revision": row["updated_at"],
    }


def get_portrait(conn, user_id: str) -> dict | None:
    """Return a saved portrait with its currently valid items."""
    row = conn.execute(_PORTRAIT_SELECT + " WHERE p.user_id=?", (user_id,)).fetchone()
    return _render(conn, row, now_local().date().isoformat()) if row else None


def portrait_context(user_id: str, chat_id: str | None, state: str, own_id: str | None) -> str:
    """Render the focused private portrait or recent cards for choosing a chat."""
    if not own_id or state not in ("dialog", "rest", "working"):
        return ""
    with closing(get_conn()) as conn:
        if state == "dialog":
            if user_id != chat_id or user_id == own_id:
                return ""
            portrait = get_portrait(conn, user_id)
            if portrait:
                return (
                    "## Моя долговременная память о текущем собеседнике\n"
                    "Записи ниже — сведения, которые нужно сверять с текущим диалогом.\n"
                    + portrait["portrait"]
                )
            return ""
        rows = conn.execute(
            _PORTRAIT_SELECT + """
            JOIN private_chunks latest ON latest.rowid = (
                SELECT rowid FROM private_chunks WHERE chat_id=p.user_id AND type='raw'
                    AND coalesce(kind,'text')!='silence' AND trim(content)!=''
                    AND user_id IN (p.user_id, ?)
                ORDER BY time_start DESC LIMIT 1
            )
            WHERE p.user_id!=? AND p.user_id!='test-user' AND p.user_id NOT GLOB 'test-user:*'
            ORDER BY julianday(latest.time_start) DESC, p.user_id
            """,
            (own_id, own_id),
        )
        today = now_local().date().isoformat()
        cards = []
        for row in rows:
            portrait = _render(conn, row, today)
            if portrait:
                name = " ".join(portrait["display_name"].split())[:80]
                alias = f" ({portrait['chat_alias']})" if portrait["chat_alias"] else ""
                cards.append(f"- {name}{alias}: {portrait['card']}")
                if len(cards) == RECENT_LIMIT:
                    break
        if not cards:
            return ""
        return (
            "## Недавние собеседники\n"
            "Мои заметки для выбора диалога. Каждая строка относится только к указанному человеку.\n"
            + "\n".join(cards)
        )


def _terms(text: str) -> set[str]:
    return set(re.findall(r"[^\W_]+", text.casefold().replace("ё", "е")))


def search_portraits(query: str, limit: int = 3) -> list[dict]:
    """Search live portraits by name, alias, user ID or words in the portrait."""
    terms = _terms(query)
    if not terms:
        return []
    own_id = get_bot_user_id() or ""
    today = now_local().date().isoformat()
    matches = []
    with closing(get_conn()) as conn:
        rows = conn.execute(
            _PORTRAIT_SELECT + """
            WHERE p.user_id!=? AND p.user_id!='test-user' AND p.user_id NOT GLOB 'test-user:*'
            ORDER BY p.updated_at DESC, p.user_id
            """, (own_id,),
        )
        for row in rows:
            portrait = _render(conn, row, today)
            if not portrait:
                continue
            identity = _terms(" ".join((row["user_id"], row["display_name"], row["chat_alias"] or "")))
            contents = _terms(portrait["portrait"])
            score = sum(
                3 if term in identity else
                1 if term in contents or (len(term) >= 4 and any(word.startswith(term) for word in contents))
                else 0
                for term in terms
            )
            if score:
                matches.append((score, portrait))
    matches.sort(key=lambda match: match[0], reverse=True)
    return [portrait for _, portrait in matches[:limit]]
