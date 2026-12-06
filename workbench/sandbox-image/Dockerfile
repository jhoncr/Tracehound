# Hardened, zero-credential code execution sandbox image for Tracehound Workbench.
# Runs as unprivileged UID/GID 10001 with read-only root filesystem compatibility.
FROM python:3.11-slim-bookworm

ENV PYTHONDONTWRITEBYTECODE=1 \
    PYTHONUNBUFFERED=1 \
    PIP_NO_CACHE_DIR=1 \
    MPLBACKEND=Agg \
    MPLCONFIGDIR=/tmp/matplotlib \
    HOME=/workspace \
    TMPDIR=/tmp \
    SANDBOX_RUNNER_HOST=0.0.0.0 \
    SANDBOX_RUNNER_PORT=8088 \
    SANDBOX_WORKSPACE_DIR=/workspace \
    SANDBOX_TMP_DIR=/tmp

# Install Node.js (for JS/TS analysis & chart tooling) and minimal system libraries
# required by matplotlib/Pillow/scipy; purge apt caches afterwards.
RUN apt-get update && apt-get install -y --no-install-recommends \
        ca-certificates \
        curl \
        gnupg \
        nodejs \
        npm \
        jq \
        libfreetype6 \
        libjpeg62-turbo \
        libpng16-16 \
        libwebp7 \
        fonts-dejavu-core \
    && rm -rf /var/lib/apt/lists/*

# Install Python data/chart libraries for user code execution (runner.py itself uses stdlib only).
COPY requirements.txt /tmp/requirements.txt
RUN pip install --no-cache-dir -r /tmp/requirements.txt \
    && rm -f /tmp/requirements.txt

# Create unprivileged sandbox user (UID/GID 10001) and mount-point directories.
RUN groupadd --gid 10001 sandbox \
    && useradd --uid 10001 --gid 10001 --home-dir /workspace --shell /bin/sh --no-create-home sandbox \
    && mkdir -p /opt/sandbox-runner /workspace/inputs /workspace/outputs /tmp \
    && chown -R 10001:10001 /workspace /tmp

# Runner code is owned by root and read-only to UID 10001.
COPY runner.py /opt/sandbox-runner/runner.py
COPY entrypoint.sh /opt/sandbox-runner/entrypoint.sh
RUN chmod 0555 /opt/sandbox-runner/entrypoint.sh \
    && chmod 0444 /opt/sandbox-runner/runner.py \
    && chown -R 0:0 /opt/sandbox-runner

USER 10001:10001
WORKDIR /workspace
EXPOSE 8088

ENTRYPOINT ["/opt/sandbox-runner/entrypoint.sh"]
