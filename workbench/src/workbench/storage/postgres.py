from __future__ import annotations

import asyncio
import json
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from datetime import datetime, timedelta, timezone
from typing import Any
from uuid import UUID, uuid4

import psycopg
from psycopg.rows import dict_row
from psycopg_pool import AsyncConnectionPool

from workbench.core.crypto import (
    AESGCMEnvelopeCipher,
    mcp_credential_aad,
    oidc_state_aad,
    sandbox_token_aad,
    session_aad,
)
from workbench.core.errors import ConflictError, ValidationError
from workbench.core.models import (
    ApprovalStatus,
    ArtifactKind,
    ArtifactRecord,
    ArtifactVersionRecord,
    AuditLogRecord,
    ChatMessageRecord,
    ChatRecord,
    GroupGrantRole,
    JobType,
    MCPAuthMode,
    MCPServerRecord,
    MCPToolPolicy,
    MCPTransport,
    MCPVisibility,
    MessageRole,
    MessageStatus,
    OIDCAuthStateRecord,
    ProcessingJobRecord,
    ProcessingStatus,
    RoomGroupGrantRecord,
    RoomMemberRecord,
    RoomPinnedDocRecord,
    RoomRecord,
    RoomRole,
    RoomVisibility,
    SandboxSessionRecord,
    SandboxStatus,
    SessionRecord,
    SkillRecord,
    SkillVersionRecord,
    SkillVisibility,
    SystemMetadataRecord,
    ToolApprovalRecord,
    UploadStatus,
    UserMCPCredentialRecord,
    UserProfile,
    utcnow,
)
from workbench.core.rbac import (
    ensure_not_last_owner,
    resolve_effective_room_role,
    validate_group_grant_role,
)
from workbench.storage.schema import (
    BUILTIN_TRACEHOUND_MCP_NAME,
    BUILTIN_TRACEHOUND_MCP_SLUG,
    BUILTIN_TRACEHOUND_TOOL_POLICY,
    SCHEMA_SQL,
    SEED_SYSTEM_USER_SQL,
    SEED_TRACEHOUND_MCP_SQL,
    SYSTEM_USER_EMAIL,
    SYSTEM_USER_SUBJECT,
    builtin_tracehound_seed_params,
)


def _as_bytes(val: Any) -> bytes:
    if isinstance(val, memoryview):
        return val.tobytes()
    return bytes(val)


def _row_to_session(row: dict[str, Any]) -> SessionRecord:
    data = dict(row)
    data["encrypted_tokens"] = _as_bytes(data["encrypted_tokens"])
    return SessionRecord.model_validate(data)


def _row_to_oidc_state(row: dict[str, Any]) -> OIDCAuthStateRecord:
    data = dict(row)
    data["encrypted_pkce_verifier"] = _as_bytes(data["encrypted_pkce_verifier"])
    return OIDCAuthStateRecord.model_validate(data)


def _row_to_mcp_server(row: dict[str, Any]) -> MCPServerRecord:
    data = dict(row)
    if isinstance(data.get("tool_policy"), dict):
        data["tool_policy"] = MCPToolPolicy.model_validate(data["tool_policy"])
    return MCPServerRecord.model_validate(data)


def _row_to_mcp_cred(row: dict[str, Any]) -> UserMCPCredentialRecord:
    data = dict(row)
    data["encrypted_token"] = _as_bytes(data["encrypted_token"])
    return UserMCPCredentialRecord.model_validate(data)


def _row_to_sandbox_session(row: dict[str, Any]) -> SandboxSessionRecord:
    data = dict(row)
    data["encrypted_runner_token"] = _as_bytes(data["encrypted_runner_token"])
    return SandboxSessionRecord.model_validate(data)


class WorkbenchPostgresStore:
    """Async PostgreSQL 16 repository store for Tracehound Workbench (§9).

    PgBouncer-safe: opens AsyncConnectionPool with `prepare_threshold=None` and `dict_row`.
    """

    def __init__(
        self,
        dsn: str,
        *,
        min_size: int = 2,
        max_size: int = 20,
        connect_timeout: float = 10.0,
    ) -> None:
        self._dsn = dsn
        self._min_size = min_size
        self._max_size = max_size
        self._connect_timeout = connect_timeout
        self._pool: AsyncConnectionPool[psycopg.AsyncConnection[dict[str, Any]]] | None = None
        self._pool_lock = asyncio.Lock()

    async def open(self) -> None:
        """Eagerly initialize and open the async connection pool."""
        await self._get_pool()

    async def _get_pool(
        self,
    ) -> AsyncConnectionPool[psycopg.AsyncConnection[dict[str, Any]]]:
        if self._pool is None:
            async with self._pool_lock:
                if self._pool is None:
                    pool: AsyncConnectionPool[psycopg.AsyncConnection[dict[str, Any]]] = (
                        AsyncConnectionPool(
                            conninfo=self._dsn,
                            min_size=self._min_size,
                            max_size=self._max_size,
                            open=False,
                            kwargs={
                                "row_factory": dict_row,
                                "prepare_threshold": None,
                                "connect_timeout": self._connect_timeout,
                            },
                        )
                    )
                    await pool.open()
                    self._pool = pool
        return self._pool

    @asynccontextmanager
    async def connection(self) -> AsyncIterator[psycopg.AsyncConnection[dict[str, Any]]]:
        pool = await self._get_pool()
        async with pool.connection() as conn:
            yield conn

    async def close(self) -> None:
        async with self._pool_lock:
            if self._pool is not None:
                await self._pool.close()
                self._pool = None

    async def ping(self) -> bool:
        try:
            async with self.connection() as conn:
                await conn.execute("SELECT 1")
            return True
        except Exception:
            return False

    async def migrate(self) -> None:
        """Apply idempotent SCHEMA_SQL (§9.1)."""
        async with self.connection() as conn:
            await conn.execute(SCHEMA_SQL)
            await conn.commit()

    @asynccontextmanager
    async def advisory_lock(self, lock_key: str) -> AsyncIterator[bool]:
        """Acquire a non-blocking session advisory lock (worker direct DSN ONLY, §9.2)."""
        async with self.connection() as conn:
            cur = await conn.execute(
                "SELECT pg_try_advisory_lock(hashtext(%s)) AS acquired",
                (f"workbench:{lock_key}",),
            )
            row = await cur.fetchone()
            acquired = bool(row and row["acquired"])
            try:
                yield acquired
            finally:
                if acquired:
                    await conn.execute(
                        "SELECT pg_advisory_unlock(hashtext(%s))",
                        (f"workbench:{lock_key}",),
                    )
                    await conn.commit()

    # --- 0. System Metadata & Seed ---

    async def get_system_metadata(self, key: str) -> SystemMetadataRecord | None:
        async with self.connection() as conn:
            cur = await conn.execute(
                "SELECT key, value, updated_at FROM system_metadata WHERE key = %s",
                (key,),
            )
            row = await cur.fetchone()
        return SystemMetadataRecord.model_validate(row) if row else None

    async def upsert_system_metadata(
        self, key: str, value: dict[str, Any]
    ) -> SystemMetadataRecord:
        async with self.connection() as conn:
            cur = await conn.execute(
                """
                INSERT INTO system_metadata (key, value, updated_at)
                VALUES (%s, %s::jsonb, now())
                ON CONFLICT (key) DO UPDATE SET
                    value = EXCLUDED.value,
                    updated_at = now()
                RETURNING key, value, updated_at
                """,
                (key, json.dumps(value)),
            )
            row = await cur.fetchone()
            await conn.commit()
        assert row is not None
        return SystemMetadataRecord.model_validate(row)

    async def seed_builtin_tracehound_mcp(
        self,
        *,
        mcp_url: str,
        tracehound_auth_mode: str = "none",
    ) -> MCPServerRecord:
        """Seed or update the built-in Tracehound org-catalog MCP server (§3.3)."""
        params = builtin_tracehound_seed_params(
            mcp_url=mcp_url,
            tracehound_auth_mode=tracehound_auth_mode,
        )
        async with self.connection() as conn:
            await conn.execute(
                SEED_SYSTEM_USER_SQL,
                (SYSTEM_USER_SUBJECT, SYSTEM_USER_EMAIL, "Workbench System"),
            )
            cur = await conn.execute(SEED_TRACEHOUND_MCP_SQL, params)
            row = await cur.fetchone()
            await conn.commit()
        assert row is not None
        return _row_to_mcp_server(row)

    # --- 1. Users, OIDC Auth States & BFF Sessions ---

    async def upsert_user_profile(
        self,
        subject: str,
        email: str,
        display_name: str = "",
    ) -> UserProfile:
        async with self.connection() as conn:
            cur = await conn.execute(
                """
                INSERT INTO user_profiles (subject, email, display_name, last_seen_at)
                VALUES (%s, %s, %s, now())
                ON CONFLICT (subject) DO UPDATE SET
                    email = EXCLUDED.email,
                    display_name = CASE
                        WHEN EXCLUDED.display_name <> '' THEN EXCLUDED.display_name
                        ELSE user_profiles.display_name
                    END,
                    last_seen_at = now()
                RETURNING *
                """,
                (subject, email, display_name),
            )
            row = await cur.fetchone()
            await conn.commit()
        assert row is not None
        return UserProfile.model_validate(row)

    async def get_user_profile(self, subject: str) -> UserProfile | None:
        async with self.connection() as conn:
            cur = await conn.execute(
                "SELECT * FROM user_profiles WHERE subject = %s",
                (subject,),
            )
            row = await cur.fetchone()
        return UserProfile.model_validate(row) if row else None

    async def get_user_profile_by_email(self, email: str) -> UserProfile | None:
        async with self.connection() as conn:
            cur = await conn.execute(
                "SELECT * FROM user_profiles WHERE lower(email) = lower(%s) LIMIT 1",
                (email,),
            )
            row = await cur.fetchone()
        return UserProfile.model_validate(row) if row else None

    async def create_oidc_auth_state(
        self,
        *,
        state_hash: str,
        nonce: str,
        encrypted_pkce_verifier: bytes,
        key_id: str,
        return_to: str,
        expires_at: datetime,
    ) -> OIDCAuthStateRecord:
        async with self.connection() as conn:
            cur = await conn.execute(
                """
                INSERT INTO oidc_auth_states (
                    state_hash, nonce, encrypted_pkce_verifier, key_id, return_to, expires_at
                ) VALUES (%s, %s, %s, %s, %s, %s)
                RETURNING *
                """,
                (state_hash, nonce, encrypted_pkce_verifier, key_id, return_to, expires_at),
            )
            row = await cur.fetchone()
            await conn.commit()
        assert row is not None
        return _row_to_oidc_state(row)

    async def consume_oidc_auth_state(self, state_hash: str) -> OIDCAuthStateRecord | None:
        """Atomically consume a single-use OIDC state row if unexpired (§4.1)."""
        async with self.connection() as conn:
            cur = await conn.execute(
                """
                DELETE FROM oidc_auth_states
                WHERE state_hash = %s AND expires_at > now()
                RETURNING *
                """,
                (state_hash,),
            )
            row = await cur.fetchone()
            await conn.commit()
        return _row_to_oidc_state(row) if row else None

    async def purge_expired_oidc_states(self) -> int:
        async with self.connection() as conn:
            cur = await conn.execute("DELETE FROM oidc_auth_states WHERE expires_at <= now()")
            count = int(cur.rowcount or 0)
            await conn.commit()
        return count

    async def create_session(self, session: SessionRecord) -> SessionRecord:
        async with self.connection() as conn:
            cur = await conn.execute(
                """
                INSERT INTO user_sessions (
                    id, token_hash, user_subject, csrf_token, groups_snapshot, is_admin,
                    encrypted_tokens, key_id, access_token_expires_at,
                    idle_expires_at, absolute_expires_at
                ) VALUES (%s, %s, %s, %s, %s::jsonb, %s, %s, %s, %s, %s, %s)
                RETURNING *
                """,
                (
                    session.id,
                    session.token_hash,
                    session.user_subject,
                    session.csrf_token,
                    json.dumps(session.groups_snapshot),
                    session.is_admin,
                    session.encrypted_tokens,
                    session.key_id,
                    session.access_token_expires_at,
                    session.idle_expires_at,
                    session.absolute_expires_at,
                ),
            )
            row = await cur.fetchone()
            await conn.commit()
        assert row is not None
        return _row_to_session(row)

    async def get_session_by_token_hash(self, token_hash: str) -> SessionRecord | None:
        async with self.connection() as conn:
            cur = await conn.execute(
                """
                SELECT * FROM user_sessions
                WHERE token_hash = %s
                  AND revoked_at IS NULL
                  AND idle_expires_at > now()
                  AND absolute_expires_at > now()
                """,
                (token_hash,),
            )
            row = await cur.fetchone()
        return _row_to_session(row) if row else None

    async def get_session_by_id(self, session_id: UUID) -> SessionRecord | None:
        async with self.connection() as conn:
            cur = await conn.execute(
                "SELECT * FROM user_sessions WHERE id = %s",
                (session_id,),
            )
            row = await cur.fetchone()
        return _row_to_session(row) if row else None

    async def touch_session(self, session_id: UUID, *, idle_expires_at: datetime) -> None:
        async with self.connection() as conn:
            await conn.execute(
                """
                UPDATE user_sessions
                SET last_seen_at = now(), idle_expires_at = %s
                WHERE id = %s AND revoked_at IS NULL
                """,
                (idle_expires_at, session_id),
            )
            await conn.commit()

    async def acquire_refresh_lease(
        self,
        session_id: UUID,
        *,
        lease_seconds: int = 15,
    ) -> SessionRecord | None:
        """Non-blocking DB lease for multi-replica Okta token refresh (§4.4)."""
        async with self.connection() as conn:
            cur = await conn.execute(
                """
                UPDATE user_sessions
                SET refresh_locked_until = now() + (%s * interval '1 second')
                WHERE id = %s
                  AND revoked_at IS NULL
                  AND (refresh_locked_until IS NULL OR refresh_locked_until < now())
                RETURNING *
                """,
                (lease_seconds, session_id),
            )
            row = await cur.fetchone()
            await conn.commit()
        return _row_to_session(row) if row else None

    async def complete_session_refresh(
        self,
        session_id: UUID,
        *,
        encrypted_tokens: bytes,
        key_id: str,
        access_token_expires_at: datetime,
        groups_snapshot: list[str],
        is_admin: bool,
    ) -> SessionRecord | None:
        async with self.connection() as conn:
            cur = await conn.execute(
                """
                UPDATE user_sessions
                SET encrypted_tokens = %s,
                    key_id = %s,
                    access_token_expires_at = %s,
                    groups_snapshot = %s::jsonb,
                    is_admin = %s,
                    refresh_locked_until = NULL,
                    last_seen_at = now()
                WHERE id = %s AND revoked_at IS NULL
                RETURNING *
                """,
                (
                    encrypted_tokens,
                    key_id,
                    access_token_expires_at,
                    json.dumps(groups_snapshot),
                    is_admin,
                    session_id,
                ),
            )
            row = await cur.fetchone()
            await conn.commit()
        return _row_to_session(row) if row else None

    async def release_refresh_lease(self, session_id: UUID) -> None:
        async with self.connection() as conn:
            await conn.execute(
                "UPDATE user_sessions SET refresh_locked_until = NULL WHERE id = %s",
                (session_id,),
            )
            await conn.commit()

    async def revoke_session(self, session_id: UUID) -> bool:
        async with self.connection() as conn:
            cur = await conn.execute(
                """
                UPDATE user_sessions
                SET revoked_at = now(), refresh_locked_until = NULL
                WHERE id = %s AND revoked_at IS NULL
                RETURNING id
                """,
                (session_id,),
            )
            row = await cur.fetchone()
            await conn.commit()
        return row is not None

    async def revoke_all_user_sessions(self, user_subject: str) -> int:
        async with self.connection() as conn:
            cur = await conn.execute(
                """
                UPDATE user_sessions
                SET revoked_at = now(), refresh_locked_until = NULL
                WHERE user_subject = %s AND revoked_at IS NULL
                """,
                (user_subject,),
            )
            count = int(cur.rowcount or 0)
            await conn.commit()
        return count

    # --- 2. Rooms, Members, Group Grants & Pins ---

    async def create_room(
        self,
        *,
        name: str,
        owner_subject: str,
        description: str = "",
        system_instructions: str = "",
        visibility: RoomVisibility = "private",
        default_search_scope: dict[str, Any] | None = None,
        storage_quota_bytes: int = 2_147_483_648,
    ) -> RoomRecord:
        async with self.connection() as conn:
            cur = await conn.execute(
                """
                INSERT INTO rooms (
                    name, description, system_instructions, default_search_scope,
                    owner_subject, visibility, storage_quota_bytes
                ) VALUES (%s, %s, %s, %s::jsonb, %s, %s, %s)
                RETURNING *
                """,
                (
                    name,
                    description,
                    system_instructions,
                    json.dumps(default_search_scope or {}),
                    owner_subject,
                    visibility,
                    storage_quota_bytes,
                ),
            )
            row = await cur.fetchone()
            assert row is not None
            await conn.execute(
                """
                INSERT INTO room_members (room_id, user_subject, role, added_by)
                VALUES (%s, %s, 'owner', %s)
                ON CONFLICT (room_id, user_subject) DO NOTHING
                """,
                (row["id"], owner_subject, owner_subject),
            )
            await conn.commit()
        return RoomRecord.model_validate(row)

    async def get_room(
        self, room_id: UUID, *, include_deleted: bool = False
    ) -> RoomRecord | None:
        sql = "SELECT * FROM rooms WHERE id = %s"
        if not include_deleted:
            sql += " AND deleted_at IS NULL"
        async with self.connection() as conn:
            cur = await conn.execute(sql, (room_id,))
            row = await cur.fetchone()
        return RoomRecord.model_validate(row) if row else None

    async def list_rooms_for_user(
        self,
        user_subject: str,
        user_groups: list[str],
        *,
        scope: str | None = None,
        query: str | None = None,
        archived: bool = False,
        limit: int = 50,
        offset: int = 0,
    ) -> list[tuple[RoomRecord, RoomRole]]:
        conditions = ["r.deleted_at IS NULL"]
        params: list[Any] = [user_subject, user_groups]

        if archived:
            conditions.append("r.archived_at IS NOT NULL")
        else:
            conditions.append("r.archived_at IS NULL")

        if query:
            conditions.append("(r.name ILIKE %s OR r.description ILIKE %s)")
            like = f"%{query}%"
            params.extend([like, like])

        if scope == "mine":
            conditions.append("r.owner_subject = %s")
            params.append(user_subject)
        elif scope == "org_wide":
            conditions.append("r.visibility = 'org_wide'")
        elif scope == "shared":
            conditions.append(
                "(r.owner_subject <> %s AND (rm.user_subject IS NOT NULL OR EXISTS ("
                "SELECT 1 FROM room_group_grants rg WHERE rg.room_id = r.id "
                "AND rg.okta_group = ANY(%s))))"
            )
            params.extend([user_subject, user_groups])
        else:
            conditions.append(
                "(r.owner_subject = %s OR r.visibility = 'org_wide' "
                "OR rm.user_subject IS NOT NULL OR EXISTS ("
                "SELECT 1 FROM room_group_grants rg WHERE rg.room_id = r.id "
                "AND rg.okta_group = ANY(%s)))"
            )
            params.extend([user_subject, user_groups])

        where_sql = " AND ".join(conditions)
        params.extend([limit, offset])

        async with self.connection() as conn:
            cur = await conn.execute(
                f"""
                SELECT
                    r.*,
                    rm.role AS member_role,
                    (
                        SELECT MAX(CASE WHEN rg.role = 'editor' THEN 2 ELSE 1 END)
                        FROM room_group_grants rg
                        WHERE rg.room_id = r.id AND rg.okta_group = ANY(%s)
                    ) AS max_group_rank
                FROM rooms r
                LEFT JOIN room_members rm
                    ON rm.room_id = r.id AND rm.user_subject = %s
                WHERE {where_sql}
                ORDER BY r.updated_at DESC, r.id DESC
                LIMIT %s OFFSET %s
                """,
                [user_groups, user_subject, *params[2:]],
            )
            rows = await cur.fetchall()

        results: list[tuple[RoomRecord, RoomRole]] = []
        for row in rows:
            member_role = row.pop("member_role", None)
            max_group_rank = row.pop("max_group_rank", None)
            room = RoomRecord.model_validate(row)
            synthetic_grants: list[RoomGroupGrantRecord] = []
            if max_group_rank == 2:
                synthetic_grants.append(
                    RoomGroupGrantRecord(
                        room_id=room.id,
                        okta_group="__matched__",
                        role="editor",
                        added_by="",
                    )
                )
            elif max_group_rank == 1:
                synthetic_grants.append(
                    RoomGroupGrantRecord(
                        room_id=room.id,
                        okta_group="__matched__",
                        role="viewer",
                        added_by="",
                    )
                )
            eff = resolve_effective_room_role(
                room,
                user_subject=user_subject,
                user_groups=["__matched__"] if synthetic_grants else [],
                member_role=member_role,
                group_grants=synthetic_grants,
            )
            if eff is not None:
                results.append((room, eff))
        return results

    async def update_room(
        self,
        room_id: UUID,
        *,
        name: str | None = None,
        description: str | None = None,
        system_instructions: str | None = None,
        visibility: RoomVisibility | None = None,
        default_search_scope: dict[str, Any] | None = None,
        archived: bool | None = None,
    ) -> RoomRecord | None:
        sets: list[str] = ["updated_at = now()"]
        params: list[Any] = []
        if name is not None:
            sets.append("name = %s")
            params.append(name)
        if description is not None:
            sets.append("description = %s")
            params.append(description)
        if system_instructions is not None:
            sets.append("system_instructions = %s")
            params.append(system_instructions)
        if visibility is not None:
            sets.append("visibility = %s")
            params.append(visibility)
        if default_search_scope is not None:
            sets.append("default_search_scope = %s::jsonb")
            params.append(json.dumps(default_search_scope))
        if archived is True:
            sets.append("archived_at = COALESCE(archived_at, now())")
        elif archived is False:
            sets.append("archived_at = NULL")

        params.append(room_id)
        async with self.connection() as conn:
            cur = await conn.execute(
                f"UPDATE rooms SET {', '.join(sets)} "
                "WHERE id = %s AND deleted_at IS NULL RETURNING *",
                params,
            )
            row = await cur.fetchone()
            await conn.commit()
        return RoomRecord.model_validate(row) if row else None

    async def soft_delete_room(self, room_id: UUID) -> bool:
        async with self.connection() as conn:
            cur = await conn.execute(
                """
                UPDATE rooms
                SET deleted_at = now(), updated_at = now()
                WHERE id = %s AND deleted_at IS NULL
                RETURNING id
                """,
                (room_id,),
            )
            row = await cur.fetchone()
            await conn.commit()
        return row is not None

    async def transfer_room_owner(
        self,
        room_id: UUID,
        new_owner_subject: str,
        *,
        actor_subject: str,
        reason: str = "",
        request_id: str | None = None,
    ) -> RoomRecord | None:
        """Break-glass admin ownership transfer with audit log entry (§4.6 #2)."""
        async with self.connection() as conn:
            cur = await conn.execute(
                """
                UPDATE rooms
                SET owner_subject = %s, updated_at = now()
                WHERE id = %s AND deleted_at IS NULL
                RETURNING *
                """,
                (new_owner_subject, room_id),
            )
            row = await cur.fetchone()
            if not row:
                await conn.rollback()
                return None
            await conn.execute(
                """
                INSERT INTO room_members (room_id, user_subject, role, added_by)
                VALUES (%s, %s, 'owner', %s)
                ON CONFLICT (room_id, user_subject) DO UPDATE SET role = 'owner'
                """,
                (room_id, new_owner_subject, actor_subject),
            )
            await conn.execute(
                """
                INSERT INTO audit_logs (
                    actor_subject, action, resource_type, resource_id, metadata, request_id
                ) VALUES (%s, 'room.transfer_owner', 'room', %s, %s::jsonb, %s)
                """,
                (
                    actor_subject,
                    str(room_id),
                    json.dumps({"new_owner_subject": new_owner_subject, "reason": reason}),
                    request_id,
                ),
            )
            await conn.commit()
        return RoomRecord.model_validate(row)

    async def list_room_members(self, room_id: UUID) -> list[RoomMemberRecord]:
        async with self.connection() as conn:
            cur = await conn.execute(
                """
                SELECT rm.*, up.email, up.display_name
                FROM room_members rm
                LEFT JOIN user_profiles up ON up.subject = rm.user_subject
                WHERE rm.room_id = %s
                ORDER BY rm.created_at ASC
                """,
                (room_id,),
            )
            rows = await cur.fetchall()
        return [RoomMemberRecord.model_validate(r) for r in rows]

    async def get_room_member(
        self, room_id: UUID, user_subject: str
    ) -> RoomMemberRecord | None:
        async with self.connection() as conn:
            cur = await conn.execute(
                """
                SELECT rm.*, up.email, up.display_name
                FROM room_members rm
                LEFT JOIN user_profiles up ON up.subject = rm.user_subject
                WHERE rm.room_id = %s AND rm.user_subject = %s
                """,
                (room_id, user_subject),
            )
            row = await cur.fetchone()
        return RoomMemberRecord.model_validate(row) if row else None

    async def upsert_room_member(
        self,
        room_id: UUID,
        user_subject: str,
        role: RoomRole,
        *,
        added_by: str,
    ) -> RoomMemberRecord:
        async with self.connection() as conn:
            # Guard against demoting the last explicit owner
            if role != "owner":
                cur_owners = await conn.execute(
                    """
                    SELECT user_subject FROM room_members
                    WHERE room_id = %s AND role = 'owner'
                    """,
                    (room_id,),
                )
                owners = {str(r["user_subject"]) for r in await cur_owners.fetchall()}
                ensure_not_last_owner(owners, user_subject, new_role=role)

            cur = await conn.execute(
                """
                INSERT INTO room_members (room_id, user_subject, role, added_by)
                VALUES (%s, %s, %s, %s)
                ON CONFLICT (room_id, user_subject) DO UPDATE SET role = EXCLUDED.role
                RETURNING *
                """,
                (room_id, user_subject, role, added_by),
            )
            row = await cur.fetchone()
            await conn.commit()
        assert row is not None
        return RoomMemberRecord.model_validate(row)

    async def delete_room_member(self, room_id: UUID, user_subject: str) -> bool:
        async with self.connection() as conn:
            cur_owners = await conn.execute(
                "SELECT user_subject FROM room_members WHERE room_id = %s AND role = 'owner'",
                (room_id,),
            )
            owners = {str(r["user_subject"]) for r in await cur_owners.fetchall()}
            ensure_not_last_owner(owners, user_subject, new_role=None)

            cur = await conn.execute(
                "DELETE FROM room_members "
                "WHERE room_id = %s AND user_subject = %s RETURNING room_id",
                (room_id, user_subject),
            )
            row = await cur.fetchone()
            await conn.commit()
        return row is not None

    async def list_room_group_grants(self, room_id: UUID) -> list[RoomGroupGrantRecord]:
        async with self.connection() as conn:
            cur = await conn.execute(
                """
                SELECT * FROM room_group_grants
                WHERE room_id = %s
                ORDER BY okta_group ASC
                """,
                (room_id,),
            )
            rows = await cur.fetchall()
        return [RoomGroupGrantRecord.model_validate(r) for r in rows]

    async def upsert_room_group_grant(
        self,
        room_id: UUID,
        okta_group: str,
        role: GroupGrantRole,
        *,
        added_by: str,
    ) -> RoomGroupGrantRecord:
        validated_role = validate_group_grant_role(role)
        async with self.connection() as conn:
            cur = await conn.execute(
                """
                INSERT INTO room_group_grants (room_id, okta_group, role, added_by)
                VALUES (%s, %s, %s, %s)
                ON CONFLICT (room_id, okta_group) DO UPDATE SET role = EXCLUDED.role
                RETURNING *
                """,
                (room_id, okta_group, validated_role, added_by),
            )
            row = await cur.fetchone()
            await conn.commit()
        assert row is not None
        return RoomGroupGrantRecord.model_validate(row)

    async def delete_room_group_grant(self, room_id: UUID, okta_group: str) -> bool:
        async with self.connection() as conn:
            cur = await conn.execute(
                """
                DELETE FROM room_group_grants
                WHERE room_id = %s AND okta_group = %s
                RETURNING room_id
                """,
                (room_id, okta_group),
            )
            row = await cur.fetchone()
            await conn.commit()
        return row is not None

    async def resolve_room_role(
        self,
        room_id: UUID,
        user_subject: str,
        user_groups: list[str],
    ) -> tuple[RoomRecord | None, RoomRole | None]:
        room = await self.get_room(room_id)
        if room is None:
            return None, None
        member = await self.get_room_member(room_id, user_subject)
        grants = await self.list_room_group_grants(room_id)
        role = resolve_effective_room_role(
            room,
            user_subject=user_subject,
            user_groups=user_groups,
            member_role=member.role if member else None,
            group_grants=grants,
        )
        return room, role

    async def list_room_pins(self, room_id: UUID) -> list[RoomPinnedDocRecord]:
        async with self.connection() as conn:
            cur = await conn.execute(
                "SELECT * FROM room_pinned_docs WHERE room_id = %s ORDER BY pinned_at DESC",
                (room_id,),
            )
            rows = await cur.fetchall()
        return [RoomPinnedDocRecord.model_validate(r) for r in rows]

    async def create_room_pin(
        self,
        *,
        room_id: UUID,
        parent_doc_id: str,
        title: str,
        source_type: str,
        url: str,
        pinned_by: str,
        note: str = "",
    ) -> RoomPinnedDocRecord:
        async with self.connection() as conn:
            cur = await conn.execute(
                """
                INSERT INTO room_pinned_docs (
                    room_id, parent_doc_id, title, source_type, url, note, pinned_by
                ) VALUES (%s, %s, %s, %s, %s, %s, %s)
                ON CONFLICT (room_id, parent_doc_id) DO UPDATE SET
                    title = EXCLUDED.title,
                    url = EXCLUDED.url,
                    note = EXCLUDED.note,
                    pinned_at = now()
                RETURNING *
                """,
                (room_id, parent_doc_id, title, source_type, url, note, pinned_by),
            )
            row = await cur.fetchone()
            await conn.commit()
        assert row is not None
        return RoomPinnedDocRecord.model_validate(row)

    async def delete_room_pin(self, room_id: UUID, pin_id: UUID) -> bool:
        async with self.connection() as conn:
            cur = await conn.execute(
                "DELETE FROM room_pinned_docs WHERE id = %s AND room_id = %s RETURNING id",
                (pin_id, room_id),
            )
            row = await cur.fetchone()
            await conn.commit()
        return row is not None

    # --- 3. Chats, Messages & Multi-Replica HITL Approvals ---

    async def create_chat(
        self, room_id: UUID, created_by: str, title: str = "New Chat"
    ) -> ChatRecord:
        async with self.connection() as conn:
            cur = await conn.execute(
                """
                INSERT INTO room_chats (room_id, title, created_by)
                VALUES (%s, %s, %s)
                RETURNING *
                """,
                (room_id, title, created_by),
            )
            row = await cur.fetchone()
            await conn.commit()
        assert row is not None
        return ChatRecord.model_validate(row)

    async def get_chat(self, chat_id: UUID) -> ChatRecord | None:
        async with self.connection() as conn:
            cur = await conn.execute("SELECT * FROM room_chats WHERE id = %s", (chat_id,))
            row = await cur.fetchone()
        return ChatRecord.model_validate(row) if row else None

    async def list_room_chats(
        self, room_id: UUID, *, limit: int = 50, offset: int = 0
    ) -> list[ChatRecord]:
        async with self.connection() as conn:
            cur = await conn.execute(
                """
                SELECT * FROM room_chats
                WHERE room_id = %s
                ORDER BY updated_at DESC, id DESC
                LIMIT %s OFFSET %s
                """,
                (room_id, limit, offset),
            )
            rows = await cur.fetchall()
        return [ChatRecord.model_validate(r) for r in rows]

    async def update_chat_title(self, chat_id: UUID, title: str) -> ChatRecord | None:
        async with self.connection() as conn:
            cur = await conn.execute(
                """
                UPDATE room_chats
                SET title = %s, updated_at = now()
                WHERE id = %s
                RETURNING *
                """,
                (title, chat_id),
            )
            row = await cur.fetchone()
            await conn.commit()
        return ChatRecord.model_validate(row) if row else None

    async def delete_chat(self, chat_id: UUID) -> bool:
        async with self.connection() as conn:
            cur = await conn.execute(
                "DELETE FROM room_chats WHERE id = %s RETURNING id",
                (chat_id,),
            )
            row = await cur.fetchone()
            await conn.commit()
        return row is not None

    async def acquire_chat_turn(self, chat_id: UUID, turn_id: UUID) -> bool:
        async with self.connection() as conn:
            cur = await conn.execute(
                """
                UPDATE room_chats
                SET active_turn_id = %s, cancel_requested = FALSE, updated_at = now()
                WHERE id = %s AND active_turn_id IS NULL
                RETURNING id
                """,
                (turn_id, chat_id),
            )
            row = await cur.fetchone()
            await conn.commit()
        return row is not None

    async def release_chat_turn(self, chat_id: UUID, turn_id: UUID) -> None:
        async with self.connection() as conn:
            await conn.execute(
                """
                UPDATE room_chats
                SET active_turn_id = NULL, cancel_requested = FALSE, updated_at = now()
                WHERE id = %s AND active_turn_id = %s
                """,
                (chat_id, turn_id),
            )
            await conn.commit()

    async def request_chat_cancel(self, chat_id: UUID) -> bool:
        async with self.connection() as conn:
            cur = await conn.execute(
                """
                UPDATE room_chats
                SET cancel_requested = TRUE, updated_at = now()
                WHERE id = %s AND active_turn_id IS NOT NULL
                RETURNING id
                """,
                (chat_id,),
            )
            row = await cur.fetchone()
            await conn.commit()
        return row is not None

    async def is_chat_cancel_requested(self, chat_id: UUID) -> bool:
        async with self.connection() as conn:
            cur = await conn.execute(
                "SELECT cancel_requested FROM room_chats WHERE id = %s",
                (chat_id,),
            )
            row = await cur.fetchone()
        return bool(row and row["cancel_requested"])

    async def append_chat_message(
        self,
        *,
        chat_id: UUID,
        role: MessageRole,
        content: str,
        created_by: str,
        status: MessageStatus = "completed",
        model: str | None = None,
        tool_calls: list[dict[str, Any]] | None = None,
        citations: list[dict[str, Any]] | None = None,
        attached_artifact_ids: list[str] | None = None,
        produced_artifact_ids: list[str] | None = None,
    ) -> ChatMessageRecord:
        async with self.connection() as conn:
            # Lock chat row briefly to serialize seq allocation cleanly
            await conn.execute("SELECT id FROM room_chats WHERE id = %s FOR UPDATE", (chat_id,))
            cur_seq = await conn.execute(
                "SELECT COALESCE(MAX(seq), 0) + 1 AS next_seq "
                "FROM chat_messages WHERE chat_id = %s",
                (chat_id,),
            )
            seq_row = await cur_seq.fetchone()
            next_seq = int(seq_row["next_seq"]) if seq_row else 1

            cur = await conn.execute(
                """
                INSERT INTO chat_messages (
                    chat_id, seq, role, content, status, model,
                    tool_calls, citations, attached_artifact_ids,
                    produced_artifact_ids, created_by
                ) VALUES (%s, %s, %s, %s, %s, %s, %s::jsonb, %s::jsonb, %s::jsonb, %s::jsonb, %s)
                RETURNING *
                """,
                (
                    chat_id,
                    next_seq,
                    role,
                    content,
                    status,
                    model,
                    json.dumps(tool_calls or []),
                    json.dumps(citations or []),
                    json.dumps(attached_artifact_ids or []),
                    json.dumps(produced_artifact_ids or []),
                    created_by,
                ),
            )
            row = await cur.fetchone()
            await conn.execute(
                "UPDATE room_chats SET updated_at = now() WHERE id = %s",
                (chat_id,),
            )
            await conn.commit()
        assert row is not None
        return ChatMessageRecord.model_validate(row)

    async def update_chat_message(
        self,
        message_id: UUID,
        *,
        content: str | None = None,
        status: MessageStatus | None = None,
        tool_calls: list[dict[str, Any]] | None = None,
        citations: list[dict[str, Any]] | None = None,
        produced_artifact_ids: list[str] | None = None,
    ) -> ChatMessageRecord | None:
        sets: list[str] = []
        params: list[Any] = []
        if content is not None:
            sets.append("content = %s")
            params.append(content)
        if status is not None:
            sets.append("status = %s")
            params.append(status)
        if tool_calls is not None:
            sets.append("tool_calls = %s::jsonb")
            params.append(json.dumps(tool_calls))
        if citations is not None:
            sets.append("citations = %s::jsonb")
            params.append(json.dumps(citations))
        if produced_artifact_ids is not None:
            sets.append("produced_artifact_ids = %s::jsonb")
            params.append(json.dumps(produced_artifact_ids))
        if not sets:
            return None
        params.append(message_id)
        async with self.connection() as conn:
            cur = await conn.execute(
                f"UPDATE chat_messages SET {', '.join(sets)} WHERE id = %s RETURNING *",
                params,
            )
            row = await cur.fetchone()
            await conn.commit()
        return ChatMessageRecord.model_validate(row) if row else None

    async def list_chat_messages(
        self, chat_id: UUID, *, limit: int = 100, after_seq: int = 0
    ) -> list[ChatMessageRecord]:
        async with self.connection() as conn:
            cur = await conn.execute(
                """
                SELECT * FROM chat_messages
                WHERE chat_id = %s AND seq > %s
                ORDER BY seq ASC
                LIMIT %s
                """,
                (chat_id, after_seq, limit),
            )
            rows = await cur.fetchall()
        return [ChatMessageRecord.model_validate(r) for r in rows]

    async def create_tool_approval(
        self, approval: ToolApprovalRecord
    ) -> ToolApprovalRecord:
        async with self.connection() as conn:
            cur = await conn.execute(
                """
                INSERT INTO tool_approvals (
                    id, chat_id, message_id, room_id, user_subject, tool_call_id,
                    mcp_server_id, tool_name, arguments_json, arguments_sha256,
                    status, expires_at
                ) VALUES (%s, %s, %s, %s, %s, %s, %s, %s, %s::jsonb, %s, %s, %s)
                RETURNING *
                """,
                (
                    approval.id,
                    approval.chat_id,
                    approval.message_id,
                    approval.room_id,
                    approval.user_subject,
                    approval.tool_call_id,
                    approval.mcp_server_id,
                    approval.tool_name,
                    json.dumps(approval.arguments_json),
                    approval.arguments_sha256,
                    approval.status,
                    approval.expires_at,
                ),
            )
            row = await cur.fetchone()
            await conn.commit()
        assert row is not None
        return ToolApprovalRecord.model_validate(row)

    async def get_tool_approval(self, approval_id: UUID) -> ToolApprovalRecord | None:
        async with self.connection() as conn:
            cur = await conn.execute(
                "SELECT * FROM tool_approvals WHERE id = %s",
                (approval_id,),
            )
            row = await cur.fetchone()
        return ToolApprovalRecord.model_validate(row) if row else None

    async def list_pending_approvals(
        self, chat_id: UUID, user_subject: str
    ) -> list[ToolApprovalRecord]:
        async with self.connection() as conn:
            cur = await conn.execute(
                """
                SELECT * FROM tool_approvals
                WHERE chat_id = %s AND user_subject = %s
                  AND status = 'pending' AND expires_at > now()
                ORDER BY created_at ASC
                """,
                (chat_id, user_subject),
            )
            rows = await cur.fetchall()
        return [ToolApprovalRecord.model_validate(r) for r in rows]

    async def decide_tool_approval(
        self,
        *,
        approval_id: UUID,
        chat_id: UUID,
        user_subject: str,
        decision_status: ApprovalStatus,
        arguments_sha256: str,
    ) -> ToolApprovalRecord | None:
        """Atomically approve or deny a pending HITL tool approval (§6.2)."""
        if decision_status not in ("approved", "denied"):
            raise ValidationError("decision_status must be 'approved' or 'denied'.")
        async with self.connection() as conn:
            cur = await conn.execute(
                """
                UPDATE tool_approvals
                SET status = %s, decided_at = now()
                WHERE id = %s
                  AND chat_id = %s
                  AND user_subject = %s
                  AND status = 'pending'
                  AND expires_at > now()
                  AND arguments_sha256 = %s
                RETURNING *
                """,
                (
                    decision_status,
                    approval_id,
                    chat_id,
                    user_subject,
                    arguments_sha256,
                ),
            )
            row = await cur.fetchone()
            await conn.commit()
        return ToolApprovalRecord.model_validate(row) if row else None

    async def mark_tool_approval_executed(self, approval_id: UUID) -> None:
        async with self.connection() as conn:
            await conn.execute(
                "UPDATE tool_approvals SET status = 'executed' WHERE id = %s",
                (approval_id,),
            )
            await conn.commit()

    # --- 4. Artifacts, Versions, Quota Reservation, FTS & Processing Jobs ---

    async def reserve_room_quota(self, room_id: UUID, size_bytes: int) -> bool:
        """Atomically reserve room storage quota before presigned upload (§5.2)."""
        async with self.connection() as conn:
            cur = await conn.execute(
                """
                UPDATE rooms
                SET storage_reserved_bytes = storage_reserved_bytes + %s
                WHERE id = %s
                  AND deleted_at IS NULL
                  AND storage_used_bytes + storage_reserved_bytes + %s <= storage_quota_bytes
                RETURNING id
                """,
                (size_bytes, room_id, size_bytes),
            )
            row = await cur.fetchone()
            await conn.commit()
        return row is not None

    async def release_room_quota_reservation(self, room_id: UUID, size_bytes: int) -> None:
        async with self.connection() as conn:
            await conn.execute(
                """
                UPDATE rooms
                SET storage_reserved_bytes = GREATEST(0, storage_reserved_bytes - %s)
                WHERE id = %s
                """,
                (size_bytes, room_id),
            )
            await conn.commit()

    async def commit_room_quota(
        self, room_id: UUID, *, reserved_bytes: int, actual_bytes: int
    ) -> None:
        async with self.connection() as conn:
            await conn.execute(
                """
                UPDATE rooms
                SET storage_reserved_bytes = GREATEST(0, storage_reserved_bytes - %s),
                    storage_used_bytes = storage_used_bytes + %s,
                    updated_at = now()
                WHERE id = %s
                """,
                (reserved_bytes, actual_bytes, room_id),
            )
            await conn.commit()

    async def create_or_get_artifact(
        self,
        *,
        room_id: UUID,
        name: str,
        mime_type: str,
        kind: ArtifactKind,
        created_by: str,
        artifact_id: UUID | None = None,
    ) -> ArtifactRecord:
        async with self.connection() as conn:
            if artifact_id is not None:
                cur = await conn.execute(
                    "SELECT * FROM room_artifacts "
                    "WHERE id = %s AND room_id = %s AND deleted_at IS NULL",
                    (artifact_id, room_id),
                )
                row = await cur.fetchone()
                if row is not None:
                    return ArtifactRecord.model_validate(row)

            cur = await conn.execute(
                """
                SELECT * FROM room_artifacts
                WHERE room_id = %s AND name = %s AND deleted_at IS NULL
                """,
                (room_id, name),
            )
            existing = await cur.fetchone()
            if existing is not None:
                return ArtifactRecord.model_validate(existing)

            cur = await conn.execute(
                """
                INSERT INTO room_artifacts (room_id, name, mime_type, kind, created_by)
                VALUES (%s, %s, %s, %s, %s)
                RETURNING *
                """,
                (room_id, name, mime_type, kind, created_by),
            )
            row = await cur.fetchone()
            await conn.commit()
        assert row is not None
        return ArtifactRecord.model_validate(row)

    async def get_artifact(
        self, artifact_id: UUID, *, include_deleted: bool = False
    ) -> ArtifactRecord | None:
        sql = "SELECT * FROM room_artifacts WHERE id = %s"
        if not include_deleted:
            sql += " AND deleted_at IS NULL"
        async with self.connection() as conn:
            cur = await conn.execute(sql, (artifact_id,))
            row = await cur.fetchone()
        return ArtifactRecord.model_validate(row) if row else None

    async def get_artifact_by_name(
        self, room_id: UUID, name: str
    ) -> ArtifactRecord | None:
        async with self.connection() as conn:
            cur = await conn.execute(
                """
                SELECT * FROM room_artifacts
                WHERE room_id = %s AND name = %s AND deleted_at IS NULL
                """,
                (room_id, name),
            )
            row = await cur.fetchone()
        return ArtifactRecord.model_validate(row) if row else None

    async def list_room_artifacts(
        self,
        room_id: UUID,
        *,
        kind: ArtifactKind | None = None,
        query: str | None = None,
        limit: int = 50,
        offset: int = 0,
    ) -> list[ArtifactRecord]:
        conditions = ["room_id = %s", "deleted_at IS NULL", "current_version > 0"]
        params: list[Any] = [room_id]
        if kind is not None:
            conditions.append("kind = %s")
            params.append(kind)
        if query:
            conditions.append("name ILIKE %s")
            params.append(f"%{query}%")
        params.extend([limit, offset])

        async with self.connection() as conn:
            cur = await conn.execute(
                f"""
                SELECT * FROM room_artifacts
                WHERE {' AND '.join(conditions)}
                ORDER BY updated_at DESC, id DESC
                LIMIT %s OFFSET %s
                """,
                params,
            )
            rows = await cur.fetchall()
        return [ArtifactRecord.model_validate(r) for r in rows]

    async def allocate_next_artifact_version(
        self,
        *,
        artifact_id: UUID,
        room_id: UUID,
        pending_key: str | None,
        storage_key: str | None,
        expected_size_bytes: int,
        expected_mime_type: str,
        created_by: str,
        upload_status: UploadStatus = "pending",
        processing_status: ProcessingStatus = "queued",
        change_summary: str = "",
        upload_expires_at: datetime | None = None,
        max_versions: int = 50,
    ) -> ArtifactVersionRecord:
        async with self.connection() as conn:
            await conn.execute(
                "SELECT id FROM room_artifacts WHERE id = %s FOR UPDATE",
                (artifact_id,),
            )
            cur_v = await conn.execute(
                """
                SELECT COALESCE(MAX(version), 0) + 1 AS next_version
                FROM room_artifact_versions
                WHERE artifact_id = %s
                """,
                (artifact_id,),
            )
            v_row = await cur_v.fetchone()
            next_version = int(v_row["next_version"]) if v_row else 1
            if next_version > max_versions:
                await conn.rollback()
                raise ConflictError(
                    f"Artifact has reached maximum version limit ({max_versions}).",
                    code="MAX_VERSIONS_EXCEEDED",
                )

            cur = await conn.execute(
                """
                INSERT INTO room_artifact_versions (
                    artifact_id, room_id, version, pending_key, storage_key,
                    expected_size_bytes, expected_mime_type, upload_status,
                    processing_status, change_summary, created_by, upload_expires_at
                ) VALUES (%s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s)
                RETURNING *
                """,
                (
                    artifact_id,
                    room_id,
                    next_version,
                    pending_key,
                    storage_key,
                    expected_size_bytes,
                    expected_mime_type,
                    upload_status,
                    processing_status,
                    change_summary,
                    created_by,
                    upload_expires_at,
                ),
            )
            row = await cur.fetchone()
            await conn.commit()
        assert row is not None
        return ArtifactVersionRecord.model_validate(row)

    async def get_artifact_version(
        self, artifact_id: UUID, version: int
    ) -> ArtifactVersionRecord | None:
        async with self.connection() as conn:
            cur = await conn.execute(
                """
                SELECT * FROM room_artifact_versions
                WHERE artifact_id = %s AND version = %s
                """,
                (artifact_id, version),
            )
            row = await cur.fetchone()
        return ArtifactVersionRecord.model_validate(row) if row else None

    async def get_artifact_version_by_id(
        self, version_id: UUID
    ) -> ArtifactVersionRecord | None:
        async with self.connection() as conn:
            cur = await conn.execute(
                "SELECT * FROM room_artifact_versions WHERE id = %s",
                (version_id,),
            )
            row = await cur.fetchone()
        return ArtifactVersionRecord.model_validate(row) if row else None

    async def list_artifact_versions(
        self, artifact_id: UUID
    ) -> list[ArtifactVersionRecord]:
        async with self.connection() as conn:
            cur = await conn.execute(
                """
                SELECT * FROM room_artifact_versions
                WHERE artifact_id = %s AND upload_status = 'uploaded'
                ORDER BY version DESC
                """,
                (artifact_id,),
            )
            rows = await cur.fetchall()
        return [ArtifactVersionRecord.model_validate(r) for r in rows]

    async def transition_upload_status(
        self,
        version_id: UUID,
        *,
        from_status: UploadStatus,
        to_status: UploadStatus,
    ) -> ArtifactVersionRecord | None:
        async with self.connection() as conn:
            cur = await conn.execute(
                """
                UPDATE room_artifact_versions
                SET upload_status = %s
                WHERE id = %s AND upload_status = %s
                RETURNING *
                """,
                (to_status, version_id, from_status),
            )
            row = await cur.fetchone()
            await conn.commit()
        return ArtifactVersionRecord.model_validate(row) if row else None

    async def finalize_artifact_version_upload(
        self,
        version_id: UUID,
        *,
        storage_key: str,
        size_bytes: int,
        content_sha256: str,
        mime_type: str | None = None,
        processing_status: ProcessingStatus = "queued",
    ) -> ArtifactVersionRecord | None:
        """Atomically mark upload completed, advance current_version, and commit quota (§5.2)."""
        async with self.connection() as conn:
            cur = await conn.execute(
                """
                UPDATE room_artifact_versions
                SET upload_status = 'uploaded',
                    processing_status = %s,
                    storage_key = %s,
                    size_bytes = %s,
                    content_sha256 = %s
                WHERE id = %s AND upload_status IN ('pending', 'completing')
                RETURNING *
                """,
                (processing_status, storage_key, size_bytes, content_sha256, version_id),
            )
            row = await cur.fetchone()
            if not row:
                await conn.rollback()
                return None

            version_rec = ArtifactVersionRecord.model_validate(row)
            await conn.execute(
                """
                UPDATE room_artifacts
                SET current_version = GREATEST(current_version, %s),
                    size_bytes = %s,
                    mime_type = COALESCE(%s, mime_type),
                    updated_at = now()
                WHERE id = %s
                """,
                (version_rec.version, size_bytes, mime_type, version_rec.artifact_id),
            )
            await conn.execute(
                """
                UPDATE rooms
                SET storage_reserved_bytes = GREATEST(0, storage_reserved_bytes - %s),
                    storage_used_bytes = storage_used_bytes + %s,
                    updated_at = now()
                WHERE id = %s
                """,
                (version_rec.expected_size_bytes, size_bytes, version_rec.room_id),
            )
            await conn.commit()
        return version_rec

    async def update_artifact_version_processing(
        self,
        version_id: UUID,
        *,
        processing_status: ProcessingStatus,
        thumb_key: str | None = None,
        extracted_key: str | None = None,
        page_count: int | None = None,
        extraction_truncated: bool | None = None,
        search_text: str | None = None,
    ) -> None:
        sets: list[str] = ["processing_status = %s"]
        params: list[Any] = [processing_status]
        if thumb_key is not None:
            sets.append("thumb_key = %s")
            params.append(thumb_key)
        if extracted_key is not None:
            sets.append("extracted_key = %s")
            params.append(extracted_key)
        if page_count is not None:
            sets.append("page_count = %s")
            params.append(page_count)
        if extraction_truncated is not None:
            sets.append("extraction_truncated = %s")
            params.append(extraction_truncated)
        if search_text is not None:
            sets.append("search_tsv = to_tsvector('english', %s)")
            params.append(search_text)
        params.append(version_id)

        async with self.connection() as conn:
            await conn.execute(
                f"UPDATE room_artifact_versions SET {', '.join(sets)} WHERE id = %s",
                params,
            )
            await conn.commit()

    async def soft_delete_artifact(self, artifact_id: UUID) -> bool:
        async with self.connection() as conn:
            cur = await conn.execute(
                """
                UPDATE room_artifacts
                SET deleted_at = now(), updated_at = now()
                WHERE id = %s AND deleted_at IS NULL
                RETURNING id
                """,
                (artifact_id,),
            )
            row = await cur.fetchone()
            await conn.commit()
        return row is not None

    async def reap_expired_pending_uploads(self) -> int:
        """Mark expired pending uploads as 'expired' and release reserved room quota (§5.2)."""
        async with self.connection() as conn:
            cur = await conn.execute(
                """
                WITH expired AS (
                    UPDATE room_artifact_versions
                    SET upload_status = 'expired', processing_status = 'skipped'
                    WHERE upload_status = 'pending' AND upload_expires_at < now()
                    RETURNING room_id, expected_size_bytes
                ),
                totals AS (
                    SELECT room_id, SUM(expected_size_bytes) AS total_bytes
                    FROM expired
                    GROUP BY room_id
                ),
                released AS (
                    UPDATE rooms r
                    SET storage_reserved_bytes = GREATEST(
                        0, r.storage_reserved_bytes - t.total_bytes
                    )
                    FROM totals t
                    WHERE r.id = t.room_id
                )
                SELECT COUNT(*) AS cnt FROM expired
                """
            )
            row = await cur.fetchone()
            await conn.commit()
        return int(row["cnt"]) if row else 0

    async def list_gc_eligible_artifacts(
        self, *, retention_days: int = 30, limit: int = 100
    ) -> list[ArtifactRecord]:
        cutoff = datetime.now(timezone.utc) - timedelta(days=retention_days)
        async with self.connection() as conn:
            cur = await conn.execute(
                """
                SELECT a.*
                FROM room_artifacts a
                JOIN rooms r ON r.id = a.room_id
                WHERE (a.deleted_at IS NOT NULL AND a.deleted_at < %s)
                   OR (r.deleted_at IS NOT NULL AND r.deleted_at < %s)
                ORDER BY COALESCE(a.deleted_at, r.deleted_at) ASC
                LIMIT %s
                """,
                (cutoff, cutoff, limit),
            )
            rows = await cur.fetchall()
        return [ArtifactRecord.model_validate(r) for r in rows]

    async def hard_delete_artifact(
        self, artifact_id: UUID, *, decrement_room_bytes: int = 0
    ) -> None:
        async with self.connection() as conn:
            cur = await conn.execute(
                "DELETE FROM room_artifacts WHERE id = %s RETURNING room_id",
                (artifact_id,),
            )
            row = await cur.fetchone()
            if row and decrement_room_bytes > 0:
                await conn.execute(
                    """
                    UPDATE rooms
                    SET storage_used_bytes = GREATEST(0, storage_used_bytes - %s)
                    WHERE id = %s
                    """,
                    (decrement_room_bytes, row["room_id"]),
                )
            await conn.commit()

    async def search_room_artifacts_fts(
        self,
        room_id: UUID,
        query: str,
        *,
        artifact_ids: list[UUID] | None = None,
        limit: int = 10,
    ) -> list[dict[str, Any]]:
        """Postgres full-text search across active current versions in a room."""
        conditions = [
            "a.room_id = %s",
            "a.deleted_at IS NULL",
            "v.version = a.current_version",
            "v.upload_status = 'uploaded'",
            "v.search_tsv @@ plainto_tsquery('english', %s)",
        ]
        params: list[Any] = [query, room_id, query]
        if artifact_ids:
            conditions.append("a.id = ANY(%s)")
            params.append(artifact_ids)
        params.append(limit)

        async with self.connection() as conn:
            cur = await conn.execute(
                f"""
                SELECT
                    a.id AS artifact_id,
                    a.room_id,
                    a.name AS artifact_name,
                    a.kind,
                    v.version,
                    v.page_count,
                    ts_rank(v.search_tsv, plainto_tsquery('english', %s)) AS score
                FROM room_artifacts a
                JOIN room_artifact_versions v ON v.artifact_id = a.id
                WHERE {' AND '.join(conditions)}
                ORDER BY score DESC
                LIMIT %s
                """,
                params,
            )
            rows = await cur.fetchall()
        return [dict(r) for r in rows]

    async def enqueue_processing_job(
        self,
        *,
        room_id: UUID,
        artifact_id: UUID,
        job_type: JobType,
        artifact_version_id: UUID | None = None,
        priority: int = 0,
        max_attempts: int = 3,
    ) -> ProcessingJobRecord:
        async with self.connection() as conn:
            cur = await conn.execute(
                """
                INSERT INTO artifact_processing_jobs (
                    room_id, artifact_id, artifact_version_id, job_type, priority, max_attempts
                ) VALUES (%s, %s, %s, %s, %s, %s)
                RETURNING *
                """,
                (room_id, artifact_id, artifact_version_id, job_type, priority, max_attempts),
            )
            row = await cur.fetchone()
            await conn.commit()
        assert row is not None
        return ProcessingJobRecord.model_validate(row)

    async def claim_next_processing_job(
        self,
        worker_id: str,
        *,
        lease_seconds: int = 300,
    ) -> ProcessingJobRecord | None:
        """Atomically claim the highest-priority ready job via FOR UPDATE SKIP LOCKED (§9.2)."""
        async with self.connection() as conn:
            cur = await conn.execute(
                """
                WITH next_job AS (
                    SELECT id FROM artifact_processing_jobs
                    WHERE status = 'queued' AND run_after <= now()
                    ORDER BY priority DESC, run_after ASC, id ASC
                    LIMIT 1
                    FOR UPDATE SKIP LOCKED
                )
                UPDATE artifact_processing_jobs j
                SET status = 'running',
                    attempts = attempts + 1,
                    locked_by = %s,
                    locked_at = now(),
                    started_at = COALESCE(started_at, now()),
                    lease_expires_at = now() + (%s * interval '1 second')
                FROM next_job
                WHERE j.id = next_job.id
                RETURNING j.*
                """,
                (worker_id, lease_seconds),
            )
            row = await cur.fetchone()
            await conn.commit()
        return ProcessingJobRecord.model_validate(row) if row else None

    async def complete_processing_job(self, job_id: int) -> None:
        async with self.connection() as conn:
            await conn.execute(
                """
                UPDATE artifact_processing_jobs
                SET status = 'completed',
                    completed_at = now(),
                    locked_by = NULL,
                    lease_expires_at = NULL
                WHERE id = %s
                """,
                (job_id,),
            )
            await conn.commit()

    async def fail_processing_job(self, job_id: int, error_message: str) -> None:
        async with self.connection() as conn:
            await conn.execute(
                """
                UPDATE artifact_processing_jobs
                SET status = CASE
                        WHEN attempts >= max_attempts THEN 'dead_letter'
                        ELSE 'queued'
                    END,
                    run_after = now() + (attempts * interval '30 seconds'),
                    locked_by = NULL,
                    locked_at = NULL,
                    lease_expires_at = NULL,
                    error = %s
                WHERE id = %s
                """,
                (error_message[:4000], job_id),
            )
            await conn.commit()

    async def reclaim_stale_processing_jobs(self) -> int:
        """Reclaim running jobs whose worker lease has expired (§9.2)."""
        async with self.connection() as conn:
            cur = await conn.execute(
                """
                UPDATE artifact_processing_jobs
                SET status = CASE
                        WHEN attempts >= max_attempts THEN 'dead_letter'
                        ELSE 'queued'
                    END,
                    run_after = now() + (attempts * interval '30 seconds'),
                    locked_by = NULL,
                    locked_at = NULL,
                    lease_expires_at = NULL,
                    error = COALESCE(error, 'worker lease expired')
                WHERE status = 'running' AND lease_expires_at < now()
                """
            )
            count = int(cur.rowcount or 0)
            await conn.commit()
        return count

    # --- 5. Skills, Versions & Room Bindings ---

    async def create_skill(
        self,
        skill: SkillRecord,
        *,
        raw_skill_markdown: str,
        group_grants: list[str] | None = None,
        change_summary: str = "",
    ) -> SkillRecord:
        async with self.connection() as conn:
            cur = await conn.execute(
                """
                INSERT INTO skills (
                    id, slug, name, description, body_markdown, tags, allowed_tools,
                    owner_subject, visibility, is_org_curated, current_version
                ) VALUES (%s, %s, %s, %s, %s, %s::jsonb, %s::jsonb, %s, %s, %s, 1)
                RETURNING *
                """,
                (
                    skill.id,
                    skill.slug,
                    skill.name,
                    skill.description,
                    skill.body_markdown,
                    json.dumps(skill.tags),
                    json.dumps(skill.allowed_tools),
                    skill.owner_subject,
                    skill.visibility,
                    skill.is_org_curated,
                ),
            )
            row = await cur.fetchone()
            assert row is not None
            await conn.execute(
                """
                INSERT INTO skill_versions (
                    skill_id, version, raw_skill_markdown, description, body_markdown,
                    change_summary, created_by
                ) VALUES (%s, 1, %s, %s, %s, %s, %s)
                """,
                (
                    row["id"],
                    raw_skill_markdown,
                    skill.description,
                    skill.body_markdown,
                    change_summary,
                    skill.owner_subject,
                ),
            )
            for grp in group_grants or []:
                await conn.execute(
                    """
                    INSERT INTO skill_group_grants (skill_id, okta_group)
                    VALUES (%s, %s)
                    ON CONFLICT DO NOTHING
                    """,
                    (row["id"], grp),
                )
            await conn.commit()
        return SkillRecord.model_validate(row)

    async def get_skill(self, skill_id: UUID) -> SkillRecord | None:
        async with self.connection() as conn:
            cur = await conn.execute("SELECT * FROM skills WHERE id = %s", (skill_id,))
            row = await cur.fetchone()
        return SkillRecord.model_validate(row) if row else None

    async def list_accessible_skills(
        self,
        user_subject: str,
        user_groups: list[str],
        *,
        scope: str | None = None,
        query: str | None = None,
        limit: int = 50,
    ) -> list[SkillRecord]:
        conditions: list[str] = []
        params: list[Any] = []
        if scope == "mine":
            conditions.append("s.owner_subject = %s")
            params.append(user_subject)
        elif scope == "org_wide":
            conditions.append("s.visibility = 'org_wide'")
        elif scope == "shared":
            conditions.append(
                "(s.owner_subject <> %s AND s.visibility = 'group' AND EXISTS ("
                "SELECT 1 FROM skill_group_grants g WHERE g.skill_id = s.id "
                "AND g.okta_group = ANY(%s)))"
            )
            params.extend([user_subject, user_groups])
        else:
            conditions.append(
                "(s.owner_subject = %s OR s.visibility = 'org_wide' "
                "OR (s.visibility = 'group' AND EXISTS ("
                "SELECT 1 FROM skill_group_grants g WHERE g.skill_id = s.id "
                "AND g.okta_group = ANY(%s))))"
            )
            params.extend([user_subject, user_groups])

        if query:
            conditions.append("(s.name ILIKE %s OR s.slug ILIKE %s OR s.description ILIKE %s)")
            like = f"%{query}%"
            params.extend([like, like, like])

        params.append(limit)
        async with self.connection() as conn:
            cur = await conn.execute(
                f"""
                SELECT s.* FROM skills s
                WHERE {' AND '.join(conditions)}
                ORDER BY s.updated_at DESC
                LIMIT %s
                """,
                params,
            )
            rows = await cur.fetchall()
        return [SkillRecord.model_validate(r) for r in rows]

    async def update_skill(
        self,
        skill_id: UUID,
        *,
        name: str,
        description: str,
        body_markdown: str,
        tags: list[str],
        allowed_tools: list[str],
        raw_skill_markdown: str,
        updated_by: str,
        visibility: SkillVisibility | None = None,
        group_grants: list[str] | None = None,
        change_summary: str = "",
    ) -> SkillRecord | None:
        async with self.connection() as conn:
            cur = await conn.execute(
                """
                UPDATE skills
                SET name = %s,
                    description = %s,
                    body_markdown = %s,
                    tags = %s::jsonb,
                    allowed_tools = %s::jsonb,
                    visibility = COALESCE(%s, visibility),
                    current_version = current_version + 1,
                    updated_at = now()
                WHERE id = %s
                RETURNING *
                """,
                (
                    name,
                    description,
                    body_markdown,
                    json.dumps(tags),
                    json.dumps(allowed_tools),
                    visibility,
                    skill_id,
                ),
            )
            row = await cur.fetchone()
            if not row:
                await conn.rollback()
                return None

            await conn.execute(
                """
                INSERT INTO skill_versions (
                    skill_id, version, raw_skill_markdown, description, body_markdown,
                    change_summary, created_by
                ) VALUES (%s, %s, %s, %s, %s, %s, %s)
                """,
                (
                    skill_id,
                    row["current_version"],
                    raw_skill_markdown,
                    description,
                    body_markdown,
                    change_summary,
                    updated_by,
                ),
            )
            if group_grants is not None:
                await conn.execute(
                    "DELETE FROM skill_group_grants WHERE skill_id = %s",
                    (skill_id,),
                )
                for grp in group_grants:
                    await conn.execute(
                        """
                        INSERT INTO skill_group_grants (skill_id, okta_group)
                        VALUES (%s, %s)
                        ON CONFLICT DO NOTHING
                        """,
                        (skill_id, grp),
                    )
            await conn.commit()
        return SkillRecord.model_validate(row)

    async def delete_skill(self, skill_id: UUID) -> bool:
        async with self.connection() as conn:
            cur = await conn.execute(
                "DELETE FROM skills WHERE id = %s RETURNING id",
                (skill_id,),
            )
            row = await cur.fetchone()
            await conn.commit()
        return row is not None

    async def list_skill_versions(self, skill_id: UUID) -> list[SkillVersionRecord]:
        async with self.connection() as conn:
            cur = await conn.execute(
                "SELECT * FROM skill_versions WHERE skill_id = %s ORDER BY version DESC",
                (skill_id,),
            )
            rows = await cur.fetchall()
        return [SkillVersionRecord.model_validate(r) for r in rows]

    async def list_skill_group_grants(self, skill_id: UUID) -> list[str]:
        async with self.connection() as conn:
            cur = await conn.execute(
                "SELECT okta_group FROM skill_group_grants WHERE skill_id = %s ORDER BY okta_group",
                (skill_id,),
            )
            rows = await cur.fetchall()
        return [str(r["okta_group"]) for r in rows]

    async def set_room_skills(
        self, room_id: UUID, skill_ids: list[UUID], *, enabled_by: str
    ) -> list[UUID]:
        async with self.connection() as conn:
            await conn.execute("DELETE FROM room_skills WHERE room_id = %s", (room_id,))
            for sid in skill_ids:
                await conn.execute(
                    """
                    INSERT INTO room_skills (room_id, skill_id, enabled_by)
                    VALUES (%s, %s, %s)
                    ON CONFLICT DO NOTHING
                    """,
                    (room_id, sid, enabled_by),
                )
            await conn.commit()
        return list(skill_ids)

    async def list_room_skills(self, room_id: UUID) -> list[SkillRecord]:
        async with self.connection() as conn:
            cur = await conn.execute(
                """
                SELECT s.* FROM skills s
                JOIN room_skills rs ON rs.skill_id = s.id
                WHERE rs.room_id = %s
                ORDER BY s.slug ASC
                """,
                (room_id,),
            )
            rows = await cur.fetchall()
        return [SkillRecord.model_validate(r) for r in rows]

    # --- 6. MCP Servers, Room Bindings & Per-User Credentials ---

    async def create_mcp_server(self, server: MCPServerRecord) -> MCPServerRecord:
        async with self.connection() as conn:
            cur = await conn.execute(
                """
                INSERT INTO mcp_servers (
                    id, slug, name, url, transport, auth_mode, visibility,
                    owner_subject, is_org_catalog, is_builtin_tracehound, tool_policy
                ) VALUES (%s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s::jsonb)
                RETURNING *
                """,
                (
                    server.id,
                    server.slug,
                    server.name,
                    server.url,
                    server.transport,
                    server.auth_mode,
                    server.visibility,
                    server.owner_subject,
                    server.is_org_catalog,
                    server.is_builtin_tracehound,
                    json.dumps(server.tool_policy.model_dump()),
                ),
            )
            row = await cur.fetchone()
            await conn.commit()
        assert row is not None
        return _row_to_mcp_server(row)

    async def get_mcp_server(self, server_id: UUID) -> MCPServerRecord | None:
        async with self.connection() as conn:
            cur = await conn.execute("SELECT * FROM mcp_servers WHERE id = %s", (server_id,))
            row = await cur.fetchone()
        return _row_to_mcp_server(row) if row else None

    async def get_mcp_server_by_slug(self, slug: str) -> MCPServerRecord | None:
        async with self.connection() as conn:
            cur = await conn.execute("SELECT * FROM mcp_servers WHERE slug = %s", (slug,))
            row = await cur.fetchone()
        return _row_to_mcp_server(row) if row else None

    async def list_accessible_mcp_servers(self, user_subject: str) -> list[MCPServerRecord]:
        async with self.connection() as conn:
            cur = await conn.execute(
                """
                SELECT * FROM mcp_servers
                WHERE is_org_catalog = TRUE
                   OR visibility = 'org_wide'
                   OR owner_subject = %s
                ORDER BY is_builtin_tracehound DESC, is_org_catalog DESC, name ASC
                """,
                (user_subject,),
            )
            rows = await cur.fetchall()
        return [_row_to_mcp_server(r) for r in rows]

    async def update_mcp_server(
        self,
        server_id: UUID,
        *,
        name: str | None = None,
        url: str | None = None,
        transport: MCPTransport | None = None,
        auth_mode: MCPAuthMode | None = None,
        visibility: MCPVisibility | None = None,
        tool_policy: MCPToolPolicy | None = None,
    ) -> tuple[MCPServerRecord | None, bool]:
        """Update MCP server; atomically purges user_mcp_credentials on URL/auth_mode change."""
        async with self.connection() as conn:
            cur_existing = await conn.execute(
                "SELECT * FROM mcp_servers WHERE id = %s FOR UPDATE",
                (server_id,),
            )
            existing = await cur_existing.fetchone()
            if not existing:
                await conn.rollback()
                return None, False

            url_changed = url is not None and url != existing["url"]
            auth_changed = auth_mode is not None and auth_mode != existing["auth_mode"]
            should_purge_creds = url_changed or auth_changed

            sets: list[str] = ["updated_at = now()"]
            params: list[Any] = []
            if name is not None:
                sets.append("name = %s")
                params.append(name)
            if url is not None:
                sets.append("url = %s")
                params.append(url)
            if transport is not None:
                sets.append("transport = %s")
                params.append(transport)
            if auth_mode is not None:
                sets.append("auth_mode = %s")
                params.append(auth_mode)
            if visibility is not None:
                sets.append("visibility = %s")
                params.append(visibility)
            if tool_policy is not None:
                sets.append("tool_policy = %s::jsonb")
                params.append(json.dumps(tool_policy.model_dump()))
            params.append(server_id)

            cur = await conn.execute(
                f"UPDATE mcp_servers SET {', '.join(sets)} WHERE id = %s RETURNING *",
                params,
            )
            row = await cur.fetchone()
            if should_purge_creds:
                await conn.execute(
                    "DELETE FROM user_mcp_credentials WHERE mcp_server_id = %s",
                    (server_id,),
                )
            await conn.commit()
        assert row is not None
        return _row_to_mcp_server(row), should_purge_creds

    async def delete_mcp_server(self, server_id: UUID) -> bool:
        async with self.connection() as conn:
            cur = await conn.execute(
                "DELETE FROM mcp_servers WHERE id = %s RETURNING id",
                (server_id,),
            )
            row = await cur.fetchone()
            await conn.commit()
        return row is not None

    async def set_room_mcp_servers(
        self, room_id: UUID, mcp_server_ids: list[UUID], *, enabled_by: str
    ) -> list[UUID]:
        async with self.connection() as conn:
            await conn.execute("DELETE FROM room_mcp_servers WHERE room_id = %s", (room_id,))
            for sid in mcp_server_ids:
                await conn.execute(
                    """
                    INSERT INTO room_mcp_servers (room_id, mcp_server_id, enabled_by)
                    VALUES (%s, %s, %s)
                    ON CONFLICT DO NOTHING
                    """,
                    (room_id, sid, enabled_by),
                )
            await conn.commit()
        return list(mcp_server_ids)

    async def list_room_mcp_servers(self, room_id: UUID) -> list[MCPServerRecord]:
        async with self.connection() as conn:
            cur = await conn.execute(
                """
                SELECT m.* FROM mcp_servers m
                JOIN room_mcp_servers rm ON rm.mcp_server_id = m.id
                WHERE rm.room_id = %s
                ORDER BY m.is_builtin_tracehound DESC, m.name ASC
                """,
                (room_id,),
            )
            rows = await cur.fetchall()
        return [_row_to_mcp_server(r) for r in rows]

    async def upsert_user_mcp_credential(
        self,
        *,
        user_subject: str,
        mcp_server_id: UUID,
        encrypted_token: bytes,
        key_id: str,
    ) -> UserMCPCredentialRecord:
        async with self.connection() as conn:
            cur = await conn.execute(
                """
                INSERT INTO user_mcp_credentials (
                    user_subject, mcp_server_id, encrypted_token, key_id, updated_at
                ) VALUES (%s, %s, %s, %s, now())
                ON CONFLICT (user_subject, mcp_server_id) DO UPDATE SET
                    encrypted_token = EXCLUDED.encrypted_token,
                    key_id = EXCLUDED.key_id,
                    updated_at = now()
                RETURNING *
                """,
                (user_subject, mcp_server_id, encrypted_token, key_id),
            )
            row = await cur.fetchone()
            await conn.commit()
        assert row is not None
        return _row_to_mcp_cred(row)

    async def get_user_mcp_credential(
        self, user_subject: str, mcp_server_id: UUID
    ) -> UserMCPCredentialRecord | None:
        async with self.connection() as conn:
            cur = await conn.execute(
                """
                SELECT * FROM user_mcp_credentials
                WHERE user_subject = %s AND mcp_server_id = %s
                """,
                (user_subject, mcp_server_id),
            )
            row = await cur.fetchone()
        return _row_to_mcp_cred(row) if row else None

    async def delete_user_mcp_credential(
        self, user_subject: str, mcp_server_id: UUID
    ) -> bool:
        async with self.connection() as conn:
            cur = await conn.execute(
                """
                DELETE FROM user_mcp_credentials
                WHERE user_subject = %s AND mcp_server_id = %s
                RETURNING mcp_server_id
                """,
                (user_subject, mcp_server_id),
            )
            row = await cur.fetchone()
            await conn.commit()
        return row is not None

    async def list_user_mcp_credential_server_ids(self, user_subject: str) -> set[UUID]:
        async with self.connection() as conn:
            cur = await conn.execute(
                "SELECT mcp_server_id FROM user_mcp_credentials WHERE user_subject = %s",
                (user_subject,),
            )
            rows = await cur.fetchall()
        return {UUID(str(r["mcp_server_id"])) for r in rows}

    # --- 7. Sandbox Sessions & Audit Logs ---

    async def create_sandbox_session(
        self, record: SandboxSessionRecord
    ) -> SandboxSessionRecord:
        async with self.connection() as conn:
            cur = await conn.execute(
                """
                INSERT INTO sandbox_sessions (
                    id, room_id, chat_id, user_subject, session_id, backend,
                    pod_or_container_id, runner_endpoint, encrypted_runner_token,
                    key_id, status, idle_expires_at, max_expires_at
                ) VALUES (%s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s)
                RETURNING *
                """,
                (
                    record.id,
                    record.room_id,
                    record.chat_id,
                    record.user_subject,
                    record.session_id,
                    record.backend,
                    record.pod_or_container_id,
                    record.runner_endpoint,
                    record.encrypted_runner_token,
                    record.key_id,
                    record.status,
                    record.idle_expires_at,
                    record.max_expires_at,
                ),
            )
            row = await cur.fetchone()
            await conn.commit()
        assert row is not None
        return _row_to_sandbox_session(row)

    async def get_active_sandbox_session(
        self, room_id: UUID, chat_id: UUID, user_subject: str
    ) -> SandboxSessionRecord | None:
        async with self.connection() as conn:
            cur = await conn.execute(
                """
                SELECT * FROM sandbox_sessions
                WHERE room_id = %s AND chat_id = %s AND user_subject = %s
                  AND status IN ('claiming', 'active')
                  AND idle_expires_at > now() AND max_expires_at > now()
                ORDER BY created_at DESC
                LIMIT 1
                """,
                (room_id, chat_id, user_subject),
            )
            row = await cur.fetchone()
        return _row_to_sandbox_session(row) if row else None

    async def count_active_sandboxes(self, *, user_subject: str | None = None) -> int:
        async with self.connection() as conn:
            if user_subject is not None:
                cur = await conn.execute(
                    """
                    SELECT COUNT(*) AS cnt FROM sandbox_sessions
                    WHERE user_subject = %s AND status IN ('claiming', 'active')
                    """,
                    (user_subject,),
                )
            else:
                cur = await conn.execute(
                    "SELECT COUNT(*) AS cnt FROM sandbox_sessions "
                    "WHERE status IN ('claiming', 'active')"
                )
            row = await cur.fetchone()
        return int(row["cnt"]) if row else 0

    async def touch_sandbox_session(
        self, sandbox_id: UUID, *, idle_expires_at: datetime
    ) -> None:
        async with self.connection() as conn:
            await conn.execute(
                """
                UPDATE sandbox_sessions
                SET last_active_at = now(), idle_expires_at = %s
                WHERE id = %s AND status = 'active'
                """,
                (idle_expires_at, sandbox_id),
            )
            await conn.commit()

    async def update_sandbox_status(
        self, sandbox_id: UUID, status: SandboxStatus
    ) -> None:
        async with self.connection() as conn:
            await conn.execute(
                "UPDATE sandbox_sessions SET status = %s WHERE id = %s",
                (status, sandbox_id),
            )
            await conn.commit()

    async def list_expired_sandbox_sessions(self) -> list[SandboxSessionRecord]:
        async with self.connection() as conn:
            cur = await conn.execute(
                """
                SELECT * FROM sandbox_sessions
                WHERE status IN ('claiming', 'active')
                  AND (idle_expires_at <= now() OR max_expires_at <= now())
                ORDER BY created_at ASC
                """
            )
            rows = await cur.fetchall()
        return [_row_to_sandbox_session(r) for r in rows]

    async def list_active_sandbox_sessions(
        self,
        *,
        user_subject: str | None = None,
        session_id: UUID | None = None,
    ) -> list[SandboxSessionRecord]:
        conditions = ["status IN ('claiming', 'active')"]
        params: list[Any] = []
        if user_subject is not None:
            conditions.append("user_subject = %s")
            params.append(user_subject)
        if session_id is not None:
            conditions.append("session_id = %s")
            params.append(session_id)

        async with self.connection() as conn:
            cur = await conn.execute(
                f"""
                SELECT * FROM sandbox_sessions
                WHERE {' AND '.join(conditions)}
                ORDER BY created_at DESC
                """,
                params,
            )
            rows = await cur.fetchall()
        return [_row_to_sandbox_session(r) for r in rows]

    async def record_audit_log(
        self,
        *,
        actor_subject: str,
        action: str,
        resource_type: str,
        resource_id: str,
        metadata: dict[str, Any] | None = None,
        request_id: str | None = None,
    ) -> AuditLogRecord:
        async with self.connection() as conn:
            cur = await conn.execute(
                """
                INSERT INTO audit_logs (
                    actor_subject, action, resource_type, resource_id, metadata, request_id
                ) VALUES (%s, %s, %s, %s, %s::jsonb, %s)
                RETURNING *
                """,
                (
                    actor_subject,
                    action,
                    resource_type,
                    resource_id,
                    json.dumps(metadata or {}),
                    request_id,
                ),
            )
            row = await cur.fetchone()
            await conn.commit()
        assert row is not None
        return AuditLogRecord.model_validate(row)

    async def list_audit_logs(
        self,
        *,
        limit: int = 50,
        offset: int = 0,
        actor_subject: str | None = None,
        action: str | None = None,
    ) -> list[AuditLogRecord]:
        conditions: list[str] = []
        params: list[Any] = []
        if actor_subject:
            conditions.append("actor_subject = %s")
            params.append(actor_subject)
        if action:
            conditions.append("action = %s")
            params.append(action)
        where = f"WHERE {' AND '.join(conditions)}" if conditions else ""
        params.extend([limit, offset])

        async with self.connection() as conn:
            cur = await conn.execute(
                f"""
                SELECT * FROM audit_logs
                {where}
                ORDER BY created_at DESC, id DESC
                LIMIT %s OFFSET %s
                """,
                params,
            )
            rows = await cur.fetchall()
        return [AuditLogRecord.model_validate(r) for r in rows]

    # --- 8. Zero-Downtime Envelope Rekey (§2.3, §4.3) ---

    async def rekey_all_secrets(
        self,
        cipher: AESGCMEnvelopeCipher,
        *,
        target_key_id: str,
        batch_size: int = 200,
    ) -> dict[str, int]:
        """Batch re-encrypt all secret columns to target_key_id preserving per-record AAD."""
        counts = {
            "user_sessions": 0,
            "user_mcp_credentials": 0,
            "oidc_auth_states": 0,
            "sandbox_sessions": 0,
        }

        async with self.connection() as conn:
            # 1. user_sessions
            while True:
                cur = await conn.execute(
                    """
                    SELECT id, user_subject, encrypted_tokens, key_id
                    FROM user_sessions
                    WHERE key_id <> %s
                    LIMIT %s
                    """,
                    (target_key_id, batch_size),
                )
                rows = await cur.fetchall()
                if not rows:
                    break
                for r in rows:
                    aad = session_aad(r["id"], r["user_subject"])
                    new_kid, new_ct = cipher.reencrypt(
                        r["key_id"],
                        _as_bytes(r["encrypted_tokens"]),
                        aad=aad,
                        target_key_id=target_key_id,
                    )
                    await conn.execute(
                        """
                        UPDATE user_sessions
                        SET encrypted_tokens = %s, key_id = %s
                        WHERE id = %s AND key_id = %s
                        """,
                        (new_ct, new_kid, r["id"], r["key_id"]),
                    )
                    counts["user_sessions"] += 1
                await conn.commit()

            # 2. user_mcp_credentials
            while True:
                cur = await conn.execute(
                    """
                    SELECT user_subject, mcp_server_id, encrypted_token, key_id
                    FROM user_mcp_credentials
                    WHERE key_id <> %s
                    LIMIT %s
                    """,
                    (target_key_id, batch_size),
                )
                rows = await cur.fetchall()
                if not rows:
                    break
                for r in rows:
                    aad = mcp_credential_aad(r["user_subject"], r["mcp_server_id"])
                    new_kid, new_ct = cipher.reencrypt(
                        r["key_id"],
                        _as_bytes(r["encrypted_token"]),
                        aad=aad,
                        target_key_id=target_key_id,
                    )
                    await conn.execute(
                        """
                        UPDATE user_mcp_credentials
                        SET encrypted_token = %s, key_id = %s, updated_at = now()
                        WHERE user_subject = %s AND mcp_server_id = %s AND key_id = %s
                        """,
                        (
                            new_ct,
                            new_kid,
                            r["user_subject"],
                            r["mcp_server_id"],
                            r["key_id"],
                        ),
                    )
                    counts["user_mcp_credentials"] += 1
                await conn.commit()

            # 3. oidc_auth_states
            while True:
                cur = await conn.execute(
                    """
                    SELECT state_hash, encrypted_pkce_verifier, key_id
                    FROM oidc_auth_states
                    WHERE key_id <> %s
                    LIMIT %s
                    """,
                    (target_key_id, batch_size),
                )
                rows = await cur.fetchall()
                if not rows:
                    break
                for r in rows:
                    aad = oidc_state_aad(r["state_hash"])
                    new_kid, new_ct = cipher.reencrypt(
                        r["key_id"],
                        _as_bytes(r["encrypted_pkce_verifier"]),
                        aad=aad,
                        target_key_id=target_key_id,
                    )
                    await conn.execute(
                        """
                        UPDATE oidc_auth_states
                        SET encrypted_pkce_verifier = %s, key_id = %s
                        WHERE state_hash = %s AND key_id = %s
                        """,
                        (new_ct, new_kid, r["state_hash"], r["key_id"]),
                    )
                    counts["oidc_auth_states"] += 1
                await conn.commit()

            # 4. sandbox_sessions
            while True:
                cur = await conn.execute(
                    """
                    SELECT id, user_subject, encrypted_runner_token, key_id
                    FROM sandbox_sessions
                    WHERE key_id <> %s AND status IN ('claiming', 'active')
                    LIMIT %s
                    """,
                    (target_key_id, batch_size),
                )
                rows = await cur.fetchall()
                if not rows:
                    break
                for r in rows:
                    aad = sandbox_token_aad(r["id"], r["user_subject"])
                    new_kid, new_ct = cipher.reencrypt(
                        r["key_id"],
                        _as_bytes(r["encrypted_runner_token"]),
                        aad=aad,
                        target_key_id=target_key_id,
                    )
                    await conn.execute(
                        """
                        UPDATE sandbox_sessions
                        SET encrypted_runner_token = %s, key_id = %s
                        WHERE id = %s AND key_id = %s
                        """,
                        (new_ct, new_kid, r["id"], r["key_id"]),
                    )
                    counts["sandbox_sessions"] += 1
                await conn.commit()

        return counts


class InMemoryWorkbenchStore:
    """Fast async in-memory test double matching WorkbenchPostgresStore for unit tests."""

    def __init__(self) -> None:
        self.migrated = False
        self.system_metadata: dict[str, SystemMetadataRecord] = {}
        self.users: dict[str, UserProfile] = {}
        self.oidc_states: dict[str, OIDCAuthStateRecord] = {}
        self.sessions: dict[UUID, SessionRecord] = {}
        self.rooms: dict[UUID, RoomRecord] = {}
        self.room_members: dict[tuple[UUID, str], RoomMemberRecord] = {}
        self.room_group_grants: dict[tuple[UUID, str], RoomGroupGrantRecord] = {}
        self.room_pins: dict[UUID, RoomPinnedDocRecord] = {}
        self.chats: dict[UUID, ChatRecord] = {}
        self.messages: dict[UUID, ChatMessageRecord] = {}
        self.tool_approvals: dict[UUID, ToolApprovalRecord] = {}
        self.artifacts: dict[UUID, ArtifactRecord] = {}
        self.artifact_versions: dict[UUID, ArtifactVersionRecord] = {}
        self.artifact_search_text: dict[UUID, str] = {}
        self.jobs: dict[int, ProcessingJobRecord] = {}
        self._job_seq = 0
        self.skills: dict[UUID, SkillRecord] = {}
        self.skill_versions: list[SkillVersionRecord] = []
        self.skill_group_grants: dict[UUID, set[str]] = {}
        self.room_skills: dict[UUID, list[UUID]] = {}
        self.mcp_servers: dict[UUID, MCPServerRecord] = {}
        self.room_mcp_servers: dict[UUID, list[UUID]] = {}
        self.user_mcp_credentials: dict[tuple[str, UUID], UserMCPCredentialRecord] = {}
        self.sandbox_sessions: dict[UUID, SandboxSessionRecord] = {}
        self.audit_logs: list[AuditLogRecord] = []
        self._audit_seq = 0
        self._advisory_locks: set[str] = set()

    async def open(self) -> None:
        return None

    async def close(self) -> None:
        return None

    async def ping(self) -> bool:
        return True

    async def migrate(self) -> None:
        self.migrated = True

    @asynccontextmanager
    async def advisory_lock(self, lock_key: str) -> AsyncIterator[bool]:
        if lock_key in self._advisory_locks:
            yield False
            return
        self._advisory_locks.add(lock_key)
        try:
            yield True
        finally:
            self._advisory_locks.discard(lock_key)

    async def get_system_metadata(self, key: str) -> SystemMetadataRecord | None:
        return self.system_metadata.get(key)

    async def upsert_system_metadata(
        self, key: str, value: dict[str, Any]
    ) -> SystemMetadataRecord:
        rec = SystemMetadataRecord(key=key, value=dict(value), updated_at=utcnow())
        self.system_metadata[key] = rec
        return rec

    async def seed_builtin_tracehound_mcp(
        self,
        *,
        mcp_url: str,
        tracehound_auth_mode: str = "none",
    ) -> MCPServerRecord:
        await self.upsert_user_profile(
            SYSTEM_USER_SUBJECT, SYSTEM_USER_EMAIL, "Workbench System"
        )
        db_auth: MCPAuthMode = (
            "okta_passthrough" if tracehound_auth_mode == "okta_passthrough" else "none"
        )
        existing = await self.get_mcp_server_by_slug(BUILTIN_TRACEHOUND_MCP_SLUG)
        policy = MCPToolPolicy.model_validate(BUILTIN_TRACEHOUND_TOOL_POLICY)
        if existing is not None:
            updated = existing.model_copy(
                update={
                    "url": mcp_url,
                    "auth_mode": db_auth,
                    "tool_policy": policy,
                    "updated_at": utcnow(),
                }
            )
            self.mcp_servers[updated.id] = updated
            return updated
        server = MCPServerRecord(
            slug=BUILTIN_TRACEHOUND_MCP_SLUG,
            name=BUILTIN_TRACEHOUND_MCP_NAME,
            url=mcp_url,
            transport="streamable_http",
            auth_mode=db_auth,
            visibility="org_wide",
            owner_subject=SYSTEM_USER_SUBJECT,
            is_org_catalog=True,
            is_builtin_tracehound=True,
            tool_policy=policy,
        )
        self.mcp_servers[server.id] = server
        return server

    # --- Users / OIDC / Sessions ---

    async def upsert_user_profile(
        self, subject: str, email: str, display_name: str = ""
    ) -> UserProfile:
        now = utcnow()
        if subject in self.users:
            old = self.users[subject]
            rec = old.model_copy(
                update={
                    "email": email,
                    "display_name": display_name or old.display_name,
                    "last_seen_at": now,
                }
            )
        else:
            rec = UserProfile(
                subject=subject,
                email=email,
                display_name=display_name,
                last_seen_at=now,
                created_at=now,
            )
        self.users[subject] = rec
        return rec

    async def get_user_profile(self, subject: str) -> UserProfile | None:
        return self.users.get(subject)

    async def get_user_profile_by_email(self, email: str) -> UserProfile | None:
        low = email.lower()
        for u in self.users.values():
            if u.email.lower() == low:
                return u
        return None

    async def create_oidc_auth_state(
        self,
        *,
        state_hash: str,
        nonce: str,
        encrypted_pkce_verifier: bytes,
        key_id: str,
        return_to: str,
        expires_at: datetime,
    ) -> OIDCAuthStateRecord:
        rec = OIDCAuthStateRecord(
            state_hash=state_hash,
            nonce=nonce,
            encrypted_pkce_verifier=encrypted_pkce_verifier,
            key_id=key_id,
            return_to=return_to,
            expires_at=expires_at,
        )
        self.oidc_states[state_hash] = rec
        return rec

    async def consume_oidc_auth_state(self, state_hash: str) -> OIDCAuthStateRecord | None:
        rec = self.oidc_states.pop(state_hash, None)
        if rec is None or rec.expires_at <= utcnow():
            return None
        return rec

    async def purge_expired_oidc_states(self) -> int:
        now = utcnow()
        expired = [k for k, v in self.oidc_states.items() if v.expires_at <= now]
        for k in expired:
            del self.oidc_states[k]
        return len(expired)

    async def create_session(self, session: SessionRecord) -> SessionRecord:
        self.sessions[session.id] = session
        return session

    async def get_session_by_token_hash(self, token_hash: str) -> SessionRecord | None:
        now = utcnow()
        for s in self.sessions.values():
            if (
                s.token_hash == token_hash
                and s.revoked_at is None
                and s.idle_expires_at > now
                and s.absolute_expires_at > now
            ):
                return s
        return None

    async def get_session_by_id(self, session_id: UUID) -> SessionRecord | None:
        return self.sessions.get(session_id)

    async def touch_session(self, session_id: UUID, *, idle_expires_at: datetime) -> None:
        s = self.sessions.get(session_id)
        if s and s.revoked_at is None:
            self.sessions[session_id] = s.model_copy(
                update={"last_seen_at": utcnow(), "idle_expires_at": idle_expires_at}
            )

    async def acquire_refresh_lease(
        self, session_id: UUID, *, lease_seconds: int = 15
    ) -> SessionRecord | None:
        s = self.sessions.get(session_id)
        now = utcnow()
        if s is None or s.revoked_at is not None:
            return None
        if s.refresh_locked_until is not None and s.refresh_locked_until >= now:
            return None
        updated = s.model_copy(
            update={"refresh_locked_until": now + timedelta(seconds=lease_seconds)}
        )
        self.sessions[session_id] = updated
        return updated

    async def complete_session_refresh(
        self,
        session_id: UUID,
        *,
        encrypted_tokens: bytes,
        key_id: str,
        access_token_expires_at: datetime,
        groups_snapshot: list[str],
        is_admin: bool,
    ) -> SessionRecord | None:
        s = self.sessions.get(session_id)
        if s is None or s.revoked_at is not None:
            return None
        updated = s.model_copy(
            update={
                "encrypted_tokens": encrypted_tokens,
                "key_id": key_id,
                "access_token_expires_at": access_token_expires_at,
                "groups_snapshot": list(groups_snapshot),
                "is_admin": is_admin,
                "refresh_locked_until": None,
                "last_seen_at": utcnow(),
            }
        )
        self.sessions[session_id] = updated
        return updated

    async def release_refresh_lease(self, session_id: UUID) -> None:
        s = self.sessions.get(session_id)
        if s is not None:
            self.sessions[session_id] = s.model_copy(update={"refresh_locked_until": None})

    async def revoke_session(self, session_id: UUID) -> bool:
        s = self.sessions.get(session_id)
        if s is None or s.revoked_at is not None:
            return False
        self.sessions[session_id] = s.model_copy(
            update={"revoked_at": utcnow(), "refresh_locked_until": None}
        )
        return True

    async def revoke_all_user_sessions(self, user_subject: str) -> int:
        count = 0
        now = utcnow()
        for sid, s in list(self.sessions.items()):
            if s.user_subject == user_subject and s.revoked_at is None:
                self.sessions[sid] = s.model_copy(
                    update={"revoked_at": now, "refresh_locked_until": None}
                )
                count += 1
        return count

    # --- Rooms / Members / Groups / Pins ---

    async def create_room(
        self,
        *,
        name: str,
        owner_subject: str,
        description: str = "",
        system_instructions: str = "",
        visibility: RoomVisibility = "private",
        default_search_scope: dict[str, Any] | None = None,
        storage_quota_bytes: int = 2_147_483_648,
    ) -> RoomRecord:
        room = RoomRecord(
            name=name,
            owner_subject=owner_subject,
            description=description,
            system_instructions=system_instructions,
            visibility=visibility,
            default_search_scope=dict(default_search_scope or {}),
            storage_quota_bytes=storage_quota_bytes,
        )
        self.rooms[room.id] = room
        self.room_members[(room.id, owner_subject)] = RoomMemberRecord(
            room_id=room.id, user_subject=owner_subject, role="owner", added_by=owner_subject
        )
        return room

    async def get_room(
        self, room_id: UUID, *, include_deleted: bool = False
    ) -> RoomRecord | None:
        r = self.rooms.get(room_id)
        if r is None or (not include_deleted and r.deleted_at is not None):
            return None
        return r

    async def list_rooms_for_user(
        self,
        user_subject: str,
        user_groups: list[str],
        *,
        scope: str | None = None,
        query: str | None = None,
        archived: bool = False,
        limit: int = 50,
        offset: int = 0,
    ) -> list[tuple[RoomRecord, RoomRole]]:
        out: list[tuple[RoomRecord, RoomRole]] = []
        q_low = query.lower() if query else ""
        for r in self.rooms.values():
            if r.deleted_at is not None:
                continue
            if archived and r.archived_at is None:
                continue
            if not archived and r.archived_at is not None:
                continue
            if q_low and q_low not in r.name.lower() and q_low not in r.description.lower():
                continue
            member = self.room_members.get((r.id, user_subject))
            grants = [g for (rid, _), g in self.room_group_grants.items() if rid == r.id]
            eff = resolve_effective_room_role(
                r,
                user_subject=user_subject,
                user_groups=user_groups,
                member_role=member.role if member else None,
                group_grants=grants,
            )
            if eff is None:
                continue
            if scope == "mine" and r.owner_subject != user_subject:
                continue
            if scope == "org_wide" and r.visibility != "org_wide":
                continue
            if scope == "shared":
                group_hit = any(g.okta_group in set(user_groups) for g in grants)
                if r.owner_subject == user_subject or (member is None and not group_hit):
                    continue
            out.append((r, eff))
        out.sort(key=lambda pair: pair[0].updated_at, reverse=True)
        return out[offset : offset + limit]

    async def update_room(
        self,
        room_id: UUID,
        *,
        name: str | None = None,
        description: str | None = None,
        system_instructions: str | None = None,
        visibility: RoomVisibility | None = None,
        default_search_scope: dict[str, Any] | None = None,
        archived: bool | None = None,
    ) -> RoomRecord | None:
        r = await self.get_room(room_id)
        if r is None:
            return None
        upd: dict[str, Any] = {"updated_at": utcnow()}
        if name is not None:
            upd["name"] = name
        if description is not None:
            upd["description"] = description
        if system_instructions is not None:
            upd["system_instructions"] = system_instructions
        if visibility is not None:
            upd["visibility"] = visibility
        if default_search_scope is not None:
            upd["default_search_scope"] = dict(default_search_scope)
        if archived is True:
            upd["archived_at"] = r.archived_at or utcnow()
        elif archived is False:
            upd["archived_at"] = None
        updated = r.model_copy(update=upd)
        self.rooms[room_id] = updated
        return updated

    async def soft_delete_room(self, room_id: UUID) -> bool:
        r = await self.get_room(room_id)
        if r is None:
            return False
        self.rooms[room_id] = r.model_copy(
            update={"deleted_at": utcnow(), "updated_at": utcnow()}
        )
        return True

    async def transfer_room_owner(
        self,
        room_id: UUID,
        new_owner_subject: str,
        *,
        actor_subject: str,
        reason: str = "",
        request_id: str | None = None,
    ) -> RoomRecord | None:
        r = await self.get_room(room_id)
        if r is None:
            return None
        updated = r.model_copy(
            update={"owner_subject": new_owner_subject, "updated_at": utcnow()}
        )
        self.rooms[room_id] = updated
        self.room_members[(room_id, new_owner_subject)] = RoomMemberRecord(
            room_id=room_id,
            user_subject=new_owner_subject,
            role="owner",
            added_by=actor_subject,
        )
        await self.record_audit_log(
            actor_subject=actor_subject,
            action="room.transfer_owner",
            resource_type="room",
            resource_id=str(room_id),
            metadata={"new_owner_subject": new_owner_subject, "reason": reason},
            request_id=request_id,
        )
        return updated

    async def list_room_members(self, room_id: UUID) -> list[RoomMemberRecord]:
        return [m for (rid, _), m in self.room_members.items() if rid == room_id]

    async def get_room_member(
        self, room_id: UUID, user_subject: str
    ) -> RoomMemberRecord | None:
        return self.room_members.get((room_id, user_subject))

    async def upsert_room_member(
        self, room_id: UUID, user_subject: str, role: RoomRole, *, added_by: str
    ) -> RoomMemberRecord:
        if role != "owner":
            owners = {
                m.user_subject
                for (rid, _), m in self.room_members.items()
                if rid == room_id and m.role == "owner"
            }
            ensure_not_last_owner(owners, user_subject, new_role=role)
        rec = RoomMemberRecord(
            room_id=room_id, user_subject=user_subject, role=role, added_by=added_by
        )
        self.room_members[(room_id, user_subject)] = rec
        return rec

    async def delete_room_member(self, room_id: UUID, user_subject: str) -> bool:
        owners = {
            m.user_subject
            for (rid, _), m in self.room_members.items()
            if rid == room_id and m.role == "owner"
        }
        ensure_not_last_owner(owners, user_subject, new_role=None)
        return self.room_members.pop((room_id, user_subject), None) is not None

    async def list_room_group_grants(self, room_id: UUID) -> list[RoomGroupGrantRecord]:
        return [g for (rid, _), g in self.room_group_grants.items() if rid == room_id]

    async def upsert_room_group_grant(
        self, room_id: UUID, okta_group: str, role: GroupGrantRole, *, added_by: str
    ) -> RoomGroupGrantRecord:
        validated = validate_group_grant_role(role)
        rec = RoomGroupGrantRecord(
            room_id=room_id, okta_group=okta_group, role=validated, added_by=added_by
        )
        self.room_group_grants[(room_id, okta_group)] = rec
        return rec

    async def delete_room_group_grant(self, room_id: UUID, okta_group: str) -> bool:
        return self.room_group_grants.pop((room_id, okta_group), None) is not None

    async def resolve_room_role(
        self, room_id: UUID, user_subject: str, user_groups: list[str]
    ) -> tuple[RoomRecord | None, RoomRole | None]:
        room = await self.get_room(room_id)
        if room is None:
            return None, None
        member = await self.get_room_member(room_id, user_subject)
        grants = await self.list_room_group_grants(room_id)
        role = resolve_effective_room_role(
            room,
            user_subject=user_subject,
            user_groups=user_groups,
            member_role=member.role if member else None,
            group_grants=grants,
        )
        return room, role

    async def list_room_pins(self, room_id: UUID) -> list[RoomPinnedDocRecord]:
        return [p for p in self.room_pins.values() if p.room_id == room_id]

    async def create_room_pin(
        self,
        *,
        room_id: UUID,
        parent_doc_id: str,
        title: str,
        source_type: str,
        url: str,
        pinned_by: str,
        note: str = "",
    ) -> RoomPinnedDocRecord:
        for pid, existing in self.room_pins.items():
            if existing.room_id == room_id and existing.parent_doc_id == parent_doc_id:
                updated = existing.model_copy(
                    update={"title": title, "url": url, "note": note, "pinned_at": utcnow()}
                )
                self.room_pins[pid] = updated
                return updated
        pin = RoomPinnedDocRecord(
            room_id=room_id,
            parent_doc_id=parent_doc_id,
            title=title,
            source_type=source_type,
            url=url,
            note=note,
            pinned_by=pinned_by,
        )
        self.room_pins[pin.id] = pin
        return pin

    async def delete_room_pin(self, room_id: UUID, pin_id: UUID) -> bool:
        p = self.room_pins.get(pin_id)
        if p is None or p.room_id != room_id:
            return False
        del self.room_pins[pin_id]
        return True

    # --- Chats, Messages & Approvals ---

    async def create_chat(
        self, room_id: UUID, created_by: str, title: str = "New Chat"
    ) -> ChatRecord:
        chat = ChatRecord(room_id=room_id, title=title, created_by=created_by)
        self.chats[chat.id] = chat
        return chat

    async def get_chat(self, chat_id: UUID) -> ChatRecord | None:
        return self.chats.get(chat_id)

    async def list_room_chats(
        self, room_id: UUID, *, limit: int = 50, offset: int = 0
    ) -> list[ChatRecord]:
        items = [c for c in self.chats.values() if c.room_id == room_id]
        items.sort(key=lambda c: c.updated_at, reverse=True)
        return items[offset : offset + limit]

    async def update_chat_title(self, chat_id: UUID, title: str) -> ChatRecord | None:
        c = self.chats.get(chat_id)
        if c is None:
            return None
        updated = c.model_copy(update={"title": title, "updated_at": utcnow()})
        self.chats[chat_id] = updated
        return updated

    async def delete_chat(self, chat_id: UUID) -> bool:
        return self.chats.pop(chat_id, None) is not None

    async def acquire_chat_turn(self, chat_id: UUID, turn_id: UUID) -> bool:
        c = self.chats.get(chat_id)
        if c is None or c.active_turn_id is not None:
            return False
        self.chats[chat_id] = c.model_copy(
            update={"active_turn_id": turn_id, "cancel_requested": False, "updated_at": utcnow()}
        )
        return True

    async def release_chat_turn(self, chat_id: UUID, turn_id: UUID) -> None:
        c = self.chats.get(chat_id)
        if c is not None and c.active_turn_id == turn_id:
            self.chats[chat_id] = c.model_copy(
                update={"active_turn_id": None, "cancel_requested": False, "updated_at": utcnow()}
            )

    async def request_chat_cancel(self, chat_id: UUID) -> bool:
        c = self.chats.get(chat_id)
        if c is None or c.active_turn_id is None:
            return False
        self.chats[chat_id] = c.model_copy(update={"cancel_requested": True})
        return True

    async def is_chat_cancel_requested(self, chat_id: UUID) -> bool:
        c = self.chats.get(chat_id)
        return bool(c and c.cancel_requested)

    async def append_chat_message(
        self,
        *,
        chat_id: UUID,
        role: MessageRole,
        content: str,
        created_by: str,
        status: MessageStatus = "completed",
        model: str | None = None,
        tool_calls: list[dict[str, Any]] | None = None,
        citations: list[dict[str, Any]] | None = None,
        attached_artifact_ids: list[str] | None = None,
        produced_artifact_ids: list[str] | None = None,
    ) -> ChatMessageRecord:
        existing_seqs = [m.seq for m in self.messages.values() if m.chat_id == chat_id]
        next_seq = max(existing_seqs, default=0) + 1
        msg = ChatMessageRecord(
            chat_id=chat_id,
            seq=next_seq,
            role=role,
            content=content,
            status=status,
            model=model,
            tool_calls=list(tool_calls or []),
            citations=list(citations or []),
            attached_artifact_ids=list(attached_artifact_ids or []),
            produced_artifact_ids=list(produced_artifact_ids or []),
            created_by=created_by,
        )
        self.messages[msg.id] = msg
        return msg

    async def update_chat_message(
        self,
        message_id: UUID,
        *,
        content: str | None = None,
        status: MessageStatus | None = None,
        tool_calls: list[dict[str, Any]] | None = None,
        citations: list[dict[str, Any]] | None = None,
        produced_artifact_ids: list[str] | None = None,
    ) -> ChatMessageRecord | None:
        m = self.messages.get(message_id)
        if m is None:
            return None
        upd: dict[str, Any] = {}
        if content is not None:
            upd["content"] = content
        if status is not None:
            upd["status"] = status
        if tool_calls is not None:
            upd["tool_calls"] = list(tool_calls)
        if citations is not None:
            upd["citations"] = list(citations)
        if produced_artifact_ids is not None:
            upd["produced_artifact_ids"] = list(produced_artifact_ids)
        updated = m.model_copy(update=upd)
        self.messages[message_id] = updated
        return updated

    async def list_chat_messages(
        self, chat_id: UUID, *, limit: int = 100, after_seq: int = 0
    ) -> list[ChatMessageRecord]:
        items = [m for m in self.messages.values() if m.chat_id == chat_id and m.seq > after_seq]
        items.sort(key=lambda m: m.seq)
        return items[:limit]

    async def create_tool_approval(self, approval: ToolApprovalRecord) -> ToolApprovalRecord:
        self.tool_approvals[approval.id] = approval
        return approval

    async def get_tool_approval(self, approval_id: UUID) -> ToolApprovalRecord | None:
        return self.tool_approvals.get(approval_id)

    async def list_pending_approvals(
        self, chat_id: UUID, user_subject: str
    ) -> list[ToolApprovalRecord]:
        now = utcnow()
        return [
            a
            for a in self.tool_approvals.values()
            if a.chat_id == chat_id
            and a.user_subject == user_subject
            and a.status == "pending"
            and a.expires_at > now
        ]

    async def decide_tool_approval(
        self,
        *,
        approval_id: UUID,
        chat_id: UUID,
        user_subject: str,
        decision_status: ApprovalStatus,
        arguments_sha256: str,
    ) -> ToolApprovalRecord | None:
        if decision_status not in ("approved", "denied"):
            raise ValidationError("decision_status must be 'approved' or 'denied'.")
        a = self.tool_approvals.get(approval_id)
        if (
            a is None
            or a.chat_id != chat_id
            or a.user_subject != user_subject
            or a.status != "pending"
            or a.expires_at <= utcnow()
            or a.arguments_sha256 != arguments_sha256
        ):
            return None
        updated = a.model_copy(update={"status": decision_status, "decided_at": utcnow()})
        self.tool_approvals[approval_id] = updated
        return updated

    async def mark_tool_approval_executed(self, approval_id: UUID) -> None:
        a = self.tool_approvals.get(approval_id)
        if a is not None:
            self.tool_approvals[approval_id] = a.model_copy(update={"status": "executed"})

    # --- Artifacts, Versions, Quota & Jobs ---

    async def reserve_room_quota(self, room_id: UUID, size_bytes: int) -> bool:
        r = await self.get_room(room_id)
        if r is None:
            return False
        if r.storage_used_bytes + r.storage_reserved_bytes + size_bytes > r.storage_quota_bytes:
            return False
        self.rooms[room_id] = r.model_copy(
            update={"storage_reserved_bytes": r.storage_reserved_bytes + size_bytes}
        )
        return True

    async def release_room_quota_reservation(self, room_id: UUID, size_bytes: int) -> None:
        r = self.rooms.get(room_id)
        if r is not None:
            self.rooms[room_id] = r.model_copy(
                update={"storage_reserved_bytes": max(0, r.storage_reserved_bytes - size_bytes)}
            )

    async def commit_room_quota(
        self, room_id: UUID, *, reserved_bytes: int, actual_bytes: int
    ) -> None:
        r = self.rooms.get(room_id)
        if r is not None:
            self.rooms[room_id] = r.model_copy(
                update={
                    "storage_reserved_bytes": max(0, r.storage_reserved_bytes - reserved_bytes),
                    "storage_used_bytes": r.storage_used_bytes + actual_bytes,
                }
            )

    async def create_or_get_artifact(
        self,
        *,
        room_id: UUID,
        name: str,
        mime_type: str,
        kind: ArtifactKind,
        created_by: str,
        artifact_id: UUID | None = None,
    ) -> ArtifactRecord:
        if artifact_id is not None and artifact_id in self.artifacts:
            art = self.artifacts[artifact_id]
            if art.room_id == room_id and art.deleted_at is None:
                return art
        existing = await self.get_artifact_by_name(room_id, name)
        if existing is not None:
            return existing
        art = ArtifactRecord(
            id=artifact_id or uuid4(),
            room_id=room_id,
            name=name,
            mime_type=mime_type,
            kind=kind,
            created_by=created_by,
        )
        self.artifacts[art.id] = art
        return art

    async def get_artifact(
        self, artifact_id: UUID, *, include_deleted: bool = False
    ) -> ArtifactRecord | None:
        art = self.artifacts.get(artifact_id)
        if art is None or (not include_deleted and art.deleted_at is not None):
            return None
        return art

    async def get_artifact_by_name(self, room_id: UUID, name: str) -> ArtifactRecord | None:
        for art in self.artifacts.values():
            if art.room_id == room_id and art.name == name and art.deleted_at is None:
                return art
        return None

    async def list_room_artifacts(
        self,
        room_id: UUID,
        *,
        kind: ArtifactKind | None = None,
        query: str | None = None,
        limit: int = 50,
        offset: int = 0,
    ) -> list[ArtifactRecord]:
        items = [
            a
            for a in self.artifacts.values()
            if a.room_id == room_id
            and a.deleted_at is None
            and a.current_version > 0
            and (kind is None or a.kind == kind)
            and (not query or query.lower() in a.name.lower())
        ]
        items.sort(key=lambda a: a.updated_at, reverse=True)
        return items[offset : offset + limit]

    async def allocate_next_artifact_version(
        self,
        *,
        artifact_id: UUID,
        room_id: UUID,
        pending_key: str | None,
        storage_key: str | None,
        expected_size_bytes: int,
        expected_mime_type: str,
        created_by: str,
        upload_status: UploadStatus = "pending",
        processing_status: ProcessingStatus = "queued",
        change_summary: str = "",
        upload_expires_at: datetime | None = None,
        max_versions: int = 50,
    ) -> ArtifactVersionRecord:
        existing = [
            v.version for v in self.artifact_versions.values() if v.artifact_id == artifact_id
        ]
        next_v = max(existing, default=0) + 1
        if next_v > max_versions:
            raise ConflictError("Max versions exceeded.", code="MAX_VERSIONS_EXCEEDED")
        rec = ArtifactVersionRecord(
            artifact_id=artifact_id,
            room_id=room_id,
            version=next_v,
            pending_key=pending_key,
            storage_key=storage_key,
            expected_size_bytes=expected_size_bytes,
            expected_mime_type=expected_mime_type,
            upload_status=upload_status,
            processing_status=processing_status,
            change_summary=change_summary,
            created_by=created_by,
            upload_expires_at=upload_expires_at,
        )
        self.artifact_versions[rec.id] = rec
        return rec

    async def get_artifact_version(
        self, artifact_id: UUID, version: int
    ) -> ArtifactVersionRecord | None:
        for v in self.artifact_versions.values():
            if v.artifact_id == artifact_id and v.version == version:
                return v
        return None

    async def get_artifact_version_by_id(
        self, version_id: UUID
    ) -> ArtifactVersionRecord | None:
        return self.artifact_versions.get(version_id)

    async def list_artifact_versions(self, artifact_id: UUID) -> list[ArtifactVersionRecord]:
        items = [
            v
            for v in self.artifact_versions.values()
            if v.artifact_id == artifact_id and v.upload_status == "uploaded"
        ]
        items.sort(key=lambda v: v.version, reverse=True)
        return items

    async def transition_upload_status(
        self,
        version_id: UUID,
        *,
        from_status: UploadStatus,
        to_status: UploadStatus,
    ) -> ArtifactVersionRecord | None:
        v = self.artifact_versions.get(version_id)
        if v is None or v.upload_status != from_status:
            return None
        updated = v.model_copy(update={"upload_status": to_status})
        self.artifact_versions[version_id] = updated
        return updated

    async def finalize_artifact_version_upload(
        self,
        version_id: UUID,
        *,
        storage_key: str,
        size_bytes: int,
        content_sha256: str,
        mime_type: str | None = None,
        processing_status: ProcessingStatus = "queued",
    ) -> ArtifactVersionRecord | None:
        v = self.artifact_versions.get(version_id)
        if v is None or v.upload_status not in ("pending", "completing"):
            return None
        updated = v.model_copy(
            update={
                "upload_status": "uploaded",
                "processing_status": processing_status,
                "storage_key": storage_key,
                "size_bytes": size_bytes,
                "content_sha256": content_sha256,
            }
        )
        self.artifact_versions[version_id] = updated
        art = self.artifacts.get(v.artifact_id)
        if art is not None:
            self.artifacts[v.artifact_id] = art.model_copy(
                update={
                    "current_version": max(art.current_version, v.version),
                    "size_bytes": size_bytes,
                    "mime_type": mime_type or art.mime_type,
                    "updated_at": utcnow(),
                }
            )
        await self.commit_room_quota(
            v.room_id, reserved_bytes=v.expected_size_bytes, actual_bytes=size_bytes
        )
        return updated

    async def update_artifact_version_processing(
        self,
        version_id: UUID,
        *,
        processing_status: ProcessingStatus,
        thumb_key: str | None = None,
        extracted_key: str | None = None,
        page_count: int | None = None,
        extraction_truncated: bool | None = None,
        search_text: str | None = None,
    ) -> None:
        v = self.artifact_versions.get(version_id)
        if v is None:
            return
        upd: dict[str, Any] = {"processing_status": processing_status}
        if thumb_key is not None:
            upd["thumb_key"] = thumb_key
        if extracted_key is not None:
            upd["extracted_key"] = extracted_key
        if page_count is not None:
            upd["page_count"] = page_count
        if extraction_truncated is not None:
            upd["extraction_truncated"] = extraction_truncated
        self.artifact_versions[version_id] = v.model_copy(update=upd)
        if search_text is not None:
            self.artifact_search_text[version_id] = search_text

    async def soft_delete_artifact(self, artifact_id: UUID) -> bool:
        art = await self.get_artifact(artifact_id)
        if art is None:
            return False
        self.artifacts[artifact_id] = art.model_copy(
            update={"deleted_at": utcnow(), "updated_at": utcnow()}
        )
        return True

    async def reap_expired_pending_uploads(self) -> int:
        now = utcnow()
        count = 0
        for vid, v in list(self.artifact_versions.items()):
            if v.upload_status == "pending" and v.upload_expires_at and v.upload_expires_at < now:
                self.artifact_versions[vid] = v.model_copy(
                    update={"upload_status": "expired", "processing_status": "skipped"}
                )
                await self.release_room_quota_reservation(v.room_id, v.expected_size_bytes)
                count += 1
        return count

    async def list_gc_eligible_artifacts(
        self, *, retention_days: int = 30, limit: int = 100
    ) -> list[ArtifactRecord]:
        cutoff = utcnow() - timedelta(days=retention_days)
        eligible: list[ArtifactRecord] = []
        for a in self.artifacts.values():
            room = self.rooms.get(a.room_id)
            if (a.deleted_at is not None and a.deleted_at < cutoff) or (
                room is not None and room.deleted_at is not None and room.deleted_at < cutoff
            ):
                eligible.append(a)
        return eligible[:limit]

    async def hard_delete_artifact(
        self, artifact_id: UUID, *, decrement_room_bytes: int = 0
    ) -> None:
        art = self.artifacts.pop(artifact_id, None)
        if art is None:
            return
        for vid in [k for k, v in self.artifact_versions.items() if v.artifact_id == artifact_id]:
            del self.artifact_versions[vid]
        if decrement_room_bytes > 0 and art.room_id in self.rooms:
            r = self.rooms[art.room_id]
            self.rooms[art.room_id] = r.model_copy(
                update={
                    "storage_used_bytes": max(0, r.storage_used_bytes - decrement_room_bytes)
                }
            )

    async def search_room_artifacts_fts(
        self,
        room_id: UUID,
        query: str,
        *,
        artifact_ids: list[UUID] | None = None,
        limit: int = 10,
    ) -> list[dict[str, Any]]:
        terms = [t for t in query.lower().split() if t]
        allowed = set(artifact_ids) if artifact_ids else None
        hits: list[dict[str, Any]] = []
        for art in self.artifacts.values():
            if art.room_id != room_id or art.deleted_at is not None or art.current_version <= 0:
                continue
            if allowed is not None and art.id not in allowed:
                continue
            ver = await self.get_artifact_version(art.id, art.current_version)
            if ver is None or ver.upload_status != "uploaded":
                continue
            body = self.artifact_search_text.get(ver.id, "").lower()
            if terms and all(t in body for t in terms):
                hits.append(
                    {
                        "artifact_id": art.id,
                        "room_id": art.room_id,
                        "artifact_name": art.name,
                        "kind": art.kind,
                        "version": ver.version,
                        "page_count": ver.page_count,
                        "score": 1.0,
                    }
                )
        return hits[:limit]

    async def enqueue_processing_job(
        self,
        *,
        room_id: UUID,
        artifact_id: UUID,
        job_type: JobType,
        artifact_version_id: UUID | None = None,
        priority: int = 0,
        max_attempts: int = 3,
    ) -> ProcessingJobRecord:
        self._job_seq += 1
        job = ProcessingJobRecord(
            id=self._job_seq,
            room_id=room_id,
            artifact_id=artifact_id,
            artifact_version_id=artifact_version_id,
            job_type=job_type,
            priority=priority,
            max_attempts=max_attempts,
        )
        self.jobs[job.id] = job
        return job

    async def claim_next_processing_job(
        self, worker_id: str, *, lease_seconds: int = 300
    ) -> ProcessingJobRecord | None:
        now = utcnow()
        claimable = [
            j for j in self.jobs.values() if j.status == "queued" and j.run_after <= now
        ]
        if not claimable:
            return None
        claimable.sort(key=lambda j: (-j.priority, j.run_after, j.id))
        chosen = claimable[0]
        updated = chosen.model_copy(
            update={
                "status": "running",
                "attempts": chosen.attempts + 1,
                "locked_by": worker_id,
                "locked_at": now,
                "started_at": chosen.started_at or now,
                "lease_expires_at": now + timedelta(seconds=lease_seconds),
            }
        )
        self.jobs[chosen.id] = updated
        return updated

    async def complete_processing_job(self, job_id: int) -> None:
        j = self.jobs.get(job_id)
        if j is not None:
            self.jobs[job_id] = j.model_copy(
                update={
                    "status": "completed",
                    "completed_at": utcnow(),
                    "locked_by": None,
                    "lease_expires_at": None,
                }
            )

    async def fail_processing_job(self, job_id: int, error_message: str) -> None:
        j = self.jobs.get(job_id)
        if j is None:
            return
        new_status = "dead_letter" if j.attempts >= j.max_attempts else "queued"
        self.jobs[job_id] = j.model_copy(
            update={
                "status": new_status,
                "run_after": utcnow() + timedelta(seconds=j.attempts * 30),
                "locked_by": None,
                "locked_at": None,
                "lease_expires_at": None,
                "error": error_message[:4000],
            }
        )

    async def reclaim_stale_processing_jobs(self) -> int:
        now = utcnow()
        count = 0
        for jid, j in list(self.jobs.items()):
            if j.status == "running" and j.lease_expires_at and j.lease_expires_at < now:
                new_status = "dead_letter" if j.attempts >= j.max_attempts else "queued"
                self.jobs[jid] = j.model_copy(
                    update={
                        "status": new_status,
                        "run_after": now + timedelta(seconds=j.attempts * 30),
                        "locked_by": None,
                        "locked_at": None,
                        "lease_expires_at": None,
                        "error": j.error or "worker lease expired",
                    }
                )
                count += 1
        return count

    # --- Skills ---

    async def create_skill(
        self,
        skill: SkillRecord,
        *,
        raw_skill_markdown: str,
        group_grants: list[str] | None = None,
        change_summary: str = "",
    ) -> SkillRecord:
        self.skills[skill.id] = skill
        self.skill_versions.append(
            SkillVersionRecord(
                skill_id=skill.id,
                version=1,
                raw_skill_markdown=raw_skill_markdown,
                description=skill.description,
                body_markdown=skill.body_markdown,
                change_summary=change_summary,
                created_by=skill.owner_subject,
            )
        )
        self.skill_group_grants[skill.id] = set(group_grants or [])
        return skill

    async def get_skill(self, skill_id: UUID) -> SkillRecord | None:
        return self.skills.get(skill_id)

    async def list_accessible_skills(
        self,
        user_subject: str,
        user_groups: list[str],
        *,
        scope: str | None = None,
        query: str | None = None,
        limit: int = 50,
    ) -> list[SkillRecord]:
        gset = set(user_groups)
        out: list[SkillRecord] = []
        for s in self.skills.values():
            s_groups = self.skill_group_grants.get(s.id, set())
            readable = (
                s.owner_subject == user_subject
                or s.visibility == "org_wide"
                or (s.visibility == "group" and bool(gset & s_groups))
            )
            if not readable:
                continue
            if scope == "mine" and s.owner_subject != user_subject:
                continue
            if scope == "org_wide" and s.visibility != "org_wide":
                continue
            if scope == "shared" and (s.owner_subject == user_subject or not (gset & s_groups)):
                continue
            if query and query.lower() not in f"{s.name} {s.slug} {s.description}".lower():
                continue
            out.append(s)
        return out[:limit]

    async def update_skill(
        self,
        skill_id: UUID,
        *,
        name: str,
        description: str,
        body_markdown: str,
        tags: list[str],
        allowed_tools: list[str],
        raw_skill_markdown: str,
        updated_by: str,
        visibility: SkillVisibility | None = None,
        group_grants: list[str] | None = None,
        change_summary: str = "",
    ) -> SkillRecord | None:
        s = self.skills.get(skill_id)
        if s is None:
            return None
        new_v = s.current_version + 1
        updated = s.model_copy(
            update={
                "name": name,
                "description": description,
                "body_markdown": body_markdown,
                "tags": list(tags),
                "allowed_tools": list(allowed_tools),
                "visibility": visibility or s.visibility,
                "current_version": new_v,
                "updated_at": utcnow(),
            }
        )
        self.skills[skill_id] = updated
        self.skill_versions.append(
            SkillVersionRecord(
                skill_id=skill_id,
                version=new_v,
                raw_skill_markdown=raw_skill_markdown,
                description=description,
                body_markdown=body_markdown,
                change_summary=change_summary,
                created_by=updated_by,
            )
        )
        if group_grants is not None:
            self.skill_group_grants[skill_id] = set(group_grants)
        return updated

    async def delete_skill(self, skill_id: UUID) -> bool:
        self.skill_group_grants.pop(skill_id, None)
        return self.skills.pop(skill_id, None) is not None

    async def list_skill_versions(self, skill_id: UUID) -> list[SkillVersionRecord]:
        items = [v for v in self.skill_versions if v.skill_id == skill_id]
        items.sort(key=lambda v: v.version, reverse=True)
        return items

    async def list_skill_group_grants(self, skill_id: UUID) -> list[str]:
        return sorted(self.skill_group_grants.get(skill_id, set()))

    async def set_room_skills(
        self, room_id: UUID, skill_ids: list[UUID], *, enabled_by: str
    ) -> list[UUID]:
        del enabled_by
        self.room_skills[room_id] = list(skill_ids)
        return list(skill_ids)

    async def list_room_skills(self, room_id: UUID) -> list[SkillRecord]:
        return [
            self.skills[sid] for sid in self.room_skills.get(room_id, []) if sid in self.skills
        ]

    # --- MCP Servers & Credentials ---

    async def create_mcp_server(self, server: MCPServerRecord) -> MCPServerRecord:
        self.mcp_servers[server.id] = server
        return server

    async def get_mcp_server(self, server_id: UUID) -> MCPServerRecord | None:
        return self.mcp_servers.get(server_id)

    async def get_mcp_server_by_slug(self, slug: str) -> MCPServerRecord | None:
        for s in self.mcp_servers.values():
            if s.slug == slug:
                return s
        return None

    async def list_accessible_mcp_servers(self, user_subject: str) -> list[MCPServerRecord]:
        return [
            s
            for s in self.mcp_servers.values()
            if s.is_org_catalog or s.visibility == "org_wide" or s.owner_subject == user_subject
        ]

    async def update_mcp_server(
        self,
        server_id: UUID,
        *,
        name: str | None = None,
        url: str | None = None,
        transport: MCPTransport | None = None,
        auth_mode: MCPAuthMode | None = None,
        visibility: MCPVisibility | None = None,
        tool_policy: MCPToolPolicy | None = None,
    ) -> tuple[MCPServerRecord | None, bool]:
        existing = self.mcp_servers.get(server_id)
        if existing is None:
            return None, False
        should_purge = (url is not None and url != existing.url) or (
            auth_mode is not None and auth_mode != existing.auth_mode
        )
        upd: dict[str, Any] = {"updated_at": utcnow()}
        if name is not None:
            upd["name"] = name
        if url is not None:
            upd["url"] = url
        if transport is not None:
            upd["transport"] = transport
        if auth_mode is not None:
            upd["auth_mode"] = auth_mode
        if visibility is not None:
            upd["visibility"] = visibility
        if tool_policy is not None:
            upd["tool_policy"] = tool_policy
        updated = existing.model_copy(update=upd)
        self.mcp_servers[server_id] = updated
        if should_purge:
            for key in [k for k in self.user_mcp_credentials if k[1] == server_id]:
                del self.user_mcp_credentials[key]
        return updated, should_purge

    async def delete_mcp_server(self, server_id: UUID) -> bool:
        for key in [k for k in self.user_mcp_credentials if k[1] == server_id]:
            del self.user_mcp_credentials[key]
        return self.mcp_servers.pop(server_id, None) is not None

    async def set_room_mcp_servers(
        self, room_id: UUID, mcp_server_ids: list[UUID], *, enabled_by: str
    ) -> list[UUID]:
        del enabled_by
        self.room_mcp_servers[room_id] = list(mcp_server_ids)
        return list(mcp_server_ids)

    async def list_room_mcp_servers(self, room_id: UUID) -> list[MCPServerRecord]:
        return [
            self.mcp_servers[sid]
            for sid in self.room_mcp_servers.get(room_id, [])
            if sid in self.mcp_servers
        ]

    async def upsert_user_mcp_credential(
        self,
        *,
        user_subject: str,
        mcp_server_id: UUID,
        encrypted_token: bytes,
        key_id: str,
    ) -> UserMCPCredentialRecord:
        rec = UserMCPCredentialRecord(
            user_subject=user_subject,
            mcp_server_id=mcp_server_id,
            encrypted_token=encrypted_token,
            key_id=key_id,
            updated_at=utcnow(),
        )
        self.user_mcp_credentials[(user_subject, mcp_server_id)] = rec
        return rec

    async def get_user_mcp_credential(
        self, user_subject: str, mcp_server_id: UUID
    ) -> UserMCPCredentialRecord | None:
        return self.user_mcp_credentials.get((user_subject, mcp_server_id))

    async def delete_user_mcp_credential(
        self, user_subject: str, mcp_server_id: UUID
    ) -> bool:
        return self.user_mcp_credentials.pop((user_subject, mcp_server_id), None) is not None

    async def list_user_mcp_credential_server_ids(self, user_subject: str) -> set[UUID]:
        return {sid for (sub, sid) in self.user_mcp_credentials if sub == user_subject}

    # --- Sandbox Sessions & Audit Logs ---

    async def create_sandbox_session(
        self, record: SandboxSessionRecord
    ) -> SandboxSessionRecord:
        self.sandbox_sessions[record.id] = record
        return record

    async def get_active_sandbox_session(
        self, room_id: UUID, chat_id: UUID, user_subject: str
    ) -> SandboxSessionRecord | None:
        now = utcnow()
        for s in self.sandbox_sessions.values():
            if (
                s.room_id == room_id
                and s.chat_id == chat_id
                and s.user_subject == user_subject
                and s.status in ("claiming", "active")
                and s.idle_expires_at > now
                and s.max_expires_at > now
            ):
                return s
        return None

    async def count_active_sandboxes(self, *, user_subject: str | None = None) -> int:
        return sum(
            1
            for s in self.sandbox_sessions.values()
            if s.status in ("claiming", "active")
            and (user_subject is None or s.user_subject == user_subject)
        )

    async def touch_sandbox_session(
        self, sandbox_id: UUID, *, idle_expires_at: datetime
    ) -> None:
        s = self.sandbox_sessions.get(sandbox_id)
        if s is not None and s.status == "active":
            self.sandbox_sessions[sandbox_id] = s.model_copy(
                update={"last_active_at": utcnow(), "idle_expires_at": idle_expires_at}
            )

    async def update_sandbox_status(
        self, sandbox_id: UUID, status: SandboxStatus
    ) -> None:
        s = self.sandbox_sessions.get(sandbox_id)
        if s is not None:
            self.sandbox_sessions[sandbox_id] = s.model_copy(update={"status": status})

    async def list_expired_sandbox_sessions(self) -> list[SandboxSessionRecord]:
        now = utcnow()
        return [
            s
            for s in self.sandbox_sessions.values()
            if s.status in ("claiming", "active")
            and (s.idle_expires_at <= now or s.max_expires_at <= now)
        ]

    async def list_active_sandbox_sessions(
        self,
        *,
        user_subject: str | None = None,
        session_id: UUID | None = None,
    ) -> list[SandboxSessionRecord]:
        return [
            s
            for s in self.sandbox_sessions.values()
            if s.status in ("claiming", "active")
            and (user_subject is None or s.user_subject == user_subject)
            and (session_id is None or s.session_id == session_id)
        ]

    async def record_audit_log(
        self,
        *,
        actor_subject: str,
        action: str,
        resource_type: str,
        resource_id: str,
        metadata: dict[str, Any] | None = None,
        request_id: str | None = None,
    ) -> AuditLogRecord:
        self._audit_seq += 1
        rec = AuditLogRecord(
            id=self._audit_seq,
            actor_subject=actor_subject,
            action=action,
            resource_type=resource_type,
            resource_id=resource_id,
            metadata=dict(metadata or {}),
            request_id=request_id,
        )
        self.audit_logs.append(rec)
        return rec

    async def list_audit_logs(
        self,
        *,
        limit: int = 50,
        offset: int = 0,
        actor_subject: str | None = None,
        action: str | None = None,
    ) -> list[AuditLogRecord]:
        items = [
            a
            for a in self.audit_logs
            if (not actor_subject or a.actor_subject == actor_subject)
            and (not action or a.action == action)
        ]
        items.sort(key=lambda a: (a.created_at, a.id), reverse=True)
        return items[offset : offset + limit]

    async def rekey_all_secrets(
        self,
        cipher: AESGCMEnvelopeCipher,
        *,
        target_key_id: str,
        batch_size: int = 200,
    ) -> dict[str, int]:
        del batch_size
        counts = {
            "user_sessions": 0,
            "user_mcp_credentials": 0,
            "oidc_auth_states": 0,
            "sandbox_sessions": 0,
        }
        for sid, s in list(self.sessions.items()):
            if s.key_id != target_key_id:
                new_kid, new_ct = cipher.reencrypt(
                    s.key_id,
                    s.encrypted_tokens,
                    aad=session_aad(s.id, s.user_subject),
                    target_key_id=target_key_id,
                )
                self.sessions[sid] = s.model_copy(
                    update={"encrypted_tokens": new_ct, "key_id": new_kid}
                )
                counts["user_sessions"] += 1

        for key, cred in list(self.user_mcp_credentials.items()):
            if cred.key_id != target_key_id:
                new_kid, new_ct = cipher.reencrypt(
                    cred.key_id,
                    cred.encrypted_token,
                    aad=mcp_credential_aad(cred.user_subject, cred.mcp_server_id),
                    target_key_id=target_key_id,
                )
                self.user_mcp_credentials[key] = cred.model_copy(
                    update={"encrypted_token": new_ct, "key_id": new_kid}
                )
                counts["user_mcp_credentials"] += 1

        for sh, st in list(self.oidc_states.items()):
            if st.key_id != target_key_id:
                new_kid, new_ct = cipher.reencrypt(
                    st.key_id,
                    st.encrypted_pkce_verifier,
                    aad=oidc_state_aad(st.state_hash),
                    target_key_id=target_key_id,
                )
                self.oidc_states[sh] = st.model_copy(
                    update={"encrypted_pkce_verifier": new_ct, "key_id": new_kid}
                )
                counts["oidc_auth_states"] += 1

        for sbid, sb in list(self.sandbox_sessions.items()):
            if sb.key_id != target_key_id and sb.status in ("claiming", "active"):
                new_kid, new_ct = cipher.reencrypt(
                    sb.key_id,
                    sb.encrypted_runner_token,
                    aad=sandbox_token_aad(sb.id, sb.user_subject),
                    target_key_id=target_key_id,
                )
                self.sandbox_sessions[sbid] = sb.model_copy(
                    update={"encrypted_runner_token": new_ct, "key_id": new_kid}
                )
                counts["sandbox_sessions"] += 1

        return counts
