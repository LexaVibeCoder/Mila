import asyncio
import gc
import sys
import weakref
from types import SimpleNamespace
from unittest.mock import Mock

import pytest

import core.llm.reranker as reranker_module


def test_reranker_reuses_model_until_idle_and_then_reloads(monkeypatch, tmp_path):
    client = reranker_module.RerankerClient()
    client.model_path = str(tmp_path)
    client.threshold = 0.6

    def make_encoder(_path):
        return SimpleNamespace(
            model=SimpleNamespace(device=SimpleNamespace(type="cpu")),
            predict=lambda _pairs: [0.65, 0.3, 0.9],
        )

    encoder = Mock(side_effect=make_encoder)
    monkeypatch.setitem(sys.modules, "sentence_transformers", SimpleNamespace(CrossEncoder=encoder))
    timer_factory = Mock(side_effect=lambda *_args: Mock())
    monkeypatch.setattr(reranker_module, "Timer", timer_factory)

    documents = ["alpha", "beta", "gamma"]
    expected = [("gamma", 0.9), ("alpha", 0.65)]

    async def rank_twice():
        return await asyncio.gather(
            client.rerank("query-1", documents),
            client.rerank("query-2", documents),
        )

    assert asyncio.run(client.rerank("query-1", [])) == []
    encoder.assert_not_called()
    assert asyncio.run(rank_twice()) == [expected, expected]
    encoder.assert_called_once_with(str(tmp_path))

    first_timer = client._idle_timer
    first_timer.start.assert_called_once_with()
    delay, expire = timer_factory.call_args.args
    assert delay == 300

    assert asyncio.run(client.rerank("query-3", documents)) == expected
    first_timer.cancel.assert_called_once_with()
    active_timer = client._idle_timer
    monkeypatch.setattr(reranker_module, "current_thread", lambda: first_timer)
    expire()
    assert client._model is not None
    assert client._idle_timer is active_timer

    monkeypatch.setattr(reranker_module, "current_thread", lambda: active_timer)
    expire()
    assert client._model is None
    assert client._idle_timer is None
    assert asyncio.run(client.rerank("query-4", documents)) == expected
    assert encoder.call_count == 2


def test_reranker_leaves_timer_unset_when_model_is_missing(tmp_path):
    client = reranker_module.RerankerClient()
    client.model_path = str(tmp_path / "missing-model")

    with pytest.raises(FileNotFoundError):
        asyncio.run(client.rerank("query-1", ["alpha"]))

    assert client._idle_timer is None


def test_idle_unload_collects_cyclic_weights_before_releasing_cuda_cache(monkeypatch):
    class Weights:
        device = SimpleNamespace(type="cuda")

    client = reranker_module.RerankerClient()
    client._model = Weights()
    client._model.model = client._model
    weights_ref = weakref.ref(client._model)

    timer = Mock()
    client._idle_timer = timer
    monkeypatch.setattr(reranker_module, "current_thread", lambda: timer)

    def release_cache():
        assert weights_ref() is None

    empty_cache = Mock(side_effect=release_cache)
    monkeypatch.setitem(sys.modules, "torch.cuda", SimpleNamespace(empty_cache=empty_cache))

    automatic_gc = gc.isenabled()
    gc.disable()
    try:
        client._unload_if_idle()
    finally:
        if automatic_gc:
            gc.enable()

    empty_cache.assert_called_once_with()
