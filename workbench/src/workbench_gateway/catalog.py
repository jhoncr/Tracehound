"""Read-only loader for workbench/config/catalog.yaml.

Exposes GatewayCatalogResponse to the SPA while keeping internal catalog MCP
server target URLs strictly server-side.
"""

from __future__ import annotations

from collections.abc import Mapping
from pathlib import Path
from typing import Literal

from pydantic import BaseModel, Field

from workbench_gateway.config import GatewayConfig, MCPConfig, load_yaml_with_env


class CatalogAppConfig(BaseModel):
    name: str = "AI Workbench"
    token_portal_url: str = ""
    token_portal_label: str = "Get your personal API token"
    pyodide_base_url: str = "/assets/pyodide/"
    default_token_ttl_days: int = Field(default=7, ge=1, le=365)


class ModelDefaultCapabilities(BaseModel):
    context_window: int = 32768
    default_max_tokens: int = 4096
    supports_vision: bool = False
    supports_tools: bool = False
    supports_reasoning: bool = False


class ModelCapabilityOverride(BaseModel):
    id: str
    display_name: str | None = None
    context_window: int = 32768
    default_max_tokens: int = 4096
    supports_vision: bool = False
    supports_tools: bool = False
    supports_reasoning: bool = False
    recommended: bool = False


class CatalogModelsConfig(BaseModel):
    default_capabilities: ModelDefaultCapabilities = Field(
        default_factory=ModelDefaultCapabilities
    )
    overrides: list[ModelCapabilityOverride] = Field(default_factory=list)


class RoomTemplate(BaseModel):
    id: str
    name: str
    description: str
    icon: str | None = None
    default_search_scope: list[str] = Field(default_factory=list)
    enabled_skill_slugs: list[str] = Field(default_factory=list)
    system_instructions: str = ""


class OrgSkill(BaseModel):
    slug: str
    name: str
    description: str
    tags: list[str] = Field(default_factory=list)
    body_markdown: str = ""


class CatalogMcpServerConfig(BaseModel):
    """Server-side catalog MCP entry including internal URL (never sent to browser)."""

    id: str
    name: str
    description: str = ""
    url: str
    auth_mode: Literal["none", "user_bearer"] = "none"
    trust_readonly_hint: bool = False
    auto_approve_tools: list[str] = Field(default_factory=list)


class PublicOrgMcpServer(BaseModel):
    """Browser-safe org MCP entry (strictly omits target URL)."""

    id: str
    name: str
    description: str
    auth_mode: Literal["none", "user_bearer"]
    trust_readonly_hint: bool
    auto_approve_tools: list[str] = Field(default_factory=list)


class McpPolicyResponse(BaseModel):
    allow_custom_urls: bool
    allowed_domains: list[str]
    allowed_ports: list[int]
    require_https: bool


class GatewayCatalogResponse(BaseModel):
    """Exact payload returned by GET /gw/catalog matching contracts.ts."""

    app: CatalogAppConfig
    models: CatalogModelsConfig
    room_templates: list[RoomTemplate] = Field(default_factory=list)
    skills: list[OrgSkill] = Field(default_factory=list)
    mcp_servers: list[PublicOrgMcpServer] = Field(default_factory=list)
    mcp_policy: McpPolicyResponse


class CatalogFileSchema(BaseModel):
    app: CatalogAppConfig = Field(default_factory=CatalogAppConfig)
    models: CatalogModelsConfig = Field(default_factory=CatalogModelsConfig)
    room_templates: list[RoomTemplate] = Field(default_factory=list)
    skills: list[OrgSkill] = Field(default_factory=list)
    mcp_servers: list[CatalogMcpServerConfig] = Field(default_factory=list)


class LoadedCatalog:
    """Immutable in-memory catalog holding server-side MCP URLs and public projection."""

    def __init__(self, schema: CatalogFileSchema) -> None:
        self._schema = schema
        self._mcp_servers_by_id: dict[str, CatalogMcpServerConfig] = {
            server.id: server for server in schema.mcp_servers
        }

    @property
    def schema(self) -> CatalogFileSchema:
        return self._schema

    def get_mcp_server(self, server_id: str) -> CatalogMcpServerConfig | None:
        return self._mcp_servers_by_id.get(server_id)

    def to_public_response(self, mcp_config: MCPConfig) -> GatewayCatalogResponse:
        public_servers = [
            PublicOrgMcpServer(
                id=s.id,
                name=s.name,
                description=s.description,
                auth_mode=s.auth_mode,
                trust_readonly_hint=s.trust_readonly_hint,
                auto_approve_tools=list(s.auto_approve_tools),
            )
            for s in self._schema.mcp_servers
        ]
        return GatewayCatalogResponse(
            app=self._schema.app,
            models=self._schema.models,
            room_templates=list(self._schema.room_templates),
            skills=list(self._schema.skills),
            mcp_servers=public_servers,
            mcp_policy=McpPolicyResponse(
                allow_custom_urls=mcp_config.allow_custom_urls,
                allowed_domains=list(mcp_config.allowed_domains),
                allowed_ports=list(mcp_config.allowed_ports),
                require_https=mcp_config.require_https,
            ),
        )


def load_catalog(
    path: str | Path | None = None,
    *,
    gateway_config: GatewayConfig | None = None,
    env: Mapping[str, str] | None = None,
) -> LoadedCatalog:
    """Load catalog.yaml with ${VAR:-default} interpolation; defaults to empty catalog if omitted."""
    catalog_path: Path | None = None
    if path is not None:
        catalog_path = Path(path)
    elif gateway_config is not None:
        catalog_path = gateway_config.resolve_path(gateway_config.server.catalog_path)
    else:
        for candidate in (Path("./config/catalog.yaml"), Path("./workbench/config/catalog.yaml")):
            if candidate.is_file():
                catalog_path = candidate
                break

    if catalog_path is None or not catalog_path.is_file():
        if path is not None:
            raise FileNotFoundError(f"Catalog file not found: {catalog_path}")
        return LoadedCatalog(CatalogFileSchema())

    data = load_yaml_with_env(catalog_path, env=env)
    return LoadedCatalog(CatalogFileSchema.model_validate(data))
