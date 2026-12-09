from __future__ import annotations

from datetime import UTC, date, datetime, timedelta
from pathlib import Path
from zoneinfo import ZoneInfo

from nicegui import ui
from nicegui.testing import user_simulation

from muse.accounts import AccountPool, QuotaPolicy
from muse.config import ClientConfig, Config
from muse.jobs import build_jobs
from muse.runner import JobResult, JobStatus
from muse.ui.context import AppContext
from muse.ui.generate_panel import build_generate_tab
from muse.ui.result_period import (
    PeriodFilter,
    breakdown,
    count_statuses,
    filter_rows,
    period_filter,
    success_rates,
)
from muse.ui.state import demo_sessions

VN = ZoneInfo("Asia/Ho_Chi_Minh")
TODAY = date(2026, 10, 13)
NOW = datetime(2026, 10, 13, 15, 0, tzinfo=VN)


def row(status: str, local: datetime | None) -> dict[str, object]:
    return {"status_group": status, "time_ts": local.timestamp() if local else None}


ROWS = [
    row("Hoàn thành", datetime(2026, 10, 12, 10, 5, tzinfo=VN)),
    row("Hoàn thành", datetime(2026, 10, 12, 11, 30, tzinfo=VN)),
    row("Lỗi", datetime(2026, 10, 12, 20, 0, tzinfo=VN)),
    row("Hoàn thành", datetime(2026, 10, 13, 9, 0, tzinfo=VN)),
    # 00:30 giờ VN ngày 13 là 17:30 UTC ngày 12: phải tính theo giờ Việt Nam.
    row("Lỗi", datetime(2026, 10, 13, 0, 30, tzinfo=VN)),
    row("Đang chờ", None),  # chưa có mốc: tính như bây giờ
    row("Hoàn thành", datetime(2026, 10, 1, 12, 0, tzinfo=VN)),
]


def test_presets_cover_the_expected_days() -> None:
    assert period_filter("today", TODAY) == PeriodFilter(TODAY, TODAY)
    assert period_filter("yesterday", TODAY) == PeriodFilter(date(2026, 10, 12), date(2026, 10, 12))
    assert period_filter("7d", TODAY).start == TODAY - timedelta(days=6)
    assert period_filter("custom", TODAY, custom_from=date(2026, 10, 12), custom_to=date(2026, 10, 1)) == (
        PeriodFilter(date(2026, 10, 1), date(2026, 10, 12))
    )
    assert period_filter("custom", TODAY).is_everything, "chưa chọn ngày thì không lọc"


def test_filter_by_day_in_vietnam_time_and_by_hour() -> None:
    today = filter_rows(ROWS, period_filter("today", TODAY), "Asia/Ho_Chi_Minh", NOW)
    yesterday = filter_rows(ROWS, period_filter("yesterday", TODAY), "Asia/Ho_Chi_Minh", NOW)
    yesterday_morning = filter_rows(
        ROWS, period_filter("yesterday", TODAY, hour_from=0, hour_to=12), "Asia/Ho_Chi_Minh", NOW
    )

    assert count_statuses(today) == {"Hoàn thành": 1, "Lỗi": 1, "Đang chờ": 1}
    assert count_statuses(yesterday) == {"Hoàn thành": 2, "Lỗi": 1}
    assert count_statuses(yesterday_morning) == {"Hoàn thành": 2}
    assert filter_rows(ROWS, PeriodFilter(), "Asia/Ho_Chi_Minh", NOW) is ROWS


def test_rates_only_count_jobs_that_finished() -> None:
    counts = count_statuses(filter_rows(ROWS, period_filter("yesterday", TODAY), "Asia/Ho_Chi_Minh", NOW))

    assert success_rates(counts) == "Tỉ lệ hoàn thành 67% · lỗi 33% (trên 3 job đã có kết quả)"
    assert success_rates(count_statuses([row("Đang chờ", None)])).startswith("Chưa có job nào xong")


def test_breakdown_is_per_day_or_per_hour_for_a_single_day() -> None:
    week = period_filter("7d", TODAY)
    name, days = breakdown(filter_rows(ROWS, week, "Asia/Ho_Chi_Minh", NOW), week, "Asia/Ho_Chi_Minh", NOW)
    single = period_filter("yesterday", TODAY)
    hour_name, hours = breakdown(
        filter_rows(ROWS, single, "Asia/Ho_Chi_Minh", NOW), single, "Asia/Ho_Chi_Minh", NOW
    )

    assert name == "Ngày"
    assert [(d["bucket"], d["total"], d["done"], d["failed"], d["rate"]) for d in days] == [
        ("13/10/2026", 3, 1, 1, "50%"),
        ("12/10/2026", 3, 2, 1, "67%"),
    ]
    assert hour_name == "Giờ"
    assert [h["bucket"] for h in hours] == ["10:00", "11:00", "20:00"]


async def test_results_tab_filters_counters_and_rows_by_period(tmp_path: Path) -> None:
    # Như config thật: "hôm qua" tính theo giờ Việt Nam (mặc định QuotaPolicy là UTC).
    config = Config(
        tmp_path / "sessions",
        tmp_path / "output",
        client=ClientConfig(mode="demo"),
        quota=QuotaPolicy(per_day=10, timezone="Asia/Ho_Chi_Minh"),
    )
    context = AppContext(config=config, root=tmp_path)
    context.sessions = demo_sessions(2)
    context.pool = AccountPool(context.sessions, QuotaPolicy(per_day=10))
    jobs = build_jobs(tuple(f"prompt {n}" for n in range(5)))
    yesterday = datetime.now(VN).replace(hour=10, minute=0, second=0, microsecond=0) - timedelta(days=1)
    statuses = [
        (JobStatus.DONE, yesterday),
        (JobStatus.DONE, yesterday + timedelta(hours=1)),
        (JobStatus.FAILED, yesterday + timedelta(hours=10)),
        (JobStatus.DONE, yesterday - timedelta(days=5)),
        (JobStatus.FAILED, yesterday - timedelta(days=5)),
    ]
    context.generation.state.restore(
        tuple(
            JobResult(job=job, status=status, started_at=moment.astimezone(UTC), finished_at=moment.astimezone(UTC))
            for job, (status, moment) in zip(jobs, statuses)
        )
    )

    async with user_simulation(root=lambda: build_generate_tab(context)) as user:
        await user.open("/")
        await user.should_see("Tỉ lệ hoàn thành 60% · lỗi 40% (trên 5 job đã có kết quả)")

        user.find("Thời gian").elements.pop().value = "yesterday"
        await user.should_see("Tỉ lệ hoàn thành 67% · lỗi 33% (trên 3 job đã có kết quả)")
        await user.should_see("Đang hiện 3/3 kết quả trong khoảng đã chọn (tổng 5)")
        table = user.find(marker="results-table").elements.pop()
        assert len(table.rows) == 3

        user.find(kind=ui.range).elements.pop().value = {"min": 0, "max": 12}
        await user.should_see("Tỉ lệ hoàn thành 100% · lỗi 0% (trên 2 job đã có kết quả)")
