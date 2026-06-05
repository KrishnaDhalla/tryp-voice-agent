"""Smoke test for the /health endpoint."""

from __future__ import annotations

from fastapi.testclient import TestClient

from main import app


client = TestClient(app)


def test_health_returns_expected_shape():
    response = client.get("/health")
    assert response.status_code == 200

    body = response.json()
    assert body["status"] == "ok"
    assert body["service"] == "tryp-voice-support"
    assert isinstance(body["db_configured"], bool)
    assert isinstance(body["llm_configured"], bool)
