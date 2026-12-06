"""Prometheus metrics and bounded sliding-window unique client_id tracking."""

from __future__ import annotations

import hashlib
import threading
import time
from collections import OrderedDict
from collections.abc import Callable

from prometheus_client import CollectorRegistry, Counter, Gauge, Histogram

_WINDOW_15M_SECONDS = 15 * 60
_WINDOW_24H_SECONDS = 24 * 60 * 60


class ActiveClientTracker:
    """Bounded in-memory sliding-window unique client_id tracker.

    Stores SHA-256 hashes of client_id internally with strict LRU capacity bounds
    and exposes ONLY unlabeled aggregate gauges (never puts client_id in labels).
    """

    def __init__(
        self,
        *,
        max_entries: int = 50_000,
        clock: Callable[[], float] | None = None,
    ) -> None:
        self._max_entries = max(1, max_entries)
        self._clock = clock or time.monotonic
        self._lock = threading.Lock()
        self._seen: OrderedDict[str, float] = OrderedDict()

    @staticmethod
    def _hash_id(client_id: str) -> str:
        return hashlib.sha256(client_id.encode("utf-8")).hexdigest()[:32]

    def _evict_expired_locked(self, now: float) -> None:
        cutoff_24h = now - _WINDOW_24H_SECONDS
        while self._seen:
            _, oldest_ts = next(iter(self._seen.items()))
            if oldest_ts < cutoff_24h:
                self._seen.popitem(last=False)
            else:
                break

    def record(self, client_id: str) -> tuple[int, int]:
        """Record a validated client_id activity and return (count_15m, count_24h)."""
        key = self._hash_id(client_id)
        now = self._clock()
        with self._lock:
            self._evict_expired_locked(now)
            self._seen[key] = now
            self._seen.move_to_end(key)
            while len(self._seen) > self._max_entries:
                self._seen.popitem(last=False)
            return self._counts_locked(now)

    def _counts_locked(self, now: float) -> tuple[int, int]:
        cutoff_15m = now - _WINDOW_15M_SECONDS
        count_24h = len(self._seen)
        # OrderedDict is sorted oldest -> newest; count entries >= cutoff_15m.
        count_15m = 0
        for ts in reversed(self._seen.values()):
            if ts >= cutoff_15m:
                count_15m += 1
            else:
                break
        return count_15m, count_24h

    def counts(self) -> tuple[int, int]:
        """Evict expired entries and return current (count_15m, count_24h)."""
        now = self._clock()
        with self._lock:
            self._evict_expired_locked(now)
            return self._counts_locked(now)

    def __len__(self) -> int:
        with self._lock:
            return len(self._seen)


class GatewayMetrics:
    """Prometheus metric collectors for workbench-gateway with strict low-cardinality labels."""

    def __init__(
        self,
        *,
        registry: CollectorRegistry | None = None,
        max_tracked_clients: int = 50_000,
        clock: Callable[[], float] | None = None,
    ) -> None:
        self.registry = registry if registry is not None else CollectorRegistry()
        self.client_tracker = ActiveClientTracker(
            max_entries=max_tracked_clients,
            clock=clock,
        )

        self.requests_total = Counter(
            "workbench_gateway_requests_total",
            "Total HTTP requests handled by workbench-gateway.",
            labelnames=("route_group", "method", "status_class"),
            registry=self.registry,
        )
        self.request_duration_seconds = Histogram(
            "workbench_gateway_request_duration_seconds",
            "HTTP request latency in seconds for workbench-gateway.",
            labelnames=("route_group", "method"),
            buckets=(0.005, 0.01, 0.025, 0.05, 0.1, 0.25, 0.5, 1.0, 2.5, 5.0, 15.0, 60.0, 240.0),
            registry=self.registry,
        )
        self.upstream_errors_total = Counter(
            "workbench_gateway_upstream_errors_total",
            "Total upstream proxy errors by service and error category.",
            labelnames=("upstream", "error_type"),
            registry=self.registry,
        )
        self.ssrf_blocks_total = Counter(
            "workbench_gateway_ssrf_blocks_total",
            "Total outbound MCP requests blocked by SSRF protection, grouped by reason.",
            labelnames=("reason",),
            registry=self.registry,
        )
        self.rate_limit_drops_total = Counter(
            "workbench_gateway_rate_limit_drops_total",
            "Total requests or SSE streams rejected by rate limiting.",
            labelnames=("scope",),
            registry=self.registry,
        )
        self.active_sse_streams = Gauge(
            "workbench_gateway_active_sse_streams",
            "Currently open Server-Sent Event streams.",
            labelnames=("stream_type",),
            registry=self.registry,
        )
        # Unlabeled gauges — NEVER attach client_id or tokens as labels!
        self.active_clients_15m = Gauge(
            "workbench_active_clients_15m",
            "Unique active Workbench clients observed in the last 15 minutes.",
            registry=self.registry,
        )
        self.active_clients_24h = Gauge(
            "workbench_active_clients_24h",
            "Unique active Workbench clients observed in the last 24 hours.",
            registry=self.registry,
        )

    def record_request(
        self,
        *,
        route_group: str,
        method: str,
        status_code: int,
        duration_seconds: float,
    ) -> None:
        status_class = f"{status_code // 100}xx" if 100 <= status_code < 600 else "other"
        safe_method = method.upper() if method.upper() in {"GET", "POST", "PUT", "PATCH", "DELETE", "HEAD", "OPTIONS"} else "OTHER"
        self.requests_total.labels(
            route_group=route_group,
            method=safe_method,
            status_class=status_class,
        ).inc()
        self.request_duration_seconds.labels(
            route_group=route_group,
            method=safe_method,
        ).observe(max(0.0, duration_seconds))

    def record_upstream_error(self, upstream: str, error_type: str) -> None:
        self.upstream_errors_total.labels(upstream=upstream, error_type=error_type).inc()

    def record_ssrf_block(self, reason: str) -> None:
        self.ssrf_blocks_total.labels(reason=reason).inc()

    def record_rate_limit_drop(self, scope: str) -> None:
        self.rate_limit_drops_total.labels(scope=scope).inc()

    def record_client_activity(self, client_id: str) -> None:
        count_15m, count_24h = self.client_tracker.record(client_id)
        self.active_clients_15m.set(count_15m)
        self.active_clients_24h.set(count_24h)

    def refresh_active_clients(self) -> tuple[int, int]:
        count_15m, count_24h = self.client_tracker.counts()
        self.active_clients_15m.set(count_15m)
        self.active_clients_24h.set(count_24h)
        return count_15m, count_24h
