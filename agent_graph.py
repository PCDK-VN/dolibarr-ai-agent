"""Graph workflow (LangGraph): điều tra và phản hồi support ticket Dolibarr.

Mọi lời gọi Dolibarr tool trong các node đều đi qua Harness Gatekeeper được
tiêm qua ``config["configurable"]["tool_executor"]`` (hoặc ``set_tool_executor``),
không giải nén trực tiếp tham số thô từ LLM.
"""

from __future__ import annotations

import asyncio
import inspect
import json
import logging
import os
from pathlib import Path
from typing import Any, Awaitable, Callable, Dict, Literal, Mapping, Optional, TypedDict

from dotenv import load_dotenv
from langchain_core.runnables import RunnableConfig
from langgraph.checkpoint.memory import MemorySaver
from langgraph.graph import END, START, StateGraph
from pydantic import BaseModel, ConfigDict, Field, ValidationError

import dolibarr_tools

load_dotenv(Path(__file__).resolve().parent / ".env")

logger = logging.getLogger(__name__)
DEFAULT_MODEL = "gemini-3.5-flash-lite"
FALLBACK_MODELS = (
    "gemini-3.5-flash-lite",
    "gemini-4-hydrogen",
    "gemini-3.8-flash",
)

GraphToolExecutor = Callable[
    [str, Mapping[str, Any], bool],
    Awaitable[Mapping[str, Any]] | Mapping[str, Any],
]
LLMFactory = Callable[[], Any]


class AgentState(TypedDict):
    """Trạng thái bắt buộc của workflow xử lý support ticket."""

    ticket_id: int
    ticket_content: str
    related_context: Dict[str, Any]
    draft_reply: str
    user_approved: bool


class ListInvoicesArgs(BaseModel):
    """Schema Pydantic v2 chuẩn hóa tham số cho tool list_invoices."""

    model_config = ConfigDict(extra="forbid")
    limit: int = Field(default=5, ge=1, le=100, description="Số lượng hóa đơn gần nhất (1-100).")


class GetStockArgs(BaseModel):
    """Schema Pydantic v2 chuẩn hóa tham số cho tool get_stock."""

    model_config = ConfigDict(extra="forbid")
    product_query: str = Field(
        default="",
        max_length=256,
        description="Tên hoặc mã sản phẩm cần tra cứu tồn kho.",
    )


_INVESTIGATE_ARG_MODELS: Dict[str, type[BaseModel]] = {
    "list_invoices": ListInvoicesArgs,
    "get_stock": GetStockArgs,
}

_INVESTIGATE_TOOL_SPECS = [
    {
        "type": "function",
        "function": {
            "name": "list_invoices",
            "description": "Lấy danh sách các hóa đơn bán hàng gần nhất kèm trạng thái thanh toán.",
            "parameters": ListInvoicesArgs.model_json_schema(),
        },
    },
    {
        "type": "function",
        "function": {
            "name": "get_stock",
            "description": "Tra cứu danh sách sản phẩm, giá bán và số lượng tồn kho.",
            "parameters": GetStockArgs.model_json_schema(),
        },
    },
]

_STANDALONE_READ_TOOLS: Dict[str, Callable[..., Any]] = {
    "get_ticket_by_id": dolibarr_tools.get_ticket_by_id,
    "list_invoices": dolibarr_tools.list_invoices,
    "get_stock": dolibarr_tools.get_stock,
}
_STANDALONE_WRITE_TOOLS: Dict[str, Callable[..., Any]] = {
    "reply_ticket": dolibarr_tools.reply_ticket,
}

_tool_executor: Optional[GraphToolExecutor] = None
_llm_factory: Optional[LLMFactory] = None


def set_tool_executor(executor: Optional[GraphToolExecutor]) -> None:
    """Tiêm Harness Gatekeeper executor vào Graph (dùng bởi Harness hoặc test)."""
    global _tool_executor
    _tool_executor = executor


def set_llm_factory(factory: Optional[LLMFactory]) -> None:
    """Tiêm factory tạo LLM (phục vụ unit test / mock mà không cần gọi API thật)."""
    global _llm_factory
    _llm_factory = factory


def _json(value: Any) -> Any:
    if not isinstance(value, str):
        return value
    try:
        return json.loads(value)
    except (TypeError, ValueError):
        return value


def _has_error(value: Any) -> bool:
    parsed = _json(value)
    return isinstance(parsed, Mapping) and bool(parsed.get("error"))


def _validate_signature_args(
    func: Callable[..., Any], arguments: Mapping[str, Any]
) -> Dict[str, Any]:
    """Lọc và xác thực chặt tham số theo inspect.signature (chế độ fallback độc lập)."""
    if not isinstance(arguments, Mapping):
        raise ValueError("Tham số tool phải là dict hợp lệ.")
    params = inspect.signature(func).parameters
    unknown = set(arguments) - set(params)
    if unknown:
        raise ValueError(f"Tham số không được phép: {sorted(unknown)}.")
    missing = [
        name
        for name, param in params.items()
        if param.default is inspect.Parameter.empty
        and param.kind
        in (inspect.Parameter.POSITIONAL_ONLY, inspect.Parameter.POSITIONAL_OR_KEYWORD)
        and name not in arguments
    ]
    if missing:
        raise ValueError(f"Thiếu tham số bắt buộc: {missing}.")
    if any(isinstance(v, str) and len(v) > 4000 for v in arguments.values()):
        raise ValueError("Tham số văn bản vượt quá giới hạn 4000 ký tự.")
    return dict(arguments)


async def _default_tool_executor(
    tool_name: str,
    arguments: Mapping[str, Any],
    allow_write: bool = False,
) -> Dict[str, Any]:
    """Fallback an toàn khi chạy Graph độc lập ngoài Harness (vẫn ép allowlist & signature)."""
    if tool_name.lower().startswith("delete"):
        return {
            "status": "blocked",
            "blocked": True,
            "error": "Mọi thao tác DELETE đều bị cấm.",
        }
    if tool_name in _STANDALONE_READ_TOOLS:
        func = _STANDALONE_READ_TOOLS[tool_name]
    elif tool_name in _STANDALONE_WRITE_TOOLS:
        if not allow_write:
            return {
                "status": "pending_confirmation",
                "requires_confirmation": True,
                "error": "Thao tác ghi chưa được phê duyệt HITL.",
            }
        func = _STANDALONE_WRITE_TOOLS[tool_name]
    else:
        return {
            "status": "blocked",
            "blocked": True,
            "error": f"Tool không nằm trong allowlist của Graph: {tool_name}.",
        }

    try:
        safe_args = _validate_signature_args(func, arguments)
        result = await asyncio.to_thread(func, **safe_args)
    except ValueError as exc:
        return {"status": "error", "error": str(exc)}
    except Exception as exc:  # noqa: BLE001
        logger.exception("Standalone tool execution failed: %s", tool_name)
        return {"status": "error", "error": f"Lỗi khi thực thi tool {tool_name}: {exc}"}
    return {"status": "ok", "data": result}


async def _call_tool(
    config: Optional[RunnableConfig],
    tool_name: str,
    arguments: Mapping[str, Any],
    *,
    allow_write: bool = False,
) -> Dict[str, Any]:
    """Thực thi tool qua Harness Gatekeeper từ config hoặc module executor."""
    configurable = (config or {}).get("configurable", {}) if isinstance(config, Mapping) else {}
    executor = configurable.get("tool_executor") or _tool_executor or _default_tool_executor
    result = executor(tool_name, dict(arguments), allow_write)
    if inspect.isawaitable(result):
        result = await result
    if isinstance(result, Mapping):
        return dict(result)
    return {"status": "ok", "data": result}


def _candidate_models(preferred: str) -> list[str]:
    ordered: list[str] = []
    for name in (preferred, *FALLBACK_MODELS):
        cleaned = (name or "").strip()
        if cleaned and cleaned not in ordered:
            ordered.append(cleaned)
    return ordered


def _is_fallback_eligible(exc: Exception) -> bool:
    upper = str(exc).upper()
    return any(
        marker in upper
        for marker in ("404", "NOT_FOUND", "429", "RESOURCE_EXHAUSTED", "503", "UNAVAILABLE")
    )


def _get_llm(model_override: Optional[str] = None) -> Any:
    """Khởi tạo Gemini khi node thực sự chạy, đọc GEMINI_MODEL từ .env."""
    if _llm_factory is not None:
        return _llm_factory()
    try:
        from langchain_google_genai import ChatGoogleGenerativeAI
    except ImportError as exc:
        raise RuntimeError(
            "Chưa cài dependency: pip install langgraph langchain-google-genai"
        ) from exc
    api_key = os.getenv("GEMINI_API_KEY", "").strip()
    if not api_key:
        raise RuntimeError("Chưa cấu hình GEMINI_API_KEY.")
    model = (model_override or os.getenv("GEMINI_MODEL", DEFAULT_MODEL)).strip() or DEFAULT_MODEL
    return ChatGoogleGenerativeAI(
        model=model,
        google_api_key=api_key,
        temperature=0.2,
    )


async def _invoke_llm(llm: Any, messages: Any) -> Any:
    """Gọi LLM bất đồng bộ nếu hỗ trợ ainvoke, fallback sang asyncio.to_thread."""
    ainvoke = getattr(llm, "ainvoke", None)
    if callable(ainvoke):
        return await ainvoke(messages)
    return await asyncio.to_thread(llm.invoke, messages)


async def _invoke_llm_with_fallback(messages: Any, *, tools: Optional[list[Any]] = None) -> Any:
    """Gọi LLM kèm fallback model tự động khi gặp 404/429/503 (giữ nguyên factory khi mock)."""
    if _llm_factory is not None:
        llm = _llm_factory()
        if tools is not None:
            llm = llm.bind_tools(tools)
        return await _invoke_llm(llm, messages)

    preferred = os.getenv("GEMINI_MODEL", DEFAULT_MODEL).strip() or DEFAULT_MODEL
    candidates = _candidate_models(preferred)
    last_exc: Optional[Exception] = None
    for idx, model_name in enumerate(candidates):
        try:
            llm = _get_llm(model_override=model_name)
            if tools is not None:
                llm = llm.bind_tools(tools)
            return await _invoke_llm(llm, messages)
        except Exception as exc:  # noqa: BLE001
            last_exc = exc
            if idx + 1 < len(candidates) and _is_fallback_eligible(exc):
                logger.warning(
                    "LangGraph model %s lỗi, tự chuyển sang %s.",
                    model_name,
                    candidates[idx + 1],
                )
                continue
            raise
    assert last_exc is not None
    raise last_exc


def _text(message: Any) -> str:
    content = getattr(message, "content", "")
    if isinstance(content, list):
        return " ".join(
            str(item.get("text", "")) if isinstance(item, Mapping) else str(item)
            for item in content
        )
    return str(content)


async def fetch_ticket_node(
    state: AgentState, config: RunnableConfig
) -> Dict[str, Any]:
    """Lấy trực tiếp chi tiết ticket theo ID qua GET /tickets/{ticket_id} thông qua Gatekeeper."""
    outcome = await _call_tool(
        config,
        "get_ticket_by_id",
        {"ticket_id": state["ticket_id"]},
        allow_write=False,
    )
    if outcome.get("status") != "ok":
        err = outcome.get("error") or outcome.get("message") or "Không thể lấy thông tin ticket."
        return {"ticket_content": f"Lỗi khi lấy ticket: {err}"}

    raw = outcome.get("data")
    if _has_error(raw):
        return {"ticket_content": f"Lỗi khi lấy ticket: {raw}"}
    ticket = _json(raw)
    if not isinstance(ticket, Mapping):
        return {"ticket_content": f"Không tìm thấy dữ liệu hợp lệ cho ticket ID {state['ticket_id']}."}
    return {"ticket_content": json.dumps(ticket, ensure_ascii=False)}


async def investigate_node(
    state: AgentState, config: RunnableConfig
) -> Dict[str, Any]:
    """LLM chọn tool điều tra (hóa đơn hoặc tồn kho); mọi tham số đều qua Pydantic v2 + Gatekeeper."""
    from langchain_core.messages import HumanMessage

    prompt = (
        "Phân tích ticket. Nếu cần thanh toán/hóa đơn, gọi list_invoices(limit=5). "
        "Nếu cần sản phẩm/tồn kho, gọi get_stock(product_query=...). Chỉ gọi "
        "một tool phù hợp; nếu không cần thì không gọi tool.\n\nTicket:\n"
        f"{state['ticket_content']}"
    )
    response = await _invoke_llm_with_fallback(
        [HumanMessage(content=prompt)],
        tools=_INVESTIGATE_TOOL_SPECS,
    )
    context: Dict[str, Any] = {"analysis": _text(response)}
    calls = getattr(response, "tool_calls", []) or []
    if calls:
        call = calls[0]
        name = str(call.get("name") or "")
        raw_args = call.get("args") or {}
        arg_model = _INVESTIGATE_ARG_MODELS.get(name)
        if arg_model is None:
            context.update({"source": name, "error": f"Tool không được phép trong bước điều tra: {name}"})
            return {"related_context": context}
        if not isinstance(raw_args, Mapping):
            context.update({"source": name, "error": "Tham số tool do LLM sinh không hợp lệ."})
            return {"related_context": context}
        try:
            validated_args = arg_model.model_validate(dict(raw_args)).model_dump()
        except ValidationError as exc:
            context.update({"source": name, "error": f"Tham số tool không hợp lệ: {exc.errors()}"})
            return {"related_context": context}

        outcome = await _call_tool(config, name, validated_args, allow_write=False)
        if outcome.get("status") != "ok":
            context.update(
                {
                    "source": name,
                    "error": outcome.get("error") or outcome.get("message") or "Tool bị từ chối.",
                }
            )
        else:
            context.update({"source": name, "data": _json(outcome.get("data"))})
    return {"related_context": context}


async def draft_node(state: AgentState) -> Dict[str, Any]:
    """LLM tạo bản nháp phản hồi tiếng Việt dựa trên ticket và context điều tra."""
    from langchain_core.messages import HumanMessage

    prompt = (
        "Viết phản hồi ticket bằng tiếng Việt, lịch sự, cụ thể và không bịa dữ liệu. "
        "Chỉ trả về nội dung phản hồi.\n\nTicket:\n"
        f"{state['ticket_content']}\n\nContext:\n"
        f"{json.dumps(state['related_context'], ensure_ascii=False)}"
    )
    response = await _invoke_llm_with_fallback([HumanMessage(content=prompt)])
    return {"draft_reply": _text(response).strip()}


async def human_approval_node(state: AgentState) -> Dict[str, Any]:
    """Accountability Edge: chỉ cho phép đi tiếp khi state đã được phê duyệt."""
    return {"user_approved": state.get("user_approved") is True}


async def execute_reply_node(
    state: AgentState, config: RunnableConfig
) -> Dict[str, Any]:
    """Gọi POST reply_ticket qua Harness Gatekeeper sau khi đã được phê duyệt HITL."""
    if state.get("user_approved") is not True:
        return {"related_context": {**state["related_context"], "error": "Chưa được duyệt."}}

    outcome = await _call_tool(
        config,
        "reply_ticket",
        {"ticket_id": state["ticket_id"], "message": state["draft_reply"]},
        allow_write=True,
    )
    if outcome.get("status") != "ok":
        return {
            "related_context": {
                **state["related_context"],
                "reply_status": outcome.get("status", "error"),
                "error": outcome.get("error") or outcome.get("message") or "Không thể gửi phản hồi.",
            }
        }

    return {
        "related_context": {
            **state["related_context"],
            "reply_status": "ok",
            "reply_result": _json(outcome.get("data")),
        }
    }


def _approval_route(state: AgentState) -> Literal["execute_reply", "__end__"]:
    return "execute_reply" if state.get("user_approved") is True else END


def _build_graph() -> Any:
    workflow = StateGraph(AgentState)
    workflow.add_node("fetch_ticket", fetch_ticket_node)
    workflow.add_node("investigate", investigate_node)
    workflow.add_node("draft", draft_node)
    workflow.add_node("human_approval", human_approval_node)
    workflow.add_node("execute_reply", execute_reply_node)
    workflow.add_edge(START, "fetch_ticket")
    workflow.add_edge("fetch_ticket", "investigate")
    workflow.add_edge("investigate", "draft")
    workflow.add_edge("draft", "human_approval")
    workflow.add_conditional_edges(
        "human_approval",
        _approval_route,
        {"execute_reply": "execute_reply", END: END},
    )
    workflow.add_edge("execute_reply", END)
    return workflow.compile(
        checkpointer=MemorySaver(),
        interrupt_before=["human_approval"],
    )


ticket_graph = _build_graph()
graph = ticket_graph

__all__ = [
    "AgentState",
    "DEFAULT_MODEL",
    "GraphToolExecutor",
    "graph",
    "set_llm_factory",
    "set_tool_executor",
    "ticket_graph",
]
