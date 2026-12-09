from __future__ import annotations

import asyncio
import json
import socket
from dataclasses import replace
from pathlib import Path

import httpx
import pytest

from muse.accounts import AccountPool, QuotaPolicy
from muse.asset_library import AssetLibraryError
from muse.client import solid_png
from muse.config import ApiConfig, ClientConfig, Config, ConfigError
from muse.jobs import Job
from muse.runner import JobResult, JobStatus
from muse.ui.api_server import (
    MAX_BODY_BYTES,
    MAX_PROMPT_CHARS,
    MAX_PROMPTS_PER_REQUEST,
    MULTIPART_OVERHEAD_BYTES,
    ApiJobQueue,
    ApiServer,
    build_api_app,
)
from muse.ui.context import AppContext
from muse.ui.state import demo_sessions

KEY = "test-key-0123456789abcdef"


def make_context(tmp_path: Path, *, with_accounts: bool = True, **api) -> AppContext:
    config = Config(
        tmp_path / "sessions",
        tmp_path / "output",
        client=ClientConfig(mode="demo"),
        api=ApiConfig(**{"enabled": True, "api_key": KEY, **api}),
    )
    context = AppContext(config=config, root=tmp_path)
    if with_accounts:
        context.sessions = demo_sessions(2)
        context.pool = AccountPool(context.sessions, QuotaPolicy(per_day=10))
    return context


def client_for(context: AppContext, queue: ApiJobQueue | None = None) -> httpx.AsyncClient:
    app = build_api_app(context, queue if queue is not None else ApiJobQueue(context))
    return httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://api")


async def wait_until_idle(
    context: AppContext, queue: ApiJobQueue | None = None, timeout: float = 20.0
) -> None:
    deadline = asyncio.get_running_loop().time() + timeout
    while context.generation.is_busy or (queue is not None and len(queue)):
        assert asyncio.get_running_loop().time() < deadline, "batch không kết thúc"
        await asyncio.sleep(0.05)


async def test_every_endpoint_requires_the_key(tmp_path, monkeypatch) -> None:
    monkeypatch.delenv("MUSE_API_KEY", raising=False)
    context = make_context(tmp_path)
    async with client_for(context) as client:
        assert (await client.get("/api/status")).status_code == 401
        assert (await client.get("/api/status", headers={"X-API-Key": "sai"})).status_code == 401
        assert (await client.get("/api/jobs/1/video")).status_code == 401
        assert (await client.post("/api/jobs", json={"prompt": "x"})).status_code == 401
        assert (await client.get("/api/status", headers={"X-API-Key": KEY})).status_code == 200
        bearer = {"Authorization": f"Bearer {KEY}"}
        assert (await client.get("/api/status", headers=bearer)).status_code == 200

    # Không cấu hình key thì không key nào lọt qua, kể cả chuỗi rỗng.
    context.config = replace(context.config, api=ApiConfig(enabled=True))
    async with client_for(context) as client:
        assert (await client.get("/api/status", headers={"X-API-Key": ""})).status_code == 401
        assert (await client.get("/api/status", headers={"X-API-Key": KEY})).status_code == 401


async def test_created_job_runs_and_serves_its_video(tmp_path) -> None:
    context = make_context(tmp_path)
    queue = ApiJobQueue(context)
    headers = {"X-API-Key": KEY}
    async with client_for(context, queue) as client:
        response = await client.post(
            "/api/jobs",
            json={"prompt": "  một chú mèo  ", "duration": 5, "ratio": "16:9"},
            headers=headers,
        )
        assert response.status_code == 202
        (job,) = response.json()["jobs"]
        assert job["id"] == 1
        assert job["prompt"] == "một chú mèo"
        assert job["model"] == "muse-video"
        assert (job["duration"], job["ratio"]) == (5, "16:9")
        # Trả lời trước, batch khởi động ngay sau đó (không chờ mở trình duyệt).
        assert (job["status"], job["queued"]) == ("pending", True)
        assert context.generation.is_busy is False
        assert context.generation.state.rows[0]["index"] == 1, "job API phải hiện trên bảng"

        await wait_until_idle(context, queue)
        done = (await client.get("/api/jobs/1", headers=headers)).json()
        assert done["status"] == "done", done
        assert done["video_url"] == "/api/jobs/1/video"

        video = await client.get(done["video_url"], headers=headers)
        assert video.status_code == 200
        assert video.headers["content-type"] == "video/mp4"
        assert video.content

        listed = (await client.get("/api/jobs?status=done", headers=headers)).json()["jobs"]
        assert [item["id"] for item in listed] == [1]


def add_asset(context: AppContext, project_name: str, alias: str):
    library = context.asset_library
    try:
        project = library.find_project(project_name)
    except AssetLibraryError:
        project = library.create_project(project_name)
    return library.add_asset(project.id, alias, f"{alias}.png", solid_png(8, (200, 80, 40)))


async def test_project_mentions_attach_reference_images(tmp_path) -> None:
    context = make_context(tmp_path)
    queue = ApiJobQueue(context)
    lin = add_asset(context, "Lin vs Rook", "lin")
    rook = add_asset(context, "Lin vs Rook", "rook")
    headers = {"X-API-Key": KEY}
    async with client_for(context, queue) as client:
        response = await client.post(
            "/api/jobs",
            json={
                "prompts": ["@Rook đấm @lin, @lin né", "nhà kho trống"],
                "project": "lin VS rook",
                "duration": 5,
            },
            headers=headers,
        )
        assert response.status_code == 202, response.text
        first, second = response.json()["jobs"]
        # Theo thứ tự nhắc tới lần đầu, mỗi ảnh một lần; alias không phân biệt hoa thường.
        assert first["references"] == ["@rook", "@lin"]
        assert second["references"] == []
        job = context.generation.state.results[first["id"]].job
        assert job.references == (str(rook.path), str(lin.path))
        await wait_until_idle(context, queue)


async def test_unknown_project_or_alias_is_rejected_without_creating_jobs(tmp_path) -> None:
    context = make_context(tmp_path)
    queue = ApiJobQueue(context)
    add_asset(context, "Lin vs Rook", "lin")
    headers = {"X-API-Key": KEY}
    async with client_for(context, queue) as client:
        missing_alias = await client.post(
            "/api/jobs",
            json={"prompts": ["@lin", "@rook"], "project": "Lin vs Rook"},
            headers=headers,
        )
        missing_project = await client.post(
            "/api/jobs", json={"prompt": "@lin", "project": "Khác"}, headers=headers
        )
        assert missing_alias.status_code == 422 and "@rook" in missing_alias.json()["detail"]
        assert missing_project.status_code == 422 and "Khác" in missing_project.json()["detail"]
        assert context.generation.state.results == {}

        # Không gửi project: @ chỉ là chữ trong prompt, như trước khi có tính năng này.
        plain = await client.post(
            "/api/jobs", json={"prompt": "liên hệ @lin", "duration": 5}, headers=headers
        )
        assert plain.status_code == 202 and plain.json()["jobs"][0]["references"] == []
        await wait_until_idle(context, queue)


async def test_projects_and_assets_are_managed_over_the_api(tmp_path) -> None:
    context = make_context(tmp_path)
    queue = ApiJobQueue(context)
    headers = {"X-API-Key": KEY}
    png = solid_png(8, (200, 80, 40))

    def image(name: str = "nv_ryan.png", content: bytes = png) -> dict:
        return {"file": (name, content, "image/png")}

    async with client_for(context, queue) as client:
        created = await client.post("/api/projects", json={"name": "Gia dinh"}, headers=headers)
        assert created.status_code == 201
        assert created.json() == {"name": "Gia dinh", "asset_count": 0, "assets": []}
        duplicate = await client.post("/api/projects", json={"name": "gia DINH"}, headers=headers)
        assert duplicate.status_code == 409
        slash = await client.post("/api/projects", json={"name": "a/b"}, headers=headers)
        assert slash.status_code == 422

        added = await client.post(
            "/api/projects/Gia dinh/assets", data={"alias": "@ryan"}, files=image(), headers=headers
        )
        assert added.status_code == 201, added.text
        assert added.json() == {
            "alias": "ryan",
            "mention": "@ryan",
            "file_name": "nv_ryan.png",
            "project": "Gia dinh",
        }
        taken = await client.post(
            "/api/projects/gia dinh/assets", data={"alias": "RYAN"}, files=image(), headers=headers
        )
        assert taken.status_code == 409
        not_image = await client.post(
            "/api/projects/Gia dinh/assets",
            data={"alias": "x"},
            files=image("x.png", b"not a png"),
            headers=headers,
        )
        assert not_image.status_code == 422
        no_project = await client.post(
            "/api/projects/Khac/assets", data={"alias": "x"}, files=image(), headers=headers
        )
        assert no_project.status_code == 404
        too_big = await client.post(
            "/api/projects/Gia dinh/assets",
            data={"alias": "big"},
            files=image("big.png", b"\x89PNG\r\n\x1a\n" + bytes(context.asset_library.max_bytes + MULTIPART_OVERHEAD_BYTES)),
            headers=headers,
        )
        assert too_big.status_code == 413

        listed = (await client.get("/api/projects", headers=headers)).json()
        assert listed == {"projects": [{"name": "Gia dinh", "asset_count": 1}]}
        detail = (await client.get("/api/projects/gia dinh", headers=headers)).json()
        assert [asset["mention"] for asset in detail["assets"]] == ["@ryan"]

        # Ảnh vừa tải qua API dùng được ngay trong job.
        job = await client.post(
            "/api/jobs",
            json={"prompt": "@ryan cười", "project": "Gia dinh", "duration": 5},
            headers=headers,
        )
        assert job.status_code == 202 and job.json()["jobs"][0]["references"] == ["@ryan"]
        await wait_until_idle(context, queue)

        assert (await client.delete("/api/projects/Gia dinh/assets/@Ryan", headers=headers)).status_code == 204
        assert (await client.delete("/api/projects/Gia dinh/assets/ryan", headers=headers)).status_code == 404
        assert (await client.delete("/api/projects/Gia dinh", headers=headers)).status_code == 204
        assert (await client.get("/api/projects/Gia dinh", headers=headers)).status_code == 404


async def test_jobs_wait_for_a_running_batch_and_then_run(tmp_path) -> None:
    context = make_context(tmp_path)
    queue = ApiJobQueue(context)
    headers = {"X-API-Key": KEY}
    assert context.generation.begin_run(), "giả lập batch của tab Tạo đang chạy"
    async with client_for(context, queue) as client:
        response = await client.post(
            "/api/jobs", json={"prompts": ["a", "b"], "duration": 5}, headers=headers
        )
        assert [job["queued"] for job in response.json()["jobs"]] == [True, True]
        status = (await client.get("/api/status", headers=headers)).json()
        assert status["queued"] == 2 and status["busy"] is True

        queue.dispatch()
        assert len(queue) == 2, "không được chen vào batch đang chạy"

        context.generation.end_run()
        queue.dispatch()
        assert len(queue) == 0
        await wait_until_idle(context)
        jobs = (await client.get("/api/jobs", headers=headers)).json()["jobs"]
        assert {job["id"]: job["status"] for job in jobs} == {1: "done", 2: "done"}


async def test_new_jobs_join_the_running_batch_instead_of_waiting(tmp_path, monkeypatch) -> None:
    from muse.client import MockBehavior, MockClient
    import muse.ui.batch as batch

    release = asyncio.Event()

    class SlowFirstJob(MockClient):
        async def submit(self, session, job):
            if job.prompt == "cham":
                await release.wait()
            return await super().submit(session, job)

    monkeypatch.setattr(
        batch,
        "create_video_client",
        lambda config: SlowFirstJob(MockBehavior(submit_delay=0, poll_delay=0, polls_until_done=1)),
    )
    context = make_context(tmp_path)
    queue = ApiJobQueue(context)
    headers = {"X-API-Key": KEY}
    loop = asyncio.get_running_loop()
    async with client_for(context, queue) as client:
        response = await client.post("/api/jobs", json={"prompt": "cham", "duration": 5}, headers=headers)
        slow = response.json()["jobs"][0]["id"]
        deadline = loop.time() + 10
        while context.generation.active_runner is None:
            assert loop.time() < deadline, "batch đầu không chạy"
            queue.dispatch()
            await asyncio.sleep(0.02)

        response = await client.post("/api/jobs", json={"prompt": "nhanh", "duration": 5}, headers=headers)
        fast = response.json()["jobs"][0]["id"]
        while (await client.get(f"/api/jobs/{fast}", headers=headers)).json()["status"] != "done":
            assert loop.time() < deadline, "job mới phải chạy ngay, không chờ batch cũ"
            queue.dispatch()
            await asyncio.sleep(0.05)
        assert (await client.get(f"/api/jobs/{slow}", headers=headers)).json()["status"] == "running"

        release.set()
        await wait_until_idle(context, queue)
        assert (await client.get(f"/api/jobs/{slow}", headers=headers)).json()["status"] == "done"


async def test_post_answers_before_a_slow_batch_start(tmp_path, monkeypatch) -> None:
    import muse.ui.batch as batch

    context = make_context(tmp_path)
    queue = ApiJobQueue(context)
    started = asyncio.Event()
    real_launch = batch.launch_batch

    def slow_launch(*args, **kwargs):
        # Giả lập khởi động batch chặn event loop (mở nhiều trình duyệt).
        import time

        time.sleep(0.5)
        started.set()
        return real_launch(*args, **kwargs)

    monkeypatch.setattr("muse.ui.api_server.launch_batch", slow_launch)
    app = build_api_app(context, queue, dispatch_delay=0.05)
    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=app), base_url="http://api"
    ) as client:
        loop = asyncio.get_running_loop()
        before = loop.time()
        response = await client.post(
            "/api/jobs", json={"prompts": ["a", "b"], "duration": 5}, headers={"X-API-Key": KEY}
        )
        assert loop.time() - before < 0.4, "POST phải trả lời trước khi batch khởi động"
        assert response.status_code == 202 and not started.is_set()
        await asyncio.wait_for(started.wait(), timeout=5)
        await wait_until_idle(context, queue)
        jobs = (await client.get("/api/jobs", headers={"X-API-Key": KEY})).json()["jobs"]
    assert {job["status"] for job in jobs} == {"done"}


async def test_slow_requests_are_logged_without_query_strings() -> None:
    from muse.ui.api_server import SlowRequestLog

    async def slow_app(scope, receive, send):
        await asyncio.sleep(0.05)
        await send({"type": "http.response.start", "status": 202, "headers": []})
        await asyncio.sleep(0.05)
        await send({"type": "http.response.body", "body": b"{}"})

    logs: list[str] = []
    app = SlowRequestLog(slow_app, log=logs.append, threshold=0.08)
    async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://api") as client:
        await client.post("/api/jobs?key=bi-mat")
    fast = SlowRequestLog(slow_app, log=logs.append, threshold=5)
    async with httpx.AsyncClient(transport=httpx.ASGITransport(app=fast), base_url="http://api") as client:
        await client.get("/api/status")

    assert len(logs) == 1
    assert logs[0].startswith("API chậm: POST /api/jobs → 202 sau 0.1s")
    assert "bi-mat" not in logs[0]


async def test_queued_job_deleted_or_rerun_in_the_ui_is_not_run_twice(tmp_path) -> None:
    context = make_context(tmp_path)
    queue = ApiJobQueue(context)
    assert context.generation.begin_run()
    async with client_for(context, queue) as client:
        await client.post(
            "/api/jobs", json={"prompts": ["a", "b"], "duration": 5}, headers={"X-API-Key": KEY}
        )
    state = context.generation.state
    state.remove({1})
    state.results[2] = replace(state.results[2], status=JobStatus.DONE)
    context.generation.end_run()

    queue.dispatch()

    assert len(queue) == 0
    assert context.generation.is_busy is False


@pytest.mark.parametrize(
    ("body", "fragment"),
    [
        ({"prompt": "a", "prompts": ["b"]}, "đúng một"),
        ({}, "đúng một"),
        ({"prompt": "   "}, "rỗng"),
        ({"prompts": []}, "rỗng"),
        ({"prompt": "a", "ratio": "5:4"}, "ratio"),
        ({"prompt": "a", "duration": 7}, "duration"),
        ({"prompt": "a", "model": "khong-co"}, "model"),
        ({"prompt": "a", "kind": "image", "model": "muse-video"}, "model ảnh"),
        ({"prompt": "a", "la": 1}, "extra"),
        ({"prompts": ["a"] * (MAX_PROMPTS_PER_REQUEST + 1)}, "prompts"),
        ({"prompt": "a" * (MAX_PROMPT_CHARS + 1)}, str(MAX_PROMPT_CHARS)),
        ({"prompts": ["a", "a" * (MAX_PROMPT_CHARS + 1)]}, str(MAX_PROMPT_CHARS)),
    ],
)
async def test_invalid_requests_are_rejected_without_adding_rows(tmp_path, body, fragment) -> None:
    context = make_context(tmp_path)
    async with client_for(context) as client:
        response = await client.post("/api/jobs", json=body, headers={"X-API-Key": KEY})

    assert response.status_code == 422
    assert fragment in response.text
    assert context.generation.state.results == {}


async def test_longest_allowed_prompt_is_accepted_whole(tmp_path) -> None:
    context = make_context(tmp_path)
    prompt = "cảnh đồng lúa " * (MAX_PROMPT_CHARS // 14) + "ệ" * (MAX_PROMPT_CHARS % 14)
    assert len(prompt) == MAX_PROMPT_CHARS
    # Client escape mọi ký tự có dấu (\uXXXX) vẫn lọt giới hạn body.
    body = json.dumps({"prompts": [prompt] * MAX_PROMPTS_PER_REQUEST})
    assert len(body.encode()) <= MAX_BODY_BYTES
    async with client_for(context) as client:
        response = await client.post(
            "/api/jobs",
            content=json.dumps({"prompt": prompt}),
            headers={"X-API-Key": KEY, "Content-Type": "application/json"},
        )

    assert response.status_code == 202, response.text
    (job,) = response.json()["jobs"]
    assert context.generation.state.results[job["id"]].job.prompt == prompt.strip()


async def test_job_without_accounts_is_refused(tmp_path) -> None:
    context = make_context(tmp_path, with_accounts=False)
    async with client_for(context) as client:
        response = await client.post("/api/jobs", json={"prompt": "a"}, headers={"X-API-Key": KEY})

    assert response.status_code == 503


async def test_files_outside_the_output_dir_are_never_served(tmp_path) -> None:
    context = make_context(tmp_path)
    outside = tmp_path / "secret.mp4"
    outside.write_bytes(b"x")
    job = Job(index=7, prompt="p")
    context.generation.state.results[7] = JobResult(
        job=job, status=JobStatus.DONE, video_path=outside
    )
    async with client_for(context) as client:
        response = await client.get("/api/jobs/7/video", headers={"X-API-Key": KEY})
        missing = await client.get("/api/jobs/99", headers={"X-API-Key": KEY})

    assert response.status_code == 404
    assert missing.status_code == 404


def free_port() -> int:
    with socket.socket() as sock:
        sock.bind(("127.0.0.1", 0))
        return sock.getsockname()[1]


async def test_server_follows_the_config_and_reports_its_state(tmp_path) -> None:
    port = free_port()
    context = make_context(tmp_path, port=port)
    logs: list[str] = []
    server = ApiServer(context, log=logs.append, dispatch_interval=0.05)
    await server.start()
    try:
        assert context.api_status.startswith("Đang chạy cho máy này")
        async with httpx.AsyncClient() as client:
            response = await client.get(
                f"http://127.0.0.1:{port}/api/status", headers={"X-API-Key": KEY}
            )
            assert response.status_code == 200
            assert (await client.get(f"http://127.0.0.1:{port}/api/status")).status_code == 401

        context.config = replace(context.config, api=replace(context.config.api, enabled=False))
        context.notify()
        await server.apply()
        assert context.api_status == "Tắt"
        assert server.address is None
        async with httpx.AsyncClient() as client:
            with pytest.raises(httpx.ConnectError):
                await client.get(f"http://127.0.0.1:{port}/api/status")

        context.config = replace(
            context.config, api=ApiConfig(enabled=True, port=port, api_key=None)
        )
        await server.apply()
        assert context.api_status.startswith("Chưa có key")
    finally:
        await server.stop()


async def test_busy_port_is_reported_instead_of_crashing(tmp_path) -> None:
    with socket.socket() as taken:
        taken.bind(("127.0.0.1", 0))
        taken.listen()
        port = taken.getsockname()[1]
        context = make_context(tmp_path, port=port)
        server = ApiServer(context, log=lambda _: None)
        await server.start()
        try:
            assert context.api_status.startswith(f"Không mở được cổng 127.0.0.1:{port}")
        finally:
            await server.stop()


@pytest.mark.parametrize(
    "kwargs",
    [
        {"api_key": "ngan-qua"},
        {"api_key": "có-dấu-0123456789abc"},
        {"port": 0},
        {"port": True},
        {"port": "8332"},
        {"host": " "},
        {"host": "a b"},
        {"enabled": "yes"},
    ],
)
def test_api_config_validation_never_echoes_the_key(kwargs) -> None:
    with pytest.raises(ConfigError) as error:
        ApiConfig(**kwargs)

    assert "ngan-qua" not in str(error.value)
    assert "có-dấu" not in str(error.value)


def test_weak_environment_key_does_not_open_the_api(monkeypatch) -> None:
    monkeypatch.setenv("MUSE_API_KEY", "short")
    assert ApiConfig(enabled=True).resolved_api_key() is None
    monkeypatch.setenv("MUSE_API_KEY", KEY)
    assert ApiConfig(enabled=True).resolved_api_key() == KEY


async def test_many_concurrent_callers_get_unique_jobs_and_never_share_an_account(
    tmp_path, monkeypatch
) -> None:
    from muse.client import MockBehavior, MockClient
    import muse.ui.batch as batch

    active: set[str] = set()
    violations: list[str] = []
    peak = {"parallel": 0}

    class TrackingClient(MockClient):
        """Ghi lại nếu một account bị hai job dùng cùng lúc."""

        async def submit(self, session, job):
            if session.account in active:
                violations.append(f"{session.account} job {job.index}")
            active.add(session.account)
            peak["parallel"] = max(peak["parallel"], len(active))
            return await super().submit(session, job)

        async def download(self, session, url, dest):
            path = await super().download(session, url, dest)
            if dest.suffix == ".mp4":
                active.discard(session.account)
            return path

    monkeypatch.setattr(
        batch,
        "create_video_client",
        lambda config: TrackingClient(
            MockBehavior(submit_delay=0.05, poll_delay=0.05, polls_until_done=2)
        ),
    )
    context = make_context(tmp_path)
    # Chế độ demo dựng pool riêng theo config.quota cho mỗi batch.
    context.config = replace(context.config, quota=QuotaPolicy(per_day=100))
    context.sessions = demo_sessions(3)
    context.pool = AccountPool(context.sessions, context.config.quota)
    queue = ApiJobQueue(context)
    headers = {"X-API-Key": KEY}

    async with client_for(context, queue) as client:
        responses = await asyncio.gather(
            *(
                client.post("/api/jobs", json={"prompt": f"user {n}", "duration": 5}, headers=headers)
                for n in range(20)
            )
        )
        ids = [response.json()["jobs"][0]["id"] for response in responses]
        deadline = asyncio.get_running_loop().time() + 60
        while len(queue) or context.generation.is_busy:
            assert asyncio.get_running_loop().time() < deadline, "batch không kết thúc"
            queue.dispatch()
            await asyncio.sleep(0.05)
        jobs = (await client.get("/api/jobs?limit=50", headers=headers)).json()["jobs"]

    assert sorted(ids) == list(range(1, 21)), "mỗi request phải có mã job riêng"
    assert {job["status"] for job in jobs} == {"done"} and len(jobs) == 20, [(job["id"], job["status"], job["error"], job["account"]) for job in jobs if job["status"] != "done"]
    assert {job["prompt"] for job in jobs} == {f"user {n}" for n in range(20)}
    assert violations == [], "một account bị hai job dùng cùng lúc"
    assert 2 <= peak["parallel"] <= 3, "phải chạy song song nhưng không quá số account"


async def test_status_shows_the_public_address_only_while_the_api_runs(tmp_path) -> None:
    context = make_context(tmp_path, port=free_port(), public_url="https://muse-api.example.com/")
    server = ApiServer(context, log=lambda _: None)
    await server.start()
    try:
        assert server.address is not None
        assert context.api_status.endswith(" · public: https://muse-api.example.com")

        context.config = replace(context.config, api=replace(context.config.api, enabled=False))
        await server.apply()
        assert server.address is None and context.api_status == "Tắt"
    finally:
        await server.stop()


def test_public_url_must_be_https() -> None:
    with pytest.raises(ConfigError):
        ApiConfig(public_url="http://muse-api.example.com")
    assert ApiConfig(public_url="https://a.example.com/").public_url == "https://a.example.com"


async def test_root_redirects_to_the_docs_without_a_key(tmp_path) -> None:
    async with client_for(make_context(tmp_path)) as client:
        response = await client.get("/")

    assert response.status_code == 307
    assert response.headers["location"] == "/docs"


def _muse_cookies(device: str = "device-1", sess: str = "sess-1") -> list[dict]:
    far = 1893456000  # 2030
    return [
        {"name": "hatch_sess", "value": sess, "domain": "muse.ai", "path": "/", "expires": far,
         "httpOnly": True, "secure": True, "sameSite": "Lax"},
        {"name": "hatch_native_auth_device", "value": device, "domain": ".muse.ai", "path": "/",
         "expires": far, "httpOnly": True, "secure": True},
        {"name": "__Host-hatch_one_tap", "value": "tap", "domain": "muse.ai", "path": "/", "secure": True},
        {"name": "datr", "value": "d", "domain": ".muse.ai", "path": "/", "expires": far},
    ]


async def test_pushed_sessions_join_the_pool_and_repeat_pushes_update(tmp_path) -> None:
    context = make_context(tmp_path, with_accounts=False)
    headers = {"X-API-Key": KEY}
    body = {"sessions": [{
        "label": "account-muse",
        "cookies": _muse_cookies(),
        "proxy": "socks5://user:pass@1.2.3.4:1080",
        "user_agent": "Mozilla/5.0 Test",
    }]}
    async with client_for(context) as client:
        assert (await client.post("/api/sessions", json=body)).status_code == 401
        probe = await client.post("/api/sessions", json={"sessions": []}, headers=headers)
        assert probe.status_code == 200 and probe.json() == {
            "ok": True, "accepted": 0, "rejected": 0, "published": True, "results": []
        }, "danh sách rỗng = chỉ kiểm tra key"

        first = (await client.post("/api/sessions", json=body, headers=headers)).json()
        assert first["ok"] and first["accepted"] == 1 and first["published"]
        result = first["results"][0]
        account = result["account"]
        assert account.startswith("muse-account-") and result["status"] == "new"
        assert result["expires_at"].startswith("2030")
        assert [session.account for session in context.sessions] == [account]
        assert context.pool is not None and len(context.pool.snapshot()) == 1
        assert context.sessions[0].user_agent == "Mozilla/5.0 Test"
        assert "1.2.3.4" in (context.sessions[0].proxy or "")
        assert (tmp_path / "sessions" / f"{account}.json").is_file()
        assert "pass" not in json.dumps(first), "không trả lại mật khẩu proxy"

        # Đẩy lại (cookie mới của cùng thiết bị) = cập nhật đúng account đó, không nhân đôi.
        body["sessions"][0]["cookies"] = _muse_cookies(sess="sess-2")
        again = (await client.post("/api/sessions", json=body, headers=headers)).json()
        assert again["results"][0] == {**again["results"][0], "account": account, "status": "updated"}
        assert len(context.sessions) == 1

        foreign = {"sessions": [{"label": "lạ", "cookies": [{"name": "sid", "value": "1", "domain": "example.com"}]}]}
        bad = (await client.post("/api/sessions", json=foreign, headers=headers)).json()
        assert bad["ok"] is False and bad["rejected"] == 1 and bad["results"][0]["error"]
        assert len(context.sessions) == 1
