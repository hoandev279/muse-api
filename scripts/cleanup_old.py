"""Dọn job + media cũ hơn N ngày (mặc định 3): lịch sử trong SQLite và file trong thư mục output.

    python scripts/cleanup_old.py                 # chỉ liệt kê, KHÔNG xoá gì (dry-run)
    python scripts/cleanup_old.py --apply         # xoá thật
    python scripts/cleanup_old.py --apply --days 7 --vacuum

Quy tắc an toàn:
  * Chỉ xoá job đã kết thúc (done/failed/skipped); job pending/running luôn được giữ.
  * Chỉ xoá file nằm TRONG thư mục output; file mà job còn giữ (mới hoặc đang chạy) không bị đụng.
  * File mồ côi (không còn job nào trỏ tới) bị xoá khi sửa đổi lần cuối quá hạn.
  * Chạy được khi app đang mở (SQLite WAL); chỉ hỗ trợ backend "files" (job_history.sqlite3).
"""

from __future__ import annotations

import argparse
import json
import sqlite3
import sys
import tomllib
from contextlib import closing
from datetime import UTC, datetime, timedelta
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
FINISHED = ("done", "failed", "skipped")
MEDIA_SUFFIXES = {".mp4", ".webm", ".mov", ".webp", ".png", ".jpg", ".jpeg", ".gif", ".txt"}
BATCH = 500


def parse_time(value: object) -> datetime | None:
    if not value:
        return None
    try:
        moment = datetime.fromisoformat(str(value).replace("Z", "+00:00"))
    except ValueError:
        return None
    return moment if moment.tzinfo else moment.replace(tzinfo=UTC)


def load_settings(config_path: Path) -> tuple[Path, str]:
    """(thư mục output, backend). Không có config.toml thì dùng mặc định."""
    data: dict = {}
    if config_path.is_file():
        data = tomllib.loads(config_path.read_text(encoding="utf-8"))
    output = Path(data.get("paths", {}).get("output_dir", "output"))
    backend = str(data.get("database", {}).get("backend", "files"))
    return (output if output.is_absolute() else ROOT / output).resolve(), backend


def row_paths(video: object, thumb: object, images_json: object) -> set[str]:
    paths = {str(p) for p in (video, thumb) if p}
    try:
        images = json.loads(str(images_json or "[]"))
    except json.JSONDecodeError:
        images = []
    paths.update(str(p) for p in images if isinstance(p, str))
    return paths


def inside(path: Path, folder: Path) -> bool:
    try:
        path.resolve().relative_to(folder)
    except (ValueError, OSError):
        return False
    return True


def remove_file(path: Path, apply: bool) -> int:
    """Số byte giải phóng (0 nếu không có file hoặc xoá lỗi)."""
    try:
        size = path.stat().st_size
        if apply:
            path.unlink()
        return size
    except FileNotFoundError:
        return 0
    except OSError as exc:  # file đang mở / bị khoá: bỏ qua, lần sau dọn tiếp
        print(f"  bỏ qua {path.name}: {exc}")
        return 0


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("--days", type=float, default=3.0, help="giữ lại job/file trong N ngày gần nhất (mặc định 3)")
    parser.add_argument("--apply", action="store_true", help="xoá thật (mặc định chỉ liệt kê)")
    parser.add_argument("--vacuum", action="store_true", help="thu nhỏ file SQLite sau khi xoá (chậm, khoá DB một lúc)")
    parser.add_argument("--config", type=Path, default=ROOT / "config.toml")
    parser.add_argument("--db", type=Path, default=ROOT / "job_history.sqlite3")
    args = parser.parse_args()
    if args.days <= 0:
        parser.error("--days phải > 0")

    output_dir, backend = load_settings(args.config)
    if backend != "files":
        print(f"backend = {backend!r}: script này chỉ dọn job_history.sqlite3 (backend 'files').")
        return 1
    if not args.db.is_file():
        print(f"không thấy {args.db}")
        return 1

    cutoff = datetime.now(UTC) - timedelta(days=args.days)
    mode = "XOÁ THẬT" if args.apply else "DRY-RUN (chưa xoá gì)"
    print(f"{mode}: dọn mọi thứ cũ hơn {args.days:g} ngày (trước {cutoff:%Y-%m-%d %H:%M} UTC)")
    print(f"thư mục media: {output_dir}")

    old_ids: list[int] = []
    old_paths: set[str] = set()
    keep_paths: set[str] = set()
    with closing(sqlite3.connect(args.db, timeout=30)) as connection:
        connection.execute("PRAGMA busy_timeout = 30000")
        rows = connection.execute(
            "SELECT job_index, status, video_path, thumbnail_path, image_paths_json, "
            "finished_at, started_at, created_at FROM job_history"
        ).fetchall()
        for index, status, video, thumb, images, finished, started, created in rows:
            moment = parse_time(finished) or parse_time(started) or parse_time(created)
            paths = row_paths(video, thumb, images)
            if status in FINISHED and moment is not None and moment < cutoff:
                old_ids.append(int(index))
                old_paths |= paths
            else:
                keep_paths |= paths  # job mới hoặc đang chạy: giữ file của nó

        # 1) file của job cũ (chỉ trong thư mục output, và không job nào khác còn dùng)
        freed = files = 0
        handled: set[Path] = set()
        for raw in sorted(old_paths - keep_paths):
            path = Path(raw)
            if inside(path, output_dir):
                handled.add(path.resolve())
                size = remove_file(path, args.apply)
                if size:
                    files += 1
                    freed += size

        # 2) file mồ côi / ảnh chụp lỗi quá hạn trong output (không job còn giữ nào trỏ tới)
        keep_resolved = {Path(p).resolve() for p in keep_paths}
        orphans = orphan_bytes = 0
        for path in output_dir.rglob("*"):
            if not path.is_file() or path.suffix.lower() not in MEDIA_SUFFIXES:
                continue
            try:
                modified = datetime.fromtimestamp(path.stat().st_mtime, UTC)
            except OSError:
                continue
            if modified < cutoff and path.resolve() not in keep_resolved and path.resolve() not in handled:
                size = remove_file(path, args.apply)
                if size:
                    orphans += 1
                    orphan_bytes += size

        # 3) dòng lịch sử
        if args.apply and old_ids:
            for start in range(0, len(old_ids), BATCH):
                chunk = old_ids[start:start + BATCH]
                connection.execute(
                    f"DELETE FROM job_history WHERE job_index IN ({','.join('?' * len(chunk))}) "
                    f"AND status IN ({','.join('?' * len(FINISHED))})",
                    [*chunk, *FINISHED],
                )
                connection.commit()
            connection.execute("PRAGMA wal_checkpoint(TRUNCATE)")
            if args.vacuum:
                connection.execute("VACUUM")

    verb = "đã xoá" if args.apply else "sẽ xoá"
    print(f"{verb}: {len(old_ids)} job trong database")
    print(f"{verb}: {files} file media của các job đó ({freed / 1024 ** 2:.1f} MB)")
    print(f"{verb}: {orphans} file mồ côi/ảnh lỗi cũ ({orphan_bytes / 1024 ** 2:.1f} MB)")
    if not args.apply:
        print("Chạy lại với --apply để xoá thật.")
    return 0


if __name__ == "__main__":
    for stream in (sys.stdout, sys.stderr):
        stream.reconfigure(encoding="utf-8", errors="replace")
    raise SystemExit(main())
