from __future__ import annotations

import asyncio
import json
import ssl
import uuid
from collections.abc import Callable
from pathlib import Path
from typing import Any

import pytest

from muse.accounts import AccountPool, QuotaPolicy
from muse.client import ClientError, MockBehavior, MockClient, PollResult, ProgressStage, SubmitResult
from muse.config import RunnerConfig
from muse.jobs import Job, build_jobs
from muse.runner import JobStatus, Runner
from muse.session_store import Session
from muse.ui.workers_panel import worker_rows
from muse.workers.agent import (
    LICENSE_NONE,
    LICENSE_SAME,
    WorkerAgent,
    WorkerIdentity,
    WorkerRejected,
    WorkerSettings,
    describe_connect_error,
    tls_context,
)
from muse.workers.distributed import LOCAL, LOCAL_LABEL, DistributedClient
from muse.workers.hub import STATUS_ONLINE, STATUS_PENDING, WorkerHub
from muse.workers.protocol import (
    FEATURE_DOWNLOAD,
    PROTOCOL_VERSION,
    WorkerLostError,
    error_from_wire,
    error_to_wire,
    poll_from_wire,
    poll_to_wire,
    session_from_wire,
    session_to_wire,
)
from muse.workers.registry import WorkerRegistry
from muse.workers.transport import MemoryTransport

FAST = MockBehavior(submit_delay=0.02, poll_delay=0.02, polls_until_done=2)


def session(account: str, proxy: str | None = "http://p1.example:8000") -> Session:
    return Session(
        account=account,
        cookies={"hatch_sess": f"sid-{account}", "hatch_native_auth_device": account},
        local_storage={"k": "v"},
        source=Path(f"{account}.json"),
        proxy=proxy,
        user_agent="Mozilla/5.0 test",
    )


def make_hub(tmp_path: Path, *, grace: float = 90.0) -> WorkerHub:
    return WorkerHub(
        WorkerRegistry(None),
        settings=lambda: {"mode": "demo"},
        capture_dir=lambda: tmp_path / "errors",
        grace=grace,
    )


def make_agent(
    tmp_path: Path,
    name: str,
    *,
    factory: Callable[[dict[str, Any]], Any] | None = None,
    identity: WorkerIdentity | None = None,
    local_grace: float = 60.0,
) -> WorkerAgent:
    return WorkerAgent(
        WorkerSettings("http://master", name, None, tmp_path / name),
        identity or WorkerIdentity(uuid.uuid4().hex, "s" * 32),
        client_factory=factory or (lambda _settings: MockClient(FAST)),
        local_grace=local_grace,
        stats_interval=0.05,
    )


class Link:
    """Một kết nối máy worker ↔ máy chủ trong bộ nhớ."""

    def __init__(self, hub: WorkerHub, agent: WorkerAgent) -> None:
        self.master, self.worker = MemoryTransport.pair()
        self.serve = asyncio.create_task(hub.serve(self.master, address="10.0.0.9"))
        self.session = asyncio.create_task(agent.run_session(self.worker))

    async def cut(self) -> None:
        await self.master.close()
        await asyncio.gather(self.serve, self.session, return_exceptions=True)


async def wait_for(predicate: Callable[[], bool], timeout: float = 5.0) -> None:
    deadline = asyncio.get_running_loop().time() + timeout
    while not predicate():
        assert asyncio.get_running_loop().time() < deadline, "hết giờ chờ điều kiện"
        await asyncio.sleep(0.01)


async def online_worker(hub: WorkerHub, tmp_path: Path, name: str, *, max_jobs: int = 2, **kwargs: Any):
    agent = make_agent(tmp_path, name, **kwargs)
    link = Link(hub, agent)
    machine_id = agent.identity.machine_id
    await wait_for(lambda: hub.status(machine_id) == STATUS_PENDING)
    hub.approve(machine_id)
    hub.set_max_jobs(machine_id, max_jobs)
    await wait_for(lambda: hub.status(machine_id) == STATUS_ONLINE)
    return agent, link, machine_id


# ---- giao thức -----------------------------------------------------------------


def test_session_and_results_survive_the_wire() -> None:
    original = session("muse-account-abc")
    restored = session_from_wire(json.loads(json.dumps(session_to_wire(original))))

    assert restored.account == original.account
    assert restored.cookies == original.cookies
    assert restored.proxy == original.proxy
    assert restored.user_agent == original.user_agent
    poll = PollResult(done=True, video_url="https://v", fallback_video_urls=("https://a",), ready_in_seconds=12.0)
    assert poll_from_wire(json.loads(json.dumps(poll_to_wire(poll)))) == poll


def test_client_errors_keep_everything_the_runner_classifies_on(tmp_path: Path) -> None:
    shot = tmp_path / "shot.png"
    shot.write_bytes(b"png")
    error = ClientError(
        "Muse từ chối http://user:pass@proxy:1", 200, '{"code":1001}', request_accepted=True,
        credits_consumed=False, request_id="r1", conversation_id="c1", retry_safe=True,
    )
    error.screenshot = shot

    restored, screenshot = error_from_wire(json.loads(json.dumps(error_to_wire(error))))

    assert isinstance(restored, ClientError)
    assert "pass" not in str(restored), "không lộ mật khẩu proxy"
    assert (restored.status_code, restored.body, restored.request_accepted) == (200, '{"code":1001}', True)
    assert (restored.credits_consumed, restored.retry_safe, restored.conversation_id) == (False, True, "c1")
    assert screenshot is not None and screenshot["name"] == "shot.png"
    timeout, _ = error_from_wire(error_to_wire(TimeoutError("chậm")))
    assert type(timeout).__name__ == "RemoteNetworkError", "lỗi mạng vẫn là tạm thời"


def test_registry_persists_and_survives_a_broken_file(tmp_path: Path) -> None:
    path = tmp_path / "workers.json"
    registry = WorkerRegistry(path)
    registry.add_pending("machine-0001", "XEON-01", "hash")
    registry.records["machine-0001"].approved = True
    registry.max_total = 80
    registry.save()

    again = WorkerRegistry(path)
    assert again.max_total == 80 and again.records["machine-0001"].approved

    path.write_text("{hỏng", encoding="utf-8")
    assert WorkerRegistry(path).records == {}
    assert (tmp_path / "workers.broken.json").exists()


# ---- kết nối & duyệt -----------------------------------------------------------


async def test_new_machine_waits_for_approval_then_receives_work(tmp_path: Path) -> None:
    hub = make_hub(tmp_path)
    agent = make_agent(tmp_path, "XEON-01")
    link = Link(hub, agent)
    machine_id = agent.identity.machine_id

    await wait_for(lambda: hub.status(machine_id) == STATUS_PENDING)
    assert hub.remote_capacity() == 0, "chưa duyệt thì không nhận job"
    await wait_for(lambda: "Chờ duyệt" in agent.status)
    # Máy chờ duyệt vẫn báo CPU/RAM để biết nên cho chạy bao nhiêu job.
    await wait_for(lambda: "running" in hub.remotes[machine_id].stats)

    hub.approve(machine_id)
    await wait_for(lambda: hub.status(machine_id) == STATUS_ONLINE)
    assert hub.remote_capacity() == 30
    assert hub.registry.records[machine_id].address == "10.0.0.9"
    await link.cut()


async def test_wrong_secret_and_old_protocol_are_rejected(tmp_path: Path) -> None:
    hub = make_hub(tmp_path)
    agent, link, machine_id = await online_worker(hub, tmp_path, "XEON-01")
    impostor = make_agent(tmp_path, "XEON-01", identity=WorkerIdentity(machine_id, "x" * 32))
    master, worker = MemoryTransport.pair()
    serve = asyncio.create_task(hub.serve(master))

    with pytest.raises(WorkerRejected, match="sai khoá máy"):
        await impostor.run_session(worker)
    await serve
    assert hub.status(machine_id) == STATUS_ONLINE, "máy thật không bị đá ra"

    master, worker = MemoryTransport.pair()
    serve = asyncio.create_task(hub.serve(master))
    await worker.send({"type": "hello", "protocol": PROTOCOL_VERSION + 1, "machine_id": "m" * 12,
                       "instance": "i" * 12, "secret": "s" * 32, "name": "OLD"})
    reply = await worker.receive()
    assert reply["type"] == "rejected" and "phiên bản" in reply["reason"]
    await serve
    await link.cut()


# ---- chia job ------------------------------------------------------------------


async def test_master_only_jobs_and_proxy_affinity(tmp_path: Path) -> None:
    hub = make_hub(tmp_path)
    _, link_a, worker_a = await online_worker(hub, tmp_path, "XEON-A", max_jobs=2)
    _, link_b, worker_b = await online_worker(hub, tmp_path, "XEON-B", max_jobs=2)
    client = DistributedClient(MockClient(FAST), hub, local_slots=1)
    video = Job(index=1, prompt="p")

    assert client.capacity() == 5
    assert client._choose(session("no-proxy", proxy=None), video) == LOCAL
    assert client._choose(session("acc-x"), video) in {worker_a, worker_b}
    hub.remotes[worker_a].features = frozenset()
    hub.remotes[worker_b].features = frozenset()
    assert client._choose(session("acc-x"), video) == LOCAL, (
        "máy worker không giao được file kết quả thì không nhận job"
    )
    hub.remotes[worker_a].features = frozenset({FEATURE_DOWNLOAD})
    hub.remotes[worker_b].features = frozenset({FEATURE_DOWNLOAD})

    first = await client.submit(session("acc-1", proxy="http://shared.example:1"), video)
    target = client._bindings["acc-1"]
    assert target in {worker_a, worker_b}
    assert client._choose(session("acc-2", proxy="http://shared.example:1"), video) == target, (
        "cùng proxy thì về cùng máy: một proxy một trình duyệt"
    )
    assert client.machine_of("acc-1") in {"XEON-A", "XEON-B"}
    poll = await client.poll(session("acc-1", proxy="http://shared.example:1"), first.task_id)
    assert isinstance(poll, PollResult)
    await client.close_account(session("acc-1"))
    assert client.running_on(target) == 0
    await client.aclose()
    await link_a.cut()
    await link_b.cut()


async def test_master_can_hand_every_job_to_the_workers(tmp_path: Path) -> None:
    path = tmp_path / "workers.json"
    hub = WorkerHub(WorkerRegistry(path), settings=lambda: {"mode": "demo"},
                    capture_dir=lambda: tmp_path / "errors")
    client = DistributedClient(MockClient(FAST), hub, local_slots=3)
    hub.set_master_runs_jobs(False)
    assert WorkerRegistry(path).master_runs_jobs is False, "lưu vào workers.json"
    assert client.capacity() == 1, "chưa có máy worker: vẫn một luồng ngồi chờ"
    video = Job(index=1, prompt="p")
    assert client._choose(session("acc-1"), video) is None

    _, link, worker = await online_worker(hub, tmp_path, "XEON-A", max_jobs=2)
    assert client.capacity() == 2
    assert client._choose(session("acc-1"), video) == worker
    assert client._choose(session("no-proxy", proxy=None), video) is None, "account không proxy bị bỏ qua"
    client._bindings.update({"x1": worker, "x2": worker})
    assert client._choose(session("acc-1"), video) is None, "máy worker đầy thì chờ, không về máy chủ"
    client._bindings.clear()

    sessions = (session("no-proxy", proxy=None),) + tuple(
        session(f"acc-{n}", proxy=f"http://p{n}.example:80") for n in range(6)
    )
    runner = Runner(AccountPool(sessions, QuotaPolicy(per_day=5)), client,
                    RunnerConfig(concurrency=client.capacity(), poll_interval=0.02), tmp_path / "out")
    results = await runner.run(build_jobs(tuple(f"p{n}" for n in range(4))))
    assert [r.status for r in results] == [JobStatus.DONE] * 4
    assert {r.machine for r in results} == {"XEON-A"}, "máy chủ không mở trình duyệt nào"
    assert all(r.account != "no-proxy" for r in results)

    hub.set_master_runs_jobs(True)
    assert client.capacity() == 5 and client._choose(session("no-proxy", proxy=None), video) == LOCAL
    await client.aclose()
    await link.cut()


def test_worker_builds_the_same_hidden_muse_client_as_the_master(tmp_path: Path) -> None:
    from muse.muse_client import CloakMuseClient
    from muse.workers.agent import make_client

    client = make_client(
        {"mode": "real", "video_template": "V {prompt}", "max_nudges": 1}, tmp_path, None
    )
    assert isinstance(client, CloakMuseClient)
    assert client._headless is True, "chế độ real luôn chạy ẩn"
    assert client._video_template == "V {prompt}" and client._max_nudges == 1


async def test_runner_spreads_jobs_over_machines_within_their_limits(tmp_path: Path) -> None:
    hub = make_hub(tmp_path)
    _, link_a, worker_a = await online_worker(hub, tmp_path, "XEON-A", max_jobs=2)
    _, link_b, worker_b = await online_worker(hub, tmp_path, "XEON-B", max_jobs=3)
    sessions = tuple(session(f"acc-{n}", proxy=f"http://p{n}.example:80") for n in range(12))
    pool = AccountPool(sessions, QuotaPolicy(per_day=5))
    client = DistributedClient(MockClient(FAST), hub, local_slots=1)
    runner = Runner(pool, client, RunnerConfig(concurrency=client.capacity(), poll_interval=0.02),
                    tmp_path / "out")
    peaks = {LOCAL: 0, worker_a: 0, worker_b: 0}

    async def watch() -> None:
        while True:
            for target in peaks:
                peaks[target] = max(peaks[target], client.running_on(target))
            await asyncio.sleep(0.005)

    watcher = asyncio.create_task(watch())
    results = await runner.run(build_jobs(tuple(f"prompt {n}" for n in range(12))))
    watcher.cancel()

    assert [r.status for r in results] == [JobStatus.DONE] * 12
    assert {r.machine for r in results} >= {"XEON-A", "XEON-B"}
    assert all(r.video_path is not None and r.video_path.exists() for r in results), "máy chủ tự tải video"
    assert peaks[worker_a] <= 2 and peaks[worker_b] <= 3 and peaks[LOCAL] <= 1
    assert peaks[worker_a] == 2 and peaks[worker_b] == 3, "dùng hết chỗ của mỗi máy"
    await client.aclose()
    await link_a.cut()
    await link_b.cut()


class BrokenBrowserClient(MockClient):
    """Máy worker hỏng: trang Muse không hiện nút tạo video kịp."""

    async def submit(self, session: Session, job: Job) -> SubmitResult:
        raise ClientError("submit Muse thất bại: Timeout 30000ms exceeded.", 503)


async def test_retry_avoids_the_machine_that_just_failed_the_job(tmp_path: Path) -> None:
    hub = make_hub(tmp_path)
    _, link_bad, bad = await online_worker(
        hub, tmp_path, "XEON-BAD", max_jobs=5, factory=lambda _s: BrokenBrowserClient(FAST)
    )
    _, link_ok, ok = await online_worker(hub, tmp_path, "XEON-OK", max_jobs=2)
    client = DistributedClient(MockClient(FAST), hub, local_slots=1)
    job = Job(index=7, prompt="p")

    with pytest.raises(ClientError, match="Timeout"):
        await client.submit(session("acc-1"), job)
    await client.close_account(session("acc-1"))
    assert client._choose(session("acc-2", proxy="http://p2.example:1"), job) == ok
    assert client._choose(session("acc-2", proxy="http://p2.example:1"), Job(index=8, prompt="p")) == bad, (
        "job khác vẫn chia theo chỗ trống"
    )
    # Máy khác và máy chủ đều đầy: thử lại trên máy vừa hỏng còn hơn đứng chờ.
    client._bindings.update({"x1": ok, "x2": ok, "x3": LOCAL})
    assert client._choose(session("acc-2", proxy="http://p2.example:1"), job) == bad
    await client.aclose()

    # Cả lượt chạy: máy hỏng trống nhiều nhất nhưng lần thử lại phải sang máy tốt.
    sessions = tuple(session(f"acc-{n}", proxy=f"http://p{n}.example:80") for n in range(4))
    client = DistributedClient(MockClient(FAST), hub, local_slots=1)
    runner = Runner(AccountPool(sessions, QuotaPolicy(per_day=5)), client,
                    RunnerConfig(concurrency=1, poll_interval=0.02, max_retries=2), tmp_path / "out")
    results = await runner.run(build_jobs(("p",)))

    assert results[0].status == JobStatus.DONE
    assert results[0].machine == "XEON-OK" and results[0].attempts == 2
    await client.aclose()
    await link_bad.cut()
    await link_ok.cut()


async def test_machine_joining_mid_batch_adds_threads(tmp_path: Path) -> None:
    hub = make_hub(tmp_path)
    slow = MockBehavior(submit_delay=0.05, poll_delay=0.05, polls_until_done=2)
    sessions = tuple(session(f"acc-{n}", proxy=f"http://p{n}.example:80") for n in range(10))
    client = DistributedClient(MockClient(slow), hub, local_slots=1)
    runner = Runner(AccountPool(sessions, QuotaPolicy(per_day=5)), client,
                    RunnerConfig(concurrency=client.capacity(), poll_interval=0.02), tmp_path / "out")
    client.on_capacity_change(runner.set_concurrency)
    run = asyncio.create_task(runner.run(build_jobs(tuple(f"p{n}" for n in range(10)))))

    await asyncio.sleep(0.05)
    _, link, _ = await online_worker(hub, tmp_path, "XEON-LATE", max_jobs=4)
    results = await run

    assert all(r.status == JobStatus.DONE for r in results)
    assert any(r.machine == "XEON-LATE" for r in results), "máy vào giữa chừng cũng nhận job"
    assert any(r.machine == LOCAL_LABEL for r in results)
    await client.aclose()
    await link.cut()


async def test_reference_images_are_sent_once_and_cached(tmp_path: Path) -> None:
    seen: list[bytes] = []

    class RecordingClient(MockClient):
        async def submit(self, session: Session, job: Job) -> SubmitResult:
            seen.extend(Path(path).read_bytes() for path in job.references)
            return await super().submit(session, job)

    hub = make_hub(tmp_path)
    agent, link, _ = await online_worker(hub, tmp_path, "XEON-A", factory=lambda _s: RecordingClient(FAST))
    reference = tmp_path / "ref.png"
    reference.write_bytes(b"\x89PNG anh tham chieu")
    client = DistributedClient(MockClient(FAST), hub, local_slots=1)
    fetches = 0
    original = hub.remotes[agent.identity.machine_id]._serve_call

    async def counting(message: dict[str, Any]) -> None:
        nonlocal fetches
        fetches += 1
        await original(message)

    hub.remotes[agent.identity.machine_id]._serve_call = counting  # type: ignore[method-assign]
    for index in (1, 2):
        account = session(f"acc-{index}", proxy=f"http://p{index}.example:80")
        await client.submit(account, Job(index=index, prompt="p", references=(str(reference),)))
        await client.close_account(account)

    assert seen == [reference.read_bytes()] * 2
    assert fetches == 1, "ảnh đã có trên máy worker thì không gửi lại"
    await client.aclose()
    await link.cut()


# ---- mất kết nối ---------------------------------------------------------------


async def test_short_disconnect_keeps_the_job_and_delivers_its_result(tmp_path: Path) -> None:
    hub = make_hub(tmp_path)
    slow = MockBehavior(submit_delay=0.4, poll_delay=0.02, polls_until_done=1)
    agent, link, machine_id = await online_worker(hub, tmp_path, "XEON-A", factory=lambda _s: MockClient(slow))
    client = DistributedClient(MockClient(FAST), hub, local_slots=1)
    account = session("acc-1")

    submit = asyncio.create_task(client.submit(account, Job(index=1, prompt="p")))
    await asyncio.sleep(0.1)
    await link.cut()
    assert hub.status(machine_id) != STATUS_ONLINE
    relink = Link(hub, agent)

    result = await asyncio.wait_for(submit, 3.0)
    assert result.task_id.startswith(machine_id)
    assert (await client.poll(account, result.task_id)).done
    await client.aclose()
    await relink.cut()


async def test_worker_restart_or_long_outage_never_resubmits_a_started_prompt(tmp_path: Path) -> None:
    hub = make_hub(tmp_path)
    slow = MockBehavior(submit_delay=5.0, poll_delay=0.02, polls_until_done=1)
    agent, link, _ = await online_worker(hub, tmp_path, "XEON-A", factory=lambda _s: MockClient(slow))
    client = DistributedClient(MockClient(FAST), hub, local_slots=1)

    submit = asyncio.create_task(client.submit(session("acc-1"), Job(index=1, prompt="p")))
    await wait_for(lambda: client._stages.get(1) == ProgressStage.ENTER_PROMPT)
    await link.cut()
    restarted = make_agent(tmp_path, "XEON-A", identity=agent.identity)
    relink = Link(hub, restarted)

    with pytest.raises(ClientError) as caught:
        await asyncio.wait_for(submit, 3.0)
    assert caught.value.request_accepted, "đã bắt đầu nhập prompt: không tự gửi lại"
    await agent.aclose()
    await client.aclose()
    await relink.cut()


async def test_lost_worker_before_typing_is_safe_to_retry(tmp_path: Path) -> None:
    hub = make_hub(tmp_path, grace=0.2)

    class Stuck(MockClient):
        async def submit(self, session: Session, job: Job) -> SubmitResult:
            await asyncio.sleep(10)
            raise AssertionError

    agent, link, machine_id = await online_worker(hub, tmp_path, "XEON-A", factory=lambda _s: Stuck(FAST))
    client = DistributedClient(MockClient(FAST), hub, local_slots=1)
    submit = asyncio.create_task(client.submit(session("acc-1"), Job(index=1, prompt="p")))
    await wait_for(lambda: hub.remotes[machine_id].pending_calls == 1)
    await link.cut()

    with pytest.raises(ClientError) as caught:
        await asyncio.wait_for(submit, 3.0)
    assert not caught.value.request_accepted
    assert caught.value.status_code == 503
    with pytest.raises(WorkerLostError):
        await hub.remotes[machine_id].call("poll", {})
    await agent.aclose()
    await client.aclose()


async def test_cancelled_poll_is_cancelled_on_the_worker(tmp_path: Path) -> None:
    hub = make_hub(tmp_path)
    started = asyncio.Event()
    cancelled = asyncio.Event()

    class Hanging(MockClient):
        async def poll(self, session: Session, task_id: str) -> PollResult:
            started.set()
            try:
                await asyncio.sleep(10)
            except asyncio.CancelledError:
                cancelled.set()
                raise
            raise AssertionError

    agent, link, _ = await online_worker(hub, tmp_path, "XEON-A", factory=lambda _s: Hanging(FAST))
    client = DistributedClient(MockClient(FAST), hub, local_slots=1)
    account = session("acc-1")
    submitted = await client.submit(account, Job(index=1, prompt="p"))
    poll = asyncio.create_task(client.poll(account, submitted.task_id))
    await asyncio.wait_for(started.wait(), 2)
    poll.cancel()

    await asyncio.wait_for(cancelled.wait(), 2)
    await client.aclose()
    await link.cut()


async def test_errors_on_the_worker_reach_the_runner_with_screenshot(tmp_path: Path) -> None:
    hub = make_hub(tmp_path)
    shot = tmp_path / "worker-shot.png"
    shot.write_bytes(b"png-bytes")

    class LoggedOut(MockClient):
        async def submit(self, session: Session, job: Job) -> SubmitResult:
            error = ClientError("user not logged in", 401, '{"message":"user not logged in"}')
            error.screenshot = shot
            raise error

    _, link, _ = await online_worker(hub, tmp_path, "XEON-A", factory=lambda _s: LoggedOut(FAST))
    client = DistributedClient(MockClient(FAST), hub, local_slots=1)

    with pytest.raises(ClientError) as caught:
        await client.submit(session("acc-1"), Job(index=1, prompt="p"))
    assert caught.value.status_code == 401
    assert caught.value.screenshot is not None
    assert caught.value.screenshot.read_bytes() == b"png-bytes"
    assert caught.value.screenshot.parent == tmp_path / "errors" / "XEON-A"
    await client.aclose()
    await link.cut()


async def test_only_approved_machines_receive_the_pro_license(tmp_path: Path, monkeypatch) -> None:
    import muse.cloak_license as cloak_license

    installed: list[str] = []
    monkeypatch.setattr(cloak_license, "current_license_key", lambda: None)
    monkeypatch.setattr(cloak_license, "save_license_key", lambda key: installed.append(key))
    hub = WorkerHub(
        WorkerRegistry(None),
        settings=lambda: {"mode": "demo", "cloak_license": "cb_test_key_1234"},
        capture_dir=lambda: tmp_path / "errors",
    )
    agent = make_agent(tmp_path, "XEON-A")
    link = Link(hub, agent)
    await wait_for(lambda: "Chờ duyệt" in agent.status)
    assert installed == [], "máy chưa duyệt không nhận key"

    hub.approve(agent.identity.machine_id)
    await wait_for(lambda: installed == ["cb_test_key_1234"])
    await wait_for(lambda: hub.remotes[agent.identity.machine_id].stats.get("pro") is True)
    assert worker_rows(hub, "UTC")[0]["license"] == "Pro"
    await link.cut()


@pytest.mark.parametrize(
    ("master_key", "worker_key", "pro", "note"),
    [
        ("cb_test_key_1234", "cb_test_key_1234", True, LICENSE_SAME),  # đã có sẵn: vẫn báo rõ
        (None, None, False, LICENSE_NONE),  # máy chủ chưa có key: worker chạy Free
    ],
)
async def test_worker_always_reports_its_license_state(
    tmp_path: Path, monkeypatch, caplog, master_key, worker_key, pro, note
) -> None:
    import muse.cloak_license as cloak_license

    installed: list[str] = []
    monkeypatch.setattr(cloak_license, "current_license_key", lambda: worker_key)
    monkeypatch.setattr(cloak_license, "save_license_key", lambda key: installed.append(key))
    hub = WorkerHub(
        WorkerRegistry(None),
        settings=lambda: {"mode": "demo", "cloak_license": master_key},
        capture_dir=lambda: tmp_path / "errors",
    )
    agent = make_agent(tmp_path, "XEON-A")
    with caplog.at_level("INFO", logger="muse.worker"):
        link = Link(hub, agent)
        await wait_for(lambda: "Chờ duyệt" in agent.status)
        hub.approve(agent.identity.machine_id)
        await wait_for(lambda: hub.remotes[agent.identity.machine_id].stats.get("pro") is pro)

    assert installed == []
    assert [r.getMessage() for r in caplog.records].count(note) == 1
    assert worker_rows(hub, "UTC")[0]["license"] == ("Pro" if pro else "Free")
    await link.cut()


async def test_removed_then_reapproved_machine_never_gets_stale_results(tmp_path: Path) -> None:
    hub = make_hub(tmp_path)
    agent, link, machine_id = await online_worker(hub, tmp_path, "XEON-A")
    first_client = DistributedClient(MockClient(FAST), hub, local_slots=1)
    first = await first_client.submit(session("acc-1"), Job(index=1, prompt="p"))
    await first_client.close_account(session("acc-1"))
    await first_client.aclose()

    # Xoá máy: MuseWorker vẫn chạy và còn nhớ kết quả cũ, tự nối lại thành máy chờ duyệt.
    await hub.remove(machine_id)
    await asyncio.gather(link.serve, return_exceptions=True)
    relink = Link(hub, agent)
    await wait_for(lambda: hub.status(machine_id) == STATUS_PENDING)
    hub.approve(machine_id)
    await wait_for(lambda: hub.status(machine_id) == STATUS_ONLINE)

    client = DistributedClient(MockClient(FAST), hub, local_slots=1)
    second = await client.submit(session("acc-2"), Job(index=2, prompt="p"))
    assert second.conversation_id != first.conversation_id, "không nhận nhầm kết quả của lệnh cũ"
    await client.aclose()
    await relink.cut()


async def test_second_machine_with_a_copied_identity_is_turned_away(tmp_path: Path) -> None:
    hub = make_hub(tmp_path)
    agent, link, machine_id = await online_worker(hub, tmp_path, "XEON-A")
    copy = make_agent(tmp_path, "XEON-COPY", identity=agent.identity)
    master, worker = MemoryTransport.pair()
    serve = asyncio.create_task(hub.serve(master))

    with pytest.raises(WorkerRejected, match="cùng mã máy"):
        await copy.run_session(worker)
    await serve
    assert hub.status(machine_id) == STATUS_ONLINE
    assert hub.remotes[machine_id].hello_instance == agent.instance, "máy thật giữ kết nối"
    await link.cut()


def test_worker_trusts_bundled_roots_even_when_windows_store_lacks_them() -> None:
    # Tunnel dùng chứng chỉ Let's Encrypt (gốc ISRG Root X1/X2); máy Windows mới
    # chưa có gốc này trong kho nên kết nối wss phải mang theo bộ gốc certifi.
    roots = {
        dict(item[0] for item in cert["subject"]).get("commonName")
        for cert in tls_context().get_ca_certs()
    }
    assert {"ISRG Root X1", "ISRG Root X2"} <= roots


def test_ssl_errors_say_why_and_point_at_the_clock() -> None:
    error = ssl.SSLCertVerificationError(1, "certificate verify failed")
    error.verify_code, error.verify_message = 9, "certificate is not yet valid"
    assert describe_connect_error(error) == (
        "chứng chỉ HTTPS không hợp lệ: certificate is not yet valid — kiểm tra ngày giờ của máy"
    )
    error.verify_code, error.verify_message = 20, "unable to get local issuer certificate"
    assert describe_connect_error(error) == "chứng chỉ HTTPS không hợp lệ: unable to get local issuer certificate"
    assert describe_connect_error(ConnectionRefusedError()) == "ConnectionRefusedError"


async def test_jobs_of_one_account_stack_on_its_machine_and_end_one_by_one(tmp_path: Path) -> None:
    hub = make_hub(tmp_path)
    _, link, worker = await online_worker(hub, tmp_path, "XEON-A", max_jobs=2)
    client = DistributedClient(MockClient(FAST), hub, local_slots=1)
    account = session("acc-1")

    first = await client.submit(account, Job(index=1, prompt="a"))
    assert client._bindings["acc-1"] == worker
    assert client._choose(account, Job(index=2, prompt="b")) == worker, (
        "job thêm của account vào đúng máy đang mở account đó"
    )
    second = await client.submit(account, Job(index=2, prompt="b"))
    assert client.running_on(worker) == 2
    assert client._choose(account, Job(index=3, prompt="c")) is None, "máy đó đã đủ job"

    await client.end_job(account, 1, first.task_id)
    assert client.running_on(worker) == 1
    assert client._bindings["acc-1"] == worker, "còn job thì account vẫn gắn với máy"
    await client.end_job(account, 2, second.task_id)
    assert client.running_on(worker) == 0
    assert "acc-1" not in client._bindings
    await client.end_job(account, 3, None)  # lượt chưa giữ được chỗ: không trả nhầm chỗ của ai

    hub.remotes[worker].features = frozenset({FEATURE_DOWNLOAD})
    await client.submit(account, Job(index=4, prompt="d"))
    assert client._choose(account, Job(index=5, prompt="e")) is None, (
        "máy worker bản cũ: một job mỗi account"
    )
    await client.aclose()
    await link.cut()
