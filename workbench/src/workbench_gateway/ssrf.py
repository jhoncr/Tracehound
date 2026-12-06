"""DNS-pinned SSRF protection for custom MCP proxy requests (/gw/mcp/proxy)."""

from __future__ import annotations

import asyncio
import inspect
import ipaddress
import socket
import ssl
from collections.abc import AsyncIterable, AsyncIterator, Awaitable, Callable, Iterable
from dataclasses import dataclass
from typing import Any
from urllib.parse import urlsplit

import httpcore
import httpx
import structlog

from workbench_gateway.config import MCPConfig
from workbench_gateway.errors import SSRFBlockedError
from workbench_gateway.metrics import GatewayMetrics

logger = structlog.get_logger(__name__)

IPAddress = ipaddress.IPv4Address | ipaddress.IPv6Address
IPNetwork = ipaddress.IPv4Network | ipaddress.IPv6Network
DNSResolverFn = Callable[[str, int], list[str] | Awaitable[list[str]]]

_CGNAT_NETWORK = ipaddress.ip_network("100.64.0.0/10")
_REDIRECT_STATUS_CODES = frozenset({301, 302, 303, 307, 308})


@dataclass(frozen=True, slots=True)
class ValidatedMCPTarget:
    """Validated MCP endpoint target after URL policy enforcement."""

    url: str
    scheme: str
    hostname: str
    port: int
    path: str


def _block(
    reason: str,
    message: str,
    *,
    metrics: GatewayMetrics | None = None,
    details: dict[str, Any] | None = None,
) -> SSRFBlockedError:
    if metrics is not None:
        metrics.record_ssrf_block(reason)
    logger.warning("mcp_ssrf_blocked", reason=reason, detail=message)
    return SSRFBlockedError(
        message,
        reason=reason,
        code="SSRF_BLOCKED",
        details=details,
    )


def _is_ip_literal(hostname: str) -> bool:
    """Return True if hostname is an IPv4, IPv6, or obfuscated numeric IP literal."""
    candidate = hostname.strip().strip("[]").rstrip(".")
    if not candidate:
        return False
    if "%" in candidate:
        candidate = candidate.split("%", 1)[0]
    try:
        ipaddress.ip_address(candidate)
        return True
    except ValueError:
        pass
    # Catch decimal (2130706433), hex (0x7f000001), octal (0177.0.0.1), or short (127.1) forms.
    try:
        socket.inet_aton(candidate)
        return True
    except OSError:
        return False


def domain_matches_pattern(hostname: str, pattern: str) -> bool:
    """Match hostname against an exact domain or strict wildcard pattern (*.corp.internal)."""
    host = hostname.strip().lower().rstrip(".")
    pat = pattern.strip().lower().rstrip(".")
    if not host or not pat:
        return False
    if pat.startswith("*."):
        suffix = pat[2:]
        if not suffix:
            return False
        # Strict subdomain match: a.corp.internal matches *.corp.internal,
        # while corp.internal and evilcorp.internal do NOT.
        return host.endswith(f".{suffix}") and len(host) > len(suffix) + 1
    return host == pat


def validate_mcp_url(
    url: str,
    config: MCPConfig,
    *,
    metrics: GatewayMetrics | None = None,
) -> ValidatedMCPTarget:
    """Validate an MCP URL against scheme, creds, IP literals, port, and domain allowlist."""
    if not isinstance(url, str) or not url.strip():
        raise _block("empty_url", "MCP server URL must not be empty.", metrics=metrics)
    if any(ord(ch) < 32 or ord(ch) == 127 or ch.isspace() for ch in url):
        raise _block(
            "invalid_url_chars",
            "MCP server URL contains whitespace or control characters.",
            metrics=metrics,
        )

    parsed = urlsplit(url)
    scheme = (parsed.scheme or "").lower()
    if scheme == "stdio":
        raise _block(
            "stdio_forbidden",
            "stdio:// MCP transport is explicitly forbidden.",
            metrics=metrics,
        )
    if scheme not in ("http", "https"):
        raise _block(
            "invalid_scheme",
            f"Unsupported MCP URL scheme '{scheme}'. Only https:// is permitted.",
            metrics=metrics,
        )
    if config.require_https and scheme != "https":
        raise _block(
            "https_required",
            "MCP server URL must use https:// by security policy.",
            metrics=metrics,
        )

    if parsed.username is not None or parsed.password is not None:
        raise _block(
            "credentials_in_url",
            "Embedded credentials in MCP URL are forbidden.",
            metrics=metrics,
        )

    raw_host = (parsed.hostname or "").strip().lower().rstrip(".")
    if not raw_host:
        raise _block(
            "missing_host",
            "MCP server URL must include a valid hostname.",
            metrics=metrics,
        )

    if _is_ip_literal(raw_host):
        raise _block(
            "ip_literal_forbidden",
            "IP literals are forbidden in custom MCP URLs; use an allowlisted hostname.",
            metrics=metrics,
            details={"hostname": raw_host},
        )

    try:
        port = parsed.port
    except ValueError as exc:
        raise _block(
            "invalid_port",
            "MCP server URL contains an invalid port.",
            metrics=metrics,
        ) from exc
    if port is None:
        port = 443 if scheme == "https" else 80

    if not config.allowed_ports or port not in config.allowed_ports:
        raise _block(
            "port_not_allowed",
            f"Port {port} is not in mcp.allowed_ports.",
            metrics=metrics,
            details={"port": port},
        )

    if not config.allowed_domains:
        raise _block(
            "domain_allowlist_empty",
            "No MCP domains are allowlisted in mcp.allowed_domains.",
            metrics=metrics,
        )
    if not any(domain_matches_pattern(raw_host, pat) for pat in config.allowed_domains):
        raise _block(
            "domain_not_allowed",
            f"Hostname '{raw_host}' is not permitted by mcp.allowed_domains.",
            metrics=metrics,
            details={"hostname": raw_host},
        )

    return ValidatedMCPTarget(
        url=url,
        scheme=scheme,
        hostname=raw_host,
        port=port,
        path=parsed.path or "/",
    )


def normalize_ip(ip_str: str) -> IPAddress:
    """Parse an IP and normalize IPv4-mapped IPv6 (e.g. ::ffff:127.0.0.1 -> 127.0.0.1)."""
    cleaned = ip_str.strip().strip("[]")
    if "%" in cleaned:
        cleaned = cleaned.split("%", 1)[0]
    addr = ipaddress.ip_address(cleaned)
    if isinstance(addr, ipaddress.IPv6Address) and addr.ipv4_mapped is not None:
        return addr.ipv4_mapped
    return addr


def _parse_cidrs(cidrs: Iterable[str]) -> list[IPNetwork]:
    nets: list[IPNetwork] = []
    for raw in cidrs:
        stripped = raw.strip()
        if not stripped:
            continue
        nets.append(ipaddress.ip_network(stripped, strict=False))
    return nets


def _in_networks(addr: IPAddress, nets: list[IPNetwork]) -> IPNetwork | None:
    for net in nets:
        if addr.version == net.version and addr in net:
            return net
    return None


def _check_single_ip(
    addr: IPAddress,
    *,
    blocked_nets: list[IPNetwork],
    allowed_private_nets: list[IPNetwork],
    metrics: GatewayMetrics | None = None,
) -> None:
    if addr.is_loopback:
        raise _block(
            "loopback_ip",
            f"Resolved IP {addr} is a loopback address.",
            metrics=metrics,
        )
    if addr.is_link_local:
        raise _block(
            "link_local_ip",
            f"Resolved IP {addr} is a link-local/metadata address.",
            metrics=metrics,
        )
    if addr.is_unspecified:
        raise _block(
            "unspecified_ip",
            f"Resolved IP {addr} is an unspecified address.",
            metrics=metrics,
        )
    if addr.is_multicast:
        raise _block(
            "multicast_ip",
            f"Resolved IP {addr} is a multicast address.",
            metrics=metrics,
        )
    if isinstance(addr, ipaddress.IPv4Address) and addr in _CGNAT_NETWORK:
        raise _block(
            "cgnat_ip",
            f"Resolved IP {addr} is a CGNAT address (100.64.0.0/10).",
            metrics=metrics,
        )
    if addr.is_reserved:
        raise _block(
            "reserved_ip",
            f"Resolved IP {addr} is a reserved address.",
            metrics=metrics,
        )

    # Always check blocked_cidrs BEFORE allowed_private_cidrs (e.g. 10.96.0.0/12 inside 10.0.0.0/8).
    matched_blocked = _in_networks(addr, blocked_nets)
    if matched_blocked is not None:
        raise _block(
            "blocked_cidr",
            f"Resolved IP {addr} matches blocked CIDR {matched_blocked}.",
            metrics=metrics,
            details={"cidr": str(matched_blocked)},
        )

    if addr.is_private:
        if _in_networks(addr, allowed_private_nets) is not None:
            return
        raise _block(
            "private_ip",
            f"Resolved IP {addr} is a private address outside mcp.allowed_private_cidrs.",
            metrics=metrics,
        )


def validate_ip_address(
    ip_str: str,
    config: MCPConfig,
    *,
    metrics: GatewayMetrics | None = None,
) -> IPAddress:
    """Normalize and validate an IP against SSRF rules, blocked_cidrs, and allowed_private_cidrs."""
    cleaned = ip_str.strip().strip("[]")
    if "%" in cleaned:
        cleaned = cleaned.split("%", 1)[0]
    try:
        raw_addr = ipaddress.ip_address(cleaned)
    except ValueError as exc:
        raise _block(
            "invalid_ip",
            f"Invalid resolved IP address: {ip_str!r}",
            metrics=metrics,
        ) from exc

    blocked_nets = _parse_cidrs(config.blocked_cidrs)
    allowed_private_nets = _parse_cidrs(config.allowed_private_cidrs)

    # Inspect IPv6 tunnel encodings (6to4 / Teredo) first so embedded forbidden IPs
    # report accurate block reasons and cannot tunnel to loopback/metadata/blocked ranges.
    if isinstance(raw_addr, ipaddress.IPv6Address):
        if raw_addr.sixtofour is not None:
            _check_single_ip(
                raw_addr.sixtofour,
                blocked_nets=blocked_nets,
                allowed_private_nets=allowed_private_nets,
                metrics=metrics,
            )
            if _in_networks(raw_addr, allowed_private_nets) is None:
                raise _block(
                    "sixtofour_ip",
                    f"Resolved IPv6 6to4 address {raw_addr} is forbidden.",
                    metrics=metrics,
                )
        if raw_addr.teredo is not None:
            server_ip, client_ip = raw_addr.teredo
            _check_single_ip(
                client_ip,
                blocked_nets=blocked_nets,
                allowed_private_nets=allowed_private_nets,
                metrics=metrics,
            )
            _check_single_ip(
                server_ip,
                blocked_nets=blocked_nets,
                allowed_private_nets=allowed_private_nets,
                metrics=metrics,
            )
            if _in_networks(raw_addr, allowed_private_nets) is None:
                raise _block(
                    "teredo_ip",
                    f"Resolved IPv6 Teredo address {raw_addr} is forbidden.",
                    metrics=metrics,
                )
        matched_v6_blocked = _in_networks(raw_addr, blocked_nets)
        if matched_v6_blocked is not None:
            raise _block(
                "blocked_cidr",
                f"Resolved IPv6 {raw_addr} matches blocked CIDR {matched_v6_blocked}.",
                metrics=metrics,
                details={"cidr": str(matched_v6_blocked)},
            )

    normalized = normalize_ip(cleaned)
    _check_single_ip(
        normalized,
        blocked_nets=blocked_nets,
        allowed_private_nets=allowed_private_nets,
        metrics=metrics,
    )
    return normalized


async def resolve_and_validate_host(
    hostname: str,
    port: int,
    config: MCPConfig,
    *,
    resolver: DNSResolverFn | None = None,
    metrics: GatewayMetrics | None = None,
) -> list[str]:
    """Resolve hostname once and validate EVERY returned IP before any TCP socket connects."""
    raw_ips: list[str] = []
    if resolver is not None:
        resolved = resolver(hostname, port)
        raw_ips = list(await resolved) if inspect.isawaitable(resolved) else list(resolved)
    else:
        loop = asyncio.get_running_loop()
        try:
            infos = await loop.getaddrinfo(
                hostname,
                port,
                family=socket.AF_UNSPEC,
                type=socket.SOCK_STREAM,
            )
        except OSError as exc:
            raise _block(
                "dns_resolution_failed",
                f"DNS resolution failed for MCP host '{hostname}': {exc}",
                metrics=metrics,
                details={"hostname": hostname},
            ) from exc
        for info in infos:
            sockaddr = info[4]
            if sockaddr:
                raw_ips.append(str(sockaddr[0]))

    if not raw_ips:
        raise _block(
            "dns_empty_result",
            f"DNS resolution returned no addresses for MCP host '{hostname}'.",
            metrics=metrics,
            details={"hostname": hostname},
        )

    validated: list[str] = []
    seen: set[str] = set()
    for raw_ip in raw_ips:
        norm = validate_ip_address(raw_ip, config, metrics=metrics)
        norm_str = str(norm)
        if norm_str not in seen:
            seen.add(norm_str)
            validated.append(norm_str)
    return validated


class SSRFPinnedNetworkBackend(httpcore.AsyncNetworkBackend):
    """httpcore AsyncNetworkBackend that resolves DNS once, validates IPs, and pins TCP.

    Because httpcore retains the original hostname in `origin.host`, both the HTTP
    `Host` header and TLS SNI (`server_hostname`) + certificate validation stay bound
    to the original hostname while TCP connects directly to the validated IP.
    """

    def __init__(
        self,
        config: MCPConfig,
        *,
        inner: httpcore.AsyncNetworkBackend | None = None,
        resolver: DNSResolverFn | None = None,
        metrics: GatewayMetrics | None = None,
    ) -> None:
        self._config = config
        self._inner = inner or httpcore.AnyIOBackend()
        self._resolver = resolver
        self._metrics = metrics
        self.last_requested_host: str | None = None
        self.last_pinned_ip: str | None = None

    async def connect_tcp(
        self,
        host: str,
        port: int,
        timeout: float | None = None,  # noqa: ASYNC109
        local_address: str | None = None,
        socket_options: Iterable[Any] | None = None,
    ) -> httpcore.AsyncNetworkStream:
        # Defense-in-depth: never accept raw IP literals bypassing URL policy.
        if _is_ip_literal(host):
            validate_ip_address(host, self._config, metrics=self._metrics)
            raise _block(
                "ip_literal_forbidden",
                "Direct TCP connection to an IP literal is forbidden by MCP SSRF policy.",
                metrics=self._metrics,
            )

        self.last_requested_host = host
        validated_ips = await resolve_and_validate_host(
            host,
            port,
            self._config,
            resolver=self._resolver,
            metrics=self._metrics,
        )

        last_exc: Exception | None = None
        for ip_str in validated_ips:
            self.last_pinned_ip = ip_str
            try:
                return await self._inner.connect_tcp(
                    host=ip_str,
                    port=port,
                    timeout=timeout,
                    local_address=local_address,
                    socket_options=socket_options,
                )
            except (httpcore.ConnectError, httpcore.ConnectTimeout, OSError) as exc:
                last_exc = exc
                continue
        assert last_exc is not None
        raise last_exc

    async def connect_unix_socket(
        self,
        path: str,
        timeout: float | None = None,  # noqa: ASYNC109
        socket_options: Iterable[Any] | None = None,
    ) -> httpcore.AsyncNetworkStream:
        del path, timeout, socket_options
        raise _block(
            "unix_socket_forbidden",
            "Unix domain sockets are forbidden for MCP requests.",
            metrics=self._metrics,
        )

    async def sleep(self, seconds: float) -> None:
        await self._inner.sleep(seconds)


class _BoundedAsyncResponseStream(httpx.AsyncByteStream):
    """Streaming byte wrapper enforcing MCPConfig.max_response_bytes."""

    def __init__(
        self,
        inner_stream: AsyncIterable[bytes],
        *,
        max_bytes: int,
        metrics: GatewayMetrics | None = None,
    ) -> None:
        self._inner_stream = inner_stream
        self._max_bytes = max_bytes
        self._metrics = metrics
        self._received = 0

    async def __aiter__(self) -> AsyncIterator[bytes]:
        async for chunk in self._inner_stream:
            self._received += len(chunk)
            if self._received > self._max_bytes:
                await self.aclose()
                raise _block(
                    "response_too_large",
                    f"MCP response exceeded max_response_bytes ({self._max_bytes}).",
                    metrics=self._metrics,
                    details={"max_response_bytes": self._max_bytes},
                )
            yield chunk

    async def aclose(self) -> None:
        aclose = getattr(self._inner_stream, "aclose", None)
        if callable(aclose):
            await aclose()


def _build_mcp_ssl_context(ca_bundle_path: str = "") -> ssl.SSLContext:
    ca_path = ca_bundle_path.strip()
    if ca_path:
        return ssl.create_default_context(cafile=ca_path)
    return ssl.create_default_context()


class SSRFGuardedTransport(httpx.AsyncBaseTransport):
    """httpx AsyncBaseTransport enforcing URL policy, DNS-pinned TCP, no redirects, and size caps."""

    def __init__(
        self,
        config: MCPConfig,
        *,
        ca_bundle_path: str = "",
        resolver: DNSResolverFn | None = None,
        network_backend: httpcore.AsyncNetworkBackend | None = None,
        ssl_context: ssl.SSLContext | None = None,
        metrics: GatewayMetrics | None = None,
        max_connections: int = 20,
    ) -> None:
        self._config = config
        self._metrics = metrics
        self._max_response_bytes = max(1, config.max_response_bytes)
        self._ssl_context = ssl_context or _build_mcp_ssl_context(ca_bundle_path)
        self._pinned_backend = SSRFPinnedNetworkBackend(
            config,
            inner=network_backend,
            resolver=resolver,
            metrics=metrics,
        )
        self._pool = httpcore.AsyncConnectionPool(
            ssl_context=self._ssl_context,
            max_connections=max_connections,
            max_keepalive_connections=min(10, max_connections),
            keepalive_expiry=5.0,
            http1=True,
            http2=False,
            retries=0,
            network_backend=self._pinned_backend,
        )

    @property
    def pinned_backend(self) -> SSRFPinnedNetworkBackend:
        return self._pinned_backend

    async def handle_async_request(self, request: httpx.Request) -> httpx.Response:
        target = validate_mcp_url(str(request.url), self._config, metrics=self._metrics)

        raw_headers = list(request.headers.raw)
        has_host = any(k.lower() == b"host" for k, _ in raw_headers)
        if not has_host:
            default_port = 443 if target.scheme == "https" else 80
            host_header = (
                target.hostname
                if target.port == default_port
                else f"{target.hostname}:{target.port}"
            )
            raw_headers.insert(0, (b"host", host_header.encode("ascii")))

        extensions = dict(request.extensions)
        if target.scheme == "https":
            extensions.setdefault("sni_hostname", target.hostname)

        core_req = httpcore.Request(
            method=request.method,
            url=httpcore.URL(
                scheme=request.url.raw_scheme,
                host=request.url.raw_host,
                port=request.url.port,
                target=request.url.raw_path,
            ),
            headers=raw_headers,
            content=request.stream,
            extensions=extensions,
        )

        try:
            core_resp = await self._pool.handle_async_request(core_req)
        except SSRFBlockedError:
            raise
        except httpcore.TimeoutException as exc:
            raise httpx.TimeoutException(str(exc), request=request) from exc
        except httpcore.NetworkError as exc:
            raise httpx.ConnectError(str(exc), request=request) from exc
        except httpcore.ProtocolError as exc:
            raise httpx.RemoteProtocolError(str(exc), request=request) from exc

        resp_headers = httpx.Headers(core_resp.headers)

        # Explicitly reject HTTP redirects (defense-in-depth on top of follow_redirects=False).
        if core_resp.status in _REDIRECT_STATUS_CODES or (
            300 <= core_resp.status < 400 and "location" in resp_headers
        ):
            aclose = getattr(core_resp.stream, "aclose", None)
            if callable(aclose):
                await aclose()
            raise _block(
                "redirect_blocked",
                f"HTTP redirect ({core_resp.status}) is forbidden for MCP requests.",
                metrics=self._metrics,
                details={"status_code": core_resp.status},
            )

        content_length_raw = resp_headers.get("content-length")
        if content_length_raw is not None:
            try:
                if int(content_length_raw) > self._max_response_bytes:
                    aclose = getattr(core_resp.stream, "aclose", None)
                    if callable(aclose):
                        await aclose()
                    raise _block(
                        "response_too_large",
                        f"MCP response Content-Length {content_length_raw} exceeds "
                        f"max_response_bytes ({self._max_response_bytes}).",
                        metrics=self._metrics,
                    )
            except ValueError:
                pass

        assert isinstance(core_resp.stream, AsyncIterable)
        return httpx.Response(
            status_code=core_resp.status,
            headers=core_resp.headers,
            stream=_BoundedAsyncResponseStream(
                core_resp.stream,
                max_bytes=self._max_response_bytes,
                metrics=self._metrics,
            ),
            extensions=core_resp.extensions,
        )

    async def aclose(self) -> None:
        await self._pool.aclose()


def build_ssrf_guarded_httpx_client(
    config: MCPConfig,
    *,
    headers: dict[str, str] | None = None,
    ca_bundle_path: str = "",
    resolver: DNSResolverFn | None = None,
    network_backend: httpcore.AsyncNetworkBackend | None = None,
    ssl_context: ssl.SSLContext | None = None,
    metrics: GatewayMetrics | None = None,
) -> httpx.AsyncClient:
    """Create an httpx.AsyncClient wired with SSRFGuardedTransport (no redirects, trust_env=False)."""
    transport = SSRFGuardedTransport(
        config,
        ca_bundle_path=ca_bundle_path,
        resolver=resolver,
        network_backend=network_backend,
        ssl_context=ssl_context,
        metrics=metrics,
    )
    timeout = httpx.Timeout(
        config.timeout_seconds,
        connect=min(10.0, config.timeout_seconds),
    )
    return httpx.AsyncClient(
        headers=headers or {},
        timeout=timeout,
        follow_redirects=False,
        trust_env=False,
        transport=transport,
    )
