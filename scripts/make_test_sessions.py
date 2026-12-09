"""Sinh file session giả để đo tải đường nạp thật.

KHÔNG phải cookie thật — chỉ để kiểm tra UI và loader chịu được vài nghìn file.

    python scripts/make_test_sessions.py 1000
"""

from __future__ import annotations

import json
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
DEFAULT_COUNT = 1000
FUTURE_EPOCH = 4102444800.0  # 2100-01-01


def make_payload(index: int) -> dict:
    email = f"loadtest{index:04d}@b-media.vn"
    return {
        "schema_version": 1,
        "exported_at": "2026-09-01T00:00:00Z",
        "origin": "https://muse.ai",
        "domain": "muse.ai",
        "account": email,
        "cookie_header": f"sid=fake-{index}; csrf=fake-{index}",
        "cookies": [
            {
                "name": "sid",
                "value": f"fake-session-{index}",
                "domain": ".muse.ai",
                "path": "/",
                "secure": True,
                "httpOnly": True,
                "expirationDate": FUTURE_EPOCH,
            }
        ],
        "localStorage": {"profile": json.dumps({"email": email})},
        "sessionStorage": {},
    }


def main() -> None:
    count = int(sys.argv[1]) if len(sys.argv) > 1 else DEFAULT_COUNT
    target = ROOT / "sessions"
    target.mkdir(parents=True, exist_ok=True)

    for index in range(1, count + 1):
        path = target / f"loadtest{index:04d}.json"
        path.write_text(json.dumps(make_payload(index)), encoding="utf-8")

    print(f"Da tao {count} file session tai {target}")


if __name__ == "__main__":
    main()
