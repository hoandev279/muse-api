"""Lấy email/SĐT đăng nhập cho các tài khoản chưa có, khi cookie còn sống.

Cookie không mang email; chỉ passport Muse biết, và chỉ trả lời khi phiên còn đăng
nhập. Lấy sẵn lúc này thì sau này cookie bị đăng xuất vẫn biết phải đăng nhập lại
tài khoản nào. Lượt quét cũng phát hiện luôn cookie đã bị đăng xuất (đánh EXPIRED).
"""

from __future__ import annotations

import asyncio
from collections.abc import Awaitable, Callable, Collection
from dataclasses import dataclass
from datetime import UTC, datetime
from typing import Protocol

from muse.accounts import AccountPool, AccountState
from muse.client import ClientError
from muse.session_store import Session

DEFAULT_CONCURRENCY = 3
SKIPPED_STATES = frozenset({AccountState.EXPIRED, AccountState.BLOCKED})


class IdentityClient(Protocol):
    async def fetch_login_identity(self, session: Session) -> str | None: ...

    async def close_account(self, session: Session) -> None: ...


@dataclass(frozen=True)
class IdentitySweepResult:
    checked: int
    found: int
    logged_out: int
    failures: tuple[tuple[str, str], ...] = ()

    @property
    def report(self) -> str:
        text = (
            f"đã kiểm tra {self.checked} tài khoản: {self.found} có email/SĐT, "
            f"{self.logged_out} đã bị đăng xuất"
        )
        if self.failures:
            text += f", {len(self.failures)} lỗi tạm thời"
        return text


def accounts_missing_identity(
    pool: AccountPool, only: Collection[str] | None = None
) -> list[str]:
    return [
        account.key
        for account in pool.snapshot()
        if not account.session.login_identity
        and account.state not in SKIPPED_STATES
        # Đang chạy job: để lượt sau, không mở thêm cửa sổ song song với job.
        and not pool.is_in_use(account.key)
        and (only is None or account.key in only)
    ]


async def sweep_login_identities(
    pool: AccountPool,
    client: IdentityClient,
    save_identity: Callable[[str, str], Awaitable[Session | None]],
    *,
    only: Collection[str] | None = None,
    concurrency: int = DEFAULT_CONCURRENCY,
    on_progress: Callable[[int, int, int, int], None] | None = None,
    now: Callable[[], datetime] | None = None,
) -> IdentitySweepResult:
    """Kiểm tra từng tài khoản chưa có email; caller giữ quyền đóng `client`."""

    clock = now or (lambda: datetime.now(UTC))
    targets = accounts_missing_identity(pool, only)
    sessions = {account.key: account.session for account in pool.snapshot()}
    gate = asyncio.Semaphore(max(1, concurrency))
    checked = found = logged_out = 0
    failures: list[tuple[str, str]] = []

    async def check(key: str) -> None:
        nonlocal checked, found, logged_out
        session = sessions[key]
        async with gate:
            # Danh sách lập từ trước; tới lượt mà account đã bị job nhận (máy chủ hay
            # máy worker) thì để lượt sau, không mở cửa sổ thứ hai cho cùng account.
            if not await pool.hold(key):
                failures.append((key, "đang chạy job, để lượt sau"))
                checked += 1
                if on_progress is not None:
                    on_progress(checked, len(targets), found, logged_out)
                return
            try:
                identity = await client.fetch_login_identity(session)
                saved = await save_identity(key, identity) if identity else None
                if saved is not None:
                    await pool.upsert_session(saved)
                    found += 1
            except ClientError as exc:
                if exc.status_code == 401:
                    await pool.apply_session_validation(
                        key, valid=False, now=clock(), detail=f"Muse đã đăng xuất: {exc}"
                    )
                    logged_out += 1
                else:
                    failures.append((key, str(exc)))
            except Exception as exc:  # noqa: BLE001 - một tài khoản lỗi không chặn cả lượt
                failures.append((key, str(exc)))
            finally:
                checked += 1
                try:
                    await client.close_account(session)
                except Exception:  # noqa: BLE001 - đóng cửa sổ là việc phụ
                    pass
                await pool.unhold(key)
                if on_progress is not None:
                    on_progress(checked, len(targets), found, logged_out)

    await asyncio.gather(*(check(key) for key in targets))
    return IdentitySweepResult(checked, found, logged_out, tuple(failures))
