"""Tab Máy worker: duyệt, tạm dừng, số job mỗi máy, máy chủ có tạo video không."""

from __future__ import annotations

from typing import Any

from fastapi import APIRouter
from pydantic import BaseModel, Field

from muse.ui.workers_panel import capacity_summary, worker_rows
from muse.web.common import fail
from muse.web.live import TOPIC_RUNTIME, TOPIC_WORKERS, LiveHub
from muse.workers.registry import MAX_JOBS_PER_WORKER, MAX_TOTAL_LIMIT


class MaxJobsRequest(BaseModel):
    value: int = Field(ge=1, le=MAX_JOBS_PER_WORKER)


class WorkerSettingsRequest(BaseModel):
    max_total: int | None = Field(default=None, ge=1, le=MAX_TOTAL_LIMIT)
    master_runs_jobs: bool | None = None


def build_workers_router(context: Any, live: LiveHub) -> APIRouter:
    router = APIRouter()

    def hub():
        if context.worker_hub is None:
            raise fail(503, "Chưa bật chạy nhiều máy")
        return context.worker_hub

    @router.get("/workers")
    async def workers() -> dict[str, object]:
        current = hub()
        return {
            "rows": worker_rows(current, context.config.quota.timezone),
            "summary": capacity_summary(current, context.config.runner.concurrency),
            "max_total": current.max_total,
            "master_runs_jobs": current.master_runs_jobs,
            "public_url": context.config.api.public_url or "",
            "max_jobs_limit": MAX_JOBS_PER_WORKER,
            "max_total_limit": MAX_TOTAL_LIMIT,
        }

    def done() -> dict[str, object]:
        live.mark(TOPIC_WORKERS, TOPIC_RUNTIME)
        return {"ok": True}

    @router.post("/workers/{machine_id}/approve")
    async def approve(machine_id: str) -> dict[str, object]:
        if not hub().approve(machine_id):
            raise fail(404, "Không thấy máy này")
        return done()

    @router.post("/workers/{machine_id}/pause")
    async def pause(machine_id: str) -> dict[str, object]:
        hub().set_enabled(machine_id, False)
        return done()

    @router.post("/workers/{machine_id}/resume")
    async def resume(machine_id: str) -> dict[str, object]:
        hub().set_enabled(machine_id, True)
        return done()

    @router.put("/workers/{machine_id}/max-jobs")
    async def max_jobs(machine_id: str, body: MaxJobsRequest) -> dict[str, object]:
        if not hub().set_max_jobs(machine_id, body.value):
            raise fail(404, "Không thấy máy này")
        return done()

    @router.delete("/workers/{machine_id}")
    async def remove(machine_id: str) -> dict[str, object]:
        await hub().remove(machine_id)
        return done()

    @router.put("/workers-settings")
    async def settings(body: WorkerSettingsRequest) -> dict[str, object]:
        current = hub()
        if body.max_total is not None:
            current.set_max_total(body.max_total)
        if body.master_runs_jobs is not None:
            current.set_master_runs_jobs(body.master_runs_jobs)
        return done()

    return router
