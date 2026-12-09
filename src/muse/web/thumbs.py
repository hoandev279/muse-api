"""Ảnh thu nhỏ cho lưới Assets: tạo một lần, giữ trong asset_library/thumbs.

Lưới trước đây tải nguyên ảnh gốc (trung bình ~2 MB/ảnh, có project 500 MB) chỉ
để hiện ô 176px. Bản WebP 320px chỉ vài chục KB.
"""

from __future__ import annotations

import threading
from pathlib import Path

from PIL import Image, ImageOps

THUMB_WIDTHS = (160, 320, 640)
DEFAULT_THUMB_WIDTH = 320
QUALITY = 78


class ThumbnailError(ValueError):
    """Không đọc được ảnh gốc."""


def thumbnail_path(source: Path, cache_dir: Path, width: int) -> Path:
    if width not in THUMB_WIDTHS:
        width = DEFAULT_THUMB_WIDTH
    target = cache_dir / f"{source.stem}_{width}.webp"
    try:
        if target.is_file() and target.stat().st_mtime >= source.stat().st_mtime:
            return target
    except OSError:
        pass
    cache_dir.mkdir(parents=True, exist_ok=True)
    try:
        with Image.open(source) as image:
            image = ImageOps.exif_transpose(image)
            image.thumbnail((width, width * 3))
            if image.mode not in {"RGB", "RGBA"}:
                image = image.convert("RGBA" if "A" in image.getbands() else "RGB")
            partial = target.with_suffix(".part")
            image.save(partial, "WEBP", quality=QUALITY, method=4)
    except (OSError, ValueError, Image.DecompressionBombError) as exc:
        raise ThumbnailError(str(exc)) from exc
    partial.replace(target)
    return target


def remove_thumbnails(source: Path, cache_dir: Path) -> None:
    for width in THUMB_WIDTHS:
        (cache_dir / f"{source.stem}_{width}.webp").unlink(missing_ok=True)


def warm_thumbnails(
    library, *, width: int = DEFAULT_THUMB_WIDTH, stop: threading.Event | None = None
) -> int:
    """Tạo sẵn ảnh thu nhỏ còn thiếu (chạy ở luồng nền lúc khởi động): mở project
    lớn lần đầu không phải đợi tạo ~85 ms mỗi ảnh. Trả về số ảnh vừa tạo.

    stop: tắt app thì dừng ngay sau ảnh đang làm, không bắt tắt app phải chờ.
    """
    cache_dir = library.root / "thumbs"
    made = 0
    for asset in library.all_assets():
        if stop is not None and stop.is_set():
            break
        target = cache_dir / f"{asset.path.stem}_{width}.webp"
        if target.is_file():
            continue
        try:
            thumbnail_path(asset.path, cache_dir, width)
            made += 1
        except (ThumbnailError, OSError):
            continue
    return made
