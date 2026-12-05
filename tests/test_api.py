"""Тесты API: health, виджет, chat, approval, админ (TestClient, без сети)."""
from __future__ import annotations

import pytest
from fastapi.testclient import TestClient

from app.main import app
from tests.conftest import FakeLLM

SESSION = "api-test-session-01"


@pytest.fixture
def client(tmp_path, monkeypatch, profile):
    monkeypatch.setenv("DB_PATH", str(tmp_path / "api.db"))
    monkeypatch.setenv("ACTIVE_TENANT", "studio")
    monkeypatch.setenv("MCP_TOKEN_STUDIO", "")
    monkeypatch.setenv("MCP_TOKEN_SCHOOL", "")
    monkeypatch.setenv("LLM_MODEL", "")
    monkeypatch.setenv("LLM_MODEL_FALLBACK", "")
    monkeypatch.setenv("ADMIN_TOKEN", "test-admin")
    with TestClient(app) as c:
        yield c


def test_health(client):
    r = client.get("/api/health")
    assert r.status_code == 200
    assert r.json() == {"status": "ok", "service": "prodli"}
    assert client.get("/healthz").status_code == 200


def test_root_serves_widget(client):
    r = client.get("/")
    assert r.status_code == 200
    assert "Продли" in r.text
    assert "widget.js" in r.text


def test_state_unknown_session(client):
    r = client.get("/api/state", params={"session_id": "no-such-session"})
    assert r.status_code == 200
    body = r.json()
    assert body["subscriber"] is None
    assert body["tenant"] == "studio"


def test_chat_without_llm_is_503(client):
    client.app.state.deps.llm = None
    r = client.post("/api/chat", json={"session_id": SESSION,
                                       "message": "привет"})
    assert r.status_code == 503


def test_chat_with_llm_creates_subscriber(client):
    client.app.state.deps.llm = FakeLLM([
        {"role": "assistant", "content": "Здравствуйте!", "tool_calls": []}])
    r = client.post("/api/chat", json={"session_id": SESSION,
                                       "message": "привет"})
    assert r.status_code == 200
    body = r.json()
    assert body["reply"] == "Здравствуйте!"
    state = client.get("/api/state",
                       params={"session_id": SESSION}).json()
    assert state["subscriber"] is not None


def test_chat_rate_limit(client):
    client.app.state.deps.llm = FakeLLM([
        {"role": "assistant", "content": "ок", "tool_calls": []}] * 30)
    last = None
    for _ in range(25):
        last = client.post("/api/chat", json={"session_id": SESSION,
                                              "message": "ещё раз"})
    assert last.status_code == 429


def test_chat_validation(client):
    r = client.post("/api/chat", json={"session_id": "short", "message": "x"})
    assert r.status_code == 422


def test_approve_requires_session_header(client):
    r = client.post("/api/approve", json={"approval_id": 1,
                                          "decision": "approve",
                                          "args_hash": "abc"})
    assert r.status_code == 400


def test_admin_requires_token(client):
    assert client.get("/api/admin/metrics").status_code == 403
    r = client.get("/api/admin/metrics",
                   headers={"X-Admin-Token": "test-admin"})
    assert r.status_code == 200
    assert "mcp_calls" in r.json()


def test_admin_tenants_and_tools(client):
    headers = {"X-Admin-Token": "test-admin"}
    r = client.get("/api/admin/tenants", headers=headers)
    assert r.status_code == 200
    tenants = {t["id"]: t for t in r.json()}
    assert "studio" in tenants and tenants["studio"]["active"]
    assert tenants["studio"]["tariffs"][0]["amount"] == "399.00"
    r = client.get("/api/admin/mcp/tools", headers=headers)
    assert r.status_code == 200
    assert r.json() == []  # MCP не подключён в тесте
