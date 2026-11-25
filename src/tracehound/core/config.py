from __future__ import annotations

import os
import re
from pathlib import Path
from typing import Any, Literal

import yaml
from pydantic import BaseModel, Field

_ENV_PATTERN = re.compile(r"\$\{([A-Za-z_][A-Za-z0-9_]*)(?::-(.*?))?\}")


def _interpolate_env(value: Any) -> Any:
    """Recursively expand ${VAR} and ${VAR:-default} in loaded YAML structures."""
    if isinstance(value, str):
        def _replace(match: re.Match[str]) -> str:
            var_name = match.group(1)
            default = match.group(2) if match.group(2) is not None else ""
            return os.environ.get(var_name, default)

        return _ENV_PATTERN.sub(_replace, value)
    if isinstance(value, list):
        return [_interpolate_env(item) for item in value]
    if isinstance(value, dict):
        return {k: _interpolate_env(v) for k, v in value.items()}
    return value


def _load_yaml(path: Path) -> dict[str, Any]:
    if not path.exists():
        return {}
    raw = yaml.safe_load(path.read_text(encoding="utf-8")) or {}
    return _interpolate_env(raw)


class AppSection(BaseModel):
    name: str = "tracehound"
    environment: str = "development"
    log_level: str = "INFO"
    host: str = "0.0.0.0"
    port: int = 8000


class AuthConfig(BaseModel):
    mode: Literal["none", "api_key", "oidc"] = "none"
    acl_enforcement: bool = False
    default_principals: list[str] = Field(default_factory=lambda: ["public:internal"])


class StorageConfig(BaseModel):
    postgres_dsn: str = "postgresql://tracehound:tracehound@localhost:5432/tracehound"
    qdrant_url: str = "http://localhost:6333"
    qdrant_api_key: str = ""
    qdrant_alias: str = "tracehound_active"


class ChunkingConfig(BaseModel):
    prose_target_tokens: int = 512
    prose_overlap_tokens: int = 64
    log_target_tokens: int = 400
    log_overlap_lines: int = 3


class SearchConfig(BaseModel):
    default_limit: int = 10
    max_limit: int = 50
    group_size: int = 3
    prefetch_limit: int = 75
    dense_oversampling: float = 2.0
    dense_rescore: bool = True


class SyncConfig(BaseModel):
    overlap_window_seconds: int = 120
    batch_size: int = 32
    dlq_max_retries: int = 5


class EmbeddingModelConfig(BaseModel):
    provider: Literal["openai_compatible", "gemini_ai_studio"] = "openai_compatible"
    base_url: str = "http://vllm-embed.internal:8000/v1"
    api_key: str = "EMPTY"
    model: str = "google/embeddinggemma-2"
    dimensions: int = 768
    batch_size: int = 64
    max_concurrency: int = 4
    timeout_seconds: float = 30.0
    max_retries: int = 3
    ca_bundle_path: str = ""
    query_prefix: str = "task: search result | query: "
    document_prefix_template: str = "title: {title} | text: "


class SparseModelConfig(BaseModel):
    provider: Literal["fastembed_bm25"] = "fastembed_bm25"
    model: str = "Qdrant/bm25"


class LLMModelConfig(BaseModel):
    enabled: bool = False
    provider: Literal["openai_compatible", "gemini_ai_studio"] = "openai_compatible"
    base_url: str = "http://vllm-llm.internal:8000/v1"
    api_key: str = "EMPTY"
    model: str = "Qwen/Qwen2.5-14B-Instruct"
    temperature: float = 0.1
    max_tokens: int = 1024
    timeout_seconds: float = 60.0
    max_retries: int = 2
    ca_bundle_path: str = ""


class RerankerModelConfig(BaseModel):
    enabled: bool = False
    provider: Literal["openai_compatible_rerank"] = "openai_compatible_rerank"
    base_url: str = ""
    api_key: str = "EMPTY"
    model: str = "BAAI/bge-reranker-v2-m3"
    top_n: int = 20
    timeout_seconds: float = 15.0


class ModelsConfig(BaseModel):
    embedding: EmbeddingModelConfig = Field(default_factory=EmbeddingModelConfig)
    sparse: SparseModelConfig = Field(default_factory=SparseModelConfig)
    llm: LLMModelConfig = Field(default_factory=LLMModelConfig)
    reranker: RerankerModelConfig = Field(default_factory=RerankerModelConfig)


class SourceEntryConfig(BaseModel):
    name: str
    type: str
    enabled: bool = True
    schedule_interval_seconds: int = 3600
    config: dict[str, Any] = Field(default_factory=dict)


class Settings(BaseModel):
    app: AppSection = Field(default_factory=AppSection)
    auth: AuthConfig = Field(default_factory=AuthConfig)
    storage: StorageConfig = Field(default_factory=StorageConfig)
    chunking: ChunkingConfig = Field(default_factory=ChunkingConfig)
    search: SearchConfig = Field(default_factory=SearchConfig)
    sync: SyncConfig = Field(default_factory=SyncConfig)
    models: ModelsConfig = Field(default_factory=ModelsConfig)
    sources: list[SourceEntryConfig] = Field(default_factory=list)


def load_settings(config_dir: Path | str | None = None) -> Settings:
    """Load unified settings from config/{app,models,sources}.yaml."""
    base_dir = Path(config_dir or os.environ.get("TRACEHOUND_CONFIG_DIR", "config"))
    app_data = _load_yaml(base_dir / "app.yaml")
    models_data = _load_yaml(base_dir / "models.yaml")
    sources_data = _load_yaml(base_dir / "sources.yaml")

    return Settings(
        app=AppSection(**app_data.get("app", {})),
        auth=AuthConfig(**app_data.get("auth", {})),
        storage=StorageConfig(**app_data.get("storage", {})),
        chunking=ChunkingConfig(**app_data.get("chunking", {})),
        search=SearchConfig(**app_data.get("search", {})),
        sync=SyncConfig(**app_data.get("sync", {})),
        models=ModelsConfig(**models_data),
        sources=[SourceEntryConfig(**s) for s in sources_data.get("sources", [])],
    )
