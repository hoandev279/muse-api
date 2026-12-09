"""Tab Proxy: xem pool proxy, thêm hàng loạt, tắt/xoá, kiểm tra sống/chết, chuyển account.

URL proxy có user/pass chỉ nằm trong kho; tab này chỉ hiện scheme://host:port.
"""

from __future__ import annotations

import asyncio
from collections import Counter
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from typing import Any
from zoneinfo import ZoneInfo

import httpx
from nicegui import background_tasks, ui

from muse.client import safe_error_text
from muse.proxy_pool import assign_missing_proxies, move_accounts_off, pool_stats, sync_pool
from muse.proxy_store import SOURCE_MANUAL, ProxyRecord, parse_proxy_lines
from muse.runner import JobStatus
from muse.session_store import Session

CHECK_CONCURRENCY = 20
CHECK_TIMEOUT = 15.0
STATS_DAYS = 7
REFRESH_SECONDS = 3.0
RECORDS_RELOAD_SECONDS = 30.0
MAX_PROXY_FILE_BYTES = 2 * 1024 * 1024

FILTER_ALL = "all"
FILTERS = {
    FILTER_ALL: "Tất cả",
    "enabled": "Đang dùng",
    "disabled": "Đã tắt",
    "bad": "Kiểm tra lỗi",
    "unused": "Chưa có account",
}

COLUMNS = [
    {"name": "label", "label": "Proxy", "field": "label", "align": "left", "sortable": True},
    {"name": "status", "label": "Trạng thái", "field": "status", "align": "left"},
    {"name": "accounts", "label": "Account", "field": "accounts", "align": "right", "sortable": True},
    {"name": "done", "label": f"Xong ({STATS_DAYS} ngày)", "field": "done", "align": "right", "sortable": True},
    {"name": "failed", "label": "Lỗi", "field": "failed", "align": "right", "sortable": True},
    {"name": "rate", "label": "Tỉ lệ xong", "field": "rate_value", "align": "right", "sortable": True},
    {"name": "check", "label": "Kiểm tra", "field": "check", "align": "left"},
    {"name": "source", "label": "Nguồn", "field": "source", "align": "left"},
    {"name": "actions", "label": "", "field": "key", "align": "right"},
]

STATUS_SLOT = """
<q-td :props="props">
  <q-badge :color="props.row.enabled ? 'green' : 'grey-6'" :label="props.row.status" />
</q-td>
"""

RATE_SLOT = """
<q-td :props="props">{{ props.row.rate }}</q-td>
"""

CHECK_SLOT = """
<q-td :props="props">
  <span :class="props.row.check_ok === false ? 'text-red-7' : (props.row.check_ok ? 'text-green-8' : 'text-grey-6')">
    {{ props.row.check }}
  </span>
</q-td>
"""

ACTIONS_SLOT = """
<q-td :props="props">
  <q-btn flat dense round icon="network_check" @click="() => $parent.$parent.$emit('check', props.row.key)">
    <q-tooltip>Kiểm tra proxy này</q-tooltip>
  </q-btn>
  <q-btn v-if="props.row.enabled" flat dense round icon="block" color="orange"
         @click="() => $parent.$parent.$emit('disable', props.row.key)">
    <q-tooltip>Tắt: không gán account mới vào proxy này</q-tooltip>
  </q-btn>
  <q-btn v-else flat dense round icon="check_circle" color="green"
         @click="() => $parent.$parent.$emit('enable', props.row.key)">
    <q-tooltip>Bật lại</q-tooltip>
  </q-btn>
  <q-btn v-if="props.row.accounts > 0" flat dense round icon="swap_horiz" color="primary"
         @click="() => $parent.$parent.$emit('move', props.row.key)">
    <q-tooltip>Chuyển các account đang dùng proxy này sang proxy khác</q-tooltip>
  </q-btn>
  <q-btn flat dense round icon="delete" color="grey-7" :disable="props.row.accounts > 0"
         @click="() => $parent.$parent.$emit('remove', props.row.key)">
    <q-tooltip>{{ props.row.accounts > 0 ? 'Còn account dùng proxy này: chuyển account trước' : 'Xoá khỏi pool' }}</q-tooltip>
  </q-btn>
</q-td>
"""


@dataclass(frozen=True)
class ProxyCheck:
    ok: bool
    detail: str
    checked_at: datetime


async def check_proxy(url: str, target: str, *, timeout: float = CHECK_TIMEOUT) -> ProxyCheck:
    """Mở trang Muse qua proxy (chỉ GET trang chủ, không cookie): đo proxy còn sống không."""
    loop = asyncio.get_running_loop()
    started = loop.time()
    try:
        async with httpx.AsyncClient(proxy=url, timeout=timeout, follow_redirects=False) as client:
            response = await client.get(target)
        elapsed = int((loop.time() - started) * 1000)
        ok = response.status_code < 500
        return ProxyCheck(ok, f"{'OK' if ok else 'Lỗi'} · HTTP {response.status_code} · {elapsed} ms", datetime.now(UTC))
    except httpx.ProxyError as exc:
        detail = "proxy từ chối (sai user/pass, hết hạn?)"
        if "407" not in str(exc):
            detail = f"proxy lỗi: {safe_error_text(str(exc))[:80]}"
    except httpx.TimeoutException:
        detail = f"quá {int(timeout)} giây không phản hồi"
    except httpx.ConnectError:
        detail = "không kết nối được proxy"
    except Exception as exc:  # noqa: BLE001 - socks thiếu thư viện, URL lạ...
        detail = f"{type(exc).__name__}: {safe_error_text(str(exc))[:80]}"
    return ProxyCheck(False, detail, datetime.now(UTC))


def proxy_rows(
    records: list[ProxyRecord],
    sessions: tuple[Session, ...],
    results: Any,
    checks: dict[str, ProxyCheck],
    *,
    now: datetime,
    timezone: str,
) -> list[dict[str, Any]]:
    accounts = Counter(session.proxy for session in sessions if session.proxy)
    proxy_of = {session.account: session.proxy for session in sessions}
    cutoff = now - timedelta(days=STATS_DAYS)
    stats: dict[str, Counter[str]] = {}
    for result in results:
        finished = result.finished_at
        proxy = proxy_of.get(result.account) if result.account else None
        if proxy and finished is not None and finished >= cutoff:
            stats.setdefault(proxy, Counter())[result.status] += 1
    zone = ZoneInfo(timezone)
    rows: list[dict[str, Any]] = []
    for record in records:
        counts = stats.get(record.url, Counter())
        done, failed = counts[JobStatus.DONE], counts[JobStatus.FAILED]
        check = checks.get(record.key)
        rows.append(
            {
                "key": record.key,
                "label": record.label,
                "enabled": record.enabled,
                "status": "Đang dùng" if record.enabled else "Đã tắt",
                "accounts": accounts[record.url],
                "done": done,
                "failed": failed,
                "rate": f"{done / (done + failed):.0%}" if done + failed else "—",
                "rate_value": done / (done + failed) if done + failed else -1,
                "check": (
                    f"{check.detail} ({check.checked_at.astimezone(zone):%H:%M})" if check else "—"
                ),
                "check_ok": check.ok if check else None,
                "source": "Thêm tay" if record.source == SOURCE_MANUAL else "Từ session",
            }
        )
    return rows


async def publish_updated_sessions(context: Any, updated: tuple[Session, ...]) -> None:
    """Đưa session vừa đổi proxy vào pool đang chạy (job đang chạy giữ phiên cũ tới lúc xong)."""
    if not updated:
        return
    if context.pool is not None:
        await context.pool.upsert_sessions(updated)
    fresh = {session.account: session for session in updated}
    context.sessions = tuple(fresh.pop(s.account, s) for s in context.sessions) + tuple(fresh.values())
    context.notify()


def build_proxies_tab(context: Any) -> None:
    storage = context.storage
    state: dict[str, Any] = {"records": [], "loaded_at": 0.0, "signature": None, "move_key": None}
    checks: dict[str, ProxyCheck] = context.proxy_checks

    summary = ui.label("").classes("text-base font-medium")
    ui.label(
        "Account chưa có proxy (nhập cookie không kèm proxy) tự nhận proxy đang bật có ít "
        "account nhất. Proxy đã gán được giữ cố định cho account đó."
    ).classes("text-xs text-slate-500")

    with ui.card().classes("w-full mt-2 py-2"):
        ui.label("Thêm proxy").classes("text-sm font-medium")
        proxy_input = ui.textarea(
            placeholder=(
                "Mỗi dòng một proxy, ví dụ:\n"
                "host:port:user:pass\nuser:pass@host:port\nhttp://user:pass@host:port\n"
                "socks5://user:pass@host:port"
            )
        ).props("outlined dense rows=5").classes("w-full font-mono")
        with ui.row().classes("items-center gap-3"):
            add_button = ui.button("Thêm vào pool", icon="add").props("unelevated dense")
            proxy_upload = ui.upload(
                auto_upload=True, label="hoặc chọn file .txt"
            ).props('accept=".txt" flat dense bordered').classes("w-64")
        add_status = ui.label("").classes("text-xs")

    with ui.row().classes("items-center gap-3 mt-2"):
        search_input = ui.input(placeholder="Tìm host").props("outlined dense clearable").classes("w-56")
        status_filter = ui.select(FILTERS, value=FILTER_ALL).props("outlined dense").classes("w-44")
        check_all_button = ui.button("Kiểm tra tất cả", icon="network_check").props("outline dense")
        check_status = ui.label("").classes("text-xs text-slate-600")

    table = ui.table(columns=COLUMNS, rows=[], row_key="key", pagination={"rowsPerPage": 50})
    table.classes("w-full mt-1").props("flat bordered dense :rows-per-page-options='[20, 50, 100, 0]'")
    table.add_slot("body-cell-status", STATUS_SLOT)
    table.add_slot("body-cell-rate", RATE_SLOT)
    table.add_slot("body-cell-check", CHECK_SLOT)
    table.add_slot("body-cell-actions", ACTIONS_SLOT)

    with ui.dialog() as move_dialog, ui.card():
        move_text = ui.label("").classes("text-sm")
        ui.label(
            "Account sẽ đổi IP. Phần lớn account vẫn chạy tiếp, nhưng account có cookie gắn "
            "chặt IP cũ có thể bị Muse đòi đăng nhập lại."
        ).classes("text-xs text-orange-700")
        with ui.row().classes("justify-end w-full"):
            ui.button("Huỷ", on_click=move_dialog.close).props("flat")
            move_confirm = ui.button("Chuyển", icon="swap_horiz").props("unelevated")

    async def reload_records() -> None:
        try:
            state["records"] = await asyncio.to_thread(sync_pool, storage, context.sessions)
        except Exception as exc:  # noqa: BLE001 - SQL Server tạm lỗi: giữ danh sách cũ
            add_status.text = f"Không đọc được danh sách proxy: {exc}"
        state["loaded_at"] = asyncio.get_running_loop().time()
        refresh(force=True)

    def record_for(key: str) -> ProxyRecord | None:
        return next((record for record in state["records"] if record.key == key), None)

    def refresh(force: bool = False) -> None:
        records: list[ProxyRecord] = state["records"]
        rows = proxy_rows(
            records,
            context.sessions,
            tuple(context.generation.state.results.values()),
            checks,
            now=datetime.now(UTC),
            timezone=context.config.quota.timezone,
        )
        stats = pool_stats(context.sessions)
        enabled = sum(1 for record in records if record.enabled)
        bad = sum(1 for row in rows if row["check_ok"] is False)
        summary.text = (
            f"{len(records)} proxy trong pool ({enabled} đang dùng, {len(records) - enabled} đã tắt) · "
            f"{stats.accounts_with_proxy} account có proxy · {stats.accounts_without_proxy} chưa có"
            + (f" · {bad} proxy kiểm tra lỗi" if bad else "")
        )
        needle = (search_input.value or "").strip().lower()
        wanted = status_filter.value
        shown = [
            row
            for row in rows
            if (not needle or needle in row["label"].lower())
            and (
                wanted == FILTER_ALL
                or (wanted == "enabled" and row["enabled"])
                or (wanted == "disabled" and not row["enabled"])
                or (wanted == "bad" and row["check_ok"] is False)
                or (wanted == "unused" and row["accounts"] == 0)
            )
        ]
        signature = tuple(tuple(row.values()) for row in shown)
        if force or signature != state["signature"]:
            state["signature"] = signature
            table.update_rows(shown)
        check_status.text = context.proxy_check_status
        check_all_button.set_enabled(not context.proxy_check_running)

    async def add_proxies(text: str) -> None:
        parsed = parse_proxy_lines(text)
        if not parsed.urls and not parsed.invalid:
            add_status.text = "Chưa có dòng nào"
            return
        add_button.disable()
        try:
            store = storage.proxy_store()
            added = await asyncio.to_thread(store.add, parsed.urls, SOURCE_MANUAL)
            # Account đang thiếu proxy nhận luôn proxy mới (proxy mới 0 account nên được ưu tiên).
            missing = tuple(session for session in context.sessions if not session.proxy)
            assigned = 0
            if missing:
                updated, assigned = await asyncio.to_thread(
                    assign_missing_proxies, storage, context.sessions, missing
                )
                await publish_updated_sessions(context, updated)
        except Exception as exc:  # noqa: BLE001 - báo lên giao diện
            add_status.text = f"Không thêm được: {exc}"
            add_status.classes(replace="text-xs text-red-600")
            return
        finally:
            add_button.enable()
        message = f"Đã thêm {len(added)} proxy mới, {len(parsed.urls) - len(added)} đã có sẵn"
        if parsed.invalid:
            lines = ", ".join(str(number) for number, _ in parsed.invalid[:15])
            message += f"; {len(parsed.invalid)} dòng không đọc được (dòng {lines}: {parsed.invalid[0][1]})"
        if assigned:
            message += f"; gán cho {assigned} account chưa có proxy"
        add_status.text = message
        add_status.classes(replace=f"text-xs {'text-orange-700' if parsed.invalid else 'text-green-700'}")
        if added:
            proxy_input.value = ""
        await reload_records()

    async def on_add_click() -> None:
        await add_proxies(proxy_input.value or "")

    async def on_upload(event: Any) -> None:
        data = await event.file.read()
        proxy_upload.run_method("reset")
        if len(data) > MAX_PROXY_FILE_BYTES:
            add_status.text = "File quá lớn"
            return
        await add_proxies(data.decode("utf-8-sig", errors="replace"))

    async def run_checks(keys: list[str]) -> None:
        if context.proxy_check_running:
            return
        records = [record for key in keys if (record := record_for(key)) is not None]
        if not records:
            return
        context.proxy_check_running = True
        gate = asyncio.Semaphore(CHECK_CONCURRENCY)
        done = 0
        target = f"{context.config.base_url.rstrip('/')}/"

        async def one(record: ProxyRecord) -> None:
            nonlocal done
            async with gate:
                checks[record.key] = await check_proxy(record.url, target)
            done += 1
            bad = sum(1 for r in records[:] if (c := checks.get(r.key)) and not c.ok)
            context.proxy_check_status = f"Đang kiểm tra {done}/{len(records)} · {bad} lỗi"

        try:
            context.proxy_check_status = f"Đang kiểm tra 0/{len(records)}"
            await asyncio.gather(*(one(record) for record in records))
            bad = sum(1 for r in records if not checks[r.key].ok)
            context.proxy_check_status = (
                f"Kiểm tra xong {len(records)} proxy lúc {datetime.now():%H:%M}: "
                f"{len(records) - bad} sống, {bad} lỗi"
            )
        finally:
            context.proxy_check_running = False

    def on_check(event: Any) -> None:
        background_tasks.create(run_checks([str(event.args)]), name="check proxy")

    def on_check_all() -> None:
        keys = [row["key"] for row in table.rows] or [r.key for r in state["records"]]
        background_tasks.create(run_checks(keys), name="check proxies")

    async def set_enabled(key: str, enabled: bool) -> None:
        await asyncio.to_thread(storage.proxy_store().set_enabled, key, enabled)
        await reload_records()

    async def on_remove(event: Any) -> None:
        record = record_for(str(event.args))
        if record is None:
            return
        if any(session.proxy == record.url for session in context.sessions):
            ui.notify("Còn account dùng proxy này — bấm Chuyển account trước", type="warning")
            return
        await asyncio.to_thread(storage.proxy_store().remove, record.key)
        checks.pop(record.key, None)
        ui.notify(f"Đã xoá {record.label} khỏi pool", type="info")
        await reload_records()

    def on_move(event: Any) -> None:
        record = record_for(str(event.args))
        if record is None:
            return
        count = sum(1 for session in context.sessions if session.proxy == record.url)
        state["move_key"] = record.key
        move_text.text = f"Chuyển {count} account đang dùng {record.label} sang các proxy đang bật khác?"
        move_dialog.open()

    async def on_move_confirm() -> None:
        move_dialog.close()
        record = record_for(state["move_key"] or "")
        if record is None:
            return
        try:
            updated, moved = await asyncio.to_thread(
                move_accounts_off, storage, context.sessions, record.url
            )
            await publish_updated_sessions(context, updated)
        except Exception as exc:  # noqa: BLE001
            ui.notify(f"Không chuyển được: {exc}", type="negative")
            return
        if moved:
            ui.notify(f"Đã chuyển {moved} account khỏi {record.label}", type="positive")
        else:
            ui.notify("Không còn proxy nào đang bật để chuyển sang", type="warning")
        await reload_records()

    async def periodic() -> None:
        if asyncio.get_running_loop().time() - state["loaded_at"] >= RECORDS_RELOAD_SECONDS:
            await reload_records()
        else:
            refresh()

    add_button.on_click(on_add_click)
    proxy_upload.on_upload(on_upload)
    check_all_button.on_click(on_check_all)
    move_confirm.on_click(on_move_confirm)
    table.on("check", on_check)
    table.on("disable", lambda event: set_enabled(str(event.args), False))
    table.on("enable", lambda event: set_enabled(str(event.args), True))
    table.on("remove", on_remove)
    table.on("move", on_move)
    search_input.on_value_change(lambda _: refresh(force=True))
    status_filter.on_value_change(lambda _: refresh(force=True))
    background_tasks.create(reload_records(), name="load proxies")
    ui.timer(REFRESH_SECONDS, periodic)
