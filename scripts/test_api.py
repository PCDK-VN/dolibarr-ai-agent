"""Script smoke-test kết nối Dolibarr REST API (đọc cấu hình từ .env)."""

from __future__ import annotations

import json
import os
import sys
from pathlib import Path

import requests
from dotenv import load_dotenv

load_dotenv(Path(__file__).resolve().parent.parent / ".env")

DEFAULT_BASE_URL = "http://localhost:8080/api/index.php"


def main() -> int:
    api_key = os.getenv("DOLAPIKEY", "").strip()
    base_url = os.getenv("DOLIBARR_BASE_URL", DEFAULT_BASE_URL).strip().rstrip("/")
    if not api_key:
        print("LỖI: Chưa cấu hình biến môi trường DOLAPIKEY trong .env.")
        return 1

    headers = {
        "DOLAPIKEY": api_key,
        "Accept": "application/json",
    }

    print("Đang kết nối đến Dolibarr...")
    try:
        response = requests.get(f"{base_url}/products", headers=headers, timeout=10)
    except requests.exceptions.RequestException as exc:
        print(f"LỖI kết nối: {exc}")
        return 1

    if response.status_code == 200:
        print("Kết nối THÀNH CÔNG! Dưới đây là danh sách sản phẩm:")
        print(json.dumps(response.json(), indent=4, ensure_ascii=False))
        return 0

    print("LỖI kết nối:")
    print(f"Mã lỗi: {response.status_code}")
    print(f"Chi tiết: {response.text}")
    return 1


if __name__ == "__main__":
    sys.exit(main())
