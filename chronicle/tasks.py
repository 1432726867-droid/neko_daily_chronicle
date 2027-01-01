"""缓存友好的一天任务集：同一个 system + 同一份素材包 + 各自的小尾巴。

用法约定：调用方把 ``SYSTEM`` 放进 ``system``，把 ``material`` 放进 user 前缀，
再在末尾拼本模块给出的某个 task。这样第 2 刀起整段前缀都命中缓存，
新增的调用只多付那几十个字的尾巴。

注意：**不要在 SYSTEM 里放日期、心情、当天状态**，否则跨天/跨任务都会失效。
"""

from __future__ import annotations

import re
from collections.abc import Mapping, Sequence
from typing import Any

from . import diary as diary_mod
from . import gifts as gifts_mod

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


PREFACE_TARGET_CHARS = 100


def preface_task(text: str, *, limit: int = PREFACE_TARGET_CHARS) -> str:
    """把宿主那整段「先前对话备忘录」压成约 100 字的前情提要。"""

    return "\n".join(
        [
            f"任务：把下面这段「先前对话的备忘录」压缩成约 {limit} 字的前情提要。",
            "要求：",
            "- 只交代之前发生过的主要事情（时间/人物/事件/结果），让读者知道来龙去脉即可；",
            "- 不要抒情、不评价、不编造，不要逐句照抄原文；",
            f"- 控制在一百字左右，最多不要超过 {limit + 40} 字（含标点）；",
            "- 只输出这一句话，不要标题、不要分点、不要解释。",
            f"\n原文：\n{str(text or '').strip()}",
        ]
    )


def memo_dialogue_task(
    day: str,
    dialogue: str,
    *,
    existing: str = "",
    max_items: int = 6,
    target_chars: int | None = None,
) -> str:
    """把当天新增的对话原话改写成「当天记录」：作文式第三人称叙述，篇幅约原文四分之一。

    模型输出比输入贵，提示词写细一点换稳定效果；``max_items`` 只为兼容旧调用保留。
    """

    body = str(dialogue or "").strip()
    source_chars = len(body)
    if target_chars is None:
        target_chars = max(120, int(source_chars * 0.25))
    target = max(80, int(target_chars))
    lines = [
        f"任务：把 {day} 新增的这几段对话，写成当天备忘录里的一段记叙。"
        "像写作文一样，用第三人称把这段里发生的事按时间顺序讲清楚。",
        f"篇幅：对话原文约 {source_chars} 字，成文必须控制在 {target} 字以内（约四分之一），"
        "这是硬要求；只写主要经过和结果，不要逐句复述每个小动作、每句话。",
        "要求：",
        "- 写成连贯、通顺的叙述句，句子之间要接得上；谁做了什么、结果如何写明白；",
        "- 只依据给出的对话，不抒情、不评价，不编造对话里没有的情节、物品、地点和人物关系；",
        "- 保留原来的称呼、人名、物件名和地点名，不要换说法，不要翻译；",
        "- 剧情转到另一件事、换了场景、或时间隔得较远时，就另起一行分段；"
        "一段只讲一件事，一般不超过 120 字；",
        "- 时间不必每句都标，在段落开头或需要交代时自然带出即可（如「傍晚七点多」）；",
        "- 不要照抄对话原句，不要用引号整句引用，"
        "不要写「14:30 黄豆粉：……」这种「时间 说话人：原话」的格式；",
        "- 只输出正文段落，不要标题、序号、项目符号或「- 」，不要解释；",
        "- 这段真的没什么可记（只有寒暄、测试）就只输出「无」。",
    ]
    prior = str(existing or "").strip()
    if prior:
        lines.append(f"\n当天已经记过的内容（不要重复）：\n{prior[-2000:]}")
    lines.append(f"\n新增的这几段对话原话（只作概括依据，不要照抄）：\n{body}")
    return "\n".join(lines)


_RAW_ECHO_RE = re.compile(r"^\d{1,2}[:：]\d{2}\s*[^\s：:]{1,16}\s*[：:]")
_ECHO_STRIP_RE = re.compile(r"[\s，。、；：！？,.;:!?…~～\"'“”‘’（）()\[\]【】]")


def filter_memo_echo(entries: str, raw_texts: Sequence[str] = ()) -> str:
    """丢掉照抄对话原话的条目：``HH:MM 说话人：……`` 形式，或与原文有整段雷同。"""

    raws: list[str] = []
    for raw in raw_texts or ():
        norm = _ECHO_STRIP_RE.sub("", str(raw or ""))
        if len(norm) >= 12:
            raws.append(norm)
    kept: list[str] = []
    for line in str(entries or "").splitlines():
        text = line.strip()
        if not text:
            continue
        body = text[1:].strip() if text.startswith("-") else text
        if _RAW_ECHO_RE.match(body):
            continue
        norm = _ECHO_STRIP_RE.sub("", body)
        echoed = False
        if len(norm) >= 12:
            for raw in raws:
                for start in range(0, len(norm) - 11, 4):
                    if norm[start : start + 12] in raw:
                        echoed = True
                        break
                if echoed:
                    break
        if echoed:
            continue
        kept.append("- " + body)
    return "\n".join(kept)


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


def gifts_task(
    day: str,
    *,
    pending: Sequence[Mapping[str, Any]] = (),
    max_add: int = gifts_mod.PACK_DAILY_MAX,
) -> str:
    """抽当天真实发生过的送礼，并顺手补全礼物册里缺的小故事。

    ``pending`` 只放需要补全的几条（草稿缺故事、或已定稿但故事空），
    有才拼进尾巴 —— 没有就是几十个字的小任务，前面整段素材照样命中缓存。
    """

    limit = max(0, int(max_add))
    lines = [
        f"任务：从 {day} 的素材里挑出这一天真正发生过的「送礼」：主人送给猫娘的、猫娘送给主人的。",
        f"只挑有具体物件的（围巾、蛋糕、手链、挂件这类；吃的算礼物，亲亲抱抱这类动作不算），"
        f"最多 {limit} 件，没有就只输出「无」。",
        "格式严格如下，每件一块，不要写别的内容：",
        "- 动作：新增",
        "  名称：物件名，2~20 字，不要带量词",
        "  方向：送猫娘 / 送主人",
        "  时间：HH:MM，素材里看不出来就留空",
        f"  故事：{gifts_mod.STORY_MIN}~{gifts_mod.STORY_MAX} 字的描写，写当时的样子或情形，"
        "不抒情、不评价、不编造素材里没有的东西",
        "  原话：最能说明这件礼物的一句原话，30 字以内",
    ]
    if pending:
        lines.append("")
        lines.append("礼物册里已经记下这几件，需要补全，不要重复新增：")
        for item in pending:
            when = " ".join(
                part
                for part in (str(item.get("day") or ""), str(item.get("at") or ""))
                if part
            )
            need = "故事已有，不要改写" if item.get("story") else "还没有故事"
            lines.append(
                f"- {item.get('id') or ''} {item.get('name') or ''}"
                f"（{when or '时间没记'}，{need}）"
            )
        lines.extend(
            [
                "要补全就另起一块：",
                "- 动作：补充",
                "  对应：上面那件的编号",
                f"  故事：{gifts_mod.STORY_MIN}~{gifts_mod.STORY_MAX} 字",
                "",
                "确认那件根本不是礼物（只是随口一说）才打「判否」：",
                "- 动作：判否",
                "  对应：编号",
                "  原因：一句话",
            ]
        )
    lines.append("不要新增承诺券（撒娇券那一类由主人自己发），也不要输出【礼物】以外的段落。")
    return "\n".join(lines)


def diary_style(config: Any) -> str:
    master = getattr(config, "master_name", "主人") or "主人"
    catgirl = getattr(config, "catgirl_name", "猫娘") or "猫娘"
    style = str(getattr(config, "diary_style", "first_person"))
    return diary_mod.STYLE_INSTRUCTIONS.get(
        style, diary_mod.STYLE_INSTRUCTIONS["first_person"]
    ).format(master=master, catgirl=catgirl)


def diary_word_limit(config: Any) -> int:
    return max(1, int(getattr(config, "diary_word_limit", 400) or 400))


def diary_segment_budget(config: Any, segments: int) -> int:
    """分段写时每段的字数目标：由全篇上限（默认 400 字）按段数平分，不超额。"""

    total = diary_word_limit(config)
    count = max(1, int(segments or 1))
    per = max(40, total // count)
    configured = int(getattr(config, "diary_segment_chars", 0) or 0)
    if configured > 0:
        per = min(configured, per)
    return per


def diary_full_task(config: Any) -> str:
    """整篇一次生成（不分段 / 骨架失败回退）——与分段任务共用同一段素材前缀。"""

    limit = diary_word_limit(config)
    return "\n".join(
        [
            diary_style(config),
            "任务：根据这份素材，写完整的一篇日记。",
            f"硬要求：正文（含标点）合计不超过 {limit} 字，超过就是不合格；不要逐句复述对话。",
            "严格按下面的格式输出：",
            "心情：<一个词，例如 开心/平静/疲惫/兴奋/焦虑/难过/生气/一般>",
            "关键词：<3~5 个词，用顿号或逗号分隔>",
            "---",
            "<日记正文>",
        ]
    )


def diary_outline_task(config: Any, *, segments: int = 3) -> str:
    return diary_style(config) + "\n" + diary_mod.build_outline_task(
        segments=segments, total_chars=diary_word_limit(config)
    )


def diary_segment_task(
    config: Any,
    index: int,
    total: int,
    hint: str,
    *,
    chars: int | None = None,
    outline_lines: Sequence[str] = (),
    previous_text: str = "",
) -> str:
    budget = int(chars) if chars else diary_segment_budget(config, total)
    return diary_style(config) + "\n" + diary_mod.build_segment_task(
        index,
        total,
        hint,
        chars=budget,
        total_chars=diary_word_limit(config),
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


def memo_cluster_task(day: str, clusters: list[list[str]]) -> str:
    """只让模型处理「本地判定为疑似重复」的几簇，其余条目原样保留、不进 prompt。

    这样输出从「整篇备忘录」降到「几行合并句」，模型的活也从「重写」变成「合并」：
    输入是几簇候选句（几百字），输出是同样行数的合并句。
    """

    lines = [
        f"任务：{day} 的备忘录里有几组意思重复的句子，请每组只留一句。",
        "要求：",
        "- 每组输出一句，必须覆盖这一组里出现过的**全部**信息；能直接选其中一句就选那句，然后把其余句子里的细节并进去；",
        "- 保留原来的说法、称呼、专名和称呼关系，不要换人称、不要改事实、不要补充没写过的内容；",
        "- 不要抒情、不要评价、不要加「今天」「总之」这类总结词；",
        f"- 严格输出 {len(clusters)} 行，行首写组号加「. 」，例如「1. 下午和猫娘在营地烤了小鱼」；",
        "- 不要输出别的任何内容，不要以「- 」开头。",
    ]
    for index, group in enumerate(clusters, start=1):
        lines.append(f"\n第 {index} 组：")
        lines.extend(f"- {item}" for item in group)
    return "\n".join(lines)


_CLUSTER_LINE_RE = re.compile(r"^\s*(\d{1,3})\s*[.、)）．]\s*(.+?)\s*$")


def parse_cluster_merges(raw: str, count: int) -> list[str] | None:
    """解析「组号. 合并句」；缺组、重号、空句都算失败（返回 None，调用方保留原文）。

    宁可整次放弃也不写回半成品：备忘录是章节与日记的素材，错一次会一路传下去。
    """

    if count <= 0:
        return None
    found: dict[int, str] = {}
    for line in (raw or "").splitlines():
        match = _CLUSTER_LINE_RE.match(line.strip())
        if not match:
            continue
        index = int(match.group(1))
        body = match.group(2).strip().lstrip("-•· ").strip()
        if 1 <= index <= count and body:
            found[index] = body
    if len(found) != count:
        return None
    return [found[index] for index in range(1, count + 1)]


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


def parse_gifts(raw: str) -> list[dict]:
    """解析礼物段：每块以「- 动作：…」开头，字段与动作交给 gifts 模块认。

    没写「动作」的块一律不认（宁可漏，也不把格式乱掉的输出写进礼物册）。
    """

    text = (raw or "").strip()
    if not text or text.startswith("无"):
        return []
    return gifts_mod.parse_model_text(text)
