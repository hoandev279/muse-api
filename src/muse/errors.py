"""Phân loại kết quả một lần gọi API thành trạng thái mà pool account hiểu được.

Response body là dữ liệu ngoài tầm kiểm soát nên chỉ so khớp từ khoá, không parse cứng.
"""

from __future__ import annotations

import re
import unicodedata
from enum import StrEnum

HTTP_UNAUTHORIZED = 401
HTTP_FORBIDDEN = 403
HTTP_TOO_MANY_REQUESTS = 429
HTTP_SERVER_ERROR = 500

# Cắt bớt body trước khi so khớp để một response lỗi khổng lồ không làm chậm vòng lặp.
MAX_BODY_SCAN = 4000


class Outcome(StrEnum):
    SUCCESS = "success"
    SUBMITTED_UNKNOWN = "submitted_unknown"
    ACCEPTED_NO_CREDIT = "accepted_no_credit"
    # Muse nhận prompt rồi báo hỏng, không trừ credit: tạo lại bằng account khác.
    FAILED_NO_CREDIT = "failed_no_credit"
    QUOTA_EXCEEDED = "quota_exceeded"
    # Muse không cho TÀI KHOẢN này tạo video ở quốc gia/khu vực của nó (lâu dài,
    # đổi IP không hết). Ảnh vẫn tạo được: chỉ khoá account khỏi job video.
    VIDEO_UNAVAILABLE = "video_unavailable"
    AUTH_EXPIRED = "auth_expired"
    RATE_LIMITED = "rate_limited"
    CAPTCHA_REQUIRED = "captcha_required"
    BLOCKED = "blocked"
    TRANSIENT = "transient"
    UNKNOWN = "unknown"


AUTH_PATTERNS = (
    "unauthorized",
    "not logged in",
    "not login",
    "login required",
    "invalid token",
    "token expired",
    "session expired",
    "invalid session",
    "chua dang nhap",
)

QUOTA_PATTERNS = (
    "insufficient",
    "not enough",
    "quota",
    "credit",
    "limit reached",
    "daily limit",
    "exceed",
    "het luot",
    "het credit",
    "het quota",
    "het gioi han",
    "het han muc",
)

# Câu từ chối thật của Muse 2026-11 (đã bỏ dấu): "tạo video không khả dụng cho tài
# khoản này ở quốc gia/khu vực của bạn", "giới hạn theo khu vực", "Hệ thống đã chặn
# tạo video với tài khoản này ở khu vực của bạn", "video vẫn không tạo được ở khu vực
# này"... Bắt buộc có chữ khu vực/quốc gia để không lẫn với "hết giới hạn video 24 giờ".
REGION_RE = re.compile(
    r"(khong kha dung|khong ho tro|chua ho tro|khong duoc ho tro|khong duoc phep"
    r"|(?:not|isn.?t) (?:yet )?available|unavailable|not supported)[^.\n]{0,80}(khu vuc|quoc gia|country|region)"
    r"|gioi han (?:theo |ve )?(?:khu vuc|quoc gia)"
    r"|chan (?:viec )?tao video[^.\n]{0,60}(?:khu vuc|quoc gia)"
    r"|(?:khong tao duoc|khong lam duoc)[^.\n]{0,40}(?:khu vuc|quoc gia)"
    r"|(?:region|country)[- ]?(?:restrict|lock|limit|block)"
)

BLOCKED_PATTERNS = (
    "710022004",
    "captcha",
    "verify",
    "verification",
    "risk",
    "abnormal",
    "banned",
    "blocked",
    "suspended",
    "violat",
)

RATE_LIMIT_PATTERNS = (
    "rate limit",
    "too many request",
    "slow down",
    "frequent",
)


def _matches(haystack: str, patterns: tuple[str, ...]) -> bool:
    return any(pattern in haystack for pattern in patterns)


def fold(text: str) -> str:
    """Chữ thường, bỏ dấu tiếng Việt ("hết lượt" -> "het luot") để so khớp từ khoá."""
    decomposed = unicodedata.normalize("NFD", text.lower().replace("đ", "d"))
    return "".join(ch for ch in decomposed if not unicodedata.combining(ch))


def video_region_blocked(text: str) -> bool:
    """Muse báo tài khoản không được tạo video ở quốc gia/khu vực của nó."""
    return REGION_RE.search(fold(text[:MAX_BODY_SCAN])) is not None


def classify(status_code: int, body: str = "") -> Outcome:
    """Suy ra Outcome từ status code và nội dung response.

    Body được ưu tiên hơn status code vì nhiều API trả 200 kèm mã lỗi trong payload.
    """
    haystack = fold(body[:MAX_BODY_SCAN])

    # Muse's exact risk-control challenge is temporary: a fresh isolated Cloak
    # context may pass it. Generic CAPTCHA/risk/blocked messages remain terminal.
    if "710022004" in haystack:
        return Outcome.CAPTCHA_REQUIRED
    if REGION_RE.search(haystack):
        return Outcome.VIDEO_UNAVAILABLE
    if _matches(haystack, AUTH_PATTERNS):
        return Outcome.AUTH_EXPIRED
    if _matches(haystack, QUOTA_PATTERNS):
        return Outcome.QUOTA_EXCEEDED
    if _matches(haystack, BLOCKED_PATTERNS):
        return Outcome.BLOCKED
    if _matches(haystack, RATE_LIMIT_PATTERNS):
        return Outcome.RATE_LIMITED

    if status_code == HTTP_UNAUTHORIZED:
        return Outcome.AUTH_EXPIRED
    if status_code == HTTP_FORBIDDEN:
        return Outcome.BLOCKED
    if status_code == HTTP_TOO_MANY_REQUESTS:
        return Outcome.RATE_LIMITED
    if status_code >= HTTP_SERVER_ERROR:
        return Outcome.TRANSIENT
    if 200 <= status_code < 300:
        return Outcome.SUCCESS
    return Outcome.UNKNOWN


def classify_exception(exc: BaseException) -> Outcome:
    """Lỗi mạng đều coi là tạm thời — account không có lỗi gì nên đừng phạt nó."""
    if isinstance(exc, TimeoutError):
        return Outcome.TRANSIENT
    name = type(exc).__name__.lower()
    if "timeout" in name or "connect" in name or "network" in name or "protocol" in name:
        return Outcome.TRANSIENT
    return Outcome.UNKNOWN
