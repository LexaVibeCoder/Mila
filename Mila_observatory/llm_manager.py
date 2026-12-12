"""
LLMManager — manages LLM client instances for Mila.

Provides:
- Dynamic reconfiguration of LLM parameters (model, temperature, etc.)
- Test query capability for Model Playground
- Thread-safe singleton pattern

All changes apply immediately without restarting the bot.
"""

import asyncio
import sys
import os
from typing import Any, Dict, Optional, List

# Add parent directory to path for imports
sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from core.llm.client import LLMClient
from config import settings, normalize_api_base
from Mila_observatory.runtime import runtime_config


class LLMManager:
    """Manages LLM client instances with dynamic reconfiguration."""

    _instance = None

    def __new__(cls):
        if cls._instance is None:
            cls._instance = super().__new__(cls)
            cls._instance._initialized = False
        return cls._instance

    def __init__(self):
        if self._initialized:
            return
        self._initialized = True

        # Main LLM client
        self._main_client = LLMClient(
            model=settings.MAIN_LLM_MODEL,
            api_base=settings.LLM_API_BASE,
            api_key=settings.LLM_API_KEY,
            max_tokens=settings.MAIN_LLM_MAX_TOKENS,
            temperature=settings.MAIN_LLM_TEMPERATURE,
        )

        # Track current parameters for display (secrets are never exposed)
        self._main_params = {
            "provider": "api",
            "fallback_id": "",
            "model": settings.MAIN_LLM_MODEL,
            "api_base": settings.LLM_API_BASE,
            "temperature": settings.MAIN_LLM_TEMPERATURE,
            "max_tokens": settings.MAIN_LLM_MAX_TOKENS,
            "top_p": None,
            "frequency_penalty": None,
            "presence_penalty": None,
            "tool_choice": runtime_config.get("llm.tool_choice", "auto"),
            "reasoning_effort": runtime_config.get("llm.reasoning_effort", "none"),
            "extra_body": runtime_config.get("llm.extra_body", {}),
        }

    # ─── Main LLM ────────────────────────────────────────────

    def get_main_client(self) -> LLMClient:
        """Get the main LLM client, applying runtime config overrides."""
        self._apply_runtime_overrides(self._main_client, "llm")
        return self._main_client

    def get_main_params(self) -> Dict[str, Any]:
        """Get current main LLM parameters (API key is never exposed)."""
        self._update_params_from_runtime("llm", self._main_params)
        return {**self._main_params, "native_media": runtime_config.get("llm.native_media", {})}

    def get_night_params(self) -> Dict[str, Any]:
        """Get current night LLM parameters (runtime config is source of truth)."""
        night = {
            "provider": runtime_config.get("night_llm.provider", "api"),
            "fallback_id": runtime_config.get("night_llm.fallback_id", ""),
            "model": runtime_config.get("night_llm.model"),
            "api_base": runtime_config.get("night_llm.api_base"),
            "temperature": runtime_config.get("night_llm.temperature"),
            "max_tokens": runtime_config.get("night_llm.max_tokens"),
            "tool_choice": runtime_config.get("night_llm.tool_choice", "required"),
            "reasoning_effort": runtime_config.get("night_llm.reasoning_effort", "none"),
            "extra_body": runtime_config.get("night_llm.extra_body", {}),
        }
        return night

    def configure_night(self, params: Dict[str, Any]) -> None:
        """Reconfigure night LLM (persisted to runtime config; picked up by
        night worker on next run via auto-reload — no restart needed)."""
        valid_fields = {"provider", "fallback_id", "model", "api_base", "temperature",
                       "max_tokens", "top_p", "frequency_penalty", "presence_penalty",
                       "tool_choice", "reasoning_effort", "extra_body"}
        updates = {key: value for key, value in params.items() if key in valid_fields}
        if updates:
            runtime_config.update(updates, prefix="night_llm")

    def configure_main(self, params: Dict[str, Any]) -> None:
        """Reconfigure main LLM client with new parameters."""
        valid_fields = {"provider", "fallback_id", "model", "api_base", "temperature",
                       "max_tokens", "top_p", "frequency_penalty", "presence_penalty",
                       "tool_choice", "reasoning_effort", "extra_body"}

        # Store in runtime config (API keys stay in .env and are ignored here)
        updates = {key: value for key, value in params.items() if key in valid_fields}
        updates.update({f"native_media.{kind}": enabled
                        for kind, enabled in params.get("native_media", {}).items()})
        if updates:
            runtime_config.update(updates, prefix="llm")

        # Apply to client (tool_choice is runtime-only, not an LLMClient
        # field — the pipeline reads it from runtime each turn).
        self._apply_runtime_overrides(self._main_client, "llm")
        self._update_params_from_runtime("llm", self._main_params)

    # ─── Test Query ──────────────────────────────────────────

    async def test_query(self, prompt: str, client_type: str = "main",
                        params: Optional[Dict[str, Any]] = None) -> Dict[str, Any]:
        """
        Send a test query to the LLM (for Model Playground).

        Args:
            prompt: The test prompt to send
            client_type: "main" (night is deprecated and falls back to main)
            params: Optional override parameters for this test only

        Returns:
            Dict with response, timing, and model info
        """
        import time

        client = self.get_main_client()

        temp = None
        max_tokens = None
        if params:
            temp = params.get("temperature")
            max_tokens = params.get("max_tokens")

        start = time.time()
        try:
            response = await client.generate(
                messages=[{"role": "user", "content": prompt}],
                temperature=temp,
                max_tokens=max_tokens or 500,
                max_retries=1,
            )
            elapsed = time.time() - start
            return {
                "success": True,
                "response": response.get("thoughts", ""),
                "timing": f"{elapsed:.2f}s",
                "model": (response.get("provider") or {}).get("fallback_model") or client.model,
                "client_type": client_type,
            }
        except Exception as e:
            elapsed = time.time() - start
            return {
                "success": False,
                "error": str(e),
                "timing": f"{elapsed:.2f}s",
                "model": client.model,
                "client_type": client_type,
            }

    # ─── Internal Helpers ────────────────────────────────────

    def _apply_runtime_overrides(self, client: LLMClient, config_prefix: str) -> None:
        """Apply runtime config overrides to an LLM client."""
        overrides = {}
        section = runtime_config.get(config_prefix, {})
        for field in ["provider", "fallback_id", "model", "api_base", "temperature",
                       "max_tokens", "top_p", "frequency_penalty", "presence_penalty",
                       "reasoning_effort", "extra_body"]:
            value = section.get(field)
            if value is not None:
                overrides[field] = value

        if overrides:
            client.reconfigure(**overrides)

    def _update_params_from_runtime(self, config_prefix: str, params: Dict[str, Any]) -> None:
        """Update param dict from runtime config if values are set."""
        for key in params:
            val = runtime_config.get(f"{config_prefix}.{key}")
            if val is not None:
                params[key] = val


# Singleton instance
llm_manager = LLMManager()
