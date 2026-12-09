"""Tải lại video từ một đoạn chat Muse ĐÃ CÓ (vd job lỗi ở bước tải) — không gửi gì, không tốn lượt.

    python scripts/recover_thread.py --account <khoá account> --thread https://muse.ai/thread/<id>
"""

from __future__ import annotations

import argparse
import asyncio
import logging
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "src"))

from muse.client_factory import cloak_client  # noqa: E402
from muse.config import load_config  # noqa: E402
from muse.jobs import MediaKind  # noqa: E402
from muse.muse_client import thread_id_of  # noqa: E402
from muse.storage import open_storage  # noqa: E402


async def main(account: str, thread: str, image: bool, show: bool) -> int:
    config = load_config(ROOT / ("config.toml" if (ROOT / "config.toml").exists() else "config.example.toml"))
    sessions, _ = open_storage(config, ROOT).load_sessions()
    session = next((s for s in sessions if s.account == account), None)
    if session is None:
        print(f"không thấy account {account}; có: {', '.join(s.account for s in sessions)}")
        return 1
    client = cloak_client(config, headless=not show)
    dest = config.output_dir / f"recovered_{thread_id_of(thread) or 'thread'}"
    try:
        paths = await client.recover_thread(
            session, thread, dest, MediaKind.IMAGE if image else MediaKind.VIDEO
        )
    finally:
        await client.aclose()
    for path in paths:
        print(f"Đã lưu: {path.resolve()}")
    return 0


if __name__ == "__main__":
    for stream in (sys.stdout, sys.stderr):
        stream.reconfigure(encoding="utf-8", errors="replace")
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--account", required=True)
    parser.add_argument("--thread", required=True)
    parser.add_argument("--image", action="store_true", help="tải ảnh thay vì video")
    parser.add_argument("--show", action="store_true", help="hiện cửa sổ trình duyệt")
    args = parser.parse_args()
    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)-7s %(message)s", datefmt="%H:%M:%S")
    raise SystemExit(asyncio.run(main(args.account, args.thread, args.image, args.show)))
