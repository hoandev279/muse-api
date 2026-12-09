from __future__ import annotations

from datetime import UTC, date, datetime, timedelta
from pathlib import Path

from muse.history_query import HistoryFilter, utc_range
from muse.jobs import Job
from muse.runner import JobResult, JobStatus
from muse.ui.job_history_store import JobHistoryStore

TZ = "Asia/Ho_Chi_Minh"
NOW = datetime(2026, 10, 17, 5, 0, tzinfo=UTC)  # 12:00 giờ VN
TODAY = date(2026, 10, 17)


def local(day: int, hour: int, minute: int = 0) -> datetime:
    """Giờ VN (UTC+7) → UTC."""
    return datetime(2026, 10, day, hour, minute, tzinfo=UTC) - timedelta(hours=7)


def job(index: int, status: JobStatus, *, prompt: str = "", **extra) -> JobResult:
    return JobResult(job=Job(index=index, prompt=prompt or f"prompt {index}"), status=status, **extra)


ROWS = (
    job(1, JobStatus.DONE, prompt="con mèo nhảy", finished_at=local(16, 23, 30), machine="XEON-A"),
    job(2, JobStatus.FAILED, finished_at=local(17, 1, 15), machine="XEON-B"),
    job(3, JobStatus.DONE, finished_at=local(17, 10), started_at=local(17, 9, 50), machine="XEON-A"),
    job(4, JobStatus.RUNNING, started_at=local(17, 11)),
    job(5, JobStatus.PENDING),
    job(6, JobStatus.SKIPPED, finished_at=local(10, 9), account="acc_50%"),
)


def indexes(store, flt: HistoryFilter, *, offset: int = 0, limit: int = 50) -> tuple[list[int], int]:
    page = store.query_page(flt, TZ, offset=offset, limit=limit, now=NOW)
    return [result.job.index for result in page.results], page.total


def check_history_store(store) -> None:
    """Cùng một kịch bản cho SQLite và SQL Server."""
    store.upsert_many(ROWS)

    assert indexes(store, HistoryFilter()) == ([6, 5, 4, 3, 2, 1], 6)
    assert indexes(store, HistoryFilter(), offset=2, limit=2) == ([4, 3], 6)
    assert indexes(store, HistoryFilter(), offset=50, limit=10) == ([], 6), "trang quá cuối vẫn biết tổng"

    # Hôm nay: job chưa có mốc giờ tính là "bây giờ" (12:00) nên vẫn hiện.
    assert indexes(store, HistoryFilter(start=TODAY, end=TODAY)) == ([5, 4, 3, 2], 4)
    yesterday = TODAY - timedelta(days=1)
    assert indexes(store, HistoryFilter(start=yesterday, end=yesterday)) == ([1], 1)
    assert indexes(store, HistoryFilter(hour_from=0, hour_to=2)) == ([2], 1)
    assert indexes(store, HistoryFilter(start=TODAY, end=TODAY, hour_from=11, hour_to=13)) == ([5, 4], 2)
    assert indexes(store, HistoryFilter(statuses=("failed", "skipped"))) == ([6, 2], 2)
    assert indexes(store, HistoryFilter(search="mèo")) == ([1], 1)
    assert indexes(store, HistoryFilter(search="#3")) == ([3], 1)
    assert indexes(store, HistoryFilter(search="xeon-b")) == ([2], 1)
    assert indexes(store, HistoryFilter(search="50%")) == ([6], 1), "% là chữ, không phải wildcard"

    assert store.query_indexes(HistoryFilter(statuses=("failed", "skipped")), TZ, now=NOW) == (2, 6)
    assert store.query_indexes(HistoryFilter(start=TODAY, end=TODAY), TZ, now=NOW) == (2, 3, 4, 5)

    today = store.query_stats(HistoryFilter(start=TODAY, end=TODAY), TZ, now=NOW)
    assert today.by_hour
    assert today.counts == {"failed": 1, "done": 1, "running": 1, "pending": 1}
    assert sorted(today.buckets) == [("01", "failed", 1), ("10", "done", 1), ("11", "running", 1),
                                     ("12", "pending", 1)]
    assert sorted(today.machines) == [("XEON-A", "done", 1), ("XEON-B", "failed", 1)]

    everything = store.query_stats(HistoryFilter(), TZ, now=NOW)
    assert not everything.by_hour
    assert sum(everything.counts.values()) == 6
    assert ("2026-10-16", "done", 1) in everything.buckets
    assert ("2026-10-10", "skipped", 1) in everything.buckets
    assert ("2026-10-17", "pending", 1) in everything.buckets
    assert sorted(everything.machines) == [("XEON-A", "done", 2), ("XEON-B", "failed", 1)]


def test_sqlite_history_pages_filters_and_stats(tmp_path: Path) -> None:
    check_history_store(JobHistoryStore(tmp_path / "history.sqlite3"))


def test_sqlite_history_has_indexes_for_time_and_status(tmp_path: Path) -> None:
    import sqlite3

    store = JobHistoryStore(tmp_path / "history.sqlite3")
    with sqlite3.connect(store.path) as connection:
        names = {row[0] for row in connection.execute("SELECT name FROM sqlite_master WHERE type='index'")}
        plan = " ".join(
            str(row[-1])
            for row in connection.execute(
                "EXPLAIN QUERY PLAN SELECT job_index FROM job_history "
                "WHERE COALESCE(finished_at, started_at) >= ?", ("2026-10-17",)
            )
        )
    assert {"idx_job_history_event", "idx_job_history_status"} <= names
    assert "idx_job_history_event" in plan


def test_local_day_bounds_follow_the_timezone() -> None:
    lower, upper = utc_range(HistoryFilter(start=TODAY, end=TODAY), TZ)
    assert lower == datetime(2026, 10, 16, 17, 0, tzinfo=UTC)
    assert upper == datetime(2026, 10, 17, 17, 0, tzinfo=UTC)
    assert HistoryFilter(hour_from=-3, hour_to=99).has_hours is False
