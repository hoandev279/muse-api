"""Store and validate CloakBrowser license keys without exposing them in app config."""

from __future__ import annotations

import os
from dataclasses import dataclass
from pathlib import Path
from uuid import uuid4


class CloakLicenseError(ValueError):
    """The provided key or local CloakBrowser key store is invalid."""


@dataclass(frozen=True)
class CloakLicenseStatus:
    configured: bool
    source: str
    masked_key: str = ""
    valid: bool | None = None
    plan: str | None = None
    expires: str | None = None


def _license_module():
    try:
        import cloakbrowser.license as license_module
    except ImportError as exc:
        raise CloakLicenseError("chưa cài dependency cloakbrowser") from exc
    return license_module


def license_key_path() -> Path:
    return Path(_license_module().get_cache_dir()) / "license.key"


def _mask_key(key: str) -> str:
    suffix = key[-4:] if len(key) >= 4 else key
    return f"••••{suffix}"


def get_license_status(*, validate: bool = False) -> CloakLicenseStatus:
    module = _license_module()
    key, source = module._resolve_license_key_with_source()
    if not key:
        return CloakLicenseStatus(configured=False, source="none")
    if not validate:
        return CloakLicenseStatus(
            configured=True,
            source=source,
            masked_key=_mask_key(key),
        )

    info = module.validate_license(key)
    return CloakLicenseStatus(
        configured=True,
        source=source,
        masked_key=_mask_key(key),
        valid=info.valid if info is not None else None,
        plan=info.plan if info is not None else None,
        expires=info.expires if info is not None else None,
    )


def current_license_key() -> str | None:
    """Key CloakBrowser đang dùng trên máy này (None nếu chưa có hoặc chưa cài cloakbrowser)."""
    try:
        key, _source = _license_module()._resolve_license_key_with_source()
    except (CloakLicenseError, OSError):
        return None
    return key or None


def save_license_key(key: str) -> Path:
    normalized = key.strip()
    if not normalized.startswith("cb_") or len(normalized) < 8:
        raise CloakLicenseError("Cloak API key phải bắt đầu bằng 'cb_'")
    if any(character.isspace() for character in normalized):
        raise CloakLicenseError("Cloak API key không được chứa khoảng trắng")

    path = license_key_path()
    path.parent.mkdir(parents=True, exist_ok=True)
    temp = path.parent / f".{path.name}.{uuid4().hex}.tmp"
    try:
        temp.write_text(normalized + "\n", encoding="utf-8")
        try:
            os.chmod(temp, 0o600)
        except OSError:
            pass
        os.replace(temp, path)
    except OSError as exc:
        temp.unlink(missing_ok=True)
        raise CloakLicenseError(f"không lưu được Cloak API key: {exc}") from exc
    return path


def delete_license_key() -> bool:
    path = license_key_path()
    try:
        path.unlink()
    except FileNotFoundError:
        return False
    except OSError as exc:
        raise CloakLicenseError(f"không xóa được Cloak API key: {exc}") from exc
    return True
