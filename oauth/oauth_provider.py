"""
OAuth 2.0 authorization server for JOM MCP servers (FastMCP / Starlette)

PURPOSE
-------
Claude.ai web custom connectors use OAuth 2.0 PKCE. Google Gemini Team custom
MCP servers use OAuth 2.0 authorization-code flow with a confidential client
(client_id + client_secret) and require a refresh token.

The access_token returned from /token IS the MCP API key, so existing static
Bearer auth middleware continues to accept the same credential.

ENDPOINTS
---------
  GET  /.well-known/oauth-authorization-server  — RFC 8414 metadata
  GET  /.well-known/oauth-protected-resource    — RFC 9728 metadata
  GET  /authorize                                — HTML key-entry form
  POST /authorize                                — validate key → redirect with auth code
  POST /token                                    — authorization_code or refresh_token

ENVIRONMENT VARIABLES
---------------------
  MCP_SERVER_BASE_URL
      Full public HTTPS URL of this server. Used in OAuth discovery metadata.

  MCP_API_KEY
      Optional direct injection of the MCP API key. When unset, the key is
      loaded from GCP Secret Manager.

  OAUTH_CLIENT_ID / OAUTH_CLIENT_SECRET
      Confidential OAuth client registered for Gemini Team. Never hardcode
      these values; inject them from GCP Secret Manager on Cloud Run.

  OAUTH_ALLOWED_REDIRECT_ORIGINS
      Comma-separated additional hostnames (or origin URLs) allowed as
      redirect_uri targets, beyond the built-in Claude.ai and Gemini hosts.

  OAUTH_TOKEN_SIGNING_KEY
      Optional HMAC key for signed authorization codes and refresh tokens.
      When unset, the signer is derived from OAUTH_CLIENT_SECRET and the MCP
      API key so tokens remain valid across Cloud Run instance replacement.

  OAUTH_DYNAMODB_TABLE
      DynamoDB table (partition key ``code``, type S) used as the shared
      single-use store for authorization codes. Required for confidential
      clients: without a shared store, a signed code could be replayed on
      another Cloud Run instance, so confidential code exchange fails
      closed when this is unset. Public PKCE clients fall back to
      in-process single-use tracking.
"""

from __future__ import annotations

import asyncio
import base64
import hashlib
import hmac
import html as html_mod
import json
import logging
import os
import re
import secrets
import time
import urllib.parse
from typing import Optional
from urllib.parse import urlparse

import boto3
from botocore.exceptions import ClientError
from google.api_core.exceptions import GoogleAPIError
from google.cloud import secretmanager
from starlette.requests import Request
from starlette.responses import HTMLResponse, JSONResponse, RedirectResponse, Response
from starlette.routing import Route

from oauth.gcp_secret_resource import resolve_secret_version_resource_name

_LOG = logging.getLogger(__name__)

# Claude.ai domains that are valid OAuth callback targets.
_CLAUDE_HOSTS: frozenset[str] = frozenset({"claude.ai", "app.claude.ai"})

# Google Gemini Team OAuth callback (Admin Console → Library → Add MCP server).
GEMINI_REDIRECT_URI = "https://vertexaisearch.cloud.google.com/oauth-redirect"
_GEMINI_HOSTS: frozenset[str] = frozenset({"vertexaisearch.cloud.google.com"})

# Hosts allowed without TLS (local development only).
_LOCAL_HOSTS: frozenset[str] = frozenset({"localhost", "127.0.0.1"})

# S256: SHA-256 digest → Base64URL (no padding) = ceil(256/6) = 43 chars minimum.
_BASE64URL_RE = re.compile(r"^[A-Za-z0-9_\-]+$")
_MIN_CHALLENGE_LEN = 43

# RFC 7636 §4.1 — code_verifier: 43–128 unreserved chars [A-Za-z0-9\-._~]
_VERIFIER_RE = re.compile(r"^[A-Za-z0-9\-._~]{43,128}$")

_ACCESS_TOKEN_TTL = 2592000  # 30 days; API keys themselves are non-expiring
_REFRESH_TOKEN_TTL = 7776000  # 90 days


def _const_eq(left: str, right: str) -> bool:
    """Constant-time equality that does not leak length via an early return."""
    left_d = hmac.new(b"jom-mcp-const-eq", left.encode("utf-8"), hashlib.sha256).digest()
    right_d = hmac.new(b"jom-mcp-const-eq", right.encode("utf-8"), hashlib.sha256).digest()
    return secrets.compare_digest(left_d, right_d)


def _b64url(data: bytes) -> str:
    return base64.urlsafe_b64encode(data).rstrip(b"=").decode("ascii")


def _b64url_decode(data: str) -> bytes:
    padding = "=" * (-len(data) % 4)
    return base64.urlsafe_b64decode(data + padding)


def _parse_allowed_origin_entry(entry: str) -> str:
    """Return a hostname from a bare host or an origin/URL env entry."""
    value = entry.strip()
    if not value:
        return ""
    if "://" in value:
        parsed = urlparse(value)
        return (parsed.hostname or "").lower()
    return value.split("/")[0].split(":")[0].lower()


def _extra_allowed_hosts() -> frozenset[str]:
    raw = os.environ.get("OAUTH_ALLOWED_REDIRECT_ORIGINS", "")
    return frozenset(
        host
        for host in (_parse_allowed_origin_entry(part) for part in raw.split(","))
        if host
    )


def _validate_redirect_uri(uri: str) -> bool:
    """
    Return True if the redirect_uri host is on the Claude.ai / Gemini allowlist
    or is a configured extra host. Rejects empty, unparseable, or unknown hosts.
    """
    if not uri:
        return False
    try:
        parsed = urlparse(uri)
    except Exception:
        return False

    if not parsed.scheme or not parsed.netloc:
        return False

    host = (parsed.hostname or "").lower()
    if not host:
        return False

    if host in _LOCAL_HOSTS:
        return parsed.scheme in ("http", "https")

    if parsed.scheme != "https":
        return False

    allowed = _CLAUDE_HOSTS | _GEMINI_HOSTS | _extra_allowed_hosts()
    return any(host == h or host.endswith(f".{h}") for h in allowed)


def _validate_code_challenge(challenge: str, method: str) -> bool:
    """Return True if code_challenge meets minimum security requirements."""
    if method != "S256":
        return False
    return bool(challenge) and len(challenge) >= _MIN_CHALLENGE_LEN and bool(_BASE64URL_RE.match(challenge))


def resolve_public_base_url(request: Request) -> str:
    """
    Resolve the externally advertised origin.

    Cloud Run terminates TLS and forwards HTTP to the container, so
    request.url.scheme is often ``http``. Prefer MCP_SERVER_BASE_URL, then
    X-Forwarded-Proto / X-Forwarded-Host, and upgrade remaining public HTTP
    origins to HTTPS.
    """
    override = os.environ.get("MCP_SERVER_BASE_URL", "").strip().rstrip("/")
    if override:
        return override

    forwarded_proto = (request.headers.get("x-forwarded-proto") or "").split(",")[0].strip()
    forwarded_host = (request.headers.get("x-forwarded-host") or "").split(",")[0].strip()
    scheme = forwarded_proto or request.url.scheme
    host = forwarded_host or request.url.netloc
    hostname = (host.split(":")[0] if host else "").lower()
    if scheme == "http" and hostname not in _LOCAL_HOSTS:
        scheme = "https"
    return f"{scheme}://{host}"


def confidential_client_credentials() -> tuple[str, str] | None:
    """Return (client_id, client_secret) when a confidential client is configured."""
    client_id = os.environ.get("OAUTH_CLIENT_ID", "").strip()
    client_secret = os.environ.get("OAUTH_CLIENT_SECRET", "").strip()
    if client_id and client_secret:
        return client_id, client_secret
    return None


def _hash_token(token: str) -> str:
    return hashlib.sha256(token.encode("utf-8")).hexdigest()


# ------------------------------------------------------------------
# HTML authorize form
# ------------------------------------------------------------------
_FORM_HTML = """<!DOCTYPE html>
<html lang="en">
<head>
  <meta charset="UTF-8"/>
  <meta name="viewport" content="width=device-width,initial-scale=1.0"/>
  <title>JOM MCP Hub — Authorize Access</title>
  <style>
    *{{box-sizing:border-box;margin:0;padding:0}}
    body{{font-family:-apple-system,BlinkMacSystemFont,"Segoe UI",Roboto,sans-serif;
         background:#f9fafb;color:#111827;display:flex;min-height:100vh;
         align-items:center;justify-content:center;padding:24px}}
    .card{{background:#fff;border:1px solid #d1d5db;border-radius:12px;
           padding:40px 36px;max-width:440px;width:100%;
           box-shadow:0 4px 6px rgba(0,0,0,.07),0 1px 3px rgba(0,0,0,.06)}}
    .logo{{color:#1a7a1a;font-weight:800;font-size:1.05rem;margin-bottom:4px}}
    .logo span{{color:#6b7280;font-weight:400}}
    .server-name{{font-size:.78rem;color:#6b7280;margin-bottom:20px;
                  padding:4px 10px;background:#f0fdf4;border:1px solid #bbf7d0;
                  border-radius:20px;display:inline-block}}
    h1{{font-size:1.1rem;font-weight:700;margin-bottom:8px}}
    .desc{{font-size:.83rem;color:#6b7280;line-height:1.6;margin-bottom:22px}}
    label{{display:block;font-size:.8rem;font-weight:600;color:#374151;margin-bottom:6px}}
    input[type=password]{{width:100%;padding:10px 12px;border:1px solid #d1d5db;
                          border-radius:8px;font-size:.9rem;outline:none;
                          font-family:monospace;letter-spacing:.05em}}
    input[type=password]:focus{{border-color:#1a7a1a;
                                box-shadow:0 0 0 3px rgba(26,122,26,.12)}}
    .err{{background:#fef2f2;border:1px solid #fecaca;border-radius:8px;
          padding:10px 12px;font-size:.82rem;color:#dc2626;margin-bottom:16px}}
    button{{width:100%;padding:11px;background:#1a7a1a;color:#fff;border:none;
            border-radius:8px;font-size:.88rem;font-weight:700;cursor:pointer;
            margin-top:14px;transition:background .15s}}
    button:hover{{background:#145214}}
    .hint{{font-size:.75rem;color:#9ca3af;margin-top:12px;line-height:1.5}}
    .hint a{{color:#1a7a1a;text-decoration:none}}
    .hint a:hover{{text-decoration:underline}}
  </style>
</head>
<body>
<div class="card">
  <div class="logo">🐛 JOM <span>/ mcp.jom.services</span></div>
  <div class="server-name">{server_label}</div>
  <h1>Authorize MCP Access</h1>
  <p class="desc">
    <strong>{client_id}</strong> is requesting access to this MCP server.
    Enter your MCP API key — it was included in your access approval email.
  </p>
  {error_html}
  <form method="post" action="/authorize">
    <input type="hidden" name="response_type"         value="{response_type}"/>
    <input type="hidden" name="client_id"             value="{client_id}"/>
    <input type="hidden" name="redirect_uri"          value="{redirect_uri}"/>
    <input type="hidden" name="code_challenge"        value="{code_challenge}"/>
    <input type="hidden" name="code_challenge_method" value="{code_challenge_method}"/>
    <input type="hidden" name="state"                 value="{state}"/>
    <input type="hidden" name="scope"                 value="{scope}"/>
    <input type="hidden" name="access_type"           value="{access_type}"/>
    <label for="api_key">MCP API Key</label>
    <input type="password" id="api_key" name="api_key"
           placeholder="Paste your API key here" autocomplete="off" autofocus/>
    <button type="submit">Authorize Access →</button>
  </form>
  <p class="hint">
    Don't have a key?
    <a href="https://mcp.jom.services/request-access.html">Request access here</a>.
  </p>
</div>
</body>
</html>"""

_AUTHORIZE_FIELDS = (
    "response_type",
    "client_id",
    "redirect_uri",
    "code_challenge",
    "code_challenge_method",
    "state",
    "scope",
    "access_type",
)


class OAuthProvider:
    """
    OAuth 2.0 authorization server supporting PKCE public clients and a
    confidential client for Gemini Team.

    The access_token returned from /token equals the MCP API key, so existing
    Bearer token middleware requires no credential-format changes.
    """

    def __init__(
        self,
        secret_name: str = "pestpro-integrations-mcp-api-key",
        secret_key: str = "api_key",
        region: str = "us-east-2",
        server_label: str = "JOM MCP Server",
        code_ttl: int = 300,
        gcp_project: str = "ghlpest-controlv2",
    ):
        self.secret_name = secret_name
        self.secret_key = secret_key
        self.region = region
        self.server_label = server_label
        self.code_ttl = code_ttl
        self.gcp_project = gcp_project

        self._codes: dict[str, dict] = {}
        self._refresh_tokens: dict[str, dict] = {}
        self._used_code_nonces: dict[str, float] = {}
        self._lock = asyncio.Lock()

        self._cached_key: Optional[str] = None
        self._cache_expires: float = 0.0

    def _base_url(self, request: Request) -> str:
        return resolve_public_base_url(request)

    def _is_confidential_client(self, client_id: str) -> bool:
        creds = confidential_client_credentials()
        if creds is None:
            return False
        return _const_eq(client_id, creds[0])

    async def _get_api_key(self) -> str:
        env_key = os.environ.get("MCP_API_KEY", "").strip()
        if env_key:
            return env_key

        now = time.monotonic()
        if self._cached_key and now < self._cache_expires:
            return self._cached_key

        client = secretmanager.SecretManagerServiceClient()
        secret_resource = resolve_secret_version_resource_name(
            self.secret_name,
            project=self.gcp_project,
        )

        resp = await asyncio.get_running_loop().run_in_executor(
            None,
            lambda: client.access_secret_version(request={"name": secret_resource}),
        )
        payload = json.loads(resp.payload.data.decode("UTF-8"))
        self._cached_key = payload[self.secret_key]
        self._cache_expires = now + 300
        return self._cached_key

    @staticmethod
    def _verify_pkce(verifier: str, challenge: str, method: str) -> bool:
        if method != "S256":
            return False
        if not _VERIFIER_RE.match(verifier):
            return False
        digest = hashlib.sha256(verifier.encode("ascii")).digest()
        computed = base64.urlsafe_b64encode(digest).rstrip(b"=").decode()
        return secrets.compare_digest(computed, challenge)

    def _render_form(self, *, params: dict, error: str = "") -> HTMLResponse:
        e = html_mod.escape
        error_html = f'<div class="err">⚠ {e(error)}</div>' if error else ""
        content = _FORM_HTML.format(
            server_label=e(self.server_label),
            error_html=error_html,
            response_type=e(params.get("response_type", "code")),
            client_id=e(params.get("client_id", "claude.ai")),
            redirect_uri=e(params.get("redirect_uri", "")),
            code_challenge=e(params.get("code_challenge", "")),
            code_challenge_method=e(params.get("code_challenge_method", "S256")),
            state=e(params.get("state", "")),
            scope=e(params.get("scope", "")),
            access_type=e(params.get("access_type", "")),
        )
        return HTMLResponse(content)

    def _purge_expired(self) -> None:
        now = time.time()
        self._codes = {k: v for k, v in self._codes.items() if v["expires"] > now}
        self._refresh_tokens = {
            k: v for k, v in self._refresh_tokens.items() if v["expires"] > now
        }
        self._used_code_nonces = {
            k: exp for k, exp in self._used_code_nonces.items() if exp > now
        }

    async def _signing_key(self) -> bytes:
        explicit = os.environ.get("OAUTH_TOKEN_SIGNING_KEY", "").strip()
        if explicit:
            return hashlib.sha256(explicit.encode("utf-8")).digest()
        client_secret = os.environ.get("OAUTH_CLIENT_SECRET", "").strip()
        api_key = os.environ.get("MCP_API_KEY", "").strip()
        if not api_key:
            api_key = await self._get_api_key()
        material = f"{client_secret}:{api_key}".encode("utf-8")
        return hashlib.sha256(material).digest()

    async def _sign_token(self, payload: dict) -> str:
        body = _b64url(json.dumps(payload, separators=(",", ":"), sort_keys=True).encode("utf-8"))
        signature = hmac.new(await self._signing_key(), body.encode("ascii"), hashlib.sha256).digest()
        return f"v1.{body}.{_b64url(signature)}"

    async def _unsign_token(self, token: str, expected_typ: str) -> Optional[dict]:
        parts = token.split(".")
        if len(parts) != 3 or parts[0] != "v1":
            return None
        _, body, signature = parts
        try:
            presented = _b64url_decode(signature)
            payload = json.loads(_b64url_decode(body).decode("utf-8"))
        except Exception:
            return None
        expected = hmac.new(await self._signing_key(), body.encode("ascii"), hashlib.sha256).digest()
        if not secrets.compare_digest(expected, presented):
            return None
        if not isinstance(payload, dict) or payload.get("typ") != expected_typ:
            return None
        if time.time() > float(payload.get("exp", 0)):
            return None
        return payload

    async def _consume_code_nonce(
        self, nonce: str, expires: float, *, confidential: bool
    ) -> bool:
        """Atomically mark an authorization code as used, exactly once.

        Signed codes verify on any instance, so single-use state must be
        shared across instances. When OAUTH_DYNAMODB_TABLE is configured, a
        conditional write claims the nonce: only the first exchange wins,
        on any instance. Without a shared store, confidential codes fail
        closed (a replay would return the MCP API key); public PKCE codes
        keep in-process tracking, where replay also needs the verifier.
        """
        table_name = os.environ.get("OAUTH_DYNAMODB_TABLE", "").strip()
        if table_name:
            return await self._dynamo_consume_nonce(table_name, nonce, expires)
        if confidential:
            _LOG.error(
                "Refusing confidential authorization code exchange: "
                "OAUTH_DYNAMODB_TABLE is not configured, so single-use "
                "state cannot be shared across instances"
            )
            return False
        async with self._lock:
            self._purge_expired()
            if nonce in self._used_code_nonces:
                return False
            self._used_code_nonces[nonce] = expires
            return True

    async def _dynamo_consume_nonce(
        self, table_name: str, nonce: str, expires: float
    ) -> bool:
        client = boto3.client("dynamodb", region_name=self.region)
        item = {
            "code": {"S": f"used-code:{_hash_token(nonce)}"},
            "expires": {"N": str(int(expires))},
        }

        def _claim() -> bool:
            try:
                client.put_item(
                    TableName=table_name,
                    Item=item,
                    ConditionExpression="attribute_not_exists(code)",
                )
            except ClientError as exc:
                if exc.response.get("Error", {}).get("Code") == (
                    "ConditionalCheckFailedException"
                ):
                    return False
                raise
            return True

        try:
            return await asyncio.get_running_loop().run_in_executor(None, _claim)
        except Exception:
            # Fail closed: if the shared store cannot confirm this is the
            # first use, do not issue tokens.
            _LOG.exception("Failed to claim authorization code in DynamoDB")
            return False

    async def _store_code(self, code: str, record: dict) -> None:
        table_name = os.environ.get("OAUTH_DYNAMODB_TABLE", "")
        if table_name:
            await self._dynamo_put(table_name, code, record)
        else:
            async with self._lock:
                self._purge_expired()
                self._codes[code] = record

    async def _pop_code(self, code: str) -> Optional[dict]:
        table_name = os.environ.get("OAUTH_DYNAMODB_TABLE", "")
        if table_name:
            return await self._dynamo_pop(table_name, code)
        async with self._lock:
            self._purge_expired()
            return self._codes.pop(code, None)

    async def _store_refresh_token(self, token: str, record: dict) -> None:
        token_hash = _hash_token(token)
        table_name = os.environ.get("OAUTH_DYNAMODB_TABLE", "")
        if table_name:
            await self._dynamo_put(table_name, f"refresh:{token_hash}", record)
        else:
            async with self._lock:
                self._purge_expired()
                self._refresh_tokens[token_hash] = record

    async def _get_refresh_token(self, token: str) -> Optional[dict]:
        token_hash = _hash_token(token)
        table_name = os.environ.get("OAUTH_DYNAMODB_TABLE", "")
        if table_name:
            return await self._dynamo_get(table_name, f"refresh:{token_hash}")
        async with self._lock:
            self._purge_expired()
            record = self._refresh_tokens.get(token_hash)
            return dict(record) if record else None

    async def _dynamo_put(self, table_name: str, code: str, record: dict) -> None:
        client = boto3.client("dynamodb", region_name=self.region)
        item = {
            "code": {"S": code},
            "code_challenge": {"S": record.get("code_challenge", "")},
            "code_challenge_method": {"S": record.get("code_challenge_method", "")},
            "redirect_uri": {"S": record.get("redirect_uri", "")},
            "api_key": {"S": record["api_key"]},
            "expires": {"N": str(int(record["expires"]))},
            "client_id": {"S": record.get("client_id", "")},
            "scope": {"S": record.get("scope", "")},
            "confidential": {"S": "1" if record.get("confidential") else "0"},
        }
        await asyncio.get_running_loop().run_in_executor(
            None,
            lambda: client.put_item(TableName=table_name, Item=item),
        )

    def _record_from_dynamo_attrs(self, attrs: dict) -> dict:
        return {
            "code_challenge": attrs.get("code_challenge", {}).get("S", ""),
            "code_challenge_method": attrs.get("code_challenge_method", {}).get("S", ""),
            "redirect_uri": attrs.get("redirect_uri", {}).get("S", ""),
            "api_key": attrs["api_key"]["S"],
            "expires": float(attrs["expires"]["N"]),
            "client_id": attrs.get("client_id", {}).get("S", ""),
            "scope": attrs.get("scope", {}).get("S", ""),
            "confidential": attrs.get("confidential", {}).get("S", "0") == "1",
        }

    async def _dynamo_pop(self, table_name: str, code: str) -> Optional[dict]:
        client = boto3.client("dynamodb", region_name=self.region)

        def _delete_and_return() -> Optional[dict]:
            resp = client.delete_item(
                TableName=table_name,
                Key={"code": {"S": code}},
                ReturnValues="ALL_OLD",
            )
            attrs = resp.get("Attributes")
            if not attrs:
                return None
            return self._record_from_dynamo_attrs(attrs)

        return await asyncio.get_running_loop().run_in_executor(None, _delete_and_return)

    async def _dynamo_get(self, table_name: str, code: str) -> Optional[dict]:
        client = boto3.client("dynamodb", region_name=self.region)

        def _get() -> Optional[dict]:
            resp = client.get_item(
                TableName=table_name,
                Key={"code": {"S": code}},
            )
            attrs = resp.get("Item")
            if not attrs:
                return None
            return self._record_from_dynamo_attrs(attrs)

        return await asyncio.get_running_loop().run_in_executor(None, _get)

    def _token_auth_methods(self) -> list[str]:
        return ["client_secret_basic", "client_secret_post", "none"]

    async def handle_metadata(self, request: Request) -> JSONResponse:
        base = self._base_url(request)
        return JSONResponse(
            {
                "issuer": base,
                "authorization_endpoint": f"{base}/authorize",
                "token_endpoint": f"{base}/token",
                "response_types_supported": ["code"],
                "grant_types_supported": ["authorization_code", "refresh_token"],
                "code_challenge_methods_supported": ["S256"],
                "token_endpoint_auth_methods_supported": self._token_auth_methods(),
                "scopes_supported": ["mcp", "offline_access"],
            },
            headers={"Cache-Control": "no-store"},
        )

    async def handle_protected_resource(self, request: Request) -> JSONResponse:
        base = self._base_url(request)
        return JSONResponse(
            {
                "resource": f"{base}/mcp",
                "authorization_servers": [base],
                "bearer_methods_supported": ["header"],
                "scopes_supported": ["mcp", "offline_access"],
                "resource_name": self.server_label,
            },
            headers={"Cache-Control": "no-store"},
        )

    def _authorize_params_from_mapping(self, mapping) -> dict[str, str]:
        return {k: (mapping.get(k) or "") for k in _AUTHORIZE_FIELDS}

    async def handle_authorize(self, request: Request) -> Response:
        if request.method == "GET":
            p = self._authorize_params_from_mapping(request.query_params)
            return self._render_form(params=p)

        form = await request.form()
        p = self._authorize_params_from_mapping(form)
        api_key = (form.get("api_key") or "").strip()
        confidential = self._is_confidential_client(p["client_id"])

        if p["response_type"] != "code":
            return JSONResponse(
                {
                    "error": "unsupported_response_type",
                    "error_description": "Only response_type=code is supported",
                },
                status_code=400,
            )

        if not api_key:
            return self._render_form(params=p, error="Please enter your API key.")

        if not _validate_redirect_uri(p["redirect_uri"]):
            return JSONResponse(
                {
                    "error": "invalid_request",
                    "error_description": "redirect_uri host is not on the allowed list",
                },
                status_code=400,
            )

        pkce_requested = bool(p["code_challenge"] or p["code_challenge_method"])
        if pkce_requested or not confidential:
            method = p["code_challenge_method"] or "S256"
            if method not in ("S256",):
                return JSONResponse(
                    {
                        "error": "invalid_request",
                        "error_description": "Only S256 code_challenge_method is supported",
                    },
                    status_code=400,
                )
            if not _validate_code_challenge(p["code_challenge"], method):
                return JSONResponse(
                    {
                        "error": "invalid_request",
                        "error_description": (
                            "code_challenge must be a Base64URL string of at least "
                            f"{_MIN_CHALLENGE_LEN} characters for S256"
                        ),
                    },
                    status_code=400,
                )
            p["code_challenge_method"] = method

        try:
            valid_key = await self._get_api_key()
        except (GoogleAPIError, KeyError, json.JSONDecodeError):
            _LOG.exception("Failed to retrieve MCP API key from Secrets Manager")
            return self._render_form(
                params=p,
                error="Server configuration error. Contact the hub administrator.",
            )

        if not _const_eq(api_key, valid_key):
            return self._render_form(params=p, error="Invalid API key. Check your approval email and try again.")

        expires = time.time() + self.code_ttl
        code = await self._sign_token(
            {
                "typ": "code",
                "exp": expires,
                "nonce": secrets.token_urlsafe(16),
                "code_challenge": p["code_challenge"],
                "code_challenge_method": p["code_challenge_method"] if p["code_challenge"] else "",
                "redirect_uri": p["redirect_uri"],
                "client_id": p["client_id"],
                "scope": p["scope"],
                "confidential": confidential,
            }
        )

        qs_params: dict[str, str] = {"code": code}
        if p["state"]:
            qs_params["state"] = p["state"]
        sep = "&" if "?" in p["redirect_uri"] else "?"
        location = p["redirect_uri"] + sep + urllib.parse.urlencode(qs_params)
        return RedirectResponse(location, status_code=302)

    async def _read_token_request(self, request: Request) -> dict[str, str] | JSONResponse:
        content_type = request.headers.get("content-type", "")
        data: dict[str, str] = {}
        if "application/x-www-form-urlencoded" in content_type or "multipart/form-data" in content_type:
            form = await request.form()
            data = {k: str(form.get(k) or "") for k in form.keys()}
        else:
            try:
                body = await request.json()
            except Exception:
                return JSONResponse({"error": "invalid_request"}, status_code=400)
            if not isinstance(body, dict):
                return JSONResponse({"error": "invalid_request"}, status_code=400)
            data = {k: str(v) if v is not None else "" for k, v in body.items()}

        auth_header = request.headers.get("authorization", "")
        if auth_header.lower().startswith("basic "):
            try:
                decoded = base64.b64decode(auth_header[6:].strip()).decode("utf-8")
            except Exception:
                return JSONResponse(
                    {"error": "invalid_client", "error_description": "Invalid client authentication"},
                    status_code=401,
                    headers={"WWW-Authenticate": 'Basic realm="oauth"'},
                )
            if ":" not in decoded:
                return JSONResponse(
                    {"error": "invalid_client", "error_description": "Invalid client authentication"},
                    status_code=401,
                    headers={"WWW-Authenticate": 'Basic realm="oauth"'},
                )
            raw_id, raw_secret = decoded.split(":", 1)
            data["client_id"] = urllib.parse.unquote(raw_id)
            data["client_secret"] = urllib.parse.unquote(raw_secret)
            data["_client_auth_method"] = "client_secret_basic"
        elif data.get("client_secret"):
            data["_client_auth_method"] = "client_secret_post"
        else:
            data["_client_auth_method"] = "none"
        return data

    def _authenticate_token_client(
        self,
        data: dict[str, str],
        *,
        require_confidential: bool,
        expected_client_id: str = "",
    ) -> JSONResponse | None:
        creds = confidential_client_credentials()
        presented_id = data.get("client_id", "")
        presented_secret = data.get("client_secret", "")
        method = data.get("_client_auth_method", "none")

        confidential_required = require_confidential or (
            creds is not None and presented_id and _const_eq(presented_id, creds[0])
        )
        if expected_client_id and creds is not None and _const_eq(expected_client_id, creds[0]):
            confidential_required = True

        if not confidential_required:
            return None

        if creds is None:
            return JSONResponse(
                {
                    "error": "invalid_client",
                    "error_description": "Confidential client is not configured",
                },
                status_code=401,
            )

        expected_id, expected_secret = creds
        headers = {}
        if method == "client_secret_basic":
            headers["WWW-Authenticate"] = 'Basic realm="oauth"'

        if not presented_secret:
            return JSONResponse(
                {
                    "error": "invalid_client",
                    "error_description": "client_secret is required for this client",
                },
                status_code=401,
                headers=headers or None,
            )

        id_ok = _const_eq(presented_id or expected_client_id, expected_id)
        secret_ok = _const_eq(presented_secret, expected_secret)
        if expected_client_id:
            id_ok = id_ok and _const_eq(expected_client_id, expected_id)
        if not id_ok or not secret_ok:
            return JSONResponse(
                {
                    "error": "invalid_client",
                    "error_description": "Invalid client authentication",
                },
                status_code=401,
                headers=headers or None,
            )
        return None

    async def _issue_tokens(self, *, api_key: str, client_id: str, confidential: bool, scope: str) -> JSONResponse:
        refresh_token = await self._sign_token(
            {
                "typ": "refresh",
                "exp": time.time() + _REFRESH_TOKEN_TTL,
                "cid": client_id,
                "cnf": confidential,
                "scp": scope,
            }
        )
        payload = {
            "access_token": api_key,
            "token_type": "Bearer",
            "expires_in": _ACCESS_TOKEN_TTL,
            "refresh_token": refresh_token,
        }
        if scope:
            payload["scope"] = scope
        return JSONResponse(
            payload,
            headers={"Cache-Control": "no-store", "Pragma": "no-cache"},
        )

    async def _handle_authorization_code(self, data: dict[str, str]) -> JSONResponse:
        code = data.get("code", "")
        code_verifier = data.get("code_verifier", "")
        redirect_uri = data.get("redirect_uri", "")

        if not code:
            return JSONResponse(
                {"error": "invalid_request", "error_description": "code is required"},
                status_code=400,
            )

        record = await self._unsign_token(code, "code")
        if not record:
            return JSONResponse(
                {"error": "invalid_grant", "error_description": "Authorization code not found or expired"},
                status_code=400,
            )

        nonce = str(record.get("nonce") or "")
        if not nonce:
            return JSONResponse(
                {"error": "invalid_grant", "error_description": "Authorization code not found or expired"},
                status_code=400,
            )

        if redirect_uri and record.get("redirect_uri") and redirect_uri != record["redirect_uri"]:
            return JSONResponse(
                {"error": "invalid_grant", "error_description": "redirect_uri mismatch"},
                status_code=400,
            )

        auth_error = self._authenticate_token_client(
            data,
            require_confidential=bool(record.get("confidential")),
            expected_client_id=record.get("client_id", ""),
        )
        if auth_error is not None:
            return auth_error

        challenge = record.get("code_challenge") or ""
        if challenge:
            if not code_verifier:
                return JSONResponse(
                    {"error": "invalid_request", "error_description": "code and code_verifier are required"},
                    status_code=400,
                )
            if not self._verify_pkce(
                code_verifier,
                challenge,
                record.get("code_challenge_method") or "S256",
            ):
                return JSONResponse(
                    {"error": "invalid_grant", "error_description": "PKCE verification failed"},
                    status_code=400,
                )
        elif not record.get("confidential"):
            return JSONResponse(
                {"error": "invalid_grant", "error_description": "PKCE verification failed"},
                status_code=400,
            )

        try:
            api_key = await self._get_api_key()
        except (GoogleAPIError, KeyError, json.JSONDecodeError):
            _LOG.exception("Failed to retrieve MCP API key from Secrets Manager")
            return JSONResponse({"error": "server_error"}, status_code=500)

        # Claim single-use last, after every validation above, so a failed
        # client-auth or PKCE attempt does not burn a legitimate code. The
        # claim itself is atomic in the shared store, so concurrent or
        # cross-instance replays still lose.
        if not await self._consume_code_nonce(
            nonce,
            float(record.get("exp", 0)),
            confidential=bool(record.get("confidential")),
        ):
            return JSONResponse(
                {"error": "invalid_grant", "error_description": "Authorization code not found or expired"},
                status_code=400,
            )

        return await self._issue_tokens(
            api_key=api_key,
            client_id=record.get("client_id", ""),
            confidential=bool(record.get("confidential")),
            scope=record.get("scope", ""),
        )

    async def _handle_refresh_token(self, data: dict[str, str]) -> JSONResponse:
        refresh_token = data.get("refresh_token", "")
        if not refresh_token:
            return JSONResponse(
                {"error": "invalid_request", "error_description": "refresh_token is required"},
                status_code=400,
            )

        record = await self._unsign_token(refresh_token, "refresh")
        if not record:
            return JSONResponse(
                {"error": "invalid_grant", "error_description": "Refresh token not found or expired"},
                status_code=400,
            )

        auth_error = self._authenticate_token_client(
            data,
            require_confidential=bool(record.get("cnf")),
            expected_client_id=str(record.get("cid") or ""),
        )
        if auth_error is not None:
            return auth_error

        try:
            api_key = await self._get_api_key()
        except (GoogleAPIError, KeyError, json.JSONDecodeError):
            _LOG.exception("Failed to retrieve MCP API key from Secrets Manager")
            return JSONResponse({"error": "server_error"}, status_code=500)

        return await self._issue_tokens(
            api_key=api_key,
            client_id=str(record.get("cid") or ""),
            confidential=bool(record.get("cnf")),
            scope=data.get("scope") or str(record.get("scp") or ""),
        )

    async def handle_token(self, request: Request) -> JSONResponse:
        parsed = await self._read_token_request(request)
        if isinstance(parsed, JSONResponse):
            return parsed

        grant_type = parsed.get("grant_type", "")
        if grant_type == "authorization_code":
            return await self._handle_authorization_code(parsed)
        if grant_type == "refresh_token":
            return await self._handle_refresh_token(parsed)
        return JSONResponse({"error": "unsupported_grant_type"}, status_code=400)

    def routes(self) -> list[Route]:
        return [
            Route(
                "/.well-known/oauth-authorization-server",
                self.handle_metadata,
                methods=["GET"],
            ),
            Route(
                "/.well-known/oauth-protected-resource",
                self.handle_protected_resource,
                methods=["GET"],
            ),
            Route(
                "/.well-known/oauth-protected-resource/mcp",
                self.handle_protected_resource,
                methods=["GET"],
            ),
            Route(
                "/authorize",
                self.handle_authorize,
                methods=["GET", "POST"],
            ),
            Route(
                "/token",
                self.handle_token,
                methods=["POST"],
            ),
        ]
