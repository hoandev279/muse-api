"""Cấu hình đọc từ TOML, kiểm tra ngay lúc nạp để lỗi hiện sớm."""

from __future__ import annotations

import os
import re
import tomllib
from collections.abc import Callable
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, TypeVar
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

import httpx

from muse.accounts import QuotaPolicy
from muse.muse_client import (
    DEFAULT_IMAGE_TEMPLATE,
    DEFAULT_MAX_NUDGES,
    DEFAULT_REFERENCE_HINT,
    DEFAULT_TRANSPORT,
    DEFAULT_VIDEO_TEMPLATE,
    TRANSPORTS,
    validate_reference_hint,
    validate_template,
)
from muse.session_store import normalize_proxy


# Đã thử thật 2 job song song trên một account; để rộng tay nhưng không vô hạn.
MAX_JOBS_PER_ACCOUNT = 10


class ConfigError(ValueError):
    """Cấu hình không hợp lệ."""


@dataclass(frozen=True)
class NetworkConfig:
    # Proxy dùng chung cho mọi request (proxy công ty, egress cố định, hoặc mitmproxy khi debug).
    proxy: str | None = None
    timeout: float = 30.0
    verify_tls: bool = True
    user_agent: str | None = None

    def __post_init__(self) -> None:
        if self.timeout <= 0:
            raise ConfigError("network.timeout phải > 0")
        if self.proxy is not None and "://" not in self.proxy:
            raise ConfigError("network.proxy phải có scheme, ví dụ http://host:port")
        if self.proxy is not None:
            # Same canonical form as session proxies, so one proxy maps to one
            # browser and a malformed value never reaches Chrome's command line.
            try:
                proxy = normalize_proxy(self.proxy)
            except ValueError as exc:
                # Never echo the value: it usually carries a password.
                raise ConfigError(f"network.proxy không hợp lệ ({exc})") from exc
            object.__setattr__(self, "proxy", proxy)


@dataclass(frozen=True)
class RunnerConfig:
    concurrency: int = 4
    poll_interval: float = 5.0
    poll_timeout: float = 900.0
    max_retries: int = 2
    # Số job chạy cùng lúc trên MỘT account (mỗi job một tab, máy ảo Muse làm song song).
    per_account: int = 1

    def __post_init__(self) -> None:
        if self.concurrency < 1:
            raise ConfigError("runner.concurrency phải >= 1")
        if not 1 <= self.per_account <= MAX_JOBS_PER_ACCOUNT:
            raise ConfigError(f"runner.per_account phải trong khoảng 1-{MAX_JOBS_PER_ACCOUNT}")
        if self.poll_interval <= 0:
            raise ConfigError("runner.poll_interval phải > 0")
        if self.poll_timeout <= self.poll_interval:
            raise ConfigError("runner.poll_timeout phải lớn hơn poll_interval")
        if self.max_retries < 0:
            raise ConfigError("runner.max_retries không được âm")


@dataclass(frozen=True)
class ClientConfig:
    mode: str = "real"
    headless: bool = True
    humanize: bool = True
    geoip: bool = False

    def __post_init__(self) -> None:
        if self.mode not in {"real", "browser", "demo"}:
            raise ConfigError("client.mode phải là 'real', 'browser' hoặc 'demo'")


SESSION_API_KEY_ENV = "MUSE_SESSION_API_KEY"
# Dưới 5 phút là dội API; trên 1 ngày thì cookie đã kịp hết hạn.
MIN_REFRESH_MINUTES = 5
MAX_REFRESH_MINUTES = 1440


@dataclass(frozen=True)
class SessionApiConfig:
    """API cấp session (cookie + proxy + user-agent) thay cho export file tay."""

    # Ví dụ http://localhost:8090/api/muse/sessions/next. Để trống = tắt.
    url: str | None = None
    # Có thể để trống ở đây và đặt qua biến môi trường MUSE_SESSION_API_KEY.
    api_key: str | None = None
    # Số lần gọi mỗi lần nạp; endpoint "next" có thể trả account khác mỗi lần.
    count: int = 1
    timeout: float = 15.0
    # App đang mở thì cứ ngần này phút lại lấy session từ API một lần. 0 = tắt.
    refresh_minutes: int = 60

    def __post_init__(self) -> None:
        for name in ("url", "api_key"):
            value = getattr(self, name)
            if value is not None and not isinstance(value, str):
                raise ConfigError(f"session_api.{name} phải là chuỗi (đặt trong dấu ngoặc kép)")
        # Frozen dataclass: chuẩn hóa tại chỗ; "" nghĩa là tắt/không có, như None.
        url = (self.url or "").strip() or None
        api_key = (self.api_key or "").strip() or None
        object.__setattr__(self, "url", url)
        object.__setattr__(self, "api_key", api_key)
        if url is not None:
            if not url.startswith(("http://", "https://")):
                raise ConfigError("session_api.url phải bắt đầu bằng http:// hoặc https://")
            try:
                host = httpx.URL(url).host
            except (httpx.InvalidURL, ValueError) as exc:
                raise ConfigError("session_api.url không hợp lệ") from exc
            if not host:
                raise ConfigError("session_api.url thiếu host")
        # Không đưa key vào thông báo lỗi: thông báo hiện ra UI và console.
        if api_key is not None and not (api_key.isascii() and api_key.isprintable()):
            raise ConfigError("session_api.api_key chứa ký tự không hợp lệ")
        if (
            isinstance(self.count, bool)
            or not isinstance(self.count, int)
            or not 1 <= self.count <= 50
        ):
            raise ConfigError("session_api.count phải là số nguyên trong khoảng 1–50")
        if self.timeout <= 0:
            raise ConfigError("session_api.timeout phải > 0")
        if (
            isinstance(self.refresh_minutes, bool)
            or not isinstance(self.refresh_minutes, int)
            or not (
                self.refresh_minutes == 0
                or MIN_REFRESH_MINUTES <= self.refresh_minutes <= MAX_REFRESH_MINUTES
            )
        ):
            raise ConfigError(
                "session_api.refresh_minutes phải là 0 (tắt) hoặc số phút trong khoảng "
                f"{MIN_REFRESH_MINUTES}–{MAX_REFRESH_MINUTES}"
            )

    @property
    def enabled(self) -> bool:
        return bool(self.url)

    def resolved_api_key(self) -> str | None:
        key = (self.api_key or os.environ.get(SESSION_API_KEY_ENV) or "").strip()
        return key or None


DB_PASSWORD_ENV = "MUSE_DB_PASSWORD"
STORAGE_BACKENDS = frozenset({"files", "sqlserver"})
_DATABASE_NAME_RE = re.compile(r"[A-Za-z0-9_]{1,100}")


@dataclass(frozen=True)
class DatabaseConfig:
    """Nơi cất session, lượt dùng/trạng thái account và lịch sử job."""

    # "files": session là file JSON trong sessions_dir, lượt dùng + lịch sử là SQLite.
    # "sqlserver": tất cả nằm trong một database SQL Server.
    backend: str = "files"
    server: str = ".\\SQLEXPRESS"
    database: str = "MuseVideo"
    # Để trống: tự chọn "ODBC Driver 18/17 for SQL Server" đã cài trên máy.
    driver: str | None = None
    # true = đăng nhập bằng tài khoản Windows đang chạy app, không cần mật khẩu.
    trusted_connection: bool = True
    username: str | None = None
    # Có thể để trống và đặt qua biến môi trường MUSE_DB_PASSWORD.
    password: str | None = None
    trust_server_certificate: bool = True
    # Mã hoá cookie + proxy bằng Windows DPAPI: chỉ tài khoản Windows này giải mã được.
    encrypt_sessions: bool = True

    def __post_init__(self) -> None:
        if self.backend not in STORAGE_BACKENDS:
            raise ConfigError("database.backend phải là 'files' hoặc 'sqlserver'")
        for name in ("trusted_connection", "trust_server_certificate", "encrypt_sessions"):
            if not isinstance(getattr(self, name), bool):
                raise ConfigError(f"database.{name} phải là true hoặc false")
        for name in ("server", "database", "driver", "username", "password"):
            value = getattr(self, name)
            if value is not None and not isinstance(value, str):
                raise ConfigError(f"database.{name} phải là chuỗi (đặt trong dấu ngoặc kép)")
            cleaned = (value or "").strip() or None
            object.__setattr__(self, name, cleaned)
        if not self.server:
            raise ConfigError("database.server không được để trống")
        if not self.database or not _DATABASE_NAME_RE.fullmatch(self.database):
            raise ConfigError("database.database chỉ gồm chữ, số và dấu _ (tối đa 100 ký tự)")
        if not self.trusted_connection and not self.username:
            raise ConfigError("database.username bắt buộc khi trusted_connection = false")

    def resolved_password(self) -> str | None:
        return self.password or os.environ.get(DB_PASSWORD_ENV) or None


@dataclass(frozen=True)
class UiConfig:
    """Giao diện web. Tài khoản đăng nhập nằm trong database, không nằm ở đây."""

    # Địa chỉ public của giao diện để hiển thị, ví dụ https://muse-app.example.com
    public_url: str | None = None

    def __post_init__(self) -> None:
        if self.public_url is not None and not isinstance(self.public_url, str):
            raise ConfigError("ui.public_url phải là chuỗi (đặt trong dấu ngoặc kép)")
        object.__setattr__(self, "public_url", (self.public_url or "").strip() or None)
        if self.public_url is not None:
            if not self.public_url.startswith("https://"):
                raise ConfigError("ui.public_url phải bắt đầu bằng https://")
            object.__setattr__(self, "public_url", self.public_url.rstrip("/"))


API_KEY_ENV = "MUSE_API_KEY"
MIN_API_KEY_LENGTH = 16


@dataclass(frozen=True)
class ApiConfig:
    """HTTP API để chương trình khác gửi prompt tạo video. Luôn bắt buộc key."""

    enabled: bool = False
    # 127.0.0.1 = chỉ máy này; 0.0.0.0 = cho cả máy khác trong mạng gọi vào.
    host: str = "127.0.0.1"
    # Cổng riêng, khác cổng giao diện: mở API ra mạng không mở theo giao diện.
    port: int = 8332
    # Có thể để trống ở đây và đặt qua biến môi trường MUSE_API_KEY.
    api_key: str | None = None
    # Địa chỉ public để hiển thị, ví dụ https://muse-api.example.com. Public ra
    # Internet bằng cách thêm hostname vào tunnel Cloudflare có sẵn trên máy.
    public_url: str | None = None

    def __post_init__(self) -> None:
        if not isinstance(self.enabled, bool):
            raise ConfigError("api.enabled phải là true hoặc false")
        if self.public_url is not None and not isinstance(self.public_url, str):
            raise ConfigError("api.public_url phải là chuỗi (đặt trong dấu ngoặc kép)")
        object.__setattr__(self, "public_url", (self.public_url or "").strip() or None)
        if self.public_url is not None and not self.public_url.startswith("https://"):
            raise ConfigError("api.public_url phải bắt đầu bằng https://")
        if self.public_url is not None:
            object.__setattr__(self, "public_url", self.public_url.rstrip("/"))
        if not isinstance(self.host, str) or not self.host.strip():
            raise ConfigError("api.host phải là chuỗi, ví dụ \"127.0.0.1\" hoặc \"0.0.0.0\"")
        host = self.host.strip()
        if any(character.isspace() for character in host) or "/" in host:
            raise ConfigError("api.host không hợp lệ")
        object.__setattr__(self, "host", host)
        if (
            isinstance(self.port, bool)
            or not isinstance(self.port, int)
            or not 1 <= self.port <= 65535
        ):
            raise ConfigError("api.port phải là số nguyên trong khoảng 1–65535")
        if self.api_key is not None and not isinstance(self.api_key, str):
            raise ConfigError("api.api_key phải là chuỗi (đặt trong dấu ngoặc kép)")
        api_key = (self.api_key or "").strip() or None
        object.__setattr__(self, "api_key", api_key)
        # Không đưa key vào thông báo lỗi: thông báo hiện ra UI và console.
        if api_key is not None:
            if not (api_key.isascii() and api_key.isprintable()) or " " in api_key:
                raise ConfigError("api.api_key chứa ký tự không hợp lệ")
            if len(api_key) < MIN_API_KEY_LENGTH:
                raise ConfigError(
                    f"api.api_key phải dài ít nhất {MIN_API_KEY_LENGTH} ký tự"
                )

    def resolved_api_key(self) -> str | None:
        key = (self.api_key or os.environ.get(API_KEY_ENV) or "").strip()
        if len(key) < MIN_API_KEY_LENGTH:
            # Key yếu từ biến môi trường cũng không được mở API.
            return None
        return key


@dataclass(frozen=True)
class MuseConfig:
    """Câu nhắn gửi agent Muse. Muse không có form: thời lượng/tỉ lệ đi bằng CHỮ."""

    # Trường dùng được: {prompt} {duration} {ratio}. Bắt buộc có {prompt}.
    video_template: str = DEFAULT_VIDEO_TEMPLATE
    image_template: str = DEFAULT_IMAGE_TEMPLATE
    # Agent trả lời mà chưa gửi file (hỏi lại / đưa phương án): nhắn thúc tối đa ngần này lần.
    max_nudges: int = DEFAULT_MAX_NUDGES
    # Job có ảnh tham chiếu: câu mở đầu báo agent dùng ảnh đính kèm ({count} = số ảnh; "" = tắt).
    reference_hint: str = DEFAULT_REFERENCE_HINT
    # "gateway": gửi/theo dõi/tải bằng RPC nội bộ của trang muse.ai (không lái giao diện;
    # trang không có gateway thì tự quay về giao diện). "dom": luôn lái giao diện chat.
    transport: str = DEFAULT_TRANSPORT

    def __post_init__(self) -> None:
        if self.transport not in TRANSPORTS:
            raise ConfigError(f"muse.transport phải là một trong {sorted(TRANSPORTS)}")
        if not isinstance(self.reference_hint, str):
            raise ConfigError("muse.reference_hint phải là chuỗi")
        try:
            validate_reference_hint(self.reference_hint)
        except ValueError as exc:
            raise ConfigError(f"muse.reference_hint: {exc}") from exc
        object.__setattr__(self, "reference_hint", " ".join(self.reference_hint.split()))
        for name in ("video_template", "image_template"):
            value = getattr(self, name)
            if not isinstance(value, str) or not value.strip():
                raise ConfigError(f"muse.{name} phải là chuỗi khác rỗng")
            try:
                validate_template(value)
            except ValueError as exc:
                raise ConfigError(f"muse.{name}: {exc}") from exc
            object.__setattr__(self, name, " ".join(value.split()))
        if (
            isinstance(self.max_nudges, bool)
            or not isinstance(self.max_nudges, int)
            or not 0 <= self.max_nudges <= 10
        ):
            raise ConfigError("muse.max_nudges phải là số nguyên trong khoảng 0–10")


TELEGRAM_TOKEN_ENV = "MUSE_TELEGRAM_BOT_TOKEN"
_TELEGRAM_CHAT_ID_RE = re.compile(r"-?\d{1,20}|@[A-Za-z0-9_]{5,64}")
TELEGRAM_STREAK_RANGE = (2, 100)
TELEGRAM_REPEAT_RANGE = (5, 1440)


@dataclass(frozen=True)
class TelegramConfig:
    """Nhắn Telegram khi Muse có vẻ đã đổi giao diện. Thiếu token/chat_id = tắt."""

    # Token bot lấy từ @BotFather; hoặc đặt biến môi trường MUSE_TELEGRAM_BOT_TOKEN.
    bot_token: str | None = None
    # Chat nhận tin: id người/nhóm (số) hoặc @tên_kênh.
    chat_id: str | None = None
    # Báo khi một máy có ngần này lượt chạy job liên tiếp hỏng vì không thấy/không bấm
    # được phần tử trên trang Muse. Một job xong trọn đưa bộ đếm của máy đó về 0.
    ui_error_streak: int = 5
    # Máy vẫn lỗi thì nhắc lại sau ngần này phút.
    repeat_minutes: int = 30

    def __post_init__(self) -> None:
        if isinstance(self.chat_id, int) and not isinstance(self.chat_id, bool):
            object.__setattr__(self, "chat_id", str(self.chat_id))
        for name in ("bot_token", "chat_id"):
            value = getattr(self, name)
            if value is not None and not isinstance(value, str):
                raise ConfigError(f"telegram.{name} phải là chuỗi (đặt trong dấu ngoặc kép)")
            object.__setattr__(self, name, (value or "").strip() or None)
        # Không đưa token vào thông báo lỗi: thông báo hiện ra UI và console.
        if self.bot_token is not None and not valid_telegram_token(self.bot_token):
            raise ConfigError("telegram.bot_token không đúng dạng <số>:<mã> của @BotFather")
        if self.chat_id is not None and not _TELEGRAM_CHAT_ID_RE.fullmatch(self.chat_id):
            raise ConfigError("telegram.chat_id phải là số (vd -1001234567890) hoặc @tên_kênh")
        for name, (low, high) in (
            ("ui_error_streak", TELEGRAM_STREAK_RANGE),
            ("repeat_minutes", TELEGRAM_REPEAT_RANGE),
        ):
            value = getattr(self, name)
            if isinstance(value, bool) or not isinstance(value, int) or not low <= value <= high:
                raise ConfigError(f"telegram.{name} phải là số nguyên trong khoảng {low}–{high}")

    def resolved_bot_token(self) -> str | None:
        token = (self.bot_token or os.environ.get(TELEGRAM_TOKEN_ENV) or "").strip()
        return token if valid_telegram_token(token) else None

    @property
    def enabled(self) -> bool:
        return self.chat_id is not None and self.resolved_bot_token() is not None


def valid_telegram_token(token: str) -> bool:
    bot_id, _, secret = token.partition(":")
    return bot_id.isdigit() and len(secret) >= 20 and secret.isascii() and all(
        character.isalnum() or character in "_-" for character in secret
    )


@dataclass(frozen=True)
class Config:
    sessions_dir: Path
    output_dir: Path
    base_url: str = "https://muse.ai"
    quota: QuotaPolicy = field(default_factory=QuotaPolicy)
    network: NetworkConfig = field(default_factory=NetworkConfig)
    client: ClientConfig = field(default_factory=ClientConfig)
    runner: RunnerConfig = field(default_factory=RunnerConfig)
    session_api: SessionApiConfig = field(default_factory=SessionApiConfig)
    api: ApiConfig = field(default_factory=ApiConfig)
    database: DatabaseConfig = field(default_factory=DatabaseConfig)
    ui: UiConfig = field(default_factory=UiConfig)
    muse: MuseConfig = field(default_factory=MuseConfig)
    telegram: TelegramConfig = field(default_factory=TelegramConfig)


def _section(data: dict[str, Any], name: str) -> dict[str, Any]:
    value = data.get(name, {})
    if not isinstance(value, dict):
        raise ConfigError(f"mục [{name}] phải là bảng")
    return value


def _build_quota(raw: dict[str, Any]) -> QuotaPolicy:
    timezone = raw.get("timezone", "UTC")
    try:
        ZoneInfo(timezone)
    except (ZoneInfoNotFoundError, ValueError) as exc:
        raise ConfigError(f"quota.timezone không hợp lệ: {timezone}") from exc
    try:
        return QuotaPolicy(
            per_day=int(raw.get("per_day", 2)),
            reset_hour=int(raw.get("reset_hour", 0)),
            timezone=timezone,
        )
    except (ValueError, TypeError) as exc:
        raise ConfigError(f"mục [quota] không hợp lệ: {exc}") from exc


_T = TypeVar("_T")


def _build(factory: Callable[..., _T], raw: dict[str, Any], name: str) -> _T:
    try:
        return factory(**raw)
    except TypeError as exc:
        raise ConfigError(f"mục [{name}] có khoá không hợp lệ: {exc}") from exc


def parse_config(data: dict[str, Any], root: Path) -> Config:
    paths = _section(data, "paths")
    sessions_dir = Path(paths.get("sessions_dir", "sessions"))
    output_dir = Path(paths.get("output_dir", "output"))

    return Config(
        sessions_dir=sessions_dir if sessions_dir.is_absolute() else root / sessions_dir,
        output_dir=output_dir if output_dir.is_absolute() else root / output_dir,
        base_url=str(data.get("base_url", "https://muse.ai")).rstrip("/"),
        quota=_build_quota(_section(data, "quota")),
        network=_build(NetworkConfig, _section(data, "network"), "network"),
        client=_build(ClientConfig, _section(data, "client"), "client"),
        runner=_build(RunnerConfig, _section(data, "runner"), "runner"),
        session_api=_build(
            SessionApiConfig, _section(data, "session_api"), "session_api"
        ),
        api=_build(ApiConfig, _section(data, "api"), "api"),
        database=_build(DatabaseConfig, _section(data, "database"), "database"),
        ui=_build(UiConfig, _section(data, "ui"), "ui"),
        muse=_build(MuseConfig, _section(data, "muse"), "muse"),
        telegram=_build(TelegramConfig, _section(data, "telegram"), "telegram"),
    )


def _quote(value: str) -> str:
    escaped = value.replace("\\", "\\\\").replace('"', '\\"')
    return f'"{escaped}"'


def to_toml_text(config: Config, root: Path) -> str:
    """Ghi Config ra TOML. Schema cố định nên viết tay, khỏi thêm phụ thuộc."""

    def relative(path: Path) -> str:
        try:
            return path.relative_to(root).as_posix()
        except ValueError:
            return path.as_posix()

    proxy = config.network.proxy
    proxy_line = f"proxy = {_quote(proxy)}" if proxy else "# proxy = \"http://127.0.0.1:8080\""
    session_api = config.session_api
    api_url_line = (
        f"url = {_quote(session_api.url)}"
        if session_api.url
        else '# url = "http://localhost:8090/api/muse/sessions/next"'
    )
    api_key_line = (
        f"api_key = {_quote(session_api.api_key)}"
        if session_api.api_key
        else f"# api_key = \"...\"  # hoặc đặt biến môi trường {SESSION_API_KEY_ENV}"
    )
    api = config.api
    api_server_key_line = (
        f"api_key = {_quote(api.api_key)}"
        if api.api_key
        else f"# api_key = \"...\"  # hoặc đặt biến môi trường {API_KEY_ENV}"
    )

    return "\n".join(
        [
            "# Sinh tự động từ tab Cấu hình. Sửa tay cũng được.",
            f"base_url = {_quote(config.base_url)}",
            "",
            "[paths]",
            f"sessions_dir = {_quote(relative(config.sessions_dir))}",
            f"output_dir = {_quote(relative(config.output_dir))}",
            "",
            "[quota]",
            f"per_day = {config.quota.per_day}",
            f"reset_hour = {config.quota.reset_hour}",
            f"timezone = {_quote(config.quota.timezone)}",
            "",
            "[network]",
            proxy_line,
            f"timeout = {config.network.timeout}",
            f"verify_tls = {str(config.network.verify_tls).lower()}",
            "",
            "[client]",
            f"mode = {_quote(config.client.mode)}",
            f"headless = {str(config.client.headless).lower()}",
            f"humanize = {str(config.client.humanize).lower()}",
            f"geoip = {str(config.client.geoip).lower()}",
            "",
            "[runner]",
            f"concurrency = {config.runner.concurrency}",
            f"poll_interval = {config.runner.poll_interval}",
            f"poll_timeout = {config.runner.poll_timeout}",
            f"max_retries = {config.runner.max_retries}",
            f"per_account = {config.runner.per_account}",
            "",
            "[session_api]",
            api_url_line,
            api_key_line,
            f"count = {session_api.count}",
            f"timeout = {session_api.timeout}",
            f"refresh_minutes = {session_api.refresh_minutes}",
            "",
            "[api]",
            f"enabled = {str(api.enabled).lower()}",
            f"host = {_quote(api.host)}",
            f"port = {api.port}",
            api_server_key_line,
            (
                f"public_url = {_quote(api.public_url)}"
                if api.public_url
                else '# public_url = "https://muse-api.example.com"'
            ),
            "",
            *_database_lines(config.database),
            "",
            "[ui]",
            "# Giao diện luôn phải đăng nhập; tài khoản quản lý ở tab Cấu hình.",
            (
                f"public_url = {_quote(config.ui.public_url)}"
                if config.ui.public_url
                else '# public_url = "https://muse-app.example.com"'
            ),
            "",
            "[muse]",
            "# Câu nhắn gửi agent Muse; dùng được {prompt} {duration} {ratio} (bắt buộc {prompt}).",
            f"video_template = {_quote(config.muse.video_template)}",
            f"image_template = {_quote(config.muse.image_template)}",
            "# Muse trả lời mà chưa gửi file thì nhắn thúc tối đa ngần này lần (0 = không thúc).",
            f"max_nudges = {config.muse.max_nudges}",
            "# Job có ảnh tham chiếu: câu mở đầu báo agent dùng ảnh đính kèm ({count} = số ảnh; \"\" = tắt).",
            f"reference_hint = {_quote(config.muse.reference_hint)}",
            "# gateway = gửi/tải bằng RPC nội bộ của muse.ai (nhanh, không phụ thuộc giao diện); dom = lái giao diện chat.",
            f"transport = {_quote(config.muse.transport)}",
            "",
            *_telegram_lines(config.telegram),
            "",
        ]
    )


def _telegram_lines(telegram: TelegramConfig) -> list[str]:
    return [
        "[telegram]",
        "# Nhắn Telegram khi Muse có vẻ đổi giao diện (ô soạn / nút tải không thấy, không bấm được).",
        (
            f"bot_token = {_quote(telegram.bot_token)}"
            if telegram.bot_token
            else f'# bot_token = "123456:ABC..."  # hoặc biến môi trường {TELEGRAM_TOKEN_ENV}'
        ),
        (
            f"chat_id = {_quote(telegram.chat_id)}"
            if telegram.chat_id
            else '# chat_id = "123456789"  # nhắn bot 1 tin rồi bấm "Tìm chat" ở tab Cấu hình'
        ),
        f"ui_error_streak = {telegram.ui_error_streak}",
        f"repeat_minutes = {telegram.repeat_minutes}",
    ]


def _literal(value: str) -> str:
    if "'" in value or "\n" in value or "\r" in value:
        return _quote(value)
    return f"'{value}'"


def _database_lines(database: DatabaseConfig) -> list[str]:
    def optional(name: str, value: str | None, example: str) -> str:
        return f"{name} = {_quote(value)}" if value else f"# {name} = {example}"

    return [
        "[database]",
        "# files = session là file JSON + SQLite; sqlserver = tất cả trong SQL Server.",
        f"backend = {_quote(database.backend)}",
        # Chuỗi literal (nháy đơn): tên instance kiểu .\SQLEXPRESS khỏi phải nhân đôi \.
        f"server = {_literal(database.server)}",
        f"database = {_quote(database.database)}",
        optional("driver", database.driver, '"ODBC Driver 18 for SQL Server"'),
        f"trusted_connection = {str(database.trusted_connection).lower()}",
        optional("username", database.username, '"sa"'),
        optional(
            "password", database.password, f'"..."  # hoặc biến môi trường {DB_PASSWORD_ENV}'
        ),
        f"trust_server_certificate = {str(database.trust_server_certificate).lower()}",
        f"encrypt_sessions = {str(database.encrypt_sessions).lower()}",
    ]


def save_config(config: Config, path: Path) -> None:
    text = to_toml_text(config, path.parent)
    # Đọc lại ngay để một lỗi serialize không ghi đè file đang chạy được.
    parse_config(tomllib.loads(text), path.parent)
    path.write_text(text, encoding="utf-8")


def load_config(path: Path) -> Config:
    try:
        data = tomllib.loads(path.read_text(encoding="utf-8"))
    except (OSError, tomllib.TOMLDecodeError) as exc:
        raise ConfigError(f"{path}: {exc}") from exc
    except TypeError as exc:
        raise ConfigError(f"{path}: {exc}") from exc
    return parse_config(data, path.parent)
