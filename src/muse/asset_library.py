"""Persistent project-scoped reference images addressed by ``@alias``."""

from __future__ import annotations

import re
import secrets
import sqlite3
from contextlib import closing
from dataclasses import dataclass
from pathlib import Path

ASSET_ROUTE = "/asset-preview"
ALLOWED_ASSET_SUFFIXES = frozenset({".jpg", ".jpeg", ".png", ".webp"})
DEFAULT_MAX_ASSET_BYTES = 10 * 1024 * 1024
MAX_ALIAS_LENGTH = 64
MENTION_PATTERN = re.compile(r"(?<![\w@])@([\w-]{1,64})", re.UNICODE)
ALIAS_PATTERN = re.compile(r"[\w-]+", re.UNICODE)


class AssetLibraryError(ValueError):
    """An asset project or file is invalid or unavailable."""


class AssetMentionError(AssetLibraryError):
    """A prompt contains an alias that cannot be resolved."""


class AssetNotFoundError(AssetLibraryError):
    """No project with that name."""


class AssetConflictError(AssetLibraryError):
    """The project name or the alias inside its project is already taken."""


@dataclass(frozen=True)
class AssetProject:
    id: str
    name: str
    asset_count: int = 0


@dataclass(frozen=True)
class ProjectAsset:
    token: str
    project_id: str
    alias: str
    name: str
    path: Path

    @property
    def mention(self) -> str:
        return f"@{self.alias}"

    @property
    def url(self) -> str:
        return f"{ASSET_ROUTE}/{self.token}"


class AssetLibrary:
    """Store image bytes and metadata on the host running the app."""

    def __init__(
        self,
        root: Path,
        *,
        max_bytes: int = DEFAULT_MAX_ASSET_BYTES,
    ) -> None:
        if max_bytes < 1:
            raise ValueError("max_bytes phải dương")
        self.root = root.resolve()
        self.files_root = self.root / "files"
        self.database_path = self.root / "library.sqlite3"
        self.max_bytes = max_bytes
        self.files_root.mkdir(parents=True, exist_ok=True)
        self._initialize()

    def _connect(self) -> sqlite3.Connection:
        connection = sqlite3.connect(self.database_path, timeout=5)
        connection.row_factory = sqlite3.Row
        connection.execute("PRAGMA foreign_keys = ON")
        connection.execute("PRAGMA busy_timeout = 5000")
        return connection

    def _initialize(self) -> None:
        try:
            with closing(self._connect()) as connection, connection:
                connection.execute("PRAGMA journal_mode = WAL")
                connection.executescript(
                    """
                    CREATE TABLE IF NOT EXISTS asset_projects (
                        id TEXT PRIMARY KEY,
                        name TEXT NOT NULL,
                        name_key TEXT NOT NULL UNIQUE,
                        created_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP
                    );
                    CREATE TABLE IF NOT EXISTS project_assets (
                        token TEXT PRIMARY KEY,
                        project_id TEXT NOT NULL REFERENCES asset_projects(id)
                            ON DELETE CASCADE,
                        alias TEXT NOT NULL,
                        alias_key TEXT NOT NULL,
                        original_name TEXT NOT NULL,
                        stored_name TEXT NOT NULL,
                        created_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP,
                        UNIQUE(project_id, alias_key)
                    );
                    CREATE INDEX IF NOT EXISTS idx_project_assets_project
                        ON project_assets(project_id);
                    """
                )
        except sqlite3.Error as exc:
            raise AssetLibraryError(f"không khởi tạo được thư viện asset: {exc}") from exc

    @staticmethod
    def _project_name(name: str) -> str:
        cleaned = " ".join(name.split())
        if not cleaned or len(cleaned) > 80:
            raise AssetLibraryError("tên project phải có 1-80 ký tự")
        return cleaned

    @staticmethod
    def _alias(alias: str) -> str:
        cleaned = alias.strip().removeprefix("@")
        if (
            not cleaned
            or len(cleaned) > MAX_ALIAS_LENGTH
            or ALIAS_PATTERN.fullmatch(cleaned) is None
        ):
            raise AssetLibraryError(
                "alias chỉ gồm chữ, số, dấu gạch dưới hoặc gạch ngang; không có khoảng trắng"
            )
        return cleaned

    @staticmethod
    def _validated_image(filename: str, content: bytes, max_bytes: int) -> tuple[str, str]:
        name = filename.replace("\\", "/").rsplit("/", 1)[-1].strip()
        suffix = Path(name).suffix.lower()
        if suffix not in ALLOWED_ASSET_SUFFIXES:
            raise AssetLibraryError("asset phải là ảnh JPG, PNG hoặc WebP")
        if not content:
            raise AssetLibraryError("ảnh asset rỗng")
        if len(content) > max_bytes:
            raise AssetLibraryError("ảnh asset quá lớn")
        valid_magic = (
            suffix == ".png" and content.startswith(b"\x89PNG\r\n\x1a\n")
        ) or (
            suffix in {".jpg", ".jpeg"} and content.startswith(b"\xff\xd8\xff")
        ) or (
            suffix == ".webp"
            and len(content) >= 12
            and content.startswith(b"RIFF")
            and content[8:12] == b"WEBP"
        )
        if not valid_magic:
            raise AssetLibraryError("nội dung ảnh asset không đúng định dạng")
        return name, suffix

    def create_project(self, name: str) -> AssetProject:
        cleaned = self._project_name(name)
        project_id = secrets.token_urlsafe(12)
        try:
            with closing(self._connect()) as connection, connection:
                connection.execute(
                    "INSERT INTO asset_projects (id, name, name_key) VALUES (?, ?, ?)",
                    (project_id, cleaned, cleaned.casefold()),
                )
        except sqlite3.IntegrityError as exc:
            raise AssetConflictError(f"project '{cleaned}' đã tồn tại") from exc
        except sqlite3.Error as exc:
            raise AssetLibraryError(f"không tạo được project: {exc}") from exc
        return AssetProject(id=project_id, name=cleaned)

    def list_projects(self) -> tuple[AssetProject, ...]:
        try:
            with closing(self._connect()) as connection, connection:
                rows = connection.execute(
                    """
                    SELECT p.id, p.name, COUNT(a.token) AS asset_count
                    FROM asset_projects AS p
                    LEFT JOIN project_assets AS a ON a.project_id = p.id
                    GROUP BY p.id, p.name, p.created_at
                    ORDER BY p.created_at DESC, p.name COLLATE NOCASE
                    """
                ).fetchall()
        except sqlite3.Error as exc:
            raise AssetLibraryError(f"không đọc được project: {exc}") from exc
        return tuple(
            AssetProject(id=str(row["id"]), name=str(row["name"]), asset_count=int(row["asset_count"]))
            for row in rows
        )

    def find_project(self, name: str) -> AssetProject:
        """Project theo tên, không phân biệt hoa thường như lúc tạo (name_key)."""
        cleaned = " ".join(name.split())
        try:
            with closing(self._connect()) as connection, connection:
                row = connection.execute(
                    "SELECT id, name FROM asset_projects WHERE name_key = ?",
                    (cleaned.casefold(),),
                ).fetchone()
        except sqlite3.Error as exc:
            raise AssetLibraryError(f"không đọc được project: {exc}") from exc
        if row is None:
            raise AssetNotFoundError(f"không có project '{cleaned}' trong tab Assets")
        return AssetProject(id=str(row["id"]), name=str(row["name"]))

    def add_asset(
        self,
        project_id: str,
        alias: str,
        filename: str,
        content: bytes,
    ) -> ProjectAsset:
        cleaned_alias = self._alias(alias)
        name, suffix = self._validated_image(filename, content, self.max_bytes)
        token = secrets.token_urlsafe(24)
        stored_name = f"{token}{suffix}"
        path = self.files_root / stored_name
        part = self.files_root / f"{stored_name}.part"
        try:
            part.write_bytes(content)
            part.replace(path)
        except OSError as exc:
            part.unlink(missing_ok=True)
            raise AssetLibraryError(f"không lưu được ảnh asset: {exc}") from exc

        try:
            with closing(self._connect()) as connection, connection:
                exists = connection.execute(
                    "SELECT 1 FROM asset_projects WHERE id = ?", (project_id,)
                ).fetchone()
                if exists is None:
                    raise AssetLibraryError("project không tồn tại")
                connection.execute(
                    """
                    INSERT INTO project_assets (
                        token, project_id, alias, alias_key, original_name, stored_name
                    ) VALUES (?, ?, ?, ?, ?, ?)
                    """,
                    (token, project_id, cleaned_alias, cleaned_alias.casefold(), name, stored_name),
                )
        except sqlite3.IntegrityError as exc:
            path.unlink(missing_ok=True)
            raise AssetConflictError(f"alias '@{cleaned_alias}' đã tồn tại trong project") from exc
        except (AssetLibraryError, sqlite3.Error) as exc:
            path.unlink(missing_ok=True)
            if isinstance(exc, AssetLibraryError):
                raise
            raise AssetLibraryError(f"không lưu được metadata asset: {exc}") from exc

        return ProjectAsset(
            token=token,
            project_id=project_id,
            alias=cleaned_alias,
            name=name,
            path=path,
        )

    def list_assets(self, project_id: str) -> tuple[ProjectAsset, ...]:
        try:
            with closing(self._connect()) as connection, connection:
                rows = connection.execute(
                    """
                    SELECT token, project_id, alias, original_name, stored_name
                    FROM project_assets
                    WHERE project_id = ?
                    ORDER BY created_at DESC, alias_key
                    """,
                    (project_id,),
                ).fetchall()
        except sqlite3.Error as exc:
            raise AssetLibraryError(f"không đọc được asset: {exc}") from exc
        return tuple(self._row_to_asset(row) for row in rows)

    def _row_to_asset(self, row: sqlite3.Row) -> ProjectAsset:
        return ProjectAsset(
            token=str(row["token"]),
            project_id=str(row["project_id"]),
            alias=str(row["alias"]),
            name=str(row["original_name"]),
            path=self.files_root / str(row["stored_name"]),
        )

    def get_asset(self, token: str) -> ProjectAsset:
        try:
            with closing(self._connect()) as connection, connection:
                row = connection.execute(
                    """
                    SELECT token, project_id, alias, original_name, stored_name
                    FROM project_assets WHERE token = ?
                    """,
                    (token,),
                ).fetchone()
        except sqlite3.Error as exc:
            raise AssetLibraryError(f"không đọc được asset: {exc}") from exc
        if row is None:
            raise AssetNotFoundError("asset không tồn tại")
        return self._row_to_asset(row)

    def all_assets(self) -> tuple[ProjectAsset, ...]:
        """Mọi asset của mọi project trong một câu truy vấn (tra nhãn ảnh tham chiếu cũ)."""
        try:
            with closing(self._connect()) as connection, connection:
                rows = connection.execute(
                    "SELECT token, project_id, alias, original_name, stored_name FROM project_assets"
                ).fetchall()
        except sqlite3.Error as exc:
            raise AssetLibraryError(f"không đọc được asset: {exc}") from exc
        return tuple(self._row_to_asset(row) for row in rows)

    def resolve(self, token: str) -> Path:
        try:
            with closing(self._connect()) as connection, connection:
                row = connection.execute(
                    "SELECT stored_name FROM project_assets WHERE token = ?", (token,)
                ).fetchone()
        except sqlite3.Error as exc:
            raise AssetLibraryError(f"không đọc được asset: {exc}") from exc
        if row is None:
            raise AssetLibraryError("asset không tồn tại")
        path = (self.files_root / str(row["stored_name"])).resolve()
        if path.parent != self.files_root or not path.is_file():
            raise AssetLibraryError("asset không tồn tại")
        return path

    def resolve_mentions(
        self,
        project_id: str | None,
        prompt: str,
    ) -> tuple[ProjectAsset, ...]:
        aliases: list[str] = []
        seen: set[str] = set()
        for match in MENTION_PATTERN.finditer(prompt):
            alias = match.group(1)
            key = alias.casefold()
            if key not in seen:
                aliases.append(alias)
                seen.add(key)
        if not aliases:
            return ()
        if not project_id:
            raise AssetMentionError("prompt có @mention nhưng chưa chọn project asset")

        assets = {asset.alias.casefold(): asset for asset in self.list_assets(project_id)}
        missing = [alias for alias in aliases if alias.casefold() not in assets]
        if missing:
            mentions = ", ".join(f"@{alias}" for alias in missing)
            raise AssetMentionError(f"không tìm thấy {mentions} trong project đang chọn")
        return tuple(assets[alias.casefold()] for alias in aliases)

    def delete_asset(self, token: str) -> bool:
        try:
            with closing(self._connect()) as connection, connection:
                row = connection.execute(
                    "SELECT stored_name FROM project_assets WHERE token = ?", (token,)
                ).fetchone()
                if row is None:
                    return False
                connection.execute("DELETE FROM project_assets WHERE token = ?", (token,))
        except sqlite3.Error as exc:
            raise AssetLibraryError(f"không xóa được asset: {exc}") from exc
        self._unlink_stored_name(str(row["stored_name"]))
        return True

    def delete_project(self, project_id: str) -> int:
        try:
            with closing(self._connect()) as connection, connection:
                rows = connection.execute(
                    "SELECT stored_name FROM project_assets WHERE project_id = ?",
                    (project_id,),
                ).fetchall()
                cursor = connection.execute(
                    "DELETE FROM asset_projects WHERE id = ?", (project_id,)
                )
                if cursor.rowcount == 0:
                    return 0
        except sqlite3.Error as exc:
            raise AssetLibraryError(f"không xóa được project: {exc}") from exc
        for row in rows:
            self._unlink_stored_name(str(row["stored_name"]))
        return len(rows)

    def _unlink_stored_name(self, stored_name: str) -> None:
        path = (self.files_root / stored_name).resolve()
        if path.parent == self.files_root:
            path.unlink(missing_ok=True)
