"""
core/needs/tracker.py — Needs Tracker for Mila's state agent.
"""

import os
import sys
import time
from datetime import datetime, timezone
from typing import Optional

from core.local_time import now_local

STATE_AGENT_DIR = os.path.join(
    os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(__file__)))),
    "state_agent"
)
MODEL_PATH = os.path.join(STATE_AGENT_DIR, "state_agent.pt")

ACTIONS = ["wait", "sleep", "write_to_user", "plan_day"]
NUM_FEATURES = 6
NEED_FIELDS = ("fatigue", "need_social", "boredom")


class NeedsTracker:
    def __init__(self):
        self._model = None
        self._mean = None
        self._std = None
        self._model_loaded = False
        self._load_error = None

        self._group_effect_at = {}
        #  cache for get_needs
        self._cached_needs = None
        self._cache_key = None
        self._cache_ttl = 2.0

        # LLM offsets (apply_action_effect)
        self._fatigue_offset = 0.0
        self._need_social_offset = 0.0
        self._boredom_offset = 0.0

    def load_model(self) -> bool:
        if self._model_loaded:
            return True
        try:
            if not os.path.exists(MODEL_PATH):
                self._load_error = f"Model not found at {MODEL_PATH}"
                return False
            import torch
            from state_agent.train_state_agent import MLP
            ckpt = torch.load(MODEL_PATH, map_location="cpu", weights_only=False)
            self._model = MLP(
                NUM_FEATURES,
                ckpt["config"]["hidden_dims"],
                len(ACTIONS),
                ckpt["config"]["dropout"],
            )
            self._model.load_state_dict(ckpt["state_dict"])
            self._mean = ckpt["mean"]
            self._std = ckpt["std"]
            self._model_loaded = True
            self._load_error = None
            return True
        except Exception as e:
            self._load_error = str(e)
            return False

    def get_model_info(self) -> dict:
        return {
            "loaded": self._model_loaded,
            "error": self._load_error,
            "model_path": MODEL_PATH,
            "num_features": NUM_FEATURES,
            "actions": ACTIONS,
        }

    def get_needs(self, force: bool = False, chat_id: str | None = None) -> dict:
        """Read the effective needs used by the bot and State Agent."""
        needs, _ = self.get_needs_with_manual(force=force, chat_id=chat_id)
        return needs

    def get_needs_with_manual(self, force: bool = False, chat_id: str | None = None) -> tuple[dict, dict[str, float]]:
        """Return current needs and the manual values used in that calculation."""
        from Mila_observatory.runtime import runtime_config

        # Per-chat cache key: activity in chat A must not mask fatigue/social
        # for chat B. Offsets stay global (Mila has one body), but
        # seconds_since_last_msg / in_active_dialog are per-chat when chat_id given.
        now = time.time()
        cache_key = (chat_id or "", now // self._cache_ttl)
        automatic = self._cached_needs
        if force or automatic is None or self._cache_key != cache_key:
            automatic = self._compute_needs(chat_id=chat_id)
            self._cached_needs = automatic
            self._cache_key = cache_key

        # Read shared settings on every call so UI changes bypass the local cache.
        configured = runtime_config.get("needs.manual", {})
        manual = {}
        if isinstance(configured, dict):
            for name in NEED_FIELDS:
                value = configured.get(name)
                if type(value) in (int, float) and 0 <= value <= 1:
                    manual[name] = float(value)
        return {**automatic, **manual}, manual

    def get_needs_summary(self, force: bool = False) -> str:
        needs = self.get_needs(force=force)

        def _label(name: str, val: float) -> str:
            if val > 0.7:
                return f"{name}: high"
            elif val > 0.4:
                return f"{name}: medium"
            else:
                return f"{name}: low"

        lines = [
            f"• {_label('Fatigue', needs['fatigue'])} ({needs['fatigue']:.2f})",
            f"• {_label('Need for Social Interaction', needs['need_social'])} ({needs['need_social']:.2f})",
            f"• {_label('Boredom', needs['boredom'])} ({needs['boredom']:.2f})",
        ]
        if needs["fatigue"] > 0.7:
            lines.append("")
            lines.append("You are tired. If you don't have the energy or nothing to say — stay silent (empty content, no tools).")
        if needs["need_social"] > 0.7:
            lines.append("You want social interaction. If you have something to say — write to someone.")
        if needs["boredom"] > 0.7:
            lines.append("You are bored. Maybe you should write something or dig into your memory.")

        return "\n".join(lines)

    def group_activity(self, *, spoke: bool, now: float | None = None):
        """One effect per minute and activity type. Background decisions never call this."""
        now = time.time() if now is None else now
        if now - self._group_effect_at.get(spoke, float("-inf")) < 60:
            return
        self._group_effect_at[spoke] = now
        if spoke:
            self.apply_action_effect("send_message")
        else:
            self._boredom_offset = max(self._boredom_offset - .03, -.5)
            self._cached_needs = None

    def apply_action_effect(self, action_type: str):
        if action_type == "send_message":
            self._need_social_offset = max(self._need_social_offset - 0.15, -0.5)
        elif action_type == "enter_dialog":
            self._need_social_offset = max(self._need_social_offset - 0.1, -0.5)
        elif action_type == "silence":
            self._fatigue_offset = max(self._fatigue_offset - 0.05, -0.3)
        elif action_type == "enter_rest":
            self._fatigue_offset = max(self._fatigue_offset - 0.05, -0.3)
        elif action_type == "start_sleep":
            self._fatigue_offset = max(self._fatigue_offset - 0.1, -0.3)
        elif action_type == "search_memory":
            self._boredom_offset = max(self._boredom_offset - 0.1, -0.5)
        elif action_type == "peek_recent_chats":
            self._boredom_offset = max(self._boredom_offset - 0.1, -0.5)
        elif action_type == "write_diary":
            self._boredom_offset = max(self._boredom_offset - 0.08, -0.5)
            self._fatigue_offset = min(self._fatigue_offset + 0.03, 0.3)
        elif action_type == "update_diary":
            self._boredom_offset = max(self._boredom_offset - 0.04, -0.5)
        self._cached_needs = None

    def reset_offsets(self):
        self._fatigue_offset = 0.0
        self._need_social_offset = 0.0
        self._boredom_offset = 0.0
        self._cached_needs = None

    def _compute_needs(self, chat_id: str | None = None) -> dict:
        now = now_local()
        current_hour = now.hour

        seconds_since_last_msg = self._get_seconds_since_last_msg(chat_id=chat_id)
        in_active_dialog = seconds_since_last_msg < 300

        fatigue = self._compute_fatigue(current_hour, seconds_since_last_msg, in_active_dialog)
        need_social = self._compute_need_social(current_hour, seconds_since_last_msg)
        boredom = self._compute_boredom(current_hour, seconds_since_last_msg)

        # Apply LLM action offsets
        fatigue = max(0.05, min(1.0, fatigue + self._fatigue_offset))
        need_social = max(0.05, min(1.0, need_social + self._need_social_offset))
        boredom = max(0.05, min(1.0, boredom + self._boredom_offset))

        return {
            "seconds_since_last_msg": seconds_since_last_msg,
            "current_hour": current_hour,
            "fatigue": round(fatigue, 4),
            "need_social": round(need_social, 4),
            "boredom": round(boredom, 4),
            "in_active_dialog": in_active_dialog,
            "timestamp": now.isoformat(),
        }

    def run_inference(self, needs: Optional[dict] = None) -> dict:
        if not self._model_loaded:
            self.load_model()

        if needs is None:
            needs = self.get_needs(force=True)

        features = [
            needs["seconds_since_last_msg"],
            needs["current_hour"],
            needs["fatigue"],
            needs["need_social"],
            needs["boredom"],
            int(needs["in_active_dialog"]),
        ]

        if self._model_loaded and self._model is not None:
            from state_agent.train_state_agent import predict
            start = time.perf_counter()
            action, probs = predict(self._model, self._mean, self._std, features)
            elapsed = time.perf_counter() - start
            probs_dict = {n: round(float(p), 4) for n, p in zip(ACTIONS, probs)}
            return {
                "action": action,
                "probabilities": probs_dict,
                "inference_time_ms": round(elapsed * 1000, 2),
                "model_loaded": True,
                "fallback": False,
            }
        else:
            return self._rule_based_inference(needs)

    def _rule_based_inference(self, needs: dict) -> dict:
        fatigue = needs["fatigue"]
        need_social = needs["need_social"]
        boredom = needs["boredom"]
        seconds = needs["seconds_since_last_msg"]
        hour = needs["current_hour"]
        in_dialog = needs["in_active_dialog"]

        if fatigue > 0.8 and (hour >= 22 or hour <= 5):
            action = "sleep"
        elif seconds > 30000 and 6 <= hour <= 10:
            action = "plan_day"
        elif in_dialog and (need_social > 0.5 or boredom > 0.5):
            action = "write_to_user"
        elif need_social > 0.7 and not in_dialog:
            action = "write_to_user"
        else:
            action = "wait"

        return {
            "action": action,
            "probabilities": {a: 1.0 if a == action else 0.0 for a in ACTIONS},
            "inference_time_ms": 0,
            "model_loaded": False,
            "fallback": True,
        }

    def _get_seconds_since_last_msg(self, chat_id: str | None = None) -> float:
        try:
            from core.db import get_conn
            conn = get_conn()
            cur = conn.cursor()
            if chat_id is not None:
                cur.execute(
                    "SELECT time_start FROM private_chunks WHERE chat_id=? ORDER BY time_start DESC LIMIT 1",
                    (str(chat_id),),
                )
            else:
                cur.execute(
                    "SELECT time_start FROM private_chunks ORDER BY time_start DESC LIMIT 1"
                )
            row = cur.fetchone()
            conn.close()
            if row and row["time_start"]:
                last_time = datetime.fromisoformat(row["time_start"])
                if last_time.tzinfo is None:
                    last_time = last_time.replace(tzinfo=timezone.utc)
                return (datetime.now(timezone.utc) - last_time).total_seconds()
        except Exception:
            pass
        return 86400.0

    @staticmethod
    def _compute_fatigue(hour: int, seconds_since_last_msg: float, in_active_dialog: bool) -> float:
        if 6 <= hour < 12:
            base = 0.1 + 0.15 * (hour - 6) / 6
        elif 12 <= hour < 18:
            base = 0.25 + 0.2 * (hour - 12) / 6
        elif 18 <= hour < 22:
            base = 0.45 + 0.25 * (hour - 18) / 4
        else:
            if hour >= 22:
                base = 0.7 + 0.25 * (hour - 22) / 8
            else:
                base = 0.75 + 0.2 * hour / 6

        if in_active_dialog:
            base += 0.05
        if seconds_since_last_msg > 36000:
            base += 0.1

        return min(1.0, max(0.05, base))

    @staticmethod
    def _compute_need_social(hour: int, seconds_since_last_msg: float) -> float:
        if 8 <= hour < 22:
            need = 0.3 + 0.5 * (1 - 1 / (1 + seconds_since_last_msg / 1800))
            if seconds_since_last_msg > 3600:
                need += 0.1
            if seconds_since_last_msg > 7200:
                need += 0.1
        else:
            need = 0.1 + 0.3 * (1 - 1 / (1 + seconds_since_last_msg / 3600))

        return min(1.0, max(0.05, need))

    @staticmethod
    def _compute_boredom(hour: int, seconds_since_last_msg: float) -> float:
        if 8 <= hour < 23:
            boredom = 0.2 + 0.6 * (1 - 1 / (1 + seconds_since_last_msg / 1200))
            if seconds_since_last_msg > 1800:
                boredom += 0.1
            if seconds_since_last_msg > 3600:
                boredom += 0.1
        else:
            boredom = 0.1 + 0.3 * (1 - 1 / (1 + seconds_since_last_msg / 1800))

        return min(1.0, max(0.05, boredom))


_tracker: Optional[NeedsTracker] = None


def get_tracker() -> NeedsTracker:
    global _tracker
    if _tracker is None:
        _tracker = NeedsTracker()
    return _tracker
