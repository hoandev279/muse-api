from __future__ import annotations

from types import SimpleNamespace

import pytest

from muse.ui.uploads import UploadValidationError, read_upload, read_uploaded_file


class FakeUpload:
    def __init__(self, name: str, content: bytes, reported_size: int | None = None) -> None:
        self.name = name
        self._content = content
        self._reported_size = len(content) if reported_size is None else reported_size
        self.was_read = False

    def size(self) -> int:
        return self._reported_size

    async def read(self) -> bytes:
        self.was_read = True
        return self._content


@pytest.mark.asyncio
async def test_read_upload_uses_nicegui_3_file_api_and_sanitises_name() -> None:
    upload = FakeUpload(r"C:\fakepath\prompts.csv", b"prompt\nhello")

    result = await read_upload(
        SimpleNamespace(file=upload),
        allowed_suffixes=frozenset({".txt", ".csv"}),
        max_bytes=1024,
    )

    assert result.name == "prompts.csv"
    assert result.content == b"prompt\nhello"
    assert upload.was_read is True


@pytest.mark.asyncio
async def test_read_upload_rejects_large_file_before_reading() -> None:
    upload = FakeUpload("session.zip", b"small", reported_size=2048)

    with pytest.raises(UploadValidationError, match="vượt mức"):
        await read_upload(
            SimpleNamespace(file=upload),
            allowed_suffixes=frozenset({".zip"}),
            max_bytes=1024,
        )

    assert upload.was_read is False


@pytest.mark.asyncio
async def test_read_upload_rejects_disallowed_extension() -> None:
    upload = FakeUpload("session.exe", b"payload")

    with pytest.raises(UploadValidationError, match="không được hỗ trợ"):
        await read_upload(
            SimpleNamespace(file=upload),
            allowed_suffixes=frozenset({".json", ".zip"}),
            max_bytes=1024,
        )


@pytest.mark.asyncio
async def test_read_upload_checks_actual_size_after_reading() -> None:
    upload = FakeUpload("prompts.txt", b"x" * 2048, reported_size=10)

    with pytest.raises(UploadValidationError, match="vượt mức"):
        await read_upload(
            SimpleNamespace(file=upload),
            allowed_suffixes=frozenset({".txt"}),
            max_bytes=1024,
        )


@pytest.mark.asyncio
async def test_read_uploaded_file_supports_multi_upload_items() -> None:
    upload = FakeUpload("reference.webp", b"RIFF1234WEBPpayload")

    result = await read_uploaded_file(
        upload,
        allowed_suffixes=frozenset({".webp"}),
        max_bytes=1024,
    )

    assert result.name == "reference.webp"
    assert result.content.endswith(b"payload")
