from __future__ import annotations

from pathlib import Path

from nicegui import ui
from nicegui.testing import user_simulation

from muse.accounts import AccountPool, QuotaPolicy
from muse.config import ClientConfig, Config
from muse.jobs import build_jobs
from muse.ui.context import AppContext
from muse.ui.generate_panel import build_generate_tab
from muse.ui.state import demo_sessions

LONG_PROMPT = "【Reference Asset Roles】 " + "Define a vast schoolyard. " * 400


def make_context(tmp_path: Path, jobs: int) -> AppContext:
    config = Config(tmp_path / "sessions", tmp_path / "output", client=ClientConfig(mode="demo"))
    context = AppContext(config=config, root=tmp_path)
    context.sessions = demo_sessions(2)
    context.pool = AccountPool(context.sessions, QuotaPolicy(per_day=10))
    context.generation.state.append(build_jobs(tuple(f"{LONG_PROMPT} #{n}" for n in range(jobs))))
    return context


async def test_table_shows_only_the_newest_rows_without_full_prompts(tmp_path: Path) -> None:
    context = make_context(tmp_path, 250)

    async with user_simulation(root=lambda: build_generate_tab(context)) as user:
        await user.open("/")
        await user.should_see("Đang hiện 200/250 kết quả")
        table = user.find(marker="results-table").elements.pop()

        assert [row["index"] for row in table.rows] == list(range(250, 50, -1))
        # Bảng chỉ mang bản rút gọn; prompt dài không còn đi xuống trình duyệt.
        assert all("prompt_full" not in row for row in table.rows)
        assert all(len(str(row["prompt"])) <= 91 for row in table.rows)

        select = user.find("Hiện").elements.pop()
        select.value = 0
        await user.should_see("Đang hiện 250/250 kết quả")
        assert len(table.rows) == 250
