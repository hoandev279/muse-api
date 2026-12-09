from __future__ import annotations

import json
import os
from collections import Counter
from pathlib import Path

from muse.config import ClientConfig, Config, QuotaPolicy
from muse.proxy_pool import assign_missing_proxies, plan_proxy_assignments, pool_stats
from muse.session_store import Session
from muse.storage import FileStorage
from muse.ui.accounts_panel import load_accounts_data, publish_sessions
from muse.ui.context import AppContext
from muse.workers.distributed import runs_on_master_only


def session(account: str, proxy: str | None = None) -> Session:
    return Session(account=account, cookies={"hatch_sess": account}, local_storage={},
                   source=Path(f"{account}.json"), proxy=proxy)


P1, P2, P3 = "http://a:1@p1.example:80", "http://a:1@p2.example:80", "http://a:1@p3.example:80"


def test_each_account_without_proxy_gets_a_least_used_proxy() -> None:
    sessions = [
        session("x1", P1), session("x2", P1), session("x3", P1),
        session("y1", P2), session("z1", P3),
        *(session(f"new-{n}") for n in range(5)),
    ]

    plan = plan_proxy_assignments(sessions)

    assert len(plan) == 5
    counts = Counter(s.proxy for s in sessions if s.proxy) + Counter(item.proxy for item in plan)
    # P2, P3 lên 3 trước rồi mới tới lượt P1; 3+3+3 = 9, còn 1 lên 4.
    assert sorted(counts.values()) == [3, 3, 4] or sorted(counts.values()) == [3, 4, 3]
    assert max(counts.values()) - min(counts.values()) <= 1
    assert plan_proxy_assignments(sessions) == plan, "nạp lại với cùng pool ra cùng kết quả"
    assert plan_proxy_assignments([session("a"), session("b")]) == [], "pool trống thì không gán"


def test_ties_are_spread_randomly_not_all_on_the_first_proxy() -> None:
    proxies = [f"http://a:1@p{n}.example:80" for n in range(20)]
    sessions = [session(f"has-{n}", proxy) for n, proxy in enumerate(proxies)]
    plan = plan_proxy_assignments(sessions, [session(f"new-{n}") for n in range(20)])

    assert sorted(item.proxy for item in plan) == sorted(proxies), "mỗi proxy nhận đúng 1"
    assert [item.proxy for item in plan] != sorted(proxies), "thứ tự gán là ngẫu nhiên"


def write_session(folder: Path, account: str, proxy: str | None) -> Path:
    data = {"account": account, "cookies": [{"name": "hatch_sess", "value": account}]}
    if proxy:
        data["proxy"] = proxy
    path = folder / f"{account}.json"
    path.write_text(json.dumps(data), encoding="utf-8")
    return path


def test_file_storage_saves_the_proxy_keeping_mtime_and_reimport_keeps_it(tmp_path: Path) -> None:
    folder = tmp_path / "sessions"
    storage = FileStorage(folder, tmp_path)
    cookie = lambda value: json.dumps({"cookies": [{"name": "hatch_sess", "value": value}]}).encode()
    storage.import_session_file("has.json", json.dumps(
        {"cookies": [{"name": "hatch_sess", "value": "has"}], "proxy": P1}
    ).encode())
    bare, path = storage.import_session_file("bare.json", cookie("bare"))
    path = folder / path
    os.utime(path, (1_700_000_000, 1_700_000_000))
    sessions, _ = storage.load_sessions()

    updated, count = assign_missing_proxies(storage, sessions)

    assert count == 1
    assert {s.account: s.proxy for s in updated}[bare.account] == P1
    assert json.loads(path.read_text(encoding="utf-8"))["proxy"] == P1
    assert path.stat().st_mtime == 1_700_000_000, "giữ mtime: không mở lại account EXPIRED"
    assert {s.account: s.proxy for s in storage.load_sessions()[0]}[bare.account] == P1

    # Nhập lại cookie đó không kèm proxy: vẫn đi proxy đã gán.
    storage.import_session_file("bare-again.json", cookie("bare"))
    assert {s.account: s.proxy for s in storage.load_sessions()[0]}[bare.account] == P1


def test_loading_accounts_assigns_proxies_so_they_can_run_on_workers(tmp_path: Path) -> None:
    folder = tmp_path / "sessions"
    folder.mkdir()
    write_session(folder, "has-1", P1)
    write_session(folder, "has-2", P2)
    for n in range(4):
        write_session(folder, f"bare-{n}", None)
    storage = FileStorage(folder, tmp_path)

    loaded = load_accounts_data(storage, QuotaPolicy())

    assert all(s.proxy for s in loaded.sessions)
    assert "gán proxy cho 4 account chưa có" in loaded.report
    assert Counter(s.proxy for s in loaded.sessions) == {P1: 3, P2: 3}
    assert not any(runs_on_master_only(s) for s in loaded.sessions)
    assert pool_stats(loaded.sessions).report() == "Pool proxy: 2 proxy cho 6 account (nhiều nhất 3 account/proxy)"
    again = load_accounts_data(storage, QuotaPolicy())
    assert "gán proxy" not in again.report, "đã lưu: lần nạp sau không gán lại"
    assert {s.account: s.proxy for s in again.sessions} == {s.account: s.proxy for s in loaded.sessions}


async def test_imported_cookie_without_proxy_gets_one_from_the_pool(tmp_path: Path) -> None:
    config = Config(tmp_path / "sessions", tmp_path / "output", client=ClientConfig(mode="demo"))
    context = AppContext(config=config, root=tmp_path)
    context.storage.import_session_file("has.json", json.dumps(
        {"account": "has", "cookies": [{"name": "hatch_sess", "value": "has"}], "proxy": P1}
    ).encode())
    loaded = load_accounts_data(context.storage, config.quota)
    context.sessions, context.pool = loaded.sessions, loaded.pool

    imported, _ = context.storage.import_session_file("new.json", json.dumps(
        {"account": "new", "cookies": [{"name": "hatch_sess", "value": "new"}]}
    ).encode())
    assert imported.proxy is None
    assert await publish_sessions(context, [imported.account])

    fresh = {s.account: s for s in context.sessions}[imported.account]
    assert fresh.proxy == P1
    assert {a.key: a.session.proxy for a in context.pool.snapshot()}[imported.account] == P1
