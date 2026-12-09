"""Private temporary storage for user-provided video reference images."""

from __future__ import annotations

import secrets
import tempfile
import threading
from dataclasses import dataclass
from pathlib import Path

REFERENCE_ROUTE = "/reference-preview"
ALLOWED_REFERENCE_SUFFIXES = frozenset({".jpg", ".jpeg", ".png", ".webp"})
DEFAULT_MAX_REFERENCE_BYTES = 10 * 1024 * 1024


class ReferenceStoreError(ValueError):
    pass


@dataclass(frozen=True)
class ReferenceAsset:
    token: str
    name: str
    path: Path

    @property
    def url(self) -> str:
        return f"{REFERENCE_ROUTE}/{self.token}"


class ReferenceStore:
    """Store images outside output/ and expose them only through opaque tokens."""

    def __init__(
        self,
        *,
        root: Path | None = None,
        max_bytes: int = DEFAULT_MAX_REFERENCE_BYTES,
    ) -> None:
        if max_bytes < 1:
            raise ValueError("max_bytes phải dương")
        self.max_bytes = max_bytes
        self._temporary = (
            tempfile.TemporaryDirectory(prefix="muse-references-") if root is None else None
        )
        self.root = Path(self._temporary.name if self._temporary else root).resolve()
        self.root.mkdir(parents=True, exist_ok=True)
        self._assets: dict[str, ReferenceAsset] = {}
        self._lock = threading.RLock()

    def add(self, filename: str, content: bytes) -> ReferenceAsset:
        name = filename.replace("\\", "/").rsplit("/", 1)[-1].strip()
        suffix = Path(name).suffix.lower()
        if suffix not in ALLOWED_REFERENCE_SUFFIXES:
            raise ReferenceStoreError("ảnh tham chiếu sai định dạng")
        if not content:
            raise ReferenceStoreError("ảnh tham chiếu rỗng")
        if len(content) > self.max_bytes:
            raise ReferenceStoreError("ảnh tham chiếu quá lớn")
        valid_magic = (
            suffix == ".png" and content.startswith(b"\x89PNG\r\n\x1a\n")
        ) or (
            suffix in {".jpg", ".jpeg"} and content.startswith(b"\xff\xd8\xff")
        ) or (
            suffix == ".webp"
            and len(content) >= 12
            and content.startswith(b"RIFF")
            and content[8:12] == b"WEBP"
        )
        if not valid_magic:
            raise ReferenceStoreError("nội dung ảnh tham chiếu không đúng định dạng")

        token = secrets.token_urlsafe(24)
        path = self.root / f"{token}{suffix}"
        part = path.with_suffix(f"{suffix}.part")
        try:
            part.write_bytes(content)
            part.replace(path)
        except OSError as exc:
            part.unlink(missing_ok=True)
            raise ReferenceStoreError(f"không lưu được ảnh tham chiếu: {exc}") from exc
        asset = ReferenceAsset(token=token, name=name, path=path)
        with self._lock:
            self._assets[token] = asset
        return asset

    def get(self, token: str) -> ReferenceAsset | None:
        with self._lock:
            return self._assets.get(token)

    def resolve(self, token: str) -> Path:
        with self._lock:
            asset = self._assets.get(token)
        if asset is None or not asset.path.is_file():
            raise ReferenceStoreError("ảnh tham chiếu không tồn tại")
        resolved = asset.path.resolve()
        if resolved.parent != self.root:
            raise ReferenceStoreError("ảnh tham chiếu không tồn tại")
        return resolved

    def remove(self, token: str) -> bool:
        with self._lock:
            asset = self._assets.pop(token, None)
        if asset is None:
            return False
        resolved = asset.path.resolve()
        if resolved.parent == self.root:
            resolved.unlink(missing_ok=True)
        return True

    def close(self) -> None:
        with self._lock:
            assets, self._assets = tuple(self._assets.values()), {}
        for asset in assets:
            resolved = asset.path.resolve()
            if resolved.parent == self.root:
                resolved.unlink(missing_ok=True)
        if self._temporary is not None:
            self._temporary.cleanup()
