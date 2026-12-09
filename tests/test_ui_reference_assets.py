from __future__ import annotations

import asyncio
from pathlib import Path

from nicegui import ui
from nicegui.testing import user_simulation

from muse.accounts import AccountPool, QuotaPolicy
from muse.client import solid_png
from muse.config import ClientConfig, Config
from muse.ui.context import AppContext
from muse.ui.generate_panel import build_generate_tab
from muse.ui.state import demo_sessions


def make_context(tmp_path: Path):
    config = Config(tmp_path / "sessions", tmp_path / "output", client=ClientConfig(mode="demo"))
    context = AppContext(config=config, root=tmp_path)
    context.sessions = demo_sessions(2)
    context.pool = AccountPool(context.sessions, QuotaPolicy(per_day=10))
    project = context.asset_library.create_project("Mo va Bap")
    mo = context.asset_library.add_asset(project.id, "mo1", "mo.png", solid_png(8, (90, 200, 160)))
    bap = context.asset_library.add_asset(project.id, "bap1", "bap.png", solid_png(8, (240, 140, 40)))
    context.active_asset_project_id = project.id
    return context, mo, bap


async def wait_for_results(context: AppContext) -> None:
    # state.is_running chỉ tắt ở nhịp timer kế tiếp của giao diện, sau is_busy.
    for _ in range(200):
        runtime = context.generation
        if runtime.state.results and not runtime.is_busy and not runtime.state.is_running:
            return
        await asyncio.sleep(0.05)


async def test_reference_images_can_be_picked_from_assets(tmp_path: Path) -> None:
    context, mo, bap = make_context(tmp_path)

    async with user_simulation(root=lambda: build_generate_tab(context)) as user:
        await user.open("/")
        user.find("Chọn từ Assets").click()
        await user.should_see("Chọn ảnh từ Assets")
        user.find(marker="asset-mo1").click()
        user.find(marker="asset-bap1").click()
        user.find(marker="asset-bap1").click()  # bấm lần nữa là bỏ chọn
        user.find("Thêm 1 ảnh").click()
        await user.should_see("Đã thêm 1 ảnh từ Assets")
        user.find(kind=ui.textarea).type("Mo trượt trên sân trường")
        user.find("Bắt đầu").click()
        await wait_for_results(context)

    (result,) = context.generation.state.results.values()
    # Ảnh Assets đi vào job như ảnh tham chiếu dùng chung, hiện theo @alias.
    assert result.job.references == (str(mo.path),)
    assert result.job.reference_previews == (("@mo1", mo.url),)


async def test_asset_picked_and_mentioned_is_attached_once_and_never_deleted(
    tmp_path: Path,
) -> None:
    context, mo, _ = make_context(tmp_path)

    async with user_simulation(root=lambda: build_generate_tab(context)) as user:
        await user.open("/")
        user.find("Chọn từ Assets").click()
        user.find(marker="asset-mo1").click()
        user.find("Thêm 1 ảnh").click()
        user.find(kind=ui.textarea).type("@mo1 chạy quanh sân")
        user.find("Bắt đầu").click()
        await wait_for_results(context)
        # Bỏ ảnh Assets khỏi danh sách: file trong thư viện vẫn còn. Nút Bỏ mở lại
        # ở nhịp timer kế tiếp sau khi batch xong.
        remove = user.find(kind=ui.button, content="Bỏ")
        for _ in range(40):
            if not any(button.props.get("disable") for button in remove.elements):
                break
            await asyncio.sleep(0.05)
        remove.click()
        await user.should_see("Chưa chọn ảnh")

    (result,) = context.generation.state.results.values()
    assert result.job.references == (str(mo.path),)
    assert mo.path.exists()
    assert [asset.alias for asset in context.asset_library.list_assets(mo.project_id)] != []
