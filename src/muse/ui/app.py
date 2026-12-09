"""Điểm vào UI: ghép các tab và trạng thái dùng chung."""

from __future__ import annotations

import shutil
import socket
import sys
from pathlib import Path

from nicegui import app, ui

from muse.config import Config, ConfigError, load_config
from muse.sqlserver_store import SqlServerError
from muse.sync_license import refresh_license_in_background, sync_is_disabled
from muse.telegram_alerts import UiErrorAlerts
from muse.ui.asset_media import configure_asset_route
from muse.ui.assets_panel import build_assets_tab
from muse.ui.accounts_panel import (
    apply_loaded_accounts,
    build_accounts_tab,
    load_accounts,
    load_accounts_data,
)
from muse.ui.context import CONFIG_FILENAME, AppContext
from muse.ui.generate_panel import build_generate_tab
from muse.ui.media import configure_media_route
from muse.ui.reference_media import configure_reference_route
from muse.ui.api_server import ApiServer
from muse.ui.auth import install_auth, request_user
from muse.ui.session_refresh import SessionRefresher
from muse.ui.proxies_panel import build_proxies_tab
from muse.ui.settings_panel import build_settings_tab
from muse.ui.tab_routes import APP_TITLE, build_route_tabs, requested_tab
from muse.ui.workers_panel import build_workers_tab, create_worker_hub

UI_HOST = "127.0.0.1"
UI_PORT = 8331


def _blocking_windows_socketpair(
    family: int = socket.AF_INET,
    type: int = socket.SOCK_STREAM,
    proto: int = 0,
) -> tuple[socket.socket, socket.socket]:
    """Create a loopback socket pair without Windows' racy non-blocking connect."""

    if family not in {socket.AF_INET, socket.AF_INET6}:
        raise ValueError("Only AF_INET and AF_INET6 are supported")
    if type != socket.SOCK_STREAM or proto != 0:
        raise ValueError("Only SOCK_STREAM with protocol zero is supported")
    host = "127.0.0.1" if family == socket.AF_INET else "::1"
    listener = socket.socket(family, type, proto)
    client = socket.socket(family, type, proto)
    server: socket.socket | None = None
    try:
        listener.settimeout(5.0)
        listener.bind((host, 0))
        listener.listen(1)
        client.settimeout(5.0)
        client.connect(listener.getsockname())
        server, _ = listener.accept()
        client.settimeout(None)
        server.settimeout(None)
        if (
            server.getsockname() != client.getpeername()
            or client.getsockname() != server.getpeername()
        ):
            raise ConnectionError("Unexpected socket-pair peer")
        return server, client
    except Exception:
        client.close()
        if server is not None:
            server.close()
        raise
    finally:
        listener.close()


def _install_windows_socketpair_workaround() -> None:
    """Keep asyncio startup reliable on hosts where Python 3.13 can hang."""

    if sys.platform == "win32":
        socket.socketpair = _blocking_windows_socketpair


def console_print(message: str) -> None:
    """In ra console mà không chết vì bảng mã.

    Console Windows mặc định là cp1252/cp850, không mã hoá nổi tiếng Việt có dấu;
    print() thẳng sẽ ném UnicodeEncodeError và nuốt mất chính thông báo đó.
    """
    try:
        print(message)
    except UnicodeEncodeError:
        print(message.encode("ascii", "replace").decode("ascii"))


def is_frozen() -> bool:
    """True khi đang chạy từ bản .exe do PyInstaller đóng gói."""
    return getattr(sys, "frozen", False) and hasattr(sys, "_MEIPASS")


def app_root() -> Path:
    """Thư mục giữ dữ liệu người dùng: config, sessions, output, lịch sử job.

    Chạy từ mã nguồn thì đó là gốc repo. Chạy từ .exe thì phải là thư mục chứa
    .exe — không phải _MEIPASS, vì thư mục giải nén tạm đó bị xóa lúc thoát và
    sẽ mang theo toàn bộ session lẫn video của người dùng.
    """
    if is_frozen():
        return Path(sys.executable).resolve().parent
    return Path(__file__).resolve().parents[3]


def seed_config_example(root: Path) -> None:
    """Chép config mẫu ra cạnh .exe ở lần chạy đầu để người dùng sửa được."""
    if not is_frozen():
        return
    if (root / CONFIG_FILENAME).exists() or (root / "config.example.toml").exists():
        return
    bundled = Path(sys._MEIPASS) / "config.example.toml"
    if bundled.is_file():
        shutil.copyfile(bundled, root / "config.example.toml")


def load_app_config(root: Path) -> Config:
    path = root / CONFIG_FILENAME
    if path.exists():
        return load_config(path)
    example = root / "config.example.toml"
    if example.exists():
        return load_config(example)
    raise ConfigError(f"không tìm thấy {CONFIG_FILENAME}")


def build_dashboard(context: AppContext) -> None:
    # Uploader mặc định hiện "0.0B / 0.00%" — vô nghĩa với file prompt vài KB.
    ui.add_css(".q-uploader__subtitle { display: none; } .q-uploader { max-height: 92px; }")

    with ui.header().classes("items-center justify-between bg-slate-800 px-4 py-2"):
        ui.label("Muse Media Generator").classes("text-lg font-semibold")
        with ui.row().classes("items-center gap-4"):
            summary = ui.label("—").classes("text-sm opacity-80")
            username = request_user(getattr(ui.context.client, "request", None))
            if username:
                with ui.row().classes("items-center gap-1"):
                    ui.icon("person").classes("text-base")
                    ui.label(username).classes("text-sm")
                ui.link("Đăng xuất", "/logout").classes("text-sm text-white")

    # Mỗi tab một đường dẫn (/workers, /assets...), F5 vẫn ở tab đang mở.
    current = requested_tab()
    tabs = build_route_tabs(current)

    # Hai tab Tạo dùng chung hàng đợi, bảng kết quả và nhật ký.
    log_views: list = []
    with ui.tab_panels(tabs, value=current).classes("w-full"):
        with ui.tab_panel("/"):
            build_generate_tab(context, log_views=log_views)
        with ui.tab_panel("/pro"):
            build_generate_tab(context, pro=True, log_views=log_views)
        with ui.tab_panel("/assets"):
            build_assets_tab(context)
        with ui.tab_panel("/accounts"):
            build_accounts_tab(context)
        with ui.tab_panel("/proxies"):
            build_proxies_tab(context)
        with ui.tab_panel("/workers"):
            build_workers_tab(context)
        with ui.tab_panel("/settings"):
            build_settings_tab(context)

    def refresh_summary() -> None:
        count = len(context.sessions)
        summary.text = (
            f"{count} account · {context.config.quota.per_day} video/ngày · "
            f"{context.config.runner.concurrency} luồng"
            if count
            else "Chưa nạp account"
        )

    unsubscribe_summary = context.on_change(refresh_summary)
    ui.context.client.on_delete(unsubscribe_summary)
    ui.timer(2.0, refresh_summary)
    refresh_summary()

    # Trang đang mở giữ websocket, không đi qua middleware nữa: tài khoản bị xoá hoặc
    # đổi mật khẩu thì tự đưa về trang đăng nhập.
    signed_in = context.users.get(username) if username else None

    def check_session() -> None:
        current = context.users.get(username) if username else None
        if signed_in is not None and (
            current is None or current.password_hash != signed_in.password_hash
        ):
            ui.navigate.to("/login")

    ui.timer(5.0, check_session)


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
    configure_media_route(context.config.output_dir)
    configure_reference_route(context.reference_store)
    configure_asset_route(context.asset_library)
    load_accounts(context)
    # session_api.refresh_minutes: tự nạp lại từ API khi app đang mở, đợi batch xong.
    refresher = SessionRefresher(
        context, load=load_accounts_data, apply=apply_loaded_accounts, log=console_print
    )
    app.on_startup(refresher.start)
    context.on_cleanup(refresher.stop)
    # Máy worker (MuseWorker.exe) kết nối qua chính cổng API này để nhận job.
    context.worker_hub = create_worker_hub(context, log=console_print)
    context.ui_alerts = UiErrorAlerts(lambda: context.config.telegram, log=console_print)
    context.on_cleanup(context.worker_hub.close)
    # [api]: cổng riêng cho chương trình khác gửi prompt, luôn bắt buộc key.
    api_server = ApiServer(context, log=console_print)
    app.on_startup(api_server.start)
    context.on_cleanup(api_server.stop)
    # Key Pro nằm trên SyncServer. Kéo ở luồng nền: CloakBrowser chỉ đọc key lúc
    # mở browser nên kịp, còn SyncServer chết thì app vẫn mở bình thường.
    if not sync_is_disabled():
        refresh_license_in_background(
            lambda result: console_print(f"License Pro: {result.detail}")
        )
    # Ai mở giao diện cũng phải đăng nhập (cả trên máy này); chưa có tài khoản thì /setup.
    install_auth(app, context.users)
    app.on_shutdown(context.shutdown)
    ui.run(
        root=lambda: build_dashboard(context),
        title=APP_TITLE,
        reload=False,
        # Bản .exe không có terminal để copy URL, nên tự mở trình duyệt.
        show=is_frozen(),
        host=UI_HOST,
        port=UI_PORT,
        favicon="🎬",
    )


if __name__ in {"__main__", "__mp_main__"}:
    main()
