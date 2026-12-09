from __future__ import annotations

import os
import sqlite3
from contextlib import closing
from dataclasses import replace
from datetime import UTC, datetime, timedelta
from pathlib import Path

import pytest

from muse.accounts import Account, AccountPool, AccountState, QuotaPolicy
from muse.account_state_store import AccountStateStore
from muse.errors import Outcome
from muse.session_store import Session


def make_session(tmp_path: Path, *, cookie: str = "top-secret-cookie") -> Session:
    source = tmp_path / "account.json"
    source.write_text("{}", encoding="utf-8")
    return Session(
        account="person@example.com",
        cookies={"hatch_sess": cookie},
        local_storage={},
        source=source,
    )


@pytest.mark.asyncio
async def test_pool_usage_survives_reconstruction(tmp_path: Path) -> None:
    session = make_session(tmp_path)
    store = AccountStateStore(tmp_path / "state" / "accounts.sqlite3")
    policy = QuotaPolicy(per_day=2, timezone="UTC")
    now = datetime(2026, 9, 1, 9, tzinfo=UTC)

    first_pool = AccountPool((session,), policy, store=store)
    account = await first_pool.acquire(now)
    await first_pool.release(account.key, Outcome.SUCCESS, now)

    restored_pool = AccountPool((session,), policy, store=store)
    restored = restored_pool.snapshot()[0]

    assert restored.used_today == 1
    assert restored.total_success == 1
    assert restored.state == AccountState.READY
    assert restored_pool.remaining_quota(now) == 1


@pytest.mark.asyncio
async def test_exhausted_quota_survives_restart(tmp_path: Path) -> None:
    session = make_session(tmp_path)
    store = AccountStateStore(tmp_path / "accounts.sqlite3")
    policy = QuotaPolicy(per_day=2, timezone="UTC")
    now = datetime(2026, 9, 1, 9, tzinfo=UTC)
    pool = AccountPool((session,), policy, store=store)

    for _ in range(2):
        account = await pool.acquire(now)
        await pool.release(account.key, Outcome.SUCCESS, now)

    restored = AccountPool((session,), policy, store=store)
    assert restored.snapshot()[0].state == AccountState.COOLDOWN
    assert restored.remaining_quota(now) == 0


@pytest.mark.asyncio
async def test_persisted_quota_resets_on_next_day(tmp_path: Path) -> None:
    session = make_session(tmp_path)
    store = AccountStateStore(tmp_path / "accounts.sqlite3")
    policy = QuotaPolicy(per_day=1, timezone="UTC")
    first_day = datetime(2026, 9, 1, 9, tzinfo=UTC)
    pool = AccountPool((session,), policy, store=store)
    account = await pool.acquire(first_day)
    await pool.release(account.key, Outcome.SUCCESS, first_day)

    next_day = first_day + timedelta(days=1)
    restored = AccountPool((session,), policy, store=store)
    acquired = await restored.acquire(next_day)

    assert acquired.key == session.account
    assert acquired.used_today == 0


@pytest.mark.asyncio
async def test_newer_session_reopens_terminal_account_but_keeps_usage(tmp_path: Path) -> None:
    session = make_session(tmp_path)
    store = AccountStateStore(tmp_path / "accounts.sqlite3")
    policy = QuotaPolicy(per_day=2, timezone="UTC")
    now = datetime.now(UTC) - timedelta(minutes=5)
    pool = AccountPool((session,), policy, store=store)
    account = await pool.acquire(now)
    await pool.release(account.key, Outcome.BLOCKED, now, detail="blocked")

    newer = datetime.now(UTC) + timedelta(minutes=1)
    os.utime(session.source, (newer.timestamp(), newer.timestamp()))
    refreshed_session = make_session(tmp_path, cookie="fresh-cookie")
    os.utime(refreshed_session.source, (newer.timestamp(), newer.timestamp()))

    restored = AccountPool((refreshed_session,), policy, store=store).snapshot()[0]
    assert restored.state == AccountState.READY
    assert restored.last_error is None


@pytest.mark.asyncio
async def test_legacy_captcha_block_is_reopened_without_losing_usage(tmp_path: Path) -> None:
    session = make_session(tmp_path)
    store = AccountStateStore(tmp_path / "accounts.sqlite3")
    policy = QuotaPolicy(per_day=2, timezone="UTC")
    now = datetime.now(UTC)
    pool = AccountPool((session,), policy, store=store)

    account = await pool.acquire(now)
    await pool.release(account.key, Outcome.SUCCESS, now)
    account = await pool.acquire(now)
    await pool.release(
        account.key,
        Outcome.BLOCKED,
        now,
        detail="Muse risk control 710022004; cần CAPTCHA",
    )

    restored = AccountPool((session,), policy, store=store).snapshot()[0]
    assert restored.state == AccountState.READY
    assert restored.last_error is None
    assert restored.used_today == 1
    assert restored.total_success == 1

    # Migration is persisted once, rather than repeated on every app start.
    with closing(sqlite3.connect(store.path)) as connection:
        persisted = connection.execute(
            "SELECT state, last_error FROM account_state WHERE account = ?",
            (session.account,),
        ).fetchone()
    assert persisted == (AccountState.READY.value, None)


@pytest.mark.asyncio
async def test_legacy_timeout_usage_is_reopened_and_reconciled(tmp_path: Path) -> None:
    session = make_session(tmp_path)
    store = AccountStateStore(tmp_path / "accounts.sqlite3")
    now = datetime.now(UTC)
    store.save(
        Account(
            session=session,
            state=AccountState.COOLDOWN,
            used_today=2,
            quota_day=now.date(),
            last_error="qua han cho ket qua",
            total_success=1,
        ),
        now,
    )

    restored = AccountPool(
        (session,), QuotaPolicy(per_day=2, timezone="UTC"), store=store
    ).snapshot()[0]

    assert restored.state == AccountState.READY
    assert restored.used_today == 1
    assert restored.last_error == "qua han cho ket qua"

    with closing(sqlite3.connect(store.path)) as connection:
        persisted = connection.execute(
            "SELECT state, used_today FROM account_state WHERE account = ?",
            (session.account,),
        ).fetchone()
    assert persisted == (AccountState.READY.value, 1)


@pytest.mark.asyncio
async def test_legacy_email_state_moves_to_canonical_account_id(tmp_path: Path) -> None:
    legacy_session = make_session(tmp_path)
    store = AccountStateStore(tmp_path / "accounts.sqlite3")
    policy = QuotaPolicy(per_day=2, timezone="UTC")
    now = datetime.now(UTC)
    legacy_pool = AccountPool((legacy_session,), policy, store=store)
    account = await legacy_pool.acquire(now)
    await legacy_pool.release(account.key, Outcome.SUCCESS, now)

    canonical_session = Session(
        account="muse-account-canonical123",
        login_identity=legacy_session.account,
        cookies=legacy_session.cookies,
        local_storage={},
        source=legacy_session.source,
    )
    restored = AccountPool((canonical_session,), policy, store=store).snapshot()[0]

    assert restored.key == canonical_session.account
    assert restored.used_today == 1
    assert restored.total_success == 1
    with closing(sqlite3.connect(store.path)) as connection:
        keys = {
            row[0]
            for row in connection.execute("SELECT account FROM account_state").fetchall()
        }
    assert keys == {canonical_session.account}


@pytest.mark.asyncio
async def test_unrelated_block_containing_same_digits_stays_blocked(tmp_path: Path) -> None:
    session = make_session(tmp_path)
    store = AccountStateStore(tmp_path / "accounts.sqlite3")
    policy = QuotaPolicy(per_day=2, timezone="UTC")
    now = datetime.now(UTC)
    pool = AccountPool((session,), policy, store=store)

    account = await pool.acquire(now)
    await pool.release(
        account.key,
        Outcome.BLOCKED,
        now,
        detail="policy block reference 710022004 escalated by administrator",
    )

    restored = AccountPool((session,), policy, store=store).snapshot()[0]
    assert restored.state == AccountState.BLOCKED


@pytest.mark.asyncio
async def test_state_database_never_contains_cookie_values(tmp_path: Path) -> None:
    secret = "never-store-this-cookie"
    session = make_session(tmp_path, cookie=secret)
    database = tmp_path / "accounts.sqlite3"
    store = AccountStateStore(database)
    pool = AccountPool((session,), QuotaPolicy(), store=store)
    now = datetime(2026, 9, 1, 9, tzinfo=UTC)

    account = await pool.acquire(now)
    await pool.release(account.key, Outcome.SUCCESS, now)

    assert secret.encode() not in database.read_bytes()


@pytest.mark.asyncio
async def test_live_validation_overrides_stale_expiry_hint_and_survives_reload(
    tmp_path: Path,
) -> None:
    now = datetime(2026, 9, 2, 10, tzinfo=UTC)
    stale = replace(
        make_session(tmp_path, cookie="still-valid-secret"),
        expires_at=now - timedelta(days=1),
    )
    database = tmp_path / "accounts.sqlite3"
    store = AccountStateStore(database)
    policy = QuotaPolicy(per_day=2, timezone="UTC")
    pool = AccountPool((stale,), policy, store=store)

    await pool.apply_session_validation(
        stale.account,
        valid=False,
        now=now,
        detail="stale local hint",
    )
    revived = await pool.apply_session_validation(
        stale.account,
        valid=True,
        now=now,
    )

    assert revived is not None and revived.state == AccountState.READY
    acquired = await pool.acquire(now)
    await pool.release(acquired.key, Outcome.TRANSIENT, now)

    restored = AccountPool((stale,), policy, store=AccountStateStore(database))
    restored_account = await restored.acquire(now)
    assert restored_account.key == stale.account
    assert restored.snapshot()[0].used_today == 0
    assert b"still-valid-secret" not in database.read_bytes()


def test_old_account_state_schema_is_migrated_for_live_validation(tmp_path: Path) -> None:
    database = tmp_path / "legacy.sqlite3"
    with closing(sqlite3.connect(database)) as connection:
        connection.execute(
            """
            CREATE TABLE account_state (
                account TEXT PRIMARY KEY,
                state TEXT NOT NULL,
                used_today INTEGER NOT NULL,
                quota_day TEXT,
                last_error TEXT,
                last_used TEXT,
                total_success INTEGER NOT NULL,
                updated_at TEXT NOT NULL
            )
            """
        )
        connection.commit()

    AccountStateStore(database)

    with closing(sqlite3.connect(database)) as connection:
        columns = {
            row[1] for row in connection.execute("PRAGMA table_info(account_state)")
        }
    assert "session_validated_at" in columns
    assert "video_blocked_at" in columns


@pytest.mark.asyncio
async def test_region_video_lock_survives_restart_and_new_cookie(tmp_path: Path) -> None:
    session = make_session(tmp_path)
    store = AccountStateStore(tmp_path / "accounts.sqlite3")
    policy = QuotaPolicy(per_day=2, timezone="UTC")
    now = datetime.now(UTC) - timedelta(minutes=5)
    pool = AccountPool((session,), policy, store=store)
    account = await pool.acquire(now)
    await pool.release(account.key, Outcome.VIDEO_UNAVAILABLE, now, detail="khu vực")

    restored = AccountPool((session,), policy, store=store).snapshot()[0]
    assert restored.video_blocked_at is not None
    assert restored.state == AccountState.READY

    # Cookie mới không đổi được quốc gia của tài khoản Muse: vẫn khoá video.
    newer = datetime.now(UTC) + timedelta(minutes=1)
    refreshed_session = make_session(tmp_path, cookie="fresh-cookie")
    os.utime(refreshed_session.source, (newer.timestamp(), newer.timestamp()))
    reloaded = AccountPool((refreshed_session,), policy, store=store)
    assert reloaded.snapshot()[0].video_blocked_at is not None
    assert reloaded.remaining_quota(datetime.now(UTC)) == 0

    await reloaded.set_video_blocked(session.account, False, datetime.now(UTC))
    assert AccountPool((session,), policy, store=store).snapshot()[0].video_blocked_at is None
