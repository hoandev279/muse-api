"""Mỗi tab một đường dẫn (/workers, /assets...): F5 hay gửi link mở đúng tab.

Trang gốc của NiceGUI (ui.run(root=...)) nhận mọi đường dẫn chưa có route riêng,
nên chỉ cần đọc đường dẫn lúc dựng trang. Đổi tab thì pushState (không tải lại
trang, không dựng lại tab nào); Back/Forward của trình duyệt đổi tab theo.
"""

from __future__ import annotations

import json
from dataclasses import dataclass

from nicegui import ui

APP_TITLE = "Muse Media Generator"
HOME = "/"
ROUTE_EVENT = "muse-route"


@dataclass(frozen=True)
class TabRoute:
    path: str
    label: str
    icon: str


TAB_ROUTES: tuple[TabRoute, ...] = (
    TabRoute(HOME, "Tạo ảnh / video", "auto_awesome"),
    TabRoute("/pro", "Tạo bằng Pro (thử)", "science"),
    TabRoute("/assets", "Assets", "perm_media"),
    TabRoute("/accounts", "Tài khoản", "group"),
    TabRoute("/proxies", "Proxy", "vpn_lock"),
    TabRoute("/workers", "Máy worker", "dns"),
    TabRoute("/settings", "Cấu hình", "settings"),
)
_BY_PATH = {route.path: route for route in TAB_ROUTES}


def tab_for_path(path: str | None) -> str:
    """Đường dẫn → tab (không phân biệt hoa thường, bỏ "/" cuối); lạ thì về tab Tạo."""
    wanted = "/" + (path or "").strip("/").lower()
    return wanted if wanted in _BY_PATH else HOME


def page_title(path: str) -> str:
    route = _BY_PATH.get(path)
    return APP_TITLE if route is None or route.path == HOME else f"{route.label} · {APP_TITLE}"


def requested_tab() -> str:
    request = getattr(ui.context.client, "request", None)
    return tab_for_path(request.url.path if request is not None else HOME)


def build_route_tabs(current: str) -> ui.tabs:
    """Thanh tab, tên mỗi tab là đường dẫn của nó; giữ URL và tiêu đề khớp tab đang mở."""
    with ui.tabs(value=current).classes("w-full") as tabs:
        for route in TAB_ROUTES:
            ui.tab(route.path, label=route.label, icon=route.icon)

    def on_change(event: object) -> None:
        path = tab_for_path(str(getattr(event, "value", None) or HOME))
        ui.page_title(page_title(path))
        target = json.dumps(path)
        # Đổi do Back/Forward thì URL đã đúng sẵn: không đẩy thêm lịch sử.
        ui.run_javascript(f"if (location.pathname !== {target}) history.pushState(null, '', {target});")

    tabs.on_value_change(on_change)
    ui.on(ROUTE_EVENT, lambda event: tabs.set_value(tab_for_path(str(event.args))))
    ui.page_title(page_title(current))
    target = json.dumps(current)
    # Đường dẫn lạ hay viết khác (/Workers/) thì sửa lại cho khớp tab đang hiện.
    ui.add_body_html(
        "<script>"
        f"if (location.pathname !== {target}) history.replaceState(null, '', {target} + location.search);"
        f"window.addEventListener('popstate', () => emitEvent({json.dumps(ROUTE_EVENT)}, location.pathname));"
        "</script>"
    )
    return tabs
