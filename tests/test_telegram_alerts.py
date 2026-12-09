from __future__ import annotations

import json
from datetime import datetime
from pathlib import Path

import pytest

from muse.accounts import AccountPool, QuotaPolicy
from muse.client import ClientError, MockBehavior, MockClient
from muse.config import Config, ConfigError, RunnerConfig, TelegramConfig, load_config, to_toml_text
from muse.jobs import Job
from muse.runner import Runner
from muse.telegram_alerts import UiErrorAlerts, is_ui_error
from muse.ui.state import demo_sessions

TOKEN = "123456789:" + "A" * 35
COVERED = (
    "submitted_unknown: tải file từ Muse thất bại: Element '[data-message-id=\"m1\"] "
    "button[aria-label=\"Download video\"] >> nth=0' failed visible check"
)
NO_COMPOSER = "transient: không thấy ô soạn tin của Muse (https://muse.ai/thread/new)"
LOCATOR_TIMEOUT = (
    "gửi yêu cầu cho Muse thất bại: Timeout 30000ms exceeded.\nCall log:\n"
    '  - waiting for locator("textarea").first to be visible'
)


@pytest.mark.parametrize(
    "error",
    [
        COVERED,
        NO_COMPOSER,
        LOCATOR_TIMEOUT,
        "Muse không giữ được đoạn chat mới (đang ở https://muse.ai/)",
        "submitted_unknown: đã bấm gửi nhưng không thấy tin nhắn của mình trong đoạn chat",
        "transient: Muse mới hiện 1/2 ảnh tham chiếu trong ô soạn — không gửi",
        "không đính kèm được ảnh tham chiếu lên Muse: x",
        "submitted_unknown: không thấy nút tải trong tin nhắn của Muse",
        "không đọc được nút của tin nhắn Muse: Execution context was destroyed",
    ],
)
def test_element_errors_are_ui_errors(error: str) -> None:
    assert is_ui_error(error)


@pytest.mark.parametrize(
    "error",
    [
        "gửi yêu cầu cho Muse thất bại: Timeout 60000ms exceeded.\nCall log:\n"
        '  - navigating to "https://muse.ai/thread/new", waiting until "domcontentloaded"',
        "gửi yêu cầu cho Muse thất bại: Page.goto: net::ERR_PROXY_CONNECTION_FAILED at https://muse.ai/",
        "auth_expired: session expired",
        "quota_exceeded: Muse từ chối: You've reached your daily limit",
        "submitted_unknown: Muse trả lời nhưng không gửi kết quả (đã nhắn thúc 2 lần): Bạn muốn phong cách nào?",
        "qua han cho ket qua",
        "không mở được session acc: browser closed",
    ],
)
def test_network_quota_and_agent_errors_are_not_ui_errors(error: str) -> None:
    assert not is_ui_error(error)


class Recorder:
    def __init__(self, *, fail: Exception | None = None) -> None:
        self.sent: list[tuple[str, str, str]] = []
        self.fail = fail

    async def __call__(self, token: str, chat_id: str, text: str) -> None:
        if self.fail is not None:
            raise self.fail
        self.sent.append((token, chat_id, text))


def make_alerts(
    settings: TelegramConfig, sender: Recorder, logs: list[str], clock: list[float]
) -> UiErrorAlerts:
    return UiErrorAlerts(lambda: settings, log=logs.append, send=sender, clock=lambda: clock[0])


async def test_alerts_once_after_the_streak_then_waits_before_repeating() -> None:
    settings = TelegramConfig(bot_token=TOKEN, chat_id="42", ui_error_streak=3, repeat_minutes=30)
    sender, logs, clock = Recorder(), [], [0.0]
    alerts = make_alerts(settings, sender, logs, clock)

    for _ in range(2):
        alerts.record("Máy chủ", COVERED)
    await alerts.drain()
    assert sender.sent == []

    alerts.record("Máy chủ", COVERED)
    alerts.record("PC-B", NO_COMPOSER)
    await alerts.drain()
    assert len(sender.sent) == 1
    token, chat_id, text = sender.sent[0]
    assert (token, chat_id) == (TOKEN, "42")
    assert "Máy chủ 3 lần" in text and "failed visible check" in text
    assert text.startswith("⚠️ Muse")

    # Còn trong 30 phút: không nhắn thêm dù máy khác cũng lỗi.
    for _ in range(5):
        alerts.record("PC-B", NO_COMPOSER)
    await alerts.drain()
    assert len(sender.sent) == 1

    clock[0] = 30 * 60
    alerts.record("PC-B", NO_COMPOSER)
    await alerts.drain()
    assert len(sender.sent) == 2
    assert "PC-B 7 lần, Máy chủ 3 lần" in sender.sent[1][2]


async def test_only_a_finished_job_resets_its_machine_and_other_errors_are_ignored() -> None:
    settings = TelegramConfig(bot_token=TOKEN, chat_id="42", ui_error_streak=3)
    sender, logs, clock = Recorder(), [], [0.0]
    alerts = make_alerts(settings, sender, logs, clock)

    alerts.record("Máy chủ", COVERED)
    alerts.record("Máy chủ", COVERED)
    alerts.record("PC-B", None)  # máy khác xong job: không đụng máy chủ
    alerts.record("Máy chủ", "auth_expired: session expired")  # không tính, không xoá
    assert alerts.streaks() == {"Máy chủ": 2}
    alerts.record("Máy chủ", None)
    alerts.record("Máy chủ", COVERED)
    alerts.record("Máy chủ", COVERED)
    await alerts.drain()
    assert sender.sent == [] and logs == []

    alerts.record("Máy chủ", COVERED)
    await alerts.drain()
    assert len(sender.sent) == 1


async def test_without_telegram_settings_the_alert_is_only_logged() -> None:
    sender, logs, clock = Recorder(), [], [0.0]
    alerts = make_alerts(TelegramConfig(ui_error_streak=2), sender, logs, clock)

    alerts.record("Máy chủ", COVERED)
    alerts.record("Máy chủ", COVERED)
    await alerts.drain()

    assert sender.sent == []
    assert len(logs) == 1 and "Máy chủ 2 lần" in logs[0]


async def test_send_failure_is_logged_without_the_token() -> None:
    settings = TelegramConfig(bot_token=TOKEN, chat_id="42", ui_error_streak=2)
    sender = Recorder(
        fail=RuntimeError(f"Client error for url https://api.telegram.org/bot{TOKEN}/x")
    )
    logs: list[str] = []
    alerts = make_alerts(settings, sender, logs, [0.0])

    alerts.record("Máy chủ", COVERED)
    alerts.record("Máy chủ", COVERED)
    await alerts.drain()

    assert TOKEN not in "\n".join(logs)
    assert "Không gửi được tin Telegram" in logs[-1]


def test_record_outside_an_event_loop_only_logs() -> None:
    settings = TelegramConfig(bot_token=TOKEN, chat_id="42", ui_error_streak=2)
    sender, logs = Recorder(), []
    alerts = make_alerts(settings, sender, logs, [0.0])

    alerts.record("Máy chủ", COVERED)
    alerts.record("Máy chủ", COVERED)

    assert len(logs) == 1 and sender.sent == []


# ---- cấu hình ---------------------------------------------------------------------


def test_telegram_config_validates_and_round_trips(tmp_path: Path, monkeypatch) -> None:
    monkeypatch.delenv("MUSE_TELEGRAM_BOT_TOKEN", raising=False)
    assert TelegramConfig().enabled is False
    assert TelegramConfig(chat_id=-100123).chat_id == "-100123"
    for bad in ({"bot_token": "x"}, {"chat_id": "abc"}, {"ui_error_streak": 1}, {"repeat_minutes": 2}):
        with pytest.raises(ConfigError):
            TelegramConfig(**bad)
    monkeypatch.setenv("MUSE_TELEGRAM_BOT_TOKEN", TOKEN)
    assert TelegramConfig(chat_id="@kenh_muse").enabled is True

    config = Config(tmp_path / "s", tmp_path / "o", telegram=TelegramConfig(bot_token=TOKEN, chat_id="42", ui_error_streak=7))
    path = tmp_path / "config.toml"
    path.write_text(to_toml_text(config, tmp_path), encoding="utf-8")
    loaded = load_config(path).telegram
    assert (loaded.bot_token, loaded.chat_id, loaded.ui_error_streak, loaded.repeat_minutes) == (TOKEN, "42", 7, 30)
    # Chưa cấu hình thì mục [telegram] chỉ có dòng ghi chú cho token/chat_id.
    text = to_toml_text(Config(tmp_path / "s", tmp_path / "o"), tmp_path)
    assert "[telegram]" in text and "# bot_token" in text and "# chat_id" in text


# ---- runner báo từng lượt chạy -----------------------------------------------------


class _DownloadBreaks(MockClient):
    """Gửi được, nhưng bước tải hỏng như khi Muse đổi nút tải."""

    async def download(self, session, url, dest):  # noqa: ANN001
        raise ClientError("không thấy nút tải trong tin nhắn của Muse", status_code=502)


async def test_runner_reports_each_attempt_with_its_machine(tmp_path: Path) -> None:
    seen: list[tuple[str, str | None]] = []
    behaviour = MockBehavior(submit_delay=0, poll_delay=0, polls_until_done=1)
    pool = AccountPool(demo_sessions(1), QuotaPolicy(per_day=10))
    config = RunnerConfig(concurrency=1, poll_interval=0.01, poll_timeout=5, max_retries=0)
    ok = Runner(pool, MockClient(behaviour), config, tmp_path, on_attempt=lambda m, e: seen.append((m, e)))
    await ok.run((Job(index=1, prompt="mèo"),))
    assert seen == [("Máy chủ", None)], "job xong trọn = báo None (đặt lại bộ đếm)"

    seen.clear()
    broken = Runner(pool, _DownloadBreaks(behaviour), config, tmp_path, on_attempt=lambda m, e: seen.append((m, e)))
    await broken.run((Job(index=2, prompt="chó"),))
    assert len(seen) == 1 and seen[0][0] == "Máy chủ"
    assert seen[0][1] is not None and is_ui_error(seen[0][1]), "lỗi bước tải vẫn được đếm"


# ---- tab Cấu hình -------------------------------------------------------------------


async def test_settings_page_edits_telegram_and_probes_it(tmp_path: Path, monkeypatch) -> None:
    from tests.test_web_api import UI, Harness

    monkeypatch.delenv("MUSE_TELEGRAM_BOT_TOKEN", raising=False)
    harness = Harness(tmp_path)
    sent: list[tuple[str, str, str]] = []

    async def fake_send(token: str, chat_id: str, text: str) -> None:
        sent.append((token, chat_id, text))

    async def fake_chats(token: str) -> dict[str, str]:
        return {"42": "Hoan (private)"}

    monkeypatch.setattr("muse.web.settings_api.send_telegram", fake_send)
    monkeypatch.setattr("muse.web.settings_api.recent_chats", fake_chats)
    async with harness.client() as client:
        await harness.login(client)
        data = (await client.get("/ui-api/settings")).json()
        assert data["telegram"]["enabled"] is False and data["secrets"]["telegram_bot_token"] == ""

        no_token = await client.post("/ui-api/settings/telegram/chats", json={}, headers=UI)
        assert no_token.status_code == 422
        chats = (await client.post("/ui-api/settings/telegram/chats", json={"bot_token": TOKEN}, headers=UI)).json()
        assert chats == {"chats": [{"id": "42", "name": "Hoan (private)"}]}

        values = {**data["values"], "save": False, "telegram_bot_token": TOKEN, "telegram_chat_id": "42", "telegram_streak": 4}
        saved = await client.put("/ui-api/settings", json=values, headers=UI)
        assert saved.status_code == 200, saved.text
        assert harness.context.config.telegram.enabled and harness.context.config.telegram.ui_error_streak == 4
        again = (await client.get("/ui-api/settings")).json()
        assert TOKEN not in json.dumps(again), "không bao giờ trả token ra trang"
        assert again["secrets"]["telegram_bot_token"].startswith("••••") and again["telegram"]["enabled"]

        tested = await client.post("/ui-api/settings/telegram/test", json={}, headers=UI)
        assert tested.status_code == 200 and sent == [(TOKEN, "42", sent[0][2])] and "Muse" in sent[0][2]

        # Lưu thẻ khác (token None) giữ token; gửi "" là xoá.
        keep = {**again["values"], "save": False}
        assert (await client.put("/ui-api/settings", json=keep, headers=UI)).status_code == 200
        assert harness.context.config.telegram.bot_token == TOKEN
        cleared = {**again["values"], "save": False, "telegram_bot_token": ""}
        assert (await client.put("/ui-api/settings", json=cleared, headers=UI)).status_code == 200
        assert harness.context.config.telegram.bot_token is None

        bad = await client.put("/ui-api/settings", json={**keep, "telegram_chat_id": "abc"}, headers=UI)
        assert bad.status_code == 422 and "chat_id" in bad.json()["detail"]


def test_alert_text_mentions_recovery_and_time() -> None:
    from muse.telegram_alerts import _alert_text

    text = _alert_text("Máy chủ", "x" * 900, {"Máy chủ": 5})
    assert "recover_thread" in text and "Máy chủ 5 lần" in text
    assert len(text) < 1200 and f"{datetime.now().astimezone():%d/%m}" in text
