from __future__ import annotations

import json
import sys
from pathlib import Path

import httpx
import pytest

from muse import sync_license
from muse.sync_license import (
    DEFAULT_SYNC_BASE_URL,
    SyncAccount,
    SyncLicenseError,
    fetch_license_key,
    load_sync_account,
    sync_is_disabled,
    sync_license_key,
)

KEY = "cb_livekey1234"


def write_account(directory: Path, **overrides: object) -> Path:
    payload = {"username": "reader", "password": "s3cret"} | overrides
    path = directory / "sync_account.json"
    path.write_text(json.dumps(payload), encoding="utf-8")
    return path


def point_search_at(monkeypatch: pytest.MonkeyPatch, directory: Path) -> None:
    monkeypatch.setattr(
        sync_license, "account_search_paths", lambda: (directory / "sync_account.json",)
    )


def transport(handler) -> httpx.MockTransport:
    return httpx.MockTransport(handler)


def install_transport(monkeypatch: pytest.MonkeyPatch, handler) -> None:
    original = httpx.Client

    def factory(*args: object, **kwargs: object) -> httpx.Client:
        kwargs["transport"] = transport(handler)
        return original(*args, **kwargs)

    monkeypatch.setattr(httpx, "Client", factory)


def happy_handler(request: httpx.Request) -> httpx.Response:
    if request.url.path == "/api/auth/login":
        return httpx.Response(200, json={"token": "tok-123"})
    if request.url.path == "/api/backup/license":
        assert request.headers["Authorization"] == "Bearer tok-123"
        return httpx.Response(200, json={"key": KEY})
    return httpx.Response(404)


def test_missing_account_file_is_not_an_error(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Bản dựng không nhúng tài khoản vẫn phải chạy được ở bản Free."""
    point_search_at(monkeypatch, tmp_path)
    assert load_sync_account() is None


def test_account_defaults_to_the_public_sync_url(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    write_account(tmp_path)
    point_search_at(monkeypatch, tmp_path)
    account = load_sync_account()
    assert account is not None
    assert account.base_url == DEFAULT_SYNC_BASE_URL


def test_trailing_slash_is_trimmed_so_urls_do_not_double_up(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    write_account(tmp_path, base_url="https://sync.example.com/")
    point_search_at(monkeypatch, tmp_path)
    account = load_sync_account()
    assert account is not None
    assert account.base_url == "https://sync.example.com"


@pytest.mark.parametrize("missing", ["username", "password"])
def test_incomplete_account_is_rejected_loudly(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, missing: str
) -> None:
    write_account(tmp_path, **{missing: ""})
    point_search_at(monkeypatch, tmp_path)
    with pytest.raises(SyncLicenseError, match="thiếu username hoặc password"):
        load_sync_account()


def test_fetch_logs_in_then_reads_the_shared_key(monkeypatch: pytest.MonkeyPatch) -> None:
    install_transport(monkeypatch, happy_handler)
    account = SyncAccount(DEFAULT_SYNC_BASE_URL, "reader", "s3cret")
    assert fetch_license_key(account) == KEY


def test_wrong_credentials_report_the_account_not_a_network_fault(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    def handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(401, json={"error": "Sai tài khoản hoặc mật khẩu."})

    install_transport(monkeypatch, handler)
    account = SyncAccount(DEFAULT_SYNC_BASE_URL, "reader", "wrong")
    with pytest.raises(SyncLicenseError, match="sai tài khoản sync"):
        fetch_license_key(account)


def test_revoked_token_is_reported_separately_from_login_failure(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    def handler(request: httpx.Request) -> httpx.Response:
        if request.url.path == "/api/auth/login":
            return httpx.Response(200, json={"token": "tok-123"})
        return httpx.Response(401, json={"error": "Token không hợp lệ hoặc hết hạn."})

    install_transport(monkeypatch, handler)
    account = SyncAccount(DEFAULT_SYNC_BASE_URL, "reader", "s3cret")
    with pytest.raises(SyncLicenseError, match="token sync hết hạn"):
        fetch_license_key(account)


def test_sync_writes_the_key_into_the_cloakbrowser_store(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    write_account(tmp_path)
    point_search_at(monkeypatch, tmp_path)
    install_transport(monkeypatch, happy_handler)
    saved: list[str] = []
    monkeypatch.setattr(sync_license, "save_license_key", lambda key: saved.append(key))

    result = sync_license_key()

    assert result.synced is True
    assert saved == [KEY]


def test_unset_license_on_the_server_is_reported_not_saved(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Admin chưa đặt key thì server trả chuỗi rỗng — đừng ghi đè key đang có."""
    def handler(request: httpx.Request) -> httpx.Response:
        if request.url.path == "/api/auth/login":
            return httpx.Response(200, json={"token": "tok-123"})
        return httpx.Response(200, json={"key": ""})

    write_account(tmp_path)
    point_search_at(monkeypatch, tmp_path)
    install_transport(monkeypatch, handler)
    saved: list[str] = []
    monkeypatch.setattr(sync_license, "save_license_key", lambda key: saved.append(key))

    result = sync_license_key()

    assert result.synced is False
    assert "chưa đặt license" in result.detail
    assert saved == []


def test_unreachable_server_never_raises_into_startup(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """SyncServer chết thì app vẫn phải mở được."""
    def handler(request: httpx.Request) -> httpx.Response:
        raise httpx.ConnectError("no route to host")

    write_account(tmp_path)
    point_search_at(monkeypatch, tmp_path)
    install_transport(monkeypatch, handler)

    result = sync_license_key()

    assert result.synced is False
    assert "không kết nối được SyncServer" in result.detail


def test_frozen_build_looks_inside_the_bundle_first(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    bundle = tmp_path / "_MEI1"
    bundle.mkdir()
    monkeypatch.setattr(sys, "frozen", True, raising=False)
    monkeypatch.setattr(sys, "_MEIPASS", str(bundle), raising=False)
    monkeypatch.setattr(sys, "executable", str(tmp_path / "dist" / "app.exe"))

    assert sync_license.account_search_paths()[0] == bundle / "sync_account.json"


def test_env_switch_lets_offline_runs_skip_sync(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.delenv("MUSE_DISABLE_SYNC_LICENSE", raising=False)
    assert sync_is_disabled() is False
    monkeypatch.setenv("MUSE_DISABLE_SYNC_LICENSE", "1")
    assert sync_is_disabled() is True
