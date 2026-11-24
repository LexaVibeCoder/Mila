"""Deliver background LLM failures from either process through the logged-in bot."""

import asyncio
import logging
from contextlib import closing

from core.db import get_conn
from core.llm.client import LLMRequestError

logger = logging.getLogger(__name__)


def _enqueue(detail: str) -> None:
    with closing(get_conn()) as conn, conn:
        conn.execute("INSERT INTO pending_llm_alerts (detail) VALUES (?)", (detail,))


async def report_llm_failure(source: str, error: Exception) -> None:
    """Queue a safe diagnostic after the calling operation exhausts its retries."""
    reason = str(error) if isinstance(error, LLMRequestError) else type(error).__name__
    detail = f"{source} — {reason}"
    logger.error("Background LLM failure: %s", detail)
    try:
        await asyncio.to_thread(_enqueue, detail)
    except Exception as exc:
        logger.error("Could not queue LLM alert (%s)", type(exc).__name__)


def _pending() -> list:
    with closing(get_conn()) as conn:
        return conn.execute("SELECT id, detail FROM pending_llm_alerts ORDER BY id LIMIT 10").fetchall()


def _acknowledge(alert_id: int) -> None:
    with closing(get_conn()) as conn, conn:
        conn.execute("DELETE FROM pending_llm_alerts WHERE id=?", (alert_id,))


async def deliver_pending_alerts(client, own_user_id: int) -> None:
    """Deliver one batch from the shared database, retaining failures for retry."""
    from core.tg_adapter import notify_pipeline_error

    for row in await asyncio.to_thread(_pending):
        sent = await notify_pipeline_error(client, own_user_id, row["detail"], title="Ошибка фонового вызова LLM")
        if not sent:
            break
        await asyncio.to_thread(_acknowledge, row["id"])


async def run_alert_delivery(client, own_user_id: int) -> None:
    """Poll while the bot owns the Telegram session."""
    while True:
        try:
            await deliver_pending_alerts(client, own_user_id)
        except Exception as exc:
            logger.warning("Could not deliver queued LLM alerts (%s)", type(exc).__name__)
        await asyncio.sleep(10)
