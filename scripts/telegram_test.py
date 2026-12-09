"""Kiểm tra mục [telegram] trong config.toml: tìm chat_id rồi gửi thử một tin.

    python scripts/telegram_test.py

1. Tạo bot ở @BotFather, ghi token vào [telegram] bot_token (hoặc biến môi
   trường MUSE_TELEGRAM_BOT_TOKEN).
2. Mở chat với bot (hoặc thêm bot vào nhóm) và nhắn cho nó một tin bất kỳ.
3. Chạy script: chưa có chat_id thì script in các chat vừa nhắn bot; chép số
   vào [telegram] chat_id rồi chạy lại để nhận tin thử.

Cách nhanh hơn: tab Cấu hình -> "Báo lỗi qua Telegram" (nút Tìm chat / Gửi tin thử, có
hiệu lực ngay). Sửa tay config.toml thì app đang chạy phải khởi động lại mới đọc.
"""

from __future__ import annotations

import asyncio
import sys
from pathlib import Path

import httpx

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "src"))

from muse.config import ConfigError, load_config  # noqa: E402
from muse.telegram_alerts import TelegramError, recent_chats, send_telegram  # noqa: E402


def main() -> None:
    sys.stdout.reconfigure(encoding="utf-8")
    sys.stderr.reconfigure(encoding="utf-8")
    try:
        telegram = load_config(ROOT / "config.toml").telegram
    except ConfigError as exc:
        raise SystemExit(f"Lỗi cấu hình: {exc}") from exc
    token = telegram.resolved_bot_token()
    if token is None:
        raise SystemExit("Chưa có [telegram] bot_token trong config.toml (lấy ở @BotFather).")
    if telegram.chat_id is None:
        print_recent_chats(token)
        return
    try:
        asyncio.run(
            send_telegram(
                token,
                telegram.chat_id,
                "✅ Muse: Telegram đã thông. App sẽ nhắn vào đây khi một máy chạy job "
                f"lỗi giao diện Muse {telegram.ui_error_streak} lần liên tiếp.",
            )
        )
    except (TelegramError, httpx.HTTPError) as exc:
        detail = str(exc).replace(token, "<token>") or type(exc).__name__
        raise SystemExit(f"Không gửi được: {detail}") from exc
    print(f"Đã gửi tin thử tới chat {telegram.chat_id}.")


def print_recent_chats(token: str) -> None:
    try:
        chats = asyncio.run(recent_chats(token))
    except (TelegramError, httpx.HTTPError) as exc:
        raise SystemExit(f"Không gọi được Telegram: {type(exc).__name__}") from exc
    if not chats:
        print("Bot chưa nhận tin nào. Nhắn cho bot một tin rồi chạy lại script.")
        return
    print("Các chat vừa nhắn bot. Chép số vào [telegram] chat_id:")
    for chat_id, name in chats.items():
        print(f'  chat_id = "{chat_id}"   # {name}')


if __name__ == "__main__":
    main()
