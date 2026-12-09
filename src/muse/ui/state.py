"""Trạng thái UI: gom event từ runner thành dữ liệu bảng.

Event được đệm rồi mới áp vào UI theo nhịp timer, thay vì chạm thẳng widget từ
trong coroutine của runner — tránh cập nhật ngoài ngữ cảnh client của NiceGUI.
"""

from __future__ import annotations

from dataclasses import dataclass, field
from datetime import UTC, datetime
from pathlib import Path
from zoneinfo import ZoneInfo

from muse.jobs import MUSE_IMAGE_MODEL, MUSE_VIDEO_MODEL, Job
from muse.client import ProgressStage
from muse.runner import EventKind, JobResult, JobStatus, RunnerEvent
from muse.session_store import Session

MEDIA_ROUTE = "/media"
MAX_PROMPT_PREVIEW = 90
MAX_MUSE_ID_PREVIEW = 24
# Job chạy qua API khi không mở trang nào: log vẫn dồn lại, chỉ giữ phần cuối.
MAX_PENDING_LOGS = 1000

STATUS_LABELS = {
    JobStatus.PENDING: ("Đang chờ", "grey-6"),
    JobStatus.RUNNING: ("Đang tạo", "blue"),
    JobStatus.DONE: ("Hoàn thành", "green"),
    JobStatus.FAILED: ("Lỗi", "red"),
    JobStatus.SKIPPED: ("Bỏ qua", "orange"),
}

PROGRESS_LABELS = {
    ProgressStage.OPEN_BROWSER: ("Mở Browser", "blue-grey"),
    ProgressStage.ENTER_PROMPT: ("Nhập prompt", "indigo"),
    ProgressStage.SUBMITTED: ("Đã gửi Muse", "blue"),
    ProgressStage.GENERATING: ("Muse đang tạo", "deep-purple"),
}

MODEL_LABELS = {
    MUSE_VIDEO_MODEL: "Muse Video",
    MUSE_IMAGE_MODEL: "Muse Image",
}


def _preview(text: str) -> str:
    flat = " ".join(text.split())
    return flat if len(flat) <= MAX_PROMPT_PREVIEW else f"{flat[:MAX_PROMPT_PREVIEW]}…"


def _format_time(value: datetime | None, timezone: str) -> str:
    if value is None:
        return "—"
    if value.tzinfo is None:
        value = value.replace(tzinfo=UTC)
    return value.astimezone(ZoneInfo(timezone)).strftime("%d/%m/%Y %H:%M:%S")


def _muse_id_preview(value: str | None) -> str:
    if not value:
        return "—"
    if len(value) <= MAX_MUSE_ID_PREVIEW:
        return value
    return f"{value[:12]}…{value[-8:]}"


def result_to_row(
    result: JobResult, *, timezone: str = "Asia/Ho_Chi_Minh"
) -> dict[str, object]:
    label, color = STATUS_LABELS[result.status]
    status_group = label
    if result.status == JobStatus.RUNNING and result.stage is not None:
        label, color = PROGRESS_LABELS[result.stage]
    thumbnail = result.thumbnail_path
    video = result.video_path
    images = tuple(f"{MEDIA_ROUTE}/{path.name}" for path in result.image_paths)
    muse_id = result.muse_conversation_id or result.muse_request_id
    reference_images = [
        {"label": label, "url": url}
        for label, url in result.job.reference_previews
    ]
    if not reference_images:
        reference_images = [
            {"label": Path(path).name, "url": ""}
            for path in result.job.references
        ]
    return {
        "index": result.job.index,
        "thumb": f"{MEDIA_ROUTE}/{thumbnail.name}" if thumbnail else "",
        "video": f"{MEDIA_ROUTE}/{video.name}" if video else "",
        "images": images,
        "kind": result.job.kind.value,
        "kind_label": "Ảnh" if result.job.kind.value == "image" else "Video",
        "account": result.account or "—",
        "machine": result.machine or "—",
        "status": label,
        "status_group": status_group,
        "status_color": color,
        "muse_id": _muse_id_preview(muse_id),
        "muse_id_full": muse_id or "",
        # Đoạn chat Muse của job (mở lại xem / tải lại bằng scripts/recover_thread.py).
        "muse_thread": result.muse_conversation_id or "",
        # Mốc để lọc theo ngày/giờ: lúc có kết quả, chưa xong thì lúc bắt đầu.
        "time_ts": (
            (result.finished_at or result.started_at).timestamp()
            if (result.finished_at or result.started_at)
            else None
        ),
        "started_at": _format_time(result.started_at, timezone),
        "finished_at": _format_time(result.finished_at, timezone),
        "model": MODEL_LABELS.get(result.job.model, result.job.model),
        "reference_images": reference_images,
        # Chỉ bản rút gọn: prompt đầy đủ (tới 13k ký tự) chiếm ~86% dữ liệu bảng gửi
        # xuống trình duyệt. Cần nguyên văn thì đọc state.results (nút Copy prompt).
        "prompt": _preview(result.job.prompt),
        "duration": result.job.duration,
        "ratio": result.job.ratio,
        "attempts": result.attempts,
        "error": result.error or "",
    }


@dataclass
class UiState:
    """Nguồn sự thật cho bảng job và log. Chỉ được sửa từ luồng UI."""

    rows: list[dict[str, object]] = field(default_factory=list)
    timezone: str = "Asia/Ho_Chi_Minh"
    revision: int = 0
    pending_events: list[RunnerEvent] = field(default_factory=list)
    pending_logs: list[str] = field(default_factory=list)
    sessions: tuple[Session, ...] = ()
    is_running: bool = False
    finished_message: str | None = None
    results: dict[int, JobResult] = field(default_factory=dict)
    _dirty_results: dict[int, JobResult] = field(default_factory=dict, repr=False)

    def reset(self, jobs: tuple[Job, ...]) -> None:
        self.results = {job.index: JobResult(job=job) for job in jobs}
        self.rows = [
            result_to_row(self.results[job.index], timezone=self.timezone)
            for job in jobs
        ]
        self._dirty_results = dict(self.results)
        self.pending_events.clear()
        self.pending_logs.clear()
        self.finished_message = None
        self.revision += 1

    def restore(self, results: tuple[JobResult, ...]) -> None:
        """Nạp lịch sử mà không đánh dấu lại là dữ liệu cần ghi."""
        self.results = {result.job.index: result for result in results}
        self.rows = [
            result_to_row(result, timezone=self.timezone) for result in results
        ]
        self._dirty_results.clear()
        self.pending_events.clear()
        self.pending_logs.clear()
        self.finished_message = None
        self.revision += 1

    def append(self, jobs: tuple[Job, ...]) -> None:
        """Thêm batch mới lên đầu bảng và giữ nguyên lịch sử cũ."""
        pending = tuple(JobResult(job=job) for job in jobs)
        for result in pending:
            self.results[result.job.index] = result
            self._dirty_results[result.job.index] = result
        self.rows = [
            result_to_row(result, timezone=self.timezone) for result in pending
        ] + self.rows
        self.pending_events.clear()
        self.pending_logs.clear()
        self.finished_message = None
        self.revision += 1

    def enqueue(self, jobs: tuple[Job, ...]) -> None:
        """Thêm job chờ (từ API) lên đầu bảng.

        Khác append: không xoá event/log đang đệm, vì một batch khác có thể vẫn
        đang chạy và trang giao diện chưa kịp đọc chúng.
        """
        pending = tuple(JobResult(job=job) for job in jobs)
        for result in pending:
            self.results[result.job.index] = result
            self._dirty_results[result.job.index] = result
        self.rows = [
            result_to_row(result, timezone=self.timezone) for result in pending
        ] + self.rows
        self.revision += 1

    def next_index(self) -> int:
        return max(self.results, default=0) + 1

    def requeue(self, jobs: tuple[Job, ...]) -> None:
        """Mark a subset pending while retaining unrelated completed rows."""
        for job in jobs:
            pending = JobResult(job=job)
            self.results[job.index] = pending
            self._dirty_results[job.index] = pending
            self._replace_row(result_to_row(pending, timezone=self.timezone))
        self.finished_message = None
        self.revision += 1

    def jobs_for(self, indexes: set[int]) -> tuple[Job, ...]:
        return tuple(
            result.job
            for index, result in sorted(self.results.items())
            if index in indexes
        )

    def failed_jobs(self) -> tuple[Job, ...]:
        return tuple(
            result.job
            for _, result in sorted(self.results.items())
            if result.status in {JobStatus.FAILED, JobStatus.SKIPPED}
        )

    def remove(self, indexes: set[int]) -> tuple[JobResult, ...]:
        removed = tuple(
            self.results.pop(index)
            for index in sorted(indexes)
            if index in self.results
        )
        self.rows = [row for row in self.rows if int(row["index"]) not in indexes]
        self.pending_events = [
            event
            for event in self.pending_events
            if not (
                event.kind == EventKind.JOB_UPDATE
                and event.result is not None
                and event.result.job.index in indexes
            )
        ]
        for index in indexes:
            self._dirty_results.pop(index, None)
        if removed:
            self.revision += 1
        return removed

    def capture(self, event: RunnerEvent) -> None:
        """Gọi từ runner — chỉ đệm lại, không đụng widget."""
        self.pending_events.append(event)

    def drain(self, *, mark_dirty: bool = True) -> bool:
        """Áp event đã đệm vào rows. Trả về True nếu bảng thay đổi."""
        if not self.pending_events:
            return False

        events, self.pending_events = self.pending_events, []
        changed = False

        for event in events:
            if event.kind == EventKind.JOB_UPDATE and event.result is not None:
                self._apply(event.result, mark_dirty=mark_dirty)
                changed = True
            elif event.kind == EventKind.FINISHED:
                self.finished_message = event.message
                self.pending_logs.append(event.message)
                self.revision += 1
                changed = True
            elif event.message:
                # 'W' phân biệt số luồng với số job, vì message của runner đã có [job].
                prefix = f"[W{event.worker}] " if event.worker else ""
                self.pending_logs.append(f"{prefix}{event.message}")

        if len(self.pending_logs) > MAX_PENDING_LOGS:
            del self.pending_logs[:-MAX_PENDING_LOGS]
        return changed

    def _apply(self, result: JobResult, *, mark_dirty: bool = True) -> None:
        self.results[result.job.index] = result
        if mark_dirty:
            self._dirty_results[result.job.index] = result
        row = result_to_row(result, timezone=self.timezone)
        self._replace_row(row)
        self.revision += 1

    def _replace_row(self, row: dict[str, object]) -> None:
        for position, existing in enumerate(self.rows):
            if existing["index"] == row["index"]:
                self.rows[position] = row
                return
        self.rows.append(row)

    def take_logs(self) -> list[str]:
        logs, self.pending_logs = self.pending_logs, []
        return logs

    def take_dirty_results(self) -> tuple[JobResult, ...]:
        results = tuple(self._dirty_results.values())
        self._dirty_results.clear()
        return results

    def mark_dirty(self, results: tuple[JobResult, ...]) -> None:
        """Đưa kết quả trở lại hàng đợi ghi khi SQLite tạm thời bận/lỗi."""
        for result in results:
            self._dirty_results[result.job.index] = result

    def set_running(self, running: bool) -> bool:
        if self.is_running == running:
            return False
        self.is_running = running
        self.revision += 1
        return True

    def touch(self) -> None:
        self.revision += 1

    def set_timezone(self, timezone: str) -> bool:
        if self.timezone == timezone:
            return False
        # Validate before mutating so a bad runtime value cannot blank the table.
        ZoneInfo(timezone)
        self.timezone = timezone
        indexes = [int(row["index"]) for row in self.rows]
        self.rows = [
            result_to_row(self.results[index], timezone=timezone)
            for index in indexes
            if index in self.results
        ]
        self.revision += 1
        return True

    def counts(self) -> dict[str, int]:
        tally = {label: 0 for label, _ in STATUS_LABELS.values()}
        for row in self.rows:
            tally[str(row.get("status_group", row["status"]))] += 1
        return tally


def demo_sessions(count: int = 6) -> tuple[Session, ...]:
    """Session giả để mở UI xem trước khi có cookie thật."""
    return tuple(
        Session(
            account=f"demo{index:02d}@gmail.com",
            cookies={"sid": f"demo-{index}"},
            local_storage={},
            source=Path("demo"),
        )
        for index in range(1, count + 1)
    )
