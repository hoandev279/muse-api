from __future__ import annotations

import os
from pathlib import Path

import httpx
import pytest

from muse.config import ConfigError, SessionApiConfig
from muse.session_api import _trust_env, sync_sessions_from_api
from muse.session_store import load_directory

API_URL = "http://localhost:8090/api/muse/sessions/next"


def _api_body(uid: str, proxy: str = "http://U:pw@proxy.example.net:8815/") -> dict:
    # Cùng cấu trúc với /api/muse/sessions/next; giá trị giả.
    return {
        "success": True,
        "data": {
            "provider_account_key": "1234567890",
            "cookie_header": f"hatch_sess=s-{uid}; hatch_native_auth_device=u-{uid}; hatch_native_auth_device=t-{uid}",
            "user_agent": "Mozilla/5.0 Chrome/152.0.0.0",
            "proxy": proxy,
        },
    }


def _transport(responses: list[httpx.Response], seen: list[httpx.Request]):
    def handler(request: httpx.Request) -> httpx.Response:
        seen.append(request)
        return responses.pop(0)

    return httpx.MockTransport(handler)


def test_sync_saves_api_session_with_proxy_and_user_agent(tmp_path: Path) -> None:
    seen: list[httpx.Request] = []
    api = SessionApiConfig(url=API_URL, api_key="test-key")

    result = sync_sessions_from_api(
        api,
        tmp_path,
        transport=_transport([httpx.Response(200, json=_api_body("a"))], seen),
    )

    assert result.failures == ()
    assert len(result.sessions) == 1
    assert seen[0].headers["X-API-Key"] == "test-key"
    sessions, failures = load_directory(tmp_path)
    assert failures == ()
    assert sessions[0].proxy == "http://U:pw@proxy.example.net:8815"
    assert sessions[0].user_agent == "Mozilla/5.0 Chrome/152.0.0.0"


def test_sync_calls_count_times_and_overwrites_same_account(tmp_path: Path) -> None:
    seen: list[httpx.Request] = []
    api = SessionApiConfig(url=API_URL, api_key="k", count=3)
    responses = [
        httpx.Response(200, json=_api_body("a")),
        httpx.Response(200, json=_api_body("b")),
        httpx.Response(200, json=_api_body("a", proxy="http://new.example.net:9000")),
    ]

    result = sync_sessions_from_api(api, tmp_path, transport=_transport(responses, seen))

    assert len(seen) == 3
    assert len(result.sessions) == 2
    sessions, _ = load_directory(tmp_path)
    assert len(sessions) == 2
    assert len(list(tmp_path.glob("*.json"))) == 2
    assert "http://new.example.net:9000" in {s.proxy for s in sessions}


def test_sync_stops_on_rejected_key_and_keeps_existing_files(tmp_path: Path) -> None:
    seen: list[httpx.Request] = []
    api = SessionApiConfig(url=API_URL, api_key="bad", count=5)
    responses = [httpx.Response(401, json={"success": False})] * 5

    result = sync_sessions_from_api(api, tmp_path, transport=_transport(responses, seen))

    assert len(seen) == 1
    assert result.sessions == ()
    assert "từ chối key" in result.failures[0]


def test_sync_stops_when_api_reports_failure(tmp_path: Path) -> None:
    seen: list[httpx.Request] = []
    api = SessionApiConfig(url=API_URL, api_key="k", count=3)
    responses = [
        httpx.Response(200, json={"success": False, "error": "no session available"})
    ] * 3

    result = sync_sessions_from_api(api, tmp_path, transport=_transport(responses, seen))

    assert len(seen) == 1
    assert result.sessions == ()
    assert "no session available" in result.failures[0]


def test_sync_skips_lease_without_cookie_and_continues(tmp_path: Path) -> None:
    seen: list[httpx.Request] = []
    api = SessionApiConfig(url=API_URL, api_key="k", count=2)
    responses = [
        httpx.Response(200, json={"success": True, "data": {}}),
        httpx.Response(200, json=_api_body("a")),
    ]

    result = sync_sessions_from_api(api, tmp_path, transport=_transport(responses, seen))

    assert len(seen) == 2
    assert len(result.sessions) == 1
    assert "cookie_header" in result.failures[0]


@pytest.mark.parametrize("status", [404, 429, 502])
def test_sync_stops_after_exhausted_or_failing_api(tmp_path: Path, status: int) -> None:
    seen: list[httpx.Request] = []
    api = SessionApiConfig(url=API_URL, api_key="k", count=20)
    responses = [httpx.Response(status, text="nope")] * 20

    result = sync_sessions_from_api(api, tmp_path, transport=_transport(responses, seen))

    assert len(seen) == 1
    assert str(status) in result.failures[0]


def test_sync_never_echoes_an_unusable_api_key(tmp_path: Path, monkeypatch) -> None:
    monkeypatch.setenv("MUSE_SESSION_API_KEY", "sécret-key")
    seen: list[httpx.Request] = []

    result = sync_sessions_from_api(
        SessionApiConfig(url=API_URL), tmp_path, transport=_transport([], seen)
    )

    assert seen == []
    assert len(result.failures) == 1
    assert "sécret" not in result.failures[0]
    assert "không hợp lệ" in result.failures[0]


def test_sync_masks_a_short_key_echoed_by_the_server(tmp_path: Path) -> None:
    api = SessionApiConfig(url=API_URL, api_key="muse123")
    responses = [
        httpx.Response(200, json={"success": False, "error": "invalid api key muse123"})
    ]

    result = sync_sessions_from_api(api, tmp_path, transport=_transport(responses, []))

    assert "muse123" not in result.failures[0]
    assert "invalid api key ***" in result.failures[0]


def test_sync_keeps_mtime_when_only_non_auth_cookies_rotate(tmp_path: Path) -> None:
    def body(extra: str) -> dict:
        data = _api_body("a")
        data["data"]["cookie_header"] += f"; ttwid={extra}"
        return data

    api = SessionApiConfig(url=API_URL, api_key="k")
    sync_sessions_from_api(
        api, tmp_path, transport=_transport([httpx.Response(200, json=body("one"))], [])
    )
    (saved,) = tmp_path.glob("*.json")
    os.utime(saved, (1_000_000_000, 1_000_000_000))

    sync_sessions_from_api(
        api, tmp_path, transport=_transport([httpx.Response(200, json=body("two"))], [])
    )

    # Fresh tracking cookies are stored, but the account is not "re-logged in".
    assert "two" in saved.read_text(encoding="utf-8")
    assert saved.stat().st_mtime == 1_000_000_000


def test_sync_does_not_touch_an_unchanged_session_file(tmp_path: Path) -> None:
    api = SessionApiConfig(url=API_URL, api_key="k")
    sync_sessions_from_api(
        api, tmp_path, transport=_transport([httpx.Response(200, json=_api_body("a"))], [])
    )
    (saved,) = tmp_path.glob("*.json")
    # An old mtime stands in for "account was BLOCKED after this file was written".
    os.utime(saved, (1_000_000_000, 1_000_000_000))

    result = sync_sessions_from_api(
        api, tmp_path, transport=_transport([httpx.Response(200, json=_api_body("a"))], [])
    )

    assert len(result.sessions) == 1
    assert saved.stat().st_mtime == 1_000_000_000


def test_sync_bypasses_system_proxy_only_for_local_api() -> None:
    assert _trust_env("http://localhost:8090/api/muse/sessions/next") is False
    assert _trust_env("http://127.0.0.1:8090/x") is False
    assert _trust_env("http://[::1]:8090/x") is False
    assert _trust_env("https://sessions.example.com/next") is True


def test_sync_without_key_does_not_call_api(tmp_path: Path, monkeypatch) -> None:
    monkeypatch.delenv("MUSE_SESSION_API_KEY", raising=False)
    seen: list[httpx.Request] = []

    result = sync_sessions_from_api(
        SessionApiConfig(url=API_URL),
        tmp_path,
        transport=_transport([], seen),
    )

    assert seen == []
    assert "API key" in result.failures[0]


def test_api_key_can_come_from_environment(monkeypatch) -> None:
    monkeypatch.setenv("MUSE_SESSION_API_KEY", "from-env")

    assert SessionApiConfig(url=API_URL).resolved_api_key() == "from-env"
    assert SessionApiConfig(url=API_URL, api_key="cfg").resolved_api_key() == "cfg"


def test_disabled_api_does_nothing(tmp_path: Path) -> None:
    result = sync_sessions_from_api(SessionApiConfig(), tmp_path)

    assert result.sessions == () and result.failures == ()


@pytest.mark.parametrize(
    "kwargs",
    [
        {"url": "localhost:8090"},
        {"url": "http://localhost:8090:8090/api/muse/sessions/next"},
        {"url": "http://localhost:809O/api/muse/sessions/next"},
        {"api_key": "kéy"},
        {"api_key": "key​"},
        {"api_key": 12345678},
        {"url": 8090},
        {"count": 0},
        {"count": True},
        {"timeout": 0},
        {"refresh_minutes": 3},
        {"refresh_minutes": 2000},
        {"refresh_minutes": True},
        {"refresh_minutes": 1.5},
    ],
)
def test_session_api_config_validation(kwargs) -> None:
    with pytest.raises(ConfigError) as error:
        SessionApiConfig(**kwargs)

    assert "kéy" not in str(error.value)


def test_session_api_config_treats_blank_values_as_unset() -> None:
    api = SessionApiConfig(url="  ", api_key=" ")

    assert api.enabled is False
    assert api.url is None and api.api_key is None
    assert SessionApiConfig(url=API_URL, api_key=" k ").resolved_api_key() == "k"
