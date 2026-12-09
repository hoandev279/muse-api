"""MuseWorker: chạy trên máy phụ, mở trình duyệt Muse theo lệnh của máy chủ.

Máy worker không giữ account, lượt hay lịch sử — chỉ nhận lệnh (gửi prompt, xem
kết quả, đóng account) cùng cookie + proxy của account đó, giữ trong RAM, không
ghi ra đĩa. Kết nối đi ra máy chủ qua tunnel có sẵn nên không cần mở cổng.

Mất kết nối thì lệnh đang chạy vẫn chạy tiếp; nối lại trong LOCAL_GRACE_SECONDS
thì gửi nốt kết quả. Quá hạn thì đóng hết trình duyệt và đổi mã phiên để máy chủ
biết các lệnh cũ không còn.
"""

from __future__ import annotations

import argparse
import asyncio
import json
import logging
import os
import re
import secrets
import socket
import ssl
import subprocess
import sys
import threading
import tomllib
import uuid
from collections import Counter, OrderedDict
from collections.abc import Awaitable, Callable
from dataclasses import dataclass
from logging.handlers import RotatingFileHandler
from pathlib import Path
from typing import Any

from muse import __version__
from muse.client import ClientError, ClientProgress, MockBehavior, MockClient
from muse.session_store import Session
from muse.workers.protocol import (
    CONNECT_PATH,
    FEATURE_DOWNLOAD,
    FEATURE_PARALLEL_ACCOUNT,
    MAX_MESSAGE_BYTES,
    PROTOCOL_VERSION,
    b64decode,
    error_to_wire,
    file_to_wire,
    job_from_wire,
    poll_to_wire,
    progress_to_wire,
    result_file_to_wire,
    session_from_wire,
    sha256_hex,
    submit_to_wire,
)
from muse.workers.system_stats import SystemStats
from muse.workers.transport import Transport, TransportClosed, WebsocketsTransport

logger = logging.getLogger("muse.worker")

# Đổi theo địa chỉ API public của máy chủ Muse (tunnel). Sửa trong worker.toml.
DEFAULT_MASTER_URL = "https://muse-api.nathamedia.xyz"
CONFIG_FILENAME = "worker.toml"
IDENTITY_FILENAME = "worker_identity.json"
LOG_FILENAME = "MuseWorker.log"
TASK_NAME = "MuseWorkerAutoStart"
# Ngắn hơn GRACE_SECONDS của máy chủ (90 giây): máy chủ chưa bỏ lệnh thì máy
# worker cũng chưa đóng trình duyệt.
LOCAL_GRACE_SECONDS = 60.0
STATS_INTERVAL = 10.0
RECONNECT_DELAYS = (1.0, 2.0, 5.0, 10.0, 20.0, 30.0)
REJECTED_DELAY = 60.0
FETCH_TIMEOUT = 120.0
MAX_CACHED_RESULTS = 2000
# Khoá chạy một bản duy nhất: watchdog bật lại mỗi 5 phút không sinh bản thứ hai.
# Khác DolaWorker (8329) để MuseWorker và DolaWorker chạy chung một máy được.
LOCK_PORT = 8339
_DIGEST_RE = re.compile(r"^[0-9a-f]{64}$")
_SUFFIX_RE = re.compile(r"^\.[A-Za-z0-9]{1,8}$")

DEFAULT_CONFIG_TEXT = f"""\
# Cấu hình MuseWorker — sửa xong thì tắt MuseWorker (Task Manager) và mở lại.

# Địa chỉ máy chủ Muse (API public qua tunnel).
master_url = "{DEFAULT_MASTER_URL}"

# Tên hiện trên tab "Máy worker" của máy chủ. Để trống = tên máy Windows.
name = ""

# Bỏ dấu # để ép chạy ẩn (true) hoặc hiện cửa sổ (false).
# Không đặt thì làm giống máy chủ (tab Cấu hình → Client).
# headless = true
"""


LICENSE_INSTALLED = "Đã nhận license CloakBrowser Pro từ máy chủ"
LICENSE_SAME = "License CloakBrowser Pro: máy này đã có, khớp với máy chủ"
LICENSE_NONE = "Máy chủ không gửi license Pro: trình duyệt chạy bản Free"


def _install_license(key: str | None) -> tuple[bool, str]:
    """Dùng key CloakBrowser Pro của máy chủ (CloakBrowser đọc lúc mở trình duyệt).

    Trả về (đang chạy Pro hay không, dòng log mô tả).
    """
    from muse.cloak_license import CloakLicenseError, current_license_key, save_license_key

    if not key:
        return False, LICENSE_NONE
    if current_license_key() == key:
        return True, LICENSE_SAME
    try:
        save_license_key(key)
    except CloakLicenseError as exc:
        return False, f"Không lưu được license Pro: {exc}"
    return True, LICENSE_INSTALLED


class WorkerRejected(RuntimeError):
    """Máy chủ từ chối máy này (sai khoá, sai phiên bản...)."""


@dataclass(frozen=True)
class WorkerSettings:
    master_url: str
    name: str
    headless: bool | None
    data_dir: Path


@dataclass(frozen=True)
class WorkerIdentity:
    machine_id: str
    secret: str


def load_worker_settings(root: Path) -> WorkerSettings:
    path = root / CONFIG_FILENAME
    if not path.is_file():
        path.write_text(DEFAULT_CONFIG_TEXT, encoding="utf-8")
    data = tomllib.loads(path.read_text(encoding="utf-8-sig"))
    master_url = str(data.get("master_url") or DEFAULT_MASTER_URL).strip().rstrip("/")
    if not master_url.startswith(("https://", "http://")):
        raise ValueError(f"{CONFIG_FILENAME}: master_url phải bắt đầu bằng https://")
    name = str(data.get("name") or "").strip() or socket.gethostname()
    headless = data.get("headless")
    if headless is not None and not isinstance(headless, bool):
        raise ValueError(f"{CONFIG_FILENAME}: headless phải là true hoặc false")
    return WorkerSettings(master_url, name[:64], headless, root / "worker_data")


def load_identity(root: Path) -> WorkerIdentity:
    """Mã máy + khoá máy, sinh một lần rồi giữ nguyên (máy chủ nhận ra máy đã duyệt)."""
    path = root / IDENTITY_FILENAME
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
        identity = WorkerIdentity(str(data["machine_id"]), str(data["secret"]))
        if len(identity.machine_id) >= 8 and len(identity.secret) >= 16:
            return identity
    except (OSError, ValueError, KeyError, TypeError):
        pass
    identity = WorkerIdentity(uuid.uuid4().hex, secrets.token_urlsafe(32))
    path.write_text(
        json.dumps({"machine_id": identity.machine_id, "secret": identity.secret}),
        encoding="utf-8",
    )
    return identity


def websocket_url(master_url: str) -> str:
    base = master_url.rstrip("/")
    if base.startswith("https://"):
        base = "wss://" + base[len("https://") :]
    elif base.startswith("http://"):
        base = "ws://" + base[len("http://") :]
    return base + CONNECT_PATH


def make_client(settings: dict[str, Any], data_dir: Path, headless_override: bool | None) -> Any:
    """Client trình duyệt giống hệt máy chủ, theo cấu hình máy chủ gửi xuống."""
    mode = settings.get("mode")
    if mode == "demo":
        return MockClient(MockBehavior(submit_delay=0.25, poll_delay=0.3, polls_until_done=2))
    from muse.muse_client import (
        DEFAULT_IMAGE_TEMPLATE,
        DEFAULT_MAX_NUDGES,
        DEFAULT_REFERENCE_HINT,
        DEFAULT_VIDEO_TEMPLATE,
        CloakMuseClient,
    )

    headless = True if mode == "real" else bool(settings.get("headless", True))
    if headless_override is not None:
        headless = headless_override
    return CloakMuseClient(
        base_url=str(settings.get("base_url") or "https://muse.ai"),
        timeout=float(settings.get("timeout") or 30.0),
        headless=headless,
        humanize=bool(settings.get("humanize", True)),
        geoip=bool(settings.get("geoip", False)),
        verify_tls=bool(settings.get("verify_tls", True)),
        user_agent=settings.get("user_agent"),
        failure_capture_dir=data_dir / "errors",
        video_template=str(settings.get("video_template") or DEFAULT_VIDEO_TEMPLATE),
        image_template=str(settings.get("image_template") or DEFAULT_IMAGE_TEMPLATE),
        max_nudges=int(settings.get("max_nudges", DEFAULT_MAX_NUDGES)),
        reference_hint=str(settings.get("reference_hint", DEFAULT_REFERENCE_HINT)),
        # Máy chủ bản cũ không gửi "transport": giữ cách lái giao diện như máy chủ đó.
        transport=str(settings.get("transport") or "dom"),
    )


def tls_context() -> ssl.SSLContext:
    """Kho chứng chỉ của Windows + bộ chứng chỉ gốc certifi đóng kèm exe.

    Windows chỉ tải chứng chỉ gốc (vd ISRG Root X1 của Let's Encrypt, gốc của tunnel)
    khi trình duyệt/hệ thống cần tới; Python không kích hoạt việc đó nên máy cài mới
    báo SSLCertVerificationError. Vẫn giữ kho Windows cho gốc riêng (antivirus, công ty).
    """
    context = ssl.create_default_context()
    try:
        import certifi

        context.load_verify_locations(certifi.where())
    except (ImportError, OSError, ssl.SSLError):
        pass
    return context


def describe_connect_error(exc: BaseException) -> str:
    if isinstance(exc, ssl.SSLCertVerificationError):
        reason = exc.verify_message or str(exc)
        text = f"chứng chỉ HTTPS không hợp lệ: {reason}"
        if exc.verify_code in (9, 10):  # X509_V_ERR_CERT_NOT_YET_VALID / _HAS_EXPIRED
            text += " — kiểm tra ngày giờ của máy"
        return text
    return type(exc).__name__


async def connect_websocket(url: str) -> Transport:
    from websockets.asyncio.client import connect

    secure = {"ssl": tls_context()} if url.startswith("wss://") else {}
    connection = await connect(
        url,
        max_size=MAX_MESSAGE_BYTES,
        open_timeout=30,
        ping_interval=20,
        ping_timeout=40,
        user_agent_header=f"MuseWorker/{__version__}",
        **secure,
    )
    return WebsocketsTransport(connection)


class WorkerAgent:
    def __init__(
        self,
        settings: WorkerSettings,
        identity: WorkerIdentity,
        *,
        connect: Callable[[], Awaitable[Transport]] | None = None,
        client_factory: Callable[[dict[str, Any]], Any] | None = None,
        local_grace: float = LOCAL_GRACE_SECONDS,
        stats_interval: float = STATS_INTERVAL,
        reconnect_delays: tuple[float, ...] = RECONNECT_DELAYS,
        rejected_delay: float = REJECTED_DELAY,
    ) -> None:
        self.settings = settings
        self.identity = identity
        self.instance = uuid.uuid4().hex
        self.status = "Đang kết nối máy chủ..."
        self._connect = connect or (lambda: connect_websocket(websocket_url(settings.master_url)))
        self._client_factory = client_factory or (
            lambda master_settings: make_client(master_settings, settings.data_dir, settings.headless)
        )
        self._local_grace = local_grace
        self._stats_interval = stats_interval
        self._reconnect_delays = reconnect_delays
        self._rejected_delay = rejected_delay
        self._client: Any = None
        self._client_settings: dict[str, Any] | None = None
        self._sessions: dict[str, Session] = {}
        # Số job đang chạy trên từng account (nhiều job song song cùng account).
        self._account_jobs: Counter[str] = Counter()
        self._running: dict[str, asyncio.Task[None]] = {}
        self._results: OrderedDict[str, dict[str, Any]] = OrderedDict()
        self._own_calls: dict[str, asyncio.Future[Any]] = {}
        self._transport: Transport | None = None
        # Kết nối đang mở (kể cả lúc chưa được duyệt), để stop() ngắt được ngay.
        self._connection: Transport | None = None
        self._master_instance: str | None = None
        self._grace_task: asyncio.Task[None] | None = None
        self._background: set[asyncio.Task[Any]] = set()
        self._next_id = 0
        self._stop = asyncio.Event()
        self._system = SystemStats()
        # None: chưa nhận welcome. Báo lên máy chủ trong stats (cột License trên tab Máy worker).
        self._pro: bool | None = None
        self._license_note: str | None = None

    @property
    def refs_dir(self) -> Path:
        return self.settings.data_dir / "references"

    def stop(self) -> None:
        self._stop.set()
        if self._connection is not None:
            self._spawn(self._connection.close())

    # ---- vòng kết nối -----------------------------------------------------------

    async def run_forever(self) -> None:
        attempt = 0
        while not self._stop.is_set():
            try:
                transport = await self._connect()
            except Exception as exc:  # noqa: BLE001 - mất mạng, máy chủ tắt...
                delay = self._reconnect_delays[min(attempt, len(self._reconnect_delays) - 1)]
                attempt += 1
                self._set_status(
                    f"Không kết nối được máy chủ ({describe_connect_error(exc)}); thử lại sau {delay:.0f}s"
                )
                await self._sleep(delay)
                continue
            attempt = 0
            try:
                await self.run_session(transport)
            except WorkerRejected as exc:
                self._set_status(f"Máy chủ từ chối: {exc}")
                await self._sleep(self._rejected_delay)
            finally:
                await transport.close()
            await self._sleep(self._reconnect_delays[0])
        await self.aclose()

    async def _sleep(self, delay: float) -> None:
        try:
            await asyncio.wait_for(self._stop.wait(), delay)
        except TimeoutError:
            pass

    async def run_session(self, transport: Transport) -> None:
        """Chạy một kết nối tới khi nó đóng."""
        self._connection = transport
        await transport.send(
            {
                "type": "hello",
                "protocol": PROTOCOL_VERSION,
                "machine_id": self.identity.machine_id,
                "secret": self.identity.secret,
                "instance": self.instance,
                "name": self.settings.name,
                "version": __version__,
                "features": [FEATURE_DOWNLOAD, FEATURE_PARALLEL_ACCOUNT],
            }
        )
        stats_task = asyncio.get_running_loop().create_task(self._stats_loop(transport))
        try:
            while True:
                message = await transport.receive()
                kind = message.get("type")
                if kind == "pending":
                    self._set_status(
                        f"Chờ duyệt: mở tab \"Máy worker\" trên máy chủ, bấm Duyệt cho máy {self.settings.name}"
                    )
                elif kind == "rejected":
                    raise WorkerRejected(str(message.get("reason") or "không rõ lý do"))
                elif kind == "welcome":
                    await self._on_welcome(transport, message)
                elif kind == "call":
                    self._start_call(message)
                elif kind == "cancel":
                    task = self._running.get(str(message.get("id")))
                    if task is not None:
                        task.cancel()
                elif kind == "result":
                    self._resolve_own_call(message)
        except TransportClosed:
            pass
        finally:
            stats_task.cancel()
            if self._connection is transport:
                self._connection = None
            self._on_disconnect(transport)

    async def _on_welcome(self, transport: Transport, message: dict[str, Any]) -> None:
        master_instance = str(message.get("master_instance") or "")
        if self._master_instance is not None and master_instance != self._master_instance:
            # Máy chủ khởi động lại: mọi job cũ đã bị huỷ bên đó.
            await self._reset("máy chủ đã khởi động lại", new_instance=False)
        self._master_instance = master_instance
        settings = message.get("settings")
        if isinstance(settings, dict):
            self._client_settings = settings
            license_key = settings.get("cloak_license")
            self._pro, note = await asyncio.to_thread(
                _install_license, license_key if isinstance(license_key, str) else None
            )
            if note != self._license_note:  # nối lại nhiều lần: chỉ ghi khi trạng thái đổi
                self._license_note = note
                (logger.info if self._pro else logger.warning)("%s", note)
        if self._grace_task is not None:
            self._grace_task.cancel()
            self._grace_task = None
        self._transport = transport
        self._set_status(f"Đã kết nối máy chủ ({message.get('name') or self.settings.name})")
        for call_id in message.get("waiting") or ():
            call_id = str(call_id)
            if call_id in self._results:
                await self._send(self._results[call_id])
            elif call_id not in self._running:
                await self._send({"type": "unknown", "id": call_id})

    def _on_disconnect(self, transport: Transport) -> None:
        if self._transport is not transport:
            return
        self._transport = None
        for future in self._own_calls.values():
            if not future.done():
                future.set_exception(TransportClosed("mất kết nối máy chủ"))
        self._own_calls.clear()
        self._set_status("Mất kết nối máy chủ, đang nối lại...")
        if self._grace_task is None:
            self._grace_task = asyncio.get_running_loop().create_task(self._expire())

    async def _expire(self) -> None:
        await asyncio.sleep(self._local_grace)
        self._grace_task = None
        await self._reset(f"mất kết nối máy chủ quá {int(self._local_grace)} giây", new_instance=True)

    async def _reset(self, reason: str, *, new_instance: bool) -> None:
        logger.warning("Đóng mọi trình duyệt: %s", reason)
        for task in tuple(self._running.values()):
            task.cancel()
        self._running.clear()
        self._results.clear()
        self._sessions.clear()
        self._account_jobs.clear()
        client, self._client = self._client, None
        if client is not None:
            try:
                await asyncio.wait_for(client.aclose(), timeout=30.0)
            except Exception:  # noqa: BLE001
                logger.exception("không đóng sạch trình duyệt")
        if new_instance:
            self.instance = uuid.uuid4().hex

    async def _stats_loop(self, transport: Transport) -> None:
        while True:
            stats = await asyncio.to_thread(self._system.sample)
            try:
                extra = {} if self._pro is None else {"pro": self._pro}
                await transport.send(
                    {
                        "type": "stats",
                        "running": len(self._running),
                        "accounts": len(self._sessions),
                        **extra,
                        **stats,
                    }
                )
            except TransportClosed:
                return
            await asyncio.sleep(self._stats_interval)

    # ---- lệnh từ máy chủ ---------------------------------------------------------

    def _start_call(self, message: dict[str, Any]) -> None:
        call_id = str(message.get("id"))
        if call_id in self._running:
            return
        if call_id in self._results:
            self._spawn(self._send(self._results[call_id]))
            return
        args = message.get("args") if isinstance(message.get("args"), dict) else {}
        task = asyncio.get_running_loop().create_task(
            self._run_call(call_id, str(message.get("method")), args)
        )
        self._running[call_id] = task

    async def _run_call(self, call_id: str, method: str, args: dict[str, Any]) -> None:
        try:
            value = await self._dispatch(method, args)
            reply: dict[str, Any] = {"type": "result", "id": call_id, "ok": True, "value": value}
        except asyncio.CancelledError:
            self._running.pop(call_id, None)
            return
        except Exception as exc:  # noqa: BLE001 - mọi lỗi đều trả về máy chủ phân loại
            reply = {"type": "result", "id": call_id, "ok": False, "error": error_to_wire(exc)}
        if self._running.pop(call_id, None) is None:
            return  # đã bị reset trong lúc chạy
        self._results[call_id] = reply
        while len(self._results) > MAX_CACHED_RESULTS:
            self._results.popitem(last=False)
        await self._send(reply)

    def _client_or_create(self) -> Any:
        if self._client is None:
            if self._client_settings is None:
                raise ClientError("máy worker chưa nhận cấu hình từ máy chủ", 503)
            self._client = self._client_factory(self._client_settings)
            setter = getattr(self._client, "set_progress_handler", None)
            if callable(setter):
                setter(self._on_progress)
        return self._client

    def _session_for(self, args: dict[str, Any]) -> Session:
        session = self._sessions.get(str(args.get("account")))
        if session is None:
            raise ClientError(
                "máy worker không còn phiên của account này (vừa khởi động lại?)",
                503,
                request_accepted=True,
            )
        return session

    async def _dispatch(self, method: str, args: dict[str, Any]) -> Any:
        if self._client is None and method in {"close_account", "close_all", "capture_failure", "end_job"}:
            self._sessions.clear()
            self._account_jobs.clear()
            return None  # chưa mở trình duyệt nào thì không có gì để đóng
        client = self._client_or_create()
        if method == "submit":
            session = session_from_wire(args.get("session"))
            job_data = args.get("job") if isinstance(args.get("job"), dict) else {}
            self._sessions[session.account] = session
            # Đếm từ trước khi gửi: máy chủ gọi end_job cho cả lượt gửi hỏng.
            self._account_jobs[session.account] += 1
            references = await self._fetch_references(job_data.get("references") or [])
            job = job_from_wire(job_data, references)
            return submit_to_wire(await client.submit(session, job))
        if method == "poll":
            return poll_to_wire(await client.poll(self._session_for(args), str(args.get("task_id"))))
        if method == "reset_account":
            await client.reset_account(self._session_for(args))
            return None
        if method == "download":
            # Muse không có URL tải: chỉ trình duyệt máy này (đã chạy job) bấm tải được.
            name = Path(str(args.get("name") or "result.mp4")).name
            dest = self.settings.data_dir / "results" / f"{uuid.uuid4().hex}_{name}"
            path = await client.download(self._session_for(args), str(args.get("url")), dest)
            try:
                return result_file_to_wire(path)
            finally:
                Path(path).unlink(missing_ok=True)
        if method == "end_job":
            # Một job xong: client trả tab của job, account hết job thì tự đóng cửa sổ.
            account = str(args.get("account"))
            session = self._sessions.get(account)
            end = getattr(client, "end_job", None)
            task_id = args.get("task_id")
            try:
                if session is not None and end is not None:
                    await end(session, args.get("job_index"), str(task_id) if task_id else None)
            finally:
                self._account_jobs[account] -= 1
                if self._account_jobs[account] <= 0:
                    del self._account_jobs[account]
                    self._sessions.pop(account, None)
            return None
        if method == "close_account":
            session = self._sessions.pop(str(args.get("account")), None)
            self._account_jobs.pop(str(args.get("account")), None)
            close = getattr(client, "close_account", None)
            if session is not None and close is not None:
                await close(session)
            return None
        if method == "capture_failure":
            session = self._sessions.get(str(args.get("account")))
            capture = getattr(client, "capture_failure", None)
            if session is None or capture is None:
                return None
            return file_to_wire(await capture(session, str(args.get("task_id")), str(args.get("reason"))))
        if method == "close_all":
            close = getattr(client, "close_account", None)
            sessions, self._sessions = list(self._sessions.values()), {}
            self._account_jobs.clear()
            for session in sessions:
                if close is not None:
                    try:
                        await close(session)
                    except Exception:  # noqa: BLE001 - dọn tiếp account khác
                        logger.exception("không đóng được account")
            return None
        raise ValueError(f"lệnh không hỗ trợ: {method}")

    async def _fetch_references(self, references: list[Any]) -> tuple[str, ...]:
        paths: list[str] = []
        for reference in references:
            digest = str(reference.get("sha256") if isinstance(reference, dict) else "")
            if not _DIGEST_RE.match(digest):
                raise ClientError("ảnh tham chiếu không hợp lệ", 400)
            suffix = Path(str(reference.get("name") or "")).suffix.lower()
            path = self.refs_dir / f"{digest}{suffix if _SUFFIX_RE.match(suffix) else '.png'}"
            if not path.is_file():
                try:
                    value = await asyncio.wait_for(
                        self._call_master("fetch_file", {"sha256": digest}), FETCH_TIMEOUT
                    )
                    data = b64decode(value.get("data") if isinstance(value, dict) else None)
                except (TransportClosed, TimeoutError, ValueError) as exc:
                    raise ClientError("không lấy được ảnh tham chiếu từ máy chủ", 503) from exc
                if sha256_hex(data) != digest:
                    raise ClientError("ảnh tham chiếu tải về bị hỏng", 503)
                self.refs_dir.mkdir(parents=True, exist_ok=True)
                tmp = path.with_suffix(path.suffix + ".part")
                tmp.write_bytes(data)
                os.replace(tmp, path)
            paths.append(str(path))
        return tuple(paths)

    async def _call_master(self, method: str, args: dict[str, Any]) -> Any:
        transport = self._transport
        if transport is None:
            raise TransportClosed("chưa kết nối máy chủ")
        self._next_id += 1
        call_id = f"w{self._next_id}"
        future: asyncio.Future[Any] = asyncio.get_running_loop().create_future()
        self._own_calls[call_id] = future
        try:
            await transport.send({"type": "call", "id": call_id, "method": method, "args": args})
            return await future
        finally:
            self._own_calls.pop(call_id, None)

    def _resolve_own_call(self, message: dict[str, Any]) -> None:
        future = self._own_calls.pop(str(message.get("id")), None)
        if future is None or future.done():
            return
        if message.get("ok"):
            future.set_result(message.get("value"))
        else:
            error = message.get("error") if isinstance(message.get("error"), dict) else {}
            future.set_exception(ValueError(str(error.get("message") or "máy chủ báo lỗi")))

    def _on_progress(self, progress: ClientProgress) -> None:
        self._spawn(self._send(progress_to_wire(progress)))

    async def _send(self, message: dict[str, Any]) -> None:
        transport = self._transport
        if transport is None:
            return  # kết quả nằm trong _results, gửi lại khi nối lại
        try:
            await transport.send(message)
        except TransportClosed:
            pass

    def _spawn(self, coroutine: Any) -> None:
        task = asyncio.get_running_loop().create_task(coroutine)
        self._background.add(task)
        task.add_done_callback(self._background.discard)

    def _set_status(self, text: str) -> None:
        if text != self.status:
            self.status = text
            logger.info("%s", text)

    async def aclose(self) -> None:
        if self._grace_task is not None:
            self._grace_task.cancel()
            self._grace_task = None
        await self._reset("MuseWorker đang tắt", new_instance=False)


# ---- chạy như chương trình (MuseWorker.exe hoặc python -m muse.workers.agent) ----


def worker_root() -> Path:
    if getattr(sys, "frozen", False):
        return Path(sys.executable).resolve().parent
    return Path.cwd()


def _setup_logging(root: Path) -> None:
    handlers: list[logging.Handler] = [
        RotatingFileHandler(root / LOG_FILENAME, maxBytes=5 * 1024 * 1024, backupCount=3, encoding="utf-8")
    ]
    if sys.stderr is not None:
        handlers.append(logging.StreamHandler())
    logging.basicConfig(
        level=logging.INFO,
        format="%(asctime)s %(levelname)s %(name)s: %(message)s",
        handlers=handlers,
        force=True,
    )


def _single_instance_lock() -> socket.socket | None:
    lock = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
    if hasattr(socket, "SO_EXCLUSIVEADDRUSE"):
        lock.setsockopt(socket.SOL_SOCKET, socket.SO_EXCLUSIVEADDRUSE, 1)
    try:
        lock.bind(("127.0.0.1", LOCK_PORT))
        lock.listen(1)
    except OSError:
        lock.close()
        return None
    return lock


def _message_box(text: str) -> None:
    """Hộp thông báo Windows ở luồng riêng: không chặn MuseWorker."""
    if sys.platform != "win32":
        print(text)
        return

    def show() -> None:
        import ctypes

        ctypes.windll.user32.MessageBoxW(0, text, "MuseWorker", 0x40)

    threading.Thread(target=show, daemon=True).start()


_TASK_SCRIPT = """
$ErrorActionPreference = 'Stop'
$exe = '{exe}'
Get-ScheduledTask -TaskName '{task}' -ErrorAction SilentlyContinue | Unregister-ScheduledTask -Confirm:$false
$action = New-ScheduledTaskAction -Execute $exe -Argument '--background' -WorkingDirectory (Split-Path -Parent $exe)
$logon = New-ScheduledTaskTrigger -AtLogOn -User "$env:USERDOMAIN\\$env:USERNAME"
$watch = New-ScheduledTaskTrigger -Once -At (Get-Date).Date -RepetitionInterval (New-TimeSpan -Minutes 5) -RepetitionDuration (New-TimeSpan -Days 3650)
$settings = New-ScheduledTaskSettingsSet -AllowStartIfOnBatteries -DontStopIfGoingOnBatteries -ExecutionTimeLimit ([TimeSpan]::Zero) -StartWhenAvailable -MultipleInstances IgnoreNew
$principal = New-ScheduledTaskPrincipal -UserId "$env:USERDOMAIN\\$env:USERNAME" -LogonType Interactive -RunLevel Limited
Register-ScheduledTask -TaskName '{task}' -Action $action -Trigger @($logon, $watch) -Settings $settings -Principal $principal -Description 'MuseWorker: tu bat khi dang nhap, watchdog 5 phut' | Out-Null
"""


def _powershell(script: str) -> subprocess.CompletedProcess[str]:
    return subprocess.run(
        ["powershell.exe", "-NoProfile", "-ExecutionPolicy", "Bypass", "-Command", script],
        capture_output=True,
        text=True,
        creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
        check=False,
    )


def install_autostart(exe: Path) -> str | None:
    """Tạo Scheduled Task (khi đăng nhập + watchdog 5 phút). Trả lỗi nếu không tạo được."""
    script = _TASK_SCRIPT.format(exe=str(exe).replace("'", "''"), task=TASK_NAME)
    result = _powershell(script)
    return None if result.returncode == 0 else (result.stderr or result.stdout).strip()[:300]


def uninstall_autostart() -> None:
    _powershell(
        f"Get-ScheduledTask -TaskName '{TASK_NAME}' -ErrorAction SilentlyContinue "
        "| Unregister-ScheduledTask -Confirm:$false"
    )


def main(argv: list[str] | None = None) -> None:
    parser = argparse.ArgumentParser(description="MuseWorker — máy chạy trình duyệt cho máy chủ Muse")
    parser.add_argument("--background", action="store_true", help="chạy nền (Scheduled Task gọi)")
    parser.add_argument("--uninstall", action="store_true", help="gỡ tự chạy khi đăng nhập")
    args = parser.parse_args(argv)

    root = worker_root()
    _setup_logging(root)
    frozen = getattr(sys, "frozen", False)
    if args.uninstall:
        uninstall_autostart()
        _message_box("Đã gỡ MuseWorker khỏi danh sách tự chạy. Tắt bản đang chạy bằng Task Manager.")
        return

    lock = _single_instance_lock()
    if lock is None:
        if not args.background:
            _message_box("MuseWorker đang chạy rồi. Xem MuseWorker.log cạnh file exe.")
        return

    try:
        settings = load_worker_settings(root)
    except (OSError, ValueError, tomllib.TOMLDecodeError) as exc:
        logger.error("%s", exc)
        _message_box(f"Lỗi {CONFIG_FILENAME}: {exc}")
        return
    identity = load_identity(root)
    logger.info("MuseWorker %s — máy %s, máy chủ %s", __version__, settings.name, settings.master_url)

    from muse.sync_license import (
        SyncLicenseError,
        load_sync_account,
        refresh_license_in_background,
        sync_is_disabled,
    )

    # Worker nhận key Pro từ máy chủ mỗi lần kết nối; SyncServer chỉ dùng khi exe có nhúng
    # tài khoản sync (bản dựng thường không có, và không cần).
    try:
        embedded = load_sync_account() is not None
    except SyncLicenseError:
        embedded = True  # file hỏng: để refresh ghi lỗi ra log
    if embedded and not sync_is_disabled():
        refresh_license_in_background(lambda result: logger.info("License Pro: %s", result.detail))

    if frozen and not args.background:
        problem = install_autostart(Path(sys.executable).resolve())
        if problem:
            logger.warning("Không tạo được tự chạy: %s", problem)
        _message_box(
            f"MuseWorker đang chạy nền trên máy {settings.name}.\n\n"
            "Mở tab \"Máy worker\" trên máy chủ và bấm Duyệt cho máy này.\n"
            + ("Đã cài tự chạy khi đăng nhập Windows.\n" if not problem else "")
            + f"\nNhật ký: {root / LOG_FILENAME}"
        )

    agent = WorkerAgent(settings, identity)
    try:
        asyncio.run(agent.run_forever())
    except KeyboardInterrupt:
        pass
    finally:
        lock.close()


if __name__ == "__main__":
    main()
