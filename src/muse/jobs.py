"""Nạp prompt từ file TXT/CSV và dựng danh sách job."""

from __future__ import annotations

import csv
import io
from dataclasses import dataclass
from enum import StrEnum
from pathlib import Path

# Muse không có form chọn model: app nhắn yêu cầu vào chat và agent Muse tự chọn công
# cụ (Muse Image / Muse Video). "Model" ở đây chỉ để phân loại job video / ảnh.
MUSE_VIDEO_MODEL = "muse-video"
MUSE_IMAGE_MODEL = "muse-image"
DEFAULT_MODEL = MUSE_VIDEO_MODEL
DEFAULT_DURATION = 10
DEFAULT_RATIO = "9:16"
ReferencePreview = tuple[str, str]

# Thời lượng là CHỮ trong yêu cầu gửi Muse (không phải tham số ẩn như Muse); clip dài
# Muse tự tạo nhiều đoạn rồi ghép (đã thấy 30s / 60s trong chat thật).
VIDEO_MODEL_DURATIONS: dict[str, frozenset[int]] = {
    MUSE_VIDEO_MODEL: frozenset({5, 10, 15, 30, 60}),
}

VALID_RATIOS = frozenset({"9:16", "16:9", "1:1", "2:3", "4:3", "3:4", "21:9"})
VALID_DURATIONS = frozenset({5, 10, 15, 30, 60})


class MediaKind(StrEnum):
    VIDEO = "video"
    IMAGE = "image"


class Separator(StrEnum):
    SINGLE_NEWLINE = "single_newline"
    DOUBLE_NEWLINE = "double_newline"
    DASHES = "dashes"


SEPARATOR_TOKENS = {
    Separator.SINGLE_NEWLINE: "\n",
    Separator.DOUBLE_NEWLINE: "\n\n",
    Separator.DASHES: "---",
}


class JobLoadError(ValueError):
    """Không nạp được prompt."""


@dataclass(frozen=True)
class Job:
    index: int
    prompt: str
    kind: MediaKind = MediaKind.VIDEO
    model: str = DEFAULT_MODEL
    duration: int = DEFAULT_DURATION
    ratio: str = DEFAULT_RATIO
    references: tuple[str, ...] = ()
    reference_previews: tuple[ReferencePreview, ...] = ()

    def __post_init__(self) -> None:
        if not self.prompt.strip():
            raise ValueError("prompt rỗng")
        if self.ratio not in VALID_RATIOS:
            raise ValueError(f"ratio không hợp lệ: {self.ratio}")
        if self.duration not in VALID_DURATIONS:
            raise ValueError(f"duration không hợp lệ: {self.duration}")
        if any(
            len(item) != 2 or not all(isinstance(value, str) for value in item)
            for item in self.reference_previews
        ):
            raise ValueError("reference_previews không hợp lệ")


def split_prompts(text: str, separator: Separator) -> tuple[str, ...]:
    token = SEPARATOR_TOKENS[separator]
    parts = text.split(token)
    return tuple(cleaned for part in parts if (cleaned := part.strip()))


def load_prompts_txt(path: Path, separator: Separator = Separator.SINGLE_NEWLINE) -> tuple[str, ...]:
    try:
        text = path.read_text(encoding="utf-8")
    except OSError as exc:
        raise JobLoadError(f"{path.name}: {exc}") from exc

    prompts = split_prompts(text, separator)
    if not prompts:
        raise JobLoadError(f"{path.name}: không có prompt nào")
    return prompts


def parse_csv_prompts(text: str, column: str = "prompt", label: str = "CSV") -> tuple[str, ...]:
    reader = csv.DictReader(io.StringIO(text))
    if reader.fieldnames is None or column not in reader.fieldnames:
        raise JobLoadError(f"{label}: không có cột '{column}'")

    prompts = tuple(
        cleaned for row in reader if (cleaned := (row.get(column) or "").strip())
    )
    if not prompts:
        raise JobLoadError(f"{label}: cột '{column}' không có dữ liệu")
    return prompts


def load_prompts_csv(path: Path, column: str = "prompt") -> tuple[str, ...]:
    try:
        text = path.read_text(encoding="utf-8-sig")
    except OSError as exc:
        raise JobLoadError(f"{path.name}: {exc}") from exc
    return parse_csv_prompts(text, column, label=path.name)


def load_prompts(path: Path, separator: Separator = Separator.SINGLE_NEWLINE, column: str = "prompt") -> tuple[str, ...]:
    if path.suffix.lower() == ".csv":
        return load_prompts_csv(path, column)
    return load_prompts_txt(path, separator)


def build_jobs(
    prompts: tuple[str, ...],
    *,
    kind: MediaKind = MediaKind.VIDEO,
    model: str = DEFAULT_MODEL,
    duration: int = DEFAULT_DURATION,
    ratio: str = DEFAULT_RATIO,
    references: tuple[str, ...] = (),
    references_by_prompt: tuple[tuple[str, ...], ...] | None = None,
    reference_previews: tuple[ReferencePreview, ...] = (),
    reference_previews_by_prompt: (
        tuple[tuple[ReferencePreview, ...], ...] | None
    ) = None,
    start_index: int = 1,
) -> tuple[Job, ...]:
    if start_index < 1:
        raise ValueError("start_index phải lớn hơn 0")
    if references_by_prompt is not None and len(references_by_prompt) != len(prompts):
        raise ValueError("references_by_prompt phải khớp số lượng prompt")
    if (
        reference_previews_by_prompt is not None
        and len(reference_previews_by_prompt) != len(prompts)
    ):
        raise ValueError("reference_previews_by_prompt phải khớp số lượng prompt")
    return tuple(
        Job(
            index=start_index + offset,
            prompt=prompt,
            kind=kind,
            model=model,
            duration=duration,
            ratio=ratio,
            references=tuple(
                dict.fromkeys(
                    references
                    + (references_by_prompt[offset] if references_by_prompt else ())
                )
            ),
            reference_previews=tuple(
                dict.fromkeys(
                    reference_previews
                    + (
                        reference_previews_by_prompt[offset]
                        if reference_previews_by_prompt
                        else ()
                    )
                )
            ),
        )
        for offset, prompt in enumerate(prompts)
    )
