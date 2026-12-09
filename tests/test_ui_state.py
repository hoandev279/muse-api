from __future__ import annotations

from dataclasses import replace
from datetime import UTC, datetime
from pathlib import Path

from muse.jobs import MediaKind, build_jobs
from muse.client import ProgressStage
from muse.runner import EventKind, JobResult, JobStatus, RunnerEvent
from muse.ui.state import UiState, demo_sessions, result_to_row

JOBS = build_jobs(("canh bien", "canh rung"))


def test_reset_creates_one_pending_row_per_job() -> None:
    state = UiState()
    state.reset(JOBS)

    assert len(state.rows) == 2
    assert all(row["status"] == "Đang chờ" for row in state.rows)
    assert state.counts()["Đang chờ"] == 2


def test_job_update_replaces_row_in_place() -> None:
    state = UiState()
    state.reset(JOBS)

    done = JobResult(job=JOBS[0], status=JobStatus.DONE, account="a@gmail.com", thumbnail_path=Path("out/x.png"))
    state.capture(RunnerEvent(kind=EventKind.JOB_UPDATE, result=done))

    assert state.drain() is True
    assert len(state.rows) == 2, "cập nhật phải thay chỗ cũ, không thêm dòng mới"
    assert state.rows[0]["status"] == "Hoàn thành"
    assert state.rows[0]["thumb"] == "/media/x.png"
    assert state.counts() == {"Đang chờ": 1, "Đang tạo": 0, "Hoàn thành": 1, "Lỗi": 0, "Bỏ qua": 0}


def test_running_row_shows_detailed_progress_but_counts_as_running() -> None:
    state = UiState()
    state.reset(JOBS)
    state._apply(
        JobResult(
            job=JOBS[0],
            status=JobStatus.RUNNING,
            stage=ProgressStage.SUBMITTED,
            muse_request_id="server-request-1234567890-abcdef",
            muse_conversation_id="38416804563560209",
        )
    )

    assert state.rows[0]["status"] == "Đã gửi Muse"
    assert state.rows[0]["status_color"] == "blue"
    assert state.rows[0]["muse_id"] == "38416804563560209"
    assert state.rows[0]["muse_id_full"] == "38416804563560209"
    assert state.counts()["Đang tạo"] == 1


def test_image_result_row_exposes_all_preview_urls() -> None:
    job = build_jobs(
        ("portrait",),
        kind=MediaKind.IMAGE,
        model="muse-image",
        ratio="1:1",
    )[0]
    row = result_to_row(
        JobResult(
            job=job,
            status=JobStatus.DONE,
            image_paths=(Path("out/a.jpg"), Path("out/b.jpg")),
            thumbnail_path=Path("out/a.jpg"),
        )
    )

    assert row["kind"] == "image"
    assert row["kind_label"] == "Ảnh"
    assert row["images"] == ("/media/a.jpg", "/media/b.jpg")


def test_result_row_exposes_reference_thumbnails_and_aliases() -> None:
    job = replace(
        JOBS[0],
        references=("D:/assets/hero.png",),
        reference_previews=(("@hero", "/asset-preview/hero-token"),),
    )

    row = result_to_row(JobResult(job=job))

    assert row["reference_images"] == [
        {"label": "@hero", "url": "/asset-preview/hero-token"}
    ]


def test_result_row_falls_back_to_filename_for_legacy_references() -> None:
    job = replace(JOBS[0], references=("D:/assets/legacy.png",))

    row = result_to_row(JobResult(job=job))

    assert row["reference_images"] == [{"label": "legacy.png", "url": ""}]


def test_requeue_retains_unselected_results_and_jobs() -> None:
    state = UiState()
    state.reset(JOBS)
    state._apply(JobResult(job=JOBS[0], status=JobStatus.DONE, video_path=Path("out/x.mp4")))

    state.requeue((JOBS[0],))

    assert len(state.rows) == 2
    assert state.rows[0]["status"] == "Đang chờ"
    assert state.jobs_for({1}) == (JOBS[0],)


def test_restore_and_append_keep_history_with_unique_indexes() -> None:
    historical = JobResult(
        job=JOBS[0],
        status=JobStatus.DONE,
        video_path=Path("out/old.mp4"),
    )
    state = UiState()
    state.restore((historical,))
    new_job = replace(JOBS[1], index=state.next_index())

    state.append((new_job,))

    assert list(state.results) == [1, 2]
    assert [row["index"] for row in state.rows] == [2, 1]
    assert [result.job.index for result in state.take_dirty_results()] == [2]
    assert state.take_dirty_results() == ()


def test_failed_jobs_and_remove_are_deterministic() -> None:
    state = UiState()
    state.reset(JOBS)
    state._apply(JobResult(job=JOBS[1], status=JobStatus.FAILED, error="boom"))

    assert state.failed_jobs() == (JOBS[1],)
    assert state.remove({2})[0].job == JOBS[1]
    assert [row["index"] for row in state.rows] == [1]


def test_remove_discards_buffered_updates_for_deleted_job() -> None:
    state = UiState()
    state.reset(JOBS)
    state.capture(
        RunnerEvent(
            kind=EventKind.JOB_UPDATE,
            result=JobResult(job=JOBS[0], status=JobStatus.DONE),
        )
    )

    state.remove({JOBS[0].index})
    state.drain()

    assert JOBS[0].index not in state.results
    assert [row["index"] for row in state.rows] == [JOBS[1].index]


def test_drain_is_noop_without_events() -> None:
    state = UiState()
    state.reset(JOBS)

    assert state.drain() is False


def test_log_events_are_buffered_then_taken_once() -> None:
    state = UiState()
    state.capture(RunnerEvent(kind=EventKind.LOG, message="dang chay", worker=2))
    state.drain()

    assert state.take_logs() == ["[W2] dang chay"], "prefix W phân biệt luồng với số job"
    assert state.take_logs() == [], "log đã lấy thì không được lặp lại"


def test_finished_event_recorded_and_logged() -> None:
    state = UiState()
    state.reset(JOBS)
    state.capture(RunnerEvent(kind=EventKind.FINISHED, message="Xong: 2/2 thanh cong"))

    assert state.drain() is True
    assert state.finished_message == "Xong: 2/2 thanh cong"
    assert state.take_logs() == ["Xong: 2/2 thanh cong"]


def test_reset_clears_previous_run() -> None:
    state = UiState()
    state.reset(JOBS)
    state.capture(RunnerEvent(kind=EventKind.LOG, message="cu"))
    state.finished_message = "cu"

    state.reset(build_jobs(("moi",)))

    assert len(state.rows) == 1
    assert state.pending_events == []
    assert state.pending_logs == []
    assert state.finished_message is None


def test_failed_row_carries_error_and_model_label() -> None:
    failed = JobResult(job=JOBS[0], status=JobStatus.FAILED, error="auth_expired: het han")
    row = result_to_row(failed)

    assert row["status"] == "Lỗi"
    assert row["status_color"] == "red"
    assert row["error"] == "auth_expired: het han"
    assert row["model"] == "Muse Video"


def test_result_row_formats_start_and_finish_in_configured_timezone() -> None:
    result = JobResult(
        job=JOBS[0],
        status=JobStatus.DONE,
        started_at=datetime(2026, 9, 2, 1, 2, 3, tzinfo=UTC),
        finished_at=datetime(2026, 9, 2, 1, 3, 4, tzinfo=UTC),
    )

    row = result_to_row(result, timezone="Asia/Bangkok")

    assert row["started_at"] == "02/09/2026 08:02:03"
    assert row["finished_at"] == "02/09/2026 08:03:04"


def test_result_row_shows_dash_for_legacy_missing_times() -> None:
    row = result_to_row(JobResult(job=JOBS[0]))

    assert row["started_at"] == "—"
    assert row["finished_at"] == "—"


def test_timezone_change_rebuilds_existing_rows_and_revision() -> None:
    result = JobResult(
        job=JOBS[0],
        status=JobStatus.DONE,
        started_at=datetime(2026, 9, 2, 1, 2, 3, tzinfo=UTC),
    )
    state = UiState(timezone="UTC")
    state.restore((result,))
    previous_revision = state.revision

    assert state.set_timezone("Asia/Bangkok") is True

    assert state.rows[0]["started_at"] == "02/09/2026 08:02:03"
    assert state.revision > previous_revision
    assert state.set_timezone("Asia/Bangkok") is False


def test_long_prompt_is_truncated_for_display() -> None:
    row = result_to_row(JobResult(job=build_jobs(("x " * 200,))[0]))

    assert len(str(row["prompt"])) <= 91
    assert str(row["prompt"]).endswith("…")


def test_demo_sessions_have_unique_accounts() -> None:
    sessions = demo_sessions(6)

    assert len({session.account for session in sessions}) == 6
