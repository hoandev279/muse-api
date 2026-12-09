"""Điểm vào cho bản .exe — xem packaging/README.md để biết cách build."""

from __future__ import annotations

import multiprocessing
import sys
from pathlib import Path

if not getattr(sys, "frozen", False):
    # Chạy thử script này từ mã nguồn vẫn phải thấy gói muse trong src/.
    sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "src"))

# Như run_ui.py: orjson làm Python chết hẳn (0xc0000005) khi NiceGUI mã hoá dữ liệu
# giao diện; chặn import để NiceGUI dùng module json chuẩn.
sys.modules["orjson"] = None  # type: ignore[assignment]

from muse.ui.app import main  # noqa: E402

if __name__ in {"__main__", "__mp_main__"}:
    # PyInstaller: thiếu dòng này thì tiến trình con của uvicorn khởi động lại
    # toàn bộ .exe và app tự nhân bản vô hạn.
    multiprocessing.freeze_support()
    main()
