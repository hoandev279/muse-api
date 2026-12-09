"""Tab tạo media — nhập prompt, chạy batch, xem tiến độ."""

from __future__ import annotations

import json
import time
from datetime import UTC, date, datetime
from zoneinfo import ZoneInfo
from pathlib import Path

from nicegui import run, ui

from muse.asset_library import AssetLibraryError, AssetMentionError, ProjectAsset
from muse.jobs import (
    DEFAULT_MODEL,
    MUSE_IMAGE_MODEL,
    MUSE_VIDEO_MODEL,
    JobLoadError,
    MediaKind,
    Separator,
    VIDEO_MODEL_DURATIONS,
    build_jobs,
    parse_csv_prompts,
    split_prompts,
)
from muse.reference_store import (
    DEFAULT_MAX_REFERENCE_BYTES,
    ReferenceAsset,
)
from muse.ui.asset_mentions import find_mention_fragment, insert_asset_mention
from muse.ui.batch import BatchStartError, launch_batch
from muse.ui.context import AppContext
from muse.ui.job_history_store import JobHistoryError
from muse.ui.result_files import delete_result_files
from muse.ui.reference_uploads import import_reference_files
from muse.ui.result_period import (
    PERIOD_ALL,
    PERIOD_CUSTOM,
    PERIOD_OPTIONS,
    PeriodFilter,
    breakdown,
    by_machine,
    count_statuses,
    filter_rows,
    period_filter,
    success_rates,
)
from muse.ui.state import MEDIA_ROUTE, STATUS_LABELS
from muse.ui.uploads import UploadValidationError, read_upload
from muse.video_merge import VideoMergeError, merge_videos
from muse.workers.distributed import combined_capacity

KIND_OPTIONS = {
    MediaKind.VIDEO.value: "Video",
    MediaKind.IMAGE.value: "Hình ảnh",
}
# Muse không cho chọn model: agent tự dùng Muse Video / Muse Image.
VIDEO_MODEL_OPTIONS = {MUSE_VIDEO_MODEL: "Muse Video"}
IMAGE_MODEL_OPTIONS = {MUSE_IMAGE_MODEL: "Muse Image (thử nghiệm)"}


def duration_options_for_model(model: str) -> dict[int, str]:
    durations = VIDEO_MODEL_DURATIONS.get(
        model, VIDEO_MODEL_DURATIONS[DEFAULT_MODEL]
    )
    return {duration: f"{duration}s" for duration in sorted(durations)}


DURATION_OPTIONS = duration_options_for_model(DEFAULT_MODEL)
VIDEO_RATIO_OPTIONS = {
    "9:16": "9:16", "16:9": "16:9", "1:1": "1:1",
    "3:4": "3:4", "4:3": "4:3", "21:9": "21:9",
}
IMAGE_RATIO_OPTIONS = {
    "1:1": "1:1", "2:3": "2:3", "3:4": "3:4",
    "4:3": "4:3", "9:16": "9:16", "16:9": "16:9",
}
SEPARATOR_OPTIONS = {
    Separator.SINGLE_NEWLINE: "Xuống dòng đơn",
    Separator.DOUBLE_NEWLINE: "Xuống dòng đôi",
    Separator.DASHES: "Dấu ---",
}
PROMPT_UPLOAD_MAX_BYTES = 5 * 1024 * 1024
PROMPT_UPLOAD_SUFFIXES = frozenset({".txt", ".csv"})
MAX_REFERENCE_FILES = 8

# Bảng chỉ hiện các kết quả mới nhất: gửi lại cả lịch sử (hàng nghìn job) mỗi lần
# cập nhật làm giao diện giật. Lịch sử đầy đủ vẫn nằm trong database.
TABLE_ROW_LIMITS = {
    200: "200 kết quả mới nhất",
    500: "500 kết quả mới nhất",
    1000: "1000 kết quả mới nhất",
    0: "Tất cả kết quả",
}
DEFAULT_TABLE_ROW_LIMIT = 200
# Gom thay đổi trạng thái job: đẩy bảng xuống trình duyệt tối đa 1 lần/giây.
TABLE_PUSH_INTERVAL = 1.0

BREAKDOWN_COLUMNS = [
    {"name": "bucket", "label": "Ngày", "field": "bucket", "align": "left"},
    {"name": "total", "label": "Tổng", "field": "total", "align": "right"},
    {"name": "done", "label": "Hoàn thành", "field": "done", "align": "right"},
    {"name": "failed", "label": "Lỗi", "field": "failed", "align": "right"},
    {"name": "skipped", "label": "Bỏ qua", "field": "skipped", "align": "right"},
    {"name": "rate", "label": "Tỉ lệ hoàn thành", "field": "rate", "align": "right"},
]


def _picked_day(value: object) -> date | None:
    """Ngày q-date trả về ("2026/10/13" hoặc "2026-10-13")."""
    if not isinstance(value, str) or not value:
        return None
    try:
        return date.fromisoformat(value.replace("/", "-"))
    except ValueError:
        return None

TABLE_COLUMNS = [
    {"name": "index", "label": "STT", "field": "index", "align": "left", "style": "width:56px"},
    {"name": "thumb", "label": "Kết quả", "field": "thumb", "align": "left", "style": "width:80px"},
    {"name": "kind_label", "label": "Loại", "field": "kind_label", "align": "left"},
    {"name": "account", "label": "Account", "field": "account", "align": "left"},
    {"name": "machine", "label": "Máy", "field": "machine", "align": "left"},
    {"name": "status", "label": "Trạng thái", "field": "status", "align": "left"},
    {
        "name": "muse_id", "label": "Muse ID", "field": "muse_id",
        "align": "left", "style": "min-width:150px;white-space:nowrap",
    },
    {
        "name": "started_at", "label": "Bắt đầu", "field": "started_at",
        "align": "left", "style": "min-width:160px;white-space:nowrap",
    },
    {
        "name": "finished_at", "label": "Kết thúc", "field": "finished_at",
        "align": "left", "style": "min-width:160px;white-space:nowrap",
    },
    {"name": "model", "label": "Model", "field": "model", "align": "left"},
    {
        "name": "reference_images",
        "label": "Ảnh tham chiếu",
        "field": "reference_images",
        "align": "left",
        "style": "min-width:220px;max-width:300px",
    },
    {"name": "prompt", "label": "Prompt", "field": "prompt", "align": "left"},
    {"name": "actions", "label": "", "field": "actions", "align": "right"},
]

THUMB_SLOT = """
<q-td :props="props">
  <img v-if="props.value" :src="props.value"
       @click="() => $parent.$parent.$emit('preview', props.row)"
       style="height:44px;width:44px;object-fit:cover;border-radius:6px;cursor:pointer">
  <div v-else style="height:44px;width:44px;border-radius:6px;background:#e2e8f0"></div>
</q-td>
"""

ACTIONS_SLOT = """
<q-td :props="props">
  <q-btn flat round dense icon="content_copy"
         @click="() => $parent.$parent.$emit('copy_prompt', props.row.index)">
    <q-tooltip>Copy prompt</q-tooltip>
  </q-btn>
  <q-btn v-if="props.row.video || (props.row.images && props.row.images.length)"
         flat round dense :icon="props.row.kind === 'image' ? 'image' : 'play_circle'"
         @click="() => $parent.$parent.$emit('preview', props.row)">
    <q-tooltip>Xem kết quả</q-tooltip>
  </q-btn>
</q-td>
"""

# Copy trong trình duyệt; mở UI qua http (không phải https/localhost) thì
# navigator.clipboard không có, dùng textarea + execCommand("copy").
COPY_TEXT_JS = """
async (text) => {
  try {
    await navigator.clipboard.writeText(text);
    return true;
  } catch (_) {}
  const area = document.createElement("textarea");
  area.value = text;
  area.setAttribute("readonly", "");
  area.style.position = "fixed";
  area.style.opacity = "0";
  document.body.appendChild(area);
  area.select();
  let copied = false;
  try { copied = document.execCommand("copy"); } catch (_) {}
  area.remove();
  return copied;
}
"""
# Nhiều prompt cách nhau bằng "---": dán lại ô prompt với kiểu tách "Dấu ---".
PROMPT_COPY_SEPARATOR = "\n\n---\n\n"

STATUS_SLOT = """
<q-td :props="props">
  <q-badge :color="props.row.status_color" :label="props.value" />
  <div v-if="props.row.error" class="text-negative text-caption">{{ props.row.error }}</div>
</q-td>
"""

MUSE_ID_SLOT = """
<q-td :props="props">
  <span>{{ props.value }}</span>
  <q-tooltip v-if="props.row.muse_id_full">{{ props.row.muse_id_full }}</q-tooltip>
</q-td>
"""

REFERENCE_IMAGES_SLOT = """
<q-td :props="props">
  <div v-if="props.value && props.value.length"
       style="display:flex;gap:6px;max-width:280px;overflow-x:auto;padding:2px 0">
    <div v-for="(asset, index) in props.value" :key="asset.url + asset.label + index"
         style="display:flex;align-items:center;gap:5px;flex:0 0 auto;border:1px solid #bbf7d0;background:#f0fdf4;border-radius:7px;padding:3px 6px 3px 3px">
      <img v-if="asset.url" :src="asset.url"
           style="height:34px;width:34px;object-fit:cover;border-radius:5px">
      <q-icon v-else name="image" color="grey-6" size="24px" />
      <span style="font-size:11px;color:#166534;max-width:86px;overflow:hidden;text-overflow:ellipsis;white-space:nowrap">{{ asset.label }}</span>
      <q-tooltip>{{ asset.label }}</q-tooltip>
    </div>
  </div>
  <span v-else style="color:#94a3b8">—</span>
</q-td>
"""


def reference_label(asset: ReferenceAsset | ProjectAsset) -> str:
    """Ảnh lấy từ Assets hiện theo @alias như khi @mention; ảnh tải lên theo tên file."""
    return asset.mention if isinstance(asset, ProjectAsset) else asset.name


def build_generate_tab(
    context: AppContext, *, pro: bool = False, log_views: list | None = None
) -> None:
    """Dựng tab Tạo. pro=True: tab thử luồng chế độ Pro của chat Muse.

    log_views: các ô nhật ký cùng trang; log của runner chỉ lấy ra được một lần
    nên tab nào lấy được thì đẩy vào hết các ô.
    """
    runtime = context.generation
    state = runtime.state
    history_store = runtime.history_store
    startup_logs = runtime.startup_logs
    # Ảnh tham chiếu dùng chung cho mọi prompt: ảnh tải lên hoặc ảnh chọn từ Assets.
    reference_assets: list[ReferenceAsset | ProjectAsset] = []
    reference_remove_buttons: list = []
    asset_projects = context.asset_library.list_projects()
    if context.active_asset_project_id not in {project.id for project in asset_projects}:
        context.active_asset_project_id = asset_projects[0].id if asset_projects else None

    def current_reference_lookup() -> dict[str, tuple[str, str]]:
        lookup = {
            str(asset.path): (reference_label(asset), asset.url) for asset in reference_assets
        }
        try:
            for project in context.asset_library.list_projects():
                for asset in context.asset_library.list_assets(project.id):
                    lookup[str(asset.path)] = (asset.mention, asset.url)
        except AssetLibraryError:
            pass
        return lookup

    def hydrate_legacy_reference_rows() -> None:
        lookup = current_reference_lookup()
        for row in state.rows:
            result = state.results.get(int(row["index"]))
            if result is None or result.job.reference_previews:
                continue
            row["reference_images"] = [
                {
                    "label": lookup.get(path, (Path(path).name, ""))[0],
                    "url": lookup.get(path, ("", ""))[1],
                }
                for path in result.job.references
            ]

    hydrate_legacy_reference_rows()

    with ui.row().classes("w-full no-wrap gap-4"):
        with ui.column().classes("w-1/3 gap-3"):
            with ui.card().classes("w-full"):
                ui.label("Prompt").classes("text-sm font-medium")
                prompt_input = ui.textarea(placeholder="Mỗi dòng một prompt...").classes(
                    "w-full"
                ).props("outlined dense rows=8")
                with ui.row().classes("w-full gap-2 no-wrap"):
                    separator_select = ui.select(
                        SEPARATOR_OPTIONS,
                        value=Separator.SINGLE_NEWLINE,
                        label="Ngăn cách",
                    ).classes("flex-1").props("outlined dense")
                    project_options = {"": "Không dùng project"} | {
                        project.id: project.name for project in asset_projects
                    }
                    asset_project_select = ui.select(
                        project_options,
                        value=context.active_asset_project_id or "",
                        label="Project asset",
                    ).classes("flex-1").props("outlined dense")
                alias_picker = ui.column().classes(
                    "w-full gap-2 border border-green-200 rounded-lg p-2 bg-green-50"
                )
                alias_picker.set_visibility(False)
                prompt_count = ui.label("0 prompt").classes("text-xs text-slate-500")
                ui.label("Prompt theo từng dòng").classes("text-xs font-medium text-slate-600")
                prompt_preview = ui.column().classes(
                    "w-full gap-2 max-h-72 overflow-y-auto"
                )
                mention_cursor = 0

                def resolve_prompt_assets(prompt: str) -> tuple[ProjectAsset, ...]:
                    project_id = str(asset_project_select.value or "") or None
                    return context.asset_library.resolve_mentions(project_id, prompt)

                async def insert_selected_alias(asset: ProjectAsset) -> None:
                    nonlocal mention_cursor
                    updated, mention_cursor = insert_asset_mention(
                        str(prompt_input.value or ""),
                        asset.alias,
                        mention_cursor,
                    )
                    prompt_input.value = updated
                    refresh_prompt_preview()
                    refresh_alias_picker()
                    prompt_input.run_method("focus")
                    await ui.run_javascript(
                        "const input = document.querySelector('#c"
                        f"{prompt_input.id} textarea'); "
                        f"if (input) input.setSelectionRange({mention_cursor}, {mention_cursor});"
                    )

                def refresh_alias_picker() -> None:
                    text = str(prompt_input.value or "")
                    fragment = find_mention_fragment(text, mention_cursor)
                    project_id = str(asset_project_select.value or "")
                    if fragment is None or not project_id:
                        alias_picker.set_visibility(False)
                        return

                    alias_picker.clear()
                    try:
                        assets = context.asset_library.list_assets(project_id)
                        query = fragment.query.casefold()
                        matches = tuple(
                            asset
                            for asset in assets
                            if asset.alias.casefold().startswith(query)
                        )
                        error = ""
                    except AssetLibraryError as exc:
                        matches = ()
                        error = str(exc)

                    with alias_picker:
                        ui.label(
                            "Chọn ảnh cho @mention"
                            + (f' “{fragment.query}”' if fragment.query else "")
                        ).classes("text-xs font-semibold text-green-800")
                        if error:
                            ui.label(error).classes("text-xs text-negative")
                        elif not matches:
                            ui.label("Không tìm thấy alias phù hợp").classes(
                                "text-xs text-slate-500"
                            )
                        else:
                            with ui.row().classes(
                                "w-full gap-2 flex-nowrap overflow-x-auto pb-1"
                            ):
                                for asset in matches:
                                    with ui.row().classes(
                                        "items-center gap-2 border border-green-300 "
                                        "rounded-lg bg-white p-1 pr-2 cursor-pointer "
                                        "hover:ring-2 hover:ring-green-400 shrink-0"
                                    ) as option:
                                        ui.image(asset.url).classes(
                                            "w-12 h-12 rounded"
                                        ).props("fit=cover")
                                        with ui.column().classes("gap-0 max-w-32"):
                                            ui.label(asset.mention).classes(
                                                "text-xs font-semibold text-green-800"
                                            )
                                            ui.label(asset.name).classes(
                                                "text-[10px] text-slate-500 truncate w-28"
                                            ).tooltip(asset.name)

                                    async def choose_alias(_, selected=asset) -> None:
                                        await insert_selected_alias(selected)

                                    option.on("click", choose_alias)
                    alias_picker.set_visibility(True)

                def refresh_prompt_preview() -> None:
                    prompts = split_prompts(prompt_input.value or "", separator_select.value)
                    prompt_count.text = f"{len(prompts)} prompt"
                    prompt_preview.clear()
                    with prompt_preview:
                        if not prompts:
                            ui.label(
                                "Mỗi prompt sẽ hiện thành một dòng cùng ảnh @mention."
                            ).classes("text-xs text-slate-400 py-2")
                            return
                        for index, prompt in enumerate(prompts, start=1):
                            try:
                                mentioned = resolve_prompt_assets(prompt)
                                error = ""
                            except AssetMentionError as exc:
                                mentioned = ()
                                error = str(exc)
                            with ui.column().classes(
                                "w-full gap-2 border border-slate-200 rounded-lg p-2 bg-slate-50"
                            ):
                                with ui.row().classes("w-full items-center gap-2"):
                                    ui.badge(f"Dòng {index}").props("color=blue-grey-6")
                                    if mentioned:
                                        ui.label(f"{len(mentioned)} asset").classes(
                                            "text-xs text-green-700"
                                        )
                                if mentioned:
                                    with ui.row().classes("w-full gap-2 flex-wrap"):
                                        for asset in mentioned:
                                            with ui.row().classes(
                                                "items-center gap-2 border border-green-200 "
                                                "rounded-lg bg-green-50 pr-2 overflow-hidden"
                                            ):
                                                ui.image(asset.url).classes("w-10 h-10").props(
                                                    "fit=cover"
                                                )
                                                ui.label(asset.mention).classes(
                                                    "text-xs font-semibold text-green-800"
                                                )
                                ui.label(prompt).classes(
                                    "text-sm whitespace-pre-wrap break-words w-full"
                                )
                                if error:
                                    ui.label(error).classes("text-xs text-negative")

                def refresh_prompt_input() -> None:
                    nonlocal mention_cursor
                    mention_cursor = len(str(prompt_input.value or ""))
                    refresh_prompt_preview()
                    refresh_alias_picker()

                def track_prompt_cursor(event) -> None:
                    nonlocal mention_cursor
                    args = event.args if isinstance(event.args, dict) else {}
                    if str(args.get("key") or "") == "Escape":
                        alias_picker.set_visibility(False)
                        return
                    try:
                        mention_cursor = int(args.get("cursor", mention_cursor))
                    except (TypeError, ValueError):
                        mention_cursor = len(str(prompt_input.value or ""))
                    refresh_alias_picker()

                def select_asset_project() -> None:
                    context.active_asset_project_id = (
                        str(asset_project_select.value) if asset_project_select.value else None
                    )
                    refresh_prompt_preview()
                    refresh_alias_picker()

                def refresh_asset_projects() -> None:
                    projects = context.asset_library.list_projects()
                    options = {"": "Không dùng project"} | {
                        project.id: project.name for project in projects
                    }
                    desired = context.active_asset_project_id or ""
                    if desired not in options:
                        desired = projects[0].id if projects else ""
                        context.active_asset_project_id = desired or None
                    asset_project_select.set_options(options, value=desired)
                    refresh_prompt_preview()
                    refresh_alias_picker()
                    hydrate_legacy_reference_rows()
                    state.touch()

                prompt_input.on_value_change(lambda _: refresh_prompt_input())
                prompt_input.on(
                    "keyup",
                    track_prompt_cursor,
                    js_handler=(
                        "(event) => emit({cursor: event.target.selectionStart, "
                        "key: event.key})"
                    ),
                )
                prompt_input.on(
                    "click",
                    track_prompt_cursor,
                    js_handler=(
                        "(event) => emit({cursor: event.target.selectionStart, key: ''})"
                    ),
                )
                separator_select.on_value_change(lambda _: refresh_prompt_preview())
                asset_project_select.on_value_change(lambda _: select_asset_project())
                unsubscribe_assets = context.on_change(refresh_asset_projects)
                ui.context.client.on_delete(unsubscribe_assets)

                async def receive_upload(event) -> None:
                    try:
                        uploaded = await read_upload(
                            event,
                            allowed_suffixes=PROMPT_UPLOAD_SUFFIXES,
                            max_bytes=PROMPT_UPLOAD_MAX_BYTES,
                        )
                        text = uploaded.content.decode("utf-8-sig")
                    except (UploadValidationError, UnicodeDecodeError, OSError) as exc:
                        ui.notify(f"Không đọc được file: {exc}", type="negative")
                        return
                    if uploaded.name.lower().endswith(".csv"):
                        try:
                            text = "\n".join(parse_csv_prompts(text, label=uploaded.name))
                        except JobLoadError as exc:
                            ui.notify(str(exc), type="negative")
                            return
                        separator_select.value = Separator.SINGLE_NEWLINE
                    prompt_input.value = text
                    refresh_prompt_input()
                    ui.notify(f"Đã nạp {uploaded.name}")

                ui.upload(
                    on_upload=receive_upload, auto_upload=True, max_files=1,
                    label="Nạp file .txt / .csv",
                ).props('accept=".txt,.csv" flat bordered').classes("w-full")
                refresh_prompt_preview()

            with ui.card().classes("w-full"):
                ui.label("Ảnh tham chiếu").classes("text-sm font-medium")
                ui.label(
                    "Tối đa 8 ảnh JPG, PNG hoặc WebP: tải lên hoặc chọn từ Assets. "
                    "Không dùng ảnh người thật nếu chưa có quyền."
                ).classes("text-xs text-slate-500")
                reference_container = ui.row().classes("w-full gap-2 flex-wrap")

                def remove_reference(token: str) -> None:
                    if state.is_running:
                        ui.notify("Không thể đổi ảnh khi batch đang chạy", type="warning")
                        return
                    asset = next((item for item in reference_assets if item.token == token), None)
                    if asset is None:
                        return
                    referenced = any(
                        str(asset.path) in result.job.references
                        for result in state.results.values()
                    )
                    reference_assets.remove(asset)
                    # Ảnh của Assets chỉ gỡ khỏi danh sách, file vẫn thuộc thư viện.
                    if isinstance(asset, ReferenceAsset) and not referenced:
                        context.reference_store.remove(token)
                    refresh_reference_assets()

                def refresh_reference_assets() -> None:
                    reference_container.clear()
                    reference_remove_buttons.clear()
                    with reference_container:
                        if not reference_assets:
                            ui.label("Chưa chọn ảnh").classes("text-xs text-slate-400")
                            return
                        for asset in reference_assets:
                            with ui.card().classes("w-28 p-1 gap-1"):
                                ui.image(asset.url).classes("w-24 h-24 rounded").props("fit=cover")
                                label = reference_label(asset)
                                ui.label(label).classes(
                                    "text-[10px] w-24 truncate "
                                    + (
                                        "font-semibold text-green-800"
                                        if isinstance(asset, ProjectAsset)
                                        else "text-slate-600"
                                    )
                                ).tooltip(asset.name)
                                button = ui.button(
                                    "Bỏ",
                                    icon="close",
                                    on_click=lambda token=asset.token: remove_reference(token),
                                ).props("flat dense size=sm")
                                if state.is_running:
                                    button.disable()
                                reference_remove_buttons.append(button)

                async def receive_reference_upload(event) -> None:
                    result = await import_reference_files(
                        event.files,
                        store=context.reference_store,
                        existing_count=len(reference_assets),
                        max_files=MAX_REFERENCE_FILES,
                    )
                    reference_assets.extend(result.assets)
                    reference_upload.reset()
                    refresh_reference_assets()
                    for error in result.errors:
                        ui.notify(f"Không nhận ảnh: {error}", type="negative")
                    if result.limit_reached:
                        ui.notify(
                            f"Chỉ nhận tối đa {MAX_REFERENCE_FILES} ảnh tham chiếu",
                            type="warning",
                        )
                    if result.assets:
                        ui.notify(
                            f"Đã thêm {len(result.assets)} ảnh tham chiếu", type="positive"
                        )

                with ui.dialog() as asset_dialog, ui.card().classes(
                    "w-[760px] max-w-[96vw]"
                ):
                    with ui.row().classes("w-full items-center"):
                        ui.label("Chọn ảnh từ Assets").classes(
                            "text-base font-semibold flex-1"
                        )
                        ui.button(icon="close", on_click=asset_dialog.close).props(
                            "flat round dense"
                        )
                    asset_dialog_project = ui.select({}, label="Project").classes(
                        "w-full"
                    ).props("outlined dense")
                    asset_dialog_grid = ui.row().classes(
                        "w-full gap-2 flex-wrap max-h-[60vh] overflow-y-auto"
                    )
                    with ui.row().classes("w-full justify-end gap-2"):
                        ui.button("Hủy", on_click=asset_dialog.close).props("flat")
                        asset_dialog_add = ui.button(
                            "Thêm 0 ảnh", icon="add_photo_alternate"
                        ).props("color=primary")
                # Ảnh đang chọn trong hộp thoại (theo token), giữ khi đổi project.
                picked_assets: dict[str, ProjectAsset] = {}

                def toggle_picked_asset(asset: ProjectAsset) -> None:
                    if picked_assets.pop(asset.token, None) is None:
                        picked_assets[asset.token] = asset
                    render_asset_grid()

                def render_asset_grid() -> None:
                    asset_dialog_grid.clear()
                    project_id = str(asset_dialog_project.value or "")
                    added_paths = {str(asset.path) for asset in reference_assets}
                    try:
                        assets = (
                            context.asset_library.list_assets(project_id) if project_id else ()
                        )
                        error = ""
                    except AssetLibraryError as exc:
                        assets, error = (), str(exc)
                    with asset_dialog_grid:
                        if error:
                            ui.label(error).classes("text-xs text-negative")
                        elif not assets:
                            ui.label("Project này chưa có ảnh").classes(
                                "text-xs text-slate-400"
                            )
                        for asset in assets:
                            added = str(asset.path) in added_paths
                            picked = asset.token in picked_assets
                            with ui.card().classes(
                                "w-28 p-1 gap-1 "
                                + ("opacity-50" if added else "cursor-pointer")
                                + (" ring-2 ring-primary" if picked else "")
                            ).mark(f"asset-{asset.alias}") as tile:
                                ui.image(asset.url).classes("w-24 h-24 rounded").props(
                                    "fit=cover"
                                )
                                ui.label(asset.mention).classes(
                                    "text-[11px] w-24 truncate font-semibold text-green-800"
                                ).tooltip(asset.name)
                                if added:
                                    ui.label("Đã thêm").classes("text-[10px] text-slate-500")
                            if not added:
                                tile.on(
                                    "click",
                                    lambda _, selected=asset: toggle_picked_asset(selected),
                                )
                    asset_dialog_add.text = f"Thêm {len(picked_assets)} ảnh"
                    asset_dialog_add.set_enabled(bool(picked_assets))

                def open_asset_dialog() -> None:
                    try:
                        projects = context.asset_library.list_projects()
                    except AssetLibraryError as exc:
                        ui.notify(f"Không đọc được Assets: {exc}", type="negative")
                        return
                    options = {
                        project.id: f"{project.name} ({project.asset_count} ảnh)"
                        for project in projects
                    }
                    if not options:
                        ui.notify("Chưa có project nào trong tab Assets", type="warning")
                        return
                    value = (
                        context.active_asset_project_id
                        if context.active_asset_project_id in options
                        else next(iter(options))
                    )
                    picked_assets.clear()
                    asset_dialog_project.set_options(options, value=value)
                    render_asset_grid()
                    asset_dialog.open()

                def add_picked_assets() -> None:
                    if state.is_running:
                        ui.notify("Không thể đổi ảnh khi batch đang chạy", type="warning")
                        return
                    added_paths = {str(asset.path) for asset in reference_assets}
                    chosen = [
                        asset
                        for asset in picked_assets.values()
                        if str(asset.path) not in added_paths
                    ]
                    room = max(MAX_REFERENCE_FILES - len(reference_assets), 0)
                    reference_assets.extend(chosen[:room])
                    asset_dialog.close()
                    refresh_reference_assets()
                    if len(chosen) > room:
                        ui.notify(
                            f"Chỉ nhận tối đa {MAX_REFERENCE_FILES} ảnh tham chiếu",
                            type="warning",
                        )
                    if chosen[:room]:
                        ui.notify(
                            f"Đã thêm {len(chosen[:room])} ảnh từ Assets", type="positive"
                        )

                asset_dialog_project.on_value_change(lambda _: render_asset_grid())
                asset_dialog_add.on_click(add_picked_assets)
                asset_pick_button = ui.button(
                    "Chọn từ Assets", icon="photo_library", on_click=open_asset_dialog
                ).props("outline").classes("w-full")

                reference_upload = ui.upload(
                    multiple=True,
                    max_file_size=DEFAULT_MAX_REFERENCE_BYTES,
                    max_total_size=DEFAULT_MAX_REFERENCE_BYTES * MAX_REFERENCE_FILES,
                    max_files=MAX_REFERENCE_FILES,
                    on_multi_upload=receive_reference_upload,
                    on_rejected=lambda: ui.notify(
                        "Ảnh bị từ chối: tối đa 8 ảnh, mỗi ảnh không quá 10 MB",
                        type="negative",
                    ),
                    auto_upload=True,
                    label="Chọn ảnh tham chiếu",
                ).props('accept=".jpg,.jpeg,.png,.webp" flat bordered').classes("w-full")
                refresh_reference_assets()

            with ui.card().classes("w-full"):
                ui.label("Thông số tạo").classes("text-sm font-medium")
                kind_select = ui.select(
                    KIND_OPTIONS,
                    value=MediaKind.VIDEO.value,
                    label="Loại nội dung",
                ).classes("w-full").props("outlined dense")
                model_select = ui.select(
                    VIDEO_MODEL_OPTIONS, value=MUSE_VIDEO_MODEL, label="Model",
                ).classes("w-full").props("outlined dense")
                with ui.row().classes("w-full gap-2 no-wrap"):
                    duration_select = ui.select(
                        DURATION_OPTIONS, value=10, label="Thời lượng"
                    ).classes("flex-1").props("outlined dense")
                    ratio_select = ui.select(
                        VIDEO_RATIO_OPTIONS, value="9:16", label="Tỷ lệ"
                    ).classes("flex-1").props("outlined dense")
                parameter_hint = ui.label(
                    "Thời lượng + tỉ lệ được viết thành chữ trong câu nhắn gửi Muse."
                ).classes("text-xs text-slate-500")
                runtime_label = ui.label("").classes("text-xs text-slate-500 mt-1")

                def sync_pro_hint() -> None:
                    return  # Muse không có chế độ Pro

                def sync_video_duration_options() -> None:
                    if kind_select.value != MediaKind.VIDEO.value:
                        return
                    model = str(model_select.value)
                    options = duration_options_for_model(model)
                    current = duration_select.value
                    selected = current if current in options else 10
                    duration_select.set_options(options, value=selected)
                    supported = ", ".join(options.values())
                    model_label = VIDEO_MODEL_OPTIONS.get(model, model)
                    parameter_hint.text = (
                        f"{model_label} hỗ trợ trực tiếp: {supported}."
                    )

                def sync_media_kind() -> None:
                    is_image = kind_select.value == MediaKind.IMAGE.value
                    if is_image:
                        model_select.set_options(IMAGE_MODEL_OPTIONS, value=MUSE_IMAGE_MODEL)
                        ratio_select.set_options(IMAGE_RATIO_OPTIONS, value="1:1")
                        duration_select.set_visibility(False)
                        parameter_hint.text = (
                            "Ảnh bằng Muse đang thử nghiệm; app tải mọi ảnh Muse gửi trong chat."
                        )
                        sync_pro_hint()
                    else:
                        model_select.set_options(VIDEO_MODEL_OPTIONS, value=MUSE_VIDEO_MODEL)
                        ratio_select.set_options(VIDEO_RATIO_OPTIONS, value="9:16")
                        duration_select.set_visibility(True)
                        sync_video_duration_options()

                kind_select.on_value_change(lambda _: sync_media_kind())
                model_select.on_value_change(lambda _: sync_video_duration_options())
                duration_select.on_value_change(lambda _: sync_pro_hint())
                ratio_select.on_value_change(lambda _: sync_pro_hint())
                sync_pro_hint()

            with ui.row().classes("w-full gap-2 no-wrap"):
                start_button = ui.button("Bắt đầu", icon="play_arrow").classes("flex-1").props(
                    "color=primary"
                )
                stop_button = ui.button("Dừng", icon="stop").classes("flex-1").props(
                    "color=negative outline"
                )
                stop_button.disable()

        with ui.column().classes("flex-1 gap-3 min-w-0"):
            with ui.row().classes("w-full gap-2 flex-wrap"):
                retry_button = ui.button("Thử lại lỗi", icon="refresh").props("outline")
                rerun_button = ui.button("Tạo lại đã chọn", icon="replay").props("outline")
                preview_button = ui.button("Xem kết quả", icon="visibility").props("outline")
                copy_button = ui.button("Copy prompt", icon="content_copy").props("outline")
                merge_button = ui.button("Nối video", icon="movie_edit").props("outline")
                delete_button = ui.button("Xóa kết quả", icon="delete").props(
                    "outline color=negative"
                )

            counters: dict[str, ui.label] = {}
            with ui.row().classes("w-full gap-3 flex-wrap"):
                for label, color in STATUS_LABELS.values():
                    with ui.card().classes("flex-1 min-w-28 items-center py-2"):
                        ui.label(label).classes("text-xs text-slate-500")
                        counters[label] = ui.label("0").classes(
                            f"text-xl font-semibold text-{color}"
                        )

            rate_label = ui.label("").classes("text-xs text-slate-600")

            with ui.row().classes("w-full items-center gap-2 flex-wrap"):
                period_select = ui.select(
                    PERIOD_OPTIONS, value=PERIOD_ALL, label="Thời gian"
                ).props("outlined dense").classes("w-40")
                with ui.input("Từ ngày – đến ngày").props("outlined dense readonly").classes(
                    "w-56"
                ) as range_input:
                    with ui.menu():
                        range_picker = ui.date(value=None).props("range")
                    with range_input.add_slot("append"):
                        ui.icon("event").classes("cursor-pointer")
                range_input.set_visibility(False)
                with ui.column().classes("gap-0"):
                    hour_label = ui.label("Khung giờ 00:00–24:00").classes(
                        "text-xs text-slate-500"
                    )
                    hour_range = ui.range(
                        min=0, max=24, step=1, value={"min": 0, "max": 24}
                    ).props("markers snap dense").classes("w-48")
                row_limit_select = ui.select(
                    TABLE_ROW_LIMITS, value=DEFAULT_TABLE_ROW_LIMIT, label="Hiện"
                ).props("outlined dense").classes("w-56")
                rows_label = ui.label("").classes("text-xs text-slate-500")

            with ui.expansion("Thống kê theo ngày / giờ", icon="insights").classes(
                "w-full"
            ).props("dense"):
                breakdown_table = ui.table(
                    columns=BREAKDOWN_COLUMNS, rows=[], row_key="bucket"
                ).props("flat bordered dense").classes("w-full")
                machine_table = ui.table(
                    columns=[{**BREAKDOWN_COLUMNS[0], "label": "Máy"}, *BREAKDOWN_COLUMNS[1:]],
                    rows=[],
                    row_key="bucket",
                ).props("flat bordered dense").classes("w-full mt-2")
                machine_table.set_visibility(False)

            def current_period() -> PeriodFilter:
                today = datetime.now(ZoneInfo(state.timezone)).date()
                picked = range_picker.value
                if isinstance(picked, dict):
                    custom_from, custom_to = _picked_day(picked.get("from")), _picked_day(picked.get("to"))
                else:
                    custom_from = custom_to = _picked_day(picked)
                hours = hour_range.value or {}
                return period_filter(
                    str(period_select.value),
                    today,
                    custom_from=custom_from,
                    custom_to=custom_to,
                    hour_from=int(hours.get("min", 0)),
                    hour_to=int(hours.get("max", 24)),
                )

            def period_rows() -> list[dict[str, object]]:
                return filter_rows(state.rows, current_period(), state.timezone, datetime.now(UTC))

            def visible_rows() -> list[dict[str, object]]:
                limit = int(row_limit_select.value or 0)
                period = current_period()
                rows = filter_rows(state.rows, period, state.timezone, datetime.now(UTC))
                matched = len(rows)
                if limit and len(rows) > limit:
                    rows = sorted(rows, key=lambda row: int(row["index"]), reverse=True)[:limit]
                rows_label.text = (
                    f"Đang hiện {len(rows)}/{len(state.rows)} kết quả"
                    if period.is_everything
                    else f"Đang hiện {len(rows)}/{matched} kết quả trong khoảng đã chọn "
                    f"(tổng {len(state.rows)})"
                )
                return rows

            table = ui.table(
                columns=TABLE_COLUMNS,
                rows=visible_rows(),
                row_key="index",
                selection="multiple",
            ).classes("w-full")
            table.props("flat bordered dense virtual-scroll").style("height:42vh")
            table.mark("results-table")
            table.add_slot("body-cell-thumb", THUMB_SLOT)
            table.add_slot("body-cell-status", STATUS_SLOT)
            table.add_slot("body-cell-muse_id", MUSE_ID_SLOT)
            table.add_slot("body-cell-reference_images", REFERENCE_IMAGES_SLOT)
            table.add_slot("body-cell-actions", ACTIONS_SLOT)

            ui.label("Nhật ký chạy").classes("text-sm font-medium")
            log_view = ui.log(max_lines=800).classes(
                "w-full h-44 bg-slate-900 text-green-300 text-xs"
            )
            if log_views is None:
                log_views = []
            log_views.append(log_view)

    with ui.dialog() as preview_dialog, ui.card().classes(
        "w-[1200px] max-w-[96vw] max-h-[94vh]"
    ):
        with ui.row().classes("w-full items-center"):
            preview_title = ui.label("Xem kết quả").classes("text-base font-semibold flex-1")
            ui.button(icon="close", on_click=preview_dialog.close).props("flat round dense")
        preview_container = ui.column().classes("w-full")

    def total_threads() -> int:
        local = context.config.runner.concurrency
        hub = context.worker_hub
        if hub is None:
            return local
        return combined_capacity(hub.local_slots(local), hub.remote_capacity(), hub.max_total)

    def refresh_runtime_label() -> None:
        pool = context.pool
        if pool is None:
            runtime_label.text = "Chưa có account — sang tab Tài khoản để nạp"
            return
        remaining = pool.remaining_quota(datetime.now(UTC))
        mode = {
            "real": "CHẠY ẨN",
            "browser": "DEBUG",
            "demo": "DEMO",
        }[context.config.client.mode]
        if pro and context.config.client.mode != "demo":
            # Muse từ chối chế độ Pro khi trình duyệt chạy ẩn.
            mode = "HIỆN CỬA SỔ"
        quota_text = (
            "không trừ quota"
            if context.config.client.mode == "demo"
            else f"ước tính còn {remaining} lượt video; quota ảnh theo phản hồi Muse"
        )
        runtime_label.text = (
            f"{mode} · {len(context.sessions)} account · {quota_text} · "
            f"{total_threads()} luồng"
        )

    def refresh_counters() -> None:
        rows = period_rows()
        counts = count_statuses(rows)
        for label, _ in STATUS_LABELS.values():
            counters[label].text = str(counts[label])
        rate_label.text = success_rates(counts)
        bucket_name, buckets = breakdown(
            rows, current_period(), state.timezone, datetime.now(UTC)
        )
        if breakdown_table.columns[0]["label"] != bucket_name:
            breakdown_table.columns[0]["label"] = bucket_name
            breakdown_table.update()
        breakdown_table.update_rows(buckets)
        machines = by_machine(rows)
        machine_table.set_visibility(bool(machines))
        machine_table.update_rows(machines)

    def on_period_change() -> None:
        range_input.set_visibility(period_select.value == PERIOD_CUSTOM)
        picked = range_picker.value
        if isinstance(picked, dict):
            range_input.value = f"{picked.get('from', '')} → {picked.get('to', '')}"
        else:
            range_input.value = picked or ""
        hours = hour_range.value or {}
        hour_label.text = (
            f"Khung giờ {int(hours.get('min', 0)):02d}:00–{int(hours.get('max', 24)):02d}:00"
        )
        push_rows()

    history_error_shown = False

    def persist_dirty_results() -> None:
        nonlocal history_error_shown
        if not runtime.persist_dirty():
            if not history_error_shown:
                log_view.push("Lịch sử đang tắt vì không mở được SQLite")
                history_error_shown = True
            return
        writer_error = runtime.writer.last_error if runtime.writer is not None else None
        if writer_error:
            if not history_error_shown:
                log_view.push(f"Chưa lưu được lịch sử, sẽ thử lại: {writer_error}")
                history_error_shown = True
        else:
            history_error_shown = False

    view_revision = state.revision
    view_busy: bool | None = None
    last_rows_push = 0.0

    def push_rows() -> None:
        nonlocal view_revision, last_rows_push
        table.update_rows(visible_rows())
        refresh_counters()
        view_revision = state.revision
        last_rows_push = time.monotonic()

    def tick() -> None:
        nonlocal view_busy
        state.drain(mark_dirty=runtime.writer is None)
        persist_dirty_results()
        if (
            state.revision != view_revision
            and time.monotonic() - last_rows_push >= TABLE_PUSH_INTERVAL
        ):
            push_rows()
        if runtime.is_busy != view_busy:
            set_busy(runtime.is_busy)
            view_busy = runtime.is_busy
        for line in state.take_logs():
            for view in log_views:
                view.push(line)

    def selected_indexes() -> set[int]:
        return {int(row["index"]) for row in (table.selected or [])}

    def set_busy(busy: bool) -> None:
        controls = (retry_button, rerun_button, preview_button, merge_button, delete_button)
        if busy:
            start_button.disable()
            if state.is_running:
                stop_button.enable()
            else:
                stop_button.disable()
            reference_upload.disable()
            asset_pick_button.disable()
            kind_select.disable()
            model_select.disable()
            duration_select.disable()
            ratio_select.disable()
            for control in controls:
                control.disable()
            for control in reference_remove_buttons:
                control.disable()
        else:
            start_button.enable()
            stop_button.disable()
            reference_upload.enable()
            asset_pick_button.enable()
            kind_select.enable()
            model_select.enable()
            duration_select.enable()
            ratio_select.enable()
            for control in controls:
                control.enable()
            for control in reference_remove_buttons:
                control.enable()

    def show_preview(row: dict[str, object]) -> None:
        images = tuple(str(url) for url in (row.get("images") or ()))
        if str(row.get("kind") or "") == MediaKind.IMAGE.value and images:
            preview_title.text = f"Ảnh #{row.get('index', '')}"
            preview_container.clear()
            with preview_container:
                selected = {"url": images[0]}

                def select_image(url: str, index: int) -> None:
                    selected["url"] = url
                    selected_image.set_source(url)
                    selected_label.text = f"Ảnh {index}/{len(images)} · bản gốc"

                def download_selected() -> None:
                    source = selected["url"]
                    ui.download(source, filename=source.rsplit("/", 1)[-1])

                with ui.row().classes(
                    "w-full gap-4 items-start flex-wrap md:flex-nowrap"
                ):
                    with ui.column().classes(
                        "w-full md:w-40 md:max-h-[72vh] overflow-y-auto "
                        "gap-2 flex-row md:flex-col flex-wrap md:flex-nowrap"
                    ):
                        for index, url in enumerate(images, start=1):
                            ui.image(url).classes(
                                "w-28 md:w-36 rounded-lg border border-slate-200 "
                                "cursor-pointer hover:ring-2 hover:ring-primary"
                            ).props("fit=contain").tooltip(
                                f"Xem ảnh gốc {index}"
                            ).on(
                                "click",
                                lambda _, image_url=url, image_index=index: select_image(
                                    image_url, image_index
                                ),
                            )
                    with ui.column().classes("flex-1 min-w-0 w-full gap-2"):
                        selected_image = ui.image(images[0]).classes(
                            "w-full max-h-[72vh] rounded-lg border border-slate-200"
                        ).props("fit=contain")
                        with ui.row().classes("w-full items-center"):
                            selected_label = ui.label(
                                f"Ảnh 1/{len(images)} · bản gốc"
                            ).classes("text-sm text-slate-500 flex-1")
                            ui.button(
                                "Tải ảnh gốc",
                                icon="download",
                                on_click=download_selected,
                            ).props("outline")
            preview_dialog.open()
            return
        source = str(row.get("video") or "")
        if not source:
            ui.notify("Hàng này chưa có kết quả", type="warning")
            return
        preview_title.text = f"Video #{row.get('index', '')}"
        preview_container.clear()
        with preview_container:
            ui.video(source).classes("w-full").props("controls autoplay")
        preview_dialog.open()

    def run_jobs(jobs, *, replace_all: bool) -> None:
        try:
            launch_batch(context, jobs, replace_all=replace_all)
        except BatchStartError as exc:
            ui.notify(str(exc), type="warning" if context.pool is not None else "negative")
            return

        if replace_all:
            log_view.clear()
        persist_dirty_results()
        table.selected = []
        push_rows()
        set_busy(True)

    async def start() -> None:

        try:
            prompts = split_prompts(prompt_input.value or "", separator_select.value)
            shared_references = tuple(str(asset.path) for asset in reference_assets)
            shared_reference_previews = tuple(
                (reference_label(asset), asset.url) for asset in reference_assets
            )
            references_by_prompt: list[tuple[str, ...]] = []
            reference_previews_by_prompt: list[tuple[tuple[str, str], ...]] = []
            for line_number, prompt in enumerate(prompts, start=1):
                mentioned = resolve_prompt_assets(prompt)
                mentioned_paths = tuple(str(asset.path) for asset in mentioned)
                combined = tuple(dict.fromkeys(shared_references + mentioned_paths))
                if len(combined) > MAX_REFERENCE_FILES:
                    raise JobLoadError(
                        f"Dòng {line_number} có {len(combined)} ảnh; "
                        f"Muse chỉ nhận tối đa {MAX_REFERENCE_FILES}"
                    )
                references_by_prompt.append(mentioned_paths)
                reference_previews_by_prompt.append(
                    tuple((asset.mention, asset.url) for asset in mentioned)
                )
            jobs = build_jobs(
                prompts,
                kind=MediaKind(str(kind_select.value)),
                model=model_select.value,
                duration=duration_select.value,
                ratio=ratio_select.value,
                references=shared_references,
                references_by_prompt=tuple(references_by_prompt),
                reference_previews=shared_reference_previews,
                reference_previews_by_prompt=tuple(reference_previews_by_prompt),
                start_index=state.next_index(),
            )
        except (AssetLibraryError, JobLoadError, ValueError) as exc:
            ui.notify(f"Prompt không hợp lệ: {exc}", type="negative")
            return

        if not jobs:
            ui.notify("Chưa nhập prompt nào", type="warning")
            return

        run_jobs(jobs, replace_all=True)

    async def retry_errors() -> None:
        jobs = state.failed_jobs()
        if not jobs:
            ui.notify("Không có hàng lỗi để thử lại", type="warning")
            return
        run_jobs(jobs, replace_all=False)

    async def rerun_selected() -> None:
        jobs = state.jobs_for(selected_indexes())
        if not jobs:
            ui.notify("Hãy chọn ít nhất một hàng", type="warning")
            return
        run_jobs(jobs, replace_all=False)

    def preview_selected() -> None:
        selected = table.selected or []
        if len(selected) != 1:
            ui.notify("Chọn đúng một kết quả để xem", type="warning")
            return
        show_preview(selected[0])

    async def copy_prompts(indexes: list[int]) -> None:
        prompts = [state.results[index].job.prompt for index in indexes if index in state.results]
        if not prompts:
            ui.notify("Hãy chọn ít nhất một hàng", type="warning")
            return
        try:
            copied = await ui.run_javascript(
                f"({COPY_TEXT_JS})({json.dumps(PROMPT_COPY_SEPARATOR.join(prompts))})",
                timeout=5.0,
            )
        except TimeoutError:
            copied = False
        if not copied:
            ui.notify("Trình duyệt không cho copy; hãy thử lại", type="negative")
        elif len(prompts) == 1:
            ui.notify(f"Đã copy prompt #{indexes[0]}", type="positive")
        else:
            ui.notify(f"Đã copy {len(prompts)} prompt (cách nhau bằng ---)", type="positive")

    async def copy_selected_prompts() -> None:
        await copy_prompts(sorted(selected_indexes()))

    async def on_copy_prompt(event) -> None:
        args = event.args
        if isinstance(args, (list, tuple)) and args:
            args = args[0]
        try:
            await copy_prompts([int(args)])
        except (TypeError, ValueError):
            return

    def on_preview(event) -> None:
        args = event.args
        if isinstance(args, (list, tuple)) and args:
            args = args[0]
        if isinstance(args, dict):
            row = args.get("row", args)
            if isinstance(row, dict):
                show_preview(row)

    async def merge_selected() -> None:
        indexes = selected_indexes()
        results = [state.results[index] for index in sorted(indexes) if index in state.results]
        paths = tuple(result.video_path for result in results if result.video_path is not None)
        if len(paths) < 2 or len(paths) != len(indexes):
            ui.notify("Chọn ít nhất 2 hàng đã hoàn thành", type="warning")
            return
        merge_button.disable()
        try:
            destination = await run.io_bound(merge_videos, paths, context.config.output_dir)
        except VideoMergeError as exc:
            ui.notify(f"Không nối được video: {exc}", type="negative")
            return
        finally:
            merge_button.enable()
        ui.notify(f"Đã nối: {destination.name}", type="positive")
        show_preview({"video": f"{MEDIA_ROUTE}/{destination.name}", "index": "đã nối"})

    async def delete_selected() -> None:
        indexes = selected_indexes()
        if not indexes:
            ui.notify("Hãy chọn kết quả cần xóa", type="warning")
            return
        with ui.dialog() as confirm, ui.card():
            ui.label(f"Xóa {len(indexes)} kết quả đã chọn và file media tương ứng?")
            with ui.row().classes("justify-end w-full gap-2"):
                ui.button("Hủy", on_click=lambda: confirm.submit(False)).props("flat")
                ui.button("Xóa", on_click=lambda: confirm.submit(True)).props("color=negative")
        if not await confirm:
            return

        if history_store is None:
            ui.notify("Không thể xóa vì kho lịch sử chưa mở được", type="negative")
            return
        if not runtime.begin_delete():
            ui.notify("Không thể xóa khi batch đang chạy", type="warning")
            return
        try:
            _, removed = await runtime.delete_results(indexes)
            deleted = sum(
                delete_result_files(result, context.config.output_dir)
                for result in removed
            )
        except JobHistoryError as exc:
            ui.notify(f"Không xóa được lịch sử: {exc}", type="negative")
            return
        finally:
            runtime.end_delete()
        table.selected = []
        push_rows()
        ui.notify(f"Đã xóa {len(removed)} hàng và {deleted} file", type="positive")

    def stop() -> None:
        runner = runtime.active_runner
        if runner is not None:
            runner.cancel()
            ui.notify("Đang dừng...", type="warning")

    def refresh_context() -> None:
        runtime.update_timezone(context.config.quota.timezone)
        refresh_runtime_label()

    start_button.on_click(start)
    stop_button.on_click(stop)
    retry_button.on_click(retry_errors)
    rerun_button.on_click(rerun_selected)
    preview_button.on_click(preview_selected)
    copy_button.on_click(copy_selected_prompts)
    merge_button.on_click(merge_selected)
    delete_button.on_click(delete_selected)
    table.on("preview", on_preview)
    table.on("copy_prompt", on_copy_prompt)
    row_limit_select.on_value_change(lambda _: push_rows())
    period_select.on_value_change(lambda _: on_period_change())
    range_picker.on_value_change(lambda _: on_period_change())
    hour_range.on_value_change(lambda _: on_period_change())
    unsubscribe_context = context.on_change(refresh_context)
    ui.context.client.on_delete(unsubscribe_context)
    ui.timer(0.2, tick)
    ui.timer(2.0, refresh_runtime_label)
    refresh_counters()
    set_busy(runtime.is_busy)
    view_busy = runtime.is_busy
    for line in startup_logs:
        log_view.push(line)
    refresh_runtime_label()
