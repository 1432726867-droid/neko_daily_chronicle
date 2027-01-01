"""拾光对话目录：命令解析、引用格式、行数据整理（纯逻辑，不碰 Tk）。"""

from __future__ import annotations

from collections.abc import Iterable, Sequence
from typing import Any

DEFAULT_COMMAND = "#拾光"
QUOTE_MARKER = "【拾光 · 回忆片段】"
DAY_PROMPT_MARKER = "【拾光 · 日期回顾】"
QUOTE_FOOTER = "（这是从拾光对话目录里翻出来的，想和你一起看看。）"
TOPIC_LEAD = "我翻到这一段，想和你聊聊："
TOPIC_FOOTER = "（不用马上接话，看到就好。）"
QUOTE_TEMPLATES = ("quote", "topic")
MAX_SEND_LINES = 16
MAX_SEND_CHARS = 2400
MAX_LINE_CHARS = 320


def mark_query(text: str, query: str, *, limit: int = 80) -> str:
    """在按钮/列表里用 ⟦ ⟧ 标出命中的关键词；不改变原文内容。"""

    body = " ".join(str(text or "").split())
    needle = str(query or "").strip()
    if not needle:
        return body[:limit] + ("…" if len(body) > limit else "")
    lowered = body.casefold()
    needle_lower = needle.casefold()
    position = lowered.find(needle_lower)
    if position < 0:
        return body[:limit] + ("…" if len(body) > limit else "")
    begin = max(0, position - max(10, limit // 2))
    end = min(len(body), position + len(needle) + max(10, limit // 2))
    snippet = body[begin:end]
    local = snippet.casefold().find(needle_lower)
    if local >= 0:
        snippet = (
            snippet[:local] + "⟦" + snippet[local:local + len(needle)] + "⟧" +
            snippet[local + len(needle):]
        )
    if begin > 0:
        snippet = "…" + snippet
    if end < len(body):
        snippet += "…"
    return snippet


def normalize_command(text: str) -> str:
    return " ".join(str(text or "").strip().split())


#: 自然说法只认这两种固定写法（外加配置里的 ``#拾光`` 这类命令），别的说法都不算，
#: 免得正常聊天里提到「拾光」就误开窗。前面的「叙白」用配置里的精灵名。
DEFAULT_SPIRIT_NAME = "叙白"

#: 命令末尾的语气词与标点：「打开拾光吧」「拾光 蛋糕呀」里的这些不算搜索词。
_QUERY_TRIM_CHARS = "吧呀啊哦嘛啦呢呗喵哈 ：:，,、-—。．.！!？?~～"


def _clean_query(text: str) -> str:
    """搜索词去掉首尾的标点和语气词，别让「打开拾光吧」去搜一个「吧」。"""

    query = str(text or "").strip()
    while query and query[-1] in _QUERY_TRIM_CHARS:
        query = query[:-1].strip()
    return query


def parse_command(
    text: str, command: str = DEFAULT_COMMAND, spirit_name: str = DEFAULT_SPIRIT_NAME
) -> str | None:
    """返回命令后面的搜索词；不匹配时返回 ``None``。

    只认三种写法，避免误触：
    1. 配置里的命令：``#拾光``、``#拾光 雨天``；
    2. ``打开拾光``、``打开拾光 雨天``；
    3. ``叙白打开拾光``（精灵名取配置 ``spirit_name``，``叙白`` 永远也认）。

    其余说法（「帮我打开拾光」「拾光 蛋糕」「启动拾光」…）一律不算命令。
    """

    body = normalize_command(text)
    if not body:
        return None
    prefix = normalize_command(command) or DEFAULT_COMMAND
    core = prefix.lstrip("#").strip() or DEFAULT_COMMAND.lstrip("#")
    lowered = body.casefold()
    if lowered.startswith(prefix.casefold()):
        return _clean_query(body[len(prefix):].lstrip(" ：:，,、-—"))
    spirit = normalize_command(spirit_name) or DEFAULT_SPIRIT_NAME
    heads = [f"打开{core}", f"{DEFAULT_SPIRIT_NAME}打开{core}"]
    if spirit != DEFAULT_SPIRIT_NAME:
        heads.append(f"{spirit}打开{core}")
    for head in heads:
        if lowered.startswith(head.casefold()):
            return _clean_query(body[len(head):].lstrip(" ：:，,、-—"))
    return None


def is_catalog_quote(text: str) -> bool:
    return normalize_command(text).startswith(QUOTE_MARKER)


def is_catalog_injection(text: str) -> bool:
    """拾光送进聊天的引用/日期引子：不再写回原始记录，避免重复。"""

    body = normalize_command(text)
    return body.startswith(QUOTE_MARKER) or body.startswith(DAY_PROMPT_MARKER)


def _clean_line(text: Any, limit: int = MAX_LINE_CHARS) -> str:
    line = " ".join(str(text or "").split())
    if limit and len(line) > limit:
        line = line[:limit] + "……"
    return line


def _sort_rows(rows: Iterable[dict]) -> list[dict]:
    return sorted(
        (row for row in rows if isinstance(row, dict)),
        key=lambda item: (str(item.get("date") or ""), int(item.get("index") or 0)),
    )


def format_quote(
    rows: Sequence[dict],
    *,
    master_name: str = "主人",
    catgirl_name: str = "猫娘",
    template: str = "quote",
    lead: str | None = None,
    footer: str | None = None,
) -> str:
    """把选中的对话行拼成送入聊天的一段引用。

    ``lead`` / ``footer`` 留空时用内置文案（引用模板只有结尾，话题模板有开头和结尾）；
    传空字符串表示"不要这一段"，方便在配置里把多余的提示语关掉。
    """

    ordered = _sort_rows(rows)
    if not ordered:
        return ""
    mode = template if template in QUOTE_TEMPLATES else "quote"
    if lead is None:
        lead = TOPIC_LEAD if mode == "topic" else ""
    if footer is None:
        footer = TOPIC_FOOTER if mode == "topic" else QUOTE_FOOTER
    kept: list[str] = []
    used_chars = len(QUOTE_MARKER) + len(footer) + len(lead) + 32
    previous = ""
    for row in ordered:
        text = _clean_line(row.get("text") or row.get("snippet"))
        if not text:
            continue
        role = str(row.get("role") or "")
        speaker = str(row.get("speaker") or (catgirl_name if role == "assistant" else master_name))
        date = str(row.get("date") or "")
        clock = str(row.get("time") or "")
        line = f"{date} {clock} {speaker}：{text}".strip()
        if line == previous:
            continue
        if len(kept) >= MAX_SEND_LINES or used_chars + len(line) > MAX_SEND_CHARS:
            break
        kept.append(line)
        previous = line
        used_chars += len(line) + 1
    if not kept:
        return ""
    lines = [QUOTE_MARKER]
    if lead:
        lines.append(lead)
    lines.extend(kept)
    omitted = len(ordered) - len(kept)
    if omitted > 0:
        lines.append(f"（后面还有 {omitted} 条没有放进来。）")
    lines.append(footer)
    return "\n".join(lines)


def format_day_prompt(day: str, *, turns: int = 0) -> str:
    """只选中一天时送入聊天的引子。"""

    suffix = f"（这一天有 {turns} 句）" if turns else ""
    return (
        f"{DAY_PROMPT_MARKER}\n"
        f"我想回顾 {day} 这一天的对话{suffix}，陪我一起看看好吗？"
    )


def row_key(row: dict) -> str:
    return f"{row.get('date') or ''}|{int(row.get('index') or 0)}|{row.get('time') or ''}"


def summarize_day_rows(rows: Sequence[dict]) -> str:
    if not rows:
        return "这一天没有记录。"
    first = rows[0]
    last = rows[-1]
    return (
        f"{first.get('date') or ''} 共 {len(rows)} 句，"
        f"从 {first.get('time') or '--:--'} 到 {last.get('time') or '--:--'}。\n"
        "双击日期行可以打开这一天的对话；也可以直接搜索关键词。"
    )


__all__ = [
    "DAY_PROMPT_MARKER",
    "DEFAULT_COMMAND",
    "MAX_SEND_CHARS",
    "MAX_SEND_LINES",
    "QUOTE_FOOTER",
    "QUOTE_MARKER",
    "QUOTE_TEMPLATES",
    "format_day_prompt",
    "format_quote",
    "is_catalog_injection",
    "is_catalog_quote",
    "mark_query",
    "normalize_command",
    "parse_command",
    "row_key",
    "summarize_day_rows",
]
