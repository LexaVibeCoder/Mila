"""ChatGPT plan transport. The OAuth token never reaches a configurable API host."""

import asyncio
import json
import time

import httpx
from openai.types.chat.chat_completion_message_tool_call import ChatCompletionMessageToolCall

from core.llm import chatgpt_auth as auth
from core.llm.chatgpt_auth import ChatGPTError

_LIMIT = "subscription_sharing_usage_limit_exceeded"
_TEMPORARY = {"subscription_sharing_usage_unavailable", "subscription_sharing_user_unavailable",
              "server_error", "rate_limit_exceeded"}
_DENIED = {"subscription_sharing_user_not_eligible", "subscription_sharing_route_not_supported",
           "chatpass_v2_scope_not_authorized", "chatpass_v2_invalid_authorization_context"}


def _failure(error: dict, status: int, headers) -> ChatGPTError:
    code = error.get("code") if isinstance(error, dict) else None
    reason = ""
    if code == _LIMIT:
        reason, status, message = "limit", 429, "Достигнут лимит ChatGPT. Проверьте лимиты приложения."
    elif code == "subscription_sharing_unsupported_capability":
        status, message = 400, "ChatGPT не поддерживает выбранную модель, формат или параметр."
    elif status == 401 or code == "subscription_sharing_invalid_user":
        status, message = 401, "Проверьте вход в ChatGPT и разрешение на использование подписки."
    elif status == 403 or code in _DENIED:
        status, message = 403, "OpenAI ограничил доступ. Проверьте аккаунт и разрешения."
    elif code in _TEMPORARY or status in (408, 429) or status >= 500:
        if status == 400:
            status = 429 if code == "rate_limit_exceeded" else 503
        reason, message = "unavailable", "OpenAI временно недоступен."
    else:
        message = f"Запрос к ChatGPT отклонён (HTTP {status})."
    try:
        retry_after = int(headers.get("retry-after", "0"))
    except ValueError:
        retry_after = 0
    return ChatGPTError(message, status, reason=reason, retry_after=retry_after,
                        request_id=headers.get("x-request-id"))


def _check(response: httpx.Response) -> None:
    if response.is_success:
        return
    try:
        body = response.json()
    except ValueError:
        body = {}
    error = body.get("error", body) if isinstance(body, dict) else {}
    raise _failure(error, response.status_code, response.headers)


async def models() -> list[dict]:
    """Discover the active account's visible models in OpenAI order."""
    key, token = await asyncio.to_thread(auth.access)
    async with httpx.AsyncClient(timeout=15) as client:
        response = await client.get(auth.RESOURCE + "/models", headers={"Authorization": f"Bearer {token}"})
        _check(response)
        rows = response.json()["models"]
    if auth.public_status()["active"] != key:
        raise ChatGPTError("Аккаунт изменился. Обновите список моделей.", 409)
    return [{"slug": row["slug"], "display_name": row.get("display_name") or row["slug"]}
            for row in rows if row.get("visibility") == "list" and row.get("slug")]


def _content(content):
    if isinstance(content, str):
        return content
    result = []
    for part in content or []:
        kind = part["type"]
        if kind == "text":
            result.append({"type": "input_text", "text": part["text"]})
        elif kind == "image_url":
            result.append({"type": "input_image", "image_url": part["image_url"]["url"]})
        elif kind == "file":
            result.append({"type": "input_file", "file_data": part["file"]["file_data"],
                           "filename": part["file"]["filename"]})
        else:
            # The existing media pipeline can retry with a description or frames.
            raise ChatGPTError("ChatGPT не поддерживает этот тип вложения.", 415)
    return result


def _payload(model, messages, tools, choice, effort, *, structured=False):
    items = [{"role": "developer" if msg["role"] == "system" else msg["role"],
              "content": _content(msg.get("content"))} for msg in messages]
    payload = {"model": model, "input": items, "store": False, "stream": True}
    if structured:
        payload["text"] = {"format": {"type": "json_object"}}
    # The legacy role default is "none", rejected by Sol and Astra.
    if effort and effort != "none":
        payload["reasoning"] = {"effort": effort}
    if tools and choice != "none":
        # Direct plan usage accepts function tools inside a namespace. Mila's
        # schemas contain optional arguments so do not implicitly enable strict.
        functions = [{"type": "function", "strict": False, **tool["function"]} for tool in tools]
        payload["tools"] = [{"type": "namespace", "name": "mila",
                             "description": "Инструменты Милы", "tools": functions}]
        payload["tool_choice"] = choice
    return payload


def _result(response, attempts):
    text, calls = [], []
    refused = False
    for item in response["output"]:
        if item["type"] == "function_call":
            if item.get("namespace") not in (None, "mila") or item.get("status") == "incomplete":
                raise ChatGPTError("Некорректный вызов инструмента ChatGPT.", 502)
            calls.append(ChatCompletionMessageToolCall(
                id=item["call_id"], type="function",
                function={"name": item["name"], "arguments": item["arguments"]},
            ))
        elif item["type"] == "message":
            for part in item["content"]:
                # Intermediate commentary is neither a public reply nor text
                # that should invalidate an otherwise standalone tool call.
                if part["type"] == "output_text" and item.get("phase") != "commentary":
                    text.append(part["text"])
                elif part["type"] == "refusal":
                    refused = True
                    text.append(part["refusal"])
    usage = response.get("usage") or {}
    return {
        **({"refusal": True} if refused else {}),
        "role": "assistant", "thoughts": "".join(text), "tool_calls": calls or None,
        "finish_reason": "tool_calls" if calls else "stop", "reasoning": "",
        "provider": {
            "source": "chatgpt", "attempts": attempts, "response_id": response.get("id"),
            "model": response.get("model"),
            "usage": {"prompt_tokens": usage.get("input_tokens"),
                      "completion_tokens": usage.get("output_tokens"),
                      "total_tokens": usage.get("total_tokens")} if usage else None,
        },
    }


async def _stream(response: httpx.Response) -> dict:
    if not response.is_success:
        await response.aread()
        _check(response)
    # Execute nothing from deltas. Even after partial text a stream may report
    # a usage limit, including after all arguments of a tool have arrived.
    parts = []
    async for line in response.aiter_lines():
        if line.startswith("data:"):
            parts.append(line[5:].lstrip())
        elif not line and parts:
            raw = "\n".join(parts)
            parts.clear()
            if raw == "[DONE]":
                break
            event = json.loads(raw)
            kind = event["type"]
            data = event.get("response") or {}
            if kind == "response.completed":
                return data
            if kind in ("response.failed", "error"):
                raise _failure(data.get("error") or event.get("error") or event, 400, response.headers)
            if kind == "response.incomplete":
                raise ChatGPTError("ChatGPT не завершил ответ.", 502)
    raise ChatGPTError("Поток ChatGPT прервался.", 502, reason="unavailable")


async def generate(model, messages, tools, choice, effort, timeout, *, structured=False):
    """Run one complete Responses request, honoring the shared cooldown."""
    started = time.monotonic()
    key = None
    try:
        key, token = await asyncio.to_thread(auth.access, inference=True)
        payload = _payload(model, messages, tools, choice, effort, structured=structured)
        async with httpx.AsyncClient(timeout=timeout) as client:
            async with client.stream("POST", auth.RESOURCE + "/responses", json=payload,
                                     headers={"Authorization": f"Bearer {token}",
                                              "Accept": "text/event-stream"}) as response:
                data = await _stream(response)
                return _result(data, [{"outcome": "ok", "request_id": response.headers.get("x-request-id"),
                                       "duration_ms": round((time.monotonic() - started) * 1000)}])
    except ChatGPTError as exc:
        error = exc
    except httpx.TransportError:
        error = ChatGPTError("Нет связи с OpenAI.", 503, reason="unavailable")
    except (OSError, KeyError, TypeError, ValueError, AttributeError):
        error = ChatGPTError("Не удалось прочитать данные ChatGPT.", 502)
    if key and error.reason in ("limit", "unavailable"):
        delay = error.retry_after if error.retry_after > 0 else (900 if error.reason == "limit" else 60)
        try:
            await asyncio.to_thread(auth.pause, key, error.reason, delay)
        except (OSError, ValueError):
            # Still honor explicit failover if the cooldown cannot be persisted.
            pass
    raise error
