"""Coordinate chat capture and deletion between the bot and Observatory."""

import asyncio
from contextlib import asynccontextmanager, contextmanager
from hashlib import sha256
from pathlib import Path

from core import db


@contextmanager
def try_chat_lock(chat_id: str, *, deleting: bool = False):
    """Use a shared lease for bot activity and an exclusive one for deletion."""
    try:
        import fcntl
    except ImportError:
        yield True  # Windows uses SQLite's write lock for database changes.
        return

    directory = Path(db.DB_PATH).parent / ".chat-locks"
    directory.mkdir(parents=True, exist_ok=True)
    key = sha256(chat_id.encode()).hexdigest()
    with (directory / key).open("a+b") as lock:
        mode = fcntl.LOCK_EX if deleting else fcntl.LOCK_SH
        try:
            fcntl.flock(lock.fileno(), mode | fcntl.LOCK_NB)
        except BlockingIOError:
            yield False
        else:
            yield True


@asynccontextmanager
async def chat_activity(chat_id: str):
    """Let short deletions finish before saving a new Telegram event."""
    while True:
        with try_chat_lock(chat_id) as acquired:
            if acquired:
                yield
                return
        await asyncio.sleep(0.05)
