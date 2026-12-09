"""Đặt lại mật khẩu đăng nhập giao diện khi không còn ai vào được (quên mật khẩu).

    python scripts/reset_ui_password.py admin

Chưa có tài khoản đó thì tạo mới. Mật khẩu nhập ẩn, không hiện trên màn hình.
Khởi động lại app sau khi chạy để app đọc tài khoản mới.
"""

from __future__ import annotations

import argparse
import getpass
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "src"))

from muse.config import load_config
from muse.storage import open_storage
from muse.ui.auth import hash_password
from muse.user_store import UserDirectory, UserError, check_password, normalize_username


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("username")
    args = parser.parse_args()
    try:
        username = normalize_username(args.username)
        password = getpass.getpass("Mật khẩu mới: ")
        check_password(password)
        if password != getpass.getpass("Nhập lại: "):
            raise UserError("Hai lần nhập mật khẩu không khớp")
    except UserError as exc:
        raise SystemExit(str(exc)) from exc
    storage = open_storage(load_config(ROOT / "config.toml"), ROOT)
    users = UserDirectory(storage.user_store())
    hashed = hash_password(password)
    if users.get(username) is None:
        users.create(username, hashed)
        print(f"Đã tạo tài khoản {username}")
    else:
        users.set_password(username, hashed)
        print(f"Đã đặt lại mật khẩu cho {username}")
    print("Khởi động lại app để áp dụng.")


if __name__ == "__main__":
    main()
