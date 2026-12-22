"""Shared pytest fixtures for MCP OAuth and server template tests."""

from __future__ import annotations

import os

import pytest


TEST_API_KEY = "test-mcp-api-key-value"
TEST_CLIENT_ID = "gemini-team-mcp-client"
TEST_CLIENT_SECRET = "gemini-team-mcp-secret"
TEST_BASE_URL = "https://meta-mcp.example.com"
GEMINI_REDIRECT_URI = "https://vertexaisearch.cloud.google.com/oauth-redirect"


@pytest.fixture(autouse=True)
def oauth_env(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("MCP_API_KEY", TEST_API_KEY)
    monkeypatch.setenv("OAUTH_CLIENT_ID", TEST_CLIENT_ID)
    monkeypatch.setenv("OAUTH_CLIENT_SECRET", TEST_CLIENT_SECRET)
    monkeypatch.setenv("MCP_SERVER_BASE_URL", TEST_BASE_URL)
    monkeypatch.delenv("OAUTH_DYNAMODB_TABLE", raising=False)
    monkeypatch.delenv("OAUTH_ALLOWED_REDIRECT_ORIGINS", raising=False)
    # Keep Secret Manager lookups from running during unit tests.
    os.environ.setdefault("GOOGLE_CLOUD_PROJECT", "ghlpest-controlv2")
