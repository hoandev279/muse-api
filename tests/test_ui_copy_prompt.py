from __future__ import annotations

import json
import re
from pathlib import Path

from nicegui import ui
from nicegui.testing import user_simulation

from muse.accounts import AccountPool, QuotaPolicy
from muse.config import ClientConfig, Config
from muse.jobs import build_jobs
from muse.ui.context import AppContext
from muse.ui.generate_panel import build_generate_tab
from muse.ui.state import demo_sessions

LONG_PROMPT = "【Reference Asset Roles】\n@mo1 is Image 1\n" + "Define a vast schoolyard. " * 400


def make_context(tmp_path: Path) -> AppContext:
    config = Config(tmp_path / "sessions", tmp_path / "output", client=ClientConfig(mode="demo"))
    context = AppContext(config=config, root=tmp_path)
    context.sessions = demo_sessions(2)
    context.pool = AccountPool(context.sessions, QuotaPolicy(per_day=10))
    context.generation.state.append(build_jobs((LONG_PROMPT, "chú chó vàng")))
    return context


def capture_clipboard(user) -> list[str]:
    copied: list[str] = []

    def write(match: re.Match) -> bool:
        # Lệnh JS là "(<hàm copy>)(<chuỗi JSON>)": lấy lại đúng chuỗi được copy.
        copied.append(json.loads(match.group(1)))
        return True

    user.javascript_rules[re.compile(r"(?s).*clipboard.*\)\((\".*\")\)$")] = write
    return copied


async def test_row_copy_button_copies_the_full_prompt(tmp_path: Path) -> None:
    context = make_context(tmp_path)

    async with user_simulation(root=lambda: build_generate_tab(context)) as user:
        await user.open("/")
        copied = capture_clipboard(user)
        index = min(context.generation.state.results)
        user.find(marker="results-table").trigger("copy_prompt", index)
        await user.should_see(f"Đã copy prompt #{index}")

    # Cột Prompt chỉ hiện bản rút gọn; copy phải ra nguyên văn, kể cả xuống dòng.
    assert copied == [LONG_PROMPT]


async def test_toolbar_copy_joins_the_selected_prompts(tmp_path: Path) -> None:
    context = make_context(tmp_path)

    async with user_simulation(root=lambda: build_generate_tab(context)) as user:
        await user.open("/")
        copied = capture_clipboard(user)
        table = user.find(marker="results-table").elements.pop()
        table.selected = list(table.rows)
        user.find("Copy prompt").click()
        await user.should_see("Đã copy 2 prompt")

    prompts = [result.job.prompt for _, result in sorted(context.generation.state.results.items())]
    assert copied == ["\n\n---\n\n".join(prompts)]
