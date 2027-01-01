"""
Direct-tool reasoning pipeline.

Scheme:
  rest/working --notification(last + 5-10 prev)--> enter_dialog -->
  dialog --[search_memory/diary directly]--> plain text reply.

- tool_choice is always "auto": the model herself decides when a tool
  is needed.
- dialog replies are plain text; bubbles are separated by blank lines.
  An empty reply means no answer.
- rest/working replies only via enter_dialog (full) or send_message
  (one short note); empty reply with no tools means no answer.

Each turn produces a detailed JSON log saved to LOG_DIR.
"""

import json
import re
import os
import time
import traceback
import uuid
import asyncio
from difflib import unified_diff
from typing import List, Dict, Any, Optional, AsyncGenerator

from config import settings
from core.local_time import now_local
from core.replies import split_reply_bubbles, strip_leading_timestamp
from core.pipeline_logs import PIPELINE_LOG_LIMIT, pipeline_log_files
from core.action_journal import get_journal_context
from core.delivery import TurnContext
from core.llm.client import LLMClient, LLMRequestError
from core.tools.executor import ToolExecutor, get_tool_definitions, private_action_error
from core.llm.persona import build_main_llm_system_prompt, build_acting_prompt
from core.llm.turn_memory import ContextBudgetExceeded, context_budget, notice_messages, trim_private_history, fit_private_activity, fit_system_activity
from core.llm.embeddings import EmbeddingClient
from core.media import build_multimodal_parts, describe_message_content
from core.media_context import MEDIA_REJECTION, MediaContext
from core.memory.vector import VectorMemory
from core.needs.tracker import get_tracker as get_needs_tracker


# Try to import Observatory modules for dynamic config
try:
    from Mila_observatory.llm_manager import llm_manager
    from Mila_observatory.runtime import runtime_config
    HAS_OBSERVATORY = True
except ImportError:
    HAS_OBSERVATORY = False

MAX_THINK_ITERATIONS = 7
# Keep old runtime key name for compat (Observatory panel knob).
MAX_TOOL_ITERATIONS = MAX_THINK_ITERATIONS


class IterationLimitError(RuntimeError):
    """The model used the full turn budget without a final decision."""


def _max_iterations() -> int:
    """Tool-loop cap: Observatory knob wins, builtin default otherwise."""
    if HAS_OBSERVATORY:
        try:
            value = runtime_config.get(
                "pipeline.max_think_iterations", MAX_THINK_ITERATIONS
            )
            if isinstance(value, int) and value > 0:
                return value
        except Exception:
            pass
    return MAX_THINK_ITERATIONS


def _tool_choice() -> str:
    """Always auto for the main pipeline.

    The old default was "required" for the Think wrapper. With direct tools
    + content replies, "required" would force a tool call every turn and the
    model could never just reply or stay silent. Night/sleep workers keep
    their own tool_choice.
    """
    if HAS_OBSERVATORY:
        try:
            v = runtime_config.get("llm.tool_choice", "auto")
            if v == "required":
                print("  [Pipeline] runtime llm.tool_choice=required overridden to auto (direct-tool scheme)")
                return "auto"
            if isinstance(v, str) and v:
                return v
        except Exception:
            pass
    return "auto"


def _get_presence_state() -> dict:
    try:
        from core.presence import get_presence
        return get_presence()
    except Exception:
        return {"_unavailable": True, "state": "rest", "focus_chat_id": None,
                "focus_user_name": None, "note": "", "updated_at": None}


# Reminder when rest/working returns text without entering dialog.
REST_CONTENT_REMINDER = (
    "PROTOCOL: you are in rest/working. Text replies from here are IGNORED. "
    "To talk, call enter_dialog with a known chat_alias and a non-empty note first "
    "(you will be called again in dialog, then answer there). "
    "Only if send_message is available for a new notification, a one-line acknowledgement may use it once. "
    "To skip, return an empty reply with no tool calls."
)


def _context_delta(previous: list[dict], current: list[dict]) -> dict:
    """Keep the shared prefix and record the new tail in request order."""
    keep = 0
    for before, after in zip(previous, current):
        if before != after:
            break
        keep += 1
    return {
        "removed_count": len(previous) - keep,
        "added_messages": current[keep:],
    }


def _log_entry(result: dict, user_message: str, user_id: str, chat_id: str, now) -> dict:
    """Same turn format for local files and access-controlled group details."""
    log_entry = {
        "timestamp": now.isoformat(),
        "turn_id": result.get("turn_id"),
        "user_id": user_id,
        "chat_id": chat_id,
        "success": result.get("success", False),
        "error": result.get("error"),
        "error_code": result.get("error_code"),
        "timing": result.get("timing", {}),
        "system_prompt": result.get("system_prompt", ""),
        "llm_messages": result.get("llm_messages", []),
        "trigger": result.get("trigger"),
        "user_message": user_message,
        "llm_iterations": result.get("llm_iterations", []),
        "actions": result.get("actions", []),
        "thoughts": result.get("thoughts", ""),
        "reply_text": result.get("reply_text", ""),
        "reply_texts": result.get("reply_texts", []),
        "reply_via": result.get("reply_via", ""),
        "reply_chat_id": result.get("reply_chat_id", ""),
        "prelude_deliveries": result.get("prelude_deliveries", []),
        "silence_reason": result.get("silence_reason", ""),
        "traceback": result.get("traceback", None),
    }
    if result.get("proactive") is not None:
        log_entry["proactive"] = result["proactive"]
    if not log_entry["llm_iterations"]:
        log_entry["raw_llm_responses"] = result.get("raw_llm_responses", [])

    return log_entry


async def save_pipeline_log(result: dict, user_message: str, user_id: str, chat_id: str) -> None:
    """Persist one Pipeline entry atomically and rotate old files."""
    log_dir = settings.LOG_DIR
    now = now_local()
    log_entry = _log_entry(result, user_message, user_id, chat_id, now)
    filename = f"pipeline_{now.strftime('%Y%m%d_%H%M%S_%f')}_{uuid.uuid4().hex[:8]}.json"
    filepath = os.path.join(log_dir, filename)
    temp_path = filepath + ".tmp"

    def write_log():
        from contextlib import closing
        from core import db
        from core.memory import source_trace
        from core.memory.originals import link_sources
        trace = result.get("_original_sources")
        if not trace:
            return publish(log_entry)
        with closing(db.get_conn()) as conn, conn:
            conn.execute("BEGIN IMMEDIATE")
            if not source_trace.valid(conn, trace):
                return publish(source_trace.redacted(log_entry))
            for cid,(chat,version) in trace.items():
                link_sources(conn,"turn_log",filename,chat,{cid:version})
            publish({**log_entry,"source_chats":sorted({v[0] for v in trace.values()})})
            # The log files and their dependency metadata share a bounded lifetime.
            names = [p.name for _,p in pipeline_log_files(log_dir)]
            conn.execute("DELETE FROM private_original_refs WHERE kind='turn_log' AND "
                         "item_id NOT IN (SELECT value FROM json_each(?))", (json.dumps(names),))

    def publish(entry):
        os.makedirs(log_dir, exist_ok=True)
        try:
            with open(temp_path, "x", encoding="utf-8") as f:
                json.dump(entry, f, ensure_ascii=False, indent=2, default=str)
            os.replace(temp_path, filepath)
        finally:
            if os.path.exists(temp_path):
                os.unlink(temp_path)
        for _, old in pipeline_log_files(log_dir)[PIPELINE_LOG_LIMIT:]:
            try:
                os.unlink(old)
            except OSError:
                pass

    try:
        await asyncio.to_thread(write_log)
        print(f"[Log] Saved to {filepath}")
    except Exception as e:
        print(f"[Log Error] Failed to save log: {e}")


class ThinkPipeline:
    """Direct-tool pipeline (kept name for backward compat with bot.py).

    Alias: MilaPipeline.
    """

    @staticmethod
    async def group_notification(notice, preview: dict, tools: list) -> tuple[str, dict]:
        """A single choice with no private context, tool loop, provider state or transcript."""
        from core.groups import budget, turns
        from core.tools.executor import single_action

        activity = {}
        system = build_acting_prompt("groups/notice", "groups/grounding", target_chat=notice.key.chat_id,
                                     target_topic=notice.key.topic_id, activity_out=activity,
                                     include_activity=notice.primary.policy.active and notice.primary.policy.permits("main"))
        try:
            messages = notice_messages(system, preview, tools, activity=activity.get("self_activity"))
        except ContextBudgetExceeded:
            return "overload", {}

        async def request(usage):
            return await turns.complete(notice.primary.policy, notice.attempts, messages, tools, usage,activity_base=system)

        try:
            answer = await budget.call(notice.primary.policy, "main", request,
                                       queued=time.time() - notice.primary.event.received)
        except budget.CallDenied as exc:
            return exc.code, {}
        choice, args = single_action(answer, tools)
        return choice, {} if choice == "plain_text" else args

    def __init__(
        self,
        text_memory: VectorMemory,
        embedding_client: EmbeddingClient,
        user_id: str,
        chat_id: str,
        my_user_id: str = None,
    ):
        self.text_memory = text_memory
        self.emb_client = embedding_client
        self.user_id = user_id
        self.chat_id = chat_id
        self.my_user_id = my_user_id
        self.media_context: MediaContext | None = None
        self.group_controller = None

        if not HAS_OBSERVATORY:
            self._fallback_llm = LLMClient()

    @property
    def main_llm(self) -> LLMClient:
        if HAS_OBSERVATORY:
            return llm_manager.get_main_client()
        return self._fallback_llm

    # ------------------------------------------------------------------
    # Helpers
    # ------------------------------------------------------------------

    def _current_tool_defs(self, include_proactive: bool = False,
                           state: str | None = None, notification_alias: str | None = None) -> List[Dict]:
        # `state` comes from the turn snapshot. Re-reading global presence here
        # would let a parallel chat's enter_dialog change this turn's tools.
        if state is None:
            state = _get_presence_state().get("state", "rest")
        return get_tool_definitions(presence_state=state, include_proactive=include_proactive,
                                    notification_alias=notification_alias)

    def _build_notification_block(self, batch_text: str, chat_id: str | None = None,
                                  presence: dict | None = None) -> Optional[str]:
        """Explicit notification wrapper for rest/working.

        History (agent_internal_history) already carries 5-10+ previous
        messages within the token limit; this block marks which part is the
        NEW notification vs context so the model in rest can decide whether
        enter_dialog is worth it.

        `presence` is the turn snapshot; without it the current global state
        is read (legacy callers/tests).
        """
        presence = presence if presence is not None else _get_presence_state()
        state = presence.get("state", "rest")
        if state == "dialog" and str(presence.get("focus_chat_id")) == str(chat_id):
            return None
        last = (batch_text or "").strip()[:2000]
        if not last:
            return None
        from core.db import get_chat_alias
        # Sandbox snapshots carry their own alias (no chats row exists).
        alias = (presence.get("chat_alias") or get_chat_alias(chat_id or self.chat_id) or "неизвестный чат")
        return json.dumps({"notification": {"chat_alias": alias, "chat_label": f"Личка · {alias}", "text": last}},
                          ensure_ascii=False)

    @staticmethod
    def _tool_calls_to_actions(tool_calls) -> List[Dict]:
        """Convert OpenAI tool_calls to executor action dicts.

        Preserve invalid calls so the model can correct them before answering.
        """
        actions: List[Dict] = []
        for tc in tool_calls or []:
            action = {"action_type": tc.function.name,
                      "_call_id": getattr(tc, "id", None)}
            try:
                params = json.loads(tc.function.arguments)
            except (ValueError, TypeError):
                params = None
            if isinstance(params, dict):
                action["params"] = params
            else:
                action["error"] = "Аргументы инструмента должны быть корректным JSON-объектом."
            actions.append(action)
        return actions

    async def _execute_single_action(self, action: Dict, user_id: str | None = None, chat_id: str | None = None,
                                     seen_memories: set[str] | None = None,
                                     sandbox: bool = False,
                                     sandbox_context=None) -> Dict:
        """Execute a single direct-tool action with an explicit request context.

        user_id/chat_id are snapshotted per-turn by the caller so two parallel
        chats can't overwrite each other's Tools via self.user_id mutation.
        seen_memories is shared by all searches within the turn to keep
        duplicate facts out of the context.
        sandbox keeps the turn away from global DB state; sandbox_context maps
        diary/presence/notes to the Observatory test session.
        """
        executor = ToolExecutor(
            text_memory=self.text_memory,
            embedding_client=self.emb_client,
            current_user_id=user_id or self.user_id,
            chat_id=chat_id or self.chat_id,
            seen_memories=seen_memories,
            sandbox=sandbox,
            sandbox_context=sandbox_context,
        )
        return await executor.execute_action(action)

    @staticmethod
    def _attach_media(messages: List[Dict], media: Dict[str, Any],
                      default_chat_id: str = "") -> List[Dict]:
        """Keep explicit media payloads for callers without a Telegram history."""
        media = media or {}
        images = media.get("image_data_urls") or []
        audios = list(media.get("audios") or [])
        if media.get("audio"):
            audios.append(media["audio"])
        messages = [{k: v for k, v in msg.items() if k != "_chunk_id"} for msg in messages]
        if images or audios:
            for msg in reversed(messages):
                if msg.get("role") == "user" and isinstance(msg.get("content"), str):
                    msg["content"] = build_multimodal_parts(msg["content"], images, audios)
                    break
        if media.get("event_line"):
            messages.append({"role": "user", "content": media["event_line"]})
        return messages

    async def _run_stream(
        self,
        user_message: str,
        agent_internal_history: List[Dict[str, str]],
        media: Optional[Dict[str, Any]],
        request_user_id: str | None = None,
        request_chat_id: str | None = None,
        turn: TurnContext | None = None,
        enable_peek: bool = False,
        proactive_block: str | None = None,
        history_loader=None,
        sandbox: bool = False,
        sandbox_context=None,
        sandbox_diary_context: str | None = None,
        deliver_prelude=None,
    ):
        """Yield low-level step dicts; caller translates to public events.

        request_user_id/request_chat_id snapshot the turn: parallel chats
        mutate self.user_id/self.chat_id (queue pinning), so the loop must
        never read self.* mid-flight — only these locals.

        sandbox keeps the turn outside global DB state; sandbox_context maps
        diary/presence/notes to one Observatory test session. The test chat
        receives the same prompts/tools as a real dialog (no test-mode text),
        only the diary block and chat list come from the sandbox.

        Reply steps carry no chat id: the caller routes through the turn's
        focused dialog or an explicit note target. Presence is snapshotted and
        refreshed by this turn's own switches; callers reject stale snapshots.

        Yields internal dicts:
          {"kind": "iteration", "request": {...}, ...}
          {"kind": "llm", "content": str, "tool_calls": [...], "finish_reason": str}
          {"kind": "action", "action": executed_dict}
          {"kind": "reply_bubbles", "texts": [...]}
          {"kind": "reply_tool", "action": executed send_message dict}
          {"kind": "silence", "reason": str}
        """
        sandbox = sandbox or sandbox_context is not None
        req_user = request_user_id or self.user_id
        req_chat = request_chat_id or self.chat_id
        # Snapshot presence once for the whole turn (see docstring).
        presence = (
            dict(turn.presence) if turn is not None
            else _get_presence_state()
        )
        state = presence.get("state", "rest")
        # Re-read bounded activity data at each provider request. A deleted,
        # stopped, muted or renamed chat never retains its old label across an await.
        def refresh_activity():
            if sandbox:
                return ''
            try:
                return get_journal_context(target_chat=focus_chat or req_chat,include_dialogue=True)
            except Exception as e:
                print(f"[Pipeline] journal read failed: {e}")
                return ''

        focus_chat = str(presence.get("focus_chat_id") or "") if state == "dialog" else ""
        def history_for(chat_id):
            rows = history_loader(chat_id) if history_loader and chat_id else []
            from core.memory import source_trace
            source_trace.history(source_trace.active.get(),rows)
            return list(rows)  # routing appends cues; keep the caller's snapshot immutable

        def subject_for(chat_id):
            if not chat_id or chat_id == req_chat:
                return req_user
            try:
                from core.db import get_chat_peer_id
                return get_chat_peer_id(chat_id, self.my_user_id) or "system"
            except Exception:
                return "system"

        if sandbox:
            session_incoming_count = sum(m.get("role") == "user" for m in agent_internal_history)
        service = self.media_context if not sandbox else None
        fresh_ids = set((media or {}).get("fresh_ids") or [])
        prepared = {}
        retirements: dict[str, set[str]] = {}
        text_fallbacks: dict[tuple, str] = {}

        async def prepare(target, history, *, notification_only=False):
            if not service:
                return self._attach_media(history, media or {}, default_chat_id=target)
            cache_key = (target, notification_only)
            if cache_key not in prepared:
                prepared[cache_key], retire = await service.prepare(
                    target, history, fresh_ids if target == req_chat else (),
                    notification_only=notification_only,
                )
                retirements.setdefault(target, set()).update(retire)
            return list(prepared[cache_key])

        messages = await prepare(focus_chat or req_chat, (
            history_for(focus_chat) if focus_chat and focus_chat != req_chat
            else list(agent_internal_history)
        ))
        # A burst may include multiple fresh messages. Keep the entire batch.
        removable = max(0, len(messages) - max(1, len(fresh_ids)))
        notif_block = None
        if proactive_block:
            messages.append({"role": "system", "content": proactive_block})
        else:
            notif_block = self._build_notification_block(user_message or "", chat_id=req_chat,
                                                         presence=presence)
            if notif_block:
                messages.append({"role": "user", "content": notif_block})
        if focus_chat and focus_chat != req_chat and not proactive_block:
            if service and fresh_ids:
                incoming = [msg for msg in agent_internal_history if msg.get("_chunk_id") in fresh_ids]
                messages.extend(await prepare(req_chat, incoming, notification_only=True))
            elif not service and media and (media.get("image_data_urls") or media.get("audios") or media.get("audio")):
                messages.extend(self._attach_media(
                    [{"role": "user", "content": "[Медиа уведомления из другого чата]"}],
                    media, default_chat_id=req_chat,
                ))

        # A visible notification isn't speech addressed to the open chat.
        # Only the actual conversation, or a later explicitly entered dialog,
        # may receive a tool-associated utterance.
        speech_focus = bool(focus_chat and focus_chat == req_chat and not notif_block
                            and not proactive_block and not (media or {}).get("event_line"))

        offered_targets = {}
        group_controller = getattr(self, "group_controller", None) if (not sandbox and turn is not None) else None
        group_revisions = dict(group_controller.bot.messages._revisions) if group_controller else {}
        if sandbox:
            # The sandbox has exactly one chat; showing real aliases would only
            # tempt Mila to write into chats that do not exist here.
            chat_alias_lines = ({sandbox_context.chat_id: f"- Личка · {sandbox_context.alias} ({sandbox_context.user_name})"}
                                if sandbox_context else {})
        else:
            try:
                from core.db import get_available_chats
                available = get_available_chats()
                offered_targets = {c["alias"].casefold(): str(c["chat_id"]) for c in available}
                chat_alias_lines = {
                    c["chat_id"]: f"- Личка · {c['alias']} ({c.get('chat_name') or 'Без имени'})"
                    for c in available
                }
            except Exception:
                chat_alias_lines = {}

        # Being shown a notification doesn't grant the surrounding chat list.
        # A self-selected turn, an open-chat reply, or a switch cannot obtain
        # a one-shot send grant by merely naming a chat or producing text.
        notification_alias = None
        if (turn is not None and turn.incoming_notification and not turn.proactive
                and not proactive_block and turn.chat_id == req_chat and notif_block
                and state in ("rest", "working", "dialog")):
            if sandbox_context and sandbox_context.chat_id == req_chat:
                notification_alias = sandbox_context.alias
            elif not sandbox:
                notification_alias = next((alias for alias, cid in offered_targets.items() if cid == req_chat), None)

        max_iterations = _max_iterations()
        choice = _tool_choice()
        iteration = 0
        previous_messages = []
        previous_prompt = ""
        # Facts already injected by search_memory during this turn. Shared by
        # every search so overlapping queries can't duplicate the same fact.
        seen_memories: set[str] = set()
        seen_calls: set[tuple[str, str]] = set()

        while iteration < max_iterations:
            iteration += 1
            # `presence`/`state` are the turn snapshot, refreshed below only
            # when THIS turn switches state itself. Parallel turns must not
            # bleed their focus into this prompt/tools.
            turn_label = f" · turn {turn.turn_id}" if turn is not None else ""
            print(f"\n── Iteration {iteration}/{max_iterations} [{state}]{turn_label} ──")

            active_chat = focus_chat or req_chat
            journal_context=refresh_activity()
            prompt_kwargs = dict(
                chat_id=active_chat,
                my_user_id=self.my_user_id, presence=presence,
                journal_context="",  # activity added separately over this base
                notification_chat_id=req_chat, notification_user_id=req_user,
                include_portraits=not (sandbox or sandbox_context is not None),
            )
            if sandbox:
                prompt_kwargs["include_live_needs"] = False
                # Test sessions keep their own dialogue history and diary.
                prompt_kwargs["session_incoming_count"] = session_incoming_count
                prompt_kwargs["diary_context_override"] = (
                    sandbox_diary_context or "")
            memory = {}
            main_system_prompt = build_main_llm_system_prompt(
                subject_for(focus_chat), memory_out=memory, **prompt_kwargs)
            if chat_alias_lines:
                main_system_prompt += "\n\n## Доступные личные чаты и алиасы\n" + "\n".join(chat_alias_lines.values())
            # Peek is proactive-only: keep reactive turns clean.
            # After enter_dialog the turn becomes dialog and peek drops out.
            tool_definitions = self._current_tool_defs(
                include_proactive=bool(enable_peek and proactive_block),
                state=state, notification_alias=notification_alias)

            group_offers, group_tools = {}, []
            group_from_private = False
            if group_controller and state == 'dialog' and focus_chat and presence.get('focus_topic_id') is None:
                # This pipeline never opens one group from another group's
                # conversation. A positive persisted private identity is required.
                from core.db import is_private_recipient
                group_from_private = is_private_recipient(focus_chat)
            group_scope = bool(group_controller and (group_from_private or
                               state == 'rest' and turn.proactive and proactive_block))
            if group_scope:
                from core.groups import selection
                group_offers = selection.selectable()
                group_tools = selection.tools(group_offers)
                if group_tools:
                    tool_definitions += group_tools
                    main_system_prompt += ("\n\n## Можно самой открыть одну группу через enter_group\n"
                                           + selection.describe(group_offers)
                                           + "\nДля форума выбери тему по topic_alias, если тем несколько. "
                                             "Используй enter_group, а не enter_dialog или send_message, с точным chat_alias. "
                                             "В note обязательно оставь себе короткую записку о цели входа и первой мысли "
                                             "без личных подробностей. В группе увидишь её как entry_note только в первом ходе. "
                                             "Группа откроется отдельным ходом, прежний личный диалог закончится.")
            if not (sandbox or sandbox_context is not None):
                try:
                    from core.groups.policy import visible_group_aliases
                    groups = visible_group_aliases()
                except Exception:
                    groups = []
                if group_tools:
                    groups = [alias for alias in groups if alias not in group_offers]
                if groups:
                    main_system_prompt += ("\n\n## Группы (только для ориентации)\n"
                                           + "\n".join(f"- Группа · {alias}" for alias in groups)
                                           + "\nГрупповые разговоры идут отдельно, через групповые уведомления и инициативу. "
                                             "Эти алиасы не цели инструментов лички.")
            llm = self.main_llm
            temperature = llm.default_temperature
            max_tokens = 2048
            from core.action_journal import escape_activity_markers
            base_system_prompt=escape_activity_markers(main_system_prompt)
            main_system_prompt=fit_private_activity(base_system_prompt,journal_context,messages,removable,tool_definitions,max_tokens)
            history_limit = context_budget(main_system_prompt, tool_definitions, max_tokens)
            turn_messages = trim_private_history(messages, memory, removable, history_limit)
            tool_choice = choice if tool_definitions else "none"
            request = {
                "iteration": iteration,
                "model": getattr(llm, "model", None),
                "history_size": len(turn_messages),
                "state": state,
                "active_chat_id": active_chat,
                "max_tokens": max_tokens,
                "temperature": temperature,
                "reasoning_effort": getattr(llm, "effective_reasoning_effort", getattr(llm, "default_reasoning_effort", None)),
                "tool_choice": tool_choice,
                "tools": [
                    (tool.get("function") or {}).get("name") or tool.get("type", "unknown")
                    for tool in tool_definitions
                ],
                "action_count": 0,
            }
            snapshot = [
                {"role": msg.get("role", ""), "content": describe_message_content(msg.get("content"))}
                for msg in turn_messages
            ]
            if iteration > 1:
                request["context_delta"] = _context_delta(previous_messages, snapshot)
                if previous_prompt != main_system_prompt:
                    request["system_prompt_diff"] = "\n".join(unified_diff(
                        previous_prompt.split("\n"), main_system_prompt.split("\n"),
                        fromfile=f"iteration {iteration - 1}", tofile=f"iteration {iteration}",
                        lineterm="",
                    ))
            previous_messages, previous_prompt = snapshot, main_system_prompt
            yield {
                "kind": "iteration",
                "request": request,
                "max_iterations": max_iterations,
                "system_prompt": main_system_prompt,
                "llm_messages": snapshot,
                "is_notification": bool(notif_block or (media or {}).get("event_line")),
            }
            # A yielded progress step or media fallback can permit a scope update.
            # Refresh dynamic data immediately before the provider, within the
            # same admitted budget. Sandbox never reads the live agenda.
            from core.groups.tokens import count
            def refreshed_memory():
                if not sandbox:
                    from core.memory.session_memory import private_context
                    try:
                        working = private_context(active_chat)
                    except Exception:
                        working = ""
                    memory.pop("working_memory", None)
                    if working:
                        memory["working_memory"] = working
                return trim_private_history(messages,memory,removable,history_limit)
            main_system_prompt=fit_system_activity(base_system_prompt,refresh_activity(),count(main_system_prompt))
            turn_messages=refreshed_memory()
            request_start = time.monotonic()
            options = dict(
                system_prompt=main_system_prompt,
                tools=tool_definitions if tool_definitions else None,
                tool_choice=tool_choice, max_tokens=max_tokens, temperature=temperature,
            )
            targets = set()
            for message in turn_messages:
                if message.get("_media_target") and isinstance(message.get("content"), list):
                    targets.add((*message["_media_target"], message.get("_media_question", "")))
            if targets - text_fallbacks.keys():
                options["allow_audio_fallback"] = False

            def provider_messages():
                seen = set()
                outgoing = []
                for message in turn_messages:
                    content = message.get("content")
                    if message.get("_media_target") and isinstance(content, list):
                        target = (*message["_media_target"], message.get("_media_question", ""))
                        if target in text_fallbacks:
                            content = content[0]["text"]
                            if target not in seen:
                                seen.add(target)
                                content += "\n[Описание медиа] " + text_fallbacks[target]
                    outgoing.append({"role": message["role"], "content": content})
                return outgoing

            try:
                try:
                    response = await llm.generate(messages=provider_messages(), **options)
                except LLMRequestError as exc:
                    native_targets = targets - text_fallbacks.keys()
                    if not service or not native_targets or exc.status_code not in MEDIA_REJECTION:
                        raise
                    text_fallbacks.update(await service.fallback(native_targets))
                    request["media_fallback"] = len(native_targets)
                    main_system_prompt=fit_system_activity(base_system_prompt,refresh_activity(),count(main_system_prompt))
                    options['system_prompt']=main_system_prompt
                    turn_messages=refreshed_memory()
                    response = await llm.generate(messages=provider_messages(), **options)
                if service and retirements:
                    service.finish_turn(retirements)
                    retirements.clear()
            except LLMRequestError as exc:
                request["provider"] = exc.diagnostics
                raise
            finally:
                request["duration_ms"] = round((time.monotonic() - request_start) * 1000)

            content = (response.get("thoughts", "") or "")
            tool_calls = response.get("tool_calls", None)

            if not sandbox:
                preview = content[:120].replace("\n", " ")
                print(f"  Content: {preview}..." if preview else "  Content: <empty>")
                for tc in tool_calls or ():
                    print(f"  → {tc.function.name}()")

            yield {
                "kind": "llm",
                "iteration": iteration,
                "content": content,
                "reasoning": response.get("reasoning", ""),
                "tool_calls": [
                    {"id": getattr(tc, "id", None),
                     "name": tc.function.name, "arguments": tc.function.arguments}
                    for tc in (tool_calls or [])
                ],
                "finish_reason": response.get("finish_reason"),
                "provider": response.get("provider"),
            }

            actions = self._tool_calls_to_actions(tool_calls)

            # ---- No tools: verdict depends on state ----
            if not actions:
                if state == "dialog":
                    bubbles = split_reply_bubbles(content)
                    if not bubbles:
                        yield {"kind": "silence", "reason": "empty reply"}
                        return
                    # No target here: routing uses the focused dialog.
                    yield {"kind": "reply_bubbles", "texts": bubbles}
                    return
                text = content.strip()
                if not text:
                    yield {"kind": "silence", "reason": "empty reply, no tools"}
                    return
                # rest/working + text = protocol violation -> retry
                print("  [Protocol: text reply in rest/working → reminder]")
                messages.append({"role": "system", "content": REST_CONTENT_REMINDER})
                messages.append({"role": "assistant", "content": content})
                continue

            has_search = False
            has_media = False
            has_peek = False
            presence_switched = False
            send_tool_reply = None
            sleep_started = False
            prelude_sent = []
            prelude_target = focus_chat
            duplicate_note = False

            if len(actions) != 1 and any(a['action_type']=='enter_group' for a in actions):
                yield {'kind':'silence','reason':'conflicting group actions'}
                return
            if len(actions) != 1 and any(a['action_type']=='send_message' for a in actions):
                yield {'kind':'silence','reason':'conflicting one-shot actions'}
                return

            # Validate the entire batch before speech. A malformed, unavailable,
            # repeated or wrongly addressed action is not permission to publish
            # the accompanying draft. The normal action loop still repairs it.
            if (content.strip() and speech_focus and state == "dialog" and turn is not None
                    and (not sandbox or sandbox_context is not None or deliver_prelude is not None)):
                live_defs = self._current_tool_defs(
                    include_proactive=bool(enable_peek and proactive_block), state=state, notification_alias=notification_alias) + group_tools
                valid_batch = True
                for candidate in actions:
                    n, p = candidate['action_type'], candidate.get('params', {})
                    if (candidate.get('error') or private_action_error(n, p, tool_definitions)
                            or private_action_error(n, p, live_defs)
                            or (n, json.dumps(p, sort_keys=True)) in seen_calls):
                        valid_batch = False
                        break
                    if n == 'enter_group' and (not group_scope or not selection.choose(group_offers, p['chat_alias'], p.get('topic_alias'))):
                        valid_batch = False
                        break
                    if n == 'enter_dialog' and not p['note'].strip():
                        valid_batch = False
                        break
                    if n == 'update_diary':
                        try:
                            valid_id = 0 < int(p['entry_id']) <= 2**63-1
                        except (TypeError,ValueError):
                            valid_id = False
                        if not valid_id:
                            valid_batch = False
                            break
                    if n in ('enter_dialog', 'send_message', 'mute_chat') and not sandbox:
                        from core.db import resolve_chat_alias, is_private_recipient
                        from core.contact_boundary import permitted
                        alias = p.get('chat_alias', '')
                        cid = offered_targets.get(alias.strip().casefold())
                        if not cid or resolve_chat_alias(alias) != cid or not is_private_recipient(cid) or not permitted(cid):
                            valid_batch = False
                            break
                if valid_batch:
                    if not sandbox:
                        from core.db import is_private_recipient
                        from core.groups.attention import awake
                        current = _get_presence_state()
                        if (not awake() or not is_private_recipient(focus_chat)
                                or not turn.originals_current() or any(current.get(k) != presence.get(k) for k in
                                    ('state','focus_chat_id','focus_topic_id','generation','updated_at'))
                                or presence.get('focus_topic_id') is not None
                                or turn.resolve_target(focus_chat) != focus_chat):
                            yield {'kind':'silence','reason':'stale focus'}
                            return
                    bubbles = split_reply_bubbles(content)
                    if bubbles:
                        if deliver_prelude is None:
                            yield {'kind':'silence','reason':'prelude unavailable'}
                            return
                        delivery = await deliver_prelude(bubbles, focus_chat)
                        sent = max(0, min(len(bubbles), delivery.sent))
                        prelude_sent = bubbles[:sent]
                        yield {'kind':'prelude_delivery','delivery': {
                            'iteration': iteration, 'chat_id': focus_chat,
                            'texts': prelude_sent, 'ok': delivery.ok and sent == len(bubbles),
                            'error': delivery.error if not delivery.ok or sent != len(bubbles) else None,
                        }}
                        messages.extend({'role':'assistant','content': text} for text in prelude_sent)
                        if not delivery.ok or sent != len(bubbles):
                            yield {'kind':'silence','reason':'prelude delivery failed'}
                            return
                        messages.append({'role':'system','content':'Предыдущий текст уже отправлен. Не повторяй его.'})
                else:
                    messages.append({'role':'system','content':'Сопроводительный текст не отправлен: инструмент недоступен или параметры неверны.'})
            for action in actions:
                name = action["action_type"]
                # A model response is not a grant. Recheck both the offer and
                # current settings at dispatch, after the awaited model call.
                if not sandbox:
                    from core.groups.attention import awake
                    if not awake():
                        yield {"kind": "silence", "reason": "sleep state changed"}
                        return
                if "error" not in action:
                    live_defs = self._current_tool_defs(
                        include_proactive=bool(enable_peek and proactive_block), state=state, notification_alias=notification_alias)
                    if group_scope and name == 'enter_group':
                        live_defs += selection.tools(group_offers)
                    error = (private_action_error(name, action["params"], tool_definitions)
                             or private_action_error(name, action["params"], live_defs))
                    if error:
                        action["error"] = error
                    elif not sandbox and turn is not None:
                        # Keep using the frozen identity, never substitute a new focus.
                        current = _get_presence_state()
                        if current.get("_unavailable") or any(current.get(k) != presence.get(k) for k in
                               ("state", "focus_chat_id", "focus_topic_id", "generation", "updated_at")):
                            yield {"kind": "silence", "reason": "stale focus"}
                            return
                    if ('error' not in action and name == 'enter_dialog' and group_tools
                            and isinstance(action['params'].get('chat_alias'), str)
                            and action['params']['chat_alias'] in group_offers):
                        action['error'] = 'Это группа. Для неё вызови enter_group с точным chat_alias (и topic_alias для нескольких тем).'
                if "error" in action:
                    error = action["error"]
                    messages.append({"role": "system", "content": (
                        f"{name} не выполнен. {error} Исправь параметры и повтори вызов."
                    )})
                    yield {"kind": "action", "action": {
                        "type": name, "status": "error", "error": error,
                    }}
                    continue
                signature = (name, json.dumps(action["params"], sort_keys=True))
                if signature in seen_calls:
                    messages.append({"role": "system", "content": (
                        f"Повторный вызов {name} с теми же аргументами пропущен. "
                        "Продолжи с учётом предыдущего результата."
                    )})
                    continue
                seen_calls.add(signature)

                if name == 'enter_group':
                    params = action['params']
                    picked = selection.choose(group_offers, params['chat_alias'], params.get('topic_alias')) if group_scope else None
                    # One destination only. No private action or send is paired with an autonomous group entry.
                    if len(actions) == 1 and picked and turn.originals_current():
                        expected = (presence.get('focus_chat_id'),presence.get('focus_topic_id'),presence.get('generation'))
                        visit = await group_controller.enter_selected(picked, expected, group_revisions,
                                    from_private=group_from_private, guard=turn.originals_current, note=params['note'])
                        if visit:
                            changed = _get_presence_state()
                            if (changed.get('focus_chat_id'),changed.get('focus_topic_id'),changed.get('generation')) == visit.snapshot:
                                turn.set_presence(changed)
                                yield {'kind':'action','action':{'type':'enter_group','status':'switched',
                                       'chat_alias':picked.alias,'topic_alias':picked.topic}}
                                yield {'kind':'silence','reason':'group handoff'}
                                return
                    yield {'kind':'action','action':{'type':'enter_group','status':'error','error':'Группа или тема сейчас недоступна.'}}
                    yield {'kind':'silence','reason':'group entry cancelled'}
                    return

                if name == "inspect_media":
                    has_media = True
                    params = action.get("params", {})
                    key = str(params.get("media_id") or "")[:128]
                    question = str(params.get("question") or "").strip()[:1000]
                    target = active_chat
                    if active_chat != req_chat and any(
                        item.get("_media_target") == (req_chat, key) for item in messages
                    ):
                        target = req_chat
                    inspected=False
                    if service and key and any(tool["function"]["name"] == name for tool in tool_definitions):
                        result=await service.inspect_result(target,key,question)
                        answer,parts,inspected=result.text,result.parts,result.ok
                        if inspected and not sandbox:
                            from core.action_journal import record_activity_async
                            await record_activity_async('inspect_media',target,activity_generation=presence.get('generation'))
                    else:
                        answer, parts = "Медиа пока не открылось.", []
                    if parts:
                        messages.append({"role": "user", "content": [{"type": "text", "text": answer}, *parts],
                                         "_media_target": (target, key), "_media_question": question})
                    else:
                        messages.append({"role": "user", "content": f"[Результат просмотра медиа] {answer}"})
                    yield {"kind": "action", "action": {
                        "type": name, "status": "inspected" if inspected else "error", "media_id": key, "native": bool(parts),
                    }}
                    continue

                if name == "mute_chat" and name not in request["tools"]:
                    executed = {"type": name, "status": "error", "error": "Тул сейчас недоступен."}
                elif (not sandbox and state == "dialog"
                        and action.get("action_type") == "send_message"
                        and "chat_alias" not in action.get("params", {})
                        and "chat_id" not in action.get("params", {})):
                    executed = {"type": "send_message", "status": "error",
                                "error": "Для записки в диалоге укажи chat_alias."}
                else:
                    action_kwargs = dict(
                        user_id=subject_for(focus_chat),
                        chat_id=focus_chat or req_chat,
                        seen_memories=seen_memories,
                    )
                    if sandbox:
                        action_kwargs["sandbox"] = True
                        action_kwargs["sandbox_context"] = sandbox_context
                    if not sandbox:
                        # Resolver checks this server-side snapshot, never model-provided IDs.
                        action["_offered_targets"] = offered_targets
                    if name == "send_message":
                        action["_notification_target"] = req_chat if notification_alias else None
                    executed = await self._execute_single_action(action, **action_kwargs)
                atype = executed.get("type")
                status = executed.get("status")
                diary_action = atype in ("write_diary", "update_diary")
                action_succeeded = status in ("written", "updated") if diary_action else status != "error"
                if action_succeeded and not sandbox and atype != "send_message":
                    get_needs_tracker().apply_action_effect(action.get("action_type"))
                if turn is not None and status in ("switched", "muted") and executed.get("presence"):
                    turn.set_presence(executed["presence"])
                yield {"kind": "action", "action": executed}

                if atype in ("enter_dialog", "send_message", "mute_chat") and status == "error":
                    messages.append({"role": "system", "content": (
                        f"{atype} не выполнен: {executed.get('error', 'ошибка')}. "
                        "Исправь параметры или промолчи."
                    )})
                    continue

                if atype == "mute_chat" and status == "muted":
                    target = executed["chat_id"]
                    if executed.get("presence") or target == req_chat:
                        # The muted dialog or notification ends this turn.
                        yield {"kind": "silence", "reason": "chat muted"}
                        return
                    chat_alias_lines.pop(target, None)
                    if send_tool_reply is not None and send_tool_reply.get("chat_id") == target:
                        send_tool_reply = None
                    alias = action["params"].get("chat_alias") or target
                    messages.append({"role": "system", "content": (
                        f"Чат {alias} на муте до {executed['muted_until']}."
                    )})
                    continue

                if atype == "start_sleep" and status == "sleeping":
                    sleep_started = True
                    break

                if atype in ("enter_dialog", "enter_rest", "enter_working") \
                        and status == "switched":
                    presence_switched = True
                    notification_alias = None
                    # Update the local snapshot from OUR action only — never
                    # re-read global presence (another turn may be switching).
                    executed_state = executed.get("state")
                    if isinstance(executed_state, dict):
                        # Older executor payloads returned the whole presence
                        # snapshot in "state"; keep the turn snapshot a string.
                        executed_state = executed_state.get("state")
                    if atype == "enter_dialog":
                        focus_chat = str(executed.get("chat_id") or "")
                        speech_focus = bool(focus_chat and (history_loader or sandbox_context))
                        # Replace the former chat's history and notification
                        # with the entered chat's own history. Only the
                        # explicit reason carries across the transition.
                        if history_loader:
                            if service:
                                messages = await prepare(focus_chat, history_for(focus_chat))
                            else:
                                messages = self._attach_media(history_for(focus_chat), {"chat_id": focus_chat},
                                                              default_chat_id=focus_chat)
                        elif focus_chat != req_chat:
                            # Legacy callers without a loader must not carry a
                            # foreign chat's history into the new dialog.
                            messages = []
                        keep = max(1, len(fresh_ids)) if focus_chat == req_chat else 1
                        removable = max(0, len(messages) - keep)
                        seen_memories.clear()
                        presence = {**presence, "state": "dialog",
                                    "focus_chat_id": executed.get("chat_id"),
                                    "focus_user_name": executed.get("user_name")}
                    else:
                        focus_chat = ""
                        speech_focus = False
                        presence = {**presence, "state": executed_state or atype,
                                     "focus_chat_id": None,
                                     "focus_user_name": None}
                    if isinstance(executed.get("presence"), dict):
                        presence = dict(executed["presence"])
                    state = presence.get("state", state)
                    # The fresh event goes to the very bottom of the context;
                    # on the next turn it is part of the journal block.
                    event_line = executed.get("journal_event")
                    if event_line:
                        messages.append({"role": "system", "content": (
                            "Presence switched. Decide in the new state now.\n"
                            f"[событие] {event_line}"
                        )})
                        if atype == "enter_dialog" and executed.get("note"):
                            messages.append({"role":"user","content":json.dumps({"entry_note":executed["note"]},ensure_ascii=False)})
                    else:
                        # Sandbox snapshots carry the alias; real chats use DB.
                        target = (presence.get("chat_alias")
                                  or presence.get("focus_chat_alias"))
                        if not target and executed.get("chat_id"):
                            from core.db import get_chat_alias
                            target = get_chat_alias(executed["chat_id"])
                        target = target or atype
                        note = executed.get("note") if atype == "enter_dialog" else None
                        messages.append({"role": "system", "content": "Состояние изменилось. Продолжи в новом диалоге или состоянии."})
                        if note:
                            messages.append({"role": "user", "content": json.dumps({"entry_note":note},ensure_ascii=False)})
                    print("  [Presence switched → re-calling]")
                    break  # Sibling calls were issued against the previous focus.

                if atype == "send_message" and status == "ready":
                    if (executed.get("text") or "").strip():
                        if (str(executed.get('chat_id')) == prelude_target and
                                (strip_leading_timestamp(executed['text']) in prelude_sent
                                 or bool(prelude_sent) and split_reply_bubbles(executed['text']) == prelude_sent)):
                            duplicate_note = True
                            send_tool_reply = None  # The last explicit note still wins; this one was already sent.
                            messages.append({'role':'system','content':'Эта реплика уже отправлена; повторная отправка пропущена.'})
                        else:
                            duplicate_note = False
                            send_tool_reply = executed
                    continue

                if atype == "search_memory":
                    has_search = True
                    if status == "searched":
                        context_addon = executed.get("context_addon", "[No results found]")
                        if executed.get("results"):
                            messages.append({"role": "system", "content": (
                                "Далее идут результаты поиска в памяти. Используй их как "
                                "справочные данные с учётом указанного автора и чата."
                            )})
                            messages.append({"role": "user", "content": context_addon})
                        else:
                            messages.append({"role": "system", "content": context_addon})
                        print("  [Search results → re-calling]")
                    else:
                        messages.append({"role": "system", "content": (
                            "Memory search failed "
                            f"({executed.get('error', 'unknown error')}). "
                            "Answer from the conversation context or skip."
                        )})
                        print("  [Search error → re-calling anyway]")
                    continue

                if diary_action:
                    if status in ("written", "updated"):
                        feedback = f"Запись дневника сохранена (ID: {executed['entry_id']})."
                        if executed.get("daily_file_synced") is False:
                            feedback += " Не удалось обновить файл отчёта. Повтор записи сохранит тот же ID."
                    elif status in ("duplicate", "unchanged"):
                        feedback = f"{executed['message']} Пропусти этот черновик."
                        if executed.get("daily_file_synced") is False:
                            feedback += " Не удалось обновить файл отчёта."
                    else:
                        feedback = f"Не удалось записать дневник: {executed.get('error', status)}."
                    messages.append({"role": "system", "content": feedback + " Не упоминай дневник в ответе."})
                    continue

                if atype == "peek_recent_chats":
                    has_peek = True
                    if status == "peeked":
                        context_addon = executed.get("context_addon", "[нет чатов]")
                        messages.append({"role": "user", "content": context_addon})
                        messages.append({"role": "system", "content": (
                            "Выше недавние сообщения из чатов от старых к новым. "
                            "Теперь выбери ОДИН чат и либо вызови enter_dialog "
                            "с его chat_alias, либо промолчи пустым ответом."
                        )})
                        print("  [Peek results → re-calling]")
                    else:
                        messages.append({"role": "system", "content": (
                            "Peek failed "
                            f"({executed.get('error', 'unknown error')}). "
                            "Выбери чат из списка или промолчи."
                        )})
                        print("  [Peek error → re-calling anyway]")
                    continue

            if sleep_started:
                yield {"kind": "silence", "reason": "sleep started"}
                return

            if send_tool_reply is not None and not has_search and not has_peek and not has_media \
                    and not presence_switched:
                # Single note — final, without changing the dialog focus.
                text = strip_leading_timestamp(send_tool_reply["text"])
                if not text:
                    yield {"kind": "silence", "reason": "empty reply"}
                    return
                if not notification_alias or str(send_tool_reply.get("chat_id")) != req_chat:
                    yield {"kind": "silence", "reason": "notification grant unavailable"}
                    return
                if turn is not None:
                    turn.allow(req_chat)
                yield {"kind": "reply_tool", "action": {**send_tool_reply, "text": text}}
                return
            if duplicate_note and send_tool_reply is None and not (has_search or has_peek or has_media or presence_switched):
                yield {'kind':'silence','reason':'prelude delivered'}
                return

        raise IterationLimitError(f"Pipeline iteration limit reached ({max_iterations})")

    # ------------------------------------------------------------------
    # Public entry points
    # ------------------------------------------------------------------

    async def process_message(
        self,
        user_message: str,
        user_visible_history: List[Dict[str, str]],
        agent_internal_history: List[Dict[str, str]],
        user_profile: Optional[Dict[str, Any]] = None,
        media: Optional[Dict[str, Any]] = None,
        request_user_id: str | None = None,
        request_chat_id: str | None = None,
        enable_peek: bool = False,
        proactive_block: str | None = None,
        turn: TurnContext | None = None,
        sandbox: bool = False,
        sandbox_context=None,
        sandbox_diary_context: str | None = None,
        deliver_prelude=None,
    ) -> Dict[str, Any]:
        """Run the streaming pipeline and return its terminal result."""
        async for event in self.process_message_stream(
            user_message, user_visible_history, agent_internal_history,
            user_profile=user_profile, media=media,
            request_user_id=request_user_id, request_chat_id=request_chat_id,
            enable_peek=enable_peek, proactive_block=proactive_block,
            turn=turn, sandbox=sandbox, sandbox_context=sandbox_context,
            sandbox_diary_context=sandbox_diary_context,
            deliver_prelude=deliver_prelude,
        ):
            if event["type"] in ("done", "error"):
                return event["result"]

    async def _save_log(self, result: Dict, user_message: str, request_user_id: str | None = None, request_chat_id: str | None = None):
        """Save an incoming turn using the shared Pipeline log format."""
        await save_pipeline_log(result, user_message, request_user_id or self.user_id,
                                request_chat_id or self.chat_id)

    async def process_message_stream(
        self,
        user_message: str,
        user_visible_history: List[Dict[str, str]],
        agent_internal_history: List[Dict[str, str]],
        user_profile: Optional[Dict[str, Any]] = None,
        media: Optional[Dict[str, Any]] = None,
        request_user_id: str | None = None,
        request_chat_id: str | None = None,
        enable_peek: bool = False,
        proactive_block: str | None = None,
        turn: TurnContext | None = None,
        history_loader=None,
        sandbox: bool = False,
        sandbox_context=None,
        sandbox_diary_context: str | None = None,
        deferred_log: dict | None = None,
        deliver_prelude=None,
    ) -> AsyncGenerator[Dict[str, Any], None]:
        """Streaming version consumed by core/queue.py and core/proactive.py.

        Yields:
          {"type": "thought", "thoughts": str}
          {"type": "action", "action": Dict}
          {"type": "search_result", "content": str}
          {"type": "reply", "texts": [...], "via": str}   # no chat id!
          {"type": "silence", "reason": str}
          {"type": "done", "result": Dict}
          {"type": "error", "error": str, "result": Dict}

        The reply event intentionally has no destination: the consumer sends
        via the turn context (dialog focus or explicit note target).
        The proactive caller can defer writing the trace until delivery ends.
        """
        sandbox = sandbox or sandbox_context is not None
        total_start = time.monotonic()
        req_user = request_user_id or self.user_id
        req_chat = request_chat_id or self.chat_id
        all_actions: List[Dict] = []
        raw_llm_responses: List[Dict] = []
        llm_iterations: List[Dict] = []
        initial_messages: List[Dict] = []
        reply_texts: List[str] = []
        prelude_deliveries = []
        reply_text = ""
        reply_via = ""
        reply_chat_id = ""
        silence_reason = ""
        system_prompt = ""
        iteration = 0
        max_iterations = None
        trigger = {"kind": "proactive" if proactive_block or (turn and turn.proactive) else "message",
                   "text": proactive_block or user_message}
        error = error_code = failure_traceback = None
        interruption = None
        from core.memory import source_trace
        trace = None if sandbox or (turn is not None and getattr(turn,"_group",None) is not None) else {}
        source_trace.history(trace, agent_internal_history)
        if turn is not None:
            turn._original_sources = trace
        try:
            async for step in source_trace.iter_traced(self._run_stream(
                user_message, agent_internal_history, media,
                request_user_id=req_user, request_chat_id=req_chat,
                turn=turn,
                enable_peek=enable_peek, proactive_block=proactive_block,
                history_loader=history_loader,
                sandbox=sandbox,
                sandbox_context=sandbox_context,
                sandbox_diary_context=sandbox_diary_context,
                deliver_prelude=deliver_prelude,
            ), trace):
                kind = step.get("kind")
                if kind == "iteration":
                    request = step["request"]
                    iteration = request["iteration"]
                    llm_iterations.append(request)
                    if iteration == 1:
                        system_prompt = step["system_prompt"]
                        initial_messages = step["llm_messages"]
                        max_iterations = step["max_iterations"]
                        if trigger["kind"] == "message" and step["is_notification"]:
                            trigger["kind"] = "notification"
                elif kind == "llm":
                    iteration = step.get("iteration", iteration)
                    raw = {
                        "iteration": step.get("iteration"),
                        "thoughts": step.get("content", ""),
                        "reasoning": step.get("reasoning", ""),
                        "tool_calls": step.get("tool_calls", []),
                        "finish_reason": step.get("finish_reason"),
                    }
                    raw_llm_responses.append(raw)
                    if llm_iterations:
                        llm_iterations[-1]["response"] = raw
                        if step.get("provider"):
                            llm_iterations[-1]["provider"] = step["provider"]
                    yield {"type": "thought", "thoughts": step.get("content", "")}
                elif kind == "action":
                    action = step["action"]
                    all_actions.append(action)
                    if llm_iterations:
                        llm_iterations[-1]["action_count"] += 1
                    # Needs effect already applied inside _run_stream — do not double-count.
                    yield {"type": "action", "action": action}
                    if action.get("type") == "search_memory" and action.get("status") == "searched":
                        yield {"type": "search_result",
                               "content": action.get("context_addon", "")}
                    if action.get("type") == "peek_recent_chats" and action.get("status") == "peeked":
                        yield {"type": "search_result",
                               "content": action.get("context_addon", "")}
                elif kind == "prelude_delivery":
                    prelude_deliveries.append(step['delivery'])
                    if llm_iterations:
                        llm_iterations[-1]['prelude_delivery'] = step['delivery']
                elif kind == "reply_bubbles":
                    reply_texts = list(step["texts"])
                    reply_text = "\n".join(reply_texts)
                    reply_chat_id = (turn.resolve_target() if turn is not None
                                     else req_chat) or ""
                    reply_via = "bubbles"
                    yield {"type": "reply", "texts": reply_texts, "text": reply_text,
                           "via": "bubbles"}
                    break
                elif kind == "reply_tool":
                    a = step["action"]
                    # _run_stream already applied needs effect; avoid double count
                    # for the action itself (applied inside _run_stream), so just yield.
                    reply_text = (a.get("text") or "").strip()
                    reply_texts = [reply_text] if reply_text else []
                    reply_chat_id = (
                        turn.resolve_target(a.get("chat_id")) if turn is not None
                        else str(a.get("chat_id", req_chat))
                    ) or ""
                    reply_via = "send_message_brush_off"
                    yield {"type": "reply", "texts": reply_texts, "text": reply_text,
                           "via": "send_message_brush_off"}
                    break
                elif kind == "silence":
                    silence_reason = step.get("reason", "")
                    if not sandbox and silence_reason not in ("stale focus", "sleep state changed", "group handoff",
                                                             "prelude unavailable", "prelude delivery failed", "prelude delivered"):
                        get_needs_tracker().apply_action_effect("silence")
                    yield {"type": "silence", "reason": silence_reason}
                    break

        except (GeneratorExit, asyncio.CancelledError) as exc:
            interruption = exc
            error_code = "cancelled" if isinstance(exc, asyncio.CancelledError) else "interrupted"
            error = f"Pipeline turn {error_code}"
        except Exception as e:
            error = str(e) or type(e).__name__
            if isinstance(e, IterationLimitError):
                error_code = "iteration_limit"
            elif isinstance(e, LLMRequestError):
                error_code = "llm_authorization" if e.authentication_failed else "llm_request"
            else:
                error_code = "pipeline_error"
                failure_traceback = traceback.format_exc()
            if not sandbox:
                print(f"[Pipeline Error] {error}")

        elapsed = time.monotonic() - total_start
        result = {
            "success": error is None,
            "turn_id": turn.turn_id if turn is not None else uuid.uuid4().hex,
            "trigger": trigger,
            "actions": all_actions,
            "thoughts": reply_text,
            "reply_text": reply_text,
            "reply_texts": reply_texts,
            "reply_via": reply_via,
            "reply_chat_id": reply_chat_id,
            "prelude_deliveries": prelude_deliveries,
            "silence_reason": silence_reason,
            "system_prompt": system_prompt,
            "llm_messages": initial_messages,
            "llm_iterations": llm_iterations,
            "error": error,
            "error_code": error_code,
            "raw_llm_responses": raw_llm_responses,
            "timing": {"total": f"{elapsed:.2f}s", "total_ms": round(elapsed * 1000),
                       "iterations": iteration, "max_iterations": max_iterations},
        }
        if not sandbox:
            log_result = {**result, "traceback": failure_traceback}
            if trace:
                log_result["_original_sources"] = trace
            if deferred_log is not None:
                # Proactive routing records delivery before saving the turn.
                deferred_log.update(log_result)
            else:
                await self._save_log(log_result, proactive_block or user_message,
                                     request_user_id=req_user, request_chat_id=req_chat)
        if interruption is not None:
            raise interruption
        if error is None:
            yield {"type": "done", "result": result}
        else:
            yield {"type": "error", "error": error, "result": result}


# Backward/forward-compatible alias.
MilaPipeline = ThinkPipeline
