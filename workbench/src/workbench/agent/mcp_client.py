from __future__ import annotations

import json
import time
from typing import Any, Protocol, runtime_checkable

import httpcore2
import httpx2
import structlog
from mcp import ClientSession
from mcp.client.sse import sse_client
from mcp.client.streamable_http import streamable_http_client

from workbench.agent.ssrf import (
    DNSResolverFn,
    build_ssrf_guarded_httpx2_client,
    validate_mcp_url,
)
from workbench.core.config import MCPConfig
from workbench.core.crypto import EnvelopeCipher, mcp_credential_aad
from workbench.core.errors import ForbiddenError, SSRFBlockedError, UpstreamError
from workbench.core.models import (
    CallerMCPAuth,
    MCPServerRecord,
    MCPToolResult,
    MCPToolSpec,
)
from workbench.core.observability import MCP_TOOL_CALLS, MCP_TOOL_LATENCY

logger = structlog.get_logger(__name__)

MAX_TOOL_OUTPUT_BYTES = 32_768  # 32 KiB per TRD §6.1


@runtime_checkable
class MCPClientManager(Protocol):
    """SSRF-guarded, per-user-authenticated internal MCP client manager (§6.5, §10.1)."""

    async def list_tools(
        self, server: MCPServerRecord, auth: CallerMCPAuth
    ) -> list[MCPToolSpec]: ...

    async def call_tool(
        self,
        server: MCPServerRecord,
        auth: CallerMCPAuth,
        tool_name: str,
        arguments: dict[str, Any],
    ) -> MCPToolResult: ...


def should_auto_approve(server: MCPServerRecord, tool_spec: MCPToolSpec) -> bool:
    """Evaluate HITL approval policy (§3.3, §6.2).

    - Custom MCPs (is_org_catalog=False): NEVER auto-approved and NEVER trust readOnlyHint.
    - Org-catalog MCPs: auto-approve if tool name is in `tool_policy.auto_approve_tools`
      (includes Tracehound's 4 read-only tools), OR if `tool_policy.trust_readonly_hint`
      is True AND `tool_spec.read_only_hint` is True.
    - Unknown or mutating tools default to requiring HITL approval.
    """
    if not server.is_org_catalog:
        return False
    if tool_spec.name in server.tool_policy.auto_approve_tools:
        return True
    if server.tool_policy.trust_readonly_hint and tool_spec.read_only_hint:
        return True
    return False


async def resolve_caller_mcp_auth(
    server: MCPServerRecord,
    *,
    user_subject: str,
    store: Any,
    cipher: EnvelopeCipher,
    okta_access_token: str | None = None,
    tracehound_api_key: str | None = None,
) -> tuple[CallerMCPAuth | None, str | None]:
    """Resolve MCP auth strictly for (user_subject, server.id) with zero cross-user fallback.

    Returns (CallerMCPAuth | None, warning_message | None).
    """
    if server.auth_mode == "okta_passthrough":
        if not server.is_org_catalog:
            raise ForbiddenError(
                "auth_mode='okta_passthrough' is strictly restricted to org-catalog MCP servers.",
                code="OKTA_PASSTHROUGH_ORG_ONLY",
            )
        if not okta_access_token:
            if server.is_builtin_tracehound and tracehound_api_key:
                return (
                    CallerMCPAuth(
                        user_subject=user_subject,
                        tracehound_api_key=tracehound_api_key,
                    ),
                    None,
                )
            return (
                None,
                f"No Okta access token available for org-catalog MCP server '{server.name}'.",
            )
        return (
            CallerMCPAuth(
                user_subject=user_subject,
                okta_access_token=okta_access_token,
            ),
            None,
        )

    if server.auth_mode == "user_secret":
        # Strictly look up ONLY the current caller's own credential row; NEVER fall back
        # to room owner or any other user's credential (§6.5).
        cred = await store.get_user_mcp_credential(user_subject, server.id)
        if cred is None:
            return (
                None,
                f"Configure your personal credentials for MCP server '{server.name}' "
                "to use its tools.",
            )
        plaintext = cipher.decrypt(
            cred.key_id,
            cred.encrypted_token,
            aad=mcp_credential_aad(user_subject, server.id),
        )
        return (
            CallerMCPAuth(
                user_subject=user_subject,
                user_secret=plaintext.decode("utf-8"),
            ),
            None,
        )

    # auth_mode == "none"
    return (
        CallerMCPAuth(
            user_subject=user_subject,
            tracehound_api_key=tracehound_api_key if server.is_builtin_tracehound else None,
        ),
        None,
    )


def build_mcp_auth_headers(server: MCPServerRecord, auth: CallerMCPAuth) -> dict[str, str]:
    """Construct outbound Authorization header strictly according to server.auth_mode."""
    if server.auth_mode == "okta_passthrough":
        if not server.is_org_catalog:
            raise ForbiddenError(
                "auth_mode='okta_passthrough' is forbidden for non-org-catalog MCP servers.",
                code="OKTA_PASSTHROUGH_ORG_ONLY",
            )
        if auth.okta_access_token:
            return {"Authorization": f"Bearer {auth.okta_access_token}"}
        if server.is_builtin_tracehound and auth.tracehound_api_key:
            return {"X-API-Key": auth.tracehound_api_key}
        raise ForbiddenError(
            f"Missing Okta access token for MCP server '{server.name}'.",
            code="MCP_AUTH_MISSING",
        )

    if server.auth_mode == "user_secret":
        if not auth.user_secret:
            raise ForbiddenError(
                f"Personal credential required for MCP server '{server.name}'.",
                code="MCP_USER_SECRET_MISSING",
            )
        token = auth.user_secret.strip()
        if token.lower().startswith(("bearer ", "basic ")):
            return {"Authorization": token}
        return {"Authorization": f"Bearer {token}"}

    # auth_mode == "none": send NO Authorization header.
    if server.is_builtin_tracehound and auth.tracehound_api_key:
        return {"X-API-Key": auth.tracehound_api_key}
    return {}


def _truncate_output(text: str, *, max_bytes: int = MAX_TOOL_OUTPUT_BYTES) -> tuple[str, bool]:
    encoded = text.encode("utf-8")
    if len(encoded) <= max_bytes:
        return text, False
    truncated_text = encoded[:max_bytes].decode("utf-8", errors="ignore")
    notice = f"\n\n[Output truncated at {max_bytes} bytes]"
    return truncated_text + notice, True


def _extract_tool_result_text(result: Any) -> tuple[str, dict[str, Any] | None]:
    parts: list[str] = []
    content = getattr(result, "content", None) or []
    for item in content:
        text = getattr(item, "text", None)
        if isinstance(text, str):
            parts.append(text)
        elif hasattr(item, "model_dump"):
            parts.append(json.dumps(item.model_dump(), default=str, ensure_ascii=False))
        else:
            parts.append(str(item))
    structured = getattr(result, "structured_content", None)
    if not parts and structured is not None:
        parts.append(json.dumps(structured, default=str, ensure_ascii=False))
    return "\n".join(parts), structured if isinstance(structured, dict) else None


class DefaultMCPClientManager:
    """MCP SDK 2.x Streamable HTTP & SSE client using SSRF-pinned httpx2 transport (§3.3, §6.5)."""

    def __init__(
        self,
        config: MCPConfig,
        *,
        ca_bundle_path: str = "",
        resolver: DNSResolverFn | None = None,
        allow_private_ips: bool = True,
        network_backend: httpcore2.AsyncNetworkBackend | None = None,
    ) -> None:
        self._config = config
        self._ca_bundle_path = ca_bundle_path
        self._resolver = resolver
        self._allow_private_ips = allow_private_ips
        self._network_backend = network_backend

    def _build_client(self, headers: dict[str, str]) -> httpx2.AsyncClient:
        return build_ssrf_guarded_httpx2_client(
            self._config,
            headers=headers,
            ca_bundle_path=self._ca_bundle_path,
            resolver=self._resolver,
            allow_private_ips=self._allow_private_ips,
            network_backend=self._network_backend,
        )

    async def list_tools(
        self, server: MCPServerRecord, auth: CallerMCPAuth
    ) -> list[MCPToolSpec]:
        validate_mcp_url(server.url, self._config)
        headers = build_mcp_auth_headers(server, auth)

        try:
            if server.transport == "streamable_http":
                async with self._build_client(headers) as http_client:
                    async with streamable_http_client(
                        server.url,
                        http_client=http_client,
                        terminate_on_close=True,
                    ) as (read_stream, write_stream):
                        async with ClientSession(read_stream, write_stream) as session:
                            await session.initialize()
                            result = await session.list_tools()
                            return self._convert_tools(server, result.tools)

            if server.transport == "sse":
                def _client_factory(
                    headers: dict[str, str] | None = None,
                    timeout: httpx2.Timeout | None = None,
                    auth: httpx2.Auth | None = None,
                ) -> httpx2.AsyncClient:
                    del timeout, auth
                    merged = dict(headers or {})
                    return self._build_client(merged)

                async with sse_client(
                    server.url,
                    headers=headers,
                    timeout=self._config.call_timeout_seconds,
                    sse_read_timeout=self._config.call_timeout_seconds,
                    httpx_client_factory=_client_factory,
                ) as (read_stream, write_stream):
                    async with ClientSession(read_stream, write_stream) as session:
                        await session.initialize()
                        result = await session.list_tools()
                        return self._convert_tools(server, result.tools)

            raise UpstreamError(
                f"Unsupported MCP transport '{server.transport}'.",
                code="UNSUPPORTED_MCP_TRANSPORT",
            )
        except (SSRFBlockedError, ForbiddenError):
            raise
        except Exception as exc:
            logger.warning(
                "mcp_list_tools_failed",
                server_id=str(server.id),
                server_name=server.name,
                error=str(exc),
            )
            raise UpstreamError(
                f"Failed to list tools from MCP server '{server.name}': {exc}",
                code="MCP_CONNECTION_ERROR",
            ) from exc

    async def call_tool(
        self,
        server: MCPServerRecord,
        auth: CallerMCPAuth,
        tool_name: str,
        arguments: dict[str, Any],
    ) -> MCPToolResult:
        validate_mcp_url(server.url, self._config)
        headers = build_mcp_auth_headers(server, auth)
        start = time.perf_counter()
        status_label = "error"

        try:
            if server.transport == "streamable_http":
                async with self._build_client(headers) as http_client:
                    async with streamable_http_client(
                        server.url,
                        http_client=http_client,
                        terminate_on_close=True,
                    ) as (read_stream, write_stream):
                        async with ClientSession(read_stream, write_stream) as session:
                            await session.initialize()
                            raw_result = await session.call_tool(
                                tool_name,
                                arguments=arguments,
                                read_timeout_seconds=self._config.call_timeout_seconds,
                            )
            elif server.transport == "sse":
                def _client_factory(
                    headers: dict[str, str] | None = None,
                    timeout: httpx2.Timeout | None = None,
                    auth: httpx2.Auth | None = None,
                ) -> httpx2.AsyncClient:
                    del timeout, auth
                    return self._build_client(dict(headers or {}))

                async with sse_client(
                    server.url,
                    headers=headers,
                    timeout=self._config.call_timeout_seconds,
                    sse_read_timeout=self._config.call_timeout_seconds,
                    httpx_client_factory=_client_factory,
                ) as (read_stream, write_stream):
                    async with ClientSession(read_stream, write_stream) as session:
                        await session.initialize()
                        raw_result = await session.call_tool(
                            tool_name,
                            arguments=arguments,
                            read_timeout_seconds=self._config.call_timeout_seconds,
                        )
            else:
                raise UpstreamError(
                    f"Unsupported MCP transport '{server.transport}'.",
                    code="UNSUPPORTED_MCP_TRANSPORT",
                )

            raw_text, structured = _extract_tool_result_text(raw_result)
            content_text, truncated = _truncate_output(raw_text)
            is_error = bool(getattr(raw_result, "is_error", False))
            status_label = "tool_error" if is_error else "ok"
            return MCPToolResult(
                tool_name=tool_name,
                is_error=is_error,
                content_text=content_text,
                structured_content=structured,
                truncated=truncated,
            )
        except (SSRFBlockedError, ForbiddenError):
            status_label = "blocked"
            raise
        except Exception as exc:
            logger.warning(
                "mcp_call_tool_failed",
                server_id=str(server.id),
                server_name=server.name,
                tool_name=tool_name,
                error=str(exc),
            )
            raise UpstreamError(
                f"MCP tool '{tool_name}' on '{server.name}' failed: {exc}",
                code="MCP_TOOL_CALL_ERROR",
            ) from exc
        finally:
            MCP_TOOL_CALLS.labels(
                server=server.slug or server.name,
                tool=tool_name,
                status=status_label,
            ).inc()
            MCP_TOOL_LATENCY.labels(
                server=server.slug or server.name,
                tool=tool_name,
            ).observe(time.perf_counter() - start)

    @staticmethod
    def _convert_tools(server: MCPServerRecord, raw_tools: list[Any]) -> list[MCPToolSpec]:
        specs: list[MCPToolSpec] = []
        for t in raw_tools:
            annotations = getattr(t, "annotations", None)
            read_only = False
            if annotations is not None:
                read_only = bool(
                    getattr(annotations, "read_only_hint", None)
                    or getattr(annotations, "readOnlyHint", False)
                )
            schema = (
                getattr(t, "input_schema", None)
                or getattr(t, "inputSchema", None)
                or {"type": "object", "properties": {}}
            )
            specs.append(
                MCPToolSpec(
                    server_id=server.id,
                    server_name=server.name,
                    name=str(t.name),
                    description=str(getattr(t, "description", None) or ""),
                    input_schema=dict(schema) if isinstance(schema, dict) else {},
                    read_only_hint=read_only,
                )
            )
        return specs
