from __future__ import annotations

import inspect
from types import SimpleNamespace

from muse.accounts import QuotaPolicy
from muse.session_store import Session
from muse.storage import FileStorage
import muse.ui.accounts_panel as accounts_panel


def test_worker_loader_returns_data_without_receiving_or_mutating_context(
    tmp_path, monkeypatch
) -> None:
    sessions_dir = tmp_path / "sessions"
    session = Session(
        "account-1",
        {"sid": "secret"},
        {},
        sessions_dir / "account-1.zip",
    )
    context = SimpleNamespace(
        sessions=("unchanged",),
        pool="unchanged",
        load_report="unchanged",
    )
    storage = FileStorage(sessions_dir, tmp_path)
    monkeypatch.setattr(storage, "load_sessions", lambda: ((session,), ()))

    parameters = tuple(
        inspect.signature(accounts_panel.load_accounts_data).parameters
    )
    loaded = accounts_panel.load_accounts_data(storage, QuotaPolicy())

    assert parameters == ("storage", "quota", "session_api")
    assert context.sessions == ("unchanged",)
    assert context.pool == "unchanged"
    assert context.load_report == "unchanged"
    assert loaded.sessions == (session,)
    assert loaded.pool is not None
    assert loaded.report == "1 account từ sessions"

    accounts_panel.apply_loaded_accounts(context, loaded)

    assert context.sessions == (session,)
    assert context.pool is loaded.pool
    assert context.load_report == loaded.report
