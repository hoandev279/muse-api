"""Revalidate persisted account sessions without submitting any Muse job."""

from __future__ import annotations

from dataclasses import dataclass
from datetime import UTC, datetime
from typing import Protocol

from muse.accounts import AccountPool, AccountState
from muse.client import ClientError
from muse.session_store import Session


class SessionChecker(Protocol):
    async def check_session(self, session: Session) -> str: ...


@dataclass(frozen=True)
class RevalidationResult:
    checked: int
    revived: int
    confirmed_expired: int
    transient_failures: tuple[tuple[str, str], ...] = ()
    # Account Muse xác nhận đã đăng xuất (401) trong lượt kiểm tra này.
    expired_keys: tuple[str, ...] = ()


async def revalidate_expired_accounts(
    pool: AccountPool,
    client: SessionChecker,
    *,
    now: datetime | None = None,
    all_accounts: bool = False,
) -> RevalidationResult:
    """Check EXPIRED accounts (or every idle account when ``all_accounts``); the caller
    retains ownership of ``client``."""

    checked = revived = 0
    expired: list[str] = []
    failures: list[tuple[str, str]] = []
    timestamp = now or datetime.now(UTC)

    for account in pool.snapshot():
        was_expired = account.state == AccountState.EXPIRED
        if all_accounts:
            if account.state == AccountState.BLOCKED or pool.is_in_use(account.key):
                continue
        elif not was_expired:
            continue
        checked += 1
        try:
            await client.check_session(account.session)
        except ClientError as exc:
            if exc.status_code == 401:
                await pool.apply_session_validation(
                    account.key,
                    valid=False,
                    now=timestamp,
                    detail=str(exc),
                )
                expired.append(account.key)
            else:
                failures.append((account.key, str(exc)))
        except Exception as exc:  # noqa: BLE001 - report one account and continue
            failures.append((account.key, str(exc)))
        else:
            updated = await pool.apply_session_validation(
                account.key,
                valid=True,
                now=timestamp,
            )
            if was_expired and updated is not None and updated.state == AccountState.READY:
                revived += 1

    return RevalidationResult(
        checked=checked,
        revived=revived,
        confirmed_expired=len(expired),
        transient_failures=tuple(failures),
        expired_keys=tuple(expired),
    )
