"""Một vòng nền cho cả server + kênh WebSocket báo trình duyệt "dữ liệu nào vừa đổi".

Thay cho timer của từng tab NiceGUI: dù mở 0 hay 10 trình duyệt, server chỉ chạy
một vòng — áp event của runner vào bộ nhớ, ghi lịch sử, gom log. Trình duyệt nhận
danh sách chủ đề vừa đổi ("jobs", "accounts"...) rồi tự xin lại đúng trang đang
xem, nên tab ẩn và trình duyệt đóng không tốn gì của server.
"""

from __future__ import annotations

import asyncio
import contextlib
import logging
import time
from collections import deque
from collections.abc import Callable
from typing import Any

from starlette.websockets import WebSocket, WebSocketDisconnect

logger = logging.getLogger(__name__)

TICK_SECONDS = 0.25
# Đang có batch thì job đổi liên tục: báo trình duyệt tối đa 1 lần/giây.
JOBS_PUSH_INTERVAL = 1.0
MAX_LOG_LINES = 2000
HELLO_LOG_LINES = 300
SEND_TIMEOUT = 5.0

TOPIC_JOBS = "jobs"
TOPIC_RUNTIME = "runtime"
TOPIC_ACCOUNTS = "accounts"
TOPIC_IMPORTS = "imports"
TOPIC_PROXIES = "proxies"
TOPIC_WORKERS = "workers"
TOPIC_ASSETS = "assets"
TOPIC_SETTINGS = "settings"
# context.notify(): config / session / asset vừa đổi mà không rõ cụ thể cái nào.
CONTEXT_TOPICS = (TOPIC_ACCOUNTS, TOPIC_ASSETS, TOPIC_SETTINGS, TOPIC_RUNTIME, TOPIC_PROXIES)


class LiveHub:
    def __init__(self, context: Any, *, clock: Callable[[], float] = time.monotonic) -> None:
        self.context = context
        self._clock = clock
        self._clients: set[WebSocket] = set()
        self._logs: deque[tuple[int, str]] = deque(maxlen=MAX_LOG_LINES)
        self._log_seq = 0
        self._new_logs: list[tuple[int, str]] = []
        self._dirty: set[str] = set()
        self._signatures: dict[str, object] = {}
        self._jobs_pending = False
        self._jobs_pushed_at = 0.0
        self._history_error_shown = False
        self._task: asyncio.Task[None] | None = None
        context.on_change(self._on_context_change)
        for line in getattr(context.generation, "startup_logs", ()):
            self.log(line)

    # ---- đầu vào ---------------------------------------------------------------

    def mark(self, *topics: str) -> None:
        """Route vừa sửa dữ liệu: báo trình duyệt ở nhịp kế tiếp."""
        self._dirty.update(topics)

    def log(self, line: str) -> None:
        self._log_seq += 1
        entry = (self._log_seq, line)
        self._logs.append(entry)
        self._new_logs.append(entry)

    def recent_logs(self, limit: int = HELLO_LOG_LINES) -> list[dict[str, object]]:
        return [{"seq": seq, "line": line} for seq, line in list(self._logs)[-limit:]]

    def _on_context_change(self) -> None:
        self._dirty.update(CONTEXT_TOPICS)

    # ---- vòng nền ----------------------------------------------------------------

    async def start(self) -> None:
        if self._task is None:
            self._task = asyncio.create_task(self._run(), name="live-hub")

    async def stop(self) -> None:
        task, self._task = self._task, None
        if task is not None:
            task.cancel()
            await asyncio.gather(task, return_exceptions=True)
        for websocket in tuple(self._clients):
            with contextlib.suppress(Exception):
                await websocket.close(1001)
        self._clients.clear()

    async def _run(self) -> None:
        while True:
            try:
                self.tick()
                await self.flush()
            except Exception:  # noqa: BLE001 - vòng nền không được chết
                logger.exception("live hub tick failed")
            await asyncio.sleep(TICK_SECONDS)

    def tick(self) -> None:
        """Việc của timer 0,2 giây trong tab Tạo cũ, nay chạy đúng một lần cho cả server."""
        runtime = self.context.generation
        runtime.drain()
        if not runtime.persist_dirty():
            if not self._history_error_shown:
                self.log("Lịch sử đang tắt vì không mở được database")
                self._history_error_shown = True
        else:
            writer_error = runtime.writer.last_error if runtime.writer is not None else None
            if writer_error and not self._history_error_shown:
                self.log(f"Chưa lưu được lịch sử, sẽ thử lại: {writer_error}")
                self._history_error_shown = True
            elif not writer_error:
                self._history_error_shown = False
        for line in runtime.state.take_logs():
            self.log(line)
        self._detect_changes()

    def _detect_changes(self) -> None:
        context = self.context
        runtime = context.generation
        hub = getattr(context, "worker_hub", None)
        imports = getattr(context, "session_imports", None)
        signatures: dict[str, object] = {
            TOPIC_JOBS: runtime.state.revision,
            TOPIC_RUNTIME: (
                runtime.state.is_running,
                runtime.is_deleting,
                runtime.is_account_maintenance,
                context.pool is not None,
                len(context.sessions),
            ),
            TOPIC_WORKERS: getattr(hub, "revision", None),
            TOPIC_IMPORTS: getattr(imports, "revision", None),
            TOPIC_ACCOUNTS: (
                context.identity_sweep_running,
                context.identity_sweep_status,
                context.load_report,
            ),
            TOPIC_PROXIES: (
                context.proxy_check_running,
                context.proxy_check_status,
                len(context.proxy_checks),
            ),
            TOPIC_SETTINGS: context.api_status,
        }
        for topic, signature in signatures.items():
            if topic in self._signatures and self._signatures[topic] != signature:
                if topic == TOPIC_JOBS:
                    self._jobs_pending = True
                else:
                    self._dirty.add(topic)
            self._signatures[topic] = signature

        if TOPIC_JOBS in self._dirty:
            self._dirty.discard(TOPIC_JOBS)
            self._jobs_pending = True
        now = self._clock()
        if self._jobs_pending and now - self._jobs_pushed_at >= JOBS_PUSH_INTERVAL:
            self._jobs_pending = False
            self._jobs_pushed_at = now
            # Job xong là account vừa dùng thêm một lượt, proxy thêm một kết quả.
            self._dirty.update((TOPIC_JOBS, TOPIC_ACCOUNTS, TOPIC_PROXIES, TOPIC_RUNTIME))

    async def flush(self) -> None:
        if not self._dirty and not self._new_logs:
            return
        message = {
            "type": "update",
            "topics": sorted(self._dirty),
            "logs": [{"seq": seq, "line": line} for seq, line in self._new_logs],
        }
        self._dirty.clear()
        self._new_logs = []
        await self._broadcast(message)

    async def _broadcast(self, message: dict[str, object]) -> None:
        clients = tuple(self._clients)
        if not clients:
            return
        results = await asyncio.gather(
            *(asyncio.wait_for(client.send_json(message), SEND_TIMEOUT) for client in clients),
            return_exceptions=True,
        )
        for client, result in zip(clients, results, strict=True):
            if isinstance(result, BaseException):
                self._clients.discard(client)

    # ---- WebSocket ----------------------------------------------------------------

    async def serve(self, websocket: WebSocket) -> None:
        await websocket.accept()
        await websocket.send_json({"type": "hello", "logs": self.recent_logs()})
        self._clients.add(websocket)
        try:
            while True:
                await websocket.receive_text()  # trình duyệt chỉ nghe; ping giữ kết nối
        except WebSocketDisconnect:
            pass
        finally:
            self._clients.discard(websocket)

    @property
    def client_count(self) -> int:
        return len(self._clients)
