"""Security middleware, same-origin guard, rate limiting, SSE caps, and header redaction."""

from __future__ import annotations

import ipaddress
import logging
import math
import re
import ssl
import threading
import time
import uuid
from collections import OrderedDict
from collections.abc import Callable, Iterable, Mapping, MutableMapping
from typing import Any
from urllib.parse import urlsplit

import structlog
from fastapi import Request
from fastapi.responses import JSONResponse
from starlette.types import ASGIApp, Message, Receive, Scope, Send

from workbench_gateway.config import GatewayConfig, SecurityConfig
from workbench_gateway.errors import (
    OriginRejectedError,
    PayloadTooLargeError,
    RateLimitExceededError,
)
from workbench_gateway.metrics import GatewayMetrics

logger = structlog.get_logger(__name__)

IPAddress = ipaddress.IPv4Address | ipaddress.IPv6Address
IPNetwork = ipaddress.IPv4Network | ipaddress.IPv6Network

SENSITIVE_HEADER_NAMES: frozenset[str] = frozenset(
    {
        "authorization",
        "x-mcp-authorization",
        "x-search-authorization",
        "proxy-authorization",
        "cookie",
        "set-cookie",
    }
)

_SENSITIVE_LOG_KEYS: frozenset[str] = frozenset(
    {
        "authorization",
        "x-mcp-authorization",
        "x_mcp_authorization",
        "x-search-authorization",
        "x_search_authorization",
        "proxy-authorization",
        "proxy_authorization",
        "cookie",
        "set-cookie",
        "api_key",
        "token",
        "bearer_token",
    }
)

_BEARER_TOKEN_RE = re.compile(r"(?i)\b(bearer|basic)\s+[A-Za-z0-9\-._~+/]+=*")

STRICT_SPA_CSP = (
    "default-src 'self'; "
    "script-src 'self' 'wasm-unsafe-eval'; "
    "worker-src 'self'; "
    "style-src 'self' 'unsafe-inline'; "
    "img-src 'self' data: blob:; "
    "font-src 'self' data:; "
    "connect-src 'self'; "
    "frame-src 'self'; "
    "object-src 'none'; "
    "base-uri 'none'; "
    "frame-ancestors 'none';"
)

PYODIDE_SANDBOX_PATH = "/pyodide-sandbox.html"


def build_pyodide_sandbox_csp(
    pyodide_asset_prefix: str = "/assets/pyodide/",
    *,
    request_origin: str | None = None,
) -> str:
    """Build restricted CSP for the null-origin Pyodide sandbox iframe helper.

    When ``request_origin`` is provided (e.g. ``https://workbench.corp.internal``),
    includes the exact origin-qualified ``{origin}{prefix}`` source so an opaque
    ``null``-origin ``<iframe sandbox="allow-scripts">`` can fetch self-hosted
    Pyodide WASM/wheel assets while remaining blocked from ``/gw/*`` and all
    other origins.
    """
    prefix = pyodide_asset_prefix.strip() or "/assets/pyodide/"
    if not prefix.startswith("/"):
        prefix = "/" + prefix
    if not prefix.endswith("/"):
        prefix = prefix + "/"

    asset_sources = prefix
    if request_origin:
        origin_clean = request_origin.rstrip("/")
        if origin_clean.startswith(("http://", "https://")) and " " not in origin_clean:
            asset_sources = f"{prefix} {origin_clean}{prefix}"

    return (
        f"default-src 'none'; "
        f"script-src {asset_sources} blob: 'wasm-unsafe-eval' 'unsafe-inline'; "
        f"worker-src blob: {asset_sources}; "
        f"connect-src {asset_sources}; "
        f"object-src 'none'; "
        f"base-uri 'none'; "
        f"frame-ancestors 'self';"
    )


def redact_headers(
    headers: Mapping[str, str] | Iterable[tuple[str, str]],
) -> dict[str, str]:
    """Return a copy of headers with all credential headers stripped."""
    items = headers.items() if isinstance(headers, Mapping) else headers
    return {k: v for k, v in items if k.lower() not in SENSITIVE_HEADER_NAMES}


def sanitize_error_detail(message: str, secrets: Iterable[str] = ()) -> str:
    """Scrub credential headers, Bearer tokens, and explicit secret values from error text."""
    cleaned = _BEARER_TOKEN_RE.sub(r"\1 [REDACTED]", message)
    for secret in secrets:
        raw = secret.strip()
        if not raw:
            continue
        cleaned = cleaned.replace(raw, "[REDACTED]")
        if raw.lower().startswith("bearer "):
            bare = raw[7:].strip()
            if bare:
                cleaned = cleaned.replace(bare, "[REDACTED]")
    return cleaned


def _scrub_log_value(value: Any) -> Any:
    if isinstance(value, str):
        return _BEARER_TOKEN_RE.sub(r"\1 [REDACTED]", value)
    if isinstance(value, dict):
        return {
            k: _scrub_log_value(v)
            for k, v in value.items()
            if str(k).lower() not in _SENSITIVE_LOG_KEYS
        }
    if isinstance(value, list):
        return [_scrub_log_value(item) for item in value]
    return value


def redact_sensitive_event(
    _logger: Any,
    _method_name: str,
    event_dict: MutableMapping[str, Any],
) -> MutableMapping[str, Any]:
    """Structlog processor stripping sensitive headers/tokens from all log records."""
    sanitized: dict[str, Any] = {}
    for key, val in event_dict.items():
        if key.lower() in _SENSITIVE_LOG_KEYS:
            continue
        sanitized[key] = _scrub_log_value(val)
    return sanitized


def configure_logging(log_level: str = "INFO", json_logs: bool = True) -> None:
    """Configure structlog with mandatory sensitive-header/token redaction."""
    level_num = getattr(logging, log_level.upper(), logging.INFO)
    logging.basicConfig(level=level_num, format="%(message)s")
    renderer: Any = (
        structlog.processors.JSONRenderer()
        if json_logs
        else structlog.dev.ConsoleRenderer()
    )
    structlog.configure(
        processors=[
            structlog.processors.TimeStamper(fmt="iso", utc=True),
            structlog.processors.add_log_level,
            redact_sensitive_event,
            structlog.processors.StackInfoRenderer(),
            structlog.processors.format_exc_info,
            renderer,
        ],
        wrapper_class=structlog.make_filtering_bound_logger(level_num),
        cache_logger_on_first_use=False,
    )


def build_ssl_context(ca_bundle_path: str = "") -> ssl.SSLContext | bool:
    """Return an SSLContext using a custom corporate CA bundle, or True for system defaults."""
    ca_path = ca_bundle_path.strip()
    if ca_path:
        return ssl.create_default_context(cafile=ca_path)
    return True


def validate_client_id(raw: str | None) -> str | None:
    """Validate X-Workbench-Client-Id as a canonical UUID string (correlation only)."""
    if raw is None:
        return None
    cleaned = raw.strip()
    if not cleaned or len(cleaned) > 64:
        return None
    if any(ord(ch) < 32 or ord(ch) == 127 or ch.isspace() for ch in cleaned):
        return None
    try:
        parsed = uuid.UUID(cleaned)
    except ValueError:
        return None
    canonical = str(parsed)
    if cleaned.lower() != canonical:
        return None
    return canonical


def sanitize_request_id(raw: str | None) -> str:
    if not raw:
        return uuid.uuid4().hex
    cleaned = raw.replace("\r", "").replace("\n", "").strip()
    if not cleaned:
        return uuid.uuid4().hex
    return cleaned[:128]


def _parse_ip(raw: str) -> IPAddress | None:
    candidate = raw.strip().strip("[]")
    if "%" in candidate:
        candidate = candidate.split("%", 1)[0]
    try:
        addr = ipaddress.ip_address(candidate)
    except ValueError:
        return None
    if isinstance(addr, ipaddress.IPv6Address) and addr.ipv4_mapped is not None:
        return addr.ipv4_mapped
    return addr


def _parse_networks(cidrs: Iterable[str]) -> list[IPNetwork]:
    nets: list[IPNetwork] = []
    for raw in cidrs:
        stripped = raw.strip()
        if not stripped:
            continue
        nets.append(ipaddress.ip_network(stripped, strict=False))
    return nets


def _ip_in_networks(addr: IPAddress | None, networks: list[IPNetwork]) -> bool:
    if addr is None:
        return False
    return any(addr.version == net.version and addr in net for net in networks)


def _get_header(raw_headers: list[tuple[bytes, bytes]], name: str) -> str | None:
    target = name.lower().encode("latin-1")
    for k, v in raw_headers:
        if k.lower() == target:
            return v.decode("latin-1")
    return None


def extract_client_ip(
    headers: Mapping[str, str] | list[tuple[bytes, bytes]],
    peer_host: str | None,
    config: SecurityConfig,
    *,
    trusted_networks: list[IPNetwork] | None = None,
) -> str:
    """Extract trusted client IP, honoring X-Forwarded-For only from trusted proxies."""
    peer = (peer_host or "unknown").strip() or "unknown"
    if not config.trust_x_forwarded_for:
        return peer

    nets = (
        trusted_networks
        if trusted_networks is not None
        else _parse_networks(config.trusted_proxies)
    )
    peer_ip = _parse_ip(peer)
    if not _ip_in_networks(peer_ip, nets):
        return peer

    xff = (
        _get_header(headers, "x-forwarded-for")
        if isinstance(headers, list)
        else headers.get("x-forwarded-for")
    )
    if not xff:
        return peer

    hops = [part.strip() for part in xff.split(",") if part.strip()]
    parsed_hops: list[tuple[str, IPAddress]] = []
    for hop in hops:
        addr = _parse_ip(hop)
        if addr is not None:
            parsed_hops.append((str(addr), addr))

    if not parsed_hops:
        return peer

    # Walk right-to-left (proxy-appended order) to find the first untrusted client IP.
    for ip_str, addr in reversed(parsed_hops):
        if not _ip_in_networks(addr, nets):
            return ip_str
    return parsed_hops[0][0]


def normalize_origin(raw_origin: str) -> str | None:
    """Normalize an HTTP(S) origin to 'scheme://host[:non-default-port]' or return None."""
    cleaned = raw_origin.strip()
    if not cleaned or cleaned.lower() in {"null", "*"}:
        return None
    if any(ord(ch) < 32 or ord(ch) == 127 or ch.isspace() for ch in cleaned):
        return None
    parsed = urlsplit(cleaned)
    scheme = (parsed.scheme or "").lower()
    if scheme not in ("http", "https"):
        return None
    if parsed.username is not None or parsed.password is not None:
        return None
    if parsed.path not in ("", "/") or parsed.query or parsed.fragment:
        return None
    hostname = (parsed.hostname or "").lower().rstrip(".")
    if not hostname:
        return None
    try:
        port = parsed.port
    except ValueError:
        return None
    default_port = 443 if scheme == "https" else 80
    host_part = f"[{hostname}]" if ":" in hostname else hostname
    if port is None or port == default_port:
        return f"{scheme}://{host_part}"
    return f"{scheme}://{host_part}:{port}"


def _build_effective_origin(
    *,
    scheme: str,
    host_header: str | None,
    forwarded_proto: str | None,
    forwarded_host: str | None,
    trust_proxy_headers: bool,
) -> str | None:
    eff_scheme = (scheme or "http").lower()
    eff_host = (host_header or "").strip()
    if trust_proxy_headers:
        if forwarded_proto:
            proto = forwarded_proto.split(",", 1)[0].strip().lower()
            if proto in ("http", "https"):
                eff_scheme = proto
        if forwarded_host:
            fhost = forwarded_host.split(",", 1)[0].strip()
            if fhost:
                eff_host = fhost
    if not eff_host:
        return None
    return normalize_origin(f"{eff_scheme}://{eff_host}")


def validate_same_origin(
    *,
    method: str,
    origin_header: str | None,
    sec_fetch_site_header: str | None,
    scheme: str,
    host_header: str | None,
    forwarded_proto: str | None,
    forwarded_host: str | None,
    peer_host: str | None,
    config: SecurityConfig,
    trusted_networks: list[IPNetwork] | None = None,
) -> str | None:
    """Enforce strict same-origin Origin / Sec-Fetch-Site validation on /gw/*.

    - Explicitly rejects Origin: null (opaque sandboxed iframes such as Pyodide).
    - Rejects cross-origin Origin headers and cross-site / same-site Sec-Fetch-Site.
    - Never honors wildcard '*' in allowed_origins.
    Returns matched explicit cross-origin from config.allowed_origins if applicable, else None.
    """
    nets = (
        trusted_networks
        if trusted_networks is not None
        else _parse_networks(config.trusted_proxies)
    )
    trust_proxy_headers = config.trust_x_forwarded_for and _ip_in_networks(
        _parse_ip(peer_host or ""), nets
    )
    effective_origin = _build_effective_origin(
        scheme=scheme,
        host_header=host_header,
        forwarded_proto=forwarded_proto,
        forwarded_host=forwarded_host,
        trust_proxy_headers=trust_proxy_headers,
    )

    allowed_origins: set[str] = set()
    for entry in config.allowed_origins:
        norm = normalize_origin(entry)
        if norm is not None:
            allowed_origins.add(norm)

    matched_explicit_allowed: str | None = None

    if origin_header is not None:
        raw_origin = origin_header.strip()
        if not raw_origin or raw_origin.lower() == "null":
            raise OriginRejectedError(
                "Requests from 'Origin: null' are forbidden on gateway endpoints.",
                reason="origin_null",
            )
        normalized = normalize_origin(raw_origin)
        if normalized is None:
            raise OriginRejectedError(
                "Malformed Origin header on gateway request.",
                reason="invalid_origin",
            )
        if effective_origin is not None and normalized == effective_origin:
            pass
        elif normalized in allowed_origins:
            matched_explicit_allowed = normalized
        else:
            raise OriginRejectedError(
                "Cross-origin requests are forbidden on gateway endpoints.",
                reason="cross_origin",
            )

    if sec_fetch_site_header is not None:
        sfs = sec_fetch_site_header.strip().lower()
        allowed_sfs = (
            sfs == "same-origin"
            or (sfs == "none" and method.upper() in ("GET", "HEAD"))
            or (sfs in ("cross-site", "same-site") and matched_explicit_allowed is not None)
        )
        if not allowed_sfs:
            raise OriginRejectedError(
                f"Blocked request with Sec-Fetch-Site: {sfs!r}.",
                reason=f"sec_fetch_site_{sfs or 'empty'}",
            )

    return matched_explicit_allowed


class _BucketState:
    __slots__ = ("tokens", "last_refill")

    def __init__(self, tokens: float, last_refill: float) -> None:
        self.tokens = tokens
        self.last_refill = last_refill


class TokenBucketRateLimiter:
    """Bounded in-memory per-pod token-bucket rate limiter keyed by IP and client_id."""

    def __init__(
        self,
        *,
        rpm_per_ip: int,
        rpm_per_client: int,
        max_keys: int = 50_000,
        clock: Callable[[], float] | None = None,
        metrics: GatewayMetrics | None = None,
    ) -> None:
        self._rpm_per_ip = max(0, rpm_per_ip)
        self._rpm_per_client = max(0, rpm_per_client)
        self._max_keys = max(1, max_keys)
        self._clock = clock or time.monotonic
        self._metrics = metrics
        self._lock = threading.Lock()
        self._ip_buckets: OrderedDict[str, _BucketState] = OrderedDict()
        self._client_buckets: OrderedDict[str, _BucketState] = OrderedDict()

    def _peek_and_refill_locked(
        self,
        buckets: OrderedDict[str, _BucketState],
        key: str,
        rpm: int,
        now: float,
    ) -> tuple[_BucketState | None, bool, int]:
        if rpm <= 0:
            return None, True, 0
        capacity = float(rpm)
        refill_per_sec = capacity / 60.0
        state = buckets.get(key)
        if state is None:
            state = _BucketState(tokens=capacity, last_refill=now)
            buckets[key] = state
            while len(buckets) > self._max_keys:
                buckets.popitem(last=False)
        else:
            elapsed = max(0.0, now - state.last_refill)
            state.tokens = min(capacity, state.tokens + elapsed * refill_per_sec)
            state.last_refill = now
            buckets.move_to_end(key)

        if state.tokens >= 1.0:
            return state, True, 0

        needed = 1.0 - state.tokens
        retry_after = max(1, math.ceil(needed / refill_per_sec))
        return state, False, retry_after

    def check_and_consume(self, client_ip: str, client_id: str | None = None) -> None:
        """Consume 1 token for IP (and client_id if present) or raise RateLimitExceededError."""
        now = self._clock()
        with self._lock:
            ip_state, ok_ip, retry_ip = self._peek_and_refill_locked(
                self._ip_buckets, client_ip, self._rpm_per_ip, now
            )
            if not ok_ip:
                if self._metrics is not None:
                    self._metrics.record_rate_limit_drop("ip")
                raise RateLimitExceededError(
                    "Rate limit exceeded for client IP.",
                    scope="ip",
                    retry_after=retry_ip,
                )

            client_state: _BucketState | None = None
            if client_id is not None and self._rpm_per_client > 0:
                client_state, ok_client, retry_client = self._peek_and_refill_locked(
                    self._client_buckets, client_id, self._rpm_per_client, now
                )
                if not ok_client:
                    if self._metrics is not None:
                        self._metrics.record_rate_limit_drop("client_id")
                    raise RateLimitExceededError(
                        "Rate limit exceeded for Workbench client session.",
                        scope="client_id",
                        retry_after=retry_client,
                    )

            if ip_state is not None:
                ip_state.tokens -= 1.0
            if client_state is not None:
                client_state.tokens -= 1.0


class SSELease:
    """Idempotent lease representing an active SSE stream slot."""

    def __init__(self, release_fn: Callable[[], None]) -> None:
        self._release_fn = release_fn
        self._released = False

    def release(self) -> None:
        if not self._released:
            self._released = True
            self._release_fn()


class SSEStreamLimiter:
    """Tracks and bounds concurrent open SSE streams per IP and per client_id."""

    def __init__(
        self,
        *,
        max_per_ip: int = 16,
        max_per_client: int = 4,
        metrics: GatewayMetrics | None = None,
    ) -> None:
        self._max_per_ip = max(1, max_per_ip)
        self._max_per_client = max(1, max_per_client)
        self._metrics = metrics
        self._lock = threading.Lock()
        self._by_ip: dict[str, int] = {}
        self._by_client: dict[str, int] = {}

    def acquire(
        self,
        *,
        client_ip: str,
        client_id: str | None,
        stream_type: str,
    ) -> SSELease:
        with self._lock:
            ip_count = self._by_ip.get(client_ip, 0)
            if ip_count >= self._max_per_ip:
                if self._metrics is not None:
                    self._metrics.record_rate_limit_drop("sse_ip")
                raise RateLimitExceededError(
                    f"Too many concurrent SSE streams for client IP (limit={self._max_per_ip}).",
                    scope="sse_ip",
                    retry_after=5,
                )
            if client_id is not None:
                client_count = self._by_client.get(client_id, 0)
                if client_count >= self._max_per_client:
                    if self._metrics is not None:
                        self._metrics.record_rate_limit_drop("sse_client")
                    raise RateLimitExceededError(
                        f"Too many concurrent SSE streams for client session "
                        f"(limit={self._max_per_client}).",
                        scope="sse_client",
                        retry_after=5,
                    )
                self._by_client[client_id] = client_count + 1
            self._by_ip[client_ip] = ip_count + 1
            if self._metrics is not None:
                self._metrics.active_sse_streams.labels(stream_type=stream_type).inc()

        def _release() -> None:
            with self._lock:
                remaining_ip = self._by_ip.get(client_ip, 0) - 1
                if remaining_ip <= 0:
                    self._by_ip.pop(client_ip, None)
                else:
                    self._by_ip[client_ip] = remaining_ip
                if client_id is not None:
                    remaining_client = self._by_client.get(client_id, 0) - 1
                    if remaining_client <= 0:
                        self._by_client.pop(client_id, None)
                    else:
                        self._by_client[client_id] = remaining_client
                if self._metrics is not None:
                    self._metrics.active_sse_streams.labels(stream_type=stream_type).dec()

        return SSELease(_release)

    def active_count_for_ip(self, client_ip: str) -> int:
        with self._lock:
            return self._by_ip.get(client_ip, 0)

    def active_count_for_client(self, client_id: str) -> int:
        with self._lock:
            return self._by_client.get(client_id, 0)


async def read_body_limited(request: Request, max_bytes: int) -> bytes:
    """Stream request body and enforce an exact byte limit before parsing."""
    cl_raw = request.headers.get("content-length")
    if cl_raw is not None:
        try:
            declared = int(cl_raw)
        except ValueError:
            declared = -1
        if declared > max_bytes:
            raise PayloadTooLargeError(
                f"Request body exceeds limit of {max_bytes} bytes.",
                max_bytes=max_bytes,
            )

    chunks: list[bytes] = []
    total = 0
    async for chunk in request.stream():
        total += len(chunk)
        if total > max_bytes:
            raise PayloadTooLargeError(
                f"Request body exceeds limit of {max_bytes} bytes.",
                max_bytes=max_bytes,
            )
        chunks.append(chunk)
    return b"".join(chunks)


def classify_route_group(path: str) -> str:
    """Map an HTTP request path to a bounded low-cardinality Prometheus route_group label."""
    if path.startswith("/gw/llm/"):
        return "llm"
    if path.startswith("/gw/search/"):
        return "search"
    if path.startswith("/gw/mcp/catalog/"):
        return "mcp_catalog"
    if path == "/gw/mcp/proxy":
        return "mcp_proxy"
    if path == "/gw/catalog" or path.startswith("/gw/catalog/"):
        return "catalog"
    if path.startswith("/gw"):
        return "gw_other"
    if path.startswith("/health/"):
        return "health"
    if path == "/metrics":
        return "metrics"
    return "static"


class GatewayGuardMiddleware:
    """Pure ASGI middleware enforcing same-origin validation and rate limits on /gw/*."""

    def __init__(
        self,
        app: ASGIApp,
        *,
        config: GatewayConfig,
        rate_limiter: TokenBucketRateLimiter,
        metrics: GatewayMetrics,
    ) -> None:
        self._app = app
        self._config = config
        self._rate_limiter = rate_limiter
        self._metrics = metrics
        self._trusted_networks = _parse_networks(config.security.trusted_proxies)

    async def __call__(self, scope: Scope, receive: Receive, send: Send) -> None:
        if scope["type"] != "http":
            await self._app(scope, receive, send)
            return

        path = str(scope.get("path", ""))
        if not (path == "/gw" or path.startswith("/gw/")):
            await self._app(scope, receive, send)
            return

        raw_headers = list(scope.get("headers", []))
        client_tuple = scope.get("client")
        peer_host = str(client_tuple[0]) if client_tuple else "unknown"
        client_ip = extract_client_ip(
            raw_headers,
            peer_host,
            self._config.security,
            trusted_networks=self._trusted_networks,
        )
        client_id = validate_client_id(_get_header(raw_headers, "x-workbench-client-id"))
        state = scope.setdefault("state", {})
        state["client_ip"] = client_ip
        state["client_id"] = client_id

        method = str(scope.get("method", "GET")).upper()
        try:
            validate_same_origin(
                method=method,
                origin_header=_get_header(raw_headers, "origin"),
                sec_fetch_site_header=_get_header(raw_headers, "sec-fetch-site"),
                scheme=str(scope.get("scheme", "http")),
                host_header=_get_header(raw_headers, "host"),
                forwarded_proto=_get_header(raw_headers, "x-forwarded-proto"),
                forwarded_host=_get_header(raw_headers, "x-forwarded-host"),
                peer_host=peer_host,
                config=self._config.security,
                trusted_networks=self._trusted_networks,
            )
            if client_id is not None:
                self._metrics.record_client_activity(client_id)
            self._rate_limiter.check_and_consume(client_ip, client_id)
        except OriginRejectedError as exc:
            logger.warning(
                "gateway_origin_rejected",
                path=path,
                method=method,
                reason=exc.reason,
                client_ip=client_ip,
            )
            resp = JSONResponse(
                status_code=exc.status_code,
                content={"detail": exc.detail, "code": exc.code},
            )
            await resp(scope, receive, send)
            return
        except RateLimitExceededError as exc:
            logger.warning(
                "gateway_rate_limited",
                path=path,
                method=method,
                scope=exc.scope,
                client_ip=client_ip,
            )
            resp = JSONResponse(
                status_code=exc.status_code,
                content={"detail": exc.detail, "code": exc.code},
                headers=exc.headers,
            )
            await resp(scope, receive, send)
            return

        await self._app(scope, receive, send)


class GatewaySecurityHeadersMiddleware:
    """Pure ASGI middleware emitting strict CSP, security/cache headers, and request metrics."""

    def __init__(
        self,
        app: ASGIApp,
        *,
        config: GatewayConfig,
        metrics: GatewayMetrics,
    ) -> None:
        self._app = app
        self._config = config
        self._metrics = metrics
        self._pyodide_prefix = (
            config.security.pyodide_asset_prefix.strip() or "/assets/pyodide/"
        )
        if not self._pyodide_prefix.startswith("/"):
            self._pyodide_prefix = "/" + self._pyodide_prefix
        if not self._pyodide_prefix.endswith("/"):
            self._pyodide_prefix = self._pyodide_prefix + "/"
        self._spa_csp = STRICT_SPA_CSP.encode("latin-1")

    async def __call__(self, scope: Scope, receive: Receive, send: Send) -> None:
        if scope["type"] != "http":
            await self._app(scope, receive, send)
            return

        raw_headers = list(scope.get("headers", []))
        request_id = sanitize_request_id(_get_header(raw_headers, "x-request-id"))
        path = str(scope.get("path", ""))
        method = str(scope.get("method", "GET")).upper()
        scope.setdefault("state", {})["request_id"] = request_id

        is_gateway_or_ops = (
            path == "/gw"
            or path.startswith("/gw/")
            or path.startswith("/health/")
            or path == "/metrics"
        )
        is_pyodide_sandbox = path == PYODIDE_SANDBOX_PATH
        is_pyodide_static_asset = (
            not is_gateway_or_ops
            and path.startswith(self._pyodide_prefix)
            and method in ("GET", "HEAD", "OPTIONS")
        )
        is_immutable_asset = path.startswith("/assets/")
        pyodide_csp_bytes: bytes | None = None
        if is_pyodide_sandbox:
            client_info = scope.get("client")
            peer_host = client_info[0] if client_info else None
            trust_proxy = bool(
                self._config.security.trust_x_forwarded_for
                and _ip_in_networks(
                    _parse_ip(peer_host or ""),
                    _parse_networks(self._config.security.trusted_proxies),
                )
            )
            expected_origin = _build_effective_origin(
                scheme=str(scope.get("scheme", "http")),
                host_header=_get_header(raw_headers, "host"),
                forwarded_proto=_get_header(raw_headers, "x-forwarded-proto"),
                forwarded_host=_get_header(raw_headers, "x-forwarded-host"),
                trust_proxy_headers=trust_proxy,
            )
            pyodide_csp_bytes = build_pyodide_sandbox_csp(
                self._pyodide_prefix,
                request_origin=expected_origin,
            ).encode("latin-1")
        start = time.perf_counter()
        status_code_holder = [500]

        async def send_with_headers(message: Message) -> None:
            if message["type"] == "http.response.start":
                status_code = int(message.get("status", 200))
                status_code_holder[0] = status_code

                out_headers = [
                    (k, v)
                    for k, v in message.get("headers", [])
                    if not (
                        k.lower() == b"access-control-allow-origin"
                        and v.strip() in (b"*", b"null")
                    )
                ]
                existing = {k.lower() for k, _ in out_headers}

                def _set(name: bytes, value: bytes, *, overwrite: bool = False) -> None:
                    lower = name.lower()
                    if overwrite and lower in existing:
                        out_headers[:] = [(k, v) for k, v in out_headers if k.lower() != lower]
                        existing.discard(lower)
                    if lower not in existing:
                        out_headers.append((name, value))
                        existing.add(lower)

                _set(b"x-request-id", request_id.encode("latin-1"), overwrite=True)
                _set(b"x-content-type-options", b"nosniff", overwrite=True)
                _set(b"referrer-policy", b"no-referrer", overwrite=True)

                if is_pyodide_sandbox:
                    _set(b"x-frame-options", b"SAMEORIGIN", overwrite=True)
                    assert pyodide_csp_bytes is not None
                    _set(b"content-security-policy", pyodide_csp_bytes, overwrite=True)
                    _set(b"cache-control", b"no-cache", overwrite=True)
                else:
                    _set(b"x-frame-options", b"DENY", overwrite=True)
                    _set(b"content-security-policy", self._spa_csp, overwrite=True)
                    if is_gateway_or_ops:
                        _set(b"cache-control", b"no-store", overwrite=True)
                    elif (is_immutable_asset or is_pyodide_static_asset) and 200 <= status_code < 300:
                        _set(
                            b"cache-control",
                            b"public, max-age=31536000, immutable",
                            overwrite=True,
                        )
                        # Read-only immutable Pyodide WASM/wheel files are fetched from the
                        # opaque null-origin sandboxed iframe (which sends Origin: null).
                        # Never emit ACAO on /gw/*, /health/*, /metrics, or SPA HTML routes.
                        if is_pyodide_static_asset:
                            _set(b"access-control-allow-origin", b"*", overwrite=True)
                            _set(b"cross-origin-resource-policy", b"cross-origin", overwrite=True)
                            if method == "OPTIONS":
                                _set(
                                    b"access-control-allow-methods",
                                    b"GET, HEAD, OPTIONS",
                                    overwrite=True,
                                )
                                _set(b"access-control-max-age", b"86400", overwrite=True)

                message = {**message, "headers": out_headers}
            await send(message)

        try:
            await self._app(scope, receive, send_with_headers)
        finally:
            self._metrics.record_request(
                route_group=classify_route_group(path),
                method=method,
                status_code=status_code_holder[0],
                duration_seconds=time.perf_counter() - start,
            )
