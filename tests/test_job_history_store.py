from __future__ import annotations

import sqlite3
from contextlib import closing
from dataclasses import replace
from datetime import UTC, datetime
from pathlib import Path

from muse.jobs import Job, MediaKind
from muse.client import ProgressStage
from muse.runner import JobResult, JobStatus
from muse.ui.job_history_store import JobHistoryStore


def make_result(index: int = 7) -> JobResult:
    job = Job(
        index=index,
        prompt="A paper boat at sunrise",
        model="muse-video",
        duration=5,
        ratio="9:16",
        references=("D:/images/boat.png",),
        reference_previews=(("@boat", "/asset-preview/boat-token"),),
    )
    return JobResult(
        job=job,
        status=JobStatus.DONE,
        account="muse-account-test",
        video_path=Path("D:/output/boat.mp4"),
        thumbnail_path=Path("D:/output/boat.png"),
        muse_request_id="req-123",
        muse_conversation_id="38416804563560209",
        attempts=2,
        started_at=datetime(2026, 9, 2, 1, 2, 3, tzinfo=UTC),
        finished_at=datetime(2026, 9, 2, 1, 3, 4, tzinfo=UTC),
    )


def test_history_roundtrip_and_upsert(tmp_path: Path) -> None:
    store = JobHistoryStore(tmp_path / "history.sqlite3")
    original = make_result()

    store.upsert_many((original,))
    store.upsert_many((replace(original, status=JobStatus.FAILED, error="boom"),))

    assert store.load() == (
        replace(original, status=JobStatus.FAILED, error="boom"),
    )
    assert store.next_index() == 8


def test_history_roundtrips_running_progress_stage(tmp_path: Path) -> None:
    store = JobHistoryStore(tmp_path / "history.sqlite3")
    running = replace(
        make_result(),
        status=JobStatus.RUNNING,
        stage=ProgressStage.GENERATING,
        video_path=None,
        thumbnail_path=None,
        finished_at=None,
    )

    store.upsert_many((running,))

    assert store.load() == (running,)


def test_history_roundtrips_muse_images(tmp_path: Path) -> None:
    store = JobHistoryStore(tmp_path / "history.sqlite3")
    image_result = JobResult(
        job=Job(
            index=8,
            prompt="portrait",
            kind=MediaKind.IMAGE,
            model="muse-image",
            ratio="2:3",
        ),
        status=JobStatus.DONE,
        account="muse-account-image",
        image_paths=(Path("D:/output/a.jpg"), Path("D:/output/b.jpg")),
        thumbnail_path=Path("D:/output/a.jpg"),
    )

    store.upsert_many((image_result,))

    assert store.load() == (image_result,)


def test_history_orders_newest_first_and_deletes_selected(tmp_path: Path) -> None:
    store = JobHistoryStore(tmp_path / "history.sqlite3")
    store.upsert_many((make_result(3), make_result(9), make_result(5)))

    assert [result.job.index for result in store.load()] == [9, 5, 3]

    store.delete({5, 9})

    assert [result.job.index for result in store.load()] == [3]


def test_history_recovers_incomplete_jobs_after_restart(tmp_path: Path) -> None:
    store = JobHistoryStore(tmp_path / "history.sqlite3")
    running = replace(
        make_result(),
        status=JobStatus.RUNNING,
        video_path=None,
        finished_at=None,
    )
    store.upsert_many((running,))

    changed = store.mark_interrupted()
    loaded = store.load()[0]

    assert changed == 1
    assert loaded.status == JobStatus.FAILED
    assert "khởi động lại" in (loaded.error or "")
    assert loaded.started_at == running.started_at
    assert loaded.finished_at is not None


def test_history_migrates_old_database_and_keeps_legacy_times_empty(tmp_path: Path) -> None:
    database = tmp_path / "history.sqlite3"
    with closing(sqlite3.connect(database)) as connection, connection:
        connection.execute(
            """
            CREATE TABLE job_history (
                job_index INTEGER PRIMARY KEY,
                prompt TEXT NOT NULL,
                model TEXT NOT NULL,
                duration INTEGER NOT NULL,
                ratio TEXT NOT NULL,
                references_json TEXT NOT NULL DEFAULT '[]',
                status TEXT NOT NULL,
                account TEXT,
                video_path TEXT,
                thumbnail_path TEXT,
                error TEXT,
                attempts INTEGER NOT NULL DEFAULT 0,
                created_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP,
                updated_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP
            )
            """
        )
        connection.execute(
            """
            INSERT INTO job_history (
                job_index, prompt, model, duration, ratio, references_json, status
            ) VALUES (1, 'legacy', 'muse-video', 10, '9:16', '[]', 'done')
            """
        )

    store = JobHistoryStore(database)
    loaded = store.load()[0]

    assert loaded.started_at is None
    assert loaded.finished_at is None
    with closing(sqlite3.connect(database)) as connection:
        columns = {row[1] for row in connection.execute("PRAGMA table_info(job_history)")}
    assert {
        "started_at",
        "finished_at",
        "stage",
        "muse_request_id",
        "muse_conversation_id",
        "kind",
        "image_paths_json",
        "reference_previews_json",
    } <= columns


def test_invalid_persisted_timestamp_does_not_hide_valid_history(tmp_path: Path) -> None:
    database = tmp_path / "history.sqlite3"
    store = JobHistoryStore(database)
    store.upsert_many((make_result(1), make_result(2)))
    with closing(sqlite3.connect(database)) as connection, connection:
        connection.execute(
            "UPDATE job_history SET started_at = ? WHERE job_index = 2",
            ("invalid-" + "x" * 5000,),
        )

    loaded = store.load()

    assert [result.job.index for result in loaded] == [2, 1]
    assert loaded[0].started_at is None
    assert loaded[0].finished_at == make_result(2).finished_at
    assert loaded[1] == make_result(1)


def test_history_database_does_not_store_session_secrets(tmp_path: Path) -> None:
    database = tmp_path / "history.sqlite3"
    store = JobHistoryStore(database)
    store.upsert_many((make_result(),))

    with closing(sqlite3.connect(database)) as connection:
        dump = "\n".join(connection.iterdump())

    assert "cookie" not in dump.lower()
    assert "local_storage" not in dump.lower()


def test_history_store_closes_every_sqlite_connection(tmp_path: Path, monkeypatch) -> None:
    real_connect = sqlite3.connect
    opened: list[TrackingConnection] = []

    class TrackingConnection(sqlite3.Connection):
        closed = False

        def close(self) -> None:
            self.closed = True
            super().close()

    def tracked_connect(*args, **kwargs):
        kwargs["factory"] = TrackingConnection
        connection = real_connect(*args, **kwargs)
        opened.append(connection)
        return connection

    monkeypatch.setattr(sqlite3, "connect", tracked_connect)
    store = JobHistoryStore(tmp_path / "history.sqlite3")
    store.upsert_many((make_result(),))
    store.load()
    store.next_index()
    store.mark_interrupted()
    store.delete({7})

    assert opened
    assert all(connection.closed for connection in opened)
