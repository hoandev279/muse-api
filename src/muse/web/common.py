"""Tiện ích dùng chung cho các route JSON của giao diện React."""

from __future__ import annotations

import asyncio
from collections.abc import Callable
from typing import Any, TypeVar

from fastapi import HTTPException, Request

from muse.ui.auth import request_user

T = TypeVar("T")


def fail(status: int, message: str) -> HTTPException:
    """Lỗi hiện thẳng cho người dùng (React đọc trường detail)."""
    return HTTPException(status_code=status, detail=message)


async def in_thread(function: Callable[..., T], *args: Any, **kwargs: Any) -> T:
    """Việc chạm đĩa / database: chạy ngoài event loop để server không khựng."""
    return await asyncio.to_thread(function, *args, **kwargs)


def username(request: Request) -> str:
    user = request_user(request)
    if not user:
        raise fail(401, "Chưa đăng nhập")
    return user
