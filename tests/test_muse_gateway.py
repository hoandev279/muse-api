from __future__ import annotations

import base64
from pathlib import Path

from muse.muse_gateway import (
    NOT_READY_ERROR,
    RAW_OPEN_JS,
    RPC_JS,
    parse_history,
    reference_filename,
    session_status,
    stream_params,
)

VIDEO_EVENT = {
    "role": "assistant",
    "event_name": "delta.presentation",
    "payload": {
        "kind": "video",
        "data": {
            "videos": [
                {"path": "sandbox:///home/muse/out/a.mp4", "mime": "video/mp4", "byte_len": 2048},
                {"path": "sandbox:///home/muse/out/gone.mp4", "missing": True},
            ]
        },
    },
}


def test_parse_history_keeps_assistant_media_in_order_and_reply_texts() -> None:
    raw = {
        "chat_events": [
            {"role": "user", "event_name": "message", "display_text": "Tạo video mèo"},
            {"role": "assistant", "event_name": "message", "display_text": "  Đang   tạo video…  "},
            {
                "role": "assistant",
                "event_name": "delta.presentation",
                "payload": {"kind": "image", "data": {"images": [{"path": "sandbox:///o/1.webp", "mime": "image/webp"}]}},
            },
            VIDEO_EVENT,
            {"role": "assistant", "event_name": "message", "display_text": "Xong rồi"},
        ]
    }

    history = parse_history(raw)

    assert [m.kind for m in history.media] == ["image", "video"], "bỏ file missing, giữ thứ tự"
    assert history.videos[0].path == "/home/muse/out/a.mp4", "bỏ tiền tố sandbox://"
    assert history.videos[0].size == 2048 and history.images[0].suffix == ".webp"
    assert history.texts == ("Đang tạo video…", "Xong rồi"), "chỉ chữ của agent, đã gọn khoảng trắng"
    assert history.last_text == "Xong rồi"


def test_parse_history_tolerates_garbage() -> None:
    assert parse_history(None).media == ()
    assert parse_history({"chat_events": "x"}).texts == ()
    assert parse_history({"chat_events": [1, {"role": "assistant", "payload": 3}]}).media == ()


def test_session_status_finds_the_session_or_none() -> None:
    raw = {"sessions": [{"session_id": "a", "status": "running"}, {"session_id": "b", "status": "idle"}]}
    assert session_status(raw, "a") == "running"
    assert session_status(raw, "b") == "idle"
    assert session_status(raw, "c") is None
    assert session_status({}, "a") is None


def test_stream_params_text_only_uses_message() -> None:
    assert stream_params("chào", (), "s1", "Asia/Ho_Chi_Minh") == {
        "message": "chào", "session_id": "s1", "timezone": "Asia/Ho_Chi_Minh"
    }


def test_stream_params_sends_references_as_base64_items_named_by_alias(tmp_path: Path) -> None:
    ref = tmp_path / "AWuf8ynVyHmN.png"
    ref.write_bytes(b"\x89PNG data")
    other = tmp_path / "x.jpg"
    other.write_bytes(b"jpeg")

    params = stream_params("@wren1 đạp xe", (ref, other), "s1", "UTC", mentions=["@wren1"])

    first, second, text = params["items"]  # type: ignore[misc]
    assert first == {
        "type": "image", "mime_type": "image/png",
        "data_base64": base64.b64encode(b"\x89PNG data").decode(), "filename": "wren1.png",
    }
    assert second["mime_type"] == "image/jpeg" and second["filename"] == "x.jpg", "không có alias: giữ tên file"
    assert text == {"type": "text", "text": "@wren1 đạp xe"}
    assert params["session_id"] == "s1" and "message" not in params


def test_reference_filename_strips_unsafe_characters() -> None:
    assert reference_filename(Path("a.webp"), "@oed3_nv/../x") == "oed3_nvx.webp"
    assert reference_filename(Path("a.webp"), "@") == "a.webp"


def test_rpc_scripts_raise_the_not_ready_message_before_sending() -> None:
    for script in (RPC_JS, RAW_OPEN_JS):
        assert NOT_READY_ERROR in script
        assert script.index(NOT_READY_ERROR) < script.index("sendRequest(")
