# mypy: disable-error-code="import-untyped"
"""Configuration loader with ${VAR:-default} env interpolation for workbench-gateway."""

from __future__ import annotations

import os
import re
from collections.abc import Mapping
from pathlib import Path
from typing import Any, Literal

import yaml
from pydantic import BaseModel, Field, field_validator

_ENV_PATTERN = re.compile(r"\$\{([A-Za-z_][A-Za-z0-9_]*)(?:(:-|-)([^}]*))?\}")


def interpolate_env_str(value: str, env: Mapping[str, str] | None = None) -> str:
    """Interpolate ${VAR}, ${VAR:-default}, and ${VAR-default} expressions in a string."""
    lookup = os.environ if env is None else env

    def _replace(match: re.Match[str]) -> str:
        var_name = match.group(1)
        operator = match.group(2)
        default_val = match.group(3) if match.group(3) is not None else ""
        if operator == ":-":
            raw = lookup.get(var_name)
            return default_val if (raw is None or raw == "") else raw
        if operator == "-":
            return lookup.get(var_name, default_val)
        return lookup.get(var_name, "")

    return _ENV_PATTERN.sub(_replace, value)


def interpolate_env_data(data: Any, env: Mapping[str, str] | None = None) -> Any:
    """Recursively interpolate environment expressions across parsed YAML structures."""
    if isinstance(data, str):
        return interpolate_env_str(data, env)
    if isinstance(data, list):
        return [interpolate_env_data(item, env) for item in data]
    if isinstance(data, dict):
        return {k: interpolate_env_data(v, env) for k, v in data.items()}
    return data


def load_yaml_with_env(path: Path, env: Mapping[str, str] | None = None) -> dict[str, Any]:
    """Load a YAML file and recursively apply ${VAR:-default} interpolation."""
    raw_text = path.read_text(encoding="utf-8")
    parsed = yaml.safe_load(raw_text)
    if parsed is None:
        return {}
    if not isinstance(parsed, dict):
        raise ValueError(f"Expected YAML mapping at top level of {path}")
    result = interpolate_env_data(parsed, env)
    assert isinstance(result, dict)
    return result


class ServerConfig(BaseModel):
    host: str = "0.0.0.0"
    port: int = Field(default=8080, ge=1, le=65535)
    static_dir: str = "./web/dist"
    catalog_path: str = "./config/catalog.yaml"
    log_level: str = "INFO"
    json_logs: bool = True


class LLMConfig(BaseModel):
    base_url: str = "http://127.0.0.1:8001"
    connect_timeout_seconds: float = Field(default=10.0, gt=0)
    read_timeout_seconds: float = Field(default=240.0, gt=0)
    max_body_bytes: int = Field(default=20_971_520, ge=1024)
    max_connections: int = Field(default=200, ge=1)
    max_keepalive_connections: int = Field(default=50, ge=0)

    @field_validator("base_url")
    @classmethod
    def _strip_trailing_slash(cls, v: str) -> str:
        return v.strip().rstrip("/")


class SearchAuthConfig(BaseModel):
    mode: Literal["none", "static_api_key", "user_bearer_passthrough"] = "none"
    api_key: str = ""


class SearchConfig(BaseModel):
    provider: Literal["tracehound", "none"] = "tracehound"
    display_name: str = "Enterprise Search"
    base_url: str = "http://127.0.0.1:8000"
    timeout_seconds: float = Field(default=15.0, gt=0)
    answer_timeout_seconds: float = Field(default=120.0, gt=0)
    max_body_bytes: int = Field(default=262_144, ge=1024)
    auth: SearchAuthConfig = Field(default_factory=SearchAuthConfig)

    @field_validator("base_url")
    @classmethod
    def _strip_trailing_slash(cls, v: str) -> str:
        return v.strip().rstrip("/")


class MCPConfig(BaseModel):
    allow_custom_urls: bool = False
    require_https: bool = True
    allowed_domains: list[str] = Field(default_factory=lambda: ["*.corp.internal"])
    allowed_ports: list[int] = Field(default_factory=lambda: [443])
    allowed_private_cidrs: list[str] = Field(
        default_factory=lambda: ["10.0.0.0/8", "172.16.0.0/12", "192.168.0.0/16"]
    )
    blocked_cidrs: list[str] = Field(default_factory=lambda: ["10.96.0.0/12"])
    timeout_seconds: float = Field(default=30.0, gt=0)
    max_request_bytes: int = Field(default=2_097_152, ge=1024)
    max_response_bytes: int = Field(default=2_097_152, ge=1024)
    max_concurrent_sse_per_client: int = Field(default=4, ge=1)


class SecurityConfig(BaseModel):
    allowed_origins: list[str] = Field(default_factory=list)
    trust_x_forwarded_for: bool = False
    trusted_proxies: list[str] = Field(
        default_factory=lambda: [
            "127.0.0.1/32",
            "10.0.0.0/8",
            "172.16.0.0/12",
            "192.168.0.0/16",
        ]
    )
    rate_limit_rpm_per_ip: int = Field(default=180, ge=0)
    rate_limit_rpm_per_client: int = Field(default=120, ge=0)
    max_concurrent_sse_per_ip: int = Field(default=16, ge=1)
    ca_bundle_path: str = ""
    pyodide_asset_prefix: str = "/assets/pyodide/"

    @field_validator("pyodide_asset_prefix")
    @classmethod
    def _normalize_pyodide_prefix(cls, v: str) -> str:
        cleaned = v.strip() or "/assets/pyodide/"
        if not cleaned.startswith("/"):
            cleaned = "/" + cleaned
        if not cleaned.endswith("/"):
            cleaned = cleaned + "/"
        return cleaned


class GatewayConfig(BaseModel):
    server: ServerConfig = Field(default_factory=ServerConfig)
    llm: LLMConfig = Field(default_factory=LLMConfig)
    search: SearchConfig = Field(default_factory=SearchConfig)
    mcp: MCPConfig = Field(default_factory=MCPConfig)
    security: SecurityConfig = Field(default_factory=SecurityConfig)
    config_base_dir: Path | None = Field(default=None, exclude=True)

    def resolve_path(self, raw_path: str) -> Path:
        """Resolve a relative path against CWD first, then against the gateway config root."""
        candidate = Path(raw_path)
        if candidate.is_absolute() or candidate.exists():
            return candidate
        if self.config_base_dir is not None:
            for base in (self.config_base_dir, self.config_base_dir.parent):
                alt = (base / candidate).resolve()
                if alt.exists():
                    return alt
        return candidate


def _discover_default_config_path() -> Path | None:
    env_path = os.environ.get("WORKBENCH_CONFIG_PATH", "").strip()
    if env_path:
        return Path(env_path)
    for candidate in (Path("./config/gateway.yaml"), Path("./workbench/config/gateway.yaml")):
        if candidate.is_file():
            return candidate
    return None


def load_gateway_config(
    path: str | Path | None = None,
    *,
    env: Mapping[str, str] | None = None,
) -> GatewayConfig:
    """Load GatewayConfig from YAML with ${VAR:-default} env interpolation."""
    explicit = path is not None
    config_path = Path(path) if path is not None else _discover_default_config_path()
    if config_path is None:
        return GatewayConfig()
    if not config_path.is_file():
        if explicit or os.environ.get("WORKBENCH_CONFIG_PATH"):
            raise FileNotFoundError(f"Gateway config file not found: {config_path}")
        return GatewayConfig()

    data = load_yaml_with_env(config_path, env=env)
    cfg = GatewayConfig.model_validate(data)
    cfg.config_base_dir = config_path.resolve().parent
    return cfg
