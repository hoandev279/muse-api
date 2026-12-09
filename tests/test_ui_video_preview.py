from __future__ import annotations

from muse.ui.generate_panel import (
    ACTIONS_SLOT,
    THUMB_SLOT,
    duration_options_for_model,
)


def test_row_video_preview_slots_emit_the_row_directly() -> None:
    """Virtual-scroll slots emit the serializable row from the table ancestor."""

    expected = "$parent.$parent.$emit('preview', props.row)"
    legacy_wrapped_payload = "$parent.$emit('preview', {row: props.row})"

    assert expected in ACTIONS_SLOT
    assert expected in THUMB_SLOT
    assert legacy_wrapped_payload not in ACTIONS_SLOT
    assert legacy_wrapped_payload not in THUMB_SLOT


def test_duration_options_follow_selected_video_model() -> None:
    expected = {5: "5s", 10: "10s", 15: "15s", 30: "30s", 60: "60s"}
    assert duration_options_for_model("muse-video") == expected
    # Model lạ (job cũ) thì dùng thời lượng của model mặc định.
    assert duration_options_for_model("khong-co") == expected
