"""Validation tests for Tracehound Workbench Docker, Compose, and Helm manifests.

Since `helm` and the Docker daemon socket may not be available in every local dev
environment, this suite validates:
  1. `workbench/Dockerfile` multi-stage structure, targets, UID 10001, and entrypoints.
  2. `deploy/docker-compose/docker-compose.workbench.yml` services, isolation networks,
     restricted `docker-socket-proxy`, MinIO lifecycle/CORS setup, and no raw docker socket.
  3. `deploy/helm/tracehound-workbench/` Chart/values YAML validity, template syntax,
     and full rendered Kubernetes YAML validation (default + production + toggles)
     enforcing all security invariants from the Workbench TRD.
"""

from __future__ import annotations

import copy
import hashlib
import re
from pathlib import Path
from typing import Any

import pytest
import yaml

REPO_ROOT = Path(__file__).resolve().parents[2]
DOCKERFILE_PATH = REPO_ROOT / "workbench" / "Dockerfile"
COMPOSE_PATH = REPO_ROOT / "deploy" / "docker-compose" / "docker-compose.workbench.yml"
HELM_DIR = REPO_ROOT / "deploy" / "helm" / "tracehound-workbench"
TEMPLATES_DIR = HELM_DIR / "templates"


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
        self.chart = yaml.safe_load((chart_dir / "Chart.yaml").read_text())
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
        helpers = (chart_dir / "templates" / "_helpers.tpl").read_text()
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
                return self._render(tpl_path.read_text(), ctx, {})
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
        # Handle assignment `$_ := ...` or `$var := ...`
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

        # Apply Go template whitespace trimming (`{{-` / `-}}`)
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
                else_ast = []
                if term == "else":
                    else_ast, idx, term = self._parse_block(nodes, idx)
                assert term == "end"
                ast.append(("with", expr, then_ast, else_ast))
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
        raw = (self.chart_dir / "templates" / template_name).read_text()
        rendered = self._render(raw, self.root_ctx, {})
        docs = [d for d in yaml.safe_load_all(rendered) if d is not None]
        return docs

    def render_all(self) -> dict[str, list[dict[str, Any]]]:
        rendered: dict[str, list[dict[str, Any]]] = {}
        for tpl in sorted((self.chart_dir / "templates").glob("*.yaml")):
            rendered[tpl.name] = self.render_template(tpl.name)
        return rendered


def _load_chart_values(prod: bool = False) -> dict[str, Any]:
    base = yaml.safe_load((HELM_DIR / "values.yaml").read_text())
    if not prod:
        return base
    override = yaml.safe_load((HELM_DIR / "values-production.yaml").read_text())
    return _deep_merge(base, override)


# ---------------------------------------------------------------------------
# 1. Dockerfile Validation Tests
# ---------------------------------------------------------------------------


def test_dockerfile_targets_and_security() -> None:
    text = DOCKERFILE_PATH.read_text()
    stages = {
        target: base
        for base, target in re.findall(r"^FROM\s+(\S+)\s+AS\s+(\S+)", text, re.MULTILINE)
    }

    for required_target in (
        "workbench-api",
        "workbench-worker",
        "workbench-web",
        "sandbox-runner",
    ):
        assert required_target in stages, f"Missing Dockerfile target: {required_target}"

    assert stages["workbench-base"] == "python:3.11-slim"
    assert stages["workbench-web-builder"].startswith("node:22")
    assert stages["workbench-web"] == "nginxinc/nginx-unprivileged:1.27-alpine"
    assert stages["sandbox-runner"] == "python:3.11-slim"

    # Extract per-stage bodies for targeted checks
    stage_blocks = re.split(r"(?m)^FROM\s+", text)[1:]
    by_target: dict[str, str] = {}
    for block in stage_blocks:
        m = re.match(r"\S+\s+AS\s+(\S+)", block)
        if m:
            by_target[m.group(1)] = block

    assert "10001" in by_target["workbench-base"]
    assert "COPY workbench/pyproject.toml" in by_target["workbench-base"]
    assert "COPY workbench/src/" in by_target["workbench-base"]

    assert "USER 10001:10001" in by_target["workbench-api"]
    assert "EXPOSE 8001" in by_target["workbench-api"]
    assert '"workbench", "serve-api"' in by_target["workbench-api"]

    assert "USER 10001:10001" in by_target["workbench-worker"]
    assert '"workbench", "run-worker"' in by_target["workbench-worker"]

    assert "COPY workbench/web/nginx.conf /etc/nginx/templates/default.conf.template" in (
        by_target["workbench-web"]
    )
    assert "EXPOSE 8080" in by_target["workbench-web"]

    assert "COPY workbench/sandbox-image/" in by_target["sandbox-runner"]
    assert "USER 10001:10001" in by_target["sandbox-runner"]
    assert "EXPOSE 8088" in by_target["sandbox-runner"]


# ---------------------------------------------------------------------------
# 2. Docker Compose Overlay Validation Tests
# ---------------------------------------------------------------------------


def test_compose_overlay_structure_and_security() -> None:
    compose = yaml.safe_load(COMPOSE_PATH.read_text())
    services = compose["services"]
    networks = compose["networks"]

    expected_services = {
        "workbench-postgres",
        "minio",
        "minio-init",
        "docker-socket-proxy",
        "workbench-migrate",
        "workbench-api",
        "workbench-worker",
        "workbench-web",
    }
    assert expected_services.issubset(services.keys())

    # Shared Tracehound network + internal-only sandbox network
    assert "tracehound_default" in networks["default"]["name"]
    assert networks["workbench-sandbox-internal"]["internal"] is True
    assert networks["workbench-sandbox-internal"]["driver"] == "bridge"
    assert networks["workbench-docker-proxy"]["internal"] is True

    # PostgreSQL 16 + healthcheck
    pg = services["workbench-postgres"]
    assert pg["image"].startswith("postgres:16")
    assert "healthcheck" in pg

    # MinIO + minio-init bucket, CORS, and 24h pending/ lifecycle
    assert "minio/minio" in services["minio"]["image"]
    minio_init_cmd = " ".join(services["minio-init"]["entrypoint"])
    assert "mc mb --ignore-existing" in minio_init_cmd
    assert "CORSConfiguration" in minio_init_cmd
    assert "ETag" in minio_init_cmd
    assert '--prefix "pending/" --expire-days 1' in minio_init_cmd

    # docker-socket-proxy strict allowlist (CONTAINERS=1, NETWORKS=1, POST=1, rest 0)
    proxy = services["docker-socket-proxy"]
    proxy_env = proxy["environment"]
    enabled_flags = {k for k, v in proxy_env.items() if str(v) == "1"}
    assert enabled_flags == {"CONTAINERS", "NETWORKS", "POST"}
    for k, v in proxy_env.items():
        if k not in enabled_flags:
            assert str(v) == "0", f"docker-socket-proxy flag {k} must be 0, got {v}"
    assert "ports" not in proxy, "docker-socket-proxy must never publish host ports"
    assert "workbench-sandbox-internal" not in proxy["networks"]
    assert "/var/run/docker.sock:/var/run/docker.sock:ro" in proxy["volumes"]

    # workbench-api and workbench-worker NEVER mount raw docker socket
    for svc_name in ("workbench-api", "workbench-worker", "workbench-migrate", "workbench-web"):
        svc = services[svc_name]
        for vol in svc.get("volumes", []):
            assert "docker.sock" not in str(vol), f"{svc_name} must not mount docker.sock"
        assert "no-new-privileges:true" in svc.get("security_opt", [])

    api = services["workbench-api"]
    assert api["environment"]["WORKBENCH_DOCKER_HOST"] == "http://docker-socket-proxy:2375"
    assert any(":8001" in str(p) for p in api["ports"])
    assert "workbench-sandbox-internal" in api["networks"]

    web = services["workbench-web"]
    assert any("8081}:8080" in str(p) or "8081:8080" in str(p) for p in web["ports"])
    assert web["environment"]["API_UPSTREAM"] == "workbench-api:8001"


# ---------------------------------------------------------------------------
# 3. Helm Chart Metadata, Values & Template Syntax Tests
# ---------------------------------------------------------------------------


def test_helm_chart_files_and_values_valid() -> None:
    chart = yaml.safe_load((HELM_DIR / "Chart.yaml").read_text())
    assert chart["apiVersion"] == "v2"
    assert chart["name"] == "tracehound-workbench"
    assert chart["type"] == "application"

    required_templates = {
        "_helpers.tpl",
        "configmap.yaml",
        "secret.yaml",
        "deployment-api.yaml",
        "deployment-worker.yaml",
        "deployment-web.yaml",
        "services.yaml",
        "ingress.yaml",
        "serviceaccount.yaml",
        "rbac-sandbox.yaml",
        "sandbox-namespace.yaml",
        "sandbox-template.yaml",
        "sandbox-warmpool.yaml",
        "networkpolicies.yaml",
        "servicemonitor.yaml",
        "hpa.yaml",
        "pdb.yaml",
    }
    present = {p.name for p in TEMPLATES_DIR.iterdir() if p.is_file()}
    assert required_templates.issubset(present)
    assert (HELM_DIR / "README.md").is_file()

    # Verify balanced template delimiters & zero ClusterRole/ClusterRoleBinding resources
    for tpl_file in TEMPLATES_DIR.iterdir():
        content = tpl_file.read_text()
        assert content.count("{{") == content.count("}}"), f"Unbalanced braces in {tpl_file.name}"
        non_comment = "\n".join(
            line for line in content.splitlines() if not line.lstrip().startswith("#")
        )
        assert "ClusterRole" not in non_comment, f"ClusterRole forbidden in {tpl_file.name}"

    prod_raw = (HELM_DIR / "values-production.yaml").read_text()
    assert "WORKBENCH_PG_API_DSN" in prod_raw
    assert "WORKBENCH_PG_WORKER_DSN" in prod_raw
    assert "PgBouncer" in prod_raw

    prod_values = _load_chart_values(prod=True)
    assert prod_values["env"]["WORKBENCH_ENV"] == "production"
    assert prod_values["env"]["WORKBENCH_AUTH_MODE"] == "okta_bff"
    assert prod_values["env"]["WORKBENCH_COOKIE_SECURE"] == "true"
    assert prod_values["env"]["WORKBENCH_COOKIE_NAME"] == "__Host-wb_session"
    assert prod_values["env"]["WORKBENCH_MCP_REQUIRE_HTTPS"] == "true"
    assert prod_values["sandbox"]["backend"] == "k8s_agent_sandbox"
    assert prod_values["sandbox"]["runtimeClass"] == "gvisor"
    assert prod_values["networkPolicy"]["enabled"] is True
    assert prod_values["metrics"]["serviceMonitor"]["enabled"] is True
    assert prod_values["tls"]["caBundleConfigMap"] == "corp-root-ca"


# ---------------------------------------------------------------------------
# 4. Rendered Helm Manifest & Security Invariant Tests
# ---------------------------------------------------------------------------


@pytest.mark.parametrize("use_prod", [False, True])
def test_helm_templates_render_valid_yaml(use_prod: bool) -> None:
    values = _load_chart_values(prod=use_prod)
    renderer = MiniHelmRenderer(HELM_DIR, values, "workbench", "workbench")
    rendered = renderer.render_all()

    all_docs = [doc for docs in rendered.values() for doc in docs]
    assert len(all_docs) >= 10
    for doc in all_docs:
        assert "apiVersion" in doc
        assert "kind" in doc
        assert "metadata" in doc
        assert doc["kind"] not in {"ClusterRole", "ClusterRoleBinding"}


def test_helm_production_security_invariants() -> None:
    values = _load_chart_values(prod=True)
    renderer = MiniHelmRenderer(HELM_DIR, values, "workbench", "workbench")
    rendered = renderer.render_all()

    # 1. RBAC: namespace-scoped Role & RoleBinding ONLY in workbench-sandboxes
    rbac_docs = rendered["rbac-sandbox.yaml"]
    assert {d["kind"] for d in rbac_docs} == {"Role", "RoleBinding"}
    for doc in rbac_docs:
        assert doc["metadata"]["namespace"] == "workbench-sandboxes"
    role = next(d for d in rbac_docs if d["kind"] == "Role")
    rules_by_resource = {res: rule["verbs"] for rule in role["rules"] for res in rule["resources"]}
    assert set(rules_by_resource["sandboxclaims"]) == {"get", "list", "watch", "create", "delete"}
    assert set(rules_by_resource["sandboxtemplates"]) == {"get", "list", "watch"}
    assert set(rules_by_resource["sandboxwarmpools"]) == {"get", "list", "watch"}
    rb = next(d for d in rbac_docs if d["kind"] == "RoleBinding")
    subject_names = {s["name"] for s in rb["subjects"]}
    assert "workbench-tracehound-workbench-api" in subject_names
    assert "workbench-tracehound-workbench-worker" in subject_names
    assert not any(name.endswith("-web") for name in subject_names)

    # 2. Sandbox Namespace enforces PodSecurity restricted
    ns_doc = rendered["sandbox-namespace.yaml"][0]
    assert ns_doc["kind"] == "Namespace"
    assert ns_doc["metadata"]["name"] == "workbench-sandboxes"
    assert ns_doc["metadata"]["labels"]["pod-security.kubernetes.io/enforce"] == "restricted"

    # 3. SandboxTemplate hardening & zero-credential boundary
    tpl_doc = rendered["sandbox-template.yaml"][0]
    assert tpl_doc["kind"] == "SandboxTemplate"
    assert tpl_doc["metadata"]["namespace"] == "workbench-sandboxes"
    pod_spec = tpl_doc["spec"]["podTemplate"]["spec"]
    assert pod_spec["runtimeClassName"] == "gvisor"
    assert pod_spec["automountServiceAccountToken"] is False
    assert pod_spec["enableServiceLinks"] is False
    assert pod_spec["hostNetwork"] is False
    assert pod_spec["hostPID"] is False
    assert pod_spec["hostIPC"] is False
    assert pod_spec["nodeSelector"] == {"workload": "sandbox"}
    assert any(
        t["key"] == "workload" and t["value"] == "sandbox" and t["effect"] == "NoSchedule"
        for t in pod_spec["tolerations"]
    )
    assert pod_spec["securityContext"]["runAsNonRoot"] is True
    assert pod_spec["securityContext"]["runAsUser"] == 10001
    assert pod_spec["securityContext"]["runAsGroup"] == 10001
    assert pod_spec["securityContext"]["seccompProfile"]["type"] == "RuntimeDefault"

    runner_c = pod_spec["containers"][0]
    assert runner_c["securityContext"]["allowPrivilegeEscalation"] is False
    assert runner_c["securityContext"]["readOnlyRootFilesystem"] is True
    assert runner_c["securityContext"]["capabilities"]["drop"] == ["ALL"]
    assert "envFrom" not in runner_c
    runner_env = {e["name"]: e.get("value") for e in runner_c.get("env", [])}
    assert runner_env["SANDBOX_TLS_CERT_PATH"] == "/etc/sandbox/certs/server/tls.crt"
    assert runner_env["SANDBOX_TLS_KEY_PATH"] == "/etc/sandbox/certs/server/tls.key"
    assert runner_env["SANDBOX_TLS_CLIENT_CA_PATH"] == "/etc/sandbox/certs/client-ca.crt"
    assert runner_c["readinessProbe"]["httpGet"]["scheme"] == "HTTPS"
    assert runner_c["livenessProbe"]["httpGet"]["scheme"] == "HTTPS"
    for env_item in runner_c.get("env", []):
        assert "valueFrom" not in env_item, "Sandbox container must never mount Secret env vars"
    secret_vols = [v for v in pod_spec["volumes"] if "secret" in v]
    assert len(secret_vols) == 1
    assert secret_vols[0]["name"] == "sandbox-server-cert"
    assert secret_vols[0]["secret"]["secretName"] == "workbench-sandbox-server-tls"
    assert secret_vols[0]["secret"]["defaultMode"] == 256  # 0400 octal

    # 4. SandboxWarmPool
    pool_doc = rendered["sandbox-warmpool.yaml"][0]
    assert pool_doc["kind"] == "SandboxWarmPool"
    assert pool_doc["metadata"]["namespace"] == "workbench-sandboxes"
    assert pool_doc["spec"]["replicas"] == 20
    assert pool_doc["spec"]["sandboxTemplateRef"]["name"] == "workbench-sandbox-template"

    # 5. NetworkPolicies: sandbox default-deny egress, control plane, Tracehound cross-ns
    np_docs = rendered["networkpolicies.yaml"]
    assert len(np_docs) == 3

    sb_np = next(d for d in np_docs if d["metadata"]["namespace"] == "workbench-sandboxes")
    assert sb_np["spec"]["podSelector"] == {}
    assert sb_np["spec"]["egress"] == []
    assert len(sb_np["spec"]["ingress"]) == 1
    sb_in_rule = sb_np["spec"]["ingress"][0]
    assert sb_in_rule["ports"] == [{"protocol": "TCP", "port": 8088}]
    sb_from = sb_in_rule["from"][0]
    assert sb_from["podSelector"]["matchLabels"]["app.kubernetes.io/component"] == "api"
    assert sb_from["namespaceSelector"]["matchLabels"]["kubernetes.io/metadata.name"] == "workbench"

    cp_np = next(d for d in np_docs if d["metadata"]["namespace"] == "workbench")
    egress_ports = {p["port"] for rule in cp_np["spec"]["egress"] for p in rule.get("ports", [])}
    assert {53, 443, 5432, 6432, 6333, 8000, 8001, 8088}.issubset(egress_ports)

    th_np = next(d for d in np_docs if d["metadata"]["namespace"] == "tracehound")
    assert th_np["spec"]["policyTypes"] == ["Ingress"]
    th_from = th_np["spec"]["ingress"][0]["from"][0]
    assert th_from["namespaceSelector"]["matchLabels"]["kubernetes.io/metadata.name"] == "workbench"
    assert th_from["podSelector"]["matchLabels"]["app.kubernetes.io/component"] == "api"

    # 6. Deployments (API, Worker, Web)
    api_dep = rendered["deployment-api.yaml"][0]
    api_pod = api_dep["spec"]["template"]["spec"]
    assert api_pod["enableServiceLinks"] is False
    assert api_pod["hostNetwork"] is False
    assert api_pod["hostPID"] is False
    assert api_pod["hostIPC"] is False
    assert api_pod["securityContext"]["runAsNonRoot"] is True
    assert api_pod["securityContext"]["runAsUser"] == 10001
    migrate_c = api_pod["initContainers"][0]
    assert migrate_c["command"] == ["workbench", "migrate"]
    migrate_mounts = {m["name"] for m in migrate_c["volumeMounts"]}
    assert "sandbox-client-cert" not in migrate_mounts
    api_c = api_pod["containers"][0]
    assert api_c["securityContext"]["allowPrivilegeEscalation"] is False
    assert api_c["securityContext"]["readOnlyRootFilesystem"] is True
    assert api_c["securityContext"]["capabilities"]["drop"] == ["ALL"]
    assert api_c["livenessProbe"]["httpGet"]["path"] == "/health/live"
    assert api_c["readinessProbe"]["httpGet"]["path"] == "/health/ready"
    mount_paths = {m["mountPath"] for m in api_c["volumeMounts"]}
    assert "/etc/workbench/certs/ca.crt" in mount_paths
    assert "/etc/workbench/sandbox-certs/client" in mount_paths
    assert "/etc/workbench/sandbox-certs/ca.crt" in mount_paths

    worker_dep = rendered["deployment-worker.yaml"][0]
    worker_pod = worker_dep["spec"]["template"]["spec"]
    assert worker_pod["enableServiceLinks"] is False
    assert worker_pod["hostNetwork"] is False
    assert worker_pod["hostPID"] is False
    assert worker_pod["hostIPC"] is False
    assert worker_pod["securityContext"]["runAsUser"] == 10001
    worker_c = worker_pod["containers"][0]
    assert worker_c["command"] == ["workbench", "run-worker"]
    assert worker_c["securityContext"]["allowPrivilegeEscalation"] is False
    assert worker_c["ports"][0]["name"] == "metrics"

    web_dep = rendered["deployment-web.yaml"][0]
    web_pod = web_dep["spec"]["template"]["spec"]
    assert web_pod["automountServiceAccountToken"] is False
    assert web_pod["enableServiceLinks"] is False
    assert web_pod["hostNetwork"] is False
    assert web_pod["hostPID"] is False
    assert web_pod["hostIPC"] is False
    assert web_pod["securityContext"]["runAsNonRoot"] is True
    assert web_pod["containers"][0]["securityContext"]["allowPrivilegeEscalation"] is False
    assert web_pod["containers"][0]["readinessProbe"]["httpGet"]["path"] == "/nginx-health"

    # 7. Ingress TLS, SSE timeouts & body size
    ing = rendered["ingress.yaml"][0]
    ann = ing["metadata"]["annotations"]
    assert ann["nginx.ingress.kubernetes.io/proxy-read-timeout"] == "600"
    assert ann["nginx.ingress.kubernetes.io/proxy-buffering"] == "off"
    assert ann["nginx.ingress.kubernetes.io/proxy-body-size"] == "12m"
    assert len(ing["spec"]["tls"]) == 1

    # 8. ServiceMonitor covers API & Worker /metrics
    sm = rendered["servicemonitor.yaml"][0]
    assert sm["kind"] == "ServiceMonitor"
    assert sm["spec"]["selector"]["matchExpressions"][0]["values"] == ["api", "worker"]
    assert {ep["port"] for ep in sm["spec"]["endpoints"]} == {"http", "metrics"}
    assert all(ep["path"] == "/metrics" for ep in sm["spec"]["endpoints"])

    # 9. HPA (API + Web) and PDB (API + Worker + Web)
    hpas = rendered["hpa.yaml"]
    assert len(hpas) == 2
    pdbs = rendered["pdb.yaml"]
    assert len(pdbs) == 3


def test_helm_backend_gating_and_optional_toggles() -> None:
    # k8s_pod fallback must NOT render SandboxTemplate/SandboxWarmPool, but DOES render Role
    values_pod = _load_chart_values(prod=True)
    values_pod["sandbox"]["backend"] = "k8s_pod"
    r_pod = MiniHelmRenderer(HELM_DIR, values_pod, "workbench", "workbench")
    assert r_pod.render_template("sandbox-template.yaml") == []
    assert r_pod.render_template("sandbox-warmpool.yaml") == []
    role_doc = next(d for d in r_pod.render_template("rbac-sandbox.yaml") if d["kind"] == "Role")
    assert role_doc["rules"][0]["resources"] == ["pods"]

    # Optional packageMirror toggle opens ONLY the mirror CIDR/port in workbench-sandboxes
    values_mirror = _load_chart_values(prod=True)
    values_mirror["networkPolicy"]["sandbox"]["packageMirror"] = {
        "enabled": True,
        "allowDns": False,
        "ports": [443],
        "cidrs": ["10.50.1.10/32"],
    }
    r_mirror = MiniHelmRenderer(HELM_DIR, values_mirror, "workbench", "workbench")
    sb_np = next(
        d
        for d in r_mirror.render_template("networkpolicies.yaml")
        if d["metadata"]["namespace"] == "workbench-sandboxes"
    )
    assert len(sb_np["spec"]["egress"]) == 1
    assert sb_np["spec"]["egress"][0]["to"] == [{"ipBlock": {"cidr": "10.50.1.10/32"}}]

    # Without sandboxServerCertSecret, probes must NOT force HTTPS
    values_notls = _load_chart_values(prod=True)
    values_notls["sandbox"]["mtls"]["sandboxServerCertSecret"] = ""
    r_notls = MiniHelmRenderer(HELM_DIR, values_notls, "workbench", "workbench")
    notls_c = r_notls.render_template("sandbox-template.yaml")[0]["spec"]["podTemplate"]["spec"][
        "containers"
    ][0]
    assert "scheme" not in notls_c["readinessProbe"]["httpGet"]
    assert "scheme" not in notls_c["livenessProbe"]["httpGet"]

    # ExternalSecret toggle renders ExternalSecret CRD
    values_es = _load_chart_values(prod=False)
    values_es["externalSecret"]["enabled"] = True
    values_es["externalSecret"]["data"] = [
        {"secretKey": "WORKBENCH_PG_API_DSN", "remoteRef": {"key": "workbench/pg-api"}}
    ]
    r_es = MiniHelmRenderer(HELM_DIR, values_es, "workbench", "workbench")
    es_docs = r_es.render_template("secret.yaml")
    assert len(es_docs) == 1
    assert es_docs[0]["kind"] == "ExternalSecret"
