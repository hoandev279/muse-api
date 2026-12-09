"""Khởi động dashboard: python run_ui.py"""

from __future__ import annotations

import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).parent / "src"))

# orjson 3.12.0 trên máy này làm Python chết hẳn (access violation 0xc0000005, cùng
# offset 0xcbb9) khi NiceGUI mã hoá dữ liệu giao diện, cứ 1–1,5 giờ một lần. Chặn
# import để NiceGUI tự dùng module json chuẩn (chậm hơn chút, không thể sập tiến trình).
sys.modules["orjson"] = None  # type: ignore[assignment]

import os  # noqa: E402

# Giao diện React (web/dist). MUSE_UI=nicegui: chạy giao diện NiceGUI cũ để quay lại khi cần.
if os.environ.get("MUSE_UI", "").strip().lower() == "nicegui":
    from muse.ui.app import main  # noqa: E402
else:
    from muse.web.server import main  # noqa: E402

if __name__ in {"__main__", "__mp_main__"}:
    main()
