"""Nhận file session người dùng tải lên và cất vào thư mục sessions.

File tải lên là dữ liệu không tin được: tên file có thể chứa đường dẫn, nội dung
có thể hỏng hoặc quá lớn. Kiểm hết rồi mới ghi vào thư mục thật.
"""

from __future__ import annotations

import hashlib
import json
import os
import re
import shutil
import tempfile
from dataclasses import replace
from pathlib import Path

from muse.session_store import (
    AUTH_EXPIRY_COOKIE_NAMES,
    SESSION_FILE_SUFFIXES,
    Session,
    load_session,
)

MAX_IMPORT_BYTES = 32 * 1024 * 1024
ALLOWED_SUFFIXES = SESSION_FILE_SUFFIXES

_UNSAFE_CHARS_RE = re.compile(r"[^A-Za-z0-9._@-]+")


class SessionImportError(ValueError):
    """File tải lên không dùng được."""


def _revival_key(session: Session) -> tuple[object, ...]:
    """What may reopen a BLOCKED/EXPIRED account: a new login or another proxy."""
    auth = tuple(
        sorted(
            (name, session.cookies[name])
            for name in AUTH_EXPIRY_COOKIE_NAMES
            if name in session.cookies
        )
    )
    return auth, session.proxy


def _looks_like_json(content: bytes) -> bool:
    return content.lstrip(b"\xef\xbb\xbf \t\r\n")[:1] in (b"{", b"[")


def safe_stem(account: str) -> str:
    cleaned = _UNSAFE_CHARS_RE.sub("_", account).strip("._")
    return cleaned or "session"


def revival_fingerprint(session: Session) -> str:
    """Băm của cookie đăng nhập + proxy (không chứa giá trị gốc), để so "đăng nhập mới"."""
    auth, proxy = _revival_key(session)
    encoded = json.dumps([list(map(list, auth)), proxy], ensure_ascii=False)
    return hashlib.sha256(encoded.encode("utf-8")).hexdigest()


def parse_session_upload(filename: str, content: bytes) -> Session:
    """Kiểm tra file tải lên (đuôi, kích thước, nội dung) và đọc ra Session, không lưu gì."""
    suffix = Path(filename).suffix.lower()
    if suffix not in ALLOWED_SUFFIXES:
        raise SessionImportError(f"{filename}: chỉ nhận .json, .txt hoặc .zip")
    if not content:
        raise SessionImportError(f"{filename}: file rỗng")
    if len(content) > MAX_IMPORT_BYTES:
        raise SessionImportError(
            f"{filename}: file {len(content) // 1024 // 1024}MB, vượt mức cho phép"
        )
    # Giữ nguyên tên gốc vì ZIP profile lấy tên account từ chính tên file.
    with tempfile.TemporaryDirectory() as workspace:
        staging = Path(workspace) / f"{safe_stem(Path(filename).stem)}{suffix}"
        try:
            staging.write_bytes(content)
            return load_session(staging)
        except ValueError as exc:  # SessionLoadError, or any stray parse error
            raise SessionImportError(f"{filename}: {exc}") from exc
        except OSError as exc:
            raise SessionImportError(f"{filename}: không đọc được — {exc}") from exc


def import_session_file(
    filename: str, content: bytes, sessions_dir: Path, *, keep_unchanged: bool = False
) -> tuple[Session, Path]:
    """Kiểm tra rồi lưu file session. Trả về (session, đường dẫn đã lưu).

    keep_unchanged: AccountStateStore mở lại tài khoản BLOCKED/EXPIRED khi mtime
    file mới hơn, nên đồng bộ API lặp lại không được "làm mới" một đăng nhập
    không hề đổi. File giống hệt thì không ghi; chỉ khác cookie phụ (ttwid,
    msToken, thứ tự...) thì vẫn ghi nội dung mới nhưng giữ mtime cũ.
    """
    # Chỉ lấy phần tên, bỏ mọi thành phần đường dẫn do client gửi lên.
    suffix = Path(filename).suffix.lower()
    if suffix not in ALLOWED_SUFFIXES:
        raise SessionImportError(f"{filename}: chỉ nhận .json, .txt hoặc .zip")
    if not content:
        raise SessionImportError(f"{filename}: file rỗng")
    if len(content) > MAX_IMPORT_BYTES:
        raise SessionImportError(
            f"{filename}: file {len(content) // 1024 // 1024}MB, vượt mức cho phép"
        )

    sessions_dir.mkdir(parents=True, exist_ok=True)

    # Dựng file tạm ở thư mục riêng, KHÔNG phải trong sessions_dir: file hỏng không
    # lẫn vào pool, và không ghi đè session sẵn có trước khi kịp kiểm tra.
    # Giữ nguyên tên gốc vì ZIP profile lấy tên account từ chính tên file.
    with tempfile.TemporaryDirectory() as workspace:
        staging = Path(workspace) / f"{safe_stem(Path(filename).stem)}{suffix}"
        try:
            staging.write_bytes(content)
            session = load_session(staging)
        except ValueError as exc:  # SessionLoadError, or any stray parse error
            raise SessionImportError(f"{filename}: {exc}") from exc
        except OSError as exc:
            raise SessionImportError(f"{filename}: không đọc được — {exc}") from exc

        if suffix == ".txt" or (suffix == ".json" and not _looks_like_json(content)):
            # Thư mục sessions chỉ nạp .json/.zip (.txt ở đó có thể là ghi chú):
            # cất cookie dạng chữ (kể cả cookies.txt mang đuôi .json) thành JSON
            # tương đương, như SQL Server vẫn làm.
            suffix = ".json"
            content = json.dumps(session.to_payload(), ensure_ascii=False, indent=2).encode("utf-8")
            staging = staging.with_suffix(suffix)
            try:
                staging.write_bytes(content)
            except OSError as exc:
                raise SessionImportError(f"{filename}: không lưu được — {exc}") from exc

        target = sessions_dir / f"{safe_stem(session.account)}{suffix}"
        if not session.proxy and suffix == ".json" and target.is_file():
            # Muse gắn phiên với IP: cookie nhập lại không kèm proxy vẫn đi proxy cũ.
            try:
                previous_proxy = load_session(target).proxy
            except (OSError, ValueError):
                previous_proxy = None
            if previous_proxy:
                session = replace(session, proxy=previous_proxy)
                content = json.dumps(session.to_payload(), ensure_ascii=False, indent=2).encode("utf-8")
                try:
                    staging.write_bytes(content)
                except OSError as exc:
                    raise SessionImportError(f"{filename}: không lưu được — {exc}") from exc
        previous_stat: os.stat_result | None = None
        if keep_unchanged:
            try:
                if target.read_bytes() == content:
                    return session, target
                if _revival_key(load_session(target)) == _revival_key(session):
                    previous_stat = target.stat()
            except (OSError, ValueError):
                previous_stat = None
        try:
            # shutil.move: thư mục tạm có thể nằm ở ổ đĩa khác, Path.replace sẽ lỗi.
            shutil.move(str(staging), str(target))
        except OSError as exc:
            raise SessionImportError(f"{filename}: không lưu được — {exc}") from exc
        if previous_stat is not None:
            try:
                os.utime(
                    target, ns=(previous_stat.st_atime_ns, previous_stat.st_mtime_ns)
                )
            except OSError:
                pass

    return session, target
