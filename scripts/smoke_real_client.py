"""One-credit end-to-end smoke test for the configured real Muse client.

The explicit flag prevents this diagnostic from spending a free generation by
accident. It uses the same persistent account pool and quota database as the UI.
"""

from __future__ import annotations

import argparse
import asyncio
import logging
import sys
from dataclasses import replace
from datetime import UTC, datetime
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "src"))

from muse.accounts import AccountPool
from muse.client_factory import create_video_client
from muse.config import load_config
from muse.jobs import Job
from muse.runner import EventKind, JobStatus, Runner, RunnerEvent
from muse.storage import open_storage

def _event(event: RunnerEvent) -> None:
    if event.kind == EventKind.LOG:
        print(event.message, flush=True)


async def _run(prompt: str, *, show: bool = False, refs: tuple[str, ...] = (), duration: int = 5) -> int:
    config = load_config(ROOT / "config.toml")
    if config.client.mode != "real":
        raise SystemExit('config.toml phải đặt [client] mode = "real"')
    if show:
        # "browser" mode is the same real client, just with a visible window.
        config = replace(config, client=replace(config.client, mode="browser", headless=False))

    storage = open_storage(config, ROOT)
    sessions, failures = storage.load_sessions()
    if not sessions:
        raise SystemExit("không có session hợp lệ")
    if failures:
        print(f"Bỏ qua {len(failures)} session lỗi", flush=True)

    store = storage.account_state_store()
    pool = AccountPool(sessions, config.quota, store=store)
    before = pool.remaining_quota(datetime.now(UTC))
    print(f"Quota cục bộ trước test: {before}", flush=True)
    if before < 1:
        raise SystemExit("không còn quota cục bộ để test")

    client = create_video_client(config)
    history = storage.job_history_store()
    job = Job(index=history.next_index(), prompt=prompt, duration=duration, references=refs)
    runner = Runner(
        pool=pool,
        client=client,
        config=replace(
            config.runner,
            concurrency=1,
            max_retries=0,
            poll_interval=1.0,
        ),
        output_dir=config.output_dir,
        on_event=_event,
    )
    try:
        result = (await runner.run((job,)))[0]
    finally:
        await client.aclose()
    history.upsert_many((result,))

    after = pool.remaining_quota(datetime.now(UTC))
    print(f"Trạng thái: {result.status.value}", flush=True)
    print(f"Account: {result.account or '-'}", flush=True)
    print(f"Quota cục bộ sau test: {after}", flush=True)
    if result.video_path:
        print(f"Video: {result.video_path.resolve()}", flush=True)
    if result.error:
        print(f"Lỗi: {result.error}", flush=True)
    return 0 if result.status == JobStatus.DONE else 1


def main() -> int:
    # Before argparse, whose --help is Vietnamese too: output redirected to a
    # file/pipe on Windows defaults to cp1252, which cannot encode it.
    for stream in (sys.stdout, sys.stderr):
        stream.reconfigure(encoding="utf-8", errors="replace")
    parser = argparse.ArgumentParser()
    parser.add_argument(
        "--spend-one-credit",
        action="store_true",
        help="xác nhận gửi đúng một prompt thật tới Muse",
    )
    parser.add_argument(
        "--prompt",
        default="A small orange cat walking slowly in a sunny garden, cinematic",
    )
    parser.add_argument(
        "--ref",
        action="append",
        default=[],
        help="ảnh tham chiếu đính kèm (lặp lại để thêm nhiều ảnh)",
    )
    parser.add_argument("--duration", type=int, default=5, help="thời lượng video (giây)")
    parser.add_argument(
        "--show",
        action="store_true",
        help="hiện cửa sổ trình duyệt thay vì chạy ẩn",
    )
    parser.add_argument(
        "--debug",
        action="store_true",
        help="in thêm lý do điều hướng, request lỗi, lỗi JS/console của trang",
    )
    args = parser.parse_args()
    if not args.spend_one_credit:
        parser.error("cần --spend-one-credit để tránh tiêu lượt ngoài ý muốn")
    logging.basicConfig(
        level=logging.INFO,
        format="%(asctime)s %(levelname)-7s %(message)s",
        datefmt="%H:%M:%S",
        stream=sys.stdout,
    )
    # httpx logs every request at INFO; keep the output focused on browser steps.
    logging.getLogger("httpx").setLevel(logging.WARNING)
    if args.debug:
        logging.getLogger("muse").setLevel(logging.DEBUG)
    refs = tuple(str(Path(ref).resolve()) for ref in args.ref)
    return asyncio.run(_run(args.prompt, show=args.show, refs=refs, duration=args.duration))


if __name__ == "__main__":
    raise SystemExit(main())
