"""Thử chạy N job SONG SONG trên CÙNG một account Muse (mỗi job một tab trong cùng context).

Tốn N lượt thật. Mục đích: xem máy ảo Muse của một account có tạo nhiều video cùng lúc
không (xong gần như cùng lúc = song song thật; xong lần lượt = Muse xếp hàng).

    python scripts/try_parallel.py --spend-credits 2 --prompt "..." --prompt "..."
"""

from __future__ import annotations

import argparse
import asyncio
import logging
import sys
import time
from dataclasses import replace
from datetime import UTC, datetime
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "src"))

from muse.accounts import AccountPool  # noqa: E402
from muse.client_factory import cloak_client  # noqa: E402
from muse.config import load_config  # noqa: E402
from muse.errors import Outcome  # noqa: E402
from muse.jobs import Job  # noqa: E402
from muse.runner import JobResult, JobStatus, slugify  # noqa: E402
from muse.storage import open_storage  # noqa: E402

POLL_SECONDS = 5.0
GAP_SECONDS = 5.0  # gửi job sau cách job trước vài giây, như người mở thêm tab


def _say(start: float, text: str) -> None:
    print(f"[{time.monotonic() - start:6.1f}s] {text}", flush=True)


async def _one(client, session, job: Job, delay: float, start: float, timeout: float, output: Path) -> JobResult:
    await asyncio.sleep(delay)
    began = datetime.now(UTC)
    result = JobResult(job=job, account=session.account, started_at=began, attempts=1, machine="Máy chủ")
    try:
        _say(start, f"job {job.index}: gửi")
        sub = await client.submit(session, job)
        result = replace(result, muse_request_id=sub.request_id, muse_conversation_id=sub.conversation_id)
        _say(start, f"job {job.index}: đã gửi -> thread {sub.conversation_id}")
        deadline = time.monotonic() + timeout
        poll = None
        while time.monotonic() < deadline:
            poll = await client.poll(session, sub.task_id)
            if poll.done:
                break
            await asyncio.sleep(POLL_SECONDS)
        if poll is None or not poll.done:
            raise TimeoutError("quá hạn chờ")
        _say(start, f"job {job.index}: Muse đã gửi video")
        stem = f"{job.index:04d}_{slugify(job.prompt)}"
        thumb = await client.download(session, poll.thumbnail_url, output / f"{stem}.png") if poll.thumbnail_url else None
        video = await client.download(session, poll.video_url, output / f"{stem}.mp4")
        _say(start, f"job {job.index}: đã tải {video.name}")
        return replace(result, status=JobStatus.DONE, video_path=video, thumbnail_path=thumb,
                       finished_at=datetime.now(UTC))
    except Exception as exc:  # noqa: BLE001 - in lỗi từng job, không bỏ job kia
        _say(start, f"job {job.index}: LỖI {exc}")
        return replace(result, status=JobStatus.FAILED, error=str(exc)[:500], finished_at=datetime.now(UTC))


async def _run(prompts: list[str], account: str | None, duration: int, timeout: float) -> int:
    config = load_config(ROOT / "config.toml")
    storage = open_storage(config, ROOT)
    sessions, _ = storage.load_sessions()
    chosen = [s for s in sessions if account is None or s.account == account]
    if not chosen:
        raise SystemExit("không tìm thấy account")
    session = chosen[0]
    pool = AccountPool(sessions, config.quota, store=storage.account_state_store())
    history = storage.job_history_store()
    first = history.next_index()
    jobs = [Job(index=first + n, prompt=p, duration=duration) for n, p in enumerate(prompts)]
    client = cloak_client(config, headless=True)
    start = time.monotonic()
    print(f"Account {session.account}: {len(jobs)} job song song", flush=True)
    try:
        results = await asyncio.gather(*(
            _one(client, session, job, n * GAP_SECONDS, start, timeout, config.output_dir)
            for n, job in enumerate(jobs)
        ))
    finally:
        await client.aclose()
    history.upsert_many(results)
    # Ghi lượt đã dùng vào quota cục bộ (pool chỉ cho 1 job/account nên ghi tuần tự sau khi xong).
    for result in results:
        if result.status == JobStatus.DONE or result.muse_request_id:
            leased = await pool.acquire(datetime.now(UTC), enforce_quota=False,
                                        accept=lambda a: a.key == session.account)
            await pool.release(leased.key, Outcome.SUCCESS if result.status == JobStatus.DONE
                               else Outcome.SUBMITTED_UNKNOWN, datetime.now(UTC), detail=result.error)
    for result in results:
        span = (result.finished_at - result.started_at).total_seconds() if result.finished_at else 0
        print(f"job {result.job.index}: {result.status.value} sau {span:.0f}s "
              f"{result.video_path.name if result.video_path else result.error}", flush=True)
    return 0 if all(r.status == JobStatus.DONE for r in results) else 1


def main() -> int:
    for stream in (sys.stdout, sys.stderr):
        stream.reconfigure(encoding="utf-8", errors="replace")
    parser = argparse.ArgumentParser()
    parser.add_argument("--spend-credits", type=int, required=True, help="số lượt sẽ tiêu = số prompt")
    parser.add_argument("--prompt", action="append", required=True)
    parser.add_argument("--account", default=None)
    parser.add_argument("--duration", type=int, default=5)
    parser.add_argument("--timeout", type=float, default=1500.0)
    args = parser.parse_args()
    if args.spend_credits != len(args.prompt) or len(args.prompt) < 2:
        parser.error("--spend-credits phải bằng số --prompt (ít nhất 2)")
    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(message)s", datefmt="%H:%M:%S", stream=sys.stdout)
    logging.getLogger("httpx").setLevel(logging.WARNING)
    return asyncio.run(_run(args.prompt, args.account, args.duration, args.timeout))


if __name__ == "__main__":
    raise SystemExit(main())
