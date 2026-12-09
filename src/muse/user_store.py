"""Tài khoản đăng nhập giao diện.

- Lưu theo [database].backend: SQL Server (bảng muse_users) hoặc file ui_users.json.
- Mật khẩu chỉ lưu dạng băm PBKDF2; khoá ký cookie phiên cũng lưu cùng chỗ để
  khởi động lại app không bắt mọi người đăng nhập lại.
- UserDirectory giữ bản sao trong bộ nhớ: middleware hỏi nó ở mọi request (cả file
  tĩnh), không được chạm database mỗi lần. Chỉ app này ghi nên bản sao luôn đúng.
"""

from __future__ import annotations

import json
import os
import re
import secrets
import threading
from dataclasses import dataclass
from datetime import UTC, datetime
from pathlib import Path
from typing import Protocol

USERS_FILENAME = "ui_users.json"
USERNAME_PATTERN = re.compile(r"[a-z0-9._-]{3,32}")
MIN_PASSWORD_LENGTH = 8
SECRET_BYTES = 32


class UserError(ValueError):
    """Thao tác tài khoản không hợp lệ; thông báo hiển thị thẳng cho người dùng."""


@dataclass(frozen=True)
class UserRecord:
    username: str
    password_hash: str
    created_at: datetime


class UserBackend(Protocol):
    def load_users(self) -> list[UserRecord]: ...
    def save_user(self, user: UserRecord) -> None: ...
    def delete_user(self, username: str) -> None: ...
    def load_secret(self) -> bytes | None: ...
    def save_secret(self, secret: bytes) -> None: ...


def normalize_username(value: str) -> str:
    username = value.strip().lower()
    if not USERNAME_PATTERN.fullmatch(username):
        raise UserError("Tên đăng nhập 3–32 ký tự, chỉ gồm chữ không dấu, số và . _ -")
    return username


def check_password(password: str) -> None:
    if len(password) < MIN_PASSWORD_LENGTH:
        raise UserError(f"Mật khẩu phải có ít nhất {MIN_PASSWORD_LENGTH} ký tự")


class UserDirectory:
    def __init__(self, backend: UserBackend) -> None:
        self._backend = backend
        self._lock = threading.Lock()
        self._users = {user.username: user for user in backend.load_users()}
        secret = backend.load_secret()
        if secret is None:
            secret = secrets.token_bytes(SECRET_BYTES)
            backend.save_secret(secret)
        self.secret = secret

    def has_users(self) -> bool:
        return bool(self._users)

    def get(self, username: str) -> UserRecord | None:
        return self._users.get(username)

    def list(self) -> list[UserRecord]:
        return sorted(self._users.values(), key=lambda user: user.created_at)

    def create(self, username: str, password_hash: str, *, first: bool = False) -> UserRecord:
        """first=True: chỉ tạo khi chưa có tài khoản nào (trang thiết lập lần đầu)."""
        username = normalize_username(username)
        with self._lock:
            if first and self._users:
                raise UserError("Đã có tài khoản; hãy đăng nhập")
            if username in self._users:
                raise UserError(f"Tài khoản {username} đã tồn tại")
            user = UserRecord(username, password_hash, datetime.now(UTC))
            self._backend.save_user(user)
            self._users[username] = user
        return user

    def set_password(self, username: str, password_hash: str) -> None:
        with self._lock:
            user = self._users.get(username)
            if user is None:
                raise UserError(f"Không có tài khoản {username}")
            updated = UserRecord(username, password_hash, user.created_at)
            self._backend.save_user(updated)
            self._users[username] = updated

    def delete(self, username: str) -> None:
        with self._lock:
            if username not in self._users:
                raise UserError(f"Không có tài khoản {username}")
            if len(self._users) == 1:
                raise UserError("Không xoá được tài khoản cuối cùng")
            self._backend.delete_user(username)
            del self._users[username]


class FileUserStore:
    """ui_users.json cạnh config.toml (backend "files")."""

    def __init__(self, path: Path) -> None:
        self.path = path

    def _read(self) -> dict:
        try:
            data = json.loads(self.path.read_text(encoding="utf-8"))
        except FileNotFoundError:
            return {}
        return data if isinstance(data, dict) else {}

    def _write(self, data: dict) -> None:
        temp = self.path.with_suffix(".tmp")
        temp.write_text(json.dumps(data, ensure_ascii=False, indent=2), encoding="utf-8")
        os.replace(temp, self.path)

    def load_users(self) -> list[UserRecord]:
        return [
            UserRecord(
                str(row["username"]),
                str(row["password_hash"]),
                datetime.fromisoformat(str(row["created_at"])),
            )
            for row in self._read().get("users", [])
        ]

    def save_user(self, user: UserRecord) -> None:
        data = self._read()
        rows = [row for row in data.get("users", []) if row.get("username") != user.username]
        rows.append(
            {
                "username": user.username,
                "password_hash": user.password_hash,
                "created_at": user.created_at.isoformat(),
            }
        )
        data["users"] = rows
        self._write(data)

    def delete_user(self, username: str) -> None:
        data = self._read()
        data["users"] = [row for row in data.get("users", []) if row.get("username") != username]
        self._write(data)

    def load_secret(self) -> bytes | None:
        value = self._read().get("session_secret")
        return bytes.fromhex(value) if isinstance(value, str) and value else None

    def save_secret(self, secret: bytes) -> None:
        data = self._read()
        data["session_secret"] = secret.hex()
        self._write(data)
