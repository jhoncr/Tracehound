from __future__ import annotations

from collections.abc import AsyncIterator
from typing import Annotated, Any, Literal
from uuid import UUID

import structlog
from fastapi import APIRouter, Depends, Query, Request, Response, status
from fastapi.responses import StreamingResponse
from pydantic import BaseModel, Field

from workbench.agent.llm_client import build_llm_client
from workbench.agent.mcp_client import DefaultMCPClientManager, MCPClientManager
from workbench.agent.orchestrator import (
    AgentOrchestrator,
    DefaultAgentOrchestrator,
    TurnContext,
    stream_with_keepalive,
)
from workbench.agent.skills import DefaultSkillLoader, SkillLoader
from workbench.auth.dependencies import (
    get_auth_provider,
    get_blob_store,
    get_cipher,
    get_current_session,
    get_current_user,
    get_request_id,
    get_settings,
    get_store,
    get_vector_store,
    require_csrf,
)
from workbench.auth.okta_bff import AuthProvider
from workbench.core.config import WorkbenchSettings
from workbench.core.crypto import EnvelopeCipher
from workbench.core.errors import ConflictError, ForbiddenError, NotFoundError, ValidationError
from workbench.core.models import (
    AuthenticatedUser,
    ChatRecord,
    RoomRecord,
    RoomRole,
    SessionRecord,
    SSEEvent,
    compute_arguments_sha256,
)
from workbench.core.rbac import require_chat_manage_access, require_room_access
from workbench.storage.blob_store import BlobStore
from workbench.storage.room_vector_store import RoomVectorStore

logger = structlog.get_logger(__name__)

router = APIRouter(tags=["chats"])

_SSE_HEADERS: dict[str, str] = {
    "Cache-Control": "no-cache, no-store",
    "X-Accel-Buffering": "no",
}


class CreateChatRequest(BaseModel):
    title: str = Field(default="New Chat", min_length=1, max_length=200)


class UpdateChatRequest(BaseModel):
    title: str = Field(..., min_length=1, max_length=200)


class CreateTurnRequest(BaseModel):
    content: str = Field(..., min_length=1, max_length=65_536)
    attached_artifact_ids: list[UUID] = Field(default_factory=list)
    model_override: str | None = Field(default=None, max_length=200)
    enable_sandbox: bool = True


class ApprovalDecisionRequest(BaseModel):
    decision: Literal["approve", "deny"]
    arguments_sha256: str | None = None


def _get_orchestrator(
    request: Request,
    settings: WorkbenchSettings,
    store: Any,
    blob_store: BlobStore,
    vector_store: RoomVectorStore,
    cipher: EnvelopeCipher,
) -> AgentOrchestrator:
    existing: AgentOrchestrator | None = getattr(request.app.state, "orchestrator", None)
    if existing is not None:
        return existing

    skill_loader: SkillLoader = (
        getattr(request.app.state, "skill_loader", None) or DefaultSkillLoader()
    )
    request.app.state.skill_loader = skill_loader

    mcp_manager: MCPClientManager | None = getattr(request.app.state, "mcp_manager", None)
    if mcp_manager is None:
        mcp_manager = DefaultMCPClientManager(
            settings.mcp,
            ca_bundle_path=settings.tracehound.ca_bundle_path,
        )
        request.app.state.mcp_manager = mcp_manager

    llm_client = getattr(request.app.state, "llm_client", None)
    if llm_client is None:
        llm_client = build_llm_client(settings.models.llm)
        request.app.state.llm_client = llm_client

    sandbox_manager = getattr(request.app.state, "sandbox_manager", None)
    orchestrator = DefaultAgentOrchestrator(
        settings=settings,
        store=store,
        blob_store=blob_store,
        vector_store=vector_store,
        cipher=cipher,
        llm_client=llm_client,
        skill_loader=skill_loader,
        mcp_client=mcp_manager,
        sandbox_manager=sandbox_manager,
    )
    request.app.state.orchestrator = orchestrator
    return orchestrator


async def _resolve_room_and_role(
    store: Any,
    room_id: UUID,
    user: AuthenticatedUser,
    *,
    required_role: RoomRole = "viewer",
    resource_label: str = "Room",
) -> tuple[RoomRecord, RoomRole]:
    room, effective = await store.resolve_room_role(room_id, user.subject, user.groups)
    if room is None or room.deleted_at is not None:
        raise NotFoundError(f"{resource_label} not found.")
    role = require_room_access(effective, required_role, resource_label=resource_label)
    return room, role


async def _resolve_chat_with_access(
    store: Any,
    chat_id: UUID,
    user: AuthenticatedUser,
    *,
    expected_room_id: UUID | None = None,
    required_role: RoomRole = "viewer",
) -> tuple[ChatRecord, RoomRecord, RoomRole]:
    chat: ChatRecord | None = await store.get_chat(chat_id)
    if chat is None:
        raise NotFoundError("Chat not found.")
    if expected_room_id is not None and chat.room_id != expected_room_id:
        raise NotFoundError("Chat not found.")
    room, role = await _resolve_room_and_role(
        store,
        chat.room_id,
        user,
        required_role=required_role,
        resource_label="Chat",
    )
    return chat, room, role


async def _resolve_okta_token(
    auth_provider: AuthProvider,
    session: SessionRecord | None,
) -> str | None:
    if session is None:
        return None
    try:
        return await auth_provider.get_valid_access_token(session)
    except Exception as exc:
        logger.warning("okta_token_resolve_failed", error=str(exc))
        return None


async def _prepend_first_event(
    first: SSEEvent, rest: AsyncIterator[SSEEvent]
) -> AsyncIterator[SSEEvent]:
    yield first
    async for evt in rest:
        yield evt


async def _build_sse_streaming_response(events: AsyncIterator[SSEEvent]) -> StreamingResponse:
    """Prime the first event before sending HTTP 200 so setup errors return proper 4xx codes."""
    event_iter = events.__aiter__()
    try:
        first_event = await event_iter.__anext__()
    except StopAsyncIteration:
        async def _empty() -> AsyncIterator[str]:
            if False:  # pragma: no cover
                yield ""

        return StreamingResponse(
            _empty(),
            media_type="text/event-stream",
            headers=_SSE_HEADERS,
        )

    wrapped = stream_with_keepalive(_prepend_first_event(first_event, event_iter))
    return StreamingResponse(
        wrapped,
        media_type="text/event-stream",
        headers=_SSE_HEADERS,
    )


def _parse_int_cursor(cursor: str | None) -> int | None:
    if cursor is None or cursor == "":
        return None
    try:
        value = int(cursor)
    except ValueError as exc:
        raise ValidationError("Invalid pagination cursor.", code="INVALID_CURSOR") from exc
    if value < 0:
        raise ValidationError("Invalid pagination cursor.", code="INVALID_CURSOR")
    return value


def _serialize_chat(chat: ChatRecord) -> dict[str, Any]:
    return chat.model_dump(mode="json")


@router.get("/v1/rooms/{room_id}/chats")
async def list_room_chats(
    room_id: UUID,
    user: Annotated[AuthenticatedUser, Depends(get_current_user)],
    store: Annotated[Any, Depends(get_store)],
    limit: int = Query(default=50, ge=1, le=100),
    offset: int = Query(default=0, ge=0),
    cursor: str | None = Query(default=None),
) -> dict[str, Any]:
    await _resolve_room_and_role(store, room_id, user, required_role="viewer")
    parsed_cursor = _parse_int_cursor(cursor)
    effective_offset = parsed_cursor if parsed_cursor is not None else offset
    chats = await store.list_room_chats(room_id, limit=limit + 1, offset=effective_offset)
    has_more = len(chats) > limit
    page = chats[:limit]
    return {
        "items": [_serialize_chat(c) for c in page],
        "next_cursor": str(effective_offset + limit) if has_more else None,
    }


@router.post(
    "/v1/rooms/{room_id}/chats",
    status_code=status.HTTP_201_CREATED,
    dependencies=[Depends(require_csrf)],
)
async def create_room_chat(
    room_id: UUID,
    payload: CreateChatRequest,
    user: Annotated[AuthenticatedUser, Depends(get_current_user)],
    store: Annotated[Any, Depends(get_store)],
) -> dict[str, Any]:
    await _resolve_room_and_role(store, room_id, user, required_role="editor")
    chat = await store.create_chat(room_id, user.subject, title=payload.title.strip() or "New Chat")
    return _serialize_chat(chat)


async def _get_chat_impl(
    chat_id: UUID,
    user: AuthenticatedUser,
    store: Any,
    *,
    expected_room_id: UUID | None = None,
) -> dict[str, Any]:
    chat, _room, _role = await _resolve_chat_with_access(
        store, chat_id, user, expected_room_id=expected_room_id, required_role="viewer"
    )
    return _serialize_chat(chat)


@router.get("/v1/chats/{chat_id}")
async def get_chat(
    chat_id: UUID,
    user: Annotated[AuthenticatedUser, Depends(get_current_user)],
    store: Annotated[Any, Depends(get_store)],
) -> dict[str, Any]:
    return await _get_chat_impl(chat_id, user, store)


@router.get("/v1/rooms/{room_id}/chats/{chat_id}")
async def get_room_chat(
    room_id: UUID,
    chat_id: UUID,
    user: Annotated[AuthenticatedUser, Depends(get_current_user)],
    store: Annotated[Any, Depends(get_store)],
) -> dict[str, Any]:
    return await _get_chat_impl(chat_id, user, store, expected_room_id=room_id)


async def _patch_chat_impl(
    chat_id: UUID,
    payload: UpdateChatRequest,
    user: AuthenticatedUser,
    store: Any,
    *,
    expected_room_id: UUID | None = None,
) -> dict[str, Any]:
    chat, _room, role = await _resolve_chat_with_access(
        store, chat_id, user, expected_room_id=expected_room_id, required_role="viewer"
    )
    require_chat_manage_access(role, chat_created_by=chat.created_by, user_subject=user.subject)
    updated = await store.update_chat_title(chat.id, payload.title.strip())
    if updated is None:
        raise NotFoundError("Chat not found.")
    return _serialize_chat(updated)


@router.patch("/v1/chats/{chat_id}", dependencies=[Depends(require_csrf)])
async def update_chat(
    chat_id: UUID,
    payload: UpdateChatRequest,
    user: Annotated[AuthenticatedUser, Depends(get_current_user)],
    store: Annotated[Any, Depends(get_store)],
) -> dict[str, Any]:
    return await _patch_chat_impl(chat_id, payload, user, store)


@router.patch("/v1/rooms/{room_id}/chats/{chat_id}", dependencies=[Depends(require_csrf)])
async def update_room_chat(
    room_id: UUID,
    chat_id: UUID,
    payload: UpdateChatRequest,
    user: Annotated[AuthenticatedUser, Depends(get_current_user)],
    store: Annotated[Any, Depends(get_store)],
) -> dict[str, Any]:
    return await _patch_chat_impl(chat_id, payload, user, store, expected_room_id=room_id)


async def _delete_chat_impl(
    request: Request,
    chat_id: UUID,
    user: AuthenticatedUser,
    store: Any,
    *,
    expected_room_id: UUID | None = None,
) -> Response:
    chat, _room, role = await _resolve_chat_with_access(
        store, chat_id, user, expected_room_id=expected_room_id, required_role="viewer"
    )
    require_chat_manage_access(role, chat_created_by=chat.created_by, user_subject=user.subject)

    sandbox_manager = getattr(request.app.state, "sandbox_manager", None)
    if sandbox_manager is not None:
        active_sb = await store.get_active_sandbox_session(chat.room_id, chat.id, user.subject)
        if active_sb is not None:
            try:
                await store.update_sandbox_status(active_sb.id, "terminated")
            except Exception:
                logger.warning("chat_delete_sandbox_cleanup_failed", chat_id=str(chat.id))

    await store.delete_chat(chat.id)
    return Response(status_code=status.HTTP_204_NO_CONTENT)


@router.delete(
    "/v1/chats/{chat_id}",
    status_code=status.HTTP_204_NO_CONTENT,
    dependencies=[Depends(require_csrf)],
)
async def delete_chat(
    request: Request,
    chat_id: UUID,
    user: Annotated[AuthenticatedUser, Depends(get_current_user)],
    store: Annotated[Any, Depends(get_store)],
) -> Response:
    return await _delete_chat_impl(request, chat_id, user, store)


@router.delete(
    "/v1/rooms/{room_id}/chats/{chat_id}",
    status_code=status.HTTP_204_NO_CONTENT,
    dependencies=[Depends(require_csrf)],
)
async def delete_room_chat(
    request: Request,
    room_id: UUID,
    chat_id: UUID,
    user: Annotated[AuthenticatedUser, Depends(get_current_user)],
    store: Annotated[Any, Depends(get_store)],
) -> Response:
    return await _delete_chat_impl(request, chat_id, user, store, expected_room_id=room_id)


async def _list_messages_impl(
    chat_id: UUID,
    user: AuthenticatedUser,
    store: Any,
    *,
    expected_room_id: UUID | None = None,
    limit: int = 100,
    after_seq: int = 0,
) -> dict[str, Any]:
    chat, _room, _role = await _resolve_chat_with_access(
        store, chat_id, user, expected_room_id=expected_room_id, required_role="viewer"
    )
    messages = await store.list_chat_messages(chat.id, limit=limit + 1, after_seq=after_seq)
    has_more = len(messages) > limit
    page = messages[:limit]
    # Strictly filter pending approvals to caller.subject (§4.6 #7, §8.2).
    pending = await store.list_pending_approvals(chat.id, user.subject)
    pending_out: list[dict[str, Any]] = []
    for appr in pending:
        server = await store.get_mcp_server(appr.mcp_server_id)
        item = appr.model_dump(mode="json")
        item["approval_id"] = str(appr.id)
        if server is not None:
            item["server_name"] = server.name
        pending_out.append(item)

    return {
        "items": [m.model_dump(mode="json") for m in page],
        "next_cursor": str(page[-1].seq) if has_more and page else None,
        "pending_approvals": pending_out,
    }


@router.get("/v1/chats/{chat_id}/messages")
async def list_chat_messages(
    chat_id: UUID,
    user: Annotated[AuthenticatedUser, Depends(get_current_user)],
    store: Annotated[Any, Depends(get_store)],
    limit: int = Query(default=100, ge=1, le=200),
    after_seq: int = Query(default=0, ge=0),
    cursor: str | None = Query(default=None),
) -> dict[str, Any]:
    parsed_cursor = _parse_int_cursor(cursor)
    effective_after_seq = parsed_cursor if parsed_cursor is not None else after_seq
    return await _list_messages_impl(
        chat_id, user, store, limit=limit, after_seq=effective_after_seq
    )


@router.get("/v1/rooms/{room_id}/chats/{chat_id}/messages")
async def list_room_chat_messages(
    room_id: UUID,
    chat_id: UUID,
    user: Annotated[AuthenticatedUser, Depends(get_current_user)],
    store: Annotated[Any, Depends(get_store)],
    limit: int = Query(default=100, ge=1, le=200),
    after_seq: int = Query(default=0, ge=0),
    cursor: str | None = Query(default=None),
) -> dict[str, Any]:
    parsed_cursor = _parse_int_cursor(cursor)
    effective_after_seq = parsed_cursor if parsed_cursor is not None else after_seq
    return await _list_messages_impl(
        chat_id,
        user,
        store,
        expected_room_id=room_id,
        limit=limit,
        after_seq=effective_after_seq,
    )


async def _run_turn_impl(
    request: Request,
    chat_id: UUID,
    payload: CreateTurnRequest,
    user: AuthenticatedUser,
    session: SessionRecord | None,
    settings: WorkbenchSettings,
    store: Any,
    blob_store: BlobStore,
    vector_store: RoomVectorStore,
    cipher: EnvelopeCipher,
    auth_provider: AuthProvider,
    request_id: str,
    *,
    expected_room_id: UUID | None = None,
) -> StreamingResponse:
    chat, room, role = await _resolve_chat_with_access(
        store, chat_id, user, expected_room_id=expected_room_id, required_role="editor"
    )
    okta_token = await _resolve_okta_token(auth_provider, session)
    orchestrator = _get_orchestrator(request, settings, store, blob_store, vector_store, cipher)
    ctx = TurnContext(
        room=room,
        chat=chat,
        caller=user,
        effective_role=role,
        okta_access_token=okta_token,
        model_override=payload.model_override,
        enable_sandbox=payload.enable_sandbox,
        request_id=request_id,
    )
    events = orchestrator.run_turn(ctx, payload.content, payload.attached_artifact_ids)
    return await _build_sse_streaming_response(events)


@router.post("/v1/chats/{chat_id}/turns", dependencies=[Depends(require_csrf)])
async def start_chat_turn(
    request: Request,
    chat_id: UUID,
    payload: CreateTurnRequest,
    user: Annotated[AuthenticatedUser, Depends(get_current_user)],
    session: Annotated[SessionRecord | None, Depends(get_current_session)],
    settings: Annotated[WorkbenchSettings, Depends(get_settings)],
    store: Annotated[Any, Depends(get_store)],
    blob_store: Annotated[BlobStore, Depends(get_blob_store)],
    vector_store: Annotated[RoomVectorStore, Depends(get_vector_store)],
    cipher: Annotated[EnvelopeCipher, Depends(get_cipher)],
    auth_provider: Annotated[AuthProvider, Depends(get_auth_provider)],
    request_id: Annotated[str, Depends(get_request_id)],
) -> StreamingResponse:
    return await _run_turn_impl(
        request,
        chat_id,
        payload,
        user,
        session,
        settings,
        store,
        blob_store,
        vector_store,
        cipher,
        auth_provider,
        request_id,
    )


@router.post("/v1/rooms/{room_id}/chats/{chat_id}/turns", dependencies=[Depends(require_csrf)])
async def start_room_chat_turn(
    request: Request,
    room_id: UUID,
    chat_id: UUID,
    payload: CreateTurnRequest,
    user: Annotated[AuthenticatedUser, Depends(get_current_user)],
    session: Annotated[SessionRecord | None, Depends(get_current_session)],
    settings: Annotated[WorkbenchSettings, Depends(get_settings)],
    store: Annotated[Any, Depends(get_store)],
    blob_store: Annotated[BlobStore, Depends(get_blob_store)],
    vector_store: Annotated[RoomVectorStore, Depends(get_vector_store)],
    cipher: Annotated[EnvelopeCipher, Depends(get_cipher)],
    auth_provider: Annotated[AuthProvider, Depends(get_auth_provider)],
    request_id: Annotated[str, Depends(get_request_id)],
) -> StreamingResponse:
    return await _run_turn_impl(
        request,
        chat_id,
        payload,
        user,
        session,
        settings,
        store,
        blob_store,
        vector_store,
        cipher,
        auth_provider,
        request_id,
        expected_room_id=room_id,
    )


async def _cancel_turn_impl(
    chat_id: UUID,
    user: AuthenticatedUser,
    store: Any,
    *,
    expected_room_id: UUID | None = None,
) -> dict[str, bool]:
    chat, _room, _role = await _resolve_chat_with_access(
        store, chat_id, user, expected_room_id=expected_room_id, required_role="editor"
    )
    cancelled = await store.request_chat_cancel(chat.id)
    return {"cancelled": bool(cancelled)}


@router.post(
    "/v1/chats/{chat_id}/cancel",
    status_code=status.HTTP_202_ACCEPTED,
    dependencies=[Depends(require_csrf)],
)
async def cancel_chat_turn(
    chat_id: UUID,
    user: Annotated[AuthenticatedUser, Depends(get_current_user)],
    store: Annotated[Any, Depends(get_store)],
) -> dict[str, bool]:
    return await _cancel_turn_impl(chat_id, user, store)


@router.post(
    "/v1/rooms/{room_id}/chats/{chat_id}/cancel",
    status_code=status.HTTP_202_ACCEPTED,
    dependencies=[Depends(require_csrf)],
)
async def cancel_room_chat_turn(
    room_id: UUID,
    chat_id: UUID,
    user: Annotated[AuthenticatedUser, Depends(get_current_user)],
    store: Annotated[Any, Depends(get_store)],
) -> dict[str, bool]:
    return await _cancel_turn_impl(chat_id, user, store, expected_room_id=room_id)


async def _decide_approval_impl(
    request: Request,
    approval_id: UUID,
    payload: ApprovalDecisionRequest,
    user: AuthenticatedUser,
    session: SessionRecord | None,
    settings: WorkbenchSettings,
    store: Any,
    blob_store: BlobStore,
    vector_store: RoomVectorStore,
    cipher: EnvelopeCipher,
    auth_provider: AuthProvider,
    request_id: str,
    *,
    expected_chat_id: UUID | None = None,
    require_sha_header: bool = False,
) -> StreamingResponse:
    approval = await store.get_tool_approval(approval_id)
    if approval is None:
        raise NotFoundError("Tool approval not found.")
    if expected_chat_id is not None and approval.chat_id != expected_chat_id:
        raise NotFoundError("Tool approval not found.")

    # Enforce room membership (404 anti-enumeration for non-members, 403 for viewers).
    chat, room, role = await _resolve_chat_with_access(
        store, approval.chat_id, user, required_role="editor"
    )

    # Strictly enforce per-user approval ownership (§4.6 #7, §6.2).
    if approval.user_subject != user.subject:
        raise ForbiddenError(
            "You are not authorized to decide another user's tool approval.",
            code="APPROVAL_OWNER_MISMATCH",
        )

    canonical_sha = compute_arguments_sha256(approval.arguments_json)
    if canonical_sha != approval.arguments_sha256:
        raise ConflictError(
            "Stored approval arguments digest mismatch.",
            code="APPROVAL_ARGUMENTS_MISMATCH",
        )

    if require_sha_header and not payload.arguments_sha256:
        raise ConflictError(
            "arguments_sha256 is required to decide this tool approval.",
            code="APPROVAL_ARGUMENTS_MISMATCH",
        )
    provided_sha = payload.arguments_sha256 or approval.arguments_sha256
    if provided_sha != approval.arguments_sha256:
        raise ConflictError(
            "Approval arguments_sha256 does not match the pending tool call.",
            code="APPROVAL_ARGUMENTS_MISMATCH",
        )

    decision_status: Literal["approved", "denied"] = (
        "approved" if payload.decision == "approve" else "denied"
    )
    decided = await store.decide_tool_approval(
        approval_id=approval.id,
        chat_id=chat.id,
        user_subject=user.subject,
        decision_status=decision_status,
        arguments_sha256=provided_sha,
    )
    if decided is None:
        raise ConflictError(
            "Tool approval is no longer pending, has expired, or arguments changed.",
            code="APPROVAL_NOT_PENDING",
        )

    okta_token = await _resolve_okta_token(auth_provider, session)
    orchestrator = _get_orchestrator(request, settings, store, blob_store, vector_store, cipher)
    ctx = TurnContext(
        room=room,
        chat=chat,
        caller=user,
        effective_role=role,
        okta_access_token=okta_token,
        request_id=request_id,
    )
    events = orchestrator.resume_after_approval(ctx, decided, decision=payload.decision)
    return await _build_sse_streaming_response(events)


@router.post(
    "/v1/chats/{chat_id}/approvals/{approval_id}",
    dependencies=[Depends(require_csrf)],
)
async def decide_chat_tool_approval(
    request: Request,
    chat_id: UUID,
    approval_id: UUID,
    payload: ApprovalDecisionRequest,
    user: Annotated[AuthenticatedUser, Depends(get_current_user)],
    session: Annotated[SessionRecord | None, Depends(get_current_session)],
    settings: Annotated[WorkbenchSettings, Depends(get_settings)],
    store: Annotated[Any, Depends(get_store)],
    blob_store: Annotated[BlobStore, Depends(get_blob_store)],
    vector_store: Annotated[RoomVectorStore, Depends(get_vector_store)],
    cipher: Annotated[EnvelopeCipher, Depends(get_cipher)],
    auth_provider: Annotated[AuthProvider, Depends(get_auth_provider)],
    request_id: Annotated[str, Depends(get_request_id)],
) -> StreamingResponse:
    return await _decide_approval_impl(
        request,
        approval_id,
        payload,
        user,
        session,
        settings,
        store,
        blob_store,
        vector_store,
        cipher,
        auth_provider,
        request_id,
        expected_chat_id=chat_id,
        require_sha_header=True,
    )


@router.post(
    "/v1/approvals/{approval_id}/decision",
    dependencies=[Depends(require_csrf)],
)
async def decide_tool_approval(
    request: Request,
    approval_id: UUID,
    payload: ApprovalDecisionRequest,
    user: Annotated[AuthenticatedUser, Depends(get_current_user)],
    session: Annotated[SessionRecord | None, Depends(get_current_session)],
    settings: Annotated[WorkbenchSettings, Depends(get_settings)],
    store: Annotated[Any, Depends(get_store)],
    blob_store: Annotated[BlobStore, Depends(get_blob_store)],
    vector_store: Annotated[RoomVectorStore, Depends(get_vector_store)],
    cipher: Annotated[EnvelopeCipher, Depends(get_cipher)],
    auth_provider: Annotated[AuthProvider, Depends(get_auth_provider)],
    request_id: Annotated[str, Depends(get_request_id)],
) -> StreamingResponse:
    return await _decide_approval_impl(
        request,
        approval_id,
        payload,
        user,
        session,
        settings,
        store,
        blob_store,
        vector_store,
        cipher,
        auth_provider,
        request_id,
        expected_chat_id=None,
        require_sha_header=False,
    )
