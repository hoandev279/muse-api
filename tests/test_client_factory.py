from __future__ import annotations

from pathlib import Path

from muse.client import MockClient
from muse.accounts import AccountPool
from muse.client_factory import create_video_client, pool_for_run
from muse.config import ClientConfig, Config
from muse.config import MuseConfig
from muse.muse_client import CloakMuseClient
from muse.session_store import Session


def test_factory_defaults_to_real_client(tmp_path: Path) -> None:
    client = create_video_client(Config(tmp_path / "sessions", tmp_path / "output"))

    assert isinstance(client, CloakMuseClient)
    assert client._headless is True
    assert client._humanize is True
    assert client._geoip is False
    assert client._failure_capture_dir == tmp_path / "output" / "errors"


def test_factory_can_create_visible_browser_debug_client(tmp_path: Path) -> None:
    config = Config(
        tmp_path / "sessions",
        tmp_path / "output",
        client=ClientConfig(mode="browser", headless=False, humanize=False, geoip=True),
    )

    client = create_video_client(config)
    assert isinstance(client, CloakMuseClient)
    assert client._headless is False
    assert client._humanize is False
    assert client._geoip is True


def test_factory_can_create_demo_client(tmp_path: Path) -> None:
    config = Config(
        tmp_path / "sessions",
        tmp_path / "output",
        client=ClientConfig(mode="demo"),
    )

    assert isinstance(create_video_client(config), MockClient)


def test_demo_pool_is_isolated_but_real_mode_reuses_persistent_pool(tmp_path: Path) -> None:
    session = Session("a@example.com", {"sid": "x"}, {}, tmp_path / "a.zip")
    sessions = (session,)
    real = Config(tmp_path / "sessions", tmp_path / "output")
    demo = Config(
        tmp_path / "sessions",
        tmp_path / "output",
        client=ClientConfig(mode="demo"),
    )
    persistent = AccountPool(sessions, real.quota)

    assert pool_for_run(real, sessions, persistent) is persistent
    assert pool_for_run(demo, sessions, persistent) is not persistent


def test_factory_passes_muse_message_templates_and_nudges(tmp_path: Path) -> None:
    muse = MuseConfig(
        video_template="Video {duration}s {ratio}: {prompt}",
        image_template="Ảnh {ratio}: {prompt}",
        max_nudges=4,
    )
    client = create_video_client(Config(tmp_path / "sessions", tmp_path / "output", muse=muse))

    assert isinstance(client, CloakMuseClient)
    assert client._video_template == "Video {duration}s {ratio}: {prompt}"
    assert client._image_template == "Ảnh {ratio}: {prompt}"
    assert client._max_nudges == 4
