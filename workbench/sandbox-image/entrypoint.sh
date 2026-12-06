#!/bin/sh
set -eu

# Ensure writable workspace subdirectories exist when /workspace is mounted as
# a fresh emptyDir (K8s) or tmpfs (Docker).
mkdir -p "${SANDBOX_WORKSPACE_DIR:-/workspace}/inputs" \
         "${SANDBOX_WORKSPACE_DIR:-/workspace}/outputs"

exec python3 /opt/sandbox-runner/runner.py
