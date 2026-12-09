"""Opaque-token preview route for persistent project assets."""

from __future__ import annotations

from fastapi import HTTPException
from nicegui import app
from starlette.responses import FileResponse

from muse.asset_library import ASSET_ROUTE, AssetLibrary, AssetLibraryError

_asset_library: AssetLibrary | None = None
_route_registered = False


def configure_asset_route(library: AssetLibrary) -> None:
    global _asset_library, _route_registered
    _asset_library = library
    if _route_registered:
        return

    @app.get(f"{ASSET_ROUTE}/{{token}}")
    async def asset_preview(token: str) -> FileResponse:
        try:
            if _asset_library is None:
                raise AssetLibraryError("thư viện asset chưa cấu hình")
            path = _asset_library.resolve(token)
        except AssetLibraryError as exc:
            raise HTTPException(status_code=404, detail="asset not found") from exc
        return FileResponse(
            path,
            headers={
                "Cache-Control": "private, max-age=300",
                "X-Content-Type-Options": "nosniff",
            },
        )

    _route_registered = True
