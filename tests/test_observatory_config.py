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
