from types import SimpleNamespace

import httpx

from core.needs import tracker as needs_tracker
from Mila_observatory import runtime
from Mila_observatory.server import create_app


async def test_manual_needs_reach_the_bot_and_can_be_reset(tmp_path, monkeypatch):
    monkeypatch.setattr(runtime, "RUNTIME_CONFIG_PATH", str(tmp_path / "runtime_config.json"))
    monkeypatch.setattr(runtime.RuntimeConfig, "_instance", None)
    writer = runtime.RuntimeConfig()
    monkeypatch.setattr(runtime.RuntimeConfig, "_instance", None)
    reader = runtime.RuntimeConfig()
    monkeypatch.setattr(runtime, "runtime_config", reader)
    monkeypatch.setattr(needs_tracker, "_tracker", None)
    monkeypatch.setattr(needs_tracker, "time", SimpleNamespace(time=lambda: 100.0))
    monkeypatch.setattr(needs_tracker.NeedsTracker, "load_model", lambda _: False)
    monkeypatch.setattr(needs_tracker.NeedsTracker, "_get_seconds_since_last_msg", lambda *a, **kw: 600.0)

    bot_tracker = needs_tracker.NeedsTracker()
    automatic = bot_tracker.get_needs(chat_id="chat-1")
    monkeypatch.setattr(runtime, "runtime_config", writer)

    transport = httpx.ASGITransport(app=create_app())
    async with httpx.AsyncClient(transport=transport, base_url="http://test") as client:
        path = "/api/state-agent/needs"
        saved = await client.put(path, json={"fatigue": 0, "need_social": 0.91})
        assert saved.status_code == 200
        assert saved.json()["manual_needs"] == {"fatigue": 0, "need_social": 0.91}
        assert (await client.put(path, json={"boredom": 1.1})).status_code == 422

        preview = await client.post(path, json={"fatigue": 0.42, "boredom": 0.55})
        assert preview.json()["needs"]["fatigue"] == 0.42
        live = (await client.get("/api/state-agent")).json()
        assert live["needs"]["fatigue"] == 0
        assert live["needs"]["boredom"] == automatic["boredom"]

        monkeypatch.setattr(runtime, "runtime_config", reader)
        effective = bot_tracker.get_needs(chat_id="chat-1")
        assert effective == {**automatic, "fatigue": 0, "need_social": 0.91}
        assert bot_tracker.run_inference()["action"] == "write_to_user"
        bot_tracker.reset_offsets()
        assert bot_tracker.get_needs_summary().splitlines()[0].endswith("(0.00)")

        restored = await client.put(path, json={"fatigue": None})
        assert restored.json()["manual_needs"] == {"need_social": 0.91}
        assert restored.json()["needs"]["fatigue"] == automatic["fatigue"]
        monkeypatch.setattr(runtime, "runtime_config", writer)
        assert bot_tracker.get_needs(chat_id="chat-1")["fatigue"] == automatic["fatigue"]
