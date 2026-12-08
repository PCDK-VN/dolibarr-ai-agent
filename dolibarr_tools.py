"""Adapter HTTP đồng bộ gọi Dolibarr REST API cho các tầng Harness, Loop và Graph."""

from __future__ import annotations

import json
import os
from pathlib import Path
from typing import Any, Dict, List, Optional

import requests
from dotenv import load_dotenv

load_dotenv(Path(__file__).resolve().parent / ".env")

DEFAULT_BASE_URL = "http://localhost:8080/api/index.php"
TIMEOUT_SECONDS = 8
MAX_LIST_LIMIT = 100


def _get_api_key() -> str:
    """Đọc động DOLAPIKEY từ biến môi trường."""
    return os.getenv("DOLAPIKEY", "").strip()


def _get_base_url() -> str:
    """Đọc động DOLIBARR_BASE_URL từ biến môi trường và chuẩn hóa dấu gạch chéo cuối."""
    return os.getenv("DOLIBARR_BASE_URL", DEFAULT_BASE_URL).strip().rstrip("/")


def _validate_positive_int(value: Any, field_name: str) -> int:
    """Đảm bảo giá trị là số nguyên dương nghiêm ngặt (loại bỏ bool, chuỗi, <= 0)."""
    if isinstance(value, bool) or not isinstance(value, int) or value <= 0:
        raise ValueError(f"{field_name} phải là số nguyên dương.")
    return value


def _validate_limit(limit: Any) -> int:
    """Kiểm tra giới hạn số bản ghi hợp lệ cho các thao tác đọc."""
    validated = _validate_positive_int(limit, "limit")
    if validated > MAX_LIST_LIMIT:
        raise ValueError(f"limit không được vượt quá {MAX_LIST_LIMIT}.")
    return validated


def _safe_float(value: Any) -> float:
    """Chuyển giá trị tiền tệ từ Dolibarr sang float một cách an toàn."""
    if value is None or value == "":
        return 0.0
    try:
        return float(value)
    except (TypeError, ValueError):
        return 0.0


def _is_paid_invoice(invoice: Dict[str, Any]) -> bool:
    """Xác định hóa đơn đã thanh toán theo cờ paye của Dolibarr."""
    paye = invoice.get("paye")
    if isinstance(paye, bool):
        return paye
    return str(paye).strip() == "1"


def _get_headers(api_key: str) -> Dict[str, str]:
    return {
        "DOLAPIKEY": api_key,
        "Accept": "application/json",
        "Content-Type": "application/json",
    }


def _make_request(
    method: str,
    endpoint: str,
    params: Optional[Dict[str, Any]] = None,
    data: Optional[Dict[str, Any]] = None,
) -> Any:
    """Hàm lõi gọi HTTP request có kiểm tra cấu hình, bắt lỗi kết nối và timeout an toàn."""
    api_key = _get_api_key()
    if not api_key:
        return {"error": "Chưa cấu hình biến môi trường DOLAPIKEY."}

    url = f"{_get_base_url()}{endpoint}"
    headers = _get_headers(api_key)
    method_upper = method.upper()
    try:
        if method_upper == "GET":
            response = requests.get(url, headers=headers, params=params, timeout=TIMEOUT_SECONDS)
        elif method_upper == "POST":
            response = requests.post(url, headers=headers, json=data, timeout=TIMEOUT_SECONDS)
        elif method_upper == "PUT":
            response = requests.put(url, headers=headers, json=data, timeout=TIMEOUT_SECONDS)
        else:
            return {"error": f"Phương thức HTTP {method} chưa được hỗ trợ."}

        response.raise_for_status()
        return response.json()
    except requests.exceptions.Timeout:
        return {"error": f"Hệ thống Dolibarr phản hồi quá lâu (Timeout {TIMEOUT_SECONDS}s)."}
    except requests.exceptions.ConnectionError:
        return {"error": "Không thể kết nối đến máy chủ Dolibarr. Vui lòng kiểm tra lại Docker."}
    except requests.exceptions.HTTPError:
        return {"error": f"Lỗi HTTP {response.status_code}: {response.text}"}
    except Exception as ex:
        return {"error": f"Lỗi không xác định: {str(ex)}"}


# ==============================================================================
# 1. TOOL TRA CỨU SẢN PHẨM & TỒN KHO
# ==============================================================================
def get_stock(product_query: str = "") -> str:
    """
    Tra cứu danh sách sản phẩm, giá bán và số lượng tồn kho trong hệ thống.

    Args:
        product_query: Tên hoặc mã sản phẩm cần tìm (Ví dụ: 'iPhone', 'PRD-001'). Để trống sẽ lấy tất cả.
    """
    params = {"limit": 20, "sortfield": "t.rowid", "sortorder": "DESC"}
    data = _make_request("GET", "/products", params=params)

    if isinstance(data, dict) and "error" in data:
        return json.dumps(data, ensure_ascii=False)

    results = []
    for item in data:
        label = item.get("label", "")
        ref = item.get("ref", "")
        if product_query and (
            product_query.lower() not in label.lower() and product_query.lower() not in ref.lower()
        ):
            continue

        raw_stock = item.get("stock_reel")
        stock_qty = int(raw_stock) if raw_stock is not None else 0

        results.append(
            {
                "id": item.get("id"),
                "ref": ref,
                "name": label,
                "price": _safe_float(item.get("price")),
                "stock": stock_qty,
            }
        )

    if not results:
        return json.dumps(
            {"message": f"Không tìm thấy sản phẩm nào khớp với '{product_query}'."},
            ensure_ascii=False,
        )

    return json.dumps(results, ensure_ascii=False)


# ==============================================================================
# 2. TOOL TRA CỨU ĐƠN HÀNG (ORDERS)
# ==============================================================================
def list_orders(limit: int = 5) -> str:
    """
    Lấy danh sách các đơn đặt hàng gần nhất trong hệ thống kèm trạng thái và tổng tiền.
    """
    safe_limit = _validate_limit(limit)
    params = {"limit": safe_limit, "sortfield": "t.rowid", "sortorder": "DESC"}
    data = _make_request("GET", "/orders", params=params)

    if isinstance(data, dict) and "error" in data:
        return json.dumps(data, ensure_ascii=False)

    results = []
    for order in data:
        results.append(
            {
                "order_id": order.get("id"),
                "ref": order.get("ref"),
                "customer_id": order.get("socid"),
                "total_ht": _safe_float(order.get("total_ht")),
                "total_ttc": _safe_float(order.get("total_ttc")),
                "status": order.get("statut"),  # 0: Nháp, 1: Xác nhận, 3: Đã giao
            }
        )

    return json.dumps(
        results if results else {"message": "Hiện chưa có đơn hàng nào."},
        ensure_ascii=False,
    )


# ==============================================================================
# 3. TOOL TRA CỨU HÓA ĐƠN (INVOICES) & BÁO CÁO DOANH SỐ (SALES SUMMARY)
# ==============================================================================
def list_invoices(limit: int = 5) -> str:
    """
    Lấy danh sách các hóa đơn bán hàng gần nhất kèm trạng thái thanh toán.
    """
    safe_limit = _validate_limit(limit)
    params = {"limit": safe_limit, "sortfield": "t.rowid", "sortorder": "DESC"}
    data = _make_request("GET", "/invoices", params=params)

    if isinstance(data, dict) and "error" in data:
        return json.dumps(data, ensure_ascii=False)

    results = []
    for inv in data:
        results.append(
            {
                "invoice_id": inv.get("id"),
                "ref": inv.get("ref"),
                "customer_id": inv.get("socid"),
                "total": _safe_float(inv.get("total_ttc")),
                "paye": inv.get("paye"),  # 1: Đã thanh toán, 0: Chưa thanh toán
                "status": inv.get("statut"),
            }
        )

    return json.dumps(
        results if results else {"message": "Hiện chưa có hóa đơn nào."},
        ensure_ascii=False,
    )


def get_sales_summary(limit: int = 50) -> str:
    """
    Tổng hợp báo cáo doanh số ngắn gọn từ các đơn hàng và hóa đơn gần nhất.

    Args:
        limit: Số lượng bản ghi tối đa cần lấy cho mỗi loại (1 đến 100, mặc định 50).
    """
    safe_limit = _validate_limit(limit)
    params = {"limit": safe_limit, "sortfield": "t.rowid", "sortorder": "DESC"}

    orders_data = _make_request("GET", "/orders", params=params)
    if isinstance(orders_data, dict) and "error" in orders_data:
        return json.dumps(
            {"error": f"Không thể lấy danh sách đơn hàng: {orders_data['error']}"},
            ensure_ascii=False,
        )

    invoices_data = _make_request("GET", "/invoices", params=params)
    if isinstance(invoices_data, dict) and "error" in invoices_data:
        return json.dumps(
            {"error": f"Không thể lấy danh sách hóa đơn: {invoices_data['error']}"},
            ensure_ascii=False,
        )

    orders: List[Dict[str, Any]] = orders_data if isinstance(orders_data, list) else []
    invoices: List[Dict[str, Any]] = invoices_data if isinstance(invoices_data, list) else []

    orders_total_ttc = round(sum(_safe_float(order.get("total_ttc")) for order in orders), 2)
    total_revenue_ttc = round(sum(_safe_float(inv.get("total_ttc")) for inv in invoices), 2)
    paid_invoices = [inv for inv in invoices if _is_paid_invoice(inv)]
    unpaid_invoices = [inv for inv in invoices if not _is_paid_invoice(inv)]
    paid_revenue_ttc = round(sum(_safe_float(inv.get("total_ttc")) for inv in paid_invoices), 2)
    unpaid_revenue_ttc = round(sum(_safe_float(inv.get("total_ttc")) for inv in unpaid_invoices), 2)

    summary = {
        "sample_limit": safe_limit,
        "total_orders": len(orders),
        "orders_total_ttc": orders_total_ttc,
        "total_invoices": len(invoices),
        "total_revenue_ttc": total_revenue_ttc,
        "paid_revenue_ttc": paid_revenue_ttc,
        "unpaid_revenue_ttc": unpaid_revenue_ttc,
        "paid_invoices_count": len(paid_invoices),
        "unpaid_invoices_count": len(unpaid_invoices),
    }
    return json.dumps(summary, ensure_ascii=False)


# ==============================================================================
# 4. TOOL TRA CỨU & PHẢN HỒI TICKET (HỖ TRỢ KHÁCH HÀNG)
# ==============================================================================
def get_tickets(limit: int = 5) -> str:
    """
    Lấy danh sách các phiếu yêu cầu hỗ trợ (ticket) gần nhất từ khách hàng.
    """
    safe_limit = _validate_limit(limit)
    params = {"limit": safe_limit, "sortfield": "t.rowid", "sortorder": "DESC"}
    data = _make_request("GET", "/tickets", params=params)

    if isinstance(data, dict) and "error" in data:
        return json.dumps(data, ensure_ascii=False)

    results = []
    for t in data:
        results.append(
            {
                "ticket_id": t.get("id"),
                "ref": t.get("ref"),
                "track_id": t.get("track_id"),
                "subject": t.get("subject"),
                "message": t.get("message"),
                "status": t.get("statut") if t.get("statut") is not None else t.get("fk_statut"),
            }
        )

    return json.dumps(
        results if results else {"message": "Hiện chưa có ticket nào."},
        ensure_ascii=False,
    )


def get_ticket_by_id(ticket_id: int) -> str:
    """
    Lấy chi tiết một support ticket cụ thể theo ID qua GET /tickets/{ticket_id}.

    Args:
        ticket_id: Mã ID (số nguyên dương) của ticket cần tra cứu.

    Raises:
        ValueError: Nếu ticket_id không phải số nguyên dương.
    """
    validated_ticket_id = _validate_positive_int(ticket_id, "ticket_id")
    data = _make_request("GET", f"/tickets/{validated_ticket_id}")

    if isinstance(data, dict) and "error" in data:
        return json.dumps(data, ensure_ascii=False)
    if not isinstance(data, dict):
        return json.dumps(
            {"error": f"Không tìm thấy dữ liệu hợp lệ cho ticket ID {validated_ticket_id}."},
            ensure_ascii=False,
        )

    ticket = {
        "ticket_id": data.get("id", validated_ticket_id),
        "ref": data.get("ref"),
        "track_id": data.get("track_id"),
        "subject": data.get("subject"),
        "message": data.get("message"),
        "status": data.get("statut") if data.get("statut") is not None else data.get("fk_statut"),
        "customer_id": data.get("fk_soc") or data.get("socid"),
    }
    return json.dumps(ticket, ensure_ascii=False)


def reply_ticket(ticket_id: int, message: str) -> str:
    """
    Gửi câu trả lời hỗ trợ vào một ticket cụ thể trên Dolibarr 19.0.2.

    Dolibarr 19 REST API sử dụng ``POST /tickets/newmessage`` với 2 trường bắt buộc
    ``track_id`` và ``message``. Hàm sẽ tự tra cứu ``track_id`` qua ``GET /tickets/{ticket_id}``
    trước khi gửi tin nhắn phản hồi.

    Args:
        ticket_id: Mã ID (số nguyên dương) của ticket cần phản hồi.
        message: Nội dung phản hồi gửi khách hàng.

    Raises:
        ValueError: Nếu ticket_id không phải số nguyên dương hoặc message rỗng.
    """
    validated_ticket_id = _validate_positive_int(ticket_id, "ticket_id")
    if not isinstance(message, str) or not message.strip():
        raise ValueError("message không được để trống.")

    ticket_data = _make_request("GET", f"/tickets/{validated_ticket_id}")
    if isinstance(ticket_data, dict) and "error" in ticket_data:
        return json.dumps(ticket_data, ensure_ascii=False)
    if not isinstance(ticket_data, dict):
        return json.dumps(
            {"error": f"Không tìm thấy dữ liệu hợp lệ cho ticket ID {validated_ticket_id}."},
            ensure_ascii=False,
        )

    track_id = str(ticket_data.get("track_id") or "").strip()
    if not track_id:
        return json.dumps(
            {"error": f"Ticket ID {validated_ticket_id} không có track_id hợp lệ để gửi phản hồi."},
            ensure_ascii=False,
        )

    payload = {
        "track_id": track_id,
        "message": message.strip(),
    }
    data = _make_request("POST", "/tickets/newmessage", data=payload)
    if isinstance(data, dict) and "error" in data:
        return json.dumps(data, ensure_ascii=False)

    return json.dumps(
        {
            "status": "success",
            "ticket_id": validated_ticket_id,
            "track_id": track_id,
            "dolibarr_result": data,
            "message": f"Đã gửi phản hồi cho ticket {validated_ticket_id} thành công!",
        },
        ensure_ascii=False,
    )


# ==============================================================================
# KIỂM THỬ ĐỘC LẬP TỪNG HÀM
# ==============================================================================
if __name__ == "__main__":
    print("=== 1. Test get_stock ===")
    print(get_stock("iPhone"))

    print("\n=== 2. Test list_orders ===")
    print(list_orders(3))

    print("\n=== 3. Test list_invoices ===")
    print(list_invoices(3))

    print("\n=== 4. Test get_sales_summary ===")
    print(get_sales_summary(20))

    print("\n=== 5. Test get_tickets ===")
    print(get_tickets(3))
