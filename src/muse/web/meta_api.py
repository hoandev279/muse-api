"""Thông tin chung cho mọi tab: người đang đăng nhập, lựa chọn của form, trạng thái chạy, log."""

from __future__ import annotations

from datetime import UTC, datetime
from typing import Any

from fastapi import APIRouter, Request

from muse.asset_library import ALLOWED_ASSET_SUFFIXES, MAX_ALIAS_LENGTH
from muse.jobs import (
    DEFAULT_DURATION,
    DEFAULT_MODEL,
    DEFAULT_RATIO,
    MUSE_IMAGE_MODEL,
    VIDEO_MODEL_DURATIONS,
    MediaKind,
)
from muse.reference_store import DEFAULT_MAX_REFERENCE_BYTES
from muse.runner import JobStatus
from muse.session_import import ALLOWED_SUFFIXES, MAX_IMPORT_BYTES
from muse.ui.generate_panel import (
    IMAGE_MODEL_OPTIONS,
    IMAGE_RATIO_OPTIONS,
    KIND_OPTIONS,
    SEPARATOR_OPTIONS,
    VIDEO_MODEL_OPTIONS,
    VIDEO_RATIO_OPTIONS,
)
from muse.ui.result_period import PERIOD_OPTIONS
from muse.ui.state import STATUS_LABELS
from muse.web.common import username
from muse.web.jobs_api import MAX_PAIRED_REFERENCES, MAX_REFERENCE_FILES
from muse.web.live import LiveHub
from muse.workers.distributed import combined_capacity

MODE_LABELS = {"real": "CHẠY ẨN", "browser": "DEBUG", "demo": "DEMO"}
DEFAULT_IMAGE_MODEL = MUSE_IMAGE_MODEL
DEFAULT_IMAGE_RATIO = "1:1"


def _options(mapping: dict[Any, str]) -> list[dict[str, object]]:
    return [{"value": str(key), "label": label} for key, label in mapping.items()]


def total_threads(context: Any) -> int:
    local = context.config.runner.concurrency
    hub = context.worker_hub
    if hub is None:
        return local
    return combined_capacity(hub.local_slots(local), hub.remote_capacity(), hub.max_total)


def build_meta_router(context: Any, live: LiveHub) -> APIRouter:
    router = APIRouter()

    @router.get("/me")
    async def me(request: Request) -> dict[str, object]:
        return {"username": username(request)}

    @router.get("/meta")
    async def meta() -> dict[str, object]:
        return {
            "kinds": _options(KIND_OPTIONS),
            "video_models": _options(VIDEO_MODEL_OPTIONS),
            "image_models": _options(IMAGE_MODEL_OPTIONS),
            "durations": {
                model: sorted(values) for model, values in VIDEO_MODEL_DURATIONS.items()
            },
            "video_ratios": _options(VIDEO_RATIO_OPTIONS),
            "image_ratios": _options(IMAGE_RATIO_OPTIONS),
            "separators": _options(SEPARATOR_OPTIONS),
            "periods": _options(PERIOD_OPTIONS),
            "statuses": [
                {"value": status.value, "label": STATUS_LABELS[status][0], "color": STATUS_LABELS[status][1]}
                for status in JobStatus
            ],
            "defaults": {
                "kind": MediaKind.VIDEO.value,
                "video_model": DEFAULT_MODEL,
                "image_model": DEFAULT_IMAGE_MODEL,
                "duration": DEFAULT_DURATION,
                "video_ratio": DEFAULT_RATIO,
                "image_ratio": DEFAULT_IMAGE_RATIO,
            },
            "muse": {
                "video_template": context.config.muse.video_template,
                "image_template": context.config.muse.image_template,
                "max_nudges": context.config.muse.max_nudges,
                "reference_hint": context.config.muse.reference_hint,
                "base_url": context.config.base_url,
            },
            "limits": {
                "max_reference_files": MAX_REFERENCE_FILES,
                "max_paired_references": MAX_PAIRED_REFERENCES,
                "max_reference_bytes": DEFAULT_MAX_REFERENCE_BYTES,
                "max_asset_bytes": context.asset_library.max_bytes,
                "max_alias_length": MAX_ALIAS_LENGTH,
                "asset_suffixes": sorted(ALLOWED_ASSET_SUFFIXES),
                "session_suffixes": sorted(ALLOWED_SUFFIXES),
                "max_session_bytes": MAX_IMPORT_BYTES,
                "prompt_suffixes": [".txt", ".csv"],
                "max_prompt_file_bytes": 5 * 1024 * 1024,
            },
        }

    @router.get("/runtime")
    async def runtime_status() -> dict[str, object]:
        runtime = context.generation
        pool = context.pool
        mode = context.config.client.mode
        return {
            "mode": mode,
            "mode_label": MODE_LABELS.get(mode, mode),
            "accounts": len(context.sessions),
            "pool_loaded": pool is not None,
            "remaining_quota": pool.remaining_quota(datetime.now(UTC)) if pool is not None else 0,
            "threads": total_threads(context),
            "quota_per_day": context.config.quota.per_day,
            "running": runtime.state.is_running,
            "busy": runtime.is_busy,
            "deleting": runtime.is_deleting,
            "maintenance": runtime.is_account_maintenance,
            "queued": len(getattr(getattr(context, "api_server", None), "queue", ()) or ()),
        }

    @router.get("/logs")
    async def logs() -> dict[str, object]:
        return {"logs": live.recent_logs()}

    return router
