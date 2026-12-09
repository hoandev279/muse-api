"""Danh sách máy worker đã đăng ký (workers.json cạnh config.toml).

Chỉ giữ băm SHA-256 của khoá máy, không giữ khoá. Máy lạ kết nối vào chỉ được
ghi "chờ duyệt"; phải bấm Duyệt trên tab "Máy worker" mới nhận job.
"""

from __future__ import annotations

import json
import logging
import os
from dataclasses import asdict, dataclass, fields
from datetime import UTC, datetime
from pathlib import Path

logger = logging.getLogger(__name__)

REGISTRY_FILENAME = "workers.json"
DEFAULT_MAX_JOBS = 30
MAX_JOBS_PER_WORKER = 60
DEFAULT_MAX_TOTAL = 100
MAX_TOTAL_LIMIT = 500


def clamp_max_jobs(value: int) -> int:
    return max(1, min(int(value), MAX_JOBS_PER_WORKER))


def clamp_max_total(value: int) -> int:
    return max(1, min(int(value), MAX_TOTAL_LIMIT))


@dataclass
class WorkerRecord:
    machine_id: str
    name: str
    secret_hash: str
    approved: bool = False
    enabled: bool = True
    max_jobs: int = DEFAULT_MAX_JOBS
    created_at: str = ""
    last_seen: str | None = None
    address: str | None = None
    version: str | None = None


class WorkerRegistry:
    def __init__(self, path: Path | None) -> None:
        # None = chỉ trong bộ nhớ (test).
        self.path = path
        self.max_total = DEFAULT_MAX_TOTAL
        # False = máy chủ chỉ điều phối + tải video, mọi job chạy trên máy worker.
        self.master_runs_jobs = True
        self.records: dict[str, WorkerRecord] = {}
        self._load()

    def _load(self) -> None:
        if self.path is None or not self.path.is_file():
            return
        try:
            data = json.loads(self.path.read_text(encoding="utf-8"))
            known = {field.name for field in fields(WorkerRecord)}
            self.max_total = clamp_max_total(data.get("max_total", DEFAULT_MAX_TOTAL))
            self.master_runs_jobs = data.get("master_runs_jobs", True) is not False
            for item in data.get("workers", []):
                record = WorkerRecord(**{key: value for key, value in item.items() if key in known})
                record.max_jobs = clamp_max_jobs(record.max_jobs)
                self.records[record.machine_id] = record
        except (OSError, ValueError, TypeError, AttributeError) as exc:
            # File hỏng thì giữ lại để xem, bắt đầu danh sách rỗng (máy sẽ chờ duyệt lại).
            logger.warning("workers.json hỏng (%s); bắt đầu danh sách trống", exc)
            backup = self.path.with_suffix(".broken.json")
            try:
                self.path.replace(backup)
            except OSError:
                pass
            self.records.clear()

    def save(self) -> None:
        if self.path is None:
            return
        payload = {
            "max_total": self.max_total,
            "master_runs_jobs": self.master_runs_jobs,
            "workers": [asdict(record) for record in self.records.values()],
        }
        tmp = self.path.with_suffix(".tmp")
        tmp.write_text(json.dumps(payload, ensure_ascii=False, indent=2), encoding="utf-8")
        os.replace(tmp, self.path)

    def get(self, machine_id: str) -> WorkerRecord | None:
        return self.records.get(machine_id)

    def pending_count(self) -> int:
        return sum(1 for record in self.records.values() if not record.approved)

    def add_pending(self, machine_id: str, name: str, secret_hash: str) -> WorkerRecord:
        record = WorkerRecord(
            machine_id=machine_id,
            name=name,
            secret_hash=secret_hash,
            created_at=datetime.now(UTC).isoformat(),
        )
        self.records[machine_id] = record
        self.save()
        return record

    def remove(self, machine_id: str) -> bool:
        if self.records.pop(machine_id, None) is None:
            return False
        self.save()
        return True
