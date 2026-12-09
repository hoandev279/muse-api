"""Đọc session đã export thành đối tượng dùng được, từ nhiều định dạng khác nhau.

Hỗ trợ 4 định dạng vì mỗi công cụ export một kiểu:
  1. JSON của extension trong repo này
  2. storage_state của Playwright  (cookies + origins[].localStorage)
  3. Mảng cookie thuần (Cookie Editor / EditThisCookie)
  4. ZIP profile chứa một trong ba dạng trên
"""

from __future__ import annotations

import hashlib
import ipaddress
import json
import re
import zipfile
from dataclasses import dataclass, field
from datetime import UTC, datetime
from pathlib import Path
from typing import Any
from urllib.parse import quote, unquote, urlsplit

# Chặn zip bomb: từ chối member giải nén ra quá lớn.
MAX_MEMBER_BYTES = 16 * 1024 * 1024
MAX_MEMBERS_SCANNED = 200
MAX_TOTAL_JSON_BYTES = 32 * 1024 * 1024

# Tên file gợi ý chứa cookie, xếp trước khi dò.
COOKIE_FILE_HINTS = ("storage_state", "cookie", "session", "profile", "state", "auth")

EMAIL_RE = re.compile(r"[a-zA-Z0-9._%+-]+@[a-zA-Z0-9.-]+\.[a-zA-Z]{2,}")
# Số điện thoại đăng nhập (Meta), thường bị che một phần: "+84******89".
PHONE_RE = re.compile(r"\+?[0-9*][0-9* -]{5,24}")

IGNORED_EMAIL_DOMAINS = frozenset(
    {
        "example.com",
        "sentry.io",
        "w3.org",
        "schema.org",
        "googleapis.com",
        "gstatic.com",
        "muse.ai",
        "meta.com",
        "facebook.com",
    }
)

UNRELIABLE_ACCOUNT_VALUES = frozenset({"muse.ai", "www.muse.ai"})
# Cookie Muse đã thấy (2026-10-19): hatch_sess = phiên đăng nhập (~30 ngày);
# hatch_native_auth_device + datr gắn với TRÌNH DUYỆT đã đăng nhập, không đổi khi phiên
# được gia hạn — dùng làm khoá account để export lại không nhân bản account.
ACCOUNT_ID_COOKIE_NAMES = (
    "hatch_native_auth_device",
    "datr",
    "hatch_sess",
)
AUTH_EXPIRY_COOKIE_NAMES = (
    "hatch_sess",
    "hatch_native_auth_device",
)

# Khớp tên kiểu "MuseProfile-<account>-20260829-080142-941"
PROFILE_NAME_RE = re.compile(
    r"^[A-Za-z]+[-_](?P<account>.+?)[-_]\d{8}[-_]\d{6}(?:[-_]\d+)?$"
)

# Cookie phiên (không có hạn) được Playwright ghi là -1.
SESSION_COOKIE_EXPIRY = -1
SESSION_FILE_SUFFIXES = frozenset({".json", ".txt", ".zip"})
MUSE_COOKIE_DOMAIN = "muse.ai"
NETSCAPE_HTTPONLY_PREFIX = "#HttpOnly_"
COOKIE_HEADER_PREFIX_RE = re.compile(r"^\s*cookie\s*:\s*", re.IGNORECASE)

PROXY_SCHEMES = frozenset({"http", "https", "socks4", "socks5"})
PROXY_HOST_RE = re.compile(r"[A-Za-z0-9._-]+")


class SessionLoadError(ValueError):
    """Không đọc được file session."""


class ProxyLoadError(SessionLoadError):
    """Proxy của session sai; không được lặng lẽ bỏ qua rồi chạy bằng IP thật."""


@dataclass(frozen=True)
class Session:
    account: str
    cookies: dict[str, str]
    local_storage: dict[str, str]
    source: Path
    session_storage: dict[str, str] = field(default_factory=dict)
    origin: str | None = None
    expires_at: datetime | None = None
    cookie_records: tuple[dict[str, object], ...] = ()
    login_identity: str | None = None
    # Proxy mà cookie được tạo ra qua đó. Mở bằng IP khác là dấu hiệu lạ với
    # Meta/Muse, nên tài khoản phải đi đúng proxy này.
    proxy: str | None = None
    # User-Agent của trình duyệt đã tạo cookie.
    user_agent: str | None = None
    # Lúc cookie đăng nhập hoặc proxy đổi lần cuối, khi session nằm trong SQL
    # Server. None = session là file; khi đó dùng thời gian sửa file.
    changed_at: datetime | None = None
    # Lúc cookie của tài khoản vào hệ thống lần đầu (SQL Server created_at).
    added_at: datetime | None = None

    @property
    def cookie_header(self) -> str:
        return "; ".join(f"{name}={value}" for name, value in self.cookies.items())

    def is_expired(self, now: datetime) -> bool:
        """Chỉ là gợi ý — nguồn sự thật vẫn là response 401 từ API."""
        return self.expires_at is not None and self.expires_at <= now

    def last_changed(self) -> datetime | None:
        """Lúc đăng nhập/proxy đổi lần cuối: account BLOCKED/EXPIRED cũ hơn thì được mở lại."""
        if self.changed_at is not None:
            return self.changed_at
        try:
            return datetime.fromtimestamp(self.source.stat().st_mtime, tz=UTC)
        except OSError:
            return None

    def first_added(self) -> datetime | None:
        """Lúc tài khoản được thêm vào hệ thống; session là file thì lấy lúc tạo file."""
        if self.added_at is not None:
            return self.added_at
        try:
            stat = self.source.stat()
        except OSError:
            return None
        return datetime.fromtimestamp(getattr(stat, "st_birthtime", stat.st_ctime), tz=UTC)

    def to_payload(self) -> dict[str, object]:
        """Dạng JSON mà parse_payload đọc lại ra đúng session này (cất vào database)."""
        cookies = list(self.cookie_records) or [
            {"name": name, "value": value} for name, value in self.cookies.items()
        ]
        payload: dict[str, object] = {
            "account": self.account,
            "cookies": cookies,
            "localStorage": dict(self.local_storage),
            "sessionStorage": dict(self.session_storage),
        }
        for key, value in (
            ("origin", self.origin),
            ("login_identity", self.login_identity),
            ("proxy", self.proxy),
            ("user_agent", self.user_agent),
        ):
            if value:
                payload[key] = value
        return payload


def _is_port(value: str) -> bool:
    return value.isascii() and value.isdigit() and len(value) <= 5 and 0 < int(value) < 65536


def _proxy_url(
    scheme: str, host: str, port: str, username: str = "", password: str = ""
) -> str:
    scheme = (scheme or "http").strip().lower()
    host = host.strip()
    port = str(port).strip()
    if scheme not in PROXY_SCHEMES:
        raise ProxyLoadError(f"proxy: scheme {scheme!r} không hỗ trợ")
    if not host or not _is_port(port):
        raise ProxyLoadError("proxy: thiếu host hoặc port không hợp lệ")
    if ":" in host or "[" in host or "]" in host:
        try:
            host = f"[{ipaddress.IPv6Address(host.strip('[]'))}]"
        except ValueError as exc:
            raise ProxyLoadError("proxy: host không hợp lệ") from exc
    elif not PROXY_HOST_RE.fullmatch(host):
        raise ProxyLoadError("proxy: host không hợp lệ")
    # Canonical form: the URL keys one browser per proxy, so "Gate.EXAMPLE:08080"
    # and "gate.example:8080" must not launch two.
    host = host.lower()
    port = str(int(port))
    if scheme == "socks4" and (username or password):
        raise ProxyLoadError("proxy: SOCKS4 không hỗ trợ user/pass")
    auth = ""
    if username:
        auth = quote(username, safe="")
        if password:
            auth += ":" + quote(password, safe="")
        auth += "@"
    return f"{scheme}://{auth}{host}:{port}"


def _split_proxy_url(text: str) -> tuple[str, str, str, str, str]:
    """(scheme, host, port, user, pass) of a URL; ValueError becomes ProxyLoadError."""
    try:
        parts = urlsplit(text)
        port = str(parts.port or "")
        host = parts.hostname or ""
    except ValueError as exc:
        raise ProxyLoadError("proxy: URL không hợp lệ") from exc
    # urlsplit keeps credentials percent-encoded; decode so _proxy_url's
    # quoting doesn't double-encode an already normalized URL.
    return (
        parts.scheme,
        host,
        port,
        unquote(parts.username or ""),
        unquote(parts.password or ""),
    )


def _normalize_proxy_dict(raw: dict[Any, Any]) -> str | None:
    if not any(raw.values()):
        return None
    scheme = str(raw.get("type") or raw.get("scheme") or raw.get("protocol") or "").strip()
    username = str(raw.get("username") or raw.get("user") or "")
    password = str(raw.get("password") or raw.get("pass") or "")
    port = str(raw.get("port") or "")
    server = str(raw.get("url") or raw.get("server") or raw.get("proxy_url") or "").strip()
    if server:
        if "://" not in server:
            server = f"{scheme or 'http'}://{server}"
        url_scheme, host, url_port, url_user, url_pass = _split_proxy_url(server)
        return _proxy_url(
            url_scheme,
            host,
            url_port or port,
            username or url_user,
            password or url_pass,
        )
    host = str(
        raw.get("host") or raw.get("hostname") or raw.get("ip") or raw.get("address") or ""
    )
    if not host:
        raise ProxyLoadError("proxy: object thiếu server/host/ip/url")
    return _proxy_url(scheme or "http", host, port, username, password)


def normalize_proxy(raw: Any) -> str | None:
    """Quy mọi kiểu proxy hay gặp về một URL `scheme://user:pass@host:port`.

    Nhận: URL đầy đủ, "host:port", "host:port:user:pass", "user:pass@host:port",
    hoặc object {host|server|ip, port, username|user, password|pass, type|scheme}.
    Rỗng/None trả None; có giá trị mà không hiểu được thì ném ProxyLoadError để
    không lặng lẽ chạy bằng IP thật.
    """
    if raw is None:
        return None
    if isinstance(raw, dict):
        return _normalize_proxy_dict(raw)
    if not isinstance(raw, str):
        raise ProxyLoadError("proxy phải là chuỗi hoặc object")
    text = raw.strip()
    if not text:
        return None
    if "://" in text:
        return _proxy_url(*_split_proxy_url(text))
    # "user:pass@host:port" and "host:port:user:pass" overlap when the
    # credentials contain '@' or ':'; never guess between two valid readings.
    readings: list[tuple[str, str, str, str]] = []
    credentials, at, endpoint = text.rpartition("@")
    endpoint_parts = endpoint.split(":")
    if at and len(endpoint_parts) == 2:
        username, _, password = credentials.partition(":")
        readings.append((endpoint_parts[0], endpoint_parts[1], username, password))
    # Mật khẩu có thể chứa ':' nên chỉ tách 3 lần.
    pieces = text.split(":", 3)
    if len(pieces) == 2 and not at:
        readings.append((pieces[0], pieces[1], "", ""))
    elif len(pieces) == 4:
        readings.append((pieces[0], pieces[1], pieces[2], pieces[3]))
    valid: list[str] = []
    for host, port, username, password in readings:
        try:
            url = _proxy_url("http", host, port, username, password)
        except ProxyLoadError:
            continue
        if url not in valid:
            valid.append(url)
    if len(valid) > 1:
        raise ProxyLoadError(
            "proxy: định dạng mơ hồ, hãy ghi dạng http://user:pass@host:port"
        )
    if valid:
        return valid[0]
    raise ProxyLoadError("proxy: không nhận ra định dạng")


def _clean_user_agent(value: object) -> str | None:
    if not isinstance(value, str):
        return None
    cleaned = " ".join(value.split())
    # Header không được chứa ký tự điều khiển; UA thật hiếm khi quá 512 ký tự.
    if not cleaned or len(cleaned) > 512 or not cleaned.isprintable():
        return None
    return cleaned


def proxy_label(proxy: str | None) -> str:
    """host:port để ghi log — không bao giờ lộ user/pass của proxy."""
    if not proxy:
        return "không"
    try:
        parts = urlsplit(proxy)
        host, port = parts.hostname or "", parts.port
    except ValueError:
        return "<proxy không hợp lệ>"
    if ":" in host:
        host = f"[{host}]"
    return f"{parts.scheme}://{host}:{port}"


def _coerce_expiry(raw: Any) -> datetime | None:
    if raw is None or raw == SESSION_COOKIE_EXPIRY:
        return None
    try:
        seconds = float(raw)
    except (TypeError, ValueError):
        return None
    if seconds <= 0:
        return None
    try:
        return datetime.fromtimestamp(seconds, tz=UTC)
    except (OverflowError, OSError, ValueError):
        return None


def _parse_cookie_list(
    raw: Any,
) -> tuple[dict[str, str], datetime | None, tuple[dict[str, object], ...]]:
    if not isinstance(raw, list):
        return {}, None, ()

    cookies: dict[str, str] = {}
    records: list[dict[str, object]] = []
    earliest: datetime | None = None
    expiry_by_name: dict[str, datetime | None] = {}
    for item in raw:
        if not isinstance(item, dict):
            continue
        name = item.get("name")
        value = item.get("value")
        if not isinstance(name, str) or not isinstance(value, str):
            continue
        cookies[name] = value
        records.append(dict(item))

        expiry = _coerce_expiry(item.get("expirationDate", item.get("expires")))
        expiry_by_name[name] = expiry
        if expiry is not None and (earliest is None or expiry < earliest):
            earliest = expiry

    # Cookie CSRF/telemetry có thể hết hạn sau vài phút trong khi sessionid vẫn
    # còn tốt. Chỉ dùng hạn của cookie auth ưu tiên; nếu định dạng lạ không có
    # cookie auth quen thuộc thì giữ hành vi an toàn cũ (hạn sớm nhất).
    auth_expiry = next(
        (
            expiry_by_name[name]
            for name in AUTH_EXPIRY_COOKIE_NAMES
            if name in expiry_by_name
        ),
        earliest,
    )
    return cookies, auth_expiry, tuple(records)


def _parse_playwright_origins(raw: Any) -> dict[str, str]:
    storage: dict[str, str] = {}
    if not isinstance(raw, list):
        return storage
    for origin in raw:
        if not isinstance(origin, dict):
            continue
        for item in origin.get("localStorage", []) or []:
            if not isinstance(item, dict):
                continue
            name, value = item.get("name"), item.get("value")
            if isinstance(name, str) and isinstance(value, str):
                storage[name] = value
    return storage


def _parse_local_storage(raw: Any) -> dict[str, str]:
    if not isinstance(raw, dict):
        return {}
    return {k: v for k, v in raw.items() if isinstance(k, str) and isinstance(v, str)}


def _ignored_email_domain(domain: str) -> bool:
    """Email hỗ trợ/hệ thống (privacy@mail.muse.ai…): tính cả tên miền con."""
    domain = domain.lower()
    return any(domain == item or domain.endswith(f".{item}") for item in IGNORED_EMAIL_DOMAINS)


def _is_reliable_account(value: str | None) -> bool:
    if not value or value.strip().lower() in UNRELIABLE_ACCOUNT_VALUES:
        return False
    match = EMAIL_RE.fullmatch(value.strip())
    if match is None:
        return True
    return not _ignored_email_domain(match.group(0).partition("@")[2])


def _clean_login_identity(value: object) -> str | None:
    """Normalize optional, untrusted identity metadata from an exported session."""
    if not isinstance(value, str):
        return None
    cleaned = " ".join(value.split()).strip().lower()
    if not cleaned or len(cleaned) > 254:
        return None
    if PHONE_RE.fullmatch(cleaned) and sum(ch.isdigit() for ch in cleaned) >= 2:
        return cleaned
    match = EMAIL_RE.fullmatch(cleaned)
    if match is None or _ignored_email_domain(match.group(0).partition("@")[2]):
        return None
    return cleaned


def _session_fingerprint(cookies: dict[str, str]) -> str:
    """Tạo nhãn ổn định, không lộ cookie, khi Muse không cung cấp email/user name."""
    digest = hashlib.sha256()
    selected = next(
        ((name, cookies[name]) for name in ACCOUNT_ID_COOKIE_NAMES if cookies.get(name)),
        None,
    )
    cookie_items = [selected] if selected is not None else sorted(cookies.items())
    for name, value in cookie_items:
        digest.update(name.encode("utf-8"))
        digest.update(b"\0")
        digest.update(value.encode("utf-8"))
        digest.update(b"\0")
    prefix = "muse-account" if selected is not None else "muse-session"
    return f"{prefix}-{digest.hexdigest()[:12]}"


def detect_account(local_storage: dict[str, str], fallback: str) -> str:
    """Dò email trong localStorage; không thấy thì dùng tên file."""
    haystack = json.dumps(local_storage, ensure_ascii=False)
    counts: dict[str, int] = {}
    for match in EMAIL_RE.finditer(haystack):
        email = match.group(0).lower()
        domain = email.partition("@")[2]
        if _ignored_email_domain(domain):
            continue
        counts[email] = counts.get(email, 0) + 1

    if counts:
        return max(counts.items(), key=lambda pair: pair[1])[0]
    return fallback if _is_reliable_account(fallback) else ""


def _resolve_account(
    declared_account: str | None,
    local_storage: dict[str, str],
    fallback: str,
    cookies: dict[str, str],
) -> str:
    if _is_reliable_account(declared_account):
        return declared_account.strip()  # type: ignore[union-attr]
    detected = detect_account(local_storage, "")
    if detected:
        return detected
    # Nếu exporter đã khai báo một định danh nhưng đó lại là email hỗ trợ/domain
    # của Muse/Meta, tên file cũng được tạo từ chính giá trị sai đó. Không dùng fallback
    # có timestamp vì mỗi lần export sẽ bị hiểu nhầm thành một account mới.
    if declared_account is not None:
        return _session_fingerprint(cookies)
    if _is_reliable_account(fallback):
        return fallback
    return _session_fingerprint(cookies)


def account_from_filename(stem: str) -> str:
    """Tách account khỏi tên kiểu 'MuseProfile-<account>-<date>-<time>-<ms>'."""
    match = PROFILE_NAME_RE.match(stem)
    return match.group("account") if match else stem


def parse_payload(data: Any, source: Path) -> Session:
    """Nhận diện định dạng rồi dựng Session. Ném SessionLoadError nếu không có cookie."""
    if isinstance(data, list):
        cookies, expiry, cookie_records = _parse_cookie_list(data)
        local_storage: dict[str, str] = {}
        session_storage: dict[str, str] = {}
        origin = None
        declared_account = None
        login_identity = None
        proxy = None
        user_agent = None
    elif isinstance(data, dict):
        cookies, expiry, cookie_records = _parse_cookie_list(data.get("cookies"))
        local_storage = _parse_local_storage(data.get("localStorage"))
        session_storage = _parse_local_storage(data.get("sessionStorage"))
        if not local_storage:
            local_storage = _parse_playwright_origins(data.get("origins"))
        origin = data.get("origin") if isinstance(data.get("origin"), str) else None
        declared_account = data.get("account") if isinstance(data.get("account"), str) else None
        login_identity = _clean_login_identity(data.get("login_identity"))
        try:
            proxy = normalize_proxy(data.get("proxy"))
        except SessionLoadError as exc:
            raise ProxyLoadError(f"{source.name}: {exc}") from exc
        user_agent = _clean_user_agent(data.get("user_agent"))
    else:
        raise SessionLoadError(f"{source.name}: JSON không phải object hay array")

    if not cookies:
        raise SessionLoadError(f"{source.name}: không tìm thấy cookie nào")

    fallback = account_from_filename(source.stem)
    account = _resolve_account(declared_account, local_storage, fallback, cookies)
    auth_fingerprint = _session_fingerprint(cookies)
    if auth_fingerprint.startswith("muse-account-"):
        # Các bản export cũ dùng email làm khóa account, bản mới dùng fingerprint.
        # Quy về cùng fingerprint auth để không nhân đôi quota của một đăng nhập.
        login_identity = login_identity or _clean_login_identity(declared_account)
        account = auth_fingerprint

    return Session(
        account=account,
        cookies=cookies,
        local_storage=local_storage,
        source=source,
        session_storage=session_storage,
        origin=origin,
        expires_at=expiry,
        cookie_records=cookie_records,
        login_identity=login_identity,
        proxy=proxy,
        user_agent=user_agent,
    )


def load_json_file(path: Path) -> Session:
    try:
        text = path.read_text(encoding="utf-8-sig")
    except (OSError, UnicodeDecodeError) as exc:
        raise SessionLoadError(f"{path.name}: {exc}") from exc
    if not text.lstrip().startswith(("{", "[")):
        # Vài công cụ (vd. "3-in-1 Tool") lưu cookies.txt kiểu Netscape với đuôi .json.
        return load_text_file(path)
    try:
        data = json.loads(text)
    except json.JSONDecodeError as exc:
        raise SessionLoadError(f"{path.name}: {exc}") from exc
    return parse_payload(data, path)


def _is_netscape_line(fields: list[str]) -> bool:
    return (
        len(fields) in (6, 7)
        and fields[1].upper() in {"TRUE", "FALSE"}
        and fields[3].upper() in {"TRUE", "FALSE"}
    )


def _netscape_cookie_records(text: str) -> list[dict[str, object]]:
    """cookies.txt kiểu Netscape: domain, subdomain, path, secure, expiry, name, value (tab)."""
    records: list[dict[str, object]] = []
    for raw_line in text.splitlines():
        line = raw_line.strip("\r\n")
        http_only = line.startswith(NETSCAPE_HTTPONLY_PREFIX)
        if http_only:
            line = line[len(NETSCAPE_HTTPONLY_PREFIX):]
        elif not line.strip() or line.startswith("#"):
            continue
        fields = line.split("\t")
        if not _is_netscape_line(fields):
            continue
        domain, _subdomains, path, secure, expiry, name = fields[:6]
        if not name:
            continue
        try:
            expires = float(expiry)
        except ValueError:
            expires = 0
        records.append(
            {
                "name": name,
                "value": fields[6] if len(fields) == 7 else "",
                "domain": domain,
                "path": path or "/",
                "secure": secure.upper() == "TRUE",
                "httpOnly": http_only,
                "expires": expires if expires > 0 else SESSION_COOKIE_EXPIRY,
            }
        )
    return records


def _only_muse_cookies(records: list[dict[str, object]]) -> list[dict[str, object]]:
    """File export cả trình duyệt có cookie của mọi trang; trùng tên (datr…) sẽ đè cookie Muse."""
    muse = [
        record
        for record in records
        if (bare := str(record.get("domain") or "").lstrip(".").lower()) == MUSE_COOKIE_DOMAIN
        or bare.endswith(f".{MUSE_COOKIE_DOMAIN}")
    ]
    return muse or records


def load_text_file(path: Path) -> Session:
    """Cookie dạng .txt: cookies.txt (Netscape), chuỗi header "a=1; b=2", hoặc JSON lưu đuôi .txt."""
    try:
        text = path.read_bytes().decode("utf-8-sig")
    except OSError as exc:
        raise SessionLoadError(f"{path.name}: {exc}") from exc
    except UnicodeDecodeError as exc:
        raise SessionLoadError(f"{path.name}: file .txt không phải UTF-8") from exc

    stripped = text.strip()
    if stripped.startswith(("{", "[")):
        try:
            return parse_payload(json.loads(stripped), path)
        except json.JSONDecodeError as exc:
            raise SessionLoadError(f"{path.name}: JSON hỏng — {exc}") from exc

    records = _netscape_cookie_records(text)
    if not records:
        # Lazy: cookie_header_session nhập session_store ở cấp module.
        from muse.cookie_header_session import cookies_from_header

        header = COOKIE_HEADER_PREFIX_RE.sub("", stripped)
        records = cookies_from_header(";".join(header.splitlines()))
    records = _only_muse_cookies(records)
    if not any(record["name"] in AUTH_EXPIRY_COOKIE_NAMES for record in records):
        raise SessionLoadError(
            f"{path.name}: không thấy cookie đăng nhập Muse (hatch_sess…) — "
            "cần cookies.txt kiểu Netscape hoặc chuỗi cookie 'name=value; ...'"
        )
    return parse_payload({"cookies": records}, path)


def _rank_member(name: str) -> int:
    lowered = name.lower()
    for rank, hint in enumerate(COOKIE_FILE_HINTS):
        if hint in lowered:
            return rank
    return len(COOKIE_FILE_HINTS)


def _safe_json_members(archive: zipfile.ZipFile) -> list[zipfile.ZipInfo]:
    candidates = [
        member
        for member in archive.infolist()[:MAX_MEMBERS_SCANNED]
        if not member.is_dir()
        and member.filename.lower().endswith(".json")
        and member.file_size <= MAX_MEMBER_BYTES
        and not Path(member.filename).is_absolute()
        and ".." not in Path(member.filename).parts
    ]
    members: list[zipfile.ZipInfo] = []
    total_size = 0
    for member in sorted(candidates, key=lambda item: _rank_member(item.filename)):
        if total_size + member.file_size > MAX_TOTAL_JSON_BYTES:
            continue
        members.append(member)
        total_size += member.file_size
    return members


def load_zip_profile(path: Path) -> Session:
    """Quét các file JSON trong ZIP, gộp cookie và localStorage tìm được."""
    try:
        with zipfile.ZipFile(path) as archive:
            members = _safe_json_members(archive)
            if not members:
                raise SessionLoadError(f"{path.name}: ZIP không có file JSON hợp lệ")

            session: Session | None = None
            extra_storage: dict[str, str] = {}
            extra_session_storage: dict[str, str] = {}
            extra_login_identity: str | None = None

            for member in members:
                try:
                    data = json.loads(archive.read(member).decode("utf-8"))
                except (json.JSONDecodeError, UnicodeDecodeError, zipfile.BadZipFile):
                    continue

                if isinstance(data, dict):
                    candidate = _clean_login_identity(data.get("login_identity"))
                    if candidate is not None:
                        extra_login_identity = candidate

                if session is None:
                    try:
                        session = parse_payload(data, path)
                        continue
                    except ProxyLoadError:
                        # Falling back to a member without the proxy would
                        # silently run this account on the machine's own IP.
                        raise
                    except SessionLoadError:
                        pass

                if isinstance(data, dict):
                    extra_storage.update(_parse_local_storage(data.get("localStorage")))
                    extra_storage.update(_parse_playwright_origins(data.get("origins")))
                    extra_session_storage.update(
                        _parse_local_storage(data.get("sessionStorage"))
                    )
    except (OSError, zipfile.BadZipFile) as exc:
        raise SessionLoadError(f"{path.name}: {exc}") from exc

    if session is None:
        raise SessionLoadError(f"{path.name}: không tìm thấy cookie trong ZIP")

    if (
        not extra_storage
        and not extra_session_storage
        and extra_login_identity is None
    ):
        return session

    merged = {**extra_storage, **session.local_storage}
    merged_session = {**extra_session_storage, **session.session_storage}
    fallback = account_from_filename(path.stem)
    return Session(
        account=session.account if session.account != fallback else detect_account(merged, fallback),
        cookies=session.cookies,
        local_storage=merged,
        source=path,
        session_storage=merged_session,
        origin=session.origin,
        expires_at=session.expires_at,
        cookie_records=session.cookie_records,
        login_identity=session.login_identity or extra_login_identity,
        proxy=session.proxy,
        user_agent=session.user_agent,
    )


def load_session(path: Path) -> Session:
    if path.suffix.lower() == ".zip":
        return load_zip_profile(path)
    if path.suffix.lower() == ".txt":
        return load_text_file(path)
    return load_json_file(path)


def load_directory(directory: Path) -> tuple[tuple[Session, ...], tuple[str, ...]]:
    """Nạp mọi session trong thư mục. Trả về (sessions, lỗi) — một file hỏng không chặn phần còn lại."""
    if not directory.is_dir():
        raise SessionLoadError(f"{directory} không phải thư mục")

    sessions: dict[str, Session] = {}
    failures: list[str] = []

    for path in sorted(directory.iterdir()):
        if path.suffix.lower() not in {".json", ".zip"} or not path.is_file():
            continue
        try:
            session = load_session(path)
        except ValueError as exc:  # SessionLoadError, or any stray parse error
            failures.append(str(exc) if isinstance(exc, SessionLoadError) else f"{path.name}: {exc}")
            continue

        previous = sessions.get(session.account)
        if previous is not None:
            try:
                previous_mtime = previous.source.stat().st_mtime
            except OSError:
                previous_mtime = 0.0
            try:
                current_mtime = session.source.stat().st_mtime
            except OSError:
                current_mtime = 0.0
            if current_mtime > previous_mtime:
                sessions[session.account] = session
                failures.append(
                    f"{previous.source.name}: trùng account {session.account}, "
                    f"dùng bản mới hơn {path.name}"
                )
            else:
                failures.append(f"{path.name}: trùng account {session.account}, bỏ qua")
            continue
        sessions[session.account] = session

    return tuple(sessions.values()), tuple(failures)


def delete_from_directory(directory: Path, accounts: set[str]) -> tuple[Path, ...]:
    """Xoá mọi file session của các account này, kể cả bản trùng (không thì lần nạp sau
    bản trùng lại đưa account trở về). Trả về các file đã xoá."""
    if not accounts or not directory.is_dir():
        return ()
    removed: list[Path] = []
    for path in sorted(directory.iterdir()):
        if path.suffix.lower() not in {".json", ".zip"} or not path.is_file():
            continue
        try:
            account = load_session(path).account
        except ValueError:
            continue
        if account in accounts:
            path.unlink(missing_ok=True)
            removed.append(path)
    return tuple(removed)
