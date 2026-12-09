from __future__ import annotations

import socket
import sys
from pathlib import Path

import pytest

import muse.ui.app
from muse.ui.app import (
    _blocking_windows_socketpair,
    app_root,
    console_print,
    seed_config_example,
)


def test_blocking_windows_socketpair_is_connected() -> None:
    server, client = _blocking_windows_socketpair()
    try:
        client.sendall(b"ok")
        assert server.recv(2) == b"ok"
    finally:
        server.close()
        client.close()


def test_app_root_is_repo_root_when_running_from_source() -> None:
    assert app_root() == Path(muse.ui.app.__file__).resolve().parents[3]


def test_app_root_follows_the_exe_not_the_temp_unpack_dir(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """PyInstaller xóa _MEIPASS lúc thoát; dữ liệu người dùng phải nằm cạnh .exe."""
    exe_dir = tmp_path / "dist"
    exe_dir.mkdir()
    unpack_dir = tmp_path / "_MEI12345"
    unpack_dir.mkdir()
    monkeypatch.setattr(sys, "frozen", True, raising=False)
    monkeypatch.setattr(sys, "_MEIPASS", str(unpack_dir), raising=False)
    monkeypatch.setattr(sys, "executable", str(exe_dir / "MuseMediaGenerator.exe"))

    assert app_root() == exe_dir


def test_seed_config_example_writes_editable_copy_next_to_the_exe(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    exe_dir = tmp_path / "dist"
    exe_dir.mkdir()
    unpack_dir = tmp_path / "_MEI12345"
    unpack_dir.mkdir()
    (unpack_dir / "config.example.toml").write_text('base_url = "x"', encoding="utf-8")
    monkeypatch.setattr(sys, "frozen", True, raising=False)
    monkeypatch.setattr(sys, "_MEIPASS", str(unpack_dir), raising=False)

    seed_config_example(exe_dir)

    assert (exe_dir / "config.example.toml").read_text(encoding="utf-8") == 'base_url = "x"'


def test_seed_config_example_never_overwrites_a_real_config(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    unpack_dir = tmp_path / "_MEI12345"
    unpack_dir.mkdir()
    (unpack_dir / "config.example.toml").write_text("bundled", encoding="utf-8")
    (tmp_path / "config.toml").write_text("cua nguoi dung", encoding="utf-8")
    monkeypatch.setattr(sys, "frozen", True, raising=False)
    monkeypatch.setattr(sys, "_MEIPASS", str(unpack_dir), raising=False)

    seed_config_example(tmp_path)

    assert (tmp_path / "config.toml").read_text(encoding="utf-8") == "cua nguoi dung"
    assert not (tmp_path / "config.example.toml").exists()


def test_seed_config_example_is_a_no_op_when_running_from_source(tmp_path: Path) -> None:
    seed_config_example(tmp_path)
    assert list(tmp_path.iterdir()) == []


def test_console_print_survives_a_codepage_that_cannot_encode_vietnamese(
    capsys: pytest.CaptureFixture[str], monkeypatch: pytest.MonkeyPatch
) -> None:
    """Console Windows cp1252 không mã hoá nổi tiếng Việt; thông báo vẫn phải ra."""
    calls: list[str] = []

    def fake_print(message: str) -> None:
        calls.append(message)
        if any(ord(ch) > 255 for ch in message):
            raise UnicodeEncodeError("charmap", message, 0, 1, "unmappable")

    monkeypatch.setattr("builtins.print", fake_print)
    console_print("License Pro: đã nhận license Pro từ sync")

    assert len(calls) == 2
    assert calls[1].isascii()
