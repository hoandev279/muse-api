from __future__ import annotations

from pathlib import Path

from muse.jobs import Job, MediaKind
from muse.runner import JobResult
from muse.ui.result_files import delete_result_files


def test_delete_result_files_removes_only_direct_media(tmp_path: Path) -> None:
    output = tmp_path / "output"
    output.mkdir()
    video = output / "video.mp4"
    thumb = output / "thumb.png"
    video.write_bytes(b"video")
    thumb.write_bytes(b"thumb")
    result = JobResult(job=Job(index=1, prompt="x"), video_path=video, thumbnail_path=thumb)

    assert delete_result_files(result, output) == 2
    assert not video.exists()
    assert not thumb.exists()


def test_delete_result_files_refuses_outside_or_secret_file(tmp_path: Path) -> None:
    output = tmp_path / "output"
    output.mkdir()
    outside = tmp_path / "outside.mp4"
    secret = output / "session.zip"
    outside.write_bytes(b"keep")
    secret.write_bytes(b"keep")
    result = JobResult(job=Job(index=1, prompt="x"), video_path=outside, thumbnail_path=secret)

    assert delete_result_files(result, output) == 0
    assert outside.exists()
    assert secret.exists()


def test_delete_result_files_removes_all_generated_images_once(tmp_path: Path) -> None:
    output = tmp_path / "output"
    output.mkdir()
    first = output / "image_01.jpg"
    second = output / "image_02.jpg"
    first.write_bytes(b"one")
    second.write_bytes(b"two")
    result = JobResult(
        job=Job(index=1, prompt="x", kind=MediaKind.IMAGE),
        thumbnail_path=first,
        image_paths=(first, second),
    )

    assert delete_result_files(result, output) == 2
    assert not first.exists()
    assert not second.exists()
