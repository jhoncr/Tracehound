# mypy: disable-error-code="import-untyped"
"""Read-only loader for workbench/config/catalog.yaml and config/skills/<slug>/ bundles.

Exposes GatewayCatalogResponse to the SPA while keeping internal catalog MCP
server target URLs strictly server-side, and serves org-curated skill files
under strict canonical path, symlink, and size guardrails.
"""

from __future__ import annotations

import mimetypes
import re
from collections.abc import Mapping
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Literal
from urllib.parse import unquote

import structlog
import yaml
from pydantic import BaseModel, ConfigDict, Field, field_validator

from workbench_gateway.config import GatewayConfig, MCPConfig, load_yaml_with_env
from workbench_gateway.errors import BadRequestError, GatewayError, PayloadTooLargeError
from workbench_gateway.schemas import (
    CatalogAppConfig,
    CatalogModelsConfig,
    CatalogResponse,
    GatewayCatalogResponse,
    McpPolicyResponse,
    ModelCapabilities,
    ModelCapabilityOverride,
    ModelDefaultCapabilities,
    OrgMcpServerPublic,
    OrgSkill,
    OrgSkillFileEntry,
    PublicOrgMcpServer,
    RoomTemplate,
)

logger = structlog.get_logger(__name__)

MAX_SKILL_FILE_BYTES = 1_048_576  # 1 MiB
SKILL_SLUG_RE = re.compile(r"^[a-z0-9][a-z0-9_-]{0,63}$")
ALLOWED_SKILL_BUNDLE_DIRS: tuple[str, ...] = ("references", "templates", "scripts")
_FORBIDDEN_RAW_SKILL_TOKENS: tuple[str, ...] = ("%2e", "%5c", "%00", "%2f", "..", "\\")

_EXTENSION_MIME_TYPES: dict[str, str] = {
    ".md": "text/markdown",
    ".markdown": "text/markdown",
    ".py": "text/x-python",
    ".txt": "text/plain",
    ".log": "text/plain",
    ".json": "application/json",
    ".csv": "text/csv",
    ".yaml": "text/yaml",
    ".yml": "text/yaml",
    ".toml": "application/toml",
    ".xml": "application/xml",
    ".html": "text/html",
    ".htm": "text/html",
    ".svg": "image/svg+xml",
    ".sh": "text/x-shellscript",
    ".bash": "text/x-shellscript",
    ".zsh": "text/x-shellscript",
    ".sql": "application/sql",
    ".js": "text/javascript",
    ".mjs": "text/javascript",
    ".ts": "text/typescript",
    ".png": "image/png",
    ".jpg": "image/jpeg",
    ".jpeg": "image/jpeg",
    ".webp": "image/webp",
    ".gif": "image/gif",
    ".pdf": "application/pdf",
}


def is_executable_in_pyodide(relative_path: str) -> bool:
    """Return True ONLY for pure-Python scripts under scripts/*.py."""
    return relative_path.startswith("scripts/") and relative_path.lower().endswith(".py")


def infer_skill_mime_type(relative_path: str) -> str:
    """Return deterministic MIME type for a bundled org skill file."""
    suffix = Path(relative_path).suffix.lower()
    if suffix in _EXTENSION_MIME_TYPES:
        return _EXTENSION_MIME_TYPES[suffix]
    guessed, _ = mimetypes.guess_type(relative_path)
    return guessed or "application/octet-stream"


def validate_skill_slug(slug: str) -> str:
    """Validate an org skill slug against ^[a-z0-9][a-z0-9_-]{0,63}$."""
    if not isinstance(slug, str) or not SKILL_SLUG_RE.fullmatch(slug):
        raise BadRequestError(
            "Invalid skill slug: must match ^[a-z0-9][a-z0-9_-]{0,63}$.",
            code="INVALID_SKILL_PATH",
        )
    return slug


def _has_windows_drive(text: str) -> bool:
    return len(text) >= 2 and text[0].isalpha() and text[1] == ":"


def validate_skill_relative_path(
    relative_path: str,
    *,
    raw_path: bytes | None = None,
) -> str:
    """Strictly validate a canonical relative skill file path.

    Rejects `..`, leading `/`, `\\`, NUL/control bytes, Windows drive letters,
    hidden dot-segments (`.git`, `.env`), and percent-encoded traversal forms.
    Permits only `SKILL.md` or files under `references/`, `templates/`, `scripts/`.
    """
    if raw_path is not None:
        raw_str = raw_path.decode("latin-1", errors="replace")
        marker = "/gw/catalog/skills/"
        idx = raw_str.lower().find(marker)
        if idx != -1:
            raw_suffix = raw_str[idx + len(marker) :]
            lower_raw = raw_suffix.lower()
            if any(tok in lower_raw for tok in _FORBIDDEN_RAW_SKILL_TOKENS) or any(
                ord(ch) < 32 or ord(ch) == 127 for ch in raw_suffix
            ):
                raise BadRequestError(
                    "Invalid skill file path: traversal or encoded separator rejected.",
                    code="INVALID_SKILL_PATH",
                )

    if not isinstance(relative_path, str) or not relative_path or not relative_path.strip():
        raise BadRequestError(
            "Invalid skill file path: path must not be empty.",
            code="INVALID_SKILL_PATH",
        )
    if len(relative_path) > 512:
        raise BadRequestError(
            "Invalid skill file path: exceeds maximum length.",
            code="INVALID_SKILL_PATH",
        )

    decoded_once = unquote(relative_path)
    decoded_twice = unquote(decoded_once)
    for candidate in (relative_path, decoded_once, decoded_twice):
        if any(ord(ch) < 32 or ord(ch) == 127 for ch in candidate):
            raise BadRequestError(
                "Invalid skill file path: control characters or NUL bytes are forbidden.",
                code="INVALID_SKILL_PATH",
            )
        if (
            candidate.startswith("/")
            or candidate.endswith("/")
            or "\\" in candidate
            or "?" in candidate
            or "#" in candidate
            or _has_windows_drive(candidate)
        ):
            raise BadRequestError(
                "Invalid skill file path: absolute paths, backslashes, and drive letters are forbidden.",
                code="INVALID_SKILL_PATH",
            )
        segments = candidate.split("/")
        for seg in segments:
            if not seg or seg in (".", "..") or seg.startswith(".") or _has_windows_drive(seg):
                raise BadRequestError(
                    "Invalid skill file path: traversal or hidden dot-segment rejected.",
                    code="INVALID_SKILL_PATH",
                )

    canonical_segments = relative_path.split("/")
    if canonical_segments == ["SKILL.md"]:
        return "SKILL.md"
    if len(canonical_segments) >= 2 and canonical_segments[0] in ALLOWED_SKILL_BUNDLE_DIRS:
        return relative_path

    raise BadRequestError(
        "Invalid skill file path: only SKILL.md and files under references/, templates/, or scripts/ are allowed.",
        code="INVALID_SKILL_PATH",
    )


def _parse_skill_frontmatter(markdown_text: str) -> dict[str, Any]:
    normalized = markdown_text.lstrip("\ufeff").replace("\r\n", "\n")
    lines = normalized.split("\n")
    if not lines or lines[0].strip() != "---":
        return {}
    closing_idx = -1
    for idx in range(1, len(lines)):
        if lines[idx].strip() == "---":
            closing_idx = idx
            break
    if closing_idx == -1:
        return {}
    raw_yaml = "\n".join(lines[1:closing_idx])
    try:
        parsed = yaml.safe_load(raw_yaml)
    except yaml.YAMLError:
        return {}
    return parsed if isinstance(parsed, dict) else {}


def _walk_safe_skill_files(
    skill_dir: Path,
    skill_root_resolved: Path,
    current_dir: Path,
) -> list[tuple[str, Path, int]]:
    """Recursively collect regular files under current_dir while skipping symlinks & dotfiles."""
    if current_dir.is_symlink() or not current_dir.is_dir():
        return []
    try:
        entries = sorted(current_dir.iterdir(), key=lambda p: p.name)
    except OSError:
        return []

    found: list[tuple[str, Path, int]] = []
    for entry in entries:
        if entry.name.startswith("."):
            continue
        if entry.is_symlink():
            logger.warning("catalog_skill_symlink_skipped", path=entry.name)
            continue
        if entry.is_dir():
            found.extend(_walk_safe_skill_files(skill_dir, skill_root_resolved, entry))
        elif entry.is_file():
            try:
                resolved = entry.resolve(strict=True)
                stat_size = resolved.stat().st_size
            except OSError:
                continue
            if not resolved.is_relative_to(skill_root_resolved):
                logger.warning("catalog_skill_escape_skipped", path=entry.name)
                continue
            rel_path = entry.relative_to(skill_dir).as_posix()
            try:
                canonical = validate_skill_relative_path(rel_path)
            except BadRequestError:
                continue
            if stat_size > MAX_SKILL_FILE_BYTES:
                logger.warning(
                    "catalog_skill_file_too_large_skipped",
                    relative_path=canonical,
                    size_bytes=stat_size,
                )
                continue
            found.append((canonical, entry, stat_size))
    return found


class CatalogSkillConfig(BaseModel):
    """Server-side catalog skill entry supporting inline body_markdown and inline files."""

    model_config = ConfigDict(from_attributes=True)

    slug: str
    name: str
    description: str = ""
    tags: list[str] = Field(default_factory=list)
    body_markdown: str = ""
    files: dict[str, str] = Field(default_factory=dict)

    @field_validator("files", mode="before")
    @classmethod
    def _coerce_files(cls, value: Any) -> dict[str, str]:
        if value is None:
            return {}
        if isinstance(value, dict):
            return {str(k): str(v) for k, v in value.items()}
        if isinstance(value, list):
            # Backwards compatibility if an OrgSkill with list[OrgSkillFileEntry] is supplied.
            return {}
        raise ValueError("Skill 'files' must be a mapping of relative_path to UTF-8 text.")


class CatalogMcpServerConfig(BaseModel):
    """Server-side catalog MCP entry including internal URL (never sent to browser)."""

    id: str
    name: str
    description: str = ""
    url: str
    auth_mode: Literal["none", "user_bearer"] = "none"
    trust_readonly_hint: bool = False
    auto_approve_tools: list[str] = Field(default_factory=list)


class CatalogFileSchema(BaseModel):
    app: CatalogAppConfig = Field(default_factory=CatalogAppConfig)
    models: CatalogModelsConfig = Field(default_factory=CatalogModelsConfig)
    room_templates: list[RoomTemplate] = Field(default_factory=list)
    skills: list[CatalogSkillConfig] = Field(default_factory=list)
    mcp_servers: list[CatalogMcpServerConfig] = Field(default_factory=list)


@dataclass
class _SkillBundleState:
    slug: str
    name: str
    description: str
    tags: list[str]
    body_markdown: str
    inline_skill_md: bytes | None
    inline_files: dict[str, bytes]
    disk_skill_dir: Path | None
    disk_root_resolved: Path | None
    manifest_entries: dict[str, OrgSkillFileEntry]

    def to_public_skill(self) -> OrgSkill:
        sorted_files = [
            self.manifest_entries[key] for key in sorted(self.manifest_entries.keys())
        ]
        return OrgSkill(
            slug=self.slug,
            name=self.name,
            description=self.description,
            tags=list(self.tags),
            body_markdown=self.body_markdown,
            files=sorted_files,
        )


class LoadedCatalog:
    """Immutable in-memory catalog holding server-side MCP URLs, skill bundles, and public projection."""

    def __init__(
        self,
        schema: CatalogFileSchema,
        *,
        skills_dir: Path | None = None,
    ) -> None:
        self._schema = schema
        self._skills_dir: Path | None = skills_dir
        self._mcp_servers_by_id: dict[str, CatalogMcpServerConfig] = {
            server.id: server for server in schema.mcp_servers
        }
        self._skills_by_slug: dict[str, _SkillBundleState] = {}
        self._skill_order: list[str] = []
        self._load_skill_bundles()

    def _load_skill_bundles(self) -> None:
        # 1) Register skills declared inline in catalog.yaml (preserving order).
        for entry in self._schema.skills:
            slug = entry.slug.strip()
            if not SKILL_SLUG_RE.fullmatch(slug):
                logger.warning("catalog_skill_invalid_slug_skipped", slug=slug)
                continue

            inline_files: dict[str, bytes] = {}
            inline_skill_md: bytes | None = None
            manifest: dict[str, OrgSkillFileEntry] = {}

            for raw_rel, content in entry.files.items():
                try:
                    canonical = validate_skill_relative_path(raw_rel)
                except BadRequestError:
                    logger.warning(
                        "catalog_inline_skill_file_invalid_path_skipped",
                        slug=slug,
                        relative_path=raw_rel,
                    )
                    continue
                encoded = content.encode("utf-8")
                if canonical == "SKILL.md":
                    inline_skill_md = encoded
                    continue
                inline_files[canonical] = encoded
                if len(encoded) <= MAX_SKILL_FILE_BYTES:
                    manifest[canonical] = OrgSkillFileEntry(
                        relative_path=canonical,
                        size_bytes=len(encoded),
                        mime_type=infer_skill_mime_type(canonical),
                        executable_in_pyodide=is_executable_in_pyodide(canonical),
                    )

            if inline_skill_md is None and entry.body_markdown:
                inline_skill_md = entry.body_markdown.encode("utf-8")

            state = _SkillBundleState(
                slug=slug,
                name=entry.name,
                description=entry.description,
                tags=list(entry.tags),
                body_markdown=entry.body_markdown,
                inline_skill_md=inline_skill_md,
                inline_files=inline_files,
                disk_skill_dir=None,
                disk_root_resolved=None,
                manifest_entries=manifest,
            )
            if slug not in self._skills_by_slug:
                self._skill_order.append(slug)
            self._skills_by_slug[slug] = state

        # 2) Auto-discover optional config/skills/<slug>/ directories next to catalog.yaml.
        if (
            self._skills_dir is None
            or self._skills_dir.is_symlink()
            or not self._skills_dir.is_dir()
        ):
            return

        try:
            dir_entries = sorted(self._skills_dir.iterdir(), key=lambda p: p.name)
        except OSError:
            return

        for skill_dir in dir_entries:
            slug = skill_dir.name
            if slug.startswith(".") or skill_dir.is_symlink() or not skill_dir.is_dir():
                continue
            if not SKILL_SLUG_RE.fullmatch(slug):
                continue

            try:
                skill_root_resolved = skill_dir.resolve(strict=True)
            except OSError:
                continue

            skill_md_path = skill_dir / "SKILL.md"
            disk_skill_md_text: str | None = None
            if (
                skill_md_path.exists()
                and not skill_md_path.is_symlink()
                and skill_md_path.is_file()
            ):
                try:
                    resolved_md = skill_md_path.resolve(strict=True)
                    if (
                        resolved_md.is_relative_to(skill_root_resolved)
                        and resolved_md.stat().st_size <= MAX_SKILL_FILE_BYTES
                    ):
                        disk_skill_md_text = resolved_md.read_text(encoding="utf-8")
                except (OSError, UnicodeDecodeError):
                    disk_skill_md_text = None

            state_opt = self._skills_by_slug.get(slug)
            if state_opt is None:
                # Disk-only skill must include a valid SKILL.md (keeps /gw/catalog lean: body_markdown="").
                if disk_skill_md_text is None:
                    continue
                fm = _parse_skill_frontmatter(disk_skill_md_text)
                raw_name = fm.get("name")
                name = (
                    str(raw_name).strip()
                    if isinstance(raw_name, str) and raw_name.strip()
                    else slug.replace("-", " ").replace("_", " ").title()
                )
                raw_desc = fm.get("description")
                description = str(raw_desc).strip() if isinstance(raw_desc, str) else ""
                raw_tags = fm.get("tags")
                tags = (
                    [str(t).strip() for t in raw_tags if str(t).strip()]
                    if isinstance(raw_tags, list)
                    else []
                )
                state_opt = _SkillBundleState(
                    slug=slug,
                    name=name,
                    description=description,
                    tags=tags,
                    body_markdown="",
                    inline_skill_md=None,
                    inline_files={},
                    disk_skill_dir=skill_dir,
                    disk_root_resolved=skill_root_resolved,
                    manifest_entries={},
                )
                self._skills_by_slug[slug] = state_opt
                self._skill_order.append(slug)
            else:
                state_opt.disk_skill_dir = skill_dir
                state_opt.disk_root_resolved = skill_root_resolved
                if disk_skill_md_text is not None:
                    fm = _parse_skill_frontmatter(disk_skill_md_text)
                    if not state_opt.description and isinstance(fm.get("description"), str):
                        state_opt.description = str(fm["description"]).strip()

            for subdir_name in ALLOWED_SKILL_BUNDLE_DIRS:
                subdir = skill_dir / subdir_name
                for rel_path, _file_path, size_bytes in _walk_safe_skill_files(
                    skill_dir, skill_root_resolved, subdir
                ):
                    state_opt.manifest_entries[rel_path] = OrgSkillFileEntry(
                        relative_path=rel_path,
                        size_bytes=size_bytes,
                        mime_type=infer_skill_mime_type(rel_path),
                        executable_in_pyodide=is_executable_in_pyodide(rel_path),
                    )

    @property
    def schema(self) -> CatalogFileSchema:
        return self._schema

    def get_mcp_server(self, server_id: str) -> CatalogMcpServerConfig | None:
        return self._mcp_servers_by_id.get(server_id)

    def get_skill(self, slug: str) -> OrgSkill | None:
        bundle = self._skills_by_slug.get(slug)
        return bundle.to_public_skill() if bundle is not None else None

    def get_skill_file(
        self,
        slug: str,
        relative_path: str,
        *,
        raw_path: bytes | None = None,
    ) -> tuple[bytes, str]:
        """Fetch raw bytes and MIME type for an org skill file under strict safety checks.

        Rejects invalid slugs, path traversal, hidden dot-segments, symlinks, and
        files exceeding 1 MiB. Serves `SKILL.md` (disk or inline `body_markdown`)
        and bundled files under `references/`, `templates/`, `scripts/`.
        """
        safe_slug = validate_skill_slug(slug)
        canonical_path = validate_skill_relative_path(relative_path, raw_path=raw_path)

        # Defense-in-depth: reject symlinked skill directories even if skipped at load time.
        if self._skills_dir is not None:
            candidate_skill_dir = self._skills_dir / safe_slug
            if candidate_skill_dir.is_symlink():
                raise BadRequestError(
                    "Symlinks are forbidden in org skill bundles.",
                    code="INVALID_SKILL_PATH",
                )

        bundle = self._skills_by_slug.get(safe_slug)
        if bundle is None:
            raise GatewayError(
                f"Org skill '{safe_slug}' not found.",
                status_code=404,
                code="SKILL_FILE_NOT_FOUND",
            )

        # 1) Check filesystem bundle first (enforcing component-wise symlink & root checks).
        if bundle.disk_skill_dir is not None and bundle.disk_root_resolved is not None:
            current = bundle.disk_skill_dir
            for part in canonical_path.split("/"):
                current = current / part
                if current.is_symlink():
                    raise BadRequestError(
                        "Symlinks are forbidden in org skill bundles.",
                        code="INVALID_SKILL_PATH",
                    )
                if current.exists():
                    try:
                        resolved_part = current.resolve(strict=True)
                    except OSError as exc:
                        raise BadRequestError(
                            "Unable to resolve org skill file path safely.",
                            code="INVALID_SKILL_PATH",
                        ) from exc
                    if not resolved_part.is_relative_to(bundle.disk_root_resolved):
                        raise BadRequestError(
                            "Skill file resolves outside its bundle root.",
                            code="INVALID_SKILL_PATH",
                        )

            if current.exists():
                if not current.is_file():
                    raise GatewayError(
                        f"Skill file '{canonical_path}' not found.",
                        status_code=404,
                        code="SKILL_FILE_NOT_FOUND",
                    )
                try:
                    resolved_file = current.resolve(strict=True)
                except OSError as exc:
                    raise BadRequestError(
                        "Unable to resolve org skill file safely.",
                        code="INVALID_SKILL_PATH",
                    ) from exc
                if not resolved_file.is_relative_to(bundle.disk_root_resolved):
                    raise BadRequestError(
                        "Skill file resolves outside its bundle root.",
                        code="INVALID_SKILL_PATH",
                    )
                with resolved_file.open("rb") as handle:
                    data = handle.read(MAX_SKILL_FILE_BYTES + 1)
                if len(data) > MAX_SKILL_FILE_BYTES:
                    raise PayloadTooLargeError(
                        f"Skill file '{canonical_path}' exceeds maximum size of {MAX_SKILL_FILE_BYTES} bytes.",
                        max_bytes=MAX_SKILL_FILE_BYTES,
                    )
                return data, infer_skill_mime_type(canonical_path)

        # 2) Fallback to inline content defined in catalog.yaml.
        if canonical_path == "SKILL.md":
            if bundle.inline_skill_md is not None:
                if len(bundle.inline_skill_md) > MAX_SKILL_FILE_BYTES:
                    raise PayloadTooLargeError(
                        f"Skill file 'SKILL.md' exceeds maximum size of {MAX_SKILL_FILE_BYTES} bytes.",
                        max_bytes=MAX_SKILL_FILE_BYTES,
                    )
                return bundle.inline_skill_md, "text/markdown"
            raise GatewayError(
                f"Skill file 'SKILL.md' not found for skill '{safe_slug}'.",
                status_code=404,
                code="SKILL_FILE_NOT_FOUND",
            )

        inline_bytes = bundle.inline_files.get(canonical_path)
        if inline_bytes is not None:
            if len(inline_bytes) > MAX_SKILL_FILE_BYTES:
                raise PayloadTooLargeError(
                    f"Skill file '{canonical_path}' exceeds maximum size of {MAX_SKILL_FILE_BYTES} bytes.",
                    max_bytes=MAX_SKILL_FILE_BYTES,
                )
            return inline_bytes, infer_skill_mime_type(canonical_path)

        raise GatewayError(
            f"Skill file '{canonical_path}' not found for skill '{safe_slug}'.",
            status_code=404,
            code="SKILL_FILE_NOT_FOUND",
        )

    def to_public_response(self, mcp_config: MCPConfig) -> GatewayCatalogResponse:
        public_servers = [
            OrgMcpServerPublic(
                id=s.id,
                name=s.name,
                description=s.description,
                auth_mode=s.auth_mode,
                trust_readonly_hint=s.trust_readonly_hint,
                auto_approve_tools=list(s.auto_approve_tools),
            )
            for s in self._schema.mcp_servers
        ]
        public_skills = [
            self._skills_by_slug[slug].to_public_skill() for slug in self._skill_order
        ]
        return GatewayCatalogResponse(
            app=self._schema.app,
            models=self._schema.models,
            room_templates=list(self._schema.room_templates),
            skills=public_skills,
            mcp_servers=public_servers,
            mcp_policy=McpPolicyResponse(
                allow_custom_urls=mcp_config.allow_custom_urls,
                allowed_domains=list(mcp_config.allowed_domains),
                allowed_ports=list(mcp_config.allowed_ports),
                require_https=mcp_config.require_https,
            ),
        )


def load_catalog(
    path: str | Path | None = None,
    *,
    gateway_config: GatewayConfig | None = None,
    skills_dir: str | Path | None = None,
    env: Mapping[str, str] | None = None,
) -> LoadedCatalog:
    """Load catalog.yaml with ${VAR:-default} interpolation and optional sibling skills/ dir."""
    catalog_path: Path | None = None
    if path is not None:
        catalog_path = Path(path)
    elif gateway_config is not None:
        catalog_path = gateway_config.resolve_path(gateway_config.server.catalog_path)
    else:
        for candidate in (Path("./config/catalog.yaml"), Path("./workbench/config/catalog.yaml")):
            if candidate.is_file():
                catalog_path = candidate
                break

    resolved_skills_dir: Path | None = Path(skills_dir) if skills_dir is not None else None
    if catalog_path is None or not catalog_path.is_file():
        if path is not None:
            raise FileNotFoundError(f"Catalog file not found: {catalog_path}")
        return LoadedCatalog(CatalogFileSchema(), skills_dir=resolved_skills_dir)

    if resolved_skills_dir is None:
        sibling_skills = catalog_path.resolve().parent / "skills"
        if sibling_skills.is_dir() and not sibling_skills.is_symlink():
            resolved_skills_dir = sibling_skills

    data = load_yaml_with_env(catalog_path, env=env)
    return LoadedCatalog(
        CatalogFileSchema.model_validate(data),
        skills_dir=resolved_skills_dir,
    )


__all__ = [
    "ALLOWED_SKILL_BUNDLE_DIRS",
    "MAX_SKILL_FILE_BYTES",
    "SKILL_SLUG_RE",
    "CatalogAppConfig",
    "CatalogFileSchema",
    "CatalogMcpServerConfig",
    "CatalogModelsConfig",
    "CatalogResponse",
    "CatalogSkillConfig",
    "GatewayCatalogResponse",
    "LoadedCatalog",
    "McpPolicyResponse",
    "ModelCapabilities",
    "ModelCapabilityOverride",
    "ModelDefaultCapabilities",
    "OrgMcpServerPublic",
    "OrgSkill",
    "OrgSkillFileEntry",
    "PublicOrgMcpServer",
    "RoomTemplate",
    "infer_skill_mime_type",
    "is_executable_in_pyodide",
    "load_catalog",
    "validate_skill_relative_path",
    "validate_skill_slug",
]
