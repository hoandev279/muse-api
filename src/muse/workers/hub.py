"""Máy chủ: nhận kết nối của các máy worker và gọi lệnh trình duyệt trên đó.

Mỗi máy worker có một RemoteWorker sống suốt đời app (không theo kết nối): mất
mạng ngắn thì lệnh đang chạy không bị huỷ — máy worker vẫn chạy tiếp, nối lại
trong GRACE_SECONDS thì gửi nốt kết quả. Quá hạn, hoặc máy worker đã khởi động
lại, thì các lệnh đang chờ báo WorkerLostError.
"""

from __future__ import annotations

import asyncio
import hmac
import logging
import re
import uuid
from collections.abc import Callable
from dataclasses import dataclass
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

from muse.client import ClientError
from muse.workers.protocol import (
    FEATURE_DOWNLOAD,
    FEATURE_PARALLEL_ACCOUNT,
    PROTOCOL_VERSION,
    WorkerLostError,
    b64decode,
    b64encode,
    error_from_wire,
    error_to_wire,
    progress_from_wire,
    sha256_hex,
)
from muse.workers.registry import (
    WorkerRecord,
    WorkerRegistry,
    clamp_max_jobs,
    clamp_max_total,
)
from muse.workers.transport import Transport, TransportClosed

logger = logging.getLogger(__name__)

GRACE_SECONDS = 90.0
HELLO_TIMEOUT = 20.0
MAX_PENDING_MACHINES = 20
MAX_SHARED_FILES = 500
MAX_NAME_LENGTH = 64
_ID_RE = re.compile(r"^[A-Za-z0-9_-]{8,64}$")
_SAFE_NAME_RE = re.compile(r"[^A-Za-z0-9._-]+")
CAPTURE_SUFFIXES = frozenset({".png", ".jpg", ".jpeg", ".txt", ".html"})
DUPLICATE_IDENTITY_REASON = (
    "một máy khác đang kết nối bằng cùng mã máy — đừng chép worker_identity.json "
    "sang máy khác; xoá file đó trên máy này rồi mở lại MuseWorker để nhận mã mới"
)

STATUS_PENDING = "Chờ duyệt"
STATUS_PAUSED = "Tạm dừng"
STATUS_ONLINE = "Đang kết nối"
STATUS_RECONNECTING = "Mất kết nối, chờ nối lại"
STATUS_OFFLINE = "Offline"


def _now() -> datetime:
    return datetime.now(UTC)


def validate_hello(message: dict[str, Any]) -> str | None:
    """Lý do từ chối, hoặc None nếu hello hợp lệ."""
    if message.get("type") != "hello":
        return "thiếu hello"
    if message.get("protocol") != PROTOCOL_VERSION:
        return (
            f"MuseWorker.exe khác phiên bản giao thức (máy worker {message.get('protocol')}, "
            f"máy chủ {PROTOCOL_VERSION}) — cài bản MuseWorker.exe mới"
        )
    if not isinstance(message.get("machine_id"), str) or not _ID_RE.match(message["machine_id"]):
        return "mã máy không hợp lệ"
    if not isinstance(message.get("instance"), str) or not _ID_RE.match(message["instance"]):
        return "mã phiên không hợp lệ"
    secret = message.get("secret")
    if not isinstance(secret, str) or not 16 <= len(secret) <= 256:
        return "khoá máy không hợp lệ"
    name = message.get("name")
    if not isinstance(name, str) or not name.strip() or not name.isprintable():
        return "tên máy không hợp lệ"
    return None


@dataclass
class _PendingCall:
    message: dict[str, Any]
    future: asyncio.Future[Any]


class RemoteWorker:
    def __init__(self, hub: WorkerHub, machine_id: str) -> None:
        self.hub = hub
        self.machine_id = machine_id
        self.transport: Transport | None = None
        self.welcomed = False
        # Mã phiên của tiến trình MuseWorker: đổi = máy worker đã khởi động lại,
        # trình duyệt cũ không còn nên lệnh đang chờ không bao giờ có kết quả.
        self.instance: str | None = None
        self.stats: dict[str, Any] = {}
        self.connected_at: datetime | None = None
        self.disconnected_at: datetime | None = None
        self.hello_instance: str | None = None
        self.features: frozenset[str] = frozenset()
        self._pending: dict[str, _PendingCall] = {}
        self._grace_task: asyncio.Task[None] | None = None
        self._files: dict[str, Path] = {}
        self._tasks: set[asyncio.Task[Any]] = set()

    @property
    def record(self) -> WorkerRecord | None:
        return self.hub.registry.get(self.machine_id)

    @property
    def name(self) -> str:
        record = self.record
        return record.name if record is not None else self.machine_id[:8]

    @property
    def online(self) -> bool:
        return self.transport is not None and self.welcomed

    @property
    def reconnecting(self) -> bool:
        return self._grace_task is not None and not self._grace_task.done()

    @property
    def accepting(self) -> bool:
        """Nhận job mới: đã duyệt, không tạm dừng, đang kết nối."""
        record = self.record
        return bool(record and record.approved and record.enabled and self.online)

    @property
    def max_jobs(self) -> int:
        record = self.record
        return record.max_jobs if record is not None else 0

    @property
    def supports_download(self) -> bool:
        return FEATURE_DOWNLOAD in self.features

    @property
    def supports_parallel_account(self) -> bool:
        return FEATURE_PARALLEL_ACCOUNT in self.features

    @property
    def pending_calls(self) -> int:
        return len(self._pending)

    # ---- lệnh máy chủ gọi xuống -------------------------------------------------

    async def call(self, method: str, args: dict[str, Any]) -> Any:
        if not self.online and not self.reconnecting:
            raise WorkerLostError(f"máy {self.name} không còn kết nối")
        # Duy nhất tuyệt đối: máy worker nhớ kết quả theo mã lệnh (để gửi lại sau khi
        # mất mạng), mã lặp lại sẽ trả nhầm kết quả của lệnh cũ.
        call_id = f"m{uuid.uuid4().hex}"
        message = {"type": "call", "id": call_id, "method": method, "args": args}
        future: asyncio.Future[Any] = asyncio.get_running_loop().create_future()
        self._pending[call_id] = _PendingCall(message, future)
        if self.online:
            # Gửi hỏng = vừa mất kết nối; lệnh nằm trong welcome.waiting khi nối lại.
            await self._send_quiet(message)
        try:
            return await future
        except asyncio.CancelledError:
            if self._pending.pop(call_id, None) is not None and self.online:
                self._spawn(self._send_quiet({"type": "cancel", "id": call_id}))
            raise

    def fire(self, method: str, args: dict[str, Any]) -> None:
        """Gọi không chờ kết quả (dọn dẹp lúc batch xong)."""

        async def run() -> None:
            try:
                await asyncio.wait_for(self.call(method, args), timeout=30.0)
            except Exception:  # noqa: BLE001 - dọn dẹp không được làm hỏng gì
                pass

        self._spawn(run())

    async def share_file(self, path: str | Path) -> dict[str, str]:
        """Cho máy worker lấy file này (ảnh tham chiếu) qua lệnh fetch_file."""
        file_path = Path(path)
        data = await asyncio.to_thread(file_path.read_bytes)
        digest = sha256_hex(data)
        self._files[digest] = file_path
        while len(self._files) > MAX_SHARED_FILES:
            self._files.pop(next(iter(self._files)))
        return {"sha256": digest, "name": file_path.name}

    # ---- vòng đời kết nối -------------------------------------------------------

    async def attach(self, transport: Transport, hello: dict[str, Any], address: str | None) -> None:
        old = self.transport
        self.transport = transport
        self.welcomed = False
        if old is not None and old is not transport:
            await old.close(4000, "kết nối mới thay thế")
        self.hello_instance = hello["instance"]
        features = hello.get("features")
        items = features if isinstance(features, list) else []
        self.features = frozenset(item for item in items if isinstance(item, str))
        self.connected_at = _now()
        record = self.record
        if record is not None:
            record.name = hello["name"].strip()[:MAX_NAME_LENGTH]
            record.address = address
            record.version = str(hello.get("version") or "")[:32] or None
            record.last_seen = self.connected_at.isoformat()
            self.hub.registry.save()
        if record is not None and record.approved:
            await self.welcome()
        else:
            await self._send_quiet({"type": "pending", "name": self.name})
        self.hub.changed()

    async def welcome(self) -> None:
        if self.transport is None:
            return
        instance = self.hello_instance
        if self.instance is not None and instance != self.instance:
            self._fail_all(WorkerLostError(f"máy {self.name} đã khởi động lại giữa chừng"))
        self.instance = instance
        if self._grace_task is not None:
            self._grace_task.cancel()
            self._grace_task = None
        self.welcomed = True
        await self._send_quiet(
            {
                "type": "welcome",
                "name": self.name,
                "master_instance": self.hub.instance,
                "settings": self.hub.worker_settings(),
                "waiting": list(self._pending),
            }
        )
        self.hub.changed()

    def detach(self, transport: Transport) -> None:
        if self.transport is not transport:
            return  # đã có kết nối mới thay thế
        was_welcomed = self.welcomed
        self.transport = None
        self.welcomed = False
        self.disconnected_at = _now()
        record = self.record
        if record is not None:
            record.last_seen = self.disconnected_at.isoformat()
            self.hub.registry.save()
        if was_welcomed and self._grace_task is None:
            self._grace_task = asyncio.get_running_loop().create_task(self._expire())
        self.hub.changed()

    async def _expire(self) -> None:
        await asyncio.sleep(self.hub.grace)
        self._grace_task = None
        self.instance = None
        self._fail_all(
            WorkerLostError(f"máy {self.name} mất kết nối quá {int(self.hub.grace)} giây")
        )
        self.hub.changed()

    async def shutdown(self, reason: str) -> None:
        if self._grace_task is not None:
            self._grace_task.cancel()
            self._grace_task = None
        self._fail_all(WorkerLostError(reason))
        transport, self.transport = self.transport, None
        self.welcomed = False
        if transport is not None:
            await transport.close(4001, reason)
        for task in tuple(self._tasks):
            task.cancel()

    def _fail_all(self, error: Exception) -> None:
        pending, self._pending = self._pending, {}
        for item in pending.values():
            if not item.future.done():
                item.future.set_exception(error)
                # Người gọi có thể đã thôi chờ; đừng để asyncio kêu "never retrieved".
                item.future.add_done_callback(lambda future: future.exception())

    # ---- tin nhắn từ máy worker --------------------------------------------------

    async def handle(self, message: dict[str, Any]) -> None:
        kind = message.get("type")
        if kind in {"result", "progress", "unknown", "call"} and not self.welcomed:
            return  # máy chưa duyệt chỉ được báo CPU/RAM
        if kind == "result":
            self._resolve(message)
        elif kind == "progress":
            try:
                progress = progress_from_wire(message)
            except (KeyError, TypeError, ValueError):
                return
            self.hub.on_progress(self, progress)
        elif kind == "stats":
            self.stats = {
                key: value
                for key, value in message.items()
                if key != "type" and isinstance(value, (int, float, str)) and len(str(value)) < 64
            }
            record = self.record
            if record is not None:
                record.last_seen = _now().isoformat()
            self.hub.changed()
        elif kind == "unknown":
            # Lệnh gửi lúc đang mất kết nối nên máy worker chưa nhận: gửi lại.
            pending = self._pending.get(str(message.get("id")))
            if pending is not None and self.online:
                await self._send_quiet(pending.message)
        elif kind == "call":
            self._spawn(self._serve_call(message))

    def _resolve(self, message: dict[str, Any]) -> None:
        pending = self._pending.pop(str(message.get("id")), None)
        if pending is None or pending.future.done():
            return
        if message.get("ok"):
            pending.future.set_result(message.get("value"))
            return
        error, screenshot = error_from_wire(message.get("error"))
        if screenshot is not None and isinstance(error, ClientError):
            error.screenshot = self.hub.save_capture(self, screenshot)
        pending.future.set_exception(error)

    async def _serve_call(self, message: dict[str, Any]) -> None:
        call_id = message.get("id")
        args = message.get("args") if isinstance(message.get("args"), dict) else {}
        try:
            if message.get("method") != "fetch_file":
                raise ValueError("lệnh không hỗ trợ")
            digest = str(args.get("sha256"))
            path = self._files.get(digest)
            if path is None:
                raise ValueError("máy chủ không chia sẻ file này")
            data = await asyncio.to_thread(path.read_bytes)
            if sha256_hex(data) != digest:
                raise ValueError("file trên máy chủ đã đổi")
            reply = {"type": "result", "id": call_id, "ok": True, "value": {"data": b64encode(data)}}
        except Exception as exc:  # noqa: BLE001 - trả lỗi về máy worker
            reply = {"type": "result", "id": call_id, "ok": False, "error": error_to_wire(exc)}
        await self._send_quiet(reply)

    async def _send_quiet(self, message: dict[str, Any]) -> None:
        transport = self.transport
        if transport is None:
            return
        try:
            await transport.send(message)
        except TransportClosed:
            pass  # vòng nhận sẽ thấy kết nối đóng và gọi detach

    def _spawn(self, coroutine: Any) -> None:
        task = asyncio.get_running_loop().create_task(coroutine)
        self._tasks.add(task)
        task.add_done_callback(self._tasks.discard)


class WorkerHub:
    def __init__(
        self,
        registry: WorkerRegistry,
        *,
        settings: Callable[[], dict[str, Any]],
        capture_dir: Callable[[], Path],
        grace: float = GRACE_SECONDS,
        log: Callable[[str], None] | None = None,
    ) -> None:
        self.registry = registry
        self.instance = uuid.uuid4().hex
        self.grace = grace
        self.remotes: dict[str, RemoteWorker] = {}
        self.revision = 0
        # Client của batch đang chạy (nhận tiến độ, báo số job đang chạy mỗi máy).
        self.active_client: Any = None
        self._settings = settings
        self._capture_dir = capture_dir
        self._log = log or (lambda message: logger.info("%s", message))
        self._listeners: list[Callable[[], None]] = []

    # ---- trạng thái cho máy chủ -----------------------------------------------

    @property
    def max_total(self) -> int:
        return self.registry.max_total

    @property
    def master_runs_jobs(self) -> bool:
        return self.registry.master_runs_jobs

    def local_slots(self, configured: int) -> int:
        """Số job máy chủ tự chạy: 0 khi đã tắt "máy chủ cũng tạo" trên tab Máy worker."""
        return configured if self.registry.master_runs_jobs else 0

    def accepting(self) -> list[RemoteWorker]:
        return [remote for remote in self.remotes.values() if remote.accepting]

    def remote_capacity(self) -> int:
        return sum(remote.max_jobs for remote in self.accepting())

    def worker_settings(self) -> dict[str, Any]:
        return self._settings()

    def on_change(self, callback: Callable[[], None]) -> Callable[[], None]:
        self._listeners.append(callback)

        def unsubscribe() -> None:
            try:
                self._listeners.remove(callback)
            except ValueError:
                pass

        return unsubscribe

    def changed(self) -> None:
        self.revision += 1
        for callback in tuple(self._listeners):
            try:
                callback()
            except Exception:  # noqa: BLE001 - một người nghe hỏng không chặn người khác
                logger.exception("worker hub listener failed")

    def on_progress(self, remote: RemoteWorker, progress: Any) -> None:
        client = self.active_client
        if client is not None:
            client.on_remote_progress(remote, progress)

    def running(self, machine_id: str) -> int:
        client = self.active_client
        return client.running_on(machine_id) if client is not None else 0

    def save_capture(self, remote: RemoteWorker, capture: dict[str, Any]) -> Path | None:
        """Lưu ảnh chụp lỗi từ máy worker vào output/errors/<tên máy>/."""
        try:
            data = b64decode(capture.get("data"))
        except (ValueError, TypeError):
            return None
        name = Path(str(capture.get("name") or "capture.png")).name
        name = _SAFE_NAME_RE.sub("_", name)[:120] or "capture.png"
        if Path(name).suffix.lower() not in CAPTURE_SUFFIXES:
            name += ".png"
        folder = self._capture_dir() / _SAFE_NAME_RE.sub("_", remote.name)[:MAX_NAME_LENGTH]
        try:
            folder.mkdir(parents=True, exist_ok=True)
            path = folder / name
            if path.exists():
                path = folder / f"{path.stem}_{uuid.uuid4().hex[:6]}{path.suffix}"
            path.write_bytes(data)
        except OSError:
            return None
        return path

    # ---- kết nối ----------------------------------------------------------------

    async def serve(self, transport: Transport, *, address: str | None = None) -> None:
        """Chạy suốt một kết nối WebSocket của máy worker."""
        try:
            hello = await asyncio.wait_for(transport.receive(), HELLO_TIMEOUT)
        except (TransportClosed, TimeoutError):
            await transport.close(4400, "thiếu hello")
            return
        problem = validate_hello(hello)
        record = None
        if problem is None:
            machine_id = hello["machine_id"]
            secret_hash = sha256_hex(hello["secret"].encode("utf-8"))
            record = self.registry.get(machine_id)
            if record is None:
                if self.registry.pending_count() >= MAX_PENDING_MACHINES:
                    problem = "quá nhiều máy đang chờ duyệt; xoá bớt trên tab Máy worker"
                else:
                    name = hello["name"].strip()[:MAX_NAME_LENGTH]
                    record = self.registry.add_pending(machine_id, name, secret_hash)
                    self._log(f"Máy worker mới chờ duyệt: {name} ({address or '?'})")
            elif not hmac.compare_digest(record.secret_hash, secret_hash):
                problem = "sai khoá máy (máy này đã đăng ký bằng khoá khác)"
        if problem is not None:
            try:
                await transport.send({"type": "rejected", "reason": problem})
            except TransportClosed:
                pass
            await transport.close(4403, "rejected")
            return

        remote = self.remotes.get(record.machine_id)
        if remote is None:
            remote = self.remotes[record.machine_id] = RemoteWorker(self, record.machine_id)
        if remote.transport is not None and remote.hello_instance not in {None, hello["instance"]}:
            # Kết nối cũ vẫn sống mà mã phiên khác: một máy KHÁC đang dùng cùng mã + khoá
            # máy. Cho thay thế thì hai máy đá nhau liên tục, job đang chạy hỏng hết.
            try:
                await transport.send({"type": "rejected", "reason": DUPLICATE_IDENTITY_REASON})
            except TransportClosed:
                pass
            await transport.close(4409, "duplicate identity")
            self._log(f"Từ chối kết nối trùng mã máy {record.name} từ {address or '?'}")
            return
        await remote.attach(transport, hello, address)
        try:
            while True:
                message = await transport.receive()
                await remote.handle(message)
        except TransportClosed:
            pass
        finally:
            remote.detach(transport)

    # ---- thao tác từ tab Máy worker ---------------------------------------------

    def approve(self, machine_id: str) -> bool:
        record = self.registry.get(machine_id)
        if record is None:
            return False
        record.approved = True
        record.enabled = True
        self.registry.save()
        remote = self.remotes.get(machine_id)
        if remote is not None and remote.transport is not None and not remote.welcomed:
            remote._spawn(remote.welcome())
        self._log(f"Đã duyệt máy worker {record.name}")
        self.changed()
        return True

    def set_enabled(self, machine_id: str, enabled: bool) -> bool:
        record = self.registry.get(machine_id)
        if record is None or not record.approved:
            return False
        record.enabled = enabled
        self.registry.save()
        self.changed()
        return True

    def set_max_jobs(self, machine_id: str, value: int) -> bool:
        record = self.registry.get(machine_id)
        if record is None:
            return False
        record.max_jobs = clamp_max_jobs(value)
        self.registry.save()
        self.changed()
        return True

    def set_max_total(self, value: int) -> None:
        self.registry.max_total = clamp_max_total(value)
        self.registry.save()
        self.changed()

    def set_master_runs_jobs(self, value: bool) -> None:
        if self.registry.master_runs_jobs == value:
            return
        self.registry.master_runs_jobs = value
        self.registry.save()
        self._log("Máy chủ " + ("cũng tạo video" if value else "chỉ điều phối, mọi job chạy trên máy worker"))
        self.changed()

    async def remove(self, machine_id: str) -> bool:
        removed = self.registry.remove(machine_id)
        remote = self.remotes.pop(machine_id, None)
        if remote is not None:
            await remote.shutdown("máy đã bị xoá khỏi danh sách")
        if removed or remote is not None:
            self.changed()
        return removed

    async def close(self) -> None:
        for remote in tuple(self.remotes.values()):
            await remote.shutdown("máy chủ đang tắt")

    def status(self, machine_id: str) -> str:
        record = self.registry.get(machine_id)
        remote = self.remotes.get(machine_id)
        if record is None:
            return STATUS_OFFLINE
        connected = remote is not None and remote.transport is not None
        if not record.approved:
            return STATUS_PENDING if connected else STATUS_OFFLINE
        if remote is not None and remote.online:
            return STATUS_ONLINE if record.enabled else STATUS_PAUSED
        if remote is not None and remote.reconnecting:
            return STATUS_RECONNECTING
        return STATUS_OFFLINE
