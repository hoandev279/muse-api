"""Testable multi-file import pipeline for reference images."""

from __future__ import annotations

import asyncio
from dataclasses import dataclass
from typing import Iterable

from muse.reference_store import (
    ALLOWED_REFERENCE_SUFFIXES,
    ReferenceAsset,
    ReferenceStore,
    ReferenceStoreError,
)
from muse.ui.uploads import UploadFileLike, UploadValidationError, read_uploaded_file


@dataclass(frozen=True)
class ReferenceImportResult:
    assets: tuple[ReferenceAsset, ...]
    errors: tuple[str, ...]
    limit_reached: bool


async def import_reference_files(
    files: Iterable[UploadFileLike],
    *,
    store: ReferenceStore,
    existing_count: int,
    max_files: int,
) -> ReferenceImportResult:
    if max_files < 1:
        raise ValueError("max_files phải dương")
    selected = tuple(files)
    capacity = max(0, max_files - max(0, existing_count))
    assets: list[ReferenceAsset] = []
    errors: list[str] = []
    for file in selected[:capacity]:
        try:
            uploaded = await read_uploaded_file(
                file,
                allowed_suffixes=ALLOWED_REFERENCE_SUFFIXES,
                max_bytes=store.max_bytes,
            )
            asset = await asyncio.to_thread(store.add, uploaded.name, uploaded.content)
        except (UploadValidationError, ReferenceStoreError, OSError) as exc:
            errors.append(str(exc))
            continue
        assets.append(asset)
    return ReferenceImportResult(
        assets=tuple(assets),
        errors=tuple(errors),
        limit_reached=len(selected) > capacity,
    )
