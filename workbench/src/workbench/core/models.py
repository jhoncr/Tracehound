from __future__ import annotations

import hashlib
import json
from datetime import datetime, timezone
from typing import Any, Literal
from uuid import UUID, uuid4

from pydantic import BaseModel, ConfigDict, Field

RoomRole = Literal["owner", "editor", "viewer"]
GroupGrantRole = Literal["editor", "viewer"]
RoomVisibility = Literal["private", "org_wide"]
SkillVisibility = Literal["private", "group", "org_wide"]
MCPTransport = Literal["streamable_http", "sse"]
MCPAuthMode = Literal["okta_passthrough", "user_secret", "none"]
MCPVisibility = Literal["private", "org_wide"]
ArtifactKind = Literal[
    "text", "markdown", "code", "json", "csv", "log", "html", "svg", "pdf", "image"
]
UploadStatus = Literal["pending", "completing", "uploaded", "failed", "expired"]
ProcessingStatus = Literal["queued", "processing", "ready", "failed", "skipped"]
JobType = Literal["extract_pdf", "generate_thumb", "index_text", "delete_vectors"]
JobStatus = Literal["queued", "running", "completed", "failed", "dead_letter"]
MessageRole = Literal["user", "assistant", "tool", "system"]
MessageStatus = Literal["streaming", "awaiting_approval", "completed", "cancelled", "failed"]
ApprovalStatus = Literal["pending", "approved", "denied", "expired", "executed"]
SandboxBackend = Literal["k8s_agent_sandbox", "k8s_pod", "docker"]
SandboxStatus = Literal["claiming", "active", "terminating", "terminated"]


def utcnow() -> datetime:
    return datetime.now(timezone.utc)


def canonical_json(data: Any) -> str:
    """Deterministic JSON serialization used for HITL approval argument hashing."""
    return json.dumps(data, sort_keys=True, separators=(",", ":"), ensure_ascii=False)


def compute_arguments_sha256(arguments: dict[str, Any]) -> str:
    """Compute SHA-256 hex digest of canonical JSON tool arguments (§6.2)."""
    return hashlib.sha256(canonical_json(arguments).encode("utf-8")).hexdigest()


class DomainModel(BaseModel):
    model_config = ConfigDict(from_attributes=True, populate_by_name=True)


# --- 1. Identity & BFF Sessions ---


class UserProfile(DomainModel):
    subject: str
    email: str
    display_name: str = ""
    last_seen_at: datetime = Field(default_factory=utcnow)
    created_at: datetime = Field(default_factory=utcnow)


class AuthenticatedUser(DomainModel):
    """Caller identity resolved by auth middleware for every authenticated request."""

    subject: str
    email: str
    display_name: str = ""
    groups: list[str] = Field(default_factory=list)
    is_admin: bool = False
    session_id: UUID | None = None
    csrf_token: str = ""
    auth_mode: Literal["okta_bff", "none"] = "none"


class OIDCAuthStateRecord(DomainModel):
    state_hash: str
    nonce: str
    encrypted_pkce_verifier: bytes
    key_id: str
    return_to: str = "/"
    expires_at: datetime
    created_at: datetime = Field(default_factory=utcnow)


class SessionRecord(DomainModel):
    id: UUID = Field(default_factory=uuid4)
    token_hash: str
    user_subject: str
    csrf_token: str
    groups_snapshot: list[str] = Field(default_factory=list)
    is_admin: bool = False
    encrypted_tokens: bytes
    key_id: str
    access_token_expires_at: datetime
    refresh_locked_until: datetime | None = None
    idle_expires_at: datetime
    absolute_expires_at: datetime
    revoked_at: datetime | None = None
    created_at: datetime = Field(default_factory=utcnow)
    last_seen_at: datetime = Field(default_factory=utcnow)


class AuthenticatedSession(DomainModel):
    """Returned by AuthProvider.handle_callback() after creating a BFF session."""

    session: SessionRecord
    raw_session_token: str
    user: UserProfile
    return_to: str = "/"


# --- 2. Rooms, RBAC & Pinned Tracehound Docs ---


class RoomRecord(DomainModel):
    id: UUID = Field(default_factory=uuid4)
    name: str
    description: str = ""
    system_instructions: str = ""
    default_search_scope: dict[str, Any] = Field(default_factory=dict)
    owner_subject: str
    visibility: RoomVisibility = "private"
    storage_quota_bytes: int = 2_147_483_648
    storage_used_bytes: int = 0
    storage_reserved_bytes: int = 0
    archived_at: datetime | None = None
    deleted_at: datetime | None = None
    created_at: datetime = Field(default_factory=utcnow)
    updated_at: datetime = Field(default_factory=utcnow)


class RoomMemberRecord(DomainModel):
    room_id: UUID
    user_subject: str
    role: RoomRole
    added_by: str
    created_at: datetime = Field(default_factory=utcnow)
    email: str | None = None
    display_name: str | None = None


class RoomGroupGrantRecord(DomainModel):
    room_id: UUID
    okta_group: str
    role: GroupGrantRole
    added_by: str
    created_at: datetime = Field(default_factory=utcnow)


class RoomPinnedDocRecord(DomainModel):
    id: UUID = Field(default_factory=uuid4)
    room_id: UUID
    parent_doc_id: str
    title: str
    source_type: str
    url: str
    note: str = ""
    pinned_by: str
    pinned_at: datetime = Field(default_factory=utcnow)


class RoomSummary(DomainModel):
    id: UUID
    name: str
    description: str = ""
    owner_subject: str
    visibility: RoomVisibility = "private"
    effective_role: RoomRole
    storage_quota_bytes: int = 2_147_483_648
    storage_used_bytes: int = 0
    archived_at: datetime | None = None
    created_at: datetime
    updated_at: datetime


class RoomDetail(RoomSummary):
    system_instructions: str = ""
    default_search_scope: dict[str, Any] = Field(default_factory=dict)
    storage_reserved_bytes: int = 0
    member_count: int = 0
    enabled_skill_ids: list[UUID] = Field(default_factory=list)
    enabled_mcp_server_ids: list[UUID] = Field(default_factory=list)


# --- 3. Multi-Turn Chats, Messages, Citations, SSE & HITL Approvals ---


class Citation(DomainModel):
    index: int
    source: Literal["tracehound", "room_artifact"]
    title: str
    parent_doc_id: str | None = None
    url: str | None = None
    artifact_id: UUID | None = None
    version: int | None = None
    page_number: int | None = None
    snippet: str = ""


class ChatRecord(DomainModel):
    id: UUID = Field(default_factory=uuid4)
    room_id: UUID
    title: str = "New Chat"
    created_by: str
    active_turn_id: UUID | None = None
    cancel_requested: bool = False
    created_at: datetime = Field(default_factory=utcnow)
    updated_at: datetime = Field(default_factory=utcnow)


class ChatMessageRecord(DomainModel):
    id: UUID = Field(default_factory=uuid4)
    chat_id: UUID
    seq: int
    role: MessageRole
    content: str = ""
    status: MessageStatus = "completed"
    model: str | None = None
    tool_calls: list[dict[str, Any]] = Field(default_factory=list)
    citations: list[dict[str, Any]] = Field(default_factory=list)
    attached_artifact_ids: list[str] = Field(default_factory=list)
    produced_artifact_ids: list[str] = Field(default_factory=list)
    created_by: str
    created_at: datetime = Field(default_factory=utcnow)


class ToolApprovalRecord(DomainModel):
    id: UUID = Field(default_factory=uuid4)
    chat_id: UUID
    message_id: UUID
    room_id: UUID
    user_subject: str
    tool_call_id: str
    mcp_server_id: UUID
    tool_name: str
    arguments_json: dict[str, Any] = Field(default_factory=dict)
    arguments_sha256: str
    status: ApprovalStatus = "pending"
    decided_at: datetime | None = None
    expires_at: datetime
    created_at: datetime = Field(default_factory=utcnow)


class SSEEvent(DomainModel):
    """Concrete SSE wire event envelope (§6.3)."""

    id: int
    event: Literal[
        "turn_started",
        "text_delta",
        "tool_call",
        "tool_result",
        "sandbox_output",
        "approval_required",
        "citation",
        "artifact_created",
        "artifact_updated",
        "turn_completed",
        "error",
    ]
    data: dict[str, Any] = Field(default_factory=dict)

    def format_sse(self) -> str:
        payload = json.dumps(self.data, default=str, ensure_ascii=False)
        return f"id: {self.id}\nevent: {self.event}\ndata: {payload}\n\n"


# --- 4. Room Artifacts, Versions, Processing Jobs & Vector Search ---


class ArtifactRecord(DomainModel):
    id: UUID = Field(default_factory=uuid4)
    room_id: UUID
    name: str
    mime_type: str
    kind: ArtifactKind
    current_version: int = 0
    size_bytes: int = 0
    created_by: str
    deleted_at: datetime | None = None
    created_at: datetime = Field(default_factory=utcnow)
    updated_at: datetime = Field(default_factory=utcnow)


class ArtifactVersionRecord(DomainModel):
    id: UUID = Field(default_factory=uuid4)
    artifact_id: UUID
    room_id: UUID
    version: int
    pending_key: str | None = None
    storage_key: str | None = None
    thumb_key: str | None = None
    extracted_key: str | None = None
    content_sha256: str | None = None
    expected_size_bytes: int
    expected_mime_type: str
    size_bytes: int = 0
    page_count: int | None = None
    extraction_truncated: bool = False
    upload_status: UploadStatus = "pending"
    processing_status: ProcessingStatus = "queued"
    change_summary: str = ""
    created_by: str
    upload_expires_at: datetime | None = None
    created_at: datetime = Field(default_factory=utcnow)


class ProcessingJobRecord(DomainModel):
    id: int
    room_id: UUID
    artifact_id: UUID
    artifact_version_id: UUID | None = None
    job_type: JobType
    priority: int = 0
    status: JobStatus = "queued"
    attempts: int = 0
    max_attempts: int = 3
    run_after: datetime = Field(default_factory=utcnow)
    locked_by: str | None = None
    locked_at: datetime | None = None
    lease_expires_at: datetime | None = None
    error: str | None = None
    created_at: datetime = Field(default_factory=utcnow)
    started_at: datetime | None = None
    completed_at: datetime | None = None


class PresignedPut(DomainModel):
    """Returned by BlobStore.presign_put() (§10.1)."""

    url: str
    required_headers: dict[str, str] = Field(default_factory=dict)
    expires_at: datetime


class ObjectMetadata(DomainModel):
    """Returned by BlobStore.head_object() (§10.1)."""

    key: str
    content_length: int
    content_type: str = "application/octet-stream"
    etag: str | None = None
    last_modified: datetime | None = None


class ArtifactChunk(DomainModel):
    """Chunk unit indexed into Qdrant workbench_room_artifacts (§5.4, §10.1)."""

    chunk_index: int
    text: str
    dense_vector: list[float] | None = None
    sparse_indices: list[int] | None = None
    sparse_values: list[float] | None = None
    page_number: int | None = None
    artifact_name: str = ""
    kind: ArtifactKind = "text"


class RoomSearchHit(DomainModel):
    """Room-scoped search hit returned by RoomVectorStore.search() (§10.1)."""

    room_id: UUID
    artifact_id: UUID
    version: int
    chunk_index: int
    page_number: int | None = None
    artifact_name: str = ""
    text: str
    score: float


# --- 5. Skills (SKILL.md) & Version History ---


class ParsedSkill(DomainModel):
    slug: str
    name: str
    description: str
    body_markdown: str
    tags: list[str] = Field(default_factory=list)
    allowed_tools: list[str] = Field(default_factory=list)


class SkillRecord(DomainModel):
    id: UUID = Field(default_factory=uuid4)
    slug: str
    name: str
    description: str
    body_markdown: str
    tags: list[str] = Field(default_factory=list)
    allowed_tools: list[str] = Field(default_factory=list)
    owner_subject: str
    visibility: SkillVisibility = "private"
    is_org_curated: bool = False
    current_version: int = 1
    created_at: datetime = Field(default_factory=utcnow)
    updated_at: datetime = Field(default_factory=utcnow)


class SkillVersionRecord(DomainModel):
    id: UUID = Field(default_factory=uuid4)
    skill_id: UUID
    version: int
    raw_skill_markdown: str
    description: str
    body_markdown: str
    change_summary: str = ""
    created_by: str
    created_at: datetime = Field(default_factory=utcnow)


class SkillGroupGrantRecord(DomainModel):
    skill_id: UUID
    okta_group: str


# --- 6. Internal MCP Servers & Per-User Encrypted Credentials ---


class MCPToolPolicy(DomainModel):
    auto_approve_tools: list[str] = Field(default_factory=list)
    trust_readonly_hint: bool = False


class MCPServerRecord(DomainModel):
    id: UUID = Field(default_factory=uuid4)
    slug: str | None = None
    name: str
    url: str
    transport: MCPTransport = "streamable_http"
    auth_mode: MCPAuthMode = "user_secret"
    visibility: MCPVisibility = "private"
    owner_subject: str
    is_org_catalog: bool = False
    is_builtin_tracehound: bool = False
    tool_policy: MCPToolPolicy = Field(default_factory=MCPToolPolicy)
    created_at: datetime = Field(default_factory=utcnow)
    updated_at: datetime = Field(default_factory=utcnow)


class UserMCPCredentialRecord(DomainModel):
    user_subject: str
    mcp_server_id: UUID
    encrypted_token: bytes
    key_id: str
    updated_at: datetime = Field(default_factory=utcnow)


class CallerMCPAuth(DomainModel):
    """Per-request caller credentials resolved for an MCP invocation."""

    user_subject: str
    okta_access_token: str | None = None
    user_secret: str | None = None
    tracehound_api_key: str | None = None


class MCPToolSpec(DomainModel):
    server_id: UUID
    server_name: str
    name: str
    description: str = ""
    input_schema: dict[str, Any] = Field(default_factory=dict)
    read_only_hint: bool = False


class MCPToolResult(DomainModel):
    tool_name: str
    is_error: bool = False
    content_text: str = ""
    structured_content: dict[str, Any] | None = None
    truncated: bool = False


# --- 7. Ephemeral Sandbox Sessions & Audit Log ---


class SandboxSessionRecord(DomainModel):
    id: UUID = Field(default_factory=uuid4)
    room_id: UUID
    chat_id: UUID
    user_subject: str
    session_id: UUID | None = None
    backend: SandboxBackend
    pod_or_container_id: str
    runner_endpoint: str
    encrypted_runner_token: bytes
    key_id: str
    status: SandboxStatus = "claiming"
    last_active_at: datetime = Field(default_factory=utcnow)
    idle_expires_at: datetime
    max_expires_at: datetime
    created_at: datetime = Field(default_factory=utcnow)


class SandboxHandle(DomainModel):
    sandbox_id: UUID
    room_id: UUID
    chat_id: UUID
    user_subject: str
    backend: SandboxBackend
    pod_or_container_id: str
    runner_endpoint: str
    runner_token: str


class SandboxExecEvent(DomainModel):
    stream: Literal["stdout", "stderr", "exit"]
    chunk: str = ""
    exit_code: int | None = None
    timed_out: bool = False
    truncated: bool = False


class SandboxFileInfo(DomainModel):
    path: str
    size_bytes: int
    sha256: str = ""


class AuditLogRecord(DomainModel):
    id: int
    actor_subject: str
    action: str
    resource_type: str
    resource_id: str
    metadata: dict[str, Any] = Field(default_factory=dict)
    request_id: str | None = None
    created_at: datetime = Field(default_factory=utcnow)


class SystemMetadataRecord(DomainModel):
    key: str
    value: dict[str, Any] = Field(default_factory=dict)
    updated_at: datetime = Field(default_factory=utcnow)
