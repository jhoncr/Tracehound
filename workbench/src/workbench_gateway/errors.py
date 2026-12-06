"""Typed exception hierarchy for workbench-gateway."""

from __future__ import annotations

from typing import Any


class GatewayError(Exception):
    """Base error mapped cleanly to structured HTTP responses."""

    def __init__(
        self,
        detail: str,
        *,
        status_code: int = 500,
        code: str = "GATEWAY_ERROR",
        details: dict[str, Any] | None = None,
        headers: dict[str, str] | None = None,
    ) -> None:
        super().__init__(detail)
        self.detail = detail
        self.status_code = status_code
        self.code = code
        self.details = details or {}
        self.headers = headers or {}


class OriginRejectedError(GatewayError):
    """Raised when Origin or Sec-Fetch-Site validation fails."""

    def __init__(
        self,
        detail: str,
        *,
        reason: str = "origin_rejected",
        details: dict[str, Any] | None = None,
    ) -> None:
        super().__init__(
            detail,
            status_code=403,
            code="ORIGIN_REJECTED",
            details={"reason": reason, **(details or {})},
        )
        self.reason = reason


class SSRFBlockedError(GatewayError):
    """Raised when an outbound MCP request violates SSRF security policy."""

    def __init__(
        self,
        detail: str,
        *,
        reason: str = "ssrf_blocked",
        code: str = "SSRF_BLOCKED",
        details: dict[str, Any] | None = None,
    ) -> None:
        super().__init__(
            detail,
            status_code=403,
            code=code,
            details={"reason": reason, **(details or {})},
        )
        self.reason = reason


class RateLimitExceededError(GatewayError):
    """Raised when IP, client_id, or concurrent SSE limits are exceeded."""

    def __init__(
        self,
        detail: str,
        *,
        scope: str,
        retry_after: int = 1,
    ) -> None:
        super().__init__(
            detail,
            status_code=429,
            code="RATE_LIMIT_EXCEEDED",
            details={"scope": scope},
            headers={"Retry-After": str(max(1, retry_after))},
        )
        self.scope = scope
        self.retry_after = max(1, retry_after)


class PayloadTooLargeError(GatewayError):
    """Raised when a request or streaming response exceeds configured byte caps."""

    def __init__(self, detail: str, *, max_bytes: int) -> None:
        super().__init__(
            detail,
            status_code=413,
            code="PAYLOAD_TOO_LARGE",
            details={"max_bytes": max_bytes},
        )
        self.max_bytes = max_bytes


class BadRequestError(GatewayError):
    """Raised for malformed requests or unsafe parameters."""

    def __init__(self, detail: str, *, code: str = "BAD_REQUEST") -> None:
        super().__init__(detail, status_code=400, code=code)


class SearchUnsupportedError(GatewayError):
    """Raised when a search capability is disabled or unsupported by the backend."""

    def __init__(self, detail: str) -> None:
        super().__init__(detail, status_code=501, code="SEARCH_UNSUPPORTED")


class UpstreamError(GatewayError):
    """Raised when an upstream service times out, disconnects, or fails."""

    def __init__(
        self,
        detail: str,
        *,
        status_code: int = 502,
        code: str = "UPSTREAM_ERROR",
    ) -> None:
        super().__init__(detail, status_code=status_code, code=code)
