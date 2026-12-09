"""Client Muse trên trang GIẢ: gửi → chờ → nhắn thúc → tải, không mở trình duyệt thật."""

from __future__ import annotations

import base64
import uuid
from contextlib import asynccontextmanager
from pathlib import Path
from typing import Any

import pytest

import muse.muse_client as mc
from muse.client import ClientError, ProgressStage, SubmitResult
from muse.errors import Outcome, classify
from muse.jobs import MUSE_IMAGE_MODEL, Job, MediaKind
from muse.muse_client import (
    CloakMuseClient,
    ThreadState,
    _AccountRuntime,
    build_storage_state,
    composer_prompt,
    internal_url,
    parse_internal_url,
    thread_id_of,
    validate_browser_job,
)
from muse.session_store import Session

THREAD = "https://muse.ai/thread/5e747d33-bdbf-4ebf-9e28-e9c04e1ecae2"
MP4 = b"\x00\x00\x00\x20ftypisom" + b"\x00" * 64


def session(account: str = "acc-1") -> Session:
    return Session(account=account, cookies={"hatch_sess": "x"}, local_storage={}, source=Path("a.json"))


def msg(id: str, role: str, text: str = "", *, videos: int = 0, images: int = 0, dl: int = 0) -> dict:
    return {"id": id, "role": role, "text": text, "videos": videos, "images": images, "dl": dl}


def state(url: str, msgs: list[dict], *, busy: bool = False, composer: bool = True) -> dict:
    return {"url": url, "busy": busy, "composer": composer, "msgs": msgs}


class Clock:
    def __init__(self) -> None:
        self.now = 1000.0

    def __call__(self) -> float:
        return self.now


class FakeDownload:
    def __init__(self, data: bytes, name: str) -> None:
        self.data = data
        self.suggested_filename = name

    async def save_as(self, path: str) -> None:
        Path(path).write_bytes(self.data)


class FakeLocator:
    def __init__(self, page: FakePage, selector: str, items: list[Any] | None = None) -> None:
        self.page = page
        self.selector = selector
        self.items = items

    @property
    def first(self) -> FakeLocator:
        return self

    def nth(self, index: int) -> FakeLocator:
        return FakeLocator(self.page, self.selector, [self._items()[index]])

    def _items(self) -> list[Any]:
        if self.items is not None:
            return self.items
        if '[data-message-id' in self.selector and 'button[aria-label' in self.selector:
            return self.page.buttons_for(self.selector)
        return [self.selector]

    def locator(self, selector: str) -> FakeLocator:
        return FakeLocator(self.page, f"{self.selector} {selector}")

    async def count(self) -> int:
        if self.selector in {mc.SEL_SEND}:
            return 1 if self.page.has_send else 0
        return len(self._items())

    async def click(self, **_: Any) -> None:
        target = self._items()[0]
        self.page.clicks.append(target if isinstance(target, str) else target["label"])
        if isinstance(target, dict) and target.get("on_click"):
            target["on_click"]()
        elif self.selector == mc.SEL_SEND or target == mc.SEL_SEND:
            self.page.on_send()

    async def get_attribute(self, name: str) -> str | None:
        target = self._items()[0]
        return target["label"] if isinstance(target, dict) and name == "aria-label" else None

    async def wait_for(self, **_: Any) -> None:
        return None

    async def input_value(self) -> str:
        return self.page.composer

    async def set_input_files(self, files: list[str]) -> None:
        self.page.uploaded.extend(files)

    async def screenshot(self, path: str) -> None:
        Path(path).write_bytes(b"\x89PNG thumb")


class FakeKeyboard:
    def __init__(self, page: FakePage) -> None:
        self.page = page

    async def type(self, text: str, **_: Any) -> None:
        self.page.typed.append(text)
        self.page.keyed.append(text)
        self.page.composer += text

    async def insert_text(self, text: str) -> None:
        self.page.typed.append(text)
        self.page.pasted.append(text)
        if not self.page.paste_ignored:
            self.page.composer += text

    async def press(self, key: str) -> None:
        self.page.pressed.append(key)
        if key == "Backspace":
            self.page.composer = ""
        if key == "Enter":
            self.page.on_send()


class FakePage:
    """Trang Muse giả: `states` là chuỗi trạng thái trả về cho mỗi lần đọc đoạn chat."""

    def __init__(self, states: list[dict], *, has_send: bool = True, logged_out: bool = False) -> None:
        self.states = list(states)
        self.url = "about:blank"
        self.has_send = has_send
        self.logged_out = logged_out
        self.keyboard = FakeKeyboard(self)
        # typed: mọi chữ đưa vào ô soạn; pasted / keyed: theo cách đưa vào (dán / gõ phím).
        self.typed: list[str] = []
        self.pasted: list[str] = []
        self.keyed: list[str] = []
        self.composer = ""
        self.paste_ignored = False
        self.pressed: list[str] = []
        self.clicks: list[str] = []
        self.sent = 0
        self.uploaded: list[str] = []
        self.downloads: list[FakeDownload] = []
        self.message_buttons: dict[str, list[dict]] = {}
        self.preview_limit = 99  # số ảnh xem trước tối đa Muse hiện (giả lập tải ảnh hỏng)
        self.closed = False

    # Đọc trạng thái: dùng hết chuỗi thì giữ trạng thái cuối.
    async def evaluate(self, script: str, arg: Any = None) -> Any:
        if script == mc.LOGIN_PROBE_JS:
            return self.logged_out
        if script == mc.ATTACHMENT_PREVIEWS_JS:
            return min(len(self.uploaded), self.preview_limit)
        if script == mc.MESSAGE_BUTTON_LABELS_JS:
            return [button["label"] for button in self.message_buttons.get(arg, [])]
        current = self.states[0] if len(self.states) == 1 else self.states.pop(0)
        self.url = current.get("url", self.url)
        return current

    async def goto(self, url: str, **_: Any) -> None:
        self.url = url

    async def wait_for_url(self, *_: Any, **__: Any) -> None:
        return None

    def locator(self, selector: str) -> FakeLocator:
        return FakeLocator(self, selector)

    def buttons_for(self, selector: str) -> list[dict]:
        # Chỉ chấp nhận đúng dạng mà CloakBrowser bấm được: MỘT selector CSS, không lồng ">>".
        assert ">>" not in selector, "CloakBrowser không bấm được locator lồng nhau"
        for message_id, buttons in self.message_buttons.items():
            if f'[data-message-id="{message_id}"]' in selector:
                label = selector.split('aria-label="', 1)[1].rsplit('"]', 1)[0] if 'aria-label="' in selector else None
                return [b for b in buttons if label is None or b["label"] == label]
        return []

    def on_send(self) -> None:
        self.sent += 1
        self.composer = ""

    @asynccontextmanager
    async def expect_download(self, **_: Any):
        class Info:
            pass

        info = Info()
        yield info
        info.value = _resolved(self.downloads.pop(0))

    def is_closed(self) -> bool:
        return self.closed

    async def close(self) -> None:
        self.closed = True

    def set_default_timeout(self, _: int) -> None:
        return None

    async def screenshot(self, path: str) -> None:
        Path(path).write_bytes(b"\x89PNG page")


async def _value(item: Any) -> Any:
    return item


def _resolved(item: Any):
    return _value(item)


@pytest.fixture
def clock(monkeypatch: pytest.MonkeyPatch) -> Clock:
    fake = Clock()

    async def fake_sleep(seconds: float) -> None:
        fake.now += seconds

    monkeypatch.setattr(mc, "_sleep", fake_sleep)
    return fake


def make_client(page: Any, clock: Clock, tmp_path: Path, **kwargs: Any) -> CloakMuseClient:
    # Các test lái giao diện chat dùng "dom"; test gateway truyền transport="gateway".
    kwargs.setdefault("transport", "dom")
    client = CloakMuseClient(base_url="https://muse.ai", clock=clock, failure_capture_dir=tmp_path / "errors", **kwargs)
    client._accounts["acc-1"] = _AccountRuntime(context=None, page=page)  # type: ignore[arg-type]
    return client


# ---- hàm thuần ----------------------------------------------------------------


def test_composer_prompt_spells_out_duration_and_ratio_on_one_line() -> None:
    job = Job(index=1, prompt="  chú mèo\nngồi bên cửa sổ.  ", duration=5, ratio="16:9")
    text = composer_prompt(job)
    assert "\n" not in text
    assert "5 giây" in text and "16:9" in text and "chú mèo ngồi bên cửa sổ" in text
    image = Job(index=2, prompt="hoàng hôn", kind=MediaKind.IMAGE, model=MUSE_IMAGE_MODEL, ratio="1:1")
    assert composer_prompt(image, image_template="Ảnh {ratio}: {prompt}") == "Ảnh 1:1: hoàng hôn"


def test_validate_browser_job_rejects_wrong_model_and_bad_references(tmp_path: Path) -> None:
    validate_browser_job(Job(index=1, prompt="x"))
    with pytest.raises(ClientError, match="model video"):
        validate_browser_job(Job(index=1, prompt="x", model="seedance-2.0-fast"))
    with pytest.raises(ClientError, match="model ảnh"):
        validate_browser_job(Job(index=1, prompt="x", kind=MediaKind.IMAGE))
    gif = tmp_path / "a.gif"
    gif.write_bytes(b"GIF")
    with pytest.raises(ClientError, match="JPG/PNG/WebP"):
        validate_browser_job(Job(index=1, prompt="x", references=(str(gif),)))


def test_thread_state_replies_fall_back_to_first_user_message_when_id_changed() -> None:
    raw = state(THREAD, [msg("u-real", "user", "yêu cầu"), msg("a1", "assistant", "xong", videos=1, dl=1)])
    parsed = ThreadState.from_raw(raw)
    assert [m.id for m in parsed.replies_after("u-temp")] == ["a1"]
    assert parsed.replies_after("u-real")[0].dl == 1
    assert ThreadState.from_raw(None).messages == ()


def test_internal_urls_round_trip_and_thread_id() -> None:
    url = internal_url("muse-dl", "task9", "msg-1", 2)
    assert parse_internal_url(url) == ("muse-dl", "task9", "msg-1", 2)
    assert parse_internal_url("https://x/y.mp4") is None
    assert thread_id_of(THREAD) == "5e747d33-bdbf-4ebf-9e28-e9c04e1ecae2"
    assert thread_id_of("https://muse.ai/thread/new") is None


def test_storage_state_keeps_only_muse_cookies_and_fixes_host_prefix() -> None:
    sess = Session(
        account="a", cookies={}, local_storage={"k": "v"}, source=Path("a.json"),
        cookie_records=(
            {"name": "hatch_sess", "value": "1", "domain": ".muse.ai", "httpOnly": True},
            {"name": "__Host-hatch_one_tap", "value": "2", "domain": ".muse.ai", "path": "/x"},
            {"name": "SID", "value": "3", "domain": ".google.com"},
        ),
    )
    built = build_storage_state(sess, "https://muse.ai")
    names = {c["name"]: c for c in built["cookies"]}  # type: ignore[index]
    assert set(names) == {"hatch_sess", "__Host-hatch_one_tap"}
    host = names["__Host-hatch_one_tap"]
    assert (host["domain"], host["path"], host["secure"]) == ("muse.ai", "/", True)
    assert built["origins"] == [{"origin": "https://muse.ai", "localStorage": [{"name": "k", "value": "v"}]}]  # type: ignore[index]


# ---- gửi ----------------------------------------------------------------------


async def test_submit_opens_a_new_side_chat_types_and_tracks_our_message(clock: Clock, tmp_path: Path) -> None:
    page = FakePage([
        state("https://muse.ai/thread/new", []),
        state("https://muse.ai/thread/new", []),
        state(THREAD, [msg("u1", "user", "yêu cầu")]),
    ])
    client = make_client(page, clock, tmp_path)
    stages: list[ProgressStage] = []
    client.set_progress_handler(lambda p: stages.append(p.stage))

    result = await client.submit(session(), Job(index=3, prompt="mèo nhìn mưa", duration=5, ratio="16:9"))

    assert page.typed and "mèo nhìn mưa" in page.typed[0] and "5 giây" in page.typed[0]
    assert page.sent == 1, "bấm nút Gửi đúng một lần"
    assert result.request_id == "u1"
    assert result.conversation_id == "5e747d33-bdbf-4ebf-9e28-e9c04e1ecae2"
    assert stages == [ProgressStage.ENTER_PROMPT, ProgressStage.SUBMITTED, ProgressStage.GENERATING]


async def test_submit_never_types_into_an_existing_chat(clock: Clock, tmp_path: Path) -> None:
    page = FakePage([state("https://muse.ai/", [msg("old", "user", "cũ")])])
    client = make_client(page, clock, tmp_path)

    with pytest.raises(ClientError, match="đoạn chat mới") as caught:
        await client.submit(session(), Job(index=1, prompt="x"))

    assert page.typed == [] and page.sent == 0
    assert caught.value.request_accepted is False


async def test_submit_reports_a_logged_out_cookie_as_401(clock: Clock, tmp_path: Path) -> None:
    page = FakePage([state("https://muse.ai/thread/new", [], composer=False)], logged_out=True)
    client = make_client(page, clock, tmp_path)

    with pytest.raises(ClientError) as caught:
        await client.submit(session(), Job(index=1, prompt="x"))

    assert caught.value.status_code == 401
    assert classify(caught.value.status_code, caught.value.body) == Outcome.AUTH_EXPIRED


async def test_submit_without_send_button_presses_enter(clock: Clock, tmp_path: Path) -> None:
    page = FakePage(
        [state("https://muse.ai/thread/new", []), state("https://muse.ai/thread/new", []),
         state(THREAD, [msg("u1", "user")])],
        has_send=False,
    )
    client = make_client(page, clock, tmp_path)
    await client.submit(session(), Job(index=1, prompt="x"))
    assert page.pressed == ["Enter"]


async def test_submit_pastes_the_whole_prompt_at_once(clock: Clock, tmp_path: Path) -> None:
    page = FakePage([state(NEW, []), state(NEW, []), state(THREAD, [msg("u1", "user")])])
    client = make_client(page, clock, tmp_path)
    prompt = "Cảnh mở đầu: một ngọn hải đăng trên vách đá lúc chạng vạng. " * 150

    await client.submit(session(), Job(index=1, prompt=prompt, duration=5))

    assert len(page.pasted) == 1 and page.keyed == [], "dán một lần, không gõ từng phím"
    assert "hải đăng" in page.pasted[0] and "\n" not in page.pasted[0]
    assert page.sent == 1


async def test_submit_types_when_the_composer_ignores_the_paste(clock: Clock, tmp_path: Path) -> None:
    page = FakePage([state(NEW, []), state(NEW, []), state(THREAD, [msg("u1", "user")])])
    page.paste_ignored = True
    client = make_client(page, clock, tmp_path)

    await client.submit(session(), Job(index=1, prompt="mèo nhìn mưa", duration=5))

    assert page.keyed and "mèo nhìn mưa" in page.keyed[0], "dán không ăn thì gõ như cũ"
    assert page.sent == 1


async def test_message_never_seen_after_send_counts_as_possibly_accepted(clock: Clock, tmp_path: Path) -> None:
    page = FakePage([state("https://muse.ai/thread/new", [])])
    client = make_client(page, clock, tmp_path)

    with pytest.raises(ClientError) as caught:
        await client.submit(session(), Job(index=1, prompt="x"))

    assert caught.value.request_accepted is True, "đã bấm gửi: không được tự gửi lại bằng account khác"


class FakeContext:
    """Context giả: new_page() trả lần lượt các tab dựng sẵn."""

    def __init__(self, base: FakePage, extra: list[FakePage]) -> None:
        self.pages = [base]
        self.extra = list(extra)

    async def new_page(self) -> FakePage:
        page = self.extra.pop(0)
        self.pages.append(page)
        return page


THREAD_2 = "https://muse.ai/thread/0b8e1c1e-1111-4222-8333-000000000002"
NEW = "https://muse.ai/thread/new"


async def test_two_jobs_on_one_account_each_get_their_own_tab(clock: Clock, tmp_path: Path) -> None:
    first = FakePage([state(NEW, []), state(NEW, []), state(THREAD, [msg("u1", "user")])])
    second = FakePage([state(NEW, []), state(NEW, []), state(THREAD_2, [msg("u2", "user")])])
    client = make_client(first, clock, tmp_path)
    client._accounts["acc-1"].context = FakeContext(first, [second])  # type: ignore[assignment]

    one = await client.submit(session(), Job(index=1, prompt="mèo"))
    two = await client.submit(session(), Job(index=2, prompt="chó"))

    assert first.sent == 1 and second.sent == 1, "mỗi job gửi trong tab của mình"
    assert "mèo" in first.typed[0] and "chó" in second.typed[0]
    assert (one.conversation_id, two.conversation_id) == (thread_id_of(THREAD), thread_id_of(THREAD_2))
    assert await client._task_page(session(), client._tasks[two.task_id]) is second
    assert await client._task_page(session(), client._tasks[one.task_id]) is first


async def test_failed_submit_gives_its_extra_tab_back(clock: Clock, tmp_path: Path) -> None:
    first = FakePage([state(NEW, []), state(NEW, []), state(THREAD, [msg("u1", "user")])])
    broken = FakePage([state("https://muse.ai/", [msg("old", "user", "cũ")])])
    spare = FakePage([state(NEW, []), state(NEW, []), state(THREAD_2, [msg("u3", "user")])])
    client = make_client(first, clock, tmp_path)
    client._accounts["acc-1"].context = FakeContext(first, [broken, spare])  # type: ignore[assignment]

    await client.submit(session(), Job(index=1, prompt="a"))
    with pytest.raises(ClientError) as caught:
        await client.submit(session(), Job(index=2, prompt="b"))

    assert caught.value.request_accepted is False and broken.sent == 0
    assert broken.closed, "tab phụ của lượt gửi hỏng được đóng"
    assert client._accounts["acc-1"].claimed == [first]
    await client.submit(session(), Job(index=3, prompt="c"))
    assert spare.sent == 1


async def test_ending_one_job_keeps_the_window_until_the_last_job_on_the_account(
    clock: Clock, tmp_path: Path
) -> None:
    first = FakePage([state(NEW, []), state(NEW, []), state(THREAD, [msg("u1", "user")])])
    second = FakePage([state(NEW, []), state(NEW, []), state(THREAD_2, [msg("u2", "user")])])
    client = make_client(first, clock, tmp_path)
    client._accounts["acc-1"].context = FakeContext(first, [second])  # type: ignore[assignment]
    one = await client.submit(session(), Job(index=1, prompt="mèo"))
    two = await client.submit(session(), Job(index=2, prompt="chó"))

    await client.end_job(session(), 2, two.task_id)
    assert second.closed, "tab phụ của job xong được đóng"
    assert "acc-1" in client._accounts and one.task_id in client._tasks, "job kia vẫn chạy trong cửa sổ"
    assert not first.closed

    await client.end_job(session(), 1, one.task_id)
    assert "acc-1" not in client._accounts, "job cuối xong thì đóng cửa sổ account"
    assert client._tasks == {}


# ---- chờ kết quả ----------------------------------------------------------------


def _task(client: CloakMuseClient, clock: Clock, kind: MediaKind = MediaKind.VIDEO) -> str:
    client._tasks["t1"] = mc._MuseTask(account="acc-1", kind=kind, thread_url=THREAD, message_id="u1",
                                       job_index=1, sent_at=clock.now, page=client._accounts["acc-1"].page)
    return "t1"


async def test_poll_waits_until_the_agent_is_quiet_then_returns_the_last_video(clock: Clock, tmp_path: Path) -> None:
    video_a = msg("v-a", "assistant", "", videos=1, dl=1)
    video_b = msg("v-b", "assistant", "", videos=1, dl=1)
    page = FakePage([
        state(THREAD, [msg("u1", "user"), msg("a0", "assistant", "đang làm")], busy=True),
        state(THREAD, [msg("u1", "user"), video_a, video_b, msg("a2", "assistant", "Xong rồi")]),
    ])
    client = make_client(page, clock, tmp_path)
    task_id = _task(client, clock)

    assert (await client.poll(session(), task_id)).done is False, "đang bận"
    clock.now += 5
    assert (await client.poll(session(), task_id)).done is False, "vừa hết bận: chờ yên thêm"
    clock.now += mc.IDLE_CONFIRM_SECONDS
    result = await client.poll(session(), task_id)

    assert result.done is True
    assert parse_internal_url(result.video_url or "")[2] == "v-b", "lấy bản video CUỐI agent chốt"
    assert parse_internal_url(result.thumbnail_url or "")[0] == "muse-thumb"
    assert [parse_internal_url(u)[2] for u in result.fallback_video_urls] == ["v-a"]


async def test_poll_nudges_when_the_agent_answers_without_video_then_gives_up(clock: Clock, tmp_path: Path) -> None:
    page = FakePage([state(THREAD, [msg("u1", "user"), msg("a1", "assistant", "Bạn muốn góc quay nào?")])])
    client = make_client(page, clock, tmp_path, max_nudges=1)
    task_id = _task(client, clock)

    clock.now += 1
    assert (await client.poll(session(), task_id)).done is False
    clock.now += mc.START_GRACE_SECONDS + mc.IDLE_CONFIRM_SECONDS
    nudged = await client.poll(session(), task_id)
    assert nudged.continued is True and page.sent == 1 and page.typed[-1] == mc.NUDGE_TEXT

    clock.now += 1
    await client.poll(session(), task_id)
    clock.now += mc.START_GRACE_SECONDS + mc.IDLE_CONFIRM_SECONDS
    with pytest.raises(ClientError, match="không gửi kết quả") as caught:
        await client.poll(session(), task_id)
    assert caught.value.request_accepted is True
    assert page.sent == 1, "không thúc quá max_nudges"


async def test_poll_turns_a_limit_reply_into_quota_without_credit(clock: Clock, tmp_path: Path) -> None:
    page = FakePage([state(THREAD, [msg("u1", "user"), msg("a1", "assistant", "You reached your daily limit for videos.")])])
    client = make_client(page, clock, tmp_path)
    task_id = _task(client, clock)

    clock.now += 1
    await client.poll(session(), task_id)
    clock.now += mc.START_GRACE_SECONDS + mc.IDLE_CONFIRM_SECONDS
    with pytest.raises(ClientError) as caught:
        await client.poll(session(), task_id)

    assert caught.value.credits_consumed is False
    assert classify(caught.value.status_code, caught.value.body) == Outcome.QUOTA_EXCEEDED


async def test_poll_turns_a_vietnamese_24h_limit_reply_into_quota(clock: Clock, tmp_path: Path) -> None:
    reply = "Vẫn chưa làm được: tài khoản đã hết lượt tạo video trong 24 giờ qua."
    page = FakePage([state(THREAD, [msg("u1", "user"), msg("a1", "assistant", reply)])])
    client = make_client(page, clock, tmp_path)
    task_id = _task(client, clock)

    clock.now += 1
    await client.poll(session(), task_id)
    clock.now += mc.START_GRACE_SECONDS + mc.IDLE_CONFIRM_SECONDS
    with pytest.raises(ClientError) as caught:
        await client.poll(session(), task_id)

    assert caught.value.credits_consumed is False
    assert classify(caught.value.status_code, caught.value.body) == Outcome.QUOTA_EXCEEDED
    assert page.sent == 0


async def test_poll_reports_region_block_found_in_any_reply(clock: Clock, tmp_path: Path) -> None:
    page = FakePage([state(THREAD, [
        msg("u1", "user"),
        msg("a1", "assistant", "Hệ thống đã chặn tạo video với tài khoản này ở khu vực của bạn."),
        msg("a2", "assistant", "File đây nhé, ảnh tĩnh 9:16."),
    ])])
    client = make_client(page, clock, tmp_path)
    task_id = _task(client, clock)

    clock.now += 1
    await client.poll(session(), task_id)
    clock.now += mc.START_GRACE_SECONDS + mc.IDLE_CONFIRM_SECONDS
    with pytest.raises(ClientError) as caught:
        await client.poll(session(), task_id)

    assert caught.value.credits_consumed is False
    assert classify(caught.value.status_code, caught.value.body) == Outcome.VIDEO_UNAVAILABLE
    assert page.sent == 0


async def test_poll_image_task_returns_every_image_download(clock: Clock, tmp_path: Path) -> None:
    page = FakePage([state(THREAD, [msg("u1", "user"), msg("img", "assistant", "", images=2, dl=2)])])
    client = make_client(page, clock, tmp_path)
    task_id = _task(client, clock, MediaKind.IMAGE)

    await client.poll(session(), task_id)
    clock.now += mc.IDLE_CONFIRM_SECONDS + 1
    result = await client.poll(session(), task_id)

    assert result.done and [parse_internal_url(u)[3] for u in result.image_urls] == [0, 1]


# ---- tải ----------------------------------------------------------------------


async def test_download_clicks_the_message_button_and_saves_an_mp4(clock: Clock, tmp_path: Path) -> None:
    page = FakePage([state(THREAD, [])])
    page.message_buttons["v-b"] = [
        {"label": "Bày tỏ cảm xúc"}, {"label": "Trả lời"}, {"label": "Tải video xuống"},
    ]
    page.downloads.append(FakeDownload(MP4, "meo-mua.mp4"))
    client = make_client(page, clock, tmp_path)
    task_id = _task(client, clock)

    dest = tmp_path / "out" / "0001_meo.mp4"
    saved = await client.download(session(), internal_url("muse-dl", task_id, "v-b"), dest)

    assert saved == dest and dest.read_bytes() == MP4
    assert page.clicks == ["Tải video xuống"]
    thumb = await client.download(session(), internal_url("muse-thumb", task_id, "v-b"), tmp_path / "out" / "t.png")
    assert thumb.read_bytes().startswith(b"\x89PNG")


async def test_download_rejects_a_file_that_is_not_mp4(clock: Clock, tmp_path: Path) -> None:
    page = FakePage([state(THREAD, [])])
    page.message_buttons["v1"] = [{"label": "Download video"}]
    page.downloads.append(FakeDownload(b"<html>nope</html>", "x.mp4"))
    client = make_client(page, clock, tmp_path)
    task_id = _task(client, clock)

    with pytest.raises(ClientError, match="không phải MP4"):
        await client.download(session(), internal_url("muse-dl", task_id, "v1"), tmp_path / "a.mp4")
    assert not (tmp_path / "a.mp4").exists() and not (tmp_path / "a.mp4.part").exists()


async def test_image_download_keeps_the_suffix_muse_suggests(clock: Clock, tmp_path: Path) -> None:
    page = FakePage([state(THREAD, [])])
    page.message_buttons["img"] = [{"label": "Tải ảnh xuống"}, {"label": "Tải ảnh xuống"}]
    page.downloads.append(FakeDownload(b"\x89PNG data", "anh.png"))
    client = make_client(page, clock, tmp_path)
    task_id = _task(client, clock, MediaKind.IMAGE)

    saved = await client.download(session(), internal_url("muse-dl", task_id, "img", 1), tmp_path / "0001_x_02.jpg")
    assert saved.suffix == ".png" and saved.read_bytes() == b"\x89PNG data"


async def test_download_of_an_unknown_url_is_refused(clock: Clock, tmp_path: Path) -> None:
    client = make_client(FakePage([state(THREAD, [])]), clock, tmp_path)
    with pytest.raises(ClientError, match="không phải của Muse"):
        await client.download(session(), "https://evil.example/x.mp4", tmp_path / "x.mp4")


def test_download_buttons_counts_occurrences_per_label() -> None:
    labels = ["Bày tỏ cảm xúc", "Tải ảnh xuống", "Trả lời", "Tải ảnh xuống", "Download video"]
    assert mc.download_buttons(labels) == [("Tải ảnh xuống", 0), ("Tải ảnh xuống", 1), ("Download video", 0)]
    assert mc._css_string(r'a"b\c') == r'a\"b\\c'


async def test_recover_thread_waits_for_the_video_not_just_the_button(clock: Clock, tmp_path: Path) -> None:
    # Mở lại đoạn chat: nút tải hiện trước thẻ <video> (file còn đang về) — phải chờ tiếp.
    page = FakePage([
        state(THREAD, [msg("u1", "user"), msg("v1", "assistant", "", videos=0, dl=1)]),
        state(THREAD, [msg("u1", "user"), msg("v1", "assistant", "", videos=1, dl=1)]),
    ])
    page.message_buttons["v1"] = [{"label": "Download video"}]
    page.downloads.append(FakeDownload(MP4, "x.mp4"))
    client = make_client(page, clock, tmp_path)

    paths = await client.recover_thread(session(), THREAD, tmp_path / "out" / "recovered")

    assert [p.suffix for p in paths] == [".mp4", ".png"]
    assert paths[0].read_bytes() == MP4 and page.sent == 0, "không gửi gì"
    with pytest.raises(ClientError, match="thread"):
        await client.recover_thread(session(), "https://muse.ai/", tmp_path / "x")



async def test_references_are_attached_and_previewed_before_sending(clock: Clock, tmp_path: Path) -> None:
    ref = tmp_path / "chim.jpg"
    ref.write_bytes(b"jpeg-data")
    page = FakePage([
        state("https://muse.ai/thread/new", []), state("https://muse.ai/thread/new", []),
        state(THREAD, [msg("u1", "user")]),
    ])
    client = make_client(page, clock, tmp_path)

    await client.submit(session(), Job(index=1, prompt="chim bay đi", references=(str(ref),)))

    assert page.uploaded == [str(ref.resolve())]
    assert page.typed[0].startswith("Dùng 1 ảnh đính kèm làm ảnh tham chiếu"), "báo agent dùng ảnh"
    assert page.sent == 1


async def test_missing_reference_preview_stops_before_sending(clock: Clock, tmp_path: Path) -> None:
    refs = []
    for name in ("a.jpg", "b.png"):
        path = tmp_path / name
        path.write_bytes(b"img")
        refs.append(str(path))
    page = FakePage([state("https://muse.ai/thread/new", [])])
    page.preview_limit = 1
    client = make_client(page, clock, tmp_path)

    with pytest.raises(ClientError, match="1/2 ảnh") as caught:
        await client.submit(session(), Job(index=1, prompt="x", references=tuple(refs)))

    assert page.sent == 0 and page.typed == []
    assert caught.value.request_accepted is False, "chưa gửi: account khác được thử lại"


def test_reference_hint_can_be_customised_or_turned_off() -> None:
    job = Job(index=1, prompt="mèo", references=("a.jpg", "b.jpg"))
    assert composer_prompt(job, reference_hint="Theo {count} ảnh.").startswith("Theo 2 ảnh. ")
    assert composer_prompt(job, reference_hint="") == composer_prompt(Job(index=1, prompt="mèo"))
    with pytest.raises(ValueError, match="trường lạ"):
        mc.validate_reference_hint("{prompt}")


# ---- gateway RPC -------------------------------------------------------------------


GW_SESSION = "9b2f0c1e-0000-4000-8000-00000000abcd"


class FakeGatewayPage:
    """Trang muse.ai giả cho đường gateway: trả lời STATE/AUTH/RPC/fs.raw như trang thật."""

    def __init__(self, *, gateway: bool = True, http: int = 200) -> None:
        self.url = "https://muse.ai/thread/new"
        self.gateway = gateway
        self.http = http
        self.calls: list[tuple[str, dict]] = []
        self.status: str | None = "running"
        self.events: list[dict] = []
        self.files: dict[str, bytes] = {}
        self.raw: dict[int, bytes] = {}
        self.closed_raw: list[int] = []
        self.closed = False
        self.goto_urls: list[str] = []

    async def evaluate(self, script: str, arg: Any = None) -> Any:
        if script == mc.STATE_JS:
            return {"url": self.url, "gateway": self.gateway, "connected": self.gateway,
                    "state": "connected", "timezone": "Asia/Ho_Chi_Minh"}
        if script == mc.AUTH_JS:
            return {"http": self.http, "vm": "RUNNING"}
        if script == mc.RPC_JS:
            method, params = arg
            self.calls.append((method, params))
            if method == "chat.stream":
                return {"session_id": params["session_id"], "message_id": "m-1"}
            if method == "sessions.list":
                return {"sessions": [{"session_id": GW_SESSION, "status": self.status}]}
            if method == "chat.history":
                return {"chat_events": self.events}
            if method == "chat.cancel":
                return {}
            raise AssertionError(method)
        if script == mc.RAW_OPEN_JS:
            raw_id = len(self.raw) + 1
            self.raw[raw_id] = self.files[arg]
            return {"id": raw_id, "size": len(self.raw[raw_id]), "type": "video/mp4"}
        if script == mc.VIDEO_FRAME_JS:
            raw_id = len(self.raw) + 1
            self.raw[raw_id] = b"\x89PNG frame"
            return {"id": raw_id, "size": len(self.raw[raw_id])}
        if script == mc.RAW_SLICE_JS:
            raw_id, offset, length = arg
            return base64.b64encode(self.raw[raw_id][offset:offset + length]).decode()
        if script == mc.RAW_CLOSE_JS:
            self.closed_raw.append(arg)
            return True
        raise AssertionError(f"script lạ: {script[:60]}")

    async def goto(self, url: str, **_: Any) -> None:
        self.goto_urls.append(url)
        self.url = url

    def is_closed(self) -> bool:
        return self.closed

    async def close(self) -> None:
        self.closed = True


def gw_video_event(*paths: str) -> dict:
    return {"role": "assistant", "event_name": "delta.presentation",
            "payload": {"kind": "video", "data": {"videos": [{"path": f"sandbox://{p}", "mime": "video/mp4"} for p in paths]}}}


async def _gateway_submit(client: CloakMuseClient, job: Job, monkeypatch: pytest.MonkeyPatch) -> str:
    monkeypatch.setattr(mc, "uuid4", lambda: uuid.UUID(GW_SESSION))
    result = await client.submit(session(), job)
    assert result.conversation_id == GW_SESSION
    return result.task_id


@pytest.mark.parametrize("delivered", [True, False])
async def test_gateway_send_disconnect_is_recovered_only_when_muse_got_the_message(
    clock: Clock, tmp_path: Path, monkeypatch: pytest.MonkeyPatch, delivered: bool
) -> None:
    class DroppingPage(FakeGatewayPage):
        async def evaluate(self, script: str, arg: Any = None) -> Any:
            if script == mc.RPC_JS and arg[0] == "chat.stream":
                self.calls.append((arg[0], arg[1]))
                raise RuntimeError("GatewayRequestError: Gateway WebSocket closed")
            return await super().evaluate(script, arg)

    page = DroppingPage()
    page.status = "running" if delivered else None
    client = make_client(page, clock, tmp_path, transport="gateway")
    job = Job(index=4, prompt="x")

    if delivered:
        await _gateway_submit(client, job, monkeypatch)
    else:
        with pytest.raises(ClientError, match="WebSocket closed") as caught:
            await _gateway_submit(client, job, monkeypatch)
        assert caught.value.request_accepted is True, "không chắc tin chưa đi: không gửi lại"

    assert [m for m, _ in page.calls].count("chat.stream") == 1


async def test_gateway_submit_sends_chat_stream_with_alias_named_references(
    clock: Clock, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    page = FakeGatewayPage()
    client = make_client(page, clock, tmp_path, transport="gateway")
    ref = tmp_path / "AWuf8.png"
    ref.write_bytes(b"\x89PNG ref")
    job = Job(index=4, prompt="@wren1 đạp xe", duration=5, ratio="16:9", references=(str(ref),),
              reference_previews=(("@wren1", "/asset-preview/x"),))

    await _gateway_submit(client, job, monkeypatch)

    method, params = page.calls[0]
    assert method == "chat.stream" and params["session_id"] == GW_SESSION
    assert params["timezone"] == "Asia/Ho_Chi_Minh"
    image, text = params["items"]
    assert image["filename"] == "wren1.png" and base64.b64decode(image["data_base64"]) == b"\x89PNG ref"
    assert "@wren1 đạp xe" in text["text"] and "5 giây" in text["text"]


async def test_gateway_poll_waits_for_idle_then_downloads_video_and_thumbnail(
    clock: Clock, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    page = FakeGatewayPage()
    client = make_client(page, clock, tmp_path, transport="gateway")
    task_id = await _gateway_submit(client, Job(index=1, prompt="mèo", duration=5), monkeypatch)

    page.events = [gw_video_event("/out/draft.mp4")]
    assert (await client.poll(session(), task_id)).done is False, "agent còn running"
    page.status = "idle"
    page.events = [gw_video_event("/out/draft.mp4"), gw_video_event("/out/final.mp4")]
    page.files = {"/out/final.mp4": MP4 * 40000, "/out/draft.mp4": MP4}
    assert (await client.poll(session(), task_id)).done is False, "vừa hết bận: chờ yên thêm"
    clock.now += mc.IDLE_CONFIRM_SECONDS
    result = await client.poll(session(), task_id)

    assert result.done is True and len(result.fallback_video_urls) == 1
    video = await client.download(session(), result.video_url or "", tmp_path / "out" / "v.mp4")
    assert video.read_bytes() == MP4 * 40000, "đọc nhiều mảnh (lớn hơn 2MB) ghép đúng"
    thumb = await client.download(session(), result.thumbnail_url or "", tmp_path / "out" / "v.png")
    assert thumb.read_bytes() == b"\x89PNG frame"
    assert sorted(page.closed_raw) == sorted(page.raw), "giải phóng bộ đệm trong trang"

    await client.end_job(session(), 1, task_id)
    assert not any(method == "chat.cancel" for method, _ in page.calls), "job xong thì không huỷ"


async def test_gateway_poll_nudges_in_the_same_session_when_agent_answers_without_media(
    clock: Clock, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    page = FakeGatewayPage()
    client = make_client(page, clock, tmp_path, transport="gateway", max_nudges=1)
    task_id = await _gateway_submit(client, Job(index=1, prompt="mèo", duration=5), monkeypatch)
    page.status = "idle"
    page.events = [{"role": "assistant", "event_name": "message", "display_text": "Bạn muốn góc quay nào?"}]

    clock.now += mc.START_GRACE_SECONDS
    await client.poll(session(), task_id)
    clock.now += mc.IDLE_CONFIRM_SECONDS
    recheck = await client.poll(session(), task_id)
    assert recheck.continued is False, "đọc lại một lượt trước khi nhắn thúc"
    nudged = await client.poll(session(), task_id)

    assert nudged.continued is True
    method, params = page.calls[-1]
    assert method == "chat.stream" and params == {
        "message": mc.NUDGE_TEXT, "session_id": GW_SESSION, "timezone": "Asia/Ho_Chi_Minh"
    }
    clock.now += mc.START_GRACE_SECONDS
    await client.poll(session(), task_id)
    clock.now += mc.IDLE_CONFIRM_SECONDS
    await client.poll(session(), task_id)  # lượt đọc lại
    with pytest.raises(ClientError, match="không gửi kết quả") as caught:
        await client.poll(session(), task_id)
    assert caught.value.request_accepted is True

    await client.end_job(session(), 1, task_id)
    assert page.calls[-1] == ("chat.cancel", {"session_id": GW_SESSION}), "job bỏ dở thì dừng agent"


def gw_text(text: str) -> dict:
    return {"role": "assistant", "event_name": "message", "display_text": text}


async def test_gateway_poll_reports_region_block_from_an_earlier_reply_without_nudging(
    clock: Clock, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    page = FakeGatewayPage()
    client = make_client(page, clock, tmp_path, transport="gateway")
    task_id = await _gateway_submit(client, Job(index=1, prompt="mèo", duration=5), monkeypatch)
    page.status = "idle"
    # Tin cuối chỉ mô tả ảnh tĩnh agent tự làm thay; câu chặn khu vực ở tin trước.
    page.events = [
        gw_text("Video 10 giây vẫn không tạo được: tạo video không khả dụng cho tài khoản này ở khu vực hiện tại."),
        gw_text("File đây nhé, ảnh tĩnh 16:9 đúng khung hình gốc, không chữ."),
    ]

    clock.now += mc.START_GRACE_SECONDS
    await client.poll(session(), task_id)
    clock.now += mc.IDLE_CONFIRM_SECONDS
    with pytest.raises(ClientError, match="Muse từ chối") as caught:
        await client.poll(session(), task_id)

    assert caught.value.credits_consumed is False
    assert classify(caught.value.status_code, caught.value.body) == Outcome.VIDEO_UNAVAILABLE
    assert not any(params.get("message") == mc.NUDGE_TEXT for _, params in page.calls), "không nhắn thúc"


async def test_gateway_image_job_ignores_region_text_and_nudges(
    clock: Clock, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    page = FakeGatewayPage()
    client = make_client(page, clock, tmp_path, transport="gateway", max_nudges=1)
    job = Job(index=1, prompt="mèo", kind=MediaKind.IMAGE, model=MUSE_IMAGE_MODEL, ratio="1:1")
    task_id = await _gateway_submit(client, job, monkeypatch)
    page.status = "idle"
    page.events = [gw_text("Video không khả dụng ở khu vực của bạn, mình làm ảnh nhé?")]

    clock.now += mc.START_GRACE_SECONDS
    await client.poll(session(), task_id)
    clock.now += mc.IDLE_CONFIRM_SECONDS
    assert (await client.poll(session(), task_id)).continued is False  # lượt đọc lại
    assert (await client.poll(session(), task_id)).continued is True


async def test_gateway_reports_logged_out_cookie_as_401(clock: Clock, tmp_path: Path) -> None:
    page = FakeGatewayPage(gateway=False, http=401)
    client = make_client(page, clock, tmp_path, transport="gateway")

    with pytest.raises(ClientError) as caught:
        await client.submit(session(), Job(index=1, prompt="x", duration=5))

    assert caught.value.status_code == 401
    assert classify(caught.value.status_code, caught.value.body) == Outcome.AUTH_EXPIRED
    assert page.calls == [], "chưa gửi gì"


async def test_without_gateway_runtime_submit_falls_back_to_the_chat_ui(
    clock: Clock, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    page = FakeGatewayPage(gateway=False, http=200)
    client = make_client(page, clock, tmp_path, transport="gateway")
    used: list[str] = []

    async def fake_dom(self: CloakMuseClient, sess: Session, job: Job, message: str) -> SubmitResult:
        used.append(message)
        return SubmitResult(task_id="dom-task")

    monkeypatch.setattr(CloakMuseClient, "_submit_dom", fake_dom)
    result = await client.submit(session(), Job(index=1, prompt="mèo", duration=5))

    assert result.task_id == "dom-task" and used and "mèo" in used[0]
    assert page.calls == [], "không gửi qua gateway"


async def test_gateway_poll_tolerates_a_few_read_errors(
    clock: Clock, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    page = FakeGatewayPage()
    client = make_client(page, clock, tmp_path, transport="gateway")
    task_id = await _gateway_submit(client, Job(index=1, prompt="mèo", duration=5), monkeypatch)
    original = page.evaluate

    async def flaky(script: str, arg: Any = None) -> Any:
        if script == mc.RPC_JS and arg[0] == "sessions.list":
            raise RuntimeError("Execution context was destroyed")
        return await original(script, arg)

    page.evaluate = flaky  # type: ignore[method-assign]
    for _ in range(mc.GATEWAY_POLL_ERRORS - 1):
        assert (await client.poll(session(), task_id)).done is False
    with pytest.raises(ClientError, match="lần liền"):
        await client.poll(session(), task_id)


async def test_gateway_waits_instead_of_nudging_while_media_is_missing(
    clock: Clock, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    page = FakeGatewayPage()
    client = make_client(page, clock, tmp_path, transport="gateway", max_nudges=1)
    job = Job(index=1, prompt="mèo", kind=MediaKind.IMAGE, model=MUSE_IMAGE_MODEL, ratio="1:1")
    task_id = await _gateway_submit(client, job, monkeypatch)
    page.status = "idle"
    page.events = [
        gw_text("Xong rồi đây."),
        {"role": "assistant", "event_name": "delta.presentation",
         "payload": {"data": {"images": [{"path": "sandbox://workspace/a.webp", "missing": True}]}}},
    ]
    calls = len(page.calls)

    clock.now += mc.START_GRACE_SECONDS
    await client.poll(session(), task_id)
    clock.now += mc.IDLE_CONFIRM_SECONDS
    for _ in range(3):
        assert (await client.poll(session(), task_id)).continued is False
        clock.now += 10
    assert not any(m == "chat.stream" for m, _ in page.calls[calls:]), "file đang chờ thì không nhắn thúc"

    page.events[1]["payload"]["data"]["images"][0]["missing"] = False
    result = await client.poll(session(), task_id)
    assert result.done is True and len(result.image_urls) == 1


def test_parse_history_counts_missing_media() -> None:
    from muse.muse_gateway import parse_history

    history = parse_history({"chat_events": [
        {"role": "assistant", "event_name": "delta.presentation",
         "payload": {"data": {"images": [{"path": "sandbox://a.webp", "missing": True}, {"path": "sandbox://b.webp"}]}}},
    ]})
    assert (history.events, history.presentations, history.pending, len(history.images)) == (1, 1, 1, 1)
