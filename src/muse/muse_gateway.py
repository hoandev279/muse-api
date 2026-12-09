"""Gọi thẳng gateway RPC nội bộ của trang muse.ai, không đi qua giao diện chat.

Trang muse.ai đã đăng nhập giữ một kết nối tới máy ảo Muse của account:
`window.__hatchEarlyGatewayRuntimeState.activeRuntime.getSnapshot()` có
`sendRequest(method, params)`. Các RPC dùng ở đây (theo project Muse-AI-API, 2026-10-29):

- `chat.stream {message | items, session_id, timezone}`: gửi tin vào đoạn chat `session_id`;
  `session_id` mới = đoạn chat mới (`muse.ai/thread/<session_id>`). Ảnh tham chiếu đi kèm
  trong `items` dạng base64, chữ là item `{"type": "text"}` cuối cùng.
- `sessions.list {}`: `{sessions: [{session_id, status, ...}]}`; `"running"` = agent đang làm.
- `chat.history {session_id, limit}`: `{chat_events: [...]}`; kết quả là event assistant
  `delta.presentation`, file nằm ở `payload.data.videos/images[].path` (`sandbox://...`).
- `fs.raw {path}`: Blob của file trong máy ảo (không có URL tải nào khác).
- `chat.cancel {session_id}`: dừng agent.

So với lái giao diện: không gõ/dán/bấm, không đọc DOM — Muse đổi nút bấm hay thẻ video
cũng không ảnh hưởng. Trang chỉ cần mở để có kết nối đã xác thực tới máy ảo.
"""

from __future__ import annotations

import base64
import json
from collections.abc import Sequence
from dataclasses import dataclass
from pathlib import Path
from typing import Any

SANDBOX_PREFIX = "sandbox://"
HISTORY_LIMIT = 50
# Đọc file từ trang về theo từng mảnh: một lần evaluate trả cả video 15MB (base64 ~20MB) dễ nghẽn.
RAW_SLICE_BYTES = 2 * 1024 * 1024
RUNNING_STATUS = "running"
# Lỗi ném ra TRƯỚC khi gọi sendRequest: tin chắc chắn chưa đi.
NOT_READY_ERROR = "gateway Muse chưa sẵn sàng"
REFERENCE_MIME = {
    ".jpg": "image/jpeg",
    ".jpeg": "image/jpeg",
    ".png": "image/png",
    ".webp": "image/webp",
}

_SNAPSHOT_JS = """
  const st = window.__hatchEarlyGatewayRuntimeState;
  const rt = st && st.activeRuntime;
  let snap = null;
  try { snap = rt && typeof rt.getSnapshot === 'function' ? rt.getSnapshot() : null; } catch (e) {}
"""

STATE_JS = (
    "() => {"
    + _SNAPSHOT_JS
    + """
  return {
    url: location.href,
    gateway: !!(snap && typeof snap.sendRequest === 'function'),
    connected: !!(snap && snap.isConnected),
    state: snap && snap.connectionState != null ? String(snap.connectionState) : null,
    timezone: Intl.DateTimeFormat().resolvedOptions().timeZone || 'UTC',
  };
}"""
)

# /api/session: 401/403 = cookie không còn đăng nhập; còn lại là máy ảo đang thức/ngủ.
AUTH_JS = """async () => {
  try {
    const res = await fetch('/api/session', { credentials: 'include' });
    let body = {};
    try { body = await res.json(); } catch (e) {}
    return { http: res.status, vm: body.vm_state || null };
  } catch (err) {
    return { http: 0, vm: null, error: String(err) };
  }
}"""

_REQUIRE_GATEWAY_JS = (
    "  if (!snap || typeof snap.sendRequest !== 'function') throw new Error("
    + json.dumps(NOT_READY_ERROR, ensure_ascii=False)
    + ");\n"
)

RPC_JS = (
    "async ([method, params]) => {"
    + _SNAPSHOT_JS
    + _REQUIRE_GATEWAY_JS
    + """
  const res = await snap.sendRequest(method, params);
  return res === undefined ? null : JSON.parse(JSON.stringify(res));
}"""
)

# fs.raw trả Blob: giữ trong trang (window.__museRaw), Python đọc từng mảnh rồi đóng.
RAW_OPEN_JS = (
    "async (path) => {"
    + _SNAPSHOT_JS
    + _REQUIRE_GATEWAY_JS
    + """
  const res = await snap.sendRequest('fs.raw', { path });
  let blob = res instanceof Blob ? res : (res && res.data instanceof Blob ? res.data : null);
  if (!blob && res && typeof res.blob === 'function') blob = await res.blob();
  if (!blob) throw new Error('fs.raw không trả về file');
  const store = (window.__museRaw = window.__museRaw || { next: 0, files: new Map() });
  const id = ++store.next;
  store.files.set(id, { blob, bytes: new Uint8Array(await blob.arrayBuffer()) });
  return { id, size: store.files.get(id).bytes.length, type: blob.type || '' };
}"""
)

RAW_SLICE_JS = """([id, offset, length]) => {
  const item = window.__museRaw && window.__museRaw.files.get(id);
  if (!item) throw new Error('mất bộ đệm file trong trang');
  const part = item.bytes.subarray(offset, offset + length);
  let text = '';
  for (let i = 0; i < part.length; i += 0x8000) text += String.fromCharCode.apply(null, part.subarray(i, i + 0x8000));
  return btoa(text);
}"""

RAW_CLOSE_JS = """(id) => { if (window.__museRaw) window.__museRaw.files.delete(id); return true; }"""

# Ảnh xem trước của video: giải mã khung hình ngay trong trang (trình duyệt đọc được mp4 của
# Muse), vẽ ra canvas PNG, cất như một file đã mở để đọc theo mảnh.
VIDEO_FRAME_JS = """async (id) => {
  const store = window.__museRaw;
  const item = store && store.files.get(id);
  if (!item) throw new Error('mất bộ đệm file trong trang');
  const blob = item.blob.type ? item.blob : new Blob([item.bytes], { type: 'video/mp4' });
  const url = URL.createObjectURL(blob);
  try {
    const video = document.createElement('video');
    video.muted = true;
    video.preload = 'auto';
    video.src = url;
    await new Promise((ok, bad) => {
      video.onloadeddata = ok;
      video.onerror = () => bad(new Error('trình duyệt không giải mã được video'));
      setTimeout(() => bad(new Error('quá hạn giải mã video')), 20000);
    });
    await new Promise((ok) => {
      video.onseeked = ok;
      video.currentTime = Math.min(0.5, (video.duration || 1) / 2);
      setTimeout(ok, 5000);
    });
    const canvas = document.createElement('canvas');
    canvas.width = video.videoWidth;
    canvas.height = video.videoHeight;
    canvas.getContext('2d').drawImage(video, 0, 0);
    const png = await new Promise((ok) => canvas.toBlob(ok, 'image/png'));
    if (!png) throw new Error('không vẽ được khung hình video');
    const pid = ++store.next;
    store.files.set(pid, { blob: png, bytes: new Uint8Array(await png.arrayBuffer()) });
    return { id: pid, size: store.files.get(pid).bytes.length };
  } finally {
    URL.revokeObjectURL(url);
  }
}"""


@dataclass(frozen=True)
class GatewayMedia:
    kind: str  # "video" | "image"
    path: str  # đường dẫn trong máy ảo, đã bỏ "sandbox://"
    mime: str = ""
    size: int | None = None

    @property
    def suffix(self) -> str:
        return Path(self.path).suffix.lower()


@dataclass(frozen=True)
class GatewayHistory:
    media: tuple[GatewayMedia, ...] = ()
    texts: tuple[str, ...] = ()
    # Chẩn đoán: số sự kiện đọc được, số delta.presentation, số file Muse báo "missing".
    events: int = 0
    presentations: int = 0
    pending: int = 0

    @property
    def videos(self) -> tuple[GatewayMedia, ...]:
        return tuple(m for m in self.media if m.kind == "video")

    @property
    def images(self) -> tuple[GatewayMedia, ...]:
        return tuple(m for m in self.media if m.kind == "image")

    @property
    def last_text(self) -> str:
        return self.texts[-1] if self.texts else ""


def sandbox_path(path: str) -> str:
    return path[len(SANDBOX_PREFIX):] if path.startswith(SANDBOX_PREFIX) else path


def parse_history(raw: Any, *, max_text: int = 1500) -> GatewayHistory:
    """Kết quả (theo thứ tự) và các câu trả lời chữ của agent trong một đoạn chat."""
    events = raw.get("chat_events") if isinstance(raw, dict) else None
    media: list[GatewayMedia] = []
    texts: list[str] = []
    presentations = pending = 0
    for event in events if isinstance(events, list) else []:
        if not isinstance(event, dict) or event.get("role") != "assistant":
            continue
        if event.get("event_name") == "delta.presentation":
            presentations += 1
            payload = event.get("payload") if isinstance(event.get("payload"), dict) else {}
            data = payload.get("data") if isinstance(payload.get("data"), dict) else {}
            for kind, key in (("image", "images"), ("video", "videos")):
                items = data.get(key)
                for item in items if isinstance(items, list) else []:
                    if not isinstance(item, dict):
                        continue
                    if item.get("missing") or not item.get("path"):
                        pending += 1  # Muse đã báo có file nhưng file chưa sẵn trong máy ảo
                        continue
                    size = item.get("byte_len")
                    media.append(
                        GatewayMedia(
                            kind=kind,
                            path=sandbox_path(str(item["path"])),
                            mime=str(item.get("mime") or ""),
                            size=size if isinstance(size, int) else None,
                        )
                    )
        elif isinstance(event.get("display_text"), str) and event["display_text"].strip():
            texts.append(" ".join(event["display_text"].split())[:max_text])
    return GatewayHistory(
        media=tuple(media), texts=tuple(texts),
        events=len(events) if isinstance(events, list) else 0,
        presentations=presentations, pending=pending,
    )


def session_status(raw: Any, session_id: str) -> str | None:
    """Trạng thái của đoạn chat trong `sessions.list`; None khi chưa thấy nó."""
    sessions = raw.get("sessions") if isinstance(raw, dict) else None
    for item in sessions if isinstance(sessions, list) else []:
        if isinstance(item, dict) and item.get("session_id") == session_id:
            status = item.get("status")
            return str(status) if status is not None else None
    return None


def reference_filename(path: Path, mention: str | None) -> str:
    """Tên file gửi Muse: theo alias (`@wren1` -> `wren1.png`) để agent khớp chữ trong prompt."""
    stem = (mention or "").strip().lstrip("@")
    safe = "".join(ch for ch in stem if ch.isalnum() or ch in "-_")
    return f"{safe}{path.suffix.lower()}" if safe else path.name


def stream_params(
    text: str,
    references: Sequence[str | Path],
    session_id: str,
    timezone: str,
    *,
    mentions: Sequence[str] = (),
) -> dict[str, object]:
    """Tham số `chat.stream`: chỉ chữ thì `message`; có ảnh thì `items` (ảnh trước, chữ sau)."""
    if not references:
        return {"message": text, "session_id": session_id, "timezone": timezone}
    items: list[dict[str, str]] = []
    for index, reference in enumerate(references):
        path = Path(reference)
        mention = mentions[index] if index < len(mentions) else None
        items.append(
            {
                "type": "image",
                "mime_type": REFERENCE_MIME.get(path.suffix.lower(), "image/jpeg"),
                "data_base64": base64.b64encode(path.read_bytes()).decode("ascii"),
                "filename": reference_filename(path, mention),
            }
        )
    items.append({"type": "text", "text": text})
    return {"items": items, "session_id": session_id, "timezone": timezone}
