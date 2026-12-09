from __future__ import annotations

import asyncio
from datetime import UTC, date, datetime
from pathlib import Path

from muse.account_revalidation import revalidate_expired_accounts
from muse.accounts import Account, AccountPool, AccountState, QuotaPolicy
from muse.client import ClientError
from muse.session_store import Session


NOW = datetime(2026, 9, 2, 10, tzinfo=UTC)


def make_session(account: str) -> Session:
    return Session(account, {"sid": account}, {}, Path(f"{account}.zip"))


class StateStore:
    def __init__(self, accounts: dict[str, Account]) -> None:
        self.accounts = accounts
        self.saved: list[Account] = []

    def load(self, session: Session) -> Account | None:
        return self.accounts.get(session.account)

    def save(self, account: Account, updated_at: datetime) -> None:
        self.saved.append(account)


class Checker:
    def __init__(self, outcomes: dict[str, object]) -> None:
        self.outcomes = outcomes
        self.checked: list[str] = []
        self.closed = False

    async def check_session(self, session: Session) -> str:
        self.checked.append(session.account)
        outcome = self.outcomes[session.account]
        if isinstance(outcome, BaseException):
            raise outcome
        return str(outcome)

    async def aclose(self) -> None:
        self.closed = True


async def test_revalidates_only_expired_and_preserves_quota_state() -> None:
    sessions = tuple(make_session(name) for name in ("valid", "logout", "network", "ready"))
    original = {
        "valid": Account(
            sessions[0],
            state=AccountState.EXPIRED,
            used_today=1,
            quota_day=date(2026, 9, 2),
            last_error="stale",
            last_used=NOW,
            total_success=9,
        ),
        "logout": Account(sessions[1], state=AccountState.EXPIRED, last_error="stale"),
        "network": Account(sessions[2], state=AccountState.EXPIRED, last_error="stale network"),
        "ready": Account(sessions[3], state=AccountState.READY),
    }
    store = StateStore(original)
    pool = AccountPool(sessions, QuotaPolicy(per_day=3), store=store)
    checker = Checker(
        {
            "valid": "https://muse.ai/chat",
            "logout": ClientError("logged out", status_code=401),
            "network": ClientError("network", status_code=503),
            "ready": "must not be called",
        }
    )

    result = await revalidate_expired_accounts(pool, checker, now=NOW)

    states = {account.key: account for account in pool.snapshot()}
    assert checker.checked == ["valid", "logout", "network"]
    assert states["valid"].state == AccountState.READY
    assert states["valid"].last_error is None
    assert states["valid"].used_today == 1
    assert states["valid"].quota_day == date(2026, 9, 2)
    assert states["valid"].last_used == NOW
    assert states["valid"].total_success == 9
    assert states["logout"].state == AccountState.EXPIRED
    assert "logged out" in (states["logout"].last_error or "")
    assert states["network"] == original["network"]
    assert states["ready"] == original["ready"]
    assert result.checked == 3
    assert result.revived == 1
    assert result.confirmed_expired == 1
    assert result.transient_failures == (("network", "network"),)
    assert checker.closed is False, "service caller owns the client"


async def test_revalidation_propagates_cancellation_without_mutating_account() -> None:
    session = make_session("cancelled")
    original = Account(session, state=AccountState.EXPIRED, last_error="keep")
    pool = AccountPool(
        (session,), QuotaPolicy(), store=StateStore({session.account: original})
    )
    checker = Checker({session.account: asyncio.CancelledError()})

    try:
        await revalidate_expired_accounts(pool, checker, now=NOW)
    except asyncio.CancelledError:
        pass
    else:
        raise AssertionError("cancellation must propagate to the UI owner")

    assert pool.snapshot()[0] == original
    assert checker.closed is False
