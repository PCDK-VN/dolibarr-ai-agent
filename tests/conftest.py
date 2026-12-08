"""Cấu hình fixture dùng chung cho bộ kiểm thử pytest (hoàn toàn mock, không gọi mạng thật)."""

from __future__ import annotations

import sys
from pathlib import Path

import pytest
from fastapi.testclient import TestClient

ROOT_DIR = Path(__file__).resolve().parent.parent
if str(ROOT_DIR) not in sys.path:
    sys.path.insert(0, str(ROOT_DIR))

import agent_graph  # noqa: E402
import harness_service  # noqa: E402


@pytest.fixture(autouse=True)
def isolated_runtime_state(monkeypatch: pytest.MonkeyPatch, tmp_path: Path):
    """Cô lập biến môi trường, SQLite HITL DB, audit log và LangGraph checkpointer giữa mỗi test."""
    monkeypatch.setenv("DOLAPIKEY", "test-dolibarr-key")
    monkeypatch.setenv("DOLIBARR_BASE_URL", "http://localhost:8080/api/index.php")
    monkeypatch.setenv("GEMINI_API_KEY", "test-gemini-key")
    monkeypatch.setenv("GEMINI_MODEL", "gemini-3.5-flash-lite")
    monkeypatch.setenv("HARNESS_DB_PATH", str(tmp_path / "harness_state.db"))
    monkeypatch.setenv("AUDIT_LOG_PATH", str(tmp_path / "audit.jsonl"))
    monkeypatch.setenv("HARNESS_PENDING_TTL_SECONDS", "900")

    harness_service._PENDING_STORE.clear()
    harness_service.set_agent_loop(harness_service.ReActAgentLoop())
    harness_service.set_ticket_graph(agent_graph._build_graph())
    agent_graph.set_llm_factory(None)
    agent_graph.set_tool_executor(harness_service._default_graph_gatekeeper)

    yield

    harness_service._PENDING_STORE.clear()
    harness_service.set_agent_loop(harness_service.ReActAgentLoop())
    harness_service.set_ticket_graph(agent_graph._build_graph())
    agent_graph.set_llm_factory(None)
    agent_graph.set_tool_executor(harness_service._default_graph_gatekeeper)


@pytest.fixture()
def client() -> TestClient:
    """FastAPI TestClient cho harness_service.app."""
    return TestClient(harness_service.app)
