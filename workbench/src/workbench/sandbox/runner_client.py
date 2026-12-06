"""Async httpx client for the sandbox-runner HTTP/NDJSON API (:8088) with mTLS support."""

from __future__ import annotations

import json
import ssl
from collections.abc import AsyncIterator
from typing import Any
from urllib.parse import quote

import httpx

from workbench.sandbox.protocol import (
    SandboxAuthError,
    SandboxError,
    SandboxExecEvent,
    SandboxExecutionError,
    SandboxFileInfo,
    SandboxSecurityError,
    SandboxUnavailableError,
    validate_sandbox_rel_path,
)


def build_client_ssl_context(
    *,
    ca_bundle_path: str = "",
    client_cert_path: str = "",
    client_key_path: str = "",
) -> ssl.SSLContext | None:
    """Build an SSLContext for TLS/mTLS connections to sandbox-runner :8088."""
    if not ca_bundle_path and not client_cert_path:
        return None
    ctx = ssl.create_default_context(
        purpose=ssl.Purpose.SERVER_AUTH,
        cafile=ca_bundle_path or None,
    )
    ctx.minimum_version = ssl.TLSVersion.TLSv1_2
    if client_cert_path and client_key_path:
        ctx.load_cert_chain(certfile=client_cert_path, keyfile=client_key_path)
    return ctx


def _encode_rel_path(rel_path: str) -> str:
    normalized = validate_sandbox_rel_path(rel_path)
    return "/".join(quote(part, safe="") for part in normalized.split("/"))


class RunnerClient:
    """Async HTTP/NDJSON client for communicating with a sandbox-runner daemon."""

    def __init__(
        self,
        *,
        ca_bundle_path: str = "",
        client_cert_path: str = "",
        client_key_path: str = "",
        connect_timeout: float = 5.0,
        default_timeout: float = 30.0,
        client: httpx.AsyncClient | None = None,
    ) -> None:
        self._owns_client = client is None
        if client is not None:
            self._client = client
        else:
            ssl_ctx = build_client_ssl_context(
                ca_bundle_path=ca_bundle_path,
                client_cert_path=client_cert_path,
                client_key_path=client_key_path,
            )
            verify: bool | ssl.SSLContext = ssl_ctx if ssl_ctx is not None else True
            self._client = httpx.AsyncClient(
                verify=verify,
                timeout=httpx.Timeout(
                    timeout=default_timeout,
                    connect=connect_timeout,
                    read=default_timeout,
                ),
                follow_redirects=False,
            )

    async def aclose(self) -> None:
        if self._owns_client:
            await self._client.aclose()

    @staticmethod
    def _auth_headers(token: str) -> dict[str, str]:
        return {"Authorization": f"Bearer {token}"}

    @staticmethod
    def _raise_for_error(resp: httpx.Response, context: str) -> None:
        if resp.status_code < 400:
            return
        detail = ""
        code = ""
        try:
            body = resp.json()
            err = body.get("error", {}) if isinstance(body, dict) else {}
            code = str(err.get("code", ""))
            detail = str(err.get("message", ""))
        except Exception:
            detail = resp.text[:300]
        msg = f"{context} failed ({resp.status_code} {code}): {detail}".strip()
        if resp.status_code in (401, 409):
            raise SandboxAuthError(msg)
        if resp.status_code == 403 or code in (
            "PATH_TRAVERSAL",
            "PATH_ESCAPE",
            "SYMLINK_REJECTED",
            "NON_REGULAR_FILE",
            "NON_REGULAR_TARGET",
        ):
            raise SandboxSecurityError(msg)
        raise SandboxExecutionError(msg)

    async def healthz(self, endpoint: str) -> dict[str, Any]:
        url = f"{endpoint.rstrip('/')}/healthz"
        try:
            resp = await self._client.get(url, timeout=5.0)
        except httpx.HTTPError as exc:
            raise SandboxUnavailableError(
                f"Runner healthz unreachable at {endpoint}: {exc}"
            ) from exc
        self._raise_for_error(resp, "GET /healthz")
        data = resp.json()
        if not isinstance(data, dict):
            raise SandboxUnavailableError("Invalid /healthz payload from runner")
        return data

    async def claim(
        self, endpoint: str, session_token: str, session_id: str
    ) -> dict[str, Any]:
        url = f"{endpoint.rstrip('/')}/v1/claim"
        try:
            resp = await self._client.post(
                url,
                json={"session_token": session_token, "session_id": session_id},
                timeout=10.0,
            )
        except httpx.HTTPError as exc:
            raise SandboxUnavailableError(f"Runner claim failed at {endpoint}: {exc}") from exc
        self._raise_for_error(resp, "POST /v1/claim")
        data = resp.json()
        if not isinstance(data, dict):
            raise SandboxExecutionError("Invalid /v1/claim payload from runner")
        return data

    async def exec(
        self,
        endpoint: str,
        token: str,
        command: str,
        *,
        cwd: str = "/workspace",
        timeout_seconds: int | float = 60,
        max_output_bytes: int = 1_048_576,
    ) -> AsyncIterator[SandboxExecEvent]:
        url = f"{endpoint.rstrip('/')}/v1/exec"
        read_timeout = float(timeout_seconds) + 15.0
        payload = {
            "command": command,
            "cwd": cwd,
            "timeout_seconds": timeout_seconds,
            "max_output_bytes": max_output_bytes,
        }
        try:
            async with self._client.stream(
                "POST",
                url,
                json=payload,
                headers=self._auth_headers(token),
                timeout=httpx.Timeout(connect=5.0, write=10.0, read=read_timeout, pool=5.0),
            ) as resp:
                if resp.status_code >= 400:
                    await resp.aread()
                    self._raise_for_error(resp, "POST /v1/exec")
                async for line in resp.aiter_lines():
                    stripped = line.strip()
                    if not stripped:
                        continue
                    try:
                        event_data = json.loads(stripped)
                    except json.JSONDecodeError as exc:
                        raise SandboxExecutionError(
                            f"Malformed NDJSON line from runner: {stripped[:120]}"
                        ) from exc
                    yield self._parse_exec_event(event_data)
        except httpx.HTTPError as exc:
            raise SandboxExecutionError(f"Runner exec stream failed: {exc}") from exc

    @staticmethod
    def _parse_exec_event(data: dict[str, Any]) -> SandboxExecEvent:
        ev_type = data.get("type") or data.get("stream")
        if ev_type in ("stdout", "stderr"):
            return SandboxExecEvent(
                type=ev_type,
                chunk=str(data.get("chunk", "")),
            )
        if ev_type == "exit" or "exit_code" in data:
            return SandboxExecEvent(
                type="exit",
                exit_code=int(data["exit_code"]) if data.get("exit_code") is not None else -1,
                timed_out=bool(data.get("timed_out", False)),
                truncated=bool(data.get("truncated", False)),
            )
        raise SandboxExecutionError(f"Unknown exec event payload: {data!r}")

    async def push_input_file(
        self,
        endpoint: str,
        token: str,
        rel_path: str,
        stream: AsyncIterator[bytes],
    ) -> dict[str, Any]:
        encoded = _encode_rel_path(rel_path)
        url = f"{endpoint.rstrip('/')}/v1/files/inputs/{encoded}"
        try:
            resp = await self._client.put(
                url,
                content=stream,
                headers={
                    **self._auth_headers(token),
                    "Content-Type": "application/octet-stream",
                },
                timeout=httpx.Timeout(connect=5.0, write=120.0, read=30.0, pool=5.0),
            )
        except httpx.HTTPError as exc:
            raise SandboxExecutionError(
                f"Runner input upload failed for {rel_path}: {exc}"
            ) from exc
        self._raise_for_error(resp, f"PUT /v1/files/inputs/{rel_path}")
        data = resp.json()
        return data if isinstance(data, dict) else {}

    async def list_output_files(
        self, endpoint: str, token: str
    ) -> list[SandboxFileInfo]:
        url = f"{endpoint.rstrip('/')}/v1/files/outputs"
        try:
            resp = await self._client.get(
                url, headers=self._auth_headers(token), timeout=30.0
            )
        except httpx.HTTPError as exc:
            raise SandboxExecutionError(f"Runner list outputs failed: {exc}") from exc
        self._raise_for_error(resp, "GET /v1/files/outputs")
        data = resp.json()
        raw_files = data.get("files", []) if isinstance(data, dict) else []
        results: list[SandboxFileInfo] = []
        for item in raw_files:
            rel = validate_sandbox_rel_path(str(item["path"]))
            results.append(
                SandboxFileInfo(
                    path=rel,
                    size_bytes=int(item["size_bytes"]),
                    sha256=str(item["sha256"]),
                )
            )
        return results

    async def pull_output_file(
        self, endpoint: str, token: str, rel_path: str
    ) -> AsyncIterator[bytes]:
        encoded = _encode_rel_path(rel_path)
        url = f"{endpoint.rstrip('/')}/v1/files/outputs/{encoded}"
        try:
            async with self._client.stream(
                "GET",
                url,
                headers=self._auth_headers(token),
                timeout=httpx.Timeout(connect=5.0, write=10.0, read=120.0, pool=5.0),
            ) as resp:
                if resp.status_code >= 400:
                    await resp.aread()
                    self._raise_for_error(resp, f"GET /v1/files/outputs/{rel_path}")
                async for chunk in resp.aiter_bytes():
                    if chunk:
                        yield chunk
        except httpx.HTTPError as exc:
            raise SandboxExecutionError(
                f"Runner output download failed for {rel_path}: {exc}"
            ) from exc

    async def read_file(
        self, endpoint: str, token: str, rel_path: str, *, max_bytes: int = 256 * 1024
    ) -> dict[str, Any]:
        normalized = validate_sandbox_rel_path(rel_path)
        url = f"{endpoint.rstrip('/')}/v1/files/read"
        resp = await self._client.post(
            url,
            json={"path": normalized, "max_bytes": max_bytes},
            headers=self._auth_headers(token),
            timeout=15.0,
        )
        self._raise_for_error(resp, "POST /v1/files/read")
        return dict(resp.json())

    async def write_file(
        self, endpoint: str, token: str, rel_path: str, content: str
    ) -> dict[str, Any]:
        normalized = validate_sandbox_rel_path(rel_path)
        url = f"{endpoint.rstrip('/')}/v1/files/write"
        resp = await self._client.post(
            url,
            json={"path": normalized, "content": content},
            headers=self._auth_headers(token),
            timeout=15.0,
        )
        self._raise_for_error(resp, "POST /v1/files/write")
        return dict(resp.json())

    async def edit_file(
        self,
        endpoint: str,
        token: str,
        rel_path: str,
        old_text: str,
        new_text: str,
    ) -> dict[str, Any]:
        normalized = validate_sandbox_rel_path(rel_path)
        url = f"{endpoint.rstrip('/')}/v1/files/edit"
        resp = await self._client.post(
            url,
            json={"path": normalized, "old_text": old_text, "new_text": new_text},
            headers=self._auth_headers(token),
            timeout=15.0,
        )
        self._raise_for_error(resp, "POST /v1/files/edit")
        return dict(resp.json())

    async def list_files(
        self, endpoint: str, token: str, rel_path: str = ""
    ) -> list[dict[str, Any]]:
        payload: dict[str, Any] = {}
        if rel_path:
            payload["path"] = validate_sandbox_rel_path(rel_path)
        url = f"{endpoint.rstrip('/')}/v1/files/list"
        resp = await self._client.post(
            url,
            json=payload,
            headers=self._auth_headers(token),
            timeout=15.0,
        )
        self._raise_for_error(resp, "POST /v1/files/list")
        data = resp.json()
        return list(data.get("entries", [])) if isinstance(data, dict) else []

    async def terminate(self, endpoint: str, token: str) -> None:
        url = f"{endpoint.rstrip('/')}/v1/terminate"
        try:
            resp = await self._client.post(
                url, headers=self._auth_headers(token), timeout=5.0
            )
            self._raise_for_error(resp, "POST /v1/terminate")
        except (httpx.HTTPError, SandboxError):
            # Best-effort graceful termination; a compromised or failing runner must
            # never prevent the backend from destroying its pod/container.
            return
