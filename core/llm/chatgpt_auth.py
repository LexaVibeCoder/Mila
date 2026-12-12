"""Sign in with ChatGPT. Call the blocking storage and OAuth functions in a worker."""

import base64
import hashlib
import json
import os
import secrets
import tempfile
import time
import uuid
from dataclasses import dataclass, field
from pathlib import Path
from urllib.parse import urlencode

import httpx
from filelock import FileLock

from config import settings

ISSUER = "https://auth.openai.com"
RESOURCE = "https://api.openai.com/v1"
PLAN_SCOPE = "chatgpt.tokens.use.direct"
DYNAMIC = "dynamic_agent_client"
TOKEN_URL = ISSUER + "/api/accounts/oauth/token"
INVALID_REFRESH = {
    "invalid_grant", "invalid_refresh_token", "token_expired", "refresh_token_expired",
    "refresh_token_invalidated", "refresh_token_reused",
}


class ChatGPTError(Exception):
    """Only locally defined messages can reach the panel, diagnostics and bot logs."""

    def __init__(self, message: str, status: int = 400, *, reason: str = "",
                 retry_after: int = 0, request_id: str | None = None):
        super().__init__(message)
        self.status = status
        self.reason = reason
        self.retry_after = retry_after
        self.request_id = request_id


def _path() -> Path:
    return Path(settings.SQLITE_PATH).parent / "chatgpt" / "accounts.json"


def _lock() -> FileLock:
    path = _path()
    path.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
    return FileLock(str(path) + ".lock", timeout=30)


def _read() -> dict:
    try:
        return json.loads(_path().read_text(encoding="utf-8"))
    except FileNotFoundError:
        return {"accounts": {}, "active": ""}


def _write(data: dict) -> None:
    path = _path()
    with tempfile.NamedTemporaryFile(dir=path.parent, mode="w", encoding="utf-8", delete=False) as out:
        try:
            # NamedTemporaryFile creates a private file (0600 on POSIX).
            json.dump(data, out)
            out.flush()
            os.fsync(out.fileno())
            out.close()
            os.replace(out.name, path)
        finally:
            Path(out.name).unlink(missing_ok=True)


def public_status() -> dict:
    """Return display fields only. Atomic replacement allows a lock-free snapshot."""
    data = _read()
    accounts = []
    for key, row in data["accounts"].items():
        connected = bool(row.get("access_token"))
        accounts.append({
            "id": key, "email": row.get("email", ""), "connected": connected,
            "enabled": connected and PLAN_SCOPE in row.get("scopes", []),
            "reason": row.get("reason", "") if row.get("retry_at", 0) > time.time() else "",
            "retry_at": row.get("retry_at", 0),
        })
    return {"accounts": accounts, "active": data["active"]}


def _account(data: dict, key: str) -> dict:
    if key not in data["accounts"]:
        raise ChatGPTError("Сначала войдите через ChatGPT.", 401)
    return data["accounts"][key]


@dataclass
class Login:
    """One short-lived authorization attempt, held only by Observatory."""
    redirect_uri: str
    account: str = ""
    client_id: str = DYNAMIC
    state: str = field(default_factory=lambda: secrets.token_urlsafe(32), repr=False)
    nonce: str = field(default_factory=lambda: secrets.token_urlsafe(32), repr=False)
    verifier: str = field(default_factory=lambda: secrets.token_urlsafe(64), repr=False)
    expires: float = field(default_factory=lambda: time.monotonic() + 600)

    def start(self) -> str:
        """Register a new installation or reuse a previous account registration."""
        with _lock():
            data = _read()
            if "host" not in data:
                data["host"] = uuid.uuid4().urn
                _write(data)
            challenge = hashlib.sha256(self.verifier.encode("ascii")).digest()
            params = {
                "ext_agent_host_id": data["host"], "response_type": "code",
                "scope": f"openid profile email offline_access resource.invoke {PLAN_SCOPE}",
                "redirect_uri": self.redirect_uri, "resource": RESOURCE,
                "state": self.state, "nonce": self.nonce, "code_challenge_method": "S256",
                "code_challenge": base64.urlsafe_b64encode(challenge).rstrip(b"=").decode(),
            }
            if self.account:
                row = _account(data, self.account)
                self.client_id = row["client_id"]
                # Let OpenAI show its account selector. No ID token in frontend data.
                if row.get("access_token") and PLAN_SCOPE not in row["scopes"]:
                    params["prompt"] = "consent"
            else:
                params["agent_name_hint"] = "Mila"
            params["client_id"] = self.client_id
            return ISSUER + "/api/accounts/authorize?" + urlencode(params)

    def complete(self, params: dict) -> None:
        """Persist the issued registration before exchanging the single-use code."""
        if self.expires <= time.monotonic() or not secrets.compare_digest(
            self.state.encode(), params.get("state", "").encode()
        ):
            raise ChatGPTError("Ссылка устарела или относится к другой попытке входа.")
        if params.get("error") or not params.get("code"):
            raise ChatGPTError("Вход в ChatGPT отменён или не завершён.")
        issued = params.get("client_id", self.client_id)
        if not issued or issued == DYNAMIC or (self.account and issued != self.client_id):
            raise ChatGPTError("OpenAI не подтвердил регистрацию приложения.")
        with _lock(), httpx.Client(timeout=12) as client:
            data = _read()
            key = self.account or uuid.uuid4().hex
            if not self.account:
                if any(row["client_id"] == issued for row in data["accounts"].values()):
                    raise ChatGPTError("Эта регистрация уже есть. Выберите её для повторного входа.")
                data["accounts"][key] = {"client_id": issued}
                _write(data)
            row = _account(data, key)
            tokens = _exchange(client, issued, grant_type="authorization_code",
                               code=params["code"], code_verifier=self.verifier,
                               redirect_uri=self.redirect_uri)
            claims = _identity(client, tokens.get("id_token"), issued, self.nonce)
            if row.get("subject", claims["sub"]) != claims["sub"]:
                raise ChatGPTError("Выбран другой аккаунт. Добавьте его отдельно.")
            # A fresh grant cannot inherit the previous session's consent.
            _clear(row)
            row.update(subject=claims["sub"], email=claims.get("email", ""))
            _save_tokens(row, tokens)
            data["active"] = key
            _write(data)


def identity_verifier():
    """Load JWT support before requesting a grant, without blocking legacy installations."""
    try:
        import jwt
        from jwt.algorithms import RSAAlgorithm
    except ImportError:
        raise ChatGPTError("Для входа обновите зависимости из requirements.txt.", 500) from None
    return jwt, RSAAlgorithm


def _identity(client, token, client_id, nonce) -> dict:
    jwt, rsa = identity_verifier()
    keys = client.get(ISSUER + "/.well-known/jwks.json")
    keys.raise_for_status()
    try:
        header = jwt.get_unverified_header(token)
        kid = header["kid"]
        key = next(k for k in keys.json()["keys"] if k.get("kid") == kid
                   and k.get("kty") == "RSA" and k.get("use", "sig") == "sig"
                   and k.get("alg", "RS256") == "RS256")
        identity = jwt.decode(token, rsa.from_jwk(key), algorithms=["RS256"],
                              audience=client_id, issuer=ISSUER, leeway=5,
                              options={"require": ["iss", "aud", "sub", "exp", "iat", "nonce"]})
        if (not isinstance(identity["sub"], str) or not identity["sub"]
                or not secrets.compare_digest(identity["nonce"], nonce)
                or identity.get("azp", client_id) != client_id):
            raise ValueError
        return identity
    except (jwt.PyJWTError, ValueError, TypeError, KeyError, StopIteration):
        raise ChatGPTError("Не удалось проверить личность аккаунта ChatGPT.", 401) from None


def _exchange(client, client_id: str, **fields) -> dict:
    response = client.post(TOKEN_URL, data={"client_id": client_id, "resource": RESOURCE, **fields})
    if response.status_code >= 500 or response.status_code == 429:
        raise ChatGPTError("Авторизация OpenAI временно недоступна.", response.status_code,
                           reason="unavailable")
    body = response.json()
    if not response.is_success:
        error = body.get("error")
        code = error.get("code") if isinstance(error, dict) else error
        if code in INVALID_REFRESH:
            raise ChatGPTError("Требуется повторный вход через ChatGPT.", 401, reason="expired")
        raise ChatGPTError("OpenAI отклонил авторизацию. Проверьте подключение.", 401)
    return body


def _save_tokens(row: dict, tokens: dict) -> None:
    if not tokens.get("access_token") or not tokens.get("expires_in"):
        raise ChatGPTError("OpenAI вернул неполные данные авторизации.", 401)
    row.update(access_token=tokens["access_token"], refresh_token=tokens.get("refresh_token"),
               expires_at=time.time() + int(tokens["expires_in"]),
               scopes=tokens["scope"].split() if "scope" in tokens else row.get("scopes", []))


def _clear(row: dict) -> None:
    for name in ("access_token", "refresh_token", "expires_at", "scopes", "reason", "retry_at"):
        row.pop(name, None)


def access(*, inference: bool = False) -> tuple[str, str]:
    """Serialize refresh-token rotation across the bot and Observatory processes."""
    with _lock():
        data = _read()
        key = data["active"]
        row = _account(data, key)
        if not row.get("access_token"):
            raise ChatGPTError("Войдите в ChatGPT повторно.", 401)
        if PLAN_SCOPE not in row["scopes"]:
            raise ChatGPTError("Разрешите Миле использовать подписку ChatGPT.", 403)
        if inference and row.get("retry_at", 0) > time.time():
            limited = row["reason"] == "limit"
            raise ChatGPTError("Достигнут лимит ChatGPT." if limited else "OpenAI временно недоступен.",
                               429 if limited else 503, reason=row["reason"])
        if row["expires_at"] <= time.time() + 60:
            try:
                if not row.get("refresh_token"):
                    raise ChatGPTError("Войдите в ChatGPT повторно.", 401, reason="expired")
                with httpx.Client(timeout=12) as client:
                    tokens = _exchange(client, row["client_id"], grant_type="refresh_token",
                                       refresh_token=row["refresh_token"])
                _save_tokens(row, tokens)
                _write(data)
            except httpx.TransportError:
                row.update(reason="unavailable", retry_at=time.time() + 60)
                _write(data)
                raise ChatGPTError("Нет связи с OpenAI.", 503, reason="unavailable") from None
            except ChatGPTError as exc:
                if exc.reason == "expired":
                    _clear(row)
                    _write(data)
                elif exc.reason == "unavailable":
                    row.update(reason="unavailable", retry_at=time.time() + 60)
                    _write(data)
                raise
            if PLAN_SCOPE not in row["scopes"]:
                raise ChatGPTError("Разрешите Миле использовать подписку ChatGPT.", 403)
        return key, row["access_token"]


def pause(key: str, reason: str, delay: int) -> None:
    """Share a retry deadline, never a guess at the plan's actual reset time."""
    with _lock():
        data = _read()
        row = _account(data, key)
        if row.get("access_token") and row.get("retry_at", 0) < time.time() + delay:
            row.update(retry_at=time.time() + delay, reason=reason)
            _write(data)


def account_action(key: str, action: str) -> bool:
    """Select, resume or disconnect one registration. Return revocation confirmation."""
    with _lock():
        data = _read()
        row = _account(data, key)
        confirmed = True
        if action == "logout":
            if row.get("refresh_token"):
                confirmed = _revoke(row)
            _clear(row)
        elif action == "select":
            if not row.get("access_token"):
                raise ChatGPTError("Сначала войдите в этот аккаунт.", 401)
            data["active"] = key
        elif action == "resume":
            row.pop("retry_at", None)
            row.pop("reason", None)
        else:
            raise ChatGPTError("Неизвестное действие.")
        _write(data)
        return confirmed


def _revoke(row: dict) -> bool:
    with httpx.Client(timeout=5) as client:
        for attempt in range(2):
            try:
                discovery = client.get(ISSUER + "/.well-known/openid-configuration")
                discovery.raise_for_status()
                endpoint = discovery.json()["revocation_endpoint"]
                if not isinstance(endpoint, str) or not endpoint.startswith(ISSUER + "/"):
                    return False
                reply = client.post(endpoint, data={"client_id": row["client_id"],
                                    "token": row["refresh_token"], "token_type_hint": "refresh_token"})
                if reply.status_code < 500:
                    return reply.status_code == 200
            except (httpx.HTTPError, KeyError, TypeError, ValueError):
                pass
            if not attempt:
                time.sleep(0.5)
    return False
