"""Giao thức máy chủ ↔ máy worker qua một WebSocket.

Máy worker tự kết nối ra máy chủ (qua tunnel muse-api có sẵn), nên máy worker
không phải mở cổng hay tạo tunnel. Mọi tin nhắn là một object JSON:

    worker → chủ   hello      mở đầu mỗi lần kết nối (máy, khoá máy, phiên bản,
                              features: việc máy này làm được, vd "muse-download")
    chủ → worker   pending    máy mới, chờ duyệt trên tab "Máy worker"
                   rejected   sai khoá máy / sai phiên bản (kèm reason)
                   welcome    đã duyệt: cấu hình trình duyệt + các lệnh còn chờ kết quả
    hai chiều      call       {"id", "method", "args"}  — chủ gọi submit/poll/...,
                              worker gọi fetch_file để lấy ảnh tham chiếu
                   result     {"id", "ok", "value" | "error"}
    chủ → worker   cancel     huỷ một lệnh đang chạy
    worker → chủ   progress   tiến độ job (mở trình duyệt, nhập prompt, đã gửi...)
                   stats      CPU/RAM, số lệnh đang chạy (10 giây một lần)
                   unknown    lệnh trong welcome.waiting mà worker chưa từng nhận

Cookie và proxy đi trong args của lệnh; hai bên không bao giờ ghi chúng ra log.
"""

from __future__ import annotations

import base64
import hashlib
from dataclasses import asdict, replace
from pathlib import Path
from typing import Any

from muse.client import (
    ClientError,
    ClientProgress,
    PollResult,
    ProgressStage,
    SubmitResult,
    safe_error_text,
)
from muse.errors import Outcome, classify_exception
from muse.jobs import Job, MediaKind
from muse.session_store import Session, parse_payload

PROTOCOL_VERSION = 1
# Máy worker giao được file kết quả về máy chủ (lệnh "download"). Muse không có URL
# tải: file chỉ nằm trong trình duyệt đã chạy job, nên máy chủ không tự tải được.
FEATURE_DOWNLOAD = "muse-download"
# Máy worker nhận được lệnh "end_job": chạy nhiều job cùng account (mỗi job một tab) mà
# job xong không đóng cửa sổ đang chạy job khác. Bản cũ chỉ có close_account (đóng hết).
FEATURE_PARALLEL_ACCOUNT = "muse-parallel-account"
CONNECT_PATH = "/api/workers/connect"
# Ảnh tham chiếu + video kết quả đi nguyên file trong một tin nhắn (base64 phình ~4/3).
MAX_RESULT_FILE_BYTES = 140 * 1024 * 1024
MAX_MESSAGE_BYTES = 192 * 1024 * 1024
MAX_SCREENSHOT_BYTES = 4 * 1024 * 1024
# Bước tiến độ mà từ đó Muse có thể đã nhận prompt: mất máy worker sau bước
# này thì không được tự gửi lại (tránh mất credit hai lần).
SUBMIT_MAY_BE_SENT = frozenset(
    {ProgressStage.ENTER_PROMPT, ProgressStage.SUBMITTED, ProgressStage.GENERATING}
)


class RemoteNetworkError(RuntimeError):
    """Lỗi mạng/quá giờ trên máy worker: tạm thời (classify_exception đọc tên lớp)."""


class RemoteWorkerError(RuntimeError):
    """Lỗi khác xảy ra trên máy worker."""


class WorkerLostError(RuntimeError):
    """Máy worker mất kết nối quá lâu hoặc đã khởi động lại giữa chừng."""


def sha256_hex(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


def b64encode(data: bytes) -> str:
    return base64.b64encode(data).decode("ascii")


def b64decode(text: Any) -> bytes:
    if not isinstance(text, str):
        raise ValueError("dữ liệu base64 không hợp lệ")
    return base64.b64decode(text.encode("ascii"), validate=True)


def session_to_wire(session: Session) -> dict[str, Any]:
    payload = session.to_payload()
    payload["account"] = session.account
    return payload


def session_from_wire(data: Any) -> Session:
    if not isinstance(data, dict) or not isinstance(data.get("account"), str):
        raise ValueError("session không hợp lệ")
    session = parse_payload(data, Path("remote-session.json"))
    # parse_payload có thể suy ra khoá khác (fingerprint); giữ đúng khoá máy chủ dùng.
    return replace(session, account=data["account"])


def job_to_wire(job: Job, references: list[dict[str, Any]]) -> dict[str, Any]:
    return {
        "index": job.index,
        "prompt": job.prompt,
        "kind": job.kind.value,
        "model": job.model,
        "duration": job.duration,
        "ratio": job.ratio,
        "references": references,
    }


def job_from_wire(data: Any, reference_paths: tuple[str, ...]) -> Job:
    if not isinstance(data, dict):
        raise ValueError("job không hợp lệ")
    return Job(
        index=int(data["index"]),
        prompt=str(data["prompt"]),
        kind=MediaKind(data["kind"]),
        model=str(data["model"]),
        duration=int(data["duration"]),
        ratio=str(data["ratio"]),
        references=reference_paths,
    )


def submit_to_wire(result: SubmitResult) -> dict[str, Any]:
    return asdict(result)


def submit_from_wire(data: Any) -> SubmitResult:
    return SubmitResult(
        task_id=str(data["task_id"]),
        request_id=data.get("request_id"),
        conversation_id=data.get("conversation_id"),
    )


def poll_to_wire(result: PollResult) -> dict[str, Any]:
    payload = asdict(result)
    payload["image_urls"] = list(result.image_urls)
    payload["fallback_video_urls"] = list(result.fallback_video_urls)
    return payload


def poll_from_wire(data: Any) -> PollResult:
    return PollResult(
        done=bool(data["done"]),
        video_url=data.get("video_url"),
        thumbnail_url=data.get("thumbnail_url"),
        image_urls=tuple(data.get("image_urls") or ()),
        fallback_video_urls=tuple(data.get("fallback_video_urls") or ()),
        watermark_free=bool(data.get("watermark_free")),
        ready_in_seconds=data.get("ready_in_seconds"),
        continued=bool(data.get("continued")),
    )


def progress_to_wire(progress: ClientProgress) -> dict[str, Any]:
    return {
        "type": "progress",
        "job_index": progress.job_index,
        "account": progress.account,
        "stage": progress.stage.value,
        "request_id": progress.request_id,
        "conversation_id": progress.conversation_id,
    }


def progress_from_wire(data: dict[str, Any]) -> ClientProgress:
    return ClientProgress(
        job_index=int(data["job_index"]),
        account=str(data["account"]),
        stage=ProgressStage(data["stage"]),
        request_id=data.get("request_id"),
        conversation_id=data.get("conversation_id"),
    )


def file_to_wire(path: Path | None) -> dict[str, str] | None:
    """Ảnh chụp lỗi trên máy worker, gửi kèm về máy chủ (bỏ qua nếu quá lớn)."""
    if path is None:
        return None
    try:
        data = Path(path).read_bytes()
    except OSError:
        return None
    if len(data) > MAX_SCREENSHOT_BYTES:
        return None
    return {"name": Path(path).name, "data": b64encode(data)}


def result_file_to_wire(path: Path) -> dict[str, str]:
    """File kết quả (video/ảnh) máy worker vừa tải, gửi nguyên về máy chủ."""
    data = Path(path).read_bytes()
    if len(data) > MAX_RESULT_FILE_BYTES:
        raise ClientError("file kết quả quá lớn để gửi về máy chủ", status_code=413)
    return {"name": Path(path).name, "data": b64encode(data)}


def error_to_wire(exc: BaseException) -> dict[str, Any]:
    if isinstance(exc, ClientError):
        return {
            "kind": "client_error",
            "message": str(exc),
            "status_code": exc.status_code,
            "body": exc.body,
            "request_accepted": exc.request_accepted,
            "credits_consumed": exc.credits_consumed,
            "request_id": exc.request_id,
            "conversation_id": exc.conversation_id,
            "retry_safe": exc.retry_safe,
            "screenshot": file_to_wire(exc.screenshot),
        }
    return {
        "kind": "exception",
        "type": type(exc).__name__,
        "message": safe_error_text(str(exc)) or type(exc).__name__,
        "transient": classify_exception(exc) == Outcome.TRANSIENT,
    }


def error_from_wire(data: Any) -> tuple[Exception, dict[str, str] | None]:
    """Dựng lại lỗi để runner phân loại y như khi chạy trên máy chủ.

    Trả kèm ảnh chụp lỗi (nếu có) để nơi gọi lưu thành file rồi gắn vào lỗi.
    """
    if not isinstance(data, dict):
        return RemoteWorkerError("máy worker trả lỗi không đọc được"), None
    if data.get("kind") == "client_error":
        error = ClientError(
            str(data.get("message") or "lỗi trên máy worker"),
            int(data.get("status_code") or 0),
            str(data.get("body") or ""),
            request_accepted=bool(data.get("request_accepted")),
            credits_consumed=data.get("credits_consumed"),
            request_id=data.get("request_id"),
            conversation_id=data.get("conversation_id"),
            retry_safe=bool(data.get("retry_safe")),
        )
        screenshot = data.get("screenshot")
        return error, screenshot if isinstance(screenshot, dict) else None
    message = f"{data.get('type') or 'Lỗi'}: {data.get('message') or ''}".strip()
    if data.get("transient"):
        return RemoteNetworkError(message), None
    return RemoteWorkerError(message), None
