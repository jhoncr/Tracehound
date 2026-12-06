"""Kubernetes SIG Apps `agent-sandbox` SandboxManager backend (SandboxClaim CRD)."""

from __future__ import annotations

import asyncio
import hashlib
import inspect
import secrets
from collections.abc import AsyncIterator, Callable
from datetime import datetime, timedelta, timezone
from typing import Any
from uuid import UUID, uuid4

from workbench.sandbox.protocol import (
    InMemorySandboxSessionStore,
    SandboxConfig,
    SandboxExecEvent,
    SandboxFileInfo,
    SandboxHandle,
    SandboxQuotaExceededError,
    SandboxSessionStore,
    SandboxUnavailableError,
)
from workbench.sandbox.runner_client import RunnerClient


def _hash_user(user_subject: str) -> str:
    return hashlib.sha256(user_subject.encode("utf-8")).hexdigest()[:16]


async def _call_api(fn: Callable[..., Any], *args: Any, **kwargs: Any) -> Any:
    if inspect.iscoroutinefunction(fn):
        return await fn(*args, **kwargs)
    result = await asyncio.to_thread(fn, *args, **kwargs)
    if inspect.isawaitable(result):
        return await result
    return result


def _is_k8s_not_found(exc: Exception) -> bool:
    return getattr(exc, "status", None) == 404


def _parse_k8s_timestamp(value: Any) -> datetime | None:
    if isinstance(value, datetime):
        return value if value.tzinfo else value.replace(tzinfo=timezone.utc)
    if isinstance(value, str) and value:
        try:
            return datetime.fromisoformat(value.replace("Z", "+00:00"))
        except ValueError:
            return None
    return None


class K8sAgentSandboxManager:
    """Production SandboxManager targeting Kubernetes SIG Apps `agent-sandbox` CRDs.

    Lifecycle:
    1. Creates a `SandboxClaim` CR in `config.namespace` bound to `config.template_name`
       and `config.warm_pool_name`.
    2. Polls `SandboxClaim` status until Ready and extracts the pod IP.
    3. Connects over mTLS (when configured) and invokes one-shot `POST /v1/claim` with a
       fresh 256-bit ephemeral bearer token stored in runner memory only.
    4. On release, terminates the runner and ALWAYS destroys the `SandboxClaim` CR
       (never reused across turns or users).
    """

    def __init__(
        self,
        config: SandboxConfig,
        *,
        runner_client: RunnerClient | None = None,
        session_store: SandboxSessionStore | None = None,
        custom_objects_api: Any | None = None,
        core_v1_api: Any | None = None,
    ) -> None:
        self.config = config
        self._owns_runner = runner_client is None
        self._runner = runner_client or RunnerClient(
            ca_bundle_path=config.runner_ca_bundle_path,
            client_cert_path=config.runner_client_cert_path,
            client_key_path=config.runner_client_key_path,
        )
        self._store: SandboxSessionStore = session_store or InMemorySandboxSessionStore()
        self._custom_api = custom_objects_api
        self._core_api = core_v1_api

    async def aclose(self) -> None:
        if self._owns_runner:
            await self._runner.aclose()

    def _ensure_k8s_clients(self) -> tuple[Any, Any]:
        if self._custom_api is not None and self._core_api is not None:
            return self._custom_api, self._core_api
        try:
            from kubernetes import client as k8s_client  # type: ignore[import-not-found]
            from kubernetes import config as k8s_config
        except ImportError as exc:
            raise SandboxUnavailableError(
                "The 'kubernetes' package is required for the k8s_agent_sandbox backend"
            ) from exc

        try:
            k8s_config.load_incluster_config()
        except Exception:
            k8s_config.load_kube_config()

        if self._custom_api is None:
            self._custom_api = k8s_client.CustomObjectsApi()
        if self._core_api is None:
            self._core_api = k8s_client.CoreV1Api()
        return self._custom_api, self._core_api

    def build_sandbox_claim_manifest(
        self,
        *,
        claim_name: str,
        sandbox_id: UUID,
        room_id: UUID,
        user_subject: str,
    ) -> dict[str, Any]:
        return {
            "apiVersion": f"{self.config.k8s_crd_group}/{self.config.k8s_crd_version}",
            "kind": "SandboxClaim",
            "metadata": {
                "name": claim_name,
                "namespace": self.config.namespace,
                "labels": {
                    "app.kubernetes.io/managed-by": "tracehound-workbench",
                    "workbench.tracehound.io/backend": "k8s_agent_sandbox",
                    "workbench.tracehound.io/sandbox-id": str(sandbox_id),
                    "workbench.tracehound.io/room-id": str(room_id),
                    "workbench.tracehound.io/user-hash": _hash_user(user_subject),
                },
            },
            "spec": {
                "sandboxTemplateRef": {"name": self.config.template_name},
                "warmPoolRef": {"name": self.config.warm_pool_name},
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

    async def _extract_ready_endpoint(
        self, claim_obj: dict[str, Any], core_api: Any
    ) -> str | None:
        status = claim_obj.get("status")
        if not isinstance(status, dict):
            return None

        conditions = status.get("conditions", [])
        is_ready = False
        if isinstance(conditions, list):
            for cond in conditions:
                if (
                    isinstance(cond, dict)
                    and cond.get("type") == "Ready"
                    and str(cond.get("status")).lower() == "true"
                ):
                    is_ready = True
                    break
        if status.get("phase") in ("Ready", "Running", "Bound"):
            is_ready = True
        if not is_ready:
            return None

        pod_ip = (
            status.get("podIP")
            or status.get("sandboxIP")
            or status.get("address")
        )
        if not pod_ip:
            sandbox_obj = status.get("sandbox")
            if isinstance(sandbox_obj, dict):
                pod_ip = sandbox_obj.get("podIP") or sandbox_obj.get("address")
            pod_name = (
                status.get("podName")
                or (sandbox_obj.get("name") if isinstance(sandbox_obj, dict) else None)
                or status.get("sandboxName")
            )
            if not pod_ip and pod_name and core_api is not None:
                pod = await _call_api(
                    core_api.read_namespaced_pod,
                    name=str(pod_name),
                    namespace=self.config.namespace,
                )
                pod_status = (
                    pod.get("status")
                    if isinstance(pod, dict)
                    else getattr(pod, "status", None)
                )
                if isinstance(pod_status, dict):
                    pod_ip = pod_status.get("podIP") or pod_status.get("pod_ip")
                elif pod_status is not None:
                    pod_ip = getattr(pod_status, "pod_ip", None)

        if not pod_ip:
            return None
        scheme = "https" if self.config.uses_mtls else "http"
        ip_str = str(pod_ip)
        if ip_str.startswith(("http://", "https://")):
            return ip_str.rstrip("/")
        return f"{scheme}://{ip_str}:{self.config.runner_port}"

    async def _delete_claim(self, custom_api: Any, claim_name: str) -> None:
        try:
            await _call_api(
                custom_api.delete_namespaced_custom_object,
                group=self.config.k8s_crd_group,
                version=self.config.k8s_crd_version,
                namespace=self.config.namespace,
                plural=self.config.k8s_crd_plural,
                name=claim_name,
            )
        except Exception as exc:
            if not _is_k8s_not_found(exc):
                raise

    async def claim(
        self,
        room_id: UUID,
        chat_id: UUID,
        user_subject: str,
        session_id: UUID | None,
    ) -> SandboxHandle:
        await self._check_quotas(user_subject)
        custom_api, core_api = self._ensure_k8s_clients()

        sandbox_id = uuid4()
        claim_name = f"wb-sb-{sandbox_id.hex[:12]}"
        runner_token = secrets.token_urlsafe(32)
        manifest = self.build_sandbox_claim_manifest(
            claim_name=claim_name,
            sandbox_id=sandbox_id,
            room_id=room_id,
            user_subject=user_subject,
        )

        await _call_api(
            custom_api.create_namespaced_custom_object,
            group=self.config.k8s_crd_group,
            version=self.config.k8s_crd_version,
            namespace=self.config.namespace,
            plural=self.config.k8s_crd_plural,
            body=manifest,
        )

        deadline = asyncio.get_running_loop().time() + self.config.claim_ready_timeout_seconds
        endpoint: str | None = None
        try:
            while asyncio.get_running_loop().time() < deadline:
                claim_obj = await _call_api(
                    custom_api.get_namespaced_custom_object,
                    group=self.config.k8s_crd_group,
                    version=self.config.k8s_crd_version,
                    namespace=self.config.namespace,
                    plural=self.config.k8s_crd_plural,
                    name=claim_name,
                )
                endpoint = await self._extract_ready_endpoint(claim_obj, core_api)
                if endpoint is not None:
                    break
                await asyncio.sleep(self.config.claim_poll_interval_seconds)

            if endpoint is None:
                raise SandboxUnavailableError(
                    f"Timed out waiting for SandboxClaim {claim_name} to become ready"
                )

            await self._runner.claim(endpoint, runner_token, str(sandbox_id))
        except Exception:
            try:
                await self._delete_claim(custom_api, claim_name)
            except Exception:
                pass
            raise

        now = datetime.now(timezone.utc)
        handle = SandboxHandle(
            sandbox_id=sandbox_id,
            room_id=room_id,
            chat_id=chat_id,
            user_subject=user_subject,
            session_id=session_id,
            backend="k8s_agent_sandbox",
            pod_or_container_id=claim_name,
            runner_endpoint=endpoint,
            runner_token=runner_token,
            created_at=now,
            last_active_at=now,
            idle_expires_at=now + timedelta(minutes=self.config.idle_timeout_minutes),
            max_expires_at=now + timedelta(minutes=self.config.max_lifetime_minutes),
            status="active",
            metadata={"namespace": self.config.namespace, "claim_name": claim_name},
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
        custom_api, _ = self._ensure_k8s_clients()
        try:
            await self._runner.terminate(handle.runner_endpoint, handle.runner_token)
        except Exception:
            pass
        try:
            await self._delete_claim(custom_api, handle.pod_or_container_id)
        finally:
            handle.status = "terminated"
            await self._store.mark_terminated(handle.sandbox_id)

    async def reap_expired(self) -> int:
        now = datetime.now(timezone.utc)
        reaped = 0
        active_handles = await self._store.list_active()
        active_claim_names: set[str] = set()

        for handle in active_handles:
            if handle.is_expired(now):
                await self.release(handle)
                reaped += 1
            else:
                active_claim_names.add(handle.pod_or_container_id)

        # Reconcile orphan SandboxClaims past max lifetime.
        custom_api, _ = self._ensure_k8s_clients()
        try:
            listed = await _call_api(
                custom_api.list_namespaced_custom_object,
                group=self.config.k8s_crd_group,
                version=self.config.k8s_crd_version,
                namespace=self.config.namespace,
                plural=self.config.k8s_crd_plural,
                label_selector=(
                    "app.kubernetes.io/managed-by=tracehound-workbench,"
                    "workbench.tracehound.io/backend=k8s_agent_sandbox"
                ),
            )
        except Exception:
            return reaped

        items = listed.get("items", []) if isinstance(listed, dict) else []
        cutoff = now - timedelta(minutes=self.config.max_lifetime_minutes)
        for item in items:
            if not isinstance(item, dict):
                continue
            meta = item.get("metadata", {})
            name = meta.get("name")
            if not name or name in active_claim_names:
                continue
            created = _parse_k8s_timestamp(meta.get("creationTimestamp"))
            if created is None or created <= cutoff:
                await self._delete_claim(custom_api, str(name))
                reaped += 1

        return reaped
