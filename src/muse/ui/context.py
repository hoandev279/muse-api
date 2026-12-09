"""Trạng thái dùng chung giữa các tab."""

from __future__ import annotations

import inspect
from collections.abc import Callable
from dataclasses import dataclass, field
from datetime import datetime
from pathlib import Path
from typing import Any

from muse.accounts import AccountPool
from muse.asset_library import AssetLibrary
from muse.config import Config
from muse.reference_store import ReferenceStore
from muse.session_store import Session
from muse.storage import Storage, open_storage
from muse.ui.generation_runtime import GenerationRuntime
from muse.user_store import UserDirectory

CONFIG_FILENAME = "config.toml"


@dataclass
class AppContext:
    config: Config
    root: Path
    sessions: tuple[Session, ...] = ()
    load_report: str = "chưa nạp"
    pool: AccountPool | None = None
    # Lần gần nhất đã gọi API session (UTC); hẹn giờ tự nạp lại tính từ đây.
    session_api_synced_at: datetime | None = None
    # Đang xem account giả lập: tự nạp lại không được thay chúng bằng account thật.
    demo_accounts: bool = False
    # Trạng thái server API tạo video, để tab Cấu hình hiển thị.
    api_status: str = "Tắt"
    reference_store: ReferenceStore = field(default_factory=ReferenceStore)
    asset_library: AssetLibrary = field(init=False)
    # File + SQLite hoặc SQL Server, theo [database].backend; mở một lần lúc khởi động.
    storage: Storage = field(init=False)
    # Tài khoản đăng nhập giao diện (cùng nơi lưu với storage).
    users: UserDirectory = field(init=False)
    generation: GenerationRuntime = field(init=False)
    active_asset_project_id: str | None = None
    # Lượt lấy email/SĐT từ Muse (một lượt cho cả app, mọi tab trình duyệt cùng thấy).
    identity_sweep_running: bool = False
    identity_sweep_status: str = ""
    # Các máy worker (MuseWorker.exe) kết nối qua API; None = chỉ chạy trên máy này.
    worker_hub: Any = None
    # Đếm lỗi giao diện Muse theo máy và nhắn Telegram (UiErrorAlerts).
    ui_alerts: Any = None
    # Hàng đợi nhập file session (một cho cả app, sống qua việc tải lại trang).
    session_imports: Any = None
    # Tab Proxy: kết quả kiểm tra proxy (theo khoá proxy), dùng chung mọi trang.
    proxy_checks: dict = field(default_factory=dict)
    proxy_check_running: bool = False
    proxy_check_status: str = ""
    listeners: list = field(default_factory=list)
    cleanup_callbacks: list[Callable] = field(default_factory=list)

    def __post_init__(self) -> None:
        self.asset_library = AssetLibrary(self.root / "asset_library")
        self.storage = open_storage(self.config, self.root)
        self.users = UserDirectory(self.storage.user_store())
        self.generation = GenerationRuntime(
            self.root,
            timezone=self.config.quota.timezone,
            history_factory=self.storage.job_history_store,
        )

    @property
    def config_path(self) -> Path:
        return self.root / CONFIG_FILENAME

    def on_change(self, callback) -> Callable[[], None]:
        """Đăng ký hàm chạy lại khi config hoặc danh sách session đổi."""
        self.listeners.append(callback)

        def unsubscribe() -> None:
            try:
                self.listeners.remove(callback)
            except ValueError:
                pass

        return unsubscribe

    def notify(self) -> None:
        for callback in tuple(self.listeners):
            try:
                callback()
            except Exception:  # noqa: BLE001 - one stale UI must not block active clients
                continue

    def on_cleanup(self, callback: Callable) -> None:
        self.cleanup_callbacks.append(callback)

    async def shutdown(self) -> None:
        """Best-effort cleanup for active clients and private temporary media."""
        await self.generation.shutdown()
        for callback in reversed(tuple(self.cleanup_callbacks)):
            try:
                result = callback()
                if inspect.isawaitable(result):
                    await result
            except Exception:  # noqa: BLE001 - one cleanup must not block the rest
                continue
        self.cleanup_callbacks.clear()
        self.reference_store.close()
