"""Khởi động app với giao diện React (thay NiceGUI): python run_ui.py

Đặt biến môi trường MUSE_UI=nicegui để chạy giao diện cũ (dự phòng khi chuyển).
"""

from __future__ import annotations

import asyncio
import sys
import threading
import webbrowser
from contextlib import asynccontextmanager
from pathlib import Path

import uvicorn
from fastapi import FastAPI

from muse.config import ConfigError
from muse.sqlserver_store import SqlServerError
from muse.sync_license import refresh_license_in_background, sync_is_disabled
from muse.telegram_alerts import UiErrorAlerts
from muse.ui.account_reload import cleanup_expired_accounts
from muse.ui.accounts_panel import apply_loaded_accounts, load_accounts, load_accounts_data
from muse.ui.api_server import ApiServer
from muse.ui.app import (
    UI_HOST,
    UI_PORT,
    _install_windows_socketpair_workaround,
    app_root,
    console_print,
    is_frozen,
    load_app_config,
    seed_config_example,
)
from muse.ui.context import AppContext
from muse.ui.session_refresh import SessionRefresher
from muse.ui.workers_panel import create_worker_hub
from muse.web.accounts_api import ensure_import_queue
from muse.web.app import create_web_app, default_static_dir
from muse.web.live import LiveHub
from muse.web.thumbs import warm_thumbnails


def static_dir_for(root: Path) -> Path:
    """Bản build React: cạnh .exe khi đóng gói, còn không thì web/dist trong repo."""
    if is_frozen():
        bundled = Path(getattr(sys, "_MEIPASS", root)) / "web"
        if (bundled / "index.html").is_file():
            return bundled
    return default_static_dir(root)


def build_application(context: AppContext, *, static_dir: Path | None = None) -> FastAPI:
    load_accounts(context)
    # session_api.refresh_minutes: tự nạp lại từ API khi app đang mở, đợi batch xong.
    refresher = SessionRefresher(
        context, load=load_accounts_data, apply=apply_loaded_accounts, log=console_print
    )
    # Máy worker (MuseWorker.exe) kết nối qua chính cổng API để nhận job.
    context.worker_hub = create_worker_hub(context, log=console_print)
    context.ui_alerts = UiErrorAlerts(lambda: context.config.telegram, log=console_print)
    # [api]: cổng riêng cho chương trình khác gửi prompt, luôn bắt buộc key.
    api_server = ApiServer(context, log=console_print)
    context.api_server = api_server
    ensure_import_queue(context)
    live = LiveHub(context)

    context.on_cleanup(refresher.stop)
    context.on_cleanup(context.worker_hub.close)
    context.on_cleanup(api_server.stop)
    context.on_cleanup(live.stop)

    stop_warming = threading.Event()

    async def warm() -> None:
        made = await asyncio.to_thread(warm_thumbnails, context.asset_library, stop=stop_warming)
        if made:
            console_print(f"Đã tạo sẵn {made} ảnh thu nhỏ cho Assets")

    @asynccontextmanager
    async def lifespan(_: FastAPI):
        await refresher.start()
        await api_server.start()
        await live.start()
        warming = asyncio.create_task(warm(), name="warm-thumbnails")
        context.on_cleanup(stop_warming.set)
        context.on_cleanup(warming.cancel)
        # Account bị Muse đăng xuất trong lúc app tắt: kiểm tra lại rồi xoá hẳn.
        cleaning = asyncio.create_task(cleanup_expired_accounts(context), name="clean-expired-accounts")
        context.on_cleanup(cleaning.cancel)
        try:
            yield
        finally:
            await context.shutdown()

    return create_web_app(
        context,
        live,
        api_server.queue,
        static_dir=static_dir or static_dir_for(context.root),
        lifespan=lifespan,
    )


def main() -> None:
    _install_windows_socketpair_workaround()
    root = app_root()
    seed_config_example(root)
    try:
        config = load_app_config(root)
    except ConfigError as exc:
        raise SystemExit(f"Lỗi cấu hình: {exc}") from exc
    try:
        context = AppContext(config=config, root=root)
    except SqlServerError as exc:
        # Không tự quay về file: hai nơi lưu song song sẽ làm lệch lượt dùng.
        raise SystemExit(
            f"Lỗi database: {exc}\nSửa mục [database] trong config.toml "
            'hoặc đặt backend = "files" để dùng file như trước.'
        ) from exc
    if context.storage.startup_report:
        console_print(context.storage.startup_report)
        context.generation.startup_logs.append(context.storage.startup_report)
    context.config.output_dir.mkdir(parents=True, exist_ok=True)

    app = build_application(context)
    # Key Pro nằm trên SyncServer. Kéo ở luồng nền: CloakBrowser chỉ đọc key lúc
    # mở browser nên kịp, còn SyncServer chết thì app vẫn mở bình thường.
    if not sync_is_disabled():
        refresh_license_in_background(lambda result: console_print(f"License Pro: {result.detail}"))

    url = f"http://{UI_HOST}:{UI_PORT}"
    console_print(f"Giao diện: {url}")
    if is_frozen():
        # Bản .exe không có terminal để copy URL, nên tự mở trình duyệt.
        threading.Timer(2.0, lambda: webbrowser.open(url)).start()
    server = uvicorn.Server(
        uvicorn.Config(
            app,
            host=UI_HOST,
            port=UI_PORT,
            log_level="warning",
            access_log=False,
            timeout_graceful_shutdown=5,
        )
    )
    server.run()
