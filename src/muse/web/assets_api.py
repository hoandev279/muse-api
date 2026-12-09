"""Tab Assets: project ảnh tham chiếu, ảnh trong project, ảnh thu nhỏ."""

from __future__ import annotations

from pathlib import Path
from typing import Any

from fastapi import APIRouter, File, Form, HTTPException, Query, UploadFile
from pydantic import BaseModel, Field
from starlette.responses import FileResponse

from muse.asset_library import (
    AssetConflictError,
    AssetLibraryError,
    AssetNotFoundError,
    ProjectAsset,
)
from muse.web.common import fail, in_thread
from muse.web.thumbs import DEFAULT_THUMB_WIDTH, ThumbnailError, remove_thumbnails, thumbnail_path

THUMB_ROUTE = "/asset-thumb"


class ProjectRequest(BaseModel):
    name: str = Field(min_length=1, max_length=80)


def asset_json(asset: ProjectAsset) -> dict[str, str]:
    return {
        "token": asset.token,
        "project_id": asset.project_id,
        "alias": asset.alias,
        "mention": asset.mention,
        "name": asset.name,
        "url": asset.url,
        "thumb_url": f"{THUMB_ROUTE}/{asset.token}?w={DEFAULT_THUMB_WIDTH}",
    }


def _asset_error(exc: AssetLibraryError) -> HTTPException:
    if isinstance(exc, AssetNotFoundError):
        return fail(404, str(exc))
    if isinstance(exc, AssetConflictError):
        return fail(409, str(exc))
    return fail(422, str(exc))


def build_assets_router(context: Any) -> APIRouter:
    router = APIRouter()
    library = context.asset_library

    def thumbs_dir() -> Path:
        return library.root / "thumbs"

    @router.get("/asset-projects")
    async def projects() -> dict[str, object]:
        try:
            found = await in_thread(library.list_projects)
        except AssetLibraryError as exc:
            raise _asset_error(exc) from exc
        return {
            "projects": [
                {"id": project.id, "name": project.name, "asset_count": project.asset_count}
                for project in found
            ]
        }

    @router.post("/asset-projects")
    async def create_project(body: ProjectRequest) -> dict[str, object]:
        try:
            project = await in_thread(library.create_project, body.name)
        except AssetLibraryError as exc:
            raise _asset_error(exc) from exc
        context.notify()
        return {"id": project.id, "name": project.name, "asset_count": 0}

    @router.delete("/asset-projects/{project_id}")
    async def delete_project(project_id: str) -> dict[str, object]:
        try:
            assets = await in_thread(library.list_assets, project_id)
            removed = await in_thread(library.delete_project, project_id)
        except AssetLibraryError as exc:
            raise _asset_error(exc) from exc
        for asset in assets:
            remove_thumbnails(asset.path, thumbs_dir())
        if context.active_asset_project_id == project_id:
            context.active_asset_project_id = None
        context.notify()
        return {"removed": removed}

    @router.get("/asset-projects/{project_id}/assets")
    async def assets(project_id: str) -> dict[str, object]:
        try:
            found = await in_thread(library.list_assets, project_id)
        except AssetLibraryError as exc:
            raise _asset_error(exc) from exc
        return {"assets": [asset_json(asset) for asset in found]}

    @router.post("/asset-projects/{project_id}/assets")
    async def add_asset(
        project_id: str,
        alias: str = Form(..., max_length=80),
        file: UploadFile = File(...),
    ) -> dict[str, object]:
        content = await file.read(library.max_bytes + 1)
        try:
            asset = await in_thread(
                library.add_asset, project_id, alias, Path(file.filename or "").name, content
            )
        except AssetLibraryError as exc:
            raise _asset_error(exc) from exc
        try:
            await in_thread(thumbnail_path, asset.path, thumbs_dir(), DEFAULT_THUMB_WIDTH)
        except ThumbnailError:
            pass  # ảnh lạ Pillow không đọc được: lưới sẽ báo 404 cho ô đó, ảnh gốc vẫn dùng được
        context.notify()
        return asset_json(asset)

    @router.delete("/assets/{token}")
    async def delete_asset(token: str) -> dict[str, object]:
        try:
            asset = await in_thread(library.get_asset, token)
            removed = await in_thread(library.delete_asset, token)
        except AssetNotFoundError:
            return {"removed": False}
        except AssetLibraryError as exc:
            raise _asset_error(exc) from exc
        remove_thumbnails(asset.path, thumbs_dir())
        context.notify()
        return {"removed": removed}

    return router


def register_thumbnail_route(app: Any, context: Any) -> None:
    library = context.asset_library

    @app.get(f"{THUMB_ROUTE}/{{token}}", include_in_schema=False)
    async def asset_thumbnail(token: str, w: int = Query(DEFAULT_THUMB_WIDTH)) -> FileResponse:
        try:
            source = await in_thread(library.resolve, token)
            path = await in_thread(thumbnail_path, source, library.root / "thumbs", w)
        except (AssetLibraryError, ThumbnailError) as exc:
            raise HTTPException(status_code=404, detail="asset not found") from exc
        return FileResponse(
            path,
            media_type="image/webp",
            headers={
                # Token không đổi theo nội dung: ảnh thu nhỏ của một token là cố định.
                "Cache-Control": "private, max-age=604800, immutable",
                "X-Content-Type-Options": "nosniff",
            },
        )
