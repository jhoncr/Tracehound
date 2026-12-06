from __future__ import annotations

import base64
import binascii
import hashlib
import os
import re
from pathlib import Path
from typing import Any, Literal

import yaml
from pydantic import BaseModel, Field, field_validator

from workbench.core.errors import ConfigurationError

_ENV_PATTERN = re.compile(r"\$\{([A-Za-z_][A-Za-z0-9_]*)(?::-(.*?))?\}")

# Known development fallback encryption key (32 zero-padded ASCII bytes, base64-encoded).
# Explicitly rejected by validate_production_readiness() in production.
DEV_DEFAULT_ENCRYPTION_KEY_B64 = base64.b64encode(
    b"tracehound-workbench-dev-key-000"
).decode("ascii")

KNOWN_INSECURE_KEY_IDS = frozenset({"dev-k1", "dev", "default", "local", "test"})
KNOWN_INSECURE_KEYS = frozenset(
    {
        "",
        DEV_DEFAULT_ENCRYPTION_KEY_B64,
        base64.b64encode(b"\x00" * 32).decode("ascii"),
    }
)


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


def _split_csv_list(value: Any) -> Any:
    if isinstance(value, str):
        return [item.strip() for item in value.split(",") if item.strip()]
    return value


class AppConfig(BaseModel):
    environment: Literal["development", "staging", "production"] = "development"
    public_origin: str = "http://localhost:8081"
    allowed_origins: list[str] = Field(default_factory=lambda: ["http://localhost:8081"])
    log_level: str = "INFO"
    log_json: bool = True
    host: str = "0.0.0.0"
    port: int = 8001
    metrics_enabled: bool = True

    @field_validator("allowed_origins", mode="before")
    @classmethod
    def _coerce_origins(cls, v: Any) -> Any:
        return _split_csv_list(v)


class OktaConfig(BaseModel):
    issuer: str = ""
    client_id: str = ""
    client_secret: str = ""
    redirect_uri: str = "http://localhost:8081/v1/auth/callback"
    audience: str = "api://tracehound"
    scopes: list[str] = Field(
        default_factory=lambda: ["openid", "profile", "email", "offline_access", "groups"]
    )
    jwks_url: str = ""
    ca_bundle_path: str = ""

    @field_validator("scopes", mode="before")
    @classmethod
    def _coerce_scopes(cls, v: Any) -> Any:
        if isinstance(v, str):
            return [item.strip() for item in re.split(r"[,\s]+", v) if item.strip()]
        return v


class AuthConfig(BaseModel):
    mode: Literal["okta_bff", "none"] = "none"
    cookie_secure: bool = False
    cookie_name: str = "wb_session"
    csrf_cookie_name: str = "wb_csrf"
    idle_timeout_hours: int = 12
    absolute_timeout_hours: int = 168
    admin_groups: list[str] = Field(default_factory=lambda: ["workbench-admins"])
    dev_subject: str = "dev-user"
    dev_email: str = "dev@localhost"
    dev_display_name: str = "Local Developer"
    dev_groups: list[str] = Field(default_factory=lambda: ["workbench-admins"])
    okta: OktaConfig = Field(default_factory=OktaConfig)

    @field_validator("admin_groups", "dev_groups", mode="before")
    @classmethod
    def _coerce_groups(cls, v: Any) -> Any:
        return _split_csv_list(v)


class EncryptionConfig(BaseModel):
    active_key_id: str = "dev-k1"
    keys: dict[str, str] = Field(default_factory=lambda: {"dev-k1": ""})


class PostgresConfig(BaseModel):
    api_dsn: str = "postgresql://workbench:workbench@workbench-postgres:5432/workbench"
    worker_dsn: str = "postgresql://workbench:workbench@workbench-postgres:5432/workbench"
    pool_min_size: int = 2
    pool_max_size: int = 20
    connect_timeout_seconds: float = 10.0


class QdrantConfig(BaseModel):
    url: str = "http://qdrant:6333"
    api_key: str = ""
    collection_name: str = "workbench_room_artifacts"
    timeout_seconds: float = 30.0
    prefer_grpc: bool = False
    ca_bundle_path: str = ""


class StorageConfig(BaseModel):
    backend: Literal["s3", "local_fs"] = "s3"
    endpoint_url: str = "http://minio:9000"
    public_endpoint_url: str = "http://localhost:9000"
    bucket: str = "workbench-artifacts"
    region: str = "us-east-1"
    access_key_id: str = "minioadmin"
    secret_access_key: str = "minioadmin"
    addressing_style: Literal["path", "virtual"] = "path"
    ca_bundle_path: str = ""
    local_root_dir: str = ""
    default_room_quota_bytes: int = 2_147_483_648  # 2 GiB
    max_versions_per_artifact: int = 50
    soft_delete_retention_days: int = 30
    max_inline_bytes: int = 2_097_152  # 2 MiB
    max_text_bytes: int = 10_485_760  # 10 MiB
    max_image_bytes: int = 26_214_400  # 25 MiB
    max_pdf_bytes: int = 104_857_600  # 100 MiB


class TracehoundConfig(BaseModel):
    base_url: str = "http://api:8000"
    mcp_url: str = "http://api:8000/mcp"
    auth_mode: Literal["okta_passthrough", "api_key", "none"] = "none"
    api_key: str = ""
    ca_bundle_path: str = ""
    timeout_seconds: float = 30.0


class EmbeddingModelConfig(BaseModel):
    provider: Literal["openai_compatible", "gemini_ai_studio"] = "openai_compatible"
    base_url: str = "http://vllm:8000/v1"
    api_key: str = "EMPTY"
    model: str = "google/embeddinggemma-300m"
    dimensions: int = 768
    send_dimensions: bool = False
    truncate_dimensions: bool = True
    normalize_embeddings: bool = True
    batch_size: int = 64
    max_concurrency: int = 4
    timeout_seconds: float = 30.0
    verify_ssl: bool = True
    ca_bundle_path: str = ""
    client_cert_path: str = ""
    client_key_path: str = ""

    def fingerprint(self) -> str:
        """Stable fingerprint guarding Qdrant vector compatibility."""
        raw = (
            f"{self.provider}|{self.model}|{self.dimensions}|"
            f"{self.truncate_dimensions}|{self.normalize_embeddings}"
        )
        return hashlib.sha256(raw.encode("utf-8")).hexdigest()[:16]


class LLMModelConfig(BaseModel):
    provider: Literal["openai_compatible", "gemini_ai_studio"] = "openai_compatible"
    base_url: str = "http://vllm:8000/v1"
    api_key: str = "EMPTY"
    model: str = "Qwen/Qwen2.5-32B-Instruct"
    supports_vision: bool = False
    temperature: float = 0.2
    max_tokens: int = 4096
    max_concurrency: int = 8
    timeout_seconds: float = 120.0
    max_retries: int = 2
    verify_ssl: bool = True
    ca_bundle_path: str = ""
    client_cert_path: str = ""
    client_key_path: str = ""
    extra_body: dict[str, Any] = Field(default_factory=dict)


class ModelsConfig(BaseModel):
    embedding: EmbeddingModelConfig = Field(default_factory=EmbeddingModelConfig)
    llm: LLMModelConfig = Field(default_factory=LLMModelConfig)


class MCPConfig(BaseModel):
    require_https: bool = False
    allowed_domains: list[str] = Field(default_factory=lambda: ["api", "*.corp.internal"])
    allowed_ports: list[int] = Field(default_factory=lambda: [443, 8000])
    blocked_cidrs: list[str] = Field(default_factory=lambda: ["169.254.0.0/16", "fe80::/10"])
    allow_unauthenticated_custom: bool = False
    call_timeout_seconds: float = 30.0
    max_response_bytes: int = 2_097_152

    @field_validator("allowed_domains", "blocked_cidrs", mode="before")
    @classmethod
    def _coerce_str_lists(cls, v: Any) -> Any:
        return _split_csv_list(v)

    @field_validator("allowed_ports", mode="before")
    @classmethod
    def _coerce_ports(cls, v: Any) -> Any:
        if isinstance(v, str):
            return [int(item.strip()) for item in v.split(",") if item.strip()]
        return v


class DockerSandboxConfig(BaseModel):
    host: str = "http://docker-socket-proxy:2375"
    image: str = "tracehound-sandbox-runner:latest"
    internal_network: str = "workbench-sandbox-internal"


class SandboxConfig(BaseModel):
    enabled: bool = True
    backend: Literal["k8s_agent_sandbox", "k8s_pod", "docker"] = "docker"
    allow_docker_in_prod: bool = False
    namespace: str = "workbench-sandboxes"
    runtime_class: str = "gvisor"
    warm_pool_name: str = "workbench-sandbox-pool"
    idle_timeout_minutes: int = 20
    max_lifetime_minutes: int = 120
    max_per_user: int = 2
    max_global: int = 200
    runner_client_cert_path: str = ""
    runner_client_key_path: str = ""
    runner_ca_bundle_path: str = ""
    docker: DockerSandboxConfig = Field(default_factory=DockerSandboxConfig)


class WorkbenchSettings(BaseModel):
    app: AppConfig = Field(default_factory=AppConfig)
    auth: AuthConfig = Field(default_factory=AuthConfig)
    encryption: EncryptionConfig = Field(default_factory=EncryptionConfig)
    postgres: PostgresConfig = Field(default_factory=PostgresConfig)
    qdrant: QdrantConfig = Field(default_factory=QdrantConfig)
    storage: StorageConfig = Field(default_factory=StorageConfig)
    tracehound: TracehoundConfig = Field(default_factory=TracehoundConfig)
    models: ModelsConfig = Field(default_factory=ModelsConfig)
    mcp: MCPConfig = Field(default_factory=MCPConfig)
    sandbox: SandboxConfig = Field(default_factory=SandboxConfig)


def _is_valid_32byte_b64(raw: str) -> bool:
    if not raw:
        return False
    try:
        decoded = base64.b64decode(raw, validate=True)
    except (binascii.Error, ValueError):
        return False
    return len(decoded) == 32


def check_production_readiness(settings: WorkbenchSettings) -> list[str]:
    """Return a list of fatal production guardrail violations (§4.5).

    Returns an empty list in non-production environments or when all guardrails pass.
    """
    if settings.app.environment.lower() != "production":
        return []

    errors: list[str] = []

    if settings.auth.mode == "none":
        errors.append("auth.mode cannot be 'none' in production; configure 'okta_bff'.")

    if not settings.auth.cookie_secure:
        errors.append("auth.cookie_secure must be true in production.")

    if settings.auth.mode == "okta_bff":
        if not settings.auth.okta.issuer:
            errors.append("auth.okta.issuer is required in production.")
        if not settings.auth.okta.client_id:
            errors.append("auth.okta.client_id is required in production.")
        if not settings.auth.okta.client_secret:
            errors.append("auth.okta.client_secret is required in production.")

    if not settings.encryption.keys:
        errors.append("encryption.keys must not be empty in production.")
    elif not settings.encryption.active_key_id:
        errors.append("encryption.active_key_id must be set in production.")
    elif settings.encryption.active_key_id not in settings.encryption.keys:
        errors.append(
            f"encryption.active_key_id '{settings.encryption.active_key_id}' is missing "
            "from encryption.keys."
        )
    else:
        active_val = settings.encryption.keys[settings.encryption.active_key_id]
        if (
            settings.encryption.active_key_id in KNOWN_INSECURE_KEY_IDS
            or active_val in KNOWN_INSECURE_KEYS
        ):
            errors.append(
                "encryption.keys uses an empty or known development default key in production."
            )
        elif not _is_valid_32byte_b64(active_val):
            errors.append(
                "Active encryption key must be a valid base64-encoded 32-byte (256-bit) key."
            )

    if (
        settings.sandbox.enabled
        and settings.sandbox.backend == "docker"
        and not settings.sandbox.allow_docker_in_prod
    ):
        errors.append(
            "sandbox.backend cannot be 'docker' in production unless "
            "sandbox.allow_docker_in_prod is explicitly true."
        )

    if not settings.mcp.require_https:
        errors.append("mcp.require_https must be true in production.")

    if not settings.mcp.allowed_domains:
        errors.append("mcp.allowed_domains must not be empty in production.")

    if "*" in settings.app.allowed_origins:
        errors.append("app.allowed_origins must not contain '*' in production.")

    if settings.storage.backend != "s3":
        errors.append("storage.backend must be 's3' in production.")

    return errors


def validate_production_readiness(
    settings: WorkbenchSettings,
    *,
    raise_on_error: bool = True,
) -> list[str]:
    """Enforce §4.5 startup guardrails. Raises ConfigurationError when fail-fast triggers."""
    errors = check_production_readiness(settings)
    if errors and raise_on_error:
        joined = "; ".join(errors)
        raise ConfigurationError(
            f"Production readiness check failed: {joined}",
            code="PRODUCTION_GUARDRAIL_FAILED",
            details={"violations": errors},
        )
    return errors


def _resolve_config_file(config_path: Path | str | None) -> Path | None:
    if config_path is not None:
        candidate = Path(config_path)
        if candidate.is_dir():
            return candidate / "workbench.yaml"
        return candidate

    env_path = os.environ.get("WORKBENCH_CONFIG_PATH")
    if env_path:
        candidate = Path(env_path)
        if candidate.is_dir():
            return candidate / "workbench.yaml"
        return candidate

    env_dir = os.environ.get("WORKBENCH_CONFIG_DIR")
    if env_dir:
        return Path(env_dir) / "workbench.yaml"

    for default_candidate in (
        Path("config/workbench.yaml"),
        Path("workbench/config/workbench.yaml"),
    ):
        if default_candidate.exists():
            return default_candidate
    return None


def load_settings(config_path: Path | str | None = None) -> WorkbenchSettings:
    """Load WorkbenchSettings from YAML with ${VAR:-default} interpolation."""
    resolved = _resolve_config_file(config_path)
    if resolved is None or not resolved.exists():
        if config_path is not None:
            raise ConfigurationError(
                f"Workbench configuration file not found: {resolved}",
                code="CONFIG_NOT_FOUND",
            )
        return WorkbenchSettings()

    raw = yaml.safe_load(resolved.read_text(encoding="utf-8")) or {}
    if not isinstance(raw, dict):
        raise ConfigurationError(
            f"Workbench configuration root must be a YAML mapping: {resolved}",
            code="CONFIG_INVALID",
        )
    interpolated = _interpolate_env(raw)
    return WorkbenchSettings.model_validate(interpolated)
