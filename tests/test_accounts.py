from __future__ import annotations

from datetime import UTC, date, datetime
from pathlib import Path

import pytest

from muse.accounts import Account, AccountPool, AccountState, NoAccountAvailable, QuotaPolicy
from muse.errors import Outcome
from muse.session_store import Session

TZ = "Asia/Ho_Chi_Minh"


def make_session(account: str, expires_at: datetime | None = None) -> Session:
    return Session(
        account=account,
        cookies={"sid": f"token-{account}"},
        local_storage={},
        source=Path(f"{account}.json"),
        expires_at=expires_at,
    )


def make_pool(count: int = 2, per_day: int = 2) -> AccountPool:
    sessions = tuple(make_session(f"acc{i}@gmail.com") for i in range(count))
    return AccountPool(sessions, QuotaPolicy(per_day=per_day, reset_hour=0, timezone=TZ))


class RecordingStateStore:
    def __init__(self, account: Account) -> None:
        self.account = account
        self.saved: list[tuple[Account, datetime]] = []

    def load(self, session: Session) -> Account | None:
        return self.account if session.account == self.account.key else None

    def save(self, account: Account, updated_at: datetime) -> None:
        self.saved.append((account, updated_at))


NOW = datetime(2026, 9, 1, 10, 0, tzinfo=UTC)


async def test_acquire_returns_distinct_accounts_while_in_use() -> None:
    pool = make_pool(count=2)

    first = await pool.acquire(NOW)
    second = await pool.acquire(NOW)

    assert first.key != second.key
    with pytest.raises(NoAccountAvailable):
        await pool.acquire(NOW)


async def test_success_increments_usage_then_cools_down_at_quota() -> None:
    pool = make_pool(count=1, per_day=2)

    account = await pool.acquire(NOW)
    updated = await pool.release(account.key, Outcome.SUCCESS, NOW)
    assert updated.used_today == 1
    assert updated.state == AccountState.READY

    account = await pool.acquire(NOW)
    updated = await pool.release(account.key, Outcome.SUCCESS, NOW)
    assert updated.used_today == 2
    assert updated.state == AccountState.COOLDOWN

    with pytest.raises(NoAccountAvailable):
        await pool.acquire(NOW)


async def test_quota_resets_next_day() -> None:
    pool = make_pool(count=1, per_day=1)

    account = await pool.acquire(NOW)
    await pool.release(account.key, Outcome.SUCCESS, NOW)
    with pytest.raises(NoAccountAvailable):
        await pool.acquire(NOW)

    tomorrow = NOW.replace(day=2)
    reopened = await pool.acquire(tomorrow)
    assert reopened.used_today == 0
    assert reopened.state == AccountState.READY


@pytest.mark.parametrize(
    ("outcome", "expected"),
    [
        (Outcome.QUOTA_EXCEEDED, AccountState.COOLDOWN),
        (Outcome.AUTH_EXPIRED, AccountState.EXPIRED),
        (Outcome.BLOCKED, AccountState.BLOCKED),
        (Outcome.CAPTCHA_REQUIRED, AccountState.READY),
        (Outcome.ACCEPTED_NO_CREDIT, AccountState.READY),
        (Outcome.RATE_LIMITED, AccountState.READY),
        (Outcome.TRANSIENT, AccountState.READY),
    ],
)
async def test_outcome_maps_to_state(outcome: Outcome, expected: AccountState) -> None:
    pool = make_pool(count=1)
    account = await pool.acquire(NOW)

    updated = await pool.release(account.key, outcome, NOW, detail="chi tiet")

    assert updated.state == expected
    assert updated.last_error == "chi tiet"


async def test_terminal_states_survive_day_rollover() -> None:
    pool = make_pool(count=1)
    account = await pool.acquire(NOW)
    await pool.release(account.key, Outcome.AUTH_EXPIRED, NOW)

    with pytest.raises(NoAccountAvailable):
        await pool.acquire(NOW.replace(day=5))


async def test_expired_cookie_is_never_issued() -> None:
    stale = make_session("old@gmail.com", expires_at=datetime(2020, 1, 1, tzinfo=UTC))
    pool = AccountPool((stale,), QuotaPolicy(per_day=2, timezone=TZ))

    with pytest.raises(NoAccountAvailable):
        await pool.acquire(NOW)


async def test_transient_failure_does_not_consume_quota() -> None:
    pool = make_pool(count=1, per_day=2)

    account = await pool.acquire(NOW)
    await pool.release(account.key, Outcome.TRANSIENT, NOW)

    assert pool.remaining_quota(NOW) == 2


async def test_captcha_challenge_does_not_consume_quota() -> None:
    pool = make_pool(count=1, per_day=2)

    account = await pool.acquire(NOW)
    updated = await pool.release(
        account.key,
        Outcome.CAPTCHA_REQUIRED,
        NOW,
        detail="captcha risk control 710022004",
    )

    assert updated.state == AccountState.READY
    assert updated.used_today == 0
    assert pool.remaining_quota(NOW) == 2


async def test_valid_session_revalidation_revives_expired_and_preserves_usage() -> None:
    session = make_session("expired@gmail.com")
    last_used = NOW.replace(minute=5)
    original = Account(
        session=session,
        state=AccountState.EXPIRED,
        used_today=1,
        quota_day=date(2026, 9, 1),
        last_error="session expired",
        last_used=last_used,
        total_success=7,
    )
    store = RecordingStateStore(original)
    pool = AccountPool((session,), QuotaPolicy(per_day=3, timezone=TZ), store=store)

    updated = await pool.apply_session_validation(
        session.account, valid=True, now=NOW
    )

    assert updated is not None
    assert updated.state == AccountState.READY
    assert updated.last_error is None
    assert (
        updated.used_today,
        updated.quota_day,
        updated.last_used,
        updated.total_success,
    ) == (1, date(2026, 9, 1), last_used, 7)
    assert store.saved == [(updated, NOW)]


@pytest.mark.parametrize("state", [AccountState.BLOCKED, AccountState.COOLDOWN])
async def test_valid_session_revalidation_does_not_clear_other_states(
    state: AccountState,
) -> None:
    session = make_session(f"{state.value}@gmail.com")
    original = Account(session=session, state=state, used_today=1, last_error="keep")
    store = RecordingStateStore(original)
    pool = AccountPool((session,), QuotaPolicy(per_day=3, timezone=TZ), store=store)

    updated = await pool.apply_session_validation(
        session.account, valid=True, now=NOW
    )

    assert updated == original
    assert store.saved == []


async def test_invalid_session_revalidation_marks_expired_and_persists() -> None:
    session = make_session("ready@gmail.com")
    original = Account(session=session, used_today=1, total_success=4)
    store = RecordingStateStore(original)
    pool = AccountPool((session,), QuotaPolicy(per_day=3, timezone=TZ), store=store)

    updated = await pool.apply_session_validation(
        session.account,
        valid=False,
        now=NOW,
        detail="confirmed logout",
    )

    assert updated is not None
    assert updated.state == AccountState.EXPIRED
    assert updated.last_error == "confirmed logout"
    assert updated.used_today == 1
    assert updated.total_success == 4
    assert store.saved == [(updated, NOW)]


async def test_session_revalidation_unknown_account_is_safe() -> None:
    pool = make_pool(count=1)

    assert (
        await pool.apply_session_validation("missing", valid=True, now=NOW)
        is None
    )


async def test_submitted_unknown_does_not_forge_confirmed_usage() -> None:
    pool = make_pool(count=1, per_day=2)

    account = await pool.acquire(NOW)
    updated = await pool.release(
        account.key,
        Outcome.SUBMITTED_UNKNOWN,
        NOW,
        detail="đã gửi nhưng mất kết quả",
    )

    assert updated.used_today == 0
    assert updated.total_success == 0
    assert updated.state == AccountState.READY
    assert pool.remaining_quota(NOW) == 2


async def test_explicit_muse_quota_blocks_account_without_forging_usage() -> None:
    pool = make_pool(count=1, per_day=2)

    account = await pool.acquire(NOW)
    updated = await pool.release(
        account.key,
        Outcome.QUOTA_EXCEEDED,
        NOW,
        detail="Muse không đủ video credits: cần 8, chỉ còn 2 hôm nay",
    )

    assert updated.used_today == 0
    assert updated.state == AccountState.COOLDOWN
    assert pool.usage(NOW)[0]["used"] == 0
    assert pool.remaining_quota(NOW) == 0
    with pytest.raises(NoAccountAvailable):
        await pool.acquire(NOW)


async def test_image_usage_does_not_consume_or_obey_video_quota() -> None:
    pool = make_pool(count=1, per_day=1)
    video_account = await pool.acquire(NOW)
    await pool.release(video_account.key, Outcome.SUCCESS, NOW)

    image_account = await pool.acquire(NOW, enforce_quota=False)
    updated = await pool.release(
        image_account.key, Outcome.SUCCESS, NOW, consume_quota=False
    )

    assert updated.used_today == 1
    assert updated.total_success == 2
    assert updated.state == AccountState.COOLDOWN
    assert pool.remaining_quota(NOW) == 0
    assert pool.remaining_quota(NOW, enforce_quota=False) == 1


async def test_region_video_block_locks_video_jobs_but_keeps_images() -> None:
    pool = make_pool(count=2, per_day=2)
    blocked = await pool.acquire(NOW)
    updated = await pool.release(
        blocked.key, Outcome.VIDEO_UNAVAILABLE, NOW, detail="video không khả dụng ở khu vực"
    )

    assert updated.video_blocked_at == NOW
    assert updated.state == AccountState.READY
    assert updated.used_today == 0
    assert pool.video_blocked_count() == 1
    assert pool.stats()["ready"] == 2
    # Job video chỉ còn account kia; job ảnh vẫn nhận account bị khoá video.
    assert pool.remaining_quota(NOW) == 2
    other = await pool.acquire(NOW)
    assert other.key != blocked.key
    await pool.release(other.key, Outcome.TRANSIENT, NOW)
    for _ in range(3):
        video = await pool.acquire(NOW)
        assert video.key != blocked.key
        await pool.release(video.key, Outcome.TRANSIENT, NOW)
    image_keys = set()
    for _ in range(2):
        image = await pool.acquire(NOW, enforce_quota=False, exclude=image_keys)
        image_keys.add(image.key)
    assert blocked.key in image_keys


async def test_region_video_block_survives_day_rollover_and_image_success() -> None:
    pool = make_pool(count=1, per_day=2)
    account = await pool.acquire(NOW)
    await pool.release(account.key, Outcome.VIDEO_UNAVAILABLE, NOW, detail="khu vực")

    image = await pool.acquire(NOW, enforce_quota=False)
    await pool.release(image.key, Outcome.SUCCESS, NOW, consume_quota=False)
    tomorrow = datetime(2026, 9, 2, 10, 0, tzinfo=UTC)

    assert pool.usage(tomorrow)[0]["video_blocked"] is True
    with pytest.raises(NoAccountAvailable):
        await pool.acquire(tomorrow)
    assert pool.remaining_quota(tomorrow) == 0


async def test_manual_video_unlock_reopens_video_and_persists() -> None:
    session = make_session("acc0@gmail.com")
    store = RecordingStateStore(
        Account(session=session, video_blocked_at=NOW, last_error="video không khả dụng ở khu vực")
    )
    pool = AccountPool((session,), QuotaPolicy(per_day=2, reset_hour=0, timezone=TZ), store)
    with pytest.raises(NoAccountAvailable):
        await pool.acquire(NOW)

    updated = await pool.set_video_blocked(session.account, False, NOW)

    assert updated is not None
    assert updated.video_blocked_at is None
    assert updated.last_error is None
    assert store.saved[-1][0].video_blocked_at is None
    assert (await pool.acquire(NOW)).key == session.account
    assert await pool.set_video_blocked("missing", True, NOW) is None


async def test_manual_video_lock_keeps_first_lock_time() -> None:
    pool = make_pool(count=1)
    key = pool.snapshot()[0].key
    later = datetime(2026, 9, 1, 12, 0, tzinfo=UTC)

    await pool.set_video_blocked(key, True, NOW, detail="khoá tay")
    updated = await pool.set_video_blocked(key, True, later)

    assert updated is not None and updated.video_blocked_at == NOW
    assert pool.usage(NOW)[0]["video_blocked_at"] == NOW.isoformat()


async def test_acquire_rotates_instead_of_draining_first_account() -> None:
    """Xoay vòng: acc0 -> acc1 -> acc2 -> acc0..., KHÔNG phải vắt cạn acc0 trước."""
    pool = make_pool(count=3, per_day=2)
    order: list[str] = []

    for step in range(6):
        account = await pool.acquire(NOW.replace(minute=step))
        order.append(account.key)
        await pool.release(account.key, Outcome.SUCCESS, NOW.replace(minute=step))

    assert order == [
        "acc0@gmail.com",
        "acc1@gmail.com",
        "acc2@gmail.com",
        "acc0@gmail.com",
        "acc1@gmail.com",
        "acc2@gmail.com",
    ]


async def test_rotation_spreads_evenly_across_large_pool() -> None:
    pool = make_pool(count=5, per_day=4)

    for step in range(20):
        account = await pool.acquire(NOW.replace(minute=step))
        await pool.release(account.key, Outcome.SUCCESS, NOW.replace(minute=step))

    used = [entry["used"] for entry in pool.usage(NOW)]
    assert used == [4, 4, 4, 4, 4], "20 job trên 5 account phải chia đều 4/account"


async def test_rotation_skips_busy_accounts_without_reordering() -> None:
    pool = make_pool(count=3, per_day=2)

    first = await pool.acquire(NOW)
    second = await pool.acquire(NOW)
    third = await pool.acquire(NOW)

    assert {first.key, second.key, third.key} == {
        "acc0@gmail.com",
        "acc1@gmail.com",
        "acc2@gmail.com",
    }


async def test_failed_attempt_does_not_advance_rotation_unfairly() -> None:
    """Lỗi tạm không tính là đã dùng, nên account đó vẫn được ưu tiên lượt sau."""
    pool = make_pool(count=2, per_day=2)

    first = await pool.acquire(NOW)
    await pool.release(first.key, Outcome.TRANSIENT, NOW)

    second = await pool.acquire(NOW.replace(minute=1))

    assert second.key != first.key, "account vừa lỗi nên nhường lượt cho account chưa dùng"
    await pool.release(second.key, Outcome.SUCCESS, NOW.replace(minute=1))

    third = await pool.acquire(NOW.replace(minute=2))
    assert third.key == first.key


async def test_usage_reports_per_account_success_count() -> None:
    pool = make_pool(count=2, per_day=3)

    for step in range(3):
        account = await pool.acquire(NOW.replace(minute=step))
        await pool.release(account.key, Outcome.SUCCESS, NOW.replace(minute=step))

    usage = {entry["account"]: entry for entry in pool.usage(NOW)}

    assert usage["acc0@gmail.com"]["used"] == 2
    assert usage["acc1@gmail.com"]["used"] == 1
    assert usage["acc0@gmail.com"]["quota"] == 3


async def test_total_success_resets_with_the_daily_quota() -> None:
    pool = make_pool(count=1, per_day=2)

    account = await pool.acquire(NOW)
    await pool.release(account.key, Outcome.SUCCESS, NOW)
    account = await pool.acquire(NOW)
    await pool.release(account.key, Outcome.SUCCESS, NOW)
    assert pool.usage(NOW)[0]["total"] == 2

    tomorrow = NOW.replace(day=2)
    assert pool.usage(tomorrow)[0]["total"] == 0, "sang ngày mới, chưa chạy gì: về 0"
    account = await pool.acquire(tomorrow)
    await pool.release(account.key, Outcome.SUCCESS, tomorrow)

    entry = pool.usage(tomorrow)[0]
    assert entry["used"] == 1
    assert entry["total"] == 1, "tổng cũng chỉ tính trong ngày"


@pytest.mark.parametrize("per_day", [1, 2, 5, 10])
async def test_quota_limit_is_configurable(per_day: int) -> None:
    pool = make_pool(count=1, per_day=per_day)

    for step in range(per_day):
        account = await pool.acquire(NOW.replace(minute=step))
        await pool.release(account.key, Outcome.SUCCESS, NOW.replace(minute=step))

    assert pool.remaining_quota(NOW) == 0
    with pytest.raises(NoAccountAvailable):
        await pool.acquire(NOW)


async def test_set_policy_keeps_usage_and_reopens_cooldown() -> None:
    """Nâng quota giữa chừng không được xoá số đã dùng — nếu không sẽ tạo quota ảo."""
    pool = make_pool(count=1, per_day=1)

    account = await pool.acquire(NOW)
    await pool.release(account.key, Outcome.SUCCESS, NOW)
    assert pool.stats()["cooldown"] == 1

    pool.set_policy(QuotaPolicy(per_day=3, timezone=TZ))

    assert pool.usage(NOW)[0]["used"] == 1, "số đã dùng phải giữ nguyên"
    assert pool.remaining_quota(NOW) == 2
    reopened = await pool.acquire(NOW)
    assert reopened.state == AccountState.READY


async def test_lowering_policy_does_not_reopen_exhausted_account() -> None:
    pool = make_pool(count=1, per_day=4)
    for step in range(3):
        account = await pool.acquire(NOW.replace(minute=step))
        await pool.release(account.key, Outcome.SUCCESS, NOW.replace(minute=step))

    pool.set_policy(QuotaPolicy(per_day=2, timezone=TZ))

    assert pool.remaining_quota(NOW) == 0
    with pytest.raises(NoAccountAvailable):
        await pool.acquire(NOW)


def test_set_policy_leaves_terminal_states_alone() -> None:
    pool = make_pool(count=1, per_day=1)
    pool.set_policy(QuotaPolicy(per_day=5, timezone=TZ))

    assert pool.policy.per_day == 5


def test_remaining_quota_and_stats() -> None:
    pool = make_pool(count=3, per_day=2)

    assert pool.remaining_quota(NOW) == 6
    assert pool.stats()["ready"] == 3


def test_reset_hour_shifts_quota_day() -> None:
    policy = QuotaPolicy(per_day=2, reset_hour=7, timezone="UTC")

    before = datetime(2026, 9, 2, 6, 0, tzinfo=UTC)
    after = datetime(2026, 9, 2, 8, 0, tzinfo=UTC)

    assert policy.current_day(before).day == 1
    assert policy.current_day(after).day == 2


def test_invalid_policy_rejected() -> None:
    with pytest.raises(ValueError, match="per_day"):
        QuotaPolicy(per_day=0)
    with pytest.raises(ValueError, match="reset_hour"):
        QuotaPolicy(reset_hour=25)


def test_empty_pool_rejected() -> None:
    with pytest.raises(ValueError, match="ít nhất 1 session"):
        AccountPool((), QuotaPolicy())


async def test_upsert_session_adds_a_usable_account_and_keeps_counters_of_existing_ones() -> None:
    pool = make_pool(count=1)
    (existing,) = pool.snapshot()
    leased = await pool.acquire(NOW)
    await pool.release(leased.key, Outcome.SUCCESS, NOW)

    added = await pool.upsert_session(make_session("new@example.com"))
    renewed_session = make_session(existing.key)
    renewed = await pool.upsert_session(renewed_session)

    assert added.state == AccountState.READY and added.used_today == 0
    assert renewed.session is renewed_session
    assert renewed.used_today == 1, "nhập lại cookie không xóa số lượt đã dùng hôm nay"
    assert (await pool.acquire(NOW)).key == "new@example.com"


async def test_per_account_stacks_jobs_only_after_every_account_has_one() -> None:
    pool = make_pool(count=2, per_day=10)
    pool.set_per_account(2)

    first = await pool.acquire(NOW)
    second = await pool.acquire(NOW)
    assert first.key != second.key, "rải sang account rảnh trước khi chồng job"
    third = await pool.acquire(NOW)
    fourth = await pool.acquire(NOW)
    assert {third.key, fourth.key} == {first.key, second.key}
    assert pool.active_jobs(first.key) == 2
    with pytest.raises(NoAccountAvailable):
        await pool.acquire(NOW)

    await pool.release(first.key, Outcome.SUCCESS, NOW)
    assert pool.active_jobs(first.key) == 1
    assert pool.is_in_use(first.key), "còn một job đang chạy"
    assert (await pool.acquire(NOW)).key == first.key


async def test_jobs_in_flight_count_against_the_daily_quota() -> None:
    pool = make_pool(count=1, per_day=2)
    pool.set_per_account(5)

    await pool.acquire(NOW)
    await pool.acquire(NOW)

    with pytest.raises(NoAccountAvailable):
        await pool.acquire(NOW)


async def test_hold_waits_until_every_job_on_the_account_is_done() -> None:
    pool = make_pool(count=1, per_day=10)
    pool.set_per_account(2)
    account = await pool.acquire(NOW)
    await pool.acquire(NOW)

    assert not await pool.hold(account.key)
    await pool.release(account.key, Outcome.SUCCESS, NOW)
    assert not await pool.hold(account.key), "còn một job"
    await pool.release(account.key, Outcome.SUCCESS, NOW)
    assert await pool.hold(account.key)
    with pytest.raises(NoAccountAvailable):
        await pool.acquire(NOW)
    await pool.unhold(account.key)
    assert (await pool.acquire(NOW)).key == account.key
