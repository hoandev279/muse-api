from __future__ import annotations

from pathlib import Path

import pytest

import muse.cloak_license as cloak_license


class FakeLicenseInfo:
    valid = True
    plan = "free"
    expires = None


class FakeLicenseModule:
    def __init__(self, cache_dir: Path) -> None:
        self.cache_dir = cache_dir

    def get_cache_dir(self) -> Path:
        return self.cache_dir

    def _resolve_license_key_with_source(self):
        path = self.cache_dir / "license.key"
        if not path.exists():
            return None, "none"
        return path.read_text(encoding="utf-8").strip(), "default_file"

    def validate_license(self, key: str) -> FakeLicenseInfo:
        assert key == "cb_valid-test-key"
        return FakeLicenseInfo()


def test_license_key_roundtrip_masks_secret(tmp_path: Path, monkeypatch) -> None:
    module = FakeLicenseModule(tmp_path / ".cloakbrowser")
    monkeypatch.setattr(cloak_license, "_license_module", lambda: module)

    saved = cloak_license.save_license_key(" cb_valid-test-key \n")
    status = cloak_license.get_license_status(validate=True)

    assert saved == module.cache_dir / "license.key"
    assert saved.read_text(encoding="utf-8") == "cb_valid-test-key\n"
    assert status.configured is True
    assert status.valid is True
    assert status.plan == "free"
    assert status.masked_key == "••••-key"
    assert "valid-test" not in status.masked_key
    assert cloak_license.delete_license_key() is True
    assert cloak_license.delete_license_key() is False


@pytest.mark.parametrize("key", ["", "not-a-key", "cb_1", "cb_bad key"])
def test_invalid_license_key_is_not_written(
    key: str, tmp_path: Path, monkeypatch
) -> None:
    module = FakeLicenseModule(tmp_path / ".cloakbrowser")
    monkeypatch.setattr(cloak_license, "_license_module", lambda: module)

    with pytest.raises(cloak_license.CloakLicenseError):
        cloak_license.save_license_key(key)

    assert not (module.cache_dir / "license.key").exists()
