"""Hàng đợi nhập file session: nhận file thật nhanh, nhập theo lô, báo kết quả gộp.

Trước đây mỗi file chạy một tác vụ riêng ngay lúc tải xong. Trăm file = trăm lượt
ghi SQL song song, trăm lượt đọc trạng thái account chặn event loop, trăm thông
báo và trăm lần vẽ lại bảng cùng lúc: trình duyệt đơ, mất kết nối, các file còn
lại hỏng giữa chừng ("The parent element this slot belongs to has been deleted").

Giờ handler upload chỉ đọc bytes rồi bỏ vào hàng của app (không gắn với trang
nào, nên trang tải lại thì file đã nhận vẫn được nhập). Một tác vụ duy nhất nhập
từng lô BATCH_SIZE file ở luồng phụ, đưa cả lô vào pool một lần, rồi cuối đợt lấy
email/SĐT cho mọi tài khoản mới trong một lượt.
"""

from __future__ import annotations

import asyncio
import logging
from collections import deque
from collections.abc import Awaitable, Callable, Collection
from dataclasses import dataclass, field
from datetime import datetime
from typing import Any

logger = logging.getLogger(__name__)

BATCH_SIZE = 25
MAX_KEPT_ERRORS = 50
# Chờ lượt lấy email đang chạy (người dùng bấm nút) xong rồi mới chạy lượt cho file mới.
SWEEP_WAIT_SECONDS = 2.0
SWEEP_WAIT_LIMIT = 1800


@dataclass
class ImportRun:
    """Một đợt nhập: từ file đầu tiên tới khi hàng trống."""

    run_id: int
    total: int = 0
    done: int = 0
    added: int = 0
    updated: int = 0
    failed: int = 0
    unpublished: int = 0
    errors: list[str] = field(default_factory=list)
    finished_at: datetime | None = None

    def summary(self) -> str:
        text = (
            f"{self.total} file: {self.added} tài khoản mới, "
            f"{self.updated} cập nhật cookie, {self.failed} lỗi"
        )
        if self.unpublished:
            text += f" ({self.unpublished} đã lưu nhưng chưa vào danh sách — bấm \"Nạp lại\")"
        return text


@dataclass
class _Item:
    name: str
    content: bytes


@dataclass
class _Outcome:
    name: str
    account: str | None = None
    error: str | None = None


class SessionImportQueue:
    def __init__(
        self,
        context: Any,
        *,
        publish: Callable[[Any, list[str]], Awaitable[bool]],
        sweep: Callable[[Collection[str]], Awaitable[Any]] | None = None,
        batch_size: int = BATCH_SIZE,
    ) -> None:
        self._context = context
        self._publish = publish
        self._sweep = sweep
        self._batch_size = batch_size
        self._pending: deque[_Item] = deque()
        self._task: asyncio.Task[None] | None = None
        self._sweep_task: asyncio.Task[None] | None = None
        self._new_accounts: set[str] = set()
        self._run_ids = 0
        self.run: ImportRun | None = None
        # Tăng mỗi khi tiến độ đổi: trang chỉ vẽ lại khi số này đổi.
        self.revision = 0

    @property
    def running(self) -> bool:
        return self._task is not None and not self._task.done()

    def add(self, name: str, content: bytes) -> None:
        run = self._current_run()
        run.total += 1
        self._pending.append(_Item(name, content))
        self._changed(notify=False)
        if not self.running:
            self._task = asyncio.get_running_loop().create_task(self._work())

    def reject(self, name: str, error: str) -> None:
        """File bị loại ngay lúc đọc (sai đuôi, quá lớn): vẫn tính vào đợt để báo."""
        run = self._current_run()
        run.total += 1
        run.done += 1
        self._fail(run, name, error)
        if not self.running:
            run.finished_at = datetime.now()
        self._changed(notify=False)

    def status_text(self) -> str:
        run = self.run
        if run is None:
            return ""
        if run.finished_at is None:
            return (
                f"Đang nhập {run.done}/{run.total} file · {run.added} mới · "
                f"{run.updated} cập nhật · {run.failed} lỗi"
            )
        return f"Xong lúc {run.finished_at:%H:%M:%S} — {run.summary()}"

    async def wait_idle(self) -> None:
        while self.running:
            await asyncio.shield(self._task)  # type: ignore[arg-type]

    def _current_run(self) -> ImportRun:
        if self.run is None or self.run.finished_at is not None:
            self._run_ids += 1
            self.run = ImportRun(run_id=self._run_ids)
        return self.run

    def _fail(self, run: ImportRun, name: str, error: str) -> None:
        run.failed += 1
        run.errors.append(error if name in error else f"{name}: {error}")
        del run.errors[:-MAX_KEPT_ERRORS]

    def _changed(self, *, notify: bool) -> None:
        self.revision += 1
        if notify:
            self._context.notify()

    async def _work(self) -> None:
        run = self._current_run()
        try:
            while self._pending:
                batch = [
                    self._pending.popleft()
                    for _ in range(min(self._batch_size, len(self._pending)))
                ]
                outcomes = await asyncio.to_thread(self._import_batch, batch)
                known = {session.account for session in self._context.sessions}
                imported: list[str] = []
                for outcome in outcomes:
                    if outcome.error is not None:
                        self._fail(run, outcome.name, outcome.error)
                        continue
                    assert outcome.account is not None
                    if outcome.account in known:
                        run.updated += 1
                    else:
                        run.added += 1
                        self._new_accounts.add(outcome.account)
                    known.add(outcome.account)
                    imported.append(outcome.account)
                if imported:
                    accounts = list(dict.fromkeys(imported))
                    try:
                        published = await self._publish(self._context, accounts)
                    except Exception as exc:  # noqa: BLE001 - file đã lưu, chỉ chưa vào pool
                        logger.warning("không đưa được session vừa nhập vào pool: %s", exc)
                        published = False
                    if not published:
                        run.unpublished += len(accounts)
                run.done += len(batch)
                self._changed(notify=True)
        finally:
            run.finished_at = datetime.now()
            self._changed(notify=True)
        # Tác vụ riêng: lượt lấy email có thể lâu, file mới tải lên không phải chờ nó.
        if self._sweep is not None and self._new_accounts and (
            self._sweep_task is None or self._sweep_task.done()
        ):
            self._sweep_task = asyncio.get_running_loop().create_task(self._sweep_new_accounts())

    def _import_batch(self, batch: list[_Item]) -> list[_Outcome]:
        """Chạy ở luồng phụ: kiểm tra + lưu từng file (SQL Server / thư mục sessions)."""
        storage = self._context.storage
        outcomes: list[_Outcome] = []
        for item in batch:
            try:
                session, _saved_to = storage.import_session_file(item.name, item.content)
            except Exception as exc:  # noqa: BLE001 - một file hỏng không chặn cả lô
                outcomes.append(_Outcome(item.name, error=str(exc) or type(exc).__name__))
            else:
                outcomes.append(_Outcome(item.name, account=session.account))
        return outcomes

    async def _sweep_new_accounts(self) -> None:
        """Lấy Gmail/SĐT cho các tài khoản mới trong một lượt (cookie vừa nhập còn sống)."""
        assert self._sweep is not None
        await asyncio.sleep(0)  # cho _work (tác vụ vừa tạo ra mình) kết thúc hẳn
        while self._new_accounts:
            for _ in range(int(SWEEP_WAIT_LIMIT / SWEEP_WAIT_SECONDS)):
                # Chờ lượt lấy email đang chạy (bấm tay) và đợt nhập đang dở xong hẳn.
                if not getattr(self._context, "identity_sweep_running", False) and not self.running:
                    break
                await asyncio.sleep(SWEEP_WAIT_SECONDS)
            accounts, self._new_accounts = tuple(self._new_accounts), set()
            try:
                await self._sweep(accounts)
            except Exception:  # noqa: BLE001 - chỉ là thông tin phụ
                logger.exception("lấy email/SĐT cho tài khoản mới nhập lỗi")
