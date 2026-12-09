"""Tự nạp lại session từ API theo chu kỳ `session_api.refresh_minutes`.

Dùng chung khoá "account maintenance" với nút Nạp lại ở tab Tài khoản, nên không
bao giờ thay pool khi một batch đang chạy: đến hạn mà app đang bận thì nhịp kiểm
tra sau (mỗi phút) mới nạp, tức là ngay sau khi batch xong. Lượt đã dùng nằm
trong SQLite theo tên account, nên dựng lại pool không làm mất số đếm.
"""

from __future__ import annotations

import asyncio
from collections.abc import Callable
from datetime import UTC, datetime, timedelta
from typing import Any

CHECK_INTERVAL_SECONDS = 60.0


def _auto_sync_enabled(context: Any) -> bool:
    config = context.config
    return (
        config.session_api.enabled
        and config.session_api.refresh_minutes > 0
        and config.client.mode != "demo"
        and not context.demo_accounts
    )


def refresh_due(context: Any, now: datetime) -> bool:
    if not _auto_sync_enabled(context):
        return False
    last = context.session_api_synced_at
    interval = timedelta(minutes=context.config.session_api.refresh_minutes)
    return last is None or now - last >= interval


def auto_sync_hint(context: Any) -> str:
    """Đuôi cho dòng báo cáo nạp account: lần tự nạp tới là lúc nào."""
    if not _auto_sync_enabled(context):
        return ""
    minutes = context.config.session_api.refresh_minutes
    last = context.session_api_synced_at
    if refresh_due(context, datetime.now(UTC)):
        when = "đợi batch xong" if context.generation.is_busy else "sắp chạy"
    else:
        when = f"lần tới ~{(last + timedelta(minutes=minutes)).astimezone():%H:%M}"
    return f" · tự nạp lại từ API mỗi {minutes} phút ({when})"


async def refresh_sessions_if_due(
    context: Any,
    *,
    load: Callable[..., Any],
    apply: Callable[[Any, Any], str],
    now: datetime | None = None,
) -> str | None:
    """Nạp lại account từ API nếu đã đến hạn. Trả về báo cáo, hoặc None nếu chưa làm."""
    now = now or datetime.now(UTC)
    if not refresh_due(context, now):
        return None
    if not context.generation.begin_account_maintenance():
        # Batch đang chạy, đang xoá kết quả hoặc đang nạp tay: thử lại ở nhịp sau.
        return None
    try:
        config = context.config
        try:
            loaded = await asyncio.to_thread(
                load, context.storage, config.quota, config.session_api
            )
        except Exception:
            # Không để một lỗi lặp lại bị gọi API mỗi phút.
            context.session_api_synced_at = now
            raise
        report = apply(context, loaded)
    finally:
        context.generation.end_account_maintenance()
    context.notify()
    return report


class SessionRefresher:
    """Vòng nền chạy suốt đời server, mỗi phút xem đã đến hạn nạp lại chưa."""

    def __init__(
        self,
        context: Any,
        *,
        load: Callable[..., Any],
        apply: Callable[[Any, Any], str],
        log: Callable[[str], None] = print,
        interval: float = CHECK_INTERVAL_SECONDS,
    ) -> None:
        self._context = context
        self._load = load
        self._apply = apply
        self._log = log
        self._interval = interval
        self._task: asyncio.Task[None] | None = None

    async def start(self) -> None:
        if self._task is None:
            self._task = asyncio.create_task(self._run(), name="session-api-refresh")

    async def stop(self) -> None:
        task, self._task = self._task, None
        if task is None:
            return
        task.cancel()
        await asyncio.gather(task, return_exceptions=True)

    async def _run(self) -> None:
        while True:
            await asyncio.sleep(self._interval)
            try:
                report = await refresh_sessions_if_due(
                    self._context, load=self._load, apply=self._apply
                )
            except Exception as exc:  # noqa: BLE001 - vòng nền không được chết
                # Chỉ tên lỗi: thông điệp có thể mang URL/cookie của API.
                self._log(f"Tự nạp session từ API lỗi ({type(exc).__name__})")
                continue
            if report is not None:
                self._log(f"Tự nạp session từ API: {report}")
