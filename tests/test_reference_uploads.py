from __future__ import annotations

from pathlib import Path

import pytest

from muse.reference_store import ReferenceStore
from muse.ui.reference_uploads import import_reference_files

PNG = b"\x89PNG\r\n\x1a\npayload"


class FakeUpload:
    def __init__(self, name: str, content: bytes) -> None:
        self.name = name
        self.content = content

    def size(self) -> int:
        return len(self.content)

    async def read(self) -> bytes:
        return self.content


@pytest.mark.asyncio
async def test_import_reference_files_accepts_multiple_valid_images(tmp_path: Path) -> None:
    store = ReferenceStore(root=tmp_path)

    result = await import_reference_files(
        [FakeUpload("one.png", PNG), FakeUpload("two.png", PNG)],
        store=store,
        existing_count=0,
        max_files=8,
    )

    assert [asset.name for asset in result.assets] == ["one.png", "two.png"]
    assert result.errors == ()
    assert result.limit_reached is False


@pytest.mark.asyncio
async def test_import_reference_files_collects_errors_without_aborting_batch(
    tmp_path: Path,
) -> None:
    store = ReferenceStore(root=tmp_path)

    result = await import_reference_files(
        [FakeUpload("bad.png", b"html"), FakeUpload("good.png", PNG)],
        store=store,
        existing_count=0,
        max_files=8,
    )

    assert [asset.name for asset in result.assets] == ["good.png"]
    assert len(result.errors) == 1
    assert "nội dung" in result.errors[0]


@pytest.mark.asyncio
async def test_import_reference_files_enforces_remaining_capacity(tmp_path: Path) -> None:
    store = ReferenceStore(root=tmp_path)

    result = await import_reference_files(
        [FakeUpload("one.png", PNG), FakeUpload("two.png", PNG)],
        store=store,
        existing_count=7,
        max_files=8,
    )

    assert len(result.assets) == 1
    assert result.limit_reached is True
