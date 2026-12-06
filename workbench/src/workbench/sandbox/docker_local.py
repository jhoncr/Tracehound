"""Single-VM Docker SandboxManager talking to docker-socket-proxy over HTTP via httpx."""

from __future__ import annotations

import asyncio
import hashlib
import json
import secrets
from collections.abc import AsyncIterator
from datetime import datetime, timedelta, timezone
from typing import Any
from urllib.parse import quote
from uuid import UUID, uuid4

import httpx

from workbench.sandbox.protocol import (
    InMemorySandboxSessionStore,
    SandboxConfig,
    SandboxExecEvent,
    SandboxFileInfo,
    SandboxHandle,
    SandboxQuotaExceededError,
    SandboxSecurityError,
    SandboxSessionStore,
    SandboxUnavailableError,
)
from workbench.sandbox.runner_client import RunnerClient


def _hash_user(user_subject: str) -> str:
    return hashlib.sha256(user_subject.encode("utf-8")).hexdigest()[:16]


class DockerLocalSandboxManager:
    """Single-VM Docker sandbox backend communicating with `docker-socket-proxy` over HTTP.

    Does NOT require `/var/run/docker.sock` inside `workbench-api`.
    Hardening invariants (TRD §7.4):
    - Attaches containers strictly to a Docker `--internal` bridge network
      (`Internal: True`, zero internet/LAN egress while allowing control-plane RPC to `:8088`).
    - `CapDrop: ["ALL"]`, `SecurityOpt: ["no-new-privileges:true"]`, `PidsLimit: 128`,
      `Memory`, `NanoCpus`, `ReadonlyRootfs: True`, tmpfs `/tmp` & `/workspace`,
      non-root `User: "10001:10001"`, zero secrets in `Env`.
    - Always destroys container on release (`DELETE ?force=true&v=true`) — never reused.
    """

    def __init__(
        self,
        config: SandboxConfig,
        *,
        runner_client: RunnerClient | None = None,
        session_store: SandboxSessionStore | None = None,
        docker_client: httpx.AsyncClient | None = None,
    ) -> None:
        self.config = config
        self._owns_runner = runner_client is None
        self._runner = runner_client or RunnerClient(
            ca_bundle_path=config.runner_ca_bundle_path,
            client_cert_path=config.runner_client_cert_path,
            client_key_path=config.runner_client_key_path,
        )
        self._store: SandboxSessionStore = session_store or InMemorySandboxSessionStore()
        self._owns_docker = docker_client is None
        self._docker = docker_client or httpx.AsyncClient(
            base_url=config.docker.host.rstrip("/"),
            timeout=httpx.Timeout(connect=5.0, read=30.0, write=15.0, pool=5.0),
            follow_redirects=False,
        )

    async def aclose(self) -> None:
        if self._owns_runner:
            await self._runner.aclose()
        if self._owns_docker:
            await self._docker.aclose()

    def build_container_spec(
        self,
        *,
        sandbox_id: UUID,
        room_id: UUID,
        user_subject: str,
    ) -> dict[str, Any]:
        dcfg = self.config.docker
        return {
            "Image": dcfg.image,
            "User": dcfg.container_user,
            "WorkingDir": "/workspace",
            "Env": [],
            "ExposedPorts": {f"{dcfg.runner_port}/tcp": {}},
            "Labels": {
                "workbench.managed": "true",
                "workbench.backend": "docker",
                "workbench.sandbox_id": str(sandbox_id),
                "workbench.room_id": str(room_id),
                "workbench.user_hash": _hash_user(user_subject),
            },
            "HostConfig": {
                "CapDrop": ["ALL"],
                "SecurityOpt": ["no-new-privileges:true"],
                "PidsLimit": dcfg.pids_limit,
                "Memory": dcfg.memory_bytes,
                "NanoCpus": dcfg.nano_cpus,
                "ReadonlyRootfs": True,
                "Tmpfs": {
                    "/tmp": f"rw,nosuid,size={dcfg.tmpfs_tmp_size}",
                    "/workspace": f"rw,nosuid,size={dcfg.tmpfs_workspace_size}",
                },
                "NetworkMode": dcfg.internal_network,
                "AutoRemove": False,
            },
        }

    async def _check_quotas(self, user_subject: str) -> None:
        user_active = await self._store.count_active_for_user(user_subject)
        if user_active >= self.config.max_per_user:
            raise SandboxQuotaExceededError(
                f"User active sandbox limit reached ({user_active}/{self.config.max_per_user})"
            )
        global_active = await self._store.count_active_global()
        if global_active >= self.config.max_global:
            raise SandboxQuotaExceededError(
                f"Global active sandbox limit reached ({global_active}/{self.config.max_global})"
            )

    async def _ensure_internal_network(self) -> None:
        net_name = self.config.docker.internal_network
        encoded = quote(net_name, safe="")
        try:
            resp = await self._docker.get(f"/networks/{encoded}")
        except httpx.HTTPError as exc:
            raise SandboxUnavailableError(
                f"Docker host unreachable at {self.config.docker.host}: {exc}"
            ) from exc

        if resp.status_code == 200:
            data = resp.json()
            if not bool(data.get("Internal", False)):
                raise SandboxSecurityError(
                    f"Docker network {net_name!r} exists but is NOT configured with Internal=true"
                )
            return

        if resp.status_code != 404:
            raise SandboxUnavailableError(
                f"Failed to inspect Docker network {net_name!r}: {resp.status_code} {resp.text}"
            )

        create_resp = await self._docker.post(
            "/networks/create",
            json={
                "Name": net_name,
                "Driver": "bridge",
                "Internal": True,
                "CheckDuplicate": True,
                "Labels": {"workbench.managed": "true"},
            },
        )
        if create_resp.status_code not in (200, 201, 409):
            raise SandboxUnavailableError(
                f"Failed to create internal Docker network {net_name!r}: "
                f"{create_resp.status_code} {create_resp.text}"
            )

    async def _remove_container(self, container_id: str) -> None:
        encoded = quote(container_id, safe="")
        try:
            resp = await self._docker.delete(
                f"/containers/{encoded}",
                params={"force": "true", "v": "true"},
            )
            if resp.status_code not in (200, 204, 404):
                raise SandboxUnavailableError(
                    f"Failed to remove container {container_id}: {resp.status_code} {resp.text}"
                )
        except httpx.HTTPError:
            pass

    async def _wait_for_runner_ready(self, endpoint: str) -> None:
        deadline = asyncio.get_running_loop().time() + self.config.claim_ready_timeout_seconds
        last_err: Exception | None = None
        while asyncio.get_running_loop().time() < deadline:
            try:
                health = await self._runner.healthz(endpoint)
                if health.get("status") == "ok":
                    return
            except Exception as exc:
                last_err = exc
            await asyncio.sleep(self.config.claim_poll_interval_seconds)
        raise SandboxUnavailableError(
            f"Sandbox runner at {endpoint} did not become healthy in time: {last_err}"
        )

    async def claim(
        self,
        room_id: UUID,
        chat_id: UUID,
        user_subject: str,
        session_id: UUID | None,
    ) -> SandboxHandle:
        await self._check_quotas(user_subject)
        await self._ensure_internal_network()

        sandbox_id = uuid4()
        container_name = f"wb-sb-{sandbox_id.hex[:12]}"
        runner_token = secrets.token_urlsafe(32)
        spec = self.build_container_spec(
            sandbox_id=sandbox_id,
            room_id=room_id,
            user_subject=user_subject,
        )

        try:
            create_resp = await self._docker.post(
                "/containers/create",
                params={"name": container_name},
                json=spec,
            )
        except httpx.HTTPError as exc:
            raise SandboxUnavailableError(f"Failed to create sandbox container: {exc}") from exc

        if create_resp.status_code not in (200, 201):
            raise SandboxUnavailableError(
                f"Docker container create failed ({create_resp.status_code}): {create_resp.text}"
            )

        container_id = str(create_resp.json()["Id"])
        encoded_cid = quote(container_id, safe="")
        try:
            start_resp = await self._docker.post(f"/containers/{encoded_cid}/start")
            if start_resp.status_code not in (200, 204, 304):
                raise SandboxUnavailableError(
                    f"Docker container start failed ({start_resp.status_code}): {start_resp.text}"
                )

            inspect_resp = await self._docker.get(f"/containers/{encoded_cid}/json")
            if inspect_resp.status_code != 200:
                raise SandboxUnavailableError(
                    f"Docker inspect failed ({inspect_resp.status_code}): {inspect_resp.text}"
                )
            info = inspect_resp.json()
            networks = info.get("NetworkSettings", {}).get("Networks", {})
            net_info = networks.get(self.config.docker.internal_network, {})
            ip_addr = net_info.get("IPAddress") or info.get("NetworkSettings", {}).get("IPAddress")
            if not ip_addr:
                raise SandboxUnavailableError(
                    f"Container {container_id} has no IP on internal network "
                    f"{self.config.docker.internal_network!r}"
                )

            scheme = "https" if self.config.uses_mtls else "http"
            endpoint = f"{scheme}://{ip_addr}:{self.config.docker.runner_port}"
            await self._wait_for_runner_ready(endpoint)
            await self._runner.claim(endpoint, runner_token, str(sandbox_id))
        except Exception:
            await self._remove_container(container_id)
            raise

        now = datetime.now(timezone.utc)
        handle = SandboxHandle(
            sandbox_id=sandbox_id,
            room_id=room_id,
            chat_id=chat_id,
            user_subject=user_subject,
            session_id=session_id,
            backend="docker",
            pod_or_container_id=container_id,
            runner_endpoint=endpoint,
            runner_token=runner_token,
            created_at=now,
            last_active_at=now,
            idle_expires_at=now + timedelta(minutes=self.config.idle_timeout_minutes),
            max_expires_at=now + timedelta(minutes=self.config.max_lifetime_minutes),
            status="active",
            metadata={
                "container_name": container_name,
                "network": self.config.docker.internal_network,
            },
        )
        await self._store.save(handle)
        return handle

    async def _touch(self, handle: SandboxHandle) -> None:
        now = datetime.now(timezone.utc)
        idle_exp = min(
            now + timedelta(minutes=self.config.idle_timeout_minutes),
            handle.max_expires_at,
        )
        handle.last_active_at = now
        handle.idle_expires_at = idle_exp
        await self._store.touch(handle.sandbox_id, now, idle_exp)

    async def exec(
        self,
        handle: SandboxHandle,
        command: str,
        *,
        timeout_seconds: int = 60,
        max_output_bytes: int = 1_048_576,
    ) -> AsyncIterator[SandboxExecEvent]:
        await self._touch(handle)
        clamped_timeout = min(timeout_seconds, self.config.exec_max_timeout_seconds)
        async for event in self._runner.exec(
            handle.runner_endpoint,
            handle.runner_token,
            command,
            timeout_seconds=clamped_timeout,
            max_output_bytes=max_output_bytes,
        ):
            yield event
        await self._touch(handle)

    async def push_input_file(
        self, handle: SandboxHandle, rel_path: str, stream: AsyncIterator[bytes]
    ) -> None:
        await self._touch(handle)
        await self._runner.push_input_file(
            handle.runner_endpoint, handle.runner_token, rel_path, stream
        )

    async def list_output_files(self, handle: SandboxHandle) -> list[SandboxFileInfo]:
        await self._touch(handle)
        return await self._runner.list_output_files(
            handle.runner_endpoint, handle.runner_token
        )

    async def pull_output_file(
        self, handle: SandboxHandle, rel_path: str
    ) -> AsyncIterator[bytes]:
        await self._touch(handle)
        async for chunk in self._runner.pull_output_file(
            handle.runner_endpoint, handle.runner_token, rel_path
        ):
            yield chunk

    async def release(self, handle: SandboxHandle) -> None:
        try:
            await self._runner.terminate(handle.runner_endpoint, handle.runner_token)
        except Exception:
            pass
        try:
            await self._remove_container(handle.pod_or_container_id)
        finally:
            handle.status = "terminated"
            await self._store.mark_terminated(handle.sandbox_id)

    async def reap_expired(self) -> int:
        now = datetime.now(timezone.utc)
        reaped = 0
        active_handles = await self._store.list_active()
        active_ids: set[str] = set()

        for handle in active_handles:
            if handle.is_expired(now):
                await self.release(handle)
                reaped += 1
            else:
                active_ids.add(handle.pod_or_container_id)

        # Reconcile orphan containers managed by Workbench.
        filters = json.dumps({"label": ["workbench.managed=true", "workbench.backend=docker"]})
        try:
            resp = await self._docker.get(
                "/containers/json",
                params={"all": "true", "filters": filters},
            )
            if resp.status_code != 200:
                return reaped
            containers = resp.json()
        except httpx.HTTPError:
            return reaped

        cutoff_ts = (now - timedelta(minutes=self.config.max_lifetime_minutes)).timestamp()
        for container in containers:
            if not isinstance(container, dict):
                continue
            cid = str(container.get("Id", ""))
            if not cid or cid in active_ids:
                continue
            created_ts = float(container.get("Created", 0))
            state = str(container.get("State", "")).lower()
            if state in ("exited", "dead") or created_ts <= cutoff_ts:
                await self._remove_container(cid)
                reaped += 1

        return reaped
