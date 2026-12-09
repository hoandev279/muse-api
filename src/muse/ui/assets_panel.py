"""Tab quản lý asset ảnh bền vững theo project."""

from __future__ import annotations

import asyncio
import base64
from dataclasses import dataclass
from pathlib import Path

from nicegui import ui

from muse.asset_library import (
    ALLOWED_ASSET_SUFFIXES,
    AssetLibraryError,
    AssetProject,
    ProjectAsset,
)
from muse.ui.context import AppContext
from muse.ui.uploads import UploadValidationError, read_upload


@dataclass(frozen=True)
class PendingAsset:
    """An image selected in the UI but not persisted until the user presses Save."""

    project_id: str
    name: str
    content: bytes
    preview_url: str


def asset_preview_data_url(filename: str, content: bytes) -> str:
    """Build a browser-safe preview URL for a validated local image upload."""

    mime_type = {
        ".jpg": "image/jpeg",
        ".jpeg": "image/jpeg",
        ".png": "image/png",
        ".webp": "image/webp",
    }.get(Path(filename).suffix.lower(), "application/octet-stream")
    encoded = base64.b64encode(content).decode("ascii")
    return f"data:{mime_type};base64,{encoded}"


def build_assets_tab(context: AppContext) -> None:
    library = context.asset_library
    projects_cache: list[AssetProject] = []
    pending_asset: PendingAsset | None = None

    with ui.column().classes("w-full gap-1"):
        ui.label("Assets — Project & nhân vật").classes("text-xl font-semibold")
        ui.label(
            "Ảnh được lưu trên máy chạy app. Chọn project rồi dùng @alias trong từng prompt."
        ).classes("text-sm text-slate-500")

    with ui.row().classes("w-full items-start gap-4 no-wrap mt-3"):
        with ui.column().classes(
            "w-72 shrink-0 gap-3 border border-slate-200 rounded-xl p-3 bg-slate-50"
        ):
            with ui.row().classes("w-full items-center"):
                ui.label("Projects").classes("font-semibold flex-1")
                project_count = ui.badge("0").props("color=blue-grey-6")
            with ui.row().classes("w-full gap-2 no-wrap"):
                project_name = ui.input(placeholder="Tên project").classes("flex-1").props(
                    "outlined dense maxlength=80"
                )
                create_button = ui.button(icon="add").props("round dense color=primary")
            project_list = ui.column().classes("w-full gap-2")

        with ui.column().classes("flex-1 min-w-0 gap-3"):
            with ui.row().classes("w-full items-center"):
                selected_title = ui.label("Chưa chọn project").classes(
                    "text-lg font-semibold flex-1"
                )
                asset_count = ui.label("0 asset").classes("text-sm text-slate-500")

            with ui.column().classes(
                "w-full gap-3 border border-dashed border-slate-300 rounded-xl p-4 bg-white"
            ):
                ui.label("Thêm ảnh tham chiếu").classes("font-medium")
                asset_upload = ui.upload(
                    auto_upload=True,
                    max_files=1,
                    label="Chọn JPG / PNG / WebP",
                ).props('accept=".jpg,.jpeg,.png,.webp" flat bordered').classes(
                    "w-full"
                )

                with ui.card().classes("w-full p-3 bg-slate-50") as pending_panel:
                    with ui.row().classes("w-full gap-4 items-start no-wrap"):
                        pending_image = ui.image().classes(
                            "w-36 h-28 shrink-0 rounded-lg border border-slate-200 "
                            "bg-white cursor-pointer hover:ring-2 hover:ring-primary"
                        ).props("fit=contain").tooltip("Bấm để xem ảnh lớn")
                        with ui.column().classes("flex-1 min-w-0 gap-2"):
                            pending_name = ui.label().classes(
                                "text-sm text-slate-600 truncate w-full"
                            )
                            alias_input = ui.input(
                                label="Alias",
                                prefix="@",
                                placeholder="Ví dụ: hero",
                            ).classes("w-full").props("outlined dense maxlength=64")
                            with ui.row().classes("w-full justify-end gap-2"):
                                cancel_button = ui.button("Hủy", icon="close").props(
                                    "flat color=grey-7"
                                )
                                save_button = ui.button(
                                    "Lưu asset", icon="save"
                                ).props("color=primary")
                pending_panel.set_visibility(False)
                ui.label(
                    "Chọn ảnh, nhập alias rồi bấm Lưu asset. Sau đó dùng @alias trong prompt. "
                    "Tối đa 10 MB/ảnh."
                ).classes("text-xs text-slate-500")

            asset_grid = ui.grid(columns=3).classes("w-full gap-3")

    with ui.dialog() as asset_preview_dialog, ui.card().classes(
        "w-[1200px] max-w-[96vw] max-h-[94vh]"
    ):
        with ui.row().classes("w-full items-center gap-3"):
            preview_title = ui.label("Xem ảnh asset").classes(
                "text-base font-semibold flex-1"
            )
            ui.button(icon="close", on_click=asset_preview_dialog.close).props(
                "flat round dense"
            )
        preview_image = ui.image().classes(
            "w-full max-h-[78vh] rounded-lg border border-slate-200 bg-slate-50"
        ).props("fit=contain")
        with ui.row().classes("w-full items-center"):
            preview_name = ui.label().classes("text-sm text-slate-500 flex-1 truncate")
            preview_download = ui.button("Tải ảnh", icon="download").props("outline")

    preview_selection = {"source": "", "filename": ""}

    def download_preview() -> None:
        if preview_selection["source"]:
            ui.download(
                preview_selection["source"],
                filename=preview_selection["filename"],
            )

    def open_preview(source: str, title: str, filename: str) -> None:
        preview_selection["source"] = source
        preview_selection["filename"] = filename
        preview_title.text = title
        preview_name.text = filename
        preview_image.set_source(source)
        asset_preview_dialog.open()

    def open_pending_preview() -> None:
        if pending_asset is not None:
            open_preview(
                pending_asset.preview_url,
                "Ảnh chưa lưu",
                pending_asset.name,
            )

    def clear_pending_asset() -> None:
        nonlocal pending_asset
        pending_asset = None
        pending_panel.set_visibility(False)
        pending_image.set_source("")
        pending_name.text = ""
        alias_input.value = ""
        alias_input.disable()
        save_button.disable()
        asset_upload.reset()

    def active_project() -> AssetProject | None:
        return next(
            (
                project
                for project in projects_cache
                if project.id == context.active_asset_project_id
            ),
            None,
        )

    def choose_project(project_id: str) -> None:
        if project_id != context.active_asset_project_id:
            clear_pending_asset()
        context.active_asset_project_id = project_id
        refresh_all()
        context.notify()

    async def delete_project(project: AssetProject) -> None:
        with ui.dialog() as confirm, ui.card():
            ui.label(
                f"Xóa project '{project.name}' và {project.asset_count} asset trên server?"
            )
            with ui.row().classes("w-full justify-end gap-2"):
                ui.button("Hủy", on_click=lambda: confirm.submit(False)).props("flat")
                ui.button("Xóa", on_click=lambda: confirm.submit(True)).props(
                    "color=negative"
                )
        if not await confirm:
            return
        try:
            removed = await asyncio.to_thread(library.delete_project, project.id)
        except AssetLibraryError as exc:
            ui.notify(str(exc), type="negative")
            return
        if context.active_asset_project_id == project.id:
            context.active_asset_project_id = None
        if pending_asset is not None and pending_asset.project_id == project.id:
            clear_pending_asset()
        refresh_all()
        context.notify()
        ui.notify(f"Đã xóa project và {removed} asset", type="positive")

    async def delete_asset(asset: ProjectAsset) -> None:
        try:
            removed = await asyncio.to_thread(library.delete_asset, asset.token)
        except AssetLibraryError as exc:
            ui.notify(str(exc), type="negative")
            return
        if removed:
            refresh_all()
            context.notify()
            ui.notify(f"Đã xóa {asset.mention}", type="positive")

    def refresh_projects() -> None:
        nonlocal projects_cache
        try:
            projects_cache = list(library.list_projects())
        except AssetLibraryError as exc:
            projects_cache = []
            ui.notify(str(exc), type="negative")
        project_count.text = str(len(projects_cache))
        if not active_project() and projects_cache:
            context.active_asset_project_id = projects_cache[0].id

        project_list.clear()
        with project_list:
            if not projects_cache:
                ui.label("Chưa có project").classes("text-sm text-slate-400 px-2 py-4")
            for project in projects_cache:
                selected = project.id == context.active_asset_project_id
                with ui.row().classes(
                    "w-full gap-1 items-center rounded-lg border "
                    + (
                        "border-blue-500 bg-blue-50"
                        if selected
                        else "border-slate-200 bg-white"
                    )
                ):
                    ui.button(
                        f"{project.name} · {project.asset_count}",
                        on_click=lambda project_id=project.id: choose_project(project_id),
                    ).props("flat no-caps align=left").classes("flex-1 justify-start")
                    ui.button(
                        icon="delete_outline",
                        on_click=lambda project=project: delete_project(project),
                    ).props("flat round dense color=negative").tooltip("Xóa project")

    def refresh_assets() -> None:
        project = active_project()
        asset_grid.clear()
        if project is None:
            selected_title.text = "Chưa chọn project"
            asset_count.text = "0 asset"
            alias_input.disable()
            asset_upload.disable()
            save_button.disable()
            with asset_grid:
                ui.label("Tạo một project để bắt đầu lưu ảnh tham chiếu.").classes(
                    "text-sm text-slate-400 col-span-3 py-8"
                )
            return

        asset_upload.enable()
        if pending_asset is not None and pending_asset.project_id == project.id:
            alias_input.enable()
            save_button.enable()
        else:
            alias_input.disable()
            save_button.disable()
        selected_title.text = project.name
        try:
            assets = library.list_assets(project.id)
        except AssetLibraryError as exc:
            assets = ()
            ui.notify(str(exc), type="negative")
        asset_count.text = f"{len(assets)} asset"
        with asset_grid:
            if not assets:
                ui.label("Project này chưa có ảnh.").classes(
                    "text-sm text-slate-400 col-span-3 py-8"
                )
            for asset in assets:
                with ui.column().classes(
                    "w-full gap-2 border border-slate-200 rounded-xl overflow-hidden bg-white"
                ):
                    ui.image(asset.url).classes(
                        "w-full h-44 cursor-pointer hover:opacity-90"
                    ).props("fit=cover").tooltip("Bấm để xem ảnh lớn").on(
                        "click",
                        lambda _, asset=asset: open_preview(
                            asset.url,
                            asset.mention,
                            asset.name,
                        ),
                    )
                    with ui.column().classes("w-full px-3 pb-3 gap-1"):
                        ui.label(asset.mention).classes(
                            "font-semibold text-primary truncate w-full"
                        ).tooltip(asset.mention)
                        ui.label(asset.name).classes(
                            "text-xs text-slate-500 truncate w-full"
                        ).tooltip(asset.name)
                        with ui.row().classes("w-full justify-end"):
                            ui.button(
                                "Xóa",
                                icon="delete_outline",
                                on_click=lambda asset=asset: delete_asset(asset),
                            ).props("flat dense color=negative size=sm")

    def refresh_all() -> None:
        refresh_projects()
        refresh_assets()

    def create_project() -> None:
        try:
            project = library.create_project(project_name.value or "")
        except AssetLibraryError as exc:
            ui.notify(str(exc), type="negative")
            return
        project_name.value = ""
        context.active_asset_project_id = project.id
        refresh_all()
        context.notify()
        ui.notify(f"Đã tạo project {project.name}", type="positive")

    async def receive_asset(event) -> None:
        nonlocal pending_asset
        project = active_project()
        if project is None:
            ui.notify("Hãy chọn project trước", type="warning")
            asset_upload.reset()
            return
        try:
            uploaded = await read_upload(
                event,
                allowed_suffixes=ALLOWED_ASSET_SUFFIXES,
                max_bytes=library.max_bytes,
            )
            pending_asset = PendingAsset(
                project_id=project.id,
                name=uploaded.name,
                content=uploaded.content,
                preview_url=asset_preview_data_url(uploaded.name, uploaded.content),
            )
        except (UploadValidationError, OSError) as exc:
            ui.notify(str(exc), type="negative")
            asset_upload.reset()
            return

        alias_input.value = ""
        alias_input.enable()
        save_button.enable()
        pending_name.text = (
            f"{uploaded.name} · {len(uploaded.content) / (1024 * 1024):.2f} MB"
        )
        pending_image.set_source(pending_asset.preview_url)
        pending_panel.set_visibility(True)
        asset_upload.reset()
        alias_input.run_method("focus")
        ui.notify("Đã chọn ảnh — nhập alias rồi bấm Lưu asset", type="info")

    async def save_pending_asset() -> None:
        draft = pending_asset
        project = active_project()
        if draft is None:
            ui.notify("Hãy chọn ảnh trước", type="warning")
            return
        if project is None or draft.project_id != project.id:
            ui.notify("Project đã thay đổi; hãy chọn lại ảnh", type="warning")
            clear_pending_asset()
            return
        if not str(alias_input.value or "").strip():
            ui.notify("Hãy nhập alias trước khi lưu", type="warning")
            alias_input.run_method("focus")
            return

        save_button.disable()
        asset_upload.disable()
        try:
            asset = await asyncio.to_thread(
                library.add_asset,
                project.id,
                alias_input.value or "",
                draft.name,
                draft.content,
            )
        except (AssetLibraryError, OSError) as exc:
            ui.notify(str(exc), type="negative")
            save_button.enable()
            asset_upload.enable()
            return

        clear_pending_asset()
        alias_input.value = ""
        refresh_all()
        context.notify()
        ui.notify(f"Đã lưu {asset.mention}", type="positive")

    async def save_pending_asset_on_enter(_) -> None:
        await save_pending_asset()

    create_button.on_click(create_project)
    project_name.on("keydown.enter", lambda: create_project())
    asset_upload.on_upload(receive_asset)
    pending_image.on("click", lambda: open_pending_preview())
    preview_download.on_click(download_preview)
    cancel_button.on_click(clear_pending_asset)
    save_button.on_click(save_pending_asset)
    alias_input.on("keydown.enter", save_pending_asset_on_enter)
    unsubscribe_refresh = context.on_change(refresh_all)
    ui.context.client.on_delete(unsubscribe_refresh)
    refresh_all()
