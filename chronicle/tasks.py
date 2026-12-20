# -*- coding: utf-8 -*-
"""缓存友好的一天任务集：同一个 system + 同一份素材包 + 各自的小尾巴。

用法约定：调用方把 ``SYSTEM`` 放进 ``system``，把 ``material`` 放进 user 前缀，
再在末尾拼本模块给出的某个 task。这样第 2 刀起整段前缀都命中缓存，
新增的调用只多付那几十个字的尾巴。

注意：**不要在 SYSTEM 里放日期、心情、当天状态**，否则跨天/跨任务都会失效。
"""

from __future__ import annotations

import re
from collections.abc import Sequence
from typing import Any

from . import diary as diary_mod

#: 所有任务共用（跨天稳定、逐字节稳定）。改文案要升版本号。
SYSTEM = "\n".join(
    [
        "【写作规范 v1】",
        "你在一份「当天对话素材包」上工作，只依据素材里真实出现的内容，"
        "不编造、不补充未发生的情节；素材里没写的地点、物品、人物关系一律不写。",
        "保持原来的称呼与专名（人名、地名、物件名），不要翻译、不要改写成更文雅的说法。",
        "只输出本次任务要求的内容，不要解释、不要寒暄、不要重复素材原文，"
        "不要输出 Markdown 代码块。",
    ]
)


def title_task(day: str) -> str:
    return (
        f"任务：给 {day} 起一个章节标题。只输出标题本身，一行、8~16 字，"
        "要能看出那天最特别的事；不要用「整理」「总结」「本文」「日常」这类词，不要加引号。"
    )


def memo_task(day: str) -> str:
    return (
        f"任务：整理 {day} 的备忘录。合并内容重复或语义相同的条目，只保留信息最完整的一条；"
        "去掉口头禅、语气词和啰嗦表达；保留所有有效信息和事实，不要编造。"
        "如果素材里有【前情提要】分区，不要整理它、也不要把它写成条目，只整理当天的记录。"
        "每条单独一行、以「- 」开头，只输出这些行。"
    )


def memo_dialogue_task(
    day: str, dialogue: str, *, existing: str = "", max_items: int = 6
) -> str:
    """把当天新增的对话原话整理成「当天记录」条目（有模型时用，替代直接抄宿主快照）。"""

    lines = [
        f"任务：把 {day} 新增的对话原话整理成当天的备忘录记录。",
        "要求：",
        "- 每条单独一行，以「- 」开头：写清时间（如 14:30）、谁、做了什么或说了什么关键的话、结果如何；",
        "- 保留称呼和专名（人名、物件、地点按原话），不抒情、不评价、不编造；",
        f"- 只挑值得记的事，最多 {max_items} 条，琐碎寒暄可略过；",
        "- 只输出这些以「- 」开头的条目，不要标题、不要解释。",
    ]
    prior = str(existing or "").strip()
    if prior:
        lines.append(f"\n当天已经记过的内容（不要重复）：\n{prior[-2000:]}")
    lines.append(f"\n新增对话原话：\n{str(dialogue or '').strip()}")
    return "\n".join(lines)


def cards_task(day: str, *, min_cards: int = 1, max_cards: int = 2) -> str:
    low = max(0, int(min_cards))
    high = max(1, int(max_cards))
    if high < low:
        high = low
    return (
        f"任务：从 {day} 的素材里挑 {low}~{high} 张记忆卡（只挑最值得单独记住的事，"
        "不要为凑数硬写；没有就输出「无」）。格式严格如下，每张卡四行：\n"
        "- 标题：4~20 字，带区分信息\n"
        "  时间：\n  地点：只写素材里明确出现的地点，没有就留空\n"
        "  发生了什么：60~150 字，写清何时何地发生了什么、结果如何，不抒情不加比喻\n"
        "  标签：1~3 个短词，用顿号分隔"
    )


def diary_style(config: Any) -> str:
    master = getattr(config, "master_name", "主人") or "主人"
    catgirl = getattr(config, "catgirl_name", "猫娘") or "猫娘"
    style = str(getattr(config, "diary_style", "first_person"))
    return diary_mod.STYLE_INSTRUCTIONS.get(
        style, diary_mod.STYLE_INSTRUCTIONS["first_person"]
    ).format(master=master, catgirl=catgirl)


def diary_outline_task(config: Any, *, segments: int = 3) -> str:
    return diary_style(config) + "\n" + diary_mod.build_outline_task(segments=segments)


def diary_segment_task(
    config: Any,
    index: int,
    total: int,
    hint: str,
    *,
    chars: int = 220,
    outline_lines: Sequence[str] = (),
    previous_text: str = "",
) -> str:
    return diary_style(config) + "\n" + diary_mod.build_segment_task(
        index,
        total,
        hint,
        chars=chars,
        outline_lines=outline_lines,
        previous_text=previous_text,
    )


def diary_header(config: Any) -> str:
    """日记正文前的固定声明（拼在正文之前，不进模型）。"""

    return "心情：{mood}\n关键词：{keywords}\n---\n"


# ── 解析 ────────────────────────────────────────────────────────────


def parse_title(raw: str) -> str:
    """取第一行有效内容当标题，去掉引号/井号/序号，限制长度。"""

    for line in (raw or "").splitlines():
        text = line.strip().strip("#*`「」『』\"'“” ")
        text = text.lstrip("0123456789.、) ：:")
        text = text.strip()
        if text:
            return text[:30]
    return ""


def parse_memo(raw: str) -> str:
    """只保留「- 」开头的条目；没有条目前缀时按行清洗后兜底。"""

    lines: list[str] = []
    for line in (raw or "").splitlines():
        text = line.strip()
        if not text:
            continue
        if text.startswith(("-", "•", "·")):
            text = text.lstrip("-•· ").strip()
        # 去掉模型爱加的序号（1. / 1、/ (1)），避免写回后越叠越乱；
        # 只剥「序号+分隔符」，不能把「2026年12月17日…」的年份一起吃掉。
        text = re.sub(r"^(?:\d+|[一二三四五六七八九十]+)\s*[.、)）]\s*", "", text).strip()
        text = text.lstrip("(（ ").strip()
        if text:
            lines.append("- " + text)
    return "\n".join(lines)


def parse_cards(raw: str) -> dict:
    """把记忆卡文本包成【记忆卡】段，复用 memories 的分段解析。"""

    from . import memories as memories_mod

    text = (raw or "").strip()
    if not text or text.startswith("无"):
        return {"cards": []}
    return memories_mod.parse_sections("【记忆卡】\n" + text)
