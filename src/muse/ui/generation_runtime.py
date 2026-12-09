"""Trạng thái tạo video dùng chung, độc lập với vòng đời tab trình duyệt."""

from __future__ import annotations

import asyncio
from collections.abc import Callable, Iterable
from pathlib import Path
from typing import Any

from muse.client import VideoClient
from muse.runner import EventKind, JobResult, Runner, RunnerEvent
from muse.ui.job_history_store import JobHistoryError, JobHistoryStore
from muse.ui.state import UiState


class JobHistoryWriter:
    """Ghi checkpoint SQLite tuần tự ngoài event loop của NiceGUI."""

    def __init__(self, store: JobHistoryStore, *, retry_delay: float = 0.5) -> None:
        self.store = store
        self.retry_delay = retry_delay
        self.last_error: str | None = None
        self._pending: dict[int, JobResult] = {}
        self._task: asyncio.Task[None] | None = None

    def enqueue(self, results: Iterable[JobResult]) -> None:
        added = False
        for result in results:
            self._pending[result.job.index] = result
            added = True
        if not added or (self._task is not None and not self._task.done()):
            return
        self._task = asyncio.create_task(self._drain())

    async def _drain(self) -> None:
        try:
            # Cho các event liên tiếp trong cùng một nhịp được gộp theo job_index.
            await asyncio.sleep(0)
            while self._pending:
                batch = tuple(self._pending.values())
                self._pending.clear()
                try:
                    await asyncio.to_thread(self.store.upsert_many, batch)
                except JobHistoryError as exc:
                    self.last_error = str(exc)
                    for result in batch:
                        self._pending.setdefault(result.job.index, result)
                    await asyncio.sleep(self.retry_delay)
                else:
                    self.last_error = None
        finally:
            self._task = None

    async def flush(self) -> None:
        while self._task is not None:
            task = self._task
            await asyncio.shield(task)

    async def wait_until_idle(self, timeout: float) -> bool:
        deadline = asyncio.get_running_loop().time() + timeout
        while self._task is not None:
            remaining = deadline - asyncio.get_running_loop().time()
            if remaining <= 0:
                return False
            task = self._task
            done, _ = await asyncio.wait({task}, timeout=remaining)
            if not done:
                return False
            await task
        return True

    async def delete(self, indexes: set[int], *, flush_timeout: float = 6.0) -> int:
        # UI chỉ cho xóa khi batch đã dừng. Flush trước để không còn upsert cũ
        # chạy sau DELETE và làm hàng lịch sử xuất hiện trở lại.
        if not await self.wait_until_idle(flush_timeout):
            # DELETE chưa bắt đầu nên có thể nhả gate an toàn; writer nền vẫn retry.
            raise JobHistoryError("checkpoint trước khi xóa chưa ghi xong")
        delete_task = asyncio.create_task(asyncio.to_thread(self.store.delete, indexes))
        try:
            return await asyncio.shield(delete_task)
        except asyncio.CancelledError:
            # SQLite thread không thể bị hủy an toàn. Hoàn tất mutation trước khi
            # nhả gate để caller không thấy một kết quả "timeout" giả.
            return await delete_task

    async def close(self, timeout: float = 6.0) -> None:
        task = self._task
        if task is None:
            return
        done, _ = await asyncio.wait({task}, timeout=timeout)
        if not done:
            task.cancel()
            await asyncio.wait({task}, timeout=1.0)


class GenerationRuntime:
    """Một runtime cho toàn server; mọi trang F5 cùng quan sát runtime này."""

    def __init__(
        self,
        root: Path,
        *,
        timezone: str,
        history_factory: Callable[[], Any] | None = None,
    ) -> None:
        self.state = UiState(timezone=timezone)
        self.history_store: JobHistoryStore | None = None
        self.writer: JobHistoryWriter | None = None
        self.startup_logs: list[str] = []
        self.active_runner: Runner | None = None
        self.active_client: VideoClient | None = None
        self.active_task: asyncio.Task[None] | None = None
        self.is_deleting = False
        self.is_account_maintenance = False

        try:
            # SQLite cạnh app (mặc định) hoặc SQL Server, tuỳ [database].backend.
            self.history_store = (
                history_factory()
                if history_factory is not None
                else JobHistoryStore(root / "job_history.sqlite3")
            )
            interrupted = self.history_store.mark_interrupted()
            self.state.restore(self.history_store.load())
            self.writer = JobHistoryWriter(self.history_store)
            if self.state.results:
                self.startup_logs.append(
                    f"Đã nạp {len(self.state.results)} kết quả từ lịch sử"
                )
            if interrupted:
                self.startup_logs.append(
                    f"Đã đánh dấu {interrupted} job dở dang do ứng dụng khởi động lại"
                )
        except JobHistoryError as exc:
            self.startup_logs.append(f"Không nạp được lịch sử: {exc}")

    def capture(self, event: RunnerEvent) -> None:
        self.state.capture(event)
        if (
            event.kind == EventKind.JOB_UPDATE
            and event.result is not None
            and self.writer is not None
        ):
            self.writer.enqueue((event.result,))

    def drain(self) -> bool:
        return self.state.drain(mark_dirty=self.writer is None)

    def persist_dirty(self) -> bool:
        dirty = self.state.take_dirty_results()
        if not dirty:
            return True
        if self.writer is None:
            self.state.mark_dirty(dirty)
            return False
        self.writer.enqueue(dirty)
        return True

    def update_timezone(self, timezone: str) -> bool:
        return self.state.set_timezone(timezone)

    @property
    def is_busy(self) -> bool:
        return (
            self.state.is_running
            or self.is_deleting
            or self.is_account_maintenance
        )

    def begin_run(self) -> bool:
        if self.is_busy:
            return False
        self.state.set_running(True)
        return True

    def end_run(self) -> None:
        self.state.set_running(False)

    def begin_delete(self) -> bool:
        if self.is_busy:
            return False
        self.is_deleting = True
        self.state.touch()
        return True

    def end_delete(self) -> None:
        if self.is_deleting:
            self.is_deleting = False
            self.state.touch()

    def begin_account_maintenance(self) -> bool:
        """Atomically reserve session/pool mutation for one UI action."""

        if self.is_busy:
            return False
        self.is_account_maintenance = True
        self.state.touch()
        return True

    def end_account_maintenance(self) -> None:
        if self.is_account_maintenance:
            self.is_account_maintenance = False
            self.state.touch()

    async def flush_history(self, timeout: float = 6.0) -> bool:
        if self.writer is None:
            return False
        if not await self.writer.wait_until_idle(timeout):
            return False
        return self.writer.last_error is None

    async def delete_results(
        self, indexes: set[int]
    ) -> tuple[int, tuple[JobResult, ...]]:
        if not self.is_deleting:
            raise JobHistoryError("thao tác xóa chưa giữ khóa runtime")
        if self.writer is None:
            raise JobHistoryError("kho lịch sử chưa sẵn sàng")
        deleted = await self.writer.delete(indexes)
        removed = self.state.remove(indexes)
        return deleted, removed

    async def shutdown(self) -> None:
        if self.active_runner is not None:
            self.active_runner.cancel()

        task = self.active_task
        if task is not None and not task.done():
            try:
                await asyncio.wait_for(asyncio.shield(task), timeout=10.0)
            except TimeoutError:
                task.cancel()
                try:
                    await asyncio.wait_for(
                        asyncio.gather(task, return_exceptions=True), timeout=3.0
                    )
                except TimeoutError:
                    pass

        if self.active_client is not None:
            try:
                await asyncio.wait_for(self.active_client.aclose(), timeout=3.0)
            except (Exception, asyncio.CancelledError):  # noqa: BLE001 - best effort shutdown
                pass

        if self.writer is not None:
            await self.writer.close()
