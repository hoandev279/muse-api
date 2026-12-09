"""Pool proxy: gán proxy cho account chưa có, lấy từ các proxy đã được đẩy lên.

- Pool = proxy thêm tay trên tab Proxy + proxy đi kèm session (file nhập, API
  session), trừ proxy đã bị tắt. Proxy của session tự vào pool lần nạp đầu.
- Account chưa có proxy nhận một proxy đang được ít account dùng nhất; hoà thì
  chọn ngẫu nhiên — ngẫu nhiên theo mã account, nên nạp lại với cùng pool ra cùng
  kết quả.
- Proxy đã gán được LƯU vào session: Muse gắn phiên đăng nhập với IP, đổi proxy
  mỗi lần nạp sẽ làm hỏng phiên. Nhập lại cookie không kèm proxy cũng giữ proxy cũ.

Gán xong, account có proxy nên chạy được cả trên máy worker (account không proxy
chỉ chạy trên máy chủ).
"""

from __future__ import annotations

import random
from collections import Counter
from collections.abc import Iterable, Sequence
from dataclasses import dataclass, replace
from typing import Any

from muse.proxy_store import SOURCE_SESSION, ProxyRecord
from muse.session_store import Session


@dataclass(frozen=True)
class ProxyAssignment:
    account: str
    proxy: str


@dataclass(frozen=True)
class ProxyPoolStats:
    proxies: int
    accounts_with_proxy: int
    accounts_without_proxy: int
    max_per_proxy: int

    def report(self) -> str:
        if not self.proxies:
            return "Pool proxy trống: chưa có session nào kèm proxy"
        text = (
            f"Pool proxy: {self.proxies} proxy cho {self.accounts_with_proxy} account "
            f"(nhiều nhất {self.max_per_proxy} account/proxy)"
        )
        if self.accounts_without_proxy:
            text += f" · {self.accounts_without_proxy} account chưa có proxy"
        return text


def pool_stats(sessions: Iterable[Session]) -> ProxyPoolStats:
    usage: Counter[str] = Counter()
    without = 0
    for session in sessions:
        if session.proxy:
            usage[session.proxy] += 1
        else:
            without += 1
    return ProxyPoolStats(len(usage), sum(usage.values()), without, max(usage.values(), default=0))


def plan_proxy_assignments(
    sessions: Iterable[Session],
    targets: Iterable[Session] | None = None,
    *,
    pool: Iterable[str] | None = None,
    reassign: bool = False,
) -> list[ProxyAssignment]:
    """Chọn proxy cho các account chưa có (mặc định: mọi account trong `sessions`).

    `sessions` là toàn bộ account (để đếm mỗi proxy đang gán cho bao nhiêu account);
    `targets` là các account cần gán, có thể chưa nằm trong `sessions` (vừa nhập).
    `pool`: các proxy được phép chọn (đang bật); None = mọi proxy đang có trong session.
    `reassign`: gán lại cả account đã có proxy (chuyển khỏi một proxy hỏng).
    """
    everyone = {session.account: session for session in sessions}
    wanted = {session.account: session for session in (targets if targets is not None else everyone.values())}
    everyone.update(wanted)
    moving = {account for account, session in wanted.items() if reassign or not session.proxy}
    counted = Counter(
        session.proxy for account, session in everyone.items() if session.proxy and account not in moving
    )
    if pool is None:
        usage = counted
    else:
        allowed = set(pool)
        usage = Counter({proxy: counted[proxy] for proxy in allowed})
    if not usage:
        return []
    plan: list[ProxyAssignment] = []
    for account in sorted(moving):
        least = min(usage.values())
        candidates = sorted(proxy for proxy, count in usage.items() if count == least)
        proxy = random.Random(account).choice(candidates)
        usage[proxy] += 1
        plan.append(ProxyAssignment(account, proxy))
    return plan


def sync_pool(storage: Any, sessions: Iterable[Session]) -> list[ProxyRecord]:
    """Đưa proxy của session chưa có trong kho vào pool; trả về toàn bộ danh sách proxy."""
    store = storage.proxy_store()
    records = store.load()
    known = {record.url for record in records}
    missing = [proxy for proxy in dict.fromkeys(s.proxy for s in sessions if s.proxy) if proxy not in known]
    if missing:
        records += store.add(missing, SOURCE_SESSION)
    return records


def enabled_pool(records: Iterable[ProxyRecord]) -> list[str]:
    return [record.url for record in records if record.enabled]


def assign_missing_proxies(
    storage: Any, sessions: Sequence[Session], targets: Sequence[Session] | None = None
) -> tuple[tuple[Session, ...], int]:
    """Gán + lưu proxy cho account chưa có. Trả về (targets đã cập nhật, số account vừa gán).

    Chạy ở luồng phụ (ghi SQL Server). Không có targets thì xử lý cả `sessions`.
    """
    pending = tuple(targets if targets is not None else sessions)
    pool = enabled_pool(sync_pool(storage, [*sessions, *pending]))
    plan = plan_proxy_assignments(sessions, pending, pool=pool)
    return _apply(storage, pending, plan, overwrite=False)


def move_accounts_off(
    storage: Any, sessions: Sequence[Session], proxy: str
) -> tuple[tuple[Session, ...], int]:
    """Chuyển mọi account đang đi `proxy` sang proxy khác đang bật, ít account nhất.

    Đổi IP của account: Muse có thể bắt đăng nhập lại với account mà cookie gắn chặt IP cũ.
    """
    targets = tuple(session for session in sessions if session.proxy == proxy)
    pool = [url for url in enabled_pool(sync_pool(storage, sessions)) if url != proxy]
    plan = plan_proxy_assignments(sessions, targets, pool=pool, reassign=True)
    return _apply(storage, targets, plan, overwrite=True)


def _apply(
    storage: Any, pending: tuple[Session, ...], plan: list[ProxyAssignment], *, overwrite: bool
) -> tuple[tuple[Session, ...], int]:
    if not plan:
        return pending, 0
    saved = {session.account: session for session in storage.set_proxies(
        [(item.account, item.proxy) for item in plan], overwrite=overwrite
    )}
    chosen = {item.account: item.proxy for item in plan}
    updated = tuple(
        saved.get(session.account)
        or (replace(session, proxy=chosen[session.account]) if session.account in chosen else session)
        for session in pending
    )
    return updated, len(plan)
