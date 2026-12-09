"""Testable orchestration for the Accounts tab reload/revalidation action."""

from __future__ import annotations

import asyncio
from collections.abc import Callable, Collection
from datetime import datetime

from muse.account_identity import (
    IdentitySweepResult,
    accounts_missing_identity,
    sweep_login_identities,
)
from muse.account_revalidation import RevalidationResult, revalidate_expired_accounts
from muse.accounts import AccountState
from muse.client import VideoClient
from muse.client_factory import create_video_client
from muse.config import Config


class ReloadContext:
    config: Config
    pool: object
    generation: object


def _consume_close_result(task: asyncio.Task) -> None:
    try:
        task.exception()
    except (Exception, asyncio.CancelledError):
        pass


async def _close_client_best_effort(client, timeout: float) -> None:
    close_task = asyncio.create_task(client.aclose())
    try:
        done, _ = await asyncio.wait({close_task}, timeout=timeout)
    except asyncio.CancelledError:
        close_task.cancel()
        close_task.add_done_callback(_consume_close_result)
        raise
    if done:
        await asyncio.gather(close_task, return_exceptions=True)
        return
    close_task.cancel()
    close_task.add_done_callback(_consume_close_result)


async def revalidate_context_accounts(
    context,
    *,
    client_factory: Callable[[Config], VideoClient] = create_video_client,
    close_timeout: float = 3.0,
    all_accounts: bool = False,
) -> RevalidationResult | None:
    """Kiểm tra lại account hết hạn: còn đăng nhập thì dùng lại, Muse xác nhận đã đăng
    xuất (401) thì xoá hẳn khỏi pool và kho. Lỗi tạm thời thì giữ nguyên để lần sau thử."""
    pool = context.pool
    if context.config.client.mode == "demo" or pool is None:
        return None
    # Account bị Muse khoá hẳn (BLOCKED) thì xoá luôn. Khoá riêng việc tạo video theo vùng
    # (video_blocked_at) không phải BLOCKED nên không bị xoá ở đây.
    blocked = tuple(a.key for a in pool.snapshot() if a.state == AccountState.BLOCKED)
    if blocked:
        await delete_accounts(context, blocked)
        pool = context.pool
        if pool is None:
            return None
    if not all_accounts and not any(account.state == AccountState.EXPIRED for account in pool.snapshot()):
        return None

    client = client_factory(context.config)
    try:
        result = await revalidate_expired_accounts(pool, client, all_accounts=all_accounts)
    finally:
        await _close_client_best_effort(client, close_timeout)
    await delete_accounts(context, result.expired_keys)
    return result


async def delete_accounts(context, keys: Collection[str]) -> tuple[str, ...]:
    """Xoá hẳn account khỏi pool và kho (session + lượt dùng). Account đang chạy job thì để lại."""
    pool = context.pool
    if pool is None or not keys:
        return ()
    removed = await pool.remove(keys)
    if not removed:
        return ()
    gone = set(removed)
    context.sessions = tuple(s for s in context.sessions if s.account not in gone)
    if pool is context.pool and not pool.snapshot():
        # Không còn account: lần nhập sau dựng pool mới từ kho (publish_sessions).
        context.pool = None
    await asyncio.to_thread(context.storage.delete_sessions, removed)
    context.notify()
    return removed


async def cleanup_expired_accounts(context) -> None:
    """Chạy nền (mở app, batch xong): kiểm tra rồi xoá account đã bị Muse đăng xuất."""
    if context.generation.is_account_maintenance:
        return  # "Nạp lại" đang chạy cũng tự kiểm tra và xoá
    try:
        await revalidate_context_accounts(context)
    except Exception as exc:  # noqa: BLE001 - việc dọn nền không được làm sập app
        context.load_report = f"{context.load_report}; không dọn được account hết hạn: {exc}"
        context.notify()


async def run_identity_sweep(
    context,
    *,
    only: Collection[str] | None = None,
    client_factory: Callable[[Config], VideoClient] = create_video_client,
    close_timeout: float = 5.0,
) -> IdentitySweepResult | None:
    """Lấy email/SĐT cho tài khoản chưa có (một lượt cho cả app); tiến độ ở context."""

    pool = context.pool
    if (
        context.identity_sweep_running
        or pool is None
        or context.demo_accounts
        or context.config.client.mode == "demo"
    ):
        return None
    targets = accounts_missing_identity(pool, only)
    if not targets:
        if only is None:
            context.identity_sweep_status = "Mọi tài khoản còn đăng nhập đều đã có email/SĐT"
            context.notify()
        return None

    context.identity_sweep_running = True
    context.identity_sweep_status = f"Đang lấy email/SĐT: 0/{len(targets)}"
    context.notify()

    async def save(account: str, identity: str):
        session = await asyncio.to_thread(context.storage.set_login_identity, account, identity)
        if session is not None:
            context.sessions = tuple(
                session if existing.account == account else existing
                for existing in context.sessions
            )
        return session

    def progress(done: int, total: int, found: int, logged_out: int) -> None:
        context.identity_sweep_status = (
            f"Đang lấy email/SĐT: {done}/{total} · {found} có email/SĐT · "
            f"{logged_out} đã bị đăng xuất"
        )
        context.notify()

    client = client_factory(context.config)
    result: IdentitySweepResult | None = None
    try:
        result = await sweep_login_identities(pool, client, save, only=only, on_progress=progress)
        context.identity_sweep_status = f"Xong lúc {datetime.now():%H:%M}: {result.report}"
    except Exception as exc:  # noqa: BLE001 - báo lên giao diện, không làm sập app
        context.identity_sweep_status = f"Lấy email/SĐT lỗi: {exc}"
    finally:
        context.identity_sweep_running = False
        await _close_client_best_effort(client, close_timeout)
        context.notify()
    return result
