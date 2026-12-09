from __future__ import annotations

import asyncio
from datetime import UTC, datetime, timedelta
from types import SimpleNamespace

import pytest

from muse.config import ClientConfig, Config, SessionApiConfig
from muse.ui.accounts_panel import AccountLoadData, apply_loaded_accounts
from muse.ui.generation_runtime import GenerationRuntime
from muse.ui.session_refresh import (
    SessionRefresher,
    auto_sync_hint,
    refresh_due,
    refresh_sessions_if_due,
)

API_URL = "http://localhost:8090/api/muse/sessions/next"
NOW = datetime(2026, 10, 7, 3, 0, tzinfo=UTC)


def make_context(tmp_path, *, refresh_minutes: int = 60, mode: str = "real", url=API_URL):
    config = Config(
        tmp_path / "sessions",
        tmp_path / "output",
        client=ClientConfig(mode=mode),
        session_api=SessionApiConfig(url=url, api_key="k", refresh_minutes=refresh_minutes),
    )
    notified: list[bool] = []
    return SimpleNamespace(
        config=config,
        sessions=(),
        pool=None,
        load_report="chưa nạp",
        session_api_synced_at=None,
        demo_accounts=False,
        generation=GenerationRuntime(tmp_path, timezone="UTC"),
        notify=lambda: notified.append(True),
        storage="storage",
        notified=notified,
    )


class Loader:
    def __init__(self, error: BaseException | None = None) -> None:
        self.calls: list[tuple] = []
        self.error = error

    def __call__(self, storage, quota, session_api) -> AccountLoadData:
        self.calls.append((storage, quota, session_api))
        if self.error is not None:
            raise self.error
        return AccountLoadData((), None, "0 account từ sessions; API: 1 session", True)


def test_due_only_when_api_and_interval_are_enabled(tmp_path) -> None:
    assert refresh_due(make_context(tmp_path), NOW) is True, "chưa từng đồng bộ"
    assert refresh_due(make_context(tmp_path, refresh_minutes=0), NOW) is False
    assert refresh_due(make_context(tmp_path, url=None), NOW) is False
    assert refresh_due(make_context(tmp_path, mode="demo"), NOW) is False
    demo = make_context(tmp_path)
    demo.demo_accounts = True
    assert refresh_due(demo, NOW) is False, "không được thay account giả lập"


def test_due_after_the_interval_since_the_last_sync(tmp_path) -> None:
    context = make_context(tmp_path, refresh_minutes=60)
    context.session_api_synced_at = NOW - timedelta(minutes=59)
    assert refresh_due(context, NOW) is False
    context.session_api_synced_at = NOW - timedelta(minutes=60)
    assert refresh_due(context, NOW) is True


async def test_refresh_reloads_accounts_and_resets_the_timer(tmp_path) -> None:
    context = make_context(tmp_path)
    context.session_api_synced_at = NOW - timedelta(hours=2)
    loader = Loader()

    report = await refresh_sessions_if_due(
        context, load=loader, apply=apply_loaded_accounts, now=NOW
    )

    assert report == "0 account từ sessions; API: 1 session"
    assert loader.calls == [
        (context.storage, context.config.quota, context.config.session_api)
    ]
    assert context.load_report == report
    assert context.session_api_synced_at > NOW - timedelta(minutes=1)
    assert context.generation.is_account_maintenance is False
    assert context.notified == [True]


async def test_refresh_waits_while_a_batch_is_running(tmp_path) -> None:
    context = make_context(tmp_path)
    loader = Loader()
    assert context.generation.begin_run()

    assert (
        await refresh_sessions_if_due(context, load=loader, apply=apply_loaded_accounts)
        is None
    )
    assert loader.calls == [], "không được thay pool giữa batch"
    assert "đợi batch xong" in auto_sync_hint(context)

    context.generation.end_run()
    assert await refresh_sessions_if_due(
        context, load=loader, apply=apply_loaded_accounts
    )
    assert len(loader.calls) == 1


async def test_refresh_holds_the_account_lock_so_a_batch_cannot_start(tmp_path) -> None:
    context = make_context(tmp_path)
    started = asyncio.Event()
    release = asyncio.Event()
    loop = asyncio.get_running_loop()

    def slow_loader(*args) -> AccountLoadData:
        loop.call_soon_threadsafe(started.set)
        asyncio.run_coroutine_threadsafe(release.wait(), loop).result()
        return AccountLoadData((), None, "xong", True)

    task = asyncio.create_task(
        refresh_sessions_if_due(context, load=slow_loader, apply=apply_loaded_accounts)
    )
    await started.wait()
    assert context.generation.begin_run() is False
    release.set()
    assert await task == "xong"
    assert context.generation.begin_run() is True


async def test_failed_refresh_releases_the_lock_and_waits_a_full_interval(tmp_path) -> None:
    context = make_context(tmp_path)
    loader = Loader(error=OSError("disk full"))

    with pytest.raises(OSError):
        await refresh_sessions_if_due(
            context, load=loader, apply=apply_loaded_accounts, now=NOW
        )

    assert context.generation.is_account_maintenance is False
    assert context.session_api_synced_at == NOW
    assert refresh_due(context, NOW + timedelta(minutes=1)) is False


def test_manual_load_records_the_sync_and_leaves_demo_mode(tmp_path) -> None:
    context = make_context(tmp_path)
    context.demo_accounts = True

    apply_loaded_accounts(context, AccountLoadData((), None, "r", api_synced=False))
    assert context.session_api_synced_at is None
    assert context.demo_accounts is False

    apply_loaded_accounts(context, AccountLoadData((), None, "r", api_synced=True))
    assert context.session_api_synced_at is not None
    assert "lần tới ~" in auto_sync_hint(context)


async def test_refresher_loop_logs_reports_and_survives_errors(tmp_path) -> None:
    context = make_context(tmp_path)
    logs: list[str] = []
    outcomes = iter([OSError("boom"), None])

    def load(*args) -> AccountLoadData:
        error = next(outcomes)
        if error is not None:
            raise error
        return AccountLoadData((), None, "API: 1 session", True)

    def apply(ctx, loaded) -> str:
        return apply_loaded_accounts(ctx, loaded)

    refresher = SessionRefresher(context, load=load, apply=apply, log=logs.append, interval=0.01)
    await refresher.start()
    for _ in range(200):
        if len(logs) >= 1:
            # The failure pushes the next attempt a full interval away; pretend it passed.
            context.session_api_synced_at = None
        if len(logs) >= 2:
            break
        await asyncio.sleep(0.01)
    await refresher.stop()

    assert logs[0] == "Tự nạp session từ API lỗi (OSError)"
    assert logs[1] == "Tự nạp session từ API: API: 1 session"
    assert context.generation.is_account_maintenance is False
