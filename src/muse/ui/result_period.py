"""Lọc kết quả tạo ảnh/video theo khoảng ngày + khung giờ và tính tỉ lệ hoàn thành/lỗi.

Mốc thời gian của một job là lúc có kết quả (finished_at), chưa xong thì lúc bắt đầu;
job còn chờ chưa có mốc nào nên được tính như "bây giờ".
"""

from __future__ import annotations

from collections import Counter
from dataclasses import dataclass
from datetime import date, datetime, timedelta
from zoneinfo import ZoneInfo

PERIOD_ALL = "all"
PERIOD_CUSTOM = "custom"
PERIOD_OPTIONS = {
    PERIOD_ALL: "Mọi thời gian",
    "today": "Hôm nay",
    "yesterday": "Hôm qua",
    "7d": "7 ngày qua",
    "30d": "30 ngày qua",
    PERIOD_CUSTOM: "Chọn ngày…",
}
STATUS_DONE = "Hoàn thành"
STATUS_FAILED = "Lỗi"
STATUS_SKIPPED = "Bỏ qua"


@dataclass(frozen=True)
class PeriodFilter:
    start: date | None = None  # None = không giới hạn
    end: date | None = None  # tính cả ngày này
    hour_from: int = 0
    hour_to: int = 24  # giờ kết thúc (không tính), 24 = hết ngày

    @property
    def is_everything(self) -> bool:
        return self.start is None and self.end is None and (self.hour_from, self.hour_to) == (0, 24)

    @property
    def single_day(self) -> bool:
        return self.start is not None and self.start == self.end


def period_filter(
    period: str,
    today: date,
    *,
    custom_from: date | None = None,
    custom_to: date | None = None,
    hour_from: int = 0,
    hour_to: int = 24,
) -> PeriodFilter:
    hours = {"hour_from": max(0, min(hour_from, 24)), "hour_to": max(0, min(hour_to, 24))}
    if period == "today":
        return PeriodFilter(today, today, **hours)
    if period == "yesterday":
        yesterday = today - timedelta(days=1)
        return PeriodFilter(yesterday, yesterday, **hours)
    if period == "7d":
        return PeriodFilter(today - timedelta(days=6), today, **hours)
    if period == "30d":
        return PeriodFilter(today - timedelta(days=29), today, **hours)
    if period == PERIOD_CUSTOM and custom_from is not None:
        end = custom_to or custom_from
        start, end = sorted((custom_from, end))
        return PeriodFilter(start, end, **hours)
    return PeriodFilter(**hours)


def row_local_time(row: dict[str, object], timezone: str, now: datetime) -> datetime:
    stamp = row.get("time_ts")
    moment = datetime.fromtimestamp(float(stamp), ZoneInfo(timezone)) if stamp else now
    return moment.astimezone(ZoneInfo(timezone))


def filter_rows(
    rows: list[dict[str, object]], period: PeriodFilter, timezone: str, now: datetime
) -> list[dict[str, object]]:
    if period.is_everything:
        return rows
    kept: list[dict[str, object]] = []
    for row in rows:
        local = row_local_time(row, timezone, now)
        if period.start is not None and local.date() < period.start:
            continue
        if period.end is not None and local.date() > period.end:
            continue
        if not period.hour_from <= local.hour < period.hour_to:
            continue
        kept.append(row)
    return kept


def count_statuses(rows: list[dict[str, object]]) -> Counter[str]:
    return Counter(str(row.get("status_group") or row.get("status")) for row in rows)


def success_rates(counts: Counter[str]) -> str:
    """Tỉ lệ trên số job đã có kết quả (hoàn thành + lỗi); chờ/đang tạo không tính."""
    done, failed = counts[STATUS_DONE], counts[STATUS_FAILED]
    finished = done + failed
    if not finished:
        return "Chưa có job nào xong trong khoảng này"
    return (
        f"Tỉ lệ hoàn thành {done / finished:.0%} · lỗi {failed / finished:.0%} "
        f"(trên {finished} job đã có kết quả)"
    )


def breakdown(
    rows: list[dict[str, object]], period: PeriodFilter, timezone: str, now: datetime
) -> tuple[str, list[dict[str, object]]]:
    """Theo giờ nếu chỉ xem một ngày, còn lại theo ngày (mới nhất trước)."""
    by_hour = period.single_day
    buckets: dict[str, Counter[str]] = {}
    for row in rows:
        local = row_local_time(row, timezone, now)
        key = f"{local.hour:02d}:00" if by_hour else local.strftime("%Y-%m-%d")
        buckets.setdefault(key, Counter())[str(row.get("status_group") or row.get("status"))] += 1
    table: list[dict[str, object]] = []
    for key in sorted(buckets, reverse=not by_hour):
        counts = buckets[key]
        done, failed = counts[STATUS_DONE], counts[STATUS_FAILED]
        finished = done + failed
        label = key if by_hour else datetime.strptime(key, "%Y-%m-%d").strftime("%d/%m/%Y")
        table.append(
            {
                "bucket": label,
                "total": sum(counts.values()),
                "done": done,
                "failed": failed,
                "skipped": counts[STATUS_SKIPPED],
                "rate": f"{done / finished:.0%}" if finished else "—",
            }
        )
    return ("Giờ" if by_hour else "Ngày"), table


def by_machine(rows: list[dict[str, object]]) -> list[dict[str, object]]:
    """Tỉ lệ hoàn thành theo máy đã chạy job (máy chủ / từng máy worker), nhiều job nhất trước."""
    buckets: dict[str, Counter[str]] = {}
    for row in rows:
        machine = str(row.get("machine") or "—")
        if machine == "—":
            continue  # job chưa chạy, hoặc chạy trước khi có cột Máy
        buckets.setdefault(machine, Counter())[str(row.get("status_group") or row.get("status"))] += 1
    table: list[dict[str, object]] = []
    for machine, counts in sorted(buckets.items(), key=lambda item: -sum(item[1].values())):
        done, failed = counts[STATUS_DONE], counts[STATUS_FAILED]
        finished = done + failed
        table.append(
            {
                "bucket": machine,
                "total": sum(counts.values()),
                "done": done,
                "failed": failed,
                "skipped": counts[STATUS_SKIPPED],
                "rate": f"{done / finished:.0%}" if finished else "—",
            }
        )
    return table
