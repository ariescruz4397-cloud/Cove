"""Authentication and secret redaction helpers for Cove surfaces."""

from collections.abc import Iterable
import os
import re
import secrets

from fastapi import Depends, HTTPException, Request

from free_claude_code.api.admin_security import require_loopback_admin
from free_claude_code.api.dependencies import get_settings, require_proxy_auth
from free_claude_code.config.settings import Settings

# Common provider token shapes (OpenRouter, OpenAI-style, Google API keys).
_TOKEN_PATTERNS = (
    re.compile(r"sk-or-[A-Za-z0-9_-]{8,}"),
    re.compile(r"sk-[A-Za-z0-9_-]{16,}"),
    re.compile(r"AIza[A-Za-z0-9_-]{20,}"),
)
_BEARER_PATTERN = re.compile(r"(?i)bearer\s+[A-Za-z0-9._~+/=-]{8,}")


def redact_secrets(text: object, known_secrets: Iterable[str] = ()) -> str:
    """Strip known credentials and token-shaped strings from diagnostic text."""
    result = str(text if text is not None else "")
    for secret in known_secrets:
        if secret and len(secret) >= 4:
            result = result.replace(secret, "[REDACTED]")
    result = _BEARER_PATTERN.sub("Bearer [REDACTED]", result)
    for pattern in _TOKEN_PATTERNS:
        result = pattern.sub("[REDACTED]", result)
    return result


def _configured_admin_token(settings: Settings) -> str | None:
    explicit = os.environ.get("COVE_ADMIN_TOKEN", "").strip()
    if explicit:
        return explicit
    if settings.proxy_auth_enabled and settings.proxy_auth_token:
        return settings.proxy_auth_token
    return None


def _bearer_token(request: Request) -> str | None:
    header = request.headers.get("authorization", "")
    parts = header.split(maxsplit=1)
    if len(parts) != 2 or parts[0].casefold() != "bearer":
        return None
    token = parts[1].strip()
    return token or None


def require_cove_admin(request: Request) -> None:
    """Require loopback + local origin/host AND a valid bearer admin token."""
    require_loopback_admin(request)
    services = getattr(request.app.state, "services", None)
    if services is not None:
        settings = services.requests.current_settings()
    else:
        from free_claude_code.config.loader import get_settings as load_settings

        settings = load_settings()
    expected = _configured_admin_token(settings)
    if expected is None:
        raise HTTPException(
            status_code=503,
            detail="Cove admin authentication is not configured (set COVE_ADMIN_TOKEN or enable PROXY_AUTH_ENABLED).",
        )
    token = _bearer_token(request)
    if token is None or not secrets.compare_digest(
        token.encode("utf-8"), expected.encode("utf-8")
    ):
        raise HTTPException(status_code=401, detail="Invalid or missing admin token")


def require_cove_gateway(
    request: Request,
    settings: Settings = Depends(get_settings),  # noqa: B008 - FastAPI dependency
) -> None:
    """Guard OpenAI/Anthropic-compatible Cove gateway routes.

    Always requires loopback and a non-default bearer credential, even if a caller
    disables FCC's generic proxy auth.
    """
    require_loopback_admin(request)
    if settings.proxy_auth_enabled:
        require_proxy_auth(request, settings)
        return
    expected = os.environ.get("COVE_ADMIN_TOKEN", "").strip() or (
        settings.proxy_auth_token
        if settings.proxy_auth_token != "freecc"
        else ""
    )
    token = _bearer_token(request)
    if not expected or token is None or not secrets.compare_digest(
        token.encode("utf-8"), expected.encode("utf-8")
    ):
        raise HTTPException(status_code=401, detail="Missing or invalid gateway token")
