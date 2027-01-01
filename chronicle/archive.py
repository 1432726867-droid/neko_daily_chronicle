"""多角色档案：每个宿主角色一份互相隔离的记录。

设计取舍（与「和一个角色的长期记录」的理念一致）：

* **默认档案 = 插件 data 根目录本身**。升级前已有的历史（raw/ chapters/ diary/
  store.db/ state.json…）原样留在原处，零迁移；单角色用户的行为与改动前完全一致。
* **其它角色**才落到 ``data/characters/<安全名>/``，第一次出现时惰性建目录，
  不扫描、不重排、不调模型。
* 归属由"消息来自哪个宿主角色存储 / 宿主给消息标的 lanlan"决定；判不出来时
  调用方回落到"当前角色"（保证叙白实时能力不受损）。

本模块只做路径与档案注册表，不 import 插件 SDK，可脱宿主单测。
"""

from __future__ import annotations

import json
import re
import threading
import time
from collections.abc import Callable, Iterable
from pathlib import Path
from typing import Any

from .store import ChronicleStore

#: 非默认档案的父目录名（相对插件 data 根目录）
ARCHIVE_DIR_NAME = "characters"
#: 档案注册表文件名（相对插件 data 根目录）
REGISTRY_FILE_NAME = "archives.json"
#: raw 行里能看出归属的字段：``host.store:<角色名>``
_SOURCE_RE = re.compile(r"^host\.store:(.+)$")

_UNSAFE_CHARS = re.compile(r'[\\/:*?"<>|\x00-\x1f]+')
_MAX_NAME_LEN = 48


def character_from_source(source: str) -> str:
    """``host.store:YUI`` → ``YUI``；其它来源返回空串。"""

    match = _SOURCE_RE.match(str(source or ""))
    return match.group(1).strip() if match else ""


def safe_name(name: str) -> str:
    """角色名 → 可用作目录名的安全串（不同角色不会撞成同一个目录）。"""

    text = _UNSAFE_CHARS.sub("_", str(name or "").strip())
    text = text.strip(" .")
    text = re.sub(r"_{2,}", "_", text)
    if len(text) > _MAX_NAME_LEN:
        text = text[:_MAX_NAME_LEN].rstrip(" ._")
    return text


def detect_default_character(data_root: Path | str | None, fallback: str = "") -> str:
    """推断"历史数据属于谁"：读最近一天的 raw，统计 ``host.store:<角色>``。

    改造前所有轮次都由宿主存储读入，``source`` 后缀就是角色名；最近的日期
    最能代表"一直在聊的那个角色"。没有任何线索时返回 ``fallback``。
    """

    if data_root is None:
        return str(fallback or "").strip()
    root = Path(data_root) / "raw"
    if not root.is_dir():
        return str(fallback or "").strip()
    try:
        files = sorted(path for path in root.glob("*.jsonl") if path.is_file())
    except OSError:
        return str(fallback or "").strip()
    for path in reversed(files[-5:]):
        counts: dict[str, int] = {}
        try:
            with path.open("r", encoding="utf-8", errors="replace") as handle:
                for line in handle:
                    line = line.strip()
                    if not line:
                        continue
                    try:
                        row = json.loads(line)
                    except ValueError:
                        continue
                    if not isinstance(row, dict):
                        continue
                    match = _SOURCE_RE.match(str(row.get("source") or ""))
                    if match:
                        name = match.group(1).strip()
                        if name:
                            counts[name] = counts.get(name, 0) + 1
        except OSError:
            continue
        if counts:
            return max(counts.items(), key=lambda item: item[1])[0]
    return str(fallback or "").strip()


class ArchiveRegistry:
    """角色名 → store 根目录/实例的注册表（懒加载、可重建）。

    ``config_provider`` 返回当前 ``ChronicleConfig``：配置热更新后调 ``close()``，
    让非默认档案下次访问时按新配置重建。
    """

    def __init__(
        self,
        data_root: Path | str,
        config_provider: Callable[[], Any],
    ) -> None:
        self.data_root = Path(data_root)
        self.archive_dir = self.data_root / ARCHIVE_DIR_NAME
        self._config_provider = config_provider
        self._lock = threading.RLock()
        self._stores: dict[str, ChronicleStore] = {}
        self._default_store: ChronicleStore | None = None
        self._meta: dict[str, Any] = self._load_meta()

    # ── 注册表文件 ──────────────────────────────────────────────────

    @property
    def registry_path(self) -> Path:
        return self.data_root / REGISTRY_FILE_NAME

    def _load_meta(self) -> dict[str, Any]:
        try:
            payload = json.loads(
                self.registry_path.read_text(encoding="utf-8", errors="replace")
            )
        except (OSError, ValueError):
            payload = {}
        if not isinstance(payload, dict):
            payload = {}
        characters = payload.get("characters")
        if not isinstance(characters, dict):
            characters = {}
        return {
            "version": 1,
            "default": str(payload.get("default") or "").strip(),
            "characters": {
                str(key): dict(value) if isinstance(value, dict) else {}
                for key, value in characters.items()
            },
        }

    def _save_meta(self) -> None:
        payload = json.dumps(self._meta, ensure_ascii=False, indent=2)
        try:
            self.data_root.mkdir(parents=True, exist_ok=True)
            temp = self.registry_path.with_name(self.registry_path.name + ".tmp")
            temp.write_text(payload, encoding="utf-8")
            temp.replace(self.registry_path)
        except OSError:
            # 注册表写不进去不影响记录：名字只能靠目录反推
            pass

    # ── 默认档案 ────────────────────────────────────────────────────

    @property
    def default(self) -> str:
        return str(self._meta.get("default") or "").strip()

    def set_default(self, name: str, *, display: str = "") -> str:
        """钉住默认档案（历史数据归属的那个角色）。空名字表示"还没有默认档案"。"""

        clean = str(name or "").strip()
        with self._lock:
            self._meta["default"] = clean
            if clean:
                self._remember(clean, display=display or clean)
            self._save_meta()
        return clean

    def adopt_default_store(self, store: ChronicleStore | None) -> None:
        """插件启动时建好的 data 根 store 就是默认档案，直接复用同一实例。"""

        with self._lock:
            self._default_store = store

    # ── 角色名 ──────────────────────────────────────────────────────

    def _remember(self, name: str, *, display: str = "") -> None:
        characters = self._meta.setdefault("characters", {})
        entry = characters.setdefault(str(name), {})
        if not isinstance(entry, dict):
            entry = {}
            characters[str(name)] = entry
        if display and not entry.get("display"):
            entry["display"] = str(display)
        if not entry.get("created_at"):
            entry["created_at"] = time.strftime("%Y-%m-%dT%H:%M:%S")

    def known(self, name: str) -> bool:
        """这个角色是否已有档案（默认档案 / 注册表里登记过 / 目录已存在）。"""

        clean = str(name or "").strip()
        if not clean:
            return False
        if clean == self.default:
            return True
        if clean in (self._meta.get("characters") or {}):
            return True
        return self.root(clean).is_dir()

    def list_names(self) -> list[str]:
        """已建档的角色名（默认档案排第一）。"""

        names: list[str] = []
        default = self.default
        if default:
            names.append(default)
        for name in (self._meta.get("characters") or {}):
            if name not in names:
                names.append(name)
        try:
            if self.archive_dir.is_dir():
                for path in sorted(self.archive_dir.iterdir()):
                    if path.is_dir() and path.name not in names:
                        names.append(path.name)
        except OSError:
            pass
        return names

    # ── 目录与 store ────────────────────────────────────────────────

    def root(self, name: str) -> Path:
        """档案根目录：默认档案是 data 根，其它角色在 ``data/characters/<安全名>/``。"""

        clean = str(name or "").strip()
        if not clean or clean == self.default:
            return self.data_root
        return self.archive_dir / (safe_name(clean) or "role")

    def get(self, name: str) -> ChronicleStore | None:
        """取角色档案的 store（首次访问时惰性创建目录与实例）。"""

        clean = str(name or "").strip()
        if not clean:
            return self._default_store
        with self._lock:
            if clean == self.default:
                return self._default_store
            cached = self._stores.get(clean)
            if cached is not None:
                return cached
            try:
                store = ChronicleStore(self.root(clean), self._config_provider())
                store.ensure_dirs()
            except Exception:
                return None
            self._stores[clean] = store
            self._remember(clean)
            self._save_meta()
            return store

    def close(self) -> None:
        """关掉非默认档案的元数据库连接；停机与配置热更新都走这里，之后按需重建。"""

        with self._lock:
            for store in self._stores.values():
                try:
                    store.meta.close()
                except Exception:
                    pass
            self._stores.clear()


def group_by_character(
    turns: Iterable[Any], fallback: str
) -> dict[str, list[Any]]:
    """按 ``turn.character`` 分组；没标角色的归到 ``fallback``。"""

    grouped: dict[str, list[Any]] = {}
    for turn in turns:
        name = str(getattr(turn, "character", "") or "").strip() or str(fallback or "")
        grouped.setdefault(name, []).append(turn)
    return grouped


__all__ = [
    "ARCHIVE_DIR_NAME",
    "ArchiveRegistry",
    "character_from_source",
    "detect_default_character",
    "group_by_character",
    "safe_name",
]
