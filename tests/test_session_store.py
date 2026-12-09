from __future__ import annotations

import json
import os
import zipfile
from datetime import UTC, datetime
from pathlib import Path

import pytest

from muse.session_store import (
    MAX_TOTAL_JSON_BYTES,
    SessionLoadError,
    _safe_json_members,
    account_from_filename,
    load_directory,
    load_session,
    parse_payload,
)

FUTURE_EPOCH = 4102444800.0  # 2100-01-01
PAST_EPOCH = 946684800.0  # 2000-01-01


def _chrome_cookie(name: str, value: str, expiry: float | None = FUTURE_EPOCH) -> dict:
    cookie = {"name": name, "value": value, "domain": ".muse.ai", "path": "/"}
    if expiry is not None:
        cookie["expirationDate"] = expiry
    return cookie


def test_parses_extension_export_format(tmp_path: Path) -> None:
    payload = {
        "schema_version": 1,
        "account": "user1@gmail.com",
        "login_identity": "Creator.One@gmail.com",
        "origin": "https://muse.ai",
        "cookies": [_chrome_cookie("sid", "abc"), _chrome_cookie("csrf", "xyz")],
        "localStorage": {"theme": "dark"},
        "sessionStorage": {"__tea_session_id_495671": "browser-session"},
    }
    path = tmp_path / "export.json"
    path.write_text(json.dumps(payload), encoding="utf-8")

    session = load_session(path)

    assert session.account == "user1@gmail.com"
    assert session.login_identity == "creator.one@gmail.com"
    assert session.cookies == {"sid": "abc", "csrf": "xyz"}
    assert session.cookie_header == "sid=abc; csrf=xyz"
    assert session.local_storage == {"theme": "dark"}
    assert session.session_storage == {"__tea_session_id_495671": "browser-session"}
    assert session.cookie_records[0]["domain"] == ".muse.ai"


def test_login_identity_is_optional_and_ignores_non_text_values(tmp_path: Path) -> None:
    payload = {
        "account": "muse-account-abc123",
        "login_identity": {"email": "not-trusted@example.com"},
        "cookies": [_chrome_cookie("sid", "abc")],
    }
    path = tmp_path / "export.json"
    path.write_text(json.dumps(payload), encoding="utf-8")

    assert load_session(path).login_identity is None


@pytest.mark.parametrize(
    "identity",
    [
        "support@example.com",
        "creator\u202e@gmail.com",
        "creator@gmail.com\nadmin",
        "free text creator@gmail.com",
    ],
)
def test_login_identity_rejects_untrusted_or_ambiguous_values(
    tmp_path: Path, identity: str
) -> None:
    session = parse_payload(
        {
            "account": "muse-account-abc123",
            "login_identity": identity,
            "cookies": [_chrome_cookie("sid", "abc")],
        },
        tmp_path / "export.json",
    )

    assert session.login_identity is None


def test_zip_merges_login_identity_without_extending_playwright_storage_state(
    tmp_path: Path,
) -> None:
    path = tmp_path / "extension.zip"
    storage_state = {
        "cookies": [{"name": "sid", "value": "abc", "expires": -1}],
        "origins": [],
        "account": "muse-account-abc123",
    }
    extension_session = {"login_identity": "Creator@gmail.com"}
    with zipfile.ZipFile(path, "w") as archive:
        archive.writestr("storage_state.json", json.dumps(storage_state))
        archive.writestr("session.json", json.dumps(extension_session))

    session = load_session(path)

    assert session.account == "muse-account-abc123"
    assert session.login_identity == "creator@gmail.com"


def test_parses_playwright_storage_state(tmp_path: Path) -> None:
    payload = {
        "cookies": [{"name": "sid", "value": "abc", "expires": -1}],
        "origins": [
            {
                "origin": "https://muse.ai",
                "localStorage": [{"name": "user", "value": '{"email":"bot7@gmail.com"}'}],
            }
        ],
    }
    path = tmp_path / "storage_state.json"
    path.write_text(json.dumps(payload), encoding="utf-8")

    session = load_session(path)

    assert session.cookies == {"sid": "abc"}
    assert session.account == "bot7@gmail.com"
    assert session.expires_at is None, "cookie phiên (-1) không được coi là có hạn"
    assert session.cookie_records[0]["expires"] == -1


def test_parses_bare_cookie_array(tmp_path: Path) -> None:
    path = tmp_path / "cookies.json"
    path.write_text(json.dumps([_chrome_cookie("sid", "abc")]), encoding="utf-8")

    session = load_session(path)

    assert session.cookies == {"sid": "abc"}
    assert session.account == "cookies"


def test_detects_account_from_localstorage_ignoring_noise(tmp_path: Path) -> None:
    payload = {
        "cookies": [_chrome_cookie("sid", "abc")],
        "localStorage": {
            "sentry": "report@sentry.io",
            "profile": '{"email":"real.user@gmail.com"}',
            "again": "real.user@gmail.com",
        },
    }
    path = tmp_path / "x.json"
    path.write_text(json.dumps(payload), encoding="utf-8")

    assert load_session(path).account == "real.user@gmail.com"


def test_rejects_muse_service_email_as_declared_account(tmp_path: Path) -> None:
    payload = {
        "account": "privacy@mail.muse.ai",
        "cookies": [_chrome_cookie("sid", "account-a")],
        "localStorage": {
            "text.locale.web.vi": "privacy@mail.muse.ai feedback@mail.muse.ai"
        },
    }
    path = tmp_path / "privacy@mail.muse.ai.json"
    path.write_text(json.dumps(payload), encoding="utf-8")

    session = load_session(path)

    assert session.account.startswith("muse-session-")
    assert session.account != "privacy@mail.muse.ai"


def test_noisy_exports_have_distinct_stable_fingerprints(tmp_path: Path) -> None:
    def load(cookie_value: str) -> str:
        payload = {
            "account": "privacy@mail.muse.ai",
            "cookies": [_chrome_cookie("sid", cookie_value)],
            "localStorage": {"text.locale.web.vi": "privacy@mail.muse.ai"},
        }
        return parse_payload(payload, tmp_path / "privacy@mail.muse.ai.json").account

    first = load("account-a")
    second = load("account-b")

    assert first == load("account-a")
    assert first != second


def test_service_account_ignores_timestamped_export_filename(tmp_path: Path) -> None:
    payload = {
        "account": "privacy@mail.muse.ai",
        "cookies": [_chrome_cookie("sid", "same-account")],
        "localStorage": {"text.locale.web.vi": "privacy@mail.muse.ai"},
    }

    first = parse_payload(
        payload,
        tmp_path / "muse_session_privacy@mail.muse.ai_2026-09-01T09-35-47.zip",
    )
    second = parse_payload(
        payload,
        tmp_path / "muse_session_privacy@mail.muse.ai_2026-09-01T13-04-10.zip",
    )

    assert first.account.startswith("muse-session-")
    assert first.account == second.account


def test_fingerprint_uses_stable_account_cookie(tmp_path: Path) -> None:
    def parse(uid: str, csrf: str) -> str:
        payload = {
            "account": "privacy@mail.muse.ai",
            "cookies": [
                _chrome_cookie("hatch_native_auth_device", uid),
                _chrome_cookie("csrf", csrf),
            ],
        }
        return parse_payload(payload, tmp_path / "privacy@mail.muse.ai.json").account

    first = parse("uid-account-a", "rotating-one")
    same_account = parse("uid-account-a", "rotating-two")
    other_account = parse("uid-account-b", "rotating-one")

    assert first == same_account
    assert first != other_account
    assert first.startswith("muse-account-")


def test_auth_cookie_canonicalizes_legacy_email_account(tmp_path: Path) -> None:
    session = parse_payload(
        {
            "account": "Legacy.Creator@gmail.com",
            "cookies": [_chrome_cookie("hatch_native_auth_device", "stable-account-id")],
        },
        tmp_path / "legacy.json",
    )

    assert session.account.startswith("muse-account-")
    assert session.login_identity == "legacy.creator@gmail.com"


def test_load_directory_deduplicates_legacy_and_fingerprint_using_newest(
    tmp_path: Path,
) -> None:
    cookies = [_chrome_cookie("hatch_native_auth_device", "same-auth-account")]
    legacy = tmp_path / "a_legacy.json"
    current = tmp_path / "z_current.json"
    legacy.write_text(
        json.dumps({"account": "creator@gmail.com", "cookies": cookies}),
        encoding="utf-8",
    )
    fingerprint = parse_payload(
        {"account": "privacy@mail.muse.ai", "cookies": cookies}, current
    ).account
    current.write_text(
        json.dumps(
            {
                "account": fingerprint,
                "login_identity": "creator@gmail.com",
                "cookies": cookies,
            }
        ),
        encoding="utf-8",
    )
    os.utime(legacy, (1_700_000_000, 1_700_000_000))
    os.utime(current, (1_800_000_000, 1_800_000_000))

    sessions, failures = load_directory(tmp_path)

    assert len(sessions) == 1
    assert sessions[0].source == current
    assert sessions[0].account == fingerprint
    assert sessions[0].login_identity == "creator@gmail.com"
    assert len(failures) == 1
    assert "trùng account" in failures[0]


def test_earliest_cookie_expiry_drives_is_expired(tmp_path: Path) -> None:
    payload = {
        "cookies": [
            _chrome_cookie("sid", "abc", FUTURE_EPOCH),
            _chrome_cookie("old", "x", PAST_EPOCH),
        ]
    }
    path = tmp_path / "x.json"
    path.write_text(json.dumps(payload), encoding="utf-8")

    session = load_session(path)

    assert session.expires_at == datetime.fromtimestamp(PAST_EPOCH, tz=UTC)
    assert session.is_expired(datetime.now(UTC)) is True


def test_expired_transient_cookie_does_not_expire_valid_auth_session(
    tmp_path: Path,
) -> None:
    payload = {
        "cookies": [
            _chrome_cookie("passport_csrf_token_wap_state", "short", PAST_EPOCH),
            _chrome_cookie("hatch_native_auth_device", "account-id", FUTURE_EPOCH),
            _chrome_cookie("hatch_sess", "auth-session", FUTURE_EPOCH),
        ]
    }
    path = tmp_path / "auth.json"
    path.write_text(json.dumps(payload), encoding="utf-8")

    session = load_session(path)

    assert session.expires_at == datetime.fromtimestamp(FUTURE_EPOCH, tz=UTC)
    assert session.is_expired(datetime.now(UTC)) is False


@pytest.mark.parametrize(
    ("stem", "expected"),
    [
        ("MuseProfile-autumnmatildafgikaw069310zorg-20260829-080142-941", "autumnmatildafgikaw069310zorg"),
        ("MuseProfile-user@gmail.com-20260829-080142", "user@gmail.com"),
        ("khong-theo-mau", "khong-theo-mau"),
    ],
)
def test_account_from_profile_filename(stem: str, expected: str) -> None:
    assert account_from_filename(stem) == expected


def test_loads_zip_profile_and_merges_storage(tmp_path: Path) -> None:
    path = tmp_path / "MuseProfile-bot42-20260829-080142-941.zip"
    with zipfile.ZipFile(path, "w") as archive:
        archive.writestr("meta.json", json.dumps({"tool": "exporter"}))
        archive.writestr("cookies.json", json.dumps([_chrome_cookie("sid", "abc")]))
        archive.writestr("local_storage.json", json.dumps({"localStorage": {"k": "v"}}))
        archive.writestr(
            "session.json",
            json.dumps({"sessionStorage": {"__tea_session_id_495671": "zip-session"}}),
        )

    session = load_session(path)

    assert session.cookies == {"sid": "abc"}
    assert session.local_storage == {"k": "v"}
    assert session.session_storage == {"__tea_session_id_495671": "zip-session"}
    assert session.account == "bot42"


def test_zip_without_cookies_is_rejected(tmp_path: Path) -> None:
    path = tmp_path / "empty.zip"
    with zipfile.ZipFile(path, "w") as archive:
        archive.writestr("meta.json", json.dumps({"tool": "x"}))

    with pytest.raises(SessionLoadError, match="không tìm thấy cookie"):
        load_session(path)


def test_malformed_payloads_are_rejected(tmp_path: Path) -> None:
    with pytest.raises(SessionLoadError):
        parse_payload("chuoi thuan", tmp_path / "x.json")
    with pytest.raises(SessionLoadError, match="không tìm thấy cookie"):
        parse_payload({"cookies": []}, tmp_path / "x.json")


def test_load_directory_skips_bad_files_and_duplicates(tmp_path: Path) -> None:
    good = {"account": "a@gmail.com", "cookies": [_chrome_cookie("sid", "1")]}
    (tmp_path / "a.json").write_text(json.dumps(good), encoding="utf-8")
    (tmp_path / "b.json").write_text(json.dumps(good), encoding="utf-8")
    (tmp_path / "broken.json").write_text("{not json", encoding="utf-8")
    (tmp_path / "ignore.txt").write_text("bo qua", encoding="utf-8")

    sessions, failures = load_directory(tmp_path)

    assert len(sessions) == 1
    assert len(failures) == 2
    assert any("trùng account" in f for f in failures)


class FakeZipMember:
    def __init__(self, filename: str, file_size: int) -> None:
        self.filename = filename
        self.file_size = file_size

    def is_dir(self) -> bool:
        return False


class FakeZipArchive:
    def __init__(self, members: list[FakeZipMember]) -> None:
        self.members = members

    def infolist(self) -> list[FakeZipMember]:
        return self.members


def test_zip_json_members_have_a_total_uncompressed_limit() -> None:
    piece = MAX_TOTAL_JSON_BYTES // 3
    archive = FakeZipArchive(
        [FakeZipMember(f"part-{index}.json", piece) for index in range(4)]
    )

    selected = _safe_json_members(archive)

    assert sum(member.file_size for member in selected) <= MAX_TOTAL_JSON_BYTES
    assert len(selected) == 3


@pytest.mark.parametrize(
    ("raw", "expected"),
    [
        (None, None),
        ("", None),
        ("http://u:p@1.2.3.4:8000", "http://u:p@1.2.3.4:8000"),
        ("1.2.3.4:8000", "http://1.2.3.4:8000"),
        ("1.2.3.4:8000:u:p", "http://u:p@1.2.3.4:8000"),
        ("u:p@1.2.3.4:8000", "http://u:p@1.2.3.4:8000"),
        ("SOCKS5://1.2.3.4:1080", "socks5://1.2.3.4:1080"),
        (
            {"host": "1.2.3.4", "port": "8000", "username": "u", "password": "p"},
            "http://u:p@1.2.3.4:8000",
        ),
        (
            {"server": "http://1.2.3.4:8000", "username": "u", "password": "p"},
            "http://u:p@1.2.3.4:8000",
        ),
    ],
)
def test_normalize_proxy_accepts_common_formats(raw, expected) -> None:
    from muse.session_store import normalize_proxy

    assert normalize_proxy(raw) == expected


@pytest.mark.parametrize("raw", ["1.2.3.4", "ftp://1.2.3.4:21", "1.2.3.4:abc", 42])
def test_normalize_proxy_rejects_unknown_formats(raw) -> None:
    from muse.session_store import normalize_proxy

    with pytest.raises(SessionLoadError):
        normalize_proxy(raw)


def test_parse_payload_reads_proxy_and_label_hides_credentials(tmp_path: Path) -> None:
    from muse.session_store import proxy_label

    session = parse_payload(
        {
            "cookies": [_chrome_cookie("hatch_sess", "abc")],
            "proxy": "1.2.3.4:8000:user:secret",
        },
        tmp_path / "s.json",
    )

    assert session.proxy == "http://user:secret@1.2.3.4:8000"
    assert proxy_label(session.proxy) == "http://1.2.3.4:8000"
    assert "secret" not in proxy_label(session.proxy)


def test_parse_payload_rejects_unreadable_proxy(tmp_path: Path) -> None:
    with pytest.raises(SessionLoadError, match="proxy"):
        parse_payload(
            {"cookies": [_chrome_cookie("hatch_sess", "abc")], "proxy": "nonsense"},
            tmp_path / "s.json",
        )


@pytest.mark.parametrize(
    ("raw", "expected"),
    [
        ("http://u:p@[2001:db8::1]:3128/", "http://u:p@[2001:db8::1]:3128"),
        ({"host": "2001:db8::1", "port": 3128}, "http://[2001:db8::1]:3128"),
        ({"server": "1.2.3.4:1080", "type": "socks5"}, "socks5://1.2.3.4:1080"),
        ({"server": "1.2.3.4", "port": 8080}, "http://1.2.3.4:8080"),
        ({"hostname": "1.2.3.4", "port": 8815}, "http://1.2.3.4:8815"),
        ("socks5://u:p@1.2.3.4:1080", "socks5://u:p@1.2.3.4:1080"),
        ("1.2.3.4:8000:user:p@ss", "http://user:p%40ss@1.2.3.4:8000"),
        ({}, None),
        ({"host": "", "port": None}, None),
    ],
)
def test_normalize_proxy_handles_ipv6_dict_variants_and_is_idempotent(raw, expected) -> None:
    from muse.session_store import normalize_proxy

    normalized = normalize_proxy(raw)

    assert normalized == expected
    assert normalize_proxy(normalized) == normalized


@pytest.mark.parametrize(
    "raw",
    [
        "http://user:pa]ss@proxy.example.net:8815",  # urlsplit: Invalid IPv6 URL
        "http://proxy.example.net:99999",
        "http://proxy.example.net:８０",  # full-width digits
        "http://proxy.example.net/path:8000",
        "socks4://u:p@1.2.3.4:1080",  # Chrome cannot authenticate SOCKS4
        "gate.example.net:7000:me@corp.example:4321",  # two valid readings
        {"foo": "bar"},
        {"port": 8815},
    ],
)
def test_normalize_proxy_raises_proxy_error_never_plain_value_error(raw) -> None:
    from muse.session_store import ProxyLoadError, normalize_proxy

    with pytest.raises(ProxyLoadError):
        normalize_proxy(raw)


@pytest.mark.parametrize(
    "raw",
    [
        "Gate.Example.NET:07000:user:pass",
        "user:pass@Gate.Example.NET:7000",
        "HTTP://user:pass@GATE.example.net:7000/",
        {"host": "GATE.EXAMPLE.NET", "port": "07000", "username": "user", "password": "pass"},
    ],
)
def test_normalize_proxy_is_canonical_so_one_proxy_means_one_browser(raw) -> None:
    from muse.session_store import normalize_proxy

    assert normalize_proxy(raw) == "http://user:pass@gate.example.net:7000"


def test_proxy_label_brackets_ipv6_and_never_raises() -> None:
    from muse.session_store import proxy_label

    assert proxy_label("http://u:p@[2001:db8::1]:3128") == "http://[2001:db8::1]:3128"
    assert proxy_label("http://u:pa]ss@host:1") == "<proxy không hợp lệ>"


def test_load_directory_skips_file_with_broken_proxy(tmp_path: Path) -> None:
    good = {"cookies": [_chrome_cookie("hatch_sess", "good")]}
    bad = {
        "cookies": [_chrome_cookie("hatch_sess", "bad")],
        "proxy": "http://user:pa]ss@proxy.example.net:8815",
    }
    (tmp_path / "good.json").write_text(json.dumps(good), encoding="utf-8")
    (tmp_path / "bad.json").write_text(json.dumps(bad), encoding="utf-8")

    sessions, failures = load_directory(tmp_path)

    assert len(sessions) == 1
    assert len(failures) == 1
    assert failures[0].startswith("bad.json") and "pa]ss" not in failures[0]


def test_zip_profile_does_not_drop_a_broken_proxy(tmp_path: Path) -> None:
    from muse.session_store import ProxyLoadError, load_zip_profile

    archive = tmp_path / "profile.zip"
    with zipfile.ZipFile(archive, "w") as handle:
        handle.writestr(
            "storage_state.json",
            json.dumps({"cookies": [_chrome_cookie("hatch_sess", "a")], "proxy": "nonsense"}),
        )
        handle.writestr("cookies.json", json.dumps([_chrome_cookie("hatch_sess", "a")]))

    with pytest.raises(ProxyLoadError):
        load_zip_profile(archive)
