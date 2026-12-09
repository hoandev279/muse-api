"""Tab Máy worker: duyệt máy cài MuseWorker.exe, xem tải và chỉnh số job mỗi máy."""

from __future__ import annotations

from collections.abc import Callable
from datetime import datetime
from typing import Any
from zoneinfo import ZoneInfo

from nicegui import background_tasks, ui

from muse.client_factory import FAILURE_CAPTURE_DIRNAME
from muse.cloak_license import current_license_key
from muse.workers.distributed import combined_capacity
from muse.workers.hub import (
    STATUS_OFFLINE,
    STATUS_ONLINE,
    STATUS_PAUSED,
    STATUS_PENDING,
    STATUS_RECONNECTING,
    WorkerHub,
)
from muse.workers.registry import (
    MAX_JOBS_PER_WORKER,
    MAX_TOTAL_LIMIT,
    REGISTRY_FILENAME,
    WorkerRegistry,
)

REFRESH_SECONDS = 2.0

STATUS_COLORS = {
    STATUS_ONLINE: "green",
    STATUS_PAUSED: "orange",
    STATUS_PENDING: "blue",
    STATUS_RECONNECTING: "amber-8",
    STATUS_OFFLINE: "grey-6",
}

COLUMNS = [
    {"name": "name", "label": "Máy", "field": "name", "align": "left", "sortable": True},
    {"name": "status", "label": "Trạng thái", "field": "status", "align": "left"},
    {"name": "jobs", "label": "Đang chạy / tối đa", "field": "running", "align": "left"},
    {"name": "cpu", "label": "CPU", "field": "cpu", "align": "right"},
    {"name": "ram", "label": "RAM trống", "field": "ram", "align": "right"},
    {"name": "commit", "label": "Bộ nhớ ảo còn", "field": "commit", "align": "right"},
    {"name": "address", "label": "IP", "field": "address", "align": "left"},
    {"name": "license", "label": "License", "field": "license", "align": "left"},
    {"name": "version", "label": "Phiên bản", "field": "version", "align": "left"},
    {"name": "last_seen", "label": "Lần cuối thấy", "field": "last_seen", "align": "left"},
    {"name": "actions", "label": "", "field": "id", "align": "right"},
]

STATUS_SLOT = """
<q-td :props="props">
  <q-badge :color="props.row.status_color" :label="props.row.status" />
</q-td>
"""

JOBS_SLOT = f"""
<q-td :props="props">
  <div class="row items-center no-wrap">
    <span>{{{{ props.row.running }}}} /</span>
    <q-input dense borderless type="number" debounce="800" style="width:4.5em" class="q-ml-xs"
             :model-value="props.row.max_jobs" :min="1" :max="{MAX_JOBS_PER_WORKER}"
             @update:model-value="value => $parent.$parent.$emit('set_max_jobs', {{id: props.row.id, value: value}})" />
  </div>
</q-td>
"""

ACTIONS_SLOT = """
<q-td :props="props">
  <q-btn v-if="!props.row.approved" dense unelevated color="primary" label="Duyệt" icon="check"
         @click="() => $parent.$parent.$emit('approve', props.row.id)" />
  <q-btn v-if="props.row.approved && props.row.enabled" flat dense icon="pause" color="orange"
         @click="() => $parent.$parent.$emit('pause', props.row.id)">
    <q-tooltip>Tạm dừng: không giao job mới cho máy này</q-tooltip>
  </q-btn>
  <q-btn v-if="props.row.approved && !props.row.enabled" flat dense icon="play_arrow" color="green"
         @click="() => $parent.$parent.$emit('resume', props.row.id)">
    <q-tooltip>Tiếp tục giao job</q-tooltip>
  </q-btn>
  <q-btn flat dense icon="delete" color="grey-7"
         @click="() => $parent.$parent.$emit('remove', props.row.id)">
    <q-tooltip>Xoá máy khỏi danh sách (muốn dùng lại phải duyệt lại)</q-tooltip>
  </q-btn>
</q-td>
"""


def worker_settings(config: Any) -> dict[str, Any]:
    """Cấu hình trình duyệt gửi xuống máy worker: giống hệt máy chủ."""
    return {
        "mode": config.client.mode,
        "headless": config.client.headless,
        "humanize": config.client.humanize,
        "geoip": config.client.geoip,
        "verify_tls": config.network.verify_tls,
        "timeout": config.network.timeout,
        "base_url": config.base_url,
        "user_agent": config.network.user_agent,
        "video_template": config.muse.video_template,
        "image_template": config.muse.image_template,
        "max_nudges": config.muse.max_nudges,
        "reference_hint": config.muse.reference_hint,
        "transport": config.muse.transport,
        # Key CloakBrowser Pro của máy chủ: chỉ gửi trong welcome, tức máy đã được duyệt.
        "cloak_license": current_license_key(),
    }


def create_worker_hub(context: Any, *, log: Callable[[str], None] | None = None) -> WorkerHub:
    return WorkerHub(
        WorkerRegistry(context.root / REGISTRY_FILENAME),
        settings=lambda: worker_settings(context.config),
        capture_dir=lambda: context.config.output_dir / FAILURE_CAPTURE_DIRNAME,
        log=log,
    )


def _local_time(value: str | None, timezone: str) -> str:
    if not value:
        return "—"
    try:
        return datetime.fromisoformat(value).astimezone(ZoneInfo(timezone)).strftime("%d/%m %H:%M:%S")
    except ValueError:
        return "—"


def _gb(value: Any) -> str:
    return f"{value:g} GB" if isinstance(value, (int, float)) else "—"


def _license_label(pro: Any) -> str:
    # MuseWorker bản cũ không báo: "—" tới khi chép exe mới.
    if pro is True:
        return "Pro"
    if pro is False:
        return "Free"
    return "—"


def worker_rows(hub: WorkerHub, timezone: str) -> list[dict[str, Any]]:
    rows: list[dict[str, Any]] = []
    for machine_id, record in hub.registry.records.items():
        remote = hub.remotes.get(machine_id)
        stats = remote.stats if remote is not None else {}
        status = hub.status(machine_id)
        live = status not in {STATUS_OFFLINE}
        ram_total = stats.get("ram_total_gb")
        rows.append(
            {
                "id": machine_id,
                "name": record.name,
                "status": status,
                "status_color": STATUS_COLORS.get(status, "grey-6"),
                "running": hub.running(machine_id),
                "max_jobs": record.max_jobs,
                "approved": record.approved,
                "enabled": record.enabled,
                "cpu": f"{stats['cpu']}%" if live and isinstance(stats.get("cpu"), int) else "—",
                "ram": (
                    f"{_gb(stats.get('ram_free_gb'))} / {_gb(ram_total)}"
                    if live and ram_total
                    else "—"
                ),
                "commit": _gb(stats.get("commit_free_gb")) if live else "—",
                "address": record.address or "—",
                "license": _license_label(stats.get("pro")) if live else "—",
                "version": record.version or "—",
                "last_seen": _local_time(record.last_seen, timezone),
            }
        )
    order = {STATUS_PENDING: 0, STATUS_ONLINE: 1, STATUS_RECONNECTING: 2, STATUS_PAUSED: 3}
    rows.sort(key=lambda row: (order.get(row["status"], 9), row["name"].lower()))
    return rows


def capacity_summary(hub: WorkerHub, configured_local: int) -> str:
    accepting = hub.accepting()
    remote = sum(remote.max_jobs for remote in accepting)
    local_slots = hub.local_slots(configured_local)
    total = combined_capacity(local_slots, remote, hub.max_total)
    capped = " (đã chạm giới hạn chung)" if local_slots + remote > total else ""
    master = f"máy chủ {local_slots}" if hub.master_runs_jobs else "máy chủ không tạo"
    old = sum(1 for remote in accepting if not remote.supports_download)
    note = f" ({old} máy bản cũ không giao được file — không nhận job)" if old else ""
    return (
        f"Tổng {total} job chạy cùng lúc{capped}: {master} + "
        f"{len(accepting)} máy worker {remote}{note}"
    )


def build_workers_tab(context: Any) -> None:
    hub: WorkerHub | None = context.worker_hub
    if hub is None:
        ui.label("Chưa bật chạy nhiều máy.").classes("text-sm text-slate-500")
        return

    summary = ui.label("").classes("text-base font-medium")
    with ui.row().classes("items-center gap-3"):
        max_total = ui.number(
            "Giới hạn chung (mọi máy)", value=hub.max_total, min=1, max=MAX_TOTAL_LIMIT, precision=0
        ).props("outlined dense").classes("w-56")
        master_jobs = ui.switch("Máy chủ cũng tạo video", value=hub.master_runs_jobs)
        ui.label(
            "Bật: máy chủ chạy tối đa \"số job song song\" ở tab Cấu hình. Tắt: máy chủ chỉ "
            "điều phối và tải video, mọi job chạy trên máy worker (bỏ qua account không có "
            "proxy). Job Muse Pro chỉ sang máy worker bản 0.2.0 trở lên."
        ).classes("text-xs text-slate-500")

    with ui.expansion("Cách thêm máy worker", icon="help_outline").classes("w-full"):
        public_url = context.config.api.public_url or "https://muse-api..."
        ui.markdown(
            f"""
1. Chép **MuseWorker.exe** vào một thư mục trống trên máy Xeon rồi bấm đúp.
   Lần đầu nó tự cài chạy nền khi đăng nhập Windows và tải trình duyệt (cần mạng).
2. Máy mới hiện ở bảng dưới với trạng thái **{STATUS_PENDING}** — bấm **Duyệt**.
3. Chỉnh số job tối đa của từng máy ngay trong bảng (mặc định 30).

Máy worker kết nối tới `{public_url}` (sửa trong `worker.toml` cạnh file exe).
Cookie và proxy chỉ nằm trong RAM của máy worker, không ghi ra đĩa —
chỉ duyệt máy bạn tin.
"""
        ).classes("text-sm")

    table = ui.table(columns=COLUMNS, rows=[], row_key="id").classes("w-full mt-2")
    table.props("flat bordered dense")
    table.add_slot("body-cell-status", STATUS_SLOT)
    table.add_slot("body-cell-jobs", JOBS_SLOT)
    table.add_slot("body-cell-actions", ACTIONS_SLOT)
    empty = ui.label("Chưa có máy worker nào kết nối.").classes("text-sm text-slate-500")

    seen = {"revision": -1, "local": -1}

    def refresh(force: bool = False) -> None:
        local_slots = context.config.runner.concurrency
        if not force and seen["revision"] == hub.revision and seen["local"] == local_slots:
            return
        seen["revision"], seen["local"] = hub.revision, local_slots
        rows = worker_rows(hub, context.config.quota.timezone)
        table.update_rows(rows)
        empty.set_visibility(not rows)
        summary.set_text(capacity_summary(hub, local_slots))

    def machine_id(event: Any) -> str:
        return str(event.args.get("id") if isinstance(event.args, dict) else event.args)

    def on_approve(event: Any) -> None:
        if hub.approve(machine_id(event)):
            ui.notify("Đã duyệt — máy bắt đầu nhận job ở batch đang chạy hoặc batch sau", type="positive")
        refresh(force=True)

    def on_pause(event: Any) -> None:
        hub.set_enabled(machine_id(event), False)
        ui.notify("Đã tạm dừng: job đang chạy trên máy này vẫn chạy nốt", type="info")
        refresh(force=True)

    def on_resume(event: Any) -> None:
        hub.set_enabled(machine_id(event), True)
        refresh(force=True)

    def on_remove(event: Any) -> None:
        background_tasks.create(hub.remove(machine_id(event)), name="remove worker")
        ui.notify("Đã xoá máy khỏi danh sách", type="info")

    def on_set_max_jobs(event: Any) -> None:
        args = event.args if isinstance(event.args, dict) else {}
        try:
            value = int(float(args.get("value")))
        except (TypeError, ValueError):
            return
        hub.set_max_jobs(str(args.get("id")), value)
        refresh(force=True)

    def on_max_total(_: Any) -> None:
        if max_total.value:
            hub.set_max_total(int(max_total.value))
            refresh(force=True)

    def on_master_jobs(event: Any) -> None:
        hub.set_master_runs_jobs(bool(event.value))
        refresh(force=True)

    table.on("approve", on_approve)
    table.on("pause", on_pause)
    table.on("resume", on_resume)
    table.on("remove", on_remove)
    table.on("set_max_jobs", on_set_max_jobs)
    max_total.on("blur", on_max_total)
    max_total.on("keydown.enter", on_max_total)
    master_jobs.on_value_change(on_master_jobs)
    refresh(force=True)
    ui.timer(REFRESH_SECONDS, refresh)
