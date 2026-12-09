from __future__ import annotations

import pytest
from fastapi import FastAPI, Request, WebSocket
from fastapi.responses import PlainTextResponse
from starlette.testclient import TestClient
from starlette.websockets import WebSocketDisconnect

from muse.ui.auth import (
    COOKIE_NAME,
    LOCKOUT_SECONDS,
    MAX_FAILURES,
    SESSION_SECONDS,
    hash_password,
    install_auth,
    is_local,
    request_user,
    verify_password,
)
from muse.user_store import FileUserStore, UserDirectory, UserError

LOCAL = {"host": "127.0.0.1:8331"}
REMOTE = {"host": "muse-app.example.com", "cf-connecting-ip": "203.0.113.7", "cf-ray": "abc"}
FORM = {"content-type": "application/x-www-form-urlencoded"}


class Clock:
    def __init__(self) -> None:
        self.now = 1_000_000.0

    def __call__(self) -> float:
        return self.now


def fast_hash(password: str) -> str:
    return hash_password(password, iterations=1000)


def make_app(tmp_path, *, users: dict[str, str] | None = None):
    directory = UserDirectory(FileUserStore(tmp_path / "ui_users.json"))
    for name, password in (users if users is not None else {"admin": "mat-khau-1"}).items():
        directory.create(name, fast_hash(password))
    clock = Clock()
    app = FastAPI()

    @app.get("/page")
    async def page(request: Request) -> PlainTextResponse:
        return PlainTextResponse(f"giao dien cua {request_user(request)}")

    @app.websocket("/_nicegui_ws/socket.io/")
    async def ws(websocket: WebSocket) -> None:
        await websocket.accept()
        await websocket.send_text("ok")
        await websocket.close()

    install_auth(app, directory, clock=clock)
    client = TestClient(app, base_url="http://127.0.0.1:8331", follow_redirects=False)
    return client, directory, clock


def post(client: TestClient, path: str, body: str, headers=LOCAL):
    return client.post(path, content=body, headers={**headers, **FORM})


def login(client: TestClient, username: str, password: str, *, next_path="/page", headers=LOCAL):
    return post(client, "/login", f"username={username}&password={password}&next={next_path}", headers)


def session_cookie(response) -> str:
    header = response.headers["set-cookie"]
    assert "HttpOnly" in header and "samesite=lax" in header.lower()
    return header.split(";", 1)[0]


def test_password_hash_roundtrip() -> None:
    encoded = fast_hash("mat-khau-1")
    assert encoded.startswith("pbkdf2_sha256$1000$")
    assert verify_password("mat-khau-1", encoded)
    assert not verify_password("sai", encoded)
    assert not verify_password("mat-khau-1", None)
    assert not verify_password("mat-khau-1", "rac$rac")


def test_only_the_machine_itself_counts_as_local() -> None:
    def scope(headers):
        return {"headers": [(k.encode(), v.encode()) for k, v in headers.items()]}

    assert is_local(scope({"host": "127.0.0.1:8331"}))
    assert is_local(scope({"host": "localhost:8331"}))
    assert is_local(scope({"host": "[::1]:8331"}))
    assert not is_local(scope({"host": "muse-app.example.com"}))
    # Qua Cloudflare là từ xa, kể cả khi Host bị đặt thành 127.0.0.1.
    assert not is_local(scope({"host": "127.0.0.1:8331", "cf-connecting-ip": "1.2.3.4"}))


def test_everyone_must_log_in_even_on_this_machine(tmp_path) -> None:
    client, _, _ = make_app(tmp_path)

    for headers in (LOCAL, REMOTE):
        response = client.get("/page?a=1", headers=headers)
        assert response.status_code == 303
        assert response.headers["location"] == "/login?next=%2Fpage%3Fa%3D1"
    page = client.get("/login?next=/page", headers=LOCAL)
    assert "Tên đăng nhập" in page.text and "Mật khẩu" in page.text


def test_login_flow(tmp_path) -> None:
    client, _, _ = make_app(tmp_path)

    wrong = login(client, "admin", "sai-mat-khau")
    unknown = login(client, "ai-do", "mat-khau-1")
    assert wrong.status_code == unknown.status_code == 401
    assert "Sai tên đăng nhập hoặc mật khẩu" in wrong.text and "ai-do" in unknown.text

    ok = login(client, " ADMIN ", "mat-khau-1")
    assert ok.status_code == 303 and ok.headers["location"] == "/page"
    cookie = session_cookie(ok)
    page = client.get("/page", headers={**LOCAL, "cookie": cookie})
    assert page.status_code == 200 and page.text == "giao dien cua admin"
    # Đã đăng nhập mà mở /login thì về thẳng trang cần tới.
    assert client.get("/login?next=/page", headers={**LOCAL, "cookie": cookie}).headers[
        "location"
    ] == "/page"

    logout = client.get("/logout", headers={**LOCAL, "cookie": cookie})
    assert logout.status_code == 303 and f"{COOKIE_NAME}=" in logout.headers["set-cookie"]


def test_cookie_is_secure_only_over_https(tmp_path) -> None:
    client, _, _ = make_app(tmp_path)

    local = login(client, "admin", "mat-khau-1")
    remote = login(client, "admin", "mat-khau-1", headers={**REMOTE, "x-forwarded-proto": "https"})
    assert "Secure" not in local.headers["set-cookie"]
    assert "Secure" in remote.headers["set-cookie"]


def test_login_never_redirects_off_site(tmp_path) -> None:
    client, _, _ = make_app(tmp_path)
    for target in ("//evil.example", "https://evil.example", "/\\evil.example"):
        response = login(client, "admin", "mat-khau-1", next_path=target)
        assert response.headers["location"] == "/"


def test_repeated_failures_lock_the_ip_for_a_while(tmp_path) -> None:
    client, _, clock = make_app(tmp_path)
    for _ in range(MAX_FAILURES):
        assert login(client, "admin", "sai", headers=REMOTE).status_code == 401

    locked = login(client, "admin", "mat-khau-1", headers=REMOTE)
    assert locked.status_code == 429 and "thử lại sau" in locked.text
    # IP khác (ở đây là chính máy này) không bị khoá theo.
    assert login(client, "admin", "mat-khau-1").status_code == 303

    clock.now += LOCKOUT_SECONDS + 1
    assert login(client, "admin", "mat-khau-1", headers=REMOTE).status_code == 303


def test_sessions_end_on_password_change_deletion_and_expiry(tmp_path) -> None:
    client, users, clock = make_app(tmp_path, users={"admin": "mat-khau-1", "ban": "mat-khau-2"})

    def can_open(cookie: str) -> bool:
        return client.get("/page", headers={**LOCAL, "cookie": cookie}).status_code == 200

    admin = session_cookie(login(client, "admin", "mat-khau-1"))
    friend = session_cookie(login(client, "ban", "mat-khau-2"))
    users.set_password("admin", fast_hash("mat-khau-moi"))
    assert not can_open(admin) and can_open(friend)

    users.delete("ban")
    assert not can_open(friend)

    admin = session_cookie(login(client, "admin", "mat-khau-moi"))
    clock.now += SESSION_SECONDS + 1
    assert not can_open(admin)
    assert not can_open(f"{COOKIE_NAME}=admin.9999999999.{'0' * 64}")


def test_sessions_survive_an_app_restart(tmp_path) -> None:
    client, _, _ = make_app(tmp_path)
    cookie = session_cookie(login(client, "admin", "mat-khau-1"))

    restarted, _, _ = make_app(tmp_path, users={})  # cùng file tài khoản, app mới
    assert restarted.get("/page", headers={**LOCAL, "cookie": cookie}).status_code == 200


def test_websocket_needs_the_session_too(tmp_path) -> None:
    client, _, _ = make_app(tmp_path)
    for headers in (LOCAL, REMOTE):
        with pytest.raises(WebSocketDisconnect) as closed:
            with client.websocket_connect("/_nicegui_ws/socket.io/", headers=headers):
                pass
        assert closed.value.code == 1008

    cookie = session_cookie(login(client, "admin", "mat-khau-1"))
    with client.websocket_connect(
        "/_nicegui_ws/socket.io/", headers={**REMOTE, "cookie": cookie}
    ) as socket:
        assert socket.receive_text() == "ok"


def test_first_account_is_created_on_this_machine_only(tmp_path) -> None:
    client, users, _ = make_app(tmp_path, users={})

    assert client.get("/page", headers=REMOTE).headers["location"] == "/setup"
    assert client.get("/login", headers=LOCAL).headers["location"] == "/setup"
    remote = client.get("/setup", headers=REMOTE)
    assert remote.status_code == 403 and "127.0.0.1:8331" in remote.text
    attack = post(client, "/setup", "username=hacker&password=mat-khau-1&confirm=mat-khau-1", REMOTE)
    assert attack.status_code == 403 and not users.has_users()
    assert "Tạo tài khoản quản trị" in client.get("/setup", headers=LOCAL).text

    for body, message in (
        ("username=a&password=mat-khau-1&confirm=mat-khau-1", "Tên đăng nhập"),
        ("username=admin&password=ngan&confirm=ngan", "ít nhất"),
        ("username=admin&password=mat-khau-1&confirm=khac-nhau", "không khớp"),
    ):
        rejected = post(client, "/setup", body)
        assert rejected.status_code == 400 and message in rejected.text
    assert not users.has_users()

    created = post(client, "/setup", "username=Admin&password=mat-khau-1&confirm=mat-khau-1")
    assert created.status_code == 303 and created.headers["location"] == "/"
    cookie = session_cookie(created)
    assert client.get("/page", headers={**LOCAL, "cookie": cookie}).text == "giao dien cua admin"

    # Đã có tài khoản: /setup không tạo thêm được nữa.
    assert client.get("/setup", headers=LOCAL).headers["location"] == "/login"
    again = post(client, "/setup", "username=khac&password=mat-khau-1&confirm=mat-khau-1")
    assert again.headers["location"] == "/login"
    assert [user.username for user in users.list()] == ["admin"]


def test_user_directory_rules(tmp_path) -> None:
    store = FileUserStore(tmp_path / "ui_users.json")
    users = UserDirectory(store)
    users.create("Admin", fast_hash("mat-khau-1"), first=True)

    with pytest.raises(UserError, match="đã tồn tại"):
        users.create("admin", fast_hash("x"))
    with pytest.raises(UserError, match="Tên đăng nhập"):
        users.create("có dấu", fast_hash("x"))
    with pytest.raises(UserError, match="Đã có tài khoản"):
        users.create("thu-hai", fast_hash("x"), first=True)
    with pytest.raises(UserError, match="cuối cùng"):
        users.delete("admin")

    users.create("ban", fast_hash("mat-khau-2"))
    users.delete("ban")
    reopened = UserDirectory(store)
    assert [user.username for user in reopened.list()] == ["admin"]
    assert reopened.secret == users.secret and len(users.secret) == 32
    assert verify_password("mat-khau-1", reopened.get("admin").password_hash)
