from __future__ import annotations

import hashlib
import json
import re
from collections.abc import AsyncIterator, Awaitable, Callable
from dataclasses import dataclass, field
from pathlib import PurePosixPath
from typing import Any
from uuid import UUID

import structlog

from workbench.agent.llm_client import LLMToolDefinition
from workbench.agent.skills import SkillLoader
from workbench.core.config import WorkbenchSettings
from workbench.core.errors import (
    ForbiddenError,
    NotFoundError,
    QuotaExceededError,
    ValidationError,
)
from workbench.core.models import (
    ArtifactKind,
    AuthenticatedUser,
    Citation,
    RoomRecord,
    RoomRole,
    SkillRecord,
)
from workbench.core.rbac import require_room_access
from workbench.sandbox.protocol import (
    SandboxHandle,
    SandboxManager,
    SandboxSecurityError,
    validate_sandbox_rel_path,
)
from workbench.sandbox.workspace_sync import classify_artifact_content
from workbench.storage.blob_store import BlobStore
from workbench.storage.room_vector_store import RoomVectorStore

logger = structlog.get_logger(__name__)

TEXT_ARTIFACT_KINDS: frozenset[str] = frozenset(
    {"text", "markdown", "code", "json", "csv", "log", "html", "svg"}
)
MAX_SANDBOX_PROMOTE_FILES = 20
MAX_SANDBOX_PROMOTE_FILE_BYTES = 50 * 1024 * 1024  # 50 MiB
MAX_SANDBOX_PROMOTE_TOTAL_BYTES = 100 * 1024 * 1024  # 100 MiB
MAX_BUILTIN_TOOL_OUTPUT_BYTES = 32_768  # 32 KiB

BUILTIN_TOOL_NAMES: frozenset[str] = frozenset(
    {
        "load_skill",
        "search_room_artifacts",
        "create_or_update_artifact",
        "save_artifact",
        "sandbox_exec",
        "exec_shell",
    }
)

_MIME_FOR_KIND: dict[str, str] = {
    "text": "text/plain",
    "markdown": "text/markdown",
    "code": "text/plain",
    "json": "application/json",
    "csv": "text/csv",
    "log": "text/plain",
    "html": "text/html",
    "svg": "image/svg+xml",
    "pdf": "application/pdf",
    "image": "image/png",
}

_SAFE_NAME_RE = re.compile(r"[^A-Za-z0-9._ -]+")

SandboxOutputCallback = Callable[[str, str], Awaitable[None]]


@dataclass(slots=True)
class ArtifactEventInfo:
    event_type: str  # "artifact_created" | "artifact_updated"
    artifact_id: UUID
    name: str
    kind: ArtifactKind
    version: int


@dataclass(slots=True)
class BuiltinToolExecutionResult:
    content: str
    is_error: bool = False
    truncated: bool = False
    citations: list[Citation] = field(default_factory=list)
    artifact_events: list[ArtifactEventInfo] = field(default_factory=list)
    sandbox_handle: SandboxHandle | None = None


def build_builtin_tool_definitions(*, sandbox_enabled: bool) -> list[LLMToolDefinition]:
    """Return tool schemas for built-in control-plane tools exposed to the agent."""
    tools = [
        LLMToolDefinition(
            name="load_skill",
            description=(
                "Load the full instructions of an enabled room skill by its slug. "
                "Call this only when a skill from the catalog is relevant."
            ),
            parameters={
                "type": "object",
                "properties": {
                    "slug": {
                        "type": "string",
                        "description": "The skill slug from the room skills catalog.",
                    }
                },
                "required": ["slug"],
            },
        ),
        LLMToolDefinition(
            name="search_room_artifacts",
            description=(
                "Search artifacts (PDFs, notes, code, CSVs, logs) inside the current room "
                "using hybrid vector and full-text search. Returns page-numbered citations."
            ),
            parameters={
                "type": "object",
                "properties": {
                    "query": {"type": "string", "description": "Search query."},
                    "artifact_ids": {
                        "type": "array",
                        "items": {"type": "string"},
                        "description": "Optional list of artifact UUIDs to narrow search.",
                    },
                    "limit": {
                        "type": "integer",
                        "minimum": 1,
                        "maximum": 20,
                        "default": 8,
                    },
                },
                "required": ["query"],
            },
        ),
        LLMToolDefinition(
            name="create_or_update_artifact",
            description=(
                "Create a new text/code/markdown/json/csv/html/svg artifact in the current room, "
                "or add a new version if an artifact with the same name already exists."
            ),
            parameters={
                "type": "object",
                "properties": {
                    "name": {
                        "type": "string",
                        "description": "Filename (e.g., report.md, chart.html).",
                    },
                    "content": {"type": "string", "description": "UTF-8 content of the artifact."},
                    "kind": {
                        "type": "string",
                        "enum": sorted(TEXT_ARTIFACT_KINDS),
                        "default": "markdown",
                    },
                    "change_summary": {
                        "type": "string",
                        "description": "Short summary of what changed in this version.",
                    },
                },
                "required": ["name", "content", "kind"],
            },
        ),
    ]
    if sandbox_enabled:
        tools.append(
            LLMToolDefinition(
                name="sandbox_exec",
                description=(
                    "Execute a shell/Python command inside an isolated, zero-credential ephemeral "
                    "sandbox. Input room artifacts are placed in /workspace/inputs/ and any files "
                    "written to /workspace/outputs/ are automatically promoted to Room Artifacts."
                ),
                parameters={
                    "type": "object",
                    "properties": {
                        "command": {"type": "string", "description": "Shell command to run."},
                        "input_artifact_ids": {
                            "type": "array",
                            "items": {"type": "string"},
                            "description": (
                                "Optional room artifact UUIDs to hydrate into /workspace/inputs/."
                            ),
                        },
                        "timeout_seconds": {
                            "type": "integer",
                            "minimum": 1,
                            "maximum": 300,
                            "default": 60,
                        },
                    },
                    "required": ["command"],
                },
            )
        )
    return tools


def _truncate_text(text: str, max_bytes: int = MAX_BUILTIN_TOOL_OUTPUT_BYTES) -> tuple[str, bool]:
    encoded = text.encode("utf-8")
    if len(encoded) <= max_bytes:
        return text, False
    cut = encoded[:max_bytes].decode("utf-8", errors="ignore")
    return f"{cut}\n\n[Output truncated at {max_bytes} bytes]", True


def _sanitize_artifact_name(raw_name: str) -> str:
    cleaned = raw_name.strip().replace("\\", "/").split("/")[-1]
    cleaned = _SAFE_NAME_RE.sub("_", cleaned).strip(" .")
    if not cleaned or len(cleaned) > 255 or cleaned in (".", ".."):
        raise ValidationError(
            "Invalid artifact name. Provide a safe filename (1..255 characters).",
            code="INVALID_ARTIFACT_NAME",
        )
    return cleaned


def _sniff_output_kind_and_mime(rel_path: str, data: bytes) -> tuple[ArtifactKind, str]:
    """Classify sandbox output via full-payload magic-byte & markup sniffing (§5.3, §7.3).

    Delegates to `workbench.sandbox.workspace_sync.classify_artifact_content` so disguised
    HTML/SVG comments (e.g. `<!-- banner --><html...>`) and binary tails after 4 KiB cannot
    bypass classification or validation.
    """
    try:
        classified = classify_artifact_content(rel_path, data)
    except SandboxSecurityError as exc:
        raise ValidationError(str(exc), code="UNSUPPORTED_SANDBOX_OUTPUT") from exc
    return classified.kind, classified.mime_type


async def _bytes_async_iter(data: bytes, chunk_size: int = 65_536) -> AsyncIterator[bytes]:
    for idx in range(0, len(data), chunk_size):
        yield data[idx : idx + chunk_size]


class BuiltinToolExecutor:
    """Executes control-plane built-in and sandbox tools strictly scoped to a room/caller."""

    def __init__(
        self,
        *,
        settings: WorkbenchSettings,
        store: Any,
        blob_store: BlobStore,
        vector_store: RoomVectorStore,
        skill_loader: SkillLoader,
        sandbox_manager: SandboxManager | None = None,
    ) -> None:
        self._settings = settings
        self._store = store
        self._blob_store = blob_store
        self._vector_store = vector_store
        self._skill_loader = skill_loader
        self._sandbox_manager = sandbox_manager

    async def execute(
        self,
        tool_name: str,
        arguments: dict[str, Any],
        *,
        room: RoomRecord,
        chat_id: UUID,
        caller: AuthenticatedUser,
        effective_role: RoomRole,
        authorized_skills: dict[str, SkillRecord],
        sandbox_enabled: bool,
        sandbox_handle: SandboxHandle | None = None,
        on_sandbox_output: SandboxOutputCallback | None = None,
    ) -> BuiltinToolExecutionResult:
        if tool_name == "load_skill":
            return self._exec_load_skill(arguments, authorized_skills=authorized_skills)
        if tool_name == "search_room_artifacts":
            return await self._exec_search_room_artifacts(arguments, room=room)
        if tool_name in ("create_or_update_artifact", "save_artifact"):
            return await self._exec_create_or_update_artifact(
                arguments,
                room=room,
                caller=caller,
                effective_role=effective_role,
            )
        if tool_name in ("sandbox_exec", "exec_shell"):
            return await self._exec_sandbox(
                arguments,
                room=room,
                chat_id=chat_id,
                caller=caller,
                effective_role=effective_role,
                sandbox_enabled=sandbox_enabled,
                sandbox_handle=sandbox_handle,
                on_sandbox_output=on_sandbox_output,
            )
        return BuiltinToolExecutionResult(
            content=f"Unknown built-in tool: {tool_name}",
            is_error=True,
        )

    def _exec_load_skill(
        self,
        arguments: dict[str, Any],
        *,
        authorized_skills: dict[str, SkillRecord],
    ) -> BuiltinToolExecutionResult:
        slug = str(arguments.get("slug") or "").strip()
        if not slug:
            return BuiltinToolExecutionResult(
                content="Error: 'slug' argument is required for load_skill.",
                is_error=True,
            )
        skill = authorized_skills.get(slug)
        if skill is None:
            return BuiltinToolExecutionResult(
                content=f"Skill '{slug}' is not enabled or not accessible in this room.",
                is_error=True,
            )
        wrapped = self._skill_loader.wrap_loaded_skill(skill)
        return BuiltinToolExecutionResult(content=wrapped, is_error=False)

    async def _exec_search_room_artifacts(
        self,
        arguments: dict[str, Any],
        *,
        room: RoomRecord,
    ) -> BuiltinToolExecutionResult:
        query = str(arguments.get("query") or "").strip()
        if not query:
            return BuiltinToolExecutionResult(
                content="Error: 'query' must not be empty.",
                is_error=True,
            )

        raw_ids = arguments.get("artifact_ids")
        artifact_ids: list[UUID] | None = None
        if isinstance(raw_ids, list) and raw_ids:
            parsed_ids: list[UUID] = []
            for item in raw_ids:
                try:
                    parsed_ids.append(UUID(str(item)))
                except ValueError:
                    continue
            artifact_ids = parsed_ids or None

        limit = max(1, min(int(arguments.get("limit", 8) or 8), 20))

        # 1. Room-scoped vector search (mandatory room_id filter inside RoomVectorStore).
        vector_hits = await self._vector_store.search(
            room.id,
            query,
            artifact_ids=artifact_ids,
            limit=limit,
        )

        # 2. Room-scoped Postgres FTS search.
        fts_hits = await self._store.search_room_artifacts_fts(
            room.id,
            query,
            artifact_ids=artifact_ids,
            limit=limit,
        )

        # 3. Post-filter against active non-deleted room_artifacts matching current_version (§5.4).
        active_artifacts = await self._store.list_room_artifacts(room.id, limit=500)
        active_by_id = {
            art.id: art for art in active_artifacts if art.deleted_at is None
        }

        combined: list[dict[str, Any]] = []
        seen_keys: set[tuple[UUID, int, int | None]] = set()

        for vhit in vector_hits:
            if vhit.room_id != room.id:
                continue
            art = active_by_id.get(vhit.artifact_id)
            if art is None or art.current_version != vhit.version:
                continue
            key = (vhit.artifact_id, vhit.version, vhit.page_number or vhit.chunk_index)
            if key in seen_keys:
                continue
            seen_keys.add(key)
            combined.append(
                {
                    "artifact_id": vhit.artifact_id,
                    "artifact_name": vhit.artifact_name or art.name,
                    "version": vhit.version,
                    "page_number": vhit.page_number,
                    "snippet": vhit.text,
                    "score": float(vhit.score),
                }
            )

        for fhit in fts_hits:
            aid_raw = fhit.get("artifact_id")
            if aid_raw is None:
                continue
            aid = aid_raw if isinstance(aid_raw, UUID) else UUID(str(aid_raw))
            art = active_by_id.get(aid)
            version = int(fhit.get("version") or (art.current_version if art else 1))
            if art is None or art.current_version != version:
                continue
            fts_key: tuple[UUID, int, int | None] = (aid, version, None)
            if fts_key in seen_keys:
                continue
            seen_keys.add(fts_key)
            combined.append(
                {
                    "artifact_id": aid,
                    "artifact_name": str(fhit.get("artifact_name") or fhit.get("name") or art.name),
                    "version": version,
                    "page_number": fhit.get("page_number"),
                    "snippet": str(fhit.get("snippet") or fhit.get("text") or ""),
                    "score": float(fhit.get("score") or fhit.get("rank") or 0.5),
                }
            )

        combined.sort(key=lambda item: item["score"], reverse=True)
        top_hits = combined[:limit]

        if not top_hits:
            return BuiltinToolExecutionResult(
                content=f"No matching artifacts found in this room for query: {query!r}.",
                is_error=False,
            )

        citations: list[Citation] = []
        lines: list[str] = []
        for idx, hit in enumerate(top_hits, start=1):
            page_str = f", p. {hit['page_number']}" if hit["page_number"] else ""
            snippet = str(hit["snippet"]).strip()[:600]
            citations.append(
                Citation(
                    index=idx,
                    source="room_artifact",
                    title=str(hit["artifact_name"]),
                    artifact_id=hit["artifact_id"],
                    version=int(hit["version"]),
                    page_number=hit["page_number"],
                    snippet=snippet,
                )
            )
            lines.append(
                f"[{idx}] {hit['artifact_name']} (v{hit['version']}{page_str}): {snippet}"
            )

        content, truncated = _truncate_text("\n\n".join(lines))
        return BuiltinToolExecutionResult(
            content=content,
            is_error=False,
            truncated=truncated,
            citations=citations,
        )

    async def _persist_artifact_bytes(
        self,
        *,
        room: RoomRecord,
        caller: AuthenticatedUser,
        name: str,
        kind: ArtifactKind,
        mime_type: str,
        data: bytes,
        change_summary: str,
    ) -> ArtifactEventInfo:
        size_bytes = len(data)
        reserved = await self._store.reserve_room_quota(room.id, size_bytes)
        if not reserved:
            raise QuotaExceededError(
                "Room storage quota exceeded; unable to save artifact.",
                code="QUOTA_EXCEEDED",
            )

        committed = False
        try:
            existing = await self._store.get_artifact_by_name(room.id, name)
            is_new = existing is None or existing.current_version == 0
            artifact = await self._store.create_or_get_artifact(
                room_id=room.id,
                name=name,
                mime_type=mime_type,
                kind=kind,
                created_by=caller.subject,
                artifact_id=existing.id if existing is not None else None,
            )
            next_version_est = artifact.current_version + 1
            storage_key = (
                f"rooms/{room.id}/artifacts/{artifact.id}/v{next_version_est}/raw"
            )
            version_rec = await self._store.allocate_next_artifact_version(
                artifact_id=artifact.id,
                room_id=room.id,
                pending_key=None,
                storage_key=storage_key,
                expected_size_bytes=size_bytes,
                expected_mime_type=mime_type,
                created_by=caller.subject,
                upload_status="completing",
                processing_status="queued",
                change_summary=change_summary,
                max_versions=self._settings.storage.max_versions_per_artifact,
            )
            actual_key = f"rooms/{room.id}/artifacts/{artifact.id}/v{version_rec.version}/raw"
            # Never store HTML/SVG with inline executable content-type in S3 (§5.2).
            s3_content_type = (
                "application/octet-stream" if kind in ("html", "svg") else mime_type
            )
            await self._blob_store.put_bytes(
                actual_key,
                data,
                content_type=s3_content_type,
            )
            sha256 = hashlib.sha256(data).hexdigest()
            # finalize_artifact_version_upload atomically commits reserved -> used room quota.
            finalized = await self._store.finalize_artifact_version_upload(
                version_rec.id,
                storage_key=actual_key,
                size_bytes=size_bytes,
                content_sha256=sha256,
                mime_type=mime_type,
                processing_status="queued",
            )
            assert finalized is not None
            committed = True
        except Exception:
            if not committed:
                await self._store.release_room_quota_reservation(room.id, size_bytes)
            raise

        job_type = (
            "extract_pdf"
            if kind == "pdf"
            else "generate_thumb"
            if kind == "image"
            else "index_text"
        )
        await self._store.enqueue_processing_job(
            room_id=room.id,
            artifact_id=artifact.id,
            artifact_version_id=version_rec.id,
            job_type=job_type,
        )

        event_type = (
            "artifact_created" if is_new or version_rec.version == 1 else "artifact_updated"
        )
        return ArtifactEventInfo(
            event_type=event_type,
            artifact_id=artifact.id,
            name=artifact.name,
            kind=kind,
            version=version_rec.version,
        )

    async def _exec_create_or_update_artifact(
        self,
        arguments: dict[str, Any],
        *,
        room: RoomRecord,
        caller: AuthenticatedUser,
        effective_role: RoomRole,
    ) -> BuiltinToolExecutionResult:
        require_room_access(effective_role, "editor", resource_label="Room")

        raw_name = str(arguments.get("name") or "")
        name = _sanitize_artifact_name(raw_name)
        raw_kind = str(arguments.get("kind") or "markdown").strip().lower()
        if raw_kind not in TEXT_ARTIFACT_KINDS:
            raise ValidationError(
                f"Unsupported artifact kind '{raw_kind}'. Allowed: {sorted(TEXT_ARTIFACT_KINDS)}.",
                code="INVALID_ARTIFACT_KIND",
            )
        kind: ArtifactKind = raw_kind  # type: ignore[assignment]
        content = str(arguments.get("content") or "")
        change_summary = str(arguments.get("change_summary") or "Created by agent")[:500]
        data = content.encode("utf-8")

        if len(data) > self._settings.storage.max_inline_bytes:
            raise QuotaExceededError(
                f"Artifact exceeds inline size cap "
                f"({self._settings.storage.max_inline_bytes} bytes).",
                code="ARTIFACT_TOO_LARGE",
            )

        mime_type = _MIME_FOR_KIND.get(kind, "text/plain")
        event_info = await self._persist_artifact_bytes(
            room=room,
            caller=caller,
            name=name,
            kind=kind,
            mime_type=mime_type,
            data=data,
            change_summary=change_summary,
        )
        summary = json.dumps(
            {
                "status": event_info.event_type,
                "artifact_id": str(event_info.artifact_id),
                "name": event_info.name,
                "kind": event_info.kind,
                "version": event_info.version,
                "size_bytes": len(data),
            },
            ensure_ascii=False,
        )
        return BuiltinToolExecutionResult(
            content=summary,
            is_error=False,
            artifact_events=[event_info],
        )

    async def _exec_sandbox(
        self,
        arguments: dict[str, Any],
        *,
        room: RoomRecord,
        chat_id: UUID,
        caller: AuthenticatedUser,
        effective_role: RoomRole,
        sandbox_enabled: bool,
        sandbox_handle: SandboxHandle | None,
        on_sandbox_output: SandboxOutputCallback | None,
    ) -> BuiltinToolExecutionResult:
        require_room_access(effective_role, "editor", resource_label="Room")

        if not sandbox_enabled or self._sandbox_manager is None:
            return BuiltinToolExecutionResult(
                content="Code execution sandbox is disabled for this turn or deployment.",
                is_error=True,
            )

        command = str(arguments.get("command") or "").strip()
        if not command:
            return BuiltinToolExecutionResult(
                content="Error: 'command' must not be empty.",
                is_error=True,
            )

        timeout_seconds = max(1, min(int(arguments.get("timeout_seconds", 60) or 60), 300))

        # Claim ephemeral zero-credential sandbox bound strictly to (room, chat, caller.subject).
        handle = sandbox_handle
        if handle is not None and handle.user_subject != caller.subject:
            raise ForbiddenError(
                "Sandbox handle belongs to a different user.",
                code="SANDBOX_OWNER_MISMATCH",
            )
        if handle is None:
            handle = await self._sandbox_manager.claim(
                room.id,
                chat_id,
                caller.subject,
                caller.session_id,
            )

        # Hydrate requested room artifacts into /workspace/inputs/ (verified room-scoped).
        raw_input_ids = arguments.get("input_artifact_ids") or []
        hydrated_names: list[str] = []
        if isinstance(raw_input_ids, list):
            for raw_id in raw_input_ids:
                try:
                    aid = UUID(str(raw_id))
                except ValueError as exc:
                    raise ValidationError(f"Invalid input artifact ID: {raw_id!r}") from exc
                art = await self._store.get_artifact(aid)
                if art is None or art.room_id != room.id or art.deleted_at is not None:
                    raise NotFoundError(f"Artifact '{aid}' not found in this room.")
                ver = await self._store.get_artifact_version(art.id, art.current_version)
                if ver is None or not ver.storage_key:
                    raise NotFoundError(f"Artifact '{art.name}' has no uploaded content.")
                file_bytes = await self._blob_store.get_bytes(
                    ver.storage_key,
                    max_bytes=self._settings.storage.max_pdf_bytes,
                )
                safe_rel = validate_sandbox_rel_path(_sanitize_artifact_name(art.name))
                await self._sandbox_manager.push_input_file(
                    handle, safe_rel, _bytes_async_iter(file_bytes)
                )
                hydrated_names.append(safe_rel)

        # Stream command execution output back as sandbox_output events.
        stdout_chunks: list[str] = []
        stderr_chunks: list[str] = []
        exit_code: int | None = None
        timed_out = False
        exec_truncated = False

        async for evt in self._sandbox_manager.exec(
            handle,
            command,
            timeout_seconds=timeout_seconds,
            max_output_bytes=1_048_576,
        ):
            evt_kind = getattr(evt, "type", None) or getattr(evt, "stream", "stdout")
            if evt_kind == "stdout":
                stdout_chunks.append(evt.chunk)
                if on_sandbox_output is not None and evt.chunk:
                    await on_sandbox_output("stdout", evt.chunk)
            elif evt_kind == "stderr":
                stderr_chunks.append(evt.chunk)
                if on_sandbox_output is not None and evt.chunk:
                    await on_sandbox_output("stderr", evt.chunk)
            elif evt_kind == "exit":
                exit_code = evt.exit_code
                timed_out = bool(evt.timed_out)
                exec_truncated = bool(evt.truncated)

        # Promote files written to /workspace/outputs/ into Room Artifacts (§7.3).
        output_files = await self._sandbox_manager.list_output_files(handle)
        promoted_events: list[ArtifactEventInfo] = []
        total_promoted_bytes = 0
        promotion_warnings: list[str] = []

        if len(output_files) > MAX_SANDBOX_PROMOTE_FILES:
            promotion_warnings.append(
                f"Output file count ({len(output_files)}) exceeded limit "
                f"({MAX_SANDBOX_PROMOTE_FILES}); promoting first 20 files."
            )
            output_files = output_files[:MAX_SANDBOX_PROMOTE_FILES]

        for f_info in output_files:
            safe_rel = validate_sandbox_rel_path(f_info.path)
            if f_info.size_bytes > MAX_SANDBOX_PROMOTE_FILE_BYTES:
                promotion_warnings.append(
                    f"Skipped '{safe_rel}': exceeds {MAX_SANDBOX_PROMOTE_FILE_BYTES} bytes."
                )
                continue

            buf = bytearray()
            async for chunk in self._sandbox_manager.pull_output_file(handle, safe_rel):
                buf.extend(chunk)
                if len(buf) > MAX_SANDBOX_PROMOTE_FILE_BYTES:
                    raise QuotaExceededError(
                        f"Sandbox output '{safe_rel}' exceeded per-file promotion cap.",
                        code="SANDBOX_OUTPUT_TOO_LARGE",
                    )
            if total_promoted_bytes + len(buf) > MAX_SANDBOX_PROMOTE_TOTAL_BYTES:
                promotion_warnings.append(
                    f"Skipped '{safe_rel}': total promoted bytes cap reached."
                )
                break
            total_promoted_bytes += len(buf)

            kind, mime_type = _sniff_output_kind_and_mime(safe_rel, bytes(buf))
            art_name = _sanitize_artifact_name(PurePosixPath(safe_rel).name)
            evt_info = await self._persist_artifact_bytes(
                room=room,
                caller=caller,
                name=art_name,
                kind=kind,
                mime_type=mime_type,
                data=bytes(buf),
                change_summary=f"Generated in sandbox ({safe_rel})",
            )
            promoted_events.append(evt_info)

        result_payload: dict[str, Any] = {
            "exit_code": exit_code if exit_code is not None else 0,
            "timed_out": timed_out,
            "truncated": exec_truncated,
            "stdout": "".join(stdout_chunks),
            "stderr": "".join(stderr_chunks),
            "hydrated_inputs": hydrated_names,
            "promoted_artifacts": [
                {
                    "artifact_id": str(ev.artifact_id),
                    "name": ev.name,
                    "kind": ev.kind,
                    "version": ev.version,
                }
                for ev in promoted_events
            ],
        }
        if promotion_warnings:
            result_payload["warnings"] = promotion_warnings

        rendered, out_truncated = _truncate_text(
            json.dumps(result_payload, ensure_ascii=False)
        )
        return BuiltinToolExecutionResult(
            content=rendered,
            is_error=bool(timed_out or (exit_code is not None and exit_code != 0)),
            truncated=exec_truncated or out_truncated,
            artifact_events=promoted_events,
            sandbox_handle=handle,
        )
