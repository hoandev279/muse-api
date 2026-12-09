from __future__ import annotations

from datetime import UTC, datetime
from pathlib import Path

import pytest

from muse.account_identity import sweep_login_identities
from muse.accounts import AccountPool, AccountState, QuotaPolicy
from muse.client import ClientError
from muse.errors import Outcome
from muse.session_store import Session, parse_payload

NOW = datetime(2026, 10, 13, 12, 0, tzinfo=UTC)


def session(account: str, identity: str | None = None) -> Session:
    return Session(
        account=account,
        cookies={"hatch_sess": account},
        local_storage={},
        source=Path(f"{account}.json"),
        login_identity=identity,
    )


def test_masked_phone_numbers_are_kept_as_login_identity() -> None:
    payload = {"cookies": [{"name": "sid", "value": "x"}], "login_identity": "+84******89"}

    assert parse_payload(payload, Path("a.json")).login_identity == "+84******89"


class FakeClient:
    def __init__(self, answers: dict[str, object]) -> None:
        self.answers = answers
        self.checked: list[str] = []
        self.closed: list[str] = []

    async def fetch_login_identity(self, session: Session) -> str | None:
        self.checked.append(session.account)
        answer = self.answers[session.account]
        if isinstance(answer, Exception):
            raise answer
        return answer  # type: ignore[return-value]

    async def close_account(self, session: Session) -> None:
        self.closed.append(session.account)


async def test_sweep_saves_identities_marks_logged_out_cookies_and_skips_the_rest() -> None:
    pool = AccountPool(
        (
            session("alive"),
            session("logged-out"),
            session("flaky"),
            session("no-email"),
            session("known", "known@gmail.com"),
            session("busy"),
        ),
        QuotaPolicy(per_day=2),
    )
    busy = None
    while busy is None or busy.key != "busy":
        if busy is not None:
            await pool.release(busy.key, Outcome.TRANSIENT, NOW, consume_quota=False)
        busy = await pool.acquire(NOW)
    client = FakeClient(
        {
            "alive": "alive@gmail.com",
            "logged-out": ClientError("session expired", status_code=401),
            "flaky": ClientError("proxy timeout", status_code=503),
            "no-email": None,
        }
    )
    saved: dict[str, str] = {}

    async def save(account: str, identity: str) -> Session:
        saved[account] = identity
        return session(account, identity)

    progress: list[tuple[int, int, int, int]] = []
    result = await sweep_login_identities(
        pool, client, save, on_progress=lambda *step: progress.append(step), now=lambda: NOW
    )

    # Đã có email hoặc đang chạy job thì không mở thêm cửa sổ.
    assert sorted(client.checked) == ["alive", "flaky", "logged-out", "no-email"]
    assert sorted(client.closed) == sorted(client.checked)
    assert saved == {"alive": "alive@gmail.com"}
    accounts = {account.key: account for account in pool.snapshot()}
    assert accounts["alive"].session.login_identity == "alive@gmail.com"
    assert accounts["logged-out"].state == AccountState.EXPIRED
    assert accounts["flaky"].state == AccountState.READY, "lỗi mạng không phải bị đăng xuất"
    assert (result.checked, result.found, result.logged_out) == (4, 1, 1)
    assert [key for key, _ in result.failures] == ["flaky"]
    assert progress[-1] == (4, 4, 1, 1)


async def test_sweep_can_target_one_freshly_imported_account() -> None:
    pool = AccountPool((session("a"), session("b")), QuotaPolicy(per_day=2))
    client = FakeClient({"a": "a@gmail.com", "b": "b@gmail.com"})

    async def save(account: str, identity: str) -> Session:
        return session(account, identity)

    result = await sweep_login_identities(pool, client, save, only=("b",))

    assert client.checked == ["b"] and result.found == 1



async def test_sweep_never_opens_an_account_a_job_is_using_and_blocks_jobs_meanwhile() -> None:
    import asyncio

    pool = AccountPool(
        (session("a"), session("b"), session("c")), QuotaPolicy(per_day=5, timezone="UTC")
    )
    opened = asyncio.Event()
    release = asyncio.Event()

    class SlowClient(FakeClient):
        async def fetch_login_identity(self, session: Session) -> str | None:
            self.checked.append(session.account)
            opened.set()
            await release.wait()
            return None

    client = SlowClient({})

    async def save(account: str, identity: str) -> Session | None:
        return None

    sweep = asyncio.create_task(
        sweep_login_identities(pool, client, save, concurrency=1, now=lambda: NOW)
    )
    await opened.wait()
    being_checked = client.checked[0]
    # Trong lúc đang kiểm tra: job không được nhận account đó.
    taken = {(await pool.acquire(NOW)).key, (await pool.acquire(NOW)).key}
    assert being_checked not in taken
    release.set()
    result = await sweep

    # Hai account còn lại đã bị job nhận trước khi tới lượt: không mở cửa sổ thứ hai.
    assert client.checked == [being_checked]
    assert len(result.failures) == 2
    assert not pool.is_in_use(being_checked), "kiểm tra xong thì trả account cho job"
