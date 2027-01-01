"""对话轮次数据模型与文本工具。

本模块只依赖标准库：脱离 N.E.K.O 运行时也能直接单元测试。
"""

from __future__ import annotations

import hashlib
import re
import time
import unicodedata
from collections.abc import Iterable, Mapping
from dataclasses import dataclass, field
from typing import Any, NamedTuple

ROLE_USER = "user"
ROLE_ASSISTANT = "assistant"
ROLE_SYSTEM = "system"
ROLE_SPIRIT = "spirit"
ROLE_DAUGHTER = "daughter"
ROLE_UNKNOWN = "unknown"
ROLES = (ROLE_USER, ROLE_ASSISTANT, ROLE_SYSTEM, ROLE_SPIRIT, ROLE_DAUGHTER, ROLE_UNKNOWN)

#: 去重时两条同内容消息允许的时间偏差（秒）。用于吸收“实时捕获”与
#: “总线轮询补录”两条来源对同一条消息产生的时间戳差异。
DEDUPE_WINDOW_SECONDS = 30

#: 跨来源合并同一句话的时间窗口（秒）。不同来源的时间戳口径不同
#: （总线记发言时刻，宿主存储记这一轮落盘的时刻），所以要给一个更宽的窗口；
#: 只对**来源不同**的副本生效，角色真的连说两次相同的话仍然会保留。
#: 2026-12-29 实测：宿主 ``host.store`` 补录同一句回复比总线晚 10–13 分钟，
#: 600 秒会漏，取 1800 秒覆盖这段漂移。
CROSS_SOURCE_WINDOW_SECONDS = 1800

_WS_RE = re.compile(r"[ \t\u3000]+")
_MULTI_NL_RE = re.compile(r"\n{3,}")
_URL_RE = re.compile(r"https?://\S+", re.IGNORECASE)


def normalize_text(text: Any) -> str:
    """压缩空白，用于去重与统计。

    只影响比较用的副本；写进章节文件的原话不做改动。
    """

    if text is None:
        return ""
    raw = str(text).replace("\r\n", "\n").replace("\r", "\n")
    collapsed = _WS_RE.sub(" ", raw)
    lines = [line.strip() for line in collapsed.split("\n")]
    return _MULTI_NL_RE.sub("\n\n", "\n".join(lines)).strip()


def strip_urls(text: str) -> str:
    return _URL_RE.sub(" ", text or "")


#: 句尾收藏符号的两种目标：收猫娘上一句 / 收主人这一句（全角自动认）。
FAVORITE_PREV = "prev"
FAVORITE_SELF = "self"
DEFAULT_FAVORITE_PREV_MARK = "/"
DEFAULT_FAVORITE_SELF_MARK = "*"
#: 句尾数字最多认到第 99 条，避免手滑写个长数字把整段历史都翻一遍。
FAVORITE_MAX_COUNT = 99


@dataclass(frozen=True)
class FavoriteMarks:
    """收藏符号配置：默认 ``/`` 与 ``*``，可在插件配置里换成别的单字符。"""

    prev: str = DEFAULT_FAVORITE_PREV_MARK
    own: str = DEFAULT_FAVORITE_SELF_MARK

    def prev_key(self) -> str:
        return _mark_key(self.prev)

    def own_key(self) -> str:
        return _mark_key(self.own)


class FavoriteCue(NamedTuple):
    """一句里的收藏口令：``kind`` 收谁、``body`` 去掉口令后的原话、``count`` 从下往上第几条。"""

    kind: str
    body: str
    count: int


def _mark_key(mark: str) -> str:
    """符号比对用的键：全角/半角统一成同一个（``＊`` 与 ``*`` 视为同一个符号）。"""

    return unicodedata.normalize("NFKC", str(mark or "").strip())


def clean_favorite_mark(value: Any, default: str) -> str:
    """只接受一个非空白、非英文字母数字的字符；不合法就回落默认值。

    中文符号（例如「收」）是允许的——句尾数字才是"从下往上第几条"，
    所以数字与英文字母要排除，避免和正常文字、序号混在一起。
    """

    text = str(value or "").strip()
    if len(text) != 1 or text.isspace() or (text.isascii() and text.isalnum()):
        return default
    return text


def resolve_favorite_marks(prev: Any = None, own: Any = None) -> FavoriteMarks:
    """把配置里的两个符号整理成一对合法且互不相同的符号。"""

    left = clean_favorite_mark(prev, DEFAULT_FAVORITE_PREV_MARK)
    right = clean_favorite_mark(own, DEFAULT_FAVORITE_SELF_MARK)
    if left == right:
        right = DEFAULT_FAVORITE_SELF_MARK
        if left == right:
            left = DEFAULT_FAVORITE_PREV_MARK
    return FavoriteMarks(left, right)


_ACTIVE_MARKS = FavoriteMarks()


def configure_favorite_marks(prev: Any = None, own: Any = None) -> FavoriteMarks:
    """插件启动/改配置时调用：解析与界面清洗共用同一套符号。"""

    global _ACTIVE_MARKS
    _ACTIVE_MARKS = resolve_favorite_marks(prev, own)
    return _ACTIVE_MARKS


def active_favorite_marks() -> FavoriteMarks:
    """当前生效的收藏符号（未配置过就是默认的 ``/`` 与 ``*``）。"""

    return _ACTIVE_MARKS


def split_favorite_marker(text: Any, marks: FavoriteMarks | None = None) -> FavoriteCue | None:
    """拆出句尾的收藏口令（``…／``、``…＊3``）；不是口令时返回 None。

    只认句尾：符号后面可以跟数字，表示"从下往上数第几条"（``/3`` = 猫娘倒数第 3 句）。
    形如 ``D:/`` 的路径（斜杠前是冒号）与 ``**加粗**`` 这类收尾不当作口令。
    整句只有口令时 ``body`` 为空串，调用方据此判断"这句不入库"。
    """

    active = marks or _ACTIVE_MARKS
    trimmed = str(text or "").rstrip()
    if not trimmed:
        return None
    # 尾部数字（可选）：全角数字也认
    end = len(trimmed)
    while end > 0 and trimmed[end - 1].isdigit():
        end -= 1
    if end == 0:
        return None
    digits = trimmed[end:]
    mark = trimmed[end - 1]
    key = unicodedata.normalize("NFKC", mark)
    body = trimmed[: end - 1].rstrip()
    if key == active.prev_key():
        if body.endswith((":", "：")):
            return None  # D:/ 这类路径
        kind = FAVORITE_PREV
    elif key == active.own_key():
        if body and _mark_key(body[-1]) == key:
            return None  # **加粗** 的收尾
        kind = FAVORITE_SELF
    else:
        return None
    count = 1
    if digits:
        try:
            count = int(unicodedata.normalize("NFKC", digits))
        except ValueError:
            count = 1
        count = max(1, min(FAVORITE_MAX_COUNT, count))
    return FavoriteCue(kind, body, count)


def is_favorite_marker_only(text: Any, marks: FavoriteMarks | None = None) -> bool:
    """整句只有收藏口令（``/``、``*``、``／2``）——这类口令不当作对话入库。"""

    cue = split_favorite_marker(text, marks)
    return cue is not None and not cue.body


def strip_favorite_marker(text: str, marks: FavoriteMarks | None = None) -> str:
    """显示用：去掉句尾收藏口令；去掉后什么都不剩就保留原样。"""

    cue = split_favorite_marker(text, marks)
    if cue is None or not cue.body:
        return str(text or "")
    return cue.body


def local_day_key(ts: float | None = None) -> str:
    """把时间戳换算成本地日期的 ``YYYY-MM-DD``。"""

    moment = float(ts) if ts else time.time()
    return time.strftime("%Y-%m-%d", time.localtime(moment))


def format_clock(ts: float | None) -> str:
    if not ts:
        return "--:--"
    try:
        return time.strftime("%H:%M", time.localtime(float(ts)))
    except (OSError, ValueError):
        return "--:--"


def format_span(seconds: float) -> str:
    """把秒数写成人话：``2 小时 15 分``。"""

    total = int(max(0.0, float(seconds)))
    if total < 60:
        return f"{total} 秒"
    minutes, _ = divmod(total, 60)
    hours, minutes = divmod(minutes, 60)
    if hours and minutes:
        return f"{hours} 小时 {minutes} 分"
    if hours:
        return f"{hours} 小时"
    return f"{minutes} 分钟"


def coerce_timestamp(value: Any, fallback: float | None = None) -> float:
    """把宿主可能给出的各种时间表示统一成 unix 秒。"""

    now = time.time() if fallback is None else float(fallback)
    if value is None or value == "":
        return now
    if isinstance(value, bool):
        return now
    if isinstance(value, (int, float)):
        number = float(value)
        # 毫秒时间戳（13 位）换算回秒
        if number > 1e11:
            number /= 1000.0
        return number if number > 0 else now
    text = str(value).strip()
    if not text:
        return now
    try:
        number = float(text)
    except ValueError:
        pass
    else:
        if number > 1e11:
            number /= 1000.0
        return number if number > 0 else now
    # ISO 8601，允许结尾的 Z
    candidate = text.replace("Z", "+00:00")
    try:
        import datetime as _dt

        parsed = _dt.datetime.fromisoformat(candidate)
    except ValueError:
        return now
    if parsed.tzinfo is None:
        return parsed.timestamp()
    return parsed.timestamp()


@dataclass
class Turn:
    """一条对话轮次（用户或角色说的一句话）。"""

    ts: float
    text: str
    role: str = ROLE_UNKNOWN
    speaker: str = ""
    source: str = "unknown"
    turn_id: str = ""
    meta: dict = field(default_factory=dict)
    #: 归属的宿主角色（档案名）。空串表示"沿用当前角色"，兼容改造前的旧数据。
    character: str = ""

    def __post_init__(self) -> None:
        self.ts = coerce_timestamp(self.ts)
        self.text = normalize_text(self.text)
        self.role = self.role if self.role in ROLES else ROLE_UNKNOWN
        self.speaker = str(self.speaker or "").strip()
        self.character = str(self.character or "").strip()

    # ── 派生信息 ────────────────────────────────────────────────────

    @property
    def day(self) -> str:
        return local_day_key(self.ts)

    @property
    def clock(self) -> str:
        return format_clock(self.ts)

    def is_empty(self) -> bool:
        return not self.text

    def display_speaker(self, *, master_name: str = "主人", catgirl_name: str = "猫娘") -> str:
        raw = str(self.speaker or "").strip()
        low = raw.lower()
        # 内部代号归一成两个称呼；记录里本来就是人名的自定义说话人原样保留。
        if low in ("human", "user", "master"):
            return master_name
        if low in ("ai", "assistant", "catgirl"):
            return catgirl_name
        if low == "system":
            return "系统"
        if raw and low != "unknown":
            return raw
        if self.role == ROLE_SPIRIT:
            return "精灵"
        if self.role == ROLE_USER:
            return master_name
        if self.role == ROLE_ASSISTANT:
            return catgirl_name
        if self.role == ROLE_SYSTEM:
            return "系统"
        return "记录"

    # ── 去重键 ──────────────────────────────────────────────────────

    def fingerprint(self) -> str:
        """精确指纹：同一来源的同一事件重复上报时相等。"""

        if self.turn_id:
            basis = f"id\x1f{self.turn_id}"
        else:
            basis = "\x1f".join(
                [self.role, self.speaker, str(int(self.ts)), self.text]
            )
        return hashlib.sha1(basis.encode("utf-8")).hexdigest()[:20]

    def loose_key(self) -> str:
        """时间桶指纹：吸收两条来源之间的时间戳漂移，并且**不看角色/说话人**。

        同一条消息可能从 ``bus.memory``（带 ``user_message`` 类型）和
        ``bus.conversations``（不带角色）各来一次，只看内容的指纹才能把它们
        合成一条；否则同一句话会被记两遍。
        """

        bucket = int(self.ts // DEDUPE_WINDOW_SECONDS)
        basis = "\x1f".join([str(bucket), self.text])
        return hashlib.sha1(basis.encode("utf-8")).hexdigest()[:20]

    # ── 序列化 ──────────────────────────────────────────────────────

    def to_json(self) -> dict:
        return {
            "ts": round(float(self.ts), 3),
            "role": self.role,
            "speaker": self.speaker,
            "text": self.text,
            "source": self.source,
            "turn_id": self.turn_id,
            "character": self.character,
            "meta": dict(self.meta or {}),
        }

    @classmethod
    def from_json(cls, data: Mapping[str, Any]) -> Turn | None:
        if not isinstance(data, Mapping):
            return None
        text = data.get("text")
        if text is None:
            return None
        meta = data.get("meta")
        return cls(
            ts=coerce_timestamp(data.get("ts")),
            text=str(text),
            role=str(data.get("role") or ROLE_UNKNOWN),
            speaker=str(data.get("speaker") or ""),
            source=str(data.get("source") or "unknown"),
            turn_id=str(data.get("turn_id") or ""),
            meta=dict(meta) if isinstance(meta, Mapping) else {},
            character=str(data.get("character") or ""),
        )


def sort_turns(turns: Iterable[Turn]) -> list[Turn]:
    """按时间排序；同一秒内保持稳定顺序。"""

    return sorted(turns, key=lambda item: (item.ts, item.source))


def visible_turns(
    turns: Iterable[Turn],
    *,
    include_system: bool = False,
    include_spirit: bool = False,
) -> list[Turn]:
    """"用户视角"的轮次：去掉空文本，默认再滤掉系统/环境提示与精灵提醒。

    章节、日记、浏览页、给猫娘的工具**必须**都走这一份，否则同一个 ``#12``
    在不同地方指的不是同一条（实测踩过：界面把环境提示算成第 1 条，章节把它滤掉，
    于是两边的序号整体错开一位）。

    ``ROLE_SPIRIT`` 是叙白递进猫娘上下文的提醒语（"想写就调用 write_diary"这类），
    不是两个人的对话，占一个序号会让当天第 N 条指错（2026-12-29 实测：
    当天第 30 条是提醒语而不是对话）。
    """

    return [
        turn
        for turn in turns
        if turn.text
        and (include_system or turn.role != ROLE_SYSTEM)
        and (include_spirit or turn.role != ROLE_SPIRIT)
    ]


def numbered_turns(turns: Iterable[Turn]) -> list[tuple[int, Turn]]:
    """按时间排序后从 1 编号，返回 ``[(序号, Turn), …]``。

    "序号"是**当天第几条记录**：章节、日记、界面表格、给猫娘调取记录的工具
    全部用这一套编号，所以用户在章节里看到 ``#12`` 就能直接让猫娘取第 12 条。
    编号按时间顺序算，因此回填更早的历史会让后面几条的编号顺延。
    """

    return list(enumerate(sort_turns(turns), start=1))


def index_map(turns: Iterable[Turn]) -> dict[int, int]:
    """``id(turn) -> 序号``，方便渲染时按对象取号。"""

    return {id(turn): index for index, turn in numbered_turns(turns)}


def dedupe_turns(turns: Iterable[Turn]) -> list[Turn]:
    """按精确指纹 + 时间桶指纹去掉重复条目，保持输入顺序。"""

    seen_exact: set[str] = set()
    seen_loose: set[str] = set()
    kept: list[Turn] = []
    for turn in turns:
        if turn.is_empty():
            continue
        exact = turn.fingerprint()
        loose = turn.loose_key()
        if exact in seen_exact or loose in seen_loose:
            continue
        seen_exact.add(exact)
        seen_loose.add(loose)
        kept.append(turn)
    return kept


def roles_compatible(first: str, second: str) -> bool:
    """两个角色标注能否视为"同一句话"：相同，或其中一边还没识别出来。

    用途：``bus.conversations`` 不带角色，宿主对话存储带角色，同一句话在两条
    来源上角色标注不同（``unknown`` vs ``user``），跨来源去重要认得出它们是一条。
    """

    return first == second or first == ROLE_UNKNOWN or second == ROLE_UNKNOWN


def speaker_order(
    turns: Iterable[Turn],
    *,
    master_name: str = "主人",
    catgirl_name: str = "猫娘",
) -> list[tuple[str, int]]:
    """按出现次数返回说话人列表（次数降序）。

    说话人字段为空时回头用角色推断的显示名（主人 / 猫娘 / 记录），
    这样"出场"一行不会出现 ``unknown`` 这种内部标识。
    """

    counts: dict[str, int] = {}
    for turn in turns:
        key = turn.speaker or turn.display_speaker(
            master_name=master_name, catgirl_name=catgirl_name
        )
        if not key:
            key = turn.role
        counts[key] = counts.get(key, 0) + 1
    return sorted(counts.items(), key=lambda item: (-item[1], item[0]))
