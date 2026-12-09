"""Kiểm tra cookie Muse của mọi account: mở chat phụ mới, KHÔNG gửi gì, không tốn lượt."""

from __future__ import annotations

import argparse
import asyncio
import logging
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "src"))

from muse.config import load_config  # noqa: E402
from muse.muse_client import CloakMuseClient  # noqa: E402
from muse.session_api import sync_sessions_from_api  # noqa: E402
from muse.storage import open_storage  # noqa: E402


def _load_config():
    # Giống app chính: chưa có config.toml thì dùng config.example.toml.
    for name in ("config.toml", "config.example.toml"):
        path = ROOT / name
        if path.exists():
            return load_config(path)
    raise SystemExit("không tìm thấy config.toml hoặc config.example.toml")


async def main(*, headless: bool = True) -> int:
    config = _load_config()
    storage = open_storage(config, ROOT)
    if config.session_api.enabled:
        api_result = sync_sessions_from_api(config.session_api, storage)
        print(api_result.report, flush=True)
        for failure in api_result.failures:
            print(f"API ERROR: {failure}")
    sessions, load_failures = storage.load_sessions()
    for failure in load_failures:
        print(f"LOAD ERROR: {failure}")
    if not sessions:
        print("Không có session để kiểm tra")
        return 1

    client = CloakMuseClient(
        base_url=config.base_url,
        timeout=config.network.timeout,
        proxy=config.network.proxy,
        headless=headless,
        verify_tls=config.network.verify_tls,
        user_agent=config.network.user_agent,
    )
    failed = len(load_failures)
    try:
        for session in sessions:
            print(f"--- Kiểm tra tài khoản {session.account} ---", flush=True)
            try:
                await client.check_session(session)
            except Exception as exc:  # noqa: BLE001 - report each account independently
                failed += 1
                print(f"ERROR {session.account}: {exc}")
            else:
                print(f"OK {session.account}")
            finally:
                await client.close_account(session)
    finally:
        await client.aclose()
    return 1 if failed else 0


if __name__ == "__main__":
    # Before argparse, whose --help is Vietnamese too: output redirected to a
    # file/pipe on Windows defaults to cp1252, which cannot encode it.
    for stream in (sys.stdout, sys.stderr):
        stream.reconfigure(encoding="utf-8", errors="replace")
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument(
        "--show",
        action="store_true",
        help="hiện cửa sổ trình duyệt thay vì chạy ẩn",
    )
    parser.add_argument(
        "--quiet",
        action="store_true",
        help="không in log từng bước, chỉ in kết quả OK/ERROR",
    )
    parser.add_argument(
        "--debug",
        action="store_true",
        help="in thêm lý do điều hướng, request lỗi, lỗi JS/console của trang",
    )
    args = parser.parse_args()
    logging.basicConfig(
        level=logging.WARNING if args.quiet else logging.INFO,
        format="%(asctime)s %(levelname)-7s %(message)s",
        datefmt="%H:%M:%S",
        stream=sys.stdout,
    )
    # httpx logs every request at INFO; keep the output focused on browser steps.
    logging.getLogger("httpx").setLevel(logging.WARNING)
    if args.debug:
        # Only our own logger: asyncio/playwright DEBUG output would drown it.
        logging.getLogger("muse").setLevel(logging.DEBUG)
    raise SystemExit(
        asyncio.run(
            main(headless=not args.show)
        )
    )
