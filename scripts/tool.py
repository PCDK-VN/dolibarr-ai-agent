"""Script prototype tra cứu tồn kho Dolibarr (đã chuyển sang nạp cấu hình từ .env)."""

from __future__ import annotations

import json
import os
from pathlib import Path

import requests
from dotenv import load_dotenv

load_dotenv(Path(__file__).resolve().parent.parent / ".env")

DEFAULT_BASE_URL = "http://localhost:8080/api/index.php"


def _get_config() -> tuple[str, str]:
    api_key = os.getenv("DOLAPIKEY", "").strip()
    base_url = os.getenv("DOLIBARR_BASE_URL", DEFAULT_BASE_URL).strip().rstrip("/")
    return api_key, base_url


def get_product_stock(product_name: str = "") -> str:
    """
    Công cụ này dùng để tra cứu danh sách sản phẩm và số lượng tồn kho trong hệ thống.

    Args:
        product_name (str): Tên sản phẩm cần tìm. Nếu để trống, sẽ trả về toàn bộ sản phẩm.

    Returns:
        str: Chuỗi JSON chứa thông tin tên sản phẩm, giá bán và số lượng tồn kho.
    """
    api_key, base_url = _get_config()
    if not api_key:
        return json.dumps({"error": "Chưa cấu hình biến môi trường DOLAPIKEY."}, ensure_ascii=False)

    headers = {
        "DOLAPIKEY": api_key,
        "Accept": "application/json",
    }
    url = f"{base_url}/products"

    try:
        response = requests.get(url, headers=headers, timeout=10)
        response.raise_for_status()

        products = response.json()
        result = []

        for p in products:
            if product_name and product_name.lower() not in p.get("label", "").lower():
                continue

            result.append(
                {
                    "id": p.get("id"),
                    "name": p.get("label"),
                    "price": p.get("price"),
                    "stock": int(p.get("stock_reel")) if p.get("stock_reel") is not None else 0,
                }
            )

        if not result:
            return f"Không tìm thấy sản phẩm nào có tên '{product_name}'"

        return json.dumps(result, ensure_ascii=False)

    except Exception as e:
        return f"Lỗi khi gọi API hệ thống: {str(e)}"


if __name__ == "__main__":
    print("--- 1. Tra cứu toàn bộ sản phẩm ---")
    print(get_product_stock())

    print("\n--- 2. Tìm kiếm đúng sản phẩm có thật (iPhone) ---")
    print(get_product_stock("iPhone"))

    print("\n--- 3. Tìm sản phẩm không có trong shop (Laptop) ---")
    print(get_product_stock("Laptop"))
