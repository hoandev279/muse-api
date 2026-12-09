from __future__ import annotations

import sqlite3
from pathlib import Path

import pytest

from muse.asset_library import AssetLibrary, AssetLibraryError, AssetMentionError

PNG = b"\x89PNG\r\n\x1a\npayload"
JPEG = b"\xff\xd8\xff\xe0payload"


def test_projects_and_assets_survive_reconstruction(tmp_path: Path) -> None:
    library = AssetLibrary(tmp_path / "library", max_bytes=100)
    project = library.create_project("Series A")
    asset = library.add_asset(project.id, "hero", "../Hero.PNG", PNG)

    restored = AssetLibrary(tmp_path / "library", max_bytes=100)

    assert restored.list_projects()[0].name == "Series A"
    assert restored.list_projects()[0].asset_count == 1
    assert restored.list_assets(project.id)[0].alias == "hero"
    assert restored.resolve(asset.token).read_bytes() == PNG


def test_alias_is_unique_per_project_but_reusable_across_projects(tmp_path: Path) -> None:
    library = AssetLibrary(tmp_path / "library")
    first = library.create_project("One")
    second = library.create_project("Two")
    library.add_asset(first.id, "Hero", "one.jpg", JPEG)

    with pytest.raises(AssetLibraryError, match="đã tồn tại"):
        library.add_asset(first.id, "hero", "duplicate.jpg", JPEG)

    reused = library.add_asset(second.id, "hero", "two.jpg", JPEG)
    assert reused.project_id == second.id


def test_mentions_resolve_in_prompt_order_and_deduplicate(tmp_path: Path) -> None:
    library = AssetLibrary(tmp_path / "library")
    project = library.create_project("Movie")
    dad = library.add_asset(project.id, "dad", "dad.jpg", JPEG)
    child = library.add_asset(project.id, "bé-con", "child.png", PNG)

    resolved = library.resolve_mentions(
        project.id,
        "@dad dắt @bé-con đi dạo, rồi @DAD mỉm cười",
    )

    assert resolved == (dad, child)


def test_unknown_mention_or_missing_project_is_rejected(tmp_path: Path) -> None:
    library = AssetLibrary(tmp_path / "library")
    project = library.create_project("Movie")

    with pytest.raises(AssetMentionError, match="chưa chọn project"):
        library.resolve_mentions(None, "@hero walks")
    with pytest.raises(AssetMentionError, match="@missing"):
        library.resolve_mentions(project.id, "@missing walks")


def test_delete_asset_and_project_remove_only_managed_files(tmp_path: Path) -> None:
    outside = tmp_path / "outside.jpg"
    outside.write_bytes(b"keep")
    library = AssetLibrary(tmp_path / "library")
    project = library.create_project("Movie")
    first = library.add_asset(project.id, "one", "one.jpg", JPEG)
    second = library.add_asset(project.id, "two", "two.jpg", JPEG)

    assert library.delete_asset(first.token) is True
    assert not first.path.exists()
    assert library.delete_project(project.id) == 1
    assert not second.path.exists()
    assert outside.read_bytes() == b"keep"


@pytest.mark.parametrize(
    ("alias", "filename", "content"),
    [
        ("two words", "valid.png", PNG),
        ("hero", "script.html", b"<script>"),
        ("hero", "fake.png", b"not-an-image"),
    ],
)
def test_asset_validation_rejects_bad_alias_or_file(
    tmp_path: Path,
    alias: str,
    filename: str,
    content: bytes,
) -> None:
    library = AssetLibrary(tmp_path / "library")
    project = library.create_project("Movie")

    with pytest.raises(AssetLibraryError):
        library.add_asset(project.id, alias, filename, content)


def test_asset_library_closes_every_sqlite_connection(tmp_path: Path, monkeypatch) -> None:
    real_connect = sqlite3.connect
    opened: list[TrackingConnection] = []

    class TrackingConnection(sqlite3.Connection):
        closed = False

        def close(self) -> None:
            self.closed = True
            super().close()

    def tracked_connect(*args, **kwargs):
        kwargs["factory"] = TrackingConnection
        connection = real_connect(*args, **kwargs)
        opened.append(connection)
        return connection

    monkeypatch.setattr(sqlite3, "connect", tracked_connect)
    library = AssetLibrary(tmp_path / "library")
    project = library.create_project("Movie")
    asset = library.add_asset(project.id, "hero", "hero.png", PNG)
    library.list_projects()
    library.list_assets(project.id)
    library.resolve(asset.token)
    library.delete_asset(asset.token)
    library.delete_project(project.id)

    assert opened
    assert all(connection.closed for connection in opened)
