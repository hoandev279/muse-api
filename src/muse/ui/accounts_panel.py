"""Tab Tài khoản — thiết kế để chịu được vài nghìn account.

Ba quyết định vì quy mô:
  1. Thẻ tổng hợp là thứ đọc chính; bảng chỉ để soi từng cái.
  2. Bảng hiện đủ mọi account (phân trang ở trình duyệt), nhưng chỉ đẩy lại khi dữ
     liệu đổi và cách lần trước ít nhất TABLE_PUSH_INTERVAL giây.
  3. So chữ ký trước khi gửi, tránh đẩy lại y nguyên dữ liệu cũ.
"""

from __future__ import annotations

import asyncio
import time
from dataclasses import dataclass
from datetime import UTC, datetime
from zoneinfo import ZoneInfo

from nicegui import background_tasks, run, ui

from muse.accounts import AccountPool, AccountState, QuotaPolicy
from muse.config import SessionApiConfig
from muse.proxy_pool import assign_missing_proxies, pool_stats
from muse.session_api import sync_sessions_from_api
from muse.session_import import ALLOWED_SUFFIXES, MAX_IMPORT_BYTES
from muse.sqlserver_store import SqlServerError
from muse.storage import Storage
from muse.session_store import Session, SessionLoadError
from muse.ui.account_reload import revalidate_context_accounts, run_identity_sweep
from muse.ui.context import AppContext
from muse.ui.session_import_queue import SessionImportQueue
from muse.ui.session_refresh import auto_sync_hint
from muse.ui.state import demo_sessions
from muse.ui.uploads import UploadValidationError, read_upload

TABLE_PUSH_INTERVAL = 2.0
# Bỏ file đã tải xong khỏi ô tải lên tối đa mỗi ngần này giây.
UPLOAD_CLEAR_INTERVAL = 2.0
# Nhập cookie lúc "Nạp lại" đang chạy: chờ tối đa 2 phút cho nó xong.
MAINTENANCE_WAIT_SECONDS = 0.5
MAINTENANCE_WAIT_STEPS = 240
ROWS_PER_PAGE = 50
# 0 = Quasar "All": xem hết một trang để soi nhiều cookie bị đăng xuất cùng lúc.
ROWS_PER_PAGE_OPTIONS = "[20, 50, 100, 200, 0]"
MAX_DEMO_ACCOUNTS = 5000

STATE_LABELS = {
    AccountState.READY.value: ("Sẵn sàng", "green"),
    AccountState.COOLDOWN.value: ("Tạm dừng quota", "orange"),
    AccountState.EXPIRED.value: ("Cookie hết hạn", "red"),
    AccountState.BLOCKED.value: ("Bị chặn", "purple"),
}

FILTER_ALL = "all"


@dataclass(frozen=True)
class AccountLoadData:
    """Session data prepared off-loop, before it is published to AppContext."""

    sessions: tuple[Session, ...]
    pool: AccountPool | None
    report: str
    # True khi lần nạp này đã gọi API session (thành công hay lỗi đều tính).
    api_synced: bool = False

COLUMNS = [
    {"name": "account", "label": "Account ID", "field": "account", "align": "left", "sortable": True},
    {
        "name": "login_identity",
        "label": "Email / tài khoản đăng nhập",
        "field": "login_identity",
        "align": "left",
        "sortable": True,
    },
    {
        "name": "added",
        "label": "Thêm vào hệ thống",
        "field": "added_ts",
        "align": "left",
        "sortable": True,
    },
    {
        "name": "used",
        "label": "Video đã xác nhận hôm nay",
        "field": "used",
        "align": "center",
        "sortable": True,
    },
    {"name": "total", "label": "Tổng hôm nay", "field": "total", "align": "center", "sortable": True},
    {"name": "state", "label": "Trạng thái", "field": "state", "align": "left", "sortable": True},
    {"name": "error", "label": "Lỗi gần nhất", "field": "error", "align": "left"},
]

USED_SLOT = """
<q-td :props="props" class="text-center">
  <q-badge :color="props.row.used >= props.row.quota ? 'orange' : 'green'"
           :label="props.value + '/' + props.row.quota" />
</q-td>
"""

STATE_SLOT = """
<q-td :props="props">
  <q-badge outline :color="props.row.state_color" :label="props.row.state_label" />
  <div v-if="props.row.state === 'expired'" class="text-xs"
       :class="props.row.login_identity ? 'text-red-700' : 'text-slate-500'">
    {{ props.row.login_identity ? 'Đăng nhập lại: ' + props.row.login_identity
                                : 'Không rõ email (chưa lấy kịp lúc cookie còn sống)' }}
  </div>
</q-td>
"""

ADDED_SLOT = """
<q-td :props="props">
  <div>{{ props.row.added_label }}</div>
  <div v-if="props.row.cookie_label" class="text-xs text-slate-500">
    cookie mới: {{ props.row.cookie_label }}
  </div>
</q-td>
"""

# Nạp lại cùng cookie vẫn ghi lại bản ghi; chỉ coi là "cookie mới" khi cách lúc thêm hơn 1 phút.
COOKIE_CHANGE_MIN_SECONDS = 60


def _local_time(value: object, timezone: str) -> str:
    if not isinstance(value, datetime):
        return "—"
    if value.tzinfo is None:
        value = value.replace(tzinfo=UTC)
    return value.astimezone(ZoneInfo(timezone)).strftime("%d/%m/%Y %H:%M")


def _latest_cookie_time(entry: dict[str, object]) -> datetime:
    times = [
        value
        for value in (entry.get("added_at"), entry.get("cookie_changed_at"))
        if isinstance(value, datetime)
    ]
    return max(times, default=datetime.min.replace(tzinfo=UTC))


def _added_columns(entry: dict[str, object], timezone: str) -> dict[str, object]:
    """Lúc tài khoản vào hệ thống (sắp xếp theo added_ts) và lúc cookie đăng nhập đổi gần nhất."""
    added = entry.get("added_at")
    changed = entry.get("cookie_changed_at")
    renewed = (
        isinstance(added, datetime)
        and isinstance(changed, datetime)
        and (changed - added).total_seconds() > COOKIE_CHANGE_MIN_SECONDS
    )
    return {
        "added_ts": added.timestamp() if isinstance(added, datetime) else 0,
        "added_label": _local_time(added, timezone),
        "cookie_label": _local_time(changed, timezone) if renewed else "",
    }


def build_accounts_tab(context: AppContext) -> None:
    cards: dict[str, ui.label] = {}
    last_signature: dict[str, object] = {}

    with ui.row().classes("w-full gap-3 flex-wrap"):
        for key, label in (
            ("total", "Tổng account"),
            ("ready", "Sẵn sàng"),
            ("cooldown", "Tạm dừng quota"),
            ("expired", "Cookie hết hạn"),
            ("blocked", "Bị chặn"),
            ("remaining", "Lượt khả dụng ước tính"),
        ):
            with ui.card().classes("flex-1 min-w-36 items-center py-3"):
                ui.label(label).classes("text-xs text-slate-500 text-center")
                cards[key] = ui.label("0").classes("text-2xl font-semibold")

    with ui.row().classes("w-full items-center gap-3 mt-2 flex-wrap"):
        search_input = ui.input(placeholder="Lọc theo account / email...").props(
            "outlined dense clearable"
        ).classes("w-72")
        state_filter = ui.select(
            {FILTER_ALL: "Tất cả trạng thái", **{k: v[0] for k, v in STATE_LABELS.items()}},
            value=FILTER_ALL,
        ).props("outlined dense").classes("w-52")
        reload_button = ui.button("Nạp lại từ thư mục", icon="refresh").props("outline dense")
        demo_count = ui.number(value=1000, min=1, max=MAX_DEMO_ACCOUNTS, precision=0).props(
            "outlined dense"
        ).classes("w-28")
        demo_button = ui.button("Account giả lập", icon="science").props("outline dense")
        identity_button = ui.button(
            "Lấy email & kiểm tra đăng nhập", icon="contact_mail"
        ).props("outline dense").tooltip(
            "Đọc Gmail/SĐT từ Muse cho tài khoản chưa có (cookie phải còn sống), "
            "đồng thời đánh dấu cookie đã bị đăng xuất. Không gửi gì, không tốn lượt."
        )
        source_label = ui.label(context.load_report).classes("text-sm text-slate-500")
    identity_label = ui.label("").classes("text-xs text-slate-600")
    proxy_pool_label = ui.label("").classes("text-xs text-slate-600")

    ui.label(
        "Quota Muse phụ thuộc credit và model. Cột video chỉ đếm lượt đã thành công; "
        "timeout không bị tính là đã dùng. Khi Muse báo thiếu credit, lỗi gần nhất sẽ "
        "hiện số cần/còn thực tế và app tự chuyển account."
    ).classes("text-xs text-slate-500")

    with ui.card().classes("w-full mt-2 py-2"):
        ui.label("Nhập file session từ extension").classes("text-sm font-medium")
        ui.label(
            f"Kéo file .json / .txt (cookies.txt hoặc chuỗi cookie) / .zip vào đây — file hợp lệ sẽ được chép vào "
            f"{context.config.sessions_dir.name}/ rồi nạp ngay."
        ).classes("text-xs text-slate-500")
        import_upload = ui.upload(
            auto_upload=True, multiple=True, label="Chọn file session"
        ).props('accept=".json,.txt,.zip" flat bordered').classes("w-full")
        import_status = ui.label("").classes("text-xs mt-1")
        import_errors = ui.label("").classes("text-xs text-red-600 whitespace-pre-line")

    shown_label = ui.label("").classes("text-xs text-slate-500 mt-1")

    table = ui.table(
        columns=COLUMNS, rows=[], row_key="account", pagination={"rowsPerPage": ROWS_PER_PAGE}
    )
    table.classes("w-full mt-1").props(
        f"flat bordered dense :rows-per-page-options='{ROWS_PER_PAGE_OPTIONS}'"
    )
    table.add_slot("body-cell-used", USED_SLOT)
    table.add_slot("body-cell-state", STATE_SLOT)
    table.add_slot("body-cell-added", ADDED_SLOT)

    def collect_rows(pool: AccountPool) -> tuple[list[dict], dict[str, int], int]:
        now = datetime.now(UTC)
        needle = (search_input.value or "").strip().lower()
        wanted = state_filter.value
        tally = {state.value: 0 for state in AccountState}
        matched: list[dict[str, object]] = []

        for entry in pool.usage(now):
            state = str(entry["state"])
            tally[state] += 1
            if wanted != FILTER_ALL and state != wanted:
                continue
            searchable = f'{entry["account"]} {entry["login_identity"]}'.lower()
            if needle and needle not in searchable:
                continue
            matched.append(entry)

        # Tài khoản vừa thêm hoặc vừa nhập cookie mới lên đầu, để nhập xong là thấy
        # ngay trong 200 dòng đầu (nhập lại tài khoản có sẵn không đổi lúc thêm).
        matched.sort(key=_latest_cookie_time, reverse=True)
        timezone = context.config.quota.timezone
        rows: list[dict] = []
        for entry in matched:
            state = str(entry["state"])
            label, color = STATE_LABELS[state]
            if state == AccountState.COOLDOWN.value:
                label = (
                    "Muse báo thiếu credit"
                    if entry["error"]
                    else "Đủ giới hạn ngày"
                )
            rows.append(
                {
                    **{k: v for k, v in entry.items() if k not in ("added_at", "cookie_changed_at")},
                    **_added_columns(entry, timezone),
                    "state_label": label,
                    "state_color": color,
                }
            )

        return rows, tally, len(matched)

    def refresh(force: bool = False) -> None:
        pool = context.pool
        if pool is None:
            for card in cards.values():
                card.text = "0"
            table.update_rows([])
            shown_label.text = "Chưa nạp account nào"
            source_label.text = context.load_report + auto_sync_hint(context)
            return

        rows, tally, total_matched = collect_rows(pool)
        total = sum(tally.values())
        remaining = pool.remaining_quota(datetime.now(UTC))

        cards["total"].text = str(total)
        cards["ready"].text = str(tally[AccountState.READY.value])
        cards["cooldown"].text = str(tally[AccountState.COOLDOWN.value])
        cards["expired"].text = str(tally[AccountState.EXPIRED.value])
        cards["blocked"].text = str(tally[AccountState.BLOCKED.value])
        cards["remaining"].text = str(remaining)
        source_label.text = context.load_report + auto_sync_hint(context)

        shown_label.text = f"Hiện {total_matched} account khớp bộ lọc"
        identity_label.text = context.identity_sweep_status
        proxy_pool_label.text = pool_stats(context.sessions).report()
        identity_button.set_enabled(not context.identity_sweep_running)

        # Chỉ đẩy dữ liệu khi thực sự đổi — 1000 dòng gửi lại mỗi nhịp sẽ nghẽn websocket.
        signature = (
            tuple(
                (
                    r["account"],
                    r["login_identity"],
                    r["used"],
                    r["quota"],
                    r["state"],
                    r["error"],
                    r["added_label"],
                    r["cookie_label"],
                )
                for r in rows
            ),
            total,
            remaining,
        )
        if last_signature.get("value") != signature:
            pushed_at = time.monotonic()
            if force or pushed_at - float(last_signature.get("pushed_at", 0.0)) >= TABLE_PUSH_INTERVAL:
                last_signature["value"] = signature
                last_signature["pushed_at"] = pushed_at
                table.update_rows(rows)

    async def reload_sessions() -> None:
        if not context.generation.begin_account_maintenance():
            ui.notify(
                "Đang tạo/xóa/nạp account; chưa thể nạp lại",
                type="warning",
            )
            return

        notification_type = "positive"
        try:
            reload_button.disable()
            loaded = await run.io_bound(
                load_accounts_data,
                context.storage,
                context.config.quota,
                context.config.session_api,
            )
            result = apply_loaded_accounts(context, loaded)
            validation = await revalidate_context_accounts(context)
            if validation is not None and validation.checked:
                failure_count = len(validation.transient_failures)
                result = (
                    f"{result}; xác minh {validation.checked}: "
                    f"{validation.revived} dùng lại được, "
                    f"xoá {validation.confirmed_expired} account đã bị Muse đăng xuất, "
                    f"{failure_count} lỗi tạm thời"
                )
                context.load_report = result
                if failure_count:
                    notification_type = "warning"
        except Exception as exc:  # noqa: BLE001 - keep freshly loaded local sessions
            result = f"{context.load_report}; không xác minh được: {exc}"
            context.load_report = result
            notification_type = "negative"
        finally:
            try:
                reload_button.enable()
            except RuntimeError:
                pass
            context.generation.end_account_maintenance()
        if not context.sessions and notification_type == "positive":
            notification_type = "warning"
        ui.notify(result, type=notification_type)
        context.notify()

    def use_demo_accounts() -> None:
        if not context.generation.begin_account_maintenance():
            ui.notify(
                "Đang tạo/xóa/nạp account; chưa thể đổi account giả lập",
                type="warning",
            )
            return
        try:
            count = int(demo_count.value or 1)
            context.sessions = demo_sessions(count)
            context.pool = AccountPool(context.sessions, context.config.quota)
            context.demo_accounts = True
            context.load_report = f"{count} account giả lập (không gọi mạng)"
            ui.notify(context.load_report, type="positive")
            context.notify()
        finally:
            context.generation.end_account_maintenance()

    def show_import_status(text: str, tone: str) -> None:
        import_status.text = text
        import_status.classes(replace=f"text-xs mt-1 {tone}")

    imports: SessionImportQueue = context.session_imports
    if imports is None:
        imports = context.session_imports = SessionImportQueue(
            context,
            publish=publish_sessions,
            # Cookie vừa nhập còn sống: lấy luôn Gmail/SĐT để sau này biết đăng nhập lại ai.
            sweep=lambda accounts: run_identity_sweep(context, only=accounts),
        )

    async def receive_session_file(event) -> None:
        """Chỉ đọc file rồi xếp hàng; nhập thật chạy ở SessionImportQueue (theo lô)."""
        try:
            uploaded = await read_upload(
                event,
                allowed_suffixes=ALLOWED_SUFFIXES,
                max_bytes=MAX_IMPORT_BYTES,
            )
        except UploadValidationError as exc:
            imports.reject(str(getattr(event.file, "name", "?")), str(exc))
            return
        imports.add(uploaded.name, uploaded.content)

    # Mở trang lúc một đợt đã xong thì không báo lại đợt đó.
    watched = {
        "revision": -1,
        "notified": imports.run.run_id if imports.run and not imports.running else 0,
        "cleared_at": 0.0,
    }

    def watch_imports() -> None:
        """Tiến độ nhập (mỗi giây): một dòng trạng thái, một thông báo khi xong cả đợt."""
        if imports.revision == watched["revision"]:
            return
        watched["revision"] = imports.revision
        current = imports.run
        if current is None:
            return
        finished = current.finished_at is not None
        clean = not current.failed and not current.unpublished
        tone = "text-slate-600" if not finished else ("text-green-700" if clean else "text-orange-700")
        show_import_status(imports.status_text(), tone)
        shown = current.errors[-5:]
        more = current.failed - len(shown)
        import_errors.text = "\n".join(shown) + (f"\n…và {more} file lỗi khác" if more > 0 else "")
        now = time.monotonic()
        if finished or now - watched["cleared_at"] >= UPLOAD_CLEAR_INTERVAL:
            # Bỏ file đã tải xong khỏi ô tải lên (gom lại, không gọi theo từng file).
            watched["cleared_at"] = now
            import_upload.run_method("removeUploadedFiles")
        if finished and current.run_id != watched["notified"]:
            watched["notified"] = current.run_id
            ui.notify(f"Nhập xong {current.summary()}", type="positive" if clean else "warning")

    import_upload.on_upload(receive_session_file)
    reload_button.on_click(reload_sessions)
    demo_button.on_click(use_demo_accounts)
    search_input.on_value_change(lambda _: refresh(force=True))
    state_filter.on_value_change(lambda _: refresh(force=True))
    identity_button.on_click(lambda: background_tasks.create(run_identity_sweep(context)))

    unsubscribe_refresh = context.on_change(refresh)
    ui.context.client.on_delete(unsubscribe_refresh)
    ui.timer(1.0, refresh)
    ui.timer(1.0, watch_imports)
    refresh()


def load_accounts_data(
    storage: Storage,
    quota: QuotaPolicy,
    session_api: SessionApiConfig | None = None,
) -> AccountLoadData:
    """Load sessions without receiving or mutating the shared AppContext."""

    api_report = ""
    api_synced = bool(session_api is not None and session_api.enabled)
    if session_api is not None and session_api.enabled:
        # API sessions land in the same storage, so the load below picks
        # them up together with any manually imported sessions.
        try:
            api_result = sync_sessions_from_api(session_api, storage)
        except Exception as exc:  # noqa: BLE001 - session cũ vẫn phải nạp được
            api_report = f"; API lỗi ({type(exc).__name__})"
        else:
            api_report = f"; {api_result.report}"
            if api_result.failures:
                api_report += f" ({api_result.failures[0]})"

    try:
        sessions, failures = storage.load_sessions()
        # Account chưa có proxy: gán proxy đang ít account nhất trong pool (và lưu lại).
        try:
            sessions, assigned = assign_missing_proxies(storage, sessions)
        except (SqlServerError, OSError, ValueError) as exc:
            proxy_report = f"; không gán được proxy ({exc})"
        else:
            proxy_report = f"; gán proxy cho {assigned} account chưa có" if assigned else ""
        pool = (
            AccountPool(sessions, quota, store=storage.account_state_store())
            if sessions
            else None
        )
    except (SessionLoadError, SqlServerError) as exc:
        return AccountLoadData((), None, f"Lỗi: {exc}{api_report}", api_synced)

    suffix = f", {len(failures)} session lỗi" if failures else ""
    report = f"{len(sessions)} account từ {storage.label}{suffix}{api_report}{proxy_report}"
    return AccountLoadData(sessions, pool, report, api_synced)


async def publish_sessions(context: AppContext, accounts: list[str]) -> bool:
    """Đưa các tài khoản vừa nhập vào danh sách đang chạy, kể cả khi batch đang chạy.

    Gọi một lần cho cả lô file: đọc lại session từ kho ở luồng phụ, cập nhật pool
    một lần, báo giao diện một lần.
    """
    # "Nạp lại" đang dựng pool mới từ kho: chờ nó xong, kẻo pool mới đè mất.
    for _ in range(MAINTENANCE_WAIT_STEPS):
        if not context.generation.is_account_maintenance:
            break
        await asyncio.sleep(MAINTENANCE_WAIT_SECONDS)
    if context.pool is None or context.demo_accounts:
        # Chưa có pool thật: dựng từ kho, việc này cần khóa bảo trì như "Nạp lại".
        if not context.generation.begin_account_maintenance():
            return False
        try:
            loaded = await asyncio.to_thread(
                load_accounts_data, context.storage, context.config.quota
            )
            apply_loaded_accounts(context, loaded)
        finally:
            context.generation.end_account_maintenance()
        await revalidate_context_accounts(context)
    else:
        sessions = await asyncio.to_thread(context.storage.load_sessions_for, accounts)
        if not sessions or context.pool is None:
            return False
        if any(not session.proxy for session in sessions):
            try:
                sessions, _ = await asyncio.to_thread(
                    assign_missing_proxies, context.storage, context.sessions, sessions
                )
            except (SqlServerError, OSError, ValueError):
                pass  # vẫn vào pool, chỉ là chạy không proxy (trên máy chủ) như trước
        await context.pool.upsert_sessions(sessions)
        fresh = {session.account: session for session in sessions}
        context.sessions = (
            *(s for s in context.sessions if s.account not in fresh),
            *fresh.values(),
        )
    context.notify()
    return True


def apply_loaded_accounts(context: AppContext, loaded: AccountLoadData) -> str:
    """Publish one completed load atomically from the event-loop thread."""

    context.sessions = loaded.sessions
    context.pool = loaded.pool
    context.load_report = loaded.report
    context.demo_accounts = False
    if loaded.api_synced:
        context.session_api_synced_at = datetime.now(UTC)
    return loaded.report


def load_accounts(context: AppContext) -> str:
    """Synchronous startup wrapper; interactive reload uses the pure loader."""

    loaded = load_accounts_data(
        context.storage, context.config.quota, context.config.session_api
    )
    return apply_loaded_accounts(context, loaded)
