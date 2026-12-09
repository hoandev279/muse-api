"""Xoá hẳn account đã bị Muse đăng xuất: kho file, pool, và luồng kiểm tra lại."""

from __future__ import annotations

import json
from datetime import UTC, datetime
from pathlib import Path
from types import SimpleNamespace

import pytest

from muse.accounts import Account, AccountPool, AccountState, QuotaPolicy
from muse.client import ClientError
from muse.config import ClientConfig, Config
from muse.session_store import Session, load_session
from muse.storage import FileStorage
from muse.ui.account_reload import revalidate_context_accounts

NOW = datetime(2026, 11, 13, 9, tzinfo=UTC)


def write_session(folder: Path, name: str, cookie: str) -> Path:
    folder.mkdir(parents=True, exist_ok=True)
    path = folder / name
    path.write_text(json.dumps({"cookies": [{"name": "hatch_sess", "value": cookie}]}), encoding="utf-8")
    return path


def test_file_storage_delete_removes_duplicate_files_and_saved_state(tmp_path: Path) -> None:
    folder = tmp_path / "sessions"
    dead = load_session(write_session(folder, "dead.json", "dead-cookie"))
    write_session(folder, "dead-copy.json", "dead-cookie")
    alive = load_session(write_session(folder, "alive.json", "alive-cookie"))
    storage = FileStorage(folder, tmp_path)
    state = storage.account_state_store()
    state.save(Account(dead, state=AccountState.EXPIRED), NOW)
    state.save(Account(alive, used_today=2, quota_day=NOW.date()), NOW)

    removed = storage.delete_sessions([dead.account])

    assert removed == 2, "xoá cả bản trùng, không thì lần nạp sau account quay lại"
    sessions, failures = storage.load_sessions()
    assert [s.account for s in sessions] == [alive.account] and failures == ()
    assert storage.account_state_store().load(dead) is None
    kept = storage.account_state_store().load(alive)
    assert kept is not None and kept.used_today == 2


async def test_pool_remove_keeps_accounts_running_a_job() -> None:
    sessions = tuple(Session(name, {"hatch_sess": name}, {}, Path(f"{name}.json")) for name in ("busy", "idle"))
    pool = AccountPool(sessions, QuotaPolicy(per_day=5))
    leased = await pool.acquire(NOW)

    removed = await pool.remove(["busy", "idle", "missing"])

    assert removed == tuple(k for k in ("busy", "idle") if k != leased.key)
    assert [a.key for a in pool.snapshot()] == [leased.key]


class Checker:
    def __init__(self, outcomes: dict[str, BaseException | None]) -> None:
        self.outcomes = outcomes

    async def check_session(self, session: Session) -> str:
        error = self.outcomes[session.account]
        if error is not None:
            raise error
        return "https://muse.ai/thread/new"

    async def aclose(self) -> None:
        pass


class Storage:
    def __init__(self) -> None:
        self.deleted: list[tuple[str, ...]] = []

    def delete_sessions(self, accounts) -> int:
        self.deleted.append(tuple(accounts))
        return len(accounts)


def make_context(tmp_path: Path, names: tuple[str, ...]) -> SimpleNamespace:
    sessions = tuple(Session(name, {"hatch_sess": name}, {}, tmp_path / f"{name}.json") for name in names)
    states = {s.account: Account(s, state=AccountState.EXPIRED, last_error="401") for s in sessions}
    store = SimpleNamespace(load=lambda s: states.get(s.account), save=lambda *_: None)
    notified: list[int] = []
    return SimpleNamespace(
        config=Config(tmp_path / "sessions", tmp_path / "output", client=ClientConfig(mode="real")),
        pool=AccountPool(sessions, QuotaPolicy(), store=store),
        sessions=sessions,
        storage=Storage(),
        notify=lambda: notified.append(1),
        notified=notified,
    )


@pytest.mark.asyncio
async def test_revalidation_deletes_only_accounts_muse_confirms_logged_out(tmp_path: Path) -> None:
    context = make_context(tmp_path, ("gone", "network", "back"))
    checker = Checker({
        "gone": ClientError("session expired", status_code=401),
        "network": ClientError("proxy lỗi", status_code=503),
        "back": None,
    })

    result = await revalidate_context_accounts(context, client_factory=lambda _: checker)

    assert result is not None and result.expired_keys == ("gone",)
    assert context.storage.deleted == [("gone",)]
    states = {a.key: a.state for a in context.pool.snapshot()}
    assert states == {"network": AccountState.EXPIRED, "back": AccountState.READY}, "lỗi tạm thời thì giữ"
    assert [s.account for s in context.sessions] == ["network", "back"]
    assert context.notified


@pytest.mark.asyncio
async def test_deleting_the_last_account_clears_the_pool(tmp_path: Path) -> None:
    context = make_context(tmp_path, ("gone",))
    checker = Checker({"gone": ClientError("session expired", status_code=401)})

    await revalidate_context_accounts(context, client_factory=lambda _: checker)

    assert context.pool is None and context.sessions == ()
    assert context.storage.deleted == [("gone",)]
