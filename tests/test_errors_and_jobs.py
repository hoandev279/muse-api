from __future__ import annotations

from pathlib import Path

import pytest

from muse.errors import Outcome, classify, classify_exception, fold, video_region_blocked
from muse.jobs import (
    Job,
    JobLoadError,
    MediaKind,
    Separator,
    build_jobs,
    load_prompts,
    parse_csv_prompts,
    split_prompts,
)


@pytest.mark.parametrize(
    ("status", "body", "expected"),
    [
        (200, "", Outcome.SUCCESS),
        (401, "", Outcome.AUTH_EXPIRED),
        (403, "", Outcome.BLOCKED),
        (429, "", Outcome.RATE_LIMITED),
        (500, "", Outcome.TRANSIENT),
        (503, "", Outcome.TRANSIENT),
        (418, "", Outcome.UNKNOWN),
    ],
)
def test_classify_by_status(status: int, body: str, expected: Outcome) -> None:
    assert classify(status, body) == expected


@pytest.mark.parametrize(
    ("body", "expected"),
    [
        ('{"msg":"insufficient credit"}', Outcome.QUOTA_EXCEEDED),
        ('{"msg":"daily limit reached"}', Outcome.QUOTA_EXCEEDED),
        ('{"msg":"user not logged in"}', Outcome.AUTH_EXPIRED),
        ('{"msg":"session expired"}', Outcome.AUTH_EXPIRED),
        ('{"msg":"please complete captcha"}', Outcome.BLOCKED),
        ('{"error_code":710022004}', Outcome.CAPTCHA_REQUIRED),
        ('{"msg":"account suspended"}', Outcome.BLOCKED),
        ('{"msg":"too many requests"}', Outcome.RATE_LIMITED),
    ],
)
def test_body_overrides_status_200(body: str, expected: Outcome) -> None:
    """Nhiều API trả 200 kèm mã lỗi trong payload, nên body phải thắng status."""
    assert classify(200, body) == expected


# Câu trả lời thật của agent Muse (2026-11).
REGION_REPLIES = (
    "Mình vẫn không thể làm được việc này — tạo video không khả dụng cho tài khoản này ở "
    "quốc gia/khu vực của bạn, thử lại cũng không thay đổi kết quả.",
    "Video 10 giây vẫn không làm được, vì video generation không khả dụng cho tài khoản này "
    "ở khu vực của bạn, đây là giới hạn lâu dài nên mình không thử lại.",
    "Mình gửi lại file ngay đây, video vẫn không tạo được do giới hạn khu vực nên đây là ảnh 9:16.",
    "File đây nhé, ảnh tĩnh 9:16 theo đúng set navy này, video vẫn không tạo được vì giới hạn "
    "theo quốc gia/khu vực.",
    "Mình gửi lại file ngay đây. Video vẫn không tạo được ở khu vực này nên mình không thử lại nữa.",
    "Mình không làm được video này. Hệ thống đã chặn tạo video với tài khoản này ở khu vực của bạn.",
    "Tính năng tạo video vẫn báo không khả dụng với tài khoản này ở quốc gia hoặc khu vực hiện tại.",
    "Video generation isn't available in your country yet.",
    "tao video khong kha dung o khu vuc cua ban",
)

QUOTA_REPLIES = (
    "Video k_ch03_19 vẫn chưa làm được — tài khoản đã hết giới hạn video trong 24 giờ qua.",
    "Vẫn chưa làm được: tài khoản đã hết lượt tạo video trong 24 giờ qua, thử lại ngay sẽ bị từ chối.",
    "Mình vẫn chưa tạo được video lúc này vì tài khoản đã hết giới hạn tạo video trong 24 giờ qua.",
)

# Mô tả ảnh / video bình thường có chữ "khu vực", "chân", "giới hạn": không được khoá account.
NORMAL_REPLIES = (
    "File đây nhé, ảnh tĩnh 16:9 đúng khung hình gốc, hai chị em đi dọc kênh, không chữ.",
    "Video đây nhé: máy quay lia chậm qua khu vực chợ đêm, chân người qua lại.",
    "Mình đã giới hạn chuyển động camera cho khu vực tiền cảnh như bạn mô tả.",
    "Bà cụ đứng ở chân cầu, khu vực bến sông yên tĩnh, ánh nắng sớm.",
)


@pytest.mark.parametrize("reply", REGION_REPLIES)
def test_region_block_replies_are_video_unavailable(reply: str) -> None:
    assert classify(200, reply) == Outcome.VIDEO_UNAVAILABLE
    assert video_region_blocked(reply)


@pytest.mark.parametrize("reply", QUOTA_REPLIES)
def test_vietnamese_24h_limit_replies_are_quota(reply: str) -> None:
    assert classify(200, reply) == Outcome.QUOTA_EXCEEDED
    assert not video_region_blocked(reply)


@pytest.mark.parametrize("reply", NORMAL_REPLIES)
def test_normal_replies_are_not_refusals(reply: str) -> None:
    assert classify(200, reply) == Outcome.SUCCESS
    assert not video_region_blocked(reply)


def test_fold_strips_vietnamese_marks() -> None:
    assert fold("Hết LƯỢT tạo video ở Đà Nẵng") == "het luot tao video o da nang"


def test_only_exact_risk_code_is_retryable_captcha() -> None:
    assert classify(403, "captcha risk control 710022004") == Outcome.CAPTCHA_REQUIRED
    assert classify(200, "please complete captcha") == Outcome.BLOCKED
    assert classify(200, "risk control 710022005") == Outcome.BLOCKED


def test_classify_scans_only_prefix_of_huge_body() -> None:
    body = "x" * 10_000 + "insufficient credit"
    assert classify(200, body) == Outcome.SUCCESS


def test_classify_exception_treats_network_errors_as_transient() -> None:
    class ConnectTimeout(Exception):
        pass

    assert classify_exception(ConnectTimeout()) == Outcome.TRANSIENT
    assert classify_exception(TimeoutError()) == Outcome.TRANSIENT
    assert classify_exception(ValueError()) == Outcome.UNKNOWN


@pytest.mark.parametrize(
    ("separator", "text", "expected"),
    [
        (Separator.SINGLE_NEWLINE, "a\nb\n\nc", ("a", "b", "c")),
        (Separator.DOUBLE_NEWLINE, "a\nb\n\nc", ("a\nb", "c")),
        (Separator.DASHES, "a\n---\nb", ("a", "b")),
    ],
)
def test_split_prompts(separator: Separator, text: str, expected: tuple[str, ...]) -> None:
    assert split_prompts(text, separator) == expected


def test_load_prompts_from_txt(tmp_path: Path) -> None:
    path = tmp_path / "prompts.txt"
    path.write_text("  prompt mot  \n\nprompt hai\n", encoding="utf-8")

    assert load_prompts(path) == ("prompt mot", "prompt hai")


def test_load_prompts_from_csv(tmp_path: Path) -> None:
    path = tmp_path / "prompts.csv"
    path.write_text("id,prompt\n1,canh bien\n2,canh rung\n3,\n", encoding="utf-8")

    assert load_prompts(path) == ("canh bien", "canh rung")


def test_parse_csv_prompts_from_text() -> None:
    """Upload trong UI chỉ có nội dung, không có đường dẫn — nên parser phải nhận text."""
    assert parse_csv_prompts("prompt,note\ncanh bien,x\n , y\ncanh rung,z\n") == (
        "canh bien",
        "canh rung",
    )


def test_parse_csv_prompts_reports_file_label() -> None:
    with pytest.raises(JobLoadError, match="upload.csv: không có cột"):
        parse_csv_prompts("a,b\n1,2\n", label="upload.csv")


def test_csv_missing_column_is_rejected(tmp_path: Path) -> None:
    path = tmp_path / "prompts.csv"
    path.write_text("id,noidung\n1,x\n", encoding="utf-8")

    with pytest.raises(JobLoadError, match="không có cột"):
        load_prompts(path)


def test_empty_file_is_rejected(tmp_path: Path) -> None:
    path = tmp_path / "prompts.txt"
    path.write_text("   \n\n  ", encoding="utf-8")

    with pytest.raises(JobLoadError, match="không có prompt"):
        load_prompts(path)


def test_build_jobs_numbers_from_one() -> None:
    jobs = build_jobs(("a", "b"), model="muse-video", duration=30, ratio="9:16")

    assert [job.index for job in jobs] == [1, 2]
    assert jobs[0].model == "muse-video"
    assert jobs[0].duration == 30


def test_build_jobs_can_continue_persistent_history_indexes() -> None:
    jobs = build_jobs(("one", "two"), start_index=11)

    assert [job.index for job in jobs] == [11, 12]


def test_build_jobs_supports_muse_image_jobs() -> None:
    jobs = build_jobs(
        ("portrait",),
        kind=MediaKind.IMAGE,
        model="muse-image",
        ratio="2:3",
    )

    assert jobs[0].kind == MediaKind.IMAGE
    assert jobs[0].model == "muse-image"
    assert jobs[0].ratio == "2:3"


def test_build_jobs_applies_references_per_prompt_without_duplicates() -> None:
    jobs = build_jobs(
        ("one", "two"),
        references=("shared.png",),
        references_by_prompt=(("hero.png", "shared.png"), ("dad.png",)),
        reference_previews=(("shared", "/reference-preview/shared"),),
        reference_previews_by_prompt=(
            (("@hero", "/asset-preview/hero"),),
            (("@dad", "/asset-preview/dad"),),
        ),
    )

    assert jobs[0].references == ("shared.png", "hero.png")
    assert jobs[1].references == ("shared.png", "dad.png")
    assert jobs[0].reference_previews == (
        ("shared", "/reference-preview/shared"),
        ("@hero", "/asset-preview/hero"),
    )
    assert jobs[1].reference_previews[-1] == ("@dad", "/asset-preview/dad")


def test_build_jobs_rejects_wrong_reference_group_count() -> None:
    with pytest.raises(ValueError, match="references_by_prompt"):
        build_jobs(("one", "two"), references_by_prompt=(("one.png",),))
    with pytest.raises(ValueError, match="reference_previews_by_prompt"):
        build_jobs(
            ("one", "two"),
            reference_previews_by_prompt=((('one', '/asset-preview/one'),),),
        )


def test_job_validates_inputs() -> None:
    with pytest.raises(ValueError, match="prompt rỗng"):
        Job(index=1, prompt="   ")
    with pytest.raises(ValueError, match="ratio"):
        Job(index=1, prompt="x", ratio="99:1")
    with pytest.raises(ValueError, match="duration"):
        Job(index=1, prompt="x", duration=7)
