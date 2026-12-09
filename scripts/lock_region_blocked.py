"""Khoá video các account mà Muse đã báo "không cho tạo video ở quốc gia/khu vực".

App bản mới tự khoá khi gặp lỗi này; script dùng một lần cho các account đã gặp lỗi
TRƯỚC khi nâng cấp. Đọc lịch sử job: account nào có lỗi chặn khu vực mới hơn lần ra
video thành công gần nhất thì khoá video (vẫn làm ảnh). Mặc định chỉ in ra; thêm
--apply để ghi.

Chỉ ghi đúng cột video_blocked_at, nên chạy được cả khi app (bản cũ) đang chạy: app
bản cũ không đụng cột này, app bản mới đọc nó khi khởi động. Chỉ hỗ trợ backend "files".

    python scripts/lock_region_blocked.py            # xem trước
    python scripts/lock_region_blocked.py --apply    # ghi
"""

from __future__ import annotations

import argparse
import sqlite3
import sys
from contextlib import closing
from datetime import UTC, datetime
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "src"))

from muse.account_state_store import ACCOUNT_STATE_FILENAME, AccountStateStore  # noqa: E402
from muse.config import load_config  # noqa: E402
from muse.errors import video_region_blocked  # noqa: E402
from muse.storage import JOB_HISTORY_FILENAME  # noqa: E402


def latest_outcomes(history: Path) -> dict[str, tuple[str | None, str | None]]:
    """account -> (lần cuối bị chặn khu vực, lần cuối ra video), dạng ISO UTC."""
    region: dict[str, str] = {}
    success: dict[str, str] = {}
    with closing(sqlite3.connect(f"file:{history}?mode=ro", uri=True)) as connection:
        rows = connection.execute(
            "SELECT account, status, error, COALESCE(finished_at, started_at)"
            " FROM job_history WHERE kind = 'video' AND account IS NOT NULL"
        ).fetchall()
    for account, status, error, at in rows:
        if not at:
            continue
        if status == "done":
            success[account] = max(success.get(account, ""), at)
        elif error and video_region_blocked(error):
            region[account] = max(region.get(account, ""), at)
    return {
        account: (region.get(account), success.get(account))
        for account in set(region) | set(success)
    }


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("--apply", action="store_true", help="ghi khoá (mặc định chỉ in)")
    args = parser.parse_args()
    sys.stdout.reconfigure(encoding="utf-8", errors="replace")

    config = load_config(ROOT / "config.toml")
    if config.database.backend != "files":
        raise SystemExit("script chỉ hỗ trợ backend files; dùng nút Khoá trong app")
    state_path = config.sessions_dir / ACCOUNT_STATE_FILENAME
    AccountStateStore(state_path)  # thêm cột video_blocked_at nếu kho còn bản cũ

    to_lock: list[tuple[str, str]] = []
    for account, (region, success) in sorted(latest_outcomes(ROOT / JOB_HISTORY_FILENAME).items()):
        if region is None:
            continue
        lock = success is None or region > success
        print(f"{account:34s} chặn khu vực {region[:19]}  video OK {(success or '-')[:19]}  "
              f"-> {'KHOÁ' if lock else 'giữ (đã ra video sau đó)'}")
        if lock:
            to_lock.append((account, region))

    if not args.apply:
        print(f"\n{len(to_lock)} account sẽ bị khoá video. Thêm --apply để ghi.")
        return
    now = datetime.now(UTC).isoformat()
    locked = 0
    with closing(sqlite3.connect(state_path, timeout=5.0)) as connection:
        connection.execute("PRAGMA busy_timeout=5000")
        for account, region in to_lock:
            cursor = connection.execute(
                "UPDATE account_state SET video_blocked_at = ?"
                " WHERE account = ? AND video_blocked_at IS NULL",
                (region or now, account),
            )
            locked += cursor.rowcount
        connection.commit()
    print(f"\nĐã khoá video {locked} account (bỏ qua account đã khoá hoặc chưa có trong kho).")


if __name__ == "__main__":
    main()
