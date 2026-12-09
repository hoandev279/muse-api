from __future__ import annotations

import asyncio
import socket
import sqlite3
import uuid
from dataclasses import replace
from pathlib import Path

import uvicorn
from nicegui import ui
from nicegui.testing import user_simulation

from muse.accounts import AccountPool, QuotaPolicy
from muse.config import ApiConfig, ClientConfig, Config, RunnerConfig
from muse.jobs import Job, build_jobs
from muse.runner import JobResult, JobStatus
from muse.session_store import Session
from muse.ui.api_server import ApiJobQueue, build_api_app
from muse.ui.batch import launch_batch
from muse.ui.context import AppContext
from muse.ui.job_history_store import JobHistoryStore
from muse.ui.result_period import by_machine
from muse.ui.workers_panel import build_workers_tab, create_worker_hub
from muse.workers.agent import WorkerAgent, WorkerIdentity, WorkerSettings
from muse.workers.distributed import LOCAL_LABEL
from muse.workers.hub import STATUS_ONLINE, STATUS_PENDING
from muse.workers.protocol import MAX_MESSAGE_BYTES
from test_workers import Link, make_agent, wait_for

KEY = "test-key-0123456789abcdef"


def proxied_sessions(count: int) -> tuple[Session, ...]:
    return tuple(
        Session(
            account=f"acc-{n}",
            cookies={"hatch_sess": f"sid-{n}"},
            local_storage={},
            source=Path(f"acc-{n}.json"),
            proxy=f"http://p{n}.example:80",
        )
        for n in range(count)
    )


def make_context(tmp_path: Path, *, concurrency: int = 4) -> AppContext:
    config = Config(
        tmp_path / "sessions",
        tmp_path / "output",
        client=ClientConfig(mode="demo"),
        runner=RunnerConfig(concurrency=concurrency, poll_interval=0.05),
        api=ApiConfig(enabled=True, api_key=KEY),
    )
    context = AppContext(config=config, root=tmp_path)
    context.sessions = proxied_sessions(8)
    context.pool = AccountPool(context.sessions, QuotaPolicy(per_day=10))
    context.worker_hub = create_worker_hub(context)
    return context


async def test_workers_tab_shows_new_machine_and_approves_it(tmp_path: Path) -> None:
    context = make_context(tmp_path)
    hub = context.worker_hub
    agent = make_agent(tmp_path, "XEON-UI")
    link = Link(hub, agent)
    machine_id = agent.identity.machine_id
    await wait_for(lambda: hub.status(machine_id) == STATUS_PENDING)

    async with user_simulation(root=lambda: build_workers_tab(context)) as user:
        await user.open("/")
        await user.should_see("Tổng 4 job chạy cùng lúc: máy chủ 4 + 0 máy worker 0")
        table = user.find(kind=ui.table)
        row = next(iter(table.elements)).rows[0]
        assert (row["name"], row["status"], row["address"]) == ("XEON-UI", STATUS_PENDING, "10.0.0.9")

        table.trigger("approve", machine_id)
        await wait_for(lambda: hub.status(machine_id) == STATUS_ONLINE)
        await user.should_see("máy chủ 4 + 1 máy worker 30")

        table.trigger("set_max_jobs", {"id": machine_id, "value": "12"})
        assert hub.registry.records[machine_id].max_jobs == 12
        await user.should_see("Tổng 16 job")

        table.trigger("pause", machine_id)
        assert hub.remote_capacity() == 0, "tạm dừng thì không nhận job mới"
        table.trigger("resume", machine_id)
        assert hub.remote_capacity() == 12
    await link.cut()


async def test_batch_runs_on_a_worker_over_a_real_websocket(tmp_path: Path) -> None:
    context = make_context(tmp_path, concurrency=1)
    app = build_api_app(context, ApiJobQueue(context))
    sock = socket.create_server(("127.0.0.1", 0))
    port = sock.getsockname()[1]
    server = uvicorn.Server(
        uvicorn.Config(app, log_config=None, access_log=False, lifespan="off", ws_max_size=MAX_MESSAGE_BYTES)
    )
    serving = asyncio.create_task(server.serve(sockets=[sock]))
    agent = WorkerAgent(
        WorkerSettings(f"http://127.0.0.1:{port}", "XEON-WS", None, tmp_path / "worker"),
        WorkerIdentity(uuid.uuid4().hex, "s" * 32),
        stats_interval=0.1,
    )
    running = asyncio.create_task(agent.run_forever())
    hub = context.worker_hub
    try:
        machine_id = agent.identity.machine_id
        await wait_for(lambda: hub.status(machine_id) == STATUS_PENDING, timeout=15)
        assert hub.registry.records[machine_id].address == "127.0.0.1"
        hub.approve(machine_id)
        await wait_for(lambda: hub.status(machine_id) == STATUS_ONLINE, timeout=10)

        launch_batch(context, build_jobs(tuple(f"prompt {n}" for n in range(6))), replace_all=True)
        await wait_for(lambda: not context.generation.is_busy, timeout=60)
        context.generation.drain()

        results = list(context.generation.state.results.values())
        assert [r.status for r in results] == [JobStatus.DONE] * 6
        assert {r.machine for r in results} >= {"XEON-WS"}
        assert all(r.video_path is not None and r.video_path.exists() for r in results)
        rows = {row["machine"] for row in context.generation.state.rows}
        assert "XEON-WS" in rows
    finally:
        agent.stop()
        await asyncio.wait_for(running, 10)
        await hub.close()
        server.should_exit = True
        await asyncio.wait_for(serving, 10)


def test_history_keeps_the_machine_and_upgrades_old_files(tmp_path: Path) -> None:
    path = tmp_path / "job_history.sqlite3"
    with sqlite3.connect(path) as connection:
        connection.execute(
            "CREATE TABLE job_history (job_index INTEGER PRIMARY KEY, prompt TEXT NOT NULL, "
            "model TEXT NOT NULL, duration INTEGER NOT NULL, ratio TEXT NOT NULL, "
            "references_json TEXT NOT NULL DEFAULT '[]', status TEXT NOT NULL, account TEXT, "
            "video_path TEXT, thumbnail_path TEXT, error TEXT, attempts INTEGER NOT NULL DEFAULT 0, "
            "created_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP, "
            "updated_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP)"
        )
    store = JobHistoryStore(path)
    done = JobResult(job=Job(index=1, prompt="p"), status=JobStatus.DONE, machine="XEON-01")

    store.upsert_many((done, replace(done, job=Job(index=2, prompt="q"), machine=None)))

    loaded = {result.job.index: result.machine for result in store.load()}
    assert loaded == {1: "XEON-01", 2: None}


def test_completion_rate_per_machine() -> None:
    rows = [
        {"machine": "XEON-01", "status_group": "Hoàn thành"},
        {"machine": "XEON-01", "status_group": "Hoàn thành"},
        {"machine": "XEON-01", "status_group": "Lỗi"},
        {"machine": LOCAL_LABEL, "status_group": "Lỗi"},
        {"machine": "—", "status_group": "Đang chờ"},
    ]

    assert [(row["bucket"], row["total"], row["rate"]) for row in by_machine(rows)] == [
        ("XEON-01", 3, "67%"),
        (LOCAL_LABEL, 1, "0%"),
    ]
