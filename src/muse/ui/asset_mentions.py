"""Pure helpers for the project-asset mention picker."""

from __future__ import annotations

import re
from dataclasses import dataclass

_MENTION_FRAGMENT = re.compile(r"(?<![\w@])@([\w-]*)$", re.UNICODE)


@dataclass(frozen=True)
class MentionFragment:
    start: int
    end: int
    query: str


def find_mention_fragment(text: str, cursor: int | None = None) -> MentionFragment | None:
    """Return the unfinished ``@alias`` fragment immediately before the cursor."""

    position = len(text) if cursor is None else max(0, min(cursor, len(text)))
    match = _MENTION_FRAGMENT.search(text[:position])
    if match is None:
        return None
    return MentionFragment(
        start=match.start(),
        end=position,
        query=match.group(1),
    )


def insert_asset_mention(
    text: str,
    alias: str,
    cursor: int | None = None,
) -> tuple[str, int]:
    """Replace the current mention fragment and return text plus the new caret position."""

    fragment = find_mention_fragment(text, cursor)
    if fragment is None:
        return text, len(text) if cursor is None else max(0, min(cursor, len(text)))

    cleaned_alias = alias.strip().removeprefix("@")
    suffix = text[fragment.end :]
    mention = f"@{cleaned_alias}"
    spacer = "" if suffix[:1].isspace() else " "
    replacement = mention + spacer
    updated = text[: fragment.start] + replacement + suffix
    return updated, fragment.start + len(replacement)
