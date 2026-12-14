"""Fresh structured requests for episode analysis, with a separate verification step."""
from __future__ import annotations

import json
import re
from contextlib import closing

from pydantic import BaseModel, ConfigDict, Field

from core import db
from core.groups import audience, budget, models
from core.groups.tokens import encoded
from core.llm.persona import load_prompt


class Strict(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True, allow_inf_nan=False)


class Verdict(Strict):
    approved: list[int] = Field(max_length=32)


def valid(conn, policy, episode):
    """Check all originals before each external call and again in the publication transaction."""
    if policy.key != episode.key or not policy.active or not policy.current(conn=conn):
        return False
    for row in episode.sources.values():
        stored = audience.source(conn, episode.key, *row.ref)
        if not stored or stored["content"] != row.text or stored["author_id"] != row.author:
            return False
        if conn.execute("SELECT 1 FROM users WHERE user_id=? AND relationship_type='blocked'",
                        (row.author,)).fetchone():
            return False
    return True


def negative(text):
    return bool(re.search(r"(?i)\b(не|нет|ни|отмена|отмен\w*|отказ\w*|никогда|no|not|never|cancel\w*)\b", text))


async def ask(policy, task, data, schema, *, night=False, check=None):
    """Submit JSON data as data. Never retain prompts, completions or provider errors."""
    messages = [{"role": "system", "content": load_prompt("groups/" + task)},
                {"role": "user", "content": encoded(data)}]

    async def request(usage):
        if check:
            with closing(db.get_conn()) as conn:
                if not check(conn):
                    raise budget.CallDenied("cancelled")
        response = await models.complete(messages, [], usage, limit=1900, structured=True, night=night)
        if response.get("tool_calls"):
            raise budget.CallDenied("invalid_response")
        return schema.model_validate(json.loads(response["content"]))

    return await budget.call(policy, "night" if night else "main", request, interactive=not night, timeout=40)


async def verify(policy, episode, candidates, *, night=False, category="summary", check=None):
    """Make an independent decision using originals, never the first model's rationale."""
    if not candidates:
        return set()
    verdict = await ask(policy, "verify", {"originals": episode.packet(), "kind": category,
        "candidates": candidates}, Verdict, night=night, check=check or (lambda c: valid(c, policy, episode)))
    if any(n < 0 or n >= len(candidates) for n in verdict.approved):
        raise budget.CallDenied("invalid_response")
    return set(verdict.approved)
