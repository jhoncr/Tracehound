#!/usr/bin/env python3
"""Minimal zero-credential sandbox-runner HTTP/NDJSON daemon (:8088).

Designed to run inside an unprivileged (UID 10001) sandbox container/pod with:
- Zero secrets in environment or filesystem.
- Optional mTLS client-certificate verification (public client CA only).
- One-shot POST /v1/claim binding an ephemeral bearer token in memory ONLY.
- Scrubbed subprocess execution with process-group timeout kill & output byte cap.
- Strict O_NOFOLLOW / S_ISREG / path-traversal defenses for /workspace/inputs & /workspace/outputs.
"""

from __future__ import annotations

import asyncio
import dataclasses
import hashlib
import hmac
import json
import os
import secrets
import signal
import ssl
import stat
from collections.abc import AsyncIterator
from pathlib import Path
from typing import Any
from urllib.parse import unquote

DEFAULT_HOST = "0.0.0.0"
DEFAULT_PORT = 8088
DEFAULT_WORKSPACE = "/workspace"
DEFAULT_MAX_TIMEOUT_SECONDS = 300
DEFAULT_MAX_OUTPUT_BYTES = 1_048_576  # 1 MiB
DEFAULT_HARD_MAX_OUTPUT_BYTES = 10 * 1024 * 1024  # 10 MiB
DEFAULT_MAX_INPUT_FILE_BYTES = 100 * 1024 * 1024  # 100 MiB
DEFAULT_MAX_OUTPUT_FILES = 20
DEFAULT_MAX_OUTPUT_FILE_BYTES = 25 * 1024 * 1024  # 25 MiB
DEFAULT_MAX_OUTPUT_TOTAL_BYTES = 50 * 1024 * 1024  # 50 MiB
DEFAULT_MAX_OUTPUT_DEPTH = 16
DEFAULT_MAX_OUTPUT_ENTRIES_SCANNED = 2000
DEFAULT_MAX_SKIPPED_RECORDS = 200
DEFAULT_MAX_JSON_BODY_BYTES = 2 * 1024 * 1024  # 2 MiB
MAX_HEADER_COUNT = 64
MAX_HEADER_BYTES = 32 * 1024
MAX_REQUEST_LINE_BYTES = 8 * 1024
STREAM_CHUNK_SIZE = 64 * 1024

_STATUS_PHRASES: dict[int, str] = {
    200: "OK",
    400: "Bad Request",
    401: "Unauthorized",
    403: "Forbidden",
    404: "Not Found",
    405: "Method Not Allowed",
    409: "Conflict",
    413: "Payload Too Large",
    415: "Unsupported Media Type",
    500: "Internal Server Error",
}


class _HTTPError(Exception):
    def __init__(self, status: int, code: str, message: str) -> None:
        super().__init__(message)
        self.status = status
        self.code = code
        self.message = message


@dataclasses.dataclass
class RunnerConfig:
    host: str = DEFAULT_HOST
    port: int = DEFAULT_PORT
    workspace_dir: Path = dataclasses.field(default_factory=lambda: Path(DEFAULT_WORKSPACE))
    tmp_dir: Path = dataclasses.field(default_factory=lambda: Path("/tmp"))
    exec_path_env: str = "/usr/local/bin:/usr/bin:/bin"
    max_timeout_seconds: float = DEFAULT_MAX_TIMEOUT_SECONDS
    default_max_output_bytes: int = DEFAULT_MAX_OUTPUT_BYTES
    hard_max_output_bytes: int = DEFAULT_HARD_MAX_OUTPUT_BYTES
    max_input_file_bytes: int = DEFAULT_MAX_INPUT_FILE_BYTES
    max_output_files: int = DEFAULT_MAX_OUTPUT_FILES
    max_output_file_bytes: int = DEFAULT_MAX_OUTPUT_FILE_BYTES
    max_output_total_bytes: int = DEFAULT_MAX_OUTPUT_TOTAL_BYTES
    tls_cert_path: str = ""
    tls_key_path: str = ""
    tls_client_ca_path: str = ""

    @classmethod
    def from_env(cls) -> RunnerConfig:
        return cls(
            host=os.environ.get("SANDBOX_RUNNER_HOST", DEFAULT_HOST),
            port=int(os.environ.get("SANDBOX_RUNNER_PORT", str(DEFAULT_PORT))),
            workspace_dir=Path(os.environ.get("SANDBOX_WORKSPACE_DIR", DEFAULT_WORKSPACE)),
            tmp_dir=Path(os.environ.get("SANDBOX_TMP_DIR", "/tmp")),
            exec_path_env=os.environ.get("SANDBOX_EXEC_PATH", "/usr/local/bin:/usr/bin:/bin"),
            max_timeout_seconds=float(
                os.environ.get("SANDBOX_MAX_TIMEOUT_SECONDS", str(DEFAULT_MAX_TIMEOUT_SECONDS))
            ),
            default_max_output_bytes=int(
                os.environ.get("SANDBOX_DEFAULT_MAX_OUTPUT_BYTES", str(DEFAULT_MAX_OUTPUT_BYTES))
            ),
            max_input_file_bytes=int(
                os.environ.get("SANDBOX_MAX_INPUT_FILE_BYTES", str(DEFAULT_MAX_INPUT_FILE_BYTES))
            ),
            max_output_files=int(
                os.environ.get("SANDBOX_MAX_OUTPUT_FILES", str(DEFAULT_MAX_OUTPUT_FILES))
            ),
            max_output_file_bytes=int(
                os.environ.get("SANDBOX_MAX_OUTPUT_FILE_BYTES", str(DEFAULT_MAX_OUTPUT_FILE_BYTES))
            ),
            max_output_total_bytes=int(
                os.environ.get(
                    "SANDBOX_MAX_OUTPUT_TOTAL_BYTES", str(DEFAULT_MAX_OUTPUT_TOTAL_BYTES)
                )
            ),
            tls_cert_path=os.environ.get("SANDBOX_TLS_CERT_PATH", ""),
            tls_key_path=os.environ.get("SANDBOX_TLS_KEY_PATH", ""),
            tls_client_ca_path=os.environ.get("SANDBOX_TLS_CLIENT_CA_PATH", ""),
        )


def validate_relative_path(raw_rel_path: str) -> list[str]:
    """Validate and split a relative path, rejecting traversal, absolute paths, and NUL bytes."""
    if not raw_rel_path:
        raise _HTTPError(400, "INVALID_PATH", "Path must not be empty")
    if "\x00" in raw_rel_path:
        raise _HTTPError(400, "INVALID_PATH", "Path must not contain NUL bytes")
    if "\\" in raw_rel_path:
        raise _HTTPError(400, "INVALID_PATH", "Backslashes are not allowed in paths")
    if raw_rel_path.startswith("/") or raw_rel_path.endswith("/"):
        raise _HTTPError(400, "INVALID_PATH", "Absolute or trailing-slash paths are not allowed")
    for ch in raw_rel_path:
        if ord(ch) < 32 or ord(ch) == 127:
            raise _HTTPError(400, "INVALID_PATH", "Control characters are not allowed in paths")

    parts = raw_rel_path.split("/")
    for part in parts:
        if not part or part in (".", ".."):
            raise _HTTPError(400, "PATH_TRAVERSAL", "Invalid path segment")
        if len(part.encode("utf-8")) > 255:
            raise _HTTPError(400, "INVALID_PATH", "Path segment exceeds 255 bytes")
    return parts


def _assert_within_root(root: Path, target: Path) -> None:
    resolved_root = os.path.realpath(root)
    resolved_target = os.path.realpath(target)
    if resolved_target != resolved_root and not resolved_target.startswith(resolved_root + os.sep):
        raise _HTTPError(403, "PATH_ESCAPE", "Resolved path escapes allowed root directory")


def _open_dir_chain_no_follow(root: Path, dir_parts: list[str], *, create: bool) -> int:
    """Open root and walk subdirectories with O_NOFOLLOW | O_DIRECTORY."""
    root_fd = os.open(root, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW)
    cur_fd = root_fd
    try:
        for part in dir_parts:
            if create:
                try:
                    os.mkdir(part, 0o755, dir_fd=cur_fd)
                except FileExistsError:
                    pass
            try:
                next_fd = os.open(
                    part,
                    os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW,
                    dir_fd=cur_fd,
                )
            except OSError as exc:
                if exc.errno in (40, 20, 62):  # ELOOP / ENOTDIR (Linux & BSD)
                    raise _HTTPError(
                        403, "SYMLINK_REJECTED", f"Symlink or non-directory component: {part}"
                    ) from exc
                if exc.errno == 2:  # ENOENT
                    raise _HTTPError(404, "NOT_FOUND", "Directory does not exist") from exc
                raise _HTTPError(403, "FS_ERROR", f"Cannot open directory: {exc.strerror}") from exc
            os.close(cur_fd)
            cur_fd = next_fd
        return cur_fd
    except Exception:
        os.close(cur_fd)
        raise


def _open_regular_file_for_read(root: Path, parts: list[str]) -> tuple[int, os.stat_result]:
    """Open a regular file relative to root using O_NOFOLLOW + O_NONBLOCK + S_ISREG."""
    dir_parts = parts[:-1]
    filename = parts[-1]
    dir_fd = _open_dir_chain_no_follow(root, dir_parts, create=False)
    try:
        try:
            st_link = os.lstat(filename, dir_fd=dir_fd)
        except FileNotFoundError as exc:
            raise _HTTPError(404, "NOT_FOUND", "File not found") from exc
        if stat.S_ISLNK(st_link.st_mode):
            raise _HTTPError(403, "SYMLINK_REJECTED", "Symlinks are not permitted")
        if not stat.S_ISREG(st_link.st_mode):
            raise _HTTPError(403, "NON_REGULAR_FILE", "Only regular files are permitted")

        flags = os.O_RDONLY | os.O_NOFOLLOW | getattr(os, "O_NONBLOCK", 0)
        try:
            file_fd = os.open(filename, flags, dir_fd=dir_fd)
        except OSError as exc:
            if exc.errno in (40, 62):  # ELOOP
                raise _HTTPError(403, "SYMLINK_REJECTED", "Symlinks are not permitted") from exc
            if exc.errno == 2:  # ENOENT
                raise _HTTPError(404, "NOT_FOUND", "File not found") from exc
            raise _HTTPError(403, "FS_ERROR", f"Cannot open file: {exc.strerror}") from exc

        try:
            st_fd = os.fstat(file_fd)
            if not stat.S_ISREG(st_fd.st_mode):
                raise _HTTPError(403, "NON_REGULAR_FILE", "Only regular files are permitted")
            _assert_within_root(root, root.joinpath(*parts))
        except Exception:
            os.close(file_fd)
            raise
        return file_fd, st_fd
    finally:
        os.close(dir_fd)


def _hash_fd(file_fd: int) -> str:
    hasher = hashlib.sha256()
    while True:
        chunk = os.read(file_fd, STREAM_CHUNK_SIZE)
        if not chunk:
            break
        hasher.update(chunk)
    return hasher.hexdigest()


def _list_regular_files_under(
    root: Path,
    *,
    max_files: int,
    max_file_bytes: int,
    max_total_bytes: int,
    max_depth: int = DEFAULT_MAX_OUTPUT_DEPTH,
    max_entries_scanned: int = DEFAULT_MAX_OUTPUT_ENTRIES_SCANNED,
    max_skipped_records: int = DEFAULT_MAX_SKIPPED_RECORDS,
) -> tuple[list[dict[str, Any]], list[dict[str, str]], bool]:
    """Walk root strictly without following symlinks, collecting regular files within caps."""
    files: list[dict[str, Any]] = []
    skipped: list[dict[str, str]] = []
    total_bytes = 0
    scanned = 0
    truncated = False

    def _record_skipped(path: str, reason: str) -> None:
        if len(skipped) < max_skipped_records:
            skipped.append({"path": path, "reason": reason})

    def _walk(dir_fd: int, prefix_parts: list[str], depth: int) -> None:
        nonlocal total_bytes, scanned, truncated
        if depth > max_depth:
            truncated = True
            _record_skipped("/".join(prefix_parts), "max_depth_exceeded")
            return
        entries = sorted(os.listdir(dir_fd))
        for name in entries:
            if name.startswith(".wb_tmp_"):
                continue
            if scanned >= max_entries_scanned:
                truncated = True
                return
            scanned += 1
            rel_parts = [*prefix_parts, name]
            rel_str = "/".join(rel_parts)
            try:
                st = os.lstat(name, dir_fd=dir_fd)
            except OSError:
                _record_skipped(rel_str, "stat_error")
                continue

            if stat.S_ISLNK(st.st_mode):
                _record_skipped(rel_str, "symlink")
                continue
            if stat.S_ISDIR(st.st_mode):
                if depth >= max_depth:
                    truncated = True
                    _record_skipped(rel_str, "max_depth_exceeded")
                    continue
                try:
                    sub_fd = os.open(
                        name,
                        os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW,
                        dir_fd=dir_fd,
                    )
                except OSError:
                    _record_skipped(rel_str, "dir_open_error")
                    continue
                try:
                    _walk(sub_fd, rel_parts, depth + 1)
                finally:
                    os.close(sub_fd)
                continue
            if not stat.S_ISREG(st.st_mode):
                _record_skipped(rel_str, "non_regular")
                continue

            if len(files) >= max_files:
                truncated = True
                _record_skipped(rel_str, "max_files_exceeded")
                continue
            if st.st_size > max_file_bytes:
                truncated = True
                _record_skipped(rel_str, "file_too_large")
                continue
            if total_bytes + st.st_size > max_total_bytes:
                truncated = True
                _record_skipped(rel_str, "total_size_exceeded")
                continue

            flags = os.O_RDONLY | os.O_NOFOLLOW | getattr(os, "O_NONBLOCK", 0)
            try:
                file_fd = os.open(name, flags, dir_fd=dir_fd)
            except OSError:
                _record_skipped(rel_str, "open_rejected")
                continue
            try:
                st_fd = os.fstat(file_fd)
                if not stat.S_ISREG(st_fd.st_mode):
                    _record_skipped(rel_str, "non_regular")
                    continue
                if st_fd.st_size > max_file_bytes:
                    truncated = True
                    _record_skipped(rel_str, "file_too_large")
                    continue
                if total_bytes + st_fd.st_size > max_total_bytes:
                    truncated = True
                    _record_skipped(rel_str, "total_size_exceeded")
                    continue
                digest = _hash_fd(file_fd)
                total_bytes += st_fd.st_size
                files.append(
                    {
                        "path": rel_str,
                        "size_bytes": st_fd.st_size,
                        "sha256": digest,
                    }
                )
            finally:
                os.close(file_fd)

    root_fd = os.open(root, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW)
    try:
        _walk(root_fd, [], 0)
    finally:
        os.close(root_fd)
    return files, skipped, truncated


def build_server_ssl_context(config: RunnerConfig) -> ssl.SSLContext | None:
    """Build TLS/mTLS SSLContext when certificate paths are configured (fail-closed)."""
    has_cert = bool(config.tls_cert_path)
    has_key = bool(config.tls_key_path)
    has_ca = bool(config.tls_client_ca_path)
    if not (has_cert or has_key or has_ca):
        return None
    if not (has_cert and has_key):
        raise RuntimeError(
            "Incomplete TLS/mTLS configuration: both SANDBOX_TLS_CERT_PATH and "
            "SANDBOX_TLS_KEY_PATH are required whenever any TLS/mTLS setting is configured"
        )
    ctx = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)
    ctx.minimum_version = ssl.TLSVersion.TLSv1_2
    ctx.load_cert_chain(certfile=config.tls_cert_path, keyfile=config.tls_key_path)
    if has_ca:
        ctx.load_verify_locations(cafile=config.tls_client_ca_path)
        # CERT_OPTIONAL allows unauthenticated K8s kubelet probes to /healthz while still
        # strictly verifying any presented client cert against the CA; /v1/* routes enforce
        # that peercert is present and non-empty.
        ctx.verify_mode = ssl.CERT_OPTIONAL
    return ctx


class SandboxRunnerServer:
    """Async HTTP/1.1 + NDJSON sandbox runner daemon."""

    def __init__(self, config: RunnerConfig) -> None:
        self.config = config
        self._claim_lock = asyncio.Lock()
        self._session_token: str | None = None
        self._session_id: str | None = None
        self._server: asyncio.Server | None = None
        self._stop_event = asyncio.Event()
        self._mtls_enabled = bool(
            config.tls_cert_path and config.tls_key_path and config.tls_client_ca_path
        )
        self._active_procs: set[asyncio.subprocess.Process] = set()

    @property
    def is_claimed(self) -> bool:
        return self._session_token is not None

    @property
    def inputs_dir(self) -> Path:
        return self.config.workspace_dir / "inputs"

    @property
    def outputs_dir(self) -> Path:
        return self.config.workspace_dir / "outputs"

    @property
    def bound_port(self) -> int:
        if self._server is None or not self._server.sockets:
            return self.config.port
        return int(self._server.sockets[0].getsockname()[1])

    def _ensure_dirs(self) -> None:
        self.config.workspace_dir.mkdir(parents=True, exist_ok=True)
        self.inputs_dir.mkdir(parents=True, exist_ok=True)
        self.outputs_dir.mkdir(parents=True, exist_ok=True)
        self.config.tmp_dir.mkdir(parents=True, exist_ok=True)

    async def start(self) -> None:
        self._ensure_dirs()
        ssl_ctx = build_server_ssl_context(self.config)
        self._server = await asyncio.start_server(
            self._handle_connection,
            host=self.config.host,
            port=self.config.port,
            ssl=ssl_ctx,
            limit=256 * 1024,
        )

    async def stop(self) -> None:
        self._stop_event.set()
        for proc in list(self._active_procs):
            self._kill_process_group(proc)
        if self._server is not None:
            self._server.close()
            await self._server.wait_closed()
            self._server = None

    async def serve_forever(self) -> None:
        await self.start()
        await self._stop_event.wait()
        await self.stop()

    @staticmethod
    def _kill_process_group(proc: asyncio.subprocess.Process) -> None:
        if proc.returncode is not None:
            return
        try:
            os.killpg(proc.pid, signal.SIGKILL)
        except ProcessLookupError:
            pass
        except PermissionError:
            try:
                proc.kill()
            except ProcessLookupError:
                pass

    def _check_mtls(self, writer: asyncio.StreamWriter) -> None:
        if not self._mtls_enabled:
            return
        peercert = writer.get_extra_info("peercert")
        if not peercert:
            raise _HTTPError(401, "MTLS_REQUIRED", "Valid mTLS client certificate required")

    def _check_bearer_auth(self, headers: dict[str, str]) -> None:
        if self._session_token is None:
            raise _HTTPError(401, "NOT_CLAIMED", "Sandbox has not been claimed")
        auth = headers.get("authorization", "")
        if not auth.startswith("Bearer "):
            raise _HTTPError(401, "UNAUTHORIZED", "Missing Bearer authorization token")
        provided = auth[len("Bearer ") :]
        if not hmac.compare_digest(provided, self._session_token):
            raise _HTTPError(401, "UNAUTHORIZED", "Invalid bearer token")

    async def _handle_connection(
        self, reader: asyncio.StreamReader, writer: asyncio.StreamWriter
    ) -> None:
        try:
            req = await self._read_request_head(reader)
            if req is None:
                return
            method, target, headers = req
            path, _, _query = target.partition("?")
            await self._dispatch(method, path, headers, reader, writer)
        except _HTTPError as exc:
            await self._write_json_response(
                writer,
                exc.status,
                {"error": {"code": exc.code, "message": exc.message}},
            )
        except asyncio.CancelledError:
            raise
        except Exception as exc:
            await self._write_json_response(
                writer,
                500,
                {"error": {"code": "INTERNAL_ERROR", "message": str(exc)}},
            )
        finally:
            try:
                writer.close()
                await writer.wait_closed()
            except Exception:
                pass

    async def _read_request_head(
        self, reader: asyncio.StreamReader
    ) -> tuple[str, str, dict[str, str]] | None:
        try:
            raw_line = await asyncio.wait_for(reader.readline(), timeout=30.0)
        except (TimeoutError, ConnectionError):
            return None
        if not raw_line:
            return None
        if len(raw_line) > MAX_REQUEST_LINE_BYTES:
            raise _HTTPError(400, "BAD_REQUEST", "Request line too long")
        parts = raw_line.decode("latin-1").strip().split(" ")
        if len(parts) != 3:
            raise _HTTPError(400, "BAD_REQUEST", "Malformed HTTP request line")
        method, target, version = parts
        if not version.startswith("HTTP/1."):
            raise _HTTPError(400, "BAD_REQUEST", "Unsupported HTTP version")

        headers: dict[str, str] = {}
        total_bytes = 0
        for _ in range(MAX_HEADER_COUNT + 1):
            line = await asyncio.wait_for(reader.readline(), timeout=30.0)
            if not line or line in (b"\r\n", b"\n"):
                break
            total_bytes += len(line)
            if total_bytes > MAX_HEADER_BYTES:
                raise _HTTPError(400, "BAD_REQUEST", "Headers exceed size limit")
            if len(headers) >= MAX_HEADER_COUNT:
                raise _HTTPError(400, "BAD_REQUEST", "Too many headers")
            decoded = line.decode("latin-1").strip()
            if ":" not in decoded:
                raise _HTTPError(400, "BAD_REQUEST", "Malformed header")
            k, v = decoded.split(":", 1)
            headers[k.strip().lower()] = v.strip()
        return method.upper(), target, headers

    async def _iter_request_body(
        self,
        reader: asyncio.StreamReader,
        headers: dict[str, str],
        max_bytes: int,
    ) -> AsyncIterator[bytes]:
        te = headers.get("transfer-encoding", "").lower()
        total = 0
        if "chunked" in te:
            while True:
                size_line = await reader.readline()
                if not size_line:
                    raise _HTTPError(400, "BAD_REQUEST", "Unexpected EOF in chunked body")
                size_hex = size_line.split(b";", 1)[0].strip()
                try:
                    chunk_size = int(size_hex, 16)
                except ValueError as exc:
                    raise _HTTPError(400, "BAD_REQUEST", "Invalid chunk size") from exc
                if chunk_size == 0:
                    # Consume trailing CRLF (and optional trailers)
                    while True:
                        trailer = await reader.readline()
                        if not trailer or trailer in (b"\r\n", b"\n"):
                            break
                    break
                remaining = chunk_size
                while remaining > 0:
                    data = await reader.read(min(remaining, STREAM_CHUNK_SIZE))
                    if not data:
                        raise _HTTPError(400, "BAD_REQUEST", "Unexpected EOF in chunk payload")
                    remaining -= len(data)
                    total += len(data)
                    if total > max_bytes:
                        raise _HTTPError(
                            413, "PAYLOAD_TOO_LARGE", f"Body exceeds {max_bytes} bytes"
                        )
                    yield data
                crlf = await reader.readexactly(2)
                if crlf != b"\r\n":
                    raise _HTTPError(400, "BAD_REQUEST", "Invalid chunk terminator")
        else:
            cl_str = headers.get("content-length", "0")
            try:
                content_length = int(cl_str)
            except ValueError as exc:
                raise _HTTPError(400, "BAD_REQUEST", "Invalid Content-Length") from exc
            if content_length < 0:
                raise _HTTPError(400, "BAD_REQUEST", "Negative Content-Length")
            if content_length > max_bytes:
                raise _HTTPError(413, "PAYLOAD_TOO_LARGE", f"Body exceeds {max_bytes} bytes")
            remaining = content_length
            while remaining > 0:
                data = await reader.read(min(remaining, STREAM_CHUNK_SIZE))
                if not data:
                    raise _HTTPError(400, "BAD_REQUEST", "Unexpected EOF reading body")
                remaining -= len(data)
                total += len(data)
                yield data

    async def _read_json_body(
        self, reader: asyncio.StreamReader, headers: dict[str, str]
    ) -> dict[str, Any]:
        chunks: list[bytes] = []
        async for chunk in self._iter_request_body(reader, headers, DEFAULT_MAX_JSON_BODY_BYTES):
            chunks.append(chunk)
        raw = b"".join(chunks)
        if not raw:
            return {}
        try:
            parsed = json.loads(raw.decode("utf-8"))
        except (UnicodeDecodeError, json.JSONDecodeError) as exc:
            raise _HTTPError(400, "INVALID_JSON", f"Malformed JSON body: {exc}") from exc
        if not isinstance(parsed, dict):
            raise _HTTPError(400, "INVALID_JSON", "JSON body must be an object")
        return parsed

    async def _write_json_response(
        self, writer: asyncio.StreamWriter, status: int, payload: dict[str, Any]
    ) -> None:
        body = json.dumps(payload, separators=(",", ":")).encode("utf-8")
        phrase = _STATUS_PHRASES.get(status, "OK")
        head = (
            f"HTTP/1.1 {status} {phrase}\r\n"
            f"Content-Type: application/json\r\n"
            f"Content-Length: {len(body)}\r\n"
            f"Cache-Control: no-store\r\n"
            f"X-Content-Type-Options: nosniff\r\n"
            f"Connection: close\r\n"
            f"\r\n"
        ).encode("ascii")
        writer.write(head + body)
        await writer.drain()

    async def _start_chunked_response(
        self, writer: asyncio.StreamWriter, status: int, content_type: str
    ) -> None:
        phrase = _STATUS_PHRASES.get(status, "OK")
        head = (
            f"HTTP/1.1 {status} {phrase}\r\n"
            f"Content-Type: {content_type}\r\n"
            f"Transfer-Encoding: chunked\r\n"
            f"Cache-Control: no-store\r\n"
            f"X-Content-Type-Options: nosniff\r\n"
            f"Connection: close\r\n"
            f"\r\n"
        ).encode("ascii")
        writer.write(head)
        await writer.drain()

    async def _write_chunk(self, writer: asyncio.StreamWriter, data: bytes) -> None:
        if not data:
            return
        writer.write(f"{len(data):x}\r\n".encode("ascii") + data + b"\r\n")
        await writer.drain()

    async def _finish_chunked(self, writer: asyncio.StreamWriter) -> None:
        writer.write(b"0\r\n\r\n")
        await writer.drain()

    async def _dispatch(
        self,
        method: str,
        path: str,
        headers: dict[str, str],
        reader: asyncio.StreamReader,
        writer: asyncio.StreamWriter,
    ) -> None:
        if path == "/healthz":
            if method != "GET":
                raise _HTTPError(405, "METHOD_NOT_ALLOWED", "Use GET for /healthz")
            await self._write_json_response(
                writer, 200, {"status": "ok", "claimed": self.is_claimed}
            )
            return

        if not path.startswith("/v1/"):
            raise _HTTPError(404, "NOT_FOUND", f"Unknown route: {path}")

        self._check_mtls(writer)

        if path == "/v1/claim":
            if method != "POST":
                raise _HTTPError(405, "METHOD_NOT_ALLOWED", "Use POST for /v1/claim")
            await self._handle_claim(headers, reader, writer)
            return

        # Every endpoint other than /healthz and /v1/claim requires valid Bearer session token
        self._check_bearer_auth(headers)

        if path == "/v1/exec":
            if method != "POST":
                raise _HTTPError(405, "METHOD_NOT_ALLOWED", "Use POST for /v1/exec")
            await self._handle_exec(headers, reader, writer)
            return

        if path == "/v1/terminate":
            if method != "POST":
                raise _HTTPError(405, "METHOD_NOT_ALLOWED", "Use POST for /v1/terminate")
            await self._handle_terminate(writer)
            return

        if path.startswith("/v1/files/inputs/"):
            if method != "PUT":
                raise _HTTPError(405, "METHOD_NOT_ALLOWED", "Use PUT for /v1/files/inputs/{path}")
            rel_raw = unquote(path[len("/v1/files/inputs/") :])
            await self._handle_put_input(rel_raw, headers, reader, writer)
            return

        if path == "/v1/files/outputs":
            if method != "GET":
                raise _HTTPError(405, "METHOD_NOT_ALLOWED", "Use GET for /v1/files/outputs")
            await self._handle_list_outputs(writer)
            return

        if path.startswith("/v1/files/outputs/"):
            if method != "GET":
                raise _HTTPError(405, "METHOD_NOT_ALLOWED", "Use GET for /v1/files/outputs/{path}")
            rel_raw = unquote(path[len("/v1/files/outputs/") :])
            await self._handle_get_output(rel_raw, writer)
            return

        if path in ("/v1/files/read", "/v1/files/write", "/v1/files/edit", "/v1/files/list"):
            if method != "POST":
                raise _HTTPError(405, "METHOD_NOT_ALLOWED", f"Use POST for {path}")
            await self._handle_workspace_file_tool(path, headers, reader, writer)
            return

        raise _HTTPError(404, "NOT_FOUND", f"Unknown route: {path}")

    async def _handle_claim(
        self,
        headers: dict[str, str],
        reader: asyncio.StreamReader,
        writer: asyncio.StreamWriter,
    ) -> None:
        body = await self._read_json_body(reader, headers)
        token = body.get("session_token")
        session_id = body.get("session_id", "")
        if not isinstance(token, str) or len(token) < 16:
            raise _HTTPError(
                400, "INVALID_CLAIM", "session_token must be a string of at least 16 characters"
            )
        if not isinstance(session_id, str) or not session_id:
            raise _HTTPError(400, "INVALID_CLAIM", "session_id must be a non-empty string")

        async with self._claim_lock:
            if self._session_token is not None:
                raise _HTTPError(409, "ALREADY_CLAIMED", "Sandbox has already been claimed")
            self._session_token = token
            self._session_id = session_id

        await self._write_json_response(
            writer,
            200,
            {"status": "claimed", "session_id": session_id},
        )

    async def _handle_terminate(self, writer: asyncio.StreamWriter) -> None:
        await self._write_json_response(writer, 200, {"status": "terminating"})
        loop = asyncio.get_running_loop()
        loop.call_later(0.05, self._stop_event.set)

    async def _handle_exec(
        self,
        headers: dict[str, str],
        reader: asyncio.StreamReader,
        writer: asyncio.StreamWriter,
    ) -> None:
        body = await self._read_json_body(reader, headers)
        command = body.get("command")
        if not isinstance(command, str) or not command.strip():
            raise _HTTPError(400, "INVALID_COMMAND", "command must be a non-empty string")

        raw_timeout = body.get("timeout_seconds", 60)
        if not isinstance(raw_timeout, (int, float)) or isinstance(raw_timeout, bool):
            raise _HTTPError(400, "INVALID_TIMEOUT", "timeout_seconds must be a number")
        if raw_timeout <= 0:
            raise _HTTPError(400, "INVALID_TIMEOUT", "timeout_seconds must be > 0")
        timeout_seconds = min(float(raw_timeout), self.config.max_timeout_seconds)

        raw_max_out = body.get("max_output_bytes", self.config.default_max_output_bytes)
        if not isinstance(raw_max_out, int) or isinstance(raw_max_out, bool) or raw_max_out <= 0:
            raise _HTTPError(400, "INVALID_CAP", "max_output_bytes must be a positive integer")
        max_output_bytes = min(raw_max_out, self.config.hard_max_output_bytes)

        cwd_raw = body.get("cwd")
        if cwd_raw is None or cwd_raw == "/workspace":
            resolved_cwd = self.config.workspace_dir.resolve()
        else:
            if not isinstance(cwd_raw, str) or "\x00" in cwd_raw:
                raise _HTTPError(400, "INVALID_CWD", "Invalid cwd")
            candidate = Path(cwd_raw)
            if not candidate.is_absolute():
                candidate = self.config.workspace_dir / candidate
            _assert_within_root(self.config.workspace_dir, candidate)
            if not candidate.is_dir():
                raise _HTTPError(400, "INVALID_CWD", "cwd does not exist or is not a directory")
            resolved_cwd = candidate.resolve()

        scrubbed_env = {
            "PATH": self.config.exec_path_env,
            "HOME": str(self.config.workspace_dir.resolve()),
            "TMPDIR": str(self.config.tmp_dir.resolve()),
            "LANG": "C.UTF-8",
            "LC_ALL": "C.UTF-8",
            "PYTHONUNBUFFERED": "1",
        }

        await self._start_chunked_response(writer, 200, "application/x-ndjson")

        proc = await asyncio.create_subprocess_exec(
            "/bin/sh",
            "-c",
            command,
            cwd=str(resolved_cwd),
            env=scrubbed_env,
            stdin=asyncio.subprocess.DEVNULL,
            stdout=asyncio.subprocess.PIPE,
            stderr=asyncio.subprocess.PIPE,
            start_new_session=True,
        )
        self._active_procs.add(proc)

        queue: asyncio.Queue[tuple[str, bytes] | None] = asyncio.Queue()
        emitted_bytes = 0
        truncated = False
        timed_out = False

        async def _pump(stream_name: str, pipe: asyncio.StreamReader | None) -> None:
            if pipe is None:
                return
            while True:
                data = await pipe.read(8192)
                if not data:
                    break
                await queue.put((stream_name, data))

        stdout_task = asyncio.create_task(_pump("stdout", proc.stdout))
        stderr_task = asyncio.create_task(_pump("stderr", proc.stderr))

        async def _wait_and_close_queue() -> None:
            await asyncio.gather(stdout_task, stderr_task)
            await queue.put(None)

        join_task = asyncio.create_task(_wait_and_close_queue())

        async def _watchdog() -> None:
            nonlocal timed_out
            await asyncio.sleep(timeout_seconds)
            if proc.returncode is None:
                timed_out = True
                self._kill_process_group(proc)

        watchdog_task = asyncio.create_task(_watchdog())

        try:
            while True:
                item = await queue.get()
                if item is None:
                    break
                stream_name, raw_bytes = item
                if truncated:
                    continue
                remaining = max_output_bytes - emitted_bytes
                if remaining <= 0:
                    truncated = True
                    continue
                if len(raw_bytes) > remaining:
                    raw_bytes = raw_bytes[:remaining]
                    truncated = True
                emitted_bytes += len(raw_bytes)
                text = raw_bytes.decode("utf-8", errors="replace")
                line = (
                    json.dumps(
                        {"type": stream_name, "stream": stream_name, "chunk": text},
                        separators=(",", ":"),
                    ).encode("utf-8")
                    + b"\n"
                )
                await self._write_chunk(writer, line)

            exit_code = await proc.wait()
        except (ConnectionError, asyncio.CancelledError):
            self._kill_process_group(proc)
            await proc.wait()
            raise
        finally:
            watchdog_task.cancel()
            for task in (watchdog_task, stdout_task, stderr_task, join_task):
                try:
                    await task
                except asyncio.CancelledError:
                    pass
                except Exception:
                    pass
            self._active_procs.discard(proc)

        exit_event = (
            json.dumps(
                {
                    "type": "exit",
                    "exit_code": exit_code,
                    "timed_out": timed_out,
                    "truncated": truncated,
                },
                separators=(",", ":"),
            ).encode("utf-8")
            + b"\n"
        )
        await self._write_chunk(writer, exit_event)
        await self._finish_chunked(writer)

    async def _handle_put_input(
        self,
        rel_raw: str,
        headers: dict[str, str],
        reader: asyncio.StreamReader,
        writer: asyncio.StreamWriter,
    ) -> None:
        parts = validate_relative_path(rel_raw)
        dir_parts = parts[:-1]
        filename = parts[-1]
        dir_fd = _open_dir_chain_no_follow(self.inputs_dir, dir_parts, create=True)
        tmp_name = f".wb_tmp_{secrets.token_hex(8)}"
        tmp_fd: int | None = None
        written = 0
        hasher = hashlib.sha256()
        try:
            try:
                existing = os.lstat(filename, dir_fd=dir_fd)
                if not stat.S_ISREG(existing.st_mode):
                    raise _HTTPError(
                        403,
                        "NON_REGULAR_TARGET",
                        "Target exists and is not a regular file",
                    )
            except FileNotFoundError:
                pass

            tmp_fd = os.open(
                tmp_name,
                os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW,
                0o644,
                dir_fd=dir_fd,
            )
            async for chunk in self._iter_request_body(
                reader, headers, self.config.max_input_file_bytes
            ):
                view = memoryview(chunk)
                while view:
                    n = os.write(tmp_fd, view)
                    view = view[n:]
                hasher.update(chunk)
                written += len(chunk)

            os.close(tmp_fd)
            tmp_fd = None
            os.replace(tmp_name, filename, src_dir_fd=dir_fd, dst_dir_fd=dir_fd)
            _assert_within_root(self.inputs_dir, self.inputs_dir.joinpath(*parts))
        except Exception:
            if tmp_fd is not None:
                os.close(tmp_fd)
            try:
                os.unlink(tmp_name, dir_fd=dir_fd)
            except OSError:
                pass
            raise
        finally:
            os.close(dir_fd)

        await self._write_json_response(
            writer,
            200,
            {
                "path": "/".join(parts),
                "size_bytes": written,
                "sha256": hasher.hexdigest(),
            },
        )

    async def _handle_list_outputs(self, writer: asyncio.StreamWriter) -> None:
        files, skipped, truncated = _list_regular_files_under(
            self.outputs_dir,
            max_files=self.config.max_output_files,
            max_file_bytes=self.config.max_output_file_bytes,
            max_total_bytes=self.config.max_output_total_bytes,
        )
        await self._write_json_response(
            writer,
            200,
            {"files": files, "skipped": skipped, "truncated": truncated},
        )

    async def _handle_get_output(
        self, rel_raw: str, writer: asyncio.StreamWriter
    ) -> None:
        parts = validate_relative_path(rel_raw)
        file_fd, st = _open_regular_file_for_read(self.outputs_dir, parts)
        try:
            if st.st_size > self.config.max_output_file_bytes:
                raise _HTTPError(
                    413,
                    "OUTPUT_TOO_LARGE",
                    f"Output file exceeds {self.config.max_output_file_bytes} bytes",
                )
            await self._start_chunked_response(writer, 200, "application/octet-stream")
            sent = 0
            while True:
                remaining = self.config.max_output_file_bytes - sent
                if remaining <= 0:
                    break
                chunk = os.read(file_fd, min(STREAM_CHUNK_SIZE, remaining))
                if not chunk:
                    break
                sent += len(chunk)
                await self._write_chunk(writer, chunk)
            await self._finish_chunked(writer)
        finally:
            os.close(file_fd)

    async def _handle_workspace_file_tool(
        self,
        path: str,
        headers: dict[str, str],
        reader: asyncio.StreamReader,
        writer: asyncio.StreamWriter,
    ) -> None:
        body = await self._read_json_body(reader, headers)
        root = self.config.workspace_dir

        if path == "/v1/files/list":
            sub_raw = body.get("path", "")
            if sub_raw:
                parts = validate_relative_path(str(sub_raw))
                target_fd = _open_dir_chain_no_follow(root, parts, create=False)
                prefix = "/".join(parts)
            else:
                target_fd = os.open(root, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW)
                prefix = ""
            entries: list[dict[str, Any]] = []
            try:
                for name in sorted(os.listdir(target_fd)):
                    if name.startswith(".wb_tmp_"):
                        continue
                    try:
                        st = os.lstat(name, dir_fd=target_fd)
                    except OSError:
                        continue
                    if stat.S_ISLNK(st.st_mode):
                        continue
                    rel = f"{prefix}/{name}" if prefix else name
                    if stat.S_ISDIR(st.st_mode):
                        entries.append({"path": rel, "type": "dir", "size_bytes": 0})
                    elif stat.S_ISREG(st.st_mode):
                        entries.append({"path": rel, "type": "file", "size_bytes": st.st_size})
            finally:
                os.close(target_fd)
            await self._write_json_response(writer, 200, {"entries": entries})
            return

        rel_raw = body.get("path")
        if not isinstance(rel_raw, str):
            raise _HTTPError(400, "INVALID_PATH", "path must be a string")
        parts = validate_relative_path(rel_raw)

        if path == "/v1/files/read":
            raw_max = body.get("max_bytes", 256 * 1024)
            if not isinstance(raw_max, int) or isinstance(raw_max, bool) or raw_max <= 0:
                raise _HTTPError(400, "INVALID_CAP", "max_bytes must be a positive integer")
            max_bytes = max(1, min(raw_max, 2 * 1024 * 1024))
            file_fd, st = _open_regular_file_for_read(root, parts)
            try:
                data = os.read(file_fd, max_bytes + 1)
            finally:
                os.close(file_fd)
            truncated = len(data) > max_bytes
            if truncated:
                data = data[:max_bytes]
            await self._write_json_response(
                writer,
                200,
                {
                    "path": "/".join(parts),
                    "content": data.decode("utf-8", errors="replace"),
                    "size_bytes": st.st_size,
                    "truncated": truncated,
                },
            )
            return

        if path == "/v1/files/write":
            content = body.get("content")
            if not isinstance(content, str):
                raise _HTTPError(400, "INVALID_CONTENT", "content must be a string")
            encoded = content.encode("utf-8")
            if len(encoded) > self.config.max_input_file_bytes:
                raise _HTTPError(413, "PAYLOAD_TOO_LARGE", "content exceeds file size limit")
            self._atomic_write_regular(root, parts, encoded)
            await self._write_json_response(
                writer, 200, {"path": "/".join(parts), "size_bytes": len(encoded)}
            )
            return

        if path == "/v1/files/edit":
            old_text = body.get("old_text")
            new_text = body.get("new_text")
            if not isinstance(old_text, str) or not isinstance(new_text, str):
                raise _HTTPError(400, "INVALID_EDIT", "old_text and new_text must be strings")
            file_fd, _ = _open_regular_file_for_read(root, parts)
            try:
                chunks: list[bytes] = []
                total = 0
                while True:
                    chunk = os.read(file_fd, STREAM_CHUNK_SIZE)
                    if not chunk:
                        break
                    total += len(chunk)
                    if total > 2 * 1024 * 1024:
                        raise _HTTPError(413, "PAYLOAD_TOO_LARGE", "File too large to edit")
                    chunks.append(chunk)
            finally:
                os.close(file_fd)
            current = b"".join(chunks).decode("utf-8")
            if old_text not in current:
                raise _HTTPError(400, "EDIT_TARGET_NOT_FOUND", "old_text not found in file")
            updated = current.replace(old_text, new_text, 1).encode("utf-8")
            self._atomic_write_regular(root, parts, updated)
            await self._write_json_response(
                writer, 200, {"path": "/".join(parts), "size_bytes": len(updated)}
            )
            return

    def _atomic_write_regular(self, root: Path, parts: list[str], data: bytes) -> None:
        dir_fd = _open_dir_chain_no_follow(root, parts[:-1], create=True)
        filename = parts[-1]
        tmp_name = f".wb_tmp_{secrets.token_hex(8)}"
        tmp_fd: int | None = None
        try:
            try:
                existing = os.lstat(filename, dir_fd=dir_fd)
                if not stat.S_ISREG(existing.st_mode):
                    raise _HTTPError(
                        403, "NON_REGULAR_TARGET", "Target exists and is not a regular file"
                    )
            except FileNotFoundError:
                pass
            tmp_fd = os.open(
                tmp_name,
                os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW,
                0o644,
                dir_fd=dir_fd,
            )
            view = memoryview(data)
            while view:
                n = os.write(tmp_fd, view)
                view = view[n:]
            os.close(tmp_fd)
            tmp_fd = None
            os.replace(tmp_name, filename, src_dir_fd=dir_fd, dst_dir_fd=dir_fd)
            _assert_within_root(root, root.joinpath(*parts))
        except Exception:
            if tmp_fd is not None:
                os.close(tmp_fd)
            try:
                os.unlink(tmp_name, dir_fd=dir_fd)
            except OSError:
                pass
            raise
        finally:
            os.close(dir_fd)


async def _amain() -> None:
    config = RunnerConfig.from_env()
    server = SandboxRunnerServer(config)
    loop = asyncio.get_running_loop()
    for sig in (signal.SIGTERM, signal.SIGINT):
        try:
            loop.add_signal_handler(sig, server._stop_event.set)
        except NotImplementedError:
            pass
    await server.serve_forever()


def main() -> None:
    asyncio.run(_amain())


if __name__ == "__main__":
    main()
