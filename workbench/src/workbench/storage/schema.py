from __future__ import annotations

import json
from typing import Any

BUILTIN_TRACEHOUND_MCP_SLUG = "tracehound-knowledge"
BUILTIN_TRACEHOUND_MCP_NAME = "Tracehound Enterprise Knowledge"
SYSTEM_USER_SUBJECT = "system:workbench"
SYSTEM_USER_EMAIL = "workbench-system@internal"

BUILTIN_TRACEHOUND_TOOL_POLICY: dict[str, Any] = {
    "auto_approve_tools": [
        "search_knowledge",
        "get_document_context",
        "ask_knowledge",
        "list_sources",
    ],
    "trust_readonly_hint": False,
}

ALL_TABLES: tuple[str, ...] = (
    "system_metadata",
    "user_profiles",
    "oidc_auth_states",
    "user_sessions",
    "rooms",
    "room_members",
    "room_group_grants",
    "room_pinned_docs",
    "room_chats",
    "chat_messages",
    "tool_approvals",
    "room_artifacts",
    "room_artifact_versions",
    "artifact_processing_jobs",
    "skills",
    "skill_versions",
    "skill_group_grants",
    "room_skills",
    "mcp_servers",
    "room_mcp_servers",
    "user_mcp_credentials",
    "sandbox_sessions",
    "audit_logs",
)

# Idempotent PostgreSQL 16 DDL matching TRD §9.1.
SCHEMA_SQL = """
CREATE EXTENSION IF NOT EXISTS pgcrypto;

-- 0. System metadata (embedding fingerprint guard, schema version)
CREATE TABLE IF NOT EXISTS system_metadata (
    key TEXT PRIMARY KEY,
    value JSONB NOT NULL,
    updated_at TIMESTAMPTZ NOT NULL DEFAULT now()
);

-- 1. Identity & BFF Sessions
CREATE TABLE IF NOT EXISTS user_profiles (
    subject TEXT PRIMARY KEY,
    email TEXT NOT NULL,
    display_name TEXT NOT NULL DEFAULT '',
    last_seen_at TIMESTAMPTZ NOT NULL DEFAULT now(),
    created_at TIMESTAMPTZ NOT NULL DEFAULT now()
);
CREATE INDEX IF NOT EXISTS idx_user_profiles_email_lower ON user_profiles (lower(email));

CREATE TABLE IF NOT EXISTS oidc_auth_states (
    state_hash TEXT PRIMARY KEY,
    nonce TEXT NOT NULL,
    encrypted_pkce_verifier BYTEA NOT NULL,
    key_id TEXT NOT NULL,
    return_to TEXT NOT NULL DEFAULT '/',
    expires_at TIMESTAMPTZ NOT NULL,
    created_at TIMESTAMPTZ NOT NULL DEFAULT now()
);
CREATE INDEX IF NOT EXISTS idx_oidc_auth_states_expires ON oidc_auth_states (expires_at);

CREATE TABLE IF NOT EXISTS user_sessions (
    id UUID PRIMARY KEY DEFAULT gen_random_uuid(),
    token_hash TEXT NOT NULL UNIQUE,
    user_subject TEXT NOT NULL REFERENCES user_profiles(subject) ON DELETE CASCADE,
    csrf_token TEXT NOT NULL,
    groups_snapshot JSONB NOT NULL DEFAULT '[]'::jsonb,
    is_admin BOOLEAN NOT NULL DEFAULT FALSE,
    encrypted_tokens BYTEA NOT NULL,
    key_id TEXT NOT NULL,
    access_token_expires_at TIMESTAMPTZ NOT NULL,
    refresh_locked_until TIMESTAMPTZ,
    idle_expires_at TIMESTAMPTZ NOT NULL,
    absolute_expires_at TIMESTAMPTZ NOT NULL,
    revoked_at TIMESTAMPTZ,
    created_at TIMESTAMPTZ NOT NULL DEFAULT now(),
    last_seen_at TIMESTAMPTZ NOT NULL DEFAULT now()
);
CREATE INDEX IF NOT EXISTS idx_user_sessions_subject
    ON user_sessions (user_subject) WHERE revoked_at IS NULL;
CREATE INDEX IF NOT EXISTS idx_user_sessions_expiry ON user_sessions (absolute_expires_at);

-- 2. Rooms, RBAC & Pinned Tracehound Docs
CREATE TABLE IF NOT EXISTS rooms (
    id UUID PRIMARY KEY DEFAULT gen_random_uuid(),
    name TEXT NOT NULL CHECK (char_length(name) BETWEEN 1 AND 200),
    description TEXT NOT NULL DEFAULT '',
    system_instructions TEXT NOT NULL DEFAULT '',
    default_search_scope JSONB NOT NULL DEFAULT '{}'::jsonb,
    owner_subject TEXT NOT NULL REFERENCES user_profiles(subject),
    visibility TEXT NOT NULL DEFAULT 'private' CHECK (visibility IN ('private', 'org_wide')),
    storage_quota_bytes BIGINT NOT NULL DEFAULT 2147483648 CHECK (storage_quota_bytes > 0),
    storage_used_bytes BIGINT NOT NULL DEFAULT 0 CHECK (storage_used_bytes >= 0),
    storage_reserved_bytes BIGINT NOT NULL DEFAULT 0 CHECK (storage_reserved_bytes >= 0),
    archived_at TIMESTAMPTZ,
    deleted_at TIMESTAMPTZ,
    created_at TIMESTAMPTZ NOT NULL DEFAULT now(),
    updated_at TIMESTAMPTZ NOT NULL DEFAULT now()
);
CREATE INDEX IF NOT EXISTS idx_rooms_owner ON rooms (owner_subject) WHERE deleted_at IS NULL;
CREATE INDEX IF NOT EXISTS idx_rooms_visibility ON rooms (visibility) WHERE deleted_at IS NULL;
CREATE INDEX IF NOT EXISTS idx_rooms_deleted_at ON rooms (deleted_at) WHERE deleted_at IS NOT NULL;

CREATE TABLE IF NOT EXISTS room_members (
    room_id UUID NOT NULL REFERENCES rooms(id) ON DELETE CASCADE,
    user_subject TEXT NOT NULL REFERENCES user_profiles(subject) ON DELETE CASCADE,
    role TEXT NOT NULL CHECK (role IN ('owner', 'editor', 'viewer')),
    added_by TEXT NOT NULL,
    created_at TIMESTAMPTZ NOT NULL DEFAULT now(),
    PRIMARY KEY (room_id, user_subject)
);
CREATE INDEX IF NOT EXISTS idx_room_members_user ON room_members (user_subject);

CREATE TABLE IF NOT EXISTS room_group_grants (
    room_id UUID NOT NULL REFERENCES rooms(id) ON DELETE CASCADE,
    okta_group TEXT NOT NULL,
    role TEXT NOT NULL CHECK (role IN ('editor', 'viewer')),
    added_by TEXT NOT NULL,
    created_at TIMESTAMPTZ NOT NULL DEFAULT now(),
    PRIMARY KEY (room_id, okta_group)
);
CREATE INDEX IF NOT EXISTS idx_room_group_grants_group ON room_group_grants (okta_group);

CREATE TABLE IF NOT EXISTS room_pinned_docs (
    id UUID PRIMARY KEY DEFAULT gen_random_uuid(),
    room_id UUID NOT NULL REFERENCES rooms(id) ON DELETE CASCADE,
    parent_doc_id TEXT NOT NULL,
    title TEXT NOT NULL,
    source_type TEXT NOT NULL,
    url TEXT NOT NULL,
    note TEXT NOT NULL DEFAULT '',
    pinned_by TEXT NOT NULL,
    pinned_at TIMESTAMPTZ NOT NULL DEFAULT now(),
    UNIQUE (room_id, parent_doc_id)
);

-- 3. Multi-Turn Chats & Multi-Replica HITL Approvals
CREATE TABLE IF NOT EXISTS room_chats (
    id UUID PRIMARY KEY DEFAULT gen_random_uuid(),
    room_id UUID NOT NULL REFERENCES rooms(id) ON DELETE CASCADE,
    title TEXT NOT NULL DEFAULT 'New Chat',
    created_by TEXT NOT NULL,
    active_turn_id UUID,
    cancel_requested BOOLEAN NOT NULL DEFAULT FALSE,
    created_at TIMESTAMPTZ NOT NULL DEFAULT now(),
    updated_at TIMESTAMPTZ NOT NULL DEFAULT now()
);
CREATE INDEX IF NOT EXISTS idx_room_chats_room_updated ON room_chats (room_id, updated_at DESC);

CREATE TABLE IF NOT EXISTS chat_messages (
    id UUID PRIMARY KEY DEFAULT gen_random_uuid(),
    chat_id UUID NOT NULL REFERENCES room_chats(id) ON DELETE CASCADE,
    seq INTEGER NOT NULL CHECK (seq > 0),
    role TEXT NOT NULL CHECK (role IN ('user', 'assistant', 'tool', 'system')),
    content TEXT NOT NULL DEFAULT '',
    status TEXT NOT NULL DEFAULT 'completed'
        CHECK (status IN ('streaming', 'awaiting_approval', 'completed', 'cancelled', 'failed')),
    model TEXT,
    tool_calls JSONB NOT NULL DEFAULT '[]'::jsonb,
    citations JSONB NOT NULL DEFAULT '[]'::jsonb,
    attached_artifact_ids JSONB NOT NULL DEFAULT '[]'::jsonb,
    produced_artifact_ids JSONB NOT NULL DEFAULT '[]'::jsonb,
    created_by TEXT NOT NULL,
    created_at TIMESTAMPTZ NOT NULL DEFAULT now(),
    UNIQUE (chat_id, seq)
);
CREATE INDEX IF NOT EXISTS idx_chat_messages_chat_seq ON chat_messages (chat_id, seq);

CREATE TABLE IF NOT EXISTS tool_approvals (
    id UUID PRIMARY KEY DEFAULT gen_random_uuid(),
    chat_id UUID NOT NULL REFERENCES room_chats(id) ON DELETE CASCADE,
    message_id UUID NOT NULL REFERENCES chat_messages(id) ON DELETE CASCADE,
    room_id UUID NOT NULL REFERENCES rooms(id) ON DELETE CASCADE,
    user_subject TEXT NOT NULL,
    tool_call_id TEXT NOT NULL,
    mcp_server_id UUID NOT NULL,
    tool_name TEXT NOT NULL,
    arguments_json JSONB NOT NULL,
    arguments_sha256 TEXT NOT NULL,
    status TEXT NOT NULL DEFAULT 'pending'
        CHECK (status IN ('pending', 'approved', 'denied', 'expired', 'executed')),
    decided_at TIMESTAMPTZ,
    expires_at TIMESTAMPTZ NOT NULL,
    created_at TIMESTAMPTZ NOT NULL DEFAULT now()
);
CREATE INDEX IF NOT EXISTS idx_tool_approvals_pending
    ON tool_approvals (chat_id, user_subject) WHERE status = 'pending';

-- 4. Room Artifacts, Versions, Postgres FTS & Processing Job Queue
CREATE TABLE IF NOT EXISTS room_artifacts (
    id UUID PRIMARY KEY DEFAULT gen_random_uuid(),
    room_id UUID NOT NULL REFERENCES rooms(id) ON DELETE CASCADE,
    name TEXT NOT NULL CHECK (char_length(name) BETWEEN 1 AND 255),
    mime_type TEXT NOT NULL,
    kind TEXT NOT NULL CHECK (
        kind IN ('text', 'markdown', 'code', 'json', 'csv', 'log', 'html', 'svg', 'pdf', 'image')
    ),
    current_version INTEGER NOT NULL DEFAULT 0 CHECK (current_version >= 0),
    size_bytes BIGINT NOT NULL DEFAULT 0 CHECK (size_bytes >= 0),
    created_by TEXT NOT NULL,
    deleted_at TIMESTAMPTZ,
    created_at TIMESTAMPTZ NOT NULL DEFAULT now(),
    updated_at TIMESTAMPTZ NOT NULL DEFAULT now()
);
CREATE UNIQUE INDEX IF NOT EXISTS uq_room_artifacts_active_name
    ON room_artifacts (room_id, name) WHERE deleted_at IS NULL;
CREATE INDEX IF NOT EXISTS idx_room_artifacts_room
    ON room_artifacts (room_id) WHERE deleted_at IS NULL;
CREATE INDEX IF NOT EXISTS idx_room_artifacts_deleted_at
    ON room_artifacts (deleted_at) WHERE deleted_at IS NOT NULL;

CREATE TABLE IF NOT EXISTS room_artifact_versions (
    id UUID PRIMARY KEY DEFAULT gen_random_uuid(),
    artifact_id UUID NOT NULL REFERENCES room_artifacts(id) ON DELETE CASCADE,
    room_id UUID NOT NULL REFERENCES rooms(id) ON DELETE CASCADE,
    version INTEGER NOT NULL CHECK (version > 0),
    pending_key TEXT,
    storage_key TEXT,
    thumb_key TEXT,
    extracted_key TEXT,
    content_sha256 TEXT,
    expected_size_bytes BIGINT NOT NULL CHECK (expected_size_bytes >= 0),
    expected_mime_type TEXT NOT NULL,
    size_bytes BIGINT NOT NULL DEFAULT 0 CHECK (size_bytes >= 0),
    page_count INTEGER,
    extraction_truncated BOOLEAN NOT NULL DEFAULT FALSE,
    upload_status TEXT NOT NULL DEFAULT 'pending'
        CHECK (upload_status IN ('pending', 'completing', 'uploaded', 'failed', 'expired')),
    processing_status TEXT NOT NULL DEFAULT 'queued'
        CHECK (processing_status IN ('queued', 'processing', 'ready', 'failed', 'skipped')),
    search_tsv TSVECTOR,
    change_summary TEXT NOT NULL DEFAULT '',
    created_by TEXT NOT NULL,
    upload_expires_at TIMESTAMPTZ,
    created_at TIMESTAMPTZ NOT NULL DEFAULT now(),
    UNIQUE (artifact_id, version)
);
CREATE INDEX IF NOT EXISTS idx_artifact_versions_fts
    ON room_artifact_versions USING GIN (search_tsv);
CREATE INDEX IF NOT EXISTS idx_artifact_versions_pending_expiry
    ON room_artifact_versions (upload_expires_at) WHERE upload_status = 'pending';

CREATE TABLE IF NOT EXISTS artifact_processing_jobs (
    id BIGSERIAL PRIMARY KEY,
    room_id UUID NOT NULL REFERENCES rooms(id) ON DELETE CASCADE,
    artifact_id UUID NOT NULL REFERENCES room_artifacts(id) ON DELETE CASCADE,
    artifact_version_id UUID REFERENCES room_artifact_versions(id) ON DELETE CASCADE,
    job_type TEXT NOT NULL
        CHECK (job_type IN ('extract_pdf', 'generate_thumb', 'index_text', 'delete_vectors')),
    priority SMALLINT NOT NULL DEFAULT 0,
    status TEXT NOT NULL DEFAULT 'queued'
        CHECK (status IN ('queued', 'running', 'completed', 'failed', 'dead_letter')),
    attempts INTEGER NOT NULL DEFAULT 0,
    max_attempts INTEGER NOT NULL DEFAULT 3,
    run_after TIMESTAMPTZ NOT NULL DEFAULT now(),
    locked_by TEXT,
    locked_at TIMESTAMPTZ,
    lease_expires_at TIMESTAMPTZ,
    error TEXT,
    created_at TIMESTAMPTZ NOT NULL DEFAULT now(),
    started_at TIMESTAMPTZ,
    completed_at TIMESTAMPTZ
);
CREATE INDEX IF NOT EXISTS idx_jobs_claimable
    ON artifact_processing_jobs (priority DESC, run_after ASC, id ASC)
    WHERE status = 'queued';
CREATE INDEX IF NOT EXISTS idx_jobs_stale_lease
    ON artifact_processing_jobs (lease_expires_at)
    WHERE status = 'running';

-- 5. Skills (SKILL.md) & Version History
CREATE TABLE IF NOT EXISTS skills (
    id UUID PRIMARY KEY DEFAULT gen_random_uuid(),
    slug TEXT NOT NULL CHECK (slug ~ '^[a-z0-9][a-z0-9-]{1,62}[a-z0-9]$'),
    name TEXT NOT NULL,
    description TEXT NOT NULL CHECK (char_length(description) <= 300),
    body_markdown TEXT NOT NULL,
    tags JSONB NOT NULL DEFAULT '[]'::jsonb,
    allowed_tools JSONB NOT NULL DEFAULT '[]'::jsonb,
    owner_subject TEXT NOT NULL REFERENCES user_profiles(subject),
    visibility TEXT NOT NULL DEFAULT 'private'
        CHECK (visibility IN ('private', 'group', 'org_wide')),
    is_org_curated BOOLEAN NOT NULL DEFAULT FALSE,
    current_version INTEGER NOT NULL DEFAULT 1,
    created_at TIMESTAMPTZ NOT NULL DEFAULT now(),
    updated_at TIMESTAMPTZ NOT NULL DEFAULT now(),
    UNIQUE (owner_subject, slug)
);

CREATE TABLE IF NOT EXISTS skill_versions (
    id UUID PRIMARY KEY DEFAULT gen_random_uuid(),
    skill_id UUID NOT NULL REFERENCES skills(id) ON DELETE CASCADE,
    version INTEGER NOT NULL CHECK (version > 0),
    raw_skill_markdown TEXT NOT NULL,
    description TEXT NOT NULL,
    body_markdown TEXT NOT NULL,
    change_summary TEXT NOT NULL DEFAULT '',
    created_by TEXT NOT NULL,
    created_at TIMESTAMPTZ NOT NULL DEFAULT now(),
    UNIQUE (skill_id, version)
);

CREATE TABLE IF NOT EXISTS skill_group_grants (
    skill_id UUID NOT NULL REFERENCES skills(id) ON DELETE CASCADE,
    okta_group TEXT NOT NULL,
    PRIMARY KEY (skill_id, okta_group)
);
CREATE INDEX IF NOT EXISTS idx_skill_group_grants_group ON skill_group_grants (okta_group);

CREATE TABLE IF NOT EXISTS room_skills (
    room_id UUID NOT NULL REFERENCES rooms(id) ON DELETE CASCADE,
    skill_id UUID NOT NULL REFERENCES skills(id) ON DELETE CASCADE,
    enabled_by TEXT NOT NULL,
    enabled_at TIMESTAMPTZ NOT NULL DEFAULT now(),
    PRIMARY KEY (room_id, skill_id)
);

-- 6. Internal MCP Servers & Per-User Encrypted Credentials
CREATE TABLE IF NOT EXISTS mcp_servers (
    id UUID PRIMARY KEY DEFAULT gen_random_uuid(),
    slug TEXT UNIQUE,
    name TEXT NOT NULL,
    url TEXT NOT NULL,
    transport TEXT NOT NULL DEFAULT 'streamable_http'
        CHECK (transport IN ('streamable_http', 'sse')),
    auth_mode TEXT NOT NULL CHECK (auth_mode IN ('okta_passthrough', 'user_secret', 'none')),
    visibility TEXT NOT NULL DEFAULT 'private' CHECK (visibility IN ('private', 'org_wide')),
    owner_subject TEXT NOT NULL REFERENCES user_profiles(subject),
    is_org_catalog BOOLEAN NOT NULL DEFAULT FALSE,
    is_builtin_tracehound BOOLEAN NOT NULL DEFAULT FALSE,
    tool_policy JSONB NOT NULL
        DEFAULT '{"auto_approve_tools": [], "trust_readonly_hint": false}'::jsonb,
    created_at TIMESTAMPTZ NOT NULL DEFAULT now(),
    updated_at TIMESTAMPTZ NOT NULL DEFAULT now(),
    CONSTRAINT chk_okta_passthrough_org_only
        CHECK (auth_mode <> 'okta_passthrough' OR is_org_catalog = TRUE)
);

CREATE TABLE IF NOT EXISTS room_mcp_servers (
    room_id UUID NOT NULL REFERENCES rooms(id) ON DELETE CASCADE,
    mcp_server_id UUID NOT NULL REFERENCES mcp_servers(id) ON DELETE CASCADE,
    enabled_by TEXT NOT NULL,
    enabled_at TIMESTAMPTZ NOT NULL DEFAULT now(),
    PRIMARY KEY (room_id, mcp_server_id)
);

CREATE TABLE IF NOT EXISTS user_mcp_credentials (
    user_subject TEXT NOT NULL REFERENCES user_profiles(subject) ON DELETE CASCADE,
    mcp_server_id UUID NOT NULL REFERENCES mcp_servers(id) ON DELETE CASCADE,
    encrypted_token BYTEA NOT NULL,
    key_id TEXT NOT NULL,
    updated_at TIMESTAMPTZ NOT NULL DEFAULT now(),
    PRIMARY KEY (user_subject, mcp_server_id)
);

-- 7. Ephemeral Sandbox Sessions & Security Audit Log
CREATE TABLE IF NOT EXISTS sandbox_sessions (
    id UUID PRIMARY KEY DEFAULT gen_random_uuid(),
    room_id UUID NOT NULL REFERENCES rooms(id) ON DELETE CASCADE,
    chat_id UUID NOT NULL REFERENCES room_chats(id) ON DELETE CASCADE,
    user_subject TEXT NOT NULL,
    session_id UUID REFERENCES user_sessions(id) ON DELETE SET NULL,
    backend TEXT NOT NULL CHECK (backend IN ('k8s_agent_sandbox', 'k8s_pod', 'docker')),
    pod_or_container_id TEXT NOT NULL,
    runner_endpoint TEXT NOT NULL,
    encrypted_runner_token BYTEA NOT NULL,
    key_id TEXT NOT NULL,
    status TEXT NOT NULL CHECK (status IN ('claiming', 'active', 'terminating', 'terminated')),
    last_active_at TIMESTAMPTZ NOT NULL DEFAULT now(),
    idle_expires_at TIMESTAMPTZ NOT NULL,
    max_expires_at TIMESTAMPTZ NOT NULL,
    created_at TIMESTAMPTZ NOT NULL DEFAULT now()
);
CREATE INDEX IF NOT EXISTS idx_sandbox_sessions_active_user
    ON sandbox_sessions (user_subject) WHERE status IN ('claiming', 'active');
CREATE INDEX IF NOT EXISTS idx_sandbox_sessions_expiry
    ON sandbox_sessions (idle_expires_at, max_expires_at) WHERE status IN ('claiming', 'active');

CREATE TABLE IF NOT EXISTS audit_logs (
    id BIGSERIAL PRIMARY KEY,
    actor_subject TEXT NOT NULL,
    action TEXT NOT NULL,
    resource_type TEXT NOT NULL,
    resource_id TEXT NOT NULL,
    metadata JSONB NOT NULL DEFAULT '{}'::jsonb,
    request_id TEXT,
    created_at TIMESTAMPTZ NOT NULL DEFAULT now()
);
CREATE INDEX IF NOT EXISTS idx_audit_logs_created ON audit_logs (created_at DESC);
"""

# Seed SQL for the built-in Tracehound org-catalog MCP server (§3.3).
# Parameter order: (mcp_url, auth_mode, tool_policy_json)
SEED_SYSTEM_USER_SQL = """
INSERT INTO user_profiles (subject, email, display_name)
VALUES (%s, %s, %s)
ON CONFLICT (subject) DO NOTHING;
"""

SEED_TRACEHOUND_MCP_SQL = """
INSERT INTO mcp_servers (
    slug, name, url, transport, auth_mode, visibility,
    owner_subject, is_org_catalog, is_builtin_tracehound, tool_policy
)
VALUES (
    %s, %s, %s, 'streamable_http', %s, 'org_wide',
    %s, TRUE, TRUE, %s::jsonb
)
ON CONFLICT (slug) DO UPDATE SET
    url = EXCLUDED.url,
    auth_mode = EXCLUDED.auth_mode,
    is_org_catalog = TRUE,
    is_builtin_tracehound = TRUE,
    tool_policy = EXCLUDED.tool_policy,
    updated_at = now()
RETURNING *;
"""


def builtin_tracehound_seed_params(
    *,
    mcp_url: str,
    tracehound_auth_mode: str = "none",
) -> tuple[str, str, str, str, str, str]:
    """Build SQL parameter tuple for SEED_TRACEHOUND_MCP_SQL.

    Maps Tracehound's 'api_key' fallback mode to DB auth_mode='none' (credentials supplied via
    Tracehound config rather than per-user secret) while preserving 'okta_passthrough'.
    """
    db_auth_mode = "okta_passthrough" if tracehound_auth_mode == "okta_passthrough" else "none"
    return (
        BUILTIN_TRACEHOUND_MCP_SLUG,
        BUILTIN_TRACEHOUND_MCP_NAME,
        mcp_url,
        db_auth_mode,
        SYSTEM_USER_SUBJECT,
        json.dumps(BUILTIN_TRACEHOUND_TOOL_POLICY),
    )
