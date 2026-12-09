"""Worker pool: ghép job với account rảnh, chạy submit → poll → download.

Phát event ra ngoài để UI cập nhật realtime mà không phải hỏi vòng.
"""

from __future__ import annotations

import asyncio
import re
import unicodedata
from collections.abc import Callable, Iterable
from dataclasses import dataclass, replace
from datetime import UTC, datetime
from enum import StrEnum
from pathlib import Path
from urllib.parse import urlparse

from muse.accounts import Account, AccountPool, NoAccountAvailable
from muse.client import (
    ClientError,
    ClientProgress,
    PollResult,
    ProgressStage,
    VideoClient,
    safe_error_text,
)
from muse.config import RunnerConfig
from muse.errors import Outcome, classify, classify_exception
from muse.jobs import Job, MediaKind

# Khoảng chờ khi mọi account đang bận — ngắn để không phí thời gian rảnh.
ACCOUNT_WAIT_INTERVAL = 1.0
CAPTCHA_RETRY_DELAY = 0.5
POLL_CANCEL_GRACE = 0.25
# Muse báo trước thời gian tạo dài hơn poll_timeout (seedance-2.5: "ready in 25
# minutes") thì chờ theo lời Muse, dư thêm vì Muse hay trễ hẹn; có trần để một
# con số lạ không giữ account cả buổi.
MUSE_ETA_SLACK = 1.5
MAX_MUSE_ETA_WAIT = 2 * 3600.0
SLUG_MAX_LENGTH = 40
_SLUG_STRIP_RE = re.compile(r"[^a-zA-Z0-9]+")
PROGRESS_LOG_LABELS = {
    ProgressStage.OPEN_BROWSER: "Mở Browser",
    ProgressStage.ENTER_PROMPT: "Nhập prompt",
    ProgressStage.SUBMITTED: "Đã gửi Muse",
    ProgressStage.GENERATING: "Muse đang tạo",
}


class JobStatus(StrEnum):
    PENDING = "pending"
    RUNNING = "running"
    DONE = "done"
    FAILED = "failed"
    SKIPPED = "skipped"


class EventKind(StrEnum):
    LOG = "log"
    JOB_UPDATE = "job_update"
    FINISHED = "finished"


@dataclass(frozen=True)
class JobResult:
    job: Job
    status: JobStatus = JobStatus.PENDING
    account: str | None = None
    video_path: Path | None = None
    thumbnail_path: Path | None = None
    image_paths: tuple[Path, ...] = ()
    error: str | None = None
    attempts: int = 0
    started_at: datetime | None = None
    finished_at: datetime | None = None
    stage: ProgressStage | None = None
    muse_request_id: str | None = None
    muse_conversation_id: str | None = None
    # Máy đã mở trình duyệt cho job ("Máy chủ" hoặc tên máy worker).
    machine: str | None = None


@dataclass(frozen=True)
class RunnerEvent:
    kind: EventKind
    message: str = ""
    result: JobResult | None = None
    worker: int | None = None


@dataclass
class _AttemptState:
    request_may_have_been_sent: bool = False
    # Task Muse của lượt này (có khi gửi xong) — để đóng đúng tab của job.
    task_id: str | None = None


EventHandler = Callable[[RunnerEvent], None]
# Kết quả mỗi lượt chạy job theo máy: (máy, None) = job xong trọn, (máy, lỗi) = hỏng.
AttemptHandler = Callable[[str, str | None], None]


class PoolExhausted(RuntimeError):
    """Pool hết quota, chờ thêm cũng vô ích."""


def _consume_task_result(task: asyncio.Task[object]) -> None:
    """Retrieve a detached task result so late browser shutdown stays quiet."""
    try:
        task.result()
    except BaseException:  # includes CancelledError
        pass


def slugify(text: str, limit: int = SLUG_MAX_LENGTH) -> str:
    # Bỏ dấu trước khi lọc ký tự: "chiếc lá vàng" -> "chiec_la_vang" chứ không "chi_c_l_v_ng".
    decomposed = unicodedata.normalize("NFKD", text.replace("đ", "d").replace("Đ", "D"))
    ascii_text = "".join(char for char in decomposed if not unicodedata.combining(char))
    cleaned = _SLUG_STRIP_RE.sub("_", ascii_text).strip("_")
    return (cleaned[:limit].rstrip("_") or "video").lower()


def _image_suffix(url: str) -> str:
    suffix = Path(urlparse(url).path).suffix.lower()
    return suffix if suffix in {".png", ".jpg", ".jpeg", ".webp"} else ".jpg"


class Runner:
    def __init__(
        self,
        pool: AccountPool,
        client: VideoClient,
        config: RunnerConfig,
        output_dir: Path,
        on_event: EventHandler | None = None,
        now: Callable[[], datetime] | None = None,
        on_attempt: AttemptHandler | None = None,
    ) -> None:
        self._pool = pool
        self._client = client
        self._config = config
        # Số luồng; đổi được giữa chừng khi máy worker vào/ra (set_concurrency).
        self._concurrency = config.concurrency
        self._output_dir = output_dir
        self._on_event = on_event
        # [telegram]: theo dõi lỗi giao diện Muse liên tiếp theo máy (UiErrorAlerts.record).
        self._on_attempt = on_attempt
        self._now = now or (lambda: datetime.now(UTC))
        self._cancelled = asyncio.Event()
        # Chỉ có hiệu lực trong một batch. Account vẫn READY trong SQLite để
        # lượt chạy sau có thể dùng lại sau khi người dùng đã giải CAPTCHA.
        self._captcha_attempts: dict[str, int] = {}
        self._captcha_paused: set[str] = set()
        self._quota_paused: dict[MediaKind, set[str]] = {
            MediaKind.VIDEO: set(),
            MediaKind.IMAGE: set(),
        }
        self._active_progress: dict[int, tuple[JobResult, int]] = {}
        # Batch đang chạy (None khi chưa chạy hoặc đã xong): add_jobs nhét job
        # mới vào đây để dùng các luồng còn trống.
        self._queue: asyncio.Queue[Job] | None = None
        self._results: dict[int, JobResult] = {}
        self._job_list: list[Job] = []
        self._workers: list[asyncio.Task[None]] = []
        set_progress_handler = getattr(self._client, "set_progress_handler", None)
        if callable(set_progress_handler):
            set_progress_handler(self._capture_client_progress)

    def _capture_client_progress(self, progress: ClientProgress) -> None:
        active = self._active_progress.get(progress.job_index)
        if active is None:
            return
        base, worker_id = active
        if base.account != progress.account:
            return
        machine = self._machine_of(progress.account)
        current = replace(base, status=JobStatus.RUNNING, stage=progress.stage)
        current = replace(
            current,
            machine=machine or current.machine,
            muse_request_id=progress.request_id or current.muse_request_id,
            muse_conversation_id=(
                progress.conversation_id or current.muse_conversation_id
            ),
        )
        self._active_progress[progress.job_index] = (current, worker_id)
        self._emit(EventKind.JOB_UPDATE, result=current, worker=worker_id)
        where = f" · {machine}" if machine else ""
        self._log(
            f"[{progress.job_index}] {PROGRESS_LOG_LABELS[progress.stage]}{where}",
            worker_id,
        )

    def _machine_of(self, account: str) -> str | None:
        machine_of = getattr(self._client, "machine_of", None)
        return machine_of(account) if callable(machine_of) else None

    def _report_attempt(self, machine: str | None, outcome: Outcome, error: str | None) -> None:
        if self._on_attempt is None:
            return
        try:
            self._on_attempt(machine or "Máy chủ", None if outcome == Outcome.SUCCESS else (error or ""))
        except Exception as exc:  # noqa: BLE001 — theo dõi lỗi không được làm hỏng job
            self._log(f"Lỗi khi theo dõi lượt chạy job: {exc}")

    def cancel(self) -> None:
        self._cancelled.set()

    @property
    def is_cancelled(self) -> bool:
        return self._cancelled.is_set()

    def _emit(self, kind: EventKind, message: str = "", **extra: object) -> None:
        if self._on_event is None:
            return
        self._on_event(RunnerEvent(kind=kind, message=message, **extra))  # type: ignore[arg-type]

    def _log(self, message: str, worker: int | None = None) -> None:
        self._emit(EventKind.LOG, message, worker=worker)

    async def run(self, jobs: Iterable[Job]) -> tuple[JobResult, ...]:
        job_list = tuple(jobs)
        if not job_list:
            return ()

        self._cancelled.clear()
        self._captcha_attempts.clear()
        self._captcha_paused.clear()
        for paused in self._quota_paused.values():
            paused.clear()
        results: dict[int, JobResult] = {job.index: JobResult(job=job) for job in job_list}
        self._results = results
        self._job_list = list(job_list)
        self._workers = []
        try:
            self._output_dir.mkdir(parents=True, exist_ok=True)
            queue: asyncio.Queue[Job] = asyncio.Queue()
            for job in job_list:
                queue.put_nowait(job)
            self._queue = queue

            worker_count = min(self._concurrency, len(job_list))
            self._log(f"Bat dau {len(job_list)} job voi {worker_count} luong")
            self._spawn_workers(worker_count)
            await self._wait_for_workers()
        except asyncio.CancelledError:
            self._queue = None
            self._cancelled.set()
            await self._cancel_workers(self._workers)
            self._terminalize_incomplete(
                tuple(self._job_list), results, status=JobStatus.SKIPPED, error="da huy"
            )
            raise
        except Exception as exc:
            self._queue = None
            self._cancelled.set()
            await self._cancel_workers(self._workers)
            self._terminalize_incomplete(
                tuple(self._job_list),
                results,
                status=JobStatus.FAILED,
                error=f"loi he thong: {safe_error_text(str(exc))}",
            )
            raise
        self._queue = None
        job_list = tuple(self._job_list)

        # Khi người dùng dừng batch, các job chưa kịp vào worker vẫn phải có
        # trạng thái kết thúc rõ ràng để lịch sử không treo ở "Đang chờ".
        if self._cancelled.is_set():
            self._terminalize_incomplete(
                job_list, results, status=JobStatus.SKIPPED, error="da huy"
            )

        ordered = tuple(results[job.index] for job in job_list)
        succeeded = sum(1 for r in ordered if r.status == JobStatus.DONE)
        self._emit(EventKind.FINISHED, f"Xong: {succeeded}/{len(ordered)} thanh cong")
        return ordered

    def add_jobs(self, jobs: Iterable[Job]) -> bool:
        """Thêm job vào batch đang chạy, mở thêm luồng nếu còn chỗ.

        Trả False khi batch chưa chạy, đã xong hoặc đã bị dừng: người gọi tự mở
        batch mới sau.
        """
        queue = self._queue
        if queue is None or self._cancelled.is_set():
            return False
        added = 0
        for job in jobs:
            current = self._results.get(job.index)
            if current is not None and current.status in {JobStatus.PENDING, JobStatus.RUNNING}:
                continue
            if current is None:
                self._job_list.append(job)
            self._results[job.index] = JobResult(job=job)
            queue.put_nowait(job)
            added += 1
        self._spawn_workers(min(self._concurrency - self._active_workers(), queue.qsize()))
        if added:
            self._log(f"Them {added} job vao batch dang chay")
        return True

    def set_concurrency(self, count: int) -> None:
        """Đổi số luồng giữa chừng: thêm luồng ngay nếu còn job chờ; bớt thì luồng
        thừa tự dừng sau khi xong job đang làm."""
        count = max(1, count)
        if count == self._concurrency:
            return
        self._log(f"So luong: {self._concurrency} -> {count}")
        self._concurrency = count
        queue = self._queue
        if queue is not None and not self._cancelled.is_set():
            self._spawn_workers(min(count - self._active_workers(), queue.qsize()))

    def _active_workers(self) -> int:
        return sum(1 for task in self._workers if not task.done())

    def _spawn_workers(self, count: int) -> None:
        assert self._queue is not None
        for _ in range(max(0, count)):
            worker_id = len(self._workers) + 1
            self._workers.append(
                asyncio.create_task(self._worker(worker_id, self._queue, self._results))
            )

    async def _wait_for_workers(self) -> None:
        """Chờ hết worker, kể cả worker mở thêm khi add_jobs giữa chừng."""
        while pending := [task for task in self._workers if not task.done()]:
            done, _ = await asyncio.wait(pending, return_when=asyncio.FIRST_EXCEPTION)
            for task in done:
                if not task.cancelled() and task.exception() is not None:
                    raise task.exception()

    async def _cancel_workers(self, tasks: list[asyncio.Task[None]]) -> None:
        for task in tasks:
            if not task.done():
                task.cancel()
        if tasks:
            await asyncio.gather(*tasks, return_exceptions=True)

    def _terminalize_incomplete(
        self,
        jobs: tuple[Job, ...],
        results: dict[int, JobResult],
        *,
        status: JobStatus,
        error: str,
    ) -> None:
        for job in jobs:
            current = results[job.index]
            if current.status not in {JobStatus.PENDING, JobStatus.RUNNING}:
                continue
            terminal = replace(
                current,
                status=status,
                error=error,
                finished_at=self._now(),
            )
            results[job.index] = terminal
            self._emit(EventKind.JOB_UPDATE, result=terminal)

    async def _worker(self, worker_id: int, queue: asyncio.Queue[Job], results: dict[int, JobResult]) -> None:
        while not self._cancelled.is_set():
            if self._active_workers() > self._concurrency:
                return  # số luồng vừa giảm (máy worker rời đi)
            try:
                job = queue.get_nowait()
            except asyncio.QueueEmpty:
                return

            started_at = self._now()
            running = replace(
                results[job.index],
                status=JobStatus.RUNNING,
                started_at=started_at,
                finished_at=None,
            )
            results[job.index] = running
            self._emit(EventKind.JOB_UPDATE, result=running, worker=worker_id)

            result = await self._process(job, worker_id, started_at)
            result = replace(
                result,
                started_at=result.started_at or started_at,
                finished_at=self._now(),
            )
            results[job.index] = result
            self._emit(EventKind.JOB_UPDATE, result=result, worker=worker_id)
            queue.task_done()

    async def _acquire(
        self, worker_id: int, job: Job, *, avoid: Iterable[str] = ()
    ) -> Account:
        enforce_quota = job.kind == MediaKind.VIDEO
        # Chạy nhiều máy: chỉ nhận account mà lúc này có máy mở được ngay.
        can_place = getattr(self._client, "can_place", None)
        accept = (
            (lambda account: can_place(account.session, job)) if callable(can_place) else None
        )
        while not self._cancelled.is_set():
            excluded = self._captcha_paused | self._quota_paused[job.kind] | set(avoid)
            try:
                return await self._pool.acquire(
                    self._now(),
                    exclude=excluded,
                    enforce_quota=enforce_quota,
                    accept=accept,
                )
            except NoAccountAvailable:
                if self._pool.remaining_quota(
                    self._now(),
                    exclude=excluded,
                    enforce_quota=enforce_quota,
                ) == 0:
                    if (
                        self._captcha_paused
                        and self._pool.remaining_quota(
                            self._now(), enforce_quota=enforce_quota
                        ) > 0
                    ):
                        raise PoolExhausted(
                            "account tam dung trong luot nay do CAPTCHA"
                        ) from None
                    label = "anh" if job.kind == MediaKind.IMAGE else "video"
                    message = f"het quota {label} tren toan bo pool"
                    region_locked = self._pool.video_blocked_count() if enforce_quota else 0
                    if region_locked:
                        message += f" ({region_locked} account bi Muse khoa video theo khu vuc)"
                    raise PoolExhausted(message) from None
                self._log("Cho account ranh...", worker_id)
                await asyncio.sleep(ACCOUNT_WAIT_INTERVAL)
        raise asyncio.CancelledError

    async def _process(
        self, job: Job, worker_id: int, started_at: datetime
    ) -> JobResult:
        base = JobResult(job=job, started_at=started_at)
        last_error: str | None = None
        retryable_failures = 0
        # Account mà Muse vừa báo hỏng cho job này: lần tạo lại dùng account khác.
        failed_accounts: set[str] = set()
        # Account-level failures remove that account from the available pool.
        # They must not consume the job's transient retry budget, otherwise a
        # fourth valid cookie may never be reached when the first three are out.
        attempt_limit = (
            len(self._pool.snapshot()) + self._config.max_retries + 1
        )

        for attempt in range(1, attempt_limit + 1):
            if self._cancelled.is_set():
                return replace(base, status=JobStatus.SKIPPED, error="da huy", attempts=attempt - 1)

            try:
                account = await self._acquire(worker_id, job, avoid=failed_accounts)
            except PoolExhausted as exc:
                if last_error is not None:
                    return replace(
                        base,
                        status=JobStatus.FAILED,
                        error=last_error,
                        attempts=attempt - 1,
                    )
                return replace(base, status=JobStatus.SKIPPED, error=str(exc), attempts=attempt - 1)
            except asyncio.CancelledError:
                return replace(base, status=JobStatus.SKIPPED, error="da huy", attempts=attempt - 1)

            self._log(f"[{job.index}] {account.key} — lan {attempt}", worker_id)
            # Cho UI thấy account ngay khi nhận, không phải đợi job xong.
            self._emit(
                EventKind.JOB_UPDATE,
                result=replace(
                    base,
                    status=JobStatus.RUNNING,
                    account=account.key,
                    attempts=attempt,
                    stage=ProgressStage.OPEN_BROWSER,
                ),
                worker=worker_id,
            )
            attempt_state = _AttemptState()
            outcome: Outcome | None = None
            result: JobResult | None = None
            try:
                outcome, result = await self._run_once(
                    job, account, worker_id, attempt, started_at, attempt_state
                )
                machine = self._machine_of(account.key)
                if machine:
                    result = replace(result, machine=machine)
                self._report_attempt(machine, outcome, result.error)
                if outcome == Outcome.CAPTCHA_REQUIRED:
                    if self._pool.active_jobs(account.key) <= 1:
                        await self._client.reset_account(account.session)
                        self._log(
                            f"[{job.index}] {account.key}: CAPTCHA tam thoi; tao Cloak context moi",
                            worker_id,
                        )
                    else:
                        # Dựng lại context sẽ giết tab của các job khác đang chạy trên account.
                        self._log(
                            f"[{job.index}] {account.key}: CAPTCHA tam thoi; con job khac "
                            "tren account nen giu context",
                            worker_id,
                        )
                # Đóng trước khi trả account: sau release job khác có thể nhận nó.
                await self._close_account_window(job, account, worker_id, attempt_state.task_id)
                release_kwargs = (
                    {} if job.kind == MediaKind.VIDEO else {"consume_quota": False}
                )
                await self._pool.release(
                    account.key,
                    outcome,
                    self._now(),
                    detail=result.error,
                    **release_kwargs,
                )
            except asyncio.CancelledError:
                cancelled_outcome = outcome or (
                    Outcome.SUBMITTED_UNKNOWN
                    if attempt_state.request_may_have_been_sent
                    else Outcome.TRANSIENT
                )
                detail = result.error if result is not None else "worker bi huy"
                release_kwargs = (
                    {} if job.kind == MediaKind.VIDEO else {"consume_quota": False}
                )
                await asyncio.shield(
                    self._pool.release(
                        account.key,
                        cancelled_outcome,
                        self._now(),
                        detail=detail,
                        **release_kwargs,
                    )
                )
                raise

            assert outcome is not None and result is not None

            if outcome == Outcome.SUCCESS:
                return result

            last_error = result.error
            if outcome == Outcome.CAPTCHA_REQUIRED:
                challenge_count = self._captcha_attempts.get(account.key, 0) + 1
                self._captcha_attempts[account.key] = challenge_count
                can_retry = retryable_failures < self._config.max_retries
                if challenge_count >= 2 or not can_retry:
                    self._captcha_paused.add(account.key)
                    self._log(
                        f"[{job.index}] {account.key}: CAPTCHA van con; "
                        "tam dung account den luot chay sau",
                        worker_id,
                    )
                    return result
                self._log(
                    f"[{job.index}] {account.key}: thu lai 1 lan bang Cloak context moi",
                    worker_id,
                )
                await asyncio.sleep(CAPTCHA_RETRY_DELAY)
                continue
            if outcome == Outcome.VIDEO_UNAVAILABLE:
                # Pool đã khoá video của account này (lâu dài, vẫn làm ảnh). Muse chưa
                # tạo gì nên gửi lại bằng account khác không trùng, không tốn lượt thử.
                self._log(
                    f"[{job.index}] {account.key}: Muse khong cho tao video o khu vuc nay; "
                    "khoa video account, doi account",
                    worker_id,
                )
                continue
            if outcome in {Outcome.AUTH_EXPIRED, Outcome.BLOCKED, Outcome.QUOTA_EXCEEDED}:
                # Lỗi thuộc về account, không phải job — thử lại ngay bằng account khác.
                if outcome == Outcome.QUOTA_EXCEEDED:
                    self._quota_paused[job.kind].add(account.key)
                self._log(f"[{job.index}] {account.key}: {outcome.value}, doi account", worker_id)
                continue
            if outcome == Outcome.FAILED_NO_CREDIT:
                # Muse báo hỏng và không trừ credit, không có video: account khác
                # thường tạo được. Dùng chung ngân sách thử lại với lỗi tạm thời.
                retryable_failures += 1
                if retryable_failures > self._config.max_retries:
                    return result
                failed_accounts.add(account.key)
                self._log(
                    f"[{job.index}] {account.key}: Muse bao hong, khong tru credit; "
                    "tao lai bang account khac",
                    worker_id,
                )
                continue
            if outcome == Outcome.SUBMITTED_UNKNOWN:
                # The request was already accepted. Resubmitting can spend another free
                # credit, so leave it failed for manual retry/recovery instead.
                self._log(f"[{job.index}] da submit; khong tu dong tao lai", worker_id)
                return result
            if outcome == Outcome.ACCEPTED_NO_CREDIT:
                self._log(
                    f"[{job.index}] Muse da nhan prompt nhung khong tru credit; khong submit lai",
                    worker_id,
                )
                return result
            self._log(f"[{job.index}] loi {outcome.value}: {last_error}", worker_id)
            retryable_failures += 1
            if retryable_failures > self._config.max_retries:
                return result

        return replace(
            base,
            status=JobStatus.FAILED,
            error=last_error,
            attempts=attempt_limit,
        )

    async def _run_once(
        self,
        job: Job,
        account: Account,
        worker_id: int,
        attempt: int,
        started_at: datetime,
        attempt_state: _AttemptState,
    ) -> tuple[Outcome, JobResult]:
        base = JobResult(
            job=job,
            account=account.key,
            attempts=attempt,
            started_at=started_at,
        )
        session = account.session
        accepted = False

        try:
            # Đánh dấu trước await: nếu task bị cancel trong lúc gửi, phải coi là
            # có khả năng Muse đã nhận để không tự submit/trừ quota lần hai.
            attempt_state.request_may_have_been_sent = True
            self._active_progress[job.index] = (base, worker_id)
            try:
                submitted = await self._client.submit(session, job)
            finally:
                self._active_progress.pop(job.index, None)
            accepted = True
            attempt_state.task_id = submitted.task_id
            base = replace(
                base,
                muse_request_id=submitted.request_id,
                muse_conversation_id=submitted.conversation_id,
            )
            muse_id = submitted.conversation_id or submitted.request_id
            if muse_id:
                self._log(f"[{job.index}] Muse ID: {muse_id}", worker_id)
            poll = await self._poll_until_done(session, submitted.task_id)
            if poll is None:
                if not self._cancelled.is_set():
                    await self._capture_timeout(job, session, submitted.task_id, worker_id)
                return Outcome.SUBMITTED_UNKNOWN, replace(
                    base, status=JobStatus.FAILED, error="qua han cho ket qua"
                )

            stem = f"{job.index:04d}_{slugify(job.prompt)}"
            video_path = thumbnail_path = None

            if job.kind == MediaKind.IMAGE:
                image_paths: list[Path] = []
                for image_index, image_url in enumerate(poll.image_urls, start=1):
                    suffix = _image_suffix(image_url)
                    path = await self._client.download(
                        session,
                        image_url,
                        self._output_dir / f"{stem}_{image_index:02d}{suffix}",
                    )
                    image_paths.append(path)
                if not image_paths:
                    return Outcome.SUBMITTED_UNKNOWN, replace(
                        base, status=JobStatus.FAILED, error="khong co URL anh"
                    )
                self._log(
                    f"[{job.index}] Luu {len(image_paths)} anh",
                    worker_id,
                )
                return Outcome.SUCCESS, replace(
                    base,
                    status=JobStatus.DONE,
                    image_paths=tuple(image_paths),
                    thumbnail_path=image_paths[0],
                )

            if poll.video_url:
                video_path = await self._download_video(
                    job, session, poll, self._output_dir / f"{stem}.mp4", worker_id
                )
            if poll.thumbnail_url and video_path is not None:
                try:
                    thumbnail_path = await self._client.download(
                        session, poll.thumbnail_url, self._output_dir / f"{stem}.png"
                    )
                except ClientError as exc:
                    # Ảnh xem trước chỉ để hiện trong bảng: không làm hỏng job đã có video.
                    self._log(f"[{job.index}] Khong lay duoc anh xem truoc ({exc})", worker_id)

            if video_path is None:
                return Outcome.SUBMITTED_UNKNOWN, replace(
                    base, status=JobStatus.FAILED, error="khong co URL video"
                )

            self._log(f"[{job.index}] Luu {video_path.name}", worker_id)
            return Outcome.SUCCESS, replace(
                base, status=JobStatus.DONE, video_path=video_path, thumbnail_path=thumbnail_path
            )

        except ClientError as exc:
            base = replace(
                base,
                muse_request_id=exc.request_id or base.muse_request_id,
                muse_conversation_id=(
                    exc.conversation_id or base.muse_conversation_id
                ),
            )
            if exc.screenshot is not None:
                self._log_screenshot(job, exc.screenshot, worker_id)
            request_was_accepted = accepted or exc.request_accepted
            classified = classify(exc.status_code, exc.body)
            if (
                exc.credits_consumed is False
                and classified == Outcome.QUOTA_EXCEEDED
            ):
                # Muse accepted the chat message but explicitly refused to start
                # video generation. This account is exhausted; another account
                # can safely receive the same job without double charging.
                outcome = Outcome.QUOTA_EXCEEDED
            elif classified == Outcome.VIDEO_UNAVAILABLE and job.kind == MediaKind.VIDEO:
                # Muse không cho account này tạo video ở quốc gia/khu vực của nó: chưa
                # có video nào được tạo. Không đòi credits_consumed=False để vẫn bắt
                # được lỗi từ máy worker bản cũ (chỉ gửi về câu trả lời cuối, mã 502).
                outcome = Outcome.VIDEO_UNAVAILABLE
            elif request_was_accepted and exc.retry_safe:
                outcome = Outcome.FAILED_NO_CREDIT
            elif request_was_accepted and exc.credits_consumed is False:
                outcome = Outcome.ACCEPTED_NO_CREDIT
            elif request_was_accepted:
                outcome = Outcome.SUBMITTED_UNKNOWN
            elif classified == Outcome.VIDEO_UNAVAILABLE and job.kind != MediaKind.VIDEO:
                # Câu "video không khả dụng" không nói gì về job ảnh.
                outcome = Outcome.UNKNOWN
            else:
                outcome = classified
            return outcome, replace(base, status=JobStatus.FAILED, error=f"{outcome.value}: {exc}")
        except asyncio.CancelledError:
            raise
        except Exception as exc:  # noqa: BLE001 — một job hỏng không được giết cả batch
            outcome = Outcome.SUBMITTED_UNKNOWN if accepted else classify_exception(exc)
            # Unwrapped Playwright errors can carry the browser's launch
            # command line, proxy credentials included.
            return outcome, replace(
                base, status=JobStatus.FAILED, error=safe_error_text(str(exc))
            )

    async def _download_video(
        self, job: Job, session, poll: PollResult, dest: Path, worker_id: int
    ) -> Path:
        """Tải luồng chính (không logo nếu có), hỏng thì tải các URL dự phòng."""
        urls = (poll.video_url, *poll.fallback_video_urls)
        for number, url in enumerate(urls):
            try:
                path = await self._client.download(session, url, dest)
            except ClientError as exc:
                if number == len(urls) - 1:
                    raise
                self._log(f"[{job.index}] Tai ban chinh loi ({exc}); thu URL du phong", worker_id)
                continue
            if number == 0 and poll.watermark_free:
                self._log(f"[{job.index}] Da tai ban khong logo", worker_id)
            elif poll.watermark_free:
                self._log(f"[{job.index}] Da tai ban CO LOGO (ban khong logo tai loi)", worker_id)
            elif number:
                # Muse: bản dự phòng là các video khác agent gửi trong cùng đoạn chat.
                self._log(f"[{job.index}] Ban chinh tai loi; da tai ban du phong so {number}", worker_id)
            else:
                self._log(f"[{job.index}] Da tai video", worker_id)
            return path
        raise ClientError("khong co URL video", status_code=502)

    async def _close_account_window(
        self, job: Job, account: Account, worker_id: int, task_id: str | None = None
    ) -> None:
        """Lượt chạy xong (kể cả lỗi): trả tab của job; account không còn job nào khác
        thì đóng cửa sổ trình duyệt của account đó."""
        # end_job: client biết account còn job khác (nhiều job song song trên một account).
        end = getattr(self._client, "end_job", None)
        close = getattr(self._client, "close_account", None)
        try:
            if end is not None:
                await end(account.session, job.index, task_id)
            elif close is not None:
                await close(account.session)
        except Exception as exc:  # noqa: BLE001 - dọn cửa sổ không được đổi kết quả job
            self._log(
                f"[{job.index}] {account.key}: khong dong duoc cua so ({safe_error_text(str(exc))})",
                worker_id,
            )

    async def _capture_timeout(self, job: Job, session, task_id: str, worker_id: int) -> None:
        capture = getattr(self._client, "capture_failure", None)
        if capture is None:
            return
        try:
            path = await capture(session, task_id, "qua han cho ket qua")
        except Exception:  # noqa: BLE001 - chỉ là ảnh để xem lại, không đổi kết quả job
            return
        if path is not None:
            self._log_screenshot(job, path, worker_id)

    def _log_screenshot(self, job: Job, path: Path, worker_id: int) -> None:
        self._log(f"[{job.index}] Ảnh màn hình lỗi: {path.parent.name}/{path.name}", worker_id)

    async def _poll_until_done(self, session, task_id: str):
        loop = asyncio.get_running_loop()
        started = loop.time()
        deadline = started + self._config.poll_timeout
        while loop.time() < deadline:
            if self._cancelled.is_set():
                return None
            remaining = deadline - loop.time()
            poll_task = asyncio.create_task(self._client.poll(session, task_id))
            cancel_task = asyncio.create_task(self._cancelled.wait())
            try:
                done, _ = await asyncio.wait(
                    {poll_task, cancel_task},
                    timeout=remaining,
                    return_when=asyncio.FIRST_COMPLETED,
                )
                if cancel_task in done or poll_task not in done:
                    return None
                poll = poll_task.result()
            finally:
                for task in (poll_task, cancel_task):
                    if not task.done():
                        task.cancel()
                cleanup_done, cleanup_pending = await asyncio.wait(
                    {poll_task, cancel_task}, timeout=POLL_CANCEL_GRACE
                )
                for task in cleanup_done:
                    _consume_task_result(task)
                for task in cleanup_pending:
                    task.add_done_callback(_consume_task_result)
            if poll.done:
                return poll
            if poll.continued:
                # Muse Pro vừa được nhắn "tiếp": chờ lượt mới đủ poll_timeout như lúc đầu.
                started = loop.time()
                deadline = started + self._config.poll_timeout
            if poll.ready_in_seconds:
                promised = min(poll.ready_in_seconds * MUSE_ETA_SLACK, MAX_MUSE_ETA_WAIT)
                deadline = max(deadline, started + promised)
            remaining = deadline - loop.time()
            if remaining > 0:
                await asyncio.sleep(min(self._config.poll_interval, remaining))
        return None
