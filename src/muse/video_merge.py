"""Join selected generated MP4 files with the local ffmpeg executable."""

from __future__ import annotations

import shutil
import subprocess
import tempfile
from datetime import datetime
from pathlib import Path


class VideoMergeError(RuntimeError):
    pass


def _concat_line(path: Path) -> str:
    escaped = path.as_posix().replace("'", "'\\''")
    return f"file '{escaped}'"


def merge_videos(video_paths: tuple[Path, ...], output_dir: Path) -> Path:
    if len(video_paths) < 2:
        raise VideoMergeError("cần chọn ít nhất 2 video")
    ffmpeg = shutil.which("ffmpeg")
    if not ffmpeg:
        raise VideoMergeError("không tìm thấy ffmpeg trong PATH")

    root = output_dir.resolve()
    inputs: list[Path] = []
    for path in video_paths:
        resolved = path.resolve()
        if resolved.parent != root or resolved.suffix.lower() != ".mp4" or not resolved.is_file():
            raise VideoMergeError(f"video không hợp lệ: {path.name}")
        inputs.append(resolved)

    output_dir.mkdir(parents=True, exist_ok=True)
    stamp = datetime.now().strftime("%Y%m%d_%H%M%S_%f")
    destination = output_dir / f"merged_{stamp}.mp4"
    with tempfile.TemporaryDirectory() as workspace:
        manifest = Path(workspace) / "concat.txt"
        manifest.write_text("\n".join(_concat_line(path) for path in inputs), encoding="utf-8")
        try:
            result = subprocess.run(
                [
                    ffmpeg,
                    "-hide_banner",
                    "-loglevel",
                    "error",
                    "-f",
                    "concat",
                    "-safe",
                    "0",
                    "-i",
                    str(manifest),
                    "-c",
                    "copy",
                    "-y",
                    str(destination),
                ],
                capture_output=True,
                text=True,
                timeout=1200,
                check=False,
            )
        except (OSError, subprocess.TimeoutExpired) as exc:
            destination.unlink(missing_ok=True)
            raise VideoMergeError(f"ffmpeg không chạy được: {exc}") from exc

    if result.returncode != 0 or not destination.is_file() or destination.stat().st_size == 0:
        destination.unlink(missing_ok=True)
        detail = (result.stderr or "ffmpeg không tạo được video").strip()[-600:]
        raise VideoMergeError(detail)
    return destination
