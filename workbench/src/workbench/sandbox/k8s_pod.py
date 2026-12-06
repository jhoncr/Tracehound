"""CRD-free Kubernetes Pod SandboxManager fallback (PodSecurity `restricted`)."""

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


def _attr_or_key(obj: Any, *keys: str) -> Any:
    for key in keys:
        if isinstance(obj, dict) and key in obj:
            return obj[key]
        if hasattr(obj, key):
            return getattr(obj, key)
    return None


def _parse_timestamp(value: Any) -> datetime | None:
    if isinstance(value, datetime):
        return value if value.tzinfo else value.replace(tzinfo=timezone.utc)
    if isinstance(value, str) and value:
        try:
            return datetime.fromisoformat(value.replace("Z", "+00:00"))
        except ValueError:
            return None
    return None


class K8sPodSandboxManager:
    """CRD-free fallback managing hardened plain Kubernetes Pods directly.

    Security invariants (TRD §7.4):
    - PodSecurity `restricted`: `runAsNonRoot: true`, `runAsUser: 10001`, `runAsGroup: 10001`,
      `readOnlyRootFilesystem: true`, `allowPrivilegeEscalation: false`, `capabilities.drop: [ALL]`,
      `seccompProfile.type: RuntimeDefault`.
    - `automountServiceAccountToken: false`, `enableServiceLinks: false`,
      `hostNetwork/hostPID/hostIPC: false`.
    - Optional `runtimeClassName` (e.g. `gvisor` / `kata`).
    - Zero secrets in Pod env; ephemeral token injected in memory via one-shot `/v1/claim`.
    - Always deletes Pod on release (never recycled back to warm pool).
    """

    def __init__(
        self,
        config: SandboxConfig,
        *,
        runner_client: RunnerClient | None = None,
        session_store: SandboxSessionStore | None = None,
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
        self._core_api = core_v1_api

    async def aclose(self) -> None:
        if self._owns_runner:
            await self._runner.aclose()

    def _ensure_core_api(self) -> Any:
        if self._core_api is not None:
            return self._core_api
        try:
            from kubernetes import client as k8s_client  # type: ignore[import-not-found]
            from kubernetes import config as k8s_config
        except ImportError as exc:
            raise SandboxUnavailableError(
                "The 'kubernetes' package is required for the k8s_pod backend"
            ) from exc

        try:
            k8s_config.load_incluster_config()
        except Exception:
            k8s_config.load_kube_config()
        self._core_api = k8s_client.CoreV1Api()
        return self._core_api

    def build_pod_manifest(
        self,
        *,
        pod_name: str,
        pool_state: str = "active",
        sandbox_id: UUID | None = None,
        room_id: UUID | None = None,
        user_subject: str | None = None,
    ) -> dict[str, Any]:
        labels: dict[str, str] = {
            "app.kubernetes.io/name": "workbench-sandbox",
            "app.kubernetes.io/managed-by": "tracehound-workbench",
            "workbench.tracehound.io/backend": "k8s_pod",
            "workbench.tracehound.io/pool-state": pool_state,
        }
        if sandbox_id is not None:
            labels["workbench.tracehound.io/sandbox-id"] = str(sandbox_id)
        if room_id is not None:
            labels["workbench.tracehound.io/room-id"] = str(room_id)
        if user_subject is not None:
            labels["workbench.tracehound.io/user-hash"] = _hash_user(user_subject)

        probe_scheme = "HTTPS" if self.config.sandbox_server_cert_secret else "HTTP"
        env_vars: list[dict[str, str]] = []
        volume_mounts: list[dict[str, Any]] = [
            {"name": "workspace", "mountPath": "/workspace"},
            {"name": "tmp", "mountPath": "/tmp"},
        ]
        volumes: list[dict[str, Any]] = [
            {"name": "workspace", "emptyDir": {"sizeLimit": "2Gi"}},
            {"name": "tmp", "emptyDir": {"sizeLimit": "512Mi"}},
        ]
        if self.config.sandbox_server_cert_secret:
            env_vars.extend(
                [
                    {
                        "name": "SANDBOX_TLS_CERT_PATH",
                        "value": "/etc/sandbox/certs/server/tls.crt",
                    },
                    {
                        "name": "SANDBOX_TLS_KEY_PATH",
                        "value": "/etc/sandbox/certs/server/tls.key",
                    },
                ]
            )
            volume_mounts.append(
                {
                    "name": "sandbox-server-cert",
                    "mountPath": "/etc/sandbox/certs/server",
                    "readOnly": True,
                }
            )
            volumes.append(
                {
                    "name": "sandbox-server-cert",
                    "secret": {
                        "secretName": self.config.sandbox_server_cert_secret,
                        "defaultMode": 0o400,
                    },
                }
            )
        if self.config.sandbox_client_ca_configmap:
            env_vars.append(
                {
                    "name": "SANDBOX_TLS_CLIENT_CA_PATH",
                    "value": "/etc/sandbox/certs/client-ca/ca.crt",
                }
            )
            volume_mounts.append(
                {
                    "name": "sandbox-client-ca",
                    "mountPath": "/etc/sandbox/certs/client-ca",
                    "readOnly": True,
                }
            )
            volumes.append(
                {
                    "name": "sandbox-client-ca",
                    "configMap": {
                        "name": self.config.sandbox_client_ca_configmap,
                        "defaultMode": 0o444,
                    },
                }
            )

        pod_spec: dict[str, Any] = {
            "restartPolicy": "Never",
            "automountServiceAccountToken": False,
            "enableServiceLinks": False,
            "hostNetwork": False,
            "hostPID": False,
            "hostIPC": False,
            "securityContext": {
                "runAsNonRoot": True,
                "runAsUser": 10001,
                "runAsGroup": 10001,
                "fsGroup": 10001,
                "seccompProfile": {"type": "RuntimeDefault"},
            },
            "containers": [
                {
                    "name": "sandbox-runner",
                    "image": self.config.image,
                    "ports": [
                        {
                            "name": "runner",
                            "containerPort": self.config.runner_port,
                            "protocol": "TCP",
                        }
                    ],
                    "env": env_vars,
                    "securityContext": {
                        "allowPrivilegeEscalation": False,
                        "readOnlyRootFilesystem": True,
                        "runAsNonRoot": True,
                        "runAsUser": 10001,
                        "runAsGroup": 10001,
                        "capabilities": {"drop": ["ALL"]},
                    },
                    "resources": {
                        "requests": {"cpu": "250m", "memory": "256Mi"},
                        "limits": {
                            "cpu": "2",
                            "memory": "2Gi",
                            "ephemeral-storage": "2Gi",
                        },
                    },
                    "volumeMounts": volume_mounts,
                    "readinessProbe": {
                        "httpGet": {
                            "path": "/healthz",
                            "port": self.config.runner_port,
                            "scheme": probe_scheme,
                        },
                        "initialDelaySeconds": 1,
                        "periodSeconds": 2,
                    },
                    "livenessProbe": {
                        "httpGet": {
                            "path": "/healthz",
                            "port": self.config.runner_port,
                            "scheme": probe_scheme,
                        },
                        "initialDelaySeconds": 5,
                        "periodSeconds": 10,
                    },
                }
            ],
            "volumes": volumes,
        }
        if self.config.runtime_class:
            pod_spec["runtimeClassName"] = self.config.runtime_class

        return {
            "apiVersion": "v1",
            "kind": "Pod",
            "metadata": {
                "name": pod_name,
                "namespace": self.config.namespace,
                "labels": labels,
            },
            "spec": pod_spec,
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

    @staticmethod
    def _extract_ready_pod_ip(pod: Any) -> str | None:
        status = _attr_or_key(pod, "status")
        if status is None:
            return None
        phase = _attr_or_key(status, "phase")
        pod_ip = _attr_or_key(status, "pod_ip", "podIP")
        if phase != "Running" or not pod_ip:
            return None
        conditions = _attr_or_key(status, "conditions") or []
        for cond in conditions:
            cond_type = _attr_or_key(cond, "type")
            cond_status = _attr_or_key(cond, "status")
            if cond_type == "Ready" and str(cond_status).lower() == "true":
                return str(pod_ip)
        return None

    async def _try_claim_warm_pod(
        self,
        core_api: Any,
        *,
        sandbox_id: UUID,
        room_id: UUID,
        user_subject: str,
    ) -> tuple[str, str] | None:
        try:
            listed = await _call_api(
                core_api.list_namespaced_pod,
                namespace=self.config.namespace,
                label_selector=(
                    "app.kubernetes.io/managed-by=tracehound-workbench,"
                    "workbench.tracehound.io/backend=k8s_pod,"
                    "workbench.tracehound.io/pool-state=warm"
                ),
            )
        except Exception:
            return None

        items = _attr_or_key(listed, "items") or []
        for pod in items:
            pod_ip = self._extract_ready_pod_ip(pod)
            if not pod_ip:
                continue
            meta = _attr_or_key(pod, "metadata")
            pod_name = _attr_or_key(meta, "name")
            rv = _attr_or_key(meta, "resource_version", "resourceVersion")
            if not pod_name:
                continue
            patch_body: dict[str, Any] = {
                "metadata": {
                    "labels": {
                        "workbench.tracehound.io/pool-state": "active",
                        "workbench.tracehound.io/sandbox-id": str(sandbox_id),
                        "workbench.tracehound.io/room-id": str(room_id),
                        "workbench.tracehound.io/user-hash": _hash_user(user_subject),
                    }
                }
            }
            if rv is not None:
                patch_body["metadata"]["resourceVersion"] = str(rv)
            try:
                await _call_api(
                    core_api.patch_namespaced_pod,
                    name=str(pod_name),
                    namespace=self.config.namespace,
                    body=patch_body,
                )
                return str(pod_name), pod_ip
            except Exception as exc:
                if getattr(exc, "status", None) == 409:
                    continue
                raise
        return None

    async def _delete_pod(self, core_api: Any, pod_name: str) -> None:
        try:
            await _call_api(
                core_api.delete_namespaced_pod,
                name=pod_name,
                namespace=self.config.namespace,
                grace_period_seconds=5,
            )
        except Exception as exc:
            if getattr(exc, "status", None) != 404:
                raise

    async def claim(
        self,
        room_id: UUID,
        chat_id: UUID,
        user_subject: str,
        session_id: UUID | None,
    ) -> SandboxHandle:
        await self._check_quotas(user_subject)
        core_api = self._ensure_core_api()

        sandbox_id = uuid4()
        runner_token = secrets.token_urlsafe(32)
        claimed_warm = await self._try_claim_warm_pod(
            core_api,
            sandbox_id=sandbox_id,
            room_id=room_id,
            user_subject=user_subject,
        )

        if claimed_warm is not None:
            pod_name, pod_ip = claimed_warm
        else:
            pod_name = f"wb-sb-{sandbox_id.hex[:12]}"
            manifest = self.build_pod_manifest(
                pod_name=pod_name,
                pool_state="active",
                sandbox_id=sandbox_id,
                room_id=room_id,
                user_subject=user_subject,
            )
            await _call_api(
                core_api.create_namespaced_pod,
                namespace=self.config.namespace,
                body=manifest,
            )
            pod_ip = ""
            deadline = (
                asyncio.get_running_loop().time() + self.config.claim_ready_timeout_seconds
            )
            try:
                while asyncio.get_running_loop().time() < deadline:
                    pod = await _call_api(
                        core_api.read_namespaced_pod,
                        name=pod_name,
                        namespace=self.config.namespace,
                    )
                    ready_ip = self._extract_ready_pod_ip(pod)
                    if ready_ip:
                        pod_ip = ready_ip
                        break
                    await asyncio.sleep(self.config.claim_poll_interval_seconds)
                if not pod_ip:
                    raise SandboxUnavailableError(
                        f"Timed out waiting for Pod {pod_name} to become Ready"
                    )
            except Exception:
                try:
                    await self._delete_pod(core_api, pod_name)
                except Exception:
                    pass
                raise

        scheme = "https" if self.config.uses_mtls else "http"
        endpoint = f"{scheme}://{pod_ip}:{self.config.runner_port}"
        try:
            await self._runner.claim(endpoint, runner_token, str(sandbox_id))
        except Exception:
            try:
                await self._delete_pod(core_api, pod_name)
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
            backend="k8s_pod",
            pod_or_container_id=pod_name,
            runner_endpoint=endpoint,
            runner_token=runner_token,
            created_at=now,
            last_active_at=now,
            idle_expires_at=now + timedelta(minutes=self.config.idle_timeout_minutes),
            max_expires_at=now + timedelta(minutes=self.config.max_lifetime_minutes),
            status="active",
            metadata={"namespace": self.config.namespace, "pod_name": pod_name},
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
        core_api = self._ensure_core_api()
        try:
            await self._runner.terminate(handle.runner_endpoint, handle.runner_token)
        except Exception:
            pass
        try:
            await self._delete_pod(core_api, handle.pod_or_container_id)
        finally:
            handle.status = "terminated"
            await self._store.mark_terminated(handle.sandbox_id)

    async def reap_expired(self) -> int:
        now = datetime.now(timezone.utc)
        reaped = 0
        active_handles = await self._store.list_active()
        active_pod_names: set[str] = set()

        for handle in active_handles:
            if handle.is_expired(now):
                await self.release(handle)
                reaped += 1
            else:
                active_pod_names.add(handle.pod_or_container_id)

        core_api = self._ensure_core_api()
        try:
            listed = await _call_api(
                core_api.list_namespaced_pod,
                namespace=self.config.namespace,
                label_selector=(
                    "app.kubernetes.io/managed-by=tracehound-workbench,"
                    "workbench.tracehound.io/backend=k8s_pod,"
                    "workbench.tracehound.io/pool-state=active"
                ),
            )
        except Exception:
            return reaped

        items = _attr_or_key(listed, "items") or []
        cutoff = now - timedelta(minutes=self.config.max_lifetime_minutes)
        for pod in items:
            meta = _attr_or_key(pod, "metadata")
            name = _attr_or_key(meta, "name")
            if not name or str(name) in active_pod_names:
                continue
            created = _parse_timestamp(
                _attr_or_key(meta, "creation_timestamp", "creationTimestamp")
            )
            if created is None or created <= cutoff:
                await self._delete_pod(core_api, str(name))
                reaped += 1

        return reaped
