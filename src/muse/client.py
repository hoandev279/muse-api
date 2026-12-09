"""Video-client protocol and a self-contained demo implementation."""

from __future__ import annotations

import asyncio
import base64
import random
import re
import struct
import zlib
from collections.abc import Callable
from dataclasses import dataclass
from enum import StrEnum
from pathlib import Path
from typing import Protocol

from muse.jobs import Job, MediaKind
from muse.session_store import Session

PNG_SIGNATURE = b"\x89PNG\r\n\x1a\n"
PNG_BIT_DEPTH = 8
PNG_COLOR_TYPE_RGB = 2

THUMBNAIL_SIZE = 96
MOCK_MP4 = base64.b64decode(
    """
AAAAIGZ0eXBpc29tAAACAGlzb21pc28yYXZjMW1wNDEAAAMXbW9vdgAAAGxtdmhkAAAAAAAAAAAAAAAAAAAD6AAAAMgAAQAAAQAA
AAAAAAAAAAAAAAEAAAAAAAAAAAAAAAAAAAABAAAAAAAAAAAAAAAAAABAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAgAA
AkF0cmFrAAAAXHRraGQAAAADAAAAAAAAAAAAAAABAAAAAAAAAMgAAAAAAAAAAAAAAAAAAAAAAAEAAAAAAAAAAAAAAAAAAAABAAAA
AAAAAAAAAAAAAABAAAAAAKAAAABaAAAAAAAkZWR0cwAAABxlbHN0AAAAAAAAAAEAAADIAAAAAAABAAAAAAG5bWRpYQAAACBtZGhk
AAAAAAAAAAAAAAAAAAAoAAAACABVxAAAAAAALWhkbHIAAAAAAAAAAHZpZGUAAAAAAAAAAAAAAABWaWRlb0hhbmRsZXIAAAABZG1p
bmYAAAAUdm1oZAAAAAEAAAAAAAAAAAAAACRkaW5mAAAAHGRyZWYAAAAAAAAAAQAAAAx1cmwgAAAAAQAAASRzdGJsAAAAwHN0c2QA
AAAAAAAAAQAAALBhdmMxAAAAAAAAAAEAAAAAAAAAAAAAAAAAAAAAAKAAWgBIAAAASAAAAAAAAAABFUxhdmM2Mi4yOC4xMDEgbGli
eDI2NAAAAAAAAAAAAAAAGP//AAAANmF2Y0MBZAAK/+EAGWdkAAqs2UKN+TARAAADAAEAAAMACg8SJZYBAAZo6+PLIsD9+PgAAAAA
EHBhc3AAAAABAAAAAQAAABRidHJ0AAAAAAAAdEAAAAAAAAAAGHN0dHMAAAAAAAAAAQAAAAEAAAgAAAAAHHN0c2MAAAAAAAAAAQAA
AAEAAAABAAAAAQAAABRzdHN6AAAAAAAAAugAAAABAAAAFHN0Y28AAAAAAAAAAQAAA0cAAABidWR0YQAAAFptZXRhAAAAAAAAACFo
ZGxyAAAAAAAAAABtZGlyYXBwbAAAAAAAAAAAAAAAAC1pbHN0AAAAJal0b28AAAAdZGF0YQAAAAEAAAAATGF2ZjYyLjEyLjEwMQAA
AAhmcmVlAAAC8G1kYXQAAAKtBgX//6ncRem95tlIt5Ys2CDZI+7veDI2NCAtIGNvcmUgMTY1IHIzMjIzIDA0ODBjYjAgLSBILjI2
NC9NUEVHLTQgQVZDIGNvZGVjIC0gQ29weWxlZnQgMjAwMy0yMDI1IC0gaHR0cDovL3d3dy52aWRlb2xhbi5vcmcveDI2NC5odG1s
IC0gb3B0aW9uczogY2FiYWM9MSByZWY9MyBkZWJsb2NrPTE6MDowIGFuYWx5c2U9MHgzOjB4MTEzIG1lPWhleCBzdWJtZT03IHBz
eT0xIHBzeV9yZD0xLjAwOjAuMDAgbWl4ZWRfcmVmPTEgbWVfcmFuZ2U9MTYgY2hyb21hX21lPTEgdHJlbGxpcz0xIDh4OGRjdD0x
IGNxbT0wIGRlYWR6b25lPTIxLDExIGZhc3RfcHNraXA9MSBjaHJvbWFfcXBfb2Zmc2V0PS0yIHRocmVhZHM9MyBsb29rYWhlYWRf
dGhyZWFkcz0xIHNsaWNlZF90aHJlYWRzPTAgbnI9MCBkZWNpbWF0ZT0xIGludGVybGFjZWQ9MCBibHVyYXlfY29tcGF0PTAgY29u
c3RyYWluZWRfaW50cmE9MCBiZnJhbWVzPTMgYl9weXJhbWlkPTIgYl9hZGFwdD0xIGJfYmlhcz0wIGRpcmVjdD0xIHdlaWdodGI9
MSBvcGVuX2dvcD0wIHdlaWdodHA9MiBrZXlpbnQ9MjUwIGtleWludF9taW49NSBzY2VuZWN1dD00MCBpbnRyYV9yZWZyZXNoPTAg
cmNfbG9va2FoZWFkPTQwIHJjPWNyZiBtYnRyZWU9MSBjcmY9MjMuMCBxY29tcD0wLjYwIHFwbWluPTAgcXBtYXg9NjkgcXBzdGVw
PTQgaXBfcmF0aW89MS40MCBhcT0xOjEuMDAAgAAAADNliIQAP//+5nX4FNc7vpAD3+uKxVynnAXdc3gzc3RUlD9BIBSYrzMbaSm1
QZ8ACpg89yE=
"""
)


_URL_CREDENTIALS_RE = re.compile(r"(\b[a-z][a-z0-9+.-]*://)[^\s'\"]*@", re.IGNORECASE)
_BROWSER_LOGS_MARKER = "\nBrowser logs:"


def safe_error_text(text: str) -> str:
    """Error text safe for logs, the UI and job history.

    Playwright appends "Browser logs: <launching> chrome ... --proxy-server=
    http://user:pass@host" to errors from a closed browser, and proxies may
    carry credentials in any URL; drop the logs and mask every user:pass.
    """
    return _URL_CREDENTIALS_RE.sub(r"\1***@", text.split(_BROWSER_LOGS_MARKER, 1)[0])


class ClientError(RuntimeError):
    """Lỗi từ API. Giữ status/body để errors.classify quyết định trạng thái account."""

    def __init__(
        self,
        message: str,
        status_code: int = 0,
        body: str = "",
        *,
        request_accepted: bool = False,
        credits_consumed: bool | None = None,
        request_id: str | None = None,
        conversation_id: str | None = None,
        retry_safe: bool = False,
    ) -> None:
        # Messages are often built from Playwright errors and end up in the
        # UI and job history; never let proxy credentials through.
        super().__init__(safe_error_text(message))
        self.status_code = status_code
        self.body = body
        self.request_accepted = request_accepted
        self.credits_consumed = credits_consumed
        # Muse đã nhận prompt nhưng báo hỏng, không trừ credit và không có
        # video: gửi lại cùng job bằng account khác không tốn lượt hai lần.
        self.retry_safe = retry_safe
        self.request_id = request_id
        self.conversation_id = conversation_id
        # Ảnh chụp trang Muse lúc lỗi (client trình duyệt điền vào, nếu chụp được).
        self.screenshot: Path | None = None


class ProgressStage(StrEnum):
    """Observable steps between assigning an account and receiving a video."""

    OPEN_BROWSER = "open_browser"
    ENTER_PROMPT = "enter_prompt"
    SUBMITTED = "submitted"
    GENERATING = "generating"


@dataclass(frozen=True)
class ClientProgress:
    job_index: int
    account: str
    stage: ProgressStage
    request_id: str | None = None
    conversation_id: str | None = None


ProgressHandler = Callable[[ClientProgress], None]


@dataclass(frozen=True)
class SubmitResult:
    task_id: str
    request_id: str | None = None
    conversation_id: str | None = None


@dataclass(frozen=True)
class PollResult:
    done: bool
    video_url: str | None = None
    thumbnail_url: str | None = None
    image_urls: tuple[str, ...] = ()
    # Tải video_url hỏng thì thử lần lượt các URL này (vd. bản có logo).
    fallback_video_urls: tuple[str, ...] = ()
    # video_url là luồng không logo của Muse.
    watermark_free: bool = False
    # Thời gian tạo Muse báo trước ("be ready in 25 minutes"), tính bằng giây.
    ready_in_seconds: float | None = None
    # Vừa nhắn "tiếp" cho Muse Pro (chưa ra video): runner tính lại hạn chờ từ lúc này.
    continued: bool = False


class VideoClient(Protocol):
    def set_progress_handler(self, handler: ProgressHandler | None) -> None: ...

    async def reset_account(self, session: Session) -> None: ...

    async def submit(self, session: Session, job: Job) -> SubmitResult: ...

    async def poll(self, session: Session, task_id: str) -> PollResult: ...

    async def download(self, session: Session, url: str, dest: Path) -> Path: ...

    async def aclose(self) -> None: ...


def _png_chunk(tag: bytes, data: bytes) -> bytes:
    payload = tag + data
    return struct.pack(">I", len(data)) + payload + struct.pack(">I", zlib.crc32(payload) & 0xFFFFFFFF)


def solid_png(size: int, rgb: tuple[int, int, int]) -> bytes:
    """PNG một màu, dựng bằng stdlib để mock có thumbnail thật mà không cần thư viện ảnh."""
    row = b"\x00" + bytes(rgb) * size
    header = struct.pack(">IIBBBBB", size, size, PNG_BIT_DEPTH, PNG_COLOR_TYPE_RGB, 0, 0, 0)
    return (
        PNG_SIGNATURE
        + _png_chunk(b"IHDR", header)
        + _png_chunk(b"IDAT", zlib.compress(row * size))
        + _png_chunk(b"IEND", b"")
    )


@dataclass(frozen=True)
class MockBehavior:
    submit_delay: float = 0.5
    poll_delay: float = 0.4
    polls_until_done: int = 3
    failure_rate: float = 0.0
    seed: int = 1234


# Lỗi mock bắn ra phải khớp từ khoá trong errors.py để chạy đúng đường phân loại thật.
MOCK_FAILURES = (
    (200, '{"code":1001,"message":"insufficient credit"}'),
    (401, '{"message":"user not logged in"}'),
    (429, '{"message":"too many requests"}'),
    (503, "service unavailable"),
)


class MockClient:
    """Giả lập submit → poll → download để test runner và UI khi chưa có endpoint."""

    def __init__(self, behavior: MockBehavior | None = None) -> None:
        self._behavior = behavior or MockBehavior()
        self._random = random.Random(self._behavior.seed)
        self._polls: dict[str, int] = {}
        self._task_kinds: dict[str, MediaKind] = {}
        self._counter = 0
        self._progress_handler: ProgressHandler | None = None

    def set_progress_handler(self, handler: ProgressHandler | None) -> None:
        self._progress_handler = handler

    def _emit_progress(
        self,
        session: Session,
        job: Job,
        stage: ProgressStage,
        *,
        request_id: str | None = None,
        conversation_id: str | None = None,
    ) -> None:
        if self._progress_handler is not None:
            self._progress_handler(
                ClientProgress(
                    job_index=job.index,
                    account=session.account,
                    stage=stage,
                    request_id=request_id,
                    conversation_id=conversation_id,
                )
            )

    async def reset_account(self, session: Session) -> None:
        del session

    async def submit(self, session: Session, job: Job) -> SubmitResult:
        self._emit_progress(session, job, ProgressStage.ENTER_PROMPT)
        await asyncio.sleep(self._behavior.submit_delay)
        if self._random.random() < self._behavior.failure_rate:
            status, body = self._random.choice(MOCK_FAILURES)
            raise ClientError("mock: submit that bai", status_code=status, body=body)

        self._counter += 1
        task_id = f"mock-task-{self._counter:04d}"
        request_id = f"mock-request-{self._counter:04d}"
        conversation_id = f"mock-conversation-{self._counter:04d}"
        self._polls[task_id] = 0
        self._task_kinds[task_id] = job.kind
        self._emit_progress(
            session, job, ProgressStage.SUBMITTED, request_id=request_id
        )
        self._emit_progress(
            session,
            job,
            ProgressStage.GENERATING,
            request_id=request_id,
            conversation_id=conversation_id,
        )
        return SubmitResult(
            task_id=task_id,
            request_id=request_id,
            conversation_id=conversation_id,
        )

    async def poll(self, session: Session, task_id: str) -> PollResult:
        await asyncio.sleep(self._behavior.poll_delay)
        count = self._polls.get(task_id, 0) + 1
        self._polls[task_id] = count

        if count < self._behavior.polls_until_done:
            return PollResult(done=False)
        if self._task_kinds.get(task_id) == MediaKind.IMAGE:
            return PollResult(
                done=True,
                image_urls=(
                    f"mock://image/{task_id}-01.png",
                    f"mock://image/{task_id}-02.png",
                ),
            )
        return PollResult(
            done=True,
            video_url=f"mock://video/{task_id}.mp4",
            thumbnail_url=f"mock://thumb/{task_id}.png",
        )

    async def download(self, session: Session, url: str, dest: Path) -> Path:
        dest.parent.mkdir(parents=True, exist_ok=True)
        if dest.suffix.lower() in {".png", ".jpg", ".jpeg", ".webp"}:
            hue = (self._random.randrange(60, 200), self._random.randrange(60, 200), self._random.randrange(120, 240))
            dest.write_bytes(solid_png(THUMBNAIL_SIZE, hue))
        else:
            dest.write_bytes(MOCK_MP4)
        return dest

    async def aclose(self) -> None:
        self._polls.clear()
        self._task_kinds.clear()
