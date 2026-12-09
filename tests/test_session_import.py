from __future__ import annotations

import json
import zipfile
from pathlib import Path

import pytest

from muse.session_import import (
    MAX_IMPORT_BYTES,
    SessionImportError,
    import_session_file,
    parse_session_upload,
    safe_stem,
)
from muse.session_store import load_directory

FUTURE_EPOCH = 4102444800.0


def extension_export(account: str = "user1@gmail.com") -> bytes:
    """Đúng định dạng popup.js xuất ra."""
    payload = {
        "schema_version": 1,
        "exported_at": "2026-09-01T08:01:42.000Z",
        "origin": "https://muse.ai",
        "domain": "muse.ai",
        "account": account,
        "cookie_header": "sid=abc; csrf=xyz",
        "cookies": [
            {
                "name": "sid",
                "value": "abc",
                "domain": ".muse.ai",
                "path": "/",
                "secure": True,
                "httpOnly": True,
                "expirationDate": FUTURE_EPOCH,
            },
            {"name": "csrf", "value": "xyz", "domain": ".muse.ai", "path": "/"},
        ],
        "localStorage": {"profile": json.dumps({"email": account})},
        "sessionStorage": {},
    }
    return json.dumps(payload, indent=2).encode("utf-8")


def test_imports_extension_export_and_names_file_by_account(tmp_path: Path) -> None:
    session, path = import_session_file(
        "muse_session_user1@gmail.com_2026-09-01T08-01-42.json", extension_export(), tmp_path
    )

    assert session.account == "user1@gmail.com"
    assert session.cookies == {"sid": "abc", "csrf": "xyz"}
    assert session.cookie_header == "sid=abc; csrf=xyz"
    assert path == tmp_path / "user1@gmail.com.json"
    assert path.exists()


def test_reimport_overwrites_same_account(tmp_path: Path) -> None:
    import_session_file("a.json", extension_export(), tmp_path)
    _, path = import_session_file("b.json", extension_export(), tmp_path)

    assert path == tmp_path / "user1@gmail.com.json"
    assert len(list(tmp_path.glob("*.json"))) == 1, "cùng account thì ghi đè, không nhân bản"


def test_two_exports_with_service_email_do_not_overwrite_each_other(tmp_path: Path) -> None:
    first = json.loads(extension_export("privacy@mail.muse.ai"))
    second = json.loads(extension_export("privacy@mail.muse.ai"))
    first["cookies"][0]["value"] = "account-a"
    second["cookies"][0]["value"] = "account-b"

    first_session, first_path = import_session_file(
        "privacy-one.json", json.dumps(first).encode(), tmp_path
    )
    second_session, second_path = import_session_file(
        "privacy-two.json", json.dumps(second).encode(), tmp_path
    )

    assert first_session.account != second_session.account
    assert first_path != second_path
    assert len(list(tmp_path.glob("*.json"))) == 2


def test_zip_profile_import(tmp_path: Path) -> None:
    archive_path = tmp_path / "build.zip"
    with zipfile.ZipFile(archive_path, "w") as archive:
        archive.writestr("cookies.json", json.dumps([{"name": "sid", "value": "z"}]))
    content = archive_path.read_bytes()
    archive_path.unlink()

    session, path = import_session_file(
        "MuseProfile-autumnmatildafgikaw069310zorg-20260829-080142-941.zip", content, tmp_path
    )

    assert session.account == "autumnmatildafgikaw069310zorg"
    assert path.suffix == ".zip"


def test_path_traversal_in_filename_is_neutralised(tmp_path: Path) -> None:
    target = tmp_path / "sessions"
    _, path = import_session_file("../../evil.json", extension_export(), target)

    assert path.parent == target, "file phải nằm trong thư mục sessions"
    assert not (tmp_path.parent / "evil.json").exists()


def test_account_with_slashes_cannot_escape_directory(tmp_path: Path) -> None:
    payload = json.dumps(
        {"account": "../../etc/passwd", "cookies": [{"name": "sid", "value": "a"}]}
    ).encode("utf-8")

    _, path = import_session_file("x.json", payload, tmp_path)

    assert path.parent == tmp_path
    assert ".." not in path.name


@pytest.mark.parametrize(
    ("filename", "content", "match"),
    [
        ("x.txt", b"hello world", "không thấy cookie đăng nhập"),
        ("x.txt", b"{}", "không tìm thấy cookie"),
        ("x.exe", b"{}", "chỉ nhận"),
        ("x.json", b"", "rỗng"),
        ("x.json", b"{not json", "x.json"),
        ("x.json", b'{"cookies":[]}', "không tìm thấy cookie"),
    ],
)
def test_invalid_uploads_rejected(tmp_path: Path, filename: str, content: bytes, match: str) -> None:
    with pytest.raises(SessionImportError, match=match):
        import_session_file(filename, content, tmp_path)


def test_oversized_upload_rejected(tmp_path: Path) -> None:
    with pytest.raises(SessionImportError, match="vượt mức"):
        import_session_file("big.json", b"x" * (MAX_IMPORT_BYTES + 1), tmp_path)


def test_failed_import_leaves_no_temp_file(tmp_path: Path) -> None:
    with pytest.raises(SessionImportError):
        import_session_file("bad.json", b"{not json", tmp_path)

    assert list(tmp_path.iterdir()) == [], "file tạm phải được dọn khi parse lỗi"


@pytest.mark.parametrize(
    ("account", "expected"),
    [
        ("user@gmail.com", "user@gmail.com"),
        ("../../etc/passwd", "etc_passwd"),
        ("a b/c\\d", "a_b_c_d"),
        ("...", "session"),
    ],
)
def test_safe_stem(account: str, expected: str) -> None:
    assert safe_stem(account) == expected


NETSCAPE_COOKIES_TXT = (
    "# Netscape HTTP Cookie File\n"
    "# This is a generated file!  Do not edit.\n"
    "\n"
    ".muse.ai\tTRUE\t/\tTRUE\t4102444800\thatch_native_auth_device\tabc123\n"
    "#HttpOnly_.muse.ai\tTRUE\t/\tTRUE\t4102444800\thatch_sess\tabc123\n"
    "muse.ai\tFALSE\t/\tFALSE\t0\tcsrf\t\n"
    ".google.com\tTRUE\t/\tTRUE\t4102444800\thatch_sess\tgoogle-must-not-win\n"
)


def json_account_for(cookies: dict[str, str], tmp_path: Path) -> str:
    payload = [{"name": name, "value": value} for name, value in cookies.items()]
    session, _ = import_session_file("same.json", json.dumps(payload).encode(), tmp_path / "json")
    return session.account


def test_imports_netscape_cookies_txt_keeping_only_muse_cookies(tmp_path: Path) -> None:
    session, path = import_session_file("cookies.txt", NETSCAPE_COOKIES_TXT.encode(), tmp_path)

    assert session.cookies == {"hatch_sess": "abc123", "hatch_native_auth_device": "abc123", "csrf": ""}
    records = {record["name"]: record for record in session.cookie_records}
    assert records["hatch_sess"]["httpOnly"] is True
    assert records["hatch_sess"]["domain"] == ".muse.ai"
    assert records["csrf"]["expires"] == -1  # expiry 0 = cookie phiên
    assert session.expires_at is not None and session.expires_at.year == 2100
    # Cùng đăng nhập thì cùng account dù nhập bằng .txt hay .json: không nhân đôi quota.
    assert session.account == json_account_for(session.cookies, tmp_path)
    # Thư mục sessions chỉ nạp .json/.zip: file .txt được cất thành JSON tương đương.
    assert path == tmp_path / f"{session.account}.json"
    (reloaded,), failures = load_directory(tmp_path)
    assert failures == ()
    assert reloaded.account == session.account
    assert reloaded.cookies == session.cookies
    assert reloaded.expires_at == session.expires_at


def test_imports_cookie_header_string_from_devtools(tmp_path: Path) -> None:
    content = "﻿Cookie: hatch_sess=abc123; hatch_native_auth_device=abc123;\n ttwid=1%7Cx=y\n".encode()

    session = parse_session_upload("muse cookie.txt", content)

    assert session.cookies == {"hatch_sess": "abc123", "hatch_native_auth_device": "abc123", "ttwid": "1%7Cx=y"}
    assert {record["domain"] for record in session.cookie_records} == {".muse.ai"}
    # Khoá account lấy theo cookie gắn với trình duyệt (hatch_native_auth_device), không theo phiên.
    assert session.account == json_account_for({"hatch_native_auth_device": "abc123"}, tmp_path)


def test_txt_holding_json_export_is_read_as_json(tmp_path: Path) -> None:
    session, _ = import_session_file("export.txt", extension_export(), tmp_path)

    assert session.account == "user1@gmail.com"
    assert session.cookies == {"sid": "abc", "csrf": "xyz"}


def test_netscape_cookies_saved_with_a_json_suffix_are_still_read(tmp_path: Path) -> None:
    # "3-in-1 Tool" xuất cookies.txt kiểu Netscape nhưng đặt đuôi .json.
    content = NETSCAPE_COOKIES_TXT.encode()

    as_json, path = import_session_file("56bd6ad1.json", content, tmp_path)
    as_txt = parse_session_upload("cookies.txt", content)

    assert as_json.account == as_txt.account
    assert as_json.cookies == as_txt.cookies
    # Lưu thành JSON thật, để nạp lại thư mục không phải đoán định dạng.
    assert json.loads(path.read_text(encoding="utf-8"))["cookies"]
    (reloaded,), failures = load_directory(tmp_path)
    assert failures == () and reloaded.account == as_json.account
