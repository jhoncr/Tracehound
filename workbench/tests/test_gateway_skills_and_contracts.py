"""Tests for org skill bundles, /gw/catalog/skills/{slug}/{path}, LLM error passthrough, and TS/Python schema parity."""

from __future__ import annotations

import re
from pathlib import Path
from typing import Any

import httpx
import pytest
from pydantic import BaseModel, TypeAdapter

from workbench_gateway import schemas
from workbench_gateway.app import create_app
from workbench_gateway.catalog import (
    MAX_SKILL_FILE_BYTES,
    CatalogFileSchema,
    CatalogSkillConfig,
    LoadedCatalog,
    load_catalog,
)
from workbench_gateway.config import GatewayConfig
from workbench_gateway.errors import BadRequestError, PayloadTooLargeError

WORKBENCH_ROOT = Path(__file__).resolve().parent.parent
CONTRACTS_TS = WORKBENCH_ROOT / "web" / "src" / "types" / "contracts.ts"
API_TS = WORKBENCH_ROOT / "web" / "src" / "types" / "api.ts"


def _extract_ts_interface_fields(source: str, interface_name: str) -> set[str]:
    """Extract top-level property names from a TypeScript `export interface <Name> { ... }`."""
    pattern = re.compile(
        rf"export\s+interface\s+{re.escape(interface_name)}\s*\{{(.*?)\n\}}",
        re.DOTALL,
    )
    match = pattern.search(source)
    assert match is not None, f"TypeScript interface '{interface_name}' not found"
    body = match.group(1)

    fields: set[str] = set()
    brace_depth = 0
    for raw_line in body.splitlines():
        line = raw_line.split("//", 1)[0].strip()
        if not line:
            continue
        if brace_depth == 0:
            prop_match = re.match(r"^([A-Za-z_][A-Za-z0-9_]*)\??\s*:", line)
            if prop_match:
                fields.add(prop_match.group(1))
        brace_depth += line.count("{") - line.count("}")
    return fields


def test_model_capabilities_supports_stream_usage_defaults_and_real_catalog() -> None:
    # Conservative fallback: supports_stream_usage defaults to False
    default_caps = schemas.ModelCapabilities()
    assert default_caps.supports_stream_usage is False

    override_default = schemas.ModelCapabilityOverride(id="custom/vllm-model")
    assert override_default.supports_stream_usage is False

    loaded = load_catalog(WORKBENCH_ROOT / "config" / "catalog.yaml")
    public = loaded.to_public_response(GatewayConfig().mcp)

    assert public.models.default_capabilities.supports_stream_usage is False
    by_id = {m.id: m for m in public.models.overrides}
    assert by_id["Qwen/Qwen2.5-72B-Instruct"].supports_stream_usage is True
    assert by_id["Qwen/Qwen2.5-VL-72B-Instruct"].supports_stream_usage is True
    assert by_id["deepseek-ai/DeepSeek-R1-Distill-Qwen-32B"].supports_stream_usage is False
    assert by_id["gpt-4o"].supports_stream_usage is True


@pytest.mark.asyncio
async def test_real_catalog_skill_bundles_and_lazy_file_serving(
    base_config: GatewayConfig,
) -> None:
    real_catalog = load_catalog(WORKBENCH_ROOT / "config" / "catalog.yaml")
    app = create_app(config=base_config, catalog=real_catalog, configure_structlog=False)

    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=app),
        base_url="https://workbench.corp.internal",
    ) as client:
        cat_resp = await client.get(
            "/gw/catalog",
            headers={
                "Origin": "https://workbench.corp.internal",
                "Sec-Fetch-Site": "same-origin",
            },
        )
        assert cat_resp.status_code == 200
        cat_data = cat_resp.json()
        assert cat_data["models"]["default_capabilities"]["supports_stream_usage"] is False

        skills_by_slug = {s["slug"]: s for s in cat_data["skills"]}
        assert "data-analysis-python" in skills_by_slug
        assert "sre-postmortem" in skills_by_slug
        assert "architecture-review" in skills_by_slug

        # Manifest entries populated with accurate executable_in_pyodide flags
        data_files = {f["relative_path"]: f for f in skills_by_slug["data-analysis-python"]["files"]}
        assert set(data_files.keys()) == {"references/checklist.md", "scripts/summarize_csv.py"}
        assert data_files["references/checklist.md"]["executable_in_pyodide"] is False
        assert data_files["references/checklist.md"]["mime_type"] == "text/markdown"
        assert data_files["references/checklist.md"]["size_bytes"] > 0
        assert data_files["scripts/summarize_csv.py"]["executable_in_pyodide"] is True
        assert data_files["scripts/summarize_csv.py"]["mime_type"] == "text/x-python"
        assert data_files["scripts/summarize_csv.py"]["size_bytes"] > 0

        sre_files = {f["relative_path"]: f for f in skills_by_slug["sre-postmortem"]["files"]}
        assert set(sre_files.keys()) == {"references/severity-rubric.md"}
        assert sre_files["references/severity-rubric.md"]["executable_in_pyodide"] is False

        assert skills_by_slug["architecture-review"]["files"] == []

        same_origin = {
            "Origin": "https://workbench.corp.internal",
            "Sec-Fetch-Site": "same-origin",
        }

        # 1) Fetch inline SKILL.md via /gw/catalog/skills/{slug}/SKILL.md
        skill_md = await client.get(
            "/gw/catalog/skills/data-analysis-python/SKILL.md",
            headers=same_origin,
        )
        assert skill_md.status_code == 200
        assert skill_md.headers["content-type"].startswith("text/markdown")
        assert skill_md.headers["cache-control"] == "no-store"
        assert "access-control-allow-origin" not in skill_md.headers
        assert "Isolated Python Analysis Guidelines" in skill_md.text

        # 2) Fetch bundled reference file
        checklist = await client.get(
            "/gw/catalog/skills/data-analysis-python/references/checklist.md",
            headers=same_origin,
        )
        assert checklist.status_code == 200
        assert checklist.headers["content-type"].startswith("text/markdown")
        assert checklist.headers["cache-control"] == "no-store"
        assert "CSV & Metrics Analysis Checklist" in checklist.text

        # 3) Fetch bundled pure-Python script
        script = await client.get(
            "/gw/catalog/skills/data-analysis-python/scripts/summarize_csv.py",
            headers=same_origin,
        )
        assert script.status_code == 200
        assert script.headers["content-type"].startswith("text/x-python")
        assert script.headers["cache-control"] == "no-store"
        assert "def summarize_csv(" in script.text

        # 4) Missing skill or missing file -> 404 SKILL_FILE_NOT_FOUND
        missing_file = await client.get(
            "/gw/catalog/skills/data-analysis-python/references/does-not-exist.md",
            headers=same_origin,
        )
        assert missing_file.status_code == 404
        assert missing_file.json()["code"] == "SKILL_FILE_NOT_FOUND"

        missing_skill = await client.get(
            "/gw/catalog/skills/no-such-skill/SKILL.md",
            headers=same_origin,
        )
        assert missing_skill.status_code == 404
        assert missing_skill.json()["code"] == "SKILL_FILE_NOT_FOUND"


@pytest.mark.asyncio
async def test_inline_and_disk_only_skill_bundles_and_pyodide_flag_rules(
    base_config: GatewayConfig,
    tmp_path: Path,
) -> None:
    skills_root = tmp_path / "skills"

    # Disk-only skill (not listed in catalog.yaml!) with SKILL.md, references/, templates/, scripts/
    disk_skill = skills_root / "k8s-triage"
    (disk_skill / "references").mkdir(parents=True)
    (disk_skill / "templates").mkdir(parents=True)
    (disk_skill / "scripts").mkdir(parents=True)
    (disk_skill / "SKILL.md").write_text(
        "---\nname: K8s Pod Triage\ndescription: Diagnose CrashLoopBackOff pods\ntags: [k8s, sre]\n---\n# Triage Steps\nCheck events.\n",
        encoding="utf-8",
    )
    (disk_skill / "references" / "helper.py").write_text("# reference only\n", encoding="utf-8")
    (disk_skill / "templates" / "incident.md").write_text("# Template\n", encoding="utf-8")
    (disk_skill / "scripts" / "parse_events.py").write_text("print('ok')\n", encoding="utf-8")
    (disk_skill / "scripts" / "collect.sh").write_text("#!/bin/sh\nkubectl get pods\n", encoding="utf-8")
    # Hidden dotfile should be ignored by discovery
    (disk_skill / "references" / ".env").write_text("SECRET=1", encoding="utf-8")

    # Inline skill in catalog.yaml with inline files map
    schema = CatalogFileSchema(
        skills=[
            CatalogSkillConfig(
                slug="inline-helper",
                name="Inline Helper",
                description="Defined inline in catalog.yaml",
                body_markdown="# Inline Skill Body",
                files={
                    "references/guide.md": "# Guide",
                    "templates/summary.md": "## Summary",
                    "scripts/calc.py": "print(42)",
                    "scripts/run.sh": "echo nope",
                },
            )
        ]
    )
    catalog = LoadedCatalog(schema, skills_dir=skills_root)
    app = create_app(config=base_config, catalog=catalog, configure_structlog=False)

    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=app),
        base_url="https://workbench.corp.internal",
    ) as client:
        cat_json = (await client.get("/gw/catalog")).json()
        skills = {s["slug"]: s for s in cat_json["skills"]}

        # Disk-only skill discovered cleanly with lean body_markdown=""
        assert "k8s-triage" in skills
        assert skills["k8s-triage"]["name"] == "K8s Pod Triage"
        assert skills["k8s-triage"]["description"] == "Diagnose CrashLoopBackOff pods"
        assert skills["k8s-triage"]["tags"] == ["k8s", "sre"]
        assert skills["k8s-triage"]["body_markdown"] == ""

        k8s_files = {f["relative_path"]: f for f in skills["k8s-triage"]["files"]}
        assert set(k8s_files.keys()) == {
            "references/helper.py",
            "templates/incident.md",
            "scripts/parse_events.py",
            "scripts/collect.sh",
        }
        # ONLY scripts/*.py is executable_in_pyodide!
        assert k8s_files["scripts/parse_events.py"]["executable_in_pyodide"] is True
        assert k8s_files["scripts/collect.sh"]["executable_in_pyodide"] is False
        assert k8s_files["references/helper.py"]["executable_in_pyodide"] is False
        assert k8s_files["templates/incident.md"]["executable_in_pyodide"] is False

        # Inline skill files manifest & lazy fetch
        inline_files = {f["relative_path"]: f for f in skills["inline-helper"]["files"]}
        assert inline_files["scripts/calc.py"]["executable_in_pyodide"] is True
        assert inline_files["scripts/run.sh"]["executable_in_pyodide"] is False
        assert inline_files["references/guide.md"]["executable_in_pyodide"] is False
        assert inline_files["templates/summary.md"]["executable_in_pyodide"] is False

        # Lazy fetch disk-only SKILL.md and template
        md_resp = await client.get("/gw/catalog/skills/k8s-triage/SKILL.md")
        assert md_resp.status_code == 200
        assert "# Triage Steps" in md_resp.text

        tpl_resp = await client.get("/gw/catalog/skills/k8s-triage/templates/incident.md")
        assert tpl_resp.status_code == 200
        assert tpl_resp.text == "# Template\n"

        # Lazy fetch inline bundled script
        calc_resp = await client.get("/gw/catalog/skills/inline-helper/scripts/calc.py")
        assert calc_resp.status_code == 200
        assert calc_resp.text == "print(42)"


@pytest.mark.asyncio
async def test_skill_symlink_escape_traversal_origin_null_and_size_cap(
    base_config: GatewayConfig,
    tmp_path: Path,
) -> None:
    outside_secret = tmp_path / "secret.txt"
    outside_secret.write_text("TOP_SECRET_VALUE", encoding="utf-8")
    outside_dir = tmp_path / "outside_dir"
    outside_dir.mkdir()
    (outside_dir / "leak.md").write_text("LEAKED_DIR_CONTENT", encoding="utf-8")

    skills_root = tmp_path / "skills"
    skill_dir = skills_root / "secure-skill"
    (skill_dir / "references").mkdir(parents=True)
    (skill_dir / "scripts").mkdir(parents=True)
    (skill_dir / "SKILL.md").write_text("# Secure Skill", encoding="utf-8")
    (skill_dir / "references" / "ok.md").write_text("safe content", encoding="utf-8")

    # Symlink escapes: file symlink, directory symlink, and symlinked skill root
    (skill_dir / "references" / "escape.md").symlink_to(outside_secret)
    (skill_dir / "references" / "linked_dir").symlink_to(outside_dir)
    (skills_root / "symlink-skill").symlink_to(outside_dir)

    # Size cap boundary files: exact 1 MiB passes, 1 MiB + 1 byte rejected
    (skill_dir / "references" / "exact_1mib.txt").write_bytes(b"a" * MAX_SKILL_FILE_BYTES)
    (skill_dir / "references" / "too_big.txt").write_bytes(b"b" * (MAX_SKILL_FILE_BYTES + 1))

    catalog = LoadedCatalog(CatalogFileSchema(), skills_dir=skills_root)
    public = catalog.to_public_response(base_config.mcp)
    skill_slugs = [s.slug for s in public.skills]
    assert "secure-skill" in skill_slugs
    assert "symlink-skill" not in skill_slugs

    sec_skill = next(s for s in public.skills if s.slug == "secure-skill")
    manifest_paths = {f.relative_path for f in sec_skill.files}
    assert "references/ok.md" in manifest_paths
    assert "references/exact_1mib.txt" in manifest_paths
    # Symlinks and >1 MiB files never advertised in manifest
    assert "references/escape.md" not in manifest_paths
    assert "references/linked_dir/leak.md" not in manifest_paths
    assert "references/too_big.txt" not in manifest_paths

    # Direct method traversal / invalid-path rejections
    for bad_path in (
        "../secret.txt",
        "references/../../secret.txt",
        "references/%2e%2e/secret.txt",
        "/etc/passwd",
        "references\\ok.md",
        "references/ok.md\x00.txt",
        "C:/Windows/win.ini",
        "references/C:drive.md",
        ".env",
        ".git/config",
        "references/.git/HEAD",
        "scripts/.hidden.py",
        "README.md",
        "other/file.md",
    ):
        with pytest.raises(BadRequestError) as exc_info:
            catalog.get_skill_file("secure-skill", bad_path)
        assert exc_info.value.code == "INVALID_SKILL_PATH"

    with pytest.raises(PayloadTooLargeError):
        catalog.get_skill_file("secure-skill", "references/too_big.txt")

    app = create_app(config=base_config, catalog=catalog, configure_structlog=False)
    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=app),
        base_url="https://workbench.corp.internal",
    ) as client:
        # Symlink escapes return 400 INVALID_SKILL_PATH and never leak content
        for sym_url in (
            "/gw/catalog/skills/secure-skill/references/escape.md",
            "/gw/catalog/skills/secure-skill/references/linked_dir/leak.md",
            "/gw/catalog/skills/symlink-skill/SKILL.md",
        ):
            r = await client.get(sym_url)
            assert r.status_code == 400, f"Expected 400 for {sym_url}, got {r.status_code}"
            assert r.json()["code"] == "INVALID_SKILL_PATH"
            assert "TOP_SECRET_VALUE" not in r.text
            assert "LEAKED_DIR_CONTENT" not in r.text

        # Encoded traversal, dot-segments, invalid slugs, backslashes -> 400 INVALID_SKILL_PATH
        for bad_url in (
            "/gw/catalog/skills/secure-skill/%2e%2e/secret.txt",
            "/gw/catalog/skills/secure-skill/references/..%2f..%2fsecret.txt",
            "/gw/catalog/skills/secure-skill/references/%252e%252e/secret.txt",
            "/gw/catalog/skills/secure-skill/references%5cok.md",
            "/gw/catalog/skills/secure-skill/references/.env",
            "/gw/catalog/skills/secure-skill/.git/config",
            "/gw/catalog/skills/secure-skill/C:/Windows/win.ini",
            "/gw/catalog/skills/secure-skill/README.md",
            "/gw/catalog/skills/INVALID_UPPER/SKILL.md",
            "/gw/catalog/skills/-leading-dash/SKILL.md",
            "/gw/catalog/skills/bad.slug/SKILL.md",
            "/gw/catalog/skills/%2e%2e/SKILL.md",
            f"/gw/catalog/skills/{'a' * 65}/SKILL.md",
        ):
            r = await client.get(bad_url)
            assert r.status_code == 400, f"Expected 400 for {bad_url}, got {r.status_code}"
            assert r.json()["code"] == "INVALID_SKILL_PATH"

        # Exact 1 MiB succeeds; > 1 MiB rejected with 413
        ok_1m = await client.get("/gw/catalog/skills/secure-skill/references/exact_1mib.txt")
        assert ok_1m.status_code == 200
        assert len(ok_1m.content) == MAX_SKILL_FILE_BYTES

        too_big = await client.get("/gw/catalog/skills/secure-skill/references/too_big.txt")
        assert too_big.status_code == 413
        assert too_big.json()["code"] == "PAYLOAD_TOO_LARGE"

        # Origin: null and cross-origin strictly rejected on /gw/catalog/skills/*
        null_resp = await client.get(
            "/gw/catalog/skills/secure-skill/SKILL.md",
            headers={"Origin": "null"},
        )
        assert null_resp.status_code == 403
        assert null_resp.json()["code"] == "ORIGIN_REJECTED"
        assert "access-control-allow-origin" not in null_resp.headers

        cross_resp = await client.get(
            "/gw/catalog/skills/secure-skill/references/ok.md",
            headers={"Origin": "https://evil.example.com"},
        )
        assert cross_resp.status_code == 403
        assert cross_resp.json()["code"] == "ORIGIN_REJECTED"
        assert "access-control-allow-origin" not in cross_resp.headers


@pytest.mark.asyncio
async def test_llm_proxy_preserves_429_retry_after_and_400_context_length_json(
    base_config: GatewayConfig,
    sample_catalog: LoadedCatalog,
) -> None:
    def llm_handler(request: httpx.Request) -> httpx.Response:
        if request.url.path == "/v1/models":
            return httpx.Response(
                429,
                json={"error": {"message": "Rate limit exceeded", "code": "rate_limit_exceeded"}},
                headers={"Retry-After": "12"},
            )
        if request.url.path == "/v1/chat/completions":
            body = request.content.decode("utf-8")
            if "trigger_429" in body:
                return httpx.Response(
                    429,
                    json={"error": {"message": "Too many requests; retry later."}},
                    headers={"Retry-After": "45"},
                )
            if "trigger_context_400" in body:
                auth = request.headers.get("authorization", "")
                return httpx.Response(
                    400,
                    json={
                        "error": {
                            "message": (
                                f"This model's maximum context length is 32768 tokens "
                                f"(caller {auth}). However, you requested 40120 tokens."
                            ),
                            "type": "invalid_request_error",
                            "code": "context_length_exceeded",
                        }
                    },
                )
        return httpx.Response(404)

    mock_llm = httpx.AsyncClient(transport=httpx.MockTransport(llm_handler))
    app = create_app(
        config=base_config,
        catalog=sample_catalog,
        llm_client=mock_llm,
        configure_structlog=False,
    )

    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=app),
        base_url="https://workbench.corp.internal",
    ) as client:
        # 429 on /v1/models preserves Retry-After
        r_models = await client.get(
            "/gw/llm/v1/models",
            headers={"Authorization": "Bearer secret-tok-429"},
        )
        assert r_models.status_code == 429
        assert r_models.headers.get("retry-after") == "12"
        assert r_models.headers.get("cache-control") == "no-store"

        # 429 on /v1/chat/completions preserves Retry-After
        r_429 = await client.post(
            "/gw/llm/v1/chat/completions",
            json={"model": "qwen", "messages": [{"role": "user", "content": "trigger_429"}]},
            headers={"Authorization": "Bearer secret-tok-429"},
        )
        assert r_429.status_code == 429
        assert r_429.headers.get("retry-after") == "45"
        assert r_429.headers.get("cache-control") == "no-store"
        assert r_429.json()["error"]["message"] == "Too many requests; retry later."

        # 400 context-length JSON passes through intact with caller token scrubbed
        r_400 = await client.post(
            "/gw/llm/v1/chat/completions",
            json={
                "model": "qwen",
                "messages": [{"role": "user", "content": "trigger_context_400"}],
            },
            headers={"Authorization": "Bearer super-secret-ctx-tok-777"},
        )
        assert r_400.status_code == 400
        assert r_400.headers.get("cache-control") == "no-store"
        assert "super-secret-ctx-tok-777" not in r_400.text
        parsed_400 = r_400.json()
        assert parsed_400["error"]["code"] == "context_length_exceeded"
        assert "maximum context length is 32768 tokens" in parsed_400["error"]["message"]
        assert "[REDACTED]" in parsed_400["error"]["message"]

    await mock_llm.aclose()


def test_python_schemas_and_typescript_contracts_field_parity() -> None:
    """Verify exact wire-contract field parity between schemas.py and web/src/types/{contracts,api}.ts."""
    contracts_src = CONTRACTS_TS.read_text(encoding="utf-8")
    api_src = API_TS.read_text(encoding="utf-8")

    model_pairs: list[tuple[type[BaseModel], str]] = [
        (schemas.ModelCapabilityOverride, "ModelCapabilityOverride"),
        (schemas.RoomTemplate, "RoomTemplate"),
        (schemas.OrgSkillFileEntry, "OrgSkillFileEntry"),
        (schemas.OrgSkill, "OrgSkill"),
        (schemas.OrgMcpServerPublic, "OrgMcpServer"),
        (schemas.GatewayCatalogResponse, "GatewayCatalogResponse"),
        (schemas.SearchSourceInfo, "SearchSourceInfo"),
        (schemas.SearchCapabilitiesResponse, "SearchCapabilitiesResponse"),
        (schemas.SearchQueryRequest, "SearchQueryRequest"),
        (schemas.SearchSnippet, "SearchSnippet"),
        (schemas.SearchHit, "SearchHit"),
        (schemas.SearchQueryResponse, "SearchQueryResponse"),
        (schemas.DocumentChunk, "DocumentChunk"),
        (schemas.DocumentContextResponse, "DocumentContextResponse"),
        (schemas.SearchAnswerRequest, "SearchAnswerRequest"),
        (schemas.SearchAnswerCitation, "SearchAnswerCitation"),
        (schemas.SearchAnswerResponse, "SearchAnswerResponse"),
        (schemas.SearchFeedbackRequest, "SearchFeedbackRequest"),
    ]

    for py_model, ts_interface in model_pairs:
        py_fields = set(py_model.model_fields.keys())
        ts_fields = _extract_ts_interface_fields(contracts_src, ts_interface)
        assert py_fields == ts_fields, (
            f"Field drift between Python {py_model.__name__} ({sorted(py_fields)}) "
            f"and TypeScript {ts_interface} ({sorted(ts_fields)})"
        )

    # Verify ModelCapabilities matches ModelCapabilityOverride minus id/display_name/recommended
    expected_default_cap_fields = _extract_ts_interface_fields(
        contracts_src, "ModelCapabilityOverride"
    ) - {"id", "display_name", "recommended"}
    assert set(schemas.ModelCapabilities.model_fields.keys()) == expected_default_cap_fields

    # Verify canonical aliases match api.ts exports
    assert schemas.CatalogResponse is schemas.GatewayCatalogResponse
    assert schemas.NormalizedSearchRequest is schemas.SearchQueryRequest
    assert schemas.NormalizedSearchResponse is schemas.SearchQueryResponse
    assert schemas.NormalizedDocumentResponse is schemas.DocumentContextResponse

    for symbol in (
        "CatalogResponse",
        "OrgSkillFileEntry",
        "SearchCapabilitiesResponse",
        "NormalizedSearchRequest",
        "NormalizedSearchResponse",
        "NormalizedDocumentResponse",
        "SearchAnswerStreamEvent",
    ):
        assert symbol in api_src, f"Expected '{symbol}' exported from web/src/types/api.ts"

    # Verify all 4 SearchAnswerStreamEvent discriminated variants parse cleanly
    adapter: TypeAdapter[Any] = TypeAdapter(schemas.SearchAnswerStreamEvent)
    ev_cit = adapter.validate_python(
        {
            "event": "citations",
            "citations": [
                {
                    "index": 1,
                    "provider": "tracehound",
                    "external_doc_id": "jira:ENG-1",
                    "title": "RCA",
                    "canonical_url": "https://jira.corp.internal/browse/ENG-1",
                    "source_type": "jira",
                    "chunk_index": 0,
                }
            ],
        }
    )
    assert isinstance(ev_cit, schemas.SearchAnswerCitationsEvent)
    assert isinstance(
        adapter.validate_python({"event": "delta", "text": "hello"}),
        schemas.SearchAnswerDeltaEvent,
    )
    assert isinstance(
        adapter.validate_python({"event": "error", "detail": "upstream timeout"}),
        schemas.SearchAnswerErrorEvent,
    )
    assert isinstance(
        adapter.validate_python(
            {"event": "done", "ok": True, "answer": "hello", "model": "qwen", "took_ms": 12.5}
        ),
        schemas.SearchAnswerDoneEvent,
    )
