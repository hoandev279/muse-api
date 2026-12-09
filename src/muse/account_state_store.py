"""SQLite persistence for non-secret account usage and health state."""

from __future__ import annotations

import sqlite3
from collections.abc import Sequence
from contextlib import closing
from datetime import UTC, date, datetime
from pathlib import Path

from muse.accounts import Account, AccountState, TERMINAL_STATES
from muse.session_store import Session

ACCOUNT_STATE_FILENAME = ".account_state.sqlite3"

LEGACY_CAPTCHA_ERRORS = frozenset(
    {
        "Muse risk control 710022004; cần CAPTCHA".casefold(),
        "blocked: Muse risk control 710022004; cần CAPTCHA".casefold(),
    }
)

LEGACY_UNVERIFIED_USAGE_MARKERS = (
    "qua han cho ket qua",
    "submitted_unknown",
    "khong co url video",
    "không có url video",
    "chưa trả url hội thoại",
    "không trả response",
)

SCHEMA = """
CREATE TABLE IF NOT EXISTS account_state (
    account TEXT PRIMARY KEY,
    state TEXT NOT NULL,
    used_today INTEGER NOT NULL,
    quota_day TEXT,
    last_error TEXT,
    last_used TEXT,
    total_success INTEGER NOT NULL,
    session_validated_at TEXT,
    updated_at TEXT NOT NULL,
    video_blocked_at TEXT
)
"""


def _as_date(value: object) -> date | None:
    if value is None or value == "":
        return None
    if isinstance(value, datetime):
        return value.date()
    if isinstance(value, date):
        return value
    return date.fromisoformat(str(value))


def _as_utc(value: object) -> datetime | None:
    if value is None or value == "":
        return None
    parsed = value if isinstance(value, datetime) else datetime.fromisoformat(str(value))
    if parsed.tzinfo is None:
        parsed = parsed.replace(tzinfo=UTC)
    return parsed


def account_from_row(session: Session, row: Sequence[object]) -> tuple[Account, bool] | None:
    """Dựng Account từ một dòng đã lưu (SQLite hay SQL Server đều dùng hàm này).

    row = (state, used_today, quota_day, last_error, last_used, total_success,
    updated_at, session_validated_at[, video_blocked_at]). Trả về (account, cần_ghi_lại) hoặc None
    nếu dòng hỏng. Cột ngày giờ có thể là chuỗi ISO (SQLite) hoặc date/datetime.
    """
    try:
        state = AccountState(row[0])
        used_today = max(0, int(row[1]))
        quota_day = _as_date(row[2])
        last_used = _as_utc(row[4])
        total_success = max(0, int(row[5]))
        updated_at = _as_utc(row[6])
        session_validated_at = _as_utc(row[7])
        video_blocked_at = _as_utc(row[8]) if len(row) > 8 else None
    except (TypeError, ValueError):
        return None
    if updated_at is None:
        return None

    last_error = row[3]
    migrated_captcha = (
        state == AccountState.BLOCKED
        and isinstance(last_error, str)
        and " ".join(last_error.split()).casefold() in LEGACY_CAPTCHA_ERRORS
    )
    if migrated_captcha:
        # Migrate the old behavior which persisted Muse's temporary CAPTCHA
        # challenge as a permanent block. Usage counters remain untouched.
        state = AccountState.READY
        last_error = None
    normalized_error = " ".join((last_error or "").split()).casefold()
    migrated_unverified_usage = state == AccountState.COOLDOWN and (
        any(marker in normalized_error for marker in LEGACY_UNVERIFIED_USAGE_MARKERS)
        or (not normalized_error and used_today > total_success)
    )
    if migrated_unverified_usage:
        # Bản cũ tính timeout/response thất lạc như một lượt đã dùng. Chỉ
        # giữ số có thể được chứng minh bằng tổng video thành công và mở lại
        # account; Muse sẽ xác nhận quota ở request thật tiếp theo.
        used_today = min(used_today, total_success)
        state = AccountState.READY
    # Cookie đăng nhập/proxy mới hơn lần account bị khoá: cho dùng lại. Khoá video theo
    # khu vực thì GIỮ: nó gắn với tài khoản Muse, cookie mới không đổi được quốc gia.
    changed = session.last_changed()
    if changed is not None and changed > updated_at and state in TERMINAL_STATES:
        state = AccountState.READY
        last_error = None

    account = Account(
        session=session,
        state=state,
        used_today=used_today,
        quota_day=quota_day,
        last_error=last_error,
        last_used=last_used,
        total_success=total_success,
        session_validated_at=session_validated_at,
        video_blocked_at=video_blocked_at,
    )
    return account, migrated_captcha or migrated_unverified_usage


class AccountStateStore:
    """Persist counters and states without ever storing cookies or tokens."""

    def __init__(self, path: Path) -> None:
        self.path = path
        self.path.parent.mkdir(parents=True, exist_ok=True)
        with closing(self._connect()) as connection:
            connection.execute(SCHEMA)
            columns = {
                row[1]
                for row in connection.execute("PRAGMA table_info(account_state)")
            }
            if "session_validated_at" not in columns:
                connection.execute(
                    "ALTER TABLE account_state ADD COLUMN session_validated_at TEXT"
                )
            if "video_blocked_at" not in columns:
                connection.execute(
                    "ALTER TABLE account_state ADD COLUMN video_blocked_at TEXT"
                )
            connection.commit()

    def _connect(self) -> sqlite3.Connection:
        connection = sqlite3.connect(self.path, timeout=5.0)
        connection.execute("PRAGMA journal_mode=WAL")
        connection.execute("PRAGMA busy_timeout=5000")
        return connection

    def load(self, session: Session) -> Account | None:
        legacy_account_key: str | None = None
        with closing(self._connect()) as connection:
            row = connection.execute(
                """
                SELECT state, used_today, quota_day, last_error, last_used,
                       total_success, updated_at, session_validated_at,
                       video_blocked_at
                FROM account_state
                WHERE account = ?
                """,
                (session.account,),
            ).fetchone()
            if (
                row is None
                and session.login_identity
                and session.login_identity != session.account
            ):
                row = connection.execute(
                    """
                    SELECT state, used_today, quota_day, last_error, last_used,
                           total_success, updated_at, session_validated_at,
                           video_blocked_at
                    FROM account_state
                    WHERE account = ?
                    """,
                    (session.login_identity,),
                ).fetchone()
                if row is not None:
                    legacy_account_key = session.login_identity
        if row is None:
            return None
        converted = account_from_row(session, row)
        if converted is None:
            return None
        account, migrated = converted
        if migrated or legacy_account_key is not None:
            self.save(account, datetime.now(UTC))
        if legacy_account_key is not None:
            # The canonical row is safely written first; then remove the old
            # email-keyed alias so one login cannot carry two quota counters.
            with closing(self._connect()) as connection:
                connection.execute(
                    "DELETE FROM account_state WHERE account = ?",
                    (legacy_account_key,),
                )
                connection.commit()
        return account

    def save(self, account: Account, updated_at: datetime) -> None:
        if updated_at.tzinfo is None:
            updated_at = updated_at.replace(tzinfo=UTC)
        with closing(self._connect()) as connection:
            connection.execute(
                """
                INSERT INTO account_state (
                    account, state, used_today, quota_day, last_error,
                    last_used, total_success, session_validated_at, updated_at,
                    video_blocked_at
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                ON CONFLICT(account) DO UPDATE SET
                    state = excluded.state,
                    used_today = excluded.used_today,
                    quota_day = excluded.quota_day,
                    last_error = excluded.last_error,
                    last_used = excluded.last_used,
                    total_success = excluded.total_success,
                    session_validated_at = excluded.session_validated_at,
                    updated_at = excluded.updated_at,
                    video_blocked_at = excluded.video_blocked_at
                """,
                (
                    account.key,
                    account.state.value,
                    account.used_today,
                    account.quota_day.isoformat() if account.quota_day else None,
                    account.last_error,
                    account.last_used.isoformat() if account.last_used else None,
                    account.total_success,
                    (
                        account.session_validated_at.astimezone(UTC).isoformat()
                        if account.session_validated_at
                        else None
                    ),
                    updated_at.astimezone(UTC).isoformat(),
                    (
                        account.video_blocked_at.astimezone(UTC).isoformat()
                        if account.video_blocked_at
                        else None
                    ),
                ),
            )
            connection.commit()

    def delete(self, accounts: Sequence[str]) -> None:
        """Bỏ lượt dùng/trạng thái của các account đã xoá hẳn khỏi kho."""
        with closing(self._connect()) as connection:
            connection.executemany(
                "DELETE FROM account_state WHERE account = ?", [(key,) for key in accounts]
            )
            connection.commit()
