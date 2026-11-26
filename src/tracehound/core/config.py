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
            raw_val = os.environ.get(var_name)
            if raw_val is None or raw_val == "":
                return default
            return raw_val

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
    json_logs: bool = True
    host: str = "0.0.0.0"
    port: int = 8000
    cors_origins: list[str] = Field(default_factory=list)
    cors_allow_credentials: bool = False
    request_timeout_seconds: float = 30.0
    metrics_enabled: bool = True
    metrics_require_auth: bool = False


class AuthConfig(BaseModel):
    mode: Literal["none", "api_key", "oidc"] = "none"
    acl_enforcement: bool = False
    default_principals: list[str] = Field(default_factory=lambda: ["public:internal"])
    oidc_issuer: str = ""
    oidc_jwks_url: str = ""
    oidc_audience: str = ""
    oidc_algorithms: list[str] = Field(default_factory=lambda: ["RS256", "ES256"])
    oidc_principal_claim: str = "groups"
    oidc_admin_groups: list[str] = Field(default_factory=list)
    oidc_jwks_cache_ttl_seconds: int = 3600
    oidc_ca_bundle_path: str = ""


class StorageConfig(BaseModel):
    postgres_dsn: str = "postgresql://tracehound:tracehound@localhost:5432/tracehound"
    postgres_pool_min_size: int = 2
    postgres_pool_max_size: int = 16
    postgres_connect_timeout_seconds: float = 10.0
    qdrant_url: str = "http://localhost:6333"
    qdrant_api_key: str = ""
    qdrant_alias: str = "tracehound_active"
    qdrant_timeout_seconds: float = 30.0
    qdrant_prefer_grpc: bool = False
    qdrant_ca_bundle_path: str = ""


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
    poll_interval_seconds: int = 15


class EmbeddingModelConfig(BaseModel):
    provider: Literal["openai_compatible", "gemini_ai_studio"] = "openai_compatible"
    base_url: str = "http://vllm-embed.internal:8000/v1"
    api_key: str = "EMPTY"
    model: str = "google/embeddinggemma-2"
    dimensions: int = 768
    send_dimensions: bool = False
    truncate_dimensions: bool = True
    normalize_embeddings: bool = True
    encoding_format: str = ""
    truncate_prompt_tokens: int | None = None
    extra_body: dict[str, Any] = Field(default_factory=dict)
    batch_size: int = 64
    max_concurrency: int = 4
    max_connections: int = 32
    timeout_seconds: float = 30.0
    health_check_timeout_seconds: float = 5.0
    max_retries: int = 3
    verify_ssl: bool = True
    ca_bundle_path: str = ""
    client_cert_path: str = ""
    client_key_path: str = ""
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
    max_concurrency: int = 8
    max_connections: int = 32
    timeout_seconds: float = 60.0
    health_check_timeout_seconds: float = 5.0
    max_retries: int = 2
    verify_ssl: bool = True
    ca_bundle_path: str = ""
    client_cert_path: str = ""
    client_key_path: str = ""
    extra_body: dict[str, Any] = Field(default_factory=dict)


class RerankerModelConfig(BaseModel):
    enabled: bool = False
    provider: Literal["openai_compatible_rerank"] = "openai_compatible_rerank"
    base_url: str = ""
    api_key: str = "EMPTY"
    model: str = "BAAI/bge-reranker-v2-m3"
    top_n: int = 20
    max_concurrency: int = 8
    max_connections: int = 16
    timeout_seconds: float = 15.0
    health_check_timeout_seconds: float = 5.0
    max_retries: int = 2
    verify_ssl: bool = True
    ca_bundle_path: str = ""
    client_cert_path: str = ""
    client_key_path: str = ""
    extra_body: dict[str, Any] = Field(default_factory=dict)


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


def validate_production_readiness(settings: Settings) -> list[str]:
    """Return a list of security/ops warnings for production deployments."""
    warnings: list[str] = []
    if settings.app.environment.lower() == "production":
        if settings.auth.mode == "none":
            warnings.append(
                "auth.mode is 'none' in production; configure 'api_key' or 'oidc'."
            )
        if settings.auth.mode == "oidc" and not (
            settings.auth.oidc_jwks_url or settings.auth.oidc_issuer
        ):
            warnings.append(
                "auth.mode is 'oidc' but neither oidc_jwks_url nor oidc_issuer is configured."
            )
        if "tracehound:tracehound@" in settings.storage.postgres_dsn:
            warnings.append("storage.postgres_dsn appears to use default development credentials.")
        if "*" in settings.app.cors_origins and settings.app.cors_allow_credentials:
            warnings.append(
                "app.cors_origins contains '*' with cors_allow_credentials=true; "
                "set explicit origins."
            )
        if not settings.models.embedding.verify_ssl:
            warnings.append("models.embedding.verify_ssl is disabled; prefer ca_bundle_path.")
        if settings.models.llm.enabled and not settings.models.llm.verify_ssl:
            warnings.append("models.llm.verify_ssl is disabled; prefer ca_bundle_path.")
    return warnings


def _coerce_cors_origins(app_cfg: dict[str, Any]) -> dict[str, Any]:
    """Allow CORS_ORIGINS env interpolation as comma-separated string or YAML list."""
    out = dict(app_cfg)
    raw = out.get("cors_origins")
    if isinstance(raw, str):
        out["cors_origins"] = [item.strip() for item in raw.split(",") if item.strip()]
    return out


def _coerce_auth_lists(auth_cfg: dict[str, Any]) -> dict[str, Any]:
    """Allow comma-separated env interpolation for OIDC list settings."""
    out = dict(auth_cfg)
    for key in ("oidc_admin_groups", "oidc_algorithms", "default_principals"):
        raw = out.get(key)
        if isinstance(raw, str):
            out[key] = [item.strip() for item in raw.split(",") if item.strip()]
    return out


def load_settings(config_dir: Path | str | None = None) -> Settings:
    """Load unified settings from config/{app,models,sources}.yaml."""
    base_dir = Path(config_dir or os.environ.get("TRACEHOUND_CONFIG_DIR", "config"))
    app_data = _load_yaml(base_dir / "app.yaml")
    models_data = _load_yaml(base_dir / "models.yaml")
    sources_data = _load_yaml(base_dir / "sources.yaml")

    return Settings(
        app=AppSection(**_coerce_cors_origins(app_data.get("app", {}))),
        auth=AuthConfig(**_coerce_auth_lists(app_data.get("auth", {}))),
        storage=StorageConfig(**app_data.get("storage", {})),
        chunking=ChunkingConfig(**app_data.get("chunking", {})),
        search=SearchConfig(**app_data.get("search", {})),
        sync=SyncConfig(**app_data.get("sync", {})),
        models=ModelsConfig(**models_data),
        sources=[SourceEntryConfig(**s) for s in sources_data.get("sources", [])],
    )
