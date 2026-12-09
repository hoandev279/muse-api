"""Serve generated media without exposing arbitrary files from output/."""

from __future__ import annotations

from pathlib import Path

from fastapi import HTTPException
from nicegui import app
from starlette.responses import FileResponse

from muse.ui.state import MEDIA_ROUTE

ALLOWED_MEDIA_SUFFIXES = frozenset({".mp4", ".png", ".jpg", ".jpeg", ".webp"})
_media_root: Path | None = None
_route_registered = False


class MediaAccessError(ValueError):
    """Requested path is not a generated media file."""


def resolve_media_path(root: Path, requested_path: str) -> Path:
    """Resolve one flat media filename inside root, rejecting traversal and secrets."""
    normalised = requested_path.replace("\\", "/")
    if not normalised or "/" in normalised or normalised in {".", ".."}:
        raise MediaAccessError("media not found")

    candidate = (root / normalised).resolve()
    resolved_root = root.resolve()
    if candidate.parent != resolved_root:
        raise MediaAccessError("media not found")
    if candidate.suffix.lower() not in ALLOWED_MEDIA_SUFFIXES:
        raise MediaAccessError("media not found")
    if not candidate.is_file():
        raise MediaAccessError("media not found")
    return candidate


def configure_media_route(root: Path) -> None:
    """Point the single guarded media route at the configured output directory."""
    global _media_root, _route_registered
    _media_root = root.resolve()
    _media_root.mkdir(parents=True, exist_ok=True)
    if _route_registered:
        return

    @app.get(f"{MEDIA_ROUTE}/{{requested_path:path}}")
    async def generated_media(requested_path: str) -> FileResponse:
        try:
            if _media_root is None:
                raise MediaAccessError("media not configured")
            path = resolve_media_path(_media_root, requested_path)
        except MediaAccessError as exc:
            raise HTTPException(status_code=404, detail="media not found") from exc
        return FileResponse(path)

    _route_registered = True
