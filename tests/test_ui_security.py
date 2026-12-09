from __future__ import annotations

from pathlib import Path

import pytest

from muse.ui.app import UI_HOST
from muse.ui.media import MediaAccessError, resolve_media_path


def test_ui_is_bound_to_loopback_only() -> None:
    assert UI_HOST == "127.0.0.1"


def test_resolve_media_path_allows_generated_media(tmp_path: Path) -> None:
    video = tmp_path / "0001_demo.mp4"
    video.write_bytes(b"video")

    assert resolve_media_path(tmp_path, video.name) == video.resolve()


@pytest.mark.parametrize("name", ["session.zip", "cookies.json", "notes.txt"])
def test_resolve_media_path_blocks_sensitive_and_non_media_files(
    tmp_path: Path, name: str
) -> None:
    (tmp_path / name).write_bytes(b"secret")

    with pytest.raises(MediaAccessError):
        resolve_media_path(tmp_path, name)


@pytest.mark.parametrize("name", ["../secret.mp4", "nested/secret.mp4", r"nested\secret.mp4"])
def test_resolve_media_path_blocks_directory_traversal(tmp_path: Path, name: str) -> None:
    with pytest.raises(MediaAccessError):
        resolve_media_path(tmp_path, name)


def test_resolve_media_path_rejects_missing_file(tmp_path: Path) -> None:
    with pytest.raises(MediaAccessError):
        resolve_media_path(tmp_path, "missing.mp4")
