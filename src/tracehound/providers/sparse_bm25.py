from __future__ import annotations

import threading

from tracehound.core.models import SparseVector


class FastEmbedBM25Provider:
    """Local CPU sparse BM25 vectorizer using FastEmbed's Qdrant/bm25 model."""

    def __init__(self, model_name: str = "Qdrant/bm25") -> None:
        self._model_name = model_name
        self._model = None
        self._lock = threading.Lock()

    def _get_model(self):
        if self._model is None:
            with self._lock:
                if self._model is None:
                    from fastembed import SparseTextEmbedding

                    self._model = SparseTextEmbedding(model_name=self._model_name)
        return self._model

    def embed_documents(self, texts: list[str]) -> list[SparseVector]:
        if not texts:
            return []
        model = self._get_model()
        return [
            SparseVector(indices=vec.indices.tolist(), values=vec.values.tolist())
            for vec in model.embed(texts)
        ]

    def embed_query(self, query: str) -> SparseVector:
        model = self._get_model()
        vec = next(model.query_embed(query))
        return SparseVector(indices=vec.indices.tolist(), values=vec.values.tolist())
