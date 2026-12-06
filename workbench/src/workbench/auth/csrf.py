from __future__ import annotations

import hmac
from urllib.parse import urlsplit

from fastapi import Request

from workbench.core.config import WorkbenchSettings
from workbench.core.errors import ForbiddenError

SAFE_HTTP_METHODS: frozenset[str] = frozenset({"GET", "HEAD", "OPTIONS"})
CSRF_EXEMPT_PATHS: frozenset[str] = frozenset({"/v1/auth/callback"})


def normalize_origin(origin: str) -> str:
    """Normalize an HTTP origin to 'scheme://netloc' without trailing slash."""
    cleaned = origin.strip().rstrip("/")
    if not cleaned:
        return ""
    parsed = urlsplit(cleaned)
    if not parsed.scheme or not parsed.netloc:
        return ""
    return f"{parsed.scheme.lower()}://{parsed.netloc.lower()}"


def allowed_origins_for_settings(settings: WorkbenchSettings) -> set[str]:
    """Build the set of allowed origins from app.public_origin and app.allowed_origins."""
    allowed: set[str] = set()
    public = normalize_origin(settings.app.public_origin)
    if public:
        allowed.add(public)
    for item in settings.app.allowed_origins:
        norm = normalize_origin(item)
        if norm:
            allowed.add(norm)
    return allowed


def extract_request_origin(request: Request) -> str | None:
    """Extract origin from Origin header, falling back to Referer only if Origin is absent."""
    origin_header = request.headers.get("origin")
    if origin_header is not None:
        norm = normalize_origin(origin_header)
        # Explicitly reject malformed or 'null' Origin headers without falling back to Referer.
        return norm or None

    referer_header = request.headers.get("referer")
    if referer_header:
        norm = normalize_origin(referer_header)
        return norm or None
    return None


def verify_origin(request: Request, settings: WorkbenchSettings) -> None:
    """Enforce strict Origin / Referer origin match against allowed_origins (§4.2)."""
    origin = extract_request_origin(request)
    allowed = allowed_origins_for_settings(settings)
    if not origin or origin not in allowed:
        raise ForbiddenError(
            "Request origin is missing or not allowed.",
            code="CSRF_ORIGIN_MISMATCH",
        )


def verify_csrf_token(provided_token: str | None, expected_token: str) -> None:
    """Enforce constant-time X-CSRF-Token synchronizer match (§4.2)."""
    if (
        not provided_token
        or not expected_token
        or not hmac.compare_digest(provided_token, expected_token)
    ):
        raise ForbiddenError(
            "Missing or invalid CSRF token.",
            code="CSRF_TOKEN_INVALID",
        )


def verify_csrf_request(
    request: Request,
    settings: WorkbenchSettings,
    expected_csrf_token: str,
) -> None:
    """Validate Origin/Referer and X-CSRF-Token for state-changing HTTP methods (§4.2)."""
    if request.method.upper() in SAFE_HTTP_METHODS:
        return
    if request.url.path in CSRF_EXEMPT_PATHS:
        return
    verify_origin(request, settings)
    verify_csrf_token(request.headers.get("x-csrf-token"), expected_csrf_token)
