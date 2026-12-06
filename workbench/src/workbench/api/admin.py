from __future__ import annotations

import base64
import json
from typing import Annotated, Any
from urllib.parse import urlsplit
from uuid import UUID

import structlog
from fastapi import APIRouter, Depends, Query, Request, Response, status
from pydantic import BaseModel, Field

from workbench.auth.dependencies import (
    get_cipher,
    get_request_id,
    get_settings,
    get_store,
    require_admin,
    require_csrf,
)
from workbench.core.config import WorkbenchSettings
from workbench.core.crypto import EnvelopeCipher, sandbox_token_aad
from workbench.core.errors import ConflictError, NotFoundError, ValidationError
from workbench.core.models import (
    AuthenticatedUser,
    MCPAuthMode,
    MCPServerRecord,
    MCPToolPolicy,
    MCPTransport,
    RoomRecord,
    SandboxHandle,
)

logger = structlog.get_logger(__name__)

router = APIRouter(prefix="/v1/admin", tags=["admin"])


def _encode_offset_cursor(offset: int) -> str:
    raw = json.dumps({"offset": offset}, separators=(",", ":")).encode("utf-8")
    return base64.urlsafe_b64encode(raw).decode("ascii").rstrip("=")


def _decode_offset_cursor(cursor: str | None) -> int:
    if not cursor:
        return 0
    padded = cursor + "=" * (-len(cursor) % 4)
    try:
        payload = json.loads(base64.urlsafe_b64decode(padded.encode("ascii")).decode("utf-8"))
        offset = int(payload["offset"])
        if offset < 0:
            raise ValueError("negative offset")
        return offset
    except Exception as exc:
        raise ValidationError("Invalid pagination cursor.", code="INVALID_CURSOR") from exc


def _validate_catalog_url(url: str, *, require_https: bool) -> str:
    cleaned = url.strip()
    parsed = urlsplit(cleaned)
    if parsed.scheme not in ("http", "https") or not parsed.hostname:
        raise ValidationError(
            "MCP server URL must be a valid http(s) URL; stdio is forbidden.",
            code="INVALID_MCP_URL",
        )
    if require_https and parsed.scheme != "https":
        raise ValidationError(
            "MCP server URL must use https:// when mcp.require_https is enabled.",
            code="HTTPS_REQUIRED",
        )
    if parsed.username or parsed.password:
        raise ValidationError(
            "MCP server URL must not contain embedded credentials.",
            code="INVALID_MCP_URL",
        )
    return cleaned


class CreateOrgMCPCatalogRequest(BaseModel):
    slug: str | None = Field(default=None, min_length=2, max_length=64)
    name: str = Field(min_length=1, max_length=200)
    url: str = Field(min_length=1, max_length=2048)
    transport: MCPTransport = "streamable_http"
    auth_mode: MCPAuthMode = "okta_passthrough"
    tool_policy: MCPToolPolicy = Field(default_factory=MCPToolPolicy)


class UpdateOrgMCPCatalogRequest(BaseModel):
    name: str | None = Field(default=None, min_length=1, max_length=200)
    url: str | None = Field(default=None, min_length=1, max_length=2048)
    transport: MCPTransport | None = None
    auth_mode: MCPAuthMode | None = None
    tool_policy: MCPToolPolicy | None = None


class TransferRoomOwnerRequest(BaseModel):
    new_owner_subject: str = Field(min_length=1, max_length=255)
    reason: str = Field(default="", max_length=1000)


# --- Org-Curated MCP Catalog ---


@router.get("/mcp-catalog")
async def admin_list_mcp_catalog(
    admin: Annotated[AuthenticatedUser, Depends(require_admin)],
    store: Annotated[Any, Depends(get_store)],
) -> dict[str, list[MCPServerRecord]]:
    """List all org-curated MCP catalog servers (admin only)."""
    all_servers: list[MCPServerRecord] = await store.list_accessible_mcp_servers(admin.subject)
    catalog = [s for s in all_servers if s.is_org_catalog]
    return {"items": catalog}


@router.post(
    "/mcp-catalog",
    status_code=status.HTTP_201_CREATED,
    response_model=MCPServerRecord,
    dependencies=[Depends(require_csrf)],
)
async def admin_create_mcp_catalog(
    request: Request,
    payload: CreateOrgMCPCatalogRequest,
    admin: Annotated[AuthenticatedUser, Depends(require_admin)],
    settings: Annotated[WorkbenchSettings, Depends(get_settings)],
    store: Annotated[Any, Depends(get_store)],
) -> MCPServerRecord:
    """Create an org-curated MCP catalog server (admin only; allows okta_passthrough)."""
    cleaned_url = _validate_catalog_url(payload.url, require_https=settings.mcp.require_https)
    slug = payload.slug.strip() if payload.slug else None
    if slug is not None:
        existing = await store.get_mcp_server_by_slug(slug)
        if existing is not None:
            raise ConflictError(
                f"MCP server with slug '{slug}' already exists.",
                code="MCP_SLUG_EXISTS",
            )

    record = MCPServerRecord(
        slug=slug,
        name=payload.name.strip(),
        url=cleaned_url,
        transport=payload.transport,
        auth_mode=payload.auth_mode,
        visibility="org_wide",
        owner_subject=admin.subject,
        is_org_catalog=True,
        is_builtin_tracehound=False,
        tool_policy=payload.tool_policy,
    )
    created: MCPServerRecord = await store.create_mcp_server(record)
    await store.record_audit_log(
        actor_subject=admin.subject,
        action="admin.mcp_catalog.create",
        resource_type="mcp_server",
        resource_id=str(created.id),
        metadata={"name": created.name, "slug": created.slug, "auth_mode": created.auth_mode},
        request_id=get_request_id(request) or None,
    )
    return created


@router.patch(
    "/mcp-catalog/{server_id}",
    response_model=MCPServerRecord,
    dependencies=[Depends(require_csrf)],
)
async def admin_update_mcp_catalog(
    server_id: UUID,
    request: Request,
    payload: UpdateOrgMCPCatalogRequest,
    admin: Annotated[AuthenticatedUser, Depends(require_admin)],
    settings: Annotated[WorkbenchSettings, Depends(get_settings)],
    store: Annotated[Any, Depends(get_store)],
) -> MCPServerRecord:
    """Update an org-curated MCP catalog entry (admin only)."""
    existing: MCPServerRecord | None = await store.get_mcp_server(server_id)
    if existing is None or not existing.is_org_catalog:
        raise NotFoundError("Org-catalog MCP server not found.")

    cleaned_url = (
        _validate_catalog_url(payload.url, require_https=settings.mcp.require_https)
        if payload.url is not None
        else None
    )
    updated_raw, purged = await store.update_mcp_server(
        server_id,
        name=payload.name.strip() if payload.name is not None else None,
        url=cleaned_url,
        transport=payload.transport,
        auth_mode=payload.auth_mode,
        tool_policy=payload.tool_policy,
    )
    updated: MCPServerRecord | None = updated_raw
    if updated is None:
        raise NotFoundError("Org-catalog MCP server not found.")

    await store.record_audit_log(
        actor_subject=admin.subject,
        action="admin.mcp_catalog.update",
        resource_type="mcp_server",
        resource_id=str(server_id),
        metadata={
            "fields": sorted(payload.model_fields_set),
            "credentials_purged": purged,
        },
        request_id=get_request_id(request) or None,
    )
    return updated


@router.delete(
    "/mcp-catalog/{server_id}",
    status_code=status.HTTP_204_NO_CONTENT,
    dependencies=[Depends(require_csrf)],
)
async def admin_delete_mcp_catalog(
    server_id: UUID,
    request: Request,
    admin: Annotated[AuthenticatedUser, Depends(require_admin)],
    store: Annotated[Any, Depends(get_store)],
) -> Response:
    """Delete an org-curated MCP catalog entry (admin only; protects built-in Tracehound)."""
    existing: MCPServerRecord | None = await store.get_mcp_server(server_id)
    if existing is None or not existing.is_org_catalog:
        raise NotFoundError("Org-catalog MCP server not found.")
    if existing.is_builtin_tracehound:
        raise ConflictError(
            "Cannot delete the built-in Tracehound MCP server.",
            code="BUILTIN_MCP_PROTECTED",
        )

    await store.delete_mcp_server(server_id)
    await store.record_audit_log(
        actor_subject=admin.subject,
        action="admin.mcp_catalog.delete",
        resource_type="mcp_server",
        resource_id=str(server_id),
        metadata={"name": existing.name, "slug": existing.slug},
        request_id=get_request_id(request) or None,
    )
    return Response(status_code=status.HTTP_204_NO_CONTENT)


# --- Break-Glass Room Ownership Transfer ---


@router.post(
    "/rooms/{room_id}/transfer-owner",
    response_model=RoomRecord,
    dependencies=[Depends(require_csrf)],
)
async def admin_transfer_room_owner(
    room_id: UUID,
    request: Request,
    payload: TransferRoomOwnerRequest,
    admin: Annotated[AuthenticatedUser, Depends(require_admin)],
    store: Annotated[Any, Depends(get_store)],
) -> RoomRecord:
    """Audited break-glass room ownership transfer for offboarded owners (§4.6 #2)."""
    target_subject = payload.new_owner_subject.strip()
    profile = await store.get_user_profile(target_subject)
    if profile is None:
        raise NotFoundError(
            "Target user profile not found.",
            code="USER_NOT_FOUND",
        )

    updated: RoomRecord | None = await store.transfer_room_owner(
        room_id,
        target_subject,
        actor_subject=admin.subject,
        reason=payload.reason,
        request_id=get_request_id(request) or None,
    )
    if updated is None:
        raise NotFoundError("Room not found.")
    return updated


# --- Audit Logs ---


@router.get("/audit-logs")
async def admin_list_audit_logs(
    _admin: Annotated[AuthenticatedUser, Depends(require_admin)],
    store: Annotated[Any, Depends(get_store)],
    actor_subject: Annotated[str | None, Query()] = None,
    action: Annotated[str | None, Query()] = None,
    cursor: Annotated[str | None, Query()] = None,
    limit: Annotated[int, Query(ge=1, le=100)] = 50,
) -> dict[str, Any]:
    """List security audit logs with cursor pagination (admin only)."""
    offset = _decode_offset_cursor(cursor)
    rows = await store.list_audit_logs(
        limit=limit + 1,
        offset=offset,
        actor_subject=actor_subject,
        action=action,
    )
    has_more = len(rows) > limit
    page = rows[:limit]
    next_cursor = _encode_offset_cursor(offset + limit) if has_more else None
    return {"items": page, "next_cursor": next_cursor}


# --- Active Sandbox Operations ---


@router.get("/sandboxes")
async def admin_list_sandboxes(
    _admin: Annotated[AuthenticatedUser, Depends(require_admin)],
    settings: Annotated[WorkbenchSettings, Depends(get_settings)],
    store: Annotated[Any, Depends(get_store)],
    user_subject: Annotated[str | None, Query()] = None,
) -> dict[str, Any]:
    """List active ephemeral sandboxes and pool statistics (admin only)."""
    active = await store.list_active_sandbox_sessions(user_subject=user_subject)
    items = [
        {
            "id": str(sb.id),
            "room_id": str(sb.room_id),
            "chat_id": str(sb.chat_id),
            "user_subject": sb.user_subject,
            "session_id": str(sb.session_id) if sb.session_id else None,
            "backend": sb.backend,
            "pod_or_container_id": sb.pod_or_container_id,
            "status": sb.status,
            "last_active_at": sb.last_active_at.isoformat(),
            "idle_expires_at": sb.idle_expires_at.isoformat(),
            "max_expires_at": sb.max_expires_at.isoformat(),
            "created_at": sb.created_at.isoformat(),
        }
        for sb in active
    ]
    pool_stats = {
        "active_count": len(items),
        "enabled": settings.sandbox.enabled,
        "backend": settings.sandbox.backend,
        "max_per_user": settings.sandbox.max_per_user,
        "max_global": settings.sandbox.max_global,
    }
    return {
        "items": items,
        "stats": pool_stats,
        "pool_stats": pool_stats,
    }


@router.post(
    "/sandboxes/{sandbox_id}/terminate",
    dependencies=[Depends(require_csrf)],
)
async def admin_terminate_sandbox(
    sandbox_id: UUID,
    request: Request,
    admin: Annotated[AuthenticatedUser, Depends(require_admin)],
    store: Annotated[Any, Depends(get_store)],
    cipher: Annotated[EnvelopeCipher, Depends(get_cipher)],
) -> dict[str, Any]:
    """Force-terminate an active sandbox session and release its underlying pod/container."""
    active = await store.list_active_sandbox_sessions()
    target = next((sb for sb in active if sb.id == sandbox_id), None)
    if target is None:
        raise NotFoundError("Active sandbox session not found.")

    sandbox_manager = getattr(request.app.state, "sandbox_manager", None)
    released_runtime = False
    if sandbox_manager is not None:
        try:
            runner_token = cipher.decrypt(
                target.key_id,
                target.encrypted_runner_token,
                aad=sandbox_token_aad(target.id, target.user_subject),
            ).decode("utf-8")
            handle = SandboxHandle(
                sandbox_id=target.id,
                room_id=target.room_id,
                chat_id=target.chat_id,
                user_subject=target.user_subject,
                backend=target.backend,
                pod_or_container_id=target.pod_or_container_id,
                runner_endpoint=target.runner_endpoint,
                runner_token=runner_token,
            )
            await sandbox_manager.release(handle)
            released_runtime = True
        except Exception as exc:
            logger.warning(
                "admin_sandbox_release_failed",
                sandbox_id=str(sandbox_id),
                error=str(exc),
            )

    await store.update_sandbox_status(sandbox_id, "terminated")
    await store.record_audit_log(
        actor_subject=admin.subject,
        action="admin.sandbox.terminate",
        resource_type="sandbox_session",
        resource_id=str(sandbox_id),
        metadata={
            "target_user_subject": target.user_subject,
            "pod_or_container_id": target.pod_or_container_id,
            "released_runtime": released_runtime,
        },
        request_id=get_request_id(request) or None,
    )
    return {"sandbox_id": str(sandbox_id), "status": "terminated"}
