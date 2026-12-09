"""Client Muse (muse.ai — agent AI của Meta) chạy bằng CloakBrowser ẩn.

Muse không có API công khai và không có form tạo video: nó là một AGENT dạng chat
chạy trên máy ảo riêng của từng tài khoản. Muốn có video thì nhắn yêu cầu vào chat,
agent tự tạo ảnh → tạo video rồi gửi lại trong chính đoạn chat đó. Dò thật 2026-10-19:

1. Session = cookie muse.ai (`hatch_sess`…). Mở `/thread/new` = một ĐOẠN CHAT PHỤ MỚI
   cho riêng job này, không lẫn lịch sử cũ. Không mở trang chủ rồi bấm "+": ô soạn tin
   của trang chủ hiện TRƯỚC nút "+", bấm sớm là gửi nhầm vào đoạn chat chính.
2. Agent đang làm thì ô soạn có nút dừng `[data-testid=hatch-composer-stop-button]`
   (và chấm "đang gõ" `hatch-chat-typing-indicator`) — mốc "bận" không phụ thuộc ngôn ngữ.
3. Tin nhắn: `[data-message-item][data-message-role=user|assistant][data-message-id]`.
   Xong thì có một tin assistant chứa `<video>` + nút "Tải video xuống"/"Download".
4. KHÔNG có URL tải: file đi từ máy ảo qua websocket mã hoá (hatch.metaaivm.com/v1/noise)
   rồi trang tự dựng `blob:`. Tải = bấm nút tải như người dùng → bắt sự kiện download.
   Vì vậy `PollResult.video_url` ở đây là một địa chỉ nội bộ `muse-dl://<task>/<tin nhắn>`
   mà chỉ `download()` của client này hiểu.

Agent có thể HỎI LẠI thay vì làm. Hết bận mà chưa có media thì nhắn thúc (tối đa
`max_nudges` lần, mỗi lần runner tính lại hạn chờ); vẫn không có thì báo lỗi kèm câu trả
lời cuối. Một prompt đã gửi thì KHÔNG tự gửi lại bằng account khác (tránh tạo trùng).
"""

from __future__ import annotations

import asyncio
import base64
import inspect
import logging
import re
import string
import unicodedata
from dataclasses import dataclass, field
from datetime import datetime
from pathlib import Path
from typing import TYPE_CHECKING, Any
from urllib.parse import urlparse
from uuid import uuid4

from muse.client import (
    ClientError,
    ClientProgress,
    PollResult,
    ProgressHandler,
    ProgressStage,
    SubmitResult,
    safe_error_text,
)
from muse.errors import Outcome, classify, video_region_blocked
from muse.jobs import (
    MUSE_IMAGE_MODEL,
    MUSE_VIDEO_MODEL,
    VALID_RATIOS,
    VIDEO_MODEL_DURATIONS,
    Job,
    MediaKind,
)
from muse.muse_gateway import (
    AUTH_JS,
    HISTORY_LIMIT,
    NOT_READY_ERROR,
    RAW_CLOSE_JS,
    RAW_OPEN_JS,
    RAW_SLICE_BYTES,
    RAW_SLICE_JS,
    RPC_JS,
    RUNNING_STATUS,
    STATE_JS,
    VIDEO_FRAME_JS,
    GatewayHistory,
    GatewayMedia,
    parse_history,
    session_status,
    stream_params,
)
from muse.session_store import Session, proxy_label

if TYPE_CHECKING:
    from playwright.async_api import Browser, BrowserContext, Page

logger = logging.getLogger(__name__)
# Bí danh để test thay bằng đồng hồ giả (không vá asyncio.sleep toàn cục).
_sleep = asyncio.sleep

NEW_THREAD_PATH = "/thread/new"
THREAD_URL_RE = re.compile(r"/thread/([0-9a-fA-F-]{8,})")

SEL_COMPOSER = "textarea"
SEL_SEND = 'button[aria-label="Gửi"], button[aria-label="Send"]'
SEL_FILE_INPUT = 'input[type="file"]'
# Nút tải trong từng tin nhắn (cạnh "Bày tỏ cảm xúc"/"Trả lời"); nhãn theo ngôn ngữ giao diện.
DOWNLOAD_LABEL_RE = r"(tải.*xuống|download|herunterladen|télécharger|descargar|baixar|scarica)"
LOGIN_LABELS = ("log in", "sign in", "đăng nhập", "continue with facebook", "continue with instagram")

READY_TIMEOUT_SECONDS = 60.0
SEND_CONFIRM_SECONDS = 25.0
# Vừa gửi xong agent chưa kịp bận: chưa kết luận "trả lời mà không có video".
START_GRACE_SECONDS = 45.0
# Agent hay ngừng một nhịp giữa các tin; phải YÊN liên tục chừng này mới coi là xong lượt.
IDLE_CONFIRM_SECONDS = 12.0
# Muse báo file "missing" (chưa đồng bộ trong máy ảo): chờ tối đa chừng này trước khi nhắn thúc.
PENDING_MEDIA_WAIT_SECONDS = 120.0
DEFAULT_MAX_NUDGES = 2
NUDGE_TEXT = (
    "Làm luôn theo đúng mô tả ở trên, không cần hỏi lại hay đưa phương án. "
    "Xong gửi file ngay trong chat."
)
DEFAULT_VIDEO_TEMPLATE = (
    "Tạo 1 video dài {duration} giây, tỉ lệ khung hình {ratio}. Nội dung: {prompt}. "
    "Làm luôn, không cần hỏi lại, xong gửi file video ngay trong chat."
)
DEFAULT_IMAGE_TEMPLATE = (
    "Tạo 1 ảnh tỉ lệ khung hình {ratio}. Nội dung: {prompt}. "
    "Làm luôn, không cần hỏi lại, xong gửi ảnh ngay trong chat."
)
TEMPLATE_FIELDS = frozenset({"prompt", "duration", "ratio"})

ALLOWED_REFERENCE_SUFFIXES = frozenset({".jpg", ".jpeg", ".png", ".webp"})
MAX_REFERENCE_FILES = 8
MAX_REFERENCE_BYTES = 10 * 1024 * 1024
# Gắn file vào input ẩn của ô soạn -> trong ~1 giây hiện ảnh xem trước (img blob:) + nút
# "Remove attachment" (dò thật 2026-10-19). Không thấy thanh tiến trình: file đi lên máy ảo
# lúc bấm gửi. Chờ tới khi đủ ảnh xem trước, quá hạn thì báo lỗi TRƯỚC khi gửi.
REFERENCE_PREVIEW_TIMEOUT_SECONDS = 20.0
REFERENCE_SETTLE_SECONDS = 1.5
DEFAULT_REFERENCE_HINT = (
    "Dùng {count} ảnh đính kèm làm ảnh tham chiếu: giữ đúng nhân vật, vật thể và bối cảnh trong ảnh."
)
ATTACHMENT_PREVIEWS_JS = """() => {
  const ta = document.querySelector('textarea');
  let box = ta;
  for (let i = 0; i < 6 && box && box.parentElement; i++) box = box.parentElement;
  if (!box) return 0;
  return [...box.querySelectorAll('img')].filter((img) => {
    const r = img.getBoundingClientRect();
    return (img.currentSrc || img.src || '').startsWith('blob:') && r.width > 2 && r.height > 2;
  }).length;
}"""

# "gateway": gửi/theo dõi/tải bằng RPC nội bộ của trang (muse_gateway.py), không lái giao
# diện; trang không có gateway thì tự quay về "dom". "dom": luôn lái giao diện chat như cũ.
TRANSPORTS = frozenset({"gateway", "dom"})
DEFAULT_TRANSPORT = "gateway"
# Máy ảo Muse đang ngủ thì mất 1-2 phút mới nối được gateway.
GATEWAY_READY_SECONDS = 180.0
GATEWAY_AUTH_CHECK_SECONDS = 10.0
# Đọc đoạn chat lỗi liên tiếp ngần này lần (trang đang tải lại, mạng chập) mới báo hỏng job.
GATEWAY_POLL_ERRORS = 5
# Đứt kết nối lúc gửi: chờ chừng này để nối lại và tra xem Muse đã nhận tin chưa.
GATEWAY_RECOVER_SECONDS = 60.0

DOWNLOAD_TIMEOUT_SECONDS = 180.0
MAX_DOWNLOAD_BYTES = 512 * 1024 * 1024
FAILURE_CAPTURE_TIMEOUT_SECONDS = 15.0
INTERNAL_SCHEME_DOWNLOAD = "muse-dl"
INTERNAL_SCHEME_THUMB = "muse-thumb"
MAX_REPLY_TEXT = 1500
# Ảnh đại diện / icon trong tin nhắn nhỏ; ảnh kết quả luôn lớn hơn ngưỡng này.
MIN_RESULT_IMAGE_PX = 128

READ_THREAD_JS = """(args) => {
  const dlRe = new RegExp(args.dl, 'i');
  const norm = (s) => (s || '').replace(/\\s+/g, ' ').trim();
  const items = [...document.querySelectorAll('[data-message-item="true"]')];
  const msgs = items.map((m) => {
    const dl = [...m.querySelectorAll('button[aria-label]')]
      .filter((b) => dlRe.test(b.getAttribute('aria-label') || '')).length;
    const images = [...m.querySelectorAll('img')].filter((i) => {
      const r = i.getBoundingClientRect();
      return Math.max(i.naturalWidth || 0, r.width) >= args.minImg;
    }).length;
    return {
      id: m.getAttribute('data-message-id') || '',
      role: m.getAttribute('data-message-role') || '',
      text: norm(m.innerText).slice(0, args.maxText),
      videos: m.querySelectorAll('video').length,
      images,
      dl,
    };
  });
  const ta = document.querySelector('textarea');
  return {
    url: location.href,
    busy: !!document.querySelector('[data-testid="hatch-composer-stop-button"]')
      || !!document.querySelector('[data-testid="hatch-chat-typing-indicator"]'),
    composer: !!(ta && ta.getBoundingClientRect().width > 2),
    msgs,
  };
}"""

LOGIN_PROBE_JS = """(labels) => {
  const texts = [...document.querySelectorAll('a, button, [role="button"]')]
    .map((el) => (el.innerText || el.getAttribute('aria-label') || '').trim().toLowerCase())
    .filter(Boolean);
  return texts.some((t) => labels.some((l) => t === l || t.startsWith(l)));
}"""


MESSAGE_BUTTON_LABELS_JS = """(id) => {
  const message = [...document.querySelectorAll('[data-message-id]')]
    .find((m) => m.getAttribute('data-message-id') === id);
  return message
    ? [...message.querySelectorAll('button[aria-label]')].map((b) => b.getAttribute('aria-label') || '')
    : [];
}"""


def _css_string(value: str) -> str:
    """Giá trị đặt trong "..." của selector CSS."""
    return value.replace("\\", "\\\\").replace('"', '\\"')


def download_buttons(labels: list[str]) -> list[tuple[str, int]]:
    """(nhãn, thứ tự trong các nút CÙNG nhãn) của từng nút tải, theo thứ tự trong tin nhắn."""
    seen: dict[str, int] = {}
    found: list[tuple[str, int]] = []
    for label in labels:
        label = str(label or "")
        occurrence = seen.get(label, 0)
        seen[label] = occurrence + 1
        if re.search(DOWNLOAD_LABEL_RE, label, re.IGNORECASE):
            found.append((label, occurrence))
    return found


@dataclass(frozen=True)
class MuseMessage:
    id: str
    role: str
    text: str = ""
    videos: int = 0
    images: int = 0
    dl: int = 0


@dataclass(frozen=True)
class ThreadState:
    url: str = ""
    busy: bool = False
    composer: bool = False
    messages: tuple[MuseMessage, ...] = ()

    @classmethod
    def from_raw(cls, raw: object) -> ThreadState:
        if not isinstance(raw, dict):
            return cls()
        messages = []
        for item in raw.get("msgs") or ():
            if not isinstance(item, dict):
                continue
            messages.append(
                MuseMessage(
                    id=str(item.get("id") or ""),
                    role=str(item.get("role") or ""),
                    text=str(item.get("text") or ""),
                    videos=int(item.get("videos") or 0),
                    images=int(item.get("images") or 0),
                    dl=int(item.get("dl") or 0),
                )
            )
        return cls(
            url=str(raw.get("url") or ""),
            busy=bool(raw.get("busy")),
            composer=bool(raw.get("composer")),
            messages=tuple(messages),
        )

    def replies_after(self, message_id: str) -> tuple[MuseMessage, ...]:
        """Tin assistant sau tin của mình. Không còn id đó (trang đổi id tạm sang id thật)
        thì lấy sau tin user ĐẦU TIÊN: đoạn chat phụ mới chỉ có tin của mình."""
        index = next((i for i, m in enumerate(self.messages) if m.id == message_id), -1)
        if index < 0:
            index = next((i for i, m in enumerate(self.messages) if m.role == "user"), -1)
        if index < 0:
            return ()
        return tuple(m for m in self.messages[index + 1:] if m.role != "user")


def thread_id_of(url: str) -> str | None:
    match = THREAD_URL_RE.search(url or "")
    return match.group(1) if match else None


def composer_prompt(
    job: Job,
    *,
    video_template: str = DEFAULT_VIDEO_TEMPLATE,
    image_template: str = DEFAULT_IMAGE_TEMPLATE,
    reference_hint: str = DEFAULT_REFERENCE_HINT,
) -> str:
    """Câu nhắn gửi Muse cho job: thời lượng + tỉ lệ viết thành chữ (agent đọc chữ).

    Có ảnh tham chiếu thì mở đầu bằng `reference_hint` để agent biết phải dùng ảnh đính kèm.
    Gộp thành MỘT dòng: Enter trong ô soạn của Muse là gửi luôn.
    """
    template = image_template if job.kind == MediaKind.IMAGE else video_template
    body = " ".join(job.prompt.split()).rstrip(" .,")
    text = template.format(prompt=body, duration=job.duration, ratio=job.ratio)
    if job.references and reference_hint:
        text = f"{reference_hint.format(count=len(job.references))} {text}"
    return " ".join(text.split())


def validate_reference_hint(hint: str) -> None:
    """Câu báo ảnh tham chiếu chỉ được dùng {count}; để trống = không thêm câu nào."""
    names = {name for _, name, _, _ in string.Formatter().parse(hint) if name}
    unknown = names - {"count"}
    if unknown:
        raise ValueError(f"câu báo ảnh tham chiếu có trường lạ: {', '.join(sorted(unknown))}")


def validate_template(template: str) -> None:
    """Mẫu câu nhắn chỉ được dùng {prompt} {duration} {ratio}; thiếu {prompt} thì vô nghĩa."""
    names = {name for _, name, _, _ in string.Formatter().parse(template) if name}
    unknown = names - TEMPLATE_FIELDS
    if unknown:
        raise ValueError(f"mẫu câu nhắn có trường lạ: {', '.join(sorted(unknown))}")
    if "prompt" not in names:
        raise ValueError("mẫu câu nhắn phải có {prompt}")


def validate_browser_job(job: Job) -> None:
    if job.kind == MediaKind.IMAGE:
        if job.model != MUSE_IMAGE_MODEL:
            raise ClientError(f"model ảnh không hợp lệ: {job.model}", status_code=400)
    else:
        if job.model != MUSE_VIDEO_MODEL:
            raise ClientError(f"model video không hợp lệ: {job.model}", status_code=400)
        allowed = VIDEO_MODEL_DURATIONS[MUSE_VIDEO_MODEL]
        if job.duration not in allowed:
            raise ClientError(
                f"thời lượng video phải là một trong {sorted(allowed)} giây", status_code=400
            )
    if job.ratio not in VALID_RATIOS:
        raise ClientError(f"tỷ lệ không hợp lệ: {job.ratio}", status_code=400)
    if len(job.references) > MAX_REFERENCE_FILES:
        raise ClientError(
            f"tối đa {MAX_REFERENCE_FILES} ảnh tham chiếu mỗi job", status_code=400
        )
    for reference in job.references:
        path = Path(reference)
        if path.suffix.lower() not in ALLOWED_REFERENCE_SUFFIXES:
            raise ClientError(f"ảnh tham chiếu phải là JPG/PNG/WebP: {path.name}", status_code=400)
        try:
            size = path.stat().st_size
        except OSError as exc:
            raise ClientError(f"không đọc được ảnh tham chiếu {path.name}", status_code=400) from exc
        if size > MAX_REFERENCE_BYTES:
            raise ClientError(f"ảnh tham chiếu quá 10MB: {path.name}", status_code=400)


def build_storage_state(session: Session, base_url: str) -> dict[str, object]:
    """Storage state trong bộ nhớ cho context Cloak; không bao giờ ghi ra đĩa."""
    origin = base_url.rstrip("/")
    base_host = (urlparse(origin).hostname or "muse.ai").lower()
    secure = origin.startswith("https://")
    cookies: list[dict[str, object]] = []
    for record in session.cookie_records:
        name, value = record.get("name"), record.get("value")
        if not isinstance(name, str) or not isinstance(value, str):
            continue
        domain = str(record.get("domain") or base_host).lower()
        bare = domain.lstrip(".")
        if not (bare == base_host or bare.endswith(f".{base_host}") or base_host.endswith(f".{bare}")):
            continue
        same_site = {
            "strict": "Strict", "lax": "Lax", "none": "None", "no_restriction": "None",
        }.get(str(record.get("sameSite") or "Lax").lower(), "Lax")
        raw_expiry = record.get("expires", record.get("expirationDate", -1))
        try:
            expires = float(raw_expiry) if raw_expiry is not None else -1
        except (TypeError, ValueError):
            expires = -1
        cookie: dict[str, object] = {
            "name": name,
            "value": value,
            "domain": domain,
            "path": str(record.get("path") or "/"),
            "expires": expires if expires > 0 else -1,
            "httpOnly": bool(record.get("httpOnly", False)),
            "secure": bool(record.get("secure", secure)),
            "sameSite": same_site,
        }
        # Cookie "__Host-" phải host-only (không domain chấm đầu), path "/" và secure.
        if name.startswith("__Host-"):
            cookie.update(domain=bare, path="/", secure=True)
        cookies.append(cookie)
    if not cookies:
        cookies = [
            {
                "name": name, "value": value, "domain": base_host, "path": "/",
                "expires": -1, "httpOnly": False, "secure": secure, "sameSite": "Lax",
            }
            for name, value in session.cookies.items()
        ]
    local_storage = [{"name": k, "value": v} for k, v in session.local_storage.items()]
    return {"cookies": cookies, "origins": [{"origin": origin, "localStorage": local_storage}]}


def internal_url(scheme: str, task_id: str, message_id: str, index: int = 0) -> str:
    return f"{scheme}://{task_id}/{message_id}/{index}"


def parse_internal_url(url: str) -> tuple[str, str, str, int] | None:
    match = re.fullmatch(r"(muse-dl|muse-thumb)://([^/]+)/([^/]+)/(\d+)", url or "")
    if not match:
        return None
    return match.group(1), match.group(2), match.group(3), int(match.group(4))


def looks_like_mp4(path: Path) -> bool:
    try:
        with path.open("rb") as handle:
            head = handle.read(12)
    except OSError:
        return False
    return len(head) >= 8 and head[4:8] == b"ftyp"


async def _launch_cloak_browser(**launch_options: Any) -> Browser:
    """Import CloakBrowser lazily so demo mode does not start browser dependencies."""
    try:
        from cloakbrowser import launch_async
    except ImportError as exc:
        raise ClientError("thiếu CloakBrowser; cài dependency 'cloakbrowser' để chạy client thật") from exc
    return await launch_async(**launch_options)


def _short_url(url: str) -> str:
    return (url or "").split("?", 1)[0][:200]


def _browser_alive(browser: Any) -> bool:
    is_connected = getattr(browser, "is_connected", None)
    if is_connected is None or inspect.iscoroutinefunction(is_connected):
        return True
    try:
        return is_connected() is not False
    except Exception:  # noqa: BLE001
        return True


async def _close_quietly(closables: Any) -> None:
    items = list(closables)
    if not items:
        return

    async def close(item: Any) -> None:
        try:
            await item.close()
        except Exception:  # noqa: BLE001 - the browser may already be gone
            pass

    await asyncio.shield(asyncio.gather(*(close(item) for item in items)))


def _is_context_destroyed_error(exc: BaseException) -> bool:
    message = str(exc).lower()
    return "execution context was destroyed" in message or "most likely because of a navigation" in message


async def _evaluate_settled(page: Any, script: str, arg: Any = None, *, attempts: int = 4) -> Any:
    """page.evaluate chỉ-đọc, thử lại khi trang vừa điều hướng/reload làm hủy execution context."""
    for attempt in range(attempts):
        try:
            return await (page.evaluate(script) if arg is None else page.evaluate(script, arg))
        except Exception as exc:  # noqa: BLE001
            if not _is_context_destroyed_error(exc) or attempt == attempts - 1:
                raise
            try:
                await page.wait_for_load_state("domcontentloaded", timeout=15_000)
            except Exception:  # noqa: BLE001
                pass
            await _sleep(1.0)


def _is_browser_disconnect_error(exc: BaseException) -> bool:
    message = str(exc).lower()
    return any(
        pattern in message
        for pattern in (
            "target page, context or browser has been closed",
            "browser has been closed",
            "browser closed",
            "connection closed",
            "connection is closed",
        )
    )


@dataclass
class _AccountRuntime:
    context: BrowserContext
    page: Page
    browser_key: str | None = None
    # Tab đang có job giữ (mỗi job một tab riêng để chạy song song trên cùng account).
    claimed: list[Any] = field(default_factory=list)


@dataclass
class _MuseTask:
    account: str
    kind: MediaKind
    thread_url: str
    message_id: str
    job_index: int | None = None
    sent_at: float = 0.0
    idle_since: float | None = None
    nudges: int = 0
    recoveries: int = 0
    last_reply: str = ""
    # Mọi tin assistant của job: câu "không khả dụng ở khu vực" hay nằm ở tin trước,
    # tin cuối chỉ là mô tả ảnh tĩnh agent tự làm thay.
    replies: tuple[str, ...] = ()
    seen_reply: bool = False
    page: Any = None
    extra: dict[str, Any] = field(default_factory=dict)
    # Job gửi qua gateway RPC: theo dõi bằng session_id, không giữ tab riêng.
    gateway: bool = False
    session_id: str = ""
    media: tuple[GatewayMedia, ...] = ()
    finished: bool = False
    poll_errors: int = 0
    # Đã đọc lại đoạn chat thêm một lượt trước khi nhắn thúc (Muse báo xong nhưng chưa thấy file).
    rechecked: bool = False
    pending_since: float | None = None


REFUSAL_OUTCOMES = frozenset(
    {Outcome.QUOTA_EXCEEDED, Outcome.AUTH_EXPIRED, Outcome.BLOCKED, Outcome.RATE_LIMITED}
)


def _raise_if_refused(task: _MuseTask) -> None:
    """Agent trả lời bằng câu từ chối thì báo ngay (không nhắn thúc, không trừ credit).

    Job video: câu "không khả dụng ở quốc gia/khu vực" ở BẤT KỲ tin nào -> runner khoá
    video cho account và chuyển job sang account khác.
    """
    if task.kind == MediaKind.VIDEO:
        region = next((text for text in task.replies if video_region_blocked(text)), None)
        if region is not None:
            raise ClientError(
                f"Muse từ chối: {region[:300]}", status_code=200, body=region,
                request_accepted=True, credits_consumed=False,
            )
    reply = task.last_reply
    if reply and classify(200, reply) in REFUSAL_OUTCOMES:
        raise ClientError(
            f"Muse từ chối: {reply[:300]}", status_code=200, body=reply,
            request_accepted=True, credits_consumed=False,
        )


class GatewayUnavailable(RuntimeError):
    """Trang đã đăng nhập nhưng không có gateway runtime (Muse đổi nội bộ): gửi qua giao diện."""


class CloakMuseClient:
    """Lái Muse bằng CloakBrowser ẩn; mỗi account một context riêng, mỗi proxy một trình duyệt."""

    def __init__(
        self,
        *,
        base_url: str,
        timeout: float = 30.0,
        proxy: str | None = None,
        headless: bool = True,
        humanize: bool = True,
        geoip: bool = False,
        verify_tls: bool = True,
        user_agent: str | None = None,
        failure_capture_dir: Path | None = None,
        video_template: str = DEFAULT_VIDEO_TEMPLATE,
        image_template: str = DEFAULT_IMAGE_TEMPLATE,
        max_nudges: int = DEFAULT_MAX_NUDGES,
        reference_hint: str = DEFAULT_REFERENCE_HINT,
        transport: str = DEFAULT_TRANSPORT,
        clock: Any = None,
    ) -> None:
        if transport not in TRANSPORTS:
            raise ValueError(f"transport phải là một trong {sorted(TRANSPORTS)}")
        self._transport = transport
        self._base_url = base_url.rstrip("/")
        self._timeout_ms = max(1, int(timeout * 1000))
        self._proxy = proxy
        self._headless = headless
        self._humanize = humanize
        self._geoip = geoip
        self._verify_tls = verify_tls
        self._user_agent = user_agent
        self._failure_capture_dir = failure_capture_dir
        self._video_template = video_template
        self._image_template = image_template
        self._max_nudges = max(0, int(max_nudges))
        self._reference_hint = reference_hint
        self._clock = clock or (lambda: asyncio.get_running_loop().time())
        self._browsers: dict[str | None, Browser] = {}
        self._browser_lock = asyncio.Lock()
        self._lifecycle_lock = asyncio.Lock()
        self._accounts: dict[str, _AccountRuntime] = {}
        self._tasks: dict[str, _MuseTask] = {}
        self._progress_handler: ProgressHandler | None = None
        # Mỗi account một khoá: nhiều job cùng account không cùng lúc mở/chờ trang gateway.
        self._gateway_locks: dict[str, asyncio.Lock] = {}

    # ----- tiến độ / log -----

    def set_progress_handler(self, handler: ProgressHandler | None) -> None:
        self._progress_handler = handler

    def _emit(
        self, session: Session, job: Job, stage: ProgressStage, *,
        request_id: str | None = None, conversation_id: str | None = None,
    ) -> None:
        if self._progress_handler is not None:
            self._progress_handler(
                ClientProgress(
                    job_index=job.index, account=session.account, stage=stage,
                    request_id=request_id, conversation_id=conversation_id,
                )
            )

    def _step(self, account: str, message: str) -> None:
        logger.info("[%s] %s", account, safe_error_text(message))

    # ----- trình duyệt / context -----

    def _launch_proxy(self, session: Session) -> str | None:
        # Cookie gắn với IP tạo ra nó: account đi đúng proxy của mình, ưu tiên hơn proxy chung.
        return session.proxy or self._proxy

    async def _ensure_browser(self, proxy: str | None) -> Browser:
        browser = self._browsers.get(proxy)
        if browser is not None and _browser_alive(browser):
            return browser
        async with self._browser_lock:
            browser = self._browsers.get(proxy)
            if browser is not None and not _browser_alive(browser):
                logger.info("trình duyệt của proxy %s đã tắt; mở lại", proxy_label(proxy))
                self._browsers.pop(proxy, None)
                for name, runtime in tuple(self._accounts.items()):
                    if runtime.browser_key == proxy:
                        self._accounts.pop(name, None)
                browser = None
            if browser is not None:
                return browser
            # Bật geoip: CloakBrowser tự lấy IP thoát của proxy rồi gắn --fingerprint-timezone,
            # --lang, --fingerprint-locale và --fingerprint-webrtc-ip khớp quốc gia của proxy.
            # Nếu tra cứu GeoIP lỗi (api.ipify.org chậm/nghẽn), tự lùi về mở trình duyệt với
            # America/New_York + en-US thay vì làm hỏng lượt chạy.
            options: dict[str, object] = {
                "headless": self._headless, "humanize": self._humanize, "geoip": self._geoip,
            }
            if proxy:
                options["proxy"] = proxy
            logger.info("khởi động CloakBrowser (headless=%s, proxy=%s)", self._headless, proxy_label(proxy))
            try:
                browser = await _launch_cloak_browser(**options)
            except ClientError:
                raise
            except Exception as exc:  # noqa: BLE001
                if self._geoip and "geoip" in str(exc).lower():
                    logger.warning(
                        "tra cứu GeoIP cho proxy %s lỗi (%s); mở trình duyệt với America/New_York (en-US)",
                        proxy_label(proxy), safe_error_text(str(exc)),
                    )
                    try:
                        fallback = {**options, "geoip": False, "timezone": "America/New_York", "locale": "en-US"}
                        browser = await _launch_cloak_browser(**fallback)
                    except Exception as retry_exc:  # noqa: BLE001
                        raise ClientError(
                            "không khởi động được CloakBrowser cho Muse: " + safe_error_text(str(retry_exc))
                        ) from retry_exc
                else:
                    raise ClientError("không khởi động được CloakBrowser cho Muse: " + safe_error_text(str(exc))) from exc
            self._browsers[proxy] = browser
            return browser

    async def _runtime(self, session: Session) -> _AccountRuntime:
        async with self._lifecycle_lock:
            existing = self._accounts.get(session.account)
            if existing is not None and not _page_closed(existing.page):
                return existing
            if existing is not None and _live_pages(existing.context):
                # Tab gốc đóng nhưng tab của job khác còn chạy: chỉ mở lại tab gốc, giữ context.
                try:
                    existing.page = await existing.context.new_page()
                    existing.page.set_default_timeout(self._timeout_ms)
                    return existing
                except Exception:  # noqa: BLE001 - context hỏng thì dựng lại bên dưới
                    pass
            if existing is not None:
                self._accounts.pop(session.account, None)
                await _close_quietly([existing.context])
            proxy = self._launch_proxy(session)
            browser = await self._ensure_browser(proxy)
            self._step(session.account, f"mở context + tab mới với cookie của tài khoản (proxy: {proxy_label(proxy)})")
            try:
                options: dict[str, object] = {
                    "storage_state": build_storage_state(session, self._base_url),
                    # Muse không có URL tải: phải nhận file qua sự kiện download của trình duyệt.
                    "accept_downloads": True,
                    "ignore_https_errors": not self._verify_tls,
                }
                if self._headless:
                    options["viewport"] = {"width": 1440, "height": 1000}
                if self._user_agent:
                    options["user_agent"] = self._user_agent
                context = await browser.new_context(**options)
                page = await context.new_page()
                page.set_default_timeout(self._timeout_ms)
            except Exception as exc:  # noqa: BLE001
                if _is_browser_disconnect_error(exc):
                    await self._drop_browser_locked(proxy)
                raise ClientError(f"không mở được session {session.account}: " + safe_error_text(str(exc))) from exc
            runtime = _AccountRuntime(context=context, page=page, browser_key=proxy)
            self._accounts[session.account] = runtime
            return runtime

    async def _claim_page(self, session: Session) -> Page:
        """Tab riêng cho một job: tab gốc nếu đang rảnh, không thì mở thêm tab trong context account."""
        while True:
            runtime = await self._runtime(session)
            async with self._lifecycle_lock:
                if self._accounts.get(session.account) is not runtime or _page_closed(runtime.page):
                    # Job khác vừa đóng cửa sổ account giữa chừng: mở lại rồi mới nhận tab.
                    continue
                runtime.claimed = [p for p in runtime.claimed if not _page_closed(p)]
                if runtime.page not in runtime.claimed:
                    page = runtime.page
                else:
                    self._step(session.account, f"mở thêm tab (đang có {len(runtime.claimed)} job chạy trên account)")
                    try:
                        page = await runtime.context.new_page()
                        page.set_default_timeout(self._timeout_ms)
                    except Exception as exc:  # noqa: BLE001
                        raise ClientError(f"không mở được tab mới cho {session.account}: "
                                          + safe_error_text(str(exc)), status_code=503) from exc
                runtime.claimed.append(page)
                return page

    async def _unclaim_page(self, session: Session, page: Any) -> None:
        """Job không giữ tab nữa (gửi hỏng trước khi Muse nhận): trả tab, tab phụ thì đóng."""
        runtime = self._accounts.get(session.account)
        if runtime is None:
            return
        async with self._lifecycle_lock:
            if page in runtime.claimed:
                runtime.claimed.remove(page)
        if page is not runtime.page:
            await _close_quietly([page])

    async def _drop_browser_locked(self, proxy: str | None) -> None:
        async with self._browser_lock:
            browser = self._browsers.pop(proxy, None)
            names = [n for n, r in self._accounts.items() if r.browser_key == proxy]
            runtimes = [self._accounts.pop(n) for n in names]
            await _close_quietly([*(r.context for r in runtimes), *([browser] if browser else [])])

    async def _close_idle_browser_locked(self, proxy: str | None) -> None:
        """Tắt trình duyệt của proxy khi không còn account nào mở context trên nó."""
        if any(r.browser_key == proxy for r in self._accounts.values()):
            return
        async with self._browser_lock:
            browser = self._browsers.pop(proxy, None)
        if browser is not None:
            await _close_quietly([browser])

    async def reset_account(self, session: Session) -> None:
        await self._close_account(session, "đóng context của tài khoản để làm mới")

    async def close_account(self, session: Session) -> None:
        if session.account in self._accounts:
            await self._close_account(session, "job xong; đóng cửa sổ của tài khoản")

    async def end_job(self, session: Session, job_index: int | None = None, task_id: str | None = None) -> None:
        """Một lượt chạy xong (kể cả lỗi): trả tab của job đó. Account không còn job nào
        khác thì đóng cửa sổ; còn thì để nguyên, các job kia đang chạy trong cùng cửa sổ."""
        del job_index
        task = self._tasks.pop(task_id, None) if task_id else None
        if task is not None and task.account == session.account and task.gateway and not task.finished:
            await self._cancel_gateway(session, task)
        if task is not None and task.account == session.account and task.page is not None:
            await self._unclaim_page(session, task.page)
        async with self._lifecycle_lock:
            runtime = self._accounts.get(session.account)
            if runtime is None:
                return
            runtime.claimed = [p for p in runtime.claimed if not _page_closed(p)]
            # Tab của job khác có thể vừa sập và đang chờ mở lại: vẫn tính là còn job.
            others = len(runtime.claimed) + sum(
                1 for t in self._tasks.values() if t.account == session.account and t.page not in runtime.claimed
            )
            if others:
                self._step(session.account, f"job xong; còn {others} job khác trên account nên giữ cửa sổ")
                return
            await self._close_account_locked(session, "job xong; đóng cửa sổ của tài khoản")

    async def _close_account(self, session: Session, reason: str) -> None:
        async with self._lifecycle_lock:
            await self._close_account_locked(session, reason)

    async def _close_account_locked(self, session: Session, reason: str) -> None:
        self._step(session.account, reason)
        runtime = self._accounts.pop(session.account, None)
        self._tasks = {k: t for k, t in self._tasks.items() if t.account != session.account}
        if runtime is not None:
            await _close_quietly([runtime.context])
            await self._close_idle_browser_locked(runtime.browser_key)

    async def aclose(self) -> None:
        async with self._lifecycle_lock:
            runtimes = tuple(self._accounts.values())
            browsers = tuple(self._browsers.values())
            self._accounts.clear()
            self._tasks.clear()
            self._browsers.clear()
            await _close_quietly((*(r.context for r in runtimes), *browsers))

    # ----- đọc trang -----

    async def _read_thread(self, page: Page) -> ThreadState:
        try:
            raw = await page.evaluate(
                READ_THREAD_JS,
                {"dl": DOWNLOAD_LABEL_RE, "minImg": MIN_RESULT_IMAGE_PX, "maxText": MAX_REPLY_TEXT},
            )
        except Exception as exc:  # noqa: BLE001
            if _is_browser_disconnect_error(exc):
                raise
            return ThreadState()
        return ThreadState.from_raw(raw)

    async def _looks_logged_out(self, page: Page) -> bool:
        host = (urlparse(page.url).hostname or "").lower()
        base_host = (urlparse(self._base_url).hostname or "").lower()
        if host and host != base_host:
            return True  # bị đẩy sang auth.muse.ai / meta.com để đăng nhập
        try:
            return bool(await page.evaluate(LOGIN_PROBE_JS, list(LOGIN_LABELS)))
        except Exception:  # noqa: BLE001
            return False

    async def _open_new_thread(self, session: Session, page: Page) -> ThreadState:
        """Mở đoạn chat phụ mới; ném 401 nếu cookie đã đăng xuất."""
        url = f"{self._base_url}{NEW_THREAD_PATH}"
        self._step(session.account, f"mở {_short_url(url)}")
        await page.goto(url, wait_until="domcontentloaded", timeout=max(self._timeout_ms, 60_000))
        loop_end = self._clock() + READY_TIMEOUT_SECONDS
        state = ThreadState()
        while self._clock() < loop_end:
            state = await self._read_thread(page)
            if state.composer:
                break
            if await self._looks_logged_out(page):
                raise ClientError("session expired", status_code=401, body="session expired")
            await _sleep(1.5)
        if not state.composer:
            if await self._looks_logged_out(page):
                raise ClientError("session expired", status_code=401, body="session expired")
            raise ClientError(
                f"không thấy ô soạn tin của Muse ({_short_url(page.url)})", status_code=503
            )
        if NEW_THREAD_PATH not in state.url:
            # Không gửi vào đoạn chat đang mở (thường là chat chính, dài cả lịch sử cũ).
            raise ClientError(
                f"Muse không giữ được đoạn chat mới (đang ở {_short_url(state.url)})", status_code=503
            )
        return state

    async def check_session(self, session: Session) -> str:
        """Mở chat mới của account mà KHÔNG gửi gì — kiểm tra cookie còn sống."""
        try:
            page = (await self._runtime(session)).page
            await self._open_new_thread(session, page)
            return page.url
        except ClientError as exc:
            if exc.status_code == 401:
                raise
            raise ClientError(f"không xác minh được session {session.account}: {exc}", status_code=503) from exc
        except Exception as exc:  # noqa: BLE001
            if _is_browser_disconnect_error(exc):
                async with self._lifecycle_lock:
                    await self._drop_browser_locked(self._launch_proxy(session))
            raise ClientError(f"không xác minh được session {session.account}: {exc}", status_code=503) from exc

    async def fetch_login_identity(self, session: Session) -> str | None:
        """Muse không lộ email/SĐT trong trang; chỉ xác minh cookie còn đăng nhập."""
        await self.check_session(session)
        return None

    # ----- gửi -----

    async def _attach_references(self, session: Session, page: Page, job: Job) -> None:
        if not job.references:
            return
        files = [str(Path(p).resolve()) for p in job.references]
        self._step(session.account, f"đính kèm {len(files)} ảnh tham chiếu")
        try:
            upload = page.locator(SEL_FILE_INPUT).first
            await upload.wait_for(state="attached", timeout=self._timeout_ms)
            await upload.set_input_files(files)
        except Exception as exc:  # noqa: BLE001
            if _is_browser_disconnect_error(exc):
                raise
            raise ClientError(f"không đính kèm được ảnh tham chiếu lên Muse: {exc}", status_code=503) from exc
        end = self._clock() + REFERENCE_PREVIEW_TIMEOUT_SECONDS
        shown = 0
        while self._clock() < end:
            try:
                shown = int(await page.evaluate(ATTACHMENT_PREVIEWS_JS) or 0)
            except Exception:  # noqa: BLE001 - đọc hụt một nhịp thì đọc lại
                shown = 0
            if shown >= len(files):
                break
            await _sleep(0.5)
        if shown < len(files):
            raise ClientError(
                f"Muse mới hiện {shown}/{len(files)} ảnh tham chiếu trong ô soạn — không gửi",
                status_code=503,
            )
        self._step(session.account, f"ô soạn đã hiện {shown} ảnh tham chiếu")
        await _sleep(REFERENCE_SETTLE_SECONDS)

    async def _send_text(self, page: Page, text: str) -> None:
        line = " ".join(text.split())
        composer = page.locator(SEL_COMPOSER).first
        await composer.click()
        await _sleep(0.6)
        # Dán cả câu một lần như người dùng dán prompt. Gõ từng phím kiểu "giống người" của
        # CloakBrowser mất ~0,17 giây/ký tự: prompt 8.700 ký tự gõ ~25 phút (job 13, 2026-10-20).
        await page.keyboard.insert_text(line)
        await _sleep(1.0)
        if " ".join((await composer.input_value()).split()) != line:
            # Ô soạn không nhận nội dung dán: xoá rồi gõ như cũ, chậm nhưng vẫn gửi được.
            logger.info("ô soạn không nhận nội dung dán; gõ từng ký tự")
            await page.keyboard.press("Control+A")
            await page.keyboard.press("Backspace")
            await page.keyboard.type(line)
            await _sleep(1.0)
        send = page.locator(SEL_SEND)
        if await send.count():
            await send.first.click()
        else:
            await page.keyboard.press("Enter")

    # ----- gateway RPC (muse_gateway.py) -----

    async def _gateway_page(self, session: Session) -> Page:
        """Tab gốc của account, đã nối gateway tới máy ảo Muse (mở trang/chờ máy ảo thức nếu cần).

        Ném ClientError 401 khi cookie không còn đăng nhập, GatewayUnavailable khi trang đăng
        nhập được mà không có gateway runtime.
        """
        lock = self._gateway_locks.setdefault(session.account, asyncio.Lock())
        async with lock:
            page = (await self._runtime(session)).page
            if urlparse(page.url).netloc != urlparse(self._base_url).netloc:
                self._step(session.account, f"mở {self._base_url}{NEW_THREAD_PATH} (gateway)")
                await page.goto(
                    f"{self._base_url}{NEW_THREAD_PATH}", wait_until="domcontentloaded",
                    timeout=max(self._timeout_ms, 60_000),
                )
            end = self._clock() + GATEWAY_READY_SECONDS
            next_auth = self._clock()
            state: dict[str, Any] = {}
            while True:
                state = await _evaluate_settled(page, STATE_JS) or {}
                if state.get("gateway") and state.get("connected"):
                    return page
                now = self._clock()
                if now >= next_auth:
                    next_auth = now + GATEWAY_AUTH_CHECK_SECONDS
                    auth = await _evaluate_settled(page, AUTH_JS) or {}
                    if auth.get("http") in (401, 403):
                        raise ClientError("session expired", status_code=401, body="session expired")
                if now >= end:
                    break
                await _sleep(2.0)
            if not state.get("gateway"):
                raise GatewayUnavailable(f"trang không có gateway runtime ({_short_url(state.get('url', ''))})")
            raise ClientError(
                f"máy ảo Muse chưa nối được sau {GATEWAY_READY_SECONDS:.0f} giây "
                f"(trạng thái {state.get('state')})", status_code=503,
            )

    async def _gateway_rpc(self, page: Page, method: str, params: dict[str, Any]) -> Any:
        return await page.evaluate(RPC_JS, [method, params])

    async def _gateway_session_exists(self, session: Session, session_id: str) -> bool:
        """Chờ gateway nối lại rồi xem đoạn chat `session_id` đã có trên Muse chưa."""
        end = self._clock() + GATEWAY_RECOVER_SECONDS
        while True:
            try:
                page = await self._gateway_page(session)
                listed = await self._gateway_rpc(page, "sessions.list", {})
                if session_status(listed, session_id) is not None:
                    return True
                history = await self._gateway_rpc(
                    page, "chat.history", {"session_id": session_id, "limit": HISTORY_LIMIT}
                )
                if parse_history(history).events:
                    return True
            except Exception as exc:  # noqa: BLE001 - còn đang nối lại: thử tiếp tới hết hạn
                logger.info("chưa tra được đoạn chat sau khi đứt kết nối: %s", safe_error_text(str(exc))[:200])
            if self._clock() >= end:
                return False
            await _sleep(3.0)

    async def _submit_gateway(self, session: Session, job: Job, message: str) -> SubmitResult:
        page = await self._gateway_page(session)
        self._emit(session, job, ProgressStage.ENTER_PROMPT)
        timezone = str((await _evaluate_settled(page, STATE_JS) or {}).get("timezone") or "UTC")
        new_session = str(uuid4())
        params = stream_params(
            message, job.references, new_session, timezone,
            mentions=[mention for mention, _url in job.reference_previews],
        )
        self._step(
            session.account,
            f"gửi qua gateway ({len(message)} ký tự, {len(job.references)} ảnh tham chiếu)",
        )
        try:
            reply = await self._gateway_rpc(page, "chat.stream", params)
        except Exception as exc:  # noqa: BLE001
            # Lỗi ném ra trước sendRequest = tin chưa đi; còn lại Muse có thể đã nhận.
            sent = NOT_READY_ERROR not in str(exc)
            # Đứt kết nối lúc chờ xác nhận: tin có thể đã tới. Mã đoạn chat do mình đặt nên
            # nối lại rồi tra được, không phải gửi lại (không tốn lượt hai lần).
            if not (sent and await self._gateway_session_exists(session, new_session)):
                raise ClientError(
                    f"gửi qua gateway Muse lỗi: {safe_error_text(str(exc))}",
                    status_code=503, request_accepted=sent,
                ) from exc
            self._step(session.account, "đứt kết nối lúc gửi nhưng Muse đã nhận tin -> theo dõi tiếp")
            reply = {"session_id": new_session}
        reply = reply if isinstance(reply, dict) else {}
        if not (reply.get("session_id") or reply.get("message_id")):
            raise ClientError(
                f"Muse không xác nhận tin gửi qua gateway: {safe_error_text(str(reply))[:200]}",
                status_code=503, request_accepted=True,
            )
        session_id = str(reply.get("session_id") or new_session)
        message_id = str(reply.get("message_id") or reply.get("reply_to_message_id") or session_id)
        thread_url = f"{self._base_url}/thread/{session_id}"
        self._emit(session, job, ProgressStage.SUBMITTED, request_id=message_id)
        self._emit(
            session, job, ProgressStage.GENERATING, request_id=message_id, conversation_id=session_id
        )
        task_id = uuid4().hex
        self._tasks[task_id] = _MuseTask(
            account=session.account, kind=job.kind, thread_url=thread_url, message_id=message_id,
            job_index=job.index, sent_at=self._clock(), gateway=True, session_id=session_id,
        )
        self._step(session.account, f"đã gửi — đoạn chat {thread_url}")
        return SubmitResult(task_id=task_id, request_id=message_id, conversation_id=session_id)

    async def _poll_gateway(self, session: Session, task_id: str, task: _MuseTask) -> PollResult:
        try:
            page = await self._gateway_page(session)
            listed = await self._gateway_rpc(page, "sessions.list", {})
            history = parse_history(
                await self._gateway_rpc(
                    page, "chat.history", {"session_id": task.session_id, "limit": HISTORY_LIMIT}
                ),
                max_text=MAX_REPLY_TEXT,
            )
        except ClientError as exc:
            exc.request_accepted = True
            raise
        except Exception as exc:  # noqa: BLE001 - trang đang tải lại / mạng chập: thử lượt sau
            task.poll_errors += 1
            if task.poll_errors >= GATEWAY_POLL_ERRORS:
                raise ClientError(
                    f"đọc đoạn chat Muse lỗi {task.poll_errors} lần liền: {safe_error_text(str(exc))}",
                    status_code=503, request_accepted=True,
                ) from exc
            return PollResult(done=False)
        task.poll_errors = 0

        now = self._clock()
        status = session_status(listed, task.session_id)
        if history.texts:
            task.seen_reply = True
            task.last_reply = history.last_text
            task.replies = history.texts
        # Vừa gửi xong có khi chưa hiện trong sessions.list: coi như đang làm một lúc.
        busy = status == RUNNING_STATUS or (status is None and now - task.sent_at < START_GRACE_SECONDS)
        if busy:
            task.idle_since = None
        elif task.idle_since is None:
            task.idle_since = now
        settled = task.idle_since is not None and now - task.idle_since >= IDLE_CONFIRM_SECONDS

        if settled:
            result = self._gateway_result(task_id, task, history)
            if result is not None:
                task.finished = True
                return result
        if settled and task.seen_reply and now - task.sent_at >= START_GRACE_SECONDS:
            _raise_if_refused(task)
            reply = task.last_reply
            diag = (
                f"[sự kiện {history.events}, presentation {history.presentations}, "
                f"file chưa sẵn {history.pending}]"
            )
            # Muse đã báo có file nhưng file chưa có trong máy ảo: chờ thêm, đừng nhắn thúc.
            if history.pending:
                if task.pending_since is None:
                    task.pending_since = now
                if now - task.pending_since < PENDING_MEDIA_WAIT_SECONDS:
                    self._step(session.account, f"Muse báo có file nhưng chưa sẵn {diag} -> chờ")
                    return PollResult(done=False)
            # Một lượt đọc lại miễn phí trước khi nhắn thúc: file có khi hiện chậm hơn câu trả lời.
            if not task.rechecked:
                task.rechecked = True
                self._step(session.account, f"agent dừng mà chưa thấy file {diag} -> đọc lại lượt sau")
                return PollResult(done=False)
            if task.nudges >= self._max_nudges:
                await self._capture(page, task.job_index, f"khong gui ket qua {diag}", " | ".join(task.replies))
                raise ClientError(
                    f"Muse trả lời nhưng không gửi kết quả (đã nhắn thúc {task.nudges} lần) {diag}: {reply[:300]}",
                    status_code=502, body=reply, request_accepted=True,
                )
            task.rechecked = False
            task.nudges += 1
            self._step(session.account, f"agent dừng mà chưa có kết quả -> nhắn thúc lần {task.nudges}/{self._max_nudges}")
            timezone = str((await _evaluate_settled(page, STATE_JS) or {}).get("timezone") or "UTC")
            try:
                await self._gateway_rpc(page, "chat.stream", stream_params(NUDGE_TEXT, (), task.session_id, timezone))
            except Exception as exc:  # noqa: BLE001 - đứt lúc nhắn thúc: cứ đọc tiếp đoạn chat
                logger.info("nhắn thúc lỗi: %s", safe_error_text(str(exc))[:200])
            task.sent_at = now
            task.idle_since = None
            return PollResult(done=False, continued=True)
        return PollResult(done=False)

    def _gateway_result(
        self, task_id: str, task: _MuseTask, history: GatewayHistory
    ) -> PollResult | None:
        if task.kind == MediaKind.IMAGE:
            if not history.images:
                return None
            task.media = history.images
            return PollResult(
                done=True,
                image_urls=tuple(
                    internal_url(INTERNAL_SCHEME_DOWNLOAD, task_id, "g", index)
                    for index in range(len(task.media))
                ),
            )
        if not history.videos:
            return None
        # Video CUỐI là bản agent chốt (nó hay tạo vài bản rồi gửi bản chọn cuối).
        task.media = history.videos
        last = len(task.media) - 1
        return PollResult(
            done=True,
            video_url=internal_url(INTERNAL_SCHEME_DOWNLOAD, task_id, "g", last),
            thumbnail_url=internal_url(INTERNAL_SCHEME_THUMB, task_id, "g", last),
            fallback_video_urls=tuple(
                internal_url(INTERNAL_SCHEME_DOWNLOAD, task_id, "g", index)
                for index in range(last - 1, -1, -1)
            ),
        )

    async def _download_gateway(
        self, session: Session, task: _MuseTask, scheme: str, index: int, dest: Path
    ) -> Path:
        if not 0 <= index < len(task.media):
            raise ClientError("không còn file kết quả này trong đoạn chat Muse", status_code=404)
        media = task.media[index]
        page = await self._gateway_page(session)
        opened: list[int] = []
        try:
            try:
                raw = await page.evaluate(RAW_OPEN_JS, media.path)
                opened.append(int(raw["id"]))
                read_id, size = int(raw["id"]), int(raw["size"])
                target = dest
                if scheme == INTERNAL_SCHEME_THUMB:
                    frame = await page.evaluate(VIDEO_FRAME_JS, read_id)
                    opened.append(int(frame["id"]))
                    read_id, size = int(frame["id"]), int(frame["size"])
                elif task.kind == MediaKind.IMAGE and media.suffix and media.suffix != dest.suffix.lower():
                    target = dest.with_suffix(media.suffix)
            except ClientError:
                raise
            except Exception as exc:  # noqa: BLE001
                raise ClientError(f"lấy file từ máy ảo Muse lỗi: {safe_error_text(str(exc))}", status_code=503) from exc
            if size == 0:
                raise ClientError("Muse trả về file rỗng", status_code=502)
            if size > MAX_DOWNLOAD_BYTES:
                raise ClientError("file Muse vượt kích thước cho phép", status_code=413)
            self._step(session.account, f"tải {size / 1048576:.1f}MB qua gateway")
            target.parent.mkdir(parents=True, exist_ok=True)
            part = target.with_name(target.name + ".part")
            try:
                with part.open("wb") as handle:
                    for offset in range(0, size, RAW_SLICE_BYTES):
                        chunk = await page.evaluate(RAW_SLICE_JS, [read_id, offset, RAW_SLICE_BYTES])
                        handle.write(base64.b64decode(chunk))
                if part.stat().st_size != size:
                    raise ClientError("file tải từ Muse bị thiếu", status_code=502)
                if scheme == INTERNAL_SCHEME_DOWNLOAD and task.kind == MediaKind.VIDEO and not looks_like_mp4(part):
                    raise ClientError("file tải về không phải MP4", status_code=502)
                part.replace(target)
            except ClientError:
                part.unlink(missing_ok=True)
                raise
            except Exception as exc:  # noqa: BLE001
                part.unlink(missing_ok=True)
                raise ClientError(f"lưu file Muse thất bại: {safe_error_text(str(exc))}", status_code=503) from exc
        finally:
            for raw_id in opened:
                try:
                    await page.evaluate(RAW_CLOSE_JS, raw_id)
                except Exception:  # noqa: BLE001 - chỉ là dọn bộ nhớ trong trang
                    pass
        self._step(session.account, f"đã tải -> {target.name}")
        return target

    async def _cancel_gateway(self, session: Session, task: _MuseTask) -> None:
        """Job bỏ dở (quá hạn, lỗi): dừng agent để máy ảo không làm tiếp vô ích."""
        runtime = self._accounts.get(session.account)
        if runtime is None or _page_closed(runtime.page):
            return
        try:
            await self._gateway_rpc(runtime.page, "chat.cancel", {"session_id": task.session_id})
            self._step(session.account, f"đã dừng đoạn chat {task.session_id}")
        except Exception as exc:  # noqa: BLE001
            logger.info("không dừng được đoạn chat Muse: %s", safe_error_text(str(exc)))

    # ----- gửi: gateway trước, giao diện chat dự phòng -----

    async def submit(self, session: Session, job: Job) -> SubmitResult:
        validate_browser_job(job)
        message = composer_prompt(
            job,
            video_template=self._video_template,
            image_template=self._image_template,
            reference_hint=self._reference_hint,
        )
        if self._transport == "gateway":
            try:
                return await self._submit_gateway(session, job, message)
            except GatewayUnavailable as exc:
                runtime = self._accounts.get(session.account)
                await self._capture(runtime.page if runtime else None, job.index, f"khong co gateway: {exc}", "")
                self._step(session.account, f"không dùng được gateway ({exc}); gửi qua giao diện chat")
        return await self._submit_dom(session, job, message)

    async def _submit_dom(self, session: Session, job: Job, message: str) -> SubmitResult:
        accepted = False
        page: Any = None
        try:
            page = await self._claim_page(session)
            before = await self._open_new_thread(session, page)
            known = {m.id for m in before.messages}
            self._emit(session, job, ProgressStage.ENTER_PROMPT)
            await self._attach_references(session, page, job)
            self._step(session.account, f"gửi yêu cầu ({len(message)} ký tự)")
            await self._send_text(page, message)
            accepted = True  # từ đây coi như Muse có thể đã nhận: không tự gửi lại

            message_id = ""
            end = self._clock() + SEND_CONFIRM_SECONDS
            while self._clock() < end and not message_id:
                await _sleep(1.0)
                state = await self._read_thread(page)
                mine = [m for m in state.messages if m.role == "user" and m.id not in known]
                if mine:
                    message_id = mine[-1].id
            if not message_id:
                raise ClientError(
                    "đã bấm gửi nhưng không thấy tin nhắn của mình trong đoạn chat",
                    status_code=503, request_accepted=True,
                )
            try:
                await page.wait_for_url(re.compile(r".*/thread/(?!new)[^/?#]+"), timeout=15_000)
            except Exception:  # noqa: BLE001 - URL chậm đổi không phải lỗi
                pass
            thread_url = page.url
            thread_id = thread_id_of(thread_url)
            self._emit(session, job, ProgressStage.SUBMITTED, request_id=message_id)
            self._emit(session, job, ProgressStage.GENERATING, request_id=message_id, conversation_id=thread_id)
            task_id = uuid4().hex
            self._tasks[task_id] = _MuseTask(
                account=session.account, kind=job.kind, thread_url=thread_url,
                message_id=message_id, job_index=job.index, sent_at=self._clock(), page=page,
            )
            self._step(session.account, f"đã gửi — đoạn chat {_short_url(thread_url)}")
            return SubmitResult(task_id=task_id, request_id=message_id, conversation_id=thread_id)
        except ClientError as exc:
            if accepted and not exc.request_accepted:
                exc.request_accepted = True
            await self._capture(page, job.index, str(exc), "")
            # Không có task nào giữ tab này nữa (kể cả khi Muse có thể đã nhận): trả tab,
            # không thì cửa sổ account tưởng còn job và không bao giờ được đóng.
            if page is not None:
                await self._unclaim_page(session, page)
            raise
        except Exception as exc:  # noqa: BLE001
            if not _is_browser_disconnect_error(exc):
                await self._capture(page, job.index, f"gui that bai: {exc}", "")
            if page is not None:
                await self._unclaim_page(session, page)
            if _is_browser_disconnect_error(exc):
                async with self._lifecycle_lock:
                    await self._drop_browser_locked(self._launch_proxy(session))
            raise ClientError(
                f"gửi yêu cầu cho Muse thất bại: {safe_error_text(str(exc))}",
                status_code=503, request_accepted=accepted,
            ) from exc

    # ----- chờ kết quả -----

    async def _task_page(self, session: Session, task: _MuseTask) -> Page:
        if task.page is not None and not _page_closed(task.page):
            return task.page
        if task.recoveries >= 1:
            raise ClientError("mất tab của đoạn chat Muse", status_code=503, request_accepted=True)
        task.recoveries += 1
        self._step(session.account, "tab mất; mở lại đúng đoạn chat (không gửi lại)")
        page = await self._claim_page(session)
        await page.goto(task.thread_url, wait_until="domcontentloaded", timeout=max(self._timeout_ms, 60_000))
        await _sleep(3.0)
        task.page = page
        return page

    async def poll(self, session: Session, task_id: str) -> PollResult:
        task = self._tasks.get(task_id)
        if task is None or task.account != session.account:
            raise ClientError("không còn theo dõi được job Muse này", status_code=503, request_accepted=True)
        if task.gateway:
            return await self._poll_gateway(session, task_id, task)
        try:
            page = await self._task_page(session, task)
            state = await self._read_thread(page)
        except ClientError:
            raise
        except Exception as exc:  # noqa: BLE001
            raise ClientError(f"đọc đoạn chat Muse lỗi: {safe_error_text(str(exc))}", status_code=503,
                              request_accepted=True) from exc

        now = self._clock()
        replies = state.replies_after(task.message_id)
        if replies:
            task.seen_reply = True
            task.last_reply = next((m.text for m in reversed(replies) if m.text), task.last_reply)
            task.replies = tuple(m.text for m in replies if m.text)
        if state.busy:
            task.idle_since = None
        elif task.idle_since is None:
            task.idle_since = now
        settled = task.idle_since is not None and now - task.idle_since >= IDLE_CONFIRM_SECONDS

        if settled:
            result = self._media_result(task_id, task, replies)
            if result is not None:
                return result

        if settled and task.seen_reply and now - task.sent_at >= START_GRACE_SECONDS:
            _raise_if_refused(task)
            reply = task.last_reply
            if task.nudges >= self._max_nudges:
                raise ClientError(
                    f"Muse trả lời nhưng không gửi kết quả (đã nhắn thúc {task.nudges} lần): {reply[:300]}",
                    status_code=502, body=reply, request_accepted=True,
                )
            task.nudges += 1
            self._step(session.account, f"agent dừng mà chưa có kết quả -> nhắn thúc lần {task.nudges}/{self._max_nudges}")
            await self._send_text(page, NUDGE_TEXT)
            task.sent_at = now
            task.idle_since = None
            return PollResult(done=False, continued=True)
        return PollResult(done=False)

    def _media_result(
        self, task_id: str, task: _MuseTask, replies: tuple[MuseMessage, ...]
    ) -> PollResult | None:
        if task.kind == MediaKind.IMAGE:
            urls = tuple(
                internal_url(INTERNAL_SCHEME_DOWNLOAD, task_id, m.id, index)
                for m in replies if m.images and not m.videos and m.dl
                for index in range(m.dl)
            )
            return PollResult(done=True, image_urls=urls) if urls else None
        videos = [m for m in replies if m.videos and m.dl]
        if not videos:
            return None
        # Tin video CUỐI là bản agent chốt (nó hay tạo vài bản rồi gửi bản chọn cuối).
        final = videos[-1]
        fallbacks = tuple(
            internal_url(INTERNAL_SCHEME_DOWNLOAD, task_id, m.id, 0) for m in reversed(videos[:-1])
        )
        return PollResult(
            done=True,
            video_url=internal_url(INTERNAL_SCHEME_DOWNLOAD, task_id, final.id, 0),
            thumbnail_url=internal_url(INTERNAL_SCHEME_THUMB, task_id, final.id, 0),
            fallback_video_urls=fallbacks,
        )

    # ----- tải -----

    async def download(self, session: Session, url: str, dest: Path) -> Path:
        parsed = parse_internal_url(url)
        if parsed is None:
            raise ClientError(f"địa chỉ tải không phải của Muse: {_short_url(url)}", status_code=400)
        scheme, task_id, message_id, index = parsed
        task = self._tasks.get(task_id)
        if task is None or task.account != session.account:
            raise ClientError("job Muse đã đóng trước khi tải", status_code=503)
        if task.gateway:
            return await self._download_gateway(session, task, scheme, index, dest)
        page = await self._task_page(session, task)
        dest.parent.mkdir(parents=True, exist_ok=True)
        message = page.locator(f'[data-message-id="{message_id}"]')
        if scheme == INTERNAL_SCHEME_THUMB:
            # Ảnh xem trước = chụp khung video trong tin nhắn (không phải thao tác chuột/phím).
            await message.locator("video").first.screenshot(path=str(dest))
            return dest
        # Bấm "giả người" của CloakBrowser chỉ nhận MỘT selector CSS (+ .nth() ở cuối), không
        # nhận locator lồng nhau (`tin nhắn >> nút >> nth=2`) — dò thật 2026-10-19. Nên đọc nhãn
        # các nút trước, rồi bấm bằng `[data-message-id=…] button[aria-label="…"]` + .nth().
        try:
            labels = await page.evaluate(MESSAGE_BUTTON_LABELS_JS, message_id)
        except Exception as exc:  # noqa: BLE001
            raise ClientError(f"không đọc được nút của tin nhắn Muse: {safe_error_text(str(exc))}",
                              status_code=503) from exc
        targets = download_buttons(labels if isinstance(labels, list) else [])
        if index >= len(targets):
            raise ClientError("không thấy nút tải trong tin nhắn của Muse", status_code=502)
        label, occurrence = targets[index]
        button = page.locator(
            f'[data-message-id="{_css_string(message_id)}"] button[aria-label="{_css_string(label)}"]'
        ).nth(occurrence)
        self._step(session.account, "bấm nút tải trong tin nhắn")
        try:
            async with page.expect_download(timeout=DOWNLOAD_TIMEOUT_SECONDS * 1000) as info:
                await button.click()
            download = await info.value
        except Exception as exc:  # noqa: BLE001
            raise ClientError(f"tải file từ Muse thất bại: {safe_error_text(str(exc))}", status_code=503) from exc
        suggested = Path(download.suggested_filename or "")
        target = dest
        if suggested.suffix and suggested.suffix.lower() != dest.suffix.lower() and task.kind == MediaKind.IMAGE:
            target = dest.with_suffix(suggested.suffix.lower())
        part = target.with_name(target.name + ".part")
        try:
            await download.save_as(str(part))
            size = part.stat().st_size
            if size == 0:
                raise ClientError("Muse trả về file rỗng", status_code=502)
            if size > MAX_DOWNLOAD_BYTES:
                raise ClientError("file Muse vượt kích thước cho phép", status_code=413)
            if task.kind == MediaKind.VIDEO and not looks_like_mp4(part):
                raise ClientError("file tải về không phải MP4", status_code=502)
            part.replace(target)
        except ClientError:
            part.unlink(missing_ok=True)
            raise
        except OSError as exc:
            part.unlink(missing_ok=True)
            raise ClientError(f"lưu file Muse thất bại: {exc}", status_code=503) from exc
        self._step(session.account, f"đã tải {size / 1048576:.1f}MB -> {target.name}")
        return target

    async def recover_thread(
        self, session: Session, thread_url: str, dest: Path, kind: MediaKind = MediaKind.VIDEO
    ) -> list[Path]:
        """Tải lại kết quả từ một đoạn chat Muse ĐÃ CÓ (job lỗi ở bước tải) — không gửi gì.

        dest: đường dẫn file đích của video (ảnh thì thêm _01, _02…).
        """
        if thread_id_of(thread_url) is None:
            raise ClientError("link phải có dạng https://muse.ai/thread/<id>", status_code=400)
        page = await self._claim_page(session)
        self._step(session.account, f"mở lại đoạn chat {_short_url(thread_url)}")
        await page.goto(thread_url, wait_until="domcontentloaded", timeout=max(self._timeout_ms, 60_000))
        task_id = uuid4().hex
        task = _MuseTask(account=session.account, kind=kind, thread_url=thread_url, message_id="",
                         sent_at=self._clock(), page=page)
        self._tasks[task_id] = task
        # Mở lại đoạn chat: nút tải có thể hiện TRƯỚC thẻ <video> (file còn đang về từ máy ảo),
        # nên chờ tới khi nhận ra được kết quả hoàn chỉnh chứ không chỉ thấy nút.
        end = self._clock() + READY_TIMEOUT_SECONDS
        result = None
        while self._clock() < end:
            state = await self._read_thread(page)
            result = self._media_result(task_id, task, state.replies_after(""))
            if result is not None:
                break
            if not state.composer and await self._looks_logged_out(page):
                raise ClientError("session expired", status_code=401, body="session expired")
            await _sleep(1.5)
        if result is None:
            raise ClientError("đoạn chat này chưa có kết quả để tải", status_code=404)
        saved: list[Path] = []
        if kind == MediaKind.IMAGE:
            for number, url in enumerate(result.image_urls, start=1):
                saved.append(await self.download(session, url, dest.with_name(f"{dest.stem}_{number:02d}.jpg")))
            return saved
        saved.append(await self.download(session, result.video_url or "", dest.with_suffix(".mp4")))
        if result.thumbnail_url:
            saved.append(await self.download(session, result.thumbnail_url, dest.with_suffix(".png")))
        return saved

    # ----- chụp lỗi -----

    async def capture_failure(self, session: Session, task_id: str, reason: str) -> Path | None:
        task = self._tasks.get(task_id)
        if task is None or task.account != session.account:
            return None
        page = task.page
        if page is None or _page_closed(page):
            runtime = self._accounts.get(session.account)
            if runtime is None:
                return None
            page = runtime.page
        return await self._capture(page, task.job_index, reason, task.last_reply)

    async def _capture(self, page: Any, job_index: int | None, reason: str, reply: str) -> Path | None:
        directory = self._failure_capture_dir
        if directory is None or page is None:
            return None
        stamp = datetime.now().strftime("%Y%m%d-%H%M%S")
        decomposed = unicodedata.normalize("NFKD", reason.lower().replace("đ", "d"))
        ascii_reason = "".join(ch for ch in decomposed if not unicodedata.combining(ch))
        slug = re.sub(r"[^a-z0-9]+", "-", ascii_reason).strip("-")[:40].strip("-") or "loi"
        image = directory / f"{job_index or 0:04d}_{stamp}_{slug}.png"
        try:
            directory.mkdir(parents=True, exist_ok=True)
            await asyncio.wait_for(page.screenshot(path=str(image)), FAILURE_CAPTURE_TIMEOUT_SECONDS)
        except Exception as exc:  # noqa: BLE001
            logger.info("không chụp được màn hình lỗi: %s", safe_error_text(str(exc)))
            return None
        try:
            image.with_suffix(".txt").write_text(
                f"URL: {page.url}\nLỗi: {reason}\n\n--- Muse trả lời cuối ---\n{reply}\n", encoding="utf-8"
            )
        except Exception:  # noqa: BLE001
            pass
        return image


def _page_closed(page: Any) -> bool:
    is_closed = getattr(page, "is_closed", None)
    if is_closed is None:
        return False
    try:
        return bool(is_closed())
    except Exception:  # noqa: BLE001
        return True


def _live_pages(context: Any) -> list[Any]:
    """Các tab còn mở của context (context hỏng / không có thì rỗng)."""
    try:
        return [page for page in (getattr(context, "pages", None) or []) if not _page_closed(page)]
    except Exception:  # noqa: BLE001
        return []
