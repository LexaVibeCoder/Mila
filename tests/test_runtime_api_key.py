"""API keys must come from .env only, never from runtime config."""

import inspect
import json

import Mila_observatory.runtime as runtime_module
from config import get_night_llm_api_key, settings


def _fresh_runtime(monkeypatch, tmp_path, saved):
    """Create an isolated RuntimeConfig singleton backed by tmp_path."""
    path = tmp_path / "runtime_config.json"
    path.write_text(json.dumps(saved), encoding="utf-8")
    monkeypatch.setattr(runtime_module, "RUNTIME_CONFIG_PATH", str(path))
    monkeypatch.setattr(runtime_module.RuntimeConfig, "_instance", None)
    return runtime_module.RuntimeConfig(), path


def test_legacy_api_keys_are_not_read(monkeypatch, tmp_path):
    cfg, _ = _fresh_runtime(
        monkeypatch,
        tmp_path,
        {
            "llm": {"api_key": "legacy-main", "model": "m"},
            "night_llm": {"api_key": "legacy-night", "model": "n"},
        },
    )

    assert cfg.get("llm.api_key") is None
    assert cfg.get("night_llm.api_key") is None
    all_cfg = cfg.get_all()
    assert "api_key" not in all_cfg["llm"]
    assert "api_key" not in all_cfg["night_llm"]


def test_api_key_writes_are_ignored(monkeypatch, tmp_path):
    cfg, path = _fresh_runtime(monkeypatch, tmp_path, {})

    assert cfg.set("llm.api_key", "new-key") is False
    cfg.update({"llm": {"api_key": "new-key"}})
    cfg.set("night_llm.api_key", "new-key")

    assert cfg.get("llm.api_key") is None
    assert cfg.get("night_llm.api_key") is None
    saved = json.loads(path.read_text(encoding="utf-8"))
    assert "api_key" not in saved.get("llm", {})
    assert "api_key" not in saved.get("night_llm", {})


def test_night_key_falls_back_to_main(monkeypatch):
    monkeypatch.setattr(settings, "NIGHT_LLM_API_KEY", "")
    assert get_night_llm_api_key() == settings.LLM_API_KEY


def test_night_key_override(monkeypatch):
    monkeypatch.setattr(settings, "NIGHT_LLM_API_KEY", "night-key")
    assert get_night_llm_api_key() == "night-key"


def test_llm_client_cannot_reconfigure_api_key():
    from core.llm.client import LLMClient

    assert "api_key" not in inspect.signature(LLMClient.reconfigure).parameters


async def test_config_write_failure_keeps_file_and_memory(monkeypatch, tmp_path):
    import httpx
    import pytest
    from Mila_observatory.api import config as api
    from Mila_observatory.server import create_app

    cfg, path = _fresh_runtime(monkeypatch, tmp_path, {})
    before = cfg.get_all()
    saved = path.read_bytes()
    monkeypatch.setattr(api, "runtime_config", cfg)

    def fail_publish(src, dest):
        raise OSError("simulated write failure")

    monkeypatch.setattr(runtime_module.os, "replace", fail_publish)
    with pytest.raises(runtime_module.RuntimeConfigWriteError):
        cfg.set("sleep.forced_awake", True)
    transport = httpx.ASGITransport(app=create_app())
    async with httpx.AsyncClient(transport=transport, base_url="http://test") as client:
        response = await client.put("/api/config", json={"updates": {"sleep.forced_awake": True}})
    assert response.status_code == 500
    assert cfg.get_all() == before
    assert path.read_bytes() == saved
    assert {p.name for p in tmp_path.iterdir()} <= {path.name, path.name + ".lock"}


def test_concurrent_runtime_writers_keep_both_edits(monkeypatch, tmp_path):
    import threading
    from concurrent.futures import ThreadPoolExecutor

    first, _ = _fresh_runtime(monkeypatch, tmp_path, {})
    monkeypatch.setattr(runtime_module.RuntimeConfig, "_instance", None)
    second = runtime_module.RuntimeConfig()
    saving = threading.Event()
    release = threading.Event()
    save = first._save

    def slow_save(candidate):
        saving.set()
        assert release.wait(5)
        save(candidate)

    monkeypatch.setattr(first, "_save", slow_save)
    with ThreadPoolExecutor(max_workers=2) as pool:
        a = pool.submit(first.set, "sleep.start_hour", 22)
        try:
            assert saving.wait(5)
            b = pool.submit(second.set, "sleep.end_hour", 7)
        finally:
            release.set()
        assert a.result(timeout=5) and b.result(timeout=5)
    assert first.get("sleep.end_hour") == 7
    assert second.get("sleep.start_hour") == 22


def test_media_and_decision_model_runtime_override_env_without_storing_keys(monkeypatch, tmp_path):
    cfg, path = _fresh_runtime(monkeypatch, tmp_path, {
        "decision_llm": {"model": "decision-override", "api_key": "discard"},
        "media_llm": {"model": "media-override", "visual_api_key": "discard"},
    })
    monkeypatch.setattr(settings, "MEDIA_AUDIO_MODEL", "audio-default")
    monkeypatch.setattr(settings, "DECISION_API_BASE", "https://example.invalid")
    cfg.update({"model": "audio-override", "audio_api_key": "discard"}, prefix="media_llm")

    assert cfg.get_model_section("media_llm")["model"] == "audio-override"
    assert cfg.get_model_section("media_llm")["audio_model"] == "audio-default"
    assert cfg.get_model_section("decision_llm") == {
        "model": "decision-override", "api_base": "https://example.invalid",
    }
    assert "discard" not in path.read_text(encoding="utf-8")


async def test_analyzer_assignment_can_move_after_release(monkeypatch, tmp_path):
    import httpx
    from Mila_observatory.api import model as api
    from core.media_models import EnvironmentAnalyzer, MEDIA_KINDS, analyzer_api_key

    cfg, path = _fresh_runtime(monkeypatch, tmp_path, {})
    monkeypatch.setattr(api, "runtime_config", cfg)
    monkeypatch.setattr(settings, "MEDIA_ANALYZERS", [
        EnvironmentAnalyzer(id="alpha", model="alpha-model", kinds=list(MEDIA_KINDS),
                            api_key="test-analyzer-secret"),
    ])
    from fastapi import FastAPI
    app = FastAPI()
    app.include_router(api.router)
    async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://test") as client:
        path_api = "/api/model/media"
        current = await client.get("/api/model")
        assert current.json()["media"]["analyzers"][0]["id"] == "alpha"
        assert "test-analyzer-secret" not in current.text
        conflict = await client.post(path_api, json={"model": "beta-model", "kinds": ["voice"]})
        assert conflict.status_code == 409
        response = await client.put(f"{path_api}/alpha", json={
            "model": "alpha-model", "kinds": [kind for kind in MEDIA_KINDS if kind != "voice"],
        })
        assert response.status_code == 200
        response = await client.post(path_api, json={
            "model": "beta-model", "kinds": ["voice"], "temperature": 0,
            "max_tokens": 700, "reasoning_effort": "low", "extra_body": {"alpha": True},
        })
        assert response.status_code == 200
    cfg.reload()
    alpha, beta = cfg.get_media_analyzers()
    assert analyzer_api_key(alpha) == "test-analyzer-secret"
    assert "test-analyzer-secret" not in path.read_text()
    assert (beta.kinds, beta.temperature, beta.max_tokens, beta.reasoning_effort, beta.extra_body) == (
        ["voice"], 0, 700, "low", {"alpha": True},
    )
