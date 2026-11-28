"""Observatory bind address/port resolution (config.py / .env only)."""

from config import settings
from Mila_observatory.auth import resolve_host


def test_resolve_host_defaults_to_loopback(monkeypatch):
    monkeypatch.setattr(settings, "OBSERVATORY_HOST", "")
    assert resolve_host() == "127.0.0.1"


def test_resolve_host_uses_configured_value(monkeypatch):
    monkeypatch.setattr(settings, "OBSERVATORY_HOST", "0.0.0.0")
    assert resolve_host() == "0.0.0.0"


def test_resolve_host_strips_whitespace(monkeypatch):
    monkeypatch.setattr(settings, "OBSERVATORY_HOST", "  192.168.1.10  ")
    assert resolve_host() == "192.168.1.10"


def test_observatory_port_is_an_int_setting():
    assert isinstance(settings.OBSERVATORY_PORT, int)
    assert 0 < settings.OBSERVATORY_PORT < 65536


def test_model_params_has_no_response_format_knob():
    from Mila_observatory.models import ModelParams

    assert "response_format" not in ModelParams.model_fields


async def test_spa_serves_only_public_build_files(tmp_path, monkeypatch):
    import httpx
    from Mila_observatory import server

    panel = tmp_path / "Mila_observatory"
    build = panel / "frontend" / "dist"
    build.mkdir(parents=True)
    (build / "index.html").write_text("app shell")
    (build / "site.webmanifest").write_text("public manifest")
    private = tmp_path / "private.txt"
    private.write_text("private fixture")
    (build / "unpublished.txt").symlink_to(private)
    monkeypatch.setattr(server, "__file__", str(panel / "server.py"))

    transport = httpx.ASGITransport(app=server.create_app())
    async with httpx.AsyncClient(transport=transport, base_url="http://test") as client:
        assert (await client.get("/site.webmanifest")).text == "public manifest"
        assert (await client.get("/unpublished.txt")).text == "app shell"
        assert (await client.get("/dashboard")).text == "app shell"
        assert (await client.get("/")).text == "app shell"
        assert (await client.get("/api/unknown")).status_code == 404


async def test_observatory_persists_sleep_schedule_minutes(tmp_path, monkeypatch):
    import httpx
    from Mila_observatory import runtime
    from Mila_observatory.api import sleep
    from Mila_observatory.server import create_app

    path = tmp_path / "runtime_config.json"
    path.write_text('{"sleep": {"start_hour": 22, "end_hour": 7}}')
    monkeypatch.setattr(runtime, "RUNTIME_CONFIG_PATH", str(path))
    monkeypatch.setattr(runtime.RuntimeConfig, "_instance", None)
    config = runtime.RuntimeConfig()
    monkeypatch.setattr(sleep, "runtime_config", config)

    transport = httpx.ASGITransport(app=create_app())
    async with httpx.AsyncClient(transport=transport, base_url="http://test") as client:
        original = (await client.get("/api/sleep/config")).json()
        assert original["start_minute"] == original["end_minute"] == 0
        update = {"start_hour": 23, "start_minute": 45, "end_hour": 0, "end_minute": 30}
        assert (await client.post("/api/sleep/config", json=update)).status_code == 200
        monkeypatch.setattr(runtime.RuntimeConfig, "_instance", None)
        reloaded = runtime.RuntimeConfig().get("sleep")
        assert {key: reloaded[key] for key in update} == update
        assert (await client.post("/api/sleep/config", json={"end_minute": 60})).status_code == 422
        assert (await client.get("/api/sleep/config")).json()["end_minute"] == 30
