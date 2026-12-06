from __future__ import annotations

import asyncio
import base64
import json
import time
from collections.abc import AsyncIterator
from dataclasses import dataclass
from datetime import timedelta
from typing import Any, Literal, Protocol, runtime_checkable
from uuid import UUID, uuid4

import structlog

from workbench.agent.llm_client import (
    LLMClient,
    LLMImagePart,
    LLMMessage,
    LLMToolCall,
    LLMToolDefinition,
    LLMUsage,
)
from workbench.agent.mcp_client import (
    MCPClientManager,
    resolve_caller_mcp_auth,
    should_auto_approve,
)
from workbench.agent.skills import SkillLoader
from workbench.agent.tools import (
    BUILTIN_TOOL_NAMES,
    BuiltinToolExecutor,
    build_builtin_tool_definitions,
)
from workbench.core.config import WorkbenchSettings
from workbench.core.crypto import EnvelopeCipher
from workbench.core.errors import (
    ConflictError,
    ForbiddenError,
    NotFoundError,
    WorkbenchError,
)
from workbench.core.models import (
    AuthenticatedUser,
    CallerMCPAuth,
    ChatMessageRecord,
    ChatRecord,
    Citation,
    MCPServerRecord,
    MCPToolSpec,
    RoomRecord,
    RoomRole,
    SkillRecord,
    SSEEvent,
    ToolApprovalRecord,
    compute_arguments_sha256,
    utcnow,
)
from workbench.core.observability import ACTIVE_SSE_STREAMS
from workbench.core.rbac import can_read_mcp_server, can_read_skill, require_room_access
from workbench.sandbox.protocol import SandboxHandle, SandboxManager
from workbench.storage.blob_store import BlobStore
from workbench.storage.room_vector_store import RoomVectorStore

logger = structlog.get_logger(__name__)

MAX_TOOL_ITERATIONS = 15
MAX_TURN_SECONDS = 300.0
APPROVAL_TTL_MINUTES = 15
SSE_KEEPALIVE_SECONDS = 15.0
MAX_ATTACHED_TEXT_BYTES = 128_000
MAX_ATTACHED_IMAGE_BYTES = 10 * 1024 * 1024


@dataclass(slots=True)
class TurnContext:
    """Per-request execution context passed to AgentOrchestrator (§10.1)."""

    room: RoomRecord
    chat: ChatRecord
    caller: AuthenticatedUser
    effective_role: RoomRole
    okta_access_token: str | None = None
    model_override: str | None = None
    enable_sandbox: bool = True
    request_id: str = ""


@runtime_checkable
class AgentOrchestrator(Protocol):
    """Multi-turn control-plane agent orchestrator contract (§6.1, §10.1)."""

    def run_turn(
        self,
        ctx: TurnContext,
        user_message: str,
        attached_artifact_ids: list[UUID],
    ) -> AsyncIterator[SSEEvent]: ...

    def resume_after_approval(
        self,
        ctx: TurnContext,
        approval: ToolApprovalRecord,
        *,
        decision: Literal["approve", "deny"] = "approve",
    ) -> AsyncIterator[SSEEvent]: ...


@dataclass(slots=True)
class _BoundMCPTool:
    llm_name: str
    server: MCPServerRecord
    spec: MCPToolSpec
    auth: CallerMCPAuth


class _EventSequencer:
    """Monotonic per-turn SSE event ID generator supporting standard + thinking events."""

    def __init__(self) -> None:
        self._seq = 0

    def emit(self, event: str, data: dict[str, Any]) -> SSEEvent:
        self._seq += 1
        if event == "thinking":
            # Construct without failing SSEEvent Literal validation while keeping exact SSE format.
            return SSEEvent.model_construct(id=self._seq, event="thinking", data=data)  # type: ignore[arg-type]
        return SSEEvent(id=self._seq, event=event, data=data)  # type: ignore[arg-type]


def _make_mcp_llm_tool_name(
    server: MCPServerRecord,
    tool_name: str,
    existing_names: set[str],
) -> str:
    """Create an unambiguous LLM function name for an MCP tool."""
    if server.is_builtin_tracehound and tool_name not in existing_names:
        return tool_name
    prefix = (server.slug or server.name).lower()
    safe_prefix = "".join(ch if ch.isalnum() else "_" for ch in prefix).strip("_") or "mcp"
    candidate = f"mcp__{safe_prefix}__{tool_name}"
    if candidate not in existing_names:
        return candidate
    return f"mcp__{server.id.hex[:8]}__{tool_name}"


def _extract_tracehound_citations(
    raw_text: str,
    structured: dict[str, Any] | None,
    *,
    start_index: int,
) -> list[Citation]:
    """Parse Tracehound MCP search/document results into structured citations (§6.3)."""
    payload: Any = structured
    if payload is None and raw_text.strip().startswith(("{", "[")):
        try:
            payload = json.loads(raw_text)
        except json.JSONDecodeError:
            return []

    rows: list[dict[str, Any]] = []
    if isinstance(payload, dict):
        for key in ("results", "citations", "documents", "hits"):
            val = payload.get(key)
            if isinstance(val, list):
                rows = [r for r in val if isinstance(r, dict)]
                break
        if not rows and "parent_doc_id" in payload:
            rows = [payload]
    elif isinstance(payload, list):
        rows = [r for r in payload if isinstance(r, dict)]

    citations: list[Citation] = []
    idx = start_index
    for row in rows[:10]:
        title = str(row.get("title") or row.get("parent_doc_id") or "")
        parent_doc_id = row.get("parent_doc_id")
        if not title and not parent_doc_id:
            continue
        snippet = str(row.get("snippet") or row.get("text") or "")
        if not snippet and isinstance(row.get("snippets"), list) and row["snippets"]:
            first = row["snippets"][0]
            if isinstance(first, dict):
                snippet = str(first.get("text") or "")
        citations.append(
            Citation(
                index=idx,
                source="tracehound",
                title=title or str(parent_doc_id),
                parent_doc_id=str(parent_doc_id) if parent_doc_id else None,
                url=str(row["url"]) if row.get("url") else None,
                snippet=snippet[:500],
            )
        )
        idx += 1
    return citations


def _format_tool_summary(text: str, *, max_len: int = 300) -> str:
    single = " ".join(text.splitlines()).strip()
    if len(single) <= max_len:
        return single
    return single[: max_len - 1] + "…"


async def stream_with_keepalive(
    events: AsyncIterator[SSEEvent],
    *,
    interval_seconds: float = SSE_KEEPALIVE_SECONDS,
) -> AsyncIterator[str]:
    """Wrap SSEEvent stream with 15s `: keepalive` heartbeats without cancelling tasks."""
    ACTIVE_SSE_STREAMS.inc()
    iterator = events.__aiter__()

    async def _next_event() -> SSEEvent:
        return await iterator.__anext__()

    pending: asyncio.Task[SSEEvent] | None = None
    try:
        while True:
            if pending is None:
                pending = asyncio.create_task(_next_event())
            done, _ = await asyncio.wait({pending}, timeout=interval_seconds)
            if not done:
                yield ": keepalive\n\n"
                continue
            try:
                event = pending.result()
            except StopAsyncIteration:
                pending = None
                break
            pending = None
            yield event.format_sse()
    finally:
        if pending is not None and not pending.done():
            pending.cancel()
            try:
                await pending
            except (asyncio.CancelledError, StopAsyncIteration):
                pass
        ACTIVE_SSE_STREAMS.dec()


class DefaultAgentOrchestrator:
    """Control-plane multi-turn Agent Orchestrator with DB-backed HITL approvals (§6.1–6.5)."""

    def __init__(
        self,
        *,
        settings: WorkbenchSettings,
        store: Any,
        blob_store: BlobStore,
        vector_store: RoomVectorStore,
        cipher: EnvelopeCipher,
        llm_client: LLMClient,
        skill_loader: SkillLoader,
        mcp_client: MCPClientManager,
        sandbox_manager: SandboxManager | None = None,
        max_tool_iterations: int = MAX_TOOL_ITERATIONS,
        max_turn_seconds: float = MAX_TURN_SECONDS,
        approval_ttl_minutes: int = APPROVAL_TTL_MINUTES,
    ) -> None:
        self._settings = settings
        self._store = store
        self._blob_store = blob_store
        self._vector_store = vector_store
        self._cipher = cipher
        self._llm = llm_client
        self._skill_loader = skill_loader
        self._mcp = mcp_client
        self._sandbox_manager = sandbox_manager
        self._max_tool_iterations = max_tool_iterations
        self._max_turn_seconds = max_turn_seconds
        self._approval_ttl_minutes = approval_ttl_minutes
        self._builtin_tools = BuiltinToolExecutor(
            settings=settings,
            store=store,
            blob_store=blob_store,
            vector_store=vector_store,
            skill_loader=skill_loader,
            sandbox_manager=sandbox_manager,
        )

    async def _load_authorized_skills(
        self, ctx: TurnContext
    ) -> tuple[list[SkillRecord], dict[str, SkillRecord]]:
        """Re-verify caller read access on every enabled room skill (§4.6 #6)."""
        enabled = await self._store.list_room_skills(ctx.room.id)
        authorized: list[SkillRecord] = []
        by_slug: dict[str, SkillRecord] = {}
        for skill in enabled:
            skill_groups = await self._store.list_skill_group_grants(skill.id)
            if can_read_skill(
                skill,
                user_subject=ctx.caller.subject,
                user_groups=ctx.caller.groups,
                skill_groups=skill_groups,
            ):
                authorized.append(skill)
                by_slug[skill.slug] = skill
        return authorized, by_slug

    async def _load_authorized_mcp_tools(
        self, ctx: TurnContext
    ) -> tuple[list[LLMToolDefinition], dict[str, _BoundMCPTool], list[str]]:
        """Re-verify caller MCP access & resolve per-user credentials (§4.6 #6, §6.5)."""
        enabled_servers = await self._store.list_room_mcp_servers(ctx.room.id)
        tool_defs: list[LLMToolDefinition] = []
        bound_tools: dict[str, _BoundMCPTool] = {}
        warnings: list[str] = []
        used_names: set[str] = set(BUILTIN_TOOL_NAMES)

        for server in enabled_servers:
            if not can_read_mcp_server(server, user_subject=ctx.caller.subject):
                continue

            auth, warning = await resolve_caller_mcp_auth(
                server,
                user_subject=ctx.caller.subject,
                store=self._store,
                cipher=self._cipher,
                okta_access_token=ctx.okta_access_token,
                tracehound_api_key=self._settings.tracehound.api_key or None,
            )
            if warning:
                warnings.append(warning)
            if auth is None:
                # Never fall back to another user's credential — omit server's tools cleanly.
                continue

            try:
                specs = await self._mcp.list_tools(server, auth)
            except Exception as exc:
                warnings.append(f"MCP server '{server.name}' unavailable: {exc}")
                logger.warning(
                    "mcp_server_list_tools_skipped",
                    server_id=str(server.id),
                    server_name=server.name,
                    error=str(exc),
                )
                continue

            for spec in specs:
                llm_name = _make_mcp_llm_tool_name(server, spec.name, used_names)
                used_names.add(llm_name)
                bound_tools[llm_name] = _BoundMCPTool(
                    llm_name=llm_name,
                    server=server,
                    spec=spec,
                    auth=auth,
                )
                tool_defs.append(
                    LLMToolDefinition(
                        name=llm_name,
                        description=f"[{server.name}] {spec.description}".strip(),
                        parameters=spec.input_schema
                        or {"type": "object", "properties": {}},
                    )
                )
        return tool_defs, bound_tools, warnings

    async def _build_system_prompt(
        self,
        ctx: TurnContext,
        authorized_skills: list[SkillRecord],
    ) -> str:
        sections: list[str] = [
            "You are the Tracehound Workbench AI assistant operating inside a secure "
            "enterprise workspace.",
            "Ground answers in Tracehound enterprise knowledge and room artifacts. "
            "Cite sources inline using [1], [2], etc.",
            "Never fabricate citations or claim to have executed tools that were denied or failed.",
        ]
        if ctx.room.system_instructions.strip():
            sections.append(f"Room Instructions:\n{ctx.room.system_instructions.strip()}")

        pins = await self._store.list_room_pins(ctx.room.id)
        if pins:
            pin_lines = ["Pinned Tracehound Documents in this Room:"]
            for pin in pins[:20]:
                note = f" — {pin.note}" if pin.note else ""
                pin_lines.append(
                    f"- {pin.title} (parent_doc_id={pin.parent_doc_id}, "
                    f"source={pin.source_type}){note}"
                )
            sections.append("\n".join(pin_lines))

        catalog = self._skill_loader.render_prompt_catalog(authorized_skills)
        if catalog:
            sections.append(catalog)

        return "\n\n".join(sections)

    async def _load_attached_artifacts(
        self,
        ctx: TurnContext,
        attached_artifact_ids: list[UUID],
    ) -> tuple[str, list[LLMImagePart]]:
        """Load attached room artifacts (text context or vision image parts)."""
        if not attached_artifact_ids:
            return "", []

        text_notes: list[str] = []
        images: list[LLMImagePart] = []

        for aid in attached_artifact_ids:
            art = await self._store.get_artifact(aid)
            if art is None or art.room_id != ctx.room.id or art.deleted_at is not None:
                raise NotFoundError(f"Attached artifact '{aid}' not found in this room.")
            ver = await self._store.get_artifact_version(art.id, art.current_version)
            if ver is None or not ver.storage_key:
                continue

            if art.kind == "image":
                if self._llm.supports_vision:
                    raw = await self._blob_store.get_bytes(
                        ver.storage_key, max_bytes=MAX_ATTACHED_IMAGE_BYTES
                    )
                    images.append(
                        LLMImagePart(
                            mime_type=art.mime_type,
                            data_b64=base64.b64encode(raw).decode("ascii"),
                            alt_text=art.name,
                        )
                    )
                else:
                    text_notes.append(
                        f"[Attached image '{art.name}' ({art.mime_type}); "
                        "vision disabled on active model]"
                    )
            elif art.kind in ("text", "markdown", "code", "json", "csv", "log", "html", "svg"):
                raw = await self._blob_store.get_bytes(
                    ver.storage_key, max_bytes=MAX_ATTACHED_TEXT_BYTES
                )
                snippet = raw.decode("utf-8", errors="replace")
                text_notes.append(
                    f'<attached_artifact id="{art.id}" name="{art.name}" '
                    f'kind="{art.kind}" version="{art.current_version}">\n'
                    f"{snippet}\n</attached_artifact>"
                )
            else:
                text_notes.append(
                    f"[Attached {art.kind} artifact '{art.name}' "
                    f"(id={art.id}, v{art.current_version}). "
                    "Use `search_room_artifacts` to inspect its contents.]"
                )

        return "\n\n".join(text_notes), images

    def _history_to_llm_messages(
        self,
        system_prompt: str,
        history: list[ChatMessageRecord],
        *,
        latest_user_images: list[LLMImagePart] | None = None,
    ) -> list[LLMMessage]:
        messages: list[LLMMessage] = [LLMMessage(role="system", content=system_prompt)]
        last_user_idx = -1
        for idx, rec in enumerate(history):
            if rec.role == "user":
                last_user_idx = idx

        for idx, rec in enumerate(history):
            if rec.role == "user":
                imgs = latest_user_images if idx == last_user_idx and latest_user_images else []
                messages.append(LLMMessage(role="user", content=rec.content, images=imgs))
            elif rec.role == "assistant":
                tcs = [
                    LLMToolCall(
                        id=str(tc.get("tool_call_id") or tc.get("id") or ""),
                        name=str(tc.get("llm_tool_name") or tc.get("tool_name") or ""),
                        arguments=dict(tc.get("arguments") or {}),
                    )
                    for tc in rec.tool_calls
                    if isinstance(tc, dict) and (tc.get("llm_tool_name") or tc.get("tool_name"))
                ]
                messages.append(
                    LLMMessage(role="assistant", content=rec.content, tool_calls=tcs)
                )
            elif rec.role == "tool":
                tc_id: str | None = None
                tc_name: str | None = None
                if rec.tool_calls and isinstance(rec.tool_calls[0], dict):
                    tc_id = str(rec.tool_calls[0].get("tool_call_id") or "")
                    tc_name = str(rec.tool_calls[0].get("tool_name") or "")
                messages.append(
                    LLMMessage(
                        role="tool",
                        content=rec.content,
                        tool_call_id=tc_id,
                        name=tc_name,
                    )
                )
        return messages

    async def run_turn(
        self,
        ctx: TurnContext,
        user_message: str,
        attached_artifact_ids: list[UUID],
    ) -> AsyncIterator[SSEEvent]:
        """Run a multi-turn agent loop, yielding §6.3 SSE events."""
        require_room_access(ctx.effective_role, "editor", resource_label="Chat")

        turn_id = uuid4()
        acquired = await self._store.acquire_chat_turn(ctx.chat.id, turn_id)
        if not acquired:
            raise ConflictError(
                "Another turn is currently in progress for this chat.",
                code="TURN_IN_PROGRESS",
            )

        seq = _EventSequencer()
        sandbox_handle_box: list[SandboxHandle | None] = [None]
        assistant_msg: ChatMessageRecord | None = None

        try:
            attached_text, attached_images = await self._load_attached_artifacts(
                ctx, attached_artifact_ids
            )
            full_user_content = (
                f"{user_message}\n\n{attached_text}".strip() if attached_text else user_message
            )

            # Persist user message and initial streaming assistant message (short DB tx).
            await self._store.append_chat_message(
                chat_id=ctx.chat.id,
                role="user",
                content=full_user_content,
                created_by=ctx.caller.subject,
                status="completed",
                attached_artifact_ids=[str(aid) for aid in attached_artifact_ids],
            )
            assistant_msg = await self._store.append_chat_message(
                chat_id=ctx.chat.id,
                role="assistant",
                content="",
                created_by=ctx.caller.subject,
                status="streaming",
                model=ctx.model_override or self._llm.model_name,
            )

            authorized_skills, skills_by_slug = await self._load_authorized_skills(ctx)
            mcp_tool_defs, bound_mcp_tools, warnings = await self._load_authorized_mcp_tools(
                ctx
            )
            sandbox_enabled = bool(
                ctx.enable_sandbox
                and self._settings.sandbox.enabled
                and self._sandbox_manager is not None
            )
            all_tools = (
                build_builtin_tool_definitions(sandbox_enabled=sandbox_enabled) + mcp_tool_defs
            )
            system_prompt = await self._build_system_prompt(ctx, authorized_skills)

            history = await self._store.list_chat_messages(ctx.chat.id, limit=200)
            # Exclude the brand-new empty streaming assistant placeholder from LLM input.
            llm_history = [m for m in history if m.id != assistant_msg.id]
            messages = self._history_to_llm_messages(
                system_prompt, llm_history, latest_user_images=attached_images
            )

            turn_started_data: dict[str, Any] = {
                "turn_id": str(turn_id),
                "message_id": str(assistant_msg.id),
                "chat_id": str(ctx.chat.id),
            }
            if warnings:
                turn_started_data["warnings"] = warnings
            yield seq.emit("turn_started", turn_started_data)

            async for event in self._drive_agent_loop(
                ctx=ctx,
                turn_id=turn_id,
                assistant_msg=assistant_msg,
                messages=messages,
                all_tools=all_tools,
                skills_by_slug=skills_by_slug,
                bound_mcp_tools=bound_mcp_tools,
                sandbox_enabled=sandbox_enabled,
                seq=seq,
                initial_content="",
                initial_tool_calls=[],
                initial_citations=[],
                initial_produced_ids=[],
                sandbox_handle_box=sandbox_handle_box,
            ):
                yield event
        except WorkbenchError as exc:
            if assistant_msg is not None:
                await self._store.update_chat_message(assistant_msg.id, status="failed")
            yield seq.emit(
                "error",
                {"code": exc.code, "message": exc.message, "retryable": exc.status_code >= 500},
            )
        except Exception as exc:
            logger.exception("agent_turn_unhandled_error", chat_id=str(ctx.chat.id))
            if assistant_msg is not None:
                await self._store.update_chat_message(assistant_msg.id, status="failed")
            yield seq.emit(
                "error",
                {"code": "TURN_FAILED", "message": str(exc), "retryable": True},
            )
        finally:
            if self._sandbox_manager is not None and sandbox_handle_box[0] is not None:
                handle_to_release = sandbox_handle_box[0]
                sandbox_handle_box[0] = None
                try:
                    await self._sandbox_manager.release(handle_to_release)
                except Exception as exc:
                    logger.warning(
                        "sandbox_release_failed",
                        sandbox_id=str(handle_to_release.sandbox_id),
                        error=str(exc),
                    )
            await self._store.release_chat_turn(ctx.chat.id, turn_id)

    async def resume_after_approval(
        self,
        ctx: TurnContext,
        approval: ToolApprovalRecord,
        *,
        decision: Literal["approve", "deny"] = "approve",
    ) -> AsyncIterator[SSEEvent]:
        """Multi-replica-safe resume after a caller approves or denies a pending MCP tool (§6.2)."""
        require_room_access(ctx.effective_role, "editor", resource_label="Chat")

        if approval.user_subject != ctx.caller.subject:
            raise ForbiddenError(
                "Only the user who triggered this tool approval may decide it.",
                code="APPROVAL_OWNER_MISMATCH",
            )
        if approval.chat_id != ctx.chat.id or approval.room_id != ctx.room.id:
            raise NotFoundError("Tool approval not found for this chat.")

        expected_sha = compute_arguments_sha256(approval.arguments_json)
        if expected_sha != approval.arguments_sha256:
            raise ConflictError(
                "Approval arguments hash verification failed.",
                code="APPROVAL_ARGUMENTS_MISMATCH",
            )

        turn_id = uuid4()
        acquired = await self._store.acquire_chat_turn(ctx.chat.id, turn_id)
        if not acquired:
            raise ConflictError(
                "Another turn is currently in progress for this chat.",
                code="TURN_IN_PROGRESS",
            )

        seq = _EventSequencer()
        sandbox_handle_box: list[SandboxHandle | None] = [None]
        assistant_msg: ChatMessageRecord | None = None

        try:
            history = await self._store.list_chat_messages(ctx.chat.id, limit=200)
            assistant_msg = next(
                (m for m in history if m.id == approval.message_id), None
            )
            if assistant_msg is None:
                assistant_msg = await self._store.append_chat_message(
                    chat_id=ctx.chat.id,
                    role="assistant",
                    content="",
                    created_by=ctx.caller.subject,
                    status="streaming",
                    model=ctx.model_override or self._llm.model_name,
                )
            else:
                await self._store.update_chat_message(assistant_msg.id, status="streaming")

            authorized_skills, skills_by_slug = await self._load_authorized_skills(ctx)
            mcp_tool_defs, bound_mcp_tools, warnings = await self._load_authorized_mcp_tools(
                ctx
            )
            sandbox_enabled = bool(
                ctx.enable_sandbox
                and self._settings.sandbox.enabled
                and self._sandbox_manager is not None
            )
            all_tools = (
                build_builtin_tool_definitions(sandbox_enabled=sandbox_enabled) + mcp_tool_defs
            )
            system_prompt = await self._build_system_prompt(ctx, authorized_skills)

            turn_started_data: dict[str, Any] = {
                "turn_id": str(turn_id),
                "message_id": str(assistant_msg.id),
                "chat_id": str(ctx.chat.id),
            }
            if warnings:
                turn_started_data["warnings"] = warnings
            yield seq.emit("turn_started", turn_started_data)

            tracked_tool_calls = list(assistant_msg.tool_calls)
            tracked_citations = list(assistant_msg.citations)
            tracked_produced_ids = list(assistant_msg.produced_artifact_ids)

            if decision == "approve":
                server = await self._store.get_mcp_server(approval.mcp_server_id)
                if server is None or not can_read_mcp_server(
                    server, user_subject=ctx.caller.subject
                ):
                    raise NotFoundError("Approved MCP server is no longer accessible.")
                caller_auth, auth_warn = await resolve_caller_mcp_auth(
                    server,
                    user_subject=ctx.caller.subject,
                    store=self._store,
                    cipher=self._cipher,
                    okta_access_token=ctx.okta_access_token,
                    tracehound_api_key=self._settings.tracehound.api_key or None,
                )
                if caller_auth is None:
                    raise ForbiddenError(
                        auth_warn or "Missing credentials for approved MCP server.",
                        code="MCP_AUTH_MISSING",
                    )

                try:
                    mcp_res = await self._mcp.call_tool(
                        server,
                        caller_auth,
                        approval.tool_name,
                        approval.arguments_json,
                    )
                    await self._store.mark_tool_approval_executed(approval.id)
                    result_status = "error" if mcp_res.is_error else "ok"
                    result_text = mcp_res.content_text
                    result_truncated = mcp_res.truncated

                    if server.is_builtin_tracehound and not mcp_res.is_error:
                        new_cites = _extract_tracehound_citations(
                            mcp_res.content_text,
                            mcp_res.structured_content,
                            start_index=len(tracked_citations) + 1,
                        )
                        for cite in new_cites:
                            cite_dict = cite.model_dump(mode="json")
                            tracked_citations.append(cite_dict)
                            yield seq.emit("citation", cite_dict)
                except Exception as exc:
                    result_status = "error"
                    result_text = f"MCP tool execution error: {exc}"
                    result_truncated = False
            else:
                result_status = "denied"
                result_text = (
                    f"User denied execution of MCP tool '{approval.tool_name}'. "
                    "Do not retry this action without asking the user."
                )
                result_truncated = False

            for tc_rec in tracked_tool_calls:
                if tc_rec.get("tool_call_id") == approval.tool_call_id:
                    tc_rec["status"] = result_status
                    tc_rec["summary"] = _format_tool_summary(result_text)
                    tc_rec["truncated"] = result_truncated

            await self._store.append_chat_message(
                chat_id=ctx.chat.id,
                role="tool",
                content=result_text,
                created_by=ctx.caller.subject,
                status="completed",
                tool_calls=[
                    {
                        "tool_call_id": approval.tool_call_id,
                        "tool_name": approval.tool_name,
                        "status": result_status,
                    }
                ],
            )
            await self._store.update_chat_message(
                assistant_msg.id,
                tool_calls=tracked_tool_calls,
                citations=tracked_citations,
                produced_artifact_ids=tracked_produced_ids,
            )

            yield seq.emit(
                "tool_result",
                {
                    "tool_call_id": approval.tool_call_id,
                    "status": result_status,
                    "summary": _format_tool_summary(result_text),
                    "truncated": result_truncated,
                },
            )

            updated_history = await self._store.list_chat_messages(ctx.chat.id, limit=200)
            messages = self._history_to_llm_messages(system_prompt, updated_history)

            async for event in self._drive_agent_loop(
                ctx=ctx,
                turn_id=turn_id,
                assistant_msg=assistant_msg,
                messages=messages,
                all_tools=all_tools,
                skills_by_slug=skills_by_slug,
                bound_mcp_tools=bound_mcp_tools,
                sandbox_enabled=sandbox_enabled,
                seq=seq,
                initial_content=assistant_msg.content,
                initial_tool_calls=tracked_tool_calls,
                initial_citations=tracked_citations,
                initial_produced_ids=tracked_produced_ids,
                sandbox_handle_box=sandbox_handle_box,
            ):
                yield event
        except WorkbenchError as exc:
            if assistant_msg is not None:
                await self._store.update_chat_message(assistant_msg.id, status="failed")
            yield seq.emit(
                "error",
                {"code": exc.code, "message": exc.message, "retryable": exc.status_code >= 500},
            )
        except Exception as exc:
            logger.exception("agent_resume_unhandled_error", chat_id=str(ctx.chat.id))
            if assistant_msg is not None:
                await self._store.update_chat_message(assistant_msg.id, status="failed")
            yield seq.emit(
                "error",
                {"code": "TURN_RESUME_FAILED", "message": str(exc), "retryable": True},
            )
        finally:
            if self._sandbox_manager is not None and sandbox_handle_box[0] is not None:
                handle_to_release = sandbox_handle_box[0]
                sandbox_handle_box[0] = None
                try:
                    await self._sandbox_manager.release(handle_to_release)
                except Exception as exc:
                    logger.warning(
                        "sandbox_release_failed",
                        sandbox_id=str(handle_to_release.sandbox_id),
                        error=str(exc),
                    )
            await self._store.release_chat_turn(ctx.chat.id, turn_id)

    async def _drive_agent_loop(
        self,
        *,
        ctx: TurnContext,
        turn_id: UUID,
        assistant_msg: ChatMessageRecord,
        messages: list[LLMMessage],
        all_tools: list[LLMToolDefinition],
        skills_by_slug: dict[str, SkillRecord],
        bound_mcp_tools: dict[str, _BoundMCPTool],
        sandbox_enabled: bool,
        seq: _EventSequencer,
        initial_content: str,
        initial_tool_calls: list[dict[str, Any]],
        initial_citations: list[dict[str, Any]],
        initial_produced_ids: list[str],
        sandbox_handle_box: list[SandboxHandle | None],
    ) -> AsyncIterator[SSEEvent]:
        start_time = time.monotonic()
        total_usage = LLMUsage()
        accumulated_content = initial_content
        tracked_tool_calls = list(initial_tool_calls)
        tracked_citations = list(initial_citations)
        tracked_produced_ids = list(initial_produced_ids)

        for _iteration in range(self._max_tool_iterations):
            if await self._store.is_chat_cancel_requested(ctx.chat.id):
                await self._store.update_chat_message(
                    assistant_msg.id,
                    content=accumulated_content,
                    status="cancelled",
                    tool_calls=tracked_tool_calls,
                    citations=tracked_citations,
                    produced_artifact_ids=tracked_produced_ids,
                )
                yield seq.emit(
                    "turn_completed",
                    {
                        "turn_id": str(turn_id),
                        "message_id": str(assistant_msg.id),
                        "status": "cancelled",
                        "usage": total_usage.model_dump(),
                    },
                )
                return

            if time.monotonic() - start_time > self._max_turn_seconds:
                await self._store.update_chat_message(
                    assistant_msg.id,
                    content=accumulated_content,
                    status="failed",
                    tool_calls=tracked_tool_calls,
                    citations=tracked_citations,
                    produced_artifact_ids=tracked_produced_ids,
                )
                yield seq.emit(
                    "error",
                    {
                        "code": "TURN_TIMEOUT",
                        "message": (
                            f"Agent turn exceeded maximum duration "
                            f"({int(self._max_turn_seconds)}s)."
                        ),
                        "retryable": False,
                    },
                )
                return

            iter_text_parts: list[str] = []
            iter_tool_calls: list[LLMToolCall] = []
            cancelled_mid_stream = False

            async for chunk in self._llm.stream_chat(
                messages,
                tools=all_tools or None,
                model_override=ctx.model_override,
            ):
                if await self._store.is_chat_cancel_requested(ctx.chat.id):
                    cancelled_mid_stream = True
                    break
                if chunk.type == "thinking_delta" and chunk.delta:
                    yield seq.emit("thinking", {"delta": chunk.delta})
                elif chunk.type == "text_delta" and chunk.delta:
                    iter_text_parts.append(chunk.delta)
                    accumulated_content += chunk.delta
                    yield seq.emit("text_delta", {"delta": chunk.delta})
                elif chunk.type == "tool_call" and chunk.tool_call is not None:
                    iter_tool_calls.append(chunk.tool_call)
                elif chunk.type == "usage" and chunk.usage is not None:
                    total_usage.prompt_tokens += chunk.usage.prompt_tokens
                    total_usage.completion_tokens += chunk.usage.completion_tokens

            if cancelled_mid_stream:
                await self._store.update_chat_message(
                    assistant_msg.id,
                    content=accumulated_content,
                    status="cancelled",
                    tool_calls=tracked_tool_calls,
                    citations=tracked_citations,
                    produced_artifact_ids=tracked_produced_ids,
                )
                yield seq.emit(
                    "turn_completed",
                    {
                        "turn_id": str(turn_id),
                        "message_id": str(assistant_msg.id),
                        "status": "cancelled",
                        "usage": total_usage.model_dump(),
                    },
                )
                return

            iter_text = "".join(iter_text_parts)

            if not iter_tool_calls:
                await self._store.update_chat_message(
                    assistant_msg.id,
                    content=accumulated_content,
                    status="completed",
                    tool_calls=tracked_tool_calls,
                    citations=tracked_citations,
                    produced_artifact_ids=tracked_produced_ids,
                )
                yield seq.emit(
                    "turn_completed",
                    {
                        "turn_id": str(turn_id),
                        "message_id": str(assistant_msg.id),
                        "status": "completed",
                        "usage": total_usage.model_dump(),
                    },
                )
                return

            # Append assistant turn with tool calls into working LLM conversation.
            messages.append(
                LLMMessage(role="assistant", content=iter_text, tool_calls=iter_tool_calls)
            )

            # Execute each tool call; pause cleanly if an MCP tool requires HITL approval.
            for tc in iter_tool_calls:
                if await self._store.is_chat_cancel_requested(ctx.chat.id):
                    await self._store.update_chat_message(
                        assistant_msg.id,
                        content=accumulated_content,
                        status="cancelled",
                        tool_calls=tracked_tool_calls,
                        citations=tracked_citations,
                        produced_artifact_ids=tracked_produced_ids,
                    )
                    yield seq.emit(
                        "turn_completed",
                        {
                            "turn_id": str(turn_id),
                            "message_id": str(assistant_msg.id),
                            "status": "cancelled",
                            "usage": total_usage.model_dump(),
                        },
                    )
                    return

                if tc.name in BUILTIN_TOOL_NAMES:
                    source = "sandbox" if tc.name in ("sandbox_exec", "exec_shell") else "builtin"
                    tc_record: dict[str, Any] = {
                        "tool_call_id": tc.id,
                        "source": source,
                        "tool_name": tc.name,
                        "llm_tool_name": tc.name,
                        "arguments": tc.arguments,
                        "status": "running",
                    }
                    tracked_tool_calls.append(tc_record)
                    yield seq.emit(
                        "tool_call",
                        {
                            "tool_call_id": tc.id,
                            "source": source,
                            "tool_name": tc.name,
                            "arguments": tc.arguments,
                        },
                    )

                    pending_sandbox_events: list[SSEEvent] = []

                    async def _on_sandbox_out(
                        stream_name: str,
                        chunk_text: str,
                        *,
                        _tc_id: str = tc.id,
                        _buf: list[SSEEvent] = pending_sandbox_events,
                    ) -> None:
                        _buf.append(
                            seq.emit(
                                "sandbox_output",
                                {
                                    "tool_call_id": _tc_id,
                                    "stream": stream_name,
                                    "chunk": chunk_text,
                                },
                            )
                        )

                    try:
                        res = await self._builtin_tools.execute(
                            tc.name,
                            tc.arguments,
                            room=ctx.room,
                            chat_id=ctx.chat.id,
                            caller=ctx.caller,
                            effective_role=ctx.effective_role,
                            authorized_skills=skills_by_slug,
                            sandbox_enabled=sandbox_enabled,
                            sandbox_handle=sandbox_handle_box[0],
                            on_sandbox_output=_on_sandbox_out,
                        )
                        if res.sandbox_handle is not None:
                            sandbox_handle_box[0] = res.sandbox_handle

                        for sb_ev in pending_sandbox_events:
                            yield sb_ev

                        for cite in res.citations:
                            cite.index = len(tracked_citations) + 1
                            cite_dict = cite.model_dump(mode="json")
                            tracked_citations.append(cite_dict)
                            yield seq.emit("citation", cite_dict)

                        for art_ev in res.artifact_events:
                            aid_str = str(art_ev.artifact_id)
                            if aid_str not in tracked_produced_ids:
                                tracked_produced_ids.append(aid_str)
                            yield seq.emit(
                                art_ev.event_type,
                                {
                                    "artifact_id": aid_str,
                                    "name": art_ev.name,
                                    "kind": art_ev.kind,
                                    "version": art_ev.version,
                                },
                            )

                        tool_status = "error" if res.is_error else "ok"
                        tool_text = res.content
                        tool_truncated = res.truncated
                    except Exception as exc:
                        for sb_ev in pending_sandbox_events:
                            yield sb_ev
                        tool_status = "error"
                        tool_text = f"Tool '{tc.name}' error: {exc}"
                        tool_truncated = False

                    tc_record["status"] = tool_status
                    tc_record["summary"] = _format_tool_summary(tool_text)
                    tc_record["truncated"] = tool_truncated

                    await self._store.append_chat_message(
                        chat_id=ctx.chat.id,
                        role="tool",
                        content=tool_text,
                        created_by=ctx.caller.subject,
                        status="completed",
                        tool_calls=[
                            {
                                "tool_call_id": tc.id,
                                "tool_name": tc.name,
                                "status": tool_status,
                            }
                        ],
                    )
                    yield seq.emit(
                        "tool_result",
                        {
                            "tool_call_id": tc.id,
                            "status": tool_status,
                            "summary": _format_tool_summary(tool_text),
                            "truncated": tool_truncated,
                        },
                    )
                    messages.append(
                        LLMMessage(
                            role="tool",
                            content=tool_text,
                            tool_call_id=tc.id,
                            name=tc.name,
                        )
                    )
                    continue

                bound = bound_mcp_tools.get(tc.name)
                if bound is None:
                    err_text = f"Unknown or unauthorized tool '{tc.name}'."
                    yield seq.emit(
                        "tool_result",
                        {
                            "tool_call_id": tc.id,
                            "status": "error",
                            "summary": err_text,
                            "truncated": False,
                        },
                    )
                    messages.append(
                        LLMMessage(
                            role="tool",
                            content=err_text,
                            tool_call_id=tc.id,
                            name=tc.name,
                        )
                    )
                    continue

                mcp_tc_record: dict[str, Any] = {
                    "tool_call_id": tc.id,
                    "source": "mcp",
                    "server_name": bound.server.name,
                    "tool_name": bound.spec.name,
                    "llm_tool_name": tc.name,
                    "arguments": tc.arguments,
                    "status": "running",
                }
                tracked_tool_calls.append(mcp_tc_record)
                yield seq.emit(
                    "tool_call",
                    {
                        "tool_call_id": tc.id,
                        "source": "mcp",
                        "server_name": bound.server.name,
                        "tool_name": bound.spec.name,
                        "arguments": tc.arguments,
                    },
                )

                # Evaluate HITL approval policy (§3.3, §6.2).
                if not should_auto_approve(bound.server, bound.spec):
                    args_sha = compute_arguments_sha256(tc.arguments)
                    expires_at = utcnow() + timedelta(minutes=self._approval_ttl_minutes)
                    approval = ToolApprovalRecord(
                        chat_id=ctx.chat.id,
                        message_id=assistant_msg.id,
                        room_id=ctx.room.id,
                        user_subject=ctx.caller.subject,
                        tool_call_id=tc.id,
                        mcp_server_id=bound.server.id,
                        tool_name=bound.spec.name,
                        arguments_json=tc.arguments,
                        arguments_sha256=args_sha,
                        status="pending",
                        expires_at=expires_at,
                    )
                    await self._store.create_tool_approval(approval)
                    mcp_tc_record["status"] = "awaiting_approval"
                    await self._store.update_chat_message(
                        assistant_msg.id,
                        content=accumulated_content,
                        status="awaiting_approval",
                        tool_calls=tracked_tool_calls,
                        citations=tracked_citations,
                        produced_artifact_ids=tracked_produced_ids,
                    )
                    yield seq.emit(
                        "approval_required",
                        {
                            "approval_id": str(approval.id),
                            "tool_call_id": tc.id,
                            "mcp_server_id": str(bound.server.id),
                            "server_name": bound.server.name,
                            "tool_name": bound.spec.name,
                            "arguments": tc.arguments,
                            "arguments_sha256": args_sha,
                            "expires_at": expires_at.isoformat(),
                        },
                    )
                    yield seq.emit(
                        "turn_completed",
                        {
                            "turn_id": str(turn_id),
                            "message_id": str(assistant_msg.id),
                            "status": "awaiting_approval",
                            "usage": total_usage.model_dump(),
                        },
                    )
                    # Cleanly close SSE stream; any replica can handle resume_after_approval.
                    return

                # Auto-approved org-catalog MCP tool (e.g., Tracehound read-only tools).
                try:
                    mcp_res = await self._mcp.call_tool(
                        bound.server,
                        bound.auth,
                        bound.spec.name,
                        tc.arguments,
                    )
                    mcp_status = "error" if mcp_res.is_error else "ok"
                    mcp_text = mcp_res.content_text
                    mcp_truncated = mcp_res.truncated

                    if bound.server.is_builtin_tracehound and not mcp_res.is_error:
                        new_cites = _extract_tracehound_citations(
                            mcp_res.content_text,
                            mcp_res.structured_content,
                            start_index=len(tracked_citations) + 1,
                        )
                        for cite in new_cites:
                            cite_dict = cite.model_dump(mode="json")
                            tracked_citations.append(cite_dict)
                            yield seq.emit("citation", cite_dict)
                except Exception as exc:
                    mcp_status = "error"
                    mcp_text = f"MCP tool '{bound.spec.name}' failed: {exc}"
                    mcp_truncated = False

                mcp_tc_record["status"] = mcp_status
                mcp_tc_record["summary"] = _format_tool_summary(mcp_text)
                mcp_tc_record["truncated"] = mcp_truncated

                await self._store.append_chat_message(
                    chat_id=ctx.chat.id,
                    role="tool",
                    content=mcp_text,
                    created_by=ctx.caller.subject,
                    status="completed",
                    tool_calls=[
                        {
                            "tool_call_id": tc.id,
                            "tool_name": bound.spec.name,
                            "status": mcp_status,
                        }
                    ],
                )
                yield seq.emit(
                    "tool_result",
                    {
                        "tool_call_id": tc.id,
                        "status": mcp_status,
                        "summary": _format_tool_summary(mcp_text),
                        "truncated": mcp_truncated,
                    },
                )
                messages.append(
                    LLMMessage(
                        role="tool",
                        content=mcp_text,
                        tool_call_id=tc.id,
                        name=tc.name,
                    )
                )

            # Checkpoint assistant state between iterations (zero DB tx across I/O).
            await self._store.update_chat_message(
                assistant_msg.id,
                content=accumulated_content,
                tool_calls=tracked_tool_calls,
                citations=tracked_citations,
                produced_artifact_ids=tracked_produced_ids,
            )

        # Max tool iterations reached.
        await self._store.update_chat_message(
            assistant_msg.id,
            content=accumulated_content,
            status="completed",
            tool_calls=tracked_tool_calls,
            citations=tracked_citations,
            produced_artifact_ids=tracked_produced_ids,
        )
        yield seq.emit(
            "turn_completed",
            {
                "turn_id": str(turn_id),
                "message_id": str(assistant_msg.id),
                "status": "completed",
                "usage": total_usage.model_dump(),
            },
        )
