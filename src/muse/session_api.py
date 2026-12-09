"""Lấy session Muse (cookie + proxy + user-agent) thẳng từ API thay cho export tay.

    GET <url>   X-API-Key: <key>
      -> {"success": true, "data": {"cookie_header": "...", "proxy": "...",
                                     "user_agent": "...", ...}}

Mỗi session lấy về được ghi vào thư mục sessions như một file import bình thường
(ghi đè đúng file của account đó). Nhờ vậy quota/trạng thái account, việc "cookie
mới thì mở lại account hết hạn" và chạy tiếp khi API tạm chết đều dùng lại cơ chế
sẵn có thay vì làm lại một kho thứ hai trong bộ nhớ.
"""

from __future__ import annotations

import json
import logging
import re
from dataclasses import dataclass
from pathlib import Path
from typing import Protocol

import httpx

from muse.config import SESSION_API_KEY_ENV, SessionApiConfig
from muse.cookie_header_session import extract_payload
from muse.session_import import SessionImportError, import_session_file
from muse.session_store import Session, proxy_label

logger = logging.getLogger(__name__)


LOOPBACK_HOSTS = frozenset({"localhost", "::1", "[::1]"})


class SessionApiError(RuntimeError):
    """API session không trả được session dùng được."""

    def __init__(self, message: str, *, stop: bool = False) -> None:
        super().__init__(message)
        # True khi gọi tiếp cũng vô ích: mất kết nối, sai key, hết session...
        self.stop = stop


def _trust_env(url: str) -> bool:
    """API chạy trên máy thì không đi qua proxy hệ thống: key và cookie không được lọt ra."""
    try:
        host = httpx.URL(url).host.lower()
    except (httpx.InvalidURL, ValueError):
        return False
    return host not in LOOPBACK_HOSTS and not host.startswith("127.")


def _safe_text(exc: BaseException, api_key: str) -> str:
    """Text of an error that is safe to show: never the key, never more than a line."""
    text = str(exc)
    if api_key:
        if len(api_key) >= 8:
            text = text.replace(api_key, "***")
        # Token boundaries mask a short key too, without blanking parts of words.
        text = re.sub(
            rf"(?<![A-Za-z0-9_-]){re.escape(api_key)}(?![A-Za-z0-9_-])", "***", text
        )
    return " ".join(text.split())[:200] or type(exc).__name__


@dataclass(frozen=True)
class SessionApiResult:
    sessions: tuple[Session, ...]
    failures: tuple[str, ...]

    @property
    def report(self) -> str:
        suffix = f", {len(self.failures)} lỗi" if self.failures else ""
        return f"API: {len(self.sessions)} session{suffix}"


def _fetch_payload(client: httpx.Client, api: SessionApiConfig, api_key: str) -> dict:
    assert api.url is not None
    try:
        response = client.get(api.url, headers={"X-API-Key": api_key})
    except (httpx.LocalProtocolError, httpx.InvalidURL, ValueError) as exc:
        # httpx quotes the offending header value (the key) in these messages.
        raise SessionApiError(
            "API key hoặc URL của API session chứa ký tự không hợp lệ", stop=True
        ) from exc
    except httpx.HTTPError as exc:
        raise SessionApiError(
            f"không kết nối được API session: {_safe_text(exc, api_key)}", stop=True
        ) from exc
    if response.status_code in (401, 403):
        raise SessionApiError(
            f"API session từ chối key (HTTP {response.status_code})", stop=True
        )
    if response.status_code == 404:
        raise SessionApiError("API session hết session để cấp (HTTP 404)", stop=True)
    if response.status_code >= 400:
        raise SessionApiError(f"API session lỗi HTTP {response.status_code}", stop=True)
    try:
        data = response.json()
    except ValueError as exc:
        raise SessionApiError("API session trả về không phải JSON", stop=True) from exc
    if isinstance(data, dict) and data.get("success") is False:
        message = str(data.get("error") or data.get("message") or "success=false")
        raise SessionApiError(
            f"API session báo lỗi: {_safe_text(ValueError(message), api_key)}", stop=True
        )
    try:
        return extract_payload(data)
    except ValueError as exc:
        raise SessionApiError(_safe_text(exc, api_key)) from exc


class SessionSink(Protocol):
    """Nơi cất session lấy về: thư mục file hoặc SQL Server (muse.storage)."""

    def import_session_file(
        self, filename: str, content: bytes, *, keep_unchanged: bool = False
    ) -> tuple[Session, str]: ...


class _DirectorySink:
    def __init__(self, sessions_dir: Path) -> None:
        self._sessions_dir = sessions_dir

    def import_session_file(
        self, filename: str, content: bytes, *, keep_unchanged: bool = False
    ) -> tuple[Session, str]:
        session, path = import_session_file(
            filename, content, self._sessions_dir, keep_unchanged=keep_unchanged
        )
        return session, path.name


def sync_sessions_from_api(
    api: SessionApiConfig,
    target: Path | SessionSink,
    *,
    transport: httpx.BaseTransport | None = None,
) -> SessionApiResult:
    """Gọi API `api.count` lần và lưu từng session vào target (thư mục hoặc storage).

    Không ném lỗi ra ngoài: lỗi API được trả trong `failures` để app vẫn chạy
    tiếp bằng các session đã lưu từ lần trước.
    """
    if not api.enabled:
        return SessionApiResult((), ())
    api_key = api.resolved_api_key()
    if not api_key:
        return SessionApiResult(
            (),
            (f"chưa có API key (session_api.api_key hoặc {SESSION_API_KEY_ENV})",),
        )

    sink = _DirectorySink(target) if isinstance(target, Path) else target
    sessions: dict[str, Session] = {}
    failures: list[str] = []
    assert api.url is not None
    with httpx.Client(
        timeout=api.timeout,
        follow_redirects=False,
        transport=transport,
        trust_env=_trust_env(api.url),
    ) as client:
        for attempt in range(api.count):
            try:
                payload = _fetch_payload(client, api, api_key)
                content = json.dumps(payload, ensure_ascii=False).encode("utf-8")
                session, saved_to = sink.import_session_file(
                    "api-session.json", content, keep_unchanged=True
                )
            except SessionApiError as exc:
                failures.append(str(exc))
                if exc.stop:
                    break
                continue
            except SessionImportError as exc:
                failures.append(f"session từ API không hợp lệ: {_safe_text(exc, api_key)}")
                continue
            except Exception as exc:  # noqa: BLE001 - lỗi API không được chặn app khởi động
                failures.append(f"lỗi khi lấy session từ API: {_safe_text(exc, api_key)}")
                break
            logger.info(
                "[%s] lấy session từ API (proxy: %s, user-agent: %s) → %s",
                session.account,
                proxy_label(session.proxy),
                "có" if session.user_agent else "không",
                saved_to,
            )
            if session.account in sessions:
                logger.info(
                    "lần gọi API thứ %d trả lại account %s đã có", attempt + 1, session.account
                )
            sessions[session.account] = session
    for failure in failures:
        logger.warning("API session: %s", failure)
    return SessionApiResult(tuple(sessions.values()), tuple(failures))
