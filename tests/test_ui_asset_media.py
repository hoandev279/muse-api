from __future__ import annotations

from pathlib import Path

import pytest
from fastapi import HTTPException
from nicegui import app

from muse.asset_library import ASSET_ROUTE, AssetLibrary
from muse.ui.asset_media import configure_asset_route


def asset_endpoint():
    route = next(route for route in app.routes if route.path == f"{ASSET_ROUTE}/{{token}}")
    return route.endpoint


@pytest.mark.asyncio
async def test_asset_route_serves_only_library_tokens(tmp_path: Path) -> None:
    library = AssetLibrary(tmp_path / "library")
    project = library.create_project("Movie")
    asset = library.add_asset(
        project.id,
        "hero",
        "hero.png",
        b"\x89PNG\r\n\x1a\npayload",
    )
    configure_asset_route(library)

    response = await asset_endpoint()(asset.token)

    assert Path(response.path) == asset.path
    assert response.headers["cache-control"] == "private, max-age=300"
    assert response.headers["x-content-type-options"] == "nosniff"


@pytest.mark.asyncio
async def test_asset_route_rejects_unknown_or_path_tokens(tmp_path: Path) -> None:
    configure_asset_route(AssetLibrary(tmp_path / "library"))

    with pytest.raises(HTTPException) as exc_info:
        await asset_endpoint()("../../session.zip")

    assert exc_info.value.status_code == 404
