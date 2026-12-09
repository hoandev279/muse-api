"""Tab Proxy: pool proxy theo trang, thêm, kiểm tra, bật/tắt, xoá, chuyển account."""

from __future__ import annotations

import asyncio
import time
from datetime import UTC, datetime
from typing import Any

from fastapi import APIRouter, Query
from pydantic import BaseModel, Field

from muse.proxy_pool import assign_missing_proxies, move_accounts_off, pool_stats, sync_pool
from muse.proxy_store import SOURCE_MANUAL, ProxyRecord, parse_proxy_lines
from muse.ui.proxies_panel import (
    CHECK_CONCURRENCY,
    FILTER_ALL,
    MAX_PROXY_FILE_BYTES,
    RECORDS_RELOAD_SECONDS,
    check_proxy,
    proxy_rows,
    publish_updated_sessions,
)
from muse.web.common import fail, in_thread
from muse.web.live import TOPIC_PROXIES, LiveHub

MAX_PROXY_PAGE = 1000
SORT_KEYS = {
    "label": lambda row: str(row["label"]).lower(),
    "accounts": lambda row: int(row["accounts"]),
    "done": lambda row: int(row["done"]),
    "failed": lambda row: int(row["failed"]),
    "rate": lambda row: float(row["rate_value"]),
}


class AddRequest(BaseModel):
    text: str = Field(max_length=MAX_PROXY_FILE_BYTES)


class CheckRequest(BaseModel):
    keys: list[str] | None = Field(default=None, max_length=10000)
    search: str = ""
    filter: str = FILTER_ALL


class EnabledRequest(BaseModel):
    enabled: bool


def _matches(row: dict[str, Any], needle: str, wanted: str) -> bool:
    if needle and needle not in str(row["label"]).lower():
        return False
    return (
        wanted == FILTER_ALL
        or (wanted == "enabled" and row["enabled"])
        or (wanted == "disabled" and not row["enabled"])
        or (wanted == "bad" and row["check_ok"] is False)
        or (wanted == "unused" and row["accounts"] == 0)
    )


def build_proxies_router(context: Any, live: LiveHub) -> APIRouter:
    router = APIRouter()
    storage = context.storage
    checks = context.proxy_checks
    cache: dict[str, Any] = {"records": [], "loaded_at": -RECORDS_RELOAD_SECONDS, "error": ""}

    async def records(force: bool = False) -> list[ProxyRecord]:
        if force or time.monotonic() - cache["loaded_at"] >= RECORDS_RELOAD_SECONDS:
            try:
                # sync_pool còn ghi thêm proxy chỉ có trong session vào pool.
                cache["records"] = await in_thread(sync_pool, storage, context.sessions)
                cache["error"] = ""
            except Exception as exc:  # noqa: BLE001 - SQL Server tạm lỗi: giữ danh sách cũ
                cache["error"] = f"Không đọc được danh sách proxy: {exc}"
            cache["loaded_at"] = time.monotonic()
        return cache["records"]

    def all_rows(found: list[ProxyRecord]) -> list[dict[str, Any]]:
        return proxy_rows(
            found,
            context.sessions,
            tuple(context.generation.state.results.values()),
            checks,
            now=datetime.now(UTC),
            timezone=context.config.quota.timezone,
        )

    def record_for(key: str) -> ProxyRecord:
        record = next((item for item in cache["records"] if item.key == key), None)
        if record is None:
            raise fail(404, "Proxy không còn trong pool")
        return record

    @router.get("/proxies")
    async def proxies(
        search: str = Query("", max_length=200),
        filter: str = FILTER_ALL,
        sort: str = "",
        desc: bool = False,
        page: int = Query(1, ge=1),
        size: int = Query(50, ge=1, le=MAX_PROXY_PAGE),
    ) -> dict[str, object]:
        found = await records()
        rows = all_rows(found)
        stats = pool_stats(context.sessions)
        enabled = sum(1 for record in found if record.enabled)
        bad = sum(1 for row in rows if row["check_ok"] is False)
        summary = (
            f"{len(found)} proxy trong pool ({enabled} đang dùng, {len(found) - enabled} đã tắt) · "
            f"{stats.accounts_with_proxy} account có proxy · {stats.accounts_without_proxy} chưa có"
            + (f" · {bad} proxy kiểm tra lỗi" if bad else "")
        )
        needle = search.strip().lower()
        shown = [row for row in rows if _matches(row, needle, filter)]
        if sort in SORT_KEYS:
            shown.sort(key=SORT_KEYS[sort], reverse=desc)
        start = (page - 1) * size
        return {
            "rows": shown[start : start + size],
            "total": len(shown),
            "summary": summary,
            "error": cache["error"],
            "check_status": context.proxy_check_status,
            "check_running": context.proxy_check_running,
        }

    @router.post("/proxies/add")
    async def add(body: AddRequest) -> dict[str, object]:
        parsed = parse_proxy_lines(body.text)
        if not parsed.urls and not parsed.invalid:
            raise fail(422, "Chưa có dòng nào")
        try:
            added = await in_thread(storage.proxy_store().add, parsed.urls, SOURCE_MANUAL)
            # Account đang thiếu proxy nhận luôn proxy mới (proxy mới 0 account nên được ưu tiên).
            missing = tuple(session for session in context.sessions if not session.proxy)
            assigned = 0
            if missing:
                updated, assigned = await in_thread(
                    assign_missing_proxies, storage, context.sessions, missing
                )
                await publish_updated_sessions(context, updated)
        except Exception as exc:  # noqa: BLE001 - báo lên giao diện
            raise fail(422, f"Không thêm được: {exc}") from exc
        message = f"Đã thêm {len(added)} proxy mới, {len(parsed.urls) - len(added)} đã có sẵn"
        if parsed.invalid:
            lines = ", ".join(str(number) for number, _ in parsed.invalid[:15])
            message += f"; {len(parsed.invalid)} dòng không đọc được (dòng {lines}: {parsed.invalid[0][1]})"
        if assigned:
            message += f"; gán cho {assigned} account chưa có proxy"
        await records(force=True)
        live.mark(TOPIC_PROXIES)
        return {"message": message, "warning": bool(parsed.invalid), "added": len(added)}

    async def run_checks(found: list[ProxyRecord]) -> None:
        context.proxy_check_running = True
        gate = asyncio.Semaphore(CHECK_CONCURRENCY)
        done = 0
        target = f"{context.config.base_url.rstrip('/')}/"

        async def one(record: ProxyRecord) -> None:
            nonlocal done
            async with gate:
                checks[record.key] = await check_proxy(record.url, target)
            done += 1
            bad = sum(1 for r in found if (c := checks.get(r.key)) and not c.ok)
            context.proxy_check_status = f"Đang kiểm tra {done}/{len(found)} · {bad} lỗi"

        try:
            context.proxy_check_status = f"Đang kiểm tra 0/{len(found)}"
            await asyncio.gather(*(one(record) for record in found))
            bad = sum(1 for r in found if not checks[r.key].ok)
            context.proxy_check_status = (
                f"Kiểm tra xong {len(found)} proxy lúc {datetime.now():%H:%M}: "
                f"{len(found) - bad} sống, {bad} lỗi"
            )
        finally:
            context.proxy_check_running = False

    @router.post("/proxies/check")
    async def check(body: CheckRequest) -> dict[str, object]:
        if context.proxy_check_running:
            return {"started": False}
        found = await records()
        if body.keys is not None:
            wanted = set(body.keys)
            targets = [record for record in found if record.key in wanted]
        else:
            # "Kiểm tra tất cả": mọi proxy khớp bộ lọc đang xem (mọi trang).
            needle = body.search.strip().lower()
            keys = {row["key"] for row in all_rows(found) if _matches(row, needle, body.filter)}
            targets = [record for record in found if record.key in keys] or found
        if not targets:
            return {"started": False}
        asyncio.get_running_loop().create_task(run_checks(targets))
        live.mark(TOPIC_PROXIES)
        return {"started": True, "count": len(targets)}

    @router.post("/proxies/{key}/enabled")
    async def set_enabled(key: str, body: EnabledRequest) -> dict[str, object]:
        await in_thread(storage.proxy_store().set_enabled, key, body.enabled)
        await records(force=True)
        live.mark(TOPIC_PROXIES)
        return {"ok": True}

    @router.delete("/proxies/{key}")
    async def remove(key: str) -> dict[str, object]:
        await records()
        record = record_for(key)
        if any(session.proxy == record.url for session in context.sessions):
            raise fail(409, "Còn account dùng proxy này — bấm Chuyển account trước")
        await in_thread(storage.proxy_store().remove, record.key)
        checks.pop(record.key, None)
        await records(force=True)
        live.mark(TOPIC_PROXIES)
        return {"message": f"Đã xoá {record.label} khỏi pool"}

    @router.post("/proxies/{key}/move")
    async def move(key: str) -> dict[str, object]:
        await records()
        record = record_for(key)
        try:
            updated, moved = await in_thread(move_accounts_off, storage, context.sessions, record.url)
            await publish_updated_sessions(context, updated)
        except Exception as exc:  # noqa: BLE001
            raise fail(422, f"Không chuyển được: {exc}") from exc
        await records(force=True)
        live.mark(TOPIC_PROXIES)
        if not moved:
            return {"moved": 0, "message": "Không còn proxy nào đang bật để chuyển sang"}
        return {"moved": moved, "message": f"Đã chuyển {moved} account khỏi {record.label}"}

    return router
