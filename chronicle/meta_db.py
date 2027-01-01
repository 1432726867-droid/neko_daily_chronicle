"""元数据合并存储：备忘录 / 整理标记 / 章节标题 / 猫娘日记条目，统一进一个 SQLite。

以前这些内容一天一个文件（``备忘录-YYYY-MM-DD.md``、``*.tidied.json``、
``章节标题-*.txt``、``neko_diary/.entries/*.json``），跑上几个月就是几百个碎文件。
合并成一个 ``store.db`` 之后：

* 启动只开一个连接，列日期不再扫几百个文件；
* 写入仍是原子的（SQLite 事务），比"写临时文件再改名"更省 IO；
* 第一次打开时自动把旧文件搬进库里，并把原件打成一个 zip 备份后删掉。

只依赖标准库；连接惰性创建。迁移永远不抛异常，失败的那天保留原文件。
"""

from __future__ import annotations

import json
import sqlite3
import threading
import time
from collections.abc import Iterable, Mapping, Sequence
from pathlib import Path
from typing import Any

MEMO_PREFIX = "备忘录-"
TITLE_PREFIX = "章节标题-"
MARKDOWN_SUFFIX = ".md"
TITLE_SUFFIX = ".txt"
TIDY_MARK_SUFFIX = ".tidied.json"
CAT_ENTRY_DIR_NAME = ".entries"
CAT_ENTRY_SUFFIX = ".json"
BACKUP_DIR_NAME = "_backup"

_SCHEMA = """
CREATE TABLE IF NOT EXISTS memo (
    day TEXT PRIMARY KEY,
    text TEXT NOT NULL,
    updated_at TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS tidy (
    day TEXT PRIMARY KEY,
    tidied_at TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS chapter_title (
    day TEXT PRIMARY KEY,
    title TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS cat_entry (
    id TEXT PRIMARY KEY,
    day TEXT NOT NULL,
    json TEXT NOT NULL,
    deleted INTEGER NOT NULL DEFAULT 0,
    created_at TEXT NOT NULL
);
CREATE INDEX IF NOT EXISTS cat_entry_day ON cat_entry(day);
"""


def _stamp(now: float | None = None) -> str:
    return time.strftime(
        "%Y-%m-%dT%H:%M:%S", time.localtime(float(now) if now else time.time())
    )


class MetaDB:
    """一个插件实例的元数据库（单文件 + 进程内锁）。"""

    def __init__(self, path: Path | str) -> None:
        self.path = Path(path)
        self._lock = threading.RLock()
        self._conn: sqlite3.Connection | None = None

    # ── 连接 ────────────────────────────────────────────────────────

    def _connection(self) -> sqlite3.Connection:
        if self._conn is not None:
            return self._conn
        self.path.parent.mkdir(parents=True, exist_ok=True)
        conn = sqlite3.connect(str(self.path), check_same_thread=False, timeout=5.0)
        conn.row_factory = sqlite3.Row
        try:
            conn.execute("PRAGMA journal_mode=WAL")
            conn.execute("PRAGMA synchronous=NORMAL")
            conn.executescript(_SCHEMA)
            conn.commit()
        except sqlite3.Error:
            conn.close()
            raise
        self._conn = conn
        return conn

    def close(self) -> None:
        with self._lock:
            if self._conn is not None:
                try:
                    self._conn.close()
                except sqlite3.Error:
                    pass
                self._conn = None

    # ── 备忘录 / 整理标记 / 标题 ────────────────────────────────────

    def memo_get(self, day: str) -> str:
        row = self._fetch_one("SELECT text FROM memo WHERE day = ?", (day,))
        return str(row["text"]) if row is not None else ""

    def memo_set(self, day: str, text: str) -> None:
        self._write(
            "INSERT INTO memo(day, text, updated_at) VALUES(?, ?, ?) "
            "ON CONFLICT(day) DO UPDATE SET text = excluded.text, "
            "updated_at = excluded.updated_at",
            (day, text, _stamp()),
        )

    def tidy_get(self, day: str) -> str:
        row = self._fetch_one("SELECT tidied_at FROM tidy WHERE day = ?", (day,))
        return str(row["tidied_at"]) if row is not None else ""

    def tidy_set(self, day: str, tidied_at: str) -> None:
        self._write(
            "INSERT INTO tidy(day, tidied_at) VALUES(?, ?) "
            "ON CONFLICT(day) DO UPDATE SET tidied_at = excluded.tidied_at",
            (day, tidied_at),
        )

    def tidy_clear(self, day: str) -> None:
        self._write("DELETE FROM tidy WHERE day = ?", (day,))

    def title_get(self, day: str) -> str:
        row = self._fetch_one("SELECT title FROM chapter_title WHERE day = ?", (day,))
        return str(row["title"]) if row is not None else ""

    def title_set(self, day: str, title: str) -> None:
        self._write(
            "INSERT INTO chapter_title(day, title) VALUES(?, ?) "
            "ON CONFLICT(day) DO UPDATE SET title = excluded.title",
            (day, title),
        )

    # ── 猫娘日记条目 ────────────────────────────────────────────────

    def entries_load(self, day: str) -> list[dict]:
        rows = self._fetch_all(
            "SELECT json FROM cat_entry WHERE day = ? ORDER BY rowid", (day,)
        )
        items: list[dict] = []
        for row in rows:
            try:
                data = json.loads(row["json"])
            except (TypeError, ValueError):
                continue
            if isinstance(data, dict):
                items.append(data)
        return items

    def entries_save(self, day: str, entries: Sequence[Mapping[str, Any]]) -> None:
        rows = []
        for item in entries:
            entry_id = str(item.get("id") or "")
            if not entry_id:
                continue
            rows.append(
                (
                    entry_id,
                    day,
                    json.dumps(dict(item), ensure_ascii=False),
                    1 if item.get("deleted") else 0,
                    str(item.get("created_at") or ""),
                )
            )
        with self._lock:
            conn = self._connection()
            try:
                conn.execute("DELETE FROM cat_entry WHERE day = ?", (day,))
                conn.executemany(
                    "INSERT OR REPLACE INTO cat_entry(id, day, json, deleted, created_at) "
                    "VALUES(?, ?, ?, ?, ?)",
                    rows,
                )
                conn.commit()
            except sqlite3.Error:
                conn.rollback()
                raise

    def cat_days(self) -> list[str]:
        rows = self._fetch_all(
            "SELECT DISTINCT day FROM cat_entry WHERE deleted = 0 ORDER BY day", ()
        )
        return [str(row["day"]) for row in rows]

    # ── 迁移旧文件 ──────────────────────────────────────────────────

    def migrate_legacy(self, chapters_dir: Path | str, cat_diary_dir: Path | str) -> dict:
        """把旧的逐天文件搬进库里；成功搬完的那天原件打包备份后删除。

        逐天校验（备忘录原文一致、标题一致、条目数一致）；校验不过的那天保留
        原文件不删，下次启动再试。整体不抛异常，失败也不影响启动。
        """

        result = {"memo": 0, "tidy": 0, "title": 0, "entries": 0, "kept": 0, "files": 0, "backup": ""}
        chapters = Path(chapters_dir)
        cat_dir = Path(cat_diary_dir)
        moved: list[Path] = []
        try:
            moved += self._migrate_memo(chapters, result)
            moved += self._migrate_tidy(chapters, result)
            moved += self._migrate_title(chapters, result)
            moved += self._migrate_entries(cat_dir, result)
            if moved:
                result["backup"] = str(self._backup(moved, chapters.parent))
                for path in moved:
                    try:
                        path.unlink()
                    except OSError:
                        pass
                result["files"] = len(moved)
        except Exception:  # noqa: BLE001 - 迁移失败不能挡住启动
            return result
        return result

    def _migrate_memo(self, chapters: Path, result: dict) -> list[Path]:
        moved: list[Path] = []
        for path in sorted(chapters.glob(f"{MEMO_PREFIX}*{MARKDOWN_SUFFIX}")):
            day = path.stem[len(MEMO_PREFIX):]
            if len(day) != 10:
                continue
            text = path.read_text(encoding="utf-8", errors="replace")
            self.memo_set(day, text)
            if self.memo_get(day) == text:
                moved.append(path)
                result["memo"] += 1
            else:
                result["kept"] += 1
        return moved

    def _migrate_tidy(self, chapters: Path, result: dict) -> list[Path]:
        moved: list[Path] = []
        for path in sorted(chapters.glob(f"{MEMO_PREFIX}*{TIDY_MARK_SUFFIX}")):
            day = path.name[len(MEMO_PREFIX):-len(TIDY_MARK_SUFFIX)]
            if len(day) != 10:
                continue
            raw = path.read_text(encoding="utf-8", errors="replace").strip()
            tidied_at = raw
            try:
                data = json.loads(raw)
            except (TypeError, ValueError):
                data = None
            if isinstance(data, dict):
                tidied_at = str(data.get("tidied_at") or "").strip()
            if not tidied_at:
                result["kept"] += 1
                continue
            self.tidy_set(day, tidied_at)
            if self.tidy_get(day) == tidied_at:
                moved.append(path)
                result["tidy"] += 1
            else:
                result["kept"] += 1
        return moved

    def _migrate_title(self, chapters: Path, result: dict) -> list[Path]:
        moved: list[Path] = []
        for path in sorted(chapters.glob(f"{TITLE_PREFIX}*{TITLE_SUFFIX}")):
            day = path.stem[len(TITLE_PREFIX):]
            if len(day) != 10:
                continue
            text = path.read_text(encoding="utf-8", errors="replace").strip()
            self.title_set(day, text)
            if self.title_get(day) == text:
                moved.append(path)
                result["title"] += 1
            else:
                result["kept"] += 1
        return moved

    def _migrate_entries(self, cat_dir: Path, result: dict) -> list[Path]:
        moved: list[Path] = []
        entries_dir = cat_dir / CAT_ENTRY_DIR_NAME
        if not entries_dir.is_dir():
            return moved
        for path in sorted(entries_dir.glob(f"*{CAT_ENTRY_SUFFIX}")):
            day = path.stem
            if len(day) != 10:
                continue
            try:
                data = json.loads(path.read_text(encoding="utf-8"))
            except (OSError, ValueError):
                result["kept"] += 1
                continue
            items = data.get("entries") if isinstance(data, Mapping) else None
            if not isinstance(items, list):
                result["kept"] += 1
                continue
            clean = [dict(item) for item in items if isinstance(item, Mapping) and item.get("id")]
            if not self.entries_load(day):
                self.entries_save(day, clean)
            if len(self.entries_load(day)) != len(clean):
                result["kept"] += 1
                continue
            moved.append(path)
            # 同一天的 Markdown 只是旧视图，正文可由条目重建，一并搬走
            markdown = cat_dir / f"{day}{MARKDOWN_SUFFIX}"
            if markdown.is_file():
                moved.append(markdown)
            result["entries"] += 1
        return moved

    def _backup(self, paths: Iterable[Path], root: Path) -> Path:
        backup_dir = root / BACKUP_DIR_NAME
        backup_dir.mkdir(parents=True, exist_ok=True)
        stamp = time.strftime("%Y%m%d-%H%M%S")
        target = backup_dir / f"meta-{stamp}.zip"
        index = 1
        while target.exists():
            target = backup_dir / f"meta-{stamp}-{index}.zip"
            index += 1
        import zipfile  # 只在迁移备份时用，平时不加载

        with zipfile.ZipFile(target, "w", zipfile.ZIP_DEFLATED) as archive:
            for path in paths:
                try:
                    archive.write(path, arcname=str(path.relative_to(root)))
                except (OSError, ValueError):
                    continue
        return target

    # ── 底层读写 ────────────────────────────────────────────────────

    def _fetch_one(self, sql: str, params: tuple) -> sqlite3.Row | None:
        with self._lock:
            return self._connection().execute(sql, params).fetchone()

    def _fetch_all(self, sql: str, params: tuple) -> list[sqlite3.Row]:
        with self._lock:
            return list(self._connection().execute(sql, params).fetchall())

    def _write(self, sql: str, params: tuple) -> None:
        with self._lock:
            conn = self._connection()
            try:
                conn.execute(sql, params)
                conn.commit()
            except sqlite3.Error:
                conn.rollback()
                raise


__all__ = ["MetaDB", "BACKUP_DIR_NAME"]
