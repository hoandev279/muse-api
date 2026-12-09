from __future__ import annotations

import asyncio
from datetime import UTC, datetime, timedelta
from pathlib import Path

import pytest

from muse.accounts import AccountPool, AccountState, QuotaPolicy
from muse.client import (
    ClientError,
    MockBehavior,
    MockClient,
    PollResult,
    ProgressStage,
    SubmitResult,
)
from muse.config import RunnerConfig
from muse.jobs import MediaKind, build_jobs
from muse.runner import JobStatus, Runner, slugify
from muse.session_store import Session

FAST = MockBehavior(submit_delay=0.0, poll_delay=0.0, polls_until_done=1)
FAST_CONFIG = RunnerConfig(concurrency=2, poll_interval=0.01, poll_timeout=5.0, max_retries=2)


def make_pool(count: int = 4, per_day: int = 2) -> AccountPool:
    sessions = tuple(
        Session(account=f"acc{i}@gmail.com", cookies={"sid": str(i)}, local_storage={}, source=Path(f"{i}.json"))
        for i in range(count)
    )
    return AccountPool(sessions, QuotaPolicy(per_day=per_day, timezone="UTC"))


def make_runner(
    tmp_path: Path,
    client=None,
    pool=None,
    config=None,
    events=None,
    now=None,
    output_dir: Path | None = None,
) -> Runner:
    return Runner(
        pool=pool or make_pool(),
        client=client or MockClient(FAST),
        config=config or FAST_CONFIG,
        output_dir=output_dir or tmp_path,
        on_event=events.append if events is not None else None,
        now=now,
    )


async def test_all_jobs_complete_and_write_files(tmp_path: Path) -> None:
    runner = make_runner(tmp_path)
    jobs = build_jobs(("canh bien", "canh rung", "canh nui"))

    results = await runner.run(jobs)

    assert [r.status for r in results] == [JobStatus.DONE] * 3
    for result in results:
        assert result.video_path is not None and result.video_path.exists()
        assert result.thumbnail_path is not None and result.thumbnail_path.exists()
        assert result.thumbnail_path.read_bytes().startswith(b"\x89PNG")


async def test_image_jobs_download_all_images_without_using_video_quota(
    tmp_path: Path,
) -> None:
    pool = make_pool(count=1, per_day=1)
    runner = make_runner(tmp_path, pool=pool)
    jobs = build_jobs(
        ("portrait one", "portrait two"),
        kind=MediaKind.IMAGE,
        model="muse-image",
        ratio="1:1",
    )

    results = await runner.run(jobs)

    assert [result.status for result in results] == [JobStatus.DONE, JobStatus.DONE]
    assert all(result.video_path is None for result in results)
    assert all(len(result.image_paths) == 2 for result in results)
    assert all(path.read_bytes().startswith(b"\x89PNG") for result in results for path in result.image_paths)
    assert pool.remaining_quota(datetime.now(UTC)) == 1


async def test_runner_emits_detailed_submission_progress(tmp_path: Path) -> None:
    events = []
    runner = make_runner(tmp_path, events=events)

    await runner.run(build_jobs(("canh bien",)))

    stages = [
        event.result.stage
        for event in events
        if event.result is not None and event.result.stage is not None
    ]
    assert stages == [
        ProgressStage.OPEN_BROWSER,
        ProgressStage.ENTER_PROMPT,
        ProgressStage.SUBMITTED,
        ProgressStage.GENERATING,
    ]


async def test_results_keep_input_order_despite_concurrency(tmp_path: Path) -> None:
    runner = make_runner(tmp_path, config=RunnerConfig(concurrency=4, poll_interval=0.01, poll_timeout=5.0))
    jobs = build_jobs(tuple(f"prompt {i}" for i in range(8)))

    results = await runner.run(jobs)

    assert [r.job.index for r in results] == list(range(1, 9))


async def test_each_job_uses_a_distinct_account_until_quota(tmp_path: Path) -> None:
    pool = make_pool(count=2, per_day=1)
    runner = make_runner(tmp_path, pool=pool)

    results = await runner.run(build_jobs(("a", "b")))

    assert {r.account for r in results} == {"acc0@gmail.com", "acc1@gmail.com"}


async def test_jobs_beyond_pool_quota_are_skipped_not_hung(tmp_path: Path) -> None:
    pool = make_pool(count=1, per_day=1)
    runner = make_runner(tmp_path, pool=pool)

    results = await asyncio.wait_for(runner.run(build_jobs(("a", "b", "c"))), timeout=5)

    assert results[0].status == JobStatus.DONE
    assert [r.status for r in results[1:]] == [JobStatus.SKIPPED] * 2
    assert all("het quota" in (r.error or "") for r in results[1:])


class QuotaThenOkClient(MockClient):
    """Account đầu tiên báo hết credit; runner phải đổi account chứ không fail job."""

    def __init__(self) -> None:
        super().__init__(FAST)
        self.rejected: list[str] = []

    async def submit(self, session, job) -> SubmitResult:
        if not self.rejected:
            self.rejected.append(session.account)
            raise ClientError("het credit", status_code=200, body='{"message":"insufficient credit"}')
        return await super().submit(session, job)


class AcceptedQuotaThenOkClient(MockClient):
    """Muse accepts chat, then says this account cannot afford generation."""

    def __init__(self) -> None:
        super().__init__(FAST)
        self.task_accounts: dict[str, str] = {}
        self.submissions: dict[str, SubmitResult] = {}
        self.quota_account: str | None = None

    async def submit(self, session, job) -> SubmitResult:
        submitted = await super().submit(session, job)
        self.task_accounts[submitted.task_id] = session.account
        self.submissions[submitted.task_id] = submitted
        if self.quota_account is None:
            self.quota_account = session.account
        return submitted

    async def poll(self, session, task_id: str) -> PollResult:
        if self.task_accounts[task_id] == self.quota_account:
            submitted = self.submissions[task_id]
            raise ClientError(
                "Muse không đủ video credits: cần 8, chỉ còn 2 hôm nay",
                status_code=429,
                body="insufficient video credits",
                request_accepted=True,
                credits_consumed=False,
                request_id=submitted.request_id,
                conversation_id=submitted.conversation_id,
            )
        return await super().poll(session, task_id)


async def test_account_level_error_retries_on_another_account(tmp_path: Path) -> None:
    pool = make_pool(count=3)
    client = QuotaThenOkClient()
    runner = make_runner(tmp_path, client=client, pool=pool)

    results = await runner.run(build_jobs(("a",)))

    assert results[0].status == JobStatus.DONE
    assert results[0].account != client.rejected[0]
    assert results[0].attempts == 2

    cooled = next(a for a in pool.snapshot() if a.key == client.rejected[0])
    assert cooled.state == AccountState.COOLDOWN


async def test_accepted_quota_response_switches_cookie_without_retry_budget(
    tmp_path: Path,
) -> None:
    pool = make_pool(count=2)
    client = AcceptedQuotaThenOkClient()
    runner = make_runner(
        tmp_path,
        client=client,
        pool=pool,
        config=RunnerConfig(
            concurrency=1,
            poll_interval=0.01,
            poll_timeout=5.0,
            max_retries=0,
        ),
    )

    result = (await runner.run(build_jobs(("a",))))[0]

    assert result.status == JobStatus.DONE
    assert result.account != client.quota_account
    assert result.attempts == 2
    assert result.muse_request_id == "mock-request-0002"
    assert result.muse_conversation_id == "mock-conversation-0002"
    exhausted = next(a for a in pool.snapshot() if a.key == client.quota_account)
    assert exhausted.state == AccountState.COOLDOWN


REGION_REPLY = (
    "Mình vẫn không thể làm được việc này — tạo video không khả dụng cho tài khoản này "
    "ở quốc gia/khu vực của bạn."
)


class RegionBlockedClient(MockClient):
    """Các account trong `blocked` bị Muse chặn tạo video theo khu vực; ảnh vẫn làm được."""

    def __init__(self, blocked: set[str], *, legacy_worker: bool = False) -> None:
        super().__init__(FAST)
        self.blocked = blocked
        self.legacy_worker = legacy_worker
        self.task_accounts: dict[str, str] = {}
        self.task_kinds: dict[str, MediaKind] = {}
        self.region_refusals: list[str] = []

    async def submit(self, session, job) -> SubmitResult:
        submitted = await super().submit(session, job)
        self.task_accounts[submitted.task_id] = session.account
        self.task_kinds[submitted.task_id] = job.kind
        return submitted

    async def poll(self, session, task_id: str) -> PollResult:
        account = self.task_accounts[task_id]
        if account in self.blocked and self.task_kinds[task_id] == MediaKind.VIDEO:
            self.region_refusals.append(account)
            if self.legacy_worker:
                # Máy worker bản cũ: hết lượt nhắn thúc, báo 502 kèm câu trả lời cuối.
                raise ClientError(
                    f"Muse trả lời nhưng không gửi kết quả: {REGION_REPLY}",
                    status_code=502, body=REGION_REPLY, request_accepted=True,
                )
            raise ClientError(
                f"Muse từ chối: {REGION_REPLY}", status_code=200, body=REGION_REPLY,
                request_accepted=True, credits_consumed=False,
            )
        return await super().poll(session, task_id)


@pytest.mark.parametrize("legacy_worker", [False, True])
async def test_region_blocked_account_is_video_locked_and_job_moves_on(
    tmp_path: Path, legacy_worker: bool
) -> None:
    pool = make_pool(count=4)
    blocked = {"acc0@gmail.com", "acc1@gmail.com", "acc2@gmail.com"}
    client = RegionBlockedClient(blocked, legacy_worker=legacy_worker)
    runner = make_runner(
        tmp_path,
        client=client,
        pool=pool,
        config=RunnerConfig(concurrency=1, poll_interval=0.01, poll_timeout=5.0, max_retries=0),
    )

    result = (await runner.run(build_jobs(("a",))))[0]

    # Ba account bị chặn không tốn lượt thử lại (max_retries=0) và job vẫn xong.
    assert result.status == JobStatus.DONE
    assert result.account == "acc3@gmail.com"
    assert sorted(client.region_refusals) == sorted(blocked)
    locked = {a.key for a in pool.snapshot() if a.video_blocked_at is not None}
    assert locked == blocked
    assert all(a.state == AccountState.READY for a in pool.snapshot())
    assert all(a.used_today == 0 for a in pool.snapshot() if a.key in blocked)

    # Job sau không gửi vào account đã khoá nữa; job ảnh vẫn dùng được chúng.
    client.region_refusals.clear()
    later = await runner.run(build_jobs(("b",)))
    assert later[0].status == JobStatus.DONE
    assert client.region_refusals == []
    images = await runner.run(build_jobs(("c", "d", "e"), kind=MediaKind.IMAGE))
    assert all(r.status == JobStatus.DONE for r in images)
    assert {r.account for r in images} & blocked


async def test_every_account_region_blocked_fails_with_the_muse_reason(tmp_path: Path) -> None:
    pool = make_pool(count=2)
    client = RegionBlockedClient({"acc0@gmail.com", "acc1@gmail.com"})
    runner = make_runner(tmp_path, client=client, pool=pool)

    result = (await runner.run(build_jobs(("a",))))[0]
    assert result.status == JobStatus.FAILED
    assert "video_unavailable" in (result.error or "")

    skipped = (await runner.run(build_jobs(("b",))))[0]
    assert skipped.status == JobStatus.SKIPPED
    assert "khoa video theo khu vuc" in (skipped.error or "")


class AlwaysAuthFailClient(MockClient):
    async def submit(self, session, job) -> SubmitResult:
        raise ClientError("het han", status_code=401, body="")


class CaptchaThenOkClient(MockClient):
    def __init__(self) -> None:
        super().__init__(FAST)
        self.submit_calls = 0
        self.reset_accounts: list[str] = []

    async def submit(self, session, job) -> SubmitResult:
        self.submit_calls += 1
        if self.submit_calls == 1:
            raise ClientError(
                "Muse risk control 710022004",
                status_code=403,
                body="captcha risk control 710022004",
                request_accepted=False,
                credits_consumed=False,
            )
        return await super().submit(session, job)

    async def reset_account(self, session) -> None:
        self.reset_accounts.append(session.account)


async def test_captcha_resets_context_and_retries_without_double_charging(tmp_path: Path) -> None:
    pool = make_pool(count=1, per_day=2)
    client = CaptchaThenOkClient()
    runner = make_runner(tmp_path, client=client, pool=pool)

    results = await runner.run(build_jobs(("a",)))

    assert results[0].status == JobStatus.DONE
    assert results[0].attempts == 2
    assert client.submit_calls == 2
    assert client.reset_accounts == ["acc0@gmail.com"]
    assert pool.usage(datetime.now(UTC))[0]["used"] == 1


class AlwaysCaptchaClient(CaptchaThenOkClient):
    async def submit(self, session, job) -> SubmitResult:
        self.submit_calls += 1
        raise ClientError(
            "Muse risk control 710022004",
            status_code=403,
            body="captcha risk control 710022004",
            request_accepted=False,
            credits_consumed=False,
        )


async def test_captcha_retries_only_once_then_pauses_account_for_the_batch(tmp_path: Path) -> None:
    pool = make_pool(count=1, per_day=2)
    client = AlwaysCaptchaClient()
    runner = make_runner(
        tmp_path,
        client=client,
        pool=pool,
        config=RunnerConfig(concurrency=1, poll_interval=0.01, poll_timeout=1, max_retries=2),
    )

    results = await runner.run(build_jobs(("a", "b")))

    assert results[0].status == JobStatus.FAILED
    assert results[0].attempts == 2
    assert results[1].status == JobStatus.SKIPPED
    assert "CAPTCHA" in (results[1].error or "")
    assert client.submit_calls == 2
    assert client.reset_accounts == ["acc0@gmail.com"] * 2
    assert pool.remaining_quota(datetime.now(UTC)) == 2


async def test_expired_cookies_mark_accounts_and_fail_job(tmp_path: Path) -> None:
    pool = make_pool(count=3)
    runner = make_runner(tmp_path, client=AlwaysAuthFailClient(), pool=pool)

    results = await runner.run(build_jobs(("a",)))

    assert results[0].status == JobStatus.FAILED
    assert pool.stats()["expired"] == 3


class NeverDoneClient(MockClient):
    async def poll(self, session, task_id: str) -> PollResult:
        return PollResult(done=False)


class HangingPollClient(MockClient):
    def __init__(self, behavior) -> None:
        super().__init__(behavior)
        self.poll_started = asyncio.Event()
        self.poll_cancelled = asyncio.Event()

    async def poll(self, session, task_id: str) -> PollResult:
        self.poll_started.set()
        try:
            await asyncio.Event().wait()
            raise AssertionError("unreachable")
        finally:
            self.poll_cancelled.set()


class CancellationResistantPollClient(MockClient):
    def __init__(self, behavior) -> None:
        super().__init__(behavior)
        self.release_poll = asyncio.Event()
        self.poll_finished = asyncio.Event()

    async def poll(self, session, task_id: str) -> PollResult:
        del session, task_id
        try:
            await asyncio.Event().wait()
        except asyncio.CancelledError:
            await self.release_poll.wait()
        finally:
            self.poll_finished.set()
        return PollResult(done=False)


class ExplicitNoCreditSpentClient(MockClient):
    async def poll(self, session, task_id: str) -> PollResult:
        raise ClientError(
            "can't generate the video; no credits were used",
            status_code=503,
            body="generation failed",
            credits_consumed=False,
        )


class PromisedSlowClient(MockClient):
    """Muse báo "be ready in ..." dài hơn poll_timeout, rồi trả video sau 0.15 s."""

    def __init__(self, behavior, ready_in: float | None) -> None:
        super().__init__(behavior)
        self.ready_in = ready_in
        self.first_poll: float | None = None

    async def poll(self, session, task_id: str) -> PollResult:
        now = asyncio.get_running_loop().time()
        self.first_poll = self.first_poll or now
        if now - self.first_poll < 0.15:
            return PollResult(done=False, ready_in_seconds=self.ready_in)
        return await super().poll(session, task_id)


@pytest.mark.parametrize(("ready_in", "status"), [(1.0, JobStatus.DONE), (None, JobStatus.FAILED)])
async def test_poll_waits_as_long_as_muse_promised(
    tmp_path: Path, ready_in: float | None, status: JobStatus
) -> None:
    config = RunnerConfig(concurrency=1, poll_interval=0.01, poll_timeout=0.05, max_retries=0)
    runner = make_runner(tmp_path, client=PromisedSlowClient(FAST, ready_in), config=config)

    results = await asyncio.wait_for(runner.run(build_jobs(("a",))), timeout=5)

    assert results[0].status == status


class ContinuingClient(MockClient):
    """Muse Pro: client nhắn "tiếp" đều đặn (trước khi hết hạn), ra video sau 0.3 s."""

    def __init__(self, behavior, continued: bool) -> None:
        super().__init__(behavior)
        self.continued = continued
        self.first_poll: float | None = None
        self.last_continue: float | None = None

    async def poll(self, session, task_id: str) -> PollResult:
        now = asyncio.get_running_loop().time()
        self.first_poll = self.first_poll or now
        if now - self.first_poll < 0.3:
            nudge = self.continued and (
                self.last_continue is None or now - self.last_continue >= 0.04
            )
            if nudge:
                self.last_continue = now
            return PollResult(done=False, continued=nudge)
        return await super().poll(session, task_id)


@pytest.mark.parametrize(("continued", "status"), [(True, JobStatus.DONE), (False, JobStatus.FAILED)])
async def test_each_pro_tiep_restarts_the_poll_deadline(
    tmp_path: Path, continued: bool, status: JobStatus
) -> None:
    config = RunnerConfig(concurrency=1, poll_interval=0.01, poll_timeout=0.12, max_retries=0)
    runner = make_runner(tmp_path, client=ContinuingClient(FAST, continued), config=config)

    results = await asyncio.wait_for(runner.run(build_jobs(("a",))), timeout=5)

    assert results[0].status == status


async def test_poll_timeout_fails_job_without_hanging(tmp_path: Path) -> None:
    config = RunnerConfig(concurrency=1, poll_interval=0.01, poll_timeout=0.05, max_retries=0)
    runner = make_runner(tmp_path, client=NeverDoneClient(FAST), config=config)

    results = await asyncio.wait_for(runner.run(build_jobs(("a",))), timeout=5)

    assert results[0].status == JobStatus.FAILED
    assert "qua han" in results[0].error


async def test_failure_screenshots_are_logged_for_errors_and_timeouts(tmp_path: Path) -> None:
    shot = tmp_path / "errors" / "0001_loi.png"

    class TimeoutWithCapture(NeverDoneClient):
        captured: list[str] = []

        async def capture_failure(self, session, task_id: str, reason: str):
            self.captured.append(reason)
            return shot

    class FailingWithScreenshot(MockClient):
        async def poll(self, session, task_id: str) -> PollResult:
            error = ClientError(
                "something went wrong; please try again",
                status_code=503,
                body="generation failed",
                request_accepted=True,
            )
            error.screenshot = shot
            raise error

    config = RunnerConfig(concurrency=1, poll_interval=0.01, poll_timeout=0.05, max_retries=0)
    for client, error in (
        (TimeoutWithCapture(FAST), "qua han"),
        (FailingWithScreenshot(FAST), "something went wrong"),
    ):
        events: list = []
        runner = make_runner(tmp_path, client=client, config=config, events=events)
        results = await asyncio.wait_for(runner.run(build_jobs(("a",))), timeout=5)

        assert results[0].status == JobStatus.FAILED and error in results[0].error
        logs = [event.message for event in events if event.kind.value == "log"]
        assert any("Ảnh màn hình lỗi: errors/0001_loi.png" in line for line in logs)
    assert TimeoutWithCapture.captured == ["qua han cho ket qua"]


class MuseFailsFirstClient(MockClient):
    """Muse báo hỏng, không trừ credit cho `failures` lần đầu rồi mới tạo được."""

    def __init__(self, behavior, failures: int) -> None:
        super().__init__(behavior)
        self.failures = failures
        self.accounts: list[str] = []

    async def submit(self, session, job):
        self.accounts.append(session.account)
        return await super().submit(session, job)

    async def poll(self, session, task_id: str) -> PollResult:
        if len(self.accounts) <= self.failures:
            raise ClientError(
                "can't generate the video",
                status_code=503,
                body="generation failed",
                request_accepted=True,
                credits_consumed=False,
                retry_safe=True,
            )
        return await super().poll(session, task_id)


class CleanStreamClient(MockClient):
    """Trả luồng không logo + bản có logo dự phòng; luồng sạch có thể tải hỏng."""

    def __init__(self, behavior, *, clean_fails: bool) -> None:
        super().__init__(behavior)
        self.clean_fails = clean_fails
        self.downloaded: list[str] = []

    async def poll(self, session, task_id: str) -> PollResult:
        result = await super().poll(session, task_id)
        if not result.done:
            return result
        return PollResult(
            done=True,
            video_url="https://v16-muse.muse.ai/clean.mp4",
            thumbnail_url=result.thumbnail_url,
            fallback_video_urls=(result.video_url,),
            watermark_free=True,
        )

    async def download(self, session, url: str, dest: Path) -> Path:
        if dest.suffix == ".mp4":
            self.downloaded.append(url)
            if self.clean_fails and url.endswith("clean.mp4"):
                raise ClientError("403 het han", status_code=403)
        return await super().download(session, url, dest)


async def test_clean_stream_is_downloaded_first_and_logo_version_is_the_fallback(
    tmp_path: Path,
) -> None:
    for clean_fails in (False, True):
        events: list = []
        client = CleanStreamClient(FAST, clean_fails=clean_fails)
        runner = make_runner(tmp_path / str(clean_fails), client=client, events=events)

        results = await runner.run(build_jobs(("a",)))

        assert results[0].status == JobStatus.DONE
        assert results[0].video_path is not None and results[0].video_path.exists()
        logs = [event.message for event in events if event.kind.value == "log"]
        if clean_fails:
            assert len(client.downloaded) == 2 and not client.downloaded[1].endswith("clean.mp4")
            assert any("thu URL du phong" in line for line in logs)
            assert any("CO LOGO (ban khong logo tai loi)" in line for line in logs)
        else:
            assert client.downloaded == ["https://v16-muse.muse.ai/clean.mp4"]
            assert any("ban khong logo" in line for line in logs)


async def test_retry_safe_muse_failure_is_recreated_on_another_account(tmp_path: Path) -> None:
    pool = make_pool(count=3)
    client = MuseFailsFirstClient(FAST, failures=2)
    config = RunnerConfig(concurrency=1, poll_interval=0.01, poll_timeout=5.0, max_retries=2)
    runner = make_runner(tmp_path, client=client, pool=pool, config=config)

    results = await runner.run(build_jobs(("a",)))

    assert results[0].status == JobStatus.DONE and results[0].attempts == 3
    assert len(set(client.accounts)) == 3, "moi lan tao lai phai dung account khac"
    used = {account.key: account.used_today for account in pool.snapshot()}
    assert used == {client.accounts[0]: 0, client.accounts[1]: 0, client.accounts[2]: 1}


async def test_each_attempt_closes_its_account_window_before_the_account_is_released(
    tmp_path: Path,
) -> None:
    pool = make_pool(count=3)

    class ClosingClient(MuseFailsFirstClient):
        def __init__(self) -> None:
            super().__init__(FAST, failures=1)
            self.closed: list[tuple[str, bool]] = []

        async def close_account(self, session) -> None:
            # Còn đang giữ account: chưa job nào khác nhận được nó.
            self.closed.append((session.account, pool.is_in_use(session.account)))

    client = ClosingClient()
    config = RunnerConfig(concurrency=1, poll_interval=0.01, poll_timeout=5.0, max_retries=2)
    runner = make_runner(tmp_path, client=client, pool=pool, config=config)

    results = await runner.run(build_jobs(("a",)))

    assert results[0].status == JobStatus.DONE
    # Lần 1 Muse báo hỏng, lần 2 thành công: cả hai cửa sổ đều được đóng.
    assert client.closed == [(client.accounts[0], True), (client.accounts[1], True)]


async def test_retry_safe_failures_stop_after_max_retries(tmp_path: Path) -> None:
    client = MuseFailsFirstClient(FAST, failures=99)
    config = RunnerConfig(concurrency=1, poll_interval=0.01, poll_timeout=5.0, max_retries=1)
    runner = make_runner(tmp_path, client=client, pool=make_pool(count=4), config=config)

    results = await runner.run(build_jobs(("a",)))

    assert results[0].status == JobStatus.FAILED
    assert results[0].error == "failed_no_credit: can't generate the video"
    assert len(client.accounts) == 2


async def test_retry_safe_failure_on_the_only_account_reports_the_muse_error(
    tmp_path: Path,
) -> None:
    client = MuseFailsFirstClient(FAST, failures=99)
    runner = make_runner(tmp_path, client=client, pool=make_pool(count=1), config=FAST_CONFIG)

    results = await asyncio.wait_for(runner.run(build_jobs(("a",))), timeout=5)

    assert results[0].status == JobStatus.FAILED
    assert results[0].error == "failed_no_credit: can't generate the video"
    assert client.accounts == ["acc0@gmail.com"]


async def test_total_poll_timeout_stops_one_hung_poll_call(tmp_path: Path) -> None:
    pool = make_pool(count=1, per_day=2)
    client = HangingPollClient(FAST)
    config = RunnerConfig(
        concurrency=1,
        poll_interval=0.01,
        poll_timeout=0.05,
        max_retries=3,
    )
    runner = make_runner(tmp_path, client=client, config=config, pool=pool)

    results = await asyncio.wait_for(
        runner.run(build_jobs(("a",))),
        timeout=0.5,
    )

    assert results[0].status == JobStatus.FAILED
    assert results[0].attempts == 1
    assert "qua han" in (results[0].error or "")


async def test_poll_timeout_does_not_hang_on_cancellation_resistant_browser_call(
    tmp_path: Path,
) -> None:
    pool = make_pool(count=1, per_day=2)
    client = CancellationResistantPollClient(FAST)
    config = RunnerConfig(
        concurrency=1,
        poll_interval=0.01,
        poll_timeout=0.02,
        max_retries=0,
    )
    runner = make_runner(tmp_path, client=client, config=config, pool=pool)

    results = await asyncio.wait_for(
        runner.run(build_jobs(("a",))),
        timeout=1.0,
    )
    client.release_poll.set()
    await asyncio.wait_for(client.poll_finished.wait(), timeout=1.0)

    assert results[0].status == JobStatus.FAILED
    assert "qua han" in (results[0].error or "")
    assert client._counter == 1
    assert pool.remaining_quota(datetime.now(UTC)) == 2


async def test_cancel_promptly_interrupts_hung_poll_and_cleans_up(tmp_path: Path) -> None:
    pool = make_pool(count=1, per_day=2)
    client = HangingPollClient(FAST)
    config = RunnerConfig(
        concurrency=1,
        poll_interval=0.01,
        poll_timeout=30,
        max_retries=3,
    )
    runner = make_runner(tmp_path, client=client, config=config, pool=pool)
    run_task = asyncio.create_task(runner.run(build_jobs(("a",))))
    await asyncio.wait_for(client.poll_started.wait(), timeout=0.5)

    runner.cancel()
    results = await asyncio.wait_for(run_task, timeout=0.5)

    assert client.poll_cancelled.is_set()
    assert results[0].status == JobStatus.FAILED
    assert results[0].attempts == 1
    assert client._counter == 1
    assert pool.remaining_quota(datetime.now(UTC)) == 2


async def test_explicit_no_credit_spent_does_not_reduce_local_quota(tmp_path: Path) -> None:
    pool = make_pool(count=1, per_day=2)
    config = RunnerConfig(concurrency=1, poll_interval=0.01, poll_timeout=1, max_retries=3)
    client = ExplicitNoCreditSpentClient(FAST)
    runner = make_runner(
        tmp_path,
        client=client,
        pool=pool,
        config=config,
    )

    results = await runner.run(build_jobs(("a",)))

    assert results[0].status == JobStatus.FAILED
    assert results[0].attempts == 1
    assert client._counter == 1
    assert pool.remaining_quota(datetime.now(UTC)) == 2


async def test_accepted_job_is_never_resubmitted_after_poll_timeout(tmp_path: Path) -> None:
    client = NeverDoneClient(FAST)
    config = RunnerConfig(concurrency=1, poll_interval=0.01, poll_timeout=0.04, max_retries=3)
    pool = make_pool(count=1, per_day=2)
    runner = make_runner(tmp_path, client=client, config=config, pool=pool)

    results = await asyncio.wait_for(runner.run(build_jobs(("a",))), timeout=5)

    assert results[0].status == JobStatus.FAILED
    assert results[0].attempts == 1
    assert client._counter == 1
    assert pool.remaining_quota(datetime.now(UTC)) == 2


class AcceptedButUnconfirmedClient(MockClient):
    def __init__(self) -> None:
        super().__init__(FAST)
        self.submit_calls = 0

    async def submit(self, session, job) -> SubmitResult:
        self.submit_calls += 1
        raise ClientError(
            "đã bấm gửi nhưng không thấy URL hội thoại",
            status_code=503,
            request_accepted=True,
        )


async def test_uncertain_submit_is_not_counted_and_never_retried(tmp_path: Path) -> None:
    pool = make_pool(count=1, per_day=2)
    client = AcceptedButUnconfirmedClient()
    runner = make_runner(
        tmp_path,
        client=client,
        pool=pool,
        config=RunnerConfig(concurrency=1, poll_interval=0.01, poll_timeout=1, max_retries=3),
    )

    results = await runner.run(build_jobs(("a",)))

    assert results[0].status == JobStatus.FAILED
    assert results[0].attempts == 1
    assert client.submit_calls == 1
    assert pool.remaining_quota(datetime.now(UTC)) == 2


async def test_cancel_stops_remaining_jobs(tmp_path: Path) -> None:
    client = MockClient(MockBehavior(submit_delay=0.05, poll_delay=0.05, polls_until_done=2))
    runner = make_runner(tmp_path, client=client, config=RunnerConfig(concurrency=1, poll_interval=0.01, poll_timeout=5.0))

    task = asyncio.create_task(runner.run(build_jobs(tuple(f"p{i}" for i in range(10)))))
    await asyncio.sleep(0.15)
    runner.cancel()
    results = await asyncio.wait_for(task, timeout=5)

    assert runner.is_cancelled
    assert any(r.status != JobStatus.DONE for r in results)


async def test_events_are_emitted_for_ui(tmp_path: Path) -> None:
    events: list = []
    runner = make_runner(tmp_path, events=events)

    await runner.run(build_jobs(("a", "b")))

    kinds = [e.kind.value for e in events]
    assert "log" in kinds
    assert kinds.count("job_update") >= 4, "moi job phai co it nhat 1 running + 1 ket thuc"
    assert kinds[-1] == "finished"


async def test_results_and_events_include_start_and_finish_times(tmp_path: Path) -> None:
    events: list = []
    current = datetime(2026, 9, 2, 1, 2, 3, tzinfo=UTC)

    def advancing_now() -> datetime:
        nonlocal current
        value = current
        current += timedelta(seconds=1)
        return value

    runner = make_runner(tmp_path, events=events, now=advancing_now)

    result = (await runner.run(build_jobs(("a",))))[0]
    updates = [event.result for event in events if event.result is not None]

    assert result.started_at is not None
    assert result.finished_at is not None
    assert result.finished_at > result.started_at
    assert updates[0].status == JobStatus.RUNNING
    assert updates[0].started_at == result.started_at
    assert updates[-1].finished_at == result.finished_at


async def test_cancel_marks_never_started_jobs_as_finished_skips(tmp_path: Path) -> None:
    client = MockClient(MockBehavior(submit_delay=0.05, poll_delay=0.05, polls_until_done=3))
    runner = make_runner(
        tmp_path,
        client=client,
        config=RunnerConfig(concurrency=1, poll_interval=0.01, poll_timeout=5.0),
    )

    task = asyncio.create_task(runner.run(build_jobs(tuple(f"p{i}" for i in range(5)))))
    await asyncio.sleep(0.02)
    runner.cancel()
    results = await asyncio.wait_for(task, timeout=5)

    skipped = [result for result in results if result.status == JobStatus.SKIPPED]
    assert skipped
    assert all(result.finished_at is not None for result in skipped)
    assert any(result.started_at is None for result in skipped)


async def test_infrastructure_failure_terminalizes_every_job(tmp_path: Path) -> None:
    events: list = []
    output_file = tmp_path / "not-a-directory"
    output_file.write_text("occupied", encoding="utf-8")
    jobs = build_jobs(("a", "b"))
    runner = make_runner(tmp_path, events=events, output_dir=output_file)

    with pytest.raises(FileExistsError):
        await runner.run(jobs)

    terminal = {
        event.result.job.index: event.result
        for event in events
        if event.result is not None and event.result.status == JobStatus.FAILED
    }
    assert set(terminal) == {1, 2}
    assert all(result.finished_at is not None for result in terminal.values())


class ReleaseCrashPool(AccountPool):
    def __init__(self, *args, **kwargs) -> None:
        super().__init__(*args, **kwargs)
        self.crashed = False

    async def release(self, key, outcome, now, detail=None):
        released = await super().release(key, outcome, now, detail)
        if not self.crashed:
            self.crashed = True
            raise RuntimeError("state persistence crashed")
        return released


async def test_sibling_worker_cancellation_releases_its_account(tmp_path: Path) -> None:
    sessions = tuple(
        Session(
            account=f"acc{i}@gmail.com",
            cookies={"sid": str(i)},
            local_storage={},
            source=Path(f"{i}.json"),
        )
        for i in range(2)
    )
    pool = ReleaseCrashPool(sessions, QuotaPolicy(per_day=5, timezone="UTC"))
    client = MockClient(
        MockBehavior(submit_delay=0.02, poll_delay=0.2, polls_until_done=2)
    )
    runner = make_runner(
        tmp_path,
        pool=pool,
        client=client,
        config=RunnerConfig(
            concurrency=2, poll_interval=0.01, poll_timeout=5.0, max_retries=0
        ),
    )

    with pytest.raises(RuntimeError, match="state persistence crashed"):
        await runner.run(build_jobs(("a", "b")))

    acquired = {
        (await pool.acquire(datetime.now(UTC))).key,
        (await pool.acquire(datetime.now(UTC))).key,
    }
    assert acquired == {session.account for session in sessions}


async def test_empty_job_list_is_noop(tmp_path: Path) -> None:
    assert await make_runner(tmp_path).run(()) == ()


@pytest.mark.parametrize(
    ("text", "expected"),
    [
        ("Deep in the palace archives", "deep_in_the_palace_archives"),
        ("một chiếc lá vàng rơi, đầm sen", "mot_chiec_la_vang_roi_dam_sen"),
        ("  !!!  ", "video"),
        ("a" * 100, "a" * 40),
    ],
)
def test_slugify(text: str, expected: str) -> None:
    assert slugify(text) == expected


async def test_jobs_added_mid_batch_start_at_once_on_a_free_thread(tmp_path: Path) -> None:
    release = asyncio.Event()

    class SlowFirstJob(MockClient):
        async def submit(self, session, job):
            if job.index == 1:
                await release.wait()
            return await super().submit(session, job)

    events: list = []
    runner = make_runner(tmp_path, client=SlowFirstJob(FAST), events=events)
    first, second = build_jobs(("cham", "nhanh"))
    batch = asyncio.create_task(runner.run((first,)))
    await asyncio.sleep(0.05)

    assert runner.add_jobs((second,)) is True
    for _ in range(300):
        done = {
            event.result.job.index
            for event in events
            if getattr(event, "result", None) is not None
            and event.result.status == JobStatus.DONE
        }
        if 2 in done:
            break
        await asyncio.sleep(0.01)
    # Job thêm sau đã xong trong khi job đầu vẫn đang chạy: không phải chờ batch.
    assert done == {2} and not batch.done()

    release.set()
    results = await batch
    assert [result.status for result in results] == [JobStatus.DONE, JobStatus.DONE]
    assert runner.add_jobs(build_jobs(("muon",), start_index=3)) is False


async def test_one_account_runs_several_jobs_at_once_and_ends_each_by_its_task(
    tmp_path: Path,
) -> None:
    pool = make_pool(count=1, per_day=10)
    pool.set_per_account(3)

    class EndingClient(MockClient):
        def __init__(self) -> None:
            super().__init__(MockBehavior(submit_delay=0.05, poll_delay=0.0, polls_until_done=2))
            self.active = 0
            self.peak = 0
            self.ended: list[tuple[int, bool]] = []

        async def submit(self, session, job):
            self.active += 1
            self.peak = max(self.peak, self.active)
            return await super().submit(session, job)

        async def end_job(self, session, job_index, task_id) -> None:
            self.active -= 1
            self.ended.append((job_index, task_id is not None))

        async def close_account(self, session) -> None:
            raise AssertionError("có end_job thì không đóng cả cửa sổ account")

    client = EndingClient()
    config = RunnerConfig(concurrency=3, poll_interval=0.01, poll_timeout=5.0, max_retries=0)
    runner = make_runner(tmp_path, client=client, pool=pool, config=config)

    results = await runner.run(build_jobs(("a", "b", "c")))

    assert [r.status for r in results] == [JobStatus.DONE] * 3
    assert client.peak == 3, "ba job chạy cùng lúc trên một account"
    assert sorted(client.ended) == [(1, True), (2, True), (3, True)]
    assert not pool.is_in_use(pool.snapshot()[0].key)
    assert pool.snapshot()[0].used_today == 3
