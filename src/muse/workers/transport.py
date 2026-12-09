"""Một kết nối gửi/nhận object JSON: WebSocket thật ở hai đầu, hoặc cặp trong bộ nhớ khi test."""

from __future__ import annotations

import asyncio
import json
from typing import Any, Protocol


class TransportClosed(Exception):
    """Kết nối đã đóng (bên kia ngắt, mất mạng, hoặc gửi dữ liệu hỏng)."""


class Transport(Protocol):
    async def send(self, message: dict[str, Any]) -> None: ...

    async def receive(self) -> dict[str, Any]: ...

    async def close(self, code: int = 1000, reason: str = "") -> None: ...


def encode(message: dict[str, Any]) -> str:
    return json.dumps(message, ensure_ascii=False, separators=(",", ":"))


def decode(text: str | bytes) -> dict[str, Any]:
    try:
        message = json.loads(text)
    except (TypeError, ValueError) as exc:
        raise TransportClosed("tin nhắn không phải JSON") from exc
    if not isinstance(message, dict) or not isinstance(message.get("type"), str):
        raise TransportClosed("tin nhắn thiếu type")
    return message


class MemoryTransport:
    """Một đầu của cặp kết nối trong bộ nhớ (test, không cần mạng)."""

    _CLOSED = object()

    def __init__(self) -> None:
        self._inbox: asyncio.Queue[object] = asyncio.Queue()
        self.peer: MemoryTransport | None = None
        self.closed = False

    @classmethod
    def pair(cls) -> tuple[MemoryTransport, MemoryTransport]:
        left, right = cls(), cls()
        left.peer, right.peer = right, left
        return left, right

    async def send(self, message: dict[str, Any]) -> None:
        if self.closed or self.peer is None or self.peer.closed:
            raise TransportClosed("đã đóng")
        # Đi qua JSON như WebSocket thật: bắt lỗi kiểu dữ liệu không gửi được.
        self.peer._inbox.put_nowait(encode(message))

    async def receive(self) -> dict[str, Any]:
        if self.closed:
            raise TransportClosed("đã đóng")
        item = await self._inbox.get()
        if item is self._CLOSED:
            self.closed = True
            raise TransportClosed("bên kia đã đóng")
        return decode(item)  # type: ignore[arg-type]

    async def close(self, code: int = 1000, reason: str = "") -> None:
        if self.closed:
            return
        self.closed = True
        self._inbox.put_nowait(self._CLOSED)
        if self.peer is not None and not self.peer.closed:
            self.peer._inbox.put_nowait(self._CLOSED)


class StarletteTransport:
    """Đầu máy chủ: WebSocket của FastAPI/Starlette."""

    def __init__(self, websocket: Any) -> None:
        self._websocket = websocket
        self._send_lock = asyncio.Lock()

    async def send(self, message: dict[str, Any]) -> None:
        async with self._send_lock:
            try:
                await self._websocket.send_text(encode(message))
            except Exception as exc:  # noqa: BLE001 - mọi lỗi gửi đều là mất kết nối
                raise TransportClosed(str(exc)) from exc

    async def receive(self) -> dict[str, Any]:
        try:
            text = await self._websocket.receive_text()
        except Exception as exc:  # noqa: BLE001 - WebSocketDisconnect, RuntimeError sau khi đóng
            raise TransportClosed(str(exc)) from exc
        return decode(text)

    async def close(self, code: int = 1000, reason: str = "") -> None:
        try:
            await self._websocket.close(code=code, reason=reason[:120])
        except Exception:  # noqa: BLE001 - đã đóng rồi
            pass


class WebsocketsTransport:
    """Đầu máy worker: kết nối của thư viện websockets."""

    def __init__(self, connection: Any) -> None:
        self._connection = connection
        self._send_lock = asyncio.Lock()

    async def send(self, message: dict[str, Any]) -> None:
        async with self._send_lock:
            try:
                await self._connection.send(encode(message))
            except Exception as exc:  # noqa: BLE001
                raise TransportClosed(str(exc)) from exc

    async def receive(self) -> dict[str, Any]:
        try:
            text = await self._connection.recv()
        except Exception as exc:  # noqa: BLE001 - ConnectionClosed và lỗi mạng
            raise TransportClosed(str(exc)) from exc
        return decode(text)

    async def close(self, code: int = 1000, reason: str = "") -> None:
        try:
            await self._connection.close(code=code, reason=reason[:120])
        except Exception:  # noqa: BLE001
            pass
