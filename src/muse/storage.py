"""Nơi cất session, lượt dùng/trạng thái account, lịch sử job và tài khoản đăng nhập
giao diện, theo [database].backend.

- "files": session là file JSON trong sessions_dir, lượt dùng + lịch sử là SQLite,
  tài khoản đăng nhập là ui_users.json.
- "sqlserver": tất cả trong một database SQL Server (xem muse.sqlserver_store).

App, script và API session chỉ làm việc qua đối tượng Storage này.
"""

from __future__ import annotations

import json
import os
from collections.abc import Sequence
from dataclasses import replace
from pathlib import Path
from typing import Any

from muse.account_state_store import ACCOUNT_STATE_FILENAME, AccountStateStore
from muse.config import Config, DatabaseConfig
from muse.proxy_store import PROXIES_FILENAME, FileProxyStore
from muse.session_import import import_session_file
from muse.session_store import Session, delete_from_directory, load_directory
from muse.user_store import USERS_FILENAME, FileUserStore, UserBackend

JOB_HISTORY_FILENAME = "job_history.sqlite3"


class FileStorage:
    backend = "files"

    def __init__(self, sessions_dir: Path, root: Path) -> None:
        self.sessions_dir = sessions_dir
        self.root = root
        self.startup_report: str | None = None

    @property
    def label(self) -> str:
        return self.sessions_dir.name

    def load_sessions(self) -> tuple[tuple[Session, ...], tuple[str, ...]]:
        return load_directory(self.sessions_dir)

    def load_session(self, account: str) -> Session | None:
        sessions, _ = self.load_sessions()
        return next((session for session in sessions if session.account == account), None)

    def load_sessions_for(self, accounts: Sequence[str]) -> tuple[Session, ...]:
        """Nhiều tài khoản một lượt: đọc thư mục một lần cho cả lô file vừa nhập."""
        wanted = set(accounts)
        sessions, _ = self.load_sessions()
        return tuple(session for session in sessions if session.account in wanted)

    def proxy_store(self) -> FileProxyStore:
        return FileProxyStore(self.root / PROXIES_FILENAME)

    def set_proxies(
        self, assignments: Sequence[tuple[str, str]], *, overwrite: bool = False
    ) -> tuple[Session, ...]:
        """Ghi proxy pool vào file JSON của account, giữ mtime (mtime mở lại account EXPIRED).

        Session dạng ZIP profile không ghi được: dùng proxy trong bộ nhớ tới lần nạp sau.
        """
        wanted = dict(assignments)
        sessions, _ = self.load_sessions()
        updated: list[Session] = []
        for session in sessions:
            proxy = wanted.get(session.account)
            if proxy is None or (session.proxy and not overwrite):
                continue
            path = session.source
            if path.suffix.lower() == ".json":
                stat = path.stat()
                data = json.loads(path.read_text(encoding="utf-8-sig"))
                if isinstance(data, list):
                    data = {"cookies": data}
                data["proxy"] = proxy
                path.write_text(json.dumps(data, ensure_ascii=False, indent=2), encoding="utf-8")
                os.utime(path, ns=(stat.st_atime_ns, stat.st_mtime_ns))
            updated.append(replace(session, proxy=proxy))
        return tuple(updated)

    def set_login_identity(self, account: str, identity: str) -> Session | None:
        """Ghi email/SĐT vào file JSON của tài khoản, giữ mtime (mtime mở lại account EXPIRED)."""
        session = self.load_session(account)
        if session is None:
            return None
        path = session.source
        if path.suffix.lower() == ".json":
            stat = path.stat()
            data = json.loads(path.read_text(encoding="utf-8"))
            if isinstance(data, list):
                data = {"cookies": data}
            data["login_identity"] = identity
            path.write_text(json.dumps(data, ensure_ascii=False, indent=2), encoding="utf-8")
            os.utime(path, ns=(stat.st_atime_ns, stat.st_mtime_ns))
        return replace(session, login_identity=identity)

    def import_session_file(
        self, filename: str, content: bytes, *, keep_unchanged: bool = False
    ) -> tuple[Session, str]:
        session, path = import_session_file(
            filename, content, self.sessions_dir, keep_unchanged=keep_unchanged
        )
        return session, path.name

    def delete_sessions(self, accounts: Sequence[str]) -> int:
        """Xoá hẳn account: mọi file session (kể cả bản trùng) và lượt dùng đã lưu."""
        removed = delete_from_directory(self.sessions_dir, set(accounts))
        self.account_state_store().delete(accounts)
        return len(removed)

    def account_state_store(self) -> AccountStateStore:
        return AccountStateStore(self.sessions_dir / ACCOUNT_STATE_FILENAME)

    def job_history_store(self) -> Any:
        from muse.ui.job_history_store import JobHistoryStore

        return JobHistoryStore(self.root / JOB_HISTORY_FILENAME)

    def user_store(self) -> UserBackend:
        return FileUserStore(self.root / USERS_FILENAME)


class SqlServerStorage:
    backend = "sqlserver"

    def __init__(self, config: DatabaseConfig, *, sessions_dir: Path, root: Path) -> None:
        from muse.sqlserver_store import (
            SqlServerDatabase,
            SqlServerSessionStore,
            migrate_from_files,
        )

        self.database = SqlServerDatabase(config)
        self.database.ensure_schema()
        # Lần đầu: chép session/lượt dùng/lịch sử bản file sang; file giữ làm bản sao lưu.
        self.startup_report = migrate_from_files(
            self.database,
            sessions_dir=sessions_dir,
            account_state_path=sessions_dir / ACCOUNT_STATE_FILENAME,
            history_path=root / JOB_HISTORY_FILENAME,
        )
        self._sessions = SqlServerSessionStore(self.database)

    @property
    def label(self) -> str:
        return self.database.label

    def load_sessions(self) -> tuple[tuple[Session, ...], tuple[str, ...]]:
        return self._sessions.load_all()

    def load_session(self, account: str) -> Session | None:
        return self._sessions.load_one(account)

    def load_sessions_for(self, accounts: Sequence[str]) -> tuple[Session, ...]:
        return self._sessions.load_many(accounts)

    def set_proxies(
        self, assignments: Sequence[tuple[str, str]], *, overwrite: bool = False
    ) -> tuple[Session, ...]:
        return self._sessions.set_proxies(assignments, overwrite=overwrite)

    def proxy_store(self) -> Any:
        from muse.sqlserver_store import SqlServerProxyStore

        return SqlServerProxyStore(self.database)

    def set_login_identity(self, account: str, identity: str) -> Session | None:
        return self._sessions.set_login_identity(account, identity)

    def import_session_file(
        self, filename: str, content: bytes, *, keep_unchanged: bool = False
    ) -> tuple[Session, str]:
        return self._sessions.import_session_file(
            filename, content, keep_unchanged=keep_unchanged
        )

    def delete_sessions(self, accounts: Sequence[str]) -> int:
        """Xoá hẳn account: session và lượt dùng đã lưu."""
        removed = self._sessions.delete(accounts)
        self.account_state_store().delete(accounts)
        return removed

    def account_state_store(self) -> Any:
        from muse.sqlserver_store import SqlServerAccountStateStore

        return SqlServerAccountStateStore(self.database)

    def job_history_store(self) -> Any:
        from muse.sqlserver_store import SqlServerJobHistoryStore

        return SqlServerJobHistoryStore(self.database)

    def user_store(self) -> UserBackend:
        from muse.sqlserver_store import SqlServerUserStore

        return SqlServerUserStore(self.database)


Storage = FileStorage | SqlServerStorage


def open_storage(config: Config, root: Path) -> Storage:
    """Mở nơi lưu theo cấu hình. SQL Server lỗi thì ném SqlServerError, không lặng lẽ
    quay về file: hai nơi lưu song song sẽ làm lệch lượt dùng."""
    if config.database.backend == "sqlserver":
        return SqlServerStorage(config.database, sessions_dir=config.sessions_dir, root=root)
    return FileStorage(config.sessions_dir, root)
