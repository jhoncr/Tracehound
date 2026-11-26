from __future__ import annotations

import logging
import sys
from contextvars import ContextVar
from typing import Any

import structlog
from prometheus_client import Counter, Gauge, Histogram

REQUEST_ID_CTX: ContextVar[str] = ContextVar("tracehound_request_id", default="")

_SENSITIVE_KEYS = {
    "api_key",
    "authorization",
    "password",
    "secret",
    "token",
    "bot_token",
    "api_token",
    "postgres_dsn",
    "dsn",
}

# --- Prometheus Metrics (TRD Section 9) ---

SEARCH_REQUESTS = Counter(
    "tracehound_search_requests_total",
    "Total hybrid search requests",
    labelnames=("interface", "status"),
)
SEARCH_LATENCY = Histogram(
    "tracehound_search_latency_seconds",
    "End-to-end hybrid search latency seconds",
    buckets=(0.01, 0.025, 0.05, 0.1, 0.2, 0.35, 0.5, 1.0, 2.5, 5.0, 10.0),
)
ANSWER_REQUESTS = Counter(
    "tracehound_answer_requests_total",
    "Total grounded RAG answer requests",
    labelnames=("interface", "stream", "status"),
)
LLM_TTFT = Histogram(
    "tracehound_llm_ttft_seconds",
    "Time to first token from the LLM endpoint",
    buckets=(0.05, 0.1, 0.25, 0.5, 1.0, 2.0, 5.0, 10.0, 30.0),
)
MODEL_REQUEST_DURATION = Histogram(
    "tracehound_model_request_duration_seconds",
    "Remote model endpoint request latency seconds",
    labelnames=("role", "operation", "status"),
    buckets=(0.01, 0.025, 0.05, 0.1, 0.25, 0.5, 1.0, 2.5, 5.0, 15.0, 30.0, 60.0),
)
MODEL_RETRIES = Counter(
    "tracehound_model_retries_total",
    "Retry attempts against remote model endpoints",
    labelnames=("role",),
)
QDRANT_QUERY_DURATION = Histogram(
    "tracehound_qdrant_query_duration_seconds",
    "Qdrant operation latency seconds",
    labelnames=("operation",),
    buckets=(0.005, 0.01, 0.025, 0.05, 0.1, 0.25, 0.5, 1.0, 2.5, 5.0),
)
SYNC_DOCS = Counter(
    "tracehound_sync_docs_total",
    "Ingestion pipeline document outcomes",
    labelnames=("source", "outcome"),
)
SYNC_DLQ_DEPTH = Gauge(
    "tracehound_sync_dlq_depth",
    "Current dead-letter queue depth per source",
    labelnames=("source",),
)
SYNC_LAG_SECONDS = Gauge(
    "tracehound_sync_lag_seconds",
    "Seconds since last successful sync per source",
    labelnames=("source",),
)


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
            event_dict[key] = "***REDACTED***"
    return event_dict


def configure_logging(log_level: str = "INFO", json_logs: bool = True) -> None:
    """Configure structured logging via structlog and standard library logging."""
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
        _redact_secrets,
        structlog.stdlib.add_log_level,
        structlog.stdlib.add_logger_name,
        structlog.processors.TimeStamper(fmt="iso", utc=True),
        structlog.processors.StackInfoRenderer(),
        structlog.processors.format_exc_info,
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
