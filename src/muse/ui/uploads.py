"""Compatibility and validation helpers for NiceGUI file uploads."""

from __future__ import annotations

from dataclasses import dataclass
from pathlib import Path
from typing import Protocol


class UploadFileLike(Protocol):
    name: str

    def size(self) -> int: ...

    async def read(self) -> bytes: ...


class UploadEventLike(Protocol):
    file: UploadFileLike


class UploadValidationError(ValueError):
    """Raised before untrusted upload data is handed to a parser."""


@dataclass(frozen=True)
class UploadedData:
    name: str
    content: bytes


async def read_upload(
    event: UploadEventLike,
    *,
    allowed_suffixes: frozenset[str],
    max_bytes: int,
) -> UploadedData:
    """Read a NiceGUI 3 upload with size, extension, and name validation."""
    return await read_uploaded_file(
        event.file,
        allowed_suffixes=allowed_suffixes,
        max_bytes=max_bytes,
    )


async def read_uploaded_file(
    file: UploadFileLike,
    *,
    allowed_suffixes: frozenset[str],
    max_bytes: int,
) -> UploadedData:
    """Validate one FileUpload, including items from a NiceGUI multi-upload."""
    name = str(file.name).replace("\\", "/").rsplit("/", 1)[-1].strip()
    if not name:
        raise UploadValidationError("Tên file không hợp lệ")

    suffix = Path(name).suffix.lower()
    if suffix not in allowed_suffixes:
        allowed = ", ".join(sorted(allowed_suffixes))
        raise UploadValidationError(f"{name}: định dạng không được hỗ trợ; chỉ nhận {allowed}")

    reported_size = file.size()
    if reported_size < 0 or reported_size > max_bytes:
        raise UploadValidationError(f"{name}: kích thước vượt mức cho phép")

    content = await file.read()
    if not content:
        raise UploadValidationError(f"{name}: file rỗng")
    if len(content) > max_bytes:
        raise UploadValidationError(f"{name}: kích thước vượt mức cho phép")

    return UploadedData(name=name, content=content)
