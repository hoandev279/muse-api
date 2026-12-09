from __future__ import annotations

from muse.ui.asset_mentions import find_mention_fragment, insert_asset_mention


def test_find_mention_fragment_supports_empty_and_filtered_queries() -> None:
    assert find_mention_fragment("Một cảnh có @") == find_mention_fragment(
        "Một cảnh có @", len("Một cảnh có @")
    )
    assert find_mention_fragment("Một cảnh có @").query == ""
    assert find_mention_fragment("Một cảnh có @ju").query == "ju"


def test_find_mention_fragment_uses_current_cursor_not_only_end_of_text() -> None:
    text = "@ju đứng cạnh @room"

    fragment = find_mention_fragment(text, 3)

    assert fragment is not None
    assert (fragment.start, fragment.end, fragment.query) == (0, 3, "ju")


def test_find_mention_fragment_ignores_completed_or_embedded_text() -> None:
    assert find_mention_fragment("@jumi đang đi ") is None
    assert find_mention_fragment("email@test") is None
    assert find_mention_fragment("@@jumi") is None


def test_insert_asset_mention_replaces_query_and_closes_picker_with_space() -> None:
    updated, cursor = insert_asset_mention("Cảnh @ju", "jumi")

    assert updated == "Cảnh @jumi "
    assert cursor == len(updated)


def test_insert_asset_mention_preserves_text_after_cursor() -> None:
    text = "@juđứng cạnh cửa sổ"

    updated, cursor = insert_asset_mention(text, "jumi", 3)

    assert updated == "@jumi đứng cạnh cửa sổ"
    assert cursor == len("@jumi ")
