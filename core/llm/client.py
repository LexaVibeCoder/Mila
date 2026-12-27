import copy
import logging
import math
import random
import openai
from typing import List, Dict, Any, Optional
from urllib.parse import urlsplit
from config import settings, normalize_api_base
from core.llm import chatgpt
from core.llm.chatgpt_auth import ChatGPTError


class LLMRequestError(RuntimeError):
    """A terminal provider failure with a safe diagnostic message."""

    def __init__(self, status_code: int | None, diagnostics: dict | None = None,
                 *, message: str | None = None):
        self.status_code = status_code
        self.diagnostics = diagnostics or {"attempts": [{"http_status": status_code}]}
        self.authentication_failed = status_code in (401, 403)
        if self.authentication_failed:
            default_message = f"LLM authorization failed (HTTP {status_code})"
        elif status_code is not None:
            default_message = f"LLM request failed (HTTP {status_code})"
        else:
            default_message = "LLM request failed"
        super().__init__(message or default_message)


def _is_openrouter(api_base: Optional[str]) -> bool:
    return urlsplit(api_base or "").hostname == "openrouter.ai"


def _reasoning_kwargs(api_base: Optional[str], reasoning_effort: Optional[str],
                      extra_body: Optional[Dict[str, Any]], *,
                      model: Optional[str] = None) -> Dict[str, Any]:
    """Build request kwargs for reasoning/extra-body options.

    OpenAI-compatible servers (OpenAI, LM Studio, Ollama, llama.cpp) take a
    flat `reasoning_effort`. OpenRouter expects the nested
    `{"reasoning": {"effort": ...}}` object, which the SDK only forwards via
    `extra_body`.
    """
    body = copy.deepcopy(extra_body) if isinstance(extra_body, dict) and extra_body else None
    effort = (reasoning_effort or "").strip().lower()
    out: Dict[str, Any] = {}

    if effort:
        if _is_openrouter(api_base):
            body = body or {}
            existing = body.get("reasoning")
            reasoning = dict(existing) if isinstance(existing, dict) else {}
            reasoning["effort"] = effort
            body["reasoning"] = reasoning
        else:
            out["reasoning_effort"] = effort

    # Muse Ember cannot disable reasoning. The ordinary role default "none"
    # causes OpenRouter HTTP 400 for this exact model. Normalize only this
    # provider/model combination, before sending the first request. Keep
    # higher explicitly chosen efforts and an explicit token budget.
    if _is_openrouter(api_base) and model == "meta/muse-ember-1.1":
        body = body or {}
        existing = body.get("reasoning")
        reasoning = dict(existing) if isinstance(existing, dict) else {}
        selected = reasoning.get("effort")
        if selected == "none":
            reasoning["effort"] = "minimal"
        elif not selected and not reasoning.get("max_tokens"):
            reasoning["effort"] = "minimal"
        reasoning["enabled"] = True
        body["reasoning"] = reasoning

    if body:
        out["extra_body"] = body
    return out


def _retry_wait(exc: Exception, attempt: int, base_delay: float) -> float:
    """Backoff with Retry-After support for 429/5xx/timeouts."""
    default = base_delay * (2 ** (attempt - 1))
    headers = getattr(getattr(exc, "response", None), "headers", None) or {}
    raw = headers.get("retry-after") or headers.get("Retry-After")
    if raw:
        try:
            seconds = float(raw)
            if math.isfinite(seconds):
                default = min(max(seconds, 1.0), 60.0)
        except (TypeError, ValueError):
            pass
    return default + random.uniform(0, 0.5)


class LLMClient:
    def __init__(self, model: str = None, api_base: str = None, api_key: str = None,
                 max_tokens: int = None, temperature: float = None,
                 top_p: float = None, frequency_penalty: float = None,
                 presence_penalty: float = None, timeout: float = 90.0,
                 reasoning_effort: Optional[str] = None,
                 extra_body: Optional[Dict[str, Any]] = None,
                 provider: str = "api", fallback_id: str = ""):
        self.provider = provider
        self.fallback_id = fallback_id
        base = api_base or settings.LLM_API_BASE
        self.api_base = base
        self.client = openai.AsyncOpenAI(
            base_url=normalize_api_base(base),
            api_key=api_key or settings.LLM_API_KEY or "not-required",
            timeout=timeout,
            max_retries=0,  # generate() owns the request retry budget.
        )
        self.model = model or settings.MAIN_LLM_MODEL
        self.default_max_tokens = max_tokens or settings.MAIN_LLM_MAX_TOKENS
        self.default_temperature = temperature or settings.MAIN_LLM_TEMPERATURE
        self.default_top_p = top_p
        self.default_frequency_penalty = frequency_penalty
        self.default_presence_penalty = presence_penalty
        self.default_reasoning_effort = reasoning_effort
        self.default_extra_body = extra_body
        self.timeout = timeout

    def reconfigure(self, model: str = None, api_base: str = None,
                    max_tokens: int = None, temperature: float = None,
                    top_p: float = None, frequency_penalty: float = None,
                    presence_penalty: float = None, timeout: float | None = None,
                    reasoning_effort: Optional[str] = None,
                    extra_body: Optional[Dict[str, Any]] = None,
                    provider: str | None = None, fallback_id: str | None = None):
        if provider is not None:
            self.provider = provider
        if fallback_id is not None:
            self.fallback_id = fallback_id
        if timeout is not None:
            self.timeout = timeout
        if model is not None:
            self.model = model
        if api_base is not None:
            # The key always comes from .env; runtime config cannot override it.
            self.api_base = api_base
            self.client = openai.AsyncOpenAI(
                base_url=normalize_api_base(api_base),
                api_key=settings.LLM_API_KEY or "not-required",
                timeout=self.timeout,
                max_retries=0,
            )
        if reasoning_effort is not None:
            self.default_reasoning_effort = reasoning_effort
        if extra_body is not None:
            self.default_extra_body = extra_body
        if max_tokens is not None:
            self.default_max_tokens = max_tokens
        if temperature is not None:
            self.default_temperature = temperature
        if top_p is not None:
            self.default_top_p = top_p
        if frequency_penalty is not None:
            self.default_frequency_penalty = frequency_penalty
        if presence_penalty is not None:
            self.default_presence_penalty = presence_penalty
        print(f"[LLMClient] Reconfigured: model={self.model}, temp={self.default_temperature}")

    def _reasoning_options(self) -> dict:
        return _reasoning_kwargs(self.api_base, self.default_reasoning_effort,
                                 self.default_extra_body, model=self.model)

    @property
    def effective_reasoning_effort(self) -> Optional[str]:
        """The outgoing effort, including model-specific transport requirements."""
        if self.provider == "chatgpt":
            return self.default_reasoning_effort
        options = self._reasoning_options()
        reasoning = options.get("extra_body", {}).get("reasoning")
        if isinstance(reasoning, dict):
            return reasoning.get("effort")
        return options.get("reasoning_effort")

    async def _subscription(self, messages, tools, choice, **options):
        from Mila_observatory.runtime import runtime_config

        # Snapshot the role before I/O, since the panel may reconfigure it during a turn.
        fallback_id, base, key = self.fallback_id, self.api_base, self.client.api_key
        timeout = self.timeout
        try:
            return await chatgpt.generate(self.model, messages, tools, choice,
                                          self.default_reasoning_effort, timeout)
        except ChatGPTError as exc:
            failure = LLMRequestError(exc.status, {"attempts": [{
                "http_status": exc.status, "outcome": exc.reason or "chatgpt_error",
                "request_id": exc.request_id,
            }]}, message=str(exc))
            if not fallback_id or exc.reason not in ("limit", "unavailable"):
                raise failure from None
            reason = exc.reason

        saved = next((row for row in runtime_config.get("saved_models", [])
                      if row["id"] == fallback_id), None)
        if not saved:
            raise LLMRequestError(failure.status_code, failure.diagnostics,
                                  message=f"{failure} Резервная модель удалена.")
        # Never pass the plan token or the role's key to a different API.
        target = normalize_api_base(saved["api_base"])
        if target != normalize_api_base(base):
            key = settings.LLM_API_KEY if target == normalize_api_base(settings.LLM_API_BASE) else ""
        backup = LLMClient(model=saved["model"], api_base=target, api_key=key or "not-required",
                           timeout=timeout)
        try:
            result = await backup.generate(messages, tools=tools, tool_choice=choice, **options)
        except LLMRequestError as exc:
            exc.diagnostics.update(fallback_model=saved["model"], fallback_reason=reason)
            raise
        finally:
            await backup.client.close()
        result["provider"].update(fallback_model=saved["model"], fallback_reason=reason)
        return result

    async def generate(
        self,
        messages: List[Dict[str, Any]],
        tools: Optional[List[Dict]] = None,
        tool_choice: str = "auto",
        max_tokens: Optional[int] = None,
        temperature: Optional[float] = None,
        system_prompt: Optional[str] = None,
        max_retries: int = 3,
        retry_delay: float = 2.0,
        allow_audio_fallback: bool = True,
    ) -> dict:
        import time
        import asyncio

        if max_tokens is None:
            max_tokens = self.default_max_tokens
        if temperature is None:
            temperature = self.default_temperature

        if system_prompt:
            messages = [{"role": "system", "content": system_prompt}] + messages

        if self.provider == "chatgpt":
            return await self._subscription(
                messages, tools, tool_choice, temperature=temperature, max_tokens=max_tokens,
                max_retries=max_retries, retry_delay=retry_delay, allow_audio_fallback=allow_audio_fallback,
            )

        kwargs = dict(
            model=self.model,
            messages=messages,
            max_tokens=max_tokens,
            temperature=temperature
        )

        if self.default_top_p is not None:
            kwargs["top_p"] = self.default_top_p
        if self.default_frequency_penalty is not None:
            kwargs["frequency_penalty"] = self.default_frequency_penalty
        if self.default_presence_penalty is not None:
            kwargs["presence_penalty"] = self.default_presence_penalty

        kwargs.update(self._reasoning_options())

        if tools:
            kwargs["tools"] = tools
            kwargs["tool_choice"] = tool_choice

        attempts: list[dict] = []
        audio_stripped = False
        for attempt in range(1, max_retries + 1):
            start_time = time.monotonic()
            try:
                response = await self.client.chat.completions.create(**kwargs)
            except Exception as e:
                status = getattr(e, "status_code", None)
                attempt_log = {
                    "duration_ms": round((time.monotonic() - start_time) * 1000),
                    "http_status": status,
                    "request_id": getattr(e, "request_id", None),
                    "outcome": type(e).__name__,
                    "audio_stripped": audio_stripped,
                }
                attempts.append(attempt_log)
                failure = LLMRequestError(status, {"attempts": attempts})
                if failure.authentication_failed:
                    logging.getLogger(__name__).error("%s", failure)
                    raise failure from None

                can_retry = attempt < max_retries
                # Fallback: if the model/gateway rejects native audio, retry
                # text-only (placeholder stays in history) instead of failing.
                if (allow_audio_fallback and can_retry and status in (400, 415, 422) and not audio_stripped
                        and _contains_audio_part(kwargs.get("messages"))):
                    print(f"  [LLM] Audio rejected (HTTP {status}), retrying text-only...")
                    audio_stripped = True
                    kwargs["messages"] = _strip_audio_parts(kwargs.get("messages"))
                    attempt_log["retry_delay_ms"] = 1000
                    await asyncio.sleep(1.0)
                    continue
                print(f"  [LLM] API Error (attempt {attempt}): {failure}")
                retryable = (
                    isinstance(e, (openai.APIConnectionError, TimeoutError))
                    or status in (408, 409, 429)
                    or (isinstance(status, int) and 500 <= status <= 599)
                )
                if can_retry and retryable:
                    wait = _retry_wait(e, attempt, retry_delay)
                    attempt_log["retry_delay_ms"] = round(wait * 1000)
                    print(f"  [LLM] Retry in {wait:.1f}s...")
                    await asyncio.sleep(wait)
                    continue
                raise failure from None

            elapsed = time.monotonic() - start_time
            print(f"  [LLM] Response in {elapsed:.2f}s")
            attempt_log = {
                "duration_ms": round(elapsed * 1000),
                "request_id": getattr(response, "_request_id", None),
                "outcome": "ok" if response.choices else "empty_choices",
                "audio_stripped": audio_stripped,
            }
            attempts.append(attempt_log)
            if not response.choices:
                print(f"  [LLM] Empty response choices (attempt {attempt}), retrying...")
                if attempt < max_retries:
                    wait = retry_delay * (2 ** (attempt - 1))
                    attempt_log["retry_delay_ms"] = round(wait * 1000)
                    await asyncio.sleep(wait)
                    continue
                break

            choice = response.choices[0]
            message = choice.message

            has_tool_calls = hasattr(message, 'tool_calls') and message.tool_calls
            # Empty content with no tools is valid: rest/working silence,
            # a dialog "no answer", or a tool-only turn. Only missing
            # choices are retried above.

            tool_calls = None
            if has_tool_calls:
                tool_calls = message.tool_calls

            usage = getattr(response, "usage", None)
            return {
                "role": message.role,
                "thoughts": message.content or "",
                "tool_calls": tool_calls,
                "finish_reason": choice.finish_reason,
                # OpenRouter returns `reasoning`, local servers `reasoning_content`.
                "reasoning": _extract_reasoning(message),
                "provider": {
                    "attempts": attempts,
                    "response_id": getattr(response, "id", None),
                    "model": getattr(response, "model", None),
                    "usage": {
                        key: getattr(usage, key, None)
                        for key in ("prompt_tokens", "completion_tokens", "total_tokens")
                    } if usage is not None else None,
                },
            }

        raise LLMRequestError(None, {"attempts": attempts},
                              message="Empty response from LLM API after all retries")


def _extract_reasoning(message) -> Any:
    """Best-effort reasoning text; SDK versions expose it differently."""
    for attr in ("reasoning", "reasoning_content"):
        value = getattr(message, attr, None)
        if value:
            return value
    extra = getattr(message, "model_extra", None)
    if isinstance(extra, dict):
        for key in ("reasoning", "reasoning_content"):
            value = extra.get(key)
            if value:
                return value
    return ""


def _contains_audio_part(messages) -> bool:
    try:
        for m in messages or []:
            c = (m or {}).get("content")
            if isinstance(c, list):
                for p in c:
                    if isinstance(p, dict) and p.get("type") == "input_audio":
                        return True
    except Exception:
        pass
    return False


def _strip_audio_parts(messages):
    out = []
    for m in messages or []:
        c = (m or {}).get("content")
        if isinstance(c, list):
            kept = [p for p in c
                    if not (isinstance(p, dict) and p.get("type") == "input_audio")]
            if not kept:
                kept = [{"type": "text", "text": "[голосовое сообщение (аудио не поддерживается моделью)]"}]
            elif all(isinstance(p, dict) and p.get("type") != "text" for p in kept):
                kept = [{"type": "text", "text": "[вложение]"}] + kept
            m = {**m, "content": kept}
        out.append(m)
    return out
