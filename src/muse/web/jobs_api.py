"""Tab Tạo ảnh / video: bảng job theo trang, thống kê, chạy / dừng / thử lại / xoá."""

from __future__ import annotations

import time
from collections import Counter
from datetime import UTC, date, datetime
from pathlib import Path
from typing import Any, Literal
from zoneinfo import ZoneInfo

from fastapi import APIRouter, File, Form, Query, UploadFile
from pydantic import BaseModel, Field

from muse.asset_library import AssetLibraryError, AssetMentionError
from muse.client import ClientError
from muse.history_query import MAX_PAGE_SIZE, HistoryFilter
from muse.jobs import (
    JobLoadError,
    MediaKind,
    Separator,
    build_jobs,
    parse_csv_prompts,
    split_prompts,
)
from muse.reference_store import DEFAULT_MAX_REFERENCE_BYTES, ReferenceStoreError
from muse.runner import EventKind, JobResult, JobStatus, RunnerEvent
from muse.ui.job_history_store import JobHistoryError
from muse.ui.result_files import delete_result_files
from muse.ui.result_period import PERIOD_CUSTOM, period_filter, success_rates
from muse.ui.state import MEDIA_ROUTE, STATUS_LABELS, result_to_row
from muse.video_merge import VideoMergeError, merge_videos
from muse.web.common import fail, in_thread
from muse.web.live import TOPIC_JOBS, TOPIC_RUNTIME, LiveHub

MAX_REFERENCE_FILES = 8
# Chế độ "ghép theo dòng": mỗi dòng prompt một ảnh, nên khay được chứa nhiều ảnh hơn.
MAX_PAIRED_REFERENCES = 200
MAX_PROMPTS_PER_START = 2000
MAX_PROMPT_TEXT = 5 * 1024 * 1024
STATUS_ORDER = (
    JobStatus.PENDING,
    JobStatus.RUNNING,
    JobStatus.DONE,
    JobStatus.FAILED,
    JobStatus.SKIPPED,
)
REFERENCE_SUFFIXES = frozenset({".jpg", ".jpeg", ".png", ".webp"})
LOOKUP_TTL_SECONDS = 60.0
CANCELLED = "da huy"


class ReferenceRef(BaseModel):
    source: Literal["upload", "asset"]
    token: str = Field(min_length=1, max_length=200)


class StartRequest(BaseModel):
    text: str = Field(max_length=MAX_PROMPT_TEXT)
    separator: Separator = Separator.SINGLE_NEWLINE
    kind: MediaKind = MediaKind.VIDEO
    model: str = Field(min_length=1, max_length=100)
    duration: int
    ratio: str = Field(min_length=1, max_length=10)
    project_id: str | None = None
    references: list[ReferenceRef] = Field(default_factory=list, max_length=MAX_PAIRED_REFERENCES)
    # shared: mọi prompt dùng cả khay ảnh; paired: dòng i đi với ảnh i.
    reference_mode: Literal["shared", "paired"] = "shared"


class FilterModel(BaseModel):
    period: str = "all"
    date_from: str | None = None
    date_to: str | None = None
    hour_from: int = 0
    hour_to: int = 24
    status: list[JobStatus] = Field(default_factory=list)
    search: str = ""


class IndexesRequest(BaseModel):
    indexes: list[int] = Field(min_length=1, max_length=5000)


class RetryRequest(BaseModel):
    indexes: list[int] | None = Field(default=None, max_length=5000)
    filter: FilterModel | None = None


class ParseRequest(BaseModel):
    name: str = Field(max_length=300)
    text: str = Field(max_length=MAX_PROMPT_TEXT)


def _day(value: str | None) -> date | None:
    if not value:
        return None
    try:
        return date.fromisoformat(value.replace("/", "-")[:10])
    except ValueError as exc:
        raise fail(422, f"ngày không hợp lệ: {value}") from exc


def make_filter(timezone: str, model: FilterModel) -> HistoryFilter:
    today = datetime.now(ZoneInfo(timezone)).date()
    period = period_filter(
        model.period,
        today,
        custom_from=_day(model.date_from) if model.period == PERIOD_CUSTOM else None,
        custom_to=_day(model.date_to) if model.period == PERIOD_CUSTOM else None,
        hour_from=model.hour_from,
        hour_to=model.hour_to,
    )
    return HistoryFilter(
        start=period.start,
        end=period.end,
        hour_from=period.hour_from,
        hour_to=period.hour_to,
        statuses=tuple(status.value for status in model.status),
        search=model.search,
    )


class ReferenceLookup:
    """Đường dẫn ảnh → (@alias, url) cho job cũ chưa lưu nhãn ảnh tham chiếu."""

    def __init__(self, context: Any) -> None:
        self._context = context
        self._table: dict[str, tuple[str, str]] = {}
        self._loaded_at = -LOOKUP_TTL_SECONDS
        context.on_change(self.invalidate)

    def invalidate(self) -> None:
        self._loaded_at = -LOOKUP_TTL_SECONDS

    def table(self) -> dict[str, tuple[str, str]]:
        now = time.monotonic()
        if now - self._loaded_at >= LOOKUP_TTL_SECONDS:
            try:
                assets = self._context.asset_library.all_assets()
            except AssetLibraryError:
                assets = ()
            self._table = {str(asset.path): (asset.mention, asset.url) for asset in assets}
            self._loaded_at = now
        return self._table


def build_jobs_router(context: Any, live: LiveHub, queue: Any) -> APIRouter:
    router = APIRouter()
    runtime = context.generation
    lookup = ReferenceLookup(context)

    def timezone() -> str:
        return context.config.quota.timezone

    def history():
        if runtime.history_store is None:
            raise fail(503, "Kho lịch sử chưa mở được")
        return runtime.history_store

    def to_row(result: JobResult) -> dict[str, object]:
        # Bản trong bộ nhớ mới nhất (đang chạy đổi bước liên tục); database chỉ để phân trang.
        current = runtime.state.results.get(result.job.index, result)
        row = result_to_row(current, timezone=timezone())
        if not current.job.reference_previews and current.job.references:
            table = lookup.table()
            row["reference_images"] = [
                {
                    "label": table.get(path, (Path(path).name, ""))[0],
                    "url": table.get(path, ("", ""))[1],
                }
                for path in current.job.references
            ]
        row["status_value"] = current.status.value
        return row

    def filter_from_query(
        period: str, date_from: str | None, date_to: str | None,
        hour_from: int, hour_to: int, status: str, search: str,
    ) -> HistoryFilter:
        try:
            statuses = [JobStatus(item) for item in status.split(",") if item]
        except ValueError as exc:
            raise fail(422, "trạng thái không hợp lệ") from exc
        return make_filter(
            timezone(),
            FilterModel(
                period=period, date_from=date_from, date_to=date_to,
                hour_from=hour_from, hour_to=hour_to, status=statuses, search=search,
            ),
        )

    @router.get("/jobs")
    async def list_jobs(
        period: str = "all",
        date_from: str | None = None,
        date_to: str | None = None,
        hour_from: int = Query(0, ge=0, le=24),
        hour_to: int = Query(24, ge=0, le=24),
        status: str = "",
        search: str = Query("", max_length=200),
        page: int = Query(1, ge=1),
        size: int = Query(50, ge=1, le=MAX_PAGE_SIZE),
    ) -> dict[str, object]:
        flt = filter_from_query(period, date_from, date_to, hour_from, hour_to, status, search)
        try:
            found = await in_thread(
                history().query_page, flt, timezone(), offset=(page - 1) * size, limit=size
            )
        except JobHistoryError as exc:
            raise fail(503, str(exc)) from exc
        return {
            "rows": [to_row(result) for result in found.results],
            "total": found.total,
            "page": page,
            "size": size,
        }

    @router.get("/jobs/stats")
    async def job_stats(
        period: str = "all",
        date_from: str | None = None,
        date_to: str | None = None,
        hour_from: int = Query(0, ge=0, le=24),
        hour_to: int = Query(24, ge=0, le=24),
        status: str = "",
        search: str = Query("", max_length=200),
    ) -> dict[str, object]:
        flt = filter_from_query(period, date_from, date_to, hour_from, hour_to, status, search)
        try:
            stats = await in_thread(history().query_stats, flt, timezone())
        except JobHistoryError as exc:
            raise fail(503, str(exc)) from exc
        labels = {status.value: STATUS_LABELS[status][0] for status in STATUS_ORDER}
        by_label = Counter({labels.get(key, key): count for key, count in stats.counts.items()})
        return {
            "counts": [
                {
                    "status": status.value,
                    "label": STATUS_LABELS[status][0],
                    "color": STATUS_LABELS[status][1],
                    "count": stats.counts.get(status.value, 0),
                }
                for status in STATUS_ORDER
            ],
            "success_text": success_rates(by_label),
            "bucket_label": "Giờ" if stats.by_hour else "Ngày",
            "buckets": _table(stats.buckets, by_hour=stats.by_hour),
            "machines": _table(stats.machines, machines=True),
        }

    def resolve_reference(ref: ReferenceRef) -> tuple[str, str, str]:
        """(đường dẫn, nhãn, url) của một ảnh tham chiếu dùng chung."""
        if ref.source == "upload":
            asset = context.reference_store.get(ref.token)
            if asset is None:
                raise fail(422, "Ảnh tham chiếu đã tải lên không còn (app vừa khởi động lại?)")
            return str(asset.path), asset.name, asset.url
        try:
            asset = context.asset_library.get_asset(ref.token)
        except AssetLibraryError as exc:
            raise fail(422, f"Ảnh trong Assets không còn: {exc}") from exc
        return str(asset.path), asset.mention, asset.url

    @router.post("/jobs/start")
    async def start(body: StartRequest) -> dict[str, object]:
        if context.pool is None:
            raise fail(409, "Chưa có account — sang tab Tài khoản để nạp")
        prompts = split_prompts(body.text, body.separator)
        if not prompts:
            raise fail(422, "Chưa nhập prompt nào")
        if len(prompts) > MAX_PROMPTS_PER_START:
            raise fail(422, f"Tối đa {MAX_PROMPTS_PER_START} prompt mỗi lần")
        paired = body.reference_mode == "paired"
        if paired and body.references and len(body.references) != len(prompts):
            raise fail(
                422,
                f"Ghép theo dòng: có {len(prompts)} dòng prompt nhưng {len(body.references)} ảnh "
                "— số ảnh phải bằng số dòng",
            )
        if not paired and len(body.references) > MAX_REFERENCE_FILES:
            raise fail(422, f"Dùng chung: tối đa {MAX_REFERENCE_FILES} ảnh tham chiếu")
        resolved = [resolve_reference(ref) for ref in body.references]
        shared = [] if paired else resolved
        shared_paths = tuple(dict.fromkeys(path for path, _, _ in shared))
        shared_previews = tuple((label, url) for _, label, url in shared)
        references_by_prompt: list[tuple[str, ...]] = []
        previews_by_prompt: list[tuple[tuple[str, str], ...]] = []
        try:
            for line_number, prompt in enumerate(prompts, start=1):
                mentioned = context.asset_library.resolve_mentions(body.project_id or None, prompt)
                own = (resolved[line_number - 1],) if paired and resolved else ()
                paths = tuple(dict.fromkeys(
                    tuple(path for path, _, _ in own) + tuple(str(asset.path) for asset in mentioned)
                ))
                combined = tuple(dict.fromkeys(shared_paths + paths))
                if len(combined) > MAX_REFERENCE_FILES:
                    raise JobLoadError(
                        f"Dòng {line_number} có {len(combined)} ảnh; "
                        f"Muse chỉ nhận tối đa {MAX_REFERENCE_FILES}"
                    )
                references_by_prompt.append(paths)
                previews_by_prompt.append(
                    tuple((label, url) for _, label, url in own)
                    + tuple((asset.mention, asset.url) for asset in mentioned)
                )
            jobs = build_jobs(
                prompts,
                kind=body.kind,
                model=body.model,
                duration=body.duration,
                ratio=body.ratio,
                references=shared_paths,
                references_by_prompt=tuple(references_by_prompt),
                reference_previews=shared_previews,
                reference_previews_by_prompt=tuple(previews_by_prompt),
                start_index=runtime.state.next_index(),
            )
            from muse.muse_client import validate_browser_job

            for job in jobs:
                validate_browser_job(job)
        except (AssetLibraryError, AssetMentionError, JobLoadError, ValueError, ClientError) as exc:
            raise fail(422, f"Prompt không hợp lệ: {exc}") from exc

        runtime.state.enqueue(jobs)
        runtime.persist_dirty()
        indexes = tuple(job.index for job in jobs)
        queue.add(indexes)
        # Rảnh thì chạy ngay; đang có batch thì vào luôn batch đó nếu còn luồng.
        queue.dispatch()
        live.mark(TOPIC_JOBS, TOPIC_RUNTIME)
        live.log(f"Đã thêm {len(jobs)} job ({body.model}) từ giao diện")
        return {"created": list(indexes)}

    @router.post("/jobs/stop")
    async def stop() -> dict[str, object]:
        runner = runtime.active_runner
        if runner is not None:
            runner.cancel()
        waiting = queue.take_pending()
        finished_at = datetime.now(UTC)
        skipped = 0
        for index in waiting:
            result = runtime.state.results.get(index)
            if result is not None and result.status == JobStatus.PENDING:
                skipped += 1
                runtime.capture(
                    RunnerEvent(
                        kind=EventKind.JOB_UPDATE,
                        result=JobResult(
                            job=result.job, status=JobStatus.SKIPPED,
                            error=CANCELLED, finished_at=finished_at,
                        ),
                    )
                )
        live.mark(TOPIC_JOBS, TOPIC_RUNTIME)
        return {"stopping": runner is not None, "skipped": skipped}

    @router.post("/jobs/retry")
    async def retry(body: RetryRequest) -> dict[str, object]:
        if body.indexes:
            wanted = set(body.indexes)
        else:
            flt = make_filter(timezone(), body.filter or FilterModel())
            flt = HistoryFilter(
                start=flt.start, end=flt.end, hour_from=flt.hour_from, hour_to=flt.hour_to,
                statuses=(JobStatus.FAILED.value, JobStatus.SKIPPED.value), search=flt.search,
            )
            try:
                wanted = set(await in_thread(history().query_indexes, flt, timezone()))
            except JobHistoryError as exc:
                raise fail(503, str(exc)) from exc
        # Job đang chạy hoặc đang chờ thì không đụng tới: chạy lại lúc này làm hỏng lượt đang dở.
        jobs = tuple(
            job
            for job in runtime.state.jobs_for(wanted)
            if runtime.state.results[job.index].status
            in {JobStatus.DONE, JobStatus.FAILED, JobStatus.SKIPPED}
        )
        if not jobs:
            raise fail(422, "Không có hàng nào để chạy lại" if body.indexes else "Không có hàng lỗi để thử lại")
        if context.pool is None:
            raise fail(409, "Chưa có account — sang tab Tài khoản để nạp")
        runtime.state.requeue(jobs)
        runtime.persist_dirty()
        queue.add(tuple(job.index for job in jobs))
        queue.dispatch()
        live.mark(TOPIC_JOBS, TOPIC_RUNTIME)
        return {"queued": len(jobs)}

    @router.post("/jobs/delete")
    async def delete(body: IndexesRequest) -> dict[str, object]:
        if not runtime.begin_delete():
            raise fail(409, "Không thể xóa khi batch đang chạy")
        try:
            _, removed = await runtime.delete_results(set(body.indexes))
            output_dir = context.config.output_dir
            files = await in_thread(
                lambda: sum(delete_result_files(result, output_dir) for result in removed)
            )
        except JobHistoryError as exc:
            raise fail(503, f"Không xóa được lịch sử: {exc}") from exc
        finally:
            runtime.end_delete()
        live.mark(TOPIC_JOBS, TOPIC_RUNTIME)
        return {"removed": len(removed), "files": files}

    @router.post("/jobs/merge")
    async def merge(body: IndexesRequest) -> dict[str, object]:
        results = [
            runtime.state.results[index]
            for index in sorted(set(body.indexes))
            if index in runtime.state.results
        ]
        paths = tuple(result.video_path for result in results if result.video_path is not None)
        if len(paths) < 2 or len(paths) != len(set(body.indexes)):
            raise fail(422, "Chọn ít nhất 2 hàng đã hoàn thành")
        try:
            destination = await in_thread(merge_videos, paths, context.config.output_dir)
        except VideoMergeError as exc:
            raise fail(422, f"Không nối được video: {exc}") from exc
        return {"name": destination.name, "url": f"{MEDIA_ROUTE}/{destination.name}"}

    @router.post("/jobs/prompts")
    async def prompts(body: IndexesRequest) -> dict[str, object]:
        found = [
            {"index": index, "prompt": runtime.state.results[index].job.prompt}
            for index in sorted(set(body.indexes))
            if index in runtime.state.results
        ]
        return {"prompts": found}

    @router.post("/prompts/parse")
    async def parse_prompts(body: ParseRequest) -> dict[str, object]:
        """File .csv: lấy cột 'prompt', mỗi dòng một prompt. File .txt giữ nguyên."""
        if not body.name.lower().endswith(".csv"):
            return {"text": body.text, "separator": None}
        try:
            rows = parse_csv_prompts(body.text, label=Path(body.name).name)
        except JobLoadError as exc:
            raise fail(422, str(exc)) from exc
        return {"text": "\n".join(rows), "separator": Separator.SINGLE_NEWLINE.value}

    @router.post("/references")
    async def upload_references(
        files: list[UploadFile] = File(...),
        existing: int = Form(0),
        mode: str = Form("shared"),
    ) -> dict[str, object]:
        limit = MAX_PAIRED_REFERENCES if mode == "paired" else MAX_REFERENCE_FILES
        room = max(0, limit - max(0, existing))
        added: list[dict[str, str]] = []
        errors: list[str] = []
        for upload in files[:room]:
            name = Path(upload.filename or "").name
            try:
                if not name:
                    raise ReferenceStoreError("Tên file không hợp lệ")
                if Path(name).suffix.lower() not in REFERENCE_SUFFIXES:
                    raise ReferenceStoreError(f"{name}: chỉ nhận JPG, PNG hoặc WebP")
                content = await upload.read(DEFAULT_MAX_REFERENCE_BYTES + 1)
                if len(content) > DEFAULT_MAX_REFERENCE_BYTES:
                    raise ReferenceStoreError(f"{name}: quá 10 MB")
                asset = await in_thread(context.reference_store.add, name, content)
            except ReferenceStoreError as exc:
                errors.append(str(exc))
                continue
            added.append({"source": "upload", "token": asset.token, "name": asset.name, "url": asset.url})
        dropped = max(0, len(files) - room)
        if dropped:
            errors.append(f"Chỉ nhận tối đa {limit} ảnh tham chiếu")
        return {"assets": added, "errors": errors}

    @router.delete("/references/{token}")
    async def remove_reference(token: str) -> dict[str, object]:
        asset = context.reference_store.get(token)
        if asset is None:
            return {"removed": False}
        path = str(asset.path)
        # Job đã gửi vẫn trỏ tới file này (chạy lại, ảnh xem trước): giữ file.
        if any(path in result.job.references for result in runtime.state.results.values()):
            return {"removed": False}
        return {"removed": context.reference_store.remove(token)}

    return router


def _table(
    rows: tuple[tuple[str, str, int], ...], *, by_hour: bool = False, machines: bool = False
) -> list[dict[str, object]]:
    buckets: dict[str, Counter[str]] = {}
    for bucket, status, count in rows:
        buckets.setdefault(bucket, Counter())[status] += count
    if machines:
        keys = sorted(buckets, key=lambda key: -sum(buckets[key].values()))
    else:
        keys = sorted(buckets, reverse=not by_hour)
    table: list[dict[str, object]] = []
    for key in keys:
        counts = buckets[key]
        done, failed = counts[JobStatus.DONE.value], counts[JobStatus.FAILED.value]
        finished = done + failed
        if machines:
            label = key
        elif by_hour:
            label = f"{key}:00"
        else:
            label = datetime.strptime(key, "%Y-%m-%d").strftime("%d/%m/%Y")
        table.append(
            {
                "bucket": label,
                "total": sum(counts.values()),
                "done": done,
                "failed": failed,
                "skipped": counts[JobStatus.SKIPPED.value],
                "rate": f"{done / finished:.0%}" if finished else "—",
            }
        )
    return table
