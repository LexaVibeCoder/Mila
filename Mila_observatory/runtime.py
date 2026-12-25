"""
Mila Runtime Configuration — singleton in memory with JSON persistence.

This is the central dynamic configuration layer for Mila.
Changes to this config apply IMMEDIATELY without restarting the bot.

Architecture:
- Singleton RuntimeConfig object, loaded once at import time
- On startup, seeds from config.py (.env) so all values are populated
- All writes go through set()/update() methods, which update memory + save to JSON
- Mila reads from this config on every pipeline iteration (single source of truth)
- Observatory API writes to this config
"""

import json
import os
import threading
import tempfile
import uuid
from typing import Any, Dict, Optional
from copy import deepcopy
from contextlib import contextmanager

from filelock import FileLock

from core.local_time import now_local


# Stored in the project root (not data/) so it persists on the host via the
# docker-compose bind mount (.:/app) instead of the mila_data named volume.
# gitignored because it may contain secrets.
# MILA_RUNTIME_CONFIG_PATH lets tests point at a temp file (never the real one).
RUNTIME_CONFIG_PATH = os.environ.get("MILA_RUNTIME_CONFIG_PATH") or os.path.join(
    os.path.dirname(os.path.dirname(os.path.abspath(__file__))),
    "runtime_config.json"
)

NATIVE_MEDIA_DEFAULTS = {
    "photo": True, "voice": True, "audio": False, "video": False,
    "video_note": False, "animation": False, "sticker": False, "document": False,
}
MODEL_ENV_FIELDS = {
    "media_llm": {
        "model": "MEDIA_LLM_MODEL", "api_base": "MEDIA_LLM_API_BASE",
        "visual_model": "MEDIA_VISUAL_MODEL", "visual_api_base": "MEDIA_VISUAL_API_BASE",
        "audio_model": "MEDIA_AUDIO_MODEL", "audio_api_base": "MEDIA_AUDIO_API_BASE",
    },
    "decision_llm": {"model": "DECISION_MODEL", "api_base": "DECISION_API_BASE"},
}


class RuntimeConfigWriteError(OSError):
    """The proposed runtime configuration could not be published."""


def _file_version(info: os.stat_result) -> tuple[int, int]:
    """Distinguish atomic replacements even when the filesystem reuses a timestamp."""
    return info.st_ino, info.st_mtime_ns


@contextmanager
def _config_write_lock():
    """Serialize read-modify-replace between the bot and Observatory."""
    try:
        os.makedirs(os.path.dirname(os.path.abspath(RUNTIME_CONFIG_PATH)), exist_ok=True)
        with FileLock(f"{RUNTIME_CONFIG_PATH}.lock", timeout=5):
            yield
    except OSError as exc:
        raise RuntimeConfigWriteError("Не удалось сохранить настройки Observatory") from exc


class RuntimeConfig:
    """Thread-safe singleton runtime configuration.

    NOTE (docker): bot and observatory run in SEPARATE containers/processes,
    each with its own in-memory copy. The JSON file is the bridge between
    them (shared via bind mount). To make observatory changes visible to
    the bot WITHOUT restart, every read auto-reloads from disk when the
    file mtime changed, and every write re-reads the file first so it
    doesn't clobber the other process's changes.
    """

    _instance = None
    _lock = threading.RLock()

    # Secrets are never stored in runtime config: they come from .env only.
    _SECRET_KEYS = frozenset({
        "llm.api_key", "night_llm.api_key", "decision_llm.api_key",
        "media_llm.api_key", "media_llm.visual_api_key", "media_llm.audio_api_key",
    })

    def __new__(cls):
        if cls._instance is None:
            with cls._lock:
                if cls._instance is None:
                    cls._instance = super().__new__(cls)
                    cls._instance._initialized = False
        return cls._instance

    def __init__(self):
        if self._initialized:
            return
        self._initialized = True
        self._lock = threading.RLock()
        self._last_version: Optional[tuple[int, int]] = None

        # Default values (None = will be seeded from config.py/.env on startup)
        self._config: Dict[str, Any] = {
            # LLM
            "llm": {
                "provider": "api",
                "fallback_id": "",
                "model": None,
                "api_base": None,
                "temperature": None,
                "max_tokens": None,
                "top_p": None,
                "frequency_penalty": None,
                "presence_penalty": None,
                "tool_choice": "auto",
                # "none" disables reasoning; providers accept none/low/medium/high
                # (OpenRouter also minimal/xhigh/max). Sent on every request.
                "reasoning_effort": "none",
                # Raw extra_body for provider-specific knobs (e.g. llama.cpp
                # chat_template_kwargs), merged with the reasoning field.
                "extra_body": {},
                "native_media": dict(NATIVE_MEDIA_DEFAULTS),
            },
            # Night LLM
            "night_llm": {
                "provider": "api",
                "fallback_id": "",
                "model": None,
                "api_base": None,
                "temperature": None,
                "max_tokens": None,
                "tool_choice": "required",
                "reasoning_effort": "none",
                "extra_body": {},
            },
            **{section: dict.fromkeys(fields) for section, fields in MODEL_ENV_FIELDS.items()},
            "media_analyzers": {},
            "saved_models": [],
            "groups": {"mode": "off", "external": False, "auto_add": False, "decision_model": "liquid/d1.3-ultra"},
            "group_version": "initial",
            "group_auto_since": None,
            # Tools (enabled/disabled)
            # silence is legacy (empty content = silence now), kept for compat.
            "tools": {
                "search_memory": True,
                "send_message": True,
                "mute_chat": True,
                "silence": True,
                "write_diary": True,
                "update_diary": True,
                "presence": True,
                "peek_recent": True,
                "inspect_media": True,
            },
            # Diary
            "diary": {
                "save_processed": False,
            },
            # Persona
            "persona": {
                "custom_text": "",
                "parameters": {
                    "empathy": 0.8,
                    "humor": 0.6,
                    "formality": 0.2,
                    "creativity": 0.7,
                }
            },
            # Pipeline
            "pipeline": {
                "max_context_tokens": None,
                "max_think_iterations": 7,
                "decay_lambda": None,
                "forget_threshold": None,
                "similarity_threshold": None,
            },
            # Sleep
            "sleep": {
                "start_hour": None,
                "start_minute": 0,
                "end_hour": None,
                "end_minute": 0,
                "forced_awake": False,
            },
            "needs": {"manual": {}},
            # Proactive (state_agent every N min of global silence)
            "proactive": {
                "enabled": True,
                "idle_minutes": 27,
                "check_interval_seconds": 60,
                "sleep_minutes": 480,
                "cooldown_minutes": 27,
                "max_chats": 20,
                "default_peek_limit": 10,
                # One-shot manual trigger (Observatory writes, bot consumes).
                "command": {
                    "run_now": False,
                    "dry_run": False,
                    "force_action": None,
                    "needs_override": {},
                    "requested_at": None,
                },
                # Last run outcome (bot writes, Observatory reads).
                "last_run": None,
            },
            # System
            "system": {
                "log_level": "INFO",
            },
            # Metadata
            "_meta": {
                "version": 1,
                "last_updated": None,
                "updated_by": "system",
            }
        }

        # Load saved config, then seed remaining None values from .env
        try:
            with _config_write_lock():
                self._load()
                if self._seed_from_settings():
                    self._save(self._config)
        except RuntimeConfigWriteError as exc:
            self._load()
            self._seed_from_settings()
            print(f"[RuntimeConfig] {exc}")
        except ImportError:
            pass  # config.py not available (e.g. minimal install)

    # ─── Public API ──────────────────────────────────────────

    def get(self, key: str, default: Any = None) -> Any:
        """Get a config value by dot-notation key: 'llm.model' or 'tools.search_memory'."""
        with self._lock:
            self._maybe_auto_reload()
            return self._deep_get(self._config, key, default)

    def get_all(self) -> Dict[str, Any]:
        """Get a deep copy of the entire config (INCLUDES secrets — internal use only)."""
        with self._lock:
            self._maybe_auto_reload()
            return deepcopy(self._config)

    def get_model_section(self, section: str) -> dict[str, str]:
        """Resolve optional model settings against the environment defaults."""
        from config import settings

        with self._lock:
            self._maybe_auto_reload()
            configured = self._config[section]
            return {
                field: getattr(settings, env) if configured.get(field) is None else configured[field]
                for field, env in MODEL_ENV_FIELDS[section].items()
            }

    def get_public_copy(self) -> Dict[str, Any]:
        """Get a deep copy safe for API responses (secrets masked)."""
        from Mila_observatory.auth import mask_secrets_inplace

        with self._lock:
            self._maybe_auto_reload()
            return mask_secrets_inplace(deepcopy(self._config))

    def set(self, key: str, value: Any, updated_by: str = "observatory") -> bool:
        """Set a config value by dot-notation key. Returns True if changed."""
        if self._is_secret_key(key):
            return False
        return self.update({key: value}, updated_by=updated_by)

    def update(self, updates: Dict[str, Any], prefix: str = "", updated_by: str = "observatory") -> bool:
        """Publish the complete update atomically or raise RuntimeConfigWriteError."""
        with self._lock, _config_write_lock():
            self._maybe_auto_reload()
            candidate = deepcopy(self._config)
            for key, value in self._strip_secret_updates(updates, prefix).items():
                full_key = f"{prefix}.{key}" if prefix else key
                if full_key.split(".", 1)[0] in {"media_analyzers", "saved_models", "groups", "group_version", "group_auto_since"}:
                    continue  # Managed by dedicated model endpoints.
                self._deep_set(candidate, full_key, deepcopy(value))
            self._publish(candidate, updated_by)
            return True

    def _publish(self, candidate: dict, updated_by: str) -> None:
        candidate["_meta"]["last_updated"] = now_local().isoformat()
        candidate["_meta"]["updated_by"] = updated_by
        self._save(candidate)
        self._config = candidate

    def group_defaults(self) -> tuple[dict, str]:
        """Do not keep a stale permission if another process removed or corrupted the file."""
        with self._lock:
            self._maybe_auto_reload()
            if self._last_version != _file_version(os.stat(RUNTIME_CONFIG_PATH)):
                raise RuntimeConfigWriteError("Настройки групп временно недоступны")
            return deepcopy(self._config["groups"]), str(self._config["group_version"])

    def set_group_defaults(self, values: dict, *, expected_version: str | None = None) -> str:
        """Use a fresh epoch even if the resulting settings match an earlier policy."""
        from core.groups.policy import GroupDefaults

        validated = GroupDefaults.model_validate(values)
        with self._lock, _config_write_lock():
            self._maybe_auto_reload()
            if expected_version is not None and self.group_defaults()[1] != expected_version:
                raise ValueError("Access changed")
            candidate = deepcopy(self._config)
            previous = candidate["groups"]
            if validated.mode == "active" and validated.auto_add:
                if not (previous.get("mode") == "active" and previous.get("auto_add") and candidate.get("group_auto_since")):
                    candidate["group_auto_since"] = int(now_local().timestamp())
            else:
                candidate["group_auto_since"] = None
            candidate["groups"] = validated.model_dump()
            candidate["group_version"] = uuid.uuid4().hex
            self._publish(candidate, "observatory")
            return candidate["group_version"]

    def get_media_analyzers(self):
        """Return effective assignments without credentials."""
        from core.media_models import resolve_analyzers

        with self._lock:
            legacy = self.get_model_section("media_llm")
            return resolve_analyzers(self._config["media_analyzers"], legacy)

    def save_media_analyzer(self, analyzer, *, create: bool) -> None:
        """Validate and publish assignments under the same lock across processes."""
        with self._lock, _config_write_lock():
            current = {row.id: row for row in self.get_media_analyzers()}
            if create == (analyzer.id in current):
                raise ValueError("Модель уже существует." if create else "Модель больше не доступна.")
            assigned = {kind for row in current.values() if row.id != analyzer.id for kind in row.kinds}
            if assigned.intersection(analyzer.kinds):
                raise ValueError("Один из выбранных типов уже назначен другой модели.")
            if create and not analyzer.kinds:
                raise ValueError("Назначьте новой модели хотя бы один свободный тип медиа.")
            candidate = deepcopy(self._config)
            candidate["media_analyzers"][analyzer.id] = analyzer.model_dump(exclude={"id"})
            self._publish(candidate, "observatory")

    def update_saved_model(self, model_id: str, params: dict | None, *, create: bool = False) -> None:
        """Change one catalog entry without overwriting concurrent edits to other entries."""
        with self._lock, _config_write_lock():
            self._maybe_auto_reload()
            candidate = deepcopy(self._config)
            entries = {row["id"]: row for row in candidate["saved_models"]}
            if not create and model_id not in entries:
                raise KeyError(model_id)
            if params is None:
                del entries[model_id]
            else:
                if any(key != model_id and row["model"] == params["model"]
                       and row["api_base"] == params["api_base"] for key, row in entries.items()):
                    raise ValueError("Модель с таким API-адресом уже сохранена.")
                entries[model_id] = {"id": model_id, **params}
            candidate["saved_models"] = list(entries.values())
            self._publish(candidate, "observatory")

    def reload(self) -> bool:
        """Reload config from disk. Returns True if successful."""
        with self._lock:
            return self._load()

    # ─── Persistence ─────────────────────────────────────────

    def _maybe_auto_reload(self) -> None:
        """Reload from disk if the file changed since last read.

        Must be called with self._lock held (RLock, so re-entrant).
        Stat failure (file missing) = keep in-memory copy.
        """
        try:
            version = _file_version(os.stat(RUNTIME_CONFIG_PATH))
        except OSError:
            return
        if version != self._last_version:
            self._load()

    def _load(self) -> bool:
        """Load config from JSON file. Merges with defaults."""
        try:
            os.makedirs(os.path.dirname(RUNTIME_CONFIG_PATH), exist_ok=True)
            if os.path.exists(RUNTIME_CONFIG_PATH):
                with open(RUNTIME_CONFIG_PATH, "r", encoding="utf-8") as f:
                    saved = json.load(f)
                    version = _file_version(os.fstat(f.fileno()))
                # Removed permissions must not survive a reload from an older file.
                if not isinstance(saved, dict):
                    return False
                self._config["groups"] = {}
                self._config["group_version"] = "initial"
                self._config["group_auto_since"] = None
                # Deep merge saved into defaults
                self._deep_merge(self._config, saved)
                self._drop_secret_keys()
                self._last_version = version
                return True
        except (json.JSONDecodeError, IOError) as e:
            print(f"[RuntimeConfig] Failed to load config: {e}")
        return False

    def _save(self, candidate: dict) -> None:
        """Replace the shared file only after the entire JSON has been written."""
        directory = os.path.dirname(os.path.abspath(RUNTIME_CONFIG_PATH))
        temporary = None
        try:
            with tempfile.NamedTemporaryFile(mode="w", encoding="utf-8", dir=directory,
                                             delete=False) as output:
                temporary = output.name
                json.dump(candidate, output, ensure_ascii=False, indent=2)
                output.flush()
                os.fsync(output.fileno())
                version = _file_version(os.fstat(output.fileno()))
            os.replace(temporary, RUNTIME_CONFIG_PATH)
            self._last_version = version
        except (ValueError, TypeError) as exc:
            raise RuntimeConfigWriteError("Не удалось сохранить настройки Observatory") from exc
        finally:
            if temporary and os.path.exists(temporary):
                os.unlink(temporary)

    # ─── Helpers ─────────────────────────────────────────────

    def _seed_from_settings(self) -> bool:
        """Fill None values from config.py (.env). Makes runtime_config.json
        the single source of truth with all values resolved on startup."""
        from config import settings

        mapping = {
            "llm.model": "MAIN_LLM_MODEL",
            "llm.api_base": "LLM_API_BASE",
            "llm.temperature": "MAIN_LLM_TEMPERATURE",
            "llm.max_tokens": "MAIN_LLM_MAX_TOKENS",
            "pipeline.max_context_tokens": "MAX_CONTEXT_TOKENS",
            "pipeline.decay_lambda": "DECAY_LAMBDA",
            "pipeline.forget_threshold": "FORGET_THRESHOLD",
            "pipeline.similarity_threshold": "SIMILARITY_THRESHOLD_IMAGE",
        }

        changed = False
        for dot_key, attr_name in mapping.items():
            current = self._deep_get(self._config, dot_key)
            if current is None:
                value = getattr(settings, attr_name, None)
                if value is not None:
                    RuntimeConfig._deep_set(self._config, dot_key, value)
                    changed = True

        # Seed night_llm from main llm values (if still None)
        for field in ["model", "api_base"]:
            if self._deep_get(self._config, f"night_llm.{field}") is None:
                llm_val = self._deep_get(self._config, f"llm.{field}")
                if llm_val is not None:
                    RuntimeConfig._deep_set(self._config, f"night_llm.{field}", llm_val)
                    changed = True

        # night_llm temperature/max_tokens hardcoded defaults
        if self._deep_get(self._config, "night_llm.temperature") is None:
            RuntimeConfig._deep_set(self._config, "night_llm.temperature", 0.3)
            changed = True
        if self._deep_get(self._config, "night_llm.max_tokens") is None:
            RuntimeConfig._deep_set(self._config, "night_llm.max_tokens", 4096)
            changed = True

        return changed

    @classmethod
    def _is_secret_key(cls, key: str) -> bool:
        """True for keys that must come from .env, never from runtime config."""
        return key in cls._SECRET_KEYS

    @classmethod
    def _strip_secret_updates(cls, updates: Dict[str, Any], prefix: str = "") -> Dict[str, Any]:
        """Recursively drop secret keys from an update dict before persisting."""
        cleaned: Dict[str, Any] = {}
        for key, value in updates.items():
            full_key = f"{prefix}.{key}" if prefix else key
            if cls._is_secret_key(full_key):
                continue
            if isinstance(value, dict):
                nested = cls._strip_secret_updates(value, full_key)
                if nested or not value:
                    cleaned[key] = nested
                continue
            cleaned[key] = value
        return cleaned

    def _drop_secret_keys(self) -> None:
        """Drop legacy api_key values loaded from disk (kept out of memory).

        No save here: an old runtime_config.json may still contain the key
        until the user removes it or the next regular config write rewrites
        the file without it.
        """
        for path in self._SECRET_KEYS:
            section, field = path.split(".")
            section_cfg = self._config.get(section)
            if isinstance(section_cfg, dict):
                section_cfg.pop(field, None)

    @staticmethod
    def _deep_get(d: dict, key: str, default: Any = None) -> Any:
        """Get a nested value using dot notation."""
        keys = key.split(".")
        ptr = d
        for k in keys:
            if isinstance(ptr, dict) and k in ptr:
                ptr = ptr[k]
            else:
                return default
        return ptr

    @staticmethod
    def _deep_set(d: dict, key: str, value: Any) -> None:
        """Set a nested value using dot notation (mutates d in place)."""
        keys = key.split(".")
        ptr = d
        for k in keys[:-1]:
            if k not in ptr or not isinstance(ptr[k], dict):
                ptr[k] = {}
            ptr = ptr[k]
        ptr[keys[-1]] = value

    @staticmethod
    def _deep_merge(base: dict, override: dict) -> None:
        """Deep merge override into base (mutates base)."""
        for key, value in override.items():
            if key in base and isinstance(base[key], dict) and isinstance(value, dict):
                RuntimeConfig._deep_merge(base[key], value)
            else:
                base[key] = value


# Singleton instance
runtime_config = RuntimeConfig()
