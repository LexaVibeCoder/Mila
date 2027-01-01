import asyncio
from pytdbot import Client, types
from config import settings
from core.context.buffer import (
    get_context_within_token_limit, format_created_at_local,
    peek_oldest_messages_by_tokens, compress_messages_into_summary,
    get_total_entries, get_total_message_tokens
)
from core.context.history import build_dialog_history
from core.chat_activity import chat_activity
from core.db import ensure_chat_exists
from core.delivery import is_chat_target
from core.events import Notification
from core.groups.controller import GroupController
from core.groups import outbox
from core.llm.summary_guard import (
    SUMMARY_LANGUAGE_RULES, SUMMARY_STYLE_RULES, add_period_prefix, contains_cjk
)
from core.llm.embeddings import EmbeddingClient
from core.llm.turn_memory import context_limit
from core.memory.indexer import get_indexer
from core.memory.message_archive import backfill_archive, order_context_messages
from core.pipeline import ThinkPipeline
from core.llm.client import LLMRequestError
from core.llm.alerts import report_llm_failure, run_alert_delivery
from core.sleep.manager import (
    recover_from_crash,
    start_auto_sleep_scheduler
)
from core.presence import (
    get_presence, is_in_dialog_with, set_presence_change_listener,
    start_auto_rest_scheduler, stop_auto_rest_scheduler,
)
from core.queue import MessageCoordinate
from core.tg_adapter import (
    classify_message_content, extract_sender_user_id, get_chat,
    mark_chat_read, set_online,
)
from core.tg_auth import register_auth_handlers
from core.media_context import MediaContext, add_saved_descriptions


class MilaUserbot:
    def __init__(self):
        self.app = Client(
            api_id=settings.API_ID,
            api_hash=settings.API_HASH,
            files_directory=settings.TD_FILES_DIRECTORY,
            database_encryption_key=settings.TD_DATABASE_ENCRYPTION_KEY,
            device_model=settings.DEVICE_MODEL,
            use_message_database=True,
            use_chat_info_database=True,
            use_file_database=True,
            td_verbosity=settings.TD_VERBOSITY,
            user_bot=True,
        )
        self.emb = EmbeddingClient()
        self.indexer = get_indexer(embedder=self.emb)
        self.text_memory = self.indexer.vector
        self.pipeline = None
        self.me = None
        # Cheap summarizer for daytime context compression
        self.summarizer_llm = None  # lazy init
        # Per-chat batching / debounce coordinator
        self.messages = MessageCoordinate(self)
        self.groups = GroupController(self)
        self._ready = asyncio.Event()
        self._periodic_save_task: asyncio.Task | None = None
        self._heartbeat_task: asyncio.Task | None = None
        self._telegram_presence_task: asyncio.Task | None = None
        self._memory_maintenance_task: asyncio.Task | None = None
        self._media_task: asyncio.Task | None = None

        register_auth_handlers(self.app, phone_hint=settings.PHONE_NUMBER or "")

        @self.app.on_updateAuthorizationState()
        async def _mark_ready(c: Client, update: types.UpdateAuthorizationState):
            if isinstance(
                update.authorization_state, types.AuthorizationStateReady
            ):
                self._ready.set()

        @self.app.on_message()
        async def _on_td_message(c: Client, message: types.Message):
            await self.handle_new_message(c, message)

        @self.app.on_updateMessageSendSucceeded()
        async def _on_td_send_confirmed(c: Client, update: types.UpdateMessageSendSucceeded):
            # The sending coroutine may be cancelled while TDLib is still
            # delivering the message. The archive deduplicates by Telegram ID.
            if update.message.is_outgoing:
                from core.tg_adapter import note_prelude_ack
                note_prelude_ack(c, update)
                outbox.acknowledge(update)
                await self.handle_new_message(c, update.message)

        @self.app.on_updateMessageSendFailed()
        async def _on_td_send_failed(c: Client, update: types.UpdateMessageSendFailed):
            from core.tg_adapter import note_prelude_ack
            note_prelude_ack(c, update, failed=True)
            outbox.acknowledge(update, failed=True)

        @self.app.on_updateUser()
        async def _on_account_update(c: Client, update: types.UpdateUser):
            if self.me and update.user and update.user.id == self.me.id:
                self.me = update.user

        @self.app.on_updateChatMember()
        async def _on_member(c: Client, update: types.UpdateChatMember):
            self.groups.member_update(c, update)

        @self.app.on_updateChatHasProtectedContent()
        async def _on_chat_protection(c: Client, update: types.UpdateChatHasProtectedContent):
            if update.has_protected_content and update.chat_id:
                from core.groups.media_worker import revoke_chat
                revoke_chat(update.chat_id)

        @self.app.on_updateMessageContent()
        async def _on_content(c: Client, update: types.UpdateMessageContent):
            self.handle_content_update(update)

        @self.app.on_updateDeleteMessages()
        async def _on_deleted(c: Client, update: types.UpdateDeleteMessages):
            self.handle_delete_update(update)

        # Peer typing (updateChatAction): if the human is typing, the
        # batcher stops generation and waits for their message.
        # Decorator name is auto-generated by pytdbot, so fall back to
        # add_handler("updateChatAction") if it ever changes.
        async def _on_chat_action(c: Client, update):
            try:
                my_id = None
                if self.me is not None:
                    my_id = getattr(self.me, "id", None)
                from core.groups.normalize import provisional_key
                from core.groups.policy import policy_for
                key = provisional_key(update)
                if key and (policy := policy_for(key)) and policy.active:
                    self.groups.typing.update(update)
                    return
                await self.messages.handle_typing_update(c, update, my_id=my_id)
            except Exception:
                pass

        try:
            decorator = getattr(self.app, "on_updateChatAction", None)
            if callable(decorator):
                decorator()(_on_chat_action)
            else:
                self.app.add_handler("updateChatAction", _on_chat_action)
        except Exception:
            try:
                self.app.add_handler("updateChatAction", _on_chat_action)
            except Exception:
                pass

    async def start(self):
        # Crash recovery: check if previous sleep was interrupted
        await recover_from_crash()
        from core.groups import recovery
        recovered = await asyncio.to_thread(recovery.prepare)
        await asyncio.to_thread(backfill_archive)

        await self.app.start(wait_login=False)
        try:
            await asyncio.wait_for(self._ready.wait(), timeout=300)
        except asyncio.TimeoutError:
            raise RuntimeError(
                "TDLib login timed out. Run 'python create_session.py' once "
                "to authorize, then restart."
            )
        self.me = await self.app.getMe()
        if isinstance(self.me, types.Error):
            raise RuntimeError(f"TDLib getMe failed: {self.me.message}")
        # Persist our own sender id: chunks store outgoing bubbles under it,
        # and Observatory must not present Mila as one of her own users.
        from core.db import set_bot_user_id
        set_bot_user_id(str(self.me.id))
        username = ""
        if self.me.usernames and self.me.usernames.editable_username:
            username = f" (@{self.me.usernames.editable_username})"
        print(f"Bot started as {self.me.first_name}{username}")

        # Initialize pipeline after getting bot identity
        self.pipeline = ThinkPipeline(
            text_memory=self.text_memory,
            embedding_client=self.emb,
            user_id="system",
            chat_id="system",
            my_user_id=str(self.me.id)
        )
        self.pipeline.group_controller = self.groups
        self.pipeline.media_context = MediaContext(self.app)
        self._media_task = asyncio.create_task(self.pipeline.media_context.run())
        self.groups.start(recovered)
        from core.memory.session_memory import run as run_session_memory
        self._session_memory_task = asyncio.create_task(run_session_memory())

        if settings.TD_DATABASE_ENCRYPTION_KEY == "mila-tdlib-key-change-me":
            print(
                "[Security] WARNING: using default TD_DATABASE_ENCRYPTION_KEY. "
                "Set a unique value in .env (existing data/tdlib was encrypted "
                "with the current key — change it only with a fresh data dir)."
            )

        self._periodic_save_task = asyncio.create_task(self.periodic_save())
        self._heartbeat_task = asyncio.create_task(self._heartbeat_loop())
        changed = asyncio.Event()
        loop = asyncio.get_running_loop()
        set_presence_change_listener(lambda: loop.call_soon_threadsafe(changed.set))
        self._telegram_presence_task = asyncio.create_task(self._watch_telegram_presence(changed))
        self._alert_task = asyncio.create_task(run_alert_delivery(self.app, self.me.id))
        # Startup repair + retry queue for failed embeddings (M1/M2).
        self._memory_maintenance_task = asyncio.create_task(
            self._memory_maintenance_loop())

        # Start auto-sleep scheduler
        start_auto_sleep_scheduler()
        # Auto-exit dialog → rest after 5 min of silence in focus chat.
        # Typing check prevents kicking her out mid-typing.
        start_auto_rest_scheduler(
            typing_checker=lambda chat_id: self.messages.is_user_typing(chat_id)
        )
        # Proactive: state_agent every 27 min of global silence.
        try:
            from core.proactive import start_proactive_scheduler
            start_proactive_scheduler(self)
        except Exception as e:
            print(f"[Proactive] scheduler start failed: {e}")

    async def _watch_telegram_presence(self, changed: asyncio.Event) -> None:
        """Mirror the saved dialogue focus onto the authorized Telegram session."""
        online = None
        read_focus = None
        while True:
            changed.clear()
            try:
                presence = get_presence()
                focus = presence["focus_chat_id"] if presence["state"] == "dialog" else None
                should_be_online = is_chat_target(focus)
                if online != should_be_online:
                    accepted = await set_online(self.app, should_be_online)
                    online = should_be_online if accepted else None
                if should_be_online and presence.get("focus_topic_id") is None:
                    focus_key = (focus, presence["generation"])
                    def current_focus():
                        actual=get_presence()
                        return actual.get('generation')==focus_key[1] and actual.get('state')=='dialog' and actual.get('focus_chat_id')==focus and actual.get('focus_topic_id') is None
                    if read_focus != focus_key and await mark_chat_read(
                        self.app, int(focus), still_focused=current_focus,
                        activity_generation=focus_key[1],
                    ):
                        read_focus = focus_key
                else:
                    read_focus = None
            except Exception as exc:
                print(f"[TG] Could not sync presence: {type(exc).__name__}")
            try:
                # Retry failures and catch writes from the Observatory process.
                async with asyncio.timeout(5):
                    await changed.wait()
            except TimeoutError:
                pass

    async def _heartbeat_loop(self):
        """Fresh data/bot_heartbeat = healthy for compose healthcheck."""
        import os
        import time
        try:
            while True:
                try:
                    os.makedirs("data", exist_ok=True)
                    with open("data/bot_heartbeat", "w", encoding="utf-8") as f:
                        f.write(str(time.time()))
                except Exception:
                    pass
                await asyncio.sleep(30)
        except asyncio.CancelledError:
            pass

    async def periodic_save(self):
        try:
            while True:
                await asyncio.sleep(settings.FAISS_SAVE_INTERVAL_MIN * 60)
                try:
                    self.text_memory.save()
                except Exception as e:
                    print(f"[Periodic Save Error] {e}")
        except asyncio.CancelledError:
            pass

    async def _memory_maintenance_loop(self):
        """Rebuild a missing index once, then retry rows with NULL faiss_id.

        Observability for the whole subsystem is exposed by
        GET /api/memory/health in the Observatory.
        """
        try:
            try:
                health = await self.indexer.ensure_index_ready()
                print(f"[Memory] index ready: memories={health['memories']['ntotal']}/"
                      f"{health['memories']['db_total']}, "
                      f"chunks={health['chunks']['ntotal']}/{health['chunks']['db_total']}")
            except Exception as e:
                print(f"[Memory] startup index check failed: {e}")

            interval = max(30, int(getattr(settings, "MEMORY_REINDEX_INTERVAL_SEC", 120)))
            while True:
                await asyncio.sleep(interval)
                try:
                    # Refresh vectors written by the Observatory, repair an
                    # index that disappeared/corrupted, then drain the queue.
                    await self.indexer.ensure_index_ready()
                except Exception as e:
                    print(f"[Memory] periodic reindex failed: {e}")
        except asyncio.CancelledError:
            pass

    async def _ensure_summarizer(self):
        """Use the current main model and its provider for daytime summaries."""
        from Mila_observatory.llm_manager import llm_manager

        self.summarizer_llm = llm_manager.get_main_client()

    async def _compress_context(self, chat_id: str):
        """
        If context buffer has too many message tokens, compress the oldest ones into a summary.
        Called BEFORE each new message processing to keep context within limits.

        Uses token-based counting: only message-type entries count toward the limit.
        Summaries are excluded from the limit (they're already compressed).
        """
        total_message_tokens = get_total_message_tokens(chat_id)
        max_tokens = context_limit()
        chunk_tokens = settings.CONTEXT_SUMMARIZE_CHUNK_TOKENS

        if total_message_tokens <= max_tokens:
            return  # No compression needed

        # Peek (no deletion yet) — originals are removed only after the
        # LLM summary succeeds. A failed summarization keeps history intact
        # and retries on the next message instead of losing ~chunk_tokens.
        oldest_messages = peek_oldest_messages_by_tokens(chat_id, chunk_tokens)
        if not oldest_messages:
            return

        # Format them for summarization. Stored timestamps are UTC (S12), the
        # model reasons about the user's local day — convert at the edge.
        presented = [m for m in add_saved_descriptions(oldest_messages) if (m.get("content") or "").strip()]
        presented_ids = {m["id"] for m in presented}
        oldest_messages = [m for m in oldest_messages if m["id"] in presented_ids]
        texts_to_summarize = "\n".join(
            f"[{format_created_at_local(m.get('created_at', ''))[:10]}] {m['content']}"
            for m in presented
        )

        if not texts_to_summarize.strip():
            return

        # Generate summary using cheap LLM. Same language contract as the night
        # summarizer (S10/S11): Russian only, glossary, no translated names.
        await self._ensure_summarizer()
        summary_text = ""
        for _attempt in range(2):
            try:
                summary_prompt = (
                    "Summarize the following conversation into a brief summary (2-3 sentences). "
                    "Only include facts: what was discussed, key topics. "
                    "Do not add interpretations.\n"
                    f"{SUMMARY_LANGUAGE_RULES}\n"
                    f"{SUMMARY_STYLE_RULES}\n\n"
                    f"{texts_to_summarize}"
                )
                response = await self.summarizer_llm.generate(
                    messages=[{"role": "user", "content": summary_prompt}],
                    max_tokens=300,
                    temperature=0.3,
                )
                summary_text = (response.get("thoughts", "") or "").strip()
            except Exception as e:
                await report_llm_failure("Дневное сжатие контекста", e)
                return

            if not summary_text:
                await report_llm_failure("Дневное сжатие контекста", LLMRequestError(None, message="Пустая сводка"))
                return
            if not contains_cjk(summary_text):
                break
            # S10: one rewrite request; a persistently Chinese summary is dropped
            # so a Chinese blob never enters the context of a Russian dialog.
            print("[Context Compression] summary contained CJK — asking for Russian")
            summary_text = ""
        if not summary_text:
            await report_llm_failure("Дневное сжатие контекста", LLMRequestError(
                None, message="Не удалось получить сводку на русском языке"))
            return

        # The stored summary carries the local date span of the messages it
        # replaces; the LLM is told not to write one itself.
        summary_text = add_period_prefix(summary_text, oldest_messages)

        # S8/M5: insert the summary and delete exactly those messages in ONE
        # transaction — a crash in between can no longer duplicate the summary
        # next to the messages it summarizes, nor lose messages.
        try:
            _summary_id, removed = compress_messages_into_summary(
                chat_id, summary_text, [m["id"] for m in oldest_messages], expected_rows=oldest_messages)
        except Exception as e:
            print(f"[Context Compression Error] compress failed: {e} — keeping original messages")
            return

        # Log token-based stats
        remaining_tokens = get_total_message_tokens(chat_id)
        print(f"[Context Compressed] {removed} messages (~{chunk_tokens} tokens) → summary. "
              f"Message tokens remaining: {remaining_tokens}/{max_tokens}. "
              f"Total entries: {get_total_entries(chat_id)}.")

    def _build_histories(self, chat_id: str) -> tuple[list[dict], list[dict]]:
        """Render the token-limited history, retaining media IDs only internally."""
        snapshot = get_context_within_token_limit(chat_id, context_limit(), True)
        context_entries = order_context_messages(chat_id, snapshot)
        agent_internal = build_dialog_history(context_entries)
        if hasattr(snapshot,"sources"):
            from core.memory.source_trace import SourceList
            agent_internal = SourceList(agent_internal,snapshot.sources)
        user_visible = [{"role": msg["role"], "content": msg["content"]} for msg in agent_internal]
        return user_visible, agent_internal

    def _resolve_roles_in_histories(self, histories: list[dict], chat_id: str) -> list[dict]:
        """
        Roles are now stored directly in the context buffer, so histories are
        already correctly attributed. Kept as a pass-through for callers.
        """
        return histories

    async def mark_group_read(self, data) -> bool:
        """Publish only an exact, already committed set of displayed versions."""
        from contextlib import closing
        from core import db
        from core.groups.attention import awake
        from core.tg_adapter import mark_group_read

        def current():
            if self.groups.stopped or not awake():
                return False
            with closing(db.get_conn()) as conn:
                return data.valid(conn) and all(conn.execute(
                    "SELECT 1 FROM group_seen WHERE chat_id=? AND topic_id=? AND seq=? AND version=?",
                    (*event.key.ids, event.seq, event.version)).fetchone() for event in data.seen)

        return await mark_group_read(self.app, data.visit.key, data.seen, current=current, activity_generation=data.visit.generation,verify_empty=True)

    async def handle_text_message(self, client: Client, message: types.Message):
        """Thin delegator — the batching/processing lives in self.messages."""
        return await self.messages.handle(client, message)

    def handle_content_update(self, update):
        self.messages.apply_content_update(update)
        if getattr(self, "groups", None):
            self.groups.edit(update)

    def handle_delete_update(self, update):
        self.messages.apply_delete_update(update)
        if getattr(self, "groups", None):
            self.groups.delete(update)

    async def handle_new_message(self, client: Client, message: types.Message):
        # Corrections can arrive while resolving the peer through TDLib.
        key = (str(message.chat_id),message.id)
        slot = self.messages._inflight_new.setdefault(key,{"readers":0})
        slot["readers"] += 1
        try:
            return await self._verified_new_message(client,message)
        finally:
            slot["readers"] -= 1
            if not slot["readers"]:
                self.messages._inflight_new.pop(key,None)

    async def _verified_new_message(self, client, message):
        """Only verified private chats can reach the private capture path."""
        if message.is_outgoing and (message.sending_state or message.scheduling_state):
            outbox.bind_pending(message)
            return
        groups = getattr(self, "groups", None)
        chat = await groups.resolve(client, message) if groups else await get_chat(client, message.chat_id)
        if not isinstance(getattr(chat, "type", None), types.ChatTypePrivate):
            return
        if not message.is_outgoing:
            accepted = await self.handle_text_message(client, message)
            if accepted is not False and is_in_dialog_with(str(message.chat_id)):
                gen=get_presence().get('generation')
                def current_focus():
                    actual=get_presence()
                    return actual.get('generation')==gen and actual.get('state')=='dialog' and actual.get('focus_chat_id')==str(message.chat_id) and actual.get('focus_topic_id') is None
                await mark_chat_read(client,message.chat_id,message.id,still_focused=current_focus,activity_generation=gen,exact_read=accepted is True)
            return

        # Notifications written to Saved Messages can carry diagnostics.
        sender_id = extract_sender_user_id(message.sender_id) or getattr(self.me, "id", None)
        if sender_id is None or chat.type.user_id == sender_id:
            return
        chat_id, user_id = str(message.chat_id), str(sender_id)
        async with chat_activity(chat_id):
            # The lease may await a concurrent Observatory deletion. Consult the
            # in-flight correction only AFTER acquiring it, so no edit/delete
            # that arrived while waiting can be superseded by this older event.
            slot = self.messages._inflight_new[(chat_id,message.id)]
            if "correction" in slot:
                verified = slot["correction"]
                if verified is None:
                    from core.memory.originals import remember_withdrawn
                    remember_withdrawn(chat_id,message.id)
                    return
                kind,caption,hint = verified.kind,verified.text,verified.extra_hint
            else:
                kind, caption, _, hint = classify_message_content(message)
            notification = Notification(kind, chat_id, user_id, text=caption, extra_hint=hint)
            ensure_chat_exists(chat_id, chat.title)
            self.indexer.add_chunk(
                chat_id, user_id, notification.placeholder_text() or f"[{kind}]",
                kind=kind, telegram_message_id=message.id, role="assistant",
                created_at=message.date,
            )

    async def stop(self):
        set_presence_change_listener(None)
        if getattr(self, "groups", None):
            await self.groups.close()
        for attr in ("_periodic_save_task", "_heartbeat_task", "_alert_task",
                     "_memory_maintenance_task", "_telegram_presence_task", "_session_memory_task"):
            task = getattr(self, attr, None)
            if task is not None:
                task.cancel()
                try:
                    await task
                except asyncio.CancelledError:
                    pass
                setattr(self, attr, None)
        # Cancel per-chat workers so docker stop doesn't strand a turn mid-LLM.
        try:
            tasks = list(getattr(self.messages, "_tasks", {}).values())
            for t in tasks:
                try:
                    t.cancel()
                except Exception:
                    pass
            for t in tasks:
                try:
                    await t
                except (asyncio.CancelledError, Exception):
                    pass
        except Exception:
            pass
        media_task = getattr(self, "_media_task", None)
        if media_task is not None:
            media_task.cancel()
            await asyncio.gather(media_task, return_exceptions=True)
            self._media_task = None
        # Stop auto-sleep scheduler.
        try:
            from core.sleep.manager import _auto_sleep_task
            if _auto_sleep_task is not None and not _auto_sleep_task.done():
                _auto_sleep_task.cancel()
        except Exception:
            pass
        try:
            stop_auto_rest_scheduler()
        except Exception:
            pass
        try:
            from core.proactive import stop_proactive_scheduler
            stop_proactive_scheduler()
        except Exception:
            pass
        try:
            self.text_memory.save()
        except Exception as e:
            print(f"[Stop Save Error] {e}")
        if self.me is not None and not isinstance(self.me, types.Error):
            await set_online(self.app, False)
        await self.app.stop()
