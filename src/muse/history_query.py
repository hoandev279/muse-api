"""Đọc lịch sử job theo trang và thống kê ngay trong database (SQLite / SQL Server).

Giao diện chỉ xin đúng trang đang xem (50–200 dòng) thay vì giữ cả lịch sử trong
trình duyệt; đếm theo trạng thái / ngày / giờ / máy cũng do database GROUP BY.

Mốc thời gian của một job = lúc có kết quả, chưa xong thì lúc bắt đầu
(COALESCE(finished_at, started_at)). Job chưa chạy (cả hai NULL) được tính là
"bây giờ", giống bảng cũ. Lọc ngày/giờ theo múi giờ của config với độ lệch UTC
cố định lấy ở thời điểm truy vấn (các múi giờ trong app không đổi giờ mùa hè).
"""

from __future__ import annotations

import re
from dataclasses import dataclass
from datetime import UTC, date, datetime, time, timedelta
from zoneinfo import ZoneInfo

from muse.runner import JobResult

MAX_PAGE_SIZE = 500
MAX_SEARCH_LENGTH = 200
INDEX_SEARCH = re.compile(r"#\d{1,9}")
TOTAL_COLUMN = "total_rows"


@dataclass(frozen=True)
class HistoryFilter:
    """Ngày theo giờ địa phương (gồm cả hai đầu) + khung giờ [hour_from, hour_to)."""

    start: date | None = None
    end: date | None = None
    hour_from: int = 0
    hour_to: int = 24
    statuses: tuple[str, ...] = ()
    search: str = ""

    def __post_init__(self) -> None:
        object.__setattr__(self, "hour_from", max(0, min(int(self.hour_from), 24)))
        object.__setattr__(self, "hour_to", max(0, min(int(self.hour_to), 24)))
        object.__setattr__(self, "search", self.search.strip()[:MAX_SEARCH_LENGTH])

    @property
    def has_dates(self) -> bool:
        return self.start is not None or self.end is not None

    @property
    def has_hours(self) -> bool:
        return (self.hour_from, self.hour_to) != (0, 24)

    @property
    def single_day(self) -> bool:
        return self.start is not None and self.start == self.end


@dataclass(frozen=True)
class HistoryPage:
    results: tuple[JobResult, ...]
    total: int


@dataclass(frozen=True)
class HistoryStats:
    counts: dict[str, int]
    # (nhóm, trạng thái, số job); nhóm là "YYYY-MM-DD" hoặc "HH" khi lọc đúng một ngày.
    buckets: tuple[tuple[str, str, int], ...]
    machines: tuple[tuple[str, str, int], ...]
    by_hour: bool


def utc_offset_minutes(timezone: str, now: datetime) -> int:
    offset = now.astimezone(ZoneInfo(timezone)).utcoffset() or timedelta(0)
    return int(offset.total_seconds() // 60)


def utc_range(flt: HistoryFilter, timezone: str) -> tuple[datetime | None, datetime | None]:
    """Nửa khoảng UTC [đầu ngày start, đầu ngày sau end) theo giờ địa phương."""
    zone = ZoneInfo(timezone)
    lower = (
        datetime.combine(flt.start, time(0), tzinfo=zone).astimezone(UTC)
        if flt.start is not None
        else None
    )
    upper = (
        datetime.combine(flt.end + timedelta(days=1), time(0), tzinfo=zone).astimezone(UTC)
        if flt.end is not None
        else None
    )
    return lower, upper


def matches_now(flt: HistoryFilter, timezone: str, now: datetime) -> bool:
    """Job chưa có mốc giờ được tính là "bây giờ": có lọt vào bộ lọc không."""
    local = now.astimezone(ZoneInfo(timezone))
    if flt.start is not None and local.date() < flt.start:
        return False
    if flt.end is not None and local.date() > flt.end:
        return False
    return flt.hour_from <= local.hour < flt.hour_to


def like_pattern(text: str) -> str:
    escaped = text.replace("\\", "\\\\").replace("%", "\\%").replace("_", "\\_").replace("[", "\\[")
    return f"%{escaped}%"


class SqlDialect:
    """Khác biệt cú pháp giữa SQLite và SQL Server cho cùng một câu truy vấn."""

    name = "sqlite"
    event = "COALESCE(finished_at, started_at)"

    def time_param(self, value: datetime) -> object:
        return value.astimezone(UTC).isoformat()

    def local_hour(self, expression: str, offset: int) -> tuple[str, list[object]]:
        return f"CAST(strftime('%H', {expression}, ?) AS INTEGER)", [f"{offset:+d} minutes"]

    def local_day(self, expression: str, offset: int) -> tuple[str, list[object]]:
        return f"date({expression}, ?)", [f"{offset:+d} minutes"]

    def local_hour_text(self, expression: str, offset: int) -> tuple[str, list[object]]:
        return f"strftime('%H', {expression}, ?)", [f"{offset:+d} minutes"]

    def index_text(self) -> str:
        return "CAST(job_index AS TEXT)"

    def prompt_like(self, pattern: str) -> tuple[str, str]:
        """(điều kiện, tham số) tìm chữ trong prompt; LIKE của SQLite vốn đã nhanh."""
        return "prompt LIKE ? ESCAPE '\\'", pattern

    def page(self, offset: int, limit: int) -> tuple[str, list[object]]:
        return "LIMIT ? OFFSET ?", [limit, offset]


class SqlServerDialect(SqlDialect):
    name = "sqlserver"
    # Cột tính sẵn (PERSISTED) có index, khai báo ở schema của SQL Server.
    event = "event_at"

    def time_param(self, value: datetime) -> object:
        return value.astimezone(UTC).replace(tzinfo=None)

    def local_hour(self, expression: str, offset: int) -> tuple[str, list[object]]:
        return f"DATEPART(hour, DATEADD(minute, ?, {expression}))", [offset]

    def local_day(self, expression: str, offset: int) -> tuple[str, list[object]]:
        return f"CONVERT(char(10), DATEADD(minute, ?, {expression}), 23)", [offset]

    def local_hour_text(self, expression: str, offset: int) -> tuple[str, list[object]]:
        return (
            f"RIGHT('0' + CAST(DATEPART(hour, DATEADD(minute, ?, {expression})) AS varchar(2)), 2)",
            [offset],
        )

    def index_text(self) -> str:
        return "CAST(job_index AS varchar(20))"

    def prompt_like(self, pattern: str) -> tuple[str, str]:
        # Prompt trung bình ~8.000 ký tự: LIKE theo collation của database quét 7.800 job
        # mất ~6 giây; so sánh nhị phân trên bản chữ thường ra cùng kết quả trong ~0,6 giây.
        return "LOWER(prompt) COLLATE Latin1_General_100_BIN2 LIKE ? ESCAPE '\\'", pattern.lower()

    def page(self, offset: int, limit: int) -> tuple[str, list[object]]:
        return "OFFSET ? ROWS FETCH NEXT ? ROWS ONLY", [offset, limit]


def where_clause(
    dialect: SqlDialect, flt: HistoryFilter, timezone: str, now: datetime
) -> tuple[str, list[object]]:
    """WHERE dùng được index trên mốc thời gian; job chưa có mốc xét riêng."""
    parts: list[str] = []
    params: list[object] = []
    event = dialect.event

    if flt.has_dates or flt.has_hours:
        timed: list[str] = []
        lower, upper = utc_range(flt, timezone)
        if lower is not None:
            timed.append(f"{event} >= ?")
            params.append(dialect.time_param(lower))
        if upper is not None:
            timed.append(f"{event} < ?")
            params.append(dialect.time_param(upper))
        if flt.has_hours:
            hour, hour_params = dialect.local_hour(event, utc_offset_minutes(timezone, now))
            timed.append(f"{hour} >= ? AND {hour} < ?")
            params.extend([*hour_params, flt.hour_from, *hour_params, flt.hour_to])
        condition = " AND ".join(timed) if timed else "1 = 1"
        if matches_now(flt, timezone, now):
            condition = f"(({condition}) OR {event} IS NULL)"
        else:
            condition = f"({condition})"
        parts.append(condition)

    if flt.statuses:
        parts.append(f"status IN ({', '.join('?' for _ in flt.statuses)})")
        params.extend(flt.statuses)

    if flt.search and INDEX_SEARCH.fullmatch(flt.search):
        # "#7800": đúng một job theo số thứ tự, khỏi quét prompt.
        parts.append("job_index = ?")
        params.append(int(flt.search[1:]))
    elif flt.search:
        pattern = like_pattern(flt.search)
        prompt_sql, prompt_param = dialect.prompt_like(pattern)
        parts.append(
            f"({prompt_sql} OR account LIKE ? ESCAPE '\\' "
            f"OR machine LIKE ? ESCAPE '\\' OR {dialect.index_text()} = ?)"
        )
        params.extend([prompt_param, pattern, pattern, flt.search.lstrip("#")])

    return (" WHERE " + " AND ".join(parts)) if parts else "", params


def page_query(
    dialect: SqlDialect,
    table: str,
    columns: str,
    flt: HistoryFilter,
    timezone: str,
    now: datetime,
    *,
    offset: int,
    limit: int,
    window_total: bool = True,
) -> tuple[str, list[object], str, list[object]]:
    """(câu lấy trang, tham số, câu đếm, tham số).

    Câu lấy trang tự đếm tổng (COUNT(*) OVER (), cột TOTAL_COLUMN) trong cùng một lần quét;
    câu đếm riêng chỉ cần khi trang rỗng (xin trang quá cuối).
    """
    where, params = where_clause(dialect, flt, timezone, now)
    paging, page_params = dialect.page(max(0, offset), max(1, min(limit, MAX_PAGE_SIZE)))
    # SQLite tắt window_total: COUNT(*) OVER () bắt dựng toàn bộ dòng (mọi cột, cả prompt dài)
    # trước khi LIMIT — 44k job mất ~6 giây; đếm bằng câu riêng thì gần như tức thì.
    total = f", COUNT(*) OVER () AS {TOTAL_COLUMN}" if window_total else ""
    select = f"SELECT {columns}{total} FROM {table}{where} ORDER BY job_index DESC {paging}"
    count = f"SELECT COUNT(*) FROM {table}{where}"
    return select, [*params, *page_params], count, list(params)


def indexes_query(
    dialect: SqlDialect, table: str, flt: HistoryFilter, timezone: str, now: datetime
) -> tuple[str, list[object]]:
    where, params = where_clause(dialect, flt, timezone, now)
    return f"SELECT job_index FROM {table}{where} ORDER BY job_index", params


def stats_queries(
    dialect: SqlDialect,
    table: str,
    flt: HistoryFilter,
    timezone: str,
    now: datetime,
) -> tuple[tuple[str, list[object]], tuple[str, list[object]]]:
    """GROUP BY (nhóm thời gian, trạng thái) và (máy, trạng thái)."""
    where, params = where_clause(dialect, flt, timezone, now)
    offset = utc_offset_minutes(timezone, now)
    moment = f"COALESCE({dialect.event}, ?)"
    if flt.single_day:
        bucket, bucket_params = dialect.local_hour_text(moment, offset)
    else:
        bucket, bucket_params = dialect.local_day(moment, offset)
    now_param = dialect.time_param(now)
    # Tham số của biểu thức nhóm đứng trước WHERE trong câu SQL.
    bucket_sql = (
        f"SELECT bucket, status, COUNT(*) FROM ("
        f"SELECT {bucket} AS bucket, status FROM {table}{where}"
        f") AS grouped GROUP BY bucket, status"
    )
    bucket_params_all = [*_bucket_params(bucket_params, now_param), *params]
    machine_where = f"{where} AND machine IS NOT NULL" if where else " WHERE machine IS NOT NULL"
    machine_sql = f"SELECT machine, status, COUNT(*) FROM {table}{machine_where} GROUP BY machine, status"
    return (bucket_sql, bucket_params_all), (machine_sql, list(params))


def _bucket_params(expression_params: list[object], now_param: object) -> list[object]:
    # SQLite: date(COALESCE(ev, ?), '+N minutes') → [now, modifier]
    # SQL Server: CONVERT(..., DATEADD(minute, ?, COALESCE(ev, ?))) → [offset, now]
    if isinstance(expression_params[0], str):
        return [now_param, *expression_params]
    return [*expression_params, now_param]


def collect_stats(
    bucket_rows: list[tuple[object, object, object]],
    machine_rows: list[tuple[object, object, object]],
    *,
    by_hour: bool,
) -> HistoryStats:
    counts: dict[str, int] = {}
    buckets: list[tuple[str, str, int]] = []
    for bucket, status, count in bucket_rows:
        buckets.append((str(bucket), str(status), int(count)))
        counts[str(status)] = counts.get(str(status), 0) + int(count)
    machines = tuple((str(machine), str(status), int(count)) for machine, status, count in machine_rows)
    return HistoryStats(counts=counts, buckets=tuple(buckets), machines=machines, by_hour=by_hour)
