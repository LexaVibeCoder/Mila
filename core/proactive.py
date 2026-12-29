"""Proactive scheduler — state_agent every N min of global silence.

Flow:
- tick every `proactive.check_interval_seconds` (default 60);
- if global idle (any side, unmuted chats) >= `proactive.idle_minutes` (default 27)
  and presence is rest/working and Mila is not sleeping → run state_agent;
- `write_to_user` → one proactive LLM turn with chat list (IDs) + optional
  `peek_recent_chats` tool (unmuted chats, old->new, no truncation);
- `sleep` → sleep `proactive.sleep_minutes` (default 480 = 8h);
- `wait` / `plan_day` → stub: log only.

Chat ordering: oldest activity first, freshest last (bottom of context).
"""

from __future__ import annotations

import asyncio
import time
import uuid
from contextlib import aclosing
from datetime import datetime, timezone
from typing import Any

from core.delivery import DeliveryResult, TurnContext, deliver_messages
from core.pipeline import save_pipeline_log
from core.replies import strip_leading_timestamp
from core.tg_adapter import notify_pipeline_error

_proactive_task: asyncio.Task | None = None
_last_run_ts: float = 0.0

VALID_ACTIONS = ("wait", "sleep", "write_to_user", "plan_day")


def _cfg(key: str, default: Any) -> Any:
    try:
        from Mila_observatory.runtime import runtime_config
        return runtime_config.get(f"proactive.{key}", default)
    except Exception:
        return default


def _parse_ts(raw: str | None) -> datetime | None:
    if not raw:
        return None
    try:
        s = str(raw).strip()
        if not s:
            return None
        # SQLite/CONTEXT formats: "2026-09-11T15:27:52..." or "2026-09-11 15:27:52"
        dt = datetime.fromisoformat(s.replace("Z", "+00:00"))
        if dt.tzinfo is None:
            dt = dt.replace(tzinfo=timezone.utc)
        return dt
    except (ValueError, TypeError):
        return None


def get_global_idle_seconds() -> float:
    """Seconds since the last chunk in any unmuted chat."""
    try:
        from core.db import get_global_last_activity
        last = get_global_last_activity()
    except Exception:
        return 86400.0
    dt = _parse_ts(last)
    if dt is None:
        return 86400.0
    return max(0.0, (datetime.now(timezone.utc) - dt).total_seconds())


def format_relative_ru(last_at: str | None) -> str:
    dt = _parse_ts(last_at)
    if dt is None:
        return "давно"
    secs = max(0, int((datetime.now(timezone.utc) - dt).total_seconds()))
    if secs < 60:
        return "только что"
    mins = secs // 60
    if mins < 60:
        return f"{mins} мин назад"
    hours = mins // 60
    mins = mins % 60
    if hours < 24:
        return f"{hours} ч {mins} мин назад" if mins else f"{hours} ч назад"
    days = hours // 24
    hours = hours % 24
    return f"{days} дн {hours} ч назад" if hours else f"{days} дн назад"


def build_proactive_block(chats: list[dict]) -> str:
    """Top-of-context instructions + chat list old->new (no messages here)."""
    from core.db import get_chat_alias

    lines = [
        "Ты хочешь кому-то написать. Это твоё собственное желание после тишины, "
        "а не ответ на уведомление.",
        "",
        "Доступные личные чаты (от старых к свежим, свежие внизу):",
    ]
    for ch in chats:
        cid = ch.get("chat_id", "?")
        name = ch.get("chat_name") or "Без имени"
        alias = get_chat_alias(cid)
        if not alias:
            continue
        rel = format_relative_ru(ch.get("last_at"))
        lines.append(f"Личка · {alias} ({name}) — последнее сообщение {rel}")
    lines += [
        "",
        "Как действовать:",
        "1. Можешь СРАЗУ выбрать один чат и вызвать enter_dialog с его chat_alias и причиной в note "
        "(тебя позовут в диалог, там и напишешь), либо отправить одну короткую "
        "записку через send_message (chat_alias + text).",
        "2. Можешь СНАЧАЛА вызвать peek_recent_chats (можно без параметров — "
        "тогда вернутся последние сообщения из доступных чатов), "
        "посмотреть их и только потом решить кому писать. limit_per_chat ставишь "
        "сама (по умолчанию 10). Сообщения не обрезаются, чаты придут от старых "
        "к свежим.",
        "3. Если никому писать не хочешь — верни пустой ответ без тулов.",
        "Хочешь спать — вызови start_sleep с duration_minutes 480.",
        "Пиши только в ОДИН чат за этот ход. Если предложен enter_group, можешь вместо лички открыть одну группу.",
    ]
    return "\n".join(lines)


async def _save_proactive_log(details: dict, outcome: dict, started: float,
                              trace: dict | None = None) -> None:
    result = dict(trace or {})
    action = details["action"]
    summary = outcome.get("error") or outcome.get("silence_reason") or outcome.get("message")
    if not summary and outcome.get("reply_texts") == []:
        summary = "no reply"
    timing = {**result.get("timing", {}), "proactive_total_ms": round((time.monotonic() - started) * 1000)}
    result.update(
        turn_id=result.get("turn_id") or uuid.uuid4().hex,
        trigger=result.get("trigger") or {"kind": "proactive", "text": action},
        proactive={**details, "outcome": summary},
        success=outcome.get("success", False),
        error=outcome.get("error") or (summary if not outcome.get("success") else None),
        error_code=outcome.get("error_code") or result.get("error_code"),
        timing=timing,
    )
    await save_pipeline_log(result, f"Проактивность · {action}", "proactive", "proactive")


async def run_proactive_turn(bot, *, decision: dict | None = None) -> dict:
    """One proactive LLM turn. Returns pipeline result dict (may be empty)."""
    started = time.monotonic()
    details = {"action": "write_to_user", **(decision or {})}
    trace = {"turn_id": uuid.uuid4().hex}
    outcome = {"success": False, "error": "interrupted", "error_code": "interrupted"}
    lock = getattr(getattr(bot, "messages", None), "turn_lock", None)
    try:
        if lock is not None:
            async with lock:
                outcome = await _run_proactive_turn_locked(bot, trace, details)
        else:
            outcome = await _run_proactive_turn_locked(bot, trace, details)
        return outcome
    except Exception as exc:
        outcome = {"success": False, "error": type(exc).__name__, "error_code": "proactive_error"}
        raise
    finally:
        await _save_proactive_log(details, outcome, started, trace)


async def _run_proactive_turn_locked(bot, trace: dict, details: dict) -> dict:
    from core.db import get_chat_mute_until, get_chats_by_last_activity

    max_chats = int(_cfg("max_chats", 20) or 20)
    chats = get_chats_by_last_activity(limit=max_chats)
    details["chat_count"] = len(chats)
    from core.groups import selection
    groups = selection.selectable() if getattr(bot.pipeline,'group_controller',None) else {}
    if not chats and not selection.tools(groups):
        print("[Proactive] write_to_user but no chats — skip")
        return {"success": False, "error": "no chats"}

    revisions = dict(getattr(getattr(bot, "messages", None), "_revisions", {}))
    block = build_proactive_block(chats)
    trace["trigger"] = {"kind": "proactive", "text": block}
    print(f"[Proactive] write_to_user: {len(chats)} чатов, запуск хода")

    # A proactive turn starts without an owner chat. Its delivery target is
    # granted by enter_dialog (or by the already-open dialog in the snapshot).
    try:
        from core.presence import get_presence
        presence_snapshot = get_presence()
    except Exception:
        return {"success": False, "error": "presence unavailable"}
    if presence_snapshot.get("focus_topic_id") is not None:
        return {"success": False, "error": "group dialog active"}
    turn = TurnContext(
        turn_id=trace["turn_id"],
        chat_id="proactive",
        user_id="proactive",
        presence=presence_snapshot,
        proactive=True,
    )

    reply_texts: list[str] = []
    reply_chat_id = ""
    reply_via = ""
    silence_reason = ""
    all_actions: list[dict] = []

    def load_history(chat_id):
        if not hasattr(bot, "_build_histories"):
            return []
        _, history = bot._build_histories(chat_id)
        return bot._resolve_roles_in_histories(history, chat_id)

    def interrupted(target=""):
        if not turn.originals_current():
            return True
        from core.presence import get_presence
        current = get_presence()
        if any(current.get(k) != turn.presence.get(k) for k in ("state", "focus_chat_id", "focus_topic_id", "generation", "updated_at")):
            return True
        coordinator = getattr(bot, "messages", None)
        return bool(target and getattr(coordinator, "_revisions", {}).get(target, 0) > revisions.get(target, 0))

    async def deliver_prelude(texts, target):
        from core.db import is_private_recipient
        from core.sleep.manager import is_sleeping
        from core.contact_boundary import permitted

        async def guard(_index):
            return (turn.mode == 'dialog' and turn.presence.get('focus_topic_id') is None
                    and str(turn.presence.get('focus_chat_id')) == target
                    and turn.resolve_target(target) == target and is_private_recipient(target)
                    and not interrupted(target) and not bot.messages.is_user_typing(target)
                    and not is_sleeping() and permitted(target) and get_chat_mute_until(target) is None)

        if not await guard(0):
            return DeliveryResult(False,target,error='interrupted')
        result = await deliver_messages(client=bot.app, target=target, bubbles=texts,
            my_user_id=str(bot.me.id), indexer=getattr(bot,'indexer',None),
            via='tool_prelude', full_response='\n'.join(texts), before_bubble=guard)
        if not await guard(result.sent):
            return DeliveryResult(False,target,result.sent,'interrupted')
        return result

    try:
        async with aclosing(bot.pipeline.process_message_stream(
            user_message="",
            user_visible_history=[],
            agent_internal_history=[],
            user_profile=None,
            media={"chat_id": "proactive"},
            request_user_id="proactive",
            request_chat_id="proactive",
            turn=turn,
            enable_peek=True,
            proactive_block=block,
            history_loader=load_history,
            deferred_log=trace,
            deliver_prelude=deliver_prelude,
        )) as stream:
            async for ev in stream:
                etype = ev.get("type")
                a = ev.get("action", {})
                if etype == "action" and a.get("type") == "mute_chat" and a.get("status") == "muted":
                    coordinator = getattr(bot, "messages", None)
                    if coordinator is not None:
                        coordinator.discard_muted_batch(a["chat_id"])
                if etype == "error":
                    await notify_pipeline_error(bot.app, bot.me.id, ev["error"])
                    return ev.get("result") or {"success": False, "error": ev["error"]}
                if interrupted(str(turn.presence.get("focus_chat_id") or "")):
                    return {"success": False, "error": "interrupted"}
                if etype == "action":
                    all_actions.append(a)
                    at = a.get("type")
                    if at == "peek_recent_chats":
                        print(f"  [Proactive] peek: {len(a.get('chats') or [])} чатов")
                    elif at in ("enter_dialog", "enter_rest", "enter_working"):
                        print(f"  [Proactive] {at} → {a.get('chat_id', a.get('state', ''))}")
                    elif at == "start_sleep":
                        print(f"  [Proactive] sleep started for {a.get('duration_minutes')} мин")
                    elif at == "send_message":
                        print(f"  [Proactive] send_message ready: {(a.get('text') or '')[:80]}")
                elif etype == "reply":
                    reply_texts = list(ev.get("texts") or [])
                    reply_chat_id = turn.resolve_target() or ""
                    reply_via = ev.get("via", "")
                elif etype == "silence":
                    silence_reason = ev.get("reason", "")
                    print(f"  [Proactive] silence: {silence_reason}")
                elif etype == "done":
                    res = ev.get("result", {})
                    if not reply_texts and res.get("reply_texts"):
                        reply_texts = list(res.get("reply_texts") or [])
                        reply_chat_id = turn.resolve_target() or ""
                        reply_via = res.get("reply_via", "")
                    if not silence_reason:
                        silence_reason = res.get("silence_reason", "")
                    break
    except Exception as e:
        print(f"[Proactive] turn failed: {e}")
        return {"success": False, "error": str(e)}

    # Entering a dialog is a global decision even when Mila stays silent.
    if not reply_texts:
        try:
            from Mila_observatory.api.dashboard import add_event
            add_event("proactive", f"write_to_user → silence ({silence_reason or 'no reply'})")
        except Exception:
            pass
        return {"success": True, "reply_texts": [], "silence_reason": silence_reason,
                "actions": all_actions}

    if interrupted(reply_chat_id):
        return {"success": False, "error": "interrupted by new message or presence change"}

    if not reply_chat_id or reply_chat_id == "proactive":
        print("[Proactive] reply without target chat — skip send")
        return {"success": False, "error": "no target chat"}

    # Guard: peer typing in target → don't interrupt.
    try:
        if bot.messages.is_user_typing(reply_chat_id):
            print("[Proactive] peer typing in target — abort send")
            return {"success": False, "error": "peer typing"}
    except Exception:
        pass

    # Guard: don't send while sleeping.
    try:
        from core.sleep.manager import is_sleeping
        if is_sleeping():
            print("[Proactive] fell asleep mid-turn — abort send")
            return {"success": False, "error": "sleeping"}
    except Exception:
        pass

    cleans = [strip_leading_timestamp(t) for t in reply_texts]
    cleans = [c for c in cleans if c]
    if not cleans:
        return {"success": True, "reply_texts": [], "silence_reason": "empty reply"}

    async def guard(_index):
        return (not interrupted(reply_chat_id) and not bot.messages.is_user_typing(reply_chat_id)
                and get_chat_mute_until(reply_chat_id) is None)

    delivery = await deliver_messages(
        client=bot.app,
        target=reply_chat_id,
        bubbles=cleans,
        my_user_id=str(bot.me.id),
        indexer=getattr(bot, "indexer", None),
        via=reply_via,
        before_bubble=guard,
    )
    details["delivery"] = {"target": reply_chat_id, "sent": delivery.sent,
                           "ok": delivery.ok, "error": delivery.error}
    if not delivery.ok or not delivery.sent:
        print(f"[Proactive] send failed: {delivery.error or 'no bubbles sent'}")
        return {"success": False, "error": delivery.error or "delivery failed"}
    try:
        from Mila_observatory.api.dashboard import add_event
        add_event("proactive",
                  f"Написала первой в чат {reply_chat_id} ({delivery.sent} сообщ.)")
    except Exception:
        pass
    return {"success": True, "reply_texts": cleans,
            "reply_chat_id": reply_chat_id, "via": reply_via,
            "actions": all_actions}


def _apply_needs_override(needs: dict, override: dict | None) -> dict:
    """Apply Observatory-provided needs values onto live needs (simulation)."""
    if not override:
        return needs
    out = dict(needs)
    for k in ("fatigue", "need_social", "boredom", "seconds_since_last_msg",
              "current_hour", "in_active_dialog"):
        if override.get(k) is not None:
            out[k] = override[k]
    return out


def _record_last_run(entry: dict) -> None:
    """Persist the last run outcome for the Observatory UI (other process)."""
    try:
        from Mila_observatory.runtime import runtime_config
        runtime_config.set("proactive.last_run", entry, updated_by="bot")
    except Exception:
        pass


async def _handle_action(bot, action: str, probs: dict, idle: float,
                         needs: dict, dry_run: bool = False,
                         forced: bool = False, inference: dict | None = None) -> dict:
    """Single routing point for scheduled AND forced runs (real or dry-run).

    dry_run only describes what WOULD happen: no LLM turn, no send, no sleep.
    """
    started = time.monotonic()
    decision = {
        "action": action, "probabilities": probs or {}, "needs": needs,
        "forced": forced, "dry_run": dry_run, "idle_seconds": round(idle),
    }
    if inference is not None:
        decision["inference"] = {
            key: inference[key] for key in ("inference_time_ms", "model_loaded", "fallback")
            if key in inference
        }
    summary = ""
    if action == "write_to_user":
        if dry_run:
            try:
                from core.db import get_chats_by_last_activity
                n = len(get_chats_by_last_activity(
                    limit=int(_cfg("max_chats", 20) or 20)))
                summary = f"dry-run: would run proactive turn ({n} chats)"
            except Exception:
                summary = "dry-run: would run proactive turn (chat list unavailable)"
            print(f"[Proactive] {summary}")
            try:
                from Mila_observatory.api.dashboard import add_event
                add_event("proactive", f"dry-run write_to_user (idle {idle:.0f}s)")
            except Exception:
                pass
            outcome = {"success": True, "dry_run": True}
        else:
            try:
                from Mila_observatory.api.dashboard import add_event
                add_event("proactive", f"state_agent → write_to_user (idle {idle:.0f}s)")
            except Exception:
                pass
            outcome = await run_proactive_turn(bot, decision=decision)
            if outcome.get("success") and outcome.get("reply_texts"):
                summary = (f"sent {len(outcome['reply_texts'])} bubble(s) "
                           f"→ {outcome.get('reply_chat_id')}")
            else:
                summary = (f"no send "
                           f"({outcome.get('silence_reason') or outcome.get('error') or 'silence'})")
    elif action == "sleep":
        minutes = int(_cfg("sleep_minutes", 480) or 480)
        if dry_run:
            summary = f"dry-run: would sleep {minutes} мин"
            print(f"[Proactive] {summary}")
            outcome = {"success": True, "dry_run": True}
        else:
            print(f"[Proactive] state_agent → sleep {minutes} мин")
            try:
                # presence note is set centrally by start_sleep; check the
                # result — a refused sleep must not leave presence stuck.
                from core.sleep.manager import start_sleep
                res = await start_sleep(duration_minutes=minutes,
                                        triggered_by="state_agent")
                if res.get("success"):
                    summary = f"sleep started ({minutes} мин)"
                    try:
                        from Mila_observatory.api.dashboard import add_event
                        add_event("sleep", f"Proactive sleep {minutes} мин (state_agent)")
                    except Exception:
                        pass
                else:
                    summary = f"sleep refused: {res.get('message')}"
                    print(f"[Proactive] {summary}")
                outcome = res
            except Exception as e:
                summary = f"sleep failed: {e}"
                print(f"[Proactive] {summary}")
                outcome = {"success": False, "error": str(e)}
    else:
        # wait / plan_day → stub for now.
        summary = f"stub ({action}): nothing happens"
        print(f"[Proactive] state_agent → {action} (stub, nothing happens)")
        try:
            from Mila_observatory.api.dashboard import add_event
            add_event("proactive", f"state_agent → {action} (stub)")
        except Exception:
            pass
        outcome = {"success": True, "stub": True}

    if action != "write_to_user" or dry_run:
        await _save_proactive_log({**decision, "summary": summary}, outcome, started)

    _record_last_run({
        "at": datetime.now(timezone.utc).isoformat(),
        "action": action,
        "probabilities": probs or {},
        "forced": forced,
        "dry_run": dry_run,
        "idle_seconds": round(idle),
        "result": summary,
    })
    return outcome


async def _tick(bot) -> None:
    global _last_run_ts
    try:
        if not bool(_cfg("enabled", True)):
            return
        # Sleeping/committing → skip (sleep manager owns the state).
        try:
            from core.sleep.manager import is_sleeping, is_committing
            if is_sleeping() or is_committing():
                return
        except Exception:
            pass
        # Only from rest/working.
        try:
            from core.presence import get_presence
            st = get_presence().get("state", "rest")
        except Exception:
            st = "rest"
        if st not in ("rest", "working"):
            return

        idle_need = float(_cfg("idle_minutes", 27) or 27) * 60.0
        idle = get_global_idle_seconds()
        if idle < idle_need:
            return

        cooldown = float(_cfg("cooldown_minutes", 27) or 27) * 60.0
        now = time.monotonic()
        if now - _last_run_ts < cooldown:
            return
        _last_run_ts = now

        # State agent inference (global needs, no chat).
        started = time.monotonic()
        try:
            from core.needs.tracker import get_tracker
            tracker = get_tracker()
            needs = tracker.get_needs(force=True)
            result = tracker.run_inference(needs)
        except Exception as e:
            print(f"[Proactive] state_agent failed: {e}")
            await _save_proactive_log(
                {"action": "state_agent", "idle_seconds": round(idle)},
                {"success": False, "error": type(e).__name__, "error_code": "state_agent_error"},
                started,
            )
            return

        action = (result or {}).get("action", "wait")
        probs = (result or {}).get("probabilities", {})
        print(f"[Proactive] idle {idle:.0f}s → state_agent: {action} {probs}")
        await _handle_action(bot, action, probs, idle, needs, inference=result)
    except Exception as e:
        print(f"[Proactive] tick error: {e}")


def _take_command() -> dict | None:
    """Consume a one-shot trigger written by Observatory (another process).

    The JSON runtime config is the bridge: Observatory sets
    proactive.command.run_now, the bot clears it and executes. Returns the
    command dict or None.
    """
    try:
        from Mila_observatory.runtime import runtime_config
        cmd = runtime_config.get("proactive.command", {}) or {}
        if not cmd.get("run_now"):
            return None
        runtime_config.set("proactive.command.run_now", False, updated_by="bot")
        return {
            "dry_run": bool(cmd.get("dry_run", False)),
            "force_action": cmd.get("force_action"),
            "needs_override": cmd.get("needs_override") or {},
        }
    except Exception:
        return None


async def _run_forced(bot, cmd: dict) -> None:
    """Immediate run on Observatory demand: bypasses idle/cooldown, keeps
    the safety guards (sleeping / presence). Reports the outcome for the UI."""
    global _last_run_ts
    dry_run = bool(cmd.get("dry_run"))
    force_action = cmd.get("force_action")
    if force_action is not None and force_action not in VALID_ACTIONS:
        print(f"[Proactive] forced: unknown action {force_action!r} — ignored")
        return

    started = time.monotonic()

    async def _skip(reason: str) -> None:
        print(f"[Proactive] forced run skipped: {reason}")
        entry = {
            "at": datetime.now(timezone.utc).isoformat(),
            "action": force_action or "unknown",
            "probabilities": {},
            "forced": True,
            "dry_run": dry_run,
            "idle_seconds": round(get_global_idle_seconds()),
            "result": f"skipped: {reason}",
        }
        _record_last_run(entry)
        await _save_proactive_log({**entry, "summary": entry["result"]}, {"success": True}, started)

    try:
        from core.sleep.manager import is_sleeping, is_committing
        if is_sleeping() or is_committing():
            await _skip("Mila is sleeping")
            return
    except Exception:
        pass
    try:
        from core.presence import get_presence
        st = get_presence().get("state", "rest")
    except Exception:
        st = "rest"
    if st not in ("rest", "working"):
        await _skip(f"presence is {st} (needs rest/working)")
        return

    try:
        from core.needs.tracker import get_tracker
        tracker = get_tracker()
        needs = _apply_needs_override(tracker.get_needs(force=True),
                                      cmd.get("needs_override"))
        result = None
        if force_action:
            action = force_action
            probs = {a: 1.0 if a == force_action else 0.0 for a in VALID_ACTIONS}
        else:
            result = tracker.run_inference(needs)
            action = (result or {}).get("action", "wait")
            probs = (result or {}).get("probabilities", {})
    except Exception as e:
        print(f"[Proactive] forced run failed: {e}")
        await _save_proactive_log(
            {"action": force_action or "state_agent", "forced": True, "dry_run": dry_run},
            {"success": False, "error": type(e).__name__, "error_code": "state_agent_error"},
            started,
        )
        return

    idle = get_global_idle_seconds()
    print(f"[Proactive] forced run (dry={dry_run}): {action} {probs}")
    await _handle_action(bot, action, probs, idle, needs,
                         dry_run=dry_run, forced=True, inference=result)
    if not dry_run:
        _last_run_ts = time.monotonic()


async def _loop(bot) -> None:
    try:
        interval = float(_cfg("check_interval_seconds", 60) or 60)
    except Exception:
        interval = 60.0
    interval = max(10.0, min(interval, 3600.0))
    print(f"[Proactive] scheduler started "
          f"(idle {_cfg('idle_minutes', 27)} мин, check every {interval:.0f}s)")
    last_eval = 0.0
    while True:
        try:
            # One-shot Observatory commands are polled often (10s) so a
            # manual trigger fires without waiting for the idle interval.
            cmd = _take_command()
            if cmd is not None:
                await _run_forced(bot, cmd)
            else:
                now = time.monotonic()
                if now - last_eval >= interval:
                    last_eval = now
                    await _tick(bot)
        except asyncio.CancelledError:
            raise
        except Exception as e:
            print(f"[Proactive] loop error: {e}")
        try:
            interval = float(_cfg("check_interval_seconds", 60) or 60)
            interval = max(10.0, min(interval, 3600.0))
        except Exception:
            pass
        await asyncio.sleep(10)


def start_proactive_scheduler(bot) -> None:
    global _proactive_task
    if _proactive_task is not None and not _proactive_task.done():
        return
    _proactive_task = asyncio.create_task(_loop(bot))


def stop_proactive_scheduler() -> None:
    global _proactive_task
    if _proactive_task is not None and not _proactive_task.done():
        _proactive_task.cancel()
    _proactive_task = None
