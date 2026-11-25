from __future__ import annotations

from tracehound.core.config import ModelsConfig
from tracehound.providers.base import (
    EmbeddingProvider,
    LLMProvider,
    RerankerProvider,
    SparseEmbeddingProvider,
)
from tracehound.providers.gemini import (
    GeminiAIStudioEmbeddingProvider,
    GeminiAIStudioLLMProvider,
)
from tracehound.providers.openai_compat import (
    OpenAICompatEmbeddingProvider,
    OpenAICompatLLMProvider,
    OpenAICompatRerankerProvider,
)
from tracehound.providers.sparse_bm25 import FastEmbedBM25Provider


def build_embedding_provider(models: ModelsConfig) -> EmbeddingProvider:
    cfg = models.embedding
    if cfg.provider == "openai_compatible":
        return OpenAICompatEmbeddingProvider(cfg)
    if cfg.provider == "gemini_ai_studio":
        return GeminiAIStudioEmbeddingProvider(cfg)
    raise ValueError(f"Unsupported embedding provider: {cfg.provider}")


def build_sparse_provider(models: ModelsConfig) -> SparseEmbeddingProvider:
    cfg = models.sparse
    if cfg.provider == "fastembed_bm25":
        return FastEmbedBM25Provider(cfg.model)
    raise ValueError(f"Unsupported sparse provider: {cfg.provider}")


def build_llm_provider(models: ModelsConfig) -> LLMProvider | None:
    cfg = models.llm
    if not cfg.enabled:
        return None
    if cfg.provider == "openai_compatible":
        return OpenAICompatLLMProvider(cfg)
    if cfg.provider == "gemini_ai_studio":
        return GeminiAIStudioLLMProvider(cfg)
    raise ValueError(f"Unsupported LLM provider: {cfg.provider}")


def build_reranker_provider(models: ModelsConfig) -> RerankerProvider | None:
    cfg = models.reranker
    if not cfg.enabled or not cfg.base_url:
        return None
    if cfg.provider == "openai_compatible_rerank":
        return OpenAICompatRerankerProvider(cfg)
    raise ValueError(f"Unsupported reranker provider: {cfg.provider}")
