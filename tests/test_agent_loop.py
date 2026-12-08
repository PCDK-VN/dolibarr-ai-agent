"""Unit & integration tests cho agent_loop.py (tách lớp AST, retry cap 3 lần, HITL halt)."""

from __future__ import annotations

import ast
import asyncio
import json
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

import agent_loop
import dolibarr_tools


class FakeCall:
    def __init__(self, name: str, args: dict | None = None):
        self.name = name
        self.args = args or {}


class FakeResponse:
    def __init__(self, text: str = "", calls: list | None = None):
        self.text = text
        self.function_calls = calls or []
        self.candidates = []


class FakeGenAIClient:
    def __init__(self, responses: list[FakeResponse]):
        self._responses = list(responses)
        self.generate_calls = 0
        self.captured_contents: list = []
        self.aio = SimpleNamespace(
            models=SimpleNamespace(generate_content=self._generate),
            aclose=self._aclose,
        )

    async def _generate(self, **kwargs):
        self.generate_calls += 1
        contents = kwargs.get("contents", [])
        self.captured_contents.append(list(contents))
        for item in contents:
            role = getattr(item, "role", None)
            if role is not None:
                assert role in ("user", "model"), f"Invalid Gemini role: {role!r}"
        return self._responses.pop(0)

    async def _aclose(self):
        return None


def test_agent_loop_never_imports_dolibarr_tools():
    """Bảo đảm cứng kiến trúc 3 tầng: agent_loop.py không import dolibarr_tools."""
    source_path = Path(__file__).resolve().parent.parent / "agent_loop.py"
    tree = ast.parse(source_path.read_text(encoding="utf-8"))
    imported_modules = set()
    for node in ast.walk(tree):
        if isinstance(node, ast.Import):
            imported_modules.update(alias.name.split(".")[0] for alias in node.names)
        elif isinstance(node, ast.ImportFrom) and node.module:
            imported_modules.add(node.module.split(".")[0])

    assert "dolibarr_tools" not in imported_modules


def test_react_loop_stops_after_max_3_failed_attempts():
    fake_client = FakeGenAIClient(
        [
            FakeResponse(calls=[FakeCall("get_stock", {"bad": 1})]),
            FakeResponse(calls=[FakeCall("get_stock", {"bad": 2})]),
            FakeResponse(calls=[FakeCall("get_stock", {"bad": 3})]),
            FakeResponse(text="Không bao giờ được gọi tới lượt 4"),
        ]
    )
    executed = []

    async def failing_gatekeeper(name, args):
        executed.append((name, dict(args)))
        return {"status": "error", "http_status": 422, "error": "Tham số không hợp lệ"}

    result = asyncio.run(
        agent_loop.process_chat_message(
            "Kiểm tra tồn kho",
            tool_executor=failing_gatekeeper,
            client=fake_client,
        )
    )

    assert result["status"] == "error"
    assert result["requires_confirmation"] is False
    assert "3 lần thử tool" in result["message"]
    assert len(executed) == 3
    assert fake_client.generate_calls == 3


def test_react_loop_halts_immediately_on_write_hitl_interception():
    fake_client = FakeGenAIClient(
        [
            FakeResponse(
                calls=[FakeCall("reply_ticket", {"ticket_id": 8, "message": "Đã xử lý xong."})]
            ),
            FakeResponse(text="Không được gọi lượt LLM tiếp theo sau khi bị HITL chặn"),
        ]
    )

    async def hitl_gatekeeper(name, args):
        return {
            "status": "pending_confirmation",
            "requires_confirmation": True,
            "message": "Vui lòng xác nhận thao tác trước khi ghi dữ liệu vào Dolibarr.",
            "action_summary": {"tool": name, "arguments": dict(args)},
        }

    result = asyncio.run(
        agent_loop.process_chat_message(
            "Trả lời ticket 8",
            tool_executor=hitl_gatekeeper,
            client=fake_client,
        )
    )

    assert result["status"] == "pending_confirmation"
    assert result["requires_confirmation"] is True
    assert result["action_summary"]["tool"] == "reply_ticket"
    assert fake_client.generate_calls == 1


def test_react_loop_halts_immediately_on_rbac_block_without_retry():
    fake_client = FakeGenAIClient(
        [
            FakeResponse(calls=[FakeCall("delete_order", {"order_id": 1})]),
            FakeResponse(text="Không được gọi lại"),
        ]
    )

    async def blocking_gatekeeper(name, args):
        return {
            "status": "blocked",
            "blocked": True,
            "http_status": 403,
            "error": "Mọi thao tác DELETE đều bị Harness Gatekeeper cấm.",
        }

    result = asyncio.run(
        agent_loop.process_chat_message(
            "Xóa đơn hàng",
            tool_executor=blocking_gatekeeper,
            client=fake_client,
        )
    )

    assert result["status"] == "blocked"
    assert result["http_status"] == 403
    assert fake_client.generate_calls == 1


def test_chat_endpoint_routes_through_real_react_loop_and_self_corrects(client):
    fake_client = FakeGenAIClient(
        [
            FakeResponse(calls=[FakeCall("get_stock", {"wrong_param": "iPhone"})]),
            FakeResponse(calls=[FakeCall("get_stock", {"product_query": "iPhone"})]),
            FakeResponse(text="Hiện kho còn 15 sản phẩm iPhone."),
        ]
    )

    with patch.object(
        dolibarr_tools,
        "get_stock",
        return_value=json.dumps([{"name": "iPhone 16", "stock": 15}], ensure_ascii=False),
    ), patch.object(agent_loop, "_create_genai_client", return_value=fake_client):
        resp = client.post(
            "/api/chat",
            json={"message": "Tồn kho iPhone", "user_id": "u1", "session_id": "s-react"},
        )

    assert resp.status_code == 200
    body = resp.json()
    assert body["status"] == "success"
    assert "15" in body["message"]
    assert fake_client.generate_calls == 3


def test_react_loop_auto_fallbacks_when_primary_model_returns_404(monkeypatch):
    monkeypatch.setenv("GEMINI_MODEL", "gemini-2.5-flash")
    called_models = []

    class FallbackClient:
        def __init__(self):
            self.aio = SimpleNamespace(
                models=SimpleNamespace(generate_content=self._generate),
                aclose=self._aclose,
            )

        async def _generate(self, **kwargs):
            model = kwargs["model"]
            called_models.append(model)
            if model == "gemini-2.5-flash":
                raise RuntimeError("404 NOT_FOUND: model no longer available")
            return FakeResponse(text="Phản hồi thành công từ model dự phòng.")

        async def _aclose(self):
            return None

    result = asyncio.run(
        agent_loop.process_chat_message(
            "Xin chào",
            tool_executor=None,
            client=FallbackClient(),
        )
    )
    assert result["status"] == "success"
    assert "model dự phòng" in result["message"]
    assert called_models == ["gemini-2.5-flash", "gemini-3.5-flash-lite"]
