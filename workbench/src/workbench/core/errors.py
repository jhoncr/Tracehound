from __future__ import annotations

from typing import Any


class WorkbenchError(Exception):
    """Base domain exception with structured HTTP error envelope mapping."""

    default_status_code: int = 500
    default_code: str = "INTERNAL_ERROR"

    def __init__(
        self,
        message: str,
        *,
        code: str | None = None,
        status_code: int | None = None,
        details: dict[str, Any] | None = None,
    ) -> None:
        super().__init__(message)
        self.message = message
        self.code = code or self.default_code
        self.status_code = status_code if status_code is not None else self.default_status_code
        self.details: dict[str, Any] = dict(details) if details else {}

    def to_dict(self, *, request_id: str | None = None) -> dict[str, Any]:
        """Serialize to the §8.1 REST error envelope."""
        return {
            "error": {
                "code": self.code,
                "message": self.message,
                "request_id": request_id or "",
                "details": self.details,
            }
        }


class AuthError(WorkbenchError):
    """Authentication required, expired, or invalid (HTTP 401)."""

    default_status_code = 401
    default_code = "UNAUTHORIZED"


class ForbiddenError(WorkbenchError):
    """Authenticated caller lacks permission or failed CSRF check (HTTP 403)."""

    default_status_code = 403
    default_code = "FORBIDDEN"


class NotFoundError(WorkbenchError):
    """Resource does not exist or is hidden for anti-enumeration (HTTP 404)."""

    default_status_code = 404
    default_code = "NOT_FOUND"


class ConflictError(WorkbenchError):
    """State conflict such as concurrent turn, duplicate name, or approval state (HTTP 409)."""

    default_status_code = 409
    default_code = "CONFLICT"


class QuotaExceededError(WorkbenchError):
    """Room storage quota or payload limit exceeded (HTTP 413)."""

    default_status_code = 413
    default_code = "QUOTA_EXCEEDED"


class ValidationError(WorkbenchError):
    """Request or domain validation failure (HTTP 422)."""

    default_status_code = 422
    default_code = "VALIDATION_ERROR"


class SSRFBlockedError(WorkbenchError):
    """Outbound MCP/HTTP request blocked by SSRF or domain allowlist policy (HTTP 403)."""

    default_status_code = 403
    default_code = "SSRF_BLOCKED"


class UpstreamError(WorkbenchError):
    """Failure calling upstream Okta, Tracehound, S3, Qdrant, vLLM, or MCP server (HTTP 502)."""

    default_status_code = 502
    default_code = "UPSTREAM_ERROR"


class ConfigurationError(WorkbenchError):
    """Startup configuration or production-readiness guardrail failure (HTTP 500)."""

    default_status_code = 500
    default_code = "CONFIGURATION_ERROR"


class CryptoError(WorkbenchError):
    """Envelope encryption/decryption or key validation failure (HTTP 500)."""

    default_status_code = 500
    default_code = "CRYPTO_ERROR"
