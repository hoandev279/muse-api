from __future__ import annotations

from datetime import UTC, datetime
from pathlib import Path

from muse.accounts import AccountPool, QuotaPolicy
from muse.session_store import Session
from muse.ui.accounts_panel import COLUMNS


def _session(account: str, login_identity: str | None = None) -> Session:
    return Session(
        account=account,
        cookies={"sid": account},
        local_storage={},
        source=Path(f"{account}.zip"),
        login_identity=login_identity,
    )


def test_usage_exposes_exported_login_identity_separately_from_stable_id() -> None:
    pool = AccountPool(
        (_session("muse-account-abc123", "creator@gmail.com"),),
        QuotaPolicy(per_day=2, timezone="UTC"),
    )

    row = pool.usage(datetime(2026, 9, 2, tzinfo=UTC))[0]

    assert row["account"] == "muse-account-abc123"
    assert row["login_identity"] == "creator@gmail.com"


def test_legacy_email_account_is_a_useful_identity_fallback() -> None:
    pool = AccountPool(
        (_session("legacy@gmail.com"),),
        QuotaPolicy(per_day=2, timezone="UTC"),
    )

    row = pool.usage(datetime(2026, 9, 2, tzinfo=UTC))[0]

    assert row["login_identity"] == "legacy@gmail.com"


def test_accounts_table_has_login_identity_column() -> None:
    columns = {column["name"]: column for column in COLUMNS}

    assert columns["login_identity"]["label"] == "Email / tài khoản đăng nhập"


async def test_accounts_table_shows_when_each_account_was_added_newest_first(tmp_path: Path) -> None:
    from dataclasses import replace

    from nicegui import ui
    from nicegui.testing import user_simulation

    from muse.config import ClientConfig, Config
    from muse.ui.accounts_panel import build_accounts_tab
    from muse.ui.context import AppContext

    old = replace(
        _session("muse-account-old"),
        added_at=datetime(2026, 10, 1, 1, 0, tzinfo=UTC),
        changed_at=datetime(2026, 10, 1, 1, 0, 30, tzinfo=UTC),
    )
    renewed = replace(
        _session("muse-account-renewed"),
        added_at=datetime(2026, 10, 5, 2, 0, tzinfo=UTC),
        changed_at=datetime(2026, 10, 12, 3, 15, tzinfo=UTC),
    )
    newest = replace(
        _session("muse-account-new"),
        added_at=datetime(2026, 10, 13, 4, 30, tzinfo=UTC),
        changed_at=datetime(2026, 10, 13, 4, 30, tzinfo=UTC),
    )
    config = Config(tmp_path / "sessions", tmp_path / "output", client=ClientConfig(mode="demo"))
    config = replace(config, quota=QuotaPolicy(per_day=2, timezone="Asia/Ho_Chi_Minh"))
    context = AppContext(config=config, root=tmp_path)
    context.sessions = (old, renewed, newest)
    context.pool = AccountPool(context.sessions, config.quota)

    async with user_simulation(root=lambda: build_accounts_tab(context)) as user:
        await user.open("/")
        await user.should_see("Hiện 3 account")
        table = user.find(kind=ui.table).elements.pop()
        assert {"name": "added", "label": "Thêm vào hệ thống"}.items() <= next(
            column for column in table.columns if column["name"] == "added"
        ).items()

        rows = {row["account"]: row for row in table.rows}
        assert [row["account"] for row in table.rows] == [
            "muse-account-new",
            "muse-account-renewed",
            "muse-account-old",
        ]
        # Giờ Việt Nam (UTC+7); "cookie mới" chỉ hiện khi cookie đổi sau lúc thêm.
        assert rows["muse-account-new"]["added_label"] == "13/10/2026 11:30"
        assert rows["muse-account-new"]["cookie_label"] == ""
        assert rows["muse-account-old"]["cookie_label"] == ""
        assert rows["muse-account-renewed"]["added_label"] == "05/10/2026 09:00"
        assert rows["muse-account-renewed"]["cookie_label"] == "12/10/2026 10:15"
        assert rows["muse-account-new"]["added_ts"] > rows["muse-account-old"]["added_ts"]


async def test_accounts_table_lists_every_account_and_who_to_log_in_again(tmp_path: Path) -> None:
    from nicegui import ui
    from nicegui.testing import user_simulation

    from muse.accounts import AccountState
    from muse.config import ClientConfig, Config
    from muse.ui.accounts_panel import STATE_SLOT, build_accounts_tab
    from muse.ui.context import AppContext

    config = Config(tmp_path / "sessions", tmp_path / "output", client=ClientConfig(mode="demo"))
    context = AppContext(config=config, root=tmp_path)
    context.sessions = tuple(
        _session(f"muse-account-{n:03d}", f"user{n}@gmail.com") for n in range(250)
    )
    context.pool = AccountPool(context.sessions, config.quota)
    await context.pool.apply_session_validation(
        "muse-account-007", valid=False, now=datetime(2026, 10, 13, tzinfo=UTC), detail="logged out"
    )

    async with user_simulation(root=lambda: build_accounts_tab(context)) as user:
        await user.open("/")
        await user.should_see("Hiện 250 account khớp bộ lọc")
        table = user.find(kind=ui.table).elements.pop()

        assert len(table.rows) == 250, "không còn cắt ở 200 dòng"
        expired = next(row for row in table.rows if row["account"] == "muse-account-007")
        assert expired["state"] == AccountState.EXPIRED.value
        assert expired["login_identity"] == "user7@gmail.com"
        assert "Đăng nhập lại: " in STATE_SLOT
