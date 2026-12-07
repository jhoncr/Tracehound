"""Step-0 Canonical Version-Locked Gateway Wire Contracts (TRD §7.1).

Mirrors `workbench/web/src/types/api.ts` and `workbench/web/src/types/contracts.ts`
so Python gateway payloads and TypeScript SPA contracts stay strictly aligned.
"""

from __future__ import annotations

from typing import Annotated, Literal, TypeAlias

from pydantic import BaseModel, Field

from workbench_gateway.search.base import (
    DocumentChunk,
    DocumentContextResponse,
    SearchAnswerCitation,
    SearchAnswerRequest,
    SearchAnswerResponse,
    SearchCapabilitiesResponse,
    SearchFeedbackRequest,
    SearchFeedbackResponse,
    SearchHit,
    SearchQueryRequest,
    SearchQueryResponse,
    SearchSnippet,
    SearchSourceInfo,
)

WIRE_CONTRACT_VERSION = "1.0"


# ---------------------------------------------------------------------------
# Gateway Catalog & Capabilities (/gw/catalog)
# ---------------------------------------------------------------------------


class CatalogAppConfig(BaseModel):
    """Public UI bootstrap settings from catalog.yaml."""

    name: str = "AI Workbench"
    token_portal_url: str = ""
    token_portal_label: str = "Get your personal API token"
    pyodide_base_url: str = "/assets/pyodide/"
    default_token_ttl_days: int = Field(default=7, ge=1, le=365)


class ModelCapabilities(BaseModel):
    """Default capability flags for discovered LLM models (conservative fallbacks)."""

    context_window: int = 32768
    default_max_tokens: int = 4096
    supports_vision: bool = False
    supports_tools: bool = False
    supports_reasoning: bool = False
    supports_stream_usage: bool = False


ModelDefaultCapabilities = ModelCapabilities


class ModelCapabilityOverride(ModelCapabilities):
    """Per-model capability overrides from catalog.yaml."""

    id: str
    display_name: str | None = None
    recommended: bool = False


class CatalogModelsConfig(BaseModel):
    """Model defaults and per-model capability overrides."""

    default_capabilities: ModelCapabilities = Field(default_factory=ModelCapabilities)
    overrides: list[ModelCapabilityOverride] = Field(default_factory=list)


class RoomTemplate(BaseModel):
    """Starter room template shipped in catalog.yaml."""

    id: str
    name: str
    description: str
    icon: str | None = None
    default_search_scope: list[str] = Field(default_factory=list)
    enabled_skill_slugs: list[str] = Field(default_factory=list)
    system_instructions: str = ""


class OrgSkillFileEntry(BaseModel):
    """Lightweight manifest entry for a bundled org skill file (lazy-loaded on demand)."""

    relative_path: str
    size_bytes: int = Field(ge=0)
    mime_type: str
    executable_in_pyodide: bool = False


class OrgSkill(BaseModel):
    """Public org-curated skill entry returned in /gw/catalog."""

    slug: str
    name: str
    description: str
    tags: list[str] = Field(default_factory=list)
    body_markdown: str = ""
    files: list[OrgSkillFileEntry] = Field(default_factory=list)


class OrgMcpServerPublic(BaseModel):
    """Browser-safe org MCP entry (strictly omits server-side target URL)."""

    id: str
    name: str
    description: str
    auth_mode: Literal["none", "user_bearer"]
    trust_readonly_hint: bool
    auto_approve_tools: list[str] = Field(default_factory=list)


PublicOrgMcpServer = OrgMcpServerPublic
OrgMcpServer = OrgMcpServerPublic


class McpPolicyResponse(BaseModel):
    """Public custom-MCP policy flags surfaced to the SPA."""

    allow_custom_urls: bool
    allowed_domains: list[str]
    allowed_ports: list[int]
    require_https: bool


class GatewayCatalogResponse(BaseModel):
    """Exact payload returned by GET /gw/catalog matching contracts.ts & api.ts."""

    app: CatalogAppConfig
    models: CatalogModelsConfig
    room_templates: list[RoomTemplate] = Field(default_factory=list)
    skills: list[OrgSkill] = Field(default_factory=list)
    mcp_servers: list[OrgMcpServerPublic] = Field(default_factory=list)
    mcp_policy: McpPolicyResponse


CatalogResponse = GatewayCatalogResponse


# ---------------------------------------------------------------------------
# Normalized Enterprise Search (/gw/search/*) & Answer Stream Events
# ---------------------------------------------------------------------------

NormalizedSearchRequest = SearchQueryRequest
NormalizedSearchResponse = SearchQueryResponse
NormalizedDocumentResponse = DocumentContextResponse


class SearchAnswerCitationsEvent(BaseModel):
    """SSE `citations` event payload for POST /gw/search/answer."""

    event: Literal["citations"] = "citations"
    citations: list[SearchAnswerCitation] = Field(default_factory=list)


class SearchAnswerDeltaEvent(BaseModel):
    """SSE `delta` event payload for POST /gw/search/answer."""

    event: Literal["delta"] = "delta"
    text: str


class SearchAnswerErrorEvent(BaseModel):
    """SSE `error` event payload for POST /gw/search/answer."""

    event: Literal["error"] = "error"
    detail: str


class SearchAnswerDoneEvent(BaseModel):
    """SSE `done` event payload for POST /gw/search/answer."""

    event: Literal["done"] = "done"
    ok: bool = True
    answer: str | None = None
    model: str | None = None
    took_ms: float | None = None


SearchAnswerStreamEvent: TypeAlias = Annotated[
    SearchAnswerCitationsEvent
    | SearchAnswerDeltaEvent
    | SearchAnswerErrorEvent
    | SearchAnswerDoneEvent,
    Field(discriminator="event"),
]

__all__ = [
    "WIRE_CONTRACT_VERSION",
    "CatalogAppConfig",
    "CatalogModelsConfig",
    "CatalogResponse",
    "DocumentChunk",
    "DocumentContextResponse",
    "GatewayCatalogResponse",
    "McpPolicyResponse",
    "ModelCapabilities",
    "ModelCapabilityOverride",
    "ModelDefaultCapabilities",
    "NormalizedDocumentResponse",
    "NormalizedSearchRequest",
    "NormalizedSearchResponse",
    "OrgMcpServer",
    "OrgMcpServerPublic",
    "OrgSkill",
    "OrgSkillFileEntry",
    "PublicOrgMcpServer",
    "RoomTemplate",
    "SearchAnswerCitation",
    "SearchAnswerCitationsEvent",
    "SearchAnswerDeltaEvent",
    "SearchAnswerDoneEvent",
    "SearchAnswerErrorEvent",
    "SearchAnswerRequest",
    "SearchAnswerResponse",
    "SearchAnswerStreamEvent",
    "SearchCapabilitiesResponse",
    "SearchFeedbackRequest",
    "SearchFeedbackResponse",
    "SearchHit",
    "SearchQueryRequest",
    "SearchQueryResponse",
    "SearchSnippet",
    "SearchSourceInfo",
]
