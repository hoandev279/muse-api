"""HTTP API để chương trình khác gửi prompt tạo ảnh/video.

- Chạy trên cổng riêng (mặc định 8332), không phải cổng giao diện: mở API cho máy
  khác gọi (host 0.0.0.0) không mở theo giao diện vốn không có đăng nhập.
- Mọi endpoint dưới /api đều bắt buộc key (header X-API-Key hoặc
  Authorization: Bearer), kể cả gọi từ chính máy này.
- Job từ API đi chung hàng với tab Tạo: cùng account, cùng bảng kết quả, cùng
  lịch sử. Đang có batch chạy thì job API chờ, batch xong mới chạy tiếp.
"""

from __future__ import annotations

import asyncio
import contextlib
import hmac
import json
import mimetypes
import socket
from collections.abc import Callable
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

import uvicorn
from fastapi import (
    APIRouter,
    Depends,
    FastAPI,
    File,
    Form,
    HTTPException,
    Query,
    Request,
    Response,
    Security,
    UploadFile,
    WebSocket,
)
from fastapi.responses import FileResponse, JSONResponse, RedirectResponse
from fastapi.security import APIKeyHeader, HTTPAuthorizationCredentials, HTTPBearer
from pydantic import BaseModel, ConfigDict, Field

from muse.asset_library import (
    AssetConflictError,
    AssetLibraryError,
    AssetNotFoundError,
    AssetProject,
    ProjectAsset,
)
from muse.client import ClientError, safe_error_text
from muse.jobs import (
    DEFAULT_DURATION,
    DEFAULT_MODEL,
    DEFAULT_RATIO,
    MUSE_IMAGE_MODEL,
    MediaKind,
    build_jobs,
)
from muse.muse_client import validate_browser_job
from muse.runner import EventKind, JobResult, JobStatus, RunnerEvent
from muse.session_import import safe_stem
from muse.ui.batch import BatchStartError, join_running_batch, launch_batch
from muse.workers.protocol import CONNECT_PATH, MAX_MESSAGE_BYTES
from muse.workers.transport import StarletteTransport

DEFAULT_IMAGE_MODEL = MUSE_IMAGE_MODEL
MAX_PROMPTS_PER_REQUEST = 50
MAX_PROMPT_CHARS = 20_000
MAX_QUEUED_JOBS = 500
# Đủ cho request lớn nhất hợp lệ, kể cả khi client escape mọi ký tự có dấu
# thành \uXXXX (6 byte/ký tự), cộng phần còn lại của JSON.
MAX_BODY_BYTES = MAX_PROMPTS_PER_REQUEST * MAX_PROMPT_CHARS * 6 + 64 * 1024
# Tải ảnh tham chiếu: ảnh (tối đa max_bytes của thư viện) cộng phần đầu multipart.
MULTIPART_OVERHEAD_BYTES = 256 * 1024
MAX_LIST_LIMIT = 200
# POST /api/sessions: số phiên tối đa mỗi request (manager-profile đẩy từng profile một).
MAX_PUSHED_SESSIONS = 50
SESSION_COOKIE = "hatch_sess"
MUSE_COOKIE_HOST = "muse.ai"
DISPATCH_INTERVAL_SECONDS = 1.0
# POST trả mã job trước, khởi động batch sau: mở trình duyệt cho cả đợt không
# được làm chậm câu trả lời (người gọi chờ lâu dễ gửi lại thành job trùng).
DISPATCH_AFTER_RESPONSE_SECONDS = 0.2
SLOW_REQUEST_SECONDS = 5.0
STOP_TIMEOUT_SECONDS = 5.0


class JobRequest(BaseModel):
    """Một prompt (`prompt`) hoặc nhiều prompt (`prompts`), cùng thông số."""

    model_config = ConfigDict(extra="forbid")

    prompt: str | None = Field(default=None, max_length=MAX_PROMPT_CHARS)
    prompts: list[str] | None = Field(default=None, max_length=MAX_PROMPTS_PER_REQUEST)
    kind: MediaKind = MediaKind.VIDEO
    model: str | None = Field(
        default=None,
        description=f"Mặc định {DEFAULT_MODEL} (video) hoặc {DEFAULT_IMAGE_MODEL} (ảnh)",
    )
    duration: int = Field(default=DEFAULT_DURATION, description="Giây, chỉ dùng cho video")
    ratio: str = DEFAULT_RATIO
    project: str | None = Field(
        default=None,
        max_length=80,
        description="Tên project ở tab Assets. Có project thì @alias trong prompt gắn ảnh "
        "tham chiếu của project đó; không có thì @ chỉ là chữ thường.",
    )


class ProjectRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")

    name: str = Field(min_length=1, max_length=80, description="Ví dụ: Gia dinh Ryan Sophie")


class PushedCookie(BaseModel):
    """Một cookie dạng Playwright (`context.cookies()`), chỉ cookie của muse.ai."""

    model_config = ConfigDict(extra="ignore")

    name: str = Field(min_length=1, max_length=256)
    value: str = Field(max_length=8192)
    domain: str = Field(default="", max_length=255)
    path: str = Field(default="/", max_length=1024)
    expires: float | None = None
    httpOnly: bool = False  # noqa: N815 - đúng tên trường của Playwright
    secure: bool = False
    sameSite: str | None = Field(default=None, max_length=16)  # noqa: N815


class PushedSession(BaseModel):
    model_config = ConfigDict(extra="ignore")

    label: str = Field(default="", max_length=120, description="Tên profile bên gửi (chỉ để báo lại)")
    cookies: list[PushedCookie] = Field(min_length=1, max_length=300)
    proxy: str | None = Field(default=None, max_length=1000, description="Proxy đã đăng nhập (URL có scheme)")
    user_agent: str | None = Field(default=None, max_length=1000)


class SessionPushRequest(BaseModel):
    """Danh sách rỗng = chỉ kiểm tra key (manager-profile dùng cho nút Kiểm tra)."""

    model_config = ConfigDict(extra="forbid")

    sessions: list[PushedSession] = Field(default_factory=list, max_length=MAX_PUSHED_SESSIONS)


def _is_muse_domain(domain: str) -> bool:
    host = domain.strip().lstrip(".").lower()
    return host == MUSE_COOKIE_HOST or host.endswith("." + MUSE_COOKIE_HOST)


def asset_payload(asset: ProjectAsset) -> dict[str, object]:
    return {"alias": asset.alias, "mention": asset.mention, "file_name": asset.name}


def project_payload(
    project: AssetProject, assets: tuple[ProjectAsset, ...] = ()
) -> dict[str, object]:
    return {
        "name": project.name,
        "asset_count": len(assets),
        "assets": [asset_payload(asset) for asset in assets],
    }


class ApiJobQueue:
    """Job API đang chờ tới lượt chạy. Chỉ được dùng trên event loop của server."""

    def __init__(self, context: Any) -> None:
        self._context = context
        self._pending: list[int] = []

    def __len__(self) -> int:
        return len(self._pending)

    def __contains__(self, index: object) -> bool:
        return index in self._pending

    def add(self, indexes: tuple[int, ...]) -> None:
        self._pending.extend(indexes)

    def take_pending(self) -> tuple[int, ...]:
        """Bấm Dừng: bỏ các job còn chờ lượt để batch sau không tự chạy chúng."""
        pending, self._pending = tuple(dict.fromkeys(self._pending)), []
        return pending

    def dispatch(self) -> None:
        """Chạy các job đang chờ nếu runtime rảnh; gọi lại an toàn bất cứ lúc nào."""
        if not self._pending:
            return
        runtime = self._context.generation
        sync_state(runtime)
        if self._context.pool is None:
            return
        results = runtime.state.results
        # Người dùng có thể đã chạy lại hoặc xoá hàng này trên giao diện.
        jobs = tuple(
            results[index].job
            for index in dict.fromkeys(self._pending)
            if index in results and results[index].status == JobStatus.PENDING
        )
        if runtime.is_busy:
            # Batch đang chạy còn luồng trống thì vào luôn; không thì chờ lượt sau.
            if jobs and join_running_batch(self._context, jobs):
                self._pending.clear()
                sync_state(runtime)
            return
        self._pending.clear()
        if not jobs:
            return
        try:
            launch_batch(self._context, jobs, replace_all=False)
        except BatchStartError as exc:
            finished_at = datetime.now(UTC)
            for job in jobs:
                runtime.capture(
                    RunnerEvent(
                        kind=EventKind.JOB_UPDATE,
                        result=JobResult(
                            job=job,
                            status=JobStatus.FAILED,
                            error=str(exc),
                            finished_at=finished_at,
                        ),
                    )
                )
        sync_state(runtime)


def sync_state(runtime: Any) -> None:
    """Áp các event runner đang đệm vào bảng kết quả (khi không mở trang nào)."""
    runtime.drain()
    runtime.persist_dirty()


class SlowRequestLog:
    """Ghi lại request API chạy quá lâu, tính tới lúc gửi xong byte trả lời cuối."""

    def __init__(self, app: Any, *, log: Callable[[str], None], threshold: float) -> None:
        self.app = app
        self.log = log
        self.threshold = threshold

    async def __call__(self, scope: Any, receive: Any, send: Any) -> None:
        if scope["type"] != "http":
            await self.app(scope, receive, send)
            return
        loop = asyncio.get_running_loop()
        started = loop.time()
        first_byte: list[float] = []
        status: list[int] = []

        async def timed_send(message: Any) -> None:
            if message["type"] == "http.response.start":
                first_byte.append(loop.time() - started)
                status.append(message.get("status", 0))
            await send(message)

        try:
            await self.app(scope, receive, timed_send)
        finally:
            total = loop.time() - started
            if total >= self.threshold:
                # Chỉ method + path: query/header có thể chứa key.
                self.log(
                    f"API chậm: {scope.get('method')} {scope.get('path')} → "
                    f"{status[0] if status else '?'} sau {total:.1f}s "
                    f"(bắt đầu trả lời ở giây {first_byte[0] if first_byte else total:.1f})"
                )


def _iso(value: datetime | None) -> str | None:
    return value.isoformat() if value else None


def job_payload(result: JobResult, *, queued: bool = False) -> dict[str, object]:
    job = result.job
    base = f"/api/jobs/{job.index}"
    return {
        "id": job.index,
        "status": result.status.value,
        "queued": queued,
        "stage": result.stage.value if result.stage else None,
        "prompt": job.prompt,
        "kind": job.kind.value,
        "model": job.model,
        "duration": job.duration if job.kind == MediaKind.VIDEO else None,
        "ratio": job.ratio,
        "references": [label for label, _url in job.reference_previews],
        "account": result.account,
        "attempts": result.attempts,
        "error": result.error,
        "muse_conversation_id": result.muse_conversation_id,
        "started_at": _iso(result.started_at),
        "finished_at": _iso(result.finished_at),
        "video_url": f"{base}/video" if result.video_path else None,
        "thumbnail_url": f"{base}/thumbnail" if result.thumbnail_path else None,
        "image_urls": [
            f"{base}/images/{number}" for number in range(1, len(result.image_paths) + 1)
        ],
    }


def build_api_app(
    context: Any,
    queue: ApiJobQueue,
    *,
    log: Callable[[str], None] = print,
    dispatch_delay: float = DISPATCH_AFTER_RESPONSE_SECONDS,
) -> FastAPI:
    def dispatch_after_response() -> None:
        try:
            queue.dispatch()
        except Exception as exc:  # noqa: BLE001 - vòng nền sẽ thử lại
            log(f"API: lỗi khi chạy job đang chờ ({type(exc).__name__})")

    api_key_header = APIKeyHeader(
        name="X-API-Key",
        auto_error=False,
        description="Key trong tab Cấu hình → API tạo video",
    )
    bearer = HTTPBearer(auto_error=False, description="Cùng key, dạng Bearer <key>")

    async def require_key(
        header_key: str | None = Security(api_key_header),
        bearer_key: HTTPAuthorizationCredentials | None = Security(bearer),
    ) -> None:
        expected = context.config.api.resolved_api_key()
        supplied = header_key or (bearer_key.credentials if bearer_key else None)
        if (
            expected is None
            or supplied is None
            or not hmac.compare_digest(supplied.encode("utf-8"), expected.encode("utf-8"))
        ):
            raise HTTPException(
                status_code=401,
                detail="Sai hoặc thiếu API key",
                headers={"WWW-Authenticate": "Bearer"},
            )

    app = FastAPI(
        title="Muse Media Generator API",
        version="1",
        description=(
            "Gửi prompt tạo video/ảnh bằng các account Muse đang nạp trong app. "
            "Mọi endpoint cần header `X-API-Key` (bấm Authorize để nhập)."
        ),
    )

    library = context.asset_library
    max_upload_body = library.max_bytes + MULTIPART_OVERHEAD_BYTES

    @app.middleware("http")
    async def limit_body(request: Request, call_next):
        limit = (
            max_upload_body
            if request.method == "POST" and request.url.path.endswith("/assets")
            else MAX_BODY_BYTES
        )
        length = request.headers.get("content-length")
        if length is not None and (not length.isdigit() or int(length) > limit):
            return JSONResponse({"detail": "Body quá lớn"}, status_code=413)
        return await call_next(request)

    app.add_middleware(SlowRequestLog, log=log, threshold=SLOW_REQUEST_SECONDS)
    router = APIRouter(prefix="/api", dependencies=[Depends(require_key)])

    def get_result(job_id: int) -> JobResult:
        sync_state(context.generation)
        result = context.generation.state.results.get(job_id)
        if result is None:
            raise HTTPException(status_code=404, detail=f"Không có job {job_id}")
        return result

    def file_response(path: Path | None, label: str) -> FileResponse:
        if path is None:
            raise HTTPException(status_code=404, detail=f"Job chưa có {label}")
        output_dir = Path(context.config.output_dir).resolve()
        resolved = Path(path).resolve()
        if not resolved.is_relative_to(output_dir) or not resolved.is_file():
            raise HTTPException(status_code=404, detail=f"Không còn file {label}")
        media_type = mimetypes.guess_type(resolved.name)[0] or "application/octet-stream"
        return FileResponse(resolved, media_type=media_type, filename=resolved.name)

    @router.post("/jobs", status_code=202, summary="Gửi prompt tạo video/ảnh")
    async def create_jobs(request: JobRequest) -> dict[str, object]:
        if (request.prompt is None) == (request.prompts is None):
            raise HTTPException(status_code=422, detail="Gửi đúng một trong prompt hoặc prompts")
        raw = [request.prompt] if request.prompt is not None else list(request.prompts or [])
        prompts = tuple(text.strip() for text in raw)
        if not prompts or not all(prompts):
            raise HTTPException(status_code=422, detail="Prompt không được rỗng")
        if any(len(text) > MAX_PROMPT_CHARS for text in prompts):
            raise HTTPException(
                status_code=422, detail=f"Mỗi prompt tối đa {MAX_PROMPT_CHARS} ký tự"
            )
        if context.pool is None:
            raise HTTPException(status_code=503, detail="App chưa nạp account nào")
        if len(queue) + len(prompts) > MAX_QUEUED_JOBS:
            raise HTTPException(
                status_code=429, detail=f"Hàng chờ API đã đủ {MAX_QUEUED_JOBS} job"
            )

        references_by_prompt = previews_by_prompt = None
        if request.project is not None:
            try:
                project = library.find_project(request.project)
                mentioned = [library.resolve_mentions(project.id, text) for text in prompts]
            except AssetLibraryError as exc:
                raise HTTPException(status_code=422, detail=str(exc)) from exc
            references_by_prompt = tuple(
                tuple(str(asset.path) for asset in assets) for assets in mentioned
            )
            previews_by_prompt = tuple(
                tuple((asset.mention, asset.url) for asset in assets) for assets in mentioned
            )

        model = request.model or (
            DEFAULT_MODEL if request.kind == MediaKind.VIDEO else DEFAULT_IMAGE_MODEL
        )
        state = context.generation.state
        try:
            jobs = build_jobs(
                prompts,
                kind=request.kind,
                model=model,
                duration=request.duration,
                ratio=request.ratio,
                references_by_prompt=references_by_prompt,
                reference_previews_by_prompt=previews_by_prompt,
                start_index=state.next_index(),
            )
            for job in jobs:
                validate_browser_job(job)
        except (ValueError, ClientError) as exc:
            raise HTTPException(status_code=422, detail=str(exc)) from exc

        # Thêm hàng vào bảng ngay (không await ở giữa): số thứ tự không thể trùng
        # với một batch tab Tạo vừa bấm.
        state.enqueue(jobs)
        context.generation.persist_dirty()
        queue.add(tuple(job.index for job in jobs))
        asyncio.get_running_loop().call_later(dispatch_delay, dispatch_after_response)
        results = context.generation.state.results
        return {
            "jobs": [
                job_payload(results[job.index], queued=job.index in queue) for job in jobs
            ]
        }

    @router.get("/jobs", summary="Danh sách job gần nhất")
    async def list_jobs(
        limit: int = Query(default=50, ge=1, le=MAX_LIST_LIMIT),
        status: JobStatus | None = None,
    ) -> dict[str, object]:
        sync_state(context.generation)
        results = sorted(
            context.generation.state.results.values(),
            key=lambda result: result.job.index,
            reverse=True,
        )
        if status is not None:
            results = [result for result in results if result.status == status]
        return {
            "jobs": [
                job_payload(result, queued=result.job.index in queue)
                for result in results[:limit]
            ]
        }

    @router.get("/jobs/{job_id}", summary="Trạng thái một job")
    async def get_job(job_id: int) -> dict[str, object]:
        return job_payload(get_result(job_id), queued=job_id in queue)

    @router.get("/jobs/{job_id}/video", summary="Tải video mp4")
    async def get_video(job_id: int) -> FileResponse:
        return file_response(get_result(job_id).video_path, "video")

    @router.get("/jobs/{job_id}/thumbnail", summary="Tải ảnh thumbnail")
    async def get_thumbnail(job_id: int) -> FileResponse:
        return file_response(get_result(job_id).thumbnail_path, "thumbnail")

    @router.get("/jobs/{job_id}/images/{number}", summary="Tải ảnh thứ number (từ 1)")
    async def get_image(job_id: int, number: int) -> FileResponse:
        images = get_result(job_id).image_paths
        if not 1 <= number <= len(images):
            raise HTTPException(status_code=404, detail=f"Job không có ảnh {number}")
        return file_response(images[number - 1], "ảnh")

    def asset_error(exc: AssetLibraryError) -> HTTPException:
        if isinstance(exc, AssetNotFoundError):
            return HTTPException(status_code=404, detail=str(exc))
        if isinstance(exc, AssetConflictError):
            return HTTPException(status_code=409, detail=str(exc))
        return HTTPException(status_code=422, detail=str(exc))

    async def find_project(name: str) -> AssetProject:
        try:
            return await asyncio.to_thread(library.find_project, name)
        except AssetLibraryError as exc:
            raise asset_error(exc) from exc

    @router.get("/projects", summary="Danh sách project ảnh tham chiếu")
    async def list_projects() -> dict[str, object]:
        try:
            projects = await asyncio.to_thread(library.list_projects)
        except AssetLibraryError as exc:
            raise asset_error(exc) from exc
        return {
            "projects": [
                {"name": project.name, "asset_count": project.asset_count}
                for project in projects
            ]
        }

    @router.post("/projects", status_code=201, summary="Tạo project ảnh tham chiếu")
    async def create_project(request: ProjectRequest) -> dict[str, object]:
        # Tên project nằm trong đường dẫn /api/projects/{name}: dấu / sẽ cắt đôi nó.
        if "/" in request.name:
            raise HTTPException(status_code=422, detail="Tên project không được chứa dấu /")
        try:
            project = await asyncio.to_thread(library.create_project, request.name)
        except AssetLibraryError as exc:
            raise asset_error(exc) from exc
        context.notify()
        return project_payload(project)

    @router.get("/projects/{name}", summary="Xem project và các ảnh trong đó")
    async def get_project(name: str) -> dict[str, object]:
        project = await find_project(name)
        assets = await asyncio.to_thread(library.list_assets, project.id)
        return project_payload(project, assets)

    @router.post(
        "/projects/{name}/assets",
        status_code=201,
        summary="Thêm một ảnh tham chiếu (multipart: file + alias)",
    )
    async def add_asset(
        name: str,
        alias: str = Form(..., description="Tên gọi trong prompt, không có @. Ví dụ: ryan"),
        file: UploadFile = File(..., description="Ảnh JPG, PNG hoặc WebP, tối đa 10 MB"),
    ) -> dict[str, object]:
        project = await find_project(name)
        # Đọc dư 1 byte: đủ để biết file vượt giới hạn mà không phải đọc hết.
        content = await file.read(library.max_bytes + 1)
        try:
            asset = await asyncio.to_thread(
                library.add_asset, project.id, alias, file.filename or "", content
            )
        except AssetLibraryError as exc:
            raise asset_error(exc) from exc
        context.notify()
        return {**asset_payload(asset), "project": project.name}

    @router.delete(
        "/projects/{name}/assets/{alias}", status_code=204, summary="Xoá một ảnh tham chiếu"
    )
    async def delete_asset(name: str, alias: str) -> Response:
        project = await find_project(name)
        key = alias.removeprefix("@").casefold()
        assets = await asyncio.to_thread(library.list_assets, project.id)
        asset = next((item for item in assets if item.alias.casefold() == key), None)
        if asset is None:
            raise HTTPException(
                status_code=404, detail=f"không có @{key} trong project '{project.name}'"
            )
        await asyncio.to_thread(library.delete_asset, asset.token)
        context.notify()
        return Response(status_code=204)

    @router.delete("/projects/{name}", status_code=204, summary="Xoá project và mọi ảnh của nó")
    async def delete_project(name: str) -> Response:
        project = await find_project(name)
        try:
            await asyncio.to_thread(library.delete_project, project.id)
        except AssetLibraryError as exc:
            raise asset_error(exc) from exc
        context.notify()
        return Response(status_code=204)

    @router.post("/sessions", summary="Nạp phiên Muse (cookie + proxy + user-agent) vào pool account")
    async def push_sessions(request: SessionPushRequest) -> dict[str, object]:
        """manager-profile lấy cookie muse.ai từ profile CloakBrowser rồi đẩy vào đây.

        Mỗi phiên đi đúng đường của file nhập tay (kiểm tra cookie, khoá account theo
        `hatch_native_auth_device`, ghi kho file/SQL Server) rồi vào pool ngay. Cookie
        không đổi thì giữ mốc cũ: đẩy định kỳ không "hồi sinh" account đang bị khoá.
        """
        known = {session.account for session in context.sessions}
        results: list[dict[str, object]] = []
        imported: list[str] = []
        for item in request.sessions:
            # Chỉ cookie của muse.ai; thiếu hatch_sess = profile chưa đăng nhập Muse -> từ chối,
            # đừng để một phiên rác thành "account" trong pool.
            cookies = [cookie for cookie in item.cookies if _is_muse_domain(cookie.domain)]
            if not any(cookie.name == SESSION_COOKIE and cookie.value for cookie in cookies):
                results.append({"label": item.label, "ok": False,
                                "error": f"thiếu cookie {SESSION_COOKIE} của muse.ai (chưa đăng nhập Muse?)"})
                continue
            payload: dict[str, object] = {
                "cookies": [cookie.model_dump(exclude_none=True) for cookie in cookies]
            }
            if item.proxy:
                payload["proxy"] = item.proxy
            if item.user_agent:
                payload["user_agent"] = item.user_agent
            content = json.dumps(payload, ensure_ascii=False).encode("utf-8")
            name = f"{safe_stem(item.label) or 'muse-session'}.json"
            try:
                session, _ = await asyncio.to_thread(
                    context.storage.import_session_file, name, content, keep_unchanged=True
                )
            except Exception as exc:  # noqa: BLE001 - một phiên hỏng không chặn cả lô
                results.append({"label": item.label, "ok": False,
                                "error": safe_error_text(str(exc) or type(exc).__name__)[:300]})
                continue
            results.append({
                "label": item.label,
                "ok": True,
                "account": session.account,
                "status": "updated" if session.account in known else "new",
                "expires_at": session.expires_at.isoformat() if session.expires_at else None,
            })
            known.add(session.account)
            imported.append(session.account)
        published = True
        if imported:
            # accounts_panel kéo theo nicegui: chỉ nạp khi thật sự có phiên để đưa vào pool.
            from muse.ui.accounts_panel import publish_sessions

            try:
                published = await publish_sessions(context, list(dict.fromkeys(imported)))
            except Exception:  # noqa: BLE001 - phiên đã lưu, chỉ chưa vào pool (Nạp lại là xong)
                published = False
            context.notify()
        return {
            "ok": all(result["ok"] for result in results),
            "accepted": len(imported),
            "rejected": len(results) - len(imported),
            "published": published,
            "results": results,
        }

    @router.get("/status", summary="Account, lượt ước tính và hàng chờ")
    async def get_status() -> dict[str, object]:
        runtime = context.generation
        sync_state(runtime)
        pool = context.pool
        return {
            "client_mode": context.config.client.mode,
            "accounts": len(context.sessions),
            "account_states": pool.stats() if pool is not None else {},
            # Account Muse không cho tạo video ở khu vực của nó (vẫn nhận job ảnh).
            "video_blocked": pool.video_blocked_count() if pool is not None else 0,
            "video_quota_estimate": (
                pool.remaining_quota(datetime.now(UTC)) if pool is not None else 0
            ),
            "batch_running": runtime.state.is_running,
            "busy": runtime.is_busy,
            "queued": len(queue),
            "workers_online": len(hub.accepting()) if (hub := context.worker_hub) else 0,
        }

    @app.websocket(CONNECT_PATH)
    async def worker_connect(websocket: WebSocket) -> None:
        # Máy worker xác thực bằng mã + khoá máy trong tin hello, không dùng API key:
        # máy lạ chỉ được ghi "chờ duyệt", phải bấm Duyệt trên giao diện mới nhận job.
        hub = context.worker_hub
        if hub is None:
            await websocket.close(code=4404)
            return
        await websocket.accept()
        # Qua tunnel Cloudflare, IP thật của máy worker nằm trong header này.
        address = websocket.headers.get("cf-connecting-ip") or (
            websocket.client.host if websocket.client else None
        )
        await hub.serve(StarletteTransport(websocket), address=address)

    @app.get("/", include_in_schema=False)
    async def root() -> RedirectResponse:
        # Mở tên miền trên trình duyệt thấy ngay tài liệu thay vì một trang 404.
        return RedirectResponse("/docs")

    app.include_router(router)
    return app


class _EmbeddedServer(uvicorn.Server):
    """uvicorn chạy chung event loop với giao diện: Ctrl+C thuộc về server giao diện."""

    @contextlib.contextmanager
    def capture_signals(self):
        yield


def _bind(host: str, port: int) -> socket.socket:
    family = socket.AF_INET6 if ":" in host else socket.AF_INET
    return socket.create_server((host, port), family=family)


class ApiServer:
    """Bật/tắt server API theo cấu hình hiện tại; đổi cấu hình là áp dụng ngay."""

    def __init__(
        self,
        context: Any,
        *,
        log: Callable[[str], None] = print,
        dispatch_interval: float = DISPATCH_INTERVAL_SECONDS,
    ) -> None:
        self._context = context
        self._log = log
        self._dispatch_interval = dispatch_interval
        self.queue = ApiJobQueue(context)
        self.app = build_api_app(context, self.queue, log=log)
        self._server: _EmbeddedServer | None = None
        self._server_task: asyncio.Task[None] | None = None
        self._serving: tuple[str, int] | None = None
        self._dispatch_task: asyncio.Task[None] | None = None
        self._apply_lock: asyncio.Lock | None = None
        self._server_status = "Tắt"
        context.on_change(self._on_context_change)

    @property
    def address(self) -> tuple[str, int] | None:
        if self._server_task is None or self._server_task.done():
            return None
        return self._serving

    async def start(self) -> None:
        if self._dispatch_task is None:
            self._dispatch_task = asyncio.create_task(self._dispatch_loop())
        await self.apply()

    async def stop(self) -> None:
        task, self._dispatch_task = self._dispatch_task, None
        if task is not None:
            task.cancel()
            await asyncio.gather(task, return_exceptions=True)
        await self._stop_server()

    def _wanted(self) -> tuple[str, int] | None:
        api = self._context.config.api
        if not api.enabled or api.resolved_api_key() is None:
            return None
        return (api.host, api.port)

    def _on_context_change(self) -> None:
        self._refresh_status()  # public_url có thể vừa đổi
        if self._wanted() == self.address:
            return
        try:
            asyncio.get_running_loop().create_task(self.apply())
        except RuntimeError:
            pass  # Chưa có event loop (lúc khởi động): start() sẽ áp dụng.

    async def apply(self) -> None:
        if self._apply_lock is None:
            self._apply_lock = asyncio.Lock()
        async with self._apply_lock:
            wanted = self._wanted()
            if wanted is None or wanted != self.address:
                await self._start_server(wanted)
            self._refresh_status()

    async def _start_server(self, wanted: tuple[str, int] | None) -> None:
        await self._stop_server()
        api = self._context.config.api
        if not api.enabled:
            self._set_status("Tắt")
            return
        if wanted is None:
            self._set_status(
                "Chưa có key (ít nhất 16 ký tự) — API chưa mở. Bấm \"Tạo key mới\" rồi lưu"
            )
            return
        host, port = wanted
        try:
            sock = _bind(host, port)
        except OSError as exc:
            reason = exc.strerror or type(exc).__name__
            self._set_status(f"Không mở được cổng {host}:{port} ({reason})")
            return
        server = _EmbeddedServer(
            uvicorn.Config(
                self.app,
                log_config=None,
                access_log=False,
                lifespan="off",
                timeout_graceful_shutdown=2,
                # Ảnh tham chiếu gửi xuống máy worker đi nguyên file trong một tin nhắn.
                ws_max_size=MAX_MESSAGE_BYTES,
            )
        )
        self._server = server
        self._serving = wanted
        self._server_task = asyncio.create_task(self._serve(server, sock))
        shown = "127.0.0.1" if host in {"0.0.0.0", "::"} else host
        scope = "máy này và máy khác trong mạng" if host in {"0.0.0.0", "::"} else "máy này"
        self._set_status(
            f"Đang chạy cho {scope}: http://{shown}:{port} · tài liệu http://{shown}:{port}/docs"
        )

    async def _serve(self, server: _EmbeddedServer, sock: socket.socket) -> None:
        try:
            await server.serve(sockets=[sock])
        except SystemExit:
            # uvicorn gọi sys.exit khi khởi động lỗi; không được làm sập cả app.
            self._set_status("API dừng vì lỗi khởi động")
        except Exception as exc:  # noqa: BLE001
            self._set_status(f"API dừng vì lỗi ({type(exc).__name__})")
        finally:
            sock.close()

    async def _stop_server(self) -> None:
        server, task = self._server, self._server_task
        self._server = self._server_task = None
        self._serving = None
        if server is None or task is None:
            return
        server.should_exit = True
        try:
            await asyncio.wait_for(asyncio.shield(task), timeout=STOP_TIMEOUT_SECONDS)
        except TimeoutError:
            server.force_exit = True
            task.cancel()
            await asyncio.gather(task, return_exceptions=True)

    async def _dispatch_loop(self) -> None:
        while True:
            await asyncio.sleep(self._dispatch_interval)
            try:
                self.queue.dispatch()
            except Exception as exc:  # noqa: BLE001 - vòng nền không được chết
                self._log(f"API: lỗi khi chạy job đang chờ ({type(exc).__name__})")

    def _set_status(self, text: str) -> None:
        self._server_status = text
        self._refresh_status()

    def _refresh_status(self) -> None:
        text = self._server_status
        public_url = self._context.config.api.public_url
        if public_url and self.address is not None:
            text = f"{text} · public: {public_url}"
        if getattr(self._context, "api_status", None) != text:
            self._context.api_status = text
            self._log(f"API tạo video: {text}")
