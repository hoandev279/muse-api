from __future__ import annotations

import asyncio
import json
from collections import Counter
from datetime import UTC, datetime
from pathlib import Path

from nicegui import ui
from nicegui.testing import user_simulation

import muse.ui.proxies_panel as proxies_panel
from muse.config import ClientConfig, Config
from muse.proxy_pool import move_accounts_off, plan_proxy_assignments, sync_pool
from muse.proxy_store import FileProxyStore, ProxyRecord, parse_proxy_lines, proxy_key
from muse.session_store import Session
from muse.ui.accounts_panel import load_accounts_data
from muse.ui.context import AppContext
from muse.ui.proxies_panel import ProxyCheck, build_proxies_tab

P1 = "http://u:p@p1.example:80"
P2 = "http://u:p@p2.example:80"
P3 = "http://u:p@p3.example:80"


def session(account: str, proxy: str | None = None) -> Session:
    return Session(account=account, cookies={"hatch_sess": account}, local_storage={},
                   source=Path(f"{account}.json"), proxy=proxy)


def test_proxy_lines_in_every_common_format_and_bad_lines_never_echo_secrets() -> None:
    parsed = parse_proxy_lines(
        "# danh sách\n"
        "p1.example:80:u:p\n"
        "u:p@p1.example:80\n"          # cùng proxy, kiểu viết khác
        "http://u:p@P2.example:080\n"
        "socks5://u:p@p3.example:1080\n"
        "\n"
        "khong-phai-proxy secret123\n"
        "p4.example:99999\n"
    )

    assert parsed.urls == (P1, P2, "socks5://u:p@p3.example:1080")
    assert [number for number, _ in parsed.invalid] == [7, 8]
    assert all("secret123" not in reason for _, reason in parsed.invalid)


def test_file_store_dedupes_and_toggles(tmp_path: Path) -> None:
    store = FileProxyStore(tmp_path / "proxies.json")

    assert [r.url for r in store.add([P1, P2])] == [P1, P2]
    assert store.add([P1]) == []
    assert store.set_enabled(proxy_key(P1), False)
    assert {r.url: r.enabled for r in store.load()} == {P1: False, P2: True}
    assert store.remove(proxy_key(P2)) and [r.url for r in store.load()] == [P1]


def test_new_proxies_get_new_accounts_first_and_disabled_ones_none() -> None:
    sessions = [session("a", P1), session("b", P1), session("c", P2)]
    targets = [session(f"new-{n}") for n in range(4)]

    plan = plan_proxy_assignments(sessions, targets, pool=[P2, P3])

    counts = Counter(item.proxy for item in plan)
    assert P1 not in counts, "proxy đã tắt không nhận account mới"
    assert counts == {P3: 2, P2: 2}, "P3 mới (0 account) được ưu tiên tới khi bằng P2"


def test_moving_accounts_off_a_proxy_spreads_them_and_saves(tmp_path: Path) -> None:
    from muse.storage import FileStorage

    storage = FileStorage(tmp_path / "sessions", tmp_path)
    for n in range(4):
        storage.import_session_file(f"a{n}.json", json.dumps(
            {"cookies": [{"name": "hatch_sess", "value": f"a{n}"}], "proxy": P1}
        ).encode())
    storage.import_session_file("b.json", json.dumps(
        {"cookies": [{"name": "hatch_sess", "value": "b"}], "proxy": P2}
    ).encode())
    sessions, _ = storage.load_sessions()
    storage.proxy_store().add([P3])

    moved, count = move_accounts_off(storage, sessions, P1)

    assert count == 4
    assert all(s.proxy in {P2, P3} for s in moved)
    after = Counter(s.proxy for s in storage.load_sessions()[0])
    assert after == {P2: 2, P3: 3} or after == {P2: 3, P3: 2}
    assert {r.url for r in sync_pool(storage, storage.load_sessions()[0])} == {P1, P2, P3}


def make_context(tmp_path: Path) -> AppContext:
    config = Config(tmp_path / "sessions", tmp_path / "output", client=ClientConfig(mode="demo"))
    context = AppContext(config=config, root=tmp_path)
    for name, proxy in (("a", P1), ("b", P1), ("c", None)):
        data = {"cookies": [{"name": "hatch_sess", "value": name}]}
        if proxy:
            data["proxy"] = proxy
        context.storage.import_session_file(f"{name}.json", json.dumps(data).encode())
    # Như lúc app khởi động: proxy của session vào pool, account thiếu proxy được gán.
    loaded = load_accounts_data(context.storage, config.quota)
    context.sessions, context.pool = loaded.sessions, loaded.pool
    return context


async def wait_for(condition, timeout: float = 5.0) -> None:
    for _ in range(int(timeout / 0.05)):
        if condition():
            return
        await asyncio.sleep(0.05)
    raise AssertionError("hết thời gian chờ")


async def test_proxy_tab_adds_checks_disables_and_moves(tmp_path: Path, monkeypatch) -> None:
    context = make_context(tmp_path)
    assert all(s.proxy == P1 for s in context.sessions), "account c đã được gán P1 (proxy duy nhất)"
    checked: list[str] = []

    async def fake_check(url: str, target: str, **_: object) -> ProxyCheck:
        checked.append(url)
        return ProxyCheck(url != P2, "OK" if url != P2 else "không kết nối được proxy", datetime.now(UTC))

    monkeypatch.setattr(proxies_panel, "check_proxy", fake_check)

    async with user_simulation(root=lambda: build_proxies_tab(context)) as user:
        await user.open("/")
        table = user.find(kind=ui.table).elements.pop()
        await wait_for(lambda: len(table.rows) == 1)
        assert table.rows[0]["label"] == "http://p1.example:80" and table.rows[0]["accounts"] == 3
        assert "u:p" not in json.dumps(table.rows), "bảng không bao giờ chứa user/pass proxy"

        user.find(kind=ui.textarea).elements.pop().value = (
            "p2.example:80:u:p\nu:p@p3.example:80\nrác\n"
        )
        user.find("Thêm vào pool").click()
        await wait_for(lambda: len(table.rows) == 3)
        await user.should_see("Đã thêm 2 proxy mới, 0 đã có sẵn; 1 dòng không đọc được (dòng 3", retries=20)

        user.find("Kiểm tra tất cả").click()
        await wait_for(lambda: not context.proxy_check_running and len(checked) == 3)
        await wait_for(lambda: any(row["check_ok"] is False for row in table.rows))

        table_filter = user.find(kind=ui.table)
        table_filter.trigger("disable", proxy_key(P2))
        await wait_for(lambda: any(row["key"] == proxy_key(P2) and not row["enabled"] for row in table.rows))

        table_filter.trigger("move", proxy_key(P1))
        user.find(kind=ui.button, content="Chuyển").click()
        await wait_for(lambda: all(s.proxy == P3 for s in context.sessions))
        assert {a.session.proxy for a in context.pool.snapshot()} == {P3}, "pool đang chạy cũng đổi"
        await wait_for(lambda: next(r for r in table.rows if r["key"] == proxy_key(P1))["accounts"] == 0)

        table_filter.trigger("remove", proxy_key(P1))
        await wait_for(lambda: all(row["key"] != proxy_key(P1) for row in table.rows))
