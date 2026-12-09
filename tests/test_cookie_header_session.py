from __future__ import annotations

import json
from pathlib import Path

import pytest

from muse.cookie_header_session import (
    cookies_from_header,
    main,
    payload_from_header,
)
from muse.session_store import parse_payload

# Cookie giả, không phải phiên thật.
DUMMY_HEADER = "hatch_sess=aaa111; csrftoken=bbb222; hatch_native_auth_device=ccc333"


def test_splits_name_value_pairs() -> None:
    records = cookies_from_header(DUMMY_HEADER)
    assert [r["name"] for r in records] == ["hatch_sess", "csrftoken", "hatch_native_auth_device"]
    assert records[0]["value"] == "aaa111"


def test_value_may_contain_equals_sign() -> None:
    records = cookies_from_header("token=abc==; x=1")
    assert records[0] == {
        "name": "token",
        "value": "abc==",
        "domain": ".muse.ai",
        "path": "/",
        "secure": True,
        "expires": -1,
    }


def test_skips_blank_and_malformed_chunks() -> None:
    records = cookies_from_header(";; justname ; =onlyvalue; good=1 ;")
    assert [r["name"] for r in records] == ["good"]


def test_first_cookie_wins_on_duplicate_name() -> None:
    records = cookies_from_header("a=1; a=2")
    assert len(records) == 1
    assert records[0]["value"] == "1"


def test_empty_header_is_rejected() -> None:
    with pytest.raises(ValueError, match="không có cookie hợp lệ"):
        payload_from_header("   ;  ; = ")


def test_login_identity_is_attached_when_given() -> None:
    payload = payload_from_header(DUMMY_HEADER, login_identity=" user@example.com ")
    assert payload["login_identity"] == "user@example.com"
    assert "login_identity" not in payload_from_header(DUMMY_HEADER)


def test_output_round_trips_through_the_existing_loader(tmp_path: Path) -> None:
    """Bằng chứng: đầu ra được parse_payload chấp nhận y như một session thật."""
    payload = payload_from_header(DUMMY_HEADER)
    session = parse_payload(payload, tmp_path / "from_header.json")

    assert session.cookies == {
        "hatch_sess": "aaa111",
        "csrftoken": "bbb222",
        "hatch_native_auth_device": "ccc333",
    }
    # Cùng cookie luôn ra cùng khóa account (fingerprint) -> nạp lại không nhân đôi.
    assert session.account == parse_payload(payload, tmp_path / "again.json").account


def test_cli_reads_json_and_writes_cookie_array(tmp_path: Path) -> None:
    source = tmp_path / "in.json"
    source.write_text(
        json.dumps({"cookie_header": DUMMY_HEADER, "google_account_id": "123"}),
        encoding="utf-8",
    )
    out = tmp_path / "session.json"

    assert main([str(source), "-o", str(out)]) == 0

    written = json.loads(out.read_text(encoding="utf-8"))
    assert len(written["cookies"]) == 3
    assert written["login_identity"] == "123"


def test_cli_reports_missing_cookie_header(tmp_path: Path, capsys: pytest.CaptureFixture[str]) -> None:
    source = tmp_path / "in.json"
    source.write_text(json.dumps({"user_agent": "x"}), encoding="utf-8")

    assert main([str(source)]) == 1
    assert "cookie_header" in capsys.readouterr().err


# --- đọc được response API đã bọc envelope -----------------------------------

from muse.cookie_header_session import extract_payload  # noqa: E402


def test_extracts_from_veo_style_envelope() -> None:
    """Backend trả {success, data:{...}} — converter phải lặn vào data."""
    response = {
        "success": True,
        "data": {
            "cookie_header": DUMMY_HEADER,
            "provider_account_key": "7788",
            "user_agent": "x",
        },
    }
    payload = extract_payload(response)
    assert len(payload["cookies"]) == 3
    assert payload["login_identity"] == "7788"


def test_extracts_from_session_lease_shape() -> None:
    response = {"success": True, "session": {"cookie_header": "a=1; b=2"}}
    assert len(extract_payload(response)["cookies"]) == 2


def test_prefers_explicit_login_identity_over_account_keys() -> None:
    record = {
        "cookie_header": DUMMY_HEADER,
        "login_identity": "creator",
        "google_account_id": "ignored",
    }
    assert extract_payload(record)["login_identity"] == "creator"


def test_missing_cookie_reports_shape_without_values() -> None:
    response = {"success": True, "data": {"note": "secret-value", "nested": {"k": "v"}}}
    with pytest.raises(ValueError) as exc:
        extract_payload(response)
    message = str(exc.value)
    assert "secret-value" not in message  # không lộ giá trị
    assert "cookie_header" in message and "str" in message  # chỉ mô tả kiểu


def test_cli_creates_the_sessions_directory_if_missing(tmp_path: Path) -> None:
    """sessions/ có thể chưa tồn tại ở máy mới — ghi vào phải tự tạo thư mục cha."""
    source = tmp_path / "in.json"
    source.write_text(json.dumps({"cookie_header": DUMMY_HEADER}), encoding="utf-8")
    out = tmp_path / "sessions" / "muse-test.json"

    assert main([str(source), "-o", str(out)]) == 0
    assert out.is_file()


def test_extract_payload_keeps_proxy_from_api_response(tmp_path: Path) -> None:
    from muse.cookie_header_session import extract_payload

    response = {
        "success": True,
        "data": {
            "cookie_header": DUMMY_HEADER,
            "proxy": "1.2.3.4:8000:user:p@ss",
        },
    }
    payload = extract_payload(response)

    assert payload["proxy"] == "http://user:p%40ss@1.2.3.4:8000"
    session = parse_payload(payload, tmp_path / "s.json")
    assert session.proxy == "http://user:p%40ss@1.2.3.4:8000"


def test_extract_payload_finds_proxy_object_in_outer_envelope() -> None:
    from muse.cookie_header_session import extract_payload

    response = {
        "data": {"session": {"cookie_header": DUMMY_HEADER}},
        "proxy": {"host": "5.6.7.8", "port": 1080, "type": "socks5"},
    }

    assert extract_payload(response)["proxy"] == "socks5://5.6.7.8:1080"


def test_extract_payload_without_proxy_has_no_proxy_key() -> None:
    from muse.cookie_header_session import extract_payload

    assert "proxy" not in extract_payload({"cookie_header": DUMMY_HEADER})


def test_extract_payload_from_sessions_next_api_shape(tmp_path: Path) -> None:
    """Cùng cấu trúc với GET /api/muse/sessions/next (giá trị giả)."""
    from muse.cookie_header_session import extract_payload

    response = {
        "success": True,
        "data": {
            "provider_account_key": "1234567890",
            "google_account_id": None,
            "cookie_header": DUMMY_HEADER,
            "user_agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64) Chrome/152.0.0.0",
            "network_session": {"schema_version": 1, "msToken": {"value": "x"}},
            "proxy": "http://USER:pw@proxy.example.net:8815/",
            "captured_at": "2026-10-06T08:14:05.345Z",
        },
    }

    payload = extract_payload(response)
    session = parse_payload(payload, tmp_path / "s.json")

    assert session.proxy == "http://USER:pw@proxy.example.net:8815"
    assert session.user_agent == (
        "Mozilla/5.0 (Windows NT 10.0; Win64; x64) Chrome/152.0.0.0"
    )
    assert session.login_identity is None or "1234567890" in session.login_identity
