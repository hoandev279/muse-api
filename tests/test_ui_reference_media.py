from __future__ import annotations

from pathlib import Path

import pytest
from fastapi import HTTPException
from nicegui import app

from muse.reference_store import REFERENCE_ROUTE, ReferenceStore
from muse.ui.reference_media import configure_reference_route


def reference_endpoint():
    route = next(route for route in app.routes if route.path == f"{REFERENCE_ROUTE}/{{token}}")
    return route.endpoint


@pytest.mark.asyncio
async def test_reference_route_resolves_only_opaque_tokens_and_disables_cache(
    tmp_path: Path,
) -> None:
    store = ReferenceStore(root=tmp_path)
    asset = store.add("safe.png", b"\x89PNG\r\n\x1a\npayload")
    configure_reference_route(store)

    response = await reference_endpoint()(asset.token)

    assert Path(response.path) == asset.path
    assert response.headers["cache-control"] == "private, no-store"
    assert response.headers["x-content-type-options"] == "nosniff"


@pytest.mark.asyncio
async def test_reference_route_returns_404_for_unknown_token(tmp_path: Path) -> None:
    configure_reference_route(ReferenceStore(root=tmp_path))

    with pytest.raises(HTTPException) as exc_info:
        await reference_endpoint()("../../session.zip")

    assert exc_info.value.status_code == 404
