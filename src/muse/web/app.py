"""App FastAPI cho cổng giao diện (8331): trang React + API JSON + file media.

Bản React đã build nằm ở web/dist (npm run build). Mọi đường dẫn của tab (/,
/pro, /assets...) đều trả index.html; React tự chọn tab theo đường dẫn.
"""

from __future__ import annotations

from collections.abc import Callable
from contextlib import AbstractAsyncContextManager
from pathlib import Path
from typing import Any

from fastapi import FastAPI, HTTPException
from starlette.responses import FileResponse, HTMLResponse, Response
from starlette.staticfiles import StaticFiles

from muse.asset_library import ASSET_ROUTE, AssetLibraryError
from muse.reference_store import REFERENCE_ROUTE, ReferenceStoreError
from muse.ui.auth import install_auth
from muse.ui.media import MediaAccessError, resolve_media_path
from muse.ui.state import MEDIA_ROUTE
from muse.web.accounts_api import build_accounts_router
from muse.web.assets_api import build_assets_router, register_thumbnail_route
from muse.web.common import in_thread
from muse.web.jobs_api import build_jobs_router
from muse.web.live import LiveHub
from muse.web.meta_api import build_meta_router
from muse.web.proxies_api import build_proxies_router
from muse.web.settings_api import build_settings_router
from muse.web.workers_api import build_workers_router

UI_API = "/ui-api"
STATIC_PREFIX = "/static"
# File có hash trong tên (Vite) → giữ lâu; index.html luôn hỏi lại để nhận bản build mới.
NO_CACHE = {"Cache-Control": "no-cache"}

NOT_BUILT = """<!doctype html><html lang="vi"><meta charset="utf-8">
<title>Muse Media Generator</title>
<body style="font-family:system-ui;padding:40px;max-width:640px">
<h2>Chưa có bản giao diện</h2>
<p>Chạy <code>npm install</code> rồi <code>npm run build</code> trong thư mục <code>web/</code>,
sau đó tải lại trang.</p></body></html>"""


def default_static_dir(root: Path) -> Path:
    return root / "web" / "dist"


def create_web_app(
    context: Any,
    live: LiveHub,
    queue: Any,
    *,
    static_dir: Path | None,
    lifespan: Callable[[FastAPI], AbstractAsyncContextManager[None]] | None = None,
) -> FastAPI:
    app = FastAPI(docs_url=None, redoc_url=None, openapi_url=None, lifespan=lifespan)
    install_auth(app, context.users)
    _register_files(app, context)
    register_thumbnail_route(app, context)

    app.include_router(build_meta_router(context, live), prefix=UI_API)
    app.include_router(build_jobs_router(context, live, queue), prefix=UI_API)
    app.include_router(build_assets_router(context), prefix=UI_API)
    app.include_router(build_accounts_router(context, live), prefix=UI_API)
    app.include_router(build_proxies_router(context, live), prefix=UI_API)
    app.include_router(build_workers_router(context, live), prefix=UI_API)
    app.include_router(build_settings_router(context, live), prefix=UI_API)
    app.add_api_websocket_route(f"{UI_API}/live", live.serve)

    _register_spa(app, static_dir)
    return app


def _register_files(app: FastAPI, context: Any) -> None:
    output_dir = context.config.output_dir

    @app.get(f"{MEDIA_ROUTE}/{{requested_path:path}}", include_in_schema=False)
    async def generated_media(requested_path: str) -> FileResponse:
        try:
            path = await in_thread(resolve_media_path, context.config.output_dir, requested_path)
        except MediaAccessError as exc:
            raise HTTPException(status_code=404, detail="media not found") from exc
        return FileResponse(path, headers={"Cache-Control": "private, max-age=3600"})

    @app.get(f"{ASSET_ROUTE}/{{token}}", include_in_schema=False)
    async def asset_preview(token: str) -> FileResponse:
        try:
            path = await in_thread(context.asset_library.resolve, token)
        except AssetLibraryError as exc:
            raise HTTPException(status_code=404, detail="asset not found") from exc
        return FileResponse(
            path,
            headers={"Cache-Control": "private, max-age=300", "X-Content-Type-Options": "nosniff"},
        )

    @app.get(f"{REFERENCE_ROUTE}/{{token}}", include_in_schema=False)
    async def reference_preview(token: str) -> FileResponse:
        try:
            path = context.reference_store.resolve(token)
        except ReferenceStoreError as exc:
            raise HTTPException(status_code=404, detail="reference not found") from exc
        return FileResponse(
            path,
            headers={"Cache-Control": "private, no-store", "X-Content-Type-Options": "nosniff"},
        )

    output_dir.mkdir(parents=True, exist_ok=True)


def _register_spa(app: FastAPI, static_dir: Path | None) -> None:
    index = static_dir / "index.html" if static_dir is not None else None
    if static_dir is not None and (static_dir / "static").is_dir():
        app.mount(STATIC_PREFIX, StaticFiles(directory=static_dir / "static"), name="static")

    @app.get("/{path:path}", include_in_schema=False)
    async def spa(path: str) -> Response:
        if path.startswith(UI_API.strip("/")):
            raise HTTPException(status_code=404, detail="Not Found")
        if index is None or not index.is_file():
            return HTMLResponse(NOT_BUILT, status_code=503, headers=NO_CACHE)
        # File gốc của bản build (favicon...) phục vụ thẳng; còn lại là đường dẫn của tab.
        if path and "/" not in path and "\\" not in path and static_dir is not None:
            candidate = (static_dir / path).resolve()
            if (
                candidate.parent == static_dir.resolve()
                and candidate.is_file()
                and candidate.name != "index.html"
            ):
                return FileResponse(candidate)
        return FileResponse(index, headers=NO_CACHE)
