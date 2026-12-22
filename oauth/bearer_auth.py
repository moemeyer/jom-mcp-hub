"""Static Bearer authentication middleware for JOM MCP servers.

Existing connectors send ``Authorization: Bearer <MCP_API_KEY>``. This
middleware preserves that contract while leaving OAuth discovery and the
authorization-code endpoints publicly reachable.
"""

from __future__ import annotations

import hashlib
import hmac
import logging
import os
import secrets
from collections.abc import Awaitable, Callable
from typing import Any

from starlette.requests import Request
from starlette.responses import JSONResponse
from starlette.types import ASGIApp, Receive, Scope, Send

from oauth.oauth_provider import resolve_public_base_url

_LOG = logging.getLogger(__name__)

GetApiKey = Callable[[], Awaitable[str]]

_PUBLIC_EXACT: frozenset[str] = frozenset({"/", "/health", "/authorize", "/token"})
_PUBLIC_PREFIXES: tuple[str, ...] = ("/.well-known/",)


def _const_eq(left: str, right: str) -> bool:
    left_d = hmac.new(b"jom-mcp-const-eq", left.encode("utf-8"), hashlib.sha256).digest()
    right_d = hmac.new(b"jom-mcp-const-eq", right.encode("utf-8"), hashlib.sha256).digest()
    return secrets.compare_digest(left_d, right_d)


def is_public_path(path: str) -> bool:
    if path in _PUBLIC_EXACT:
        return True
    return any(path.startswith(prefix) for prefix in _PUBLIC_PREFIXES)


def _unauthorized(request: Request, description: str) -> JSONResponse:
    metadata = f"{resolve_public_base_url(request)}/.well-known/oauth-protected-resource"
    return JSONResponse(
        {"error": "unauthorized", "error_description": description},
        status_code=401,
        headers={
            "WWW-Authenticate": (
                f'Bearer realm="mcp", resource_metadata="{metadata}"'
            ),
            "Cache-Control": "no-store",
        },
    )


class BearerAuthMiddleware:
    """Require ``Authorization: Bearer <MCP_API_KEY>`` except on public OAuth paths."""

    def __init__(self, app: ASGIApp, get_api_key: GetApiKey):
        self.app = app
        self.get_api_key = get_api_key

    async def __call__(self, scope: Scope, receive: Receive, send: Send) -> None:
        if scope["type"] != "http":
            await self.app(scope, receive, send)
            return

        path = scope.get("path", "")
        if is_public_path(path):
            await self.app(scope, receive, send)
            return

        request = Request(scope, receive)
        header = request.headers.get("authorization", "")
        if not header.lower().startswith("bearer "):
            response = _unauthorized(request, "Missing Bearer token")
            await response(scope, receive, send)
            return

        presented = header[7:].strip()
        if not presented:
            response = _unauthorized(request, "Missing Bearer token")
            await response(scope, receive, send)
            return

        try:
            expected = await self.get_api_key()
        except Exception:
            _LOG.exception("Failed to load MCP API key for Bearer authentication")
            response = JSONResponse(
                {"error": "server_error", "error_description": "Authentication backend unavailable"},
                status_code=503,
            )
            await response(scope, receive, send)
            return

        if not expected or not _const_eq(presented, expected):
            response = _unauthorized(request, "Invalid Bearer token")
            await response(scope, receive, send)
            return

        await self.app(scope, receive, send)


async def resolve_mcp_api_key(oauth_provider: Any | None = None) -> str:
    """Load the MCP API key from env first, then the OAuth provider secret cache."""
    env_key = os.environ.get("MCP_API_KEY", "").strip()
    if env_key:
        return env_key
    if oauth_provider is not None:
        return await oauth_provider._get_api_key()
    raise RuntimeError("MCP_API_KEY is not configured")
