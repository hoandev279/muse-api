from __future__ import annotations

from dataclasses import replace
from pathlib import Path

import pytest

from muse.config import ConfigError, load_config, parse_config, save_config

MINIMAL = """
base_url = "https://muse.ai/"

[paths]
sessions_dir = "sessions"
output_dir = "output"
"""

FULL = """
base_url = "https://muse.ai"

[paths]
sessions_dir = "s"
output_dir = "o"

[quota]
per_day = 2
reset_hour = 7
timezone = "Asia/Ho_Chi_Minh"

[network]
proxy = "http://127.0.0.1:8080"
timeout = 45.0
verify_tls = false

[client]
mode = "real"
headless = false
humanize = false
geoip = true

[runner]
concurrency = 8
poll_interval = 3.0
poll_timeout = 600.0
"""


def write(tmp_path: Path, body: str) -> Path:
    path = tmp_path / "config.toml"
    path.write_text(body, encoding="utf-8")
    return path


def test_defaults_applied_and_paths_resolved(tmp_path: Path) -> None:
    config = load_config(write(tmp_path, MINIMAL))

    assert config.base_url == "https://muse.ai", "dấu / cuối phải bị cắt"
    assert config.sessions_dir == tmp_path / "sessions"
    assert config.quota.per_day == 2
    assert config.network.proxy is None
    assert config.client.humanize is True
    assert config.client.geoip is False
    assert config.runner.concurrency == 4


def test_full_config_parsed(tmp_path: Path) -> None:
    config = load_config(write(tmp_path, FULL))

    assert config.quota.reset_hour == 7
    assert config.quota.timezone == "Asia/Ho_Chi_Minh"
    assert config.network.proxy == "http://127.0.0.1:8080"
    assert config.network.verify_tls is False
    assert config.client.mode == "real"
    assert config.client.headless is False
    assert config.client.humanize is False
    assert config.client.geoip is True
    assert config.runner.concurrency == 8


def test_network_proxy_is_normalized_and_never_echoed_when_invalid() -> None:
    from muse.config import ConfigError, NetworkConfig

    assert (
        NetworkConfig(proxy="HTTP://u:p@Proxy.Example:08080/").proxy
        == "http://u:p@proxy.example:8080"
    )
    with pytest.raises(ConfigError) as error:
        NetworkConfig(proxy="http://user:ab/cdSecret@proxy.example:8080")
    assert "cdSecret" not in str(error.value)


def test_absolute_paths_kept(tmp_path: Path) -> None:
    absolute = (tmp_path / "elsewhere").as_posix()
    config = load_config(write(tmp_path, f'[paths]\nsessions_dir = "{absolute}"\n'))

    assert config.sessions_dir == Path(absolute)


@pytest.mark.parametrize(
    ("body", "match"),
    [
        ('[network]\nproxy = "127.0.0.1:8080"\n', "scheme"),
        ("[network]\ntimeout = 0\n", "timeout"),
        ("[runner]\nconcurrency = 0\n", "concurrency"),
        ("[runner]\npoll_interval = 10.0\npoll_timeout = 5.0\n", "poll_timeout"),
        ("[runner]\nmax_retries = -1\n", "max_retries"),
        ('[client]\nmode = "unknown"\n', "client.mode"),
        ("[quota]\nper_day = 0\n", "quota"),
        ("[quota]\nreset_hour = 99\n", "quota"),
        ('[quota]\ntimezone = "Mars/Olympus"\n', "timezone"),
        ("[runner]\nkhong_ton_tai = 1\n", "khoá không hợp lệ"),
        ("paths = 5\n", "phải là bảng"),
    ],
)
def test_invalid_config_rejected(tmp_path: Path, body: str, match: str) -> None:
    with pytest.raises(ConfigError, match=match):
        load_config(write(tmp_path, body))


def test_browser_client_mode_is_available_as_explicit_fallback(tmp_path: Path) -> None:
    config = load_config(write(tmp_path, '[client]\nmode = "browser"\nheadless = true\n'))

    assert config.client.mode == "browser"
    assert config.client.headless is True


def test_broken_toml_and_missing_file(tmp_path: Path) -> None:
    with pytest.raises(ConfigError):
        load_config(write(tmp_path, "khong [ phai toml"))
    with pytest.raises(ConfigError):
        load_config(tmp_path / "khong-ton-tai.toml")


def test_parse_config_accepts_plain_dict(tmp_path: Path) -> None:
    config = parse_config({"paths": {"output_dir": "out"}}, tmp_path)

    assert config.output_dir == tmp_path / "out"


def test_saved_config_reloads_identically(tmp_path: Path) -> None:
    """Lưu rồi nạp lại phải ra đúng cấu hình cũ — không thì UI sẽ âm thầm mất setting."""
    original = load_config(write(tmp_path, FULL))
    target = tmp_path / "config.toml"

    save_config(original, target)

    assert load_config(target) == original


def test_save_config_without_proxy_roundtrips(tmp_path: Path) -> None:
    original = load_config(write(tmp_path, MINIMAL))
    target = tmp_path / "out.toml"

    save_config(original, target)
    reloaded = load_config(target)

    assert reloaded.network.proxy is None
    assert reloaded == original


def test_saved_windows_paths_survive_backslashes(tmp_path: Path) -> None:
    config = parse_config({"paths": {"sessions_dir": "sessions", "output_dir": "output"}}, tmp_path)
    target = tmp_path / "config.toml"

    save_config(config, target)

    assert "\\\\" not in target.read_text(encoding="utf-8")
    assert load_config(target).sessions_dir == config.sessions_dir


def test_save_config_rejects_invalid_before_writing(tmp_path: Path) -> None:
    target = tmp_path / "config.toml"
    target.write_text("giu nguyen", encoding="utf-8")
    broken = replace(load_config(write(tmp_path, MINIMAL)), base_url='co "dau" nhay')

    save_config(broken, target)

    assert load_config(target).base_url == 'co "dau" nhay', "dấu nháy phải được escape đúng"


def test_session_api_refresh_minutes_defaults_and_roundtrips(tmp_path: Path) -> None:
    assert load_config(write(tmp_path, MINIMAL)).session_api.refresh_minutes == 60

    config = load_config(write(tmp_path, MINIMAL + "\n[session_api]\nrefresh_minutes = 0\n"))
    target = tmp_path / "saved.toml"
    save_config(config, target)

    assert config.session_api.refresh_minutes == 0
    assert load_config(target).session_api.refresh_minutes == 0


def test_muse_message_templates_default_validate_and_roundtrip(tmp_path: Path) -> None:
    default = load_config(write(tmp_path, MINIMAL)).muse
    assert "{prompt}" in default.video_template and default.max_nudges == 2

    config = load_config(write(
        tmp_path,
        MINIMAL + '\n[muse]\nvideo_template = "Video {duration}s {ratio}: {prompt}"\nmax_nudges = 0\n',
    ))
    target = tmp_path / "saved.toml"
    save_config(config, target)

    reloaded = load_config(target).muse
    assert reloaded.video_template == "Video {duration}s {ratio}: {prompt}"
    assert reloaded.max_nudges == 0
    with pytest.raises(ConfigError, match="prompt"):
        load_config(write(tmp_path, MINIMAL + '\n[muse]\nvideo_template = "chỉ {ratio}"\n'))
    with pytest.raises(ConfigError, match="trường lạ"):
        load_config(write(tmp_path, MINIMAL + '\n[muse]\nvideo_template = "{prompt} {model}"\n'))
    with pytest.raises(ConfigError, match="max_nudges"):
        load_config(write(tmp_path, MINIMAL + "\n[muse]\nmax_nudges = 99\n"))
