"""Chuyển một chuỗi `cookie_header` phẳng thành file session mà app nạp được.

Muse-video vốn nhận 4 định dạng session (JSON extension, Playwright storage_state,
mảng cookie thuần, ZIP profile). Module này thêm một lối vào thứ 5: khi chỉ có sẵn
một chuỗi `Cookie:` dạng "a=1; b=2" (ví dụ copy từ DevTools), dựng ra đúng mảng
cookie-record mà session_store.parse_payload đã chấp nhận — không sửa gì phần lõi.

KHÔNG giải mã, không đụng tới kho bí mật nào. Đầu vào là cookie đã ở dạng chữ thường.
"""

from __future__ import annotations

import argparse
import json
import sys
from pathlib import Path

from muse.session_store import normalize_proxy, proxy_label

DEFAULT_ORIGIN = "https://muse.ai"
DEFAULT_COOKIE_DOMAIN = ".muse.ai"


def cookies_from_header(
    cookie_header: str,
    *,
    domain: str = DEFAULT_COOKIE_DOMAIN,
    secure: bool = True,
) -> list[dict[str, object]]:
    """Tách "name=value; name2=value2" thành các cookie-record.

    Giá trị có thể chứa dấu '=' (token base64) nên chỉ tách ở dấu '=' đầu tiên.
    Hạn dùng để -1 (cookie phiên) vì chuỗi header không mang expiry; CloakBrowser
    vẫn set được và Muse tự gia hạn trong context.
    """
    records: list[dict[str, object]] = []
    seen: set[str] = set()
    for part in cookie_header.split(";"):
        chunk = part.strip()
        if not chunk or "=" not in chunk:
            continue
        name, _, value = chunk.partition("=")
        name = name.strip()
        value = value.strip()
        if not name or name in seen:
            continue
        seen.add(name)
        records.append(
            {
                "name": name,
                "value": value,
                "domain": domain,
                "path": "/",
                "secure": secure,
                "expires": -1,
            }
        )
    return records


def payload_from_header(
    cookie_header: str,
    *,
    origin: str = DEFAULT_ORIGIN,
    login_identity: str | None = None,
    proxy: object = None,
    user_agent: str | None = None,
) -> dict[str, object]:
    """Dựng payload kiểu mảng-cookie để đưa thẳng qua parse_payload."""
    records = cookies_from_header(cookie_header)
    if not records:
        raise ValueError("cookie_header rỗng hoặc không có cookie hợp lệ")
    payload: dict[str, object] = {"cookies": records, "origin": origin}
    identity = (login_identity or "").strip()
    if identity:
        payload["login_identity"] = identity
    # Cookie gắn với IP của proxy lúc tạo; mất proxy là Muse reload liên tục.
    normalized_proxy = normalize_proxy(proxy)
    if normalized_proxy:
        payload["proxy"] = normalized_proxy
    if user_agent and user_agent.strip():
        payload["user_agent"] = user_agent.strip()
    return payload


IDENTITY_KEYS = ("login_identity", "google_account_id", "provider_account_key")
PROXY_KEYS = ("proxy", "proxy_url", "proxy_server")
# Backend bọc response /api/* trong {success, data:{...}}; session lease có thể
# nằm dưới data / session / muse / result. Dò các vỏ quen thuộc rồi tới đệ quy nông.
_ENVELOPE_KEYS = ("data", "session", "muse", "result", "item")


def _find_record(data: object, depth: int = 0) -> dict[str, object] | None:
    """Tìm object chứa cookie_header trong response (có thể lồng vài tầng)."""
    if not isinstance(data, dict) or depth > 4:
        return None
    if isinstance(data.get("cookie_header"), str) and data["cookie_header"].strip():
        return data
    for key in _ENVELOPE_KEYS:
        found = _find_record(data.get(key), depth + 1)
        if found is not None:
            return found
    for value in data.values():  # đệ quy nông cho shape lạ
        found = _find_record(value, depth + 1)
        if found is not None:
            return found
    return None


def _find_proxy(data: object, depth: int = 0) -> object:
    """Proxy có thể nằm cạnh cookie_header hoặc ở vỏ ngoài của response."""
    if not isinstance(data, dict) or depth > 4:
        return None
    for key in PROXY_KEYS:
        if data.get(key):
            return data[key]
    for value in data.values():
        found = _find_proxy(value, depth + 1)
        if found:
            return found
    return None


def _redact_shape(data: object, depth: int = 0) -> object:
    """Mô tả cấu trúc JSON mà KHÔNG lộ giá trị — để báo lỗi an toàn."""
    if isinstance(data, dict):
        if depth > 3:
            return "{…}"
        return {key: _redact_shape(value, depth + 1) for key in data for value in [data[key]]}
    if isinstance(data, list):
        return [_redact_shape(data[0], depth + 1)] if data else []
    return type(data).__name__


def extract_payload(data: object) -> dict[str, object]:
    """Dựng payload session từ JSON bất kỳ (file hoặc response API đã lồng vỏ)."""
    record = _find_record(data)
    if record is None:
        shape = json.dumps(_redact_shape(data), ensure_ascii=False)
        raise ValueError(f"không tìm thấy cookie_header; cấu trúc nhận được: {shape}")
    identity = next(
        (str(record[key]) for key in IDENTITY_KEYS if record.get(key)), None
    )
    return payload_from_header(
        str(record["cookie_header"]),
        origin=str(record.get("origin") or DEFAULT_ORIGIN),
        login_identity=identity,
        # Ưu tiên proxy đi cùng chính bản ghi cookie, rồi mới tới vỏ ngoài.
        proxy=_find_proxy(record) or _find_proxy(data),
        user_agent=record["user_agent"] if isinstance(record.get("user_agent"), str) else None,
    )


def _read_source(path: str) -> dict[str, object]:
    text = sys.stdin.read() if path == "-" else Path(path).read_text(encoding="utf-8")
    return extract_payload(json.loads(text))


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(
        description="Chuyển JSON {cookie_header,...} thành file session cookie-array.",
    )
    parser.add_argument(
        "source", help="File JSON đầu vào, hoặc '-' để đọc từ stdin."
    )
    parser.add_argument(
        "-o", "--output", help="File session đầu ra (mặc định in ra stdout)."
    )
    args = parser.parse_args(argv)

    try:
        payload = _read_source(args.source)
    except (OSError, ValueError, json.JSONDecodeError) as exc:
        print(f"Lỗi: {exc}", file=sys.stderr)
        return 1

    rendered = json.dumps(payload, ensure_ascii=False, indent=2)
    if args.output:
        out = Path(args.output)
        out.parent.mkdir(parents=True, exist_ok=True)
        out.write_text(rendered + "\n", encoding="utf-8")
        # Chỉ xác nhận, không in giá trị cookie hay mật khẩu proxy.
        proxy = proxy_label(payload.get("proxy"))  # type: ignore[arg-type]
        user_agent = "có" if payload.get("user_agent") else "không"
        print(
            f"Đã ghi {len(payload['cookies'])} cookie vào {args.output} "
            f"(proxy: {proxy}, user_agent: {user_agent})"
        )
    else:
        print(rendered)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
