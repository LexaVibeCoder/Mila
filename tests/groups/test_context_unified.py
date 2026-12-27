import pytest
from config import Settings, settings

@pytest.mark.parametrize("old,new,expected", [(None,None,40000), ("8192",None,8192), ("8192","40000",40000), (None,"16000",16000)])
def test_legacy_and_canonical_environment(monkeypatch, old, new, expected):
    for key in ("MAX_CONTEXT_TOKENS","CONTEXT_MAX_TOKENS"):
        monkeypatch.delenv(key, raising=False)
    if old is not None:
        monkeypatch.setenv("CONTEXT_MAX_TOKENS", old)
    if new is not None:
        monkeypatch.setenv("MAX_CONTEXT_TOKENS", new)
    current=Settings(_env_file=None)
    assert current.MAX_CONTEXT_TOKENS == expected
    assert "CONTEXT_MAX_TOKENS" not in type(current).model_fields
    assert "CONTEXT_MAX_TOKENS" not in current.model_dump()

@pytest.mark.parametrize("text,expected", [
    ("CONTEXT_MAX_TOKENS=8192\n",8192),
    ("MAX_CONTEXT_TOKENS=40000\nCONTEXT_MAX_TOKENS=8192\n",40000),
    ("context_max_tokens=8192\nmax_context_tokens=24000\n",24000),
])
def test_legacy_dotenv_compatibility(monkeypatch,tmp_path,text,expected):
    for key in ("MAX_CONTEXT_TOKENS","CONTEXT_MAX_TOKENS"):
        monkeypatch.delenv(key, raising=False)
    p=tmp_path/"synthetic.env";p.write_text(text)
    current=Settings(_env_file=p)
    assert current.MAX_CONTEXT_TOKENS == expected
    assert "CONTEXT_MAX_TOKENS" not in current.model_dump()

@pytest.mark.asyncio
async def test_runtime_limit_drives_history_and_compression_boundary(bot, runtime, monkeypatch):
    from core import bot as bot_module
    from Mila_observatory.runtime import runtime_config

    limits=[]
    def select(chat,max_tokens,with_sources=False):
        limits.append(max_tokens); return []
    monkeypatch.setattr(bot_module,"get_context_within_token_limit",select)
    monkeypatch.setattr(bot_module,"order_context_messages",lambda chat, rows:[])
    monkeypatch.setattr(settings,"MAX_CONTEXT_TOKENS",40000)
    total=8192;peeks=[]
    monkeypatch.setattr(bot_module,"get_total_message_tokens",lambda _:total)
    def peek(chat,chunk):
        peeks.append(chunk);return []
    monkeypatch.setattr(bot_module,"peek_oldest_messages_by_tokens",peek)

    runtime_config.set("pipeline.max_context_tokens",8192)
    bot._build_histories("synthetic")
    assert limits[-1] == 8192
    await bot._compress_context("synthetic")
    assert peeks == []
    total=8193
    await bot._compress_context("synthetic")
    assert peeks == [settings.CONTEXT_SUMMARIZE_CHUNK_TOKENS]
    runtime_config.set("pipeline.max_context_tokens",12000)
    bot._build_histories("synthetic")
    assert limits[-1] == 12000
    await bot._compress_context("synthetic")
    assert len(peeks)==1

def test_production_dotenv_merge_prefers_canonical(monkeypatch, tmp_path):
    from dotenv import load_dotenv
    monkeypatch.delenv("MAX_CONTEXT_TOKENS", raising=False)
    monkeypatch.setenv("CONTEXT_MAX_TOKENS", "8192")
    p=tmp_path/"synthetic.env";p.write_text("MAX_CONTEXT_TOKENS=40000\n")
    load_dotenv(p, override=False)
    assert Settings(_env_file=p).MAX_CONTEXT_TOKENS == 40000
