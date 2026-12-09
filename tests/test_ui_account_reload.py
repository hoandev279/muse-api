from __future__ import annotations

import asyncio
from types import SimpleNamespace

import pytest

from muse.accounts import Account, AccountPool, AccountState, QuotaPolicy
from muse.config import ClientConfig, Config
from muse.session_store import Session
import muse.ui.account_reload as account_reload
from muse.ui.account_reload import revalidate_context_accounts


class Checker:
    def __init__(
        self,
        error: BaseException | None = None,
        *,
        close_error: BaseException | None = None,
        hang_on_close: bool = False,
    ) -> None:
        self.error = error
        self.close_error = close_error
        self.hang_on_close = hang_on_close
        self.closed = False
        self.close_cancelled = False

    async def check_session(self, session: Session) -> str:
        if self.error is not None:
            raise self.error
        return "https://muse.ai/chat"

    async def aclose(self) -> None:
        self.closed = True
        if self.close_error is not None:
            raise self.close_error
        if self.hang_on_close:
            try:
                await asyncio.Event().wait()
            finally:
                self.close_cancelled = True


class Store:
    def __init__(self, account: Account) -> None:
        self.account = account

    def load(self, session: Session) -> Account | None:
        return self.account

    def save(self, account: Account, updated_at) -> None:
        self.account = account


def make_context(tmp_path, *, mode: str = "real", busy: bool = False):
    session = Session("expired", {"sid": "x"}, {}, tmp_path / "expired.zip")
    account = Account(session, state=AccountState.EXPIRED, last_error="stale")
    pool = AccountPool((session,), QuotaPolicy(), store=Store(account))
    config = Config(
        tmp_path / "sessions",
        tmp_path / "output",
        client=ClientConfig(mode=mode),
    )
    return SimpleNamespace(
        config=config,
        pool=pool,
        generation=SimpleNamespace(is_busy=busy),
    )


@pytest.mark.asyncio
async def test_ui_revalidation_closes_owned_client_on_cancellation(tmp_path) -> None:
    context = make_context(tmp_path)
    checker = Checker(
        asyncio.CancelledError(), close_error=RuntimeError("close failed")
    )

    with pytest.raises(asyncio.CancelledError):
        await revalidate_context_accounts(context, client_factory=lambda _: checker)

    assert checker.closed is True
    assert context.pool.snapshot()[0].state == AccountState.EXPIRED


@pytest.mark.asyncio
async def test_ui_revalidation_revives_account_and_closes_owned_client(tmp_path) -> None:
    context = make_context(tmp_path)
    checker = Checker()

    result = await revalidate_context_accounts(
        context, client_factory=lambda _: checker
    )

    assert result is not None and result.revived == 1
    assert context.pool.snapshot()[0].state == AccountState.READY
    assert checker.closed is True


@pytest.mark.asyncio
async def test_demo_reload_skips_network_client(tmp_path) -> None:
    context = make_context(tmp_path, mode="demo")
    calls = 0

    def factory(_):
        nonlocal calls
        calls += 1
        return Checker()

    assert await revalidate_context_accounts(context, client_factory=factory) is None
    assert calls == 0


@pytest.mark.asyncio
async def test_close_failure_does_not_mask_original_revalidation_error(
    tmp_path, monkeypatch
) -> None:
    context = make_context(tmp_path)
    checker = Checker(close_error=RuntimeError("close failed"))

    async def fail_revalidation(*args, **kwargs):
        raise ValueError("original validation failure")

    monkeypatch.setattr(
        account_reload, "revalidate_expired_accounts", fail_revalidation
    )

    with pytest.raises(ValueError, match="original validation failure"):
        await revalidate_context_accounts(
            context,
            client_factory=lambda _: checker,
        )

    assert checker.closed is True


@pytest.mark.asyncio
async def test_client_close_is_bounded_best_effort(tmp_path) -> None:
    context = make_context(tmp_path)
    checker = Checker(hang_on_close=True)

    result = await asyncio.wait_for(
        revalidate_context_accounts(
            context,
            client_factory=lambda _: checker,
            close_timeout=0.01,
        ),
        timeout=0.2,
    )

    assert result is not None and result.revived == 1
    assert checker.closed is True
    await asyncio.sleep(0)
    assert checker.close_cancelled is True
