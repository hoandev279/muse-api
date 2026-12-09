from __future__ import annotations

import asyncio
from datetime import UTC, datetime
from pathlib import Path

from nicegui import ui
from nicegui.elements.upload_files import SmallFileUpload
from nicegui.testing import user_simulation

from muse.accounts import AccountPool
from muse.config import ClientConfig, Config
from muse.ui.accounts_panel import build_accounts_tab, publish_sessions
from muse.ui.context import AppContext
from muse.ui.session_import_queue import SessionImportQueue


def cookies_txt(session_id: str) -> bytes:
    return f".muse.ai\tTRUE\t/\tTRUE\t4102444800\thatch_sess\t{session_id}\n".encode()


def make_context(tmp_path: Path) -> AppContext:
    config = Config(tmp_path / "sessions", tmp_path / "output", client=ClientConfig(mode="demo"))
    context = AppContext(config=config, root=tmp_path)
    context.storage.import_session_file("old.txt", cookies_txt("old"))
    sessions, _ = context.storage.load_sessions()
    context.sessions = sessions
    context.pool = AccountPool(sessions, config.quota, store=context.storage.account_state_store())
    return context


async def wait_for(condition, timeout: float = 5.0) -> None:
    for _ in range(int(timeout / 0.05)):
        if condition():
            return
        await asyncio.sleep(0.05)
    raise AssertionError("hết thời gian chờ")


async def test_cookie_import_reaches_the_live_pool_while_a_batch_is_running(tmp_path: Path) -> None:
    context = make_context(tmp_path)
    (old,) = context.sessions
    # Batch đang chạy: trước đây mọi file nhập vào đều bị từ chối.
    context.generation.state.set_running(True)

    async with user_simulation(root=lambda: build_accounts_tab(context)) as user:
        await user.open("/")
        upload = user.find(kind=ui.upload).elements.pop()
        table = user.find(kind=ui.table).elements.pop()

        await upload.handle_uploads(
            [
                SmallFileUpload("new-1.txt", "text/plain", cookies_txt("new-1")),
                SmallFileUpload("new-2.txt", "text/plain", cookies_txt("new-2")),
            ]
        )
        await wait_for(lambda: len(context.sessions) == 3 and len(table.rows) == 3)

        accounts = {entry["account"] for entry in context.pool.usage(datetime.now(UTC))}
        assert len(accounts) == 3 and old.account in accounts
        assert {s.account for s in context.sessions} == accounts
        assert context.generation.state.is_running, "nhập cookie không được dừng batch"
        await user.should_see("2 file: 2 tài khoản mới, 0 cập nhật cookie, 0 lỗi", retries=30)
        # Hai tài khoản vừa nhập nằm trên tài khoản cũ.
        assert table.rows[-1]["account"] == old.account


async def test_reimporting_an_existing_account_says_it_was_updated(tmp_path: Path) -> None:
    context = make_context(tmp_path)
    (old,) = context.sessions
    context.generation.state.set_running(True)

    async with user_simulation(root=lambda: build_accounts_tab(context)) as user:
        await user.open("/")
        upload = user.find(kind=ui.upload).elements.pop()

        await upload.handle_uploads(
            [
                SmallFileUpload("again.txt", "text/plain", cookies_txt("old")),
                SmallFileUpload("bad.txt", "text/plain", b"khong phai cookie"),
                SmallFileUpload("virus.exe", "application/octet-stream", b"MZ"),
            ]
        )
        await user.should_see("3 file: 0 tài khoản mới, 1 cập nhật cookie, 2 lỗi", retries=30)
        await user.should_see("virus.exe", retries=5)
        await user.should_see("bad.txt", retries=5)
        assert [s.account for s in context.sessions] == [old.account]


async def test_hundreds_of_files_import_in_batches_without_flooding_the_page(tmp_path: Path) -> None:
    context = make_context(tmp_path)
    notifications = 0
    original_notify = context.notify

    def counting_notify() -> None:
        nonlocal notifications
        notifications += 1
        original_notify()

    context.notify = counting_notify  # type: ignore[method-assign]
    published_batches: list[int] = []

    async def publish(ctx: AppContext, accounts: list[str]) -> bool:
        published_batches.append(len(accounts))
        return await publish_sessions(ctx, accounts)

    queue = SessionImportQueue(context, publish=publish, batch_size=25)
    for n in range(150):
        queue.add(f"s{n}.txt", cookies_txt(f"sid-{n}"))
    assert queue.running and queue.status_text().startswith("Đang nhập 0/150")

    await queue.wait_idle()

    assert len(context.sessions) == 151
    assert len(context.pool.snapshot()) == 151
    assert published_batches == [25] * 6, "đưa vào pool theo lô, không theo từng file"
    # Mỗi lô: một lần cập nhật pool + một lần báo tiến độ; cộng một lần khi xong.
    assert notifications <= 2 * 6 + 1
    assert queue.run is not None and queue.run.summary() == (
        "150 file: 150 tài khoản mới, 0 cập nhật cookie, 0 lỗi"
    )
    assert queue.status_text().startswith("Xong lúc")


async def test_new_accounts_get_one_identity_sweep_after_the_whole_upload(tmp_path: Path) -> None:
    context = make_context(tmp_path)
    swept: list[tuple[str, ...]] = []

    async def sweep(accounts) -> None:
        swept.append(tuple(sorted(accounts)))

    queue = SessionImportQueue(context, publish=publish_sessions, sweep=sweep, batch_size=10)
    for n in range(30):
        queue.add(f"s{n}.txt", cookies_txt(f"sid-{n}"))
    queue.add("old-again.txt", cookies_txt("old"))
    await queue.wait_idle()
    await wait_for(lambda: bool(swept))

    assert len(swept) == 1, "một lượt cho cả đợt, không phải mỗi file một lượt"
    assert len(swept[0]) == 30, "tài khoản chỉ cập nhật cookie không cần lấy lại email"
