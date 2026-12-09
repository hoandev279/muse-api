"""Danh sách proxy của pool: proxy thêm tay trên tab Proxy + proxy đi kèm session.

URL đầy đủ (có user/pass) chỉ nằm trong kho; giao diện và log chỉ thấy `label`
(scheme://host:port). Mỗi proxy có khoá = SHA-256 của URL chuẩn hoá, nên thêm lại
cùng một proxy viết kiểu khác ("host:port:user:pass" hay URL) không bị trùng.
"""

from __future__ import annotations

import hashlib
import json
import os
from collections.abc import Iterable
from dataclasses import dataclass, replace
from datetime import UTC, datetime
from pathlib import Path

from muse.session_store import normalize_proxy, proxy_label

PROXIES_FILENAME = "proxies.json"
SOURCE_MANUAL = "manual"
SOURCE_SESSION = "session"


def proxy_key(url: str) -> str:
    return hashlib.sha256(url.encode("utf-8")).hexdigest()


@dataclass(frozen=True)
class ProxyRecord:
    url: str
    enabled: bool = True
    source: str = SOURCE_MANUAL
    added_at: datetime | None = None

    @property
    def key(self) -> str:
        return proxy_key(self.url)

    @property
    def label(self) -> str:
        return proxy_label(self.url)


@dataclass(frozen=True)
class ParsedProxies:
    urls: tuple[str, ...]
    # (số dòng, lý do) — không kèm nội dung dòng vì có thể chứa mật khẩu proxy.
    invalid: tuple[tuple[int, str], ...]


def parse_proxy_lines(text: str) -> ParsedProxies:
    """Mỗi dòng một proxy: URL, host:port, host:port:user:pass, user:pass@host:port."""
    urls: list[str] = []
    invalid: list[tuple[int, str]] = []
    for number, line in enumerate(text.splitlines(), start=1):
        line = line.strip()
        if not line or line.startswith("#"):
            continue
        try:
            url = normalize_proxy(line)
        except ValueError as exc:
            invalid.append((number, str(exc)))
            continue
        if url and url not in urls:
            urls.append(url)
    return ParsedProxies(tuple(urls), tuple(invalid))


class FileProxyStore:
    """Kho proxy cho backend "files": proxies.json cạnh config.toml (đã gitignore)."""

    def __init__(self, path: Path) -> None:
        self.path = path

    def load(self) -> list[ProxyRecord]:
        try:
            data = json.loads(self.path.read_text(encoding="utf-8"))
        except FileNotFoundError:
            return []
        records: list[ProxyRecord] = []
        for item in data if isinstance(data, list) else []:
            try:
                added = item.get("added_at")
                records.append(
                    ProxyRecord(
                        url=str(item["url"]),
                        enabled=bool(item.get("enabled", True)),
                        source=str(item.get("source") or SOURCE_MANUAL),
                        added_at=datetime.fromisoformat(added) if added else None,
                    )
                )
            except (KeyError, TypeError, ValueError, AttributeError):
                continue
        return records

    def _save(self, records: Iterable[ProxyRecord]) -> None:
        payload = [
            {
                "url": record.url,
                "enabled": record.enabled,
                "source": record.source,
                "added_at": record.added_at.isoformat() if record.added_at else None,
            }
            for record in records
        ]
        self.path.parent.mkdir(parents=True, exist_ok=True)
        tmp = self.path.with_suffix(".tmp")
        tmp.write_text(json.dumps(payload, ensure_ascii=False, indent=2), encoding="utf-8")
        os.replace(tmp, self.path)

    def add(self, urls: Iterable[str], source: str = SOURCE_MANUAL) -> list[ProxyRecord]:
        records = self.load()
        known = {record.key for record in records}
        now = datetime.now(UTC)
        added = [
            ProxyRecord(url=url, source=source, added_at=now)
            for url in dict.fromkeys(urls)
            if proxy_key(url) not in known
        ]
        if added:
            self._save([*records, *added])
        return added

    def set_enabled(self, key: str, enabled: bool) -> bool:
        records = self.load()
        if not any(record.key == key for record in records):
            return False
        self._save(replace(r, enabled=enabled) if r.key == key else r for r in records)
        return True

    def remove(self, key: str) -> bool:
        records = self.load()
        kept = [record for record in records if record.key != key]
        if len(kept) == len(records):
            return False
        self._save(kept)
        return True
