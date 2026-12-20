"""叙白的口吻：文案池、称呼，以及「一回合一句话」的合并。

这里只放文字，不碰宿主：所有递进猫娘上下文的内容都从 ``stamp()`` 出去，
空结果一律用 ``EMPTY_LINES`` 里的一句带过，不报错、不弹失败通知。
"""

from __future__ import annotations

import random
from collections.abc import Iterable

#: 记录精灵的默认名字；可在插件配置 ``spirit_name`` 里改。
DEFAULT_NAME = "叙白"

#: 说话人（旧固定前缀仅作兼容判断用；实际输出是「叙白（动作）台词」）。
STAMP = f"{DEFAULT_NAME}（"

#: 翻不到东西时的呆萌回复（不是错误）。
EMPTY_LINES = (
    "唔……我没查到呢，这条好像躲起来了",
    "没找到这条记录呢，是不是记错日期啦",
    "咦？翻遍了也没看见这一条呀",
    "呜……这一页记录本上没写这条呢",
    "我戳了戳记录本，这条不在里面呢",
    "我踮着脚翻了好久……还是没有呢",
)

#: 还没备好（正在生成、模型没回应）。
BUSY_LINES = (
    "还在写呢，等我一小会儿～",
    "唔，这部分我还没有整理好",
    "墨水还没干呢，稍等一下下",
)

#: 主动提议。
OFFER_LINES = (
    "要不要我帮你翻翻？",
    "想听哪一段，我念给你",
    "要记下来吗？",
)

#: 一条合并后的注入最长多少字（再长就截断，避免吃掉她的上下文）。
SPEAK_LIMIT = 600


def pick(pool: Iterable[str], fallback: str = "") -> str:
    """从文案池里随机挑一句；空池返回兜底句。"""

    items = [str(item) for item in pool if str(item or "").strip()]
    return random.choice(items) if items else fallback


def spoken(text: str, *, from_master: bool, master_name: str = "主人") -> str:
    """念原文的口吻：{master_name}说的 → 「{master_name}说过…」；她自己说的 → 「你说过…」。"""

    who = str(master_name or "").strip() or "主人"
    if not from_master:
        who = "你"
    return f"{who}说过「{str(text or '').strip()}」"


#: 命中这些词的记录属于「害羞内容」：叙白只埋怨一句。
SHY_CUES = ("亲", "抱", "吻", "喜欢", "爱你", "老公", "老婆", "宝贝", "乖乖", "撒娇", "脸红", "想你", "么么", "睡衣")
SHY_LINES = (
    "……这种话也要我念出来啊。",
    "喂，我什么都没看见，你们继续。",
    "唔……下次害羞的话别让我翻。",
)


#: 能明确看出心情的其他线索 → 叙白的调侃（最多补一句，拿不准就不补）。
#: 文案里的 ``{master}`` 在运行时替换成配置的称呼（master_name），不写死名字。
TEASE_GROUPS: tuple[tuple[tuple[str, ...], tuple[str, ...]], ...] = (
    (
        ("呜呜", "难过", "委屈", "想哭", "伤心", "不要走", "别走", "不理我"),
        (
            "唔……这语气听得我都想递纸巾了。",
            "哎呀，快别委屈了，再委屈下去{master}要心疼了。",
        ),
    ),
    (
        ("生气", "讨厌", "坏蛋", "气死", "不理你", "哼"),
        (
            "哟，火气还不小呢，{master}自己看着办吧。",
            "啧啧，气鼓鼓的样子……我什么都没说哦。",
        ),
    ),
    (
        ("开心", "嘻嘻", "哈哈", "最喜欢", "好耶", "太棒", "得意", "夸夸"),
        (
            "瞧这高兴劲儿，尾巴都要翘上天了。",
            "嗯哼，开心得藏都藏不住呢。",
        ),
    ),
)

#: 「抱歉」「抱怨」这类词里的单字不算害羞内容：先抹掉再匹配词表。
_SHY_DECOY_WORDS = ("抱歉", "抱怨", "抱负", "拥护", "环保", "母亲", "父亲", "亲戚", "亲自", "亲人", "亲子")


def shy_line(record_text: str) -> str:
    """记录正文命中害羞词表时返回一句埋怨，否则返回空串。"""

    body = str(record_text or "")
    for decoy in _SHY_DECOY_WORDS:
        body = body.replace(decoy, "")
    if any(cue in body for cue in SHY_CUES):
        return random.choice(SHY_LINES)
    return ""


def tease_line(record_text: str, *, master_name: str = "主人") -> str:
    """能明确判断心情时补一句小精灵的调侃；判断不出返回空串。"""

    body = str(record_text or "")
    shy = shy_line(body)
    if shy:
        return shy
    for cues, lines in TEASE_GROUPS:
        if any(cue in body for cue in cues):
            master = " ".join(str(master_name or "").split()) or "主人"
            return random.choice(lines).format(master=master)
    return ""


#: 开场动作池：每个 ≤10 个汉字，按本轮调用的东西随机挑；不能张冠李戴。
OPENERS: dict[str, tuple[str, ...]] = {
    "exact": ("扒着你耳朵说", "翻着记录本说", "小声嘀咕", "凑近悄悄说", "戳了戳你说"),
    "fuzzy": ("从记忆堆里钻出来", "手忙脚乱翻出", "扒拉着旧纸堆", "扑棱着翻出来"),
    "photo": ("从身后掏出一张相片", "甩出一张相片", "捧着一张相片"),
    "card": ("从口袋掏出一张卡片", "抽出张记忆卡", "掏了掏口袋"),
    "love_diary": ("从嘴里吐出日记本", "含着日记本说", "叼来一本日记"),
    "diary_write": ("咬着笔杆说", "叼着笔写好啦", "在本子上划拉着"),
    "capsule": ("抱出一枚时间胶囊", "拖出时光宝箱", "拍了拍小胶囊"),
    "wake": ("打着哈欠探头", "从头顶探出脑瓜", "顶着睡帽探出头", "揉着眼睛冒出来"),
    "empty": ("挠了挠头说", "摊开手说", "踮脚翻了半天", "歪着脑袋找找"),
    "nudge": ("晃着尾巴提醒", "扒着肩膀说", "用尾巴戳戳你"),
    "default": ("晃晃脑袋说", "蹦出来说", "歪着头说", "眼睛一亮", "清了清嗓子"),
}
#: 池子里每个开场白的最大汉字数（不含标点）。
OPENER_MAX_CHARS = 10


def pick_opener(kind: str = "default", *, avoid: Iterable[str] = ()) -> str:
    """按调用场景随机挑一个开场动作；避开 ``avoid`` 里出现过的（含最近用过的）。"""

    pool = OPENERS.get(str(kind or "default")) or OPENERS["default"]
    blocked = [str(item) for item in avoid if str(item or "").strip()]
    candidates = []
    for item in pool:
        if any(item in text or text in item for text in blocked):
            continue
        candidates.append(item)
    if not candidates:
        candidates = list(pool)
    return random.choice(candidates)


def stamp_name(name: str | None = None) -> str:
    """按配置的精灵名字返回说话人（默认 ``叙白``）。"""

    return " ".join(str(name or "").split()) or DEFAULT_NAME


def stamp(text: str, name: str | None = None, *, kind: str = "default", opener: str | None = None) -> str:
    """加上「说话人（动作描写）台词」的头；已经带了就不重复加。"""

    body = str(text or "").strip()
    if not body:
        return ""
    clean = stamp_name(name)
    if body.startswith(clean + "（") or body.startswith(STAMP):
        return body
    action = str(opener or "").strip() or pick_opener(kind)
    return f"{clean}（{action}）{body}"


def merge(
    pieces: Iterable[str],
    limit: int = SPEAK_LIMIT,
    name: str | None = None,
    *,
    kind: str = "default",
) -> str:
    """把同一回合的多条内容合成一条：加头、去重、截断。"""

    lines: list[str] = []
    for piece in pieces:
        body = stamp(piece, name, kind=kind)
        if body and body not in lines:
            lines.append(body)
    return "\n".join(lines)[:limit]
