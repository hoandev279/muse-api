"""Pool account: cấp phát account còn quota cho worker, và cập nhật trạng thái sau mỗi job.

Account là immutable — mọi chuyển trạng thái tạo bản sao mới qua dataclasses.replace.
Pool giữ bản mới nhất trong dict và bảo vệ bằng asyncio.Lock.
"""

from __future__ import annotations

import asyncio
from collections import Counter
from collections.abc import Callable, Collection, Sequence
from dataclasses import dataclass, replace
from datetime import UTC, date, datetime, timedelta
from enum import StrEnum
from typing import Protocol
from zoneinfo import ZoneInfo

from muse.errors import Outcome
from muse.session_store import Session


class AccountState(StrEnum):
    READY = "ready"
    COOLDOWN = "cooldown"
    EXPIRED = "expired"
    BLOCKED = "blocked"


# Trạng thái không tự hồi phục trong ngày — không cấp phát nữa cho tới khi export cookie mới.
TERMINAL_STATES = frozenset({AccountState.EXPIRED, AccountState.BLOCKED})


@dataclass(frozen=True)
class Account:
    session: Session
    state: AccountState = AccountState.READY
    used_today: int = 0
    quota_day: date | None = None
    last_error: str | None = None
    last_used: datetime | None = None
    # Số job (ảnh + video) xong trong ngày quota hiện tại; về 0 khi sang ngày như used_today.
    total_success: int = 0
    session_validated_at: datetime | None = None
    # Muse báo account này không được tạo video ở quốc gia/khu vực của nó: không nhận
    # job video nữa (ảnh vẫn nhận). Lâu dài, không tự mở khi sang ngày hay đổi cookie;
    # mở tay trên giao diện.
    video_blocked_at: datetime | None = None

    @property
    def key(self) -> str:
        return self.session.account


class AccountStateBackend(Protocol):
    def load(self, session: Session) -> Account | None: ...

    def save(self, account: Account, updated_at: datetime) -> None: ...


@dataclass(frozen=True)
class QuotaPolicy:
    per_day: int = 2
    reset_hour: int = 0
    timezone: str = "UTC"

    def __post_init__(self) -> None:
        if self.per_day < 1:
            raise ValueError("per_day phải >= 1")
        if not 0 <= self.reset_hour <= 23:
            raise ValueError("reset_hour phải trong khoảng 0-23")

    def current_day(self, now: datetime) -> date:
        local = now.astimezone(ZoneInfo(self.timezone))
        if local.hour < self.reset_hour:
            return (local - timedelta(days=1)).date()
        return local.date()


class NoAccountAvailable(RuntimeError):
    """Không còn account nào sẵn sàng."""


class AccountPool:
    def __init__(
        self,
        sessions: tuple[Session, ...],
        policy: QuotaPolicy,
        store: AccountStateBackend | None = None,
        *,
        per_account: int = 1,
    ) -> None:
        if not sessions:
            raise ValueError("pool cần ít nhất 1 session")
        self._policy = policy
        self._store = store
        self._accounts: dict[str, Account] = {
            session.account: (store.load(session) if store else None) or Account(session=session)
            for session in sessions
        }
        # Số job đang chạy trên từng account (Muse chạy song song được nhiều đoạn chat
        # trên cùng máy ảo của account, mỗi job một tab).
        self._leases: Counter[str] = Counter()
        # Account bị giữ cho việc ngoài job (kiểm tra đăng nhập): không job nào nhận.
        self._held: set[str] = set()
        self._per_account = max(1, per_account)
        self._lock = asyncio.Lock()

    @property
    def per_account(self) -> int:
        return self._per_account

    def set_per_account(self, count: int) -> None:
        """Số job tối đa chạy cùng lúc trên một account; đổi được giữa batch."""
        self._per_account = max(1, int(count))

    def active_jobs(self, key: str) -> int:
        return self._leases[key]

    def _refresh_quota(self, account: Account, today: date) -> Account:
        """Sang ngày mới thì reset bộ đếm (video hôm nay và tổng job xong hôm nay); COOLDOWN vì
        hết quota được mở lại."""
        if account.quota_day == today:
            return account
        state = AccountState.READY if account.state == AccountState.COOLDOWN else account.state
        last_error = None if account.state == AccountState.COOLDOWN else account.last_error
        return replace(
            account,
            used_today=0,
            total_success=0,
            quota_day=today,
            state=state,
            last_error=last_error,
        )

    def _is_available(
        self, account: Account, now: datetime, *, enforce_quota: bool = True
    ) -> bool:
        if account.state in TERMINAL_STATES:
            return False
        # enforce_quota = job video (job ảnh không tính quota).
        if enforce_quota and account.video_blocked_at is not None:
            return False
        if enforce_quota and account.state == AccountState.COOLDOWN:
            return False
        if enforce_quota and account.used_today >= self._policy.per_day:
            return False
        return not (
            account.session.is_expired(now)
            and account.session_validated_at is None
        )

    def _has_slot(self, account: Account, *, enforce_quota: bool) -> bool:
        """Còn chỗ cho thêm một job: chưa đủ số job song song, và (với video) job đang
        chạy cộng số đã dùng chưa chạm quota — không để N job cùng lúc vượt quota."""
        running = self._leases[account.key]
        if account.key in self._held or running >= self._per_account:
            return False
        return not (enforce_quota and account.used_today + running >= self._policy.per_day)

    def _rotation_key(self, account: Account) -> tuple[int, int, float]:
        """Xoay vòng: ưu tiên account đang ít job nhất (rải job ra nhiều máy ảo trước khi
        chồng lên một account), rồi account dùng ít nhất hôm nay, hoà thì lấy cái lâu
        chưa dùng nhất.

        Không dùng thứ tự dict, nếu không account đầu danh sách sẽ bị vắt cạn
        quota trước khi account thứ hai được đụng tới.
        """
        last_used = account.last_used.timestamp() if account.last_used else 0.0
        return (self._leases[account.key], account.used_today, last_used)

    async def acquire(
        self,
        now: datetime,
        *,
        exclude: Collection[str] = (),
        enforce_quota: bool = True,
        accept: Callable[[Account], bool] | None = None,
    ) -> Account:
        """Lấy account rảnh còn quota theo vòng xoay. Ném NoAccountAvailable nếu không còn.

        accept: chỉ nhận account mà hàm này đồng ý (vd. còn máy chạy được nó ngay).
        """
        today = self._policy.current_day(now)
        async with self._lock:
            candidates: list[Account] = []
            for key, account in self._accounts.items():
                refreshed = self._refresh_quota(account, today)
                if refreshed is not account:
                    self._accounts[key] = refreshed
                if (
                    key in exclude
                    or not self._has_slot(refreshed, enforce_quota=enforce_quota)
                    or not self._is_available(
                        refreshed, now, enforce_quota=enforce_quota
                    )
                    or (accept is not None and not accept(refreshed))
                ):
                    continue
                candidates.append(refreshed)

            if not candidates:
                raise NoAccountAvailable("không còn account nào sẵn sàng")

            chosen = min(candidates, key=self._rotation_key)
            issued = replace(chosen, last_used=now)
            self._accounts[chosen.key] = issued
            self._leases[chosen.key] += 1
            return issued

    async def release(
        self,
        key: str,
        outcome: Outcome,
        now: datetime,
        detail: str | None = None,
        *,
        consume_quota: bool = True,
    ) -> Account:
        today = self._policy.current_day(now)
        async with self._lock:
            self._leases[key] -= 1
            if self._leases[key] <= 0:
                del self._leases[key]
            account = self._accounts[key]
            updated = self._apply_outcome(
                self._refresh_quota(account, today),
                outcome,
                detail,
                consume_quota=consume_quota,
                now=now,
            )
            self._accounts[key] = updated
            if self._store is not None:
                self._store.save(updated, now)
            return updated

    def is_in_use(self, key: str) -> bool:
        return self._leases[key] > 0 or key in self._held

    async def remove(self, keys: Collection[str]) -> tuple[str, ...]:
        """Bỏ account khỏi pool (sắp xoá hẳn khỏi kho). Account đang chạy job hoặc đang
        bị giữ thì để lại; trả về các account đã bỏ."""
        async with self._lock:
            removed = tuple(
                key for key in dict.fromkeys(keys)
                if key in self._accounts and not self.is_in_use(key)
            )
            for key in removed:
                del self._accounts[key]
            return removed

    async def hold(self, key: str) -> bool:
        """Giữ account cho việc ngoài job (kiểm tra đăng nhập): không job nào nhận nó
        tới khi unhold. False nếu account đang chạy job hoặc không còn trong pool."""
        async with self._lock:
            if self.is_in_use(key) or key not in self._accounts:
                return False
            self._held.add(key)
            return True

    async def unhold(self, key: str) -> None:
        async with self._lock:
            self._held.discard(key)

    async def upsert_session(self, session: Session) -> Account:
        return (await self.upsert_sessions((session,)))[0]

    async def upsert_sessions(self, sessions: Sequence[Session]) -> list[Account]:
        """Thêm/thay cookie các tài khoản ngay trong pool đang chạy (nhập cookie lúc batch chạy).

        Trạng thái đọc lại từ store y như lúc nạp toàn bộ, nên cookie mới mở lại
        được tài khoản EXPIRED/BLOCKED. Account đang được job giữ vẫn giữ lease;
        lượt sau mới dùng cookie mới.

        Đọc store ở luồng phụ (SQL Server mỗi tài khoản một lượt): nhập trăm file
        không được chặn event loop. Account đổi trong lúc đọc (job vừa xong) thì
        giữ số liệu đang có trong bộ nhớ, chỉ thay cookie.
        """
        before = {session.account: self._accounts.get(session.account) for session in sessions}
        store = self._store
        loaded: list[Account | None] = (
            await asyncio.to_thread(lambda: [store.load(session) for session in sessions])
            if store is not None
            else [None] * len(sessions)
        )
        accounts: list[Account] = []
        async with self._lock:
            for session, state in zip(sessions, loaded, strict=True):
                current = self._accounts.get(session.account)
                if current is not None and current is not before[session.account]:
                    account = replace(current, session=session)
                elif state is not None:
                    account = state
                elif current is not None:
                    account = replace(current, session=session)
                else:
                    account = Account(session=session)
                self._accounts[session.account] = account
                accounts.append(account)
        return accounts

    async def apply_session_validation(
        self,
        key: str,
        *,
        valid: bool,
        now: datetime,
        detail: str | None = None,
    ) -> Account | None:
        """Apply a read-only login check without touching quota/account history."""

        async with self._lock:
            account = self._accounts.get(key)
            if account is None:
                return None

            if valid:
                if account.state != AccountState.EXPIRED:
                    return account
                updated = replace(
                    account,
                    state=AccountState.READY,
                    last_error=None,
                    session_validated_at=now,
                )
            else:
                updated = replace(
                    account,
                    state=AccountState.EXPIRED,
                    last_error=detail or "session expired",
                    session_validated_at=None,
                )

            self._accounts[key] = updated
            if self._store is not None:
                self._store.save(updated, now)
            return updated

    async def set_video_blocked(
        self,
        key: str,
        blocked: bool,
        now: datetime,
        detail: str | None = None,
    ) -> Account | None:
        """Khoá/mở khoá tay việc nhận job video của một account (ảnh không ảnh hưởng)."""
        async with self._lock:
            account = self._accounts.get(key)
            if account is None:
                return None
            if blocked:
                updated = replace(
                    account,
                    video_blocked_at=account.video_blocked_at or now,
                    last_error=detail or account.last_error,
                )
            else:
                was_region = account.video_blocked_at is not None
                updated = replace(
                    account,
                    video_blocked_at=None,
                    last_error=None if was_region else account.last_error,
                )
            if updated == account:
                return account
            self._accounts[key] = updated
            if self._store is not None:
                self._store.save(updated, now)
            return updated

    def video_blocked_count(self) -> int:
        return sum(1 for account in self._accounts.values() if account.video_blocked_at is not None)

    def _apply_outcome(
        self,
        account: Account,
        outcome: Outcome,
        detail: str | None,
        *,
        consume_quota: bool = True,
        now: datetime | None = None,
    ) -> Account:
        if outcome == Outcome.VIDEO_UNAVAILABLE:
            # Không trừ lượt, không đổi state: account vẫn làm ảnh được.
            return replace(
                account,
                video_blocked_at=account.video_blocked_at or now or datetime.now(UTC),
                last_error=detail,
            )
        if outcome == Outcome.SUCCESS:
            if not consume_quota:
                return replace(
                    account,
                    total_success=account.total_success + 1,
                    last_error=None,
                )
            used = account.used_today + 1
            state = AccountState.COOLDOWN if used >= self._policy.per_day else AccountState.READY
            return replace(
                account,
                used_today=used,
                total_success=account.total_success + 1,
                state=state,
                last_error=None,
                # Vừa ra video thật: khu vực đã cho phép lại.
                video_blocked_at=None,
            )

        if outcome == Outcome.SUBMITTED_UNKNOWN:
            # Không biết Muse có trừ credit hay không thì không được biến phỏng
            # đoán thành số lượt đã dùng. Runner vẫn không submit lại cùng job;
            # request kế tiếp sẽ cho Muse xác nhận quota bằng response thật.
            return replace(
                account,
                state=account.state if not consume_quota else AccountState.READY,
                last_error=detail,
            )

        if outcome in {
            Outcome.ACCEPTED_NO_CREDIT,
            Outcome.FAILED_NO_CREDIT,
            Outcome.CAPTCHA_REQUIRED,
        }:
            # An explicit no-credit response and a rejected CAPTCHA challenge
            # do not reduce the local daily quota.
            return replace(
                account,
                state=account.state if not consume_quota else AccountState.READY,
                last_error=detail,
            )

        if outcome == Outcome.QUOTA_EXCEEDED:
            # Muse có thể tính theo credit/model chứ không theo số video. Giữ
            # nguyên số video đã xác nhận thay vì ghi giả used_today=per_day.
            return replace(
                account,
                state=(account.state if not consume_quota else AccountState.COOLDOWN),
                last_error=detail,
            )
        if outcome == Outcome.AUTH_EXPIRED:
            return replace(
                account,
                state=AccountState.EXPIRED,
                last_error=detail,
                session_validated_at=None,
            )
        if outcome == Outcome.BLOCKED:
            return replace(account, state=AccountState.BLOCKED, last_error=detail)

        # RATE_LIMITED / TRANSIENT / UNKNOWN xảy ra trước khi biết Muse đã nhận
        # prompt, nên chưa trừ quota và vẫn cho account thử lại.
        return replace(
            account,
            state=account.state if not consume_quota else AccountState.READY,
            last_error=detail,
        )

    @property
    def policy(self) -> QuotaPolicy:
        return self._policy

    def set_policy(self, policy: QuotaPolicy) -> None:
        """Đổi quota mà KHÔNG mất số đã dùng — dựng pool mới sẽ xoá sạch lịch sử trong ngày.

        Nâng quota thì account đang cooldown được mở lại ngay.
        """
        self._policy = policy
        for key, account in self._accounts.items():
            if (
                account.state == AccountState.COOLDOWN
                and account.used_today < policy.per_day
                and not account.last_error
            ):
                updated = replace(account, state=AccountState.READY)
                self._accounts[key] = updated
                if self._store is not None:
                    self._store.save(updated, datetime.now(UTC))

    def snapshot(self) -> tuple[Account, ...]:
        return tuple(self._accounts.values())

    def stats(self) -> dict[str, int]:
        counts = {state.value: 0 for state in AccountState}
        for account in self._accounts.values():
            counts[account.state.value] += 1
        return counts

    def usage(self, now: datetime) -> tuple[dict[str, object], ...]:
        """Số lần dùng của từng account hôm nay, cho UI hiển thị."""
        today = self._policy.current_day(now)
        return tuple(
            {
                "account": account.key,
                "login_identity": refreshed.session.login_identity
                or (account.key if "@" in account.key else ""),
                "used": refreshed.used_today,
                "quota": self._policy.per_day,
                "total": refreshed.total_success,
                "state": refreshed.state.value,
                "video_blocked": refreshed.video_blocked_at is not None,
                "video_blocked_at": (
                    refreshed.video_blocked_at.isoformat() if refreshed.video_blocked_at else ""
                ),
                "error": refreshed.last_error or "",
                "added_at": refreshed.session.first_added(),
                "cookie_changed_at": refreshed.session.last_changed(),
            }
            for account in self._accounts.values()
            if (refreshed := self._refresh_quota(account, today))
        )

    def remaining_quota(
        self,
        now: datetime,
        *,
        exclude: Collection[str] = (),
        enforce_quota: bool = True,
    ) -> int:
        today = self._policy.current_day(now)
        total = 0
        for account in self._accounts.values():
            if account.key in exclude:
                continue
            refreshed = self._refresh_quota(account, today)
            if refreshed.state in TERMINAL_STATES:
                continue
            if (
                refreshed.session.is_expired(now)
                and refreshed.session_validated_at is None
            ):
                continue
            if enforce_quota:
                if refreshed.state == AccountState.COOLDOWN or refreshed.video_blocked_at is not None:
                    continue
                total += max(0, self._policy.per_day - refreshed.used_today)
            else:
                total += 1
        return total
