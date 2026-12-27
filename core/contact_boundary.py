"""Explicit contact consent, independent of Mila's relationship score.

Only a whole, direct request counts; quotes, reported speech and unrelated
imperatives must not silently disable a chat.
"""
import re
from contextlib import closing

from core import db


def _request(text):
    text = " ".join((text or "").casefold().split()).strip(" .!,")
    text = re.sub(r"^(?:(?:мила|пожалуйста|прошу тебя)[ ,!]+)+", "", text)
    return re.sub(r",? пожалуйста$", "", text)


def do_not_contact(text, *, group=False):
    request = _request(text)
    verbs = r"(?:пиши|отвечай|вмешивайся|влезай|участвуй)" if group else r"(?:пиши|отвечай)"
    infinitives = r"(?:писать|отвечать|вмешиваться|влезать|участвовать)" if group else r"(?:писать|отвечать)"
    places = r"мне|сюда|больше|никогда|здесь|в этот чат"
    if group:
        places += r"|в (?:наш |этот )?разговор|в этой группе|в этом чате|в нашу беседу"
    rest = rf"(?: (?:{places}))*"
    return bool(re.fullmatch(
        rf"(?:(?:больше )?не (?:надо|нужно|стоит) (?:мне )?(?:больше )?{infinitives}|"
        rf"(?:больше )?(?:мне )?не {verbs}|перестань {infinitives}|"
        rf"(?:прошу )?не {infinitives}){rest}", request)
        or group and request == "помолчи")


def private_request(message, notif):
    from core.tg_adapter import extract_sender_user_id
    sender = extract_sender_user_id(getattr(message, "sender_id", None))
    if (notif.kind != "text" or not notif.message_id or sender is None or
            str(sender) != str(notif.chat_id) or getattr(message, "is_outgoing", False) or
            getattr(message, "forward_info", None) or getattr(message, "via_bot_user_id", 0) or
            getattr(getattr(message, "reply_to", None), "quote", None)):
        return None
    formatted = getattr(getattr(message, "content", None), "text", None)
    if any("quote" in type(getattr(e, "type", None)).__name__.lower()
           for e in getattr(formatted, "entities", None) or []):
        return None
    if do_not_contact(notif.text):
        return True
    if re.fullmatch(r"(?:можешь|можно) (?:снова|опять) (?:мне )?(?:писать|отвечать)(?: мне)?",
                    _request(notif.text)):
        return False
    return None


def original_known(chat_id, message_id):
    """An already archived or withdrawn callback is not a new refusal/consent."""
    with closing(db.get_conn()) as conn:
        return bool(conn.execute(
            "SELECT 1 FROM message_archive WHERE chat_id=:chat AND telegram_message_id=:mid "
            "UNION ALL SELECT 1 FROM private_original_state WHERE chat_id=:chat AND telegram_message_id=:mid LIMIT 1",
            {"chat": str(chat_id), "mid": str(message_id)},
        ).fetchone())


def record(chat_id, message_id, stopped):
    # Telegram message IDs increase within the chat. A replay of an old
    # opt-in cannot undo a more recent refusal.
    with closing(db.get_conn()) as conn, conn:
        conn.execute("""INSERT INTO private_contact_boundary(chat_id,message_id,stopped)
            VALUES(?,?,?) ON CONFLICT(chat_id) DO UPDATE SET
            message_id=excluded.message_id, stopped=excluded.stopped
            WHERE excluded.message_id>private_contact_boundary.message_id""",
            (str(chat_id), int(message_id), int(stopped)))


def stopped(chat_id):
    """A direct refusal OR an explicit manual block, not inferred cool relations.

    Telegram private chat IDs are the user's IDs. The UI's pinned 'blocked'
    setting is a restriction; a merely negative sentiment/CONFLICT tier is not.
    """
    with closing(db.get_conn()) as conn:
        return bool(conn.execute(
            "SELECT 1 FROM private_contact_boundary WHERE chat_id=:peer AND stopped=1 "
            "UNION ALL SELECT 1 FROM users WHERE user_id=:peer AND relationship_type='blocked' LIMIT 1",
            {"peer": str(chat_id)},
        ).fetchone())


def permitted(chat_id):
    """Check all private contact fences before any send or dialog entry."""
    from core.groups.attention import awake
    return (awake() and db.is_private_recipient(chat_id) and not stopped(chat_id)
            and db.get_chat_mute_until(chat_id) is None)
