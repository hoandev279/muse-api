"""Cất session, lượt dùng/trạng thái account và lịch sử job trong SQL Server.

- Mỗi lần đọc/ghi mở một kết nối (ODBC tự giữ pool), nên an toàn khi gọi từ
  luồng của writer lịch sử lẫn từ event loop.
- Cookie + proxy (kể cả mật khẩu proxy) mã hoá bằng Windows DPAPI trước khi ghi.
- Lần đầu mở database, dữ liệu cũ (file session + 2 file SQLite) được chép sang
  một lần; file cũ giữ nguyên làm bản sao lưu.
"""

from __future__ import annotations

import hashlib
import json
import logging
import sqlite3
from collections.abc import Iterable, Iterator, Sequence
from contextlib import closing, contextmanager
from dataclasses import replace
from datetime import UTC, date, datetime
from pathlib import Path
from typing import Any

from muse.account_state_store import account_from_row
from muse.accounts import Account
from muse.config import DatabaseConfig
from muse.dpapi import DpapiError, protect, unprotect
from muse.history_query import (
    TOTAL_COLUMN,
    HistoryFilter,
    HistoryPage,
    HistoryStats,
    SqlServerDialect,
    collect_stats,
    indexes_query,
    page_query,
    stats_queries,
)
from muse.runner import JobResult, JobStatus
from muse.session_import import parse_session_upload, revival_fingerprint, safe_stem
from muse.proxy_store import SOURCE_MANUAL, ProxyRecord
from muse.session_store import Session, load_directory, parse_payload, proxy_label
from muse.user_store import UserRecord
from muse.ui.job_history_store import (
    INTERRUPTED_MESSAGE,
    JobHistoryError,
    JobHistoryStore,
)

logger = logging.getLogger(__name__)

PREFERRED_DRIVERS = ("ODBC Driver 18 for SQL Server", "ODBC Driver 17 for SQL Server")
CONNECT_TIMEOUT_SECONDS = 5
MIGRATION_MARKER = "migrated_from_files"
FORMAT_DPAPI = "dpapi-v1"
FORMAT_JSON = "json"

SCHEMA = (
    """
    IF OBJECT_ID(N'dbo.muse_sessions', N'U') IS NULL
    CREATE TABLE dbo.muse_sessions (
        account NVARCHAR(200) NOT NULL CONSTRAINT PK_muse_sessions PRIMARY KEY,
        payload VARBINARY(MAX) NOT NULL,
        payload_format VARCHAR(20) NOT NULL,
        payload_sha256 CHAR(64) NOT NULL,
        revival_sha256 CHAR(64) NOT NULL,
        login_identity NVARCHAR(254) NULL,
        proxy_host NVARCHAR(300) NULL,
        source VARCHAR(20) NOT NULL,
        auth_changed_at DATETIME2(6) NOT NULL,
        created_at DATETIME2(6) NOT NULL
            CONSTRAINT DF_muse_sessions_created_at DEFAULT SYSUTCDATETIME(),
        updated_at DATETIME2(6) NOT NULL
    )
    """,
    """
    IF OBJECT_ID(N'dbo.muse_account_state', N'U') IS NULL
    CREATE TABLE dbo.muse_account_state (
        account NVARCHAR(200) NOT NULL CONSTRAINT PK_muse_account_state PRIMARY KEY,
        state VARCHAR(20) NOT NULL,
        used_today INT NOT NULL,
        quota_day DATE NULL,
        last_error NVARCHAR(MAX) NULL,
        last_used DATETIME2(6) NULL,
        total_success INT NOT NULL,
        session_validated_at DATETIME2(6) NULL,
        updated_at DATETIME2(6) NOT NULL
    )
    """,
    """
    IF OBJECT_ID(N'dbo.muse_job_history', N'U') IS NULL
    CREATE TABLE dbo.muse_job_history (
        job_index INT NOT NULL CONSTRAINT PK_muse_job_history PRIMARY KEY,
        prompt NVARCHAR(MAX) NOT NULL,
        kind VARCHAR(10) NOT NULL,
        model NVARCHAR(100) NOT NULL,
        duration INT NOT NULL,
        ratio VARCHAR(10) NOT NULL,
        references_json NVARCHAR(MAX) NOT NULL,
        reference_previews_json NVARCHAR(MAX) NOT NULL,
        status VARCHAR(20) NOT NULL,
        stage VARCHAR(30) NULL,
        muse_request_id NVARCHAR(200) NULL,
        muse_conversation_id NVARCHAR(200) NULL,
        account NVARCHAR(200) NULL,
        video_path NVARCHAR(1000) NULL,
        thumbnail_path NVARCHAR(1000) NULL,
        image_paths_json NVARCHAR(MAX) NOT NULL,
        error NVARCHAR(MAX) NULL,
        attempts INT NOT NULL,
        started_at DATETIME2(6) NULL,
        finished_at DATETIME2(6) NULL,
        created_at DATETIME2(6) NOT NULL
            CONSTRAINT DF_muse_job_history_created_at DEFAULT SYSUTCDATETIME(),
        updated_at DATETIME2(6) NOT NULL
            CONSTRAINT DF_muse_job_history_updated_at DEFAULT SYSUTCDATETIME()
    )
    """,
    # Account bị Muse khoá tạo video theo khu vực (vẫn làm ảnh) — thêm sau.
    """
    IF COL_LENGTH(N'dbo.muse_account_state', N'video_blocked_at') IS NULL
    ALTER TABLE dbo.muse_account_state ADD video_blocked_at DATETIME2(6) NULL
    """,
    # Máy đã chạy job (máy chủ hay máy worker nào) — thêm sau, bảng cũ được nâng cấp.
    """
    IF COL_LENGTH(N'dbo.muse_job_history', N'machine') IS NULL
    ALTER TABLE dbo.muse_job_history ADD machine NVARCHAR(100) NULL
    """,
    # Mốc thời gian của job (có kết quả, chưa xong thì lúc bắt đầu) để lọc ngày/giờ
    # theo trang mà không quét cả bảng.
    """
    IF COL_LENGTH(N'dbo.muse_job_history', N'event_at') IS NULL
    ALTER TABLE dbo.muse_job_history ADD event_at AS COALESCE(finished_at, started_at) PERSISTED
    """,
    """
    IF NOT EXISTS (
        SELECT 1 FROM sys.indexes
        WHERE name = N'IX_muse_job_history_event_at'
          AND object_id = OBJECT_ID(N'dbo.muse_job_history')
    )
    CREATE INDEX IX_muse_job_history_event_at
        ON dbo.muse_job_history (event_at) INCLUDE (status)
    """,
    """
    IF NOT EXISTS (
        SELECT 1 FROM sys.indexes
        WHERE name = N'IX_muse_job_history_status'
          AND object_id = OBJECT_ID(N'dbo.muse_job_history')
    )
    CREATE INDEX IX_muse_job_history_status
        ON dbo.muse_job_history (status, job_index)
    """,
    """
    IF OBJECT_ID(N'dbo.muse_meta', N'U') IS NULL
    CREATE TABLE dbo.muse_meta (
        name VARCHAR(100) NOT NULL CONSTRAINT PK_muse_meta PRIMARY KEY,
        value NVARCHAR(MAX) NULL,
        updated_at DATETIME2(6) NOT NULL
            CONSTRAINT DF_muse_meta_updated_at DEFAULT SYSUTCDATETIME()
    )
    """,
    """
    IF OBJECT_ID(N'dbo.muse_users', N'U') IS NULL
    CREATE TABLE dbo.muse_users (
        username NVARCHAR(64) NOT NULL CONSTRAINT PK_muse_users PRIMARY KEY,
        password_hash VARCHAR(200) NOT NULL,
        created_at DATETIME2(6) NOT NULL,
        updated_at DATETIME2(6) NOT NULL
            CONSTRAINT DF_muse_users_updated_at DEFAULT SYSUTCDATETIME()
    )
    """,
    # Pool proxy (tab Proxy): URL có user/pass nên mã hoá như session; label để xem nhanh.
    """
    IF OBJECT_ID(N'dbo.muse_proxies', N'U') IS NULL
    CREATE TABLE dbo.muse_proxies (
        proxy_key CHAR(64) NOT NULL CONSTRAINT PK_muse_proxies PRIMARY KEY,
        payload VARBINARY(MAX) NOT NULL,
        payload_format VARCHAR(20) NOT NULL,
        label NVARCHAR(300) NOT NULL,
        enabled BIT NOT NULL CONSTRAINT DF_muse_proxies_enabled DEFAULT 1,
        source VARCHAR(20) NOT NULL,
        created_at DATETIME2(6) NOT NULL
            CONSTRAINT DF_muse_proxies_created_at DEFAULT SYSUTCDATETIME()
    )
    """,
)
UI_SECRET_META = "ui_session_secret"


class SqlServerError(RuntimeError):
    """Không kết nối hoặc không thao tác được với SQL Server."""


def _pyodbc():
    try:
        import pyodbc
    except ImportError as exc:  # pragma: no cover - phụ thuộc môi trường
        raise SqlServerError("thiếu thư viện pyodbc (pip install pyodbc)") from exc
    return pyodbc


def _utc_naive(value: datetime | None) -> datetime | None:
    """DATETIME2 không có múi giờ: luôn cất giờ UTC."""
    if value is None:
        return None
    if value.tzinfo is None:
        return value
    return value.astimezone(UTC).replace(tzinfo=None)


def _aware(value: object) -> datetime | None:
    if not isinstance(value, datetime):
        return None
    return value if value.tzinfo is not None else value.replace(tzinfo=UTC)


def _brace(value: str) -> str:
    """Giá trị trong connection string ODBC: bọc {} để dấu ; không cắt chuỗi."""
    return "{" + value.replace("}", "}}") + "}"


class SqlServerDatabase:
    def __init__(self, config: DatabaseConfig) -> None:
        self.config = config
        self._driver: str | None = None

    @property
    def label(self) -> str:
        return f"SQL Server {self.config.server}/{self.config.database}"

    def _pick_driver(self) -> str:
        if self.config.driver:
            return self.config.driver
        if self._driver is None:
            installed = set(_pyodbc().drivers())
            self._driver = next(
                (name for name in PREFERRED_DRIVERS if name in installed), None
            )
            if self._driver is None:
                raise SqlServerError(
                    "chưa cài ODBC Driver 18/17 for SQL Server trên máy này"
                )
        return self._driver

    def connection_string(self, database: str | None = None) -> str:
        config = self.config
        parts = [
            f"DRIVER={_brace(self._pick_driver())}",
            f"SERVER={_brace(config.server)}",
            f"DATABASE={_brace(database or config.database)}",
            "Encrypt=yes",
            f"TrustServerCertificate={'yes' if config.trust_server_certificate else 'no'}",
            "APP=muse-video",
        ]
        if config.trusted_connection:
            parts.append("Trusted_Connection=yes")
        else:
            parts.append(f"UID={_brace(config.username or '')}")
            parts.append(f"PWD={_brace(config.resolved_password() or '')}")
        return ";".join(parts)

    @contextmanager
    def connect(self, *, database: str | None = None, autocommit: bool = False) -> Iterator[Any]:
        pyodbc = _pyodbc()
        try:
            connection = pyodbc.connect(
                self.connection_string(database),
                timeout=CONNECT_TIMEOUT_SECONDS,
                autocommit=autocommit,
            )
        except pyodbc.Error as exc:
            raise SqlServerError(f"không kết nối được {self.label}: {_error_text(exc)}") from exc
        try:
            yield connection
        finally:
            connection.close()

    def ensure_schema(self) -> None:
        """Tạo database và các bảng nếu chưa có (cần quyền CREATE DATABASE lần đầu)."""
        pyodbc = _pyodbc()
        name = self.config.database
        try:
            with self.connect(database="master", autocommit=True) as connection:
                exists = connection.execute("SELECT DB_ID(?)", name).fetchone()[0]
                if exists is None:
                    # Tên đã được kiểm [A-Za-z0-9_] trong DatabaseConfig.
                    connection.execute(f"CREATE DATABASE [{name}]")
            with self.connect() as connection:
                for statement in SCHEMA:
                    connection.execute(statement)
                connection.commit()
        except pyodbc.Error as exc:
            raise SqlServerError(f"không tạo được bảng trong {self.label}: {_error_text(exc)}") from exc

    def get_meta(self, name: str) -> str | None:
        with self.connect() as connection:
            row = connection.execute(
                "SELECT value FROM dbo.muse_meta WHERE name = ?", name
            ).fetchone()
        return None if row is None else row[0]

    def set_meta(self, name: str, value: str) -> None:
        with self.connect() as connection:
            connection.execute(
                """
                UPDATE dbo.muse_meta WITH (UPDLOCK, SERIALIZABLE)
                SET value = ?, updated_at = SYSUTCDATETIME() WHERE name = ?;
                IF @@ROWCOUNT = 0
                    INSERT INTO dbo.muse_meta (name, value) VALUES (?, ?);
                """,
                value, name, name, value,
            )
            connection.commit()


def _error_text(exc: BaseException) -> str:
    """Lỗi ODBC rút gọn một dòng; connection string (có thể có mật khẩu) không nằm trong đó."""
    args = getattr(exc, "args", ())
    text = str(args[1] if len(args) > 1 else exc)
    return " ".join(text.split())[:300]


class SqlServerSessionStore:
    def __init__(self, database: SqlServerDatabase) -> None:
        self._database = database

    def _encode(self, session: Session) -> tuple[bytes, str, str]:
        plaintext = json.dumps(
            session.to_payload(), ensure_ascii=False, sort_keys=True
        ).encode("utf-8")
        digest = hashlib.sha256(plaintext).hexdigest()
        if self._database.config.encrypt_sessions:
            return protect(plaintext), FORMAT_DPAPI, digest
        return plaintext, FORMAT_JSON, digest

    @classmethod
    def _stored_proxy(cls, payload: bytes, payload_format: str) -> str | None:
        try:
            data = cls._decode(payload, payload_format)
        except (DpapiError, ValueError):
            return None
        proxy = data.get("proxy") if isinstance(data, dict) else None
        return proxy if isinstance(proxy, str) and proxy else None

    @staticmethod
    def _decode(payload: bytes, payload_format: str) -> object:
        if payload_format == FORMAT_DPAPI:
            payload = unprotect(bytes(payload))
        elif payload_format != FORMAT_JSON:
            raise ValueError(f"định dạng lạ {payload_format}")
        return json.loads(bytes(payload).decode("utf-8"))

    def load_all(self) -> tuple[tuple[Session, ...], tuple[str, ...]]:
        return self._load("", ())

    def load_one(self, account: str) -> Session | None:
        """Một tài khoản (vừa nhập) mà không phải giải mã lại cả kho."""
        sessions, failures = self._load("WHERE account = ?", (account,))
        if failures:
            raise SqlServerError(failures[0])
        return sessions[0] if sessions else None

    def load_many(self, accounts: Sequence[str]) -> tuple[Session, ...]:
        """Các tài khoản vừa nhập (cả lô) trong vài truy vấn, không giải mã lại cả kho."""
        found: list[Session] = []
        unique = list(dict.fromkeys(accounts))
        # SQL Server giới hạn 2100 tham số mỗi câu lệnh.
        for start in range(0, len(unique), LOAD_MANY_CHUNK):
            chunk = tuple(unique[start : start + LOAD_MANY_CHUNK])
            placeholders = ", ".join("?" for _ in chunk)
            sessions, failures = self._load(f"WHERE account IN ({placeholders})", chunk)
            if failures:
                raise SqlServerError(failures[0])
            found.extend(sessions)
        return tuple(found)

    def _load(
        self, where: str, params: tuple[object, ...]
    ) -> tuple[tuple[Session, ...], tuple[str, ...]]:
        pyodbc = _pyodbc()
        try:
            with self._database.connect() as connection:
                rows = connection.execute(
                    f"""
                    SELECT account, payload, payload_format, auth_changed_at, created_at,
                           login_identity
                    FROM dbo.muse_sessions {where} ORDER BY account
                    """,
                    *params,
                ).fetchall()
        except pyodbc.Error as exc:
            raise SqlServerError(f"không đọc được session: {_error_text(exc)}") from exc
        sessions: dict[str, Session] = {}
        failures: list[str] = []
        for account, payload, payload_format, changed_at, created_at, identity in rows:
            try:
                data = self._decode(payload, payload_format)
                session = parse_payload(data, Path(f"{safe_stem(account)}.json"))
            except (DpapiError, ValueError) as exc:
                reason = (
                    "không giải mã được — chỉ tài khoản Windows đã lưu nó mới đọc được"
                    if isinstance(exc, DpapiError)
                    else str(exc)
                )
                failures.append(f"{account}: {reason}")
                continue
            sessions[session.account] = replace(
                session,
                source=Path("sqlserver") / f"{safe_stem(account)}.json",
                changed_at=_aware(changed_at),
                added_at=_aware(created_at),
                login_identity=session.login_identity or identity,
            )
        return tuple(sessions.values()), tuple(failures)

    def set_login_identity(self, account: str, identity: str) -> Session | None:
        """Ghi email/SĐT đăng nhập (lấy từ Muse) mà không đổi cookie, nguồn hay lúc đổi cookie."""
        session = self.load_one(account)
        if session is None:
            return None
        updated = replace(session, login_identity=identity)
        payload, payload_format, digest = self._encode(updated)
        pyodbc = _pyodbc()
        try:
            with self._database.connect() as connection:
                connection.execute(
                    """
                    UPDATE dbo.muse_sessions SET payload = ?, payload_format = ?,
                        payload_sha256 = ?, login_identity = ?
                    WHERE account = ?
                    """,
                    pyodbc.Binary(payload), payload_format, digest, identity, account,
                )
                connection.commit()
        except pyodbc.Error as exc:
            raise SqlServerError(f"không lưu được email tài khoản: {_error_text(exc)}") from exc
        return updated

    def delete(self, accounts: Sequence[str]) -> int:
        """Xoá hẳn session của các account này; trả về số account đã xoá."""
        pyodbc = _pyodbc()
        removed = 0
        try:
            with self._database.connect() as connection:
                for account in accounts:
                    removed += connection.execute(
                        "DELETE FROM dbo.muse_sessions WHERE account = ?", account
                    ).rowcount
                connection.commit()
        except pyodbc.Error as exc:
            raise SqlServerError(f"không xoá được tài khoản: {_error_text(exc)}") from exc
        return removed

    def set_proxies(
        self, assignments: Sequence[tuple[str, str]], *, overwrite: bool = False
    ) -> tuple[Session, ...]:
        """Gán proxy (pool proxy) cho account, không đổi cookie hay lúc đổi cookie.

        overwrite=False: chỉ account chưa có proxy; True: đổi cả proxy đang có
        (chuyển account khỏi proxy hỏng trên tab Proxy).

        Không đẩy auth_changed_at: gán proxy không phải đăng nhập mới, account
        EXPIRED/BLOCKED không được vì thế mà tự mở lại. revival_sha256 thì cập nhật
        theo proxy mới, để lần đồng bộ sau (cùng cookie, cùng proxy) không bị coi là đổi.
        """
        wanted = dict(assignments)
        if not wanted:
            return ()
        pyodbc = _pyodbc()
        updated: list[Session] = []
        try:
            with self._database.connect() as connection:
                for session in self.load_many(list(wanted)):
                    if session.proxy and not overwrite:
                        updated.append(session)  # vừa có proxy từ nơi khác: giữ nguyên
                        continue
                    session = replace(session, proxy=wanted[session.account])
                    payload, payload_format, digest = self._encode(session)
                    connection.execute(
                        """
                        UPDATE dbo.muse_sessions SET payload = ?, payload_format = ?,
                            payload_sha256 = ?, revival_sha256 = ?, proxy_host = ?
                        WHERE account = ?
                        """,
                        pyodbc.Binary(payload), payload_format, digest,
                        revival_fingerprint(session), proxy_label(session.proxy),
                        session.account,
                    )
                    updated.append(session)
                connection.commit()
        except pyodbc.Error as exc:
            raise SqlServerError(f"không lưu được proxy đã gán: {_error_text(exc)}") from exc
        return tuple(updated)

    def save(
        self,
        session: Session,
        *,
        source: str,
        keep_unchanged: bool = False,
        changed_at: datetime | None = None,
    ) -> bool:
        """Ghi (thêm/cập nhật) một session. Trả về False nếu y hệt bản đang có.

        keep_unchanged=True (đồng bộ API): chỉ đẩy auth_changed_at lên khi cookie
        đăng nhập hoặc proxy đổi, để account BLOCKED/EXPIRED không tự mở lại vì
        một lần đồng bộ không có gì mới — giống cách bản file giữ mtime.
        """
        pyodbc = _pyodbc()
        now = _utc_naive(datetime.now(UTC))
        changed = _utc_naive(changed_at) or now
        try:
            with self._database.connect() as connection:
                cursor = connection.cursor()
                row = cursor.execute(
                    """
                    SELECT payload_sha256, revival_sha256, login_identity, payload, payload_format
                    FROM dbo.muse_sessions WITH (UPDLOCK, HOLDLOCK) WHERE account = ?
                    """,
                    session.account,
                ).fetchone()
                if row is not None and not session.login_identity and row[2]:
                    # Bản đồng bộ API không mang email: giữ email đã lấy từ Muse.
                    session = replace(session, login_identity=row[2])
                if row is not None and not session.proxy:
                    # Cookie nhập lại không kèm proxy: giữ proxy cũ (kể cả proxy pool đã
                    # gán) — Muse gắn phiên với IP, đổi IP là hỏng phiên.
                    session = replace(session, proxy=self._stored_proxy(row[3], row[4]))
                revival = revival_fingerprint(session)
                proxy_host = proxy_label(session.proxy) if session.proxy else None
                payload, payload_format, digest = self._encode(session)
                identity = session.login_identity
                if row is None:
                    cursor.execute(
                        """
                        INSERT INTO dbo.muse_sessions (
                            account, payload, payload_format, payload_sha256, revival_sha256,
                            login_identity, proxy_host, source, auth_changed_at, updated_at
                        ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                        """,
                        session.account, pyodbc.Binary(payload), payload_format, digest,
                        revival, identity, proxy_host, source, changed, now,
                    )
                    connection.commit()
                    return True
                if keep_unchanged and row[0] == digest:
                    connection.rollback()
                    return False
                bump = not keep_unchanged or row[1] != revival
                cursor.execute(
                    """
                    UPDATE dbo.muse_sessions SET
                        payload = ?, payload_format = ?, payload_sha256 = ?,
                        revival_sha256 = ?, login_identity = ?, proxy_host = ?,
                        source = ?, updated_at = ?,
                        auth_changed_at = CASE WHEN ? = 1 THEN ? ELSE auth_changed_at END
                    WHERE account = ?
                    """,
                    pyodbc.Binary(payload), payload_format, digest, revival, identity,
                    proxy_host, source, now, 1 if bump else 0, changed, session.account,
                )
                connection.commit()
                return True
        except pyodbc.Error as exc:
            raise SqlServerError(f"không lưu được session: {_error_text(exc)}") from exc

    def import_session_file(
        self, filename: str, content: bytes, *, keep_unchanged: bool = False
    ) -> tuple[Session, str]:
        session = parse_session_upload(filename, content)
        source = "api" if keep_unchanged else "import"
        self.save(session, source=source, keep_unchanged=keep_unchanged)
        return session, f"SQL Server ({session.account})"


LOAD_MANY_CHUNK = 500


class SqlServerProxyStore:
    """Cùng giao diện FileProxyStore: load / add / set_enabled / remove."""

    def __init__(self, database: SqlServerDatabase) -> None:
        self._database = database

    def load(self) -> list[ProxyRecord]:
        pyodbc = _pyodbc()
        try:
            with self._database.connect() as connection:
                rows = connection.execute(
                    "SELECT payload, payload_format, enabled, source, created_at "
                    "FROM dbo.muse_proxies ORDER BY created_at, proxy_key"
                ).fetchall()
        except pyodbc.Error as exc:
            raise SqlServerError(f"không đọc được danh sách proxy: {_error_text(exc)}") from exc
        records: list[ProxyRecord] = []
        for payload, payload_format, enabled, source, created_at in rows:
            try:
                data = payload if payload_format == FORMAT_JSON else unprotect(bytes(payload))
                url = bytes(data).decode("utf-8")
            except (DpapiError, ValueError):
                continue  # mã hoá bằng tài khoản Windows khác: bỏ qua, không làm hỏng cả pool
            records.append(ProxyRecord(url, bool(enabled), str(source), _aware(created_at)))
        return records

    def add(self, urls: Iterable[str], source: str = SOURCE_MANUAL) -> list[ProxyRecord]:
        pyodbc = _pyodbc()
        added: list[ProxyRecord] = []
        now = datetime.now(UTC)
        try:
            with self._database.connect() as connection:
                known = {
                    str(row[0])
                    for row in connection.execute("SELECT proxy_key FROM dbo.muse_proxies").fetchall()
                }
                for url in dict.fromkeys(urls):
                    record = ProxyRecord(url, True, source, now)
                    if record.key in known:
                        continue
                    plaintext = url.encode("utf-8")
                    if self._database.config.encrypt_sessions:
                        payload, payload_format = protect(plaintext), FORMAT_DPAPI
                    else:
                        payload, payload_format = plaintext, FORMAT_JSON
                    connection.execute(
                        "INSERT INTO dbo.muse_proxies (proxy_key, payload, payload_format, label, "
                        "enabled, source, created_at) VALUES (?, ?, ?, ?, 1, ?, ?)",
                        record.key, pyodbc.Binary(payload), payload_format, record.label,
                        source, _utc_naive(now),
                    )
                    known.add(record.key)
                    added.append(record)
                connection.commit()
        except pyodbc.Error as exc:
            raise SqlServerError(f"không lưu được proxy: {_error_text(exc)}") from exc
        return added

    def set_enabled(self, key: str, enabled: bool) -> bool:
        return self._execute("UPDATE dbo.muse_proxies SET enabled = ? WHERE proxy_key = ?", 1 if enabled else 0, key)

    def remove(self, key: str) -> bool:
        return self._execute("DELETE FROM dbo.muse_proxies WHERE proxy_key = ?", key)

    def _execute(self, statement: str, *params: object) -> bool:
        pyodbc = _pyodbc()
        try:
            with self._database.connect() as connection:
                count = connection.execute(statement, *params).rowcount
                connection.commit()
        except pyodbc.Error as exc:
            raise SqlServerError(f"không cập nhật được proxy: {_error_text(exc)}") from exc
        return count > 0

_ACCOUNT_STATE_COLUMNS = (
    "state, used_today, quota_day, last_error, last_used, total_success, "
    "updated_at, session_validated_at, video_blocked_at"
)


class SqlServerAccountStateStore:
    """Cùng giao diện AccountStateStore (SQLite): load(session) / save(account, updated_at)."""

    def __init__(self, database: SqlServerDatabase) -> None:
        self._database = database

    def _row(self, connection: Any, key: str) -> Sequence[object] | None:
        return connection.execute(
            f"SELECT {_ACCOUNT_STATE_COLUMNS} FROM dbo.muse_account_state WHERE account = ?",
            key,
        ).fetchone()

    def load(self, session: Session) -> Account | None:
        legacy_key: str | None = None
        with self._database.connect() as connection:
            row = self._row(connection, session.account)
            if (
                row is None
                and session.login_identity
                and session.login_identity != session.account
            ):
                row = self._row(connection, session.login_identity)
                if row is not None:
                    legacy_key = session.login_identity
        if row is None:
            return None
        converted = account_from_row(session, tuple(row))
        if converted is None:
            return None
        account, migrated = converted
        if migrated or legacy_key is not None:
            self.save(account, datetime.now(UTC))
        if legacy_key is not None:
            with self._database.connect() as connection:
                connection.execute(
                    "DELETE FROM dbo.muse_account_state WHERE account = ?", legacy_key
                )
                connection.commit()
        return account

    def save(self, account: Account, updated_at: datetime) -> None:
        pyodbc = _pyodbc()
        values = (
            account.state.value,
            account.used_today,
            account.quota_day,
            account.last_error,
            _utc_naive(account.last_used),
            account.total_success,
            _utc_naive(account.session_validated_at),
            _utc_naive(updated_at if updated_at.tzinfo else updated_at.replace(tzinfo=UTC)),
            _utc_naive(account.video_blocked_at),
        )
        try:
            with self._database.connect() as connection:
                connection.execute(
                    """
                    UPDATE dbo.muse_account_state WITH (UPDLOCK, SERIALIZABLE) SET
                        state = ?, used_today = ?, quota_day = ?, last_error = ?,
                        last_used = ?, total_success = ?, session_validated_at = ?,
                        updated_at = ?, video_blocked_at = ?
                    WHERE account = ?;
                    IF @@ROWCOUNT = 0
                        INSERT INTO dbo.muse_account_state (
                            state, used_today, quota_day, last_error, last_used,
                            total_success, session_validated_at, updated_at,
                            video_blocked_at, account
                        ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?);
                    """,
                    *values, account.key, *values, account.key,
                )
                connection.commit()
        except (pyodbc.Error, SqlServerError) as exc:
            # Pool trong bộ nhớ vẫn đúng; lần lưu sau của account sẽ ghi lại.
            # Không ném ra: một lần SQL Server chập chờn không được giết batch.
            logger.warning("Không lưu được trạng thái %s: %s", account.key, exc)

    def delete(self, accounts: Sequence[str]) -> None:
        """Bỏ lượt dùng/trạng thái của các account đã xoá hẳn khỏi kho."""
        pyodbc = _pyodbc()
        try:
            with self._database.connect() as connection:
                for account in accounts:
                    connection.execute(
                        "DELETE FROM dbo.muse_account_state WHERE account = ?", account
                    )
                connection.commit()
        except pyodbc.Error as exc:
            raise SqlServerError(f"không xoá được trạng thái tài khoản: {_error_text(exc)}") from exc


_JOB_COLUMNS = (
    "job_index, prompt, kind, model, duration, ratio, references_json, "
    "reference_previews_json, status, stage, muse_request_id, muse_conversation_id, "
    "account, video_path, thumbnail_path, image_paths_json, error, attempts, "
    "started_at, finished_at, machine"
)


class SqlServerJobHistoryStore:
    """Cùng giao diện JobHistoryStore (SQLite) cho GenerationRuntime."""

    def __init__(self, database: SqlServerDatabase) -> None:
        self._database = database

    @contextmanager
    def _connection(self, action: str) -> Iterator[Any]:
        pyodbc = _pyodbc()
        try:
            with self._database.connect() as connection:
                yield connection
        except pyodbc.Error as exc:
            raise JobHistoryError(f"không {action} lịch sử: {_error_text(exc)}") from exc
        except SqlServerError as exc:
            raise JobHistoryError(str(exc)) from exc

    def upsert_many(self, results: Iterable[JobResult]) -> None:
        rows = tuple(results)
        if not rows:
            return
        with self._connection("lưu được") as connection:
            cursor = connection.cursor()
            for result in rows:
                job = result.job
                values = (
                    job.prompt,
                    job.kind.value,
                    job.model,
                    job.duration,
                    job.ratio,
                    json.dumps(job.references, ensure_ascii=False),
                    json.dumps(job.reference_previews, ensure_ascii=False),
                    result.status.value,
                    result.stage.value if result.stage else None,
                    result.muse_request_id,
                    result.muse_conversation_id,
                    result.account,
                    str(result.video_path) if result.video_path else None,
                    str(result.thumbnail_path) if result.thumbnail_path else None,
                    json.dumps([str(path) for path in result.image_paths], ensure_ascii=False),
                    result.error,
                    result.attempts,
                    _utc_naive(result.started_at),
                    _utc_naive(result.finished_at),
                    result.machine,
                )
                cursor.execute(
                    """
                    UPDATE dbo.muse_job_history WITH (UPDLOCK, SERIALIZABLE) SET
                        prompt = ?, kind = ?, model = ?, duration = ?, ratio = ?,
                        references_json = ?, reference_previews_json = ?, status = ?,
                        stage = ?, muse_request_id = ?, muse_conversation_id = ?,
                        account = ?, video_path = ?, thumbnail_path = ?,
                        image_paths_json = ?, error = ?, attempts = ?, started_at = ?,
                        finished_at = ?, machine = ?, updated_at = SYSUTCDATETIME()
                    WHERE job_index = ?;
                    IF @@ROWCOUNT = 0
                        INSERT INTO dbo.muse_job_history (
                            prompt, kind, model, duration, ratio, references_json,
                            reference_previews_json, status, stage, muse_request_id,
                            muse_conversation_id, account, video_path, thumbnail_path,
                            image_paths_json, error, attempts, started_at, finished_at,
                            machine, job_index
                        ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?);
                    """,
                    *values, job.index, *values, job.index,
                )
            connection.commit()

    def load(self) -> tuple[JobResult, ...]:
        with self._connection("đọc được") as connection:
            cursor = connection.execute(
                f"SELECT {_JOB_COLUMNS} FROM dbo.muse_job_history ORDER BY job_index DESC"
            )
            columns = [column[0] for column in cursor.description]
            rows = [dict(zip(columns, row, strict=True)) for row in cursor.fetchall()]
        try:
            return tuple(JobHistoryStore._to_result(_as_text_times(row)) for row in rows)
        except (json.JSONDecodeError, TypeError, ValueError) as exc:
            raise JobHistoryError(f"không đọc được lịch sử: {exc}") from exc

    def query_page(
        self,
        flt: HistoryFilter,
        timezone: str,
        *,
        offset: int,
        limit: int,
        now: datetime | None = None,
    ) -> HistoryPage:
        select, params, count, count_params = page_query(
            SqlServerDialect(), "dbo.muse_job_history", _JOB_COLUMNS, flt, timezone,
            now or datetime.now(UTC), offset=offset, limit=limit,
        )
        with self._connection("đọc được") as connection:
            cursor = connection.execute(select, *params)
            columns = [column[0] for column in cursor.description]
            rows = [dict(zip(columns, row, strict=True)) for row in cursor.fetchall()]
            total = (
                int(rows[0][TOTAL_COLUMN]) if rows
                else int(connection.execute(count, *count_params).fetchone()[0])
            )
        try:
            results = tuple(JobHistoryStore._to_result(_as_text_times(row)) for row in rows)
        except (json.JSONDecodeError, TypeError, ValueError) as exc:
            raise JobHistoryError(f"không đọc được lịch sử: {exc}") from exc
        return HistoryPage(results, total)

    def query_indexes(
        self, flt: HistoryFilter, timezone: str, *, now: datetime | None = None
    ) -> tuple[int, ...]:
        sql, params = indexes_query(
            SqlServerDialect(), "dbo.muse_job_history", flt, timezone, now or datetime.now(UTC)
        )
        with self._connection("đọc được") as connection:
            return tuple(int(row[0]) for row in connection.execute(sql, *params).fetchall())

    def query_stats(
        self, flt: HistoryFilter, timezone: str, *, now: datetime | None = None
    ) -> HistoryStats:
        (bucket_sql, bucket_params), (machine_sql, machine_params) = stats_queries(
            SqlServerDialect(), "dbo.muse_job_history", flt, timezone, now or datetime.now(UTC)
        )
        with self._connection("thống kê được") as connection:
            buckets = [tuple(row) for row in connection.execute(bucket_sql, *bucket_params).fetchall()]
            machines = [tuple(row) for row in connection.execute(machine_sql, *machine_params).fetchall()]
        return collect_stats(buckets, machines, by_hour=flt.single_day)

    def next_index(self) -> int:
        with self._connection("đọc được số thứ tự") as connection:
            row = connection.execute(
                "SELECT COALESCE(MAX(job_index), 0) + 1 FROM dbo.muse_job_history"
            ).fetchone()
        return int(row[0])

    def delete(self, indexes: set[int]) -> int:
        ordered = tuple(sorted(indexes))
        if not ordered:
            return 0
        placeholders = ",".join("?" for _ in ordered)
        with self._connection("xóa được") as connection:
            cursor = connection.execute(
                f"DELETE FROM dbo.muse_job_history WHERE job_index IN ({placeholders})",
                *ordered,
            )
            deleted = cursor.rowcount
            connection.commit()
        return deleted

    def mark_interrupted(self) -> int:
        with self._connection("phục hồi được") as connection:
            cursor = connection.execute(
                """
                UPDATE dbo.muse_job_history SET
                    status = ?,
                    stage = NULL,
                    error = CASE WHEN error IS NULL OR error = N'' THEN ?
                                 ELSE error + N'; ' + ? END,
                    finished_at = COALESCE(finished_at, SYSUTCDATETIME()),
                    updated_at = SYSUTCDATETIME()
                WHERE status IN (?, ?)
                """,
                JobStatus.FAILED.value,
                INTERRUPTED_MESSAGE,
                INTERRUPTED_MESSAGE,
                JobStatus.PENDING.value,
                JobStatus.RUNNING.value,
            )
            updated = cursor.rowcount
            connection.commit()
        return updated


class SqlServerUserStore:
    """Tài khoản đăng nhập giao diện (bảng muse_users) + khoá ký cookie (muse_meta)."""

    def __init__(self, database: SqlServerDatabase) -> None:
        self._database = database

    def load_users(self) -> list[UserRecord]:
        with self._database.connect() as connection:
            rows = connection.execute(
                "SELECT username, password_hash, created_at FROM dbo.muse_users"
            ).fetchall()
        return [UserRecord(row[0], row[1], _aware(row[2])) for row in rows]

    def save_user(self, user: UserRecord) -> None:
        with self._database.connect() as connection:
            connection.execute(
                """
                UPDATE dbo.muse_users WITH (UPDLOCK, SERIALIZABLE)
                SET password_hash = ?, updated_at = SYSUTCDATETIME() WHERE username = ?;
                IF @@ROWCOUNT = 0
                    INSERT INTO dbo.muse_users (username, password_hash, created_at)
                    VALUES (?, ?, ?);
                """,
                user.password_hash, user.username,
                user.username, user.password_hash, _utc_naive(user.created_at),
            )
            connection.commit()

    def delete_user(self, username: str) -> None:
        with self._database.connect() as connection:
            connection.execute("DELETE FROM dbo.muse_users WHERE username = ?", username)
            connection.commit()

    def load_secret(self) -> bytes | None:
        value = self._database.get_meta(UI_SECRET_META)
        return bytes.fromhex(value) if value else None

    def save_secret(self, secret: bytes) -> None:
        self._database.set_meta(UI_SECRET_META, secret.hex())


def _as_text_times(row: dict[str, object]) -> dict[str, object]:
    """JobHistoryStore._to_result đọc giờ dạng chuỗi ISO (như SQLite)."""
    for key in ("started_at", "finished_at"):
        value = row.get(key)
        if isinstance(value, datetime):
            aware = value if value.tzinfo else value.replace(tzinfo=UTC)
            row[key] = aware.isoformat()
    return row


def migrate_from_files(
    database: SqlServerDatabase,
    *,
    sessions_dir: Path,
    account_state_path: Path,
    history_path: Path,
) -> str | None:
    """Chép dữ liệu bản file sang SQL Server đúng một lần. Trả về báo cáo, hoặc None."""
    if database.get_meta(MIGRATION_MARKER) is not None:
        return None

    sessions_store = SqlServerSessionStore(database)
    session_count = 0
    if sessions_dir.is_dir():
        sessions, _failures = load_directory(sessions_dir)
        for session in sessions:
            sessions_store.save(
                session, source="migrate", changed_at=session.last_changed()
            )
            session_count += 1

    state_count = 0
    if account_state_path.is_file():
        with closing(sqlite3.connect(account_state_path)) as connection:
            rows = connection.execute(
                "SELECT account, state, used_today, quota_day, last_error, last_used,"
                " total_success, session_validated_at, updated_at FROM account_state"
            ).fetchall()
        with database.connect() as connection:
            for row in rows:
                (account, state, used_today, quota_day, last_error, last_used,
                 total_success, validated_at, updated_at) = row
                exists = connection.execute(
                    "SELECT 1 FROM dbo.muse_account_state WHERE account = ?", account
                ).fetchone()
                if exists is not None:
                    continue
                connection.execute(
                    """
                    INSERT INTO dbo.muse_account_state (
                        account, state, used_today, quota_day, last_error, last_used,
                        total_success, session_validated_at, updated_at
                    ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)
                    """,
                    account, state, int(used_today),
                    date.fromisoformat(quota_day) if quota_day else None,
                    last_error, _parse_utc(last_used), int(total_success),
                    _parse_utc(validated_at), _parse_utc(updated_at) or _utc_naive(datetime.now(UTC)),
                )
                state_count += 1
            connection.commit()

    job_count = 0
    if history_path.is_file():
        results = JobHistoryStore(history_path).load()
        SqlServerJobHistoryStore(database).upsert_many(results)
        job_count = len(results)

    database.set_meta(MIGRATION_MARKER, datetime.now(UTC).isoformat())
    return (
        f"đã chép {session_count} session, {state_count} trạng thái account, "
        f"{job_count} job từ file sang {database.label}"
    )


def _parse_utc(value: object) -> datetime | None:
    if not value:
        return None
    parsed = datetime.fromisoformat(str(value))
    if parsed.tzinfo is None:
        parsed = parsed.replace(tzinfo=UTC)
    return _utc_naive(parsed)
