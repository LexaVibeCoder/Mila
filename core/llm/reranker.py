import asyncio
import gc
from pathlib import Path
from threading import Lock, Timer, current_thread
from typing import List, Tuple
from config import settings


IDLE_TIMEOUT_SECONDS = 5 * 60


class RerankerClient:
    """Keep the local cross-encoder loaded while it is in use."""

    def __init__(self):
        self._model = None
        self._lock = Lock()
        self._idle_timer: Timer | None = None
        self.model_path = settings.RERANKER_MODEL_PATH
        self.threshold = settings.RERANKER_THRESHOLD

    def _load_model(self):
        if self._model is not None:
            return

        if not Path(self.model_path).exists():
            raise FileNotFoundError(
                f"Reranker model not found at {self.model_path}. "
                f"Run: python install_reranker.py"
            )

        try:
            from sentence_transformers import CrossEncoder
        except ImportError:
            raise ImportError(
                "sentence-transformers not installed. "
                "Run: pip install sentence-transformers"
            )

        print(f"Loading reranker from {self.model_path}...")
        self._model = CrossEncoder(self.model_path)
        print("✓ Reranker loaded")

    def _unload_if_idle(self):
        with self._lock:
            # A cancelled timer may already be waiting for this lock.
            if self._idle_timer is not current_thread():
                return

            self._idle_timer = None
            uses_cuda = self._model.model.device.type == "cuda"
            self._model = None
            # CrossEncoder may keep its weights alive through reference cycles.
            gc.collect()
            if uses_cuda:
                from torch.cuda import empty_cache

                empty_cache()
            print("Reranker unloaded after inactivity")

    def _predict(self, pairs: List[List[str]]):
        with self._lock:
            if self._idle_timer is not None:
                self._idle_timer.cancel()
                self._idle_timer = None

            try:
                self._load_model()
                return self._model.predict(pairs)
            finally:
                if self._model is not None:
                    self._idle_timer = Timer(IDLE_TIMEOUT_SECONDS, self._unload_if_idle)
                    self._idle_timer.daemon = True
                    self._idle_timer.start()

    async def rerank(
        self,
        query: str,
        documents: List[str]
    ) -> List[Tuple[str, float]]:
        """Score and sort candidates without blocking the event loop."""
        if not documents:
            return []

        pairs = [[query, doc] for doc in documents]
        scores = await asyncio.to_thread(self._predict, pairs)

        results = [
            (doc, float(score))
            for doc, score in zip(documents, scores)
            if float(score) >= self.threshold
        ]
        results.sort(key=lambda x: x[1], reverse=True)

        return results

    def rerank_sync(
        self,
        query: str,
        documents: List[str]
    ) -> List[Tuple[str, float]]:
        try:
            loop = asyncio.get_running_loop()
        except RuntimeError:
            loop = None

        if loop is None:
            import nest_asyncio
            nest_asyncio.apply()
            return asyncio.run(self.rerank(query, documents))
        else:
            return asyncio.ensure_future(self.rerank(query, documents))


reranker = RerankerClient()
