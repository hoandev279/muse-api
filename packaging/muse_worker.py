"""Điểm vào cho MuseWorker.exe — xem packaging/README.md, mục "MuseWorker".

Chạy thử từ mã nguồn: python packaging/muse_worker.py (thư mục hiện tại là nơi
giữ worker.toml, worker_identity.json và MuseWorker.log).
"""

from __future__ import annotations

import multiprocessing
import sys
from pathlib import Path

if not getattr(sys, "frozen", False):
    sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "src"))

from muse.workers.agent import main  # noqa: E402

if __name__ == "__main__":
    multiprocessing.freeze_support()
    main()
