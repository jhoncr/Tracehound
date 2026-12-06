"""Tests for config loading, ${VAR:-default} interpolation, catalog projection, and isolation."""

from __future__ import annotations

import ast
from pathlib import Path

import httpx
import pytest

from workbench_gateway.app import create_app
from workbench_gateway.catalog import LoadedCatalog, load_catalog
from workbench_gateway.cli import build_parser
from workbench_gateway.config import (
    GatewayConfig,
    interpolate_env_str,
    load_gateway_config,
)

WORKBENCH_ROOT = Path(__file__).resolve().parent.parent


def test_interpolate_env_str_variants() -> None:
    env = {"SET_VAL": "prod", "EMPTY_VAL": "", "COLON_VAL": "https://a:8443/x:y"}
    assert interpolate_env_str("${SET_VAL:-fallback}", env) == "prod"
    assert interpolate_env_str("${EMPTY_VAL:-fallback}", env) == "fallback"
    assert interpolate_env_str("${UNSET_VAL:-fallback}", env) == "fallback"
    # POSIX '-' uses default only when unset (empty stays empty).
    assert interpolate_env_str("${EMPTY_VAL-fallback}", env) == ""
    assert interpolate_env_str("${UNSET_VAL-fallback}", env) == "fallback"
    assert interpolate_env_str("${COLON_VAL:-default}", env) == "https://a:8443/x:y"
    assert interpolate_env_str("${UNSET_VAL}", env) == ""


def test_load_real_gateway_yaml_defaults_and_overrides() -> None:
    gw_yaml = WORKBENCH_ROOT / "config" / "gateway.yaml"
    cfg_default = load_gateway_config(gw_yaml, env={})
    assert cfg_default.server.host == "0.0.0.0"
    assert cfg_default.server.port == 8080
    assert cfg_default.server.json_logs is True
    assert cfg_default.llm.max_body_bytes == 20_971_520
    assert cfg_default.llm.max_connections == 200
    assert cfg_default.llm.max_keepalive_connections == 50
    assert cfg_default.llm.connect_timeout_seconds == 10.0
    assert cfg_default.llm.read_timeout_seconds == 240.0
    assert cfg_default.search.provider == "tracehound"
    assert cfg_default.search.max_body_bytes == 262_144
    assert cfg_default.search.auth.mode == "none"
    assert cfg_default.mcp.allow_custom_urls is False
    assert cfg_default.mcp.require_https is True
    assert cfg_default.mcp.allowed_domains == ["*.corp.internal"]
    assert cfg_default.mcp.allowed_ports == [443]
    assert "10.96.0.0/12" in cfg_default.mcp.blocked_cidrs
    assert cfg_default.security.trust_x_forwarded_for is False

    cfg_override = load_gateway_config(
        gw_yaml,
        env={
            "WORKBENCH_PORT": "9090",
            "WORKBENCH_JSON_LOGS": "false",
            "WORKBENCH_SEARCH_PROVIDER": "none",
            "WORKBENCH_SEARCH_BASE_URL": "http://10.22.33.44:8000/",
            "WORKBENCH_SEARCH_AUTH_MODE": "static_api_key",
            "WORKBENCH_SEARCH_API_KEY": "secret:with:colons#and'quotes",
            "WORKBENCH_MCP_ALLOW_CUSTOM_URLS": "true",
            "WORKBENCH_TRUST_XFF": "true",
            "WORKBENCH_RATE_LIMIT_IP_RPM": "300",
        },
    )
    assert cfg_override.server.port == 9090
    assert cfg_override.server.json_logs is False
    assert cfg_override.search.provider == "none"
    assert cfg_override.search.base_url == "http://10.22.33.44:8000"
    assert cfg_override.search.auth.mode == "static_api_key"
    assert cfg_override.search.auth.api_key == "secret:with:colons#and'quotes"
    assert cfg_override.mcp.allow_custom_urls is True
    assert cfg_override.security.trust_x_forwarded_for is True
    assert cfg_override.security.rate_limit_rpm_per_ip == 300


def test_load_missing_explicit_config_raises(tmp_path: Path) -> None:
    with pytest.raises(FileNotFoundError):
        load_gateway_config(tmp_path / "does-not-exist.yaml")


def test_load_real_catalog_yaml_never_exposes_mcp_urls() -> None:
    cat_yaml = WORKBENCH_ROOT / "config" / "catalog.yaml"
    loaded = load_catalog(
        cat_yaml,
        env={"WORKBENCH_MCP_JIRA_URL": "https://secret-jira-internal.corp.internal/mcp"},
    )
    assert loaded.get_mcp_server("corp-jira-readonly") is not None
    assert (
        loaded.get_mcp_server("corp-jira-readonly").url  # type: ignore[union-attr]
        == "https://secret-jira-internal.corp.internal/mcp"
    )

    cfg = GatewayConfig()
    public = loaded.to_public_response(cfg.mcp)
    dumped = public.model_dump()
    assert dumped["mcp_policy"] == {
        "allow_custom_urls": False,
        "allowed_domains": ["*.corp.internal"],
        "allowed_ports": [443],
        "require_https": True,
    }
    assert len(dumped["mcp_servers"]) >= 2
    for server in dumped["mcp_servers"]:
        assert "url" not in server
    assert "secret-jira-internal.corp.internal" not in public.model_dump_json()
    assert "docs-mcp.corp.internal" not in public.model_dump_json()


@pytest.mark.asyncio
async def test_catalog_endpoint_omits_urls_and_includes_policy(
    base_config: GatewayConfig,
    sample_catalog: LoadedCatalog,
) -> None:
    app = create_app(config=base_config, catalog=sample_catalog, configure_structlog=False)
    transport = httpx.ASGITransport(app=app)
    async with httpx.AsyncClient(
        transport=transport, base_url="https://workbench.corp.internal"
    ) as client:
        resp = await client.get("/gw/catalog")
    assert resp.status_code == 200
    body = resp.json()
    assert body["app"]["name"] == "AI Workbench Test"
    assert body["mcp_policy"]["allow_custom_urls"] is False
    assert body["mcp_policy"]["allowed_domains"] == ["*.corp.internal"]
    assert body["mcp_policy"]["allowed_ports"] == [443]
    assert body["mcp_policy"]["require_https"] is True
    assert len(body["mcp_servers"]) == 2
    for srv in body["mcp_servers"]:
        assert "url" not in srv
    assert "jira-secret-internal" not in resp.text


def test_gateway_has_zero_tracehound_code_imports() -> None:
    """Workbench gateway must remain 100% decoupled from src/tracehound."""
    src_root = WORKBENCH_ROOT / "src" / "workbench_gateway"
    py_files = list(src_root.rglob("*.py"))
    assert py_files, "Expected gateway python source files"
    for py_file in py_files:
        tree = ast.parse(py_file.read_text(encoding="utf-8"), filename=str(py_file))
        for node in ast.walk(tree):
            if isinstance(node, ast.Import):
                for alias in node.names:
                    assert not alias.name.startswith("tracehound"), (
                        f"Forbidden tracehound import in {py_file}: {alias.name}"
                    )
            elif isinstance(node, ast.ImportFrom):
                mod = node.module or ""
                assert not mod.startswith("tracehound"), (
                    f"Forbidden tracehound import in {py_file}: {mod}"
                )


def test_cli_parser_accepts_expected_flags() -> None:
    parser = build_parser()
    args = parser.parse_args(
        ["--config", "config/gateway.yaml", "--host", "127.0.0.1", "--port", "8888", "--log-level", "DEBUG"]
    )
    assert args.config == "config/gateway.yaml"
    assert args.host == "127.0.0.1"
    assert args.port == 8888
    assert args.log_level == "DEBUG"
