"""Tab Cấu hình — chỉnh và lưu xuống config.toml."""

from __future__ import annotations

import asyncio
import secrets
from dataclasses import replace

from nicegui import run, ui

from muse.accounts import QuotaPolicy
from muse.cloak_license import (
    CloakLicenseError,
    delete_license_key,
    get_license_status,
    save_license_key,
)
from muse.config import (
    MAX_REFRESH_MINUTES,
    MIN_API_KEY_LENGTH,
    MIN_REFRESH_MINUTES,
    ApiConfig,
    ClientConfig,
    Config,
    ConfigError,
    NetworkConfig,
    RunnerConfig,
    save_config,
)
from muse.sync_license import sync_license_key
from muse.ui.context import AppContext
from muse.ui.auth import hash_password, request_user
from muse.user_store import (
    MIN_PASSWORD_LENGTH,
    UserError,
    check_password,
    normalize_username,
)

MAX_QUOTA_PER_DAY = 100
MAX_CONCURRENCY = 120
MAX_RETRIES = 10

TIMEZONES = [
    "Asia/Ho_Chi_Minh",
    "Asia/Bangkok",
    "Asia/Singapore",
    "Asia/Shanghai",
    "UTC",
]

RESET_HOURS = {hour: f"{hour:02d}:00" for hour in range(24)}
API_HOSTS = {
    "127.0.0.1": "Chỉ máy này (127.0.0.1)",
    "0.0.0.0": "Cả máy khác trong mạng (0.0.0.0)",
}


def build_settings_tab(context: AppContext) -> None:
    config = context.config

    with ui.row().classes("w-full gap-4 items-start flex-wrap"):
        with ui.card().classes("flex-1 min-w-80"):
            ui.label("Quota").classes("text-sm font-semibold")
            ui.label("Số video mỗi account mỗi ngày, và lúc nào quota được reset.").classes(
                "text-xs text-slate-500 mb-2"
            )
            per_day = ui.number(
                label="Video/ngày mỗi account", value=config.quota.per_day,
                min=1, max=MAX_QUOTA_PER_DAY, precision=0,
            ).classes("w-full").props("outlined dense")
            reset_hour = ui.select(
                RESET_HOURS, value=config.quota.reset_hour, label="Giờ reset quota"
            ).classes("w-full").props("outlined dense")
            timezone = ui.select(
                TIMEZONES, value=config.quota.timezone, label="Múi giờ", new_value_mode="add-unique"
            ).classes("w-full").props("outlined dense")
            ui.label("Chưa rõ Muse reset lúc mấy giờ — chạy vài ngày rồi chỉnh lại.").classes(
                "text-xs text-amber-600 mt-1"
            )

        with ui.card().classes("flex-1 min-w-80"):
            ui.label("Chạy").classes("text-sm font-semibold")
            ui.label("Số job song song và nhịp hỏi kết quả.").classes(
                "text-xs text-slate-500 mb-2"
            )
            concurrency = ui.number(
                label="Số luồng", value=config.runner.concurrency,
                min=1, max=MAX_CONCURRENCY, precision=0,
            ).classes("w-full").props("outlined dense")
            poll_interval = ui.number(
                label="Nhịp poll (giây)", value=config.runner.poll_interval, min=0.5, step=0.5,
            ).classes("w-full").props("outlined dense")
            poll_timeout = ui.number(
                label="Hết hạn chờ (giây)", value=config.runner.poll_timeout, min=10, step=30,
            ).classes("w-full").props("outlined dense")
            max_retries = ui.number(
                label="Số lần thử lại", value=config.runner.max_retries,
                min=0, max=MAX_RETRIES, precision=0,
            ).classes("w-full").props("outlined dense")

        with ui.card().classes("flex-1 min-w-80"):
            ui.label("Mạng").classes("text-sm font-semibold")
            ui.label("Proxy dùng chung cho mọi request. Để trống nếu đi thẳng.").classes(
                "text-xs text-slate-500 mb-2"
            )
            base_url = ui.input(label="Base URL", value=config.base_url).classes("w-full").props(
                "outlined dense"
            )
            proxy = ui.input(
                label="Proxy", value=config.network.proxy or "", placeholder="http://127.0.0.1:8080"
            ).classes("w-full").props("outlined dense clearable")
            timeout = ui.number(
                label="Timeout (giây)", value=config.network.timeout, min=1, step=5,
            ).classes("w-full").props("outlined dense")
            verify_tls = ui.switch("Kiểm tra chứng chỉ TLS", value=config.network.verify_tls).props(
                "dense"
            )

        with ui.card().classes("flex-1 min-w-80"):
            ui.label("API session").classes("text-sm font-semibold")
            ui.label(
                "Lấy cookie + proxy + user-agent từ API khi mở app, khi bấm Nạp lại "
                "và tự động theo chu kỳ bên dưới (đợi batch đang chạy xong). "
                "Để trống URL nếu chỉ dùng file trong thư mục sessions."
            ).classes("text-xs text-slate-500 mb-2")
            session_api_url = ui.input(
                label="URL",
                value=config.session_api.url or "",
                placeholder="http://localhost:8090/api/muse/sessions/next",
            ).classes("w-full").props("outlined dense clearable")
            session_api_key = ui.input(
                label="X-API-Key",
                value=config.session_api.api_key or "",
                password=True,
                password_toggle_button=True,
            ).classes("w-full").props("outlined dense autocomplete=new-password")
            session_api_count = ui.number(
                label="Số lần gọi mỗi lần nạp",
                value=config.session_api.count,
                min=1, max=50, precision=0,
            ).classes("w-full").props("outlined dense")
            session_api_refresh = ui.number(
                label=f"Tự nạp lại mỗi (phút, 0 = tắt, {MIN_REFRESH_MINUTES}–{MAX_REFRESH_MINUTES})",
                value=config.session_api.refresh_minutes,
                min=0, max=MAX_REFRESH_MINUTES, precision=0,
            ).classes("w-full").props("outlined dense")

        with ui.card().classes("flex-1 min-w-80"):
            ui.label("API tạo video").classes("text-sm font-semibold")
            ui.label(
                "Cho chương trình khác gửi prompt qua HTTP. Cổng riêng, khác cổng giao diện; "
                "mọi request đều phải gửi kèm key (header X-API-Key)."
            ).classes("text-xs text-slate-500 mb-2")
            api_enabled = ui.switch("Bật API", value=config.api.enabled).props("dense")
            api_host = ui.select(
                API_HOSTS,
                value=config.api.host,
                label="Ai được gọi",
                new_value_mode="add-unique",
            ).classes("w-full").props("outlined dense")
            api_port = ui.number(
                label="Cổng", value=config.api.port, min=1, max=65535, precision=0,
            ).classes("w-full").props("outlined dense")
            api_public_url = ui.input(
                label="Địa chỉ public (Cloudflare Tunnel có sẵn trên máy)",
                value=config.api.public_url or "",
                placeholder="https://muse-api.example.com",
            ).classes("w-full").props("outlined dense clearable")
            api_key = ui.input(
                label=f"API key (ít nhất {MIN_API_KEY_LENGTH} ký tự)",
                value=config.api.api_key or "",
                password=True,
                password_toggle_button=True,
            ).classes("w-full").props("outlined dense autocomplete=new-password")
            with ui.row().classes("gap-2"):
                ui.button(
                    "Tạo key mới",
                    icon="key",
                    on_click=lambda: api_key.set_value(secrets.token_urlsafe(32)),
                ).props("outline dense")

                def copy_api_key() -> None:
                    if not api_key.value:
                        ui.notify("Chưa có key", type="warning")
                        return
                    ui.clipboard.write(str(api_key.value))
                    ui.notify("Đã copy key", type="positive")

                ui.button("Copy key", icon="content_copy", on_click=copy_api_key).props(
                    "outline dense"
                )
            ui.label(
                "Đổi key/cổng xong bấm Lưu hoặc Áp dụng tạm. Máy khác gọi vào thì "
                "Windows Firewall có thể hỏi cho phép Python."
            ).classes("text-xs text-slate-500 mt-1")
            api_status = ui.label(context.api_status).classes("text-xs font-mono mt-1")
            ui.timer(2.0, lambda: api_status.set_text(context.api_status))

        with ui.card().classes("flex-1 min-w-80"):
            ui.label("Chế độ Muse").classes("text-sm font-semibold")
            ui.label(
                "Chạy ẩn không hiện cửa sổ; Muse vẫn tự ký request trong engine nền."
            ).classes(
                "text-xs text-slate-500 mb-2"
            )
            client_mode = ui.select(
                {
                    "real": "Chạy ẩn (không hiện cửa sổ)",
                    "browser": "Trình duyệt quan sát / debug",
                    "demo": "Demo / kiểm tra UI",
                },
                value=config.client.mode,
                label="Client",
            ).classes("w-full").props("outlined dense")
            headless = ui.switch(
                "Ẩn cửa sổ ở chế độ debug", value=config.client.headless
            ).props("dense")
            humanize = ui.switch(
                "Tương tác giống người dùng (Cloak humanize)", value=config.client.humanize
            ).props("dense")
            geoip = ui.switch(
                "Khớp múi giờ/ngôn ngữ theo IP thoát (proxy nếu có)",
                value=config.client.geoip,
            ).props("dense")

        with ui.card().classes("flex-1 min-w-80"):
            ui.label("CloakBrowser API key").classes("text-sm font-semibold")
            ui.label(
                "Key được lưu trong kho riêng của CloakBrowser, không ghi vào config.toml."
            ).classes("text-xs text-slate-500 mb-2")
            initial_license = get_license_status()
            cloak_key = ui.input(
                label="API key",
                placeholder="cb_...",
                password=True,
                password_toggle_button=True,
            ).classes("w-full").props("outlined dense autocomplete=new-password")
            license_status = ui.label(
                f"Đã cấu hình {initial_license.masked_key}"
                if initial_license.configured
                else "Chưa cấu hình API key; đang dùng binary miễn phí."
            ).classes("text-xs text-slate-500")

            async def store_cloak_key() -> None:
                try:
                    save_license_key(str(cloak_key.value or ""))
                    cloak_key.value = ""
                    license_status.text = "Đang kiểm tra key với CloakBrowser…"
                    status_result = await asyncio.to_thread(get_license_status, validate=True)
                except CloakLicenseError as exc:
                    license_status.text = f"Không lưu được: {exc}"
                    license_status.classes(replace="text-xs text-red-600")
                    ui.notify(str(exc), type="negative")
                    return

                if status_result.valid is True:
                    message = (
                        f"Key hợp lệ {status_result.masked_key}"
                        f" · gói {status_result.plan or 'không rõ'}"
                    )
                    license_status.classes(replace="text-xs text-green-700")
                    ui.notify("Đã lưu và xác thực Cloak API key", type="positive")
                elif status_result.valid is False:
                    delete_license_key()
                    message = f"Key {status_result.masked_key} không hợp lệ; app không lưu key này"
                    license_status.classes(replace="text-xs text-red-600")
                    ui.notify(message, type="negative")
                else:
                    message = (
                        f"Đã lưu {status_result.masked_key}; chưa thể liên hệ máy chủ để xác thực"
                    )
                    license_status.classes(replace="text-xs text-amber-700")
                    ui.notify(message, type="warning")
                license_status.text = message

            def clear_cloak_key() -> None:
                try:
                    removed = delete_license_key()
                except CloakLicenseError as exc:
                    ui.notify(str(exc), type="negative")
                    return
                current = get_license_status()
                if current.configured:
                    license_status.text = (
                        "Đã xóa key trong file, nhưng biến môi trường vẫn đang cung cấp key."
                    )
                    license_status.classes(replace="text-xs text-amber-700")
                else:
                    license_status.text = "Đã xóa API key; sẽ dùng binary miễn phí."
                    license_status.classes(replace="text-xs text-slate-500")
                ui.notify("Đã xóa Cloak API key" if removed else "Không có key đã lưu")

            async def pull_license_from_sync() -> None:
                license_status.text = "Đang hỏi SyncServer…"
                license_status.classes(replace="text-xs text-slate-500")
                result = await asyncio.to_thread(sync_license_key)
                if result.synced:
                    current = get_license_status()
                    license_status.text = f"{result.detail} ({current.masked_key})"
                    license_status.classes(replace="text-xs text-green-700")
                    ui.notify("Đã lấy license Pro từ SyncServer", type="positive")
                    return
                license_status.text = f"Không lấy được từ sync: {result.detail}"
                license_status.classes(replace="text-xs text-amber-700")
                ui.notify(result.detail, type="warning")

            with ui.row().classes("gap-2"):
                ui.button("Lưu và kiểm tra key", icon="key").on_click(store_cloak_key)
                ui.button("Lấy từ SyncServer", icon="cloud_download").on_click(
                    pull_license_from_sync
                ).props("outline")
                ui.button("Xóa key", icon="delete", on_click=clear_cloak_key).props(
                    "outline color=negative"
                )

    with ui.card().classes("w-full mt-3"):
        ui.label("Tài khoản đăng nhập").classes("text-sm font-semibold")
        public = f" ({config.ui.public_url})" if config.ui.public_url else ""
        ui.label(
            "Ai mở giao diện cũng phải đăng nhập, cả trên máy này lẫn qua tên miền public"
            f"{public}. Đổi mật khẩu hoặc xoá tài khoản thì người đó bị đăng xuất."
        ).classes("text-xs text-slate-500")
        me = request_user(getattr(ui.context.client, "request", None))

        with ui.dialog() as password_dialog, ui.card().classes("min-w-80"):
            password_title = ui.label("").classes("text-sm font-semibold")
            dialog_password = ui.input(
                label=f"Mật khẩu mới (ít nhất {MIN_PASSWORD_LENGTH} ký tự)",
                password=True,
                password_toggle_button=True,
            ).classes("w-full").props("outlined dense autocomplete=new-password")
            dialog_confirm = ui.input(label="Nhập lại mật khẩu", password=True).classes(
                "w-full"
            ).props("outlined dense autocomplete=new-password")
            with ui.row().classes("w-full justify-end gap-2"):
                ui.button("Huỷ", on_click=lambda: password_dialog.submit(False)).props("flat")
                ui.button("Lưu", icon="save", on_click=lambda: password_dialog.submit(True))

        with ui.dialog() as delete_dialog, ui.card():
            delete_label = ui.label("").classes("text-sm")
            with ui.row().classes("w-full justify-end gap-2"):
                ui.button("Huỷ", on_click=lambda: delete_dialog.submit(False)).props("flat")
                ui.button(
                    "Xoá", icon="delete", on_click=lambda: delete_dialog.submit(True)
                ).props("color=negative")

        async def new_password_hash(password: str, confirm: str) -> str:
            check_password(password)
            if password != confirm:
                raise UserError("Hai lần nhập mật khẩu không khớp")
            return await run.io_bound(hash_password, password)

        async def change_password(username: str) -> None:
            password_title.text = f"Đổi mật khẩu: {username}"
            dialog_password.value = dialog_confirm.value = ""
            if not await password_dialog:
                return
            try:
                hashed = await new_password_hash(
                    str(dialog_password.value or ""), str(dialog_confirm.value or "")
                )
                await run.io_bound(context.users.set_password, username, hashed)
            except UserError as exc:
                ui.notify(str(exc), type="warning")
                return
            except Exception as exc:  # noqa: BLE001 - lỗi database báo ra, không sập trang
                ui.notify(f"Không lưu được ({type(exc).__name__})", type="negative")
                return
            finally:
                dialog_password.value = dialog_confirm.value = ""
            note = "; bạn sẽ phải đăng nhập lại" if username == me else ""
            ui.notify(f"Đã đổi mật khẩu {username}{note}", type="positive")

        async def delete_user(username: str) -> None:
            delete_label.text = f"Xoá tài khoản {username}? Người này bị đăng xuất ngay."
            if not await delete_dialog:
                return
            try:
                await run.io_bound(context.users.delete, username)
            except UserError as exc:
                ui.notify(str(exc), type="warning")
                return
            except Exception as exc:  # noqa: BLE001
                ui.notify(f"Không xoá được ({type(exc).__name__})", type="negative")
                return
            user_list.refresh()
            ui.notify(f"Đã xoá tài khoản {username}", type="positive")

        @ui.refreshable
        def user_list() -> None:
            users = context.users.list()
            for user in users:
                with ui.row().classes("w-full items-center gap-2"):
                    ui.icon("person").classes("text-slate-500")
                    ui.label(user.username + (" (bạn)" if user.username == me else "")).classes(
                        "text-sm font-mono min-w-40"
                    )
                    ui.label(f"tạo {user.created_at.astimezone():%d/%m/%Y}").classes(
                        "text-xs text-slate-500"
                    )
                    ui.button(
                        "Đổi mật khẩu",
                        icon="password",
                        on_click=lambda name=user.username: change_password(name),
                    ).props("flat dense")
                    remove = ui.button(
                        "Xoá",
                        icon="delete",
                        on_click=lambda name=user.username: delete_user(name),
                    ).props("flat dense color=negative")
                    if user.username == me or len(users) == 1:
                        remove.disable()

        user_list()

        with ui.row().classes("w-full gap-2 items-end mt-2"):
            new_username = ui.input(label="Tên đăng nhập mới").classes("flex-1 min-w-40").props(
                "outlined dense autocomplete=off"
            )
            new_password = ui.input(
                label=f"Mật khẩu (ít nhất {MIN_PASSWORD_LENGTH} ký tự)",
                password=True,
                password_toggle_button=True,
            ).classes("flex-1 min-w-40").props("outlined dense autocomplete=new-password")
            confirm_password = ui.input(label="Nhập lại mật khẩu", password=True).classes(
                "flex-1 min-w-40"
            ).props("outlined dense autocomplete=new-password")

        async def add_user() -> None:
            try:
                username = normalize_username(str(new_username.value or ""))
                hashed = await new_password_hash(
                    str(new_password.value or ""), str(confirm_password.value or "")
                )
                await run.io_bound(context.users.create, username, hashed)
            except UserError as exc:
                ui.notify(str(exc), type="warning")
                return
            except Exception as exc:  # noqa: BLE001
                ui.notify(f"Không lưu được ({type(exc).__name__})", type="negative")
                return
            new_username.value = new_password.value = confirm_password.value = ""
            user_list.refresh()
            ui.notify(f"Đã thêm tài khoản {username}", type="positive")

        ui.button("Thêm tài khoản", icon="person_add", on_click=add_user).props("dense")

    with ui.card().classes("w-full mt-3"):
        ui.label("Thư mục").classes("text-sm font-semibold")
        ui.label(f"Session: {config.sessions_dir}").classes("text-xs font-mono text-slate-600")
        ui.label(f"Video ra: {config.output_dir}").classes("text-xs font-mono text-slate-600")
        ui.label("Đổi đường dẫn thì sửa trực tiếp trong config.toml.").classes(
            "text-xs text-slate-500"
        )

    status = ui.label("").classes("text-sm mt-2")

    def collect() -> Config:
        """Dựng Config mới — mọi validate nằm trong __post_init__ của các dataclass."""
        return replace(
            context.config,
            base_url=str(base_url.value or "").rstrip("/"),
            quota=QuotaPolicy(
                per_day=int(per_day.value),
                reset_hour=int(reset_hour.value),
                timezone=str(timezone.value),
            ),
            runner=RunnerConfig(
                concurrency=int(concurrency.value),
                poll_interval=float(poll_interval.value),
                poll_timeout=float(poll_timeout.value),
                max_retries=int(max_retries.value),
                per_account=context.config.runner.per_account,
            ),
            network=NetworkConfig(
                proxy=str(proxy.value).strip() or None,
                timeout=float(timeout.value),
                verify_tls=bool(verify_tls.value),
            ),
            client=ClientConfig(
                mode=str(client_mode.value),
                headless=bool(headless.value),
                humanize=bool(humanize.value),
                geoip=bool(geoip.value),
            ),
            session_api=replace(
                context.config.session_api,
                url=str(session_api_url.value or "").strip() or None,
                api_key=str(session_api_key.value or "").strip() or None,
                count=int(session_api_count.value or 1),
                refresh_minutes=int(session_api_refresh.value or 0),
            ),
            api=ApiConfig(
                enabled=bool(api_enabled.value),
                host=str(api_host.value or "").strip(),
                port=int(api_port.value or 0),
                api_key=str(api_key.value or "").strip() or None,
                public_url=str(api_public_url.value or "").strip() or None,
            ),
        )

    def apply(save_to_disk: bool) -> None:
        try:
            updated = collect()
        except (ConfigError, ValueError, TypeError) as exc:
            status.text = f"Không hợp lệ: {exc}"
            status.classes(replace="text-sm mt-2 text-red-600")
            ui.notify(str(exc), type="negative")
            return

        context.config = updated
        # Đổi policy tại chỗ để không mất số đã dùng trong ngày.
        if context.pool is not None:
            context.pool.set_policy(updated.quota)

        if save_to_disk:
            try:
                save_config(updated, context.config_path)
            except (ConfigError, OSError) as exc:
                status.text = f"Không lưu được: {exc}"
                status.classes(replace="text-sm mt-2 text-red-600")
                ui.notify(str(exc), type="negative")
                return
            message = f"Đã lưu vào {context.config_path.name}"
        else:
            message = "Đã áp dụng cho phiên này (chưa lưu file)"

        status.text = message
        status.classes(replace="text-sm mt-2 text-green-700")
        ui.notify(message, type="positive")
        context.notify()

    with ui.row().classes("gap-2 mt-1"):
        ui.button("Lưu vào config.toml", icon="save").props("color=primary").on_click(
            lambda: apply(save_to_disk=True)
        )
        ui.button("Áp dụng tạm", icon="bolt").props("outline").on_click(
            lambda: apply(save_to_disk=False)
        )
