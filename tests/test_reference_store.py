from __future__ import annotations

from pathlib import Path

import pytest

from muse.reference_store import ReferenceStore, ReferenceStoreError

PNG = b"\x89PNG\r\n\x1a\npayload"
JPEG = b"\xff\xd8\xff\xe0payload"


def test_store_writes_valid_image_under_random_token(tmp_path: Path) -> None:
    store = ReferenceStore(root=tmp_path, max_bytes=100)

    asset = store.add("../portrait.PNG", PNG)

    assert asset.name == "portrait.PNG"
    assert asset.path.parent == tmp_path.resolve()
    assert asset.path.name != asset.name
    assert asset.path.read_bytes() == PNG
    assert asset.url.endswith(asset.token)
    assert store.resolve(asset.token) == asset.path


@pytest.mark.parametrize("filename", ["script.html", "archive.zip", "no-extension"])
def test_store_rejects_non_image_suffix(tmp_path: Path, filename: str) -> None:
    store = ReferenceStore(root=tmp_path)

    with pytest.raises(ReferenceStoreError, match="định dạng"):
        store.add(filename, b"payload")


def test_store_rejects_empty_and_oversized_images(tmp_path: Path) -> None:
    store = ReferenceStore(root=tmp_path, max_bytes=12)

    with pytest.raises(ReferenceStoreError, match="rỗng"):
        store.add("empty.png", b"")
    with pytest.raises(ReferenceStoreError, match="quá lớn"):
        store.add("large.webp", b"RIFF1234WEBPpayload")


def test_store_rejects_spoofed_image_extension(tmp_path: Path) -> None:
    store = ReferenceStore(root=tmp_path)

    with pytest.raises(ReferenceStoreError, match="nội dung"):
        store.add("fake.png", b"<script>alert(1)</script>")


def test_remove_and_close_delete_only_managed_files(tmp_path: Path) -> None:
    outside = tmp_path.parent / "outside-reference.jpg"
    outside.write_bytes(b"keep")
    store = ReferenceStore(root=tmp_path)
    first = store.add("one.jpg", JPEG)
    second = store.add("two.jpeg", JPEG)

    assert store.remove(first.token) is True
    assert not first.path.exists()
    assert store.remove("unknown") is False

    store.close()

    assert not second.path.exists()
    assert outside.read_bytes() == b"keep"


def test_resolve_rejects_unknown_token(tmp_path: Path) -> None:
    store = ReferenceStore(root=tmp_path)

    with pytest.raises(ReferenceStoreError, match="không tồn tại"):
        store.resolve("../../session.zip")
