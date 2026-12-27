"""Lazy, read-only view of the fact index for synthetic recall.

A test turn must never initialize the production indexer: its recovery path
can quarantine a damaged live file (including the message index). Only IDs
and distances are returned; ToolExecutor scopes the SQL result to the test
identity before reranking or displaying any text. Missing/damaged indexes
fall back to the existing per-interlocutor keyword lookup.
"""

from functools import lru_cache
from pathlib import Path

import faiss
import numpy as np

from config import settings


@lru_cache(maxsize=1)
def _load(path: Path, version: tuple):
    return faiss.read_index(str(path))


class _FactView:
    def search(self, vector, k=5):
        path = Path(settings.FAISS_TEXT_PATH)
        try:
            st = path.stat()
        except FileNotFoundError:
            return [], []
        index = _load(path, (st.st_dev, st.st_ino, st.st_mtime_ns, st.st_size))
        distances, indices = index.search(np.asarray(vector, dtype=np.float32).reshape(1, -1), k)
        return distances[0], indices[0]


test_fact_vectors = _FactView()
