from __future__ import annotations

from pathlib import Path

import pytest

from muse.video_merge import VideoMergeError, merge_videos


def test_merge_requires_two_videos(tmp_path: Path) -> None:
    with pytest.raises(VideoMergeError, match="ít nhất 2"):
        merge_videos((), tmp_path)


def test_merge_refuses_input_outside_output(tmp_path: Path, monkeypatch) -> None:
    output = tmp_path / "output"
    output.mkdir()
    inside = output / "one.mp4"
    outside = tmp_path / "two.mp4"
    inside.write_bytes(b"one")
    outside.write_bytes(b"two")
    monkeypatch.setattr("muse.video_merge.shutil.which", lambda _: "ffmpeg")

    with pytest.raises(VideoMergeError, match="không hợp lệ"):
        merge_videos((inside, outside), output)


def test_merge_runs_ffmpeg_without_shell_and_returns_file(tmp_path: Path, monkeypatch) -> None:
    output = tmp_path / "output"
    output.mkdir()
    videos = (output / "one.mp4", output / "two.mp4")
    for video in videos:
        video.write_bytes(b"source")
    monkeypatch.setattr("muse.video_merge.shutil.which", lambda _: "ffmpeg")

    def fake_run(args, **kwargs):
        assert isinstance(args, list)
        assert "shell" not in kwargs
        Path(args[-1]).write_bytes(b"merged")
        return type("Result", (), {"returncode": 0, "stderr": ""})()

    monkeypatch.setattr("muse.video_merge.subprocess.run", fake_run)

    result = merge_videos(videos, output)

    assert result.parent == output
    assert result.read_bytes() == b"merged"
