"""Chạy thật trên SQL Server cục bộ (.\\SQLEXPRESS) với một database tạm; tự bỏ qua nếu không có."""

from __future__ import annotations

import json
import os
import sqlite3
import uuid
from dataclasses import replace
from datetime import UTC, date, datetime, timedelta
from pathlib import Path

import pytest

from muse.account_state_store import AccountStateStore
from muse.accounts import Account, AccountState
from muse.config import ConfigError, DatabaseConfig, load_config, save_config, parse_config
from muse.jobs import Job, MediaKind
from muse.runner import JobResult, JobStatus
from muse.ui.job_history_store import INTERRUPTED_MESSAGE, JobHistoryStore

pyodbc = pytest.importorskip("pyodbc")

from muse.sqlserver_store import (  # noqa: E402
    SqlServerAccountStateStore,
    SqlServerDatabase,
    SqlServerError,
    SqlServerJobHistoryStore,
    SqlServerSessionStore,
    SqlServerUserStore,
)
from muse.storage import SqlServerStorage  # noqa: E402
from muse.user_store import UserDirectory, UserError  # noqa: E402

SERVER = os.environ.get("MUSE_TEST_SQLSERVER", ".\\SQLEXPRESS")


def session_json(*, session_id: str = "s1", tracking: str = "t1", proxy_password: str = "pw") -> bytes:
    payload = {
        "cookies": [
            {"name": "hatch_native_auth_device", "value": "uid-1", "domain": ".muse.ai", "path": "/"},
            {"name": "hatch_sess", "value": session_id, "domain": ".muse.ai", "path": "/"},
            {"name": "ttwid", "value": tracking, "domain": ".muse.ai", "path": "/"},
        ],
        "proxy": f"http://user:{proxy_password}@proxy.example:8080",
        "user_agent": "Mozilla/5.0 Chrome/152.0.0.0",
        "localStorage": {"k": "v"},
    }
    return json.dumps(payload).encode()


@pytest.fixture(scope="module")
def database() -> SqlServerDatabase:
    name = f"MuseMediaTest_{uuid.uuid4().hex[:12]}"
    db = SqlServerDatabase(DatabaseConfig(backend="sqlserver", server=SERVER, database=name))
    try:
        db.ensure_schema()
    except SqlServerError as exc:
        pytest.skip(f"không có SQL Server để test: {exc}")
    yield db
    with db.connect(database="master", autocommit=True) as connection:
        connection.execute(f"ALTER DATABASE [{name}] SET SINGLE_USER WITH ROLLBACK IMMEDIATE")
        connection.execute(f"DROP DATABASE [{name}]")


@pytest.fixture
def db(database: SqlServerDatabase) -> SqlServerDatabase:
    with database.connect() as connection:
        for table in (
            "muse_sessions", "muse_account_state", "muse_job_history", "muse_meta", "muse_users"
        ):
            connection.execute(f"DELETE FROM dbo.{table}")
        connection.commit()
    return database


def raw_session_row(db: SqlServerDatabase, account: str):
    with db.connect() as connection:
        return connection.execute(
            "SELECT payload, payload_format, proxy_host, auth_changed_at, source"
            " FROM dbo.muse_sessions WHERE account = ?",
            account,
        ).fetchone()


def test_session_roundtrip_is_encrypted_at_rest(db) -> None:
    store = SqlServerSessionStore(db)
    imported, label = store.import_session_file("a.json", session_json())

    (loaded,), failures = store.load_all()

    assert failures == ()
    assert label == f"SQL Server ({imported.account})"
    assert loaded.account == imported.account and loaded.account.startswith("muse-account-")
    assert loaded.cookies == imported.cookies
    assert loaded.proxy == "http://user:pw@proxy.example:8080"
    assert loaded.user_agent == imported.user_agent
    assert loaded.local_storage == {"k": "v"}
    assert loaded.changed_at is not None and loaded.changed_at.tzinfo is not None
    assert loaded.added_at is not None and loaded.added_at.tzinfo is not None
    payload, payload_format, proxy_host, _, source = raw_session_row(db, loaded.account)
    assert payload_format == "dpapi-v1" and source == "import"
    assert b"uid-1" not in bytes(payload) and b"pw@" not in bytes(payload)
    assert proxy_host == "http://proxy.example:8080", "cột xem nhanh không được có mật khẩu proxy"


def test_unencrypted_mode_stores_plain_json(database) -> None:
    db = SqlServerDatabase(replace(database.config, encrypt_sessions=False))
    store = SqlServerSessionStore(db)
    session, _ = store.import_session_file("a.json", session_json())
    try:
        payload, payload_format, *_ = raw_session_row(db, session.account)
        assert payload_format == "json" and b"uid-1" in bytes(payload)
        assert SqlServerSessionStore(database).load_all()[0][0].account == session.account
    finally:
        with db.connect() as connection:
            connection.execute("DELETE FROM dbo.muse_sessions")
            connection.commit()


def test_api_sync_only_bumps_login_time_when_login_or_proxy_changes(db) -> None:
    store = SqlServerSessionStore(db)
    session, _ = store.import_session_file("a.json", session_json(), keep_unchanged=True)
    first_changed = raw_session_row(db, session.account)[3]

    assert store.save(session, source="api", keep_unchanged=True) is False

    store.import_session_file("a.json", session_json(tracking="t2"), keep_unchanged=True)
    assert raw_session_row(db, session.account)[3] == first_changed
    assert store.load_all()[0][0].cookies["ttwid"] == "t2", "cookie phụ mới vẫn được lưu"

    store.import_session_file("a.json", session_json(session_id="s2"), keep_unchanged=True)
    assert raw_session_row(db, session.account)[3] > first_changed

    bumped = raw_session_row(db, session.account)[3]
    store.import_session_file("a.json", session_json(session_id="s2", proxy_password="pw2"), keep_unchanged=True)
    assert raw_session_row(db, session.account)[3] > bumped, "đổi proxy cũng là đăng nhập mới"


def test_blocked_account_reopens_only_after_a_new_login(db) -> None:
    sessions = SqlServerSessionStore(db)
    states = SqlServerAccountStateStore(db)
    sessions.import_session_file("a.json", session_json())
    (session,), _ = sessions.load_all()
    later = datetime.now(UTC) + timedelta(seconds=5)
    states.save(Account(session, state=AccountState.BLOCKED, last_error="bị chặn"), later)

    assert states.load(session).state == AccountState.BLOCKED

    sessions.import_session_file("a.json", session_json(tracking="other"), keep_unchanged=True)
    (session,), _ = sessions.load_all()
    assert states.load(session).state == AccountState.BLOCKED, "cookie phụ không mở lại account"

    states.save(
        Account(session, state=AccountState.BLOCKED, last_error="bị chặn"),
        datetime.now(UTC) - timedelta(seconds=5),
    )
    sessions.import_session_file("a.json", session_json(session_id="new-login"), keep_unchanged=True)
    (session,), _ = sessions.load_all()
    reopened = states.load(session)
    assert reopened.state == AccountState.READY and reopened.last_error is None


def test_account_state_roundtrip(db) -> None:
    sessions = SqlServerSessionStore(db)
    sessions.import_session_file("a.json", session_json())
    (session,), _ = sessions.load_all()
    store = SqlServerAccountStateStore(db)
    used_at = datetime(2026, 10, 7, 2, 7, 28, 622648, tzinfo=UTC)
    account = Account(
        session,
        state=AccountState.COOLDOWN,
        used_today=2,
        quota_day=date(2026, 10, 7),
        last_error="hết credit",
        last_used=used_at,
        total_success=5,
        session_validated_at=used_at,
    )

    store.save(account, datetime.now(UTC))
    loaded = store.load(session)

    assert loaded == account
    assert store.load(replace(session, account="khong-co")) is None


def result(index: int, status: JobStatus = JobStatus.DONE, **extra) -> JobResult:
    job = Job(index=index, prompt=f"prompt {index} có dấu", duration=5, ratio="16:9")
    return JobResult(job=job, status=status, **extra)


def test_job_history_store_matches_the_sqlite_store(db) -> None:
    store = SqlServerJobHistoryStore(db)
    started = datetime(2026, 10, 7, 2, 7, 28, 622648, tzinfo=UTC)
    image_job = Job(index=3, prompt="ảnh", kind=MediaKind.IMAGE, model="muse-image", ratio="1:1")
    rows = (
        result(1, account="acc", video_path=Path("output/0001.mp4"), started_at=started,
               finished_at=started + timedelta(minutes=5), muse_conversation_id="384",
               machine="XEON-01"),
        result(2, JobStatus.RUNNING, attempts=1),
        JobResult(job=image_job, status=JobStatus.DONE,
                  image_paths=(Path("output/0003_01.png"), Path("output/0003_02.png"))),
    )

    store.upsert_many(rows)
    store.upsert_many((replace(rows[0], error=None, attempts=2),))
    loaded = store.load()

    assert [item.job.index for item in loaded] == [3, 2, 1]
    assert loaded[2] == replace(rows[0], attempts=2)
    assert loaded[0] == rows[2]
    assert store.next_index() == 4

    assert store.mark_interrupted() == 1
    interrupted = {item.job.index: item for item in store.load()}[2]
    assert interrupted.status == JobStatus.FAILED
    assert interrupted.error == INTERRUPTED_MESSAGE
    assert interrupted.finished_at is not None

    assert store.delete({1, 99}) == 1
    assert [item.job.index for item in store.load()] == [3, 2]


def test_job_history_pages_filters_and_stats_in_sql(db) -> None:
    from test_history_query import check_history_store

    check_history_store(SqlServerJobHistoryStore(db))
    with db.connect() as connection:
        names = {
            row[0]
            for row in connection.execute(
                "SELECT name FROM sys.indexes WHERE object_id = OBJECT_ID(N'dbo.muse_job_history')"
            ).fetchall()
        }
    assert {"IX_muse_job_history_event_at", "IX_muse_job_history_status"} <= names


def test_old_history_table_gets_the_machine_column(db) -> None:
    with db.connect() as connection:
        connection.execute("ALTER TABLE dbo.muse_job_history DROP COLUMN machine")
        connection.commit()

    db.ensure_schema()
    store = SqlServerJobHistoryStore(db)
    store.upsert_many((result(7, machine="Máy chủ"),))

    assert store.load()[0].machine == "Máy chủ"


def test_first_open_copies_file_data_once(db, tmp_path) -> None:
    sessions_dir = tmp_path / "sessions"
    sessions_dir.mkdir()
    (sessions_dir / "a.json").write_bytes(session_json())
    from muse.session_store import load_session

    session = load_session(sessions_dir / "a.json")
    file_state = AccountStateStore(sessions_dir / ".account_state.sqlite3")
    file_state.save(
        Account(session, state=AccountState.READY, used_today=1, quota_day=date(2026, 10, 7),
                total_success=3),
        datetime.now(UTC),
    )
    JobHistoryStore(tmp_path / "job_history.sqlite3").upsert_many((result(1), result(2)))
    config = replace(db.config)

    storage = SqlServerStorage(config, sessions_dir=sessions_dir, root=tmp_path)

    assert storage.startup_report == (
        f"đã chép 1 session, 1 trạng thái account, 2 job từ file sang {db.label}"
    )
    (loaded,), _ = storage.load_sessions()
    assert loaded.account == session.account
    state = storage.account_state_store().load(loaded)
    assert (state.used_today, state.total_success) == (1, 3)
    assert [item.job.index for item in storage.job_history_store().load()] == [2, 1]
    # Lần mở sau không chép lại (file cũ đã thành bản sao lưu, có thể cũ hơn DB).
    with sqlite3.connect(sessions_dir / ".account_state.sqlite3") as connection:
        connection.execute("UPDATE account_state SET used_today = 0")
    assert SqlServerStorage(config, sessions_dir=sessions_dir, root=tmp_path).startup_report is None
    assert storage.account_state_store().load(loaded).used_today == 1


def test_unreadable_session_is_reported_not_fatal(db) -> None:
    store = SqlServerSessionStore(db)
    session, _ = store.import_session_file("a.json", session_json())
    with db.connect() as connection:
        connection.execute(
            "UPDATE dbo.muse_sessions SET payload = CAST('hong' AS VARBINARY(MAX)) WHERE account = ?",
            session.account,
        )
        connection.commit()

    sessions, failures = store.load_all()

    assert sessions == ()
    assert len(failures) == 1 and "không giải mã được" in failures[0]


def test_app_context_runs_on_sql_server(db, tmp_path) -> None:
    from muse.config import Config
    from muse.ui.context import AppContext

    config = Config(tmp_path / "sessions", tmp_path / "output", database=db.config)
    SqlServerJobHistoryStore(db).upsert_many((result(7),))
    db.set_meta("migrated_from_files", "test")

    context = AppContext(config=config, root=tmp_path)

    assert context.storage.label == db.label
    assert 7 in context.generation.state.results
    assert not (tmp_path / "job_history.sqlite3").exists(), "không được tạo SQLite song song"


def test_unreachable_server_fails_loudly(tmp_path) -> None:
    config = DatabaseConfig(backend="sqlserver", server="127.0.0.1,1", database="KhongCo")

    with pytest.raises(SqlServerError) as error:
        SqlServerStorage(config, sessions_dir=tmp_path, root=tmp_path)

    assert "không kết nối được" in str(error.value)


@pytest.mark.parametrize(
    "kwargs",
    [
        {"backend": "mysql"},
        {"database": "Muse;DROP"},
        {"database": ""},
        {"server": " "},
        {"trusted_connection": False},
        {"encrypt_sessions": "yes"},
    ],
)
def test_database_config_validation(kwargs) -> None:
    with pytest.raises(ConfigError):
        DatabaseConfig(**kwargs)


def test_database_section_roundtrips_through_toml(tmp_path) -> None:
    config = parse_config(
        {"database": {"backend": "sqlserver", "server": ".\\SQLEXPRESS", "database": "MuseMedia"}},
        tmp_path,
    )
    target = tmp_path / "config.toml"
    save_config(config, target)

    assert "server = '.\\SQLEXPRESS'" in target.read_text(encoding="utf-8")
    assert load_config(target).database == config.database


def test_login_accounts_and_session_secret_live_in_the_database(db) -> None:
    users = UserDirectory(SqlServerUserStore(db))
    assert not users.has_users() and len(users.secret) == 32
    users.create("admin", "pbkdf2_sha256$1000$c2FsdA$aGFzaA", first=True)
    users.create("ban", "pbkdf2_sha256$1000$c2FsdA$aGFzaDI")
    users.set_password("admin", "pbkdf2_sha256$1000$c2FsdA$bW9p")
    users.delete("ban")

    reopened = UserDirectory(SqlServerUserStore(db))
    assert reopened.secret == users.secret, "khởi động lại app không được đổi khoá ký cookie"
    [admin] = reopened.list()
    assert admin.username == "admin" and admin.password_hash.endswith("$bW9p")
    assert admin.created_at.tzinfo is not None
    with pytest.raises(UserError):
        reopened.create("thu-hai", "x", first=True)


def test_added_at_stays_when_the_login_cookie_is_renewed(db) -> None:
    store = SqlServerSessionStore(db)
    store.import_session_file("a.json", session_json(session_id="s1"))
    (first,), _ = store.load_all()

    store.import_session_file("a.json", session_json(session_id="s2"))
    (renewed,), _ = store.load_all()

    assert renewed.account == first.account
    assert renewed.added_at == first.added_at
    assert renewed.changed_at > first.changed_at


def test_load_one_reads_just_the_imported_account(db) -> None:
    store = SqlServerSessionStore(db)
    imported, _ = store.import_session_file("a.json", session_json())

    loaded = store.load_one(imported.account)

    assert loaded is not None and loaded.cookies == imported.cookies
    assert loaded.added_at is not None and loaded.changed_at is not None
    assert store.load_one("muse-account-missing") is None


def test_login_identity_from_muse_survives_later_api_syncs(db) -> None:
    store = SqlServerSessionStore(db)
    payload = session_json()
    imported, _ = store.import_session_file("a.json", payload)

    updated = store.set_login_identity(imported.account, "owner@gmail.com")
    # Đồng bộ API sau đó gửi lại cookie (cũ rồi đổi ttwid), không kèm email.
    store.import_session_file("api-session.json", payload, keep_unchanged=True)
    store.import_session_file("api-session.json", session_json(tracking="t2"), keep_unchanged=True)

    (loaded,), _ = store.load_all()
    assert updated is not None and updated.login_identity == "owner@gmail.com"
    assert loaded.login_identity == "owner@gmail.com"
    assert loaded.cookies["ttwid"] == "t2"
    assert loaded.changed_at == store.load_one(imported.account).changed_at


def _without_proxy(content: bytes) -> bytes:
    data = json.loads(content)
    data.pop("proxy")
    return json.dumps(data).encode()


def test_pool_proxy_is_saved_without_reopening_the_account_and_survives_reimport(db) -> None:
    store = SqlServerSessionStore(db)
    session, _ = store.import_session_file("a.json", _without_proxy(session_json()))
    assert session.proxy is None
    changed_before = raw_session_row(db, session.account)[3]

    (assigned,) = store.set_proxies([(session.account, "http://u:p@pool.example:9000")])

    assert assigned.proxy == "http://u:p@pool.example:9000"
    assert store.load_one(session.account).proxy == "http://u:p@pool.example:9000"
    payload, _, proxy_host, changed_after, _ = raw_session_row(db, session.account)
    assert changed_after == changed_before, "gán proxy không phải đăng nhập mới"
    assert proxy_host == "http://pool.example:9000"
    assert b"p@pool" not in bytes(payload), "proxy vẫn nằm trong payload đã mã hoá"

    # Nhập lại cùng cookie không kèm proxy (file hay API): vẫn đi proxy đã gán.
    store.import_session_file("a.json", _without_proxy(session_json(tracking="t9")), keep_unchanged=True)
    assert store.load_one(session.account).proxy == "http://u:p@pool.example:9000"
    assert raw_session_row(db, session.account)[3] == changed_before
    # Cookie mới mang proxy riêng thì proxy đó thắng.
    store.import_session_file("a.json", session_json(session_id="s9"))
    assert store.load_one(session.account).proxy == "http://user:pw@proxy.example:8080"


def test_proxy_pool_table_is_encrypted_and_toggles(db) -> None:
    from muse.sqlserver_store import SqlServerProxyStore
    from muse.proxy_store import proxy_key

    with db.connect() as connection:
        connection.execute("DELETE FROM dbo.muse_proxies")
        connection.commit()
    store = SqlServerProxyStore(db)
    url = "http://user:secretpw@pool.example:9000"

    assert [r.url for r in store.add([url])] == [url]
    assert store.add([url]) == []
    with db.connect() as connection:
        payload, label = connection.execute("SELECT payload, label FROM dbo.muse_proxies").fetchone()
    assert b"secretpw" not in bytes(payload) and label == "http://pool.example:9000"
    assert store.set_enabled(proxy_key(url), False)
    assert [(r.url, r.enabled) for r in store.load()] == [(url, False)]
    assert store.remove(proxy_key(url)) and store.load() == []
