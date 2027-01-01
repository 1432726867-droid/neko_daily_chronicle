"""文本解析与段落裁剪：日期 / 序号 / 口令 / 日记与备忘录正文。

从插件入口 ``__init__.py`` 拆出来的纯函数层：不碰插件状态、不依赖宿主 SDK，
只负责两件事——

1. 把主人/猫娘说的话收敛成结构化参数（``(日期, 序号说法)``、检索关键词、照片序号）；
2. 把每日日记、备忘录、聊天原文压成可以递给猫娘的纯正文（去标题、去旁白、按句截断）。

入口模块仍按原名再导出这些符号，``routers/`` 的 ``from .. import`` 与测试里的
``PLUGIN_MODULE.xxx`` 都不需要改。
"""

from __future__ import annotations

import calendar
import re
import time
from typing import Any

from . import harvest
from . import memo as memo_mod

#: 从日记开头抓心情：本地摘要写"心情推测：X"，模型日记写"> 😊 X ｜ 关键词：…"。
_MOOD_RE = re.compile(r"心情推测：(\S+)|> (\S+) (\S+) ｜")

#: 「爱妻日记」是每日日记的专用触发词：主人发送「爱妻日记」+日期时，
#: 才把那一天自动生成的日记递回给猫娘；平时对话里说「日记」都指猫娘自己那篇。
LOVE_DIARY_TRIGGER = "爱妻日记"
LOVE_DIARY_MAX_CHARS = 4000

#: 主人用「我曾经在10月6号第13条和你说过」这种说法引用某条原话时，
#: 插件直接把那条原文（说话人 + 原话）递回给猫娘，她不用再去查一次。
#: 有日期就够明确；没写日期时，要带上下面这些"在回忆"的词才触发，
#: 免得「第13条规则」这种普通句子被误当成引用。
REFERENCE_HINTS = ("说过", "聊过", "提过", "讲过", "原文", "念", "记得", "记录")
#: 「第N条」里的单位词。
REFERENCE_UNITS = ("条", "句", "行")
#: 序号：第13条 / 第十三句 / 最后一条 / 倒数第二条。
_TURN_INDEX_RE = re.compile(r"(?:倒数)?第\s*([0-9零〇一二三四五六七八九十百]+)\s*[条句行]")
_TURN_LAST_RE = re.compile(r"(?:倒数第\s*([0-9零〇一二三四五六七八九十百]+)\s*[条句行])|(最后\s*(?:一)?[条句行])")
#: 点名调用里可省略「第」：提到精灵名 + 条数（可带日期）即为调用，如「叙白12月14号115条」。
_TURN_BARE_INDEX_RE = re.compile(
    r"(?<![0-9零〇一二三四五六七八九十百])([0-9零〇一二三四五六七八九十百]+)\s*[条句行]"
)
#: 日期没写全时的补全规则：只写「14号」→ 本月；只写「12月」→ 今年；都没写 → 当日。
#: 补出来的日子如果还没到（在今天之后），按缺省的层级往前退一格：
#: 缺年 → 去年（「10月13号」在今年还没到，就指去年 10 月 13 号）；
#: 只缺月 → 上个月（「13号」在本月还没到，就指上个月 13 号）。
_DAY_ONLY_RE = re.compile(r"^([0-9零〇一二三四五六七八九十百]{1,3})\s*[号日]$")
#: 句子里"看起来写了日期"的线索（有月/号/日）：日期解析失败时用它判断
#: 这句是引用说错了日期，还是根本没写日期（没写才允许落到当日）。
_DAY_HINT_RE = re.compile(r"\d{1,2}\s*[月号日]")
_MONTH_ONLY_RE = re.compile(r"^(?:今年\s*)?([0-9零〇一二三四五六七八九十百]{1,3})\s*月$")
_TODAY_WORDS = ("今年", "本年", "本月", "这个月", "当月", "当日", "今天", "今日")
#: 「你想起 + 日期（+第N条）」：猫娘自己想起来的口吻，不带叙白前缀。
_REMEMBER_CUE_RE = re.compile(r"你(?:还|又)?(?:想|记)起")

#: 模糊回忆：主人只提一个关键词（「我说过油菜花吗」「还记得油菜花吗」）。
_MEMORY_CUE_RE = re.compile(
    r"(?:我说过|我提过|我讲过|我聊过|我跟你说过|我和你说过|和你说过|跟你说过"
    r"|我之前说过|我以前说过|我曾经说过|之前说过|以前说过"
    r"|还记不记得|记不记得|还记得|记得|记着)"
)
#: 从这句话里剥掉的口语词，剩下的就是检索关键词。
_MEMORY_NOISE = (
    "我跟你说过", "我和你说过", "我跟你讲过", "我跟你提过", "我之前说过", "我以前说过",
    "我曾经说过", "之前说过", "以前说过", "我说过", "我提过", "我讲过", "我聊过",
    "还记不记得", "记不记得", "你还记得", "你记得", "记得吗", "还记得",
    "的时候", "那会儿", "那次", "那个", "是不是", "有没有", "和你说过", "跟你说过",
    "曾经", "之前", "以前", "你说过", "说过", "提过", "讲过",
    "吗", "么", "嘛", "呢", "呀", "啊", "吧", "？", "?", "！", "!", "，", "。", "、", "…",
    "「", "」", "\u201c", "\u201d",
)
#: 剥完回忆词后剩下的主语碎片，不算关键词。
_MEMORY_SUBJECTS = ("我", "你", "咱", "他", "她", "它", "们", "我们", "你们", "咱们")
#: 模糊回忆里"发生了什么"的素材：优先模型写的日记，其次备忘录。
#: 日记头部这两句话决定了它是"模型叙事"还是"本地统计摘要"。
DIARY_LLM_MARK = "由 语言模型"
DIARY_LOCAL_MARK = "未调用语言模型"
#: 「发生了什么」最多多少字，按句号截断，不硬切。
HAPPENED_MAX_CHARS = 120
#: 备忘录段落的前缀。
MEMO_LINE_PREFIX = re.compile(r"^(?:先前对话的备忘录|备忘录|[-\u2013•·])\s*[:：]?\s*")
#: 备忘录段落开头的时间戳（「2026年10月18日19:30起，」「18:53，」），读起来没用，清掉。
MEMO_LEAD_TIME = re.compile(
    r"^(?:(?:\d{4}年)?\d{1,2}月\d{1,2}日(?:周[一二三四五六日])?"
    r"|(?:\d{4}年)?\d{1,2}[:：]\d{2}(?:[-–~～]\d{1,2}[:：]\d{2})?"
    r"|周[一二三四五六日])\s*"
    r"(?:起)?\s*[，,、:：]?\s*"
)
#: 备忘录是旁白体：出现这些字样越多，越不适合直接当"她说的"。
_NARRATION_MARKS = ("YUI", "称", "其", "它", "两人", "他")

#: 照片口令：要同时出现「照片/图片/相片」和「拿出来/发给我」这类动作词
#: （或点名「<精灵名> + 第N张」），如「叙白把12月18号 第一张照片拿出来」。
PHOTO_NOUNS = ("照片", "图片", "相片", "相册")
PHOTO_ACTION_WORDS = (
    "拿出来", "拿出", "拿来", "拿给我", "发给我", "发出来", "发一下", "发我",
    "给我看", "给我发", "调出来", "翻出来", "取出来", "亮出来", "看看",
)
#: 「第一张 / 倒数第二张」（量词 张/幅）。
_PHOTO_INDEX_RE = re.compile(r"(?:倒数)?第\s*([0-9零〇一二三四五六七八九十百]+)\s*[张幅]")
#: 「最后一张」。
_PHOTO_LAST_RE = re.compile(r"最后\s*(?:一)?\s*[张幅]")

#: 中文数字 → 阿拉伯数字（用于猫娘说"10月7号第13条"这类自然表达）。
_CN_DIGITS = {
    "零": 0, "〇": 0, "一": 1, "二": 2, "两": 2, "三": 3, "四": 4,
    "五": 5, "六": 6, "七": 7, "八": 8, "九": 9,
}

#: 相对日期的中文词（按本地"今天"换算；负数表示未来）。
_CN_RELATIVE_DAYS = {
    "今天": 0, "今日": 0,
    "昨天": 1, "昨日": 1,
    "前天": 2, "前日": 2,
    "明天": -1, "明日": -1,
    "后天": -2, "后日": -2,
    "大后天": -3,
}


def _chinese_to_int(text: Any) -> int | None:
    """把"13"或"十三""二十三""十"转成阿拉伯数字；无法识别返回 None。"""
    if text is None:
        return None
    raw = str(text).strip()
    if not raw:
        return None
    if raw.isdigit():
        return int(raw)
    if "十" in raw:
        left, _, right = raw.partition("十")
        tens = _CN_DIGITS.get(left, 1) if left else 1
        ones = _CN_DIGITS.get(right, 0) if right else 0
        return tens * 10 + ones
    if all(ch in _CN_DIGITS for ch in raw):
        # 纯中文数字拼接，如 二〇二六 → 2026
        value = 0
        for ch in raw:
            value = value * 10 + _CN_DIGITS[ch]
        return value
    if len(raw) == 1:
        return _CN_DIGITS.get(raw)
    try:
        return int(raw)
    except ValueError:
        return None


def _compose_date(year: int, month: int, day: int) -> str:
    """把 年/月/日 整数拼成 YYYY-MM-DD；非法返回空串。"""

    return time.strftime(
        "%Y-%m-%d",
        time.localtime(time.mktime((int(year), int(month), int(day), 0, 0, 0, 0, 0, -1))),
    )


def _today_text() -> str:
    """今天的 YYYY-MM-DD，用来判断补全出来的日期是不是还没到。"""

    return time.strftime("%Y-%m-%d", time.localtime())


def _last_day_of_month(year: int, month: int) -> int:
    """当月最后一天（退月时避免算出 2 月 30 号这种日子）。"""

    return calendar.monthrange(int(year), int(month))[1]


def _prefer_past(day_text: str, drop_month: bool = False) -> str:
    """补全出来的日期还没到（在今天之后）就往前退一格。

    ``drop_month`` 为真表示只缺月（「13号」），退一个月；否则是缺年（「10月13号」），退一年。
    退到的那个月没有这一天（上个月没有 31 号）就取当月最后一天；算不出来就原样返回。
    """

    if not day_text or day_text <= _today_text():
        return day_text
    try:
        year, month, day = (int(part) for part in day_text.split("-"))
        if drop_month:
            month -= 1
            if month < 1:
                month, year = 12, year - 1
        else:
            year -= 1
        day = min(day, _last_day_of_month(year, month))
        return _compose_date(year, month, day)
    except (ValueError, OverflowError, OSError):
        return day_text


def _normalize_day_text(text: str) -> str:
    """把用户/模型说的自然中文日期收敛成 YYYY-MM-DD。

    支持：今天/昨天/前天/明天/后天；M月D号或日；YYYY年M月D号或日；年月日里的中文数字
    （七月七号、十月七日、二〇二六年十月七日）也认。识别不了返回空串。

    日期没写全时按 今年 → 本月 → 当日 补全，补出来的日子如果还没到（在今天之后）
    就往前退一格：缺年退到去年、只缺月退到上个月（今年的 10 月 13 号还没到，
    主人说的「10月13号」自然指去年那次）。写明年月的（2026年10月13日 / 2030年3月）不倒退。
    """

    raw = str(text or "").strip()
    if not raw:
        return ""
    if raw in _CN_RELATIVE_DAYS:
        delta = _CN_RELATIVE_DAYS[raw]
        return time.strftime("%Y-%m-%d", time.localtime(time.time() - delta * 86400))
    if raw in _TODAY_WORDS:
        # 只写「今年/本月/当日」：年缺省=今年、月缺省=本月、日缺省=当日，最终都落到今天。
        return time.strftime("%Y-%m-%d", time.localtime())

    # 日期没写全时按 今年 → 本月 → 当日 的顺序补全；补出来还没到就退一格。
    now = time.localtime()
    day_only = _DAY_ONLY_RE.match(raw)
    if day_only is not None:
        day = _chinese_to_int(day_only.group(1))
        if day is not None:
            try:
                same_month = _compose_date(
                    now.tm_year,
                    now.tm_mon,
                    min(day, _last_day_of_month(now.tm_year, now.tm_mon)),
                )
                return _prefer_past(same_month, drop_month=True)  # 缺月 → 本月，还没到 → 上个月
            except (ValueError, OverflowError, OSError):
                pass
    month_only = _MONTH_ONLY_RE.match(raw)
    if month_only is not None:
        month = _chinese_to_int(month_only.group(1))
        if month is not None:
            try:
                filled = _compose_date(now.tm_year, month, now.tm_mday)  # 缺年→今年，缺日→当日
                # 明说「今年12月」就照今年算；只说「12月」而这个月还没到，就指去年那个月
                return filled if raw.startswith("今年") else _prefer_past(filled)
            except (ValueError, OverflowError, OSError):
                pass
    year_month = re.fullmatch(
        r"(\d{4}|[0-9零〇一二三四五六七八九十]{4})\s*年\s*([0-9零〇一二三四五六七八九十百]{1,3})\s*月",
        raw,
    )
    if year_month is not None:
        year = _chinese_to_int(year_month.group(1))
        month = _chinese_to_int(year_month.group(2))
        if year is not None and month is not None:
            try:
                return _compose_date(year, month, now.tm_mday)  # 缺日→当日
            except (ValueError, OverflowError, OSError):
                pass
    year_only = re.fullmatch(r"(\d{4})\s*年", raw)
    if year_only is not None:
        try:
            return _compose_date(int(year_only.group(1)), now.tm_mon, now.tm_mday)  # 缺月→本月、缺日→当日
        except (ValueError, OverflowError, OSError):
            pass

    # 按 年/月/日/号/-/. 切段，每一段用 _chinese_to_int 转阿拉伯。
    parts = re.split(r"[年月日号/\-\.]", raw)
    nums = [_chinese_to_int(part) for part in parts if part.strip()]
    try:
        if len(nums) == 2 and None not in nums:  # 月-日 → 今年（今年还没到就去年）
            month, day = nums
            return _prefer_past(_compose_date(now.tm_year, month, day))
        if len(nums) == 3 and None not in nums:  # 年-月-日
            return _compose_date(nums[0], nums[1], nums[2])
    except (ValueError, OverflowError, OSError):
        pass
    return ""


def parse_love_diary_request(text: str) -> str | None:
    """解析「爱妻日记」+日期的触发指令。

    返回 ``YYYY-MM-DD``（没写日期返回空串，表示今天）；不是「爱妻日记」
    指令时返回 ``None``。日期后面允许跟「的」「看看」这类口语词。
    """

    raw = str(text or "").strip()
    if not raw.startswith(LOVE_DIARY_TRIGGER):
        return None
    rest = raw[len(LOVE_DIARY_TRIGGER):].strip(":：,，.。!！~～ \t")
    # 剥掉口语化的尾巴/开头（「的」「看看」「念念」「给我」），只留下日期本身
    rest = re.sub(r"^(?:的|看看|念念|给我)+|(?:的|看看|念念|给我)+$", "", rest).strip()
    if not rest:
        return ""
    return _normalize_day_text(rest) or None


def _parse_turn_index(raw: Any, total: int = 0) -> int | None:
    """把「13」「第十三」「第13条」「最后一条」「倒数第二条」解析成当日序号。

    ``total`` 是当天总条数，只有"最后一条/倒数第N条"需要它；拿不到时这两种返回 None。
    """

    text = str(raw or "").strip()
    if not text:
        return None
    if "倒数" in text:
        if total <= 0:
            return None
        match = _TURN_INDEX_RE.search(text)
        behind = _chinese_to_int(match.group(1)) if match else 1
        return max(1, total - (behind or 1) + 1)
    if "最后" in text:
        return total or None
    match = _TURN_INDEX_RE.search(text)
    if match is not None:
        return _chinese_to_int(match.group(1))
    return _chinese_to_int(text)


def _reference_day(text: str, end: int) -> str:
    """在「第N条」之前的那半句里找最近说到的日期，返回 YYYY-MM-DD。"""

    head = text[:end]
    candidates: list[tuple[int, str]] = []
    for pattern in (
        re.compile(r"\d{4}\s*[-/年]\s*\d{1,2}\s*[-/月]\s*\d{1,2}\s*[日号]?"),
        re.compile(r"\d{1,2}\s*月\s*\d{1,2}\s*[号日]"),
        # 「10月30」这种省掉「号/日」的写法（「叙白10月30 第156条」），
        # 少了这一条会退回当日，取到今天的同号条目，内容完全不对。
        re.compile(r"\d{1,2}\s*月\s*\d{1,2}(?![0-9零〇一二三四五六七八九十百])"),
        re.compile(r"(?:今天|今日|昨天|昨日|前天|前日)"),
        # 只写「14号/14日」→ 本月（还没到→上个月）；只写「12月」→ 今年（还没到→去年，日缺省取当日）
        re.compile(r"(?<![0-9零〇一二三四五六七八九十百])[0-9零〇一二三四五六七八九十百]{1,3}\s*[号日]"),
        re.compile(r"(?<![0-9零〇一二三四五六七八九十百])[0-9零〇一二三四五六七八九十百]{1,3}\s*月(?!\s*[0-9零〇一二三四五六七八九十百])"),
    ):
        for match in pattern.finditer(head):
            candidates.append((match.end(), match.group(0)))
    if not candidates:
        return ""
    return _normalize_day_text(max(candidates, key=lambda item: item[0])[1])


def parse_turn_reference(text: str, spirit_name: str = "") -> tuple[str, str] | None:
    """解析「我曾经在10月6号第13条和你说过」这类引用。

    返回 ``(日期, 序号说法)``：日期没写时为空串（表示今天），序号说法交给
    ``_parse_turn_index`` 再解析（"最后一条"要知道当天总条数才能算）。
    不是引用时返回 ``None``——没日期、又没"说过/念/记得"这类词，就不算引用。

    点名调用：句中提到 ``spirit_name``（默认「叙白」，可改）且带条数
    （日期可省，省了按当日）时，即使没写「第」也算调用——
    如「叙白12月14号115条」→ ``(今年-12-14, "第115条")``（今年还没到就是去年-12-14）。
    """

    raw = str(text or "").strip()
    if not raw:
        return None
    index_match = _TURN_INDEX_RE.search(raw)
    last_match = _TURN_LAST_RE.search(raw)
    if index_match is not None and (last_match is None or index_match.start() <= last_match.start()):
        spec, begin = index_match.group(0), index_match.start()
    elif last_match is not None:
        spec, begin = last_match.group(0), last_match.start()
    else:
        # 点名调用：「<精灵名> + 日期 + 条数」，如「叙白12月14号115条」
        if spirit_name and spirit_name in raw:
            bare = _TURN_BARE_INDEX_RE.search(raw)
            if bare is not None:
                spec = f"第{bare.group(1)}条"
                day = _reference_day(raw, bare.start())
                if not day and _DAY_HINT_RE.search(raw):
                    return None
                return day, spec
        return None
    day = _reference_day(raw, begin)
    if not day:
        if not any(word in raw for word in REFERENCE_HINTS):
            return None
        # 写了日期却认不出来（如「10月32号」）：宁可不接，也别退回今天取错条目
        if _DAY_HINT_RE.search(raw):
            return None
    return day, spec


def parse_remember_request(text: str) -> tuple[str, str] | None:
    """解析「你想起10月10日的事」「你还记得10月10日第13条吗」。

    返回 ``(日期, 序号说法)``；序号可以没有（空串表示只想起那一天）。
    没有「你想起/你记起」或没有可识别的日期时返回 ``None``。
    """

    raw = str(text or "").strip()
    if not raw or _REMEMBER_CUE_RE.search(raw) is None:
        return None
    index_match = _TURN_INDEX_RE.search(raw)
    last_match = _TURN_LAST_RE.search(raw)
    if index_match is not None and (last_match is None or index_match.start() <= last_match.start()):
        spec, begin = index_match.group(0), index_match.start()
    elif last_match is not None:
        spec, begin = last_match.group(0), last_match.start()
    else:
        spec, begin = "", len(raw)
    day = _reference_day(raw, begin)
    if not day:
        # 「你想起的事，10月10日」这种日期在序号后面的说法也认
        day = _reference_day(raw, len(raw))
    if not day:
        return None
    return day, spec


def _parse_photo_index(raw: Any, total: int = 0) -> int:
    """把「第一张 / 第3张 / 最后一张 / 倒数第二张」解析成当天第几张（1 起）。

    没写序号默认第 1 张；「最后一张/倒数第N张」需要 ``total``，拿不到或越界返回 0。
    """

    text = str(raw or "").strip()
    if not text:
        return 1
    if "倒数" in text:
        if total <= 0:
            return 0
        match = _PHOTO_INDEX_RE.search(text)
        behind = _chinese_to_int(match.group(1)) if match else 1
        return max(1, total - (behind or 1) + 1)
    if "最后" in text:
        return total
    match = _PHOTO_INDEX_RE.search(text)
    if match is not None:
        return _chinese_to_int(match.group(1)) or 0
    return 0


def parse_photo_request(text: str, spirit_name: str = "") -> tuple[str, str] | None:
    """解析「<精灵名>把12月18号 第一张照片拿出来」这类拿照片的口令。

    返回 ``(日期, 序号说法)``：日期没写为空串（按当天），序号没写为空串（默认第 1 张）。
    不是拿照片的口令时返回 ``None``。序号口径与 ``_image_items`` 的列表顺序一致
    （同一天按上传时间倒序，也就是浏览页第一排从左到右）。
    """

    raw = str(text or "").strip()
    if not raw or not any(word in raw for word in PHOTO_NOUNS):
        return None
    if harvest.looks_like_host_prompt(raw):
        # 宿主把插件推的消息包成「======[系统通知] …」喂回来，回声里也带「第N张照片拿出来了」，
        # 不能再当成主人的口令处理。
        return None
    index_match = _PHOTO_INDEX_RE.search(raw)
    last_match = _PHOTO_LAST_RE.search(raw)
    if index_match is not None and (last_match is None or index_match.start() <= last_match.start()):
        spec, begin = index_match.group(0), index_match.start()
    elif last_match is not None:
        spec, begin = last_match.group(0), last_match.start()
    else:
        spec, begin = "", len(raw)
    has_action = any(word in raw for word in PHOTO_ACTION_WORDS)
    named = bool(spirit_name) and spirit_name in raw
    if not has_action and not (named and spec):
        return None
    day = _reference_day(raw, begin if spec else len(raw))
    if not day and spec:
        # 日期也可能写在序号后面（「第一张照片，12月18号的」）
        day = _reference_day(raw, len(raw))
    return day, spec


#: 「看礼物册」的说法里必须出现的名词。
GIFT_CALL_NOUNS = ("礼物册", "礼物单", "礼物本", "礼物", "券")
#: 「叙白，礼物」「看看礼物册」→ 整句就是清单口令。
_GIFT_LIST_RE = re.compile(r"^(?:看看|翻翻|打开|看一下|瞧瞧)?\s*(?:礼物册|礼物单|礼物本|礼物)$")
#: 「礼物第 3 件」「礼物 3」→ 点播某一件。
_GIFT_ITEM_RE = re.compile(
    r"^礼物\s*(?:第|#|＃)?\s*([0-9零〇一二三四五六七八九十百]+)\s*[件张个号条]?$"
)
#: 「看看撒娇券」「拿出那条围巾」→ 按名字点播。
_GIFT_NAMED_RE = re.compile(r"^(?:看看|翻出|拿出|打开|看一下)\s*(.{2,12})$")


def parse_gift_request(text: str, spirit_name: str = "") -> tuple[str, str] | None:
    """解析看礼物册的口令：「叙白，礼物」「礼物第 3 件」「看看撒娇券」。

    返回 ``("list", "")`` / ``("item", "序号")`` / ``("name", "名字")``；
    不是口令返回 ``None``。要求整句就是口令（剥掉称呼与语气词后），
    这样平时聊到「我送你一个礼物」不会误开礼物册。
    """

    raw = str(text or "").strip()
    if not raw or not any(word in raw for word in GIFT_CALL_NOUNS):
        return None
    if harvest.looks_like_host_prompt(raw):
        # 宿主把插件推的消息包成「======[系统通知] …」喂回来，别把自己的回声当口令。
        return None
    body = raw.strip(" ，,。.！!？?~～")
    if spirit_name:
        body = body.replace(spirit_name, "")
    body = body.strip(" ，,。.！!？?~～：:")
    body = re.sub(r"\s*(?:把|帮我|给我)$", "", body).strip()
    if _GIFT_LIST_RE.match(body):
        return "list", ""
    item = _GIFT_ITEM_RE.match(body)
    if item:
        return "item", item.group(1)
    named = _GIFT_NAMED_RE.match(body)
    if named:
        return "name", named.group(1).strip()
    if body.endswith("券") and 2 <= len(body) <= 12:
        return "name", body
    return None


def parse_memory_request(text: str) -> str | None:
    """「我说过油菜花吗」→ 关键词「油菜花」；不是模糊回忆时返回 ``None``。"""
    raw = str(text or "").strip()
    if len(raw) < 2 or len(raw) > 120:
        return None
    if parse_turn_reference(raw) is not None:  # 带序号的走精确分支
        return None
    if _MEMORY_CUE_RE.search(raw) is None:
        return None
    keyword = raw
    for word in sorted(_MEMORY_NOISE, key=len, reverse=True):
        keyword = keyword.replace(word, " ")
    # 剥完只剩"我 / 你"这类主语，不是关键词
    keyword = " ".join(
        part for part in " ".join(keyword.split()).split() if part not in _MEMORY_SUBJECTS
    ).strip()
    if len(keyword) < 2 or len(keyword) > 40:
        return None
    return keyword


def asks_recall(text: str) -> bool:
    """这句话是不是在"问"（而不是随口陈述）——只对问句回"没找到"。"""

    return bool(re.search(r"[吗么嘛?？]|记不记得|还记得", str(text or "")))


def diary_paragraphs(text: str) -> list[str]:
    """从每日日记里取**模型写的叙事段**；本地统计摘要返回空。"""

    if not text or DIARY_LOCAL_MARK in text or DIARY_LLM_MARK not in text:
        return []
    out: list[str] = []
    for block in re.split(r"\n\s*\n", text):
        seg = " ".join(block.split())
        if not seg or seg[0] in "#>|-" or seg.startswith("!"):
            continue
        if len(seg) < 20:  # 表格残留、短行都不算叙事段
            continue
        out.append(seg)
    return out


def diary_body(text: str) -> str:
    """每日日记 → 只留**正文**（叙事段落）。

    递给猫娘时只给正文：去掉标题行、``>`` 引用块（心情 / 关键词 / “由某某模型生成”声明）、
    分隔线、``### 当天数据`` 统计等生成细节；本地统计摘要（没有叙事段）返回空串。
    """

    raw = str(text or "").replace("\r\n", "\n").strip()
    if not raw:
        return ""
    for marker in ("### 当天数据", "###当天数据"):
        idx = raw.find(marker)
        if idx >= 0:
            raw = raw[:idx]
    blocks: list[str] = []
    for block in re.split(r"\n\s*\n", raw):
        kept: list[str] = []
        for line in block.splitlines():
            seg = line.strip()
            if not seg:
                continue
            if seg[0] in "#>|-!":
                continue
            kept.append(seg)
        para = " ".join(kept).strip()
        if len(para) >= 4:
            blocks.append(para)
    return "\n\n".join(blocks)


def memo_paragraphs(text: str) -> list[str]:
    """把备忘录切段：只取「当天记录」（跳过前情提要与分区标题），去前缀、去时间戳、丢重复段。"""

    raw = str(text or "")
    _, records = memo_mod.split_sections(raw)
    source = records if memo_mod.has_sections(raw) else raw
    seen: set[str] = set()
    out: list[str] = []
    for line in source.splitlines():
        if line.strip() in (memo_mod.PREFACE_HEAD, memo_mod.RECORDS_HEAD):
            continue
        seg = MEMO_LINE_PREFIX.sub("", line.strip()).strip()
        for _ in range(3):  # 「2026年10月24日周六23:17-23:46，」这种叠了两层
            trimmed = MEMO_LEAD_TIME.sub("", seg).strip()
            if trimmed == seg:
                break
            seg = trimmed
        if len(seg) < 15 or seg.startswith("用户编辑后"):
            continue
        if seg in seen:
            continue
        seen.add(seg)
        out.append(seg)
    return out


def narration_score(text: str) -> int:
    """旁白味有多重：第三人称字样越少，越像她自己说的话。"""

    return sum(str(text or "").count(mark) for mark in _NARRATION_MARKS)


def clip_sentence(text: str, limit: int = HAPPENED_MAX_CHARS) -> str:
    """按句号截断到 ``limit`` 以内，不硬切半句。"""

    body = " ".join(str(text or "").split()).strip()
    if len(body) <= limit:
        return body
    head = body[:limit]
    cut = max(head.rfind("。"), head.rfind("；"), head.rfind("！"), head.rfind("？"))
    if cut >= limit // 3:
        return head[: cut + 1]
    return head.rstrip("，、,;；") + "……"


def _as_tag_list(value: Any) -> list[str]:
    """把标签输入（字符串或列表）规整成去重后的标签列表。"""

    if isinstance(value, str):
        parts = re.split(r"[,，、;；\s]+", value)
    elif isinstance(value, (list, tuple, set)):
        parts = [str(item) for item in value]
    else:
        return []
    out: list[str] = []
    for part in parts:
        tag = part.strip()
        if tag and tag not in out:
            out.append(tag)
    return out


def _clamp_preface_text(text: str, limit: int = 120) -> str:
    """前情提要硬上限：优先在句末截断，兜底截断加省略号。"""

    clean = " ".join(str(text or "").split())
    clean = re.sub(r"^先前对话的备忘录\s*[:：]\s*", "", clean)
    if len(clean) <= limit:
        return clean
    cut = clean[:limit]
    best = -1
    for mark in "。！？!?…":
        pos = cut.rfind(mark)
        if pos >= max(limit // 2, 1) and pos > best:
            best = pos
    if best >= 0:
        return cut[: best + 1]
    return cut.rstrip("，,；;、：: ") + "…"


#: 前情提要（尾部截取）：目标长度、向前找断句点的最长搜索范围（含目标长度）。
PREFACE_TAIL_TARGET = 100
PREFACE_TAIL_MAX = 200
_PREFACE_BREAKS = "。！？!?…；;\n"


def _tail_preface_text(
    text: str, target: int = PREFACE_TAIL_TARGET, max_chars: int = PREFACE_TAIL_MAX
) -> str:
    """从宿主备忘录**末尾**取约 ``target`` 字前情提要：起点往前退到最近的断句点。

    原文不足 ``target`` 字就整段使用；超过时向前最多找 ``max_chars`` 字，
    找到断句点取「断句点之后到末尾」这一整句区间；找不到才退回尾部硬截。
    """

    clean = " ".join(str(text or "").split())
    clean = re.sub(r"^先前对话的备忘录\s*[:：]\s*", "", clean)
    target = max(1, int(target or PREFACE_TAIL_TARGET))
    if len(clean) <= target:
        return clean
    start = len(clean) - target
    floor = max(0, len(clean) - max(int(max_chars or PREFACE_TAIL_MAX), target))
    best = -1
    for index in range(start - 1, floor - 1, -1):
        if clean[index] in _PREFACE_BREAKS:
            best = index
            break
    if best >= 0:
        piece = clean[best + 1:].strip()
        if piece:
            return piece
    tail = clean[-target:].lstrip("，,；;、：: ")
    return "…" + (tail or clean[-target:])


#: 整理结果与原备忘录的最低实义字符重合率：概括改写会换掉大量原句，0.5 太严会把正常整理判成跑偏
MEMO_MIN_OVERLAP = 0.2


def _text_overlap(source: str, result: str) -> float:
    """原备忘录的实义字符有多大比例仍出现在结果里（防止模型返回无关内容）。"""

    ignored = set("，。！？、；：,.!?;: \t\r\n-—…（）()【】[]“”\"'‘’")
    source_chars = {ch for ch in source if ch not in ignored}
    if not source_chars:
        return 1.0
    result_chars = {ch for ch in result if ch not in ignored}
    return len(source_chars & result_chars) / len(source_chars)
