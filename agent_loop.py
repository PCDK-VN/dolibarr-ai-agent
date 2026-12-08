"""Loop ReAct cho trợ lý AI tích hợp Dolibarr.

Module này chỉ chịu trách nhiệm suy luận, lập kế hoạch và vòng lặp ReAct qua
SDK ``google-genai``. Module KHÔNG import hoặc gọi trực tiếp ``dolibarr_tools``;
mọi lời gọi tool đều phải đi qua callback Harness Gatekeeper được tiêm vào.
"""

from __future__ import annotations

import inspect
import json
import logging
import os
from pathlib import Path
from typing import Any, Awaitable, Callable, Dict, List, Mapping, Optional, Tuple

from dotenv import load_dotenv

load_dotenv(Path(__file__).resolve().parent / ".env")

logger = logging.getLogger(__name__)
MAX_TOOL_RETRIES = 3
MAX_LOOP_TURNS = 12
DEFAULT_MODEL = "gemini-3.5-flash-lite"
FALLBACK_MODELS: Tuple[str, ...] = (
    "gemini-3.5-flash-lite",
    "gemini-4-hydrogen",
    "gemini-3.8-flash",
)

ToolExecutor = Callable[
    [str, Mapping[str, Any]],
    Awaitable[Mapping[str, Any]] | Mapping[str, Any],
]

SYSTEM_INSTRUCTION = """Bạn là trợ lý Dolibarr ERP/CRM nói tiếng Việt.
Thực hiện ReAct: suy luận nội bộ, gọi tool phù hợp, quan sát kết quả, kiểm tra
kết quả rồi mới trả lời người dùng. Chỉ gọi tool khi cần dữ liệu hoặc thao tác
trên Dolibarr. Không bịa dữ liệu. Nếu observation chứa lỗi đọc dữ liệu, hãy
phân tích lỗi, sửa tham số hoặc chọn tool phù hợp và gọi lại. Không tiết lộ
chuỗi suy luận nội bộ. Sau khi có dữ liệu hợp lệ, trả lời ngắn gọn, rõ ràng
bằng tiếng Việt."""


def _load_genai() -> Tuple[Any, Any]:
    """Nạp SDK google-genai khi cần để module luôn import sạch."""
    try:
        from google import genai
        from google.genai import types
    except ImportError as exc:
        raise RuntimeError(
            "Chưa cài google-genai. Hãy chạy: pip install google-genai"
        ) from exc
    return genai, types


def _create_genai_client(api_key: str) -> Any:
    """Khởi tạo google-genai Client (tách hàm để dễ mock trong kiểm thử)."""
    genai, _ = _load_genai()
    return genai.Client(api_key=api_key)


def _build_tool_declarations(types: Any) -> List[Any]:
    """Khai báo schema tool thuần túy (không truyền Python callable để chặn AFC)."""
    declarations = [
        types.FunctionDeclaration(
            name="get_stock",
            description="Tra cứu danh sách sản phẩm, giá bán và số lượng tồn kho trong Dolibarr.",
            parameters=types.Schema(
                type=types.Type.OBJECT,
                properties={
                    "product_query": types.Schema(
                        type=types.Type.STRING,
                        description="Tên hoặc mã sản phẩm cần tìm (để trống để lấy tất cả).",
                    )
                },
            ),
        ),
        types.FunctionDeclaration(
            name="list_orders",
            description="Lấy danh sách các đơn đặt hàng gần nhất kèm trạng thái và tổng tiền.",
            parameters=types.Schema(
                type=types.Type.OBJECT,
                properties={
                    "limit": types.Schema(
                        type=types.Type.INTEGER,
                        description="Số lượng đơn hàng tối đa (1 đến 100, mặc định 5).",
                    )
                },
            ),
        ),
        types.FunctionDeclaration(
            name="list_invoices",
            description="Lấy danh sách các hóa đơn bán hàng gần nhất kèm trạng thái thanh toán.",
            parameters=types.Schema(
                type=types.Type.OBJECT,
                properties={
                    "limit": types.Schema(
                        type=types.Type.INTEGER,
                        description="Số lượng hóa đơn tối đa (1 đến 100, mặc định 5).",
                    )
                },
            ),
        ),
        types.FunctionDeclaration(
            name="get_sales_summary",
            description=(
                "Tổng hợp báo cáo doanh số ngắn gọn từ đơn hàng và hóa đơn gần nhất "
                "(tổng số đơn, tổng doanh thu total_ttc, số hóa đơn đã/chưa thanh toán)."
            ),
            parameters=types.Schema(
                type=types.Type.OBJECT,
                properties={
                    "limit": types.Schema(
                        type=types.Type.INTEGER,
                        description="Số lượng bản ghi tối đa để tổng hợp (1 đến 100, mặc định 50).",
                    )
                },
            ),
        ),
        types.FunctionDeclaration(
            name="get_tickets",
            description="Lấy danh sách các phiếu yêu cầu hỗ trợ (ticket) gần nhất từ khách hàng.",
            parameters=types.Schema(
                type=types.Type.OBJECT,
                properties={
                    "limit": types.Schema(
                        type=types.Type.INTEGER,
                        description="Số lượng ticket tối đa (1 đến 100, mặc định 5).",
                    )
                },
            ),
        ),
        types.FunctionDeclaration(
            name="get_ticket_by_id",
            description="Lấy chi tiết một support ticket cụ thể theo mã ticket_id.",
            parameters=types.Schema(
                type=types.Type.OBJECT,
                properties={
                    "ticket_id": types.Schema(
                        type=types.Type.INTEGER,
                        description="Mã ID số nguyên dương của ticket.",
                    )
                },
                required=["ticket_id"],
            ),
        ),
        types.FunctionDeclaration(
            name="reply_ticket",
            description=(
                "Đề xuất gửi phản hồi vào một support ticket (thao tác ghi, luôn cần "
                "xác nhận HITL từ người dùng qua Harness Gatekeeper)."
            ),
            parameters=types.Schema(
                type=types.Type.OBJECT,
                properties={
                    "ticket_id": types.Schema(
                        type=types.Type.INTEGER,
                        description="Mã ID số nguyên dương của ticket cần phản hồi.",
                    ),
                    "message": types.Schema(
                        type=types.Type.STRING,
                        description="Nội dung phản hồi gửi khách hàng.",
                    ),
                },
                required=["ticket_id", "message"],
            ),
        ),
    ]
    return [types.Tool(function_declarations=declarations)]


def _tool_error(result: Any) -> Optional[str]:
    """Trích thông điệp lỗi từ kết quả tool (JSON string hoặc mapping)."""
    if isinstance(result, Mapping) and result.get("error"):
        return str(result["error"])
    if not isinstance(result, str):
        return None
    try:
        decoded = json.loads(result)
    except (TypeError, ValueError):
        decoded = None
    if isinstance(decoded, Mapping) and decoded.get("error"):
        return str(decoded["error"])
    return None


def _function_calls(response: Any) -> List[Any]:
    """Lấy function calls tương thích giữa các bản SDK google-genai."""
    calls = getattr(response, "function_calls", None)
    if calls:
        return list(calls)
    extracted: List[Any] = []
    for candidate in getattr(response, "candidates", []) or []:
        content = getattr(candidate, "content", None)
        for part in getattr(content, "parts", []) or []:
            call = getattr(part, "function_call", None)
            if call is not None:
                extracted.append(call)
    return extracted


async def _invoke_gatekeeper(
    tool_executor: Optional[ToolExecutor],
    name: str,
    arguments: Mapping[str, Any],
) -> Dict[str, Any]:
    """Ủy quyền thực thi tool cho Harness Gatekeeper được tiêm vào."""
    if tool_executor is None:
        return {
            "status": "blocked",
            "blocked": True,
            "http_status": 500,
            "error": "Chưa cấu hình Harness Gatekeeper (tool_executor) cho Agent Loop.",
        }
    try:
        raw = tool_executor(name, arguments)
        if inspect.isawaitable(raw):
            raw = await raw
    except Exception as exc:  # noqa: BLE001 - trả về observation lỗi an toàn
        logger.warning("Harness Gatekeeper báo lỗi khi gọi tool %s: %s", name, exc)
        return {"status": "error", "error": f"Lỗi khi thực thi tool {name}: {exc}"}

    if isinstance(raw, Mapping):
        return dict(raw)
    return {"status": "ok", "data": raw}


def _candidate_models(preferred: str) -> List[str]:
    """Tạo danh sách model ưu tiên + dự phòng không trùng lặp."""
    ordered: List[str] = []
    for name in (preferred, *FALLBACK_MODELS):
        cleaned = (name or "").strip()
        if cleaned and cleaned not in ordered:
            ordered.append(cleaned)
    return ordered


def _extract_error_status_code(exc: Exception) -> Optional[int]:
    """Trích mã HTTP từ lỗi SDK google-genai / httpx nếu có."""
    for attr in ("code", "status_code"):
        val = getattr(exc, attr, None)
        if isinstance(val, int):
            return val
    text = str(exc)
    for code in (404, 429, 503, 500, 401, 403, 400):
        if str(code) in text:
            return code
    return None


def _is_fallback_eligible(exc: Exception) -> bool:
    """Cho phép chuyển sang model dự phòng khi gặp 404/429/503 hoặc lỗi quá tải tạm thời."""
    code = _extract_error_status_code(exc)
    if code in (404, 429, 503):
        return True
    upper = str(exc).upper()
    return any(
        marker in upper
        for marker in ("NOT_FOUND", "RESOURCE_EXHAUSTED", "UNAVAILABLE", "OVERLOADED")
    )


async def _generate_with_fallback(
    client: Any,
    candidate_models: List[str],
    contents: List[Any],
    config: Any,
) -> Tuple[Any, str]:
    """Gọi Gemini generate_content với cơ chế tự động fallback khi gặp 404/429/503."""
    last_exc: Optional[Exception] = None
    for idx, model_name in enumerate(candidate_models):
        try:
            response = await client.aio.models.generate_content(
                model=model_name,
                contents=contents,
                config=config,
            )
            return response, model_name
        except Exception as exc:  # noqa: BLE001
            last_exc = exc
            has_next = idx + 1 < len(candidate_models)
            if has_next and _is_fallback_eligible(exc):
                logger.warning(
                    "Model %s gặp lỗi (%s), tự động chuyển sang model dự phòng %s.",
                    model_name,
                    _extract_error_status_code(exc) or type(exc).__name__,
                    candidate_models[idx + 1],
                )
                continue
            raise
    assert last_exc is not None
    raise last_exc


async def process_chat_message(
    user_message: str,
    *,
    tool_executor: Optional[ToolExecutor] = None,
    user_id: str = "",
    session_id: str = "",
    client: Any = None,
) -> Dict[str, Any]:
    """Xử lý tin nhắn qua vòng ReAct và định tuyến mọi tool call qua Harness Gatekeeper.

    Returns:
        Dict có cấu trúc ổn định gồm ``status`` (``success`` | ``pending_confirmation`` |
        ``blocked`` | ``error``), ``message``, ``requires_confirmation``, ``action_summary``
        và ``data``.
    """
    del user_id, session_id  # Context nhận diện phiên đã được gắn sẵn trong tool_executor

    if not isinstance(user_message, str) or not user_message.strip():
        return {
            "status": "error",
            "message": "Tin nhắn không được để trống.",
            "requires_confirmation": False,
            "action_summary": None,
            "data": None,
        }

    _, types = _load_genai()
    owned_client = client is None
    if owned_client:
        api_key = os.getenv("GEMINI_API_KEY", "").strip()
        if not api_key:
            return {
                "status": "error",
                "message": "Chưa cấu hình GEMINI_API_KEY cho AI Agent.",
                "requires_confirmation": False,
                "action_summary": None,
                "data": None,
            }
        client = _create_genai_client(api_key)

    preferred_model = os.getenv("GEMINI_MODEL", DEFAULT_MODEL).strip() or DEFAULT_MODEL
    active_models = _candidate_models(preferred_model)
    tools = _build_tool_declarations(types)
    contents: List[Any] = [user_message.strip()]
    failed_attempts = 0
    last_data: Any = None

    try:
        for _ in range(MAX_LOOP_TURNS):
            try:
                response, active_model = await _generate_with_fallback(
                    client,
                    active_models,
                    contents,
                    types.GenerateContentConfig(
                        system_instruction=SYSTEM_INSTRUCTION,
                        tools=tools,
                        temperature=0.2,
                    ),
                )
                if active_model != active_models[0]:
                    active_models = _candidate_models(active_model)
            except Exception as exc:  # noqa: BLE001
                err_code = _extract_error_status_code(exc)
                http_status = 429 if err_code == 429 else 503 if err_code == 503 else 502
                logger.exception("Gemini API call failed in agent_loop")
                return {
                    "status": "error",
                    "http_status": http_status,
                    "message": (
                        f"Lỗi khi gọi mô hình Gemini ({type(exc).__name__}, "
                        f"code={err_code or 'unknown'}): vui lòng kiểm tra GEMINI_MODEL "
                        "hoặc thử lại sau."
                    ),
                    "requires_confirmation": False,
                    "action_summary": None,
                    "data": None,
                }
            calls = _function_calls(response)
            if not calls:
                text = (getattr(response, "text", None) or "").strip()
                return {
                    "status": "success",
                    "message": text or "Gemini không tạo được câu trả lời.",
                    "requires_confirmation": False,
                    "action_summary": None,
                    "data": last_data,
                }

            candidates = getattr(response, "candidates", []) or []
            model_content = getattr(candidates[0], "content", None) if candidates else None
            if model_content is not None:
                contents.append(model_content)

            response_parts: List[Any] = []
            for call in calls:
                name = str(getattr(call, "name", "") or "")
                arguments = getattr(call, "args", {}) or {}
                if not isinstance(arguments, Mapping):
                    arguments = {}

                gatekeeper_result = await _invoke_gatekeeper(tool_executor, name, arguments)
                status = str(gatekeeper_result.get("status", ""))

                # 1. Thao tác ghi bị Gatekeeper chặn để chờ xác nhận HITL -> dừng ngay
                if status == "pending_confirmation" or gatekeeper_result.get("requires_confirmation") is True:
                    return {
                        "status": "pending_confirmation",
                        "message": str(
                            gatekeeper_result.get("message")
                            or "Vui lòng xác nhận thao tác trước khi ghi dữ liệu vào Dolibarr."
                        ),
                        "requires_confirmation": True,
                        "action_summary": gatekeeper_result.get("action_summary"),
                        "data": None,
                    }

                # 2. Vi phạm RBAC hoặc DELETE bị chặn cứng -> không retry, dừng ngay
                if status == "blocked" or gatekeeper_result.get("blocked") is True:
                    return {
                        "status": "blocked",
                        "blocked": True,
                        "http_status": int(gatekeeper_result.get("http_status", 403)),
                        "message": str(
                            gatekeeper_result.get("error")
                            or gatekeeper_result.get("message")
                            or "Thao tác bị Harness Gatekeeper chặn vì không hợp lệ."
                        ),
                        "requires_confirmation": False,
                        "action_summary": None,
                        "data": None,
                    }

                # 3. Lỗi đọc / tham số -> đưa observation lỗi lại cho Gemini tự sửa (tối đa 3 lần)
                data = gatekeeper_result.get("data")
                error_detail = (
                    str(gatekeeper_result.get("error"))
                    if status == "error" and gatekeeper_result.get("error")
                    else _tool_error(data)
                )
                if error_detail:
                    failed_attempts += 1
                    observation = (
                        f"Tool {name} trả về lỗi: {error_detail}\n"
                        "Đây là observation lỗi. Hãy tự sửa tham số hoặc chọn tool khác rồi thử lại."
                    )
                else:
                    last_data = data
                    observation = str(data)

                response_parts.append(
                    types.Part.from_function_response(
                        name=name,
                        response={"result": observation},
                    )
                )
                if failed_attempts >= MAX_TOOL_RETRIES:
                    return {
                        "status": "error",
                        "message": (
                            f"Không thể hoàn tất yêu cầu sau {MAX_TOOL_RETRIES} lần thử tool. "
                            f"Lỗi cuối: {observation}"
                        ),
                        "requires_confirmation": False,
                        "action_summary": None,
                        "data": None,
                    }

            if response_parts:
                # Gemini API chỉ hỗ trợ role 'user' và 'model' (không dùng role 'tool')
                contents.append(types.Content(role="user", parts=response_parts))

        return {
            "status": "error",
            "message": "Loop đã đạt giới hạn số lượt xử lý mà chưa có câu trả lời cuối.",
            "requires_confirmation": False,
            "action_summary": None,
            "data": last_data,
        }
    finally:
        if owned_client:
            close = getattr(getattr(client, "aio", None), "aclose", None)
            if close is not None:
                await close()


__all__ = ["DEFAULT_MODEL", "ToolExecutor", "process_chat_message"]
