"""One isolated model request, without shared conversation state or a fallback."""
from __future__ import annotations

from urllib.parse import urlsplit

import httpx

from config import normalize_api_base, settings
from core.groups import audit
from core.groups.budget import CallDenied
from core.llm.client import _reasoning_kwargs

QUIET_STOP = "<|no_reply|>"


async def _plan(config, messages, tools, usage, *, structured):
    """Use only the authorized account, without the private pipeline's API fallback."""
    from core.llm import chatgpt

    model = config.get("model") or settings.MAIN_LLM_MODEL
    effort = config.get("reasoning_effort")
    if not structured:
        audit.request(messages, tools, model=model, reasoning_effort=None if effort == "none" else effort)
    result = await chatgpt.generate(model, messages, tools, "auto", effort, timeout=30, structured=structured)
    usage(result["provider"].get("usage") or {})
    if result.get("refusal"):
        raise CallDenied("invalid_response")
    if result["finish_reason"] not in ("stop", "tool_calls"):
        raise CallDenied("incomplete")
    # single_action validates plain dictionaries, not the SDK's tool objects.
    return {"content": result["thoughts"],
            "tool_calls": [call.model_dump() for call in result.get("tool_calls") or []]}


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
    if not night and analyzer is None and config.get("provider") == "chatgpt":
        return await _plan(config, messages, tools, usage, structured=structured)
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
    options = _reasoning_kwargs(base, config.get("reasoning_effort"), None, model=payload["model"])
    payload.update(options.pop("extra_body", {}))
    payload.update(options)
    effort = payload.get("reasoning", {}).get("effort", payload.get("reasoning_effort"))

    if not night and analyzer is None and not structured:
        audit.request(payload["messages"], tools, model=payload["model"], max_tokens=payload["max_tokens"],
                      temperature=payload["temperature"], reasoning_effort=effort)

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
