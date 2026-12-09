"""Tab Tài khoản: bảng account theo trang (lọc / sắp xếp ở server), nạp lại, nhập cookie."""

from __future__ import annotations

import asyncio
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

from fastapi import APIRouter, File, Query, UploadFile
from pydantic import BaseModel, Field

from muse.accounts import AccountPool, AccountState
from muse.proxy_pool import pool_stats
from muse.session_import import ALLOWED_SUFFIXES, MAX_IMPORT_BYTES
from muse.ui.account_reload import revalidate_context_accounts, run_identity_sweep
from muse.ui.accounts_panel import (
    MAX_DEMO_ACCOUNTS,
    STATE_LABELS,
    _added_columns,
    _latest_cookie_time,
    apply_loaded_accounts,
    load_accounts_data,
    publish_sessions,
)
from muse.ui.session_import_queue import SessionImportQueue
from muse.ui.session_refresh import auto_sync_hint
from muse.ui.state import demo_sessions
from muse.web.common import fail, in_thread
from muse.web.live import TOPIC_ACCOUNTS, TOPIC_IMPORTS, TOPIC_RUNTIME, LiveHub

MAX_ACCOUNT_PAGE = 1000
SORT_KEYS = {
    "account": lambda row: str(row["account"]).lower(),
    "login_identity": lambda row: str(row["login_identity"]).lower(),
    "added": lambda row: float(row["added_ts"]),
    "used": lambda row: int(row["used"]),
    "total": lambda row: int(row["total"]),
    "state": lambda row: str(row["state"]),
}
SHOWN_IMPORT_ERRORS = 5
# Bộ lọc/thẻ đếm riêng, không phải một AccountState: account khoá video vẫn mang state
# của nó (thường là "ready") và vẫn nhận job ảnh.
VIDEO_BLOCKED = "video_blocked"
VIDEO_LOCK_NOTE = "khoá tay trên giao diện"


class DemoRequest(BaseModel):
    count: int = Field(ge=1, le=MAX_DEMO_ACCOUNTS)


class VideoLockRequest(BaseModel):
    account: str = Field(min_length=1, max_length=200)
    blocked: bool


def empty_tally() -> dict[str, int]:
    return {**{item.value: 0 for item in AccountState}, VIDEO_BLOCKED: 0}


def ensure_import_queue(context: Any) -> SessionImportQueue:
    """Một hàng đợi nhập cookie cho cả app (tab cũ tạo lúc mở tab; giờ tạo lúc khởi động)."""
    if context.session_imports is None:
        context.session_imports = SessionImportQueue(
            context,
            publish=publish_sessions,
            # Cookie vừa nhập còn sống: lấy luôn Gmail/SĐT để sau này biết đăng nhập lại ai.
            sweep=lambda accounts: run_identity_sweep(context, only=accounts),
        )
    return context.session_imports


def import_status(queue: SessionImportQueue) -> dict[str, object]:
    run = queue.run
    if run is None:
        return {
            "text": "", "running": False, "run_id": 0, "finished": False, "clean": True,
            "summary": "", "total": 0, "errors": [], "more_errors": 0,
        }
    errors = list(run.errors)
    clean = run.failed == 0 and run.unpublished == 0
    return {
        "text": queue.status_text(),
        "running": queue.running,
        "run_id": run.run_id,
        "finished": run.finished_at is not None,
        "clean": clean,
        "summary": run.summary(),
        "total": run.total,
        "errors": errors[-SHOWN_IMPORT_ERRORS:],
        "more_errors": max(0, run.failed - SHOWN_IMPORT_ERRORS),
    }


def build_accounts_router(context: Any, live: LiveHub) -> APIRouter:
    router = APIRouter()
    imports = ensure_import_queue(context)

    def rows_for(pool: AccountPool, search: str, state: str) -> tuple[list[dict], dict[str, int]]:
        now = datetime.now(UTC)
        needle = search.strip().lower()
        tally = empty_tally()
        matched: list[dict[str, object]] = []
        for entry in pool.usage(now):
            entry_state = str(entry["state"])
            tally[entry_state] += 1
            if entry["video_blocked"]:
                tally[VIDEO_BLOCKED] += 1
            if state == VIDEO_BLOCKED:
                if not entry["video_blocked"]:
                    continue
            elif state != "all" and entry_state != state:
                continue
            if needle and needle not in f'{entry["account"]} {entry["login_identity"]}'.lower():
                continue
            matched.append(entry)
        # Tài khoản vừa thêm hoặc vừa nhập cookie mới lên đầu.
        matched.sort(key=_latest_cookie_time, reverse=True)
        timezone = context.config.quota.timezone
        rows: list[dict[str, object]] = []
        for entry in matched:
            entry_state = str(entry["state"])
            label, color = STATE_LABELS[entry_state]
            if entry_state == AccountState.COOLDOWN.value:
                label = "Muse báo thiếu credit" if entry["error"] else "Đủ giới hạn ngày"
            rows.append(
                {
                    **{k: v for k, v in entry.items() if k not in ("added_at", "cookie_changed_at")},
                    **_added_columns(entry, timezone),
                    "state_label": label,
                    "state_color": color,
                }
            )
        return rows, tally

    @router.get("/accounts")
    async def accounts(
        search: str = Query("", max_length=200),
        state: str = "all",
        sort: str = "",
        desc: bool = False,
        page: int = Query(1, ge=1),
        size: int = Query(50, ge=1, le=MAX_ACCOUNT_PAGE),
    ) -> dict[str, object]:
        pool = context.pool
        header = {
            "load_report": context.load_report + auto_sync_hint(context),
            "identity_status": context.identity_sweep_status,
            "identity_running": context.identity_sweep_running,
            "proxy_pool": pool_stats(context.sessions).report(),
            "demo": context.demo_accounts,
            "quota_per_day": context.config.quota.per_day,
        }
        if pool is None:
            return {
                **header, "rows": [], "total": 0, "remaining": 0,
                "tally": empty_tally(), "loaded": False,
            }
        rows, tally = rows_for(pool, search, state)
        if sort in SORT_KEYS:
            rows.sort(key=SORT_KEYS[sort], reverse=desc)
        total = len(rows)
        start = (page - 1) * size
        return {
            **header,
            "rows": rows[start : start + size],
            "total": total,
            "tally": tally,
            "remaining": pool.remaining_quota(datetime.now(UTC)),
            "loaded": True,
        }

    @router.post("/accounts/reload")
    async def reload() -> dict[str, object]:
        runtime = context.generation
        if not runtime.begin_account_maintenance():
            raise fail(409, "Đang tạo/xóa/nạp account; chưa thể nạp lại")
        kind = "positive"
        try:
            loaded = await in_thread(
                load_accounts_data,
                context.storage,
                context.config.quota,
                context.config.session_api,
            )
            apply_loaded_accounts(context, loaded)
            result = loaded.report
            try:
                validation = await revalidate_context_accounts(context)
            except Exception as exc:  # noqa: BLE001 - chỉ là bước xác minh lại
                kind = "negative"
                context.load_report = f"{context.load_report}; không xác minh được: {exc}"
                result = context.load_report
            else:
                if validation is not None and validation.checked:
                    result = (
                        f"{loaded.report}; xác minh {validation.checked}: "
                        f"{validation.revived} dùng lại được, "
                        f"xoá {validation.confirmed_expired} account đã bị Muse đăng xuất, "
                        f"{validation.transient_failures} lỗi tạm thời"
                    )
                    context.load_report = result
                    if validation.transient_failures:
                        kind = "warning"
        finally:
            runtime.end_account_maintenance()
        if not context.sessions and kind == "positive":
            kind = "warning"
        context.notify()
        live.mark(TOPIC_ACCOUNTS, TOPIC_RUNTIME)
        return {"message": result, "type": kind}

    @router.post("/accounts/check-logout")
    async def check_logout() -> dict[str, object]:
        """Kiểm tra mọi account đang rảnh còn đăng nhập không; bị Muse đăng xuất (401) thì
        xoá luôn cookie/account. Lỗi tạm thời (mạng, timeout) thì giữ nguyên."""
        runtime = context.generation
        if context.pool is None or context.demo_accounts:
            raise fail(409, "Chưa nạp account thật")
        if not runtime.begin_account_maintenance():
            raise fail(409, "Đang tạo/xóa/nạp account; chưa thể kiểm tra")
        try:
            result = await revalidate_context_accounts(context, all_accounts=True)
        finally:
            runtime.end_account_maintenance()
        context.notify()
        live.mark(TOPIC_ACCOUNTS, TOPIC_RUNTIME)
        if result is None:
            return {"message": "Không có account để kiểm tra", "type": "warning", "deleted": 0}
        failed = len(result.transient_failures)
        message = (
            f"Đã kiểm tra {result.checked}: còn đăng nhập {result.checked - result.confirmed_expired - failed}, "
            f"xoá {result.confirmed_expired} account đã bị đăng xuất, {failed} lỗi tạm thời (giữ lại)"
        )
        context.load_report = message
        return {
            "message": message,
            "type": "warning" if failed else "positive",
            "deleted": result.confirmed_expired,
        }

    @router.post("/accounts/video-lock")
    async def video_lock(body: VideoLockRequest) -> dict[str, object]:
        """Khoá/mở khoá việc nhận job video của một account (job ảnh vẫn chạy)."""
        pool = context.pool
        if pool is None:
            raise fail(409, "Chưa nạp account")
        updated = await pool.set_video_blocked(
            body.account, body.blocked, datetime.now(UTC), detail=VIDEO_LOCK_NOTE
        )
        if updated is None:
            raise fail(404, f"Không có account {body.account}")
        context.notify()
        live.mark(TOPIC_ACCOUNTS, TOPIC_RUNTIME)
        action = "Đã khoá video" if body.blocked else "Đã mở khoá video"
        return {"message": f"{action}: {body.account}", "video_blocked": updated.video_blocked_at is not None}

    @router.post("/accounts/demo")
    async def use_demo(body: DemoRequest) -> dict[str, object]:
        runtime = context.generation
        if not runtime.begin_account_maintenance():
            raise fail(409, "Đang tạo/xóa/nạp account; chưa thể đổi account giả lập")
        try:
            context.sessions = demo_sessions(body.count)
            context.pool = AccountPool(context.sessions, context.config.quota)
            context.demo_accounts = True
            context.load_report = f"{body.count} account giả lập (không gọi mạng)"
        finally:
            runtime.end_account_maintenance()
        context.notify()
        return {"message": context.load_report}

    @router.post("/accounts/identity-sweep")
    async def identity_sweep() -> dict[str, object]:
        if context.identity_sweep_running:
            return {"started": False, "message": "Đang chạy rồi"}
        asyncio.get_running_loop().create_task(run_identity_sweep(context))
        live.mark(TOPIC_ACCOUNTS)
        return {"started": True}

    @router.post("/accounts/import")
    async def import_files(files: list[UploadFile] = File(...)) -> dict[str, object]:
        for upload in files:
            name = Path(upload.filename or "").name
            if not name:
                imports.reject("?", "Tên file không hợp lệ")
                continue
            if Path(name).suffix.lower() not in ALLOWED_SUFFIXES:
                allowed = ", ".join(sorted(ALLOWED_SUFFIXES))
                imports.reject(name, f"{name}: định dạng không được hỗ trợ; chỉ nhận {allowed}")
                continue
            content = await upload.read(MAX_IMPORT_BYTES + 1)
            if len(content) > MAX_IMPORT_BYTES:
                imports.reject(name, f"{name}: kích thước vượt mức cho phép")
            elif not content:
                imports.reject(name, f"{name}: file rỗng")
            else:
                imports.add(name, content)
        live.mark(TOPIC_IMPORTS)
        return import_status(imports)

    @router.get("/accounts/import-status")
    async def import_progress() -> dict[str, object]:
        return import_status(imports)

    return router
