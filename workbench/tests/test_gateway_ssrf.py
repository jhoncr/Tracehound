"""Comprehensive SSRF security tests for custom MCP proxy transport."""

from __future__ import annotations

import ipaddress
import ssl
from collections.abc import Iterable
from typing import Any

import httpcore
import pytest

from workbench_gateway.config import MCPConfig
from workbench_gateway.errors import SSRFBlockedError
from workbench_gateway.metrics import GatewayMetrics
from workbench_gateway.ssrf import (
    SSRFPinnedNetworkBackend,
    build_ssrf_guarded_httpx_client,
    domain_matches_pattern,
    normalize_ip,
    resolve_and_validate_host,
    validate_ip_address,
    validate_mcp_url,
)


class _RecordingStream(httpcore.AsyncNetworkStream):
    """Fake httpcore stream recording TLS SNI and serving a canned HTTP/1.1 response."""

    def __init__(self, response_bytes: bytes, *, chunk_size: int | None = None) -> None:
        self._buf = bytearray(response_bytes)
        self._chunk_size = chunk_size
        self.tls_server_hostname: str | None = None
        self.written = bytearray()
        self.closed = False

    async def read(
        self,
        max_bytes: int,
        timeout: float | None = None,  # noqa: ASYNC109
    ) -> bytes:
        del timeout
        if not self._buf:
            return b""
        take = min(max_bytes, self._chunk_size or max_bytes, len(self._buf))
        data = bytes(self._buf[:take])
        del self._buf[:take]
        return data

    async def write(
        self,
        buffer: bytes,
        timeout: float | None = None,  # noqa: ASYNC109
    ) -> None:
        del timeout
        self.written.extend(buffer)

    async def aclose(self) -> None:
        self.closed = True

    async def start_tls(
        self,
        ssl_context: ssl.SSLContext,
        server_hostname: str | None = None,
        timeout: float | None = None,  # noqa: ASYNC109
    ) -> httpcore.AsyncNetworkStream:
        del ssl_context, timeout
        self.tls_server_hostname = server_hostname
        return self

    def get_extra_info(self, info: str) -> Any:
        del info
        return None


class _RecordingNetworkBackend(httpcore.AsyncNetworkBackend):
    """Fake inner backend recording exact TCP (host, port) connected by SSRFPinnedNetworkBackend."""

    def __init__(self, response_bytes: bytes, *, chunk_size: int | None = None) -> None:
        self._response_bytes = response_bytes
        self._chunk_size = chunk_size
        self.tcp_connects: list[tuple[str, int]] = []
        self.streams: list[_RecordingStream] = []

    async def connect_tcp(
        self,
        host: str,
        port: int,
        timeout: float | None = None,  # noqa: ASYNC109
        local_address: str | None = None,
        socket_options: Iterable[Any] | None = None,
    ) -> httpcore.AsyncNetworkStream:
        del timeout, local_address, socket_options
        self.tcp_connects.append((host, port))
        stream = _RecordingStream(self._response_bytes, chunk_size=self._chunk_size)
        self.streams.append(stream)
        return stream

    async def connect_unix_socket(
        self,
        path: str,
        timeout: float | None = None,  # noqa: ASYNC109
        socket_options: Iterable[Any] | None = None,
    ) -> httpcore.AsyncNetworkStream:
        raise AssertionError(f"Unix socket must never be reached: {path}")

    async def sleep(self, seconds: float) -> None:
        del seconds


def test_domain_matches_pattern_strict_subdomain() -> None:
    assert domain_matches_pattern("jira.corp.internal", "*.corp.internal")
    assert domain_matches_pattern("a.b.corp.internal", "*.corp.internal")
    assert domain_matches_pattern("JIRA.CORP.INTERNAL.", "*.corp.internal")
    assert not domain_matches_pattern("corp.internal", "*.corp.internal")
    assert not domain_matches_pattern("evilcorp.internal", "*.corp.internal")
    assert not domain_matches_pattern("corp.internal.evil.com", "*.corp.internal")
    assert domain_matches_pattern("exact.corp.internal", "exact.corp.internal")


@pytest.mark.parametrize(
    ("url", "expected_reason"),
    [
        ("", "empty_url"),
        ("   ", "empty_url"),
        ("https://a.corp.internal/\r\nX-Injected: 1", "invalid_url_chars"),
        ("https://a.corp.internal/path with space", "invalid_url_chars"),
        ("stdio://local-bin", "stdio_forbidden"),
        ("file:///etc/passwd", "invalid_scheme"),
        ("gopher://a.corp.internal/1", "invalid_scheme"),
        ("http://jira.corp.internal/mcp", "https_required"),
        ("https://user:pass@jira.corp.internal/mcp", "credentials_in_url"),
        ("https://user@jira.corp.internal/mcp", "credentials_in_url"),
        ("https:///mcp", "missing_host"),
        # Raw & obfuscated IP literals
        ("https://127.0.0.1/mcp", "ip_literal_forbidden"),
        ("https://10.0.0.5/mcp", "ip_literal_forbidden"),
        ("https://[::1]/mcp", "ip_literal_forbidden"),
        ("https://[::ffff:127.0.0.1]/mcp", "ip_literal_forbidden"),
        ("https://2130706433/mcp", "ip_literal_forbidden"),  # decimal 127.0.0.1
        ("https://0x7f000001/mcp", "ip_literal_forbidden"),  # hex 127.0.0.1
        ("https://0177.0.0.1/mcp", "ip_literal_forbidden"),  # octal 127.0.0.1
        ("https://127.1/mcp", "ip_literal_forbidden"),  # short IPv4
        # Port allowlist
        ("https://jira.corp.internal:8443/mcp", "port_not_allowed"),
        ("https://jira.corp.internal:80/mcp", "port_not_allowed"),
        ("https://jira.corp.internal:6379/mcp", "port_not_allowed"),
        # Domain allowlist
        ("https://corp.internal/mcp", "domain_not_allowed"),
        ("https://evilcorp.internal/mcp", "domain_not_allowed"),
        ("https://jira.corp.internal.evil.com/mcp", "domain_not_allowed"),
        ("https://example.com/mcp", "domain_not_allowed"),
    ],
)
def test_validate_mcp_url_blocks_all_forbidden_vectors(
    url: str, expected_reason: str
) -> None:
    cfg = MCPConfig()
    metrics = GatewayMetrics()
    with pytest.raises(SSRFBlockedError) as exc_info:
        validate_mcp_url(url, cfg, metrics=metrics)
    assert exc_info.value.reason == expected_reason
    assert (
        metrics.ssrf_blocks_total.labels(reason=expected_reason)._value.get() == 1.0
    )


def test_validate_mcp_url_allows_valid_corp_https_443() -> None:
    cfg = MCPConfig()
    target = validate_mcp_url("https://jira-mcp.corp.internal/mcp", cfg)
    assert target.scheme == "https"
    assert target.hostname == "jira-mcp.corp.internal"
    assert target.port == 443
    assert target.path == "/mcp"


@pytest.mark.parametrize(
    ("ip_str", "expected_reason"),
    [
        ("127.0.0.1", "loopback_ip"),
        ("127.255.255.1", "loopback_ip"),
        ("::1", "loopback_ip"),
        ("::ffff:127.0.0.1", "loopback_ip"),
        ("169.254.169.254", "link_local_ip"),
        ("::ffff:169.254.169.254", "link_local_ip"),
        ("fe80::1", "link_local_ip"),
        ("fe80::1%eth0", "link_local_ip"),
        ("0.0.0.0", "unspecified_ip"),
        ("::", "unspecified_ip"),
        ("224.0.0.1", "multicast_ip"),
        ("ff02::1", "multicast_ip"),
        ("100.64.0.1", "cgnat_ip"),
        ("::ffff:100.64.10.10", "cgnat_ip"),
        # K8s service cluster CIDR blocked EVEN THOUGH 10.0.0.0/8 is in allowed_private_cidrs!
        ("10.96.0.1", "blocked_cidr"),
        ("10.111.255.254", "blocked_cidr"),
        ("::ffff:10.96.0.1", "blocked_cidr"),
        # IPv6 ULA not in allowed_private_cidrs
        ("fc00::1", "private_ip"),
        ("fd12:3456:789a::1", "private_ip"),
        # 6to4 wrapping loopback, metadata, K8s blocked CIDR, and RFC1918
        ("2002:7f00:0001::1", "loopback_ip"),
        ("2002:a9fe:a9fe::1", "link_local_ip"),
        ("2002:0a60:0001::1", "blocked_cidr"),
        ("2002:0a01:0203::1", "sixtofour_ip"),
        # Teredo wrapping 127.0.0.1 (client_ip XOR 0xffffffff => ~0x7f000001 = 0x80fffffe)
        ("2001:0000:4136:e378:8000:63bf:80ff:fffe", "loopback_ip"),
        # Teredo wrapping RFC 5737 TEST-NET-1 (192.0.2.45) rejected as non-allowed private IP
        ("2001:0000:4136:e378:8000:63bf:3fff:fdd2", "private_ip"),
        # Teredo wrapping globally routable IPv4 (93.184.216.34 => ~0x5db8d822 = 0xa24727dd)
        ("2001:0000:4136:e378:8000:63bf:a247:27dd", "teredo_ip"),
    ],
)
def test_validate_ip_address_blocks_ssrf_and_tunnel_encodings(
    ip_str: str, expected_reason: str
) -> None:
    cfg = MCPConfig()
    with pytest.raises(SSRFBlockedError) as exc_info:
        validate_ip_address(ip_str, cfg)
    assert exc_info.value.reason == expected_reason


@pytest.mark.parametrize(
    ("ip_str", "expected_normalized"),
    [
        ("10.20.30.40", "10.20.30.40"),
        ("172.16.5.10", "172.16.5.10"),
        ("192.168.10.20", "192.168.10.20"),
        ("::ffff:10.20.30.40", "10.20.30.40"),
        ("93.184.216.34", "93.184.216.34"),
    ],
)
def test_validate_ip_address_allows_configured_private_and_public_ips(
    ip_str: str, expected_normalized: str
) -> None:
    cfg = MCPConfig()
    result = validate_ip_address(ip_str, cfg)
    assert str(result) == expected_normalized
    assert normalize_ip("::ffff:127.0.0.1") == ipaddress.IPv4Address("127.0.0.1")


@pytest.mark.asyncio
async def test_resolve_and_validate_rejects_mixed_safe_and_unsafe_dns_records() -> None:
    cfg = MCPConfig()
    # If ANY returned DNS record is unsafe (e.g. metadata IP), reject the whole host!
    with pytest.raises(SSRFBlockedError) as exc_info:
        await resolve_and_validate_host(
            "dual.corp.internal",
            443,
            cfg,
            resolver=lambda _h, _p: ["10.20.30.40", "169.254.169.254"],
        )
    assert exc_info.value.reason == "link_local_ip"


@pytest.mark.asyncio
async def test_dns_pinned_transport_connects_to_validated_ip_preserving_host_and_sni() -> None:
    cfg = MCPConfig()
    metrics = GatewayMetrics()
    http_resp = (
        b"HTTP/1.1 200 OK\r\n"
        b"Content-Type: application/json\r\n"
        b"Content-Length: 11\r\n"
        b"\r\n"
        b'{"ok":true}'
    )
    inner_backend = _RecordingNetworkBackend(http_resp)

    # Simulate a DNS rebinding attacker: call 1 returns allowed corp IP,
    # call 2 would return 127.0.0.1. Pinned transport must resolve ONCE per connection!
    resolve_calls = 0

    async def rebinding_resolver(host: str, port: int) -> list[str]:
        nonlocal resolve_calls
        resolve_calls += 1
        assert host == "jira-mcp.corp.internal"
        assert port == 443
        return ["10.20.30.40"] if resolve_calls == 1 else ["127.0.0.1"]

    client = build_ssrf_guarded_httpx_client(
        cfg,
        resolver=rebinding_resolver,
        network_backend=inner_backend,
        metrics=metrics,
    )
    assert client.follow_redirects is False

    async with client:
        resp = await client.post(
            "https://jira-mcp.corp.internal/mcp",
            content=b'{"jsonrpc":"2.0","id":1,"method":"ping"}',
        )

    assert resp.status_code == 200
    assert resp.json() == {"ok": True}
    assert resolve_calls == 1
    # TCP connected directly to pinned IP, NOT the hostname!
    assert inner_backend.tcp_connects == [("10.20.30.40", 443)]
    # TLS SNI & HTTP Host header stayed bound to the original hostname!
    assert inner_backend.streams[0].tls_server_hostname == "jira-mcp.corp.internal"
    assert b"host: jira-mcp.corp.internal\r\n" in inner_backend.streams[0].written.lower()


@pytest.mark.asyncio
async def test_ssrf_transport_blocks_redirects_and_unix_sockets() -> None:
    cfg = MCPConfig()
    metrics = GatewayMetrics()

    # Unix socket directly blocked
    pinned = SSRFPinnedNetworkBackend(cfg, metrics=metrics)
    with pytest.raises(SSRFBlockedError) as unix_exc:
        await pinned.connect_unix_socket("/var/run/docker.sock")
    assert unix_exc.value.reason == "unix_socket_forbidden"

    # HTTP 302 redirect to metadata service blocked
    redirect_resp = (
        b"HTTP/1.1 302 Found\r\n"
        b"Location: http://169.254.169.254/latest/meta-data/\r\n"
        b"Content-Length: 0\r\n"
        b"\r\n"
    )
    inner = _RecordingNetworkBackend(redirect_resp)
    client = build_ssrf_guarded_httpx_client(
        cfg,
        resolver=lambda _h, _p: ["10.20.30.40"],
        network_backend=inner,
        metrics=metrics,
    )
    async with client:
        with pytest.raises(SSRFBlockedError) as redir_exc:
            await client.post("https://jira-mcp.corp.internal/mcp", content=b"{}")
    assert redir_exc.value.reason == "redirect_blocked"
    assert metrics.ssrf_blocks_total.labels(reason="redirect_blocked")._value.get() == 1.0


@pytest.mark.asyncio
async def test_ssrf_transport_enforces_content_length_and_streaming_response_caps() -> None:
    cfg = MCPConfig(max_response_bytes=1024)
    metrics = GatewayMetrics()

    # 1) Content-Length header exceeds cap
    oversized_cl = (
        b"HTTP/1.1 200 OK\r\n"
        b"Content-Type: application/json\r\n"
        b"Content-Length: 2048\r\n"
        b"\r\n" + (b"x" * 2048)
    )
    client1 = build_ssrf_guarded_httpx_client(
        cfg,
        resolver=lambda _h, _p: ["10.20.30.40"],
        network_backend=_RecordingNetworkBackend(oversized_cl),
        metrics=metrics,
    )
    async with client1:
        with pytest.raises(SSRFBlockedError) as exc1:
            await client1.get("https://jira-mcp.corp.internal/mcp")
    assert exc1.value.reason == "response_too_large"

    # 2) Chunked streaming response without Content-Length exceeds cap mid-stream
    chunk_data = b"a" * 600
    chunk_hex = f"{len(chunk_data):x}\r\n".encode("ascii")
    chunked_resp = (
        b"HTTP/1.1 200 OK\r\n"
        b"Content-Type: text/event-stream\r\n"
        b"Transfer-Encoding: chunked\r\n"
        b"\r\n"
        + chunk_hex
        + chunk_data
        + b"\r\n"
        + chunk_hex
        + chunk_data
        + b"\r\n0\r\n\r\n"
    )
    client2 = build_ssrf_guarded_httpx_client(
        cfg,
        resolver=lambda _h, _p: ["10.20.30.40"],
        network_backend=_RecordingNetworkBackend(chunked_resp, chunk_size=256),
        metrics=metrics,
    )
    async with client2:
        with pytest.raises(SSRFBlockedError) as exc2:
            await client2.get("https://jira-mcp.corp.internal/mcp")
    assert exc2.value.reason == "response_too_large"
    assert metrics.ssrf_blocks_total.labels(reason="response_too_large")._value.get() == 2.0
