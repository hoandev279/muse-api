"""Tab Cấu hình: config.toml, key CloakBrowser, tài khoản đăng nhập giao diện."""

from __future__ import annotations

from dataclasses import replace
from typing import Any
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

import httpx
from fastapi import APIRouter, Request
from pydantic import BaseModel, Field

from muse.accounts import QuotaPolicy
from muse.cloak_license import (
    CloakLicenseError,
    delete_license_key,
    get_license_status,
    save_license_key,
)
from muse.config import (
    MAX_JOBS_PER_ACCOUNT,
    MAX_REFRESH_MINUTES,
    MIN_API_KEY_LENGTH,
    MIN_REFRESH_MINUTES,
    ApiConfig,
    ClientConfig,
    Config,
    ConfigError,
    TELEGRAM_REPEAT_RANGE,
    TELEGRAM_STREAK_RANGE,
    TELEGRAM_TOKEN_ENV,
    MuseConfig,
    RunnerConfig,
    TelegramConfig,
    save_config,
)
from muse.muse_client import TEMPLATE_FIELDS
from muse.sync_license import sync_license_key
from muse.telegram_alerts import TelegramError, hide_token, recent_chats, send_telegram
from muse.ui.auth import hash_password
from muse.ui.settings_panel import (
    API_HOSTS,
    MAX_CONCURRENCY,
    MAX_QUOTA_PER_DAY,
    MAX_RETRIES,
    TIMEZONES,
)
from muse.user_store import MIN_PASSWORD_LENGTH, UserError, check_password, normalize_username
from muse.web.common import fail, in_thread, username
from muse.web.live import TOPIC_RUNTIME, TOPIC_SETTINGS, TOPIC_WORKERS, LiveHub

CLIENT_MODES = {
    "real": "Chạy ẩn (thật)",
    "browser": "Trình duyệt quan sát (debug)",
    "demo": "Demo (không gọi Muse)",
}
MAX_NUDGES = 10


class SettingsUpdate(BaseModel):
    save: bool = True
    base_url: str
    per_day: int = Field(ge=1, le=MAX_QUOTA_PER_DAY)
    reset_hour: int = Field(ge=0, le=23)
    timezone: str
    concurrency: int = Field(ge=1, le=MAX_CONCURRENCY)
    per_account: int = Field(1, ge=1, le=MAX_JOBS_PER_ACCOUNT)
    poll_interval: float
    poll_timeout: float
    max_retries: int = Field(ge=0, le=MAX_RETRIES)
    proxy: str = ""
    timeout: float
    verify_tls: bool
    session_api_url: str = ""
    # None = giữ nguyên key đang có (giao diện không nhận lại key cũ).
    session_api_key: str | None = None
    session_api_count: int = Field(ge=1, le=50)
    session_api_refresh: int = Field(ge=0, le=MAX_REFRESH_MINUTES)
    api_enabled: bool
    api_host: str
    api_port: int = Field(ge=1, le=65535)
    api_public_url: str = ""
    api_key: str | None = None
    client_mode: str
    headless: bool
    humanize: bool
    geoip: bool
    # Câu nhắn gửi Muse ([muse] trong config.toml). None = giữ nguyên (client cũ không gửi).
    video_template: str | None = Field(default=None, max_length=4000)
    image_template: str | None = Field(default=None, max_length=4000)
    reference_hint: str | None = Field(default=None, max_length=1000)
    max_nudges: int | None = Field(default=None, ge=0, le=MAX_NUDGES)
    # [telegram]. Token: None = giữ nguyên (trang không nhận lại token cũ), "" = xoá.
    telegram_bot_token: str | None = Field(default=None, max_length=200)
    telegram_chat_id: str | None = Field(default=None, max_length=80)
    telegram_streak: int | None = Field(
        default=None, ge=TELEGRAM_STREAK_RANGE[0], le=TELEGRAM_STREAK_RANGE[1]
    )
    telegram_repeat: int | None = Field(
        default=None, ge=TELEGRAM_REPEAT_RANGE[0], le=TELEGRAM_REPEAT_RANGE[1]
    )


class TelegramProbe(BaseModel):
    """Nút Tìm chat / Gửi tin thử: dùng giá trị đang gõ, trống = giá trị đã lưu."""

    bot_token: str | None = Field(default=None, max_length=200)
    chat_id: str | None = Field(default=None, max_length=80)


class LicenseRequest(BaseModel):
    key: str = Field(min_length=1, max_length=500)


class NewUserRequest(BaseModel):
    username: str = Field(min_length=1, max_length=64)
    password: str = Field(min_length=1, max_length=500)


class PasswordRequest(BaseModel):
    password: str = Field(min_length=1, max_length=500)


def _mask(secret: str | None) -> str:
    if not secret:
        return ""
    return f"••••{secret[-4:]}" if len(secret) > 4 else "••••"


def telegram_status(telegram: TelegramConfig) -> dict[str, object]:
    from_env = telegram.bot_token is None and telegram.resolved_bot_token() is not None
    if telegram.enabled:
        text = (
            f"Đang bật: báo khi một máy lỗi giao diện {telegram.ui_error_streak} lần liên tiếp"
            + (f" (token từ biến môi trường {TELEGRAM_TOKEN_ENV})" if from_env else "")
        )
    elif telegram.resolved_bot_token() is None:
        text = "Đang tắt: chưa có bot token"
    else:
        text = "Đang tắt: chưa có chat_id"
    return {"enabled": telegram.enabled, "text": text, "token_from_env": from_env}


def license_payload() -> dict[str, object]:
    status = get_license_status()
    return {
        "configured": status.configured,
        "masked_key": status.masked_key,
        "text": (
            f"Đã cấu hình {status.masked_key}"
            if status.configured
            else "Chưa cấu hình API key; đang dùng binary miễn phí."
        ),
    }


def build_settings_router(context: Any, live: LiveHub) -> APIRouter:
    router = APIRouter()

    @router.get("/settings")
    async def settings() -> dict[str, object]:
        config = context.config
        return {
            "values": {
                "base_url": config.base_url,
                "per_day": config.quota.per_day,
                "reset_hour": config.quota.reset_hour,
                "timezone": config.quota.timezone,
                "concurrency": config.runner.concurrency,
                "per_account": config.runner.per_account,
                "poll_interval": config.runner.poll_interval,
                "poll_timeout": config.runner.poll_timeout,
                "max_retries": config.runner.max_retries,
                "proxy": config.network.proxy or "",
                "timeout": config.network.timeout,
                "verify_tls": config.network.verify_tls,
                "session_api_url": config.session_api.url or "",
                "session_api_count": config.session_api.count,
                "session_api_refresh": config.session_api.refresh_minutes,
                "api_enabled": config.api.enabled,
                "api_host": config.api.host,
                "api_port": config.api.port,
                "api_public_url": config.api.public_url or "",
                "client_mode": config.client.mode,
                "headless": config.client.headless,
                "humanize": config.client.humanize,
                "geoip": config.client.geoip,
                "video_template": config.muse.video_template,
                "image_template": config.muse.image_template,
                "reference_hint": config.muse.reference_hint,
                "max_nudges": config.muse.max_nudges,
                "telegram_chat_id": config.telegram.chat_id or "",
                "telegram_streak": config.telegram.ui_error_streak,
                "telegram_repeat": config.telegram.repeat_minutes,
            },
            "secrets": {
                "session_api_key": _mask(config.session_api.api_key),
                "api_key": _mask(config.api.api_key),
                "telegram_bot_token": _mask(config.telegram.bot_token),
            },
            "telegram": telegram_status(config.telegram),
            "options": {
                "timezones": TIMEZONES,
                "api_hosts": API_HOSTS,
                "client_modes": CLIENT_MODES,
                "max_quota_per_day": MAX_QUOTA_PER_DAY,
                "max_concurrency": MAX_CONCURRENCY,
                "max_per_account": MAX_JOBS_PER_ACCOUNT,
                "max_retries": MAX_RETRIES,
                "min_api_key_length": MIN_API_KEY_LENGTH,
                "min_refresh_minutes": MIN_REFRESH_MINUTES,
                "max_refresh_minutes": MAX_REFRESH_MINUTES,
                "min_password_length": MIN_PASSWORD_LENGTH,
                "max_nudges": MAX_NUDGES,
                "template_fields": sorted(TEMPLATE_FIELDS),
                "telegram_streak": list(TELEGRAM_STREAK_RANGE),
                "telegram_repeat": list(TELEGRAM_REPEAT_RANGE),
            },
            "api_status": context.api_status,
            "ui_public_url": config.ui.public_url or "",
            "dirs": {
                "sessions": str(config.sessions_dir),
                "output": str(config.output_dir),
            },
            "license": license_payload(),
        }

    def build(body: SettingsUpdate) -> Config:
        config = context.config
        try:
            ZoneInfo(body.timezone)
        except (ZoneInfoNotFoundError, ValueError) as exc:
            raise ConfigError(f"múi giờ không hợp lệ: {body.timezone}") from exc
        session_key = (
            config.session_api.api_key if body.session_api_key is None
            else body.session_api_key.strip() or None
        )
        api_key = config.api.api_key if body.api_key is None else body.api_key.strip() or None
        muse = MuseConfig(
            video_template=(
                config.muse.video_template if body.video_template is None else body.video_template
            ),
            image_template=(
                config.muse.image_template if body.image_template is None else body.image_template
            ),
            max_nudges=config.muse.max_nudges if body.max_nudges is None else body.max_nudges,
            reference_hint=(
                config.muse.reference_hint if body.reference_hint is None else body.reference_hint
            ),
            transport=config.muse.transport,
        )
        telegram = config.telegram
        telegram = TelegramConfig(
            bot_token=(
                telegram.bot_token if body.telegram_bot_token is None
                else body.telegram_bot_token.strip() or None
            ),
            chat_id=(
                telegram.chat_id if body.telegram_chat_id is None
                else body.telegram_chat_id.strip() or None
            ),
            ui_error_streak=(
                telegram.ui_error_streak if body.telegram_streak is None else body.telegram_streak
            ),
            repeat_minutes=(
                telegram.repeat_minutes if body.telegram_repeat is None else body.telegram_repeat
            ),
        )
        return replace(
            config,
            base_url=body.base_url.strip().rstrip("/"),
            quota=QuotaPolicy(
                per_day=body.per_day, reset_hour=body.reset_hour, timezone=body.timezone
            ),
            runner=RunnerConfig(
                concurrency=body.concurrency,
                poll_interval=body.poll_interval,
                poll_timeout=body.poll_timeout,
                max_retries=body.max_retries,
                per_account=body.per_account,
            ),
            network=replace(
                config.network,
                proxy=body.proxy.strip() or None,
                timeout=body.timeout,
                verify_tls=body.verify_tls,
            ),
            client=ClientConfig(
                mode=body.client_mode,
                headless=body.headless,
                humanize=body.humanize,
                geoip=body.geoip,
            ),
            session_api=replace(
                config.session_api,
                url=body.session_api_url.strip() or None,
                api_key=session_key,
                count=body.session_api_count,
                refresh_minutes=body.session_api_refresh,
            ),
            api=ApiConfig(
                enabled=body.api_enabled,
                host=body.api_host.strip(),
                port=body.api_port,
                api_key=api_key,
                public_url=body.api_public_url.strip() or None,
            ),
            muse=muse,
            telegram=telegram,
        )

    @router.put("/settings")
    async def update(body: SettingsUpdate) -> dict[str, object]:
        try:
            updated = build(body)
        except (ConfigError, ValueError, TypeError) as exc:
            raise fail(422, f"Không hợp lệ: {exc}") from exc
        if body.save:
            try:
                await in_thread(save_config, updated, context.config_path)
            except (ConfigError, OSError) as exc:
                raise fail(422, f"Không lưu được: {exc}") from exc
        context.config = updated
        # Đổi policy tại chỗ để không mất số đã dùng trong ngày.
        if context.pool is not None:
            context.pool.set_policy(updated.quota)
            context.pool.set_per_account(updated.runner.per_account)
        context.generation.update_timezone(updated.quota.timezone)
        context.notify()
        # Số luồng máy chủ hiện cả ở tab Máy worker và dòng trạng thái.
        live.mark(TOPIC_SETTINGS, TOPIC_WORKERS, TOPIC_RUNTIME)
        message = (
            f"Đã lưu vào {context.config_path.name}" if body.save
            else "Đã áp dụng cho phiên này (chưa lưu file)"
        )
        return {"message": message}

    def probe_token(body: TelegramProbe) -> str:
        typed = (body.bot_token or "").strip()
        if typed:
            try:
                TelegramConfig(bot_token=typed)
            except ConfigError as exc:
                raise fail(422, str(exc)) from exc
            return typed
        token = context.config.telegram.resolved_bot_token()
        if token is None:
            raise fail(422, "Chưa có bot token (tạo bot ở @BotFather rồi dán token vào ô)")
        return token

    @router.post("/settings/telegram/chats")
    async def telegram_chats(body: TelegramProbe) -> dict[str, object]:
        """Các chat vừa nhắn bot — để chọn chat_id. Không bao giờ trả token."""
        token = probe_token(body)
        try:
            chats = await recent_chats(token)
        except (TelegramError, httpx.HTTPError) as exc:
            raise fail(502, hide_token(str(exc), token) or type(exc).__name__) from exc
        return {"chats": [{"id": chat_id, "name": name} for chat_id, name in chats.items()]}

    @router.post("/settings/telegram/test")
    async def telegram_test(body: TelegramProbe) -> dict[str, object]:
        token = probe_token(body)
        chat_id = (body.chat_id or "").strip() or context.config.telegram.chat_id
        if not chat_id:
            raise fail(422, "Chưa có chat_id — nhắn bot 1 tin rồi bấm Tìm chat")
        try:
            TelegramConfig(chat_id=chat_id)
        except ConfigError as exc:
            raise fail(422, str(exc)) from exc
        streak = context.config.telegram.ui_error_streak
        try:
            await send_telegram(
                token,
                chat_id,
                "✅ Muse: Telegram đã thông. App sẽ nhắn vào đây khi một máy chạy job "
                f"lỗi giao diện Muse {streak} lần liên tiếp.",
            )
        except (TelegramError, httpx.HTTPError) as exc:
            raise fail(502, f"Không gửi được: {hide_token(str(exc), token) or type(exc).__name__}") from exc
        return {"message": f"Đã gửi tin thử tới chat {chat_id}"}

    @router.post("/settings/api-key/reveal")
    async def reveal_api_key() -> dict[str, object]:
        """Nút Copy key: chỉ trả key khi người dùng bấm, không gửi kèm trang cấu hình."""
        return {"key": context.config.api.api_key or ""}

    @router.post("/settings/license")
    async def store_license(body: LicenseRequest) -> dict[str, object]:
        try:
            save_license_key(body.key.strip())
            status = await in_thread(get_license_status, validate=True)
        except CloakLicenseError as exc:
            raise fail(422, f"Không lưu được: {exc}") from exc
        if status.valid is True:
            return {
                "type": "positive",
                "message": f"Key hợp lệ {status.masked_key} · gói {status.plan or 'không rõ'}",
                "license": license_payload(),
            }
        if status.valid is False:
            delete_license_key()
            return {
                "type": "negative",
                "message": f"Key {status.masked_key} không hợp lệ; app không lưu key này",
                "license": license_payload(),
            }
        return {
            "type": "warning",
            "message": f"Đã lưu {status.masked_key}; chưa thể liên hệ máy chủ để xác thực",
            "license": license_payload(),
        }

    @router.post("/settings/license/sync")
    async def sync_license() -> dict[str, object]:
        result = await in_thread(sync_license_key)
        if result.synced:
            current = get_license_status()
            return {
                "type": "positive",
                "message": f"{result.detail} ({current.masked_key})",
                "license": license_payload(),
            }
        return {
            "type": "warning",
            "message": f"Không lấy được từ sync: {result.detail}",
            "license": license_payload(),
        }

    @router.delete("/settings/license")
    async def clear_license() -> dict[str, object]:
        try:
            removed = delete_license_key()
        except CloakLicenseError as exc:
            raise fail(422, str(exc)) from exc
        current = get_license_status()
        if current.configured:
            message = "Đã xóa key trong file, nhưng biến môi trường vẫn đang cung cấp key."
        else:
            message = "Đã xóa API key; sẽ dùng binary miễn phí." if removed else "Không có key đã lưu"
        return {"message": message, "license": license_payload()}

    # ---- tài khoản đăng nhập giao diện -------------------------------------------

    @router.get("/users")
    async def users(request: Request) -> dict[str, object]:
        me = username(request)
        found = context.users.list()
        return {
            "me": me,
            "users": [
                {
                    "username": user.username,
                    "created_at": user.created_at.strftime("%d/%m/%Y") if user.created_at else "",
                    "is_me": user.username == me,
                }
                for user in found
            ],
        }

    @router.post("/users")
    async def create_user(body: NewUserRequest) -> dict[str, object]:
        try:
            name = normalize_username(body.username)
            check_password(body.password)
            hashed = await in_thread(hash_password, body.password)
            await in_thread(context.users.create, name, hashed)
        except UserError as exc:
            raise fail(422, str(exc)) from exc
        return {"message": f"Đã thêm {name}"}

    @router.put("/users/{name}/password")
    async def set_password(name: str, body: PasswordRequest) -> dict[str, object]:
        try:
            check_password(body.password)
            hashed = await in_thread(hash_password, body.password)
            await in_thread(context.users.set_password, name, hashed)
        except UserError as exc:
            raise fail(422, str(exc)) from exc
        return {"message": f"Đã đổi mật khẩu {name}"}

    @router.delete("/users/{name}")
    async def delete_user(name: str, request: Request) -> dict[str, object]:
        if name == username(request):
            raise fail(422, "Không tự xoá tài khoản đang đăng nhập")
        try:
            await in_thread(context.users.delete, name)
        except UserError as exc:
            raise fail(422, str(exc)) from exc
        return {"message": f"Đã xoá {name}"}

    return router
