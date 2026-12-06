from __future__ import annotations

import logging
import re
import sys
from contextvars import ContextVar
from typing import Any

import structlog
from prometheus_client import Counter, Gauge, Histogram

REQUEST_ID_CTX: ContextVar[str] = ContextVar("workbench_request_id", default="")

REDACTED = "***REDACTED***"

_SENSITIVE_KEYS: frozenset[str] = frozenset(
    {
        "authorization",
        "cookie",
        "set-cookie",
        "set_cookie",
        "x-csrf-token",
        "x_csrf_token",
        "csrf_token",
        "session_token",
        "raw_session_token",
        "access_token",
        "refresh_token",
        "id_token",
        "runner_token",
        "encrypted_tokens",
        "encrypted_token",
        "encrypted_runner_token",
        "encrypted_pkce_verifier",
        "pkce_verifier",
        "code_verifier",
        "client_secret",
        "secret",
        "secret_value",
        "secret_access_key",
        "api_key",
        "api_token",
        "bot_token",
        "password",
        "token",
        "dsn",
        "postgres_dsn",
        "api_dsn",
        "worker_dsn",
    }
)

# Scrub AWS/S3 SigV4 presigned query params from logged URLs and exception traces (§10.4).
_PRESIGNED_PARAM_RE = re.compile(
    r"(?i)([?&](?:X-Amz-Signature|X-Amz-Security-Token|X-Amz-Credential)=)([^&\s\"'<>]+)"
)
_BEARER_RE = re.compile(r"(?i)\b(Bearer\s+)([A-Za-z0-9._~+/=-]{8,})")
_COOKIE_HEADER_RE = re.compile(
    r"(?i)((?:__Host-)?wb_(?:session|csrf)=)([^;\s\"'<>]+)"
)

# --- Prometheus Metrics (§10.4) ---

HTTP_REQUESTS = Counter(
    "workbench_http_requests_total",
    "Total Workbench HTTP requests",
    labelnames=("method", "path", "status"),
)
HTTP_REQUEST_LATENCY = Histogram(
    "workbench_http_request_duration_seconds",
    "Workbench HTTP request latency seconds",
    labelnames=("method", "path"),
    buckets=(0.01, 0.025, 0.05, 0.1, 0.25, 0.5, 1.0, 2.5, 5.0, 15.0, 60.0),
)
ACTIVE_SSE_STREAMS = Gauge(
    "workbench_active_sse_streams",
    "Currently open agent SSE streams",
)
LLM_TTFT = Histogram(
    "workbench_llm_ttft_seconds",
    "Time to first token from the Workbench LLM endpoint",
    labelnames=("provider", "model"),
    buckets=(0.05, 0.1, 0.25, 0.5, 1.0, 2.0, 5.0, 10.0, 30.0),
)
LLM_TOKENS_TOTAL = Counter(
    "workbench_llm_tokens_total",
    "Total LLM tokens consumed by Workbench agent turns",
    labelnames=("provider", "model", "direction"),
)
MCP_TOOL_CALLS = Counter(
    "workbench_mcp_tool_calls_total",
    "Total MCP tool calls",
    labelnames=("server", "tool", "status"),
)
MCP_TOOL_LATENCY = Histogram(
    "workbench_mcp_tool_duration_seconds",
    "MCP tool call latency seconds",
    labelnames=("server", "tool"),
    buckets=(0.025, 0.05, 0.1, 0.25, 0.5, 1.0, 2.5, 5.0, 15.0, 30.0),
)
MCP_SSRF_BLOCKS = Counter(
    "workbench_mcp_ssrf_blocks_total",
    "Outbound MCP requests blocked by SSRF protection",
    labelnames=("reason",),
)
UPLOAD_BYTES_TOTAL = Counter(
    "workbench_upload_bytes_total",
    "Total bytes uploaded to room artifact storage",
    labelnames=("kind", "status"),
)
JOB_QUEUE_LAG_SECONDS = Gauge(
    "workbench_job_queue_lag_seconds",
    "Age in seconds of the oldest queued artifact processing job",
    labelnames=("job_type",),
)
JOB_DLQ_DEPTH = Gauge(
    "workbench_job_dlq_depth",
    "Number of dead-lettered artifact processing jobs",
    labelnames=("job_type",),
)
SANDBOX_CLAIM_LATENCY = Histogram(
    "workbench_sandbox_claim_duration_seconds",
    "Sandbox claim latency seconds",
    labelnames=("backend",),
    buckets=(0.05, 0.1, 0.25, 0.5, 1.0, 2.5, 5.0, 15.0, 30.0),
)
ACTIVE_SANDBOXES = Gauge(
    "workbench_active_sandboxes",
    "Currently active sandbox sessions",
    labelnames=("backend",),
)
SANDBOX_REAPER_EVICTIONS = Counter(
    "workbench_sandbox_reaper_evictions_total",
    "Sandboxes terminated by the reaper",
    labelnames=("reason",),
)


def scrub_sensitive_text(text: str) -> str:
    """Scrub presigned S3 query params, Bearer tokens, and session cookies from text."""
    out = _PRESIGNED_PARAM_RE.sub(rf"\1{REDACTED}", text)
    out = _BEARER_RE.sub(rf"\1{REDACTED}", out)
    out = _COOKIE_HEADER_RE.sub(rf"\1{REDACTED}", out)
    return out


def _scrub_value(value: Any) -> Any:
    if isinstance(value, str):
        return scrub_sensitive_text(value)
    if isinstance(value, dict):
        return {
            k: (REDACTED if str(k).lower() in _SENSITIVE_KEYS else _scrub_value(v))
            for k, v in value.items()
        }
    if isinstance(value, list):
        return [_scrub_value(item) for item in value]
    if isinstance(value, tuple):
        return tuple(_scrub_value(item) for item in value)
    return value


def _inject_request_id(
    _logger: Any, _method_name: str, event_dict: dict[str, Any]
) -> dict[str, Any]:
    req_id = REQUEST_ID_CTX.get()
    if req_id and "request_id" not in event_dict:
        event_dict["request_id"] = req_id
    return event_dict


def _redact_secrets(
    _logger: Any, _method_name: str, event_dict: dict[str, Any]
) -> dict[str, Any]:
    for key in list(event_dict.keys()):
        if key.lower() in _SENSITIVE_KEYS:
            event_dict[key] = REDACTED
        else:
            event_dict[key] = _scrub_value(event_dict[key])
    return event_dict


def configure_logging(log_level: str = "INFO", json_logs: bool = True) -> None:
    """Configure structured logging via structlog with secret & presigned URL redaction."""
    level = getattr(logging, log_level.upper(), logging.INFO)
    logging.basicConfig(
        format="%(message)s",
        stream=sys.stdout,
        level=level,
        force=True,
    )
    processors: list[Any] = [
        structlog.contextvars.merge_contextvars,
        _inject_request_id,
        structlog.stdlib.add_log_level,
        structlog.stdlib.add_logger_name,
        structlog.processors.TimeStamper(fmt="iso", utc=True),
        structlog.processors.StackInfoRenderer(),
        structlog.processors.format_exc_info,
        # Run redaction AFTER format_exc_info so exception tracebacks are also scrubbed.
        _redact_secrets,
    ]
    if json_logs:
        processors.append(structlog.processors.JSONRenderer())
    else:
        processors.append(structlog.dev.ConsoleRenderer())

    structlog.configure(
        processors=processors,
        wrapper_class=structlog.make_filtering_bound_logger(level),
        logger_factory=structlog.stdlib.LoggerFactory(),
        cache_logger_on_first_use=True,
    )
