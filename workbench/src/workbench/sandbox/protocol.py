"""Typed protocols, configuration dataclasses, and errors for Workbench sandboxes."""

from __future__ import annotations

from collections.abc import AsyncIterator, Mapping
from dataclasses import dataclass, field
from datetime import datetime, timezone
from typing import Any, Literal, Protocol, runtime_checkable
from uuid import UUID

SandboxBackendName = Literal["k8s_agent_sandbox", "k8s_pod", "docker"]
SandboxSessionStatus = Literal["claiming", "active", "terminating", "terminated"]
SandboxExecEventType = Literal["stdout", "stderr", "exit"]


class SandboxError(Exception):
    """Base error for sandbox lifecycle and execution failures."""


class SandboxUnavailableError(SandboxError):
    """Raised when a sandbox cannot be provisioned or reached."""


class SandboxQuotaExceededError(SandboxError):
    """Raised when per-user or global active sandbox limits are exceeded."""


class SandboxAuthError(SandboxError):
    """Raised on runner authentication failure or double-claim (409 Conflict)."""


class SandboxSecurityError(SandboxError):
    """Raised when path traversal, symlink/FIFO escape, or disallowed content is detected."""


class SandboxExecutionError(SandboxError):
    """Raised when a runner HTTP call or command execution fails unexpectedly."""


@dataclass(slots=True)
class DockerSandboxConfig:
    """Configuration for the single-VM Docker sandbox backend (via docker-socket-proxy)."""

    host: str = "http://docker-socket-proxy:2375"
    image: str = "tracehound-sandbox-runner:latest"
    internal_network: str = "workbench-sandbox-internal"
    memory_bytes: int = 1_073_741_824  # 1 GiB
    nano_cpus: int = 1_000_000_000  # 1 vCPU
    pids_limit: int = 128
    tmpfs_tmp_size: str = "256m"
    tmpfs_workspace_size: str = "1024m"
    container_user: str = "10001:10001"
    runner_port: int = 8088


@dataclass(slots=True)
class SandboxConfig:
    """Sandbox configuration matching TRD §10.2 `sandbox:` block."""

    enabled: bool = True
    backend: SandboxBackendName = "docker"
    namespace: str = "workbench-sandboxes"
    runtime_class: str = "gvisor"
    warm_pool_name: str = "workbench-sandbox-pool"
    template_name: str = "workbench-sandbox-template"
    image: str = "tracehound-sandbox-runner:latest"
    idle_timeout_minutes: int = 20
    max_lifetime_minutes: int = 120
    max_per_user: int = 2
    max_global: int = 200
    runner_port: int = 8088
    runner_client_cert_path: str = ""
    runner_client_key_path: str = ""
    runner_ca_bundle_path: str = ""
    sandbox_client_ca_configmap: str = ""
    sandbox_server_cert_secret: str = ""
    allow_docker_in_prod: bool = False
    claim_ready_timeout_seconds: float = 30.0
    claim_poll_interval_seconds: float = 0.25
    exec_default_timeout_seconds: int = 60
    exec_max_timeout_seconds: int = 300
    exec_max_output_bytes: int = 1_048_576
    max_output_files: int = 20
    max_output_file_bytes: int = 25 * 1024 * 1024
    max_output_total_bytes: int = 50 * 1024 * 1024
    k8s_crd_group: str = "extensions.agents.x-k8s.io"
    k8s_crd_version: str = "v1alpha1"
    k8s_crd_plural: str = "sandboxclaims"
    docker: DockerSandboxConfig = field(default_factory=DockerSandboxConfig)

    @property
    def uses_mtls(self) -> bool:
        return bool(
            self.runner_client_cert_path
            and self.runner_client_key_path
            and self.runner_ca_bundle_path
        )

    @classmethod
    def from_obj(cls, obj: Any) -> SandboxConfig:
        """Build SandboxConfig from a dict, Pydantic model, or existing SandboxConfig."""
        if isinstance(obj, cls):
            return obj
        if isinstance(obj, Mapping):
            data = dict(obj)
        elif hasattr(obj, "model_dump"):
            data = dict(obj.model_dump())
        else:
            data = {
                k: getattr(obj, k)
                for k in cls.__dataclass_fields__
                if hasattr(obj, k)
            }

        raw_docker = data.pop("docker", None)
        if isinstance(raw_docker, DockerSandboxConfig):
            docker_cfg = raw_docker
        elif isinstance(raw_docker, Mapping):
            docker_kwargs = {
                k: v
                for k, v in raw_docker.items()
                if k in DockerSandboxConfig.__dataclass_fields__
            }
            docker_cfg = DockerSandboxConfig(**docker_kwargs)
        elif raw_docker is not None:
            docker_dict = (
                raw_docker.model_dump()
                if hasattr(raw_docker, "model_dump")
                else {
                    k: getattr(raw_docker, k)
                    for k in DockerSandboxConfig.__dataclass_fields__
                    if hasattr(raw_docker, k)
                }
            )
            docker_kwargs = {
                k: v
                for k, v in docker_dict.items()
                if k in DockerSandboxConfig.__dataclass_fields__
            }
            docker_cfg = DockerSandboxConfig(**docker_kwargs)
        else:
            docker_cfg = DockerSandboxConfig()

        known = {k: v for k, v in data.items() if k in cls.__dataclass_fields__}
        return cls(docker=docker_cfg, **known)


@dataclass(slots=True)
class SandboxHandle:
    """Live handle to a claimed, single-owner ephemeral sandbox."""

    sandbox_id: UUID
    room_id: UUID
    chat_id: UUID
    user_subject: str
    session_id: UUID | None
    backend: SandboxBackendName
    pod_or_container_id: str
    runner_endpoint: str
    runner_token: str = field(repr=False)
    created_at: datetime
    last_active_at: datetime
    idle_expires_at: datetime
    max_expires_at: datetime
    status: SandboxSessionStatus = "active"
    metadata: dict[str, Any] = field(default_factory=dict)

    def is_expired(self, now: datetime | None = None) -> bool:
        current = now or datetime.now(timezone.utc)
        return current >= self.idle_expires_at or current >= self.max_expires_at


@dataclass(slots=True)
class SandboxExecEvent:
    """Single event yielded from streaming `POST /v1/exec`."""

    type: SandboxExecEventType
    chunk: str = ""
    exit_code: int | None = None
    timed_out: bool = False
    truncated: bool = False


@dataclass(slots=True)
class SandboxFileInfo:
    """Metadata for a regular file discovered in `/workspace/outputs/`."""

    path: str
    size_bytes: int
    sha256: str


@runtime_checkable
class SandboxSessionStore(Protocol):
    """Persistence adapter for active sandbox handles (e.g., Postgres `sandbox_sessions`)."""

    async def save(self, handle: SandboxHandle) -> None: ...
    async def get(self, sandbox_id: UUID) -> SandboxHandle | None: ...
    async def list_active(self) -> list[SandboxHandle]: ...
    async def count_active_for_user(self, user_subject: str) -> int: ...
    async def count_active_global(self) -> int: ...
    async def touch(
        self, sandbox_id: UUID, last_active_at: datetime, idle_expires_at: datetime
    ) -> None: ...
    async def mark_terminated(self, sandbox_id: UUID) -> None: ...


class InMemorySandboxSessionStore:
    """Thread/async-safe in-memory session store for standalone usage and tests."""

    def __init__(self) -> None:
        self._sessions: dict[UUID, SandboxHandle] = {}

    async def save(self, handle: SandboxHandle) -> None:
        self._sessions[handle.sandbox_id] = handle

    async def get(self, sandbox_id: UUID) -> SandboxHandle | None:
        return self._sessions.get(sandbox_id)

    async def list_active(self) -> list[SandboxHandle]:
        return [
            h for h in self._sessions.values() if h.status in ("claiming", "active")
        ]

    async def count_active_for_user(self, user_subject: str) -> int:
        return sum(
            1
            for h in self._sessions.values()
            if h.user_subject == user_subject and h.status in ("claiming", "active")
        )

    async def count_active_global(self) -> int:
        return sum(
            1 for h in self._sessions.values() if h.status in ("claiming", "active")
        )

    async def touch(
        self, sandbox_id: UUID, last_active_at: datetime, idle_expires_at: datetime
    ) -> None:
        handle = self._sessions.get(sandbox_id)
        if handle is not None:
            handle.last_active_at = last_active_at
            handle.idle_expires_at = idle_expires_at

    async def mark_terminated(self, sandbox_id: UUID) -> None:
        handle = self._sessions.get(sandbox_id)
        if handle is not None:
            handle.status = "terminated"


@runtime_checkable
class SandboxManager(Protocol):
    """Pluggable SandboxManager contract matching TRD §10.1."""

    async def claim(
        self,
        room_id: UUID,
        chat_id: UUID,
        user_subject: str,
        session_id: UUID | None,
    ) -> SandboxHandle: ...

    def exec(
        self,
        handle: SandboxHandle,
        command: str,
        *,
        timeout_seconds: int = 60,
        max_output_bytes: int = 1_048_576,
    ) -> AsyncIterator[SandboxExecEvent]: ...

    async def push_input_file(
        self, handle: SandboxHandle, rel_path: str, stream: AsyncIterator[bytes]
    ) -> None: ...

    async def list_output_files(self, handle: SandboxHandle) -> list[SandboxFileInfo]: ...

    def pull_output_file(
        self, handle: SandboxHandle, rel_path: str
    ) -> AsyncIterator[bytes]: ...

    async def release(self, handle: SandboxHandle) -> None: ...

    async def reap_expired(self) -> int: ...


def validate_sandbox_rel_path(rel_path: str) -> str:
    """Validate and normalize a relative path for sandbox inputs/outputs.

    Rejects empty paths, absolute paths, NUL bytes, backslashes, control chars,
    `.` / `..` segments, and segments exceeding 255 UTF-8 bytes.
    """
    if not rel_path:
        raise SandboxSecurityError("Path must not be empty")
    if "\x00" in rel_path:
        raise SandboxSecurityError("Path must not contain NUL bytes")
    if "\\" in rel_path:
        raise SandboxSecurityError("Path must not contain backslashes")
    if rel_path.startswith("/") or rel_path.endswith("/"):
        raise SandboxSecurityError("Absolute or trailing-slash paths are not allowed")
    for ch in rel_path:
        if ord(ch) < 32 or ord(ch) == 127:
            raise SandboxSecurityError("Path must not contain control characters")
    parts = rel_path.split("/")
    for part in parts:
        if not part or part in (".", ".."):
            raise SandboxSecurityError(f"Path traversal or empty segment rejected: {rel_path!r}")
        if len(part.encode("utf-8")) > 255:
            raise SandboxSecurityError("Path segment exceeds 255 UTF-8 bytes")
    return "/".join(parts)
