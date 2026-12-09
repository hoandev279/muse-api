"""Nhắn Telegram khi Muse có vẻ vừa đổi giao diện (port từ dola-video, chỉnh cho Muse).

Dấu hiệu: một máy có nhiều lượt chạy job liên tiếp hỏng vì không thấy hoặc không
bấm được phần tử trên trang Muse — ô soạn tin, tin nhắn của mình, ô đính kèm ảnh,
nút tải video (CloakBrowser báo "failed ... check", Playwright chờ phần tử quá hạn...).

Khác Dola: với Muse, lỗi giao diện có thể nằm SAU bước gửi (đổi nút "Tải video
xuống" thì job nào cũng gửi được rồi mới hỏng lúc tải). Nên bộ đếm của một máy chỉ
về 0 khi một job của máy đó xong TRỌN (đã tải được kết quả), không phải khi gửi lọt.
Lỗi mạng, hết quota, phiên hết hạn, agent từ chối / hỏi lại... không được tính và
cũng không đưa bộ đếm về 0.
"""

from __future__ import annotations

import asyncio
import re
import time
from collections.abc import Awaitable, Callable
from datetime import datetime

import httpx

from muse.config import TelegramConfig

TELEGRAM_API = "https://api.telegram.org"
SEND_TIMEOUT_SECONDS = 15.0
# Tin Telegram tối đa 4096 ký tự; lỗi Playwright kèm call log có thể dài hơn.
MAX_ERROR_CHARS = 600

# Không mở được trang / mất mạng: không nói gì về giao diện.
_NETWORK_RE = re.compile(r"navigating to|net::ERR_|ERR_PROXY|ERR_TUNNEL", re.IGNORECASE)
_UI_ERROR_RE = re.compile(
    "|".join(
        (
            # CloakBrowser: phần tử bị che, ẩn, không còn trong DOM...
            r"failed \w+ check",
            # Playwright chờ một phần tử không bao giờ hiện ra.
            r"waiting for (?:locator|selector|get_by_\w+)\b",
            r"strict mode violation",
            # Các lỗi muse_client tự phát hiện khi trang không như đã dò.
            r"không thấy ô soạn tin của Muse",
            r"Muse không giữ được đoạn chat mới",
            r"không thấy tin nhắn của mình trong đoạn chat",
            r"không đính kèm được ảnh tham chiếu",
            r"Muse mới hiện \d+/\d+ ảnh tham chiếu",
            r"không đọc được nút của tin nhắn Muse",
            r"không thấy nút tải trong tin nhắn của Muse",
            r"tải file từ Muse thất bại",
        )
    ),
    re.IGNORECASE,
)

Sender = Callable[[str, str, str], Awaitable[None]]


class TelegramError(RuntimeError):
    """Telegram không nhận tin."""


def is_ui_error(error: str) -> bool:
    """Lỗi do không tìm thấy/không bấm được phần tử trên trang Muse."""
    return bool(_UI_ERROR_RE.search(error)) and not _NETWORK_RE.search(error)


async def send_telegram(token: str, chat_id: str, text: str) -> None:
    async with httpx.AsyncClient(timeout=SEND_TIMEOUT_SECONDS) as client:
        response = await client.post(
            f"{TELEGRAM_API}/bot{token}/sendMessage",
            json={"chat_id": chat_id, "text": text, "disable_web_page_preview": True},
        )
    if response.status_code != 200:
        try:
            description = response.json().get("description", "")
        except ValueError:
            description = ""
        raise TelegramError(f"Telegram trả HTTP {response.status_code} {description}".strip())


async def recent_chats(token: str) -> dict[str, str]:
    """Các chat vừa nhắn bot (getUpdates): {chat_id: "tên (loại)"} — để tìm chat_id."""
    async with httpx.AsyncClient(timeout=SEND_TIMEOUT_SECONDS) as client:
        response = await client.get(f"{TELEGRAM_API}/bot{token}/getUpdates")
    if response.status_code != 200:
        raise TelegramError(f"Telegram trả HTTP {response.status_code}: sai bot_token?")
    chats: dict[str, str] = {}
    for update in response.json().get("result", []):
        # my_chat_member: bot vừa được thêm vào nhóm, chưa ai nhắn gì.
        message = (
            update.get("message")
            or update.get("channel_post")
            or update.get("my_chat_member")
            or {}
        )
        chat = message.get("chat") or {}
        if "id" in chat:
            name = chat.get("title") or " ".join(
                part for part in (chat.get("first_name"), chat.get("last_name")) if part
            )
            chats[str(chat["id"])] = f"{name or chat.get('username', '')} ({chat.get('type')})"
    return chats


def hide_token(text: str, token: str) -> str:
    """Lỗi httpx có thể kèm URL, mà URL chứa token."""
    return text.replace(token, "<token>") if token else text


class UiErrorAlerts:
    """Đếm lỗi giao diện liên tiếp theo từng máy và nhắn Telegram khi quá ngưỡng.

    Cả app nhắn tối đa một tin mỗi repeat_minutes: Muse đổi giao diện thì mọi máy
    lỗi cùng lúc, một tin liệt kê các máy đang lỗi là đủ.
    """

    def __init__(
        self,
        settings: Callable[[], TelegramConfig],
        *,
        log: Callable[[str], None] | None = None,
        send: Sender = send_telegram,
        clock: Callable[[], float] = time.monotonic,
    ) -> None:
        # Đọc lại mỗi lần: config đổi ở tab Cấu hình thì có hiệu lực ngay.
        self._settings = settings
        self._log = log or (lambda _message: None)
        self._send = send
        self._clock = clock
        # Số lần lỗi giao diện liên tiếp của từng máy.
        self._streaks: dict[str, int] = {}
        # Lúc báo gần nhất (giây, đồng hồ đơn điệu).
        self._alerted_at: float | None = None
        self._tasks: set[asyncio.Task[None]] = set()

    def record(self, machine: str, error: str | None) -> None:
        """Gọi sau mỗi lượt chạy job; error=None khi job xong trọn (đã tải kết quả)."""
        if error is None:
            self._streaks.pop(machine, None)
            return
        if not is_ui_error(error):
            return
        count = self._streaks[machine] = self._streaks.get(machine, 0) + 1
        settings = self._settings()
        if count < settings.ui_error_streak:
            return
        now = self._clock()
        if (
            self._alerted_at is not None
            and now - self._alerted_at < settings.repeat_minutes * 60
        ):
            return
        self._alerted_at = now
        failing = {
            name: streak
            for name, streak in self._streaks.items()
            if streak >= settings.ui_error_streak
        }
        self._notify(_alert_text(machine, error, failing))

    def streaks(self) -> dict[str, int]:
        return dict(self._streaks)

    async def drain(self) -> None:
        """Chờ các tin đang gửi (dùng khi tắt app và trong test)."""
        while self._tasks:
            await asyncio.gather(*tuple(self._tasks), return_exceptions=True)

    def _notify(self, text: str) -> None:
        self._log(text)
        settings = self._settings()
        token = settings.resolved_bot_token()
        if token is None or settings.chat_id is None:
            return
        try:
            loop = asyncio.get_running_loop()
        except RuntimeError:
            return
        task = loop.create_task(self._deliver(token, settings.chat_id, text))
        self._tasks.add(task)
        task.add_done_callback(self._tasks.discard)

    async def _deliver(self, token: str, chat_id: str, text: str) -> None:
        try:
            await self._send(token, chat_id, text)
        except Exception as exc:  # noqa: BLE001 — báo lỗi không được làm hỏng job
            detail = hide_token(str(exc), token) or type(exc).__name__
            self._log(f"Không gửi được tin Telegram: {detail}")


def _alert_text(machine: str, error: str, failing: dict[str, int]) -> str:
    error = " ".join(error.split())
    if len(error) > MAX_ERROR_CHARS:
        error = error[: MAX_ERROR_CHARS - 1] + "…"
    machines = ", ".join(
        f"{name} {count} lần"
        for name, count in sorted(failing.items(), key=lambda item: -item[1])
    )
    return "\n".join(
        (
            "⚠️ Muse: job liên tiếp hỏng vì không thấy/không bấm được phần tử trên trang "
            "(ô soạn tin, tin nhắn, nút tải...)",
            f"Máy đang lỗi: {machines}",
            f"Lỗi gần nhất ({machine}): {error}",
            f"Lúc: {datetime.now().astimezone():%H:%M %d/%m}",
            "Nhiều máy cùng lỗi thường là Muse đổi giao diện; chỉ một máy thì "
            "thường do máy đó chậm hoặc mạng kém.",
            "Lỗi ở bước gửi thì chưa tốn lượt; lỗi ở bước tải thì video vẫn nằm trong "
            "đoạn chat Muse — tải lại bằng scripts/recover_thread.py.",
        )
    )
