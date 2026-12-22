"""Gemini Team OAuth, Bearer auth, discovery, and FastMCP lifespan tests."""

from __future__ import annotations

import base64
import hashlib
import secrets
from urllib.parse import parse_qs, urlparse

import pytest
from botocore.exceptions import ClientError
from starlette.testclient import TestClient

import oauth.oauth_provider as oauth_provider
from server_template import build_app
from tests.conftest import (
    GEMINI_REDIRECT_URI,
    TEST_API_KEY,
    TEST_BASE_URL,
    TEST_CLIENT_ID,
    TEST_CLIENT_SECRET,
)

MCP_INITIALIZE = {
    "jsonrpc": "2.0",
    "id": 1,
    "method": "initialize",
    "params": {
        "protocolVersion": "2025-03-26",
        "capabilities": {},
        "clientInfo": {"name": "pytest", "version": "0"},
    },
}
MCP_HEADERS = {
    "Accept": "application/json, text/event-stream",
    "Content-Type": "application/json",
}


class _FakeDynamoClient:
    """In-memory DynamoDB stand-in shared across app instances in a test."""

    def __init__(self, store: dict) -> None:
        self._store = store

    def put_item(self, *, TableName: str, Item: dict, ConditionExpression: str = "") -> dict:
        key = Item["code"]["S"]
        if "attribute_not_exists" in ConditionExpression and key in self._store:
            raise ClientError(
                {"Error": {"Code": "ConditionalCheckFailedException"}},
                "PutItem",
            )
        self._store[key] = Item
        return {}

    def get_item(self, *, TableName: str, Key: dict) -> dict:
        item = self._store.get(Key["code"]["S"])
        return {"Item": item} if item else {}

    def delete_item(self, *, TableName: str, Key: dict, ReturnValues: str = "") -> dict:
        item = self._store.pop(Key["code"]["S"], None)
        return {"Attributes": item} if item else {}


@pytest.fixture(autouse=True)
def shared_code_store(monkeypatch: pytest.MonkeyPatch) -> dict:
    """Confidential codes require a shared single-use store; fake DynamoDB."""
    store: dict = {}
    monkeypatch.setenv("OAUTH_DYNAMODB_TABLE", "test-oauth-codes")
    monkeypatch.setattr(
        oauth_provider.boto3,
        "client",
        lambda *args, **kwargs: _FakeDynamoClient(store),
    )
    return store


@pytest.fixture
def client() -> TestClient:
    app = build_app()
    with TestClient(app) as test_client:
        yield test_client


def _pkce_pair() -> tuple[str, str]:
    verifier = secrets.token_urlsafe(64)
    digest = hashlib.sha256(verifier.encode("ascii")).digest()
    challenge = base64.urlsafe_b64encode(digest).rstrip(b"=").decode()
    return verifier, challenge


def _basic_auth_header(client_id: str, client_secret: str) -> str:
    raw = f"{client_id}:{client_secret}".encode("utf-8")
    return "Basic " + base64.b64encode(raw).decode("ascii")


def _authorize_gemini(client: TestClient, **extra: str) -> str:
    form = {
        "response_type": "code",
        "client_id": TEST_CLIENT_ID,
        "redirect_uri": GEMINI_REDIRECT_URI,
        "state": "gemini-state",
        "scope": extra.get("scope", "offline_access"),
        "access_type": extra.get("access_type", "offline"),
        "api_key": TEST_API_KEY,
    }
    if extra.get("code_challenge"):
        form["code_challenge"] = extra["code_challenge"]
        form["code_challenge_method"] = extra.get("code_challenge_method", "S256")
    response = client.post("/authorize", data=form, follow_redirects=False)
    assert response.status_code == 302, response.text
    location = response.headers["location"]
    parsed = urlparse(location)
    assert parsed.scheme == "https"
    assert parsed.netloc == "vertexaisearch.cloud.google.com"
    assert parsed.path == "/oauth-redirect"
    query = parse_qs(parsed.query)
    assert query["state"] == ["gemini-state"]
    return query["code"][0]


def test_static_bearer_auth_accepts_mcp_api_key(client: TestClient) -> None:
    denied = client.post("/mcp", json=MCP_INITIALIZE, headers=MCP_HEADERS)
    assert denied.status_code == 401

    wrong = client.post(
        "/mcp",
        json=MCP_INITIALIZE,
        headers={**MCP_HEADERS, "Authorization": "Bearer wrong-key"},
    )
    assert wrong.status_code == 401

    allowed = client.post(
        "/mcp",
        json=MCP_INITIALIZE,
        headers={**MCP_HEADERS, "Authorization": f"Bearer {TEST_API_KEY}"},
    )
    assert allowed.status_code == 200
    assert "lifespan" not in allowed.text.lower()
    assert "task group was not initialized" not in allowed.text.lower()
    assert "protocolVersion" in allowed.text


def test_public_https_well_known_discovery(client: TestClient) -> None:
    metadata = client.get("/.well-known/oauth-authorization-server")
    assert metadata.status_code == 200
    body = metadata.json()
    assert body["issuer"] == TEST_BASE_URL
    assert body["authorization_endpoint"] == f"{TEST_BASE_URL}/authorize"
    assert body["token_endpoint"] == f"{TEST_BASE_URL}/token"
    assert body["issuer"].startswith("https://")
    assert "authorization_code" in body["grant_types_supported"]
    assert "refresh_token" in body["grant_types_supported"]
    assert "client_secret_basic" in body["token_endpoint_auth_methods_supported"]
    assert "client_secret_post" in body["token_endpoint_auth_methods_supported"]
    assert "none" in body["token_endpoint_auth_methods_supported"]

    resource = client.get("/.well-known/oauth-protected-resource")
    assert resource.status_code == 200
    resource_body = resource.json()
    assert resource_body["resource"] == f"{TEST_BASE_URL}/mcp"
    assert resource_body["authorization_servers"] == [TEST_BASE_URL]
    assert resource_body["resource"].startswith("https://")

    authorize = client.get(
        "/authorize",
        params={
            "response_type": "code",
            "client_id": TEST_CLIENT_ID,
            "redirect_uri": GEMINI_REDIRECT_URI,
            "state": "abc",
        },
    )
    assert authorize.status_code == 200
    assert "MCP API Key" in authorize.text


def test_https_discovery_honors_forwarded_proto(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.delenv("MCP_SERVER_BASE_URL", raising=False)
    app = build_app()
    with TestClient(app) as client:
        response = client.get(
            "/.well-known/oauth-authorization-server",
            headers={
                "X-Forwarded-Proto": "https",
                "X-Forwarded-Host": "meta-mcp-prod.example.run.app",
            },
        )
    assert response.status_code == 200
    body = response.json()
    assert body["issuer"] == "https://meta-mcp-prod.example.run.app"
    assert body["token_endpoint"] == "https://meta-mcp-prod.example.run.app/token"


def test_confidential_client_auth_code_flow_with_gemini_redirect(client: TestClient) -> None:
    code = _authorize_gemini(client)
    token = client.post(
        "/token",
        data={
            "grant_type": "authorization_code",
            "code": code,
            "redirect_uri": GEMINI_REDIRECT_URI,
            "client_id": TEST_CLIENT_ID,
            "client_secret": TEST_CLIENT_SECRET,
        },
    )
    assert token.status_code == 200, token.text
    payload = token.json()
    assert payload["access_token"] == TEST_API_KEY
    assert payload["token_type"] == "Bearer"
    assert payload["refresh_token"]
    assert payload["expires_in"] > 0

    mcp = client.post(
        "/mcp",
        json=MCP_INITIALIZE,
        headers={**MCP_HEADERS, "Authorization": f"Bearer {payload['access_token']}"},
    )
    assert mcp.status_code == 200


def test_confidential_client_accepts_basic_auth(client: TestClient) -> None:
    code = _authorize_gemini(client)
    token = client.post(
        "/token",
        data={
            "grant_type": "authorization_code",
            "code": code,
            "redirect_uri": GEMINI_REDIRECT_URI,
        },
        headers={"Authorization": _basic_auth_header(TEST_CLIENT_ID, TEST_CLIENT_SECRET)},
    )
    assert token.status_code == 200, token.text
    assert token.json()["refresh_token"]


def test_invalid_client_secret_is_rejected(client: TestClient) -> None:
    code = _authorize_gemini(client)
    missing = client.post(
        "/token",
        data={
            "grant_type": "authorization_code",
            "code": code,
            "redirect_uri": GEMINI_REDIRECT_URI,
            "client_id": TEST_CLIENT_ID,
        },
    )
    assert missing.status_code == 401
    assert missing.json()["error"] == "invalid_client"

    code = _authorize_gemini(client)
    wrong = client.post(
        "/token",
        data={
            "grant_type": "authorization_code",
            "code": code,
            "redirect_uri": GEMINI_REDIRECT_URI,
            "client_id": TEST_CLIENT_ID,
            "client_secret": "definitely-wrong-secret",
        },
    )
    assert wrong.status_code == 401
    assert wrong.json()["error"] == "invalid_client"


def test_refresh_token_issuance_and_refresh_grant(client: TestClient) -> None:
    code = _authorize_gemini(client, scope="offline_access", access_type="offline")
    token = client.post(
        "/token",
        data={
            "grant_type": "authorization_code",
            "code": code,
            "redirect_uri": GEMINI_REDIRECT_URI,
            "client_id": TEST_CLIENT_ID,
            "client_secret": TEST_CLIENT_SECRET,
        },
    )
    assert token.status_code == 200, token.text
    refresh_token = token.json()["refresh_token"]

    refreshed = client.post(
        "/token",
        data={
            "grant_type": "refresh_token",
            "refresh_token": refresh_token,
            "client_id": TEST_CLIENT_ID,
            "client_secret": TEST_CLIENT_SECRET,
        },
    )
    assert refreshed.status_code == 200, refreshed.text
    payload = refreshed.json()
    assert payload["access_token"] == TEST_API_KEY
    assert payload["refresh_token"]
    assert payload["token_type"] == "Bearer"

    rejected = client.post(
        "/token",
        data={
            "grant_type": "refresh_token",
            "refresh_token": refresh_token,
            "client_id": TEST_CLIENT_ID,
            "client_secret": "wrong-secret",
        },
    )
    assert rejected.status_code == 401


def test_refresh_token_survives_new_app_instance() -> None:
    with TestClient(build_app()) as first:
        code = _authorize_gemini(first)
        token = first.post(
            "/token",
            data={
                "grant_type": "authorization_code",
                "code": code,
                "redirect_uri": GEMINI_REDIRECT_URI,
                "client_id": TEST_CLIENT_ID,
                "client_secret": TEST_CLIENT_SECRET,
            },
        )
        assert token.status_code == 200, token.text
        refresh_token = token.json()["refresh_token"]

    with TestClient(build_app()) as second:
        refreshed = second.post(
            "/token",
            data={
                "grant_type": "refresh_token",
                "refresh_token": refresh_token,
                "client_id": TEST_CLIENT_ID,
                "client_secret": TEST_CLIENT_SECRET,
            },
        )
        assert refreshed.status_code == 200, refreshed.text
        assert refreshed.json()["access_token"] == TEST_API_KEY


def test_authorization_code_exchange_survives_new_app_instance() -> None:
    with TestClient(build_app()) as first:
        code = _authorize_gemini(first)

    with TestClient(build_app()) as second:
        token = second.post(
            "/token",
            data={
                "grant_type": "authorization_code",
                "code": code,
                "redirect_uri": GEMINI_REDIRECT_URI,
                "client_id": TEST_CLIENT_ID,
                "client_secret": TEST_CLIENT_SECRET,
            },
        )
        assert token.status_code == 200, token.text
        assert token.json()["access_token"] == TEST_API_KEY
        assert token.json()["refresh_token"]


def test_authorization_code_replay_on_new_instance_is_rejected() -> None:
    with TestClient(build_app()) as first:
        code = _authorize_gemini(first)
        token = first.post(
            "/token",
            data={
                "grant_type": "authorization_code",
                "code": code,
                "redirect_uri": GEMINI_REDIRECT_URI,
                "client_id": TEST_CLIENT_ID,
                "client_secret": TEST_CLIENT_SECRET,
            },
        )
        assert token.status_code == 200, token.text

    # A second instance shares no process memory with the first; only the
    # shared single-use store can stop this replay.
    with TestClient(build_app()) as second:
        replay = second.post(
            "/token",
            data={
                "grant_type": "authorization_code",
                "code": code,
                "redirect_uri": GEMINI_REDIRECT_URI,
                "client_id": TEST_CLIENT_ID,
                "client_secret": TEST_CLIENT_SECRET,
            },
        )
        assert replay.status_code == 400, replay.text
        assert replay.json()["error"] == "invalid_grant"
        assert "access_token" not in replay.json()


def test_confidential_code_fails_closed_without_shared_store(
    client: TestClient, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.delenv("OAUTH_DYNAMODB_TABLE", raising=False)
    code = _authorize_gemini(client)
    token = client.post(
        "/token",
        data={
            "grant_type": "authorization_code",
            "code": code,
            "redirect_uri": GEMINI_REDIRECT_URI,
            "client_id": TEST_CLIENT_ID,
            "client_secret": TEST_CLIENT_SECRET,
        },
    )
    assert token.status_code == 400, token.text
    assert token.json()["error"] == "invalid_grant"
    assert "access_token" not in token.json()


def test_failed_client_auth_does_not_burn_code(client: TestClient) -> None:
    code = _authorize_gemini(client)
    wrong = client.post(
        "/token",
        data={
            "grant_type": "authorization_code",
            "code": code,
            "redirect_uri": GEMINI_REDIRECT_URI,
            "client_id": TEST_CLIENT_ID,
            "client_secret": "definitely-wrong-secret",
        },
    )
    assert wrong.status_code == 401

    token = client.post(
        "/token",
        data={
            "grant_type": "authorization_code",
            "code": code,
            "redirect_uri": GEMINI_REDIRECT_URI,
            "client_id": TEST_CLIENT_ID,
            "client_secret": TEST_CLIENT_SECRET,
        },
    )
    assert token.status_code == 200, token.text
    assert token.json()["access_token"] == TEST_API_KEY


def test_pkce_public_client_flow_still_works(client: TestClient) -> None:
    verifier, challenge = _pkce_pair()
    redirect_uri = "https://claude.ai/api/mcp/auth_callback"
    authorize = client.post(
        "/authorize",
        data={
            "response_type": "code",
            "client_id": "claude.ai",
            "redirect_uri": redirect_uri,
            "code_challenge": challenge,
            "code_challenge_method": "S256",
            "state": "claude-state",
            "api_key": TEST_API_KEY,
        },
        follow_redirects=False,
    )
    assert authorize.status_code == 302, authorize.text
    code = parse_qs(urlparse(authorize.headers["location"]).query)["code"][0]

    token = client.post(
        "/token",
        data={
            "grant_type": "authorization_code",
            "code": code,
            "code_verifier": verifier,
            "redirect_uri": redirect_uri,
            "client_id": "claude.ai",
        },
    )
    assert token.status_code == 200, token.text
    assert token.json()["access_token"] == TEST_API_KEY


def test_mcp_lifespan_startup(client: TestClient) -> None:
    health = client.get("/")
    assert health.status_code == 200
    assert health.json()["status"] == "ok"

    response = client.post(
        "/mcp",
        json=MCP_INITIALIZE,
        headers={**MCP_HEADERS, "Authorization": f"Bearer {TEST_API_KEY}"},
    )
    assert response.status_code == 200, response.text
    assert "StreamableHTTPSessionManager task group was not initialized" not in response.text
    assert "protocolVersion" in response.text
