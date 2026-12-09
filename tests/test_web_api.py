from __future__ import annotations

import asyncio
from dataclasses import replace
from pathlib import Path

import httpx
import pytest
from starlette.testclient import TestClient

from muse.accounts import AccountPool, QuotaPolicy
from muse.client import solid_png
from muse.config import ApiConfig, ClientConfig, Config
from muse.ui.api_server import ApiJobQueue
from muse.ui.auth import hash_password
from muse.ui.context import AppContext
from muse.ui.state import demo_sessions
from muse.web.app import create_web_app
from muse.web.live import LiveHub
from muse.workers.hub import WorkerHub
from muse.workers.registry import WorkerRegistry

UI = {"x-muse-ui": "1"}
PASSWORD = "mat-khau-dai-123"


def make_context(tmp_path: Path) -> AppContext:
    config = Config(
        tmp_path / "sessions",
        tmp_path / "output",
        client=ClientConfig(mode="demo"),
        api=ApiConfig(enabled=False, api_key="api-key-0123456789abcdef"),
    )
    context = AppContext(config=config, root=tmp_path)
    context.sessions = demo_sessions(3)
    context.pool = AccountPool(context.sessions, QuotaPolicy(per_day=10))
    context.users.create("admin", hash_password(PASSWORD), first=True)
    return context


def static_dir(tmp_path: Path) -> Path:
    folder = tmp_path / "dist"
    (folder / "static").mkdir(parents=True)
    (folder / "index.html").write_text("<div id=root>react</div>", encoding="utf-8")
    (folder / "static" / "app.js").write_text("console.log(1)", encoding="utf-8")
    return folder


class Harness:
    def __init__(self, tmp_path: Path) -> None:
        self.context = make_context(tmp_path)
        self.live = LiveHub(self.context)
        self.queue = ApiJobQueue(self.context)
        self.app = create_web_app(
            self.context, self.live, self.queue, static_dir=static_dir(tmp_path)
        )

    def client(self) -> httpx.AsyncClient:
        return httpx.AsyncClient(transport=httpx.ASGITransport(app=self.app), base_url="http://ui")

    async def login(self, client: httpx.AsyncClient) -> None:
        reply = await client.post(
            "/login", data={"username": "admin", "password": PASSWORD, "next": "/"}
        )
        assert reply.status_code == 303

    async def settle(self, timeout: float = 20.0) -> None:
        """Chạy vòng nền như server thật tới khi batch xong."""
        deadline = asyncio.get_running_loop().time() + timeout
        while True:
            self.live.tick()
            self.queue.dispatch()
            if not self.context.generation.is_busy and not len(self.queue):
                await asyncio.sleep(0.05)
                self.live.tick()
                if self.context.generation.writer is not None:
                    await self.context.generation.writer.wait_until_idle(5)
                return
            assert asyncio.get_running_loop().time() < deadline, "batch không kết thúc"
            await asyncio.sleep(0.05)


@pytest.fixture
def harness(tmp_path: Path) -> Harness:
    return Harness(tmp_path)


async def test_ui_api_needs_login_and_the_ui_header(harness: Harness) -> None:
    async with harness.client() as client:
        reply = await client.get("/ui-api/me")
        assert reply.status_code == 401 and reply.json()["detail"] == "Chưa đăng nhập"
        page = await client.get("/assets")
        assert page.status_code == 303 and page.headers["location"].startswith("/login")

        await harness.login(client)
        assert (await client.get("/ui-api/me")).json() == {"username": "admin"}
        # Lệnh đổi dữ liệu không có header của giao diện: chặn (trang lạ không gửi được).
        assert (await client.post("/ui-api/jobs/stop")).status_code == 403
        assert (await client.post("/ui-api/jobs/stop", headers=UI)).status_code == 200

        spa = await client.get("/assets")
        assert spa.status_code == 200 and "react" in spa.text
        assert spa.headers["cache-control"] == "no-cache"
        assert (await client.get("/static/app.js")).text == "console.log(1)"
        assert (await client.get("/ui-api/khong-co")).status_code == 404


async def test_start_runs_jobs_and_history_pages_from_the_database(harness: Harness) -> None:
    async with harness.client() as client:
        await harness.login(client)
        body = {
            "text": "con mèo\ncon chó\ncon gà", "separator": "single_newline",
            "kind": "video", "model": "muse-video", "duration": 10, "ratio": "9:16",
        }
        started = await client.post("/ui-api/jobs/start", json=body, headers=UI)
        assert started.status_code == 200, started.text
        assert started.json()["created"] == [1, 2, 3]
        await harness.settle()

        page = (await client.get("/ui-api/jobs", params={"size": 2})).json()
        assert page["total"] == 3 and [row["index"] for row in page["rows"]] == [3, 2]
        assert all(row["status_value"] == "done" for row in page["rows"])
        assert page["rows"][0]["video"].startswith("/media/")
        second = (await client.get("/ui-api/jobs", params={"size": 2, "page": 2})).json()
        assert [row["index"] for row in second["rows"]] == [1]
        found = (await client.get("/ui-api/jobs", params={"search": "chó"})).json()
        assert [row["index"] for row in found["rows"]] == [2]
        assert (await client.get("/ui-api/jobs", params={"status": "failed"})).json()["total"] == 0

        stats = (await client.get("/ui-api/jobs/stats", params={"period": "today"})).json()
        assert {item["status"]: item["count"] for item in stats["counts"]}["done"] == 3
        assert stats["bucket_label"] == "Giờ"
        assert "Tỉ lệ hoàn thành 100%" in stats["success_text"]

        video = await client.get(page["rows"][0]["video"])
        assert video.status_code == 200

        prompts = (await client.post("/ui-api/jobs/prompts", json={"indexes": [2, 1]}, headers=UI)).json()
        assert [item["prompt"] for item in prompts["prompts"]] == ["con mèo", "con chó"]

        rerun = await client.post("/ui-api/jobs/retry", json={"indexes": [1]}, headers=UI)
        assert rerun.json() == {"queued": 1}
        await harness.settle()
        nothing = await client.post("/ui-api/jobs/retry", json={}, headers=UI)
        assert nothing.status_code == 422 and nothing.json()["detail"] == "Không có hàng lỗi để thử lại"

        deleted = await client.post("/ui-api/jobs/delete", json={"indexes": [3]}, headers=UI)
        assert deleted.json()["removed"] == 1
        assert (await client.get("/ui-api/jobs")).json()["total"] == 2


async def test_start_rejects_bad_input_with_a_readable_message(harness: Harness) -> None:
    async with harness.client() as client:
        await harness.login(client)
        empty = await client.post(
            "/ui-api/jobs/start",
            json={"text": "  \n ", "model": "muse-video", "duration": 10, "ratio": "9:16"},
            headers=UI,
        )
        assert empty.status_code == 422 and empty.json()["detail"] == "Chưa nhập prompt nào"
        mention = await client.post(
            "/ui-api/jobs/start",
            json={"text": "@meo chạy", "model": "muse-video", "duration": 10, "ratio": "9:16"},
            headers=UI,
        )
        assert mention.status_code == 422 and "chưa chọn project" in mention.json()["detail"]
        harness.context.pool = None
        no_accounts = await client.post(
            "/ui-api/jobs/start",
            json={"text": "x", "model": "muse-video", "duration": 10, "ratio": "9:16"},
            headers=UI,
        )
        assert no_accounts.status_code == 409


async def test_assets_projects_uploads_and_small_thumbnails(harness: Harness) -> None:
    async with harness.client() as client:
        await harness.login(client)
        project = (await client.post("/ui-api/asset-projects", json={"name": "Phim A"}, headers=UI)).json()
        image = solid_png(800, 600)
        added = await client.post(
            f"/ui-api/asset-projects/{project['id']}/assets",
            data={"alias": "meo"}, files={"file": ("meo.png", image, "image/png")}, headers=UI,
        )
        assert added.status_code == 200, added.text
        asset = added.json()
        assert asset["mention"] == "@meo"
        listed = (await client.get(f"/ui-api/asset-projects/{project['id']}/assets")).json()
        assert [item["alias"] for item in listed["assets"]] == ["meo"]

        thumb = await client.get(asset["thumb_url"])
        assert thumb.status_code == 200 and thumb.headers["content-type"] == "image/webp"
        assert len(thumb.content) < len(image)
        assert "immutable" in thumb.headers["cache-control"]

        clash = await client.post(
            f"/ui-api/asset-projects/{project['id']}/assets",
            data={"alias": "MEO"}, files={"file": ("x.png", image, "image/png")}, headers=UI,
        )
        assert clash.status_code == 409

        # Prompt nhắc @meo trong project này: ảnh đi kèm job.
        started = await client.post(
            "/ui-api/jobs/start",
            json={"text": "@meo chạy", "model": "muse-video", "duration": 10,
                  "ratio": "9:16", "project_id": project["id"]},
            headers=UI,
        )
        assert started.status_code == 200, started.text
        await harness.settle()
        row = (await client.get("/ui-api/jobs")).json()["rows"][0]
        assert row["reference_images"][0]["label"] == "@meo"

        assert (await client.delete(f"/ui-api/assets/{asset['token']}", headers=UI)).json()["removed"]
        assert (await client.get(asset["thumb_url"])).status_code == 404
        gone = await client.delete(f"/ui-api/asset-projects/{project['id']}", headers=UI)
        assert gone.status_code == 200


async def test_paired_references_give_each_line_its_own_image(harness: Harness) -> None:
    async with harness.client() as client:
        await harness.login(client)
        files = [("files", (f"canh{n}.png", solid_png(64, 64), "image/png")) for n in range(1, 11)]
        shared_upload = (await client.post("/ui-api/references", files=files, headers=UI)).json()
        assert len(shared_upload["assets"]) == 8 and "tối đa 8" in shared_upload["errors"][0]
        paired_upload = (await client.post(
            "/ui-api/references", files=files, data={"mode": "paired"}, headers=UI
        )).json()
        assert len(paired_upload["assets"]) == 10 and not paired_upload["errors"]
        refs = [{"source": "upload", "token": a["token"]} for a in paired_upload["assets"]]
        base = {"model": "muse-video", "duration": 5, "ratio": "9:16", "reference_mode": "paired"}

        mismatch = await client.post(
            "/ui-api/jobs/start", json={**base, "text": "a\nb\nc", "references": refs[:2]}, headers=UI
        )
        assert mismatch.status_code == 422 and "3 dòng prompt nhưng 2 ảnh" in mismatch.json()["detail"]
        too_many_shared = await client.post(
            "/ui-api/jobs/start",
            json={**base, "reference_mode": "shared", "text": "a", "references": refs[:9]},
            headers=UI,
        )
        assert too_many_shared.status_code == 422

        started = await client.post(
            "/ui-api/jobs/start", json={**base, "text": "cảnh một\ncảnh hai\ncảnh ba", "references": refs[:3]},
            headers=UI,
        )
        assert started.status_code == 200, started.text
        created = set(started.json()["created"])
        jobs = {job.index: job for job in harness.context.generation.state.jobs_for(created)}
        names = [Path(jobs[i].references[0]).suffix for i in started.json()["created"]]
        assert all(len(jobs[i].references) == 1 for i in started.json()["created"]) and names == [".png"] * 3
        labels = [jobs[i].reference_previews[0][0] for i in started.json()["created"]]
        assert labels == ["canh1.png", "canh2.png", "canh3.png"], "dòng i đi với ảnh i"
        await harness.settle()


async def test_accounts_are_filtered_sorted_and_paged_on_the_server(harness: Harness) -> None:
    async with harness.client() as client:
        await harness.login(client)
        page = (await client.get("/ui-api/accounts", params={"size": 2})).json()
        assert page["total"] == 3 and len(page["rows"]) == 2
        assert page["tally"]["ready"] == 3 and page["remaining"] == 30
        found = (await client.get("/ui-api/accounts", params={"search": "demo02"})).json()
        assert [row["account"] for row in found["rows"]] == ["demo02@gmail.com"]
        ordered = (await client.get("/ui-api/accounts", params={"sort": "account", "desc": True})).json()
        assert ordered["rows"][0]["account"] == "demo03@gmail.com"

        demo = await client.post("/ui-api/accounts/demo", json={"count": 5}, headers=UI)
        assert demo.status_code == 200
        assert (await client.get("/ui-api/accounts")).json()["total"] == 5

        bad = await client.post(
            "/ui-api/accounts/import", files={"files": ("x.exe", b"MZ", "application/octet-stream")},
            headers=UI,
        )
        assert bad.json()["errors"] and "không được hỗ trợ" in bad.json()["errors"][0]


async def test_region_video_lock_is_listed_filtered_and_unlocked(harness: Harness) -> None:
    async with harness.client() as client:
        await harness.login(client)
        locked = await client.post(
            "/ui-api/accounts/video-lock", json={"account": "demo02@gmail.com", "blocked": True}, headers=UI
        )
        assert locked.status_code == 200 and locked.json()["video_blocked"] is True

        page = (await client.get("/ui-api/accounts")).json()
        assert page["tally"]["video_blocked"] == 1 and page["tally"]["ready"] == 3
        assert page["remaining"] == 20, "account khoá video không còn tính lượt video"
        only = (await client.get("/ui-api/accounts", params={"state": "video_blocked"})).json()
        assert [row["account"] for row in only["rows"]] == ["demo02@gmail.com"]
        assert only["rows"][0]["video_blocked"] is True

        unlocked = await client.post(
            "/ui-api/accounts/video-lock", json={"account": "demo02@gmail.com", "blocked": False}, headers=UI
        )
        assert unlocked.json()["video_blocked"] is False
        assert (await client.get("/ui-api/accounts")).json()["tally"]["video_blocked"] == 0
        missing = await client.post(
            "/ui-api/accounts/video-lock", json={"account": "khong-co", "blocked": True}, headers=UI
        )
        assert missing.status_code == 404


async def test_workers_and_master_switch(harness: Harness, tmp_path: Path) -> None:
    async with harness.client() as client:
        await harness.login(client)
        assert (await client.get("/ui-api/workers")).status_code == 503
        harness.context.worker_hub = WorkerHub(
            WorkerRegistry(tmp_path / "workers.json"),
            settings=lambda: {"mode": "demo"},
            capture_dir=lambda: tmp_path / "errors",
        )
        data = (await client.get("/ui-api/workers")).json()
        assert data["master_runs_jobs"] is True and data["rows"] == []
        changed = await client.put(
            "/ui-api/workers-settings", json={"master_runs_jobs": False, "max_total": 40}, headers=UI
        )
        assert changed.status_code == 200
        data = (await client.get("/ui-api/workers")).json()
        assert data["master_runs_jobs"] is False and data["max_total"] == 40
        assert "máy chủ không tạo" in data["summary"]


async def test_settings_hide_secrets_and_validate(harness: Harness) -> None:
    async with harness.client() as client:
        await harness.login(client)
        data = (await client.get("/ui-api/settings")).json()
        assert data["secrets"]["api_key"] == "••••cdef"
        assert "api-key-0123456789abcdef" not in str(data)
        revealed = (await client.post("/ui-api/settings/api-key/reveal", headers=UI)).json()
        assert revealed["key"] == "api-key-0123456789abcdef"

        values = {**data["values"], "per_day": 7, "save": False}
        saved = await client.put("/ui-api/settings", json=values, headers=UI)
        assert saved.status_code == 200, saved.text
        assert harness.context.config.quota.per_day == 7
        assert harness.context.config.api.api_key == "api-key-0123456789abcdef", "key giữ nguyên"
        bad = await client.put("/ui-api/settings", json={**values, "timezone": "Mars/Base"}, headers=UI)
        assert bad.status_code == 422 and "múi giờ" in bad.json()["detail"]

        users = (await client.get("/ui-api/users")).json()
        assert users["me"] == "admin" and users["users"][0]["is_me"]
        created = await client.post(
            "/ui-api/users", json={"username": "nhanvien", "password": "mat-khau-8"}, headers=UI
        )
        assert created.status_code == 200
        self_delete = await client.delete("/ui-api/users/admin", headers=UI)
        assert self_delete.status_code == 422


async def test_settings_edit_muse_messages(harness: Harness) -> None:
    async with harness.client() as client:
        await harness.login(client)
        data = (await client.get("/ui-api/settings")).json()
        assert "{prompt}" in data["values"]["video_template"]
        assert data["options"]["template_fields"] == ["duration", "prompt", "ratio"]

        values = {
            **data["values"],
            "save": False,
            "video_template": "Video {duration}s {ratio}:\n {prompt}",
            "reference_hint": "",
            "max_nudges": 0,
        }
        saved = await client.put("/ui-api/settings", json=values, headers=UI)
        assert saved.status_code == 200, saved.text
        muse = harness.context.config.muse
        assert muse.video_template == "Video {duration}s {ratio}: {prompt}", "gộp một dòng"
        assert muse.reference_hint == "" and muse.max_nudges == 0
        meta = (await client.get("/ui-api/meta")).json()["muse"]
        assert meta["reference_hint"] == "" and meta["base_url"] == harness.context.config.base_url

        # Client cũ không gửi các trường [muse] -> giữ nguyên.
        legacy = {key: value for key, value in values.items() if key not in {"video_template", "image_template", "reference_hint", "max_nudges"}}
        assert (await client.put("/ui-api/settings", json=legacy, headers=UI)).status_code == 200
        assert harness.context.config.muse.max_nudges == 0

        for patch, word in (
            ({"video_template": "Video {duration}s"}, "{prompt}"),
            ({"image_template": "Ảnh {prompt} {seed}"}, "seed"),
            ({"reference_hint": "Dùng {n} ảnh"}, "n"),
        ):
            bad = await client.put("/ui-api/settings", json={**values, **patch}, headers=UI)
            assert bad.status_code == 422 and word in bad.json()["detail"], bad.text
        too_many = await client.put("/ui-api/settings", json={**values, "max_nudges": 11}, headers=UI)
        assert too_many.status_code == 422


def test_live_socket_sends_logs_and_topics(harness: Harness) -> None:
    with TestClient(harness.app) as client:
        login = client.post(
            "/login", data={"username": "admin", "password": PASSWORD}, follow_redirects=False
        )
        assert login.status_code == 303
        harness.live.log("xin chào")
        with client.websocket_connect("/ui-api/live") as socket:
            hello = socket.receive_json()
            assert hello["type"] == "hello"
            assert hello["logs"][-1]["line"] == "xin chào"

            harness.live.mark("assets")
            harness.live.log("dòng mới")
            client.portal.call(harness.live.flush)
            update = socket.receive_json()
            assert update["topics"] == ["assets"]
            # Dòng cũ đã nằm trong hello; lần đẩy này mang cả dòng chưa từng gửi.
            assert [item["line"] for item in update["logs"]][-1] == "dòng mới"


def test_live_hub_drains_runner_events_once_for_the_whole_server(tmp_path: Path) -> None:
    context = make_context(tmp_path)
    live = LiveHub(context)
    context.generation.state.pending_logs.append("từ runner")
    live.tick()
    assert live.recent_logs()[-1]["line"] == "từ runner"
    assert context.generation.state.pending_logs == []
    context.config = replace(context.config)
    context.notify()
    assert {"accounts", "assets", "settings"} <= live._dirty
