"""Offline ChatGPT OAuth, request boundaries and failover tests."""

import asyncio
import base64
import hashlib
import json
import os
import time
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock
from urllib.parse import parse_qs, urlencode, urlsplit

import httpx
import pytest
from fastapi import FastAPI

from config import settings
from core.llm import chatgpt, chatgpt_auth as auth
from core.llm.client import LLMClient, LLMRequestError
from Mila_observatory.api import chatgpt as panel


@pytest.fixture(autouse=True)
def storage(monkeypatch, tmp_path):
    monkeypatch.setattr(settings, "SQLITE_PATH", str(tmp_path / "test.db"))


def token_data(**overrides):
    return {"access_token": "alpha-access", "refresh_token": "alpha-refresh",
            "id_token": "alpha-identity", "scope": auth.PLAN_SCOPE, "expires_in": 3600, **overrides}


def connected(**overrides):
    row = {"client_id": "alpha-client", "subject": "user-1"}
    auth._save_tokens(row, token_data())
    row.update(overrides)
    with auth._lock():
        auth._write({"host": "host-1", "active": "alpha", "accounts": {"alpha": row}})


def app():
    server = FastAPI()
    server.include_router(panel.router)
    server.include_router(panel.callback_router)
    return server


@pytest.mark.parametrize("remote", [False, True])
async def test_login_browser_and_remote_return(monkeypatch, remote):
    post = Mock(return_value=httpx.Response(200, json=token_data()))
    monkeypatch.setattr(httpx.Client, "post", post)
    identity = Mock(return_value={"sub": "user-1", "email": "user-1@example.invalid"})
    monkeypatch.setattr(auth, "identity_verifier", Mock())
    monkeypatch.setattr(auth, "_identity", identity)
    monkeypatch.setattr(panel, "is_auth_enabled", lambda: True)
    base = "https://panel.example.invalid" if remote else "http://127.0.0.1:8080"
    async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app()), base_url=base) as client:
        start = await client.post("/api/chatgpt/login", json={})
        parsed = urlsplit(start.json()["url"])
        assert parsed.netloc == "auth.openai.com"
        params = {k: v[0] for k, v in parse_qs(parsed.query).items()}
        assert params["client_id"] == auth.DYNAMIC
        assert params["agent_name_hint"] == "Mila"
        assert params["ext_agent_host_id"].startswith("urn:uuid:")
        assert params["redirect_uri"] == f"http://127.0.0.1:{settings.OBSERVATORY_PORT}/auth/callback"
        assert auth.PLAN_SCOPE in params["scope"].split()
        wrong = await client.get("/auth/callback?state=wrong&code=test")
        assert wrong.status_code == 400
        assert (await client.get("/api/chatgpt")).json()["pending"]
        post.assert_not_called()
        callback = params["redirect_uri"] + "?" + urlencode({
            "state": params["state"], "code": "once", "client_id": "alpha-client",
        })
        if remote:
            result = await client.post("/api/chatgpt/complete", json={"url": callback})
        else:
            result = await client.get(callback)
        assert result.status_code == 200 and "once" not in result.text
        assert (await client.get(callback)).status_code == 400
        post.assert_called_once()
        data = post.call_args.kwargs["data"]
        challenge = hashlib.sha256(data["code_verifier"].encode()).digest()
        assert base64.urlsafe_b64encode(challenge).rstrip(b"=").decode() == params["code_challenge"]
        assert data["client_id"] == "alpha-client" and data["redirect_uri"] == params["redirect_uri"]
        assert identity.call_args.args[1:] == ("alpha-identity", "alpha-client", params["nonce"])
        public = await client.get("/api/chatgpt")
        assert not any(token in public.text for token in ("alpha-access", "alpha-refresh", "alpha-identity"))
        assert public.json()["accounts"][0]["enabled"]
        assert not public.json()["pending"]
        key = public.json()["active"]
        assert auth.access() == (key, "alpha-access")
        if os.name == "posix":
            assert auth._path().stat().st_mode & 0o777 == 0o600
        second = (await client.post("/api/chatgpt/login", json={"account": key})).json()
        again = parse_qs(urlsplit(second["url"]).query)
        assert again["client_id"] == ["alpha-client"] and "agent_name_hint" not in again
        assert again["ext_agent_host_id"] == [params["ext_agent_host_id"]]
        assert again["nonce"] != [params["nonce"]]
        assert "alpha-identity" not in second["url"]


async def test_reject_insecure_remote_or_cross_site_login():
    async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app()), base_url="http://panel.invalid") as client:
        assert (await client.post("/api/chatgpt/login", json={})).status_code == 403
        assert (await client.post("http://127.0.0.1/api/chatgpt/logout",
                                 headers={"sec-fetch-site": "cross-site"}, json={})).status_code == 403


def test_reauth_does_not_replace_another_identity_or_grant_missing_scope(monkeypatch):
    connected()
    login = auth.Login("http://127.0.0.1:8080/auth/callback", "alpha")
    login.start()
    monkeypatch.setattr(auth, "_exchange", lambda *a, **k: token_data(access_token="beta", scope="openid"))
    monkeypatch.setattr(auth, "_identity", lambda *a: {"sub": "user-2"})
    with pytest.raises(auth.ChatGPTError):
        login.complete({"state": login.state, "code": "once"})
    assert auth.access()[1] == "alpha-access"
    monkeypatch.setattr(auth, "_identity", lambda *a: {"sub": "user-1"})
    login.complete({"state": login.state, "code": "twice"})
    assert not auth.public_status()["accounts"][0]["enabled"]
    with pytest.raises(auth.ChatGPTError) as error:
        auth.access()
    assert error.value.status == 403


async def test_serial_refresh_and_logout(monkeypatch):
    connected(expires_at=0)
    post = Mock(return_value=httpx.Response(200, json=token_data(
        access_token="beta-access", refresh_token="beta-refresh")))
    monkeypatch.setattr(httpx.Client, "post", post)
    tokens = await asyncio.gather(*(asyncio.to_thread(auth.access) for _ in range(3)))
    assert tokens == [("alpha", "beta-access")] * 3
    post.assert_called_once()
    assert post.call_args.kwargs["data"]["refresh_token"] == "alpha-refresh"
    assert "scope" not in post.call_args.kwargs["data"]
    monkeypatch.setattr(httpx.Client, "get", lambda *a: httpx.Response(
        200, json={"revocation_endpoint": auth.ISSUER + "/revoke"}, request=httpx.Request("GET", auth.ISSUER)))
    assert auth.account_action("alpha", "logout")
    assert post.call_args.kwargs["data"]["token"] == "beta-refresh"
    assert "beta-" not in auth._path().read_text()
    with pytest.raises(auth.ChatGPTError):
        auth.access()


def test_invalid_refresh_clears_only_session_and_preserves_registration(monkeypatch):
    connected(expires_at=0)
    monkeypatch.setattr(httpx.Client, "post", lambda *a, **kw: httpx.Response(
        400, json={"error": "invalid_grant"}))
    with pytest.raises(auth.ChatGPTError) as error:
        auth.access()
    assert error.value.status == 401
    assert auth._read()["accounts"]["alpha"] == {"client_id": "alpha-client", "subject": "user-1"}


def stream(*events):
    return httpx.Response(200, headers={"x-request-id": "req-1"},
                          text="".join("data: " + json.dumps(event) + "\n\n" for event in events))


def transport(monkeypatch, handler):
    original = httpx.AsyncClient
    monkeypatch.setattr(chatgpt.httpx, "AsyncClient",
                        lambda **opts: original(transport=httpx.MockTransport(handler), **opts))


async def test_catalog_and_namespace_tools(monkeypatch):
    connected()

    def handler(request):
        assert request.url.host == "api.openai.com"
        assert request.headers["authorization"] == "Bearer alpha-access"
        if request.url.path == "/v1/models":
            return httpx.Response(200, json={"models": [
                {"slug": "hidden", "visibility": "hide"},
                {"slug": "alpha", "display_name": "Alpha", "visibility": "list"},
            ]})
        assert request.url.path == "/v1/responses"
        body = json.loads(request.content)
        assert body["stream"] is True and body["store"] is False
        assert not {"temperature", "max_output_tokens", "top_p", "extra", "max_tokens"} & body.keys()
        assert body["input"][0] == {"role": "developer", "content": "alpha"}
        assert body["input"][1]["content"][0]["type"] == "input_image"
        assert body["tools"][0]["type"] == "namespace"
        assert body["tools"][0]["tools"][0]["name"] == "action"
        assert body["tool_choice"] == "required" and body["reasoning"] == {"effort": "low"}
        return stream({"type": "response.completed", "response": {
            "id": "result-1", "output": [
                {"type": "message", "phase": "commentary", "content": [{"type": "output_text", "text": "working"}]},
                {"type": "message", "phase": "final_answer", "content": [{"type": "output_text", "text": "beta"}]},
                {"type": "function_call", "name": "action", "namespace": "mila",
                 "call_id": "call-1", "arguments": "{}"}],
            "usage": {"input_tokens": 2, "output_tokens": 1, "total_tokens": 3},
        }})

    client = LLMClient(model="alpha", provider="chatgpt", reasoning_effort="low",
                       extra_body={"extra": True}, top_p=0.8)
    transport(monkeypatch, handler)
    assert await chatgpt.models() == [{"slug": "alpha", "display_name": "Alpha"}]
    async with client.client:
        result = await client.generate(
            [{"role": "user", "content": [{"type": "image_url", "image_url": {"url": "data:image/jpeg;base64,QQ=="}}]}],
            tools=[{"type": "function", "function": {"name": "action", "parameters": {}}}],
            tool_choice="required", system_prompt="alpha")
    assert result["thoughts"] == "beta"
    assert result["tool_calls"][0].function.name == "action"
    assert result["provider"]["usage"]["prompt_tokens"] == 2


@pytest.mark.parametrize("mode", ["limit", "network", "outage", "denied", "invalid", "no-backup"])
async def test_failover_and_recovery(monkeypatch, mode):
    from Mila_observatory.runtime import runtime_config

    connected()
    client = LLMClient(model="alpha", provider="chatgpt", fallback_id="" if mode == "no-backup" else "backup")
    monkeypatch.setattr(runtime_config, "get", lambda *args: [
        {"id": "backup", "api_base": "https://backup.invalid/v1", "model": "beta"}])
    original_init = LLMClient.__init__
    requests = []
    backup = AsyncMock(return_value=SimpleNamespace(choices=[SimpleNamespace(
        message=SimpleNamespace(role="assistant", content="ok"), finish_reason="stop")]))

    def make_backup(self, *args, **kwargs):
        assert kwargs["api_key"] == "not-required"
        original_init(self, *args, **kwargs)
        self.client.chat.completions.create = backup

    def handler(request):
        requests.append(request)
        if len(requests) > 1:
            return stream({"type": "response.completed", "response": {"output": []}})
        if mode == "network":
            raise httpx.ConnectError("unavailable")
        if mode in ("outage", "denied", "invalid"):
            return httpx.Response({"outage": 503, "denied": 403, "invalid": 400}[mode],
                                  json={"detail": "private-detail"})
        return stream({"type": "response.output_text.delta", "delta": "partial"},
                      {"type": "response.failed", "response": {"error": {
                          "code": "subscription_sharing_usage_limit_exceeded"}}})

    monkeypatch.setattr(LLMClient, "__init__", make_backup)
    transport(monkeypatch, handler)
    messages = [{"role": "user", "content": "alpha"}]
    async with client.client:
        if mode in ("denied", "invalid", "no-backup"):
            with pytest.raises(LLMRequestError) as exc:
                await client.generate(messages)
            assert "private-detail" not in str(exc.value)
            backup.assert_not_called()
            return
        for _ in range(2):
            result = await client.generate(messages)
            assert result["thoughts"] == "ok" and result["provider"]["fallback_model"] == "beta"
        assert len(requests) == 1 and backup.await_count == 2
        assert backup.call_args.kwargs["messages"] == messages
        assert client.model == "alpha"
        auth.account_action("alpha", "resume")
        result = await client.generate(messages)
        assert result["provider"]["source"] == "chatgpt"
        assert len(requests) == 2 and backup.await_count == 2


async def test_incomplete_stream_never_executes_partial_tools():
    response = stream({"type": "response.output_item.done", "item": {"type": "function_call"}})
    with pytest.raises(auth.ChatGPTError):
        await chatgpt._stream(response)


def test_jwt_signature_and_claims():
    jwt = pytest.importorskip("jwt")
    rsa = pytest.importorskip("cryptography.hazmat.primitives.asymmetric.rsa")
    key = rsa.generate_private_key(public_exponent=65537, key_size=2048)
    public = json.loads(jwt.algorithms.RSAAlgorithm.to_jwk(key.public_key()))
    client = Mock()
    client.get.return_value.json.return_value = {"keys": [{**public, "kid": "key-1"}]}
    now = int(time.time())
    claims = {"iss": auth.ISSUER, "sub": "user-1", "aud": "client-1", "iat": now,
              "exp": now + 60, "nonce": "nonce-1"}
    token = jwt.encode(claims, key, algorithm="RS256", headers={"kid": "key-1"})
    assert auth._identity(client, token, "client-1", "nonce-1")["sub"] == "user-1"
    for value, audience, nonce in ((token, "client-2", "nonce-1"), (token, "client-1", "nonce-2"),
                                   (token[:-10] + "A" * 10, "client-1", "nonce-1")):
        with pytest.raises(auth.ChatGPTError):
            auth._identity(client, value, audience, nonce)


async def test_no_jwt_dependency_stops_before_authorization(monkeypatch):
    import sys

    monkeypatch.setitem(sys.modules, "jwt", None)
    async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app()), base_url="http://localhost") as client:
        response = await client.post("/api/chatgpt/login", json={})
        assert response.status_code == 500 and "requirements.txt" in response.text
        assert not auth._path().exists()


def test_default_effort_is_omitted_and_native_audio_is_rejected():
    assert "reasoning" not in chatgpt._payload("alpha", [], [], "auto", "none")
    with pytest.raises(auth.ChatGPTError) as error:
        chatgpt._payload("alpha", [{"role": "user", "content": [{"type": "input_audio"}]}],
                         [], "auto", "none")
    assert error.value.status == 415


async def test_role_settings_survive_reload_and_are_independent(tmp_path, monkeypatch):
    from Mila_observatory import llm_manager, runtime
    from Mila_observatory.api import model
    from core.sleep.processes import _create_night_llm, _create_verifier_llm

    monkeypatch.setattr(runtime, "RUNTIME_CONFIG_PATH", str(tmp_path / "test-runtime.json"))
    monkeypatch.setattr(runtime.RuntimeConfig, "_instance", None)
    monkeypatch.setattr(llm_manager.LLMManager, "_instance", None)
    config = runtime.RuntimeConfig()
    for module in (runtime, llm_manager, model):
        monkeypatch.setattr(module, "runtime_config", config)
    manager = llm_manager.LLMManager()
    monkeypatch.setattr(model, "llm_manager", manager)
    server = FastAPI()
    server.include_router(model.router)
    async with httpx.AsyncClient(transport=httpx.ASGITransport(app=server), base_url="http://localhost") as client:
        saved = await client.post("/api/model/saved", json={"model": "backup", "api_base": "http://example.invalid/v1"})
        backup = saved.json()["saved_models"][0]["id"]
        main = {"model": "alpha", "provider": "chatgpt", "fallback_id": backup}
        night = {"model": "beta", "provider": "chatgpt"}
        assert (await client.put("/api/model/main", json=main)).status_code == 200
        assert (await client.put("/api/model/night", json=night)).status_code == 200
        assert (await client.post("/api/model/media", json={**main, "kinds": ["audio"]})).status_code == 422
        result = await client.post("/api/model/media", json={**main, "kinds": ["photo"]})
        assert result.status_code == 200
        assert "provider" not in result.json()["decision"]
        config.reload()
        analyzer = config.get_media_analyzers()[0]
        assert analyzer.provider == "chatgpt" and analyzer.fallback_id == backup
        assert manager.get_main_client().fallback_id == backup
        for factory in (_create_night_llm, _create_verifier_llm):
            night_client = factory()
            async with night_client.client:
                assert (night_client.provider, night_client.model, night_client.fallback_id) == ("chatgpt", "beta", "")
        result = await client.put("/api/model/main", json={"provider": "api", "fallback_id": "", "model": "gamma"})
        assert result.json()["night"]["provider"] == "chatgpt"
        assert manager.get_main_client().provider == "api"
        assert manager.get_main_client().fallback_id == ""


def test_cooldown_expires_without_extending_it_on_every_request(monkeypatch):
    connected()
    clock = Mock(return_value=time.time())
    monkeypatch.setattr(auth, "time", SimpleNamespace(time=clock))
    auth.pause("alpha", "limit", 120)
    clock.return_value += 119
    with pytest.raises(auth.ChatGPTError) as error:
        auth.access(inference=True)
    assert error.value.reason == "limit"
    assert auth.access() == ("alpha", "alpha-access")
    clock.return_value += 2
    assert auth.access(inference=True) == ("alpha", "alpha-access")
    assert auth.public_status()["accounts"][0]["reason"] == ""


async def test_internal_activity_wire_is_developer_not_user(monkeypatch):
    from core.action_journal import activity_block,activity_content
    connected()
    seen=[]
    def handler(request):
        assert request.url.path=='/v1/responses'
        body=json.loads(request.content)
        seen.append(body)
        first=body['input'][0]
        assert first['role']=='developer'
        assert first['content'].count('<self_activity>')==1
        assert 'Я открыла группу. Алиас: "alpha".' in activity_content(first['content'])
        assert all('self_activity' not in str(item.get('content')) for item in body['input'][1:])
        return stream({'type':'response.completed','response':{'id':'result-1','output':[{'type':'message','phase':'final_answer','content':[{'type':'output_text','text':'ok'}]}], 'usage':{'input_tokens':2,'output_tokens':1,'total_tokens':3}}})
    transport(monkeypatch,handler)
    client=LLMClient(model='alpha',provider='chatgpt')
    system='base\n'+activity_block('[29.12 20:05] Я открыла группу. Алиас: "alpha".')
    async with client.client:
        await client.generate([{'role':'user','content':'live'}],system_prompt=system)
        await client.generate([{'role':'system','content':system},{'role':'user','content':'live'}])
    assert len(seen)==2
