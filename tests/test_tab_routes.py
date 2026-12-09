from __future__ import annotations

from nicegui import ui
from nicegui.testing import user_simulation

from muse.ui.tab_routes import TAB_ROUTES, build_route_tabs, page_title, requested_tab, tab_for_path


def test_paths_map_to_tabs_and_unknown_ones_fall_back_to_generate() -> None:
    assert tab_for_path("/workers") == "/workers"
    assert tab_for_path("/Workers/") == "/workers"
    assert tab_for_path("/assets") == "/assets"
    assert tab_for_path("/") == "/"
    assert tab_for_path("/khong-co") == "/"
    assert tab_for_path(None) == "/"
    assert page_title("/proxies") == "Proxy · Muse Media Generator"
    assert page_title("/") == "Muse Media Generator"


def build_page() -> None:
    current = requested_tab()
    tabs = build_route_tabs(current)
    with ui.tab_panels(tabs, value=current):
        for route in TAB_ROUTES:
            with ui.tab_panel(route.path):
                ui.label(f"nội dung {route.path}")


async def test_reload_on_a_tab_path_opens_that_tab() -> None:
    async with user_simulation(root=build_page) as user:
        await user.open("/workers")
        tabs = user.find(kind=ui.tabs).elements.pop()
        panels = user.find(kind=ui.tab_panels).elements.pop()
        assert tabs.value == panels.value == "/workers"

        tabs.set_value("/proxies")
        assert panels.value == "/proxies"

    async with user_simulation(root=build_page) as user:
        await user.open("/accounts/")
        assert user.find(kind=ui.tabs).elements.pop().value == "/accounts"
