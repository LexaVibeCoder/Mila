"""Observatory controls for local and self-hosted Sign in with ChatGPT."""

import asyncio
import secrets
import time
from urllib.parse import parse_qs

import httpx
from fastapi import APIRouter, Depends, HTTPException, Request, Response
from fastapi.responses import HTMLResponse
from pydantic import BaseModel

from config import settings
from core.llm import chatgpt, chatgpt_auth as auth
from Mila_observatory.auth import is_auth_enabled


def _secure_panel(request: Request, response: Response) -> None:
    response.headers["Cache-Control"] = "no-store"
    local = request.url.hostname in ("localhost", "127.0.0.1", "::1")
    if not local and (request.url.scheme != "https" or not is_auth_enabled()):
        raise HTTPException(403, "Для удалённого входа откройте панель по HTTPS с паролем или через SSH.")
    if request.headers.get("sec-fetch-site", "same-origin") != "same-origin":
        raise HTTPException(403, "Откройте настройки в самой Обсерватории.")
    if request.method == "POST" and request.headers.get("content-type", "").split(";")[0] != "application/json":
        raise HTTPException(415, "Ожидается JSON.")


router = APIRouter(prefix="/api/chatgpt", tags=["chatgpt"], dependencies=[Depends(_secure_panel)])
callback_router = APIRouter()


class Account(BaseModel):
    account: str = ""


class Callback(BaseModel):
    url: str


async def _run(operation, *args):
    try:
        return await asyncio.to_thread(operation, *args)
    except auth.ChatGPTError as exc:
        raise HTTPException(exc.status, str(exc)) from None
    except (httpx.HTTPError, OSError, ValueError, TypeError, KeyError, AttributeError):
        raise HTTPException(502, "Не удалось выполнить операцию с ChatGPT.") from None


def _pending(request: Request):
    state = request.app.state
    login = getattr(state, "chatgpt_login", None)
    if login and login.expires <= time.monotonic():
        state.chatgpt_login = None
        state.chatgpt_error = "Время входа истекло. Начните заново."
        return None
    return login


@router.get("")
async def status(request: Request):
    """Report sign-in progress without exposing OAuth data."""
    data = await _run(auth.public_status)
    return {**data, "pending": bool(_pending(request) or getattr(request.app.state, "exchanging", False)),
            "error": getattr(request.app.state, "chatgpt_error", "")}


@router.post("/login")
async def start_login(request: Request, body: Account):
    """Use the existing published port, including in Docker."""
    state = request.app.state
    if getattr(state, "exchanging", False):
        raise HTTPException(409, "Вход уже завершается.")
    await _run(auth.identity_verifier)
    login = auth.Login(f"http://127.0.0.1:{settings.OBSERVATORY_PORT}/auth/callback", body.account)
    url = await _run(login.start)
    state.chatgpt_login = login
    state.chatgpt_error = ""
    return {"url": url}


async def _finish(request: Request, query: str):
    params = parse_qs(query, keep_blank_values=True, max_num_fields=20)
    login = _pending(request)
    if (not login or any(len(values) != 1 for values in params.values())
            or not secrets.compare_digest(login.state.encode(), params.get("state", [""])[0].encode())):
        raise HTTPException(400, "Ссылка не соответствует текущей попытке входа.")
    state = request.app.state
    state.chatgpt_login = None
    state.exchanging = True
    try:
        await _run(login.complete, {key: values[0] for key, values in params.items()})
    except HTTPException as exc:
        state.chatgpt_error = exc.detail
        raise
    finally:
        state.exchanging = False


@callback_router.get("/auth/callback", include_in_schema=False)
async def local_callback(request: Request):
    """Loopback return from OpenAI. State and PKCE authenticate this single-use callback."""
    query = request.scope.pop("query_string", b"")
    # Uvicorn constructs the access log entry at response start.
    request.scope["query_string"] = b""
    headers = {"Cache-Control": "no-store", "Referrer-Policy": "no-referrer",
               "Content-Security-Policy": "default-src 'none'; frame-ancestors 'none'"}
    try:
        if request.url.hostname != "127.0.0.1":
            raise HTTPException(400)
        await _finish(request, query.decode("ascii"))
        text = "Вход завершён. Закройте вкладку и вернитесь в Обсерваторию."
        status_code = 200
    except (HTTPException, ValueError):
        text = "Не удалось завершить вход. Вернитесь в Обсерваторию и повторите попытку."
        status_code = 400
    return HTMLResponse(f'<!DOCTYPE html><html lang="ru"><meta charset="utf-8"><title>Mila</title>'
                        f'<h1>Мила · ChatGPT</h1><p>{text}</p></html>', status_code, headers)


@router.post("/complete")
async def remote_callback(request: Request, body: Callback):
    """Accept the loopback return URL over the protected panel when the browser is remote."""
    login = _pending(request)
    url, _, query = body.url.strip().partition("?")
    if not login or url != login.redirect_uri or not query:
        raise HTTPException(400, "Вставьте адрес возврата целиком, начиная с http://127.0.0.1.")
    try:
        await _finish(request, query)
    except ValueError:
        raise HTTPException(400, "Не удалось разобрать адрес возврата.") from None
    return await status(request)


@router.get("/models")
async def get_models():
    """Fetch models for the selected ChatGPT account."""
    try:
        return await chatgpt.models()
    except auth.ChatGPTError as exc:
        raise HTTPException(exc.status, str(exc)) from None
    except (httpx.HTTPError, OSError, ValueError, KeyError, TypeError, AttributeError):
        raise HTTPException(502, "Не удалось получить модели ChatGPT.") from None


@router.post("/{action}")
async def change_account(request: Request, action: str, body: Account):
    """Manage a registration or explicitly retry after an outage."""
    state = request.app.state
    if getattr(state, "exchanging", False):
        raise HTTPException(409, "Вход уже завершается.")
    state.chatgpt_login = None
    state.chatgpt_error = ""
    if action != "cancel":
        if not await _run(auth.account_action, body.account, action):
            state.chatgpt_error = "Локальный выход выполнен. Проверьте отключение в настройках ChatGPT."
    return await status(request)
