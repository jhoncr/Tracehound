"""Factory for constructing the configured Workbench SandboxManager backend."""

from __future__ import annotations

from typing import Any

import httpx

from workbench.sandbox.docker_local import DockerLocalSandboxManager
from workbench.sandbox.k8s_agent_sandbox import K8sAgentSandboxManager
from workbench.sandbox.k8s_pod import K8sPodSandboxManager
from workbench.sandbox.protocol import (
    SandboxConfig,
    SandboxManager,
    SandboxSessionStore,
)
from workbench.sandbox.runner_client import RunnerClient


def build_sandbox_manager(
    config: SandboxConfig | Any,
    *,
    environment: str = "development",
    runner_client: RunnerClient | None = None,
    session_store: SandboxSessionStore | None = None,
    custom_objects_api: Any | None = None,
    core_v1_api: Any | None = None,
    docker_client: httpx.AsyncClient | None = None,
) -> SandboxManager:
    """Instantiate the configured SandboxManager (`k8s_agent_sandbox` | `k8s_pod` | `docker`).

    Enforces TRD §4.5 production guardrail: `sandbox.backend == "docker"` is rejected
    in production unless `sandbox.allow_docker_in_prod` is explicitly `True`.
    """
    cfg = SandboxConfig.from_obj(config)

    if environment == "production" and cfg.backend == "docker" and not cfg.allow_docker_in_prod:
        raise ValueError(
            "sandbox.backend='docker' is not allowed when environment='production' "
            "unless sandbox.allow_docker_in_prod=True"
        )

    if cfg.backend == "k8s_agent_sandbox":
        return K8sAgentSandboxManager(
            cfg,
            runner_client=runner_client,
            session_store=session_store,
            custom_objects_api=custom_objects_api,
            core_v1_api=core_v1_api,
        )

    if cfg.backend == "k8s_pod":
        return K8sPodSandboxManager(
            cfg,
            runner_client=runner_client,
            session_store=session_store,
            core_v1_api=core_v1_api,
        )

    if cfg.backend == "docker":
        return DockerLocalSandboxManager(
            cfg,
            runner_client=runner_client,
            session_store=session_store,
            docker_client=docker_client,
        )

    raise ValueError(f"Unsupported sandbox backend: {cfg.backend!r}")
