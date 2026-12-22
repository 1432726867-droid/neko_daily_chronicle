"""「女儿」小实验：被启动词叫进三人对话、偶尔插一句的独立小角色。

这一块刻意做成独立模块，便于效果不好时整体删除：
- 纯逻辑，不 import 宿主 SDK，可脱宿主单测；
- 人设卡 / 记忆 / 状态全放在数据目录的 ``daughter/`` 下（card.json / memory.txt / state.json）；
- 主程序只留少数挂点（配置开关、路由入口调用、启动与配置热更新、低功耗心跳里的自动离场）。

规则（按 2026-12-22 的讨论）：
- 启动词 / 退出词「完整词」= 用户消息里连续出现整段文字即命中（退出词优先）；
- 启动词只把状态切成「运行」，不当场出声；退出词说完由女儿说一句离场的话；
- 运行态持久化，重载后延续；重载后不主动出声，等下一轮用户说话再找机会插嘴；
- 每轮用户说话时最多插一句；新用户消息一来，上一轮还没回来的生成直接作废；
- 模型超时 / 不可用 / 输出为空 → 保持静默；用户在生成期间又说了 3 轮也作废；
- 运行态超过 1 小时，或猫娘进入变猫模式 → 自动离场（静默，不出声）。
"""

from __future__ import annotations

import json
import os
import re
import time
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Mapping, Sequence

DIR_NAME = "daughter"
CARD_FILE = "card.json"
STATE_FILE = "state.json"
MEMORY_FILE = "memory.txt"

#: 运行态多久自动离场（秒）
AUTO_EXIT_SECONDS = 3600.0
#: 等猫娘把用户这句回完再插话；超过这么久还没回就直接生成
REPLY_WAIT_SECONDS = 4.0
#: 两次插话之间至少间隔多久（秒），避免用户连发几条时她句句都接
COOLDOWN_SECONDS = 20.0
#: 生成期间用户又说了这么多轮，这句就作废
STALE_ROUNDS = 3
#: 一句台词的硬上限（秒）
MAX_REPLY_CHARS = 60
#: 带给模型的最近对话条数
RECENT_TURN_LIMIT = 8
#: 句子太长时单条截断到这么多字（防止上下文被塞爆）
TURN_TEXT_LIMIT = 200
#: 记忆最多带入多少条 / 多少字
MEMORY_LIMIT = 12
MEMORY_CHARS = 600

DEFAULT_NAME = "小满"

DEFAULT_PERSONA = """你叫{name}，是这个家里的小女儿，和{master}、{catgirl}一起生活。
你活泼、爱撒娇，偶尔有点小傲娇，嘴上不饶人但很黏人。
你叫用户「{master}」，叫{catgirl}「姐姐」。
你说话口语化、短，像小孩子。
你不是助手，也不是谁的工具，只是这个家里的一员。"""

DEFAULT_START_WORDS = ("女儿回来啦", "女儿来啦", "女儿出来玩")
DEFAULT_EXIT_WORDS = ("女儿去玩吧", "女儿休息吧", "女儿拜拜")
DEFAULT_LEAVE_FALLBACK = "那我先去玩啦，想我了再叫我～"

DEFAULT_MEMORY_HEADER = """# 女儿的记忆：一行一条，和 AI 一起维护；# 开头的行不算。
# 例如：
# 爸爸最近在学 ESP32，晚上常加班
# 姐姐答应周末带我去公园
"""

_WORD_SPLIT_RE = re.compile(r"\s+")


def _clean_text(value: Any) -> str:
    return _WORD_SPLIT_RE.sub(" ", str(value or "")).strip()


def _clean_words(value: Any) -> list[str]:
    """整理成最多 3 个不重复的触发词；非法值回落到空表。"""

    if isinstance(value, str):
        items = [part for part in re.split(r"[,，\n]+", value)]
    elif isinstance(value, (list, tuple)):
        items = list(value)
    else:
        items = []
    out: list[str] = []
    for item in items:
        word = _clean_text(item)
        if word and word not in out:
            out.append(word)
        if len(out) >= 3:
            break
    return out


@dataclass
class DaughterCard:
    """人设卡：不变的设定 + 触发词（记忆单独放 memory.txt，方便人和 AI 一起改）。"""

    name: str = DEFAULT_NAME
    persona: str = DEFAULT_PERSONA
    start_words: list[str] = field(default_factory=lambda: list(DEFAULT_START_WORDS))
    exit_words: list[str] = field(default_factory=lambda: list(DEFAULT_EXIT_WORDS))
    leave_fallback: str = DEFAULT_LEAVE_FALLBACK
    max_chars: int = MAX_REPLY_CHARS
    recent_turns: int = RECENT_TURN_LIMIT

    def to_dict(self) -> dict[str, Any]:
        return {
            "name": self.name,
            "persona": self.persona,
            "start_words": list(self.start_words),
            "exit_words": list(self.exit_words),
            "leave_fallback": self.leave_fallback,
            "max_chars": self.max_chars,
            "recent_turns": self.recent_turns,
        }

    @classmethod
    def from_mapping(cls, data: Any) -> "DaughterCard":
        card = cls()
        if not isinstance(data, Mapping):
            return card
        name = _clean_text(data.get("name"))
        if name:
            card.name = name
        persona = str(data.get("persona") or "").strip()
        if persona:
            card.persona = persona
        if "start_words" in data:
            card.start_words = _clean_words(data.get("start_words"))
        if "exit_words" in data:
            card.exit_words = _clean_words(data.get("exit_words"))
        fallback = str(data.get("leave_fallback") or "").strip()
        if fallback:
            card.leave_fallback = fallback
        try:
            max_chars = int(data.get("max_chars") or MAX_REPLY_CHARS)
        except (TypeError, ValueError):
            max_chars = MAX_REPLY_CHARS
        card.max_chars = max(10, min(200, max_chars))
        try:
            recent = int(data.get("recent_turns") or RECENT_TURN_LIMIT)
        except (TypeError, ValueError):
            recent = RECENT_TURN_LIMIT
        card.recent_turns = max(0, min(30, recent))
        return card


@dataclass
class DaughterState:
    """运行状态：是否在场、这次在场从什么时候开始、上次开口时间。"""

    active: bool = False
    since: float = 0.0
    last_spoke_ts: float = 0.0

    def to_dict(self) -> dict[str, Any]:
        return {
            "active": bool(self.active),
            "since": float(self.since or 0.0),
            "last_spoke_ts": float(self.last_spoke_ts or 0.0),
        }

    @classmethod
    def from_mapping(cls, data: Any) -> "DaughterState":
        state = cls()
        if not isinstance(data, Mapping):
            return state
        state.active = bool(data.get("active", False))
        for key in ("since", "last_spoke_ts"):
            try:
                value = float(data.get(key) or 0.0)
            except (TypeError, ValueError):
                value = 0.0
            setattr(state, key, max(0.0, value))
        return state


# ── 文件 ────────────────────────────────────────────────────────────


def daughter_dir(data_root: Path | str) -> Path:
    return Path(data_root) / DIR_NAME


def ensure_files(data_root: Path | str) -> Path:
    """首次使用时写出人设卡与记忆模板；已存在则原样保留（不覆盖用户改动）。"""

    folder = daughter_dir(data_root)
    folder.mkdir(parents=True, exist_ok=True)
    card_path = folder / CARD_FILE
    if not card_path.exists():
        card_path.write_text(
            json.dumps(DaughterCard().to_dict(), ensure_ascii=False, indent=2),
            encoding="utf-8",
        )
    memory_path = folder / MEMORY_FILE
    if not memory_path.exists():
        memory_path.write_text(DEFAULT_MEMORY_HEADER, encoding="utf-8")
    return folder


def load_card(data_root: Path | str) -> DaughterCard:
    """读人设卡；文件缺失或损坏时回落默认值（不覆盖原文件，方便用户修）。"""

    path = daughter_dir(data_root) / CARD_FILE
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return DaughterCard()
    return DaughterCard.from_mapping(data)


def save_card(data_root: Path | str, card: DaughterCard) -> None:
    """保存人设卡（原子写）；文件格式与 card.json 一致，方便手改。"""

    folder = daughter_dir(data_root)
    folder.mkdir(parents=True, exist_ok=True)
    path = folder / CARD_FILE
    tmp = path.with_suffix(".json.tmp")
    tmp.write_text(json.dumps(card.to_dict(), ensure_ascii=False, indent=2), encoding="utf-8")
    os.replace(tmp, path)


def load_memory_text(data_root: Path | str) -> str:
    """原样读记忆文件文本（给浏览页编辑用，保留注释与空行）。"""

    path = daughter_dir(data_root) / MEMORY_FILE
    try:
        return path.read_text(encoding="utf-8", errors="replace")
    except OSError:
        return ""


def save_memory_text(data_root: Path | str, text: Any) -> None:
    folder = daughter_dir(data_root)
    folder.mkdir(parents=True, exist_ok=True)
    path = folder / MEMORY_FILE
    body = str(text or "").replace("\r\n", "\n").replace("\r", "\n").rstrip() + "\n"
    tmp = path.with_suffix(".txt.tmp")
    tmp.write_text(body, encoding="utf-8")
    os.replace(tmp, path)


def load_memory(data_root: Path | str) -> list[str]:
    """读记忆条目：一行一条，# 开头是注释；按条数与字数双重封顶（优先保留靠后的新条目）。"""

    path = daughter_dir(data_root) / MEMORY_FILE
    try:
        raw = path.read_text(encoding="utf-8", errors="replace")
    except OSError:
        return []
    items: list[str] = []
    for line in raw.splitlines():
        text = _clean_text(line)
        if not text or text.startswith("#"):
            continue
        items.append(text)
    picked: list[str] = []
    used = 0
    for item in reversed(items[-MEMORY_LIMIT:]):
        if used + len(item) > MEMORY_CHARS and picked:
            break
        picked.append(item)
        used += len(item)
    picked.reverse()
    return picked


def load_state(data_root: Path | str) -> DaughterState:
    path = daughter_dir(data_root) / STATE_FILE
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return DaughterState()
    return DaughterState.from_mapping(data)


def save_state(data_root: Path | str, state: DaughterState) -> None:
    folder = daughter_dir(data_root)
    folder.mkdir(parents=True, exist_ok=True)
    path = folder / STATE_FILE
    tmp = path.with_suffix(".json.tmp")
    tmp.write_text(json.dumps(state.to_dict(), ensure_ascii=False, indent=2), encoding="utf-8")
    os.replace(tmp, path)


# ── 触发词 ──────────────────────────────────────────────────────────


def match_words(text: str, words: Sequence[str]) -> str:
    """在句子里找完整出现的触发词（整段文字连续对应即命中），返回命中的第一个词。"""

    hay = _clean_text(text)
    if not hay:
        return ""
    for word in words:
        cleaned = _clean_text(word)
        if cleaned and cleaned in hay:
            return cleaned
    return ""


def detect_trigger(text: str, card: DaughterCard) -> tuple[str, str]:
    """返回 ("exit"|"start"|"", 命中的词)；同一句里退出词优先。"""

    hit = match_words(text, card.exit_words)
    if hit:
        return "exit", hit
    hit = match_words(text, card.start_words)
    if hit:
        return "start", hit
    return "", ""


# ── 状态判断 ────────────────────────────────────────────────────────


def should_auto_exit(state: DaughterState, now: float, cat_sleep: bool) -> bool:
    """运行态超 1 小时，或猫娘变猫（睡）了 → 自动离场。"""

    if not state.active:
        return False
    if cat_sleep:
        return True
    return state.since > 0 and (now - state.since) >= AUTO_EXIT_SECONDS


def in_cooldown(state: DaughterState, now: float) -> bool:
    return state.last_spoke_ts > 0 and (now - state.last_spoke_ts) < COOLDOWN_SECONDS


def is_stale(turn_seq_now: int, turn_seq_snapshot: int) -> bool:
    """生成期间用户又说了 >= STALE_ROUNDS 轮 → 作废。"""

    return (int(turn_seq_now) - int(turn_seq_snapshot)) >= STALE_ROUNDS


# ── 提示词与输出清理 ────────────────────────────────────────────────


def build_system(card: DaughterCard, *, master_name: str = "主人", catgirl_name: str = "猫娘") -> str:
    """人设卡正文；卡片里的 {name}/{master}/{catgirl} 占位符运行时替换成配置称呼。"""

    body = str(card.persona or "").strip()
    for key, value in (
        ("{name}", card.name),
        ("{master}", str(master_name or "主人")),
        ("{catgirl}", str(catgirl_name or "猫娘")),
    ):
        body = body.replace(key, value or "")
    return body


def format_turn_line(speaker: str, text: str) -> str:
    clean = _clean_text(text)
    if len(clean) > TURN_TEXT_LIMIT:
        clean = clean[:TURN_TEXT_LIMIT].rstrip() + "…"
    return f"{_clean_text(speaker) or '有人'}：{clean}"


def build_prompt(
    card: DaughterCard,
    memory: Sequence[str],
    recent_lines: Sequence[str],
    *,
    kind: str = "interject",
    master_name: str = "主人",
    catgirl_name: str = "猫娘",
    now_ts: float | None = None,
) -> str:
    """把「记忆 + 最近对话 + 此刻场景」拼成给模型的 user 消息（人设放在 system）。"""

    clock = time.strftime("%H:%M", time.localtime(float(now_ts or time.time())))
    parts: list[str] = []
    if memory:
        parts.append("【你记得的事】\n" + "\n".join(f"- {item}" for item in memory))
    if recent_lines:
        parts.append("【刚刚的对话】\n" + "\n".join(recent_lines))
    master = str(master_name or "主人")
    catgirl = str(catgirl_name or "猫娘")
    if kind == "leave":
        parts.append(
            f"【此刻】现在是 {clock}，{master}让你先离开一下。"
            f"用{card.name}的口吻说一句离场的话。"
        )
    else:
        parts.append(
            f"【此刻】现在是 {clock}，{master}和{catgirl}正在聊天。"
            f"{card.name}凑过来，自然地说一句。"
        )
    return "\n\n".join(parts)


def clean_reply(text: Any, name: str = "", max_chars: int = MAX_REPLY_CHARS) -> str:
    """把模型输出收拾成「一条聊天台词」：取第一行、去前缀/引号/列表符、限字数。

    这是从代码上保证「只回一条」，不靠提示词里写禁止句。
    """

    if not text:
        return ""
    lines = [ln.strip() for ln in str(text).replace("\r\n", "\n").replace("\r", "\n").split("\n")]
    line = next((ln for ln in lines if ln), "")
    if not line:
        return ""
    line = re.sub(r"^[#>*\-\u2022\s]+", "", line).strip()
    if name:
        prefix = re.escape(str(name).strip())
        line = re.sub(
            rf"^{prefix}\s*(?:（[^）]*）|\([^)]*\))?\s*[：:]\s*", "", line
        ).strip()
    line = re.sub(r"^[\"'“”‘’「」『』]+", "", line)
    line = re.sub(r"[\"'“”‘’「」『』]+$", "", line).strip()
    limit = max(10, int(max_chars or MAX_REPLY_CHARS))
    if len(line) > limit:
        cut = line[:limit].rstrip("，,、；;：: ")
        # 尽量在最近的句读处收尾，读起来不像被腰斩
        window = max(line.rfind(mark, 0, limit) for mark in "。！？!?～~…")
        if window >= max(6, limit // 2):
            cut = line[: window + 1]
        line = cut.strip()
    return line