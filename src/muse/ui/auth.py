"""Đăng nhập giao diện bằng tên đăng nhập + mật khẩu, cho mọi người (cả trên máy này).

- Mọi request — trang, file tĩnh, video, lẫn websocket của NiceGUI — phải có cookie
  phiên hợp lệ; không có thì chuyển sang /login.
- Chưa có tài khoản nào: /setup tạo tài khoản đầu tiên, và chỉ mở được ngay trên máy
  chạy app để người ngoài Internet không chiếm trước.
- Cookie ký HMAC bằng khoá lưu trong database (khởi động lại app vẫn còn phiên); đổi
  mật khẩu hoặc xoá tài khoản là các phiên cũ của tài khoản đó hết hiệu lực.
- Nhập sai nhiều lần thì khoá theo IP một lúc; mật khẩu chỉ lưu dạng băm PBKDF2.
"""

from __future__ import annotations

import asyncio
import base64
import functools
import hashlib
import hmac
import html
import secrets
import time
from collections.abc import Callable
from http.cookies import SimpleCookie
from typing import Any
from urllib.parse import parse_qs, quote

from fastapi import FastAPI, Request
from fastapi.responses import HTMLResponse, JSONResponse, RedirectResponse, Response

from muse.user_store import (
    MIN_PASSWORD_LENGTH,
    UserDirectory,
    UserError,
    UserRecord,
    check_password,
    normalize_username,
)

COOKIE_NAME = "muse_ui_session"
SESSION_SECONDS = 7 * 24 * 3600
PBKDF2_ITERATIONS = 600_000
MAX_FAILURES = 5
FAILURE_WINDOW_SECONDS = 600
LOCKOUT_SECONDS = 600
MAX_FORM_BYTES = 4096
LOCAL_HOSTS = frozenset({"127.0.0.1", "localhost", "[::1]"})
OPEN_PATHS = frozenset({"/login", "/logout", "/setup"})
# API JSON của giao diện React: chưa đăng nhập thì trả 401 (không chuyển trang), và
# mọi lệnh thay đổi dữ liệu phải kèm header này — trang lạ không tự gửi được header
# tuỳ ý sang đây, nên không lừa trình duyệt đã đăng nhập gửi lệnh thay người dùng.
UI_API_PREFIX = "/ui-api/"
UI_REQUEST_HEADER = b"x-muse-ui"
SAFE_METHODS = frozenset({"GET", "HEAD", "OPTIONS"})
USER_STATE_KEY = "muse_user"
HASH_PREFIX = "pbkdf2_sha256"


def _b64(data: bytes) -> str:
    return base64.urlsafe_b64encode(data).decode("ascii").rstrip("=")


def _unb64(text: str) -> bytes:
    return base64.urlsafe_b64decode(text + "=" * (-len(text) % 4))


def hash_password(password: str, *, iterations: int = PBKDF2_ITERATIONS) -> str:
    salt = secrets.token_bytes(16)
    digest = hashlib.pbkdf2_hmac("sha256", password.encode("utf-8"), salt, iterations)
    return f"{HASH_PREFIX}${iterations}${_b64(salt)}${_b64(digest)}"


def verify_password(password: str, encoded: str | None) -> bool:
    parts = (encoded or "").split("$")
    if len(parts) != 4 or parts[0] != HASH_PREFIX or not parts[1].isdigit():
        return False
    _, iterations, salt, digest = parts
    try:
        expected = _unb64(digest)
        actual = hashlib.pbkdf2_hmac(
            "sha256", password.encode("utf-8"), _unb64(salt), int(iterations)
        )
    except (ValueError, TypeError):
        return False
    return hmac.compare_digest(actual, expected)


@functools.cache
def _dummy_hash() -> str:
    return hash_password(secrets.token_urlsafe(16))


def _check_login(password: str, encoded: str | None) -> bool:
    """Tên đăng nhập không tồn tại vẫn tốn thời gian băm như thật: không dò được tên."""
    return verify_password(password, encoded or _dummy_hash()) and encoded is not None


def _headers(scope: dict[str, Any]) -> dict[str, str]:
    return {
        key.decode("latin-1").lower(): value.decode("latin-1")
        for key, value in scope.get("headers", [])
    }


def is_local(scope: dict[str, Any]) -> bool:
    """Gõ thẳng trên máy chạy app (không qua Cloudflare, Host là 127.0.0.1/localhost)."""
    headers = _headers(scope)
    if "cf-connecting-ip" in headers or "cf-ray" in headers:
        return False
    host = headers.get("host", "").strip().lower()
    hostname = host.split("]")[0] + "]" if host.startswith("[") else host.rsplit(":", 1)[0]
    return hostname in LOCAL_HOSTS


def is_https(scope: dict[str, Any]) -> bool:
    forwarded = _headers(scope).get("x-forwarded-proto", "").lower()
    return forwarded == "https" or scope.get("scheme") in {"https", "wss"}


def client_ip(scope: dict[str, Any]) -> str:
    forwarded = _headers(scope).get("cf-connecting-ip")
    if forwarded:
        return forwarded.strip()
    client = scope.get("client")
    return str(client[0]) if client else "?"


def request_user(request: Any) -> str | None:
    """Tên đăng nhập của request (middleware đã kiểm cookie và ghi vào scope)."""
    scope = getattr(request, "scope", None) or {}
    return (scope.get("state") or {}).get(USER_STATE_KEY)


class SessionSigner:
    def __init__(self, secret: bytes) -> None:
        self._secret = secret

    def _mac(self, username: str, expires: int, password_hash: str) -> str:
        message = f"{username}|{expires}|{password_hash}".encode()
        return hmac.new(self._secret, message, hashlib.sha256).hexdigest()

    def issue(self, user: UserRecord, now: float) -> str:
        expires = int(now) + SESSION_SECONDS
        return f"{user.username}.{expires}.{self._mac(user.username, expires, user.password_hash)}"

    def verify(self, token: str | None, users: UserDirectory, now: float) -> UserRecord | None:
        parts = (token or "").rsplit(".", 2)
        if len(parts) != 3 or not parts[1].isdigit() or int(parts[1]) < now:
            return None
        username, expires, mac = parts[0], int(parts[1]), parts[2]
        user = users.get(username)
        if user is None:
            return None
        if not hmac.compare_digest(mac, self._mac(username, expires, user.password_hash)):
            return None
        return user


class LoginLimiter:
    def __init__(self, clock: Callable[[], float]) -> None:
        self._clock = clock
        self._failures: dict[str, list[float]] = {}
        self._locked_until: dict[str, float] = {}

    def locked_for(self, key: str) -> float:
        return max(0.0, self._locked_until.get(key, 0.0) - self._clock())

    def fail(self, key: str) -> None:
        now = self._clock()
        recent = [at for at in self._failures.get(key, []) if now - at < FAILURE_WINDOW_SECONDS]
        recent.append(now)
        self._failures[key] = recent
        if len(recent) >= MAX_FAILURES:
            self._locked_until[key] = now + LOCKOUT_SECONDS
            self._failures[key] = []

    def succeed(self, key: str) -> None:
        self._failures.pop(key, None)
        self._locked_until.pop(key, None)


def _cookie(scope: dict[str, Any]) -> str | None:
    raw = _headers(scope).get("cookie")
    if not raw:
        return None
    jar = SimpleCookie()
    try:
        jar.load(raw)
    except Exception:  # noqa: BLE001 - cookie hỏng coi như chưa đăng nhập
        return None
    morsel = jar.get(COOKIE_NAME)
    return morsel.value if morsel else None


def _safe_next(value: str | None) -> str:
    """Chỉ chuyển về đường dẫn trong app, không cho mượn trang login để nhảy sang site khác."""
    if not value or not value.startswith("/") or value.startswith("//") or "\\" in value:
        return "/"
    return value


PAGE = """<!doctype html>
<html lang="vi"><head><meta charset="utf-8">
<meta name="viewport" content="width=device-width, initial-scale=1">
<title>{title} · Muse AI</title>
<link rel="icon" type="image/svg+xml" href="data:image/svg+xml,{logo_uri}">
<style>
body {{ font-family: system-ui, sans-serif; margin: 0;
       background: radial-gradient(900px 500px at 15% 0%, #4c1d95 0%, transparent 60%),
                   radial-gradient(800px 500px at 90% 100%, #9d174d 0%, transparent 60%), #1d0b3b;
       display: flex; flex-direction: column; min-height: 100vh; align-items: center;
       justify-content: center; gap: 18px; }}
.brand {{ display: flex; align-items: center; gap: 10px; color: #fff; }}
.brand svg {{ width: 40px; height: 40px; }}
.brand b {{ font-size: 22px; letter-spacing: .2px; }}
.brand span {{ display: block; font-size: 12px; color: #d4bfff; }}
form, .box {{ background: #fff; padding: 28px; border-radius: 18px; width: min(360px, 90vw);
       box-sizing: border-box; box-shadow: 0 12px 40px rgba(29, 11, 59, .45); }}
h1 {{ font-size: 18px; margin: 0 0 4px; color: #1d0b3b; }}
.sub {{ font-size: 13px; color: #6b5b85; margin: 0 0 16px; }}
input {{ width: 100%; box-sizing: border-box; padding: 10px 12px; font-size: 15px;
        border: 1px solid #d4bfff; border-radius: 10px; margin-bottom: 12px; outline: none; }}
input:focus {{ border-color: #8152ec; box-shadow: 0 0 0 3px rgba(129, 82, 236, .2); }}
button {{ width: 100%; padding: 11px; font-size: 15px; font-weight: 600; border: 0;
         border-radius: 10px; color: #fff; cursor: pointer;
         background: linear-gradient(90deg, #8152ec 0%, #c026d3 100%); }}
button:hover {{ filter: brightness(1.08); }}
.error {{ font-size: 13px; color: #b91c1c; margin: 0 0 12px; }}
</style></head>
<body><div class="brand">{logo}<div><b>Muse AI</b><span>Media Generator</span></div></div>
{body}</body></html>"""

# Cùng hình với web/public/favicon.svg (trang đăng nhập chưa được tải file tĩnh của app).
LOGO_SVG = (
    '<svg xmlns="http://www.w3.org/2000/svg" viewBox="0 0 64 64"><defs>'
    '<linearGradient id="g" x1="0" y1="0" x2="1" y2="1"><stop offset="0" stop-color="#8b5cf6"/>'
    '<stop offset="1" stop-color="#ec4899"/></linearGradient></defs>'
    '<rect width="64" height="64" rx="16" fill="url(#g)"/>'
    '<path d="M16 47V25l16 14 16-14v22" fill="none" stroke="#fff" stroke-width="6" '
    'stroke-linecap="round" stroke-linejoin="round"/>'
    '<path d="M50 7l1.9 4.6L56.5 13.5l-4.6 1.9L50 20l-1.9-4.6-4.6-1.9 4.6-1.9z" fill="#fff"/></svg>'
)
LOGO_URI = quote(LOGO_SVG)


def _page(title: str, body: str, status: int = 200) -> HTMLResponse:
    response = HTMLResponse(
        PAGE.format(title=title, body=body, logo=LOGO_SVG, logo_uri=LOGO_URI), status_code=status
    )
    response.headers["Cache-Control"] = "no-store"
    return response


def _error(message: str) -> str:
    return f'<p class="error">{html.escape(message)}</p>' if message else ""


def login_page(
    message: str = "", next_path: str = "/", username: str = "", status: int = 200
) -> HTMLResponse:
    body = f"""<form method="post" action="/login">
<h1>Chào mừng trở lại</h1><p class="sub">Đăng nhập để tiếp tục</p>
{_error(message)}
<input type="hidden" name="next" value="{html.escape(next_path, quote=True)}">
<input name="username" placeholder="Tên đăng nhập" value="{html.escape(username, quote=True)}"
  autocomplete="username" autocapitalize="none" required {"" if username else "autofocus"}>
<input type="password" name="password" placeholder="Mật khẩu" autocomplete="current-password"
  required {"autofocus" if username else ""}>
<button type="submit">Đăng nhập</button>
</form>"""
    return _page("Đăng nhập", body, status)


def setup_page(message: str = "", username: str = "", status: int = 200) -> HTMLResponse:
    body = f"""<form method="post" action="/setup">
<h1>Tạo tài khoản quản trị</h1>
<p class="sub">Chưa có tài khoản nào. Tài khoản này dùng để đăng nhập giao diện, cả trên
máy này lẫn qua tên miền public; thêm người khác sau trong tab Cấu hình.</p>
{_error(message)}
<input name="username" placeholder="Tên đăng nhập" value="{html.escape(username, quote=True)}"
  autocomplete="username" autocapitalize="none" required autofocus>
<input type="password" name="password" placeholder="Mật khẩu (ít nhất {MIN_PASSWORD_LENGTH} ký tự)"
  autocomplete="new-password" required>
<input type="password" name="confirm" placeholder="Nhập lại mật khẩu" autocomplete="new-password"
  required>
<button type="submit">Tạo tài khoản</button>
</form>"""
    return _page("Thiết lập", body, status)


NO_USERS_BODY = """<div class="box"><h1>Chưa có tài khoản</h1>
<p class="sub">Mở http://127.0.0.1:8331 ngay trên máy chạy app để tạo tài khoản đầu tiên,
rồi quay lại đây đăng nhập.</p></div>"""


def _has_ui_header(scope: dict[str, Any]) -> bool:
    return any(
        name == UI_REQUEST_HEADER and value == b"1" for name, value in scope.get("headers", ())
    )


class AuthMiddleware:
    """ASGI middleware bọc cả app NiceGUI (gồm websocket /_nicegui_ws)."""

    def __init__(
        self,
        app: Any,
        *,
        users: UserDirectory,
        signer: SessionSigner,
        clock: Callable[[], float] = time.time,
    ) -> None:
        self.app = app
        self._users = users
        self._signer = signer
        self._clock = clock

    async def __call__(self, scope: dict[str, Any], receive: Any, send: Any) -> None:
        if scope["type"] not in {"http", "websocket"}:
            await self.app(scope, receive, send)
            return
        if scope["type"] == "http" and scope.get("path") in OPEN_PATHS:
            await self.app(scope, receive, send)
            return
        user = self._signer.verify(_cookie(scope), self._users, self._clock())
        ui_api = scope["type"] == "http" and str(scope.get("path", "")).startswith(UI_API_PREFIX)
        if user is not None:
            if ui_api and scope.get("method") not in SAFE_METHODS and not _has_ui_header(scope):
                await JSONResponse({"detail": "Thiếu header của giao diện"}, status_code=403)(
                    scope, receive, send
                )
                return
            scope.setdefault("state", {})[USER_STATE_KEY] = user.username
            await self.app(scope, receive, send)
            return
        if scope["type"] == "websocket":
            await send({"type": "websocket.close", "code": 1008})
            return
        if ui_api:
            await JSONResponse({"detail": "Chưa đăng nhập"}, status_code=401)(scope, receive, send)
            return
        if not self._users.has_users():
            response: Response = RedirectResponse("/setup", status_code=303)
        else:
            target = scope.get("path", "/")
            query = scope.get("query_string", b"").decode("latin-1")
            if query:
                target = f"{target}?{query}"
            response = RedirectResponse(f"/login?next={quote(target, safe='')}", status_code=303)
        await response(scope, receive, send)


def install_auth(
    app: FastAPI,
    users: UserDirectory,
    *,
    clock: Callable[[], float] = time.time,
) -> None:
    """Gắn middleware và các trang /login, /logout, /setup vào app (gọi trước ui.run)."""
    signer = SessionSigner(users.secret)
    limiter = LoginLimiter(clock)
    app.add_middleware(AuthMiddleware, users=users, signer=signer, clock=clock)

    async def read_form(request: Request) -> dict[str, str]:
        body = await request.body()
        fields = parse_qs(body[:MAX_FORM_BYTES].decode("utf-8", "replace"))
        return {key: values[0] for key, values in fields.items() if values}

    def signed_in(request: Request, user: UserRecord, target: str) -> Response:
        response = RedirectResponse(target, status_code=303)
        response.set_cookie(
            COOKIE_NAME,
            signer.issue(user, clock()),
            max_age=SESSION_SECONDS,
            httponly=True,
            secure=is_https(request.scope),
            samesite="lax",
        )
        return response

    async def login_form(request: Request) -> Response:
        if not users.has_users():
            return RedirectResponse("/setup", status_code=303)
        next_path = _safe_next(request.query_params.get("next"))
        if signer.verify(_cookie(request.scope), users, clock()) is not None:
            return RedirectResponse(next_path, status_code=303)
        return login_page(next_path=next_path)

    async def login_submit(request: Request) -> Response:
        if not users.has_users():
            return RedirectResponse("/setup", status_code=303)
        fields = await read_form(request)
        next_path = _safe_next(fields.get("next"))
        username = fields.get("username", "").strip().lower()
        key = client_ip(request.scope)
        locked = limiter.locked_for(key)
        if locked > 0:
            minutes = max(1, round(locked / 60))
            return login_page(
                f"Nhập sai quá nhiều lần, thử lại sau {minutes} phút", next_path, username, 429
            )
        user = users.get(username)
        encoded = user.password_hash if user is not None else None
        # PBKDF2 ~0,3 giây: chạy ngoài event loop để giao diện không khựng.
        matched = await asyncio.to_thread(_check_login, fields.get("password", ""), encoded)
        if user is None or not matched:
            limiter.fail(key)
            return login_page("Sai tên đăng nhập hoặc mật khẩu", next_path, username, 401)
        limiter.succeed(key)
        return signed_in(request, user, next_path)

    async def setup_form(request: Request) -> Response:
        if users.has_users():
            return RedirectResponse("/login", status_code=303)
        if not is_local(request.scope):
            return _page("Chưa có tài khoản", NO_USERS_BODY, 403)
        return setup_page()

    async def setup_submit(request: Request) -> Response:
        if users.has_users():
            return RedirectResponse("/login", status_code=303)
        if not is_local(request.scope):
            return _page("Chưa có tài khoản", NO_USERS_BODY, 403)
        fields = await read_form(request)
        username = fields.get("username", "")
        password = fields.get("password", "")
        try:
            normalize_username(username)
            check_password(password)
            if password != fields.get("confirm", ""):
                raise UserError("Hai lần nhập mật khẩu không khớp")
            hashed = await asyncio.to_thread(hash_password, password)
            user = await asyncio.to_thread(users.create, username, hashed, first=True)
        except UserError as exc:
            return setup_page(str(exc), username, 400)
        except Exception as exc:  # noqa: BLE001 - lỗi database hiện ra trang, không sập
            return setup_page(f"Không lưu được tài khoản ({type(exc).__name__})", username, 500)
        return signed_in(request, user, "/")

    async def logout(request: Request) -> Response:
        response = RedirectResponse("/login", status_code=303)
        response.delete_cookie(COOKIE_NAME)
        return response

    app.add_api_route("/login", login_form, methods=["GET"], include_in_schema=False)
    app.add_api_route("/login", login_submit, methods=["POST"], include_in_schema=False)
    app.add_api_route("/setup", setup_form, methods=["GET"], include_in_schema=False)
    app.add_api_route("/setup", setup_submit, methods=["POST"], include_in_schema=False)
    app.add_api_route("/logout", logout, methods=["GET"], include_in_schema=False)
