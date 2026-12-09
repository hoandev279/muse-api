"""Chạy một batch job trên runtime dùng chung — cho cả tab Tạo lẫn HTTP API.

Hai đường vào cùng giữ một khoá (GenerationRuntime.begin_run), cùng pool account,
cùng bảng kết quả và cùng lịch sử SQLite, nên không bao giờ có hai batch song song
tranh nhau account.
"""

from __future__ import annotations

import asyncio
from dataclasses import replace
from typing import Any

from muse.accounts import AccountState
from muse.client_factory import create_video_client, pool_for_run
from muse.jobs import Job
from muse.runner import EventKind, Runner, RunnerEvent
from muse.ui.account_reload import cleanup_expired_accounts
from muse.workers.distributed import DistributedClient

MODE_LABELS = {
    "real": "Muse chạy ẩn (không hiện cửa sổ)",
    "browser": "Muse qua trình duyệt quan sát",
    "demo": "Demo",
}


class BatchStartError(RuntimeError):
    """Batch không khởi động được; thông điệp hiện thẳng cho người dùng."""


def busy_message(runtime: Any) -> str:
    if runtime.is_deleting:
        return "Đang xóa kết quả"
    if runtime.is_account_maintenance:
        return "Đang nạp lại account, thử lại sau ít giây"
    return "Một batch đang chạy"


def launch_batch(context: Any, jobs: tuple[Job, ...], *, replace_all: bool) -> None:
    """Đưa jobs vào bảng rồi chạy nền. Ném BatchStartError nếu chưa chạy được.

    replace_all=True thêm jobs mới lên đầu bảng; False đánh dấu lại các hàng đã có
    (chạy lại lỗi, chạy lại hàng chọn, job API đang chờ).
    """
    runtime = context.generation
    persistent_pool = context.pool
    if persistent_pool is None:
        raise BatchStartError("Chưa có account — sang tab Tài khoản để nạp")
    if not runtime.begin_run():
        raise BatchStartError(busy_message(runtime))

    config = context.config
    try:
        pool = pool_for_run(config, context.sessions, persistent_pool)
        pool.set_per_account(config.runner.per_account)
        client = create_video_client(config)
    except Exception as exc:  # noqa: BLE001
        runtime.end_run()
        raise BatchStartError(f"Không khởi tạo được client: {exc}") from exc
    runner_config = (
        replace(config.runner, poll_interval=0.25)
        if config.client.mode == "demo"
        else config.runner
    )
    hub = getattr(context, "worker_hub", None)
    if hub is not None:
        # Máy chủ chạy tối đa runner.concurrency job; phần còn lại sang máy worker.
        client = DistributedClient(client, hub, local_slots=config.runner.concurrency)
        runner_config = replace(runner_config, concurrency=client.capacity())
    alerts = getattr(context, "ui_alerts", None)
    runner = Runner(
        pool=pool,
        client=client,
        config=runner_config,
        output_dir=config.output_dir,
        on_event=runtime.capture,
        # [telegram]: nhắn khi một máy lỗi giao diện Muse nhiều lần liên tiếp.
        on_attempt=alerts.record if alerts is not None else None,
    )
    if isinstance(client, DistributedClient):
        client.on_capacity_change(runner.set_concurrency)

    if replace_all:
        runtime.state.append(jobs)
    else:
        runtime.state.requeue(jobs)

    runtime.active_runner = runner
    runtime.active_client = client
    runtime.capture(
        RunnerEvent(kind=EventKind.LOG, message=f"Chế độ: {MODE_LABELS[config.client.mode]}")
    )
    runtime.active_task = asyncio.create_task(_run_batch(runtime, jobs, runner, client))
    runtime.active_task.add_done_callback(lambda _: _cleanup_expired_after_batch(context))


def join_running_batch(context: Any, jobs: tuple[Job, ...]) -> bool:
    """Cho jobs vào batch đang chạy để dùng luồng còn trống, khỏi chờ batch xong.

    False khi không có batch nào nhận (chưa chạy, đã xong, đã bấm Dừng).
    """
    runtime = context.generation
    runner = runtime.active_runner
    if runner is None or not runtime.state.is_running or not runner.add_jobs(jobs):
        return False
    # Worker mới chỉ chạy ở lần await kế tiếp, sau khi hàng đã về "Đang chờ".
    runtime.state.requeue(jobs)
    return True


def _cleanup_expired_after_batch(context: Any) -> None:
    """Batch vừa đánh dấu account hết hạn (Muse đăng xuất) thì kiểm tra lại rồi xoá hẳn."""
    pool = context.pool
    if context.config.client.mode == "demo" or pool is None:
        return
    if any(account.state in (AccountState.EXPIRED, AccountState.BLOCKED) for account in pool.snapshot()):
        asyncio.get_running_loop().create_task(cleanup_expired_accounts(context))


async def _run_batch(runtime: Any, jobs: tuple[Job, ...], runner: Runner, client: Any) -> None:
    try:
        await runner.run(jobs)
    except asyncio.CancelledError:
        runtime.capture(RunnerEvent(kind=EventKind.LOG, message="Batch đã bị hủy"))
    except Exception as exc:  # noqa: BLE001 - keep the shared runtime recoverable
        runtime.capture(RunnerEvent(kind=EventKind.LOG, message=f"Lỗi hệ thống: {exc}"))
    finally:
        try:
            await asyncio.wait_for(client.aclose(), timeout=5.0)
        except TimeoutError:
            runtime.capture(
                RunnerEvent(
                    kind=EventKind.LOG,
                    message="Quá hạn đóng client; tiếp tục giải phóng batch",
                )
            )
        except Exception as exc:  # noqa: BLE001
            runtime.capture(
                RunnerEvent(kind=EventKind.LOG, message=f"Không đóng sạch client: {exc}")
            )
        if runtime.active_runner is runner:
            runtime.active_runner = None
        if runtime.active_client is client:
            runtime.active_client = None
        if not await runtime.flush_history():
            runtime.capture(
                RunnerEvent(
                    kind=EventKind.LOG,
                    message="Lịch sử chưa ghi xong; writer nền sẽ tiếp tục thử lại",
                )
            )
        runtime.end_run()
        if runtime.active_task is asyncio.current_task():
            runtime.active_task = None
