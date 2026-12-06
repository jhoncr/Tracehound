"""Shared pytest fixtures for workbench-gateway tests."""

from __future__ import annotations

from pathlib import Path

import pytest

from workbench_gateway.catalog import (
    CatalogAppConfig,
    CatalogFileSchema,
    CatalogMcpServerConfig,
    LoadedCatalog,
)
from workbench_gateway.config import GatewayConfig

WORKBENCH_ROOT = Path(__file__).resolve().parent.parent


class FakeClock:
    """Deterministic monotonic clock for rate-limit and sliding-window tests."""

    def __init__(self, start: float = 1_000_000.0) -> None:
        self.now = start

    def __call__(self) -> float:
        return self.now

    def advance(self, seconds: float) -> float:
        self.now += seconds
        return self.now


@pytest.fixture()
def fake_clock() -> FakeClock:
    return FakeClock()


@pytest.fixture()
def static_spa_dir(tmp_path: Path) -> Path:
    """Create a realistic built SPA directory including /assets/* and /pyodide-sandbox.html."""
    dist = tmp_path / "dist"
    assets = dist / "assets"
    pyodide = assets / "pyodide"
    pyodide.mkdir(parents=True)

    (dist / "index.html").write_text(
        "<!doctype html><html><body><div id='root'>AI Workbench</div></body></html>",
        encoding="utf-8",
    )
    (dist / "pyodide-sandbox.html").write_text(
        "<!doctype html><html><body>Pyodide Null-Origin Sandbox</body></html>",
        encoding="utf-8",
    )
    (assets / "main.123456.js").write_text("console.log('workbench');", encoding="utf-8")
    (pyodide / "pyodide.js").write_text("// pyodide runtime", encoding="utf-8")
    return dist


@pytest.fixture()
def sample_catalog() -> LoadedCatalog:
    return LoadedCatalog(
        CatalogFileSchema(
            app=CatalogAppConfig(
                name="AI Workbench Test",
                token_portal_url="https://tokens.corp.internal",
                token_portal_label="Get API Token",
                pyodide_base_url="/assets/pyodide/",
                default_token_ttl_days=7,
            ),
            mcp_servers=[
                CatalogMcpServerConfig(
                    id="corp-jira",
                    name="Internal Jira",
                    description="Jira read-only MCP",
                    url="https://jira-secret-internal.corp.internal/mcp",
                    auth_mode="user_bearer",
                    trust_readonly_hint=True,
                    auto_approve_tools=["search_issues"],
                ),
                CatalogMcpServerConfig(
                    id="corp-docs",
                    name="Runbooks MCP",
                    description="Runbooks MCP",
                    url="https://docs-secret-internal.corp.internal/mcp",
                    auth_mode="none",
                    trust_readonly_hint=True,
                    auto_approve_tools=["get_runbook"],
                ),
            ],
        )
    )


@pytest.fixture()
def base_config(static_spa_dir: Path) -> GatewayConfig:
    cfg = GatewayConfig()
    cfg.server.static_dir = str(static_spa_dir)
    cfg.search.provider = "none"
    return cfg
