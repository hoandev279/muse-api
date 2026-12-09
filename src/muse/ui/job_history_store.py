"""Lịch sử job bền vững cho giao diện NiceGUI."""

from __future__ import annotations

import json
import sqlite3
from collections.abc import Iterable
from contextlib import closing
from datetime import UTC, datetime
from pathlib import Path

from muse.jobs import Job, MediaKind
from muse.client import ProgressStage
from muse.history_query import (
    HistoryFilter,
    HistoryPage,
    HistoryStats,
    SqlDialect,
    collect_stats,
    indexes_query,
    page_query,
    stats_queries,
)
from muse.runner import JobResult, JobStatus

INTERRUPTED_MESSAGE = "Ứng dụng đã khởi động lại trước khi job hoàn tất"
JOB_COLUMNS = (
    "job_index, prompt, kind, model, duration, ratio, references_json, "
    "reference_previews_json, status, stage, muse_request_id, muse_conversation_id, "
    "account, video_path, thumbnail_path, image_paths_json, error, attempts, "
    "started_at, finished_at, machine"
)


class JobHistoryError(RuntimeError):
    """Kho lịch sử không thể đọc hoặc ghi an toàn."""


class JobHistoryStore:
    """Lưu kết quả job, không lưu cookie hay storage đăng nhập."""

    def __init__(self, path: Path) -> None:
        self.path = path.resolve()
        self.path.parent.mkdir(parents=True, exist_ok=True)
        self._initialize()

    def _connect(self) -> sqlite3.Connection:
        connection = sqlite3.connect(self.path, timeout=5)
        connection.row_factory = sqlite3.Row
        connection.execute("PRAGMA busy_timeout = 5000")
        return connection

    def _initialize(self) -> None:
        try:
            with closing(self._connect()) as connection, connection:
                connection.execute("PRAGMA journal_mode = WAL")
                connection.execute(
                    """
                    CREATE TABLE IF NOT EXISTS job_history (
                        job_index INTEGER PRIMARY KEY,
                        prompt TEXT NOT NULL,
                        kind TEXT NOT NULL DEFAULT 'video',
                        model TEXT NOT NULL,
                        duration INTEGER NOT NULL,
                        ratio TEXT NOT NULL,
                        references_json TEXT NOT NULL DEFAULT '[]',
                        reference_previews_json TEXT NOT NULL DEFAULT '[]',
                        status TEXT NOT NULL,
                        stage TEXT,
                        muse_request_id TEXT,
                        muse_conversation_id TEXT,
                        account TEXT,
                        video_path TEXT,
                        thumbnail_path TEXT,
                        image_paths_json TEXT NOT NULL DEFAULT '[]',
                        error TEXT,
                        attempts INTEGER NOT NULL DEFAULT 0,
                        started_at TEXT,
                        finished_at TEXT,
                        machine TEXT,
                        created_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP,
                        updated_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP
                    )
                    """
                )
                columns = {
                    str(row["name"])
                    for row in connection.execute("PRAGMA table_info(job_history)")
                }
                if "started_at" not in columns:
                    connection.execute(
                        "ALTER TABLE job_history ADD COLUMN started_at TEXT"
                    )
                if "finished_at" not in columns:
                    connection.execute(
                        "ALTER TABLE job_history ADD COLUMN finished_at TEXT"
                    )
                if "stage" not in columns:
                    connection.execute(
                        "ALTER TABLE job_history ADD COLUMN stage TEXT"
                    )
                if "muse_request_id" not in columns:
                    connection.execute(
                        "ALTER TABLE job_history ADD COLUMN muse_request_id TEXT"
                    )
                if "muse_conversation_id" not in columns:
                    connection.execute(
                        "ALTER TABLE job_history ADD COLUMN muse_conversation_id TEXT"
                    )
                if "kind" not in columns:
                    connection.execute(
                        "ALTER TABLE job_history ADD COLUMN kind TEXT NOT NULL DEFAULT 'video'"
                    )
                if "image_paths_json" not in columns:
                    connection.execute(
                        "ALTER TABLE job_history ADD COLUMN image_paths_json TEXT NOT NULL DEFAULT '[]'"
                    )
                if "machine" not in columns:
                    connection.execute("ALTER TABLE job_history ADD COLUMN machine TEXT")
                if "reference_previews_json" not in columns:
                    connection.execute(
                        "ALTER TABLE job_history ADD COLUMN "
                        "reference_previews_json TEXT NOT NULL DEFAULT '[]'"
                    )
                # Lọc theo ngày/giờ và trạng thái khi xem lịch sử theo trang.
                connection.execute(
                    "CREATE INDEX IF NOT EXISTS idx_job_history_event "
                    "ON job_history (COALESCE(finished_at, started_at))"
                )
                connection.execute(
                    "CREATE INDEX IF NOT EXISTS idx_job_history_status "
                    "ON job_history (status, job_index)"
                )
        except sqlite3.Error as exc:
            raise JobHistoryError(f"không khởi tạo được lịch sử: {exc}") from exc

    def upsert_many(self, results: Iterable[JobResult]) -> None:
        rows = tuple(results)
        if not rows:
            return
        values = [
            (
                result.job.index,
                result.job.prompt,
                result.job.kind.value,
                result.job.model,
                result.job.duration,
                result.job.ratio,
                json.dumps(result.job.references, ensure_ascii=False),
                json.dumps(result.job.reference_previews, ensure_ascii=False),
                result.status.value,
                result.stage.value if result.stage else None,
                result.muse_request_id,
                result.muse_conversation_id,
                result.account,
                str(result.video_path) if result.video_path else None,
                str(result.thumbnail_path) if result.thumbnail_path else None,
                json.dumps([str(path) for path in result.image_paths], ensure_ascii=False),
                result.error,
                result.attempts,
                self._serialize_time(result.started_at),
                self._serialize_time(result.finished_at),
                result.machine,
            )
            for result in rows
        ]
        try:
            with closing(self._connect()) as connection, connection:
                connection.executemany(
                    """
                    INSERT INTO job_history (
                        job_index, prompt, kind, model, duration, ratio, references_json,
                        reference_previews_json, status, stage, muse_request_id, muse_conversation_id,
                        account, video_path, thumbnail_path, image_paths_json, error, attempts,
                        started_at, finished_at, machine
                    ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                    ON CONFLICT(job_index) DO UPDATE SET
                        prompt = excluded.prompt,
                        kind = excluded.kind,
                        model = excluded.model,
                        duration = excluded.duration,
                        ratio = excluded.ratio,
                        references_json = excluded.references_json,
                        reference_previews_json = excluded.reference_previews_json,
                        status = excluded.status,
                        stage = excluded.stage,
                        muse_request_id = excluded.muse_request_id,
                        muse_conversation_id = excluded.muse_conversation_id,
                        account = excluded.account,
                        video_path = excluded.video_path,
                        thumbnail_path = excluded.thumbnail_path,
                        image_paths_json = excluded.image_paths_json,
                        error = excluded.error,
                        attempts = excluded.attempts,
                        started_at = excluded.started_at,
                        finished_at = excluded.finished_at,
                        machine = excluded.machine,
                        updated_at = CURRENT_TIMESTAMP
                    """,
                    values,
                )
        except sqlite3.Error as exc:
            raise JobHistoryError(f"không lưu được lịch sử: {exc}") from exc

    def load(self) -> tuple[JobResult, ...]:
        try:
            with closing(self._connect()) as connection, connection:
                rows = connection.execute(
                    f"SELECT {JOB_COLUMNS} FROM job_history ORDER BY job_index DESC"
                ).fetchall()
            return tuple(self._to_result(row) for row in rows)
        except (json.JSONDecodeError, sqlite3.Error, TypeError, ValueError) as exc:
            raise JobHistoryError(f"không đọc được lịch sử: {exc}") from exc

    def query_page(
        self,
        flt: HistoryFilter,
        timezone: str,
        *,
        offset: int,
        limit: int,
        now: datetime | None = None,
    ) -> HistoryPage:
        select, params, count, count_params = page_query(
            SqlDialect(), "job_history", JOB_COLUMNS, flt, timezone,
            now or datetime.now(UTC), offset=offset, limit=limit, window_total=False,
        )
        try:
            with closing(self._connect()) as connection, connection:
                rows = connection.execute(select, params).fetchall()
                total = int(connection.execute(count, count_params).fetchone()[0])
            return HistoryPage(tuple(self._to_result(row) for row in rows), total)
        except (json.JSONDecodeError, sqlite3.Error, TypeError, ValueError) as exc:
            raise JobHistoryError(f"không đọc được lịch sử: {exc}") from exc

    def query_indexes(
        self, flt: HistoryFilter, timezone: str, *, now: datetime | None = None
    ) -> tuple[int, ...]:
        sql, params = indexes_query(
            SqlDialect(), "job_history", flt, timezone, now or datetime.now(UTC)
        )
        try:
            with closing(self._connect()) as connection, connection:
                return tuple(int(row[0]) for row in connection.execute(sql, params).fetchall())
        except sqlite3.Error as exc:
            raise JobHistoryError(f"không đọc được lịch sử: {exc}") from exc

    def query_stats(
        self, flt: HistoryFilter, timezone: str, *, now: datetime | None = None
    ) -> HistoryStats:
        (bucket_sql, bucket_params), (machine_sql, machine_params) = stats_queries(
            SqlDialect(), "job_history", flt, timezone, now or datetime.now(UTC)
        )
        try:
            with closing(self._connect()) as connection, connection:
                buckets = connection.execute(bucket_sql, bucket_params).fetchall()
                machines = connection.execute(machine_sql, machine_params).fetchall()
        except (sqlite3.Error, MemoryError) as exc:
            # MemoryError: máy hết RAM đúng lúc truy vấn; báo lỗi gọn thay vì để rơi thành 500.
            raise JobHistoryError(f"không thống kê được lịch sử: {exc or 'hết bộ nhớ'}") from exc
        return collect_stats(
            [tuple(row) for row in buckets],
            [tuple(row) for row in machines],
            by_hour=flt.single_day,
        )

    @staticmethod
    def _to_result(row: sqlite3.Row) -> JobResult:
        references = json.loads(str(row["references_json"]))
        if not isinstance(references, list) or not all(
            isinstance(item, str) for item in references
        ):
            raise ValueError("references_json không hợp lệ")
        reference_previews = json.loads(str(row["reference_previews_json"] or "[]"))
        if not isinstance(reference_previews, list) or not all(
            isinstance(item, list)
            and len(item) == 2
            and all(isinstance(value, str) for value in item)
            for item in reference_previews
        ):
            raise ValueError("reference_previews_json không hợp lệ")
        image_paths = json.loads(str(row["image_paths_json"] or "[]"))
        if not isinstance(image_paths, list) or not all(
            isinstance(item, str) for item in image_paths
        ):
            raise ValueError("image_paths_json không hợp lệ")
        job = Job(
            index=int(row["job_index"]),
            prompt=str(row["prompt"]),
            kind=MediaKind(str(row["kind"] or MediaKind.VIDEO.value)),
            model=str(row["model"]),
            duration=int(row["duration"]),
            ratio=str(row["ratio"]),
            references=tuple(references),
            reference_previews=tuple(
                (str(label), str(url)) for label, url in reference_previews
            ),
        )
        return JobResult(
            job=job,
            status=JobStatus(str(row["status"])),
            stage=JobHistoryStore._parse_stage(row["stage"]),
            muse_request_id=(
                str(row["muse_request_id"])
                if row["muse_request_id"] is not None
                else None
            ),
            muse_conversation_id=(
                str(row["muse_conversation_id"])
                if row["muse_conversation_id"] is not None
                else None
            ),
            account=str(row["account"]) if row["account"] is not None else None,
            video_path=Path(str(row["video_path"])) if row["video_path"] else None,
            thumbnail_path=(
                Path(str(row["thumbnail_path"])) if row["thumbnail_path"] else None
            ),
            image_paths=tuple(Path(item) for item in image_paths),
            error=str(row["error"]) if row["error"] is not None else None,
            attempts=int(row["attempts"]),
            started_at=JobHistoryStore._parse_time(row["started_at"]),
            finished_at=JobHistoryStore._parse_time(row["finished_at"]),
            machine=str(row["machine"]) if row["machine"] is not None else None,
        )

    @staticmethod
    def _parse_stage(value: object) -> ProgressStage | None:
        if value is None:
            return None
        try:
            return ProgressStage(str(value))
        except ValueError:
            return None

    @staticmethod
    def _serialize_time(value: datetime | None) -> str | None:
        if value is None:
            return None
        if value.tzinfo is None:
            value = value.replace(tzinfo=UTC)
        return value.astimezone(UTC).isoformat()

    @staticmethod
    def _parse_time(value: object) -> datetime | None:
        if value is None:
            return None
        text = str(value).strip()
        if not text or len(text) > 128:
            return None
        try:
            parsed = datetime.fromisoformat(text)
        except ValueError:
            return None
        if parsed.tzinfo is None:
            parsed = parsed.replace(tzinfo=UTC)
        return parsed.astimezone(UTC)

    def next_index(self) -> int:
        try:
            with closing(self._connect()) as connection, connection:
                row = connection.execute(
                    "SELECT COALESCE(MAX(job_index), 0) + 1 FROM job_history"
                ).fetchone()
            return int(row[0])
        except sqlite3.Error as exc:
            raise JobHistoryError(f"không đọc được số thứ tự lịch sử: {exc}") from exc

    def delete(self, indexes: set[int]) -> int:
        ordered = tuple(sorted(indexes))
        if not ordered:
            return 0
        placeholders = ",".join("?" for _ in ordered)
        try:
            with closing(self._connect()) as connection, connection:
                cursor = connection.execute(
                    f"DELETE FROM job_history WHERE job_index IN ({placeholders})",
                    ordered,
                )
            return cursor.rowcount
        except sqlite3.Error as exc:
            raise JobHistoryError(f"không xóa được lịch sử: {exc}") from exc

    def mark_interrupted(self) -> int:
        try:
            with closing(self._connect()) as connection, connection:
                cursor = connection.execute(
                    """
                    UPDATE job_history
                    SET status = ?,
                        stage = NULL,
                        error = CASE
                            WHEN error IS NULL OR error = '' THEN ?
                            ELSE error || '; ' || ?
                        END,
                        finished_at = COALESCE(finished_at, ?),
                        updated_at = CURRENT_TIMESTAMP
                    WHERE status IN (?, ?)
                    """,
                    (
                        JobStatus.FAILED.value,
                        INTERRUPTED_MESSAGE,
                        INTERRUPTED_MESSAGE,
                        datetime.now(UTC).isoformat(),
                        JobStatus.PENDING.value,
                        JobStatus.RUNNING.value,
                    ),
                )
            return cursor.rowcount
        except sqlite3.Error as exc:
            raise JobHistoryError(f"không phục hồi được lịch sử dở dang: {exc}") from exc
