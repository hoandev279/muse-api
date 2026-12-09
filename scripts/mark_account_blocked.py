"""Mark a locally persisted account blocked after a confirmed Muse risk response."""

from __future__ import annotations

import argparse
import asyncio
import sys
from datetime import UTC, datetime
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "src"))

from muse.accounts import AccountPool
from muse.config import load_config
from muse.errors import Outcome
from muse.storage import open_storage


async def _mark(account: str, detail: str) -> None:
    config = load_config(ROOT / "config.toml")
    storage = open_storage(config, ROOT)
    sessions, _ = storage.load_sessions()
    session = next((item for item in sessions if item.account == account), None)
    if session is None:
        raise SystemExit(f"không tìm thấy account {account}")
    pool = AccountPool(
        (session,),
        config.quota,
        store=storage.account_state_store(),
    )
    acquired = await pool.acquire(datetime.now(UTC))
    await pool.release(
        acquired.key,
        Outcome.BLOCKED,
        datetime.now(UTC),
        detail=detail,
    )
    print(f"Đã đánh dấu blocked: {account} — {detail}")


def main() -> None:
    parser = argparse.ArgumentParser()
    parser.add_argument("account")
    parser.add_argument("--risk-code", required=True)
    args = parser.parse_args()
    asyncio.run(_mark(args.account, f"Muse risk control {args.risk_code}; cần CAPTCHA"))


if __name__ == "__main__":
    main()
