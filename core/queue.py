"""
Per-chat notification worker with wake-on-every-event + peer typing awareness.

v1 presence model: every incoming message is a NOTIFICATION, not an order.
Each notification wakes the LLM once (no debounce — Mila herself decides:
answer, switch state, or stay silent). Typing-wait is kept so we don't
interrupt a human mid-typing.
"""

import asyncio
import time
import uuid
from contextlib import aclosing

from pytdbot import types

from config import settings
from core.chat_activity import chat_activity
from core.db import (
    ensure_user_exists, ensure_chat_exists, get_user_info,
    get_user_display_name, get_chat_mute_until, get_chunk,
)
from core.delivery import DeliveryResult, TurnContext, deliver_messages
from core.memory.indexer import get_indexer
from core.media_context import ALBUM_QUIET_SECONDS, register_media
from core.context.buffer import push_message
from core.needs.tracker import get_tracker as get_needs_tracker
from core.presence import get_presence
from core.replies import strip_leading_timestamp
from core.tg_adapter import (
    normalize_event,
    parse_chat_action_update, is_typing_like_action, is_cancel_action,
    notify_pipeline_error,
)


class MessageCoordinate:
    """
    Owns one task per chat. `handle()` is called on every incoming message and
    simply: saves + wakes the worker. The worker does the batching.
    """

    def __init__(self, bot):
        self.bot = bot
        self._events = {}      # chat_id -> asyncio.Event (wake-up signal)
        self._pending = {}     # chat_id -> list[(Telegram message ID, text)]
        self._tasks = {}       # chat_id -> asyncio.Task
        self._chat_user = {}   # chat_id -> sender user_id (for persona/pipeline)
        self._batch_media = {} # chat_id -> media chunk IDs for the next turn
        self._last_captured = {}  # chat_id -> chunk ID identifying a queued batch's history
        self.turn_lock = asyncio.Lock()  # one global Mila, including proactive turns
        self._revisions: dict[str, int] = {}
        # Peer typing state: chat_id -> monotonic timestamp of last
        # non-cancel updateChatAction. Expires via TYPING_FRESHNESS_SECONDS.
        self._corrected_chats = set()
        self._inflight_new = {}  # Only while a newMessage awaits chat/user verification.
        self._typing_last: dict[str, float] = {}

    def _add_chunk(self, *args, **kwargs) -> str | None:
        """Insert + schedule FAISS indexing through the bot's shared indexer."""
        indexer = getattr(self.bot, "indexer", None) or get_indexer()
        return indexer.add_chunk(*args, **kwargs)

    # ------------------------------------------------------------------
    # Peer typing tracking (called from bot's updateChatAction handler)
    # ------------------------------------------------------------------

    def note_typing(self, chat_id: str) -> None:
        """Record that the peer is typing in chat_id right now."""
        self._typing_last[str(chat_id)] = time.monotonic()

    def note_typing_cancel(self, chat_id: str) -> None:
        """Peer explicitly stopped (ChatActionCancel) — clear state."""
        self._typing_last.pop(str(chat_id), None)

    def is_user_typing(self, chat_id: str) -> bool:
        """True if a typing-like action was seen within freshness window."""
        ts = self._typing_last.get(str(chat_id))
        if ts is None:
            return False
        freshness = getattr(settings, "TYPING_FRESHNESS_SECONDS", 6.0)
        if time.monotonic() - ts > freshness:
            # Expired — TDLib stops re-sending typing after ~6s.
            self._typing_last.pop(str(chat_id), None)
            return False
        return True

    async def handle_typing_update(self, client, update, my_id=None) -> None:
        """
        Entry point for TDLib updateChatAction.

        - Ignores our own actions (sender == my_id).
        - Any non-cancel action → note_typing; cancel → note_typing_cancel.
        - Never raises (typing is best-effort).
        """
        try:
            chat_id, sender_user_id, action = parse_chat_action_update(update)
            if chat_id is None:
                return
            if my_id is not None and sender_user_id is not None:
                try:
                    if int(sender_user_id) == int(my_id):
                        return
                except (TypeError, ValueError):
                    pass
            key = str(chat_id)
            if action is None or is_cancel_action(action):
                self.note_typing_cancel(key)
            elif is_typing_like_action(action):
                self.note_typing(key)
        except Exception:
            pass

    # ------------------------------------------------------------------
    # Public entry point, called from the message handler
    # ------------------------------------------------------------------

    async def handle(self, client, message: types.Message):
        notif = await normalize_event(client, message)
        # An explicit, fresh stop may interrupt a send already typing. An
        # opt-in must wait for successful canonical capture: an old replay or
        # a correction arriving while we wait cannot lift a contact boundary.
        from core import contact_boundary
        arrived = self._inflight_new.get((notif.chat_id, notif.message_id), {})
        if ("correction" not in arrived and contact_boundary.private_request(message, notif) is True
                and not contact_boundary.original_known(notif.chat_id, notif.message_id)):
            from core.groups.forgetting import private_contact
            if not private_contact(notif.user_id, getattr(message, "date", 0)):
                return
            ensure_chat_exists(notif.chat_id, notif.chat_name)
            contact_boundary.record(notif.chat_id, notif.message_id, True)
        async with chat_activity(notif.chat_id):
            return self._capture(client, message, notif)

    def _capture(self, client, message, notif):
        user_id = notif.user_id
        chat_id = notif.chat_id
        from core.groups.forgetting import private_contact
        if not private_contact(user_id, getattr(message, "date", 0)):
            return
        self._discard_deleted_batch(chat_id)
        arrived = self._inflight_new.get((chat_id,notif.message_id),{})
        if "correction" in arrived:
            latest = arrived["correction"]
            if latest is None:
                from core.memory.originals import remember_withdrawn
                remember_withdrawn(chat_id,notif.message_id)
                return False
            notif.kind,notif.text,notif.file_id,notif.extra_hint = latest.kind,latest.text,latest.file_id,latest.extra_hint
        placeholder = notif.placeholder_text()
        if not placeholder.strip():
            placeholder = f"[{notif.kind}]"

        # Always save to canonical storage immediately.
        ensure_user_exists(user_id, notif.sender_name)
        ensure_chat_exists(chat_id, notif.chat_name)

        # If Mila is sleeping — save first (so sleep summarizers see it),
        # then link the message to the active sleep session.
        from core.sleep.manager import is_sleeping, queue_incoming_message
        sleeping = is_sleeping()
        chunk_id = self._add_chunk(
            chat_id, user_id, placeholder, kind=notif.kind,
            telegram_message_id=notif.message_id or None, role="user",
            created_at=getattr(message, "date", None), new_only=True,
        )
        if notif.message_id and not chunk_id:
            return False  # same verified Telegram identity already captured (or withdrawn)
        from core import contact_boundary
        directive = contact_boundary.private_request(message, notif)
        if directive is True or (directive is False and "correction" not in arrived):
            contact_boundary.record(chat_id, notif.message_id, directive)
        if chunk_id and notif.file_id:
            register_media(notif, chunk_id)
        from core.contact_boundary import stopped
        muted = get_chat_mute_until(chat_id) is not None or stopped(chat_id)
        if sleeping:
            try:
                push_message(chat_id, placeholder, source_chunk_id=chunk_id,
                             kind=notif.kind)
            except Exception:
                pass
            if not muted:
                queue_incoming_message(chat_id, user_id, placeholder, source_chunk_id=chunk_id)
                print(f"[Sleep] Message saved+queued from {user_id[:8]}... in {chat_id[:8]}...")
            return

        # Muted messages are still available in history after the mute expires.
        push_message(chat_id, placeholder, source_chunk_id=chunk_id,
                     kind=notif.kind)
        if muted:
            return

        # Accumulate text for this batch.
        if chunk_id:
            self._last_captured[chat_id] = chunk_id
        self._pending.setdefault(chat_id, []).append((notif.message_id, placeholder))
        self._revisions[chat_id] = self._revisions.get(chat_id, 0) + 1
        self._chat_user[chat_id] = user_id

        if chunk_id and notif.file_id:
            batch = self._batch_media.setdefault(chat_id, {})
            batch.setdefault("fresh_ids", []).append(chunk_id)
            if notif.album_id and notif.kind == "photo":
                batch["album"] = True

        # Wake the worker (or start one if none running).
        event = self._events.setdefault(chat_id, asyncio.Event())
        event.set()

        task = self._tasks.get(chat_id)
        if task is None or task.done():
            self._tasks[chat_id] = asyncio.create_task(
                self._worker(client, chat_id)
            )
        # A fresh accepted canonical incoming original, distinct from a replay,
        # forgotten/muted record or a pending sleep-only item.
        return True if notif.message_id and chunk_id else None

    # ------------------------------------------------------------------
    # Worker: owns the batching loop for one chat
    # ------------------------------------------------------------------

    def apply_content_update(self, update):
        from types import SimpleNamespace
        from core.tg_adapter import classify_message_content
        from core.events import Notification
        kind, caption, fid, hint = classify_message_content(SimpleNamespace(content=update.new_content))
        chat = str(update.chat_id)
        self._correct(chat, update.message_id, Notification(
            kind, chat, "", text=caption, file_id=fid, extra_hint=hint, message_id=update.message_id))

    def apply_delete_update(self, update):
        # A local TDLib cache eviction is NOT a Telegram withdrawal.
        if not update.is_permanent or update.from_cache:
            return
        for mid in update.message_ids:
            self._correct(str(update.chat_id), mid, None)

    def _correct(self, chat, mid, notification):
        from core.memory.originals import mutate, prune_vectors, refreshed_batch
        slot = self._inflight_new.get((chat,mid))
        if slot is not None and not ("correction" in slot and slot["correction"] is None):
            slot["correction"] = notification
        effect = mutate(chat, mid, notification)
        if not effect:
            return
        cid, body, chunk_vectors, fact_vectors = effect
        self._corrected_chats.add(chat)
        if chat in self._pending:
            self._pending[chat] = refreshed_batch(chat, self._pending[chat])
        if body is None and self._last_captured.get(chat) == cid:
            self._last_captured.pop(chat, None)
        if chat in self._batch_media:
            batch = self._batch_media[chat]
            batch["fresh_ids"] = [i for i in batch.get("fresh_ids", []) if i != cid]
        self._revisions[chat] = self._revisions.get(chat, 0) + 1
        # DMs intentionally share memory and the journal. An already-running
        # private turn in a different chat may have recalled this same original.
        for target,task in self._tasks.items():
            if target != chat and not task.done():
                self._revisions[target] = self._revisions.get(target,0) + 1
                if target in self._events:
                    self._events[target].set()
        if chat in self._events:
            self._events[chat].set()
        if notification and notification.file_id:
            register_media(notification, cid)
        indexer = getattr(self.bot, "indexer", None)
        if indexer is not None:
            prune_vectors(indexer, "chunks", chunk_vectors)
            prune_vectors(indexer, "memories", fact_vectors)

    def discard_muted_batch(self, chat_id: str) -> None:
        """Drop notifications already queued before the mute took effect."""
        self._pending.pop(chat_id, None)
        self._batch_media.pop(chat_id, None)
        self._last_captured.pop(chat_id, None)
        self.note_typing_cancel(chat_id)
        event = self._events.get(chat_id)
        if event is not None:
            event.clear()

    def _discard_deleted_batch(self, chat_id: str) -> None:
        chunk_id = self._last_captured.get(chat_id)
        if chunk_id and not get_chunk(chunk_id):
            self.discard_muted_batch(chat_id)

    async def _worker(self, client, chat_id: str):
        typing_budget = settings.TYPING_WAIT_MAX_SECONDS
        try:
            while True:
                # 1. Wake-on-every-notification (v1): no debounce — Mila herself
                #    decides on each event. Just yield once so a photo+caption
                #    arriving in the same tick coalesce.
                await self._debounce(chat_id)

                # 2. If the peer is typing — stop and wait for their message.
                if settings.ENABLE_TYPING_WAIT:
                    typing_budget = await self._wait_typing(chat_id, self._events[chat_id], typing_budget)
                    # A real message may have arrived while we waited for
                    # typing to stop — re-debounce instead of generating.
                    event = self._events.get(chat_id)
                    if event is not None and event.is_set():
                        continue

                # 3. Generate for whatever accumulated; restart if new message
                #    arrived or typing started while we were generating.
                async with self.turn_lock, chat_activity(chat_id):
                    self._discard_deleted_batch(chat_id)
                    restart = await self._generate_for_chat(client, chat_id, allow_typing_abort=typing_budget > 0)
                if restart:
                    # A focused peer may be typing while this worker handles
                    # another chat's notification; don't spin under the lock.
                    focus = str(get_presence().get("focus_chat_id") or "")
                    if focus and focus != chat_id and self._should_abort_for_typing(focus):
                        typing_budget = await self._wait_typing(focus, self._events[chat_id], typing_budget)
                    continue

                # If a message slipped in after generation finished (e.g. during
                # the task.done() gap in handle()), process it too.
                if self._pending.get(chat_id):
                    typing_budget = settings.TYPING_WAIT_MAX_SECONDS
                    continue

                # Nothing left — this batch session is done.
                self._pending.pop(chat_id, None)
                self._last_captured.pop(chat_id, None)
                return
        except asyncio.CancelledError:
            raise
        except Exception:
            import traceback
            print("[❌ BATCHER ERROR] Unhandled exception in worker:")
            traceback.print_exc()
            raise

    async def _debounce(self, chat_id: str):
        """Wait for a brief quiet window only while collecting photo albums."""
        event = self._events[chat_id]
        event.clear()
        if not self._batch_media.get(chat_id, {}).get("album"):
            await asyncio.sleep(0)
            return
        while True:
            try:
                await asyncio.wait_for(event.wait(), timeout=ALBUM_QUIET_SECONDS)
            except TimeoutError:
                return
            event.clear()

    async def _wait_typing(self, chat_id: str, event: asyncio.Event, budget: float) -> float:
        """Wait for typing and its grace period, spending only this batch's remaining budget."""
        if budget <= 0 or not self.is_user_typing(chat_id):
            return budget

        deadline = time.monotonic() + budget
        typing_ended_at = None
        while (remaining := deadline - time.monotonic()) > 0:
            if event.is_set():
                return remaining
            if self.is_user_typing(chat_id):
                typing_ended_at = None
            else:
                if typing_ended_at is None:
                    typing_ended_at = time.monotonic()
                if time.monotonic() - typing_ended_at >= settings.TYPING_GRACE_SECONDS:
                    return remaining
            await asyncio.sleep(min(settings.TYPING_POLL_INTERVAL, remaining))
        return 0.0

    def _should_abort_for_typing(self, chat_id: str) -> bool:
        """True if typing-abort is enabled and the peer is currently typing."""
        if not getattr(settings, "ENABLE_TYPING_WAIT", False):
            return False
        if not getattr(settings, "TYPING_ABORT_GENERATION", True):
            return False
        return self.is_user_typing(chat_id)

    def _interrupted(self, chat_id: str, event: asyncio.Event, allow_typing_abort: bool) -> str | None:
        """
        Unified interruption check: new message or peer typing.
        Returns reason string ('message' / 'typing') or None.
        """
        if event.is_set():
            return "message"
        if allow_typing_abort and self._should_abort_for_typing(chat_id):
            return "typing"
        return None

    def _restore_pending(self, chat_id: str, pending: list, media: dict | None = None) -> None:
        """Put a drained-but-undelivered batch back to the front of the queue.

        Called when a run is aborted (new message / peer typing) after its
        batch was already drained: without this the worker would restart
        with an empty queue and the turn would be silently dropped.
        Restarting is cheap — pre-drain checks return before any LLM call.
        """
        if chat_id in self._corrected_chats:
            from core.memory.originals import refreshed_batch
            pending = refreshed_batch(chat_id, pending)
            # Do not reuse stale base64, files or captions after an interruption.
            # Fresh source IDs can be rendered again from the current assets.
            media = {"fresh_ids": [cid for cid in (media or {}).get("fresh_ids", []) if get_chunk(cid)]}
        if not pending:
            return
        current = self._pending.get(chat_id) or []
        self._pending[chat_id] = pending + current
        if media:
            slot = self._batch_media.setdefault(chat_id, {})
            for key in ("fresh_ids", "image_data_urls", "audios", "image_paths", "audio_paths", "event_lines"):
                if media.get(key):
                    slot[key] = list(media[key]) + list(slot.get(key) or [])
            if media.get("album"):
                slot["album"] = True

    async def _generate_for_chat(self, client, chat_id: str, *, allow_typing_abort: bool = True) -> bool:
        """Send the accumulated batch to the pipeline.

        Returns True if a new message arrived mid-generation OR the peer
        started typing (caller restarts: re-debounce + wait for message).
        """
        event = self._events[chat_id]

        from core.contact_boundary import stopped
        if self._pending.get(chat_id) and (get_chat_mute_until(chat_id) is not None or stopped(chat_id)):
            self.discard_muted_batch(chat_id)
            return False

        # Hard gate: never generate/reply while sleeping. The message is
        # already saved (chunks + context buffer, see handle()), so dropping
        # the batch loses nothing — sleep summarizers read chunks.
        try:
            from core.sleep.manager import is_sleeping as _is_sleeping
            if _is_sleeping():
                self._pending.pop(chat_id, None)
                self._batch_media.pop(chat_id, None)
                print("[Batch] Mila sleeping — drop batch (saved, no reply)")
                return False
        except Exception:
            pass

        # If interrupted before we even drained the batch — keep pending
        # intact so nothing is lost on restart.
        pre_reason = self._interrupted(chat_id, event, allow_typing_abort)
        if pre_reason == "typing":
            print("[Batch] Peer typing before generation — waiting for message")
            return True
        if pre_reason == "message":
            # New message arrived after debounce — re-debounce to include it.
            return True

        pending = self._pending.get(chat_id, [])
        self._pending[chat_id] = []
        ordered = sorted(pending, key=lambda item: item[0] if isinstance(item, tuple) else 0)
        batch_text = "\n".join(item[1] if isinstance(item, tuple) else item for item in ordered)
        if not batch_text.strip():
            return False

        media = self._batch_media.pop(chat_id, {})
        media["chat_id"] = chat_id

        bot = self.bot
        # Actual sender (fixes old bug where pipeline.user_id stayed "system",
        # so Mila never saw the user's name).
        user_id = self._chat_user.get(chat_id, bot.pipeline.user_id)

        # A group focus never enters the private transcript or the private history loader.
        snapshot = get_presence()
        if snapshot.get("focus_topic_id") is not None:
            from core.groups.private import choose
            consumed = False
            def consume_notification():
                nonlocal consumed
                consumed = True
            if not await choose(bot, client, chat_id, user_id, batch_text, snapshot,
                                lambda: self._interrupted(chat_id, event, allow_typing_abort),
                                on_consumed=consume_notification):
                if event.is_set():
                    if not consumed:
                        self._restore_pending(chat_id, pending, media)
                    return True
                return False

        # Compress context before processing (oldest messages → summary).
        await bot._compress_context(chat_id)

        # ── Needs pre-filter (once per batch, per-chat activity) ──
        # Global offsets (one body) stay, but seconds_since_last_msg must be
        # per-chat: otherwise user A resets fatigue/social for user B.
        needs = get_needs_tracker().get_needs(chat_id=chat_id)
        hour = needs["current_hour"]
        is_night = hour >= 22 or hour <= 7
        if needs["fatigue"] > 0.85 and is_night:
            print(f"[Needs] Fatigue {needs['fatigue']:.2f} at night — auto silence")
            self._add_chunk(
                chat_id, str(bot.me.id),
                content="",
                llm_full_response="[auto-silence: высокая усталость]",
                kind="silence",
                token_count=0,
                type='raw'
            )
            get_needs_tracker().apply_action_effect("silence")
            return False

        # NOTE: no typing indicator during the decision phase on purpose.
        # The notification is not an order — Mila may stay silent or switch
        # state. "Typing..." is shown only right before an actual send,
        # so Telegram never shows her typing while she is merely deciding.
        try:
            # Build subject histories from the context buffer.
            raw_user_visible, raw_internal = bot._build_histories(chat_id)
            user_visible_history = bot._resolve_roles_in_histories(raw_user_visible, chat_id)
            agent_internal_history = bot._resolve_roles_in_histories(raw_internal, chat_id)

            # Pin the notification identity separately from dialog focus.
            bot.pipeline.user_id = user_id
            bot.pipeline.chat_id = chat_id
            request_user_id = user_id
            request_chat_id = chat_id

            # Snapshot global presence; detect external changes before sending.
            try:
                presence_snapshot = get_presence()
            except Exception:
                return False  # Cannot authorize a turn without its focus.
            if presence_snapshot.get("focus_topic_id") is not None:
                return False
            turn = TurnContext(
                turn_id=uuid.uuid4().hex,
                chat_id=chat_id,
                user_id=user_id,
                presence=presence_snapshot,
                incoming_notification=True,
            )
            revisions = dict(self._revisions)

            def interrupted() -> str | None:
                if not turn.originals_current():
                    return "original changed"
                reason = self._interrupted(chat_id, event, allow_typing_abort)
                if reason:
                    return reason
                focus = str(turn.presence.get("focus_chat_id") or "") if turn.mode == "dialog" else ""
                if focus and focus != chat_id:
                    if self._revisions.get(focus, 0) > revisions.get(focus, 0):
                        return "focus message"
                    if allow_typing_abort and self._should_abort_for_typing(focus):
                        return "focus typing"
                current = get_presence()
                for key in ("state", "focus_chat_id", "focus_topic_id", "generation", "updated_at"):
                    if current.get(key) != turn.presence.get(key):
                        return "presence changed"
                return None

            def load_history(target):
                _, history = bot._build_histories(target)
                return bot._resolve_roles_in_histories(history, target)

            full_response = ""
            has_silence_action = False
            sent_any = False
            attempted_note = False

            async def _send_bubbles(texts: list, turn: TurnContext, via: str) -> bool:
                """Pre-send checks + the shared delivery gateway.

                The destination comes from the turn's focus or explicit note.
                """
                nonlocal sent_any, attempted_note
                cleans = [strip_leading_timestamp(t) for t in (texts or [])]
                cleans = [c for c in cleans if c]
                if not cleans:
                    print("\n[Skip] Empty reply — no answer")
                    return False
                try:
                    from core.sleep.manager import is_sleeping as _is_sleeping2
                    if _is_sleeping2():
                        print("[Batch] Fell asleep before send — abort (no reply while sleeping)")
                        return False
                except Exception:
                    pass
                pre_send = interrupted()
                if pre_send is not None:
                    print(f"[Batch] Interrupted before send ({pre_send})")
                    return False

                target = turn.resolve_target()
                if target is None:
                    # Fail closed: no valid owner/granted target for this turn.
                    print(f"[❌ Delivery] turn {turn.turn_id} has no valid target "
                          f"(owner={turn.chat_id}) — reply blocked")
                    return False

                async def _bubble_guard(_index: int) -> bool:
                    return interrupted() is None and get_chat_mute_until(target) is None

                result = await deliver_messages(
                    client=client,
                    target=target,
                    bubbles=cleans,
                    my_user_id=str(bot.me.id),
                    indexer=getattr(bot, "indexer", None),
                    via=via,
                    full_response=full_response,
                    before_bubble=_bubble_guard,
                )
                if result.sent:
                    sent_any = True
                if getattr(result,"consumed",False):
                    attempted_note = True
                return result.ok and result.sent > 0

            async def _deliver_prelude(texts, target):
                nonlocal sent_any, has_silence_action
                from core.db import is_private_recipient
                from core.sleep.manager import is_sleeping
                from core.contact_boundary import permitted

                async def guard(_index):
                    return (turn.mode == 'dialog' and turn.presence.get('focus_topic_id') is None
                            and str(turn.presence.get('focus_chat_id')) == target
                            and turn.resolve_target(target) == target and is_private_recipient(target)
                            and interrupted() is None and not is_sleeping() and permitted(target)
                            and get_chat_mute_until(target) is None)

                if not await guard(0):
                    return DeliveryResult(False, target, error='interrupted')
                # The actual send may be accepted even if its acknowledgement
                # times out. Don't replay this drained batch on interruption.
                has_silence_action = True
                result = await deliver_messages(client=client, target=target, bubbles=texts,
                    my_user_id=str(bot.me.id), indexer=getattr(bot,'indexer',None),
                    via='tool_prelude', full_response='\n'.join(texts), before_bubble=guard)
                if result.sent:
                    sent_any = True
                if not await guard(result.sent):
                    return DeliveryResult(False,target,result.sent,'interrupted')
                return result

            async with aclosing(bot.pipeline.process_message_stream(
                user_message=batch_text,
                user_visible_history=user_visible_history,
                agent_internal_history=agent_internal_history,
                user_profile=get_user_info(user_id),
                media=media,
                request_user_id=request_user_id,
                request_chat_id=request_chat_id,
                turn=turn,
                history_loader=load_history,
                deliver_prelude=_deliver_prelude,
            )) as stream:
                async for gen_event in stream:
                    etype = gen_event.get("type")
                    action = gen_event.get("action", {})
                    atype = action.get("type")
                    if etype == "action" and atype == "mute_chat" and action.get("status") == "muted":
                        target = action["chat_id"]
                        self.discard_muted_batch(target)
                        if target == chat_id:
                            has_silence_action = True
                    if etype == "error":
                        # An operational alert belongs to the account itself,
                        # regardless of whether the conversation was interrupted.
                        await notify_pipeline_error(client, bot.me.id, gen_event["error"])

                    # If a new message arrived or the peer started typing
                    # mid-generation → stop and wait for their message.
                    # The batch was already drained: put it back if nothing was
                    # delivered yet, otherwise this turn would be silently lost.
                    reason = interrupted()
                    if reason is not None:
                        if not sent_any and not has_silence_action and not attempted_note:
                            self._restore_pending(chat_id, pending, media)
                        print(f"[Batch] Interrupted during generation ({reason}) — batch restored")
                        return True

                    if etype == "thought":
                        if gen_event.get("thoughts"):
                            full_response = gen_event.get("thoughts")
                    elif etype == "action":
                        if atype == "send_message":
                            print(f"[Tool] send_message ready (will send via reply): "
                                  f"{(action.get('text') or '')[:80]}")
                        elif atype in ("enter_dialog", "enter_rest", "enter_working"):
                            print(f"\n[Presence] {atype} → {action.get('chat_id', action.get('state', ''))}")
                        elif atype == "start_sleep":
                            has_silence_action = True
                            print(f"\n[Sleep] Started for {action.get('duration_minutes')} min")
                        elif atype == "search_memory":
                            print(f"[Memory] Search: '{action.get('query', '')}'")
                        elif atype == "write_diary":
                            print("\n[Diary] Entry written")
                        elif atype == "update_diary":
                            print("\n[Diary] Entry updated")
                    elif etype == "reply":
                        texts = gen_event.get("texts") or ([gen_event.get("text")] if gen_event.get("text") else [])
                        via = gen_event.get("via", "bubbles")
                        joined = "\n".join(t for t in texts if t)
                        full_response = joined or full_response
                        # Recipient comes from focus/grant, not the event.
                        ok = await _send_bubbles(texts, turn, via)
                        if not ok:
                            # Interrupted before send → restart batch.
                            post_check = interrupted()
                            if post_check is not None and not sent_any and not attempted_note:
                                self._restore_pending(chat_id, pending, media)
                                return True
                    elif etype == "silence":
                        has_silence_action = True
                        print(f"\n[Skip] {gen_event.get('reason', '')}")
                    elif etype == "search_result":
                        print("  [Search results added to context]")
                    elif etype == "done":
                        result = gen_event.get("result", {})
                        if result.get("reply_text"):
                            full_response = result.get("reply_text", full_response)
                        if result.get("silence_reason") and not sent_any:
                            has_silence_action = True

            # ── Post-processing (no-answer save) ──
            # No fallback sends: dialog answers arrive via `reply` bubbles,
            # rest answers via enter_dialog/send_message tools.
            # Don't do anything while the user is typing or a new message
            # arrived — restore the batch and wait for the full message instead.
            post_reason = interrupted()
            if post_reason is not None:
                if not sent_any and not has_silence_action and not attempted_note:
                    self._restore_pending(chat_id, pending, media)
                print(f"[Batch] Interrupted after generation ({post_reason}) — batch restored")
                return True
            if not sent_any:
                if has_silence_action:
                    print("[Skip] No answer this turn")
                    self._add_chunk(chat_id, str(bot.me.id), content="", kind="silence",
                                    llm_full_response=full_response, token_count=0, type='raw')
                else:
                    print("[Skip] No reply — no answer")

            return False
        except asyncio.CancelledError:
            raise
        except Exception:
            import traceback
            print("[❌ CRITICAL ERROR] Unhandled batch exception:")
            traceback.print_exc()
            return False
