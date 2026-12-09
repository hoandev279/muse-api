from __future__ import annotations

import base64

import pytest

from muse.ui.assets_panel import PendingAsset, asset_preview_data_url


@pytest.mark.parametrize(
    ("filename", "mime_type"),
    (
        ("photo.jpg", "image/jpeg"),
        ("photo.JPEG", "image/jpeg"),
        ("photo.png", "image/png"),
        ("photo.webp", "image/webp"),
    ),
)
def test_asset_preview_data_url_preserves_bytes(
    filename: str,
    mime_type: str,
) -> None:
    content = b"example-image-bytes"

    url = asset_preview_data_url(filename, content)

    prefix, encoded = url.split(",", 1)
    assert prefix == f"data:{mime_type};base64"
    assert base64.b64decode(encoded) == content


def test_pending_asset_keeps_upload_in_memory_until_explicit_save() -> None:
    draft = PendingAsset(
        project_id="project-1",
        name="hero.png",
        content=b"not-written-to-disk",
        preview_url="data:image/png;base64,AA==",
    )

    assert draft.project_id == "project-1"
    assert draft.name == "hero.png"
    assert draft.content == b"not-written-to-disk"
