"""Đọc CloakBrowser Pro license dùng chung từ SyncServer.

SyncServer (dự án sync-manage-profile-web) giữ một key Pro duy nhất cho cả hệ
thống, mã hoá trong bảng `app_settings` dưới khoá `pro_license`. Admin đặt key
qua web; app chỉ đọc:

    POST /api/auth/login   {username, password} -> {token}    (token sống 7 ngày)
    GET  /api/backup/license  Bearer <token>    -> {key}

Key lấy về được ghi vào đúng kho mà CloakBrowser tự đọc lúc mở browser, nên
không cần đụng tới client_factory hay playwright_client.
"""

from __future__ import annotations

import json
import os
import sys
import threading
from dataclasses import dataclass
from pathlib import Path

import httpx

from muse.cloak_license import CloakLicenseError, save_license_key

DEFAULT_SYNC_BASE_URL = "https://sync.nathamedia.xyz"
ACCOUNT_FILENAME = "sync_account.json"
DEFAULT_TIMEOUT = 10.0


class SyncLicenseError(ValueError):
    """Không lấy được license Pro từ SyncServer."""


@dataclass(frozen=True)
class SyncAccount:
    base_url: str
    username: str
    password: str


@dataclass(frozen=True)
class SyncLicenseResult:
    synced: bool
    detail: str


def account_search_paths() -> tuple[Path, ...]:
    """Nơi tìm thông tin tài khoản: trong gói .exe trước, rồi tới gốc repo."""
    paths: list[Path] = []
    bundle = getattr(sys, "_MEIPASS", None)
    if bundle:
        paths.append(Path(bundle) / ACCOUNT_FILENAME)
    if getattr(sys, "frozen", False):
        paths.append(Path(sys.executable).resolve().parent / ACCOUNT_FILENAME)
    else:
        paths.append(Path(__file__).resolve().parents[2] / ACCOUNT_FILENAME)
    return tuple(paths)


def load_sync_account() -> SyncAccount | None:
    """Nạp tài khoản đọc license. Trả None nếu bản dựng này không nhúng gì."""
    for path in account_search_paths():
        if not path.is_file():
            continue
        try:
            raw = json.loads(path.read_text(encoding="utf-8"))
        except (OSError, json.JSONDecodeError) as exc:
            raise SyncLicenseError(f"{path.name} không đọc được: {exc}") from exc
        if not isinstance(raw, dict):
            raise SyncLicenseError(f"{path.name} phải là một object JSON")
        username = str(raw.get("username") or "").strip()
        password = str(raw.get("password") or "")
        if not username or not password:
            raise SyncLicenseError(f"{path.name} thiếu username hoặc password")
        base_url = str(raw.get("base_url") or "").strip() or DEFAULT_SYNC_BASE_URL
        return SyncAccount(
            base_url=base_url.rstrip("/"), username=username, password=password
        )
    return None


def _post_login(client: httpx.Client, account: SyncAccount) -> str:
    try:
        response = client.post(
            f"{account.base_url}/api/auth/login",
            json={"username": account.username, "password": account.password},
        )
    except httpx.HTTPError as exc:
        raise SyncLicenseError(f"không kết nối được SyncServer: {exc}") from exc
    if response.status_code == 401:
        raise SyncLicenseError("sai tài khoản sync hoặc account đã bị khoá")
    if response.status_code >= 400:
        raise SyncLicenseError(f"login SyncServer lỗi HTTP {response.status_code}")
    try:
        token = str(response.json().get("token") or "")
    except ValueError as exc:
        raise SyncLicenseError("SyncServer trả về JSON không hợp lệ") from exc
    if not token:
        raise SyncLicenseError("SyncServer không trả token")
    return token


def _get_license(client: httpx.Client, account: SyncAccount, token: str) -> str:
    try:
        response = client.get(
            f"{account.base_url}/api/backup/license",
            headers={"Authorization": f"Bearer {token}"},
        )
    except httpx.HTTPError as exc:
        raise SyncLicenseError(f"không đọc được license: {exc}") from exc
    if response.status_code == 401:
        raise SyncLicenseError("token sync hết hạn hoặc bị thu hồi")
    if response.status_code >= 400:
        raise SyncLicenseError(f"đọc license lỗi HTTP {response.status_code}")
    try:
        return str(response.json().get("key") or "").strip()
    except ValueError as exc:
        raise SyncLicenseError("SyncServer trả về JSON không hợp lệ") from exc


def fetch_license_key(
    account: SyncAccount, *, timeout: float = DEFAULT_TIMEOUT
) -> str:
    """Đăng nhập rồi đọc key Pro. Chuỗi rỗng nghĩa là admin chưa đặt license."""
    with httpx.Client(timeout=timeout, follow_redirects=False) as client:
        token = _post_login(client, account)
        return _get_license(client, account, token)


def sync_license_key(*, timeout: float = DEFAULT_TIMEOUT) -> SyncLicenseResult:
    """Kéo key Pro về kho CloakBrowser. Không ném lỗi ra ngoài — app vẫn phải chạy."""
    try:
        account = load_sync_account()
    except SyncLicenseError as exc:
        return SyncLicenseResult(False, str(exc))
    if account is None:
        return SyncLicenseResult(False, "bản dựng này không nhúng tài khoản sync")

    try:
        key = fetch_license_key(account, timeout=timeout)
    except SyncLicenseError as exc:
        return SyncLicenseResult(False, str(exc))

    if not key:
        return SyncLicenseResult(False, "SyncServer chưa đặt license Pro")

    try:
        save_license_key(key)
    except CloakLicenseError as exc:
        return SyncLicenseResult(False, f"key từ sync không hợp lệ: {exc}")
    return SyncLicenseResult(True, f"đã nhận license Pro từ {account.base_url}")


def refresh_license_in_background(
    on_done=None, *, timeout: float = DEFAULT_TIMEOUT
) -> threading.Thread:
    """Chạy ở luồng nền để không giữ chân lúc khởi động khi SyncServer chết.

    CloakBrowser chỉ đọc key lúc mở browser (lần bấm Bắt đầu đầu tiên), muộn hơn
    hẳn so với lúc app lên, nên không cần chờ kết quả ở đây.
    """

    def run() -> None:
        result = sync_license_key(timeout=timeout)
        if on_done is not None:
            on_done(result)

    thread = threading.Thread(target=run, name="sync-license", daemon=True)
    thread.start()
    return thread


def sync_is_disabled() -> bool:
    """Cho phép tắt hẳn việc gọi sync khi chạy test hoặc chạy offline."""
    return os.environ.get("MUSE_DISABLE_SYNC_LICENSE", "").strip().lower() in {
        "1",
        "true",
        "yes",
    }
