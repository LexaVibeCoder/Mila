"""One isolated OpenAI-compatible request, without a conversation or a fallback."""
from __future__ import annotations

from urllib.parse import urlsplit

import httpx

from config import normalize_api_base, settings
from core.groups.budget import CallDenied

QUIET_STOP = "<|no_reply|>"


async def complete(messages: list, tools: list, usage, *, limit=512, client=None, analyzer=None, night=False, structured=False) -> dict:
    """Never borrow provider history, arbitrary extra_body, or the private pipeline logger."""
    from Mila_observatory.runtime import runtime_config

    config = runtime_config.get("llm", {})
    key = settings.LLM_API_KEY
    if night:
        from config import get_night_llm_api_key
        config = runtime_config.get("night_llm", {})
        key = get_night_llm_api_key()
    if analyzer is not None:
        from core.media_models import analyzer_api_key
        key = analyzer_api_key(analyzer)
        config = analyzer.model_dump()
    if config.get("provider", "api") != "api":
        raise CallDenied("unsupported_provider")
    if not key.strip():
        raise CallDenied("missing_key")
    base = normalize_api_base(config.get("api_base") or settings.LLM_API_BASE)
    payload = {
        "model": config.get("model") or settings.MAIN_LLM_MODEL,
        "messages": messages,
        "max_tokens": min(limit, config.get("max_tokens") or settings.MAIN_LLM_MAX_TOKENS),
        "temperature": (config["temperature"] if config.get("temperature") is not None
                        else settings.MAIN_LLM_TEMPERATURE),
    }
    if structured:
        payload.update(response_format={"type": "json_object"}, temperature=0)
    if tools:
        payload.update(tools=tools, tool_choice="auto")
        # DeepSeek tends to narrate silence in public. Ask the provider to end
        # generation before the marker. Only an actually empty reply is silence.
        if (urlsplit(base).hostname == "openrouter.ai" and payload["model"].startswith("deepseek/")
                and messages and messages[0]["role"] == "system" and isinstance(messages[0]["content"], str)):
            from core.llm.persona import load_prompt
            quiet = load_prompt("groups/quiet").replace("{stop}", QUIET_STOP)
            system = {**messages[0], "content": messages[0]["content"] + "\n\n" + quiet}
            payload.update(stop=[QUIET_STOP], messages=[system, *messages[1:]])
    effort = config.get("reasoning_effort")
    if effort:
        if "openrouter.ai" in base:
            payload["reasoning"] = {"effort": effort}
        else:
            payload["reasoning_effort"] = effort

    async def send(session):
        response = await session.post(base.rstrip("/") + "/chat/completions",
                                      headers={"Authorization": f"Bearer {key}"}, json=payload)
        response.raise_for_status()
        data = response.json()
        if isinstance(data.get("usage"), dict):
            usage(data["usage"])
        if len(data.get("choices", [])) != 1:
            raise CallDenied("invalid_response")
        choice = data["choices"][0]
        if choice.get("finish_reason") not in ("stop", "tool_calls"):
            raise CallDenied("incomplete")
        message = choice["message"]
        if (not isinstance(message, dict) or message.get("refusal") or
                ("content" not in message and not message.get("tool_calls"))):
            raise CallDenied("invalid_response")
        return message

    if client is not None:
        return await send(client)
    async with httpx.AsyncClient(timeout=30) as session:
        return await send(session)
