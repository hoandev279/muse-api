"""Safe, narrowly-scoped file operations for generated UI results."""

from __future__ import annotations

from pathlib import Path

from muse.runner import JobResult

DELETABLE_RESULT_SUFFIXES = frozenset({".mp4", ".png", ".jpg", ".jpeg", ".webp"})


def delete_result_files(result: JobResult, output_dir: Path) -> int:
    """Delete only direct generated media children of the configured output folder."""
    root = output_dir.resolve()
    deleted = 0
    seen: set[Path] = set()
    for path in (result.video_path, result.thumbnail_path, *result.image_paths):
        if path is None or path.suffix.lower() not in DELETABLE_RESULT_SUFFIXES:
            continue
        resolved = path.resolve()
        if resolved in seen:
            continue
        seen.add(resolved)
        if resolved.parent != root or not resolved.is_file():
            continue
        resolved.unlink()
        deleted += 1
    return deleted
