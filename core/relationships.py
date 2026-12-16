"""Shared rules for the relationship shown in Mila's prompt and Observatory."""

from typing import NamedTuple


class Tier(NamedTuple):
    key: str
    label: str
    template: str


FRIEND = Tier("friend", "Друг", "friend")
WARM = Tier("warm", "Тёплый знакомый", "acq_warm")
COLD = Tier("cold", "Холодный знакомый", "acq_cold")
CONFLICT = Tier("cold_stranger", "Холодный чужой", "stranger")
ACQUAINTANCE = Tier("acquaintance", "Знакомый", "neutral")
STRANGER = Tier("stranger", "Чужой", "newcomer")
HISTORY_THRESHOLD = 15
PINNED = {
    "friend": FRIEND, "close_friend": FRIEND, "family": FRIEND, "partner": FRIEND,
    "acquaintance": ACQUAINTANCE, "colleague": ACQUAINTANCE,
    "stranger": STRANGER, "blocked": CONFLICT,
}


def relationship_tier(sentiment: float, relationship_type: str | None, incoming_count: int) -> Tier:
    """Resolve an explicit pin first, then sentiment and neutral familiarity."""
    if relationship_type in PINNED:
        return PINNED[relationship_type]
    if sentiment > 0.6:
        return FRIEND
    if sentiment > 0.2:
        return WARM
    if sentiment < -0.6:
        return CONFLICT
    if sentiment < -0.2:
        return COLD
    return ACQUAINTANCE if incoming_count >= HISTORY_THRESHOLD else STRANGER


# Media without a caption is stored as a bracketed placeholder by Notification.
MEANINGFUL_CHUNK = """
    type='raw' AND trim(content, char(9,10,13,32)) != ''
    AND (coalesce(kind,'text')='text' OR
         (kind IN ('photo','voice','video','audio','document') AND instr(content, ': ') > 0))
"""


def incoming_count(conn, user_id: str) -> int:
    """Count authored messages only up to the neutral tier threshold."""
    return conn.execute(
        f"SELECT count(*) FROM (SELECT 1 FROM private_chunks WHERE user_id=? "
        f"AND {MEANINGFUL_CHUNK} UNION ALL SELECT 1 FROM current_exchanges WHERE peer=? LIMIT ?)",
        (user_id, user_id, HISTORY_THRESHOLD)
    ).fetchone()[0]
