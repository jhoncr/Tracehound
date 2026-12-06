"""Validation tests for AI Workbench (Local-First Fast-GTM Edition) infra & manifests.

Since `helm` and a live Docker daemon may not be available in every CI/dev
environment, this suite validates:
  1. `workbench/scripts/fetch-pyodide-assets.sh` permissions, bash syntax,
     deterministic package list (`numpy`, `pandas`, `matplotlib`, `pillow`,
     `pypdf`, `openpyxl`), SHA-256 verification, and `--dry-run` execution.
  2. `workbench/Dockerfile` multi-stage structure (`node:22-slim` -> `python:3.12-slim`),
     `BUNDLE_PYODIDE` / `PYODIDE_VERSION` build-args, UID 10001 non-root execution,
     `readOnlyRootFilesystem` compatibility, `/health/live` HEALTHCHECK, and uvicorn
     factory entrypoint.
  3. `workbench/deploy/docker-compose.yml`, `workbench/deploy/Caddyfile`, and
     `workbench/deploy/.env.example`: single standalone `workbench-gateway`
     container (`mem_limit: 512m`, `read_only: true`, `/tmp` tmpfs), optional
     `tls-proxy` Caddy HTTPS profile, and zero DB/S3/Qdrant/Tracehound coupling.
  4. `workbench/deploy/helm/ai-workbench/` Chart/values YAML validity, template
     syntax, and full rendered Kubernetes YAML validation (default, production,
     and feature toggles) enforcing every security and decoupling invariant.
  5. Operator documentation (`workbench/README.md` & Helm `README.md`).
"""

from __future__ import annotations

import copy
import hashlib
import os
import re
import subprocess
from pathlib import Path
from typing import Any

import pytest
import yaml

WORKBENCH_ROOT = Path(__file__).resolve().parents[1]
DOCKERFILE_PATH = WORKBENCH_ROOT / "Dockerfile"
FETCH_PYODIDE_SCRIPT = WORKBENCH_ROOT / "scripts" / "fetch-pyodide-assets.sh"
DEPLOY_DIR = WORKBENCH_ROOT / "deploy"
COMPOSE_PATH = DEPLOY_DIR / "docker-compose.yml"
CADDYFILE_PATH = DEPLOY_DIR / "Caddyfile"
ENV_EXAMPLE_PATH = DEPLOY_DIR / ".env.example"
HELM_DIR = DEPLOY_DIR / "helm" / "ai-workbench"
TEMPLATES_DIR = HELM_DIR / "templates"
README_PATH = WORKBENCH_ROOT / "README.md"
GATEWAY_CONFIG_PATH = WORKBENCH_ROOT / "config" / "gateway.yaml"
CATALOG_CONFIG_PATH = WORKBENCH_ROOT / "config" / "catalog.yaml"


# ---------------------------------------------------------------------------
# Lightweight Helm Template Renderer (supports this chart's Go/Sprig subset)
# ---------------------------------------------------------------------------

_TAG_RE = re.compile(r"\{\{(-?)\s*(.*?)\s*(-?)\}\}", re.DOTALL)


def _deep_merge(base: dict[str, Any], override: dict[str, Any]) -> dict[str, Any]:
    result = copy.deepcopy(base)
    for k, v in override.items():
        if isinstance(v, dict) and isinstance(result.get(k), dict):
            result[k] = _deep_merge(result[k], v)
        else:
            result[k] = copy.deepcopy(v)
    return result


def _is_truthy(val: Any) -> bool:
    if val is None or val is False:
        return False
    if isinstance(val, (int, float)):
        return val != 0
    if isinstance(val, (str, list, dict, tuple, set)):
        return len(val) > 0
    return True


def _split_pipes(expr: str) -> list[str]:
    parts: list[str] = []
    cur: list[str] = []
    depth = 0
    in_quote = False
    escape = False
    for ch in expr:
        if escape:
            cur.append(ch)
            escape = False
        elif ch == "\\" and in_quote:
            cur.append(ch)
            escape = True
        elif ch == '"':
            in_quote = not in_quote
            cur.append(ch)
        elif not in_quote:
            if ch == "(":
                depth += 1
                cur.append(ch)
            elif ch == ")":
                depth -= 1
                cur.append(ch)
            elif ch == "|" and depth == 0:
                parts.append("".join(cur).strip())
                cur = []
            else:
                cur.append(ch)
        else:
            cur.append(ch)
    if cur:
        parts.append("".join(cur).strip())
    return parts


def _tokenize_args(segment: str) -> list[str]:
    tokens: list[str] = []
    cur: list[str] = []
    depth = 0
    in_quote = False
    escape = False
    for ch in segment:
        if escape:
            cur.append(ch)
            escape = False
        elif ch == "\\" and in_quote:
            cur.append(ch)
            escape = True
        elif ch == '"':
            in_quote = not in_quote
            cur.append(ch)
        elif not in_quote:
            if ch == "(":
                depth += 1
                cur.append(ch)
            elif ch == ")":
                depth -= 1
                cur.append(ch)
            elif ch.isspace() and depth == 0:
                if cur:
                    tokens.append("".join(cur))
                    cur = []
            else:
                cur.append(ch)
        else:
            cur.append(ch)
    if cur:
        tokens.append("".join(cur))
    return tokens


class MiniHelmRenderer:
    """Minimal Go/Helm template renderer to parse and validate rendered YAML manifests."""

    def __init__(self, chart_dir: Path, values: dict[str, Any], release_name: str, namespace: str):
        self.chart_dir = chart_dir
        self.chart = yaml.safe_load((chart_dir / "Chart.yaml").read_text(encoding="utf-8"))
        self.root_ctx: dict[str, Any] = {
            "Values": values,
            "Chart": {
                "Name": self.chart["name"],
                "Version": self.chart["version"],
                "AppVersion": self.chart.get("appVersion", ""),
            },
            "Release": {
                "Name": release_name,
                "Namespace": namespace,
                "Service": "Helm",
            },
            "Template": {
                "BasePath": "templates",
            },
        }
        self.defines: dict[str, list[Any]] = {}
        helpers = (chart_dir / "templates" / "_helpers.tpl").read_text(encoding="utf-8")
        self._load_defines(helpers)

    def _load_defines(self, text: str) -> None:
        nodes = self._tokenize_template(text)
        idx = 0
        while idx < len(nodes):
            kind, body, _, _ = nodes[idx]
            idx += 1
            if kind == "tag" and body.startswith("define "):
                m = re.match(r'define\s+"([^"]+)"', body)
                assert m is not None
                name = m.group(1)
                ast, idx, term = self._parse_block(nodes, idx)
                assert term == "end", f"Unclosed define block: {name}"
                self.defines[name] = ast

    def _resolve_path(self, path: str, dot: Any, local_vars: dict[str, Any]) -> Any:
        if path == ".":
            return dot
        if path == "$":
            return self.root_ctx
        if path.startswith("$."):
            cur: Any = self.root_ctx
            parts = path[2:].split(".")
        elif path.startswith("$"):
            parts = path.split(".")
            cur = local_vars.get(parts[0])
            parts = parts[1:]
        elif path.startswith("."):
            cur = dot
            parts = path[1:].split(".")
        else:
            return path
        for part in parts:
            if isinstance(cur, dict) and part in cur:
                cur = cur[part]
            else:
                return None
        return cur

    def _eval_token(self, tok: str, dot: Any, local_vars: dict[str, Any]) -> Any:
        if tok.startswith('"') and tok.endswith('"'):
            return tok[1:-1]
        if tok.startswith("(") and tok.endswith(")"):
            return self._eval_expr(tok[1:-1].strip(), dot, local_vars)
        if tok == "true":
            return True
        if tok == "false":
            return False
        if re.fullmatch(r"-?\d+", tok):
            return int(tok)
        if tok.startswith(".") or tok.startswith("$"):
            return self._resolve_path(tok, dot, local_vars)
        return tok

    def _call_func(
        self,
        fn: str,
        args: list[Any],
        dot: Any,
        local_vars: dict[str, Any],
    ) -> Any:
        if fn == "default":
            default_val, val = args[0], args[1] if len(args) > 1 else None
            return val if _is_truthy(val) else default_val
        if fn == "quote":
            val = "" if args[0] is None else str(args[0])
            escaped = val.replace("\\", "\\\\").replace('"', '\\"')
            return f'"{escaped}"'
        if fn == "trunc":
            limit, s = int(args[0]), str(args[1])
            return s[:limit]
        if fn == "trimSuffix":
            suffix, s = str(args[0]), str(args[1])
            return s[: -len(suffix)] if s.endswith(suffix) else s
        if fn == "replace":
            old, new, s = str(args[0]), str(args[1]), str(args[2])
            return s.replace(old, new)
        if fn == "contains":
            substr, s = str(args[0]), str(args[1])
            return substr in s
        if fn == "printf":
            fmt = str(args[0])
            return fmt % tuple(args[1:])
        if fn == "print":
            return "".join("" if a is None else str(a) for a in args)
        if fn == "sha256sum":
            return hashlib.sha256(str(args[0]).encode("utf-8")).hexdigest()
        if fn == "include":
            target = str(args[0])
            ctx = args[1] if len(args) > 1 else dot
            if target in self.defines:
                return self._exec_ast(self.defines[target], ctx, {})
            tpl_path = self.chart_dir / target
            if tpl_path.exists():
                return self._render(tpl_path.read_text(encoding="utf-8"), ctx, {})
            raise KeyError(f"Unknown include target: {target}")
        if fn == "toYaml":
            data = args[0]
            if data is None:
                return ""
            return yaml.safe_dump(data, sort_keys=False).rstrip("\n")
        if fn == "nindent":
            spaces = int(args[0])
            text = "" if args[1] is None else str(args[1])
            pad = " " * spaces
            return "\n" + "\n".join(pad + line if line else "" for line in text.split("\n"))
        if fn == "eq":
            return args[0] == args[1]
        if fn == "ne":
            return args[0] != args[1]
        if fn == "not":
            return not _is_truthy(args[0])
        if fn == "and":
            return all(_is_truthy(a) for a in args)
        if fn == "or":
            return any(_is_truthy(a) for a in args)
        if fn == "hasKey":
            return isinstance(args[0], dict) and args[1] in args[0]
        if fn == "dict":
            res: dict[str, Any] = {}
            for i in range(0, len(args), 2):
                res[args[i]] = args[i + 1]
            return res
        if fn == "deepCopy":
            return copy.deepcopy(args[0])
        if fn == "merge":
            dst = copy.deepcopy(args[0])
            src = args[1]
            for k, v in src.items():
                if k not in dst:
                    dst[k] = copy.deepcopy(v)
            return dst
        if fn == "set":
            args[0][args[1]] = args[2]
            return args[0]
        if fn == "list":
            return list(args)
        raise ValueError(f"Unsupported Helm function in test renderer: {fn}({args!r})")

    def _eval_expr(self, expr: str, dot: Any, local_vars: dict[str, Any]) -> Any:
        if ":=" in expr:
            lhs, rhs = expr.split(":=", 1)
            val = self._eval_expr(rhs.strip(), dot, local_vars)
            local_vars[lhs.strip()] = val
            return ""
        segments = _split_pipes(expr)
        piped_val: Any = None
        has_piped = False
        for seg in segments:
            tokens = _tokenize_args(seg)
            if not tokens:
                continue
            head = tokens[0]
            if len(tokens) == 1 and not has_piped and head not in {"dict", "list"}:
                piped_val = self._eval_token(head, dot, local_vars)
                has_piped = True
                continue
            eval_args = [self._eval_token(t, dot, local_vars) for t in tokens[1:]]
            if has_piped:
                eval_args.append(piped_val)
            piped_val = self._call_func(head, eval_args, dot, local_vars)
            has_piped = True
        return piped_val

    def _tokenize_template(self, text: str) -> list[tuple[str, str, bool, bool]]:
        nodes: list[tuple[str, str, bool, bool]] = []
        pos = 0
        for m in _TAG_RE.finditer(text):
            if m.start() > pos:
                nodes.append(("text", text[pos : m.start()], False, False))
            trim_left = m.group(1) == "-"
            body = m.group(2).strip()
            trim_right = m.group(3) == "-"
            if body.startswith("/*") and body.endswith("*/"):
                nodes.append(("comment", "", trim_left, trim_right))
            else:
                nodes.append(("tag", body, trim_left, trim_right))
            pos = m.end()
        if pos < len(text):
            nodes.append(("text", text[pos:], False, False))

        for i, (kind, _content, trim_left, trim_right) in enumerate(nodes):
            if kind in ("tag", "comment"):
                if trim_left and i > 0 and nodes[i - 1][0] == "text":
                    prev = nodes[i - 1]
                    nodes[i - 1] = ("text", prev[1].rstrip(" \t\r\n"), prev[2], prev[3])
                if trim_right and i + 1 < len(nodes) and nodes[i + 1][0] == "text":
                    nxt = nodes[i + 1]
                    nodes[i + 1] = ("text", nxt[1].lstrip(" \t\r\n"), nxt[2], nxt[3])
        return nodes

    def _parse_block(
        self,
        nodes: list[tuple[str, str, bool, bool]],
        idx: int,
    ) -> tuple[list[Any], int, str | None]:
        ast: list[Any] = []
        while idx < len(nodes):
            kind, body, _, _ = nodes[idx]
            idx += 1
            if kind == "comment":
                continue
            if kind == "text":
                ast.append(("text", body))
                continue
            if body == "end":
                return ast, idx, "end"
            if body == "else":
                return ast, idx, "else"
            if body.startswith("else if "):
                return ast, idx, body
            if body.startswith("if "):
                branches: list[tuple[str | None, list[Any]]] = []
                cond: str | None = body[3:].strip()
                while True:
                    branch_ast, idx, term = self._parse_block(nodes, idx)
                    branches.append((cond, branch_ast))
                    if term == "end":
                        break
                    if term == "else":
                        else_ast, idx, term2 = self._parse_block(nodes, idx)
                        assert term2 == "end"
                        branches.append((None, else_ast))
                        break
                    if term and term.startswith("else if "):
                        cond = term[8:].strip()
                        continue
                    raise SyntaxError(f"Unclosed if block: {body}")
                ast.append(("if", branches))
            elif body.startswith("with "):
                expr = body[5:].strip()
                then_ast, idx, term = self._parse_block(nodes, idx)
                with_else_ast: list[Any] = []
                if term == "else":
                    with_else_ast, idx, term = self._parse_block(nodes, idx)
                assert term == "end"
                ast.append(("with", expr, then_ast, with_else_ast))
            elif body.startswith("range "):
                expr = body[6:].strip()
                loop_ast, idx, term = self._parse_block(nodes, idx)
                assert term == "end"
                ast.append(("range", expr, loop_ast))
            else:
                ast.append(("expr", body))
        return ast, idx, None

    def _exec_ast(self, ast: list[Any], dot: Any, local_vars: dict[str, Any]) -> str:
        out: list[str] = []
        for node in ast:
            ntype = node[0]
            if ntype == "text":
                out.append(node[1])
            elif ntype == "expr":
                val = self._eval_expr(node[1], dot, local_vars)
                if val is not None and val != "":
                    if isinstance(val, bool):
                        out.append("true" if val else "false")
                    else:
                        out.append(str(val))
            elif ntype == "if":
                for cond, branch_ast in node[1]:
                    if cond is None or _is_truthy(self._eval_expr(cond, dot, local_vars)):
                        out.append(self._exec_ast(branch_ast, dot, local_vars))
                        break
            elif ntype == "with":
                val = self._eval_expr(node[1], dot, local_vars)
                if _is_truthy(val):
                    out.append(self._exec_ast(node[2], val, dict(local_vars)))
                elif node[3]:
                    out.append(self._exec_ast(node[3], dot, local_vars))
            elif ntype == "range":
                spec = node[1]
                k_var: str | None = None
                v_var: str | None = None
                if ":=" in spec:
                    lhs, rhs = spec.split(":=", 1)
                    vars_part = [v.strip() for v in lhs.split(",")]
                    if len(vars_part) == 2:
                        k_var, v_var = vars_part
                    else:
                        v_var = vars_part[0]
                    iterable = self._eval_expr(rhs.strip(), dot, local_vars)
                else:
                    iterable = self._eval_expr(spec, dot, local_vars)
                if isinstance(iterable, dict):
                    for k, v in iterable.items():
                        child_vars = dict(local_vars)
                        if k_var:
                            child_vars[k_var] = k
                        if v_var:
                            child_vars[v_var] = v
                        out.append(self._exec_ast(node[2], v, child_vars))
                elif isinstance(iterable, list):
                    for idx_val, v in enumerate(iterable):
                        child_vars = dict(local_vars)
                        if k_var:
                            child_vars[k_var] = idx_val
                        if v_var:
                            child_vars[v_var] = v
                        out.append(self._exec_ast(node[2], v, child_vars))
        return "".join(out)

    def _render(self, template_text: str, dot: Any, local_vars: dict[str, Any]) -> str:
        nodes = self._tokenize_template(template_text)
        ast, _, _ = self._parse_block(nodes, 0)
        return self._exec_ast(ast, dot, local_vars)

    def render_template(self, template_name: str) -> list[dict[str, Any]]:
        raw = (self.chart_dir / "templates" / template_name).read_text(encoding="utf-8")
        rendered = self._render(raw, self.root_ctx, {})
        docs = [d for d in yaml.safe_load_all(rendered) if d is not None]
        return docs

    def render_all(self) -> dict[str, list[dict[str, Any]]]:
        rendered: dict[str, list[dict[str, Any]]] = {}
        for tpl in sorted((self.chart_dir / "templates").glob("*.yaml")):
            rendered[tpl.name] = self.render_template(tpl.name)
        return rendered


def _load_chart_values(prod: bool = False) -> dict[str, Any]:
    base = yaml.safe_load((HELM_DIR / "values.yaml").read_text(encoding="utf-8"))
    if not prod:
        return base
    override = yaml.safe_load((HELM_DIR / "values-production.yaml").read_text(encoding="utf-8"))
    return _deep_merge(base, override)


# Forbidden infrastructure / coupling patterns for Local-First Fast-GTM Edition
_FORBIDDEN_INFRA_TOKENS = (
    "postgres",
    "pgbouncer",
    "minio",
    "nutanix",
    "qdrant",
    "okta_bff",
    "run-worker",
    "docker-socket-proxy",
    "tracehound-workbench",
)


# ---------------------------------------------------------------------------
# 1. Self-Hosted Pyodide Asset Script Tests
# ---------------------------------------------------------------------------


def test_fetch_pyodide_script_structure_and_dry_run() -> None:
    assert FETCH_PYODIDE_SCRIPT.is_file(), "fetch-pyodide-assets.sh missing"
    assert os.access(FETCH_PYODIDE_SCRIPT, os.X_OK), "fetch-pyodide-assets.sh must be executable"

    content = FETCH_PYODIDE_SCRIPT.read_text(encoding="utf-8")
    assert content.startswith("#!/usr/bin/env bash")
    assert "set -euo pipefail" in content
    assert "0.27.4" in content
    assert "web/public/assets/pyodide" in content
    assert "sha256" in content.lower()
    assert "pyodide-lock.json" in content

    for pkg in ("numpy", "pandas", "matplotlib", "pillow", "pypdf", "openpyxl"):
        assert pkg in content, f"Missing required Pyodide package: {pkg}"

    # Verify bash syntax cleanly
    syntax = subprocess.run(
        ["bash", "-n", str(FETCH_PYODIDE_SCRIPT)],
        capture_output=True,
        text=True,
        check=False,
    )
    assert syntax.returncode == 0, f"bash -n failed: {syntax.stderr}"

    # Verify deterministic --dry-run execution
    dry_run = subprocess.run(
        [str(FETCH_PYODIDE_SCRIPT), "--dry-run"],
        capture_output=True,
        text=True,
        check=False,
    )
    assert dry_run.returncode == 0, f"--dry-run failed: {dry_run.stderr}"
    assert "web/public/assets/pyodide" in dry_run.stdout
    for pkg in ("numpy", "pandas", "matplotlib", "pillow", "pypdf", "openpyxl"):
        assert pkg in dry_run.stdout


# ---------------------------------------------------------------------------
# 2. Standalone Multi-Stage Dockerfile Validation Tests
# ---------------------------------------------------------------------------


def test_dockerfile_multistage_security_and_entrypoint() -> None:
    text = DOCKERFILE_PATH.read_text(encoding="utf-8")
    stages = {
        target: base
        for base, target in re.findall(r"^FROM\s+(\S+)\s+AS\s+(\S+)", text, re.MULTILINE)
    }

    assert len(stages) == 2, f"Expected 2-stage Dockerfile, got stages: {stages}"
    assert "web-builder" in stages
    assert "runtime" in stages
    assert stages["web-builder"] == "node:22-slim"
    assert stages["runtime"] == "python:3.12-slim"

    stage_blocks = re.split(r"(?m)^FROM\s+", text)[1:]
    by_target: dict[str, str] = {}
    for block in stage_blocks:
        m = re.match(r"\S+\s+AS\s+(\S+)", block)
        if m:
            by_target[m.group(1)] = block

    # Stage 1 checks: npm ci, npm run build, optional Pyodide build args
    builder = by_target["web-builder"]
    assert "ARG BUNDLE_PYODIDE=false" in builder
    assert "ARG PYODIDE_VERSION=0.27.4" in builder
    assert "npm ci" in builder
    assert "npm run build" in builder
    assert "dist/assets/pyodide" in builder
    assert "fetch-pyodide-assets.sh" in builder

    # Stage 2 checks: minimal gateway runtime, non-root UID 10001, read-only rootfs, healthcheck, uvicorn
    runtime = by_target["runtime"]
    assert "PYTHONDONTWRITEBYTECODE=1" in runtime
    assert "TMPDIR=/tmp" in runtime
    assert "COPY pyproject.toml" in runtime
    assert "COPY src/workbench_gateway" in runtime
    assert "COPY config/" in runtime
    assert "COPY --from=web-builder /build/web/dist ./web/dist" in runtime
    assert "pip install --no-cache-dir ." in runtime
    assert "10001" in runtime
    assert "USER 10001:10001" in runtime
    assert "EXPOSE 8080" in runtime
    assert "HEALTHCHECK" in runtime
    assert "/health/live" in runtime
    assert (
        'ENTRYPOINT ["uvicorn", "workbench_gateway.app:create_app", "--factory", '
        '"--host", "0.0.0.0", "--port", "8080"]'
    ) in runtime

    # Zero coupling to Tracehound Python source or legacy DB/S3/Qdrant infra
    lower_text = text.lower()
    assert "src/tracehound" not in lower_text
    for forbidden in _FORBIDDEN_INFRA_TOKENS:
        assert forbidden not in lower_text, f"Forbidden token {forbidden!r} in Dockerfile"


# ---------------------------------------------------------------------------
# 3. Standalone Docker Compose, Caddyfile & .env.example Tests
# ---------------------------------------------------------------------------


def test_docker_compose_standalone_and_tls_profile() -> None:
    raw = COMPOSE_PATH.read_text(encoding="utf-8")
    compose = yaml.safe_load(raw)
    services = compose["services"]

    # Default (non-profiled) stack is strictly 1 single standalone container
    default_services = [name for name, svc in services.items() if not svc.get("profiles")]
    assert default_services == ["workbench-gateway"]
    assert set(services.keys()) == {"workbench-gateway", "caddy"}

    gw = services["workbench-gateway"]
    assert gw["build"]["context"] == ".."
    assert gw["build"]["dockerfile"] == "Dockerfile"
    assert gw["mem_limit"] == "512m"
    assert gw["read_only"] is True
    assert gw["user"] == "10001:10001"
    assert gw["stop_grace_period"] == "60s"
    assert "ALL" in gw["cap_drop"]
    assert "no-new-privileges:true" in gw["security_opt"]
    assert any(str(t).startswith("/tmp") for t in gw["tmpfs"])

    volumes = [str(v) for v in gw["volumes"]]
    assert "../config/gateway.yaml:/app/config/gateway.yaml:ro" in volumes
    assert "../config/catalog.yaml:/app/config/catalog.yaml:ro" in volumes
    assert not any("docker.sock" in v for v in volumes)

    env = gw["environment"]
    assert "WORKBENCH_SEARCH_BASE_URL" in env
    assert "WORKBENCH_LLM_BASE_URL" in env
    assert "WORKBENCH_SEARCH_PROVIDER" in env
    assert "WORKBENCH_CA_BUNDLE_PATH" in env
    assert "/health/live" in " ".join(str(x) for x in gw["healthcheck"]["test"])

    # Optional tls-proxy profile using Caddyfile
    caddy = services["caddy"]
    assert caddy["profiles"] == ["tls-proxy"]
    assert caddy["read_only"] is True
    assert "./Caddyfile:/etc/caddy/Caddyfile:ro" in [str(v) for v in caddy["volumes"]]
    assert caddy["depends_on"]["workbench-gateway"]["condition"] == "service_healthy"

    # Zero Postgres, S3/MinIO, Qdrant, Okta, workers, or Tracehound network coupling
    lower_raw = raw.lower()
    assert "tracehound_default" not in lower_raw
    for forbidden in _FORBIDDEN_INFRA_TOKENS:
        assert forbidden not in lower_raw, f"Forbidden token {forbidden!r} in docker-compose.yml"


def test_caddyfile_and_env_example() -> None:
    caddyfile = CADDYFILE_PATH.read_text(encoding="utf-8")
    assert "reverse_proxy workbench-gateway:8080" in caddyfile
    assert "flush_interval -1" in caddyfile
    assert "max_size 25MB" in caddyfile
    assert "tls " in caddyfile
    assert "Strict-Transport-Security" in caddyfile
    assert "Secure Context" in caddyfile
    assert "OPFS" in caddyfile

    env_example = ENV_EXAMPLE_PATH.read_text(encoding="utf-8")
    for var in (
        "WORKBENCH_SEARCH_PROVIDER",
        "WORKBENCH_SEARCH_BASE_URL",
        "WORKBENCH_SEARCH_AUTH_MODE",
        "WORKBENCH_LLM_BASE_URL",
        "WORKBENCH_TOKEN_PORTAL_URL",
        "WORKBENCH_MCP_ALLOW_CUSTOM_URLS",
        "WORKBENCH_TRUST_XFF",
        "BUNDLE_PYODIDE",
        "PYODIDE_VERSION",
        "WORKBENCH_PUBLIC_HOST",
    ):
        assert var in env_example, f"Missing {var} in .env.example"


# ---------------------------------------------------------------------------
# 4. Independent Helm Chart Metadata, Values & Template Syntax Tests
# ---------------------------------------------------------------------------


def test_helm_chart_structure_independence_and_syntax() -> None:
    chart = yaml.safe_load((HELM_DIR / "Chart.yaml").read_text(encoding="utf-8"))
    assert chart["apiVersion"] == "v2"
    assert chart["name"] == "ai-workbench"
    assert chart["type"] == "application"
    assert not chart.get("dependencies"), "ai-workbench chart must have zero dependencies"

    required_templates = {
        "_helpers.tpl",
        "serviceaccount.yaml",
        "configmap.yaml",
        "deployment.yaml",
        "service.yaml",
        "hpa.yaml",
        "pdb.yaml",
        "networkpolicy.yaml",
        "ingress.yaml",
        "servicemonitor.yaml",
    }
    present = {p.name for p in TEMPLATES_DIR.iterdir() if p.is_file()}
    assert required_templates == present
    assert (HELM_DIR / "values.yaml").is_file()
    assert (HELM_DIR / "values-production.yaml").is_file()
    assert (HELM_DIR / "README.md").is_file()

    # Verify balanced template delimiters & zero ClusterRole / ClusterRoleBinding / forbidden infra
    for path in list(TEMPLATES_DIR.iterdir()) + [
        HELM_DIR / "Chart.yaml",
        HELM_DIR / "values.yaml",
        HELM_DIR / "values-production.yaml",
    ]:
        content = path.read_text(encoding="utf-8")
        if path.parent == TEMPLATES_DIR:
            assert content.count("{{") == content.count("}}"), f"Unbalanced braces in {path.name}"
            non_comment = "\n".join(
                line for line in content.splitlines() if not line.lstrip().startswith("#")
            )
            assert "ClusterRole" not in non_comment, f"ClusterRole forbidden in {path.name}"
        lower_content = content.lower()
        for forbidden in _FORBIDDEN_INFRA_TOKENS:
            assert forbidden not in lower_content, f"Forbidden token {forbidden!r} in {path.name}"


# ---------------------------------------------------------------------------
# 5. Rendered Helm Manifest & Security Invariant Tests
# ---------------------------------------------------------------------------


@pytest.mark.parametrize("use_prod", [False, True])
def test_helm_templates_render_valid_yaml_with_zero_legacy_infra(use_prod: bool) -> None:
    values = _load_chart_values(prod=use_prod)
    renderer = MiniHelmRenderer(HELM_DIR, values, "ai-workbench", "ai-workbench")
    rendered = renderer.render_all()

    all_docs = [doc for docs in rendered.values() for doc in docs]
    expected_min_docs = 8 if use_prod else 7
    assert len(all_docs) >= expected_min_docs

    kinds = [doc["kind"] for doc in all_docs]
    assert "Deployment" in kinds
    assert "ConfigMap" in kinds
    assert "Service" in kinds
    assert "ServiceAccount" in kinds
    assert "HorizontalPodAutoscaler" in kinds
    assert "PodDisruptionBudget" in kinds
    assert "NetworkPolicy" in kinds
    assert "Ingress" in kinds
    assert ("ServiceMonitor" in kinds) is use_prod
    assert kinds.count("Deployment") == 1, "Local-First edition must deploy exactly 1 Deployment"

    for doc in all_docs:
        assert "apiVersion" in doc
        assert "kind" in doc
        assert "metadata" in doc
        assert doc["kind"] not in {"ClusterRole", "ClusterRoleBinding", "StatefulSet", "Secret"}
        serialized = yaml.safe_dump(doc).lower()
        for forbidden in _FORBIDDEN_INFRA_TOKENS:
            assert forbidden not in serialized, (
                f"Forbidden token {forbidden!r} rendered in {doc['kind']}"
            )


def test_helm_configmap_renders_valid_gateway_and_catalog_yaml() -> None:
    values = _load_chart_values(prod=True)
    renderer = MiniHelmRenderer(HELM_DIR, values, "ai-workbench", "ai-workbench")
    cm = renderer.render_template("configmap.yaml")[0]

    assert cm["kind"] == "ConfigMap"
    assert "gateway.yaml" in cm["data"]
    assert "catalog.yaml" in cm["data"]

    rendered_gw = yaml.safe_load(cm["data"]["gateway.yaml"])
    rendered_cat = yaml.safe_load(cm["data"]["catalog.yaml"])

    # Validate top-level keys match authoritative config/gateway.yaml & config/catalog.yaml
    source_gw = yaml.safe_load(GATEWAY_CONFIG_PATH.read_text(encoding="utf-8"))
    source_cat = yaml.safe_load(CATALOG_CONFIG_PATH.read_text(encoding="utf-8"))
    assert set(rendered_gw.keys()) == set(source_gw.keys())
    assert set(rendered_cat.keys()) == set(source_cat.keys())

    assert rendered_gw["server"]["static_dir"] == "/app/web/dist"
    assert rendered_gw["server"]["catalog_path"] == "/app/config/catalog.yaml"
    assert rendered_gw["search"]["provider"] == "tracehound"
    assert rendered_gw["search"]["auth"]["mode"] == "none"
    assert rendered_gw["mcp"]["allow_custom_urls"] is False
    assert rendered_gw["mcp"]["require_https"] is True
    assert rendered_gw["mcp"]["allowed_ports"] == [443]
    assert rendered_gw["security"]["trust_x_forwarded_for"] is True
    assert len(rendered_cat["room_templates"]) >= 3
    assert len(rendered_cat["skills"]) >= 3
    assert len(rendered_cat["mcp_servers"]) >= 1


def test_helm_production_deployment_hpa_pdb_ingress_netpol_servicemonitor() -> None:
    values = _load_chart_values(prod=True)
    renderer = MiniHelmRenderer(HELM_DIR, values, "ai-workbench", "ai-workbench")
    rendered = renderer.render_all()

    # 1. ServiceAccount
    sa = rendered["serviceaccount.yaml"][0]
    assert sa["kind"] == "ServiceAccount"
    assert sa["automountServiceAccountToken"] is False

    # 2. Stateless Deployment hardening, resources, graceful SSE drain, probes, CA mount
    dep = rendered["deployment.yaml"][0]
    assert dep["kind"] == "Deployment"
    assert "replicas" not in dep["spec"], "Replicas should be omitted when HPA is enabled"
    pod_meta = dep["spec"]["template"]["metadata"]
    assert "checksum/config" in pod_meta["annotations"]
    assert len(pod_meta["annotations"]["checksum/config"]) == 64

    pod = dep["spec"]["template"]["spec"]
    assert pod["automountServiceAccountToken"] is False
    assert pod["enableServiceLinks"] is False
    assert pod["hostNetwork"] is False
    assert pod["hostPID"] is False
    assert pod["hostIPC"] is False
    assert pod["terminationGracePeriodSeconds"] == 60
    assert pod["securityContext"]["runAsNonRoot"] is True
    assert pod["securityContext"]["runAsUser"] == 10001
    assert pod["securityContext"]["runAsGroup"] == 10001
    assert pod["securityContext"]["seccompProfile"]["type"] == "RuntimeDefault"

    assert len(pod["containers"]) == 1
    c = pod["containers"][0]
    assert c["securityContext"]["readOnlyRootFilesystem"] is True
    assert c["securityContext"]["runAsNonRoot"] is True
    assert c["securityContext"]["allowPrivilegeEscalation"] is False
    assert c["securityContext"]["capabilities"]["drop"] == ["ALL"]

    assert c["resources"]["requests"] == {"memory": "256Mi", "cpu": "250m"}
    assert c["resources"]["limits"] == {"memory": "512Mi", "cpu": "1000m"}

    pre_stop_cmd = " ".join(c["lifecycle"]["preStop"]["exec"]["command"])
    assert "sleep 5" in pre_stop_cmd

    assert c["livenessProbe"]["httpGet"]["path"] == "/health/live"
    assert c["readinessProbe"]["httpGet"]["path"] == "/health/ready"

    mounts_by_path = {m["mountPath"]: m for m in c["volumeMounts"]}
    assert "/app/config" in mounts_by_path
    assert mounts_by_path["/app/config"]["readOnly"] is True
    assert "/tmp" in mounts_by_path
    assert "/etc/workbench/certs/ca.crt" in mounts_by_path
    assert mounts_by_path["/etc/workbench/certs/ca.crt"]["readOnly"] is True
    assert mounts_by_path["/etc/workbench/certs/ca.crt"]["subPath"] == "ca.crt"

    vols_by_name = {v["name"]: v for v in pod["volumes"]}
    assert "emptyDir" in vols_by_name["tmp"]
    assert vols_by_name["corp-ca"]["configMap"]["name"] == "corp-root-ca"

    env_map = {e["name"]: e["value"] for e in c["env"]}
    assert env_map["WORKBENCH_CA_BUNDLE_PATH"] == "/etc/workbench/certs/ca.crt"
    assert env_map["SSL_CERT_FILE"] == "/etc/workbench/certs/ca.crt"
    assert env_map["WORKBENCH_CONFIG_PATH"] == "/app/config/gateway.yaml"
    assert env_map["WORKBENCH_CATALOG_PATH"] == "/app/config/catalog.yaml"

    # 3. Service
    svc = rendered["service.yaml"][0]
    assert svc["kind"] == "Service"
    assert svc["spec"]["type"] == "ClusterIP"
    assert svc["spec"]["ports"][0]["name"] == "http"
    assert svc["spec"]["ports"][0]["targetPort"] == "http"

    # 4. HPA (2 -> 8 with CPU and memory targets)
    hpa = rendered["hpa.yaml"][0]
    assert hpa["apiVersion"] == "autoscaling/v2"
    assert hpa["kind"] == "HorizontalPodAutoscaler"
    assert hpa["spec"]["minReplicas"] == 2
    assert hpa["spec"]["maxReplicas"] == 8
    metric_names = {m["resource"]["name"] for m in hpa["spec"]["metrics"]}
    assert metric_names == {"cpu", "memory"}

    # 5. PDB (minAvailable: 1)
    pdb = rendered["pdb.yaml"][0]
    assert pdb["apiVersion"] == "policy/v1"
    assert pdb["kind"] == "PodDisruptionBudget"
    assert pdb["spec"]["minAvailable"] == 1

    # 6. Strict NetworkPolicy egress (CoreDNS + Search CIDR + LLM CIDR + MCP CIDR:443 ONLY)
    np = rendered["networkpolicy.yaml"][0]
    assert np["kind"] == "NetworkPolicy"
    assert np["spec"]["policyTypes"] == ["Ingress", "Egress"]
    assert len(np["spec"]["ingress"]) == 2  # ingress-nginx + monitoring

    egress = np["spec"]["egress"]
    assert len(egress) == 4, f"Expected exactly 4 strict egress rules, got {len(egress)}"

    # Rule 0: CoreDNS UDP + TCP 53
    dns_rule = egress[0]
    assert dns_rule["to"][0]["namespaceSelector"]["matchLabels"]["kubernetes.io/metadata.name"] == (
        "kube-system"
    )
    assert dns_rule["to"][0]["podSelector"]["matchLabels"]["k8s-app"] == "kube-dns"
    assert {(p["protocol"], p["port"]) for p in dns_rule["ports"]} == {("UDP", 53), ("TCP", 53)}

    # Rule 1: Configured Search backend CIDR + port
    search_rule = egress[1]
    assert search_rule["to"] == [{"ipBlock": {"cidr": "10.42.10.25/32"}}]
    assert search_rule["ports"] == [{"protocol": "TCP", "port": 8000}]

    # Rule 2: On-prem LLM cluster CIDR + port
    llm_rule = egress[2]
    assert llm_rule["to"] == [{"ipBlock": {"cidr": "10.42.20.0/24"}}]
    assert llm_rule["ports"] == [{"protocol": "TCP", "port": 443}]

    # Rule 3: Allowlisted internal MCP CIDRs + port 443 ONLY
    mcp_rule = egress[3]
    assert mcp_rule["to"] == [{"ipBlock": {"cidr": "10.42.30.0/24"}}]
    assert mcp_rule["ports"] == [{"protocol": "TCP", "port": 443}]

    # Verify zero wildcard egress and zero DB/S3/Qdrant ports
    all_cidrs = [
        peer["ipBlock"]["cidr"]
        for rule in egress
        for peer in rule.get("to", [])
        if "ipBlock" in peer
    ]
    assert "0.0.0.0/0" not in all_cidrs
    all_ports = {p["port"] for rule in egress for p in rule.get("ports", [])}
    assert all_ports.isdisjoint({5432, 6432, 9000, 6333, 6334, 6379})

    # 7. HTTPS TLS Ingress + SSE-friendly annotations
    ing = rendered["ingress.yaml"][0]
    assert ing["kind"] == "Ingress"
    ann = ing["metadata"]["annotations"]
    assert ann["nginx.ingress.kubernetes.io/proxy-buffering"] == "off"
    assert ann["nginx.ingress.kubernetes.io/proxy-read-timeout"] == "300"
    assert ann["nginx.ingress.kubernetes.io/proxy-body-size"] == "25m"
    assert len(ing["spec"]["tls"]) == 1
    assert ing["spec"]["tls"][0]["secretName"] == "workbench-tls"

    # 8. Prometheus ServiceMonitor scraping /metrics
    sm = rendered["servicemonitor.yaml"][0]
    assert sm["apiVersion"] == "monitoring.coreos.com/v1"
    assert sm["kind"] == "ServiceMonitor"
    assert sm["spec"]["endpoints"][0]["path"] == "/metrics"
    assert sm["spec"]["endpoints"][0]["port"] == "http"


def test_helm_optional_toggles_ca_search_disabled_and_ingress_defaults() -> None:
    # 1. Default values (without corp CA ConfigMap) must NOT mount CA or set SSL_CERT_FILE
    default_values = _load_chart_values(prod=False)
    r_default = MiniHelmRenderer(HELM_DIR, default_values, "ai-workbench", "ai-workbench")
    dep_default = r_default.render_template("deployment.yaml")[0]
    c_default = dep_default["spec"]["template"]["spec"]["containers"][0]
    mount_paths_default = {m["mountPath"] for m in c_default["volumeMounts"]}
    env_names_default = {e["name"] for e in c_default["env"]}
    assert "/etc/workbench/certs/ca.crt" not in mount_paths_default
    assert "SSL_CERT_FILE" not in env_names_default
    assert "WORKBENCH_CA_BUNDLE_PATH" not in env_names_default
    assert r_default.render_template("servicemonitor.yaml") == []

    # 2. Disabling enterprise search removes Search egress CIDR cleanly
    no_search_values = _load_chart_values(prod=True)
    no_search_values["gateway"]["search"]["provider"] = "none"
    no_search_values["networkPolicy"]["egress"]["search"]["enabled"] = False
    r_no_search = MiniHelmRenderer(HELM_DIR, no_search_values, "ai-workbench", "ai-workbench")
    np_no_search = r_no_search.render_template("networkpolicy.yaml")[0]
    assert len(np_no_search["spec"]["egress"]) == 3
    remaining_ports = {p["port"] for rule in np_no_search["spec"]["egress"] for p in rule["ports"]}
    assert 8000 not in remaining_ports

    # 3. Clearing ingress.annotations still preserves mandatory SSE & body-size defaults
    custom_ing_values = _load_chart_values(prod=False)
    custom_ing_values["ingress"]["annotations"] = {}
    r_ing = MiniHelmRenderer(HELM_DIR, custom_ing_values, "ai-workbench", "ai-workbench")
    ing = r_ing.render_template("ingress.yaml")[0]
    ann = ing["metadata"]["annotations"]
    assert ann["nginx.ingress.kubernetes.io/proxy-buffering"] == "off"
    assert ann["nginx.ingress.kubernetes.io/proxy-read-timeout"] == "300"
    assert ann["nginx.ingress.kubernetes.io/proxy-body-size"] == "25m"

    # 4. Disabling HPA restores explicit Deployment.spec.replicas
    no_hpa_values = _load_chart_values(prod=False)
    no_hpa_values["autoscaling"]["enabled"] = False
    no_hpa_values["replicaCount"] = 3
    r_no_hpa = MiniHelmRenderer(HELM_DIR, no_hpa_values, "ai-workbench", "ai-workbench")
    assert r_no_hpa.render_template("hpa.yaml") == []
    dep_no_hpa = r_no_hpa.render_template("deployment.yaml")[0]
    assert dep_no_hpa["spec"]["replicas"] == 3


# ---------------------------------------------------------------------------
# 6. Operator Documentation Verification
# ---------------------------------------------------------------------------


def test_operator_documentation_complete() -> None:
    readme = README_PATH.read_text(encoding="utf-8")
    for required_topic in (
        "Secure Context",
        "OPFS",
        "tracehound",
        "provider: \"none\"",
        "fetch-pyodide-assets.sh",
        "pdf.js",
        "deploy/helm/ai-workbench",
        "Phase 4",
        "X-Workbench-Client-Id",
    ):
        assert required_topic in readme, f"Missing required topic {required_topic!r} in README.md"

    helm_readme = (HELM_DIR / "README.md").read_text(encoding="utf-8")
    assert "ai-workbench" in helm_readme
    assert "/etc/workbench/certs/ca.crt" in helm_readme
    assert "NetworkPolicy" in helm_readme
