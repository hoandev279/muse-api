"""Client chia job giữa máy chủ và các máy worker, thay chỗ client trình duyệt cho runner.

Runner vẫn giữ mọi quyết định (chọn account, đếm lượt, thử lại); client này chỉ
chọn MÁY mở trình duyệt cho account vừa nhận:

- Account không có proxy (đi bằng IP của máy đang chạy, đổi máy là Muse thấy IP
  đổi) luôn chạy trên máy chủ.
- Chỉ giao job cho máy worker có FEATURE_DOWNLOAD (giao được file kết quả về).
- Account cùng proxy đang mở ở máy nào thì ưu tiên máy đó: một proxy một trình duyệt.
- Còn lại: máy worker còn nhiều chỗ trống nhất, hết chỗ mới dùng máy chủ.
- Tắt "máy chủ cũng tạo" trên tab Máy worker thì máy chủ không mở trình duyệt nào:
  job chỉ chạy trên máy worker, account không proxy bị bỏ qua.
- Lần thử lại của một job tránh máy worker vừa gửi hỏng job đó: máy hỏng lỗi nhanh
  nên luôn trống nhất, không tránh thì nó hút hết các lần thử lại.

Một account gắn với một máy từ lúc gửi prompt tới lúc job cuối của nó xong (end_job).
Tải kết quả cũng chạy trên ĐÚNG máy đó: Muse không có URL tải, file chỉ nằm trong
trình duyệt đã chạy job (lệnh "download" → máy worker bấm tải rồi gửi nguyên file về).
Nhiều job cùng account (mỗi job một tab trong cùng cửa sổ) nên đều vào máy đang mở
account; máy worker bản cũ (không có FEATURE_PARALLEL_ACCOUNT) chỉ nhận một job/account.
"""

from __future__ import annotations

import asyncio
import logging
from collections import Counter
from collections.abc import Callable
from dataclasses import replace
from pathlib import Path
from typing import Any

from muse.client import ClientError, PollResult, ProgressHandler, SubmitResult
from muse.jobs import Job
from muse.session_store import Session
from muse.workers.hub import RemoteWorker, WorkerHub
from muse.workers.protocol import (
    SUBMIT_MAY_BE_SENT,
    WorkerLostError,
    b64decode,
    job_to_wire,
    poll_from_wire,
    session_to_wire,
    submit_from_wire,
)

logger = logging.getLogger(__name__)

LOCAL = ""
LOCAL_LABEL = "Máy chủ"
SLOT_WAIT_SECONDS = 600.0
SLOT_RECHECK_SECONDS = 5.0


def runs_on_master_only(session: Session) -> bool:
    return not session.proxy


def can_run_on(remote: RemoteWorker, job: Job) -> bool:
    del job
    return remote.supports_download


def combined_capacity(local_slots: int, remote_slots: int, max_total: int) -> int:
    """Số job chạy cùng lúc: máy chủ + máy worker, chặn bởi giới hạn chung (máy chủ luôn giữ phần của nó)."""
    return max(local_slots, min(max_total, local_slots + remote_slots))


class DistributedClient:
    def __init__(self, local: Any, hub: WorkerHub, *, local_slots: int) -> None:
        self._local = local
        self._hub = hub
        # Số job máy chủ được chạy khi bật "máy chủ cũng tạo" (runner.concurrency).
        self._configured_local_slots = max(1, local_slots)
        self._bindings: dict[str, str] = {}
        # Số job đang giữ chỗ của từng account trên máy trong _bindings.
        self._refs: Counter[str] = Counter()
        # job.index -> account của lượt đang chạy: end_job chỉ trả chỗ của lượt đã giữ.
        self._job_accounts: dict[int, str] = {}
        self._proxies: dict[str, str | None] = {}
        self._tasks: dict[str, tuple[str, str]] = {}
        self._stages: dict[int, Any] = {}
        self._used_remotes: set[str] = set()
        # job.index -> máy worker đã gửi hỏng job đó (xoá khi gửi được).
        self._failed_on: dict[int, set[str]] = {}
        self._progress_handler: ProgressHandler | None = None
        self._capacity_listeners: list[Callable[[int], None]] = []
        self._capacity = self.capacity()
        self._slot_freed = asyncio.Event()
        hub.active_client = self
        self._unsubscribe = hub.on_change(self._on_hub_change)

    def __getattr__(self, name: str) -> Any:
        # check_session, fetch_login_identity... luôn chạy trên máy chủ.
        if name.startswith("_"):
            raise AttributeError(name)
        return getattr(self._local, name)

    # ---- sức chứa ---------------------------------------------------------------

    @property
    def _local_slots(self) -> int:
        # Đọc lại mỗi lần: bật/tắt trên tab Máy worker có hiệu lực ngay giữa batch.
        return self._hub.local_slots(self._configured_local_slots)

    def capacity(self) -> int:
        """Tổng số job chạy cùng lúc: máy chủ + máy worker đang nhận, chặn bởi giới hạn chung.

        Ít nhất 1 để runner luôn còn một luồng chờ máy worker kết nối.
        """
        total = combined_capacity(self._local_slots, self._hub.remote_capacity(), self._hub.max_total)
        return max(1, total)

    def on_capacity_change(self, callback: Callable[[int], None]) -> None:
        self._capacity_listeners.append(callback)

    def _on_hub_change(self) -> None:
        self._slot_freed.set()
        capacity = self.capacity()
        if capacity == self._capacity:
            return
        self._capacity = capacity
        for callback in tuple(self._capacity_listeners):
            try:
                callback(capacity)
            except Exception:  # noqa: BLE001
                logger.exception("capacity listener failed")

    def _jobs_on(self) -> Counter[str]:
        """Số job đang chạy trên từng máy (một account có thể chạy nhiều job)."""
        used: Counter[str] = Counter()
        for account, target in self._bindings.items():
            used[target] += max(1, self._refs[account])
        return used

    def running_on(self, machine_id: str) -> int:
        return self._jobs_on()[machine_id]

    def machine_of(self, account: str) -> str | None:
        """Tên máy đang chạy account này (ghi vào kết quả job)."""
        target = self._bindings.get(account)
        if target is None:
            return None
        if target == LOCAL:
            return LOCAL_LABEL
        remote = self._hub.remotes.get(target)
        record = self._hub.registry.get(target)
        return remote.name if remote is not None else (record.name if record else target[:8])

    # ---- chọn máy ---------------------------------------------------------------

    def _room_for_another(self, target: str, used: Counter[str]) -> bool:
        """Máy đang mở account còn nhận thêm một job của chính account đó không."""
        if target == LOCAL:
            return used[LOCAL] < self._local_slots
        remote = next((r for r in self._hub.accepting() if r.machine_id == target), None)
        return (
            remote is not None
            and remote.supports_parallel_account
            and used[target] < remote.max_jobs
        )

    def _choose(self, session: Session, job: Job) -> str | None:
        used = self._jobs_on()
        if sum(used.values()) >= self.capacity():
            return None
        bound = self._bindings.get(session.account)
        if bound is not None:
            # Job thêm của account đang chạy: phải vào đúng máy đó (chung cửa sổ trình duyệt).
            return bound if self._room_for_another(bound, used) else None
        local_free = used[LOCAL] < self._local_slots
        if runs_on_master_only(session):
            return LOCAL if local_free else None
        remotes = [
            remote
            for remote in self._hub.accepting()
            if used[remote.machine_id] < remote.max_jobs and can_run_on(remote, job)
        ]
        failed = self._failed_on.get(job.index, set())
        healthy = [remote for remote in remotes if remote.machine_id not in failed]
        free_remote_ids = {remote.machine_id for remote in healthy}
        for account, target in self._bindings.items():
            if self._proxies.get(account) != session.proxy:
                continue
            if target in free_remote_ids or (target == LOCAL and local_free):
                return target

        def most_free(candidates: list[RemoteWorker]) -> str:
            return max(candidates, key=lambda remote: remote.max_jobs - used[remote.machine_id]).machine_id

        if healthy:
            return most_free(healthy)
        if local_free:
            return LOCAL
        # Chỉ còn máy vừa hỏng job này có chỗ: thử lại ở đó còn hơn đứng chờ.
        return most_free(remotes) if remotes else None

    def can_place(self, session: Session, job: Job) -> bool:
        """Runner hỏi trước khi nhận account: có máy nào chạy được nó ngay không."""
        return self._choose(session, job) is not None

    async def _reserve(self, session: Session, job: Job) -> str:
        loop = asyncio.get_running_loop()
        deadline = loop.time() + SLOT_WAIT_SECONDS
        while True:
            target = self._choose(session, job)
            if target is not None:
                self._bindings[session.account] = target
                self._refs[session.account] += 1
                self._job_accounts[job.index] = session.account
                self._proxies[session.account] = session.proxy
                self._hub.changed()
                return target
            remaining = deadline - loop.time()
            if remaining <= 0:
                raise ClientError("không còn chỗ trống trên máy nào", 503)
            self._slot_freed.clear()
            try:
                await asyncio.wait_for(self._slot_freed.wait(), min(remaining, SLOT_RECHECK_SECONDS))
            except TimeoutError:
                pass

    def _release(self, session: Session) -> str | None:
        """Trả hết chỗ của account (đóng cả cửa sổ)."""
        target = self._bindings.pop(session.account, None)
        self._refs.pop(session.account, None)
        self._proxies.pop(session.account, None)
        self._job_accounts = {k: a for k, a in self._job_accounts.items() if a != session.account}
        if target is not None:
            self._slot_freed.set()
            self._hub.changed()
        return target

    def _release_one(self, session: Session) -> None:
        """Trả chỗ của một job; job cuối của account thì bỏ gắn account với máy."""
        self._refs[session.account] -= 1
        if self._refs[session.account] <= 0:
            self._refs.pop(session.account, None)
            self._bindings.pop(session.account, None)
            self._proxies.pop(session.account, None)
        self._slot_freed.set()
        self._hub.changed()

    def _remote(self, target: str, *, accepted: bool) -> RemoteWorker:
        remote = self._hub.remotes.get(target)
        if remote is None:
            raise ClientError("máy worker vừa bị xoá khỏi danh sách", 503, request_accepted=accepted)
        return remote

    # ---- VideoClient ------------------------------------------------------------

    def set_progress_handler(self, handler: ProgressHandler | None) -> None:
        self._progress_handler = handler
        setter = getattr(self._local, "set_progress_handler", None)
        if callable(setter):
            setter(handler)

    def on_remote_progress(self, remote: RemoteWorker, progress: Any) -> None:
        self._stages[progress.job_index] = progress.stage
        if self._progress_handler is not None:
            self._progress_handler(progress)

    async def submit(self, session: Session, job: Job) -> SubmitResult:
        target = await self._reserve(session, job)
        if target == LOCAL:
            result = await self._local.submit(session, job)
            self._tasks[result.task_id] = (LOCAL, result.task_id)
            return result

        remote = self._remote(target, accepted=False)
        self._used_remotes.add(target)
        self._stages.pop(job.index, None)
        try:
            references = [await remote.share_file(path) for path in job.references]
        except OSError as exc:
            raise ClientError(f"không đọc được ảnh tham chiếu: {exc}", 400) from exc
        try:
            value = await remote.call(
                "submit",
                {"session": session_to_wire(session), "job": job_to_wire(job, references)},
            )
        except Exception as exc:
            self._failed_on.setdefault(job.index, set()).add(target)
            if isinstance(exc, WorkerLostError):
                # Mất máy sau khi đã bắt đầu nhập prompt: Muse có thể đã nhận, không tự gửi lại.
                may_be_sent = self._stages.get(job.index) in SUBMIT_MAY_BE_SENT
                raise ClientError(str(exc), 503, request_accepted=may_be_sent) from exc
            raise
        self._failed_on.pop(job.index, None)
        result = submit_from_wire(value)
        task_id = f"{target}/{result.task_id}"
        self._tasks[task_id] = (target, result.task_id)
        return replace(result, task_id=task_id)

    async def poll(self, session: Session, task_id: str) -> PollResult:
        target, original = self._tasks.get(task_id, (LOCAL, task_id))
        if target == LOCAL:
            return await self._local.poll(session, original)
        remote = self._remote(target, accepted=True)
        try:
            value = await remote.call("poll", {"account": session.account, "task_id": original})
        except WorkerLostError as exc:
            raise ClientError(str(exc), 503, request_accepted=True) from exc
        return poll_from_wire(value)

    async def reset_account(self, session: Session) -> None:
        target = self._bindings.get(session.account, LOCAL)
        if target == LOCAL:
            await self._local.reset_account(session)
            return
        remote = self._hub.remotes.get(target)
        if remote is None:
            return
        try:
            await remote.call("reset_account", {"account": session.account})
        except Exception as exc:  # noqa: BLE001 - runner không bắt lỗi ở bước này
            logger.warning("reset_account trên máy %s lỗi: %s", remote.name, exc)

    async def close_account(self, session: Session) -> None:
        target = self._bindings.get(session.account)
        try:
            if target is None or target == LOCAL:
                close = getattr(self._local, "close_account", None)
                if close is not None:
                    await close(session)
                return
            remote = self._hub.remotes.get(target)
            if remote is not None:
                try:
                    await remote.call("close_account", {"account": session.account})
                except WorkerLostError:
                    pass  # máy đã mất: trình duyệt của nó cũng không còn
        finally:
            self._release(session)

    async def end_job(self, session: Session, job_index: int, task_id: str | None = None) -> None:
        """Một lượt chạy xong: trả tab của job trên đúng máy đã chạy nó; máy tự đóng cửa sổ
        account khi không còn job nào khác của account đó."""
        if self._job_accounts.pop(job_index, None) is None:
            return  # lượt này chưa giữ được chỗ ở máy nào (hết chỗ lúc gửi): không có gì để đóng
        target = self._bindings.get(session.account)
        original: str | None = None
        if task_id is not None:
            _, original = self._tasks.pop(task_id, (LOCAL, task_id))
        try:
            if target is None or target == LOCAL:
                end = getattr(self._local, "end_job", None)
                if end is not None:
                    await end(session, job_index, original)
                elif (close := getattr(self._local, "close_account", None)) is not None:
                    await close(session)
                return
            remote = self._hub.remotes.get(target)
            if remote is None:
                return
            try:
                if remote.supports_parallel_account:
                    await remote.call(
                        "end_job",
                        {"account": session.account, "job_index": job_index, "task_id": original},
                    )
                else:
                    await remote.call("close_account", {"account": session.account})
            except WorkerLostError:
                pass  # máy đã mất: trình duyệt của nó cũng không còn
        finally:
            self._release_one(session)

    async def capture_failure(self, session: Session, task_id: str, reason: str) -> Path | None:
        target, original = self._tasks.get(task_id, (LOCAL, task_id))
        if target == LOCAL:
            capture = getattr(self._local, "capture_failure", None)
            return await capture(session, original, reason) if capture is not None else None
        remote = self._hub.remotes.get(target)
        if remote is None:
            return None
        try:
            value = await remote.call(
                "capture_failure",
                {"account": session.account, "task_id": original, "reason": reason},
            )
        except Exception:  # noqa: BLE001 - chỉ là ảnh để xem lại
            return None
        return self._hub.save_capture(remote, value) if isinstance(value, dict) else None

    async def download(self, session: Session, url: str, dest: Path) -> Path:
        target = self._bindings.get(session.account, LOCAL)
        if target == LOCAL:
            return await self._local.download(session, url, dest)
        remote = self._remote(target, accepted=True)
        try:
            value = await remote.call(
                "download", {"account": session.account, "url": url, "name": dest.name}
            )
        except WorkerLostError as exc:
            raise ClientError(str(exc), 503, request_accepted=True) from exc
        if not isinstance(value, dict):
            raise ClientError("máy worker không gửi file kết quả", 502, request_accepted=True)
        try:
            data = b64decode(value.get("data"))
        except (ValueError, TypeError) as exc:
            raise ClientError("file kết quả từ máy worker bị hỏng", 502) from exc
        if not data:
            raise ClientError("máy worker gửi file rỗng", 502)
        # Ảnh: máy worker có thể đổi đuôi theo tên file Muse đặt (png/webp…).
        suffix = Path(str(value.get("name") or "")).suffix.lower()
        target_path = dest.with_suffix(suffix) if suffix and suffix != dest.suffix.lower() else dest
        target_path.parent.mkdir(parents=True, exist_ok=True)
        part = target_path.with_name(target_path.name + ".part")
        part.write_bytes(data)
        part.replace(target_path)
        return target_path

    async def aclose(self) -> None:
        self._unsubscribe()
        if self._hub.active_client is self:
            self._hub.active_client = None
        for target in self._used_remotes:
            remote = self._hub.remotes.get(target)
            if remote is not None and remote.online:
                # Lưới an toàn: runner đã đóng từng account, đây dọn nốt trình duyệt sót.
                remote.fire("close_all", {})
        self._bindings.clear()
        self._refs.clear()
        self._job_accounts.clear()
        self._proxies.clear()
        self._failed_on.clear()
        self._hub.changed()
        await self._local.aclose()
