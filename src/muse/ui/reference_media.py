"""Opaque-token preview route for temporary reference images."""

from __future__ import annotations

from fastapi import HTTPException
from nicegui import app
from starlette.responses import FileResponse

from muse.reference_store import REFERENCE_ROUTE, ReferenceStore, ReferenceStoreError

_reference_store: ReferenceStore | None = None
_route_registered = False


def configure_reference_route(store: ReferenceStore) -> None:
    global _reference_store, _route_registered
    _reference_store = store
    if _route_registered:
        return

    @app.get(f"{REFERENCE_ROUTE}/{{token}}")
    async def reference_preview(token: str) -> FileResponse:
        try:
            if _reference_store is None:
                raise ReferenceStoreError("reference store chưa cấu hình")
            path = _reference_store.resolve(token)
        except ReferenceStoreError as exc:
            raise HTTPException(status_code=404, detail="reference not found") from exc
        return FileResponse(
            path,
            headers={
                "Cache-Control": "private, no-store",
                "X-Content-Type-Options": "nosniff",
            },
        )

    _route_registered = True
