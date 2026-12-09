from __future__ import annotations

from dataclasses import replace
from datetime import UTC, datetime
from pathlib import Path

import pytest

from muse.jobs import build_jobs
from muse.runner import JobResult, JobStatus
from muse.ui.generation_runtime import GenerationRuntime, JobHistoryWriter
from muse.ui.job_history_store import JobHistoryError, JobHistoryStore


async def test_history_writer_preserves_latest_event_order(tmp_path: Path) -> None:
    store = JobHistoryStore(tmp_path / "history.sqlite3")
    writer = JobHistoryWriter(store, retry_delay=0.01)
    job = build_jobs(("a",))[0]
    started = datetime(2026, 9, 2, 1, 2, 3, tzinfo=UTC)
    running = JobResult(job=job, status=JobStatus.RUNNING, started_at=started)
    done = replace(
        running,
        status=JobStatus.DONE,
        finished_at=datetime(2026, 9, 2, 1, 3, 4, tzinfo=UTC),
    )

    writer.enqueue((running,))
    writer.enqueue((done,))
    await writer.flush()

    assert store.load() == (done,)


async def test_history_writer_serializes_delete_after_pending_upsert(
    tmp_path: Path,
) -> None:
    store = JobHistoryStore(tmp_path / "history.sqlite3")
    writer = JobHistoryWriter(store, retry_delay=0.01)
    result = JobResult(job=build_jobs(("a",))[0], status=JobStatus.DONE)

    writer.enqueue((result,))
    deleted = await writer.delete({result.job.index})
    await writer.flush()

    assert deleted == 1
    assert store.load() == ()


async def test_delete_times_out_before_sql_mutation_when_writer_cannot_flush() -> None:
    class FailingStore:
        delete_called = False

        def upsert_many(self, _results) -> None:
            raise JobHistoryError("disk unavailable")

        def delete(self, _indexes) -> int:
            self.delete_called = True
            return 0

    store = FailingStore()
    writer = JobHistoryWriter(store, retry_delay=0.01)  # type: ignore[arg-type]
    writer.enqueue((JobResult(job=build_jobs(("a",))[0]),))

    with pytest.raises(JobHistoryError, match="chưa ghi xong"):
        await writer.delete({1}, flush_timeout=0.03)

    assert store.delete_called is False
    await writer.close(timeout=0.01)


def test_generation_runtime_recovers_interrupted_jobs_only_on_creation(
    tmp_path: Path,
) -> None:
    store = JobHistoryStore(tmp_path / "job_history.sqlite3")
    job = build_jobs(("a",))[0]
    running = JobResult(
        job=job,
        status=JobStatus.RUNNING,
        started_at=datetime(2026, 9, 2, 1, 2, 3, tzinfo=UTC),
    )
    store.upsert_many((running,))

    runtime = GenerationRuntime(tmp_path, timezone="UTC")

    recovered = runtime.state.results[job.index]
    assert recovered.status == JobStatus.FAILED
    assert recovered.finished_at is not None
    assert runtime.history_store is not None
    assert any("khởi động lại" in line for line in runtime.startup_logs)


def test_run_and_delete_gates_are_mutually_exclusive(tmp_path: Path) -> None:
    runtime = GenerationRuntime(tmp_path, timezone="UTC")

    assert runtime.begin_run() is True
    assert runtime.begin_delete() is False
    runtime.end_run()

    assert runtime.begin_delete() is True
    assert runtime.begin_run() is False
    runtime.end_delete()

    assert runtime.begin_run() is True
    runtime.end_run()


def test_account_maintenance_gate_is_atomic_and_mutually_exclusive(
    tmp_path: Path,
) -> None:
    runtime = GenerationRuntime(tmp_path, timezone="UTC")

    assert runtime.begin_account_maintenance() is True
    assert runtime.is_busy is True
    assert runtime.begin_account_maintenance() is False
    assert runtime.begin_run() is False
    assert runtime.begin_delete() is False
    runtime.end_account_maintenance()

    assert runtime.begin_run() is True
    assert runtime.begin_account_maintenance() is False
    runtime.end_run()

    assert runtime.begin_delete() is True
    assert runtime.begin_account_maintenance() is False
    runtime.end_delete()

    assert runtime.begin_account_maintenance() is True
    runtime.end_account_maintenance()
    assert runtime.is_busy is False
