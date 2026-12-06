#!/usr/bin/env bash
# =============================================================================
# AI Workbench (Local-First Edition) — Deterministic Self-Hosted Pyodide Fetcher
# =============================================================================
# Downloads the Pyodide WebAssembly runtime and pre-bundled data-analysis
# packages (numpy, pandas, matplotlib, pillow, pypdf, openpyxl + transitive
# dependencies) into `workbench/web/public/assets/pyodide/` so AI Workbench
# runs with ZERO external CDN or PyPI requests on corporate VPN / air-gapped
# networks.
#
# Usage:
#   ./workbench/scripts/fetch-pyodide-assets.sh [TARGET_DIR]
#   PYODIDE_VERSION=0.27.4 ./workbench/scripts/fetch-pyodide-assets.sh
#   ./workbench/scripts/fetch-pyodide-assets.sh --dry-run
#
# Environment overrides (useful for corporate Artifactory / Nexus mirrors):
#   PYODIDE_VERSION    Pyodide release version (default: 0.27.4)
#   PYODIDE_BASE_URL   Mirror URL for Pyodide distribution files
#                      (default: https://cdn.jsdelivr.net/pyodide/v${PYODIDE_VERSION}/full)
#   PYPI_INDEX_URL     Optional pip index URL for pure-Python wheels not in
#                      pyodide-lock.json (e.g., pypdf, openpyxl)
#   PYPDF_VERSION      Pinned pure-Python wheel version if absent from lockfile (default: 5.1.0)
#   OPENPYXL_VERSION   Pinned pure-Python wheel version if absent from lockfile (default: 3.1.5)
#   ET_XMLFILE_VERSION Pinned openpyxl dependency version if absent from lockfile (default: 2.0.0)
# =============================================================================

set -euo pipefail
export LC_ALL=C

SCRIPT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
DEFAULT_TARGET_DIR="$(cd "${SCRIPT_DIR}/.." && pwd)/web/public/assets/pyodide"

PYODIDE_VERSION="${PYODIDE_VERSION:-0.27.4}"
PYODIDE_BASE_URL="${PYODIDE_BASE_URL:-https://cdn.jsdelivr.net/pyodide/v${PYODIDE_VERSION}/full}"
PYPI_INDEX_URL="${PYPI_INDEX_URL:-}"
PYPDF_VERSION="${PYPDF_VERSION:-5.1.0}"
OPENPYXL_VERSION="${OPENPYXL_VERSION:-3.1.5}"
ET_XMLFILE_VERSION="${ET_XMLFILE_VERSION:-2.0.0}"

# Core pre-bundled packages required by AI Workbench TRD §6.4
REQUIRED_PACKAGES=(
  numpy
  pandas
  matplotlib
  pillow
  pypdf
  openpyxl
)

# Core Pyodide runtime artifacts required to boot the WebAssembly Worker offline
CORE_RUNTIME_FILES=(
  pyodide.js
  pyodide.mjs
  pyodide.asm.js
  pyodide.asm.wasm
  python_stdlib.zip
  pyodide-lock.json
  package.json
)

DRY_RUN=false
TARGET_DIR=""

usage() {
  cat <<EOF
Usage: $(basename "$0") [--dry-run] [--help] [TARGET_DIR]

Deterministically downloads self-hosted Pyodide ${PYODIDE_VERSION} runtime files
and pre-bundled packages (${REQUIRED_PACKAGES[*]} + transitive dependencies)
for zero-CDN air-gapped/VPN operation.

Arguments:
  TARGET_DIR   Destination directory (default: ${DEFAULT_TARGET_DIR})

Options:
  --dry-run    Print planned downloads and destination without fetching files
  -h, --help   Show this help message
EOF
}

while [[ $# -gt 0 ]]; do
  case "$1" in
    --dry-run)
      DRY_RUN=true
      shift
      ;;
    -h|--help)
      usage
      exit 0
      ;;
    -*)
      echo "ERROR: Unknown option: $1" >&2
      usage >&2
      exit 2
      ;;
    *)
      if [[ -n "${TARGET_DIR}" ]]; then
        echo "ERROR: Unexpected extra argument: $1" >&2
        usage >&2
        exit 2
      fi
      TARGET_DIR="$1"
      shift
      ;;
  esac
done

TARGET_DIR="${TARGET_DIR:-${DEFAULT_TARGET_DIR}}"

require_cmd() {
  if ! command -v "$1" >/dev/null 2>&1; then
    echo "ERROR: Required command '$1' not found in PATH." >&2
    exit 1
  fi
}

sha256_file() {
  local filepath="$1"
  if command -v sha256sum >/dev/null 2>&1; then
    sha256sum "${filepath}" | awk '{print $1}'
  elif command -v shasum >/dev/null 2>&1; then
    shasum -a 256 "${filepath}" | awk '{print $1}'
  else
    python3 -c 'import hashlib, sys; print(hashlib.sha256(open(sys.argv[1], "rb").read()).hexdigest())' "${filepath}"
  fi
}

download_file() {
  local url="$1"
  local dest="$2"
  local expected_sha="${3:-}"

  if [[ -f "${dest}" && -n "${expected_sha}" ]]; then
    local existing_sha
    existing_sha="$(sha256_file "${dest}")"
    if [[ "${existing_sha}" == "${expected_sha}" ]]; then
      echo "  [cached]   $(basename "${dest}") (sha256 verified)"
      return 0
    fi
  fi

  local tmp="${dest}.tmp.$$"
  curl --fail --show-error --silent --location \
    --retry 3 --retry-delay 2 --connect-timeout 15 --max-time 300 \
    "${url}" -o "${tmp}"

  if [[ -n "${expected_sha}" ]]; then
    local actual_sha
    actual_sha="$(sha256_file "${tmp}")"
    if [[ "${actual_sha}" != "${expected_sha}" ]]; then
      rm -f "${tmp}"
      echo "ERROR: SHA-256 mismatch for $(basename "${dest}")!" >&2
      echo "  expected: ${expected_sha}" >&2
      echo "  actual:   ${actual_sha}" >&2
      exit 1
    fi
  fi

  mv "${tmp}" "${dest}"
  echo "  [fetched]  $(basename "${dest}")"
}

echo "==> AI Workbench Pyodide Asset Fetcher"
echo "    Pyodide version : ${PYODIDE_VERSION}"
echo "    Base URL        : ${PYODIDE_BASE_URL}"
echo "    Target dir      : ${TARGET_DIR}"
echo "    Packages        : ${REQUIRED_PACKAGES[*]}"

if [[ "${DRY_RUN}" == "true" ]]; then
  echo "[dry-run] Would create ${TARGET_DIR}"
  echo "[dry-run] Would download core runtime files: ${CORE_RUNTIME_FILES[*]}"
  echo "[dry-run] Would resolve transitive dependency closure from pyodide-lock.json for: ${REQUIRED_PACKAGES[*]}"
  echo "[dry-run] Would fetch pinned pure-Python wheels if absent from lockfile: pypdf==${PYPDF_VERSION}, openpyxl==${OPENPYXL_VERSION}, et-xmlfile==${ET_XMLFILE_VERSION}"
  echo "[dry-run] Would generate deterministic ${TARGET_DIR}/SHA256SUMS and ${TARGET_DIR}/workbench-bundle.json"
  exit 0
fi

require_cmd curl
require_cmd python3

mkdir -p "${TARGET_DIR}"

echo "==> Step 1/4: Downloading Pyodide ${PYODIDE_VERSION} core runtime files..."
for filename in "${CORE_RUNTIME_FILES[@]}"; do
  download_file "${PYODIDE_BASE_URL}/${filename}" "${TARGET_DIR}/${filename}"
done

echo "==> Step 2/4: Resolving deterministic transitive dependency closure from pyodide-lock.json..."
LOCK_FILE="${TARGET_DIR}/pyodide-lock.json"
LOCK_PLAN_FILE="$(mktemp)"
MISSING_PKGS_FILE="$(mktemp)"
trap 'rm -f "${LOCK_PLAN_FILE}" "${MISSING_PKGS_FILE}"' EXIT

python3 - "${LOCK_FILE}" "${LOCK_PLAN_FILE}" "${MISSING_PKGS_FILE}" "${REQUIRED_PACKAGES[@]}" <<'PY'
import json
import sys
from collections import deque

lock_path, plan_path, missing_path, *requested = sys.argv[1:]
with open(lock_path, "r", encoding="utf-8") as fh:
    lock = json.load(fh)

packages = lock.get("packages", {})
by_lower = {k.lower(): k for k in packages}

resolved: dict[str, dict] = {}
missing: list[str] = []
queue: deque[str] = deque()

for pkg in requested:
    key = by_lower.get(pkg.lower())
    if key is None:
        missing.append(pkg)
    else:
        queue.append(key)

while queue:
    current = queue.popleft()
    if current in resolved:
        continue
    meta = packages.get(current)
    if not meta:
        continue
    resolved[current] = meta
    for dep in sorted(meta.get("depends", [])):
        dep_key = by_lower.get(dep.lower())
        if dep_key and dep_key not in resolved:
            queue.append(dep_key)

with open(plan_path, "w", encoding="utf-8") as out:
    for name in sorted(resolved):
        meta = resolved[name]
        file_name = meta.get("file_name", "")
        sha256 = meta.get("sha256", "")
        if file_name:
            out.write(f"{name}\t{file_name}\t{sha256}\n")

with open(missing_path, "w", encoding="utf-8") as out:
    for name in sorted(set(missing)):
        out.write(f"{name}\n")
PY

while IFS=$'\t' read -r pkg_name file_name expected_sha; do
  [[ -z "${file_name}" ]] && continue
  download_file "${PYODIDE_BASE_URL}/${file_name}" "${TARGET_DIR}/${file_name}" "${expected_sha}"
done < "${LOCK_PLAN_FILE}"

echo "==> Step 3/4: Fetching any pure-Python wheels absent from pyodide-lock.json..."
if [[ -s "${MISSING_PKGS_FILE}" ]]; then
  PIP_SPECS=()
  while IFS= read -r missing_pkg; do
    case "${missing_pkg}" in
      pypdf)
        PIP_SPECS+=("pypdf==${PYPDF_VERSION}")
        ;;
      openpyxl)
        PIP_SPECS+=("openpyxl==${OPENPYXL_VERSION}" "et-xmlfile==${ET_XMLFILE_VERSION}")
        ;;
      *)
        PIP_SPECS+=("${missing_pkg}")
        ;;
    esac
  done < "${MISSING_PKGS_FILE}"

  if [[ ${#PIP_SPECS[@]} -gt 0 ]]; then
    PIP_ARGS=(
      -m pip download
      --no-deps
      --only-binary=:all:
      --dest "${TARGET_DIR}"
    )
    if [[ -n "${PYPI_INDEX_URL}" ]]; then
      PIP_ARGS+=(--index-url "${PYPI_INDEX_URL}")
    fi
    echo "  Downloading pinned pure-Python wheels: ${PIP_SPECS[*]}"
    python3 "${PIP_ARGS[@]}" "${PIP_SPECS[@]}"

    # Register downloaded pure-Python wheels in pyodide-lock.json so pyodide.loadPackage()
    # loads them strictly from the local /assets/pyodide/ directory with zero network calls.
    python3 - "${LOCK_FILE}" "${TARGET_DIR}" "${PIP_SPECS[@]}" <<'PY'
import hashlib
import json
import sys
from pathlib import Path

lock_path = Path(sys.argv[1])
target_dir = Path(sys.argv[2])
specs = sys.argv[3:]

with lock_path.open("r", encoding="utf-8") as fh:
    lock = json.load(fh)

packages = lock.setdefault("packages", {})

extra_meta = {
    "pypdf": {"imports": ["pypdf"], "depends": []},
    "openpyxl": {"imports": ["openpyxl"], "depends": ["et-xmlfile"]},
    "et-xmlfile": {"imports": ["et_xmlfile"], "depends": []},
}

for spec in specs:
    pkg_name, _, pkg_ver = spec.partition("==")
    norm_prefix = pkg_name.lower().replace("-", "_")
    matches = sorted(target_dir.glob(f"{norm_prefix}-{pkg_ver}-*.whl"))
    if not matches:
        matches = sorted(target_dir.glob(f"{norm_prefix}-*.whl"))
    if not matches:
        raise SystemExit(f"ERROR: Expected downloaded wheel for {spec} in {target_dir}")
    wheel = matches[-1]
    digest = hashlib.sha256(wheel.read_bytes()).hexdigest()
    meta = extra_meta.get(pkg_name.lower(), {"imports": [norm_prefix], "depends": []})
    packages[pkg_name.lower()] = {
        "name": pkg_name.lower(),
        "version": pkg_ver or "0.0.0",
        "file_name": wheel.name,
        "install_dir": "site",
        "sha256": digest,
        "package_type": "package",
        "imports": meta["imports"],
        "depends": meta["depends"],
    }

with lock_path.open("w", encoding="utf-8") as fh:
    json.dump(lock, fh, indent=2, sort_keys=True)
    fh.write("\n")
PY
  fi
fi

echo "==> Step 4/4: Writing deterministic SHA256SUMS and workbench-bundle.json..."
python3 - "${TARGET_DIR}" "${PYODIDE_VERSION}" "${REQUIRED_PACKAGES[@]}" <<'PY'
import hashlib
import json
import sys
from pathlib import Path

target_dir = Path(sys.argv[1])
pyodide_version = sys.argv[2]
requested_packages = sys.argv[3:]

skip_names = {"SHA256SUMS", "workbench-bundle.json"}
files = sorted(
    p for p in target_dir.iterdir()
    if p.is_file() and p.name not in skip_names and not p.name.endswith(".tmp")
)

checksum_lines = []
manifest_files = []
for path in files:
    digest = hashlib.sha256(path.read_bytes()).hexdigest()
    checksum_lines.append(f"{digest}  {path.name}")
    manifest_files.append({
        "name": path.name,
        "size_bytes": path.stat().st_size,
        "sha256": digest,
    })

(target_dir / "SHA256SUMS").write_text("\n".join(checksum_lines) + "\n", encoding="utf-8")

bundle = {
    "pyodide_version": pyodide_version,
    "packages": requested_packages,
    "file_count": len(manifest_files),
    "files": manifest_files,
}
(target_dir / "workbench-bundle.json").write_text(
    json.dumps(bundle, indent=2, sort_keys=True) + "\n",
    encoding="utf-8",
)
PY

echo "==> Done! Self-hosted Pyodide ${PYODIDE_VERSION} bundle ready at: ${TARGET_DIR}"
