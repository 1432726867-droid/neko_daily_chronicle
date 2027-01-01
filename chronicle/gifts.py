"""礼物册：主人送她的、她送主人的，还有一张张承诺券（撒娇券）。

设计要点：

* 一行一件，存在 ``gifts.jsonl``（跟记忆卡同级），按档案各存一份；
  改也走"追加新版本"，读时同 id 取 ``version`` 最大的一行 —— 误改能回滚，
  且不用重写整个文件（照 ``memories.py`` 的做法）；
* 两种 ``kind``：``item`` 实物/普通礼物，``coupon`` 承诺券（撒娇券那种）；
* 三态 ``status``：``draft`` 本地实时扫出来的草稿（模型可补全 / 润色 / 判否）、
  ``confirmed`` 主人手写或猫娘主动记的（模型只能填空白）、
  ``hidden`` 软删（模型不得恢复，文件里留着可追溯）；
* 序号 ``seq`` 按 ``(day, at, id)`` 从早到晚固定编号：新礼物只往后排，
  隐藏不会让旧号漂移，递给猫娘时她按序号点播；
* 小故事 40~100 字，``clamp_story`` 硬截断到 100；
* 本模块不调模型：实时识别 ``scan`` 是本地窄规则，模型批量抽取在日包里另做。

只依赖标准库，不 import 宿主 SDK。
"""

from __future__ import annotations

import json
import re
import time
from collections.abc import Iterable, Mapping, Sequence
from pathlib import Path
from typing import Any

from . import memories as memories_mod
from .models import local_day_key

GIFT_FILE_NAME = "gifts.jsonl"

#: 小故事（描写）长度：不足说明还没写，超过硬截断。
STORY_MIN, STORY_MAX = 40, 100
#: 物件名 / 券名。
NAME_MIN, NAME_MAX = 2, 20
#: 券面承诺。
REDEEM_MIN, REDEEM_MAX = 8, 40
#: 原话摘录、兑现备注。
QUOTE_MAX = 40
#: 日包一天最多新增几件（券不算，券只由人 / 猫娘主动发）。
PACK_DAILY_MAX = 3
#: 还没兑现的券最多几张。
COUPON_OPEN_LIMIT = 5
#: 清单里一次最多念几件。
LIST_LIMIT = 12
#: 故事与当天素材的二字切片重合度低于这个值，视为跑题（防幻觉）。
OVERLAP_MIN = 0.25
#: 两个物件名算同一件的二元组重合度。
SIMILAR_NAME = 0.7

KINDS = ("item", "coupon")
STATUSES = ("draft", "confirmed", "hidden")
SIDES = ("master", "cat")
SOURCE_KINDS = ("chat", "daily_pack", "manual", "cat_tool")

#: 时间没记的条目排在当天最后，序号仍稳定。
_LATE_CLOCK = "99:99"

#: 「一个 / 一条 / 一束」这类量词，物件名前面要剥掉。
_MEASURE_RE = re.compile(
    r"^(?:一[个只条份张束盒包瓶件本台架双把块袋箱颗枚顶副套面]|"
    r"[0-9零一二两三四五六七八九十]+[个只条份张束盒包瓶件本台架双把块袋箱颗枚顶副套面])"
)
#: 模型/对话里的时间写法：「20:31」「20：31」「20点31」「晚上 8 点半」。
_CLOCK_RE = re.compile(r"(\d{1,2})\s*[:：点时]\s*(\d{1,2})?")
#: 「礼物 3」「第 3 件」「#3」这类按序号点播的写法（量词比记忆卡多一个「件」）。
GIFT_INDEX_RE = re.compile(r"^[\s#＃]*第?\s*([0-9零〇一二三四五六七八九十百]+)\s*[件张个号条]?\s*$")
#: 物件名前面常带的定语，洗掉才认得出是什么东西。
_CLAIM_LEAD_RE = re.compile(r"^(?:你送的|她送的|他送的|主人送的|猫娘送的|送给我的|我的|那个|这个|一件|几只)")
#: 物件名里出现这些代词就在前面截断（「围巾我一直戴着」→「围巾」）。
_OBJECT_PRONOUNS = ("我", "你", "她", "他", "它")

#: 送礼的说法。长串必须排在短串前面，否则「送给你了围巾」会吃成「了围巾」。
_GIFT_CLAIM_RE = re.compile(
    r"(?:送给你了|送给你|送给我了|送给我|送给|送你|送我|送了|"
    r"给你带了|给你带|给你买了|给你买|给你织了|给你织|给你做了|给你做|"
    r"给你准备了|给你准备|给我带了|给我带|给我买了|给我买|给我织了|给我织|"
    r"给我做了|给我做|给我准备了|给我准备|"
    r"递给你|递给我|塞给你|塞给我|拿给你|拿给我|我收到了|我收到|收下了)"
    r"(?:一[个只条份张束盒包瓶件本台架双把块袋箱颗枚顶副套面])?"
    r"([^\s，。！？、,.!?;；：:（）()「」『』\"'“”]{2,12})"
)
#: 这段是不是她送的。
_FROM_CAT_HEADS = ("送我", "给我", "递给我", "塞给我", "拿给我", "我收到", "收下")
#: 说法前面紧挨着这些词，就是在说愿望/假设，不是在送礼。
_CLAIM_NEGATIONS = ("想要", "想让", "要你", "如果", "要是", "下次", "以后", "没", "别", "不")
#: 物件名不能以动作开头（「送你回家」「给你讲故事」都不是礼物）。
_OBJECT_STOP_HEADS = ("回", "走", "讲", "说", "看", "听", "唱", "想", "玩", "写", "读", "猜", "试", "介绍", "表演")
#: 亲昵动作不算礼物（但吃的不排除：给她带的草莓蛋糕确实是礼物）。
_SMALL_OBJECTS = ("亲亲", "抱抱", "吻", "摸摸", "牵手", "夸夸", "哄哄", "抱一下", "亲一下", "看一眼")
#: 泛称，单独出现时没有信息量。
_VAGUE_OBJECTS = ("礼物", "小礼物", "东西", "惊喜", "心意", "表示")

#: 模型输出里「动作」的写法。
_ACTION_ALIASES = {    "新增": "add",
    "添加": "add",
    "新": "add",
    "add": "add",
    "补充": "update",
    "更新": "update",
    "修改": "update",
    "update": "update",
    "合并": "merge",
    "merge": "merge",
    "判否": "reject",
    "否定": "reject",
    "不是": "reject",
    "丢弃": "reject",
    "reject": "reject",
}
#: 模型输出里各字段的写法 → 内部键名。
_KEY_ALIASES = {
    "动作": "action",
    "名称": "name",
    "物件": "name",
    "礼物": "name",
    "券名": "name",
    "方向": "direction",
    "时间": "at",
    "故事": "story",
    "小故事": "story",
    "描写": "story",
    "原话": "quote",
    "对应": "target",
    "原因": "reason",
    "券面": "redeem_text",
    "承诺": "redeem_text",
}


def path_for(root: Path | str) -> Path:
    return Path(root) / GIFT_FILE_NAME


def clean_text(text: Any) -> str:
    """压掉多余空白，其余原样保留。"""

    return " ".join(str(text or "").split())


def clamp_story(text: Any) -> str:
    """小故事硬截断到 100 字：优先切在句末，其次逗号，实在没有才硬砍。"""

    body = clean_text(text)
    if len(body) <= STORY_MAX:
        return body
    head = body[:STORY_MAX]
    for marks in ("。！？…", "，；、"):
        cut = max(head.rfind(mark) for mark in marks)
        if cut >= STORY_MIN:
            return head[: cut + 1]
    return head


def normalize_clock(text: Any) -> str:
    """把「20:31」「20：31」「8点31」归一成 ``HH:MM``；认不出来返回空串。"""

    body = clean_text(text)
    if not body:
        return ""
    match = _CLOCK_RE.search(body)
    if not match:
        return ""
    hour = int(match.group(1))
    minute = int(match.group(2) or 0)
    if not (0 <= hour <= 23 and 0 <= minute <= 59):
        return ""
    return f"{hour:02d}:{minute:02d}"


# ── 读写 ────────────────────────────────────────────────────────────


def _sort_key(gift: Mapping[str, Any]) -> tuple[str, str, str]:
    return (
        str(gift.get("day") or ""),
        str(gift.get("at") or _LATE_CLOCK),
        str(gift.get("id") or ""),
    )


def normalize(record: Mapping[str, Any]) -> dict:
    """把一行原始记录补成完整条目（旧行缺字段也不会炸）。"""

    source = record.get("source") if isinstance(record.get("source"), Mapping) else {}
    kind = str(record.get("kind") or "item")
    status = str(record.get("status") or "confirmed")
    giver = str(record.get("from") or "master")
    if giver not in SIDES:
        giver = "master"
    receiver = str(record.get("to") or ("cat" if giver == "master" else "master"))
    if receiver not in SIDES:
        receiver = "cat" if giver == "master" else "master"
    source_kind = str(source.get("kind") or "manual")
    return {
        "id": str(record.get("id") or ""),
        "version": max(1, int(record.get("version") or 1)),
        "kind": kind if kind in KINDS else "item",
        "name": clean_text(record.get("name"))[:NAME_MAX],
        "from": giver,
        "to": receiver,
        "day": str(record.get("day") or ""),
        "at": normalize_clock(record.get("at")),
        "ts": float(record.get("ts") or 0.0),
        "story": clamp_story(record.get("story")),
        "quote": clean_text(record.get("quote"))[:QUOTE_MAX],
        "redeem_text": clean_text(record.get("redeem_text"))[:REDEEM_MAX],
        "redeemed": bool(record.get("redeemed")),
        "redeemed_day": str(record.get("redeemed_day") or ""),
        "redeemed_note": clean_text(record.get("redeemed_note"))[:QUOTE_MAX],
        "status": status if status in STATUSES else "confirmed",
        "source": {
            "kind": source_kind if source_kind in SOURCE_KINDS else "manual",
            "ref": str(source.get("ref") or "")[:60],
        },
        "created_at": float(record.get("created_at") or 0.0),
        "updated_at": float(record.get("updated_at") or 0.0),
    }


def assign_seq(gifts: Sequence[Mapping[str, Any]]) -> dict[str, int]:
    """按 ``(day, at, id)`` 从早到晚编号，返回 ``{id: 序号}``。

    隐藏的条目也参与编号，这样收起来一件不会让别的序号漂移；
    清单里只念最近几件，所以看到的序号可能不连续 —— 这是对的。
    """

    ordered = sorted(gifts, key=_sort_key)
    return {str(gift.get("id") or ""): index for index, gift in enumerate(ordered, 1)}


def append(path: Path | str, record: Mapping[str, Any]) -> None:
    file_path = Path(path)
    file_path.parent.mkdir(parents=True, exist_ok=True)
    with file_path.open("a", encoding="utf-8") as handle:
        handle.write(json.dumps(dict(record), ensure_ascii=False) + "\n")


def load(path: Path | str) -> dict:
    """读整个 JSONL，返回 ``{"gifts": [...最近在前], "raw": 行数}``。"""

    gifts: dict[str, dict] = {}
    total = 0
    file_path = Path(path)
    if not file_path.is_file():
        return {"gifts": [], "raw": 0}
    try:
        lines = file_path.read_text(encoding="utf-8", errors="replace").splitlines()
    except OSError:
        return {"gifts": [], "raw": 0}
    for line in lines:
        text = line.strip()
        if not text:
            continue
        total += 1
        try:
            record = json.loads(text)
        except ValueError:
            continue
        if not isinstance(record, dict):
            continue
        gift_id = str(record.get("id") or "")
        if not gift_id:
            continue
        old = gifts.get(gift_id)
        if old is None or int(record.get("version") or 0) >= int(old.get("version") or 0):
            gifts[gift_id] = normalize(record)
    ordered = sorted(gifts.values(), key=_sort_key, reverse=True)
    seq_by_id = assign_seq(ordered)
    for gift in ordered:
        gift["seq"] = seq_by_id.get(gift["id"], 0)
    return {"gifts": ordered, "raw": total}


def new_gift_id(day: str, existing: Iterable[Mapping[str, Any]]) -> str:
    """``g-20270101-02``：同一天里顺延，不依赖时间戳。"""

    prefix = "g-" + str(day or "").replace("-", "")
    used = {str(item.get("id") or "") for item in existing}
    index = 1
    while f"{prefix}-{index:02d}" in used:
        index += 1
    return f"{prefix}-{index:02d}"


def save(path: Path | str, gift: Mapping[str, Any]) -> dict:
    """写入一件：新条目 version=1，旧条目 version+1，只追加一行。"""

    data = load(path)
    record = normalize(gift)
    current = next(
        (item for item in data["gifts"] if item["id"] == record["id"]), None
    )
    if not record["id"]:
        record["id"] = new_gift_id(record["day"] or local_day_key(), data["gifts"])
    record["version"] = (int(current["version"]) if current else 0) + 1
    stamp = float(gift.get("updated_at") or time.time())
    record["updated_at"] = stamp
    if not record["created_at"]:
        record["created_at"] = float(current["created_at"]) if current else stamp
    append(path, record)
    return record


# ── 校验与去重 ──────────────────────────────────────────────────────


def similar_name(left: Any, right: Any) -> bool:
    """两个物件名算不算同一件：相同、互相包含，或二元组重合度 ≥ 0.7。"""

    first = clean_text(left).lower()
    second = clean_text(right).lower()
    if not first or not second:
        return False
    if first == second:
        return True
    if len(first) >= 2 and len(second) >= 2 and (first in second or second in first):
        return True
    return memories_mod.overlap(first, second) >= SIMILAR_NAME


def _check_name(name: Any) -> str:
    body = clean_text(name)
    if not body:
        return "empty_name"
    if len(body) < NAME_MIN:
        return "name_too_short"
    if len(body) > NAME_MAX:
        return "name_too_long"
    return ""


def _check_story(story: Any, material: str = "") -> str:
    """故事要么不写，要么写够 40 字且不跑题；返回错误码，空串表示可用。"""

    body = clamp_story(story)
    if not body:
        return "empty_story"
    if len(body) < STORY_MIN:
        return "story_too_short"
    if material and memories_mod.overlap(body, material) < OVERLAP_MIN:
        return "story_off_topic"
    return ""


def duplicates(
    gifts: Sequence[Mapping[str, Any]], name: Any, *, kind: str = "", skip_id: str = ""
) -> Mapping[str, Any] | None:
    """找同名（或高度相似）的一条；隐藏的不算重复。"""

    for gift in gifts:
        if gift.get("status") == "hidden":
            continue
        if skip_id and gift.get("id") == skip_id:
            continue
        if kind and gift.get("kind") != kind:
            continue
        if similar_name(name, gift.get("name")):
            return gift
    return None


def coupon_open_count(gifts: Sequence[Mapping[str, Any]]) -> int:
    return sum(
        1
        for gift in gifts
        if gift["kind"] == "coupon"
        and not gift["redeemed"]
        and gift["status"] != "hidden"
    )


# ── 增改删 ──────────────────────────────────────────────────────────


def add(
    path: Path | str,
    name: Any,
    *,
    day: str = "",
    at: str = "",
    story: str = "",
    quote: str = "",
    kind: str = "item",
    giver: str = "master",
    status: str = "confirmed",
    source_kind: str = "manual",
    source_ref: str = "",
    redeem_text: str = "",
    now: float | None = None,
) -> tuple[dict | None, str]:
    """新增一件礼物或一张券；返回 ``(记录, 错误码)``，成功时错误码为空串。"""

    error = _check_name(name)
    if error:
        return None, error
    title = clean_text(name)
    if kind not in KINDS:
        return None, "bad_kind"
    if giver not in SIDES:
        return None, "bad_direction"
    if status not in STATUSES:
        return None, "bad_status"
    data = load(path)
    gifts = data["gifts"]
    if duplicates(gifts, title, kind=kind) is not None:
        return None, "duplicate"
    promise = clean_text(redeem_text)
    if kind == "coupon":
        if len(promise) < REDEEM_MIN:
            return None, "redeem_too_short"
        if len(promise) > REDEEM_MAX:
            return None, "redeem_too_long"
        if coupon_open_count(gifts) >= COUPON_OPEN_LIMIT:
            return None, "coupon_limit"
    stamp = float(now) if now is not None else time.time()
    moment = day or local_day_key(stamp)
    record = {
        "id": new_gift_id(moment, gifts),
        "kind": kind,
        "name": title,
        "from": giver,
        "to": "cat" if giver == "master" else "master",
        "day": moment,
        "at": normalize_clock(at),
        "ts": stamp,
        "story": clamp_story(story),
        "quote": clean_text(quote)[:QUOTE_MAX],
        "redeem_text": promise if kind == "coupon" else "",
        "redeemed": False,
        "redeemed_day": "",
        "redeemed_note": "",
        "status": status,
        "source": {"kind": source_kind, "ref": source_ref},
        "created_at": stamp,
        "updated_at": stamp,
    }
    return save(path, record), ""


def edit(
    path: Path | str,
    gift_id: Any,
    *,
    name: Any = None,
    at: Any = None,
    story: Any = None,
    quote: Any = None,
    redeem_text: Any = None,
    redeemed: Any = None,
    note: str = "",
    now: float | None = None,
) -> tuple[dict | None, str]:
    """改一件礼物。``redeemed`` 只对券有效（传 True / False 都能改回来）。

    方向、种类、日期不动：那些是「谁送谁」的事实，改错了只能收起来重记。
    """

    target_id = clean_text(gift_id)
    if not target_id:
        return None, "not_found"
    data = load(path)
    target = next((item for item in data["gifts"] if item["id"] == target_id), None)
    if target is None:
        return None, "not_found"
    record = dict(target)
    record.pop("seq", None)
    if name is not None:
        error = _check_name(name)
        if error:
            return None, error
        title = clean_text(name)
        if duplicates(data["gifts"], title, skip_id=target_id) is not None:
            return None, "duplicate"
        record["name"] = title
    if at is not None:
        record["at"] = normalize_clock(at)
    if story is not None:
        record["story"] = clamp_story(story)
    if quote is not None:
        record["quote"] = clean_text(quote)[:QUOTE_MAX]
    if redeem_text is not None:
        if record["kind"] != "coupon":
            return None, "not_coupon"
        promise = clean_text(redeem_text)
        if len(promise) < REDEEM_MIN:
            return None, "redeem_too_short"
        if len(promise) > REDEEM_MAX:
            return None, "redeem_too_long"
        record["redeem_text"] = promise
    if redeemed is not None:
        if record["kind"] != "coupon":
            return None, "not_coupon"
        stamp = float(now) if now is not None else time.time()
        record["redeemed"] = bool(redeemed)
        record["redeemed_day"] = local_day_key(stamp) if redeemed else ""
        record["redeemed_note"] = clean_text(note)[:QUOTE_MAX] if redeemed else ""
    record["updated_at"] = float(now) if now is not None else time.time()
    return save(path, record), ""


def hide(
    path: Path | str, gift_id: Any, *, reason: str = "", now: float | None = None
) -> tuple[dict | None, str]:
    """收起来（软删）：状态改 hidden，文件里留着，模型不会把它再捞出来。"""

    target_id = clean_text(gift_id)
    if not target_id:
        return None, "not_found"
    data = load(path)
    target = next((item for item in data["gifts"] if item["id"] == target_id), None)
    if target is None:
        return None, "not_found"
    record = dict(target)
    record.pop("seq", None)
    record["status"] = "hidden"
    if reason:
        record["quote"] = (record.get("quote") or clean_text(reason))[:QUOTE_MAX]
    record["updated_at"] = float(now) if now is not None else time.time()
    return save(path, record), ""


def redeem(
    path: Path | str, query: Any, *, note: str = "", now: float | None = None
) -> tuple[dict | None, str]:
    """兑现一张券（只认券、只认还没兑现的）。"""

    data = load(path)
    found = resolve_gift(data["gifts"], query)
    gift = found.get("gift")
    if gift is None:
        return None, str(found.get("reason") or "not_found")
    if gift["kind"] != "coupon":
        return None, "not_coupon"
    if gift["redeemed"]:
        return None, "already_redeemed"
    return edit(
        path, gift["id"], redeemed=True, note=note, now=now
    )


# ── 查询与口播 ──────────────────────────────────────────────────────


def visible(
    gifts: Sequence[Mapping[str, Any]], *, include_hidden: bool = False
) -> list[Mapping[str, Any]]:
    return [gift for gift in gifts if include_hidden or gift["status"] != "hidden"]


def counts(gifts: Sequence[Mapping[str, Any]]) -> dict:
    rows = visible(gifts)
    return {
        "total": len(rows),
        "to_cat": sum(1 for gift in rows if gift["to"] == "cat"),
        "to_master": sum(1 for gift in rows if gift["to"] == "master"),
        "item": sum(1 for gift in rows if gift["kind"] == "item"),
        "coupon": sum(1 for gift in rows if gift["kind"] == "coupon"),
        "coupon_open": coupon_open_count(rows),
        "draft": sum(1 for gift in rows if gift["status"] == "draft"),
        "hidden": sum(1 for gift in gifts if gift["status"] == "hidden"),
    }


def _when(gift: Mapping[str, Any]) -> str:
    day = str(gift.get("day") or "")
    at = str(gift.get("at") or "")
    if day and at:
        return f"{day} {at}"
    return day or at or "时间没记"


def _name_score(name: Any, needle: str) -> float:
    target = clean_text(name).lower()
    if not target or not needle:
        return 0.0
    if target == needle:
        return 1.0
    if needle in target:
        return 0.9
    if target in needle:
        return 0.82
    return round(memories_mod.overlap(target, needle), 3) * 0.8


def resolve_gift(
    gifts: Sequence[Mapping[str, Any]], query: Any, *, limit: int = 3
) -> dict:
    """按「序号」或「名称」找一件礼物。

    返回 ``{"gift": 命中项或 None, "matches": 候选, "reason": ...}``；
    序号优先；名称模糊匹配太低的宁可不命中，多件贴得太近算 ``ambiguous``。
    """

    text = clean_text(query).strip("「」『』\"'“”‘’ ")
    if not text:
        return {"gift": None, "matches": [], "reason": "empty"}
    rows = visible(gifts)
    match = GIFT_INDEX_RE.match(text)
    if match:
        seq = memories_mod._cn_to_int(match.group(1))
        if seq is not None:
            for gift in rows:
                if int(gift.get("seq") or 0) == seq:
                    return {"gift": gift, "matches": [gift], "reason": "seq", "seq": seq}
            return {"gift": None, "matches": [], "reason": "no_seq", "seq": seq}
    needle = text.lower()
    scored = sorted(
        ((_name_score(gift.get("name"), needle), gift) for gift in rows),
        key=lambda pair: (pair[0], _sort_key(pair[1])),
        reverse=True,
    )
    matches = [gift for score, gift in scored[:limit] if score >= 0.35]
    if not scored or scored[0][0] < 0.4:
        return {"gift": None, "matches": matches, "reason": "no_match"}
    top = scored[0][0]
    if len(matches) > 1 and _name_score(matches[1].get("name"), needle) >= top - 0.05:
        return {"gift": None, "matches": matches, "reason": "ambiguous"}
    return {"gift": scored[0][1], "matches": matches, "reason": "name"}


def format_list(
    gifts: Sequence[Mapping[str, Any]],
    *,
    limit: int = LIST_LIMIT,
) -> str:
    """递给猫娘的礼物清单：只念最近几件，带稳定序号，让她挑一件再看故事。"""

    rows = visible(gifts)
    if not rows:
        return "礼物册还是空的，还没有谁送过谁东西呢。"
    ordered = sorted(rows, key=lambda gift: int(gift.get("seq") or 0))
    recent = ordered[-limit:] if limit > 0 else ordered
    keep = {int(gift.get("seq") or 0) for gift in recent}
    items = [
        gift for gift in ordered if gift["kind"] == "item" and int(gift.get("seq") or 0) in keep
    ]
    coupons = [
        gift
        for gift in ordered
        if gift["kind"] == "coupon"
        and not gift["redeemed"]
        and int(gift.get("seq") or 0) in keep
    ]
    lines: list[str] = []
    shown = 0
    for label, group in (
        ("我送你的", [gift for gift in items if gift["to"] == "cat"]),
        ("你送我的", [gift for gift in items if gift["to"] == "master"]),
    ):
        if not group:
            continue
        lines.append(f"{label}（{len(group)} 件）：")
        for gift in group:
            lines.append(f"{gift['seq']}. {gift['name']}（{_when(gift)}）")
            shown += 1
    if coupons:
        lines.append(f"还没兑现的券（{len(coupons)} 张）：")
        for gift in coupons:
            lines.append(f"{gift['seq']}. {gift['name']}（{_when(gift)}）")
            shown += 1
    total = len(rows)
    if total > shown:
        lines.append(f"…还有 {total - shown} 件没念出来。想看哪一件的小故事，就说它的序号。")
    else:
        lines.append("想看哪一件的小故事，就说它的序号。")
    return "\n".join(lines)


def format_gift(
    gift: Mapping[str, Any],
    *,
    master_name: str = "主人",
    catgirl_name: str = "猫娘",
) -> str:
    """把一件礼物排成能直接念给猫娘/主人的文字（含小故事）。"""

    names = {"master": master_name or "主人", "cat": catgirl_name or "猫娘"}
    is_coupon = gift.get("kind") == "coupon"
    head = "券" if is_coupon else "礼物"
    seq = gift.get("seq")
    lines = [
        f"{head} #{seq} · {gift.get('name') or '还没起名'}" if seq else f"{head} · {gift.get('name') or '还没起名'}"
    ]
    lines.append(f"时间：{_when(gift)}")
    lines.append(f"方向：{names.get(gift.get('from'), '主人')}送给{names.get(gift.get('to'), '猫娘')}")
    if gift.get("story"):
        lines.append(f"小故事：{gift['story']}")
    else:
        lines.append("小故事：还没写。")
    if is_coupon:
        lines.append(f"可以要求：{gift.get('redeem_text') or '（没写）'}")
        if gift.get("redeemed"):
            when = str(gift.get("redeemed_day") or "")
            lines.append("状态：已经兑现过了" + (f"（{when}）" if when else ""))
        else:
            lines.append("状态：还没兑现")
    return "\n".join(lines)


# ── 实时识别（本地窄规则，零模型） ──────────────────────────────────


def _object_name(raw: Any) -> str:
    """把正则捕到的片段洗成物件名；洗不出来说明这句不是送礼。"""

    body = clean_text(raw).strip("的了着过把啦呀呢哦")
    body = _CLAIM_LEAD_RE.sub("", body)
    body = _MEASURE_RE.sub("", body).strip()
    for pronoun in _OBJECT_PRONOUNS:
        pos = body.find(pronoun)
        if pos >= NAME_MIN:
            body = body[:pos]
            break
    body = body.strip("的了着过把啦呀呢哦")
    if len(body) < NAME_MIN or len(body) > NAME_MAX:
        return ""
    if body.startswith(_OBJECT_STOP_HEADS):
        return ""
    if any(word in body for word in _SMALL_OBJECTS):
        return ""
    if body in _VAGUE_OBJECTS:
        return ""
    return body


def scan(
    texts: Sequence[Any],
    existing: Sequence[Mapping[str, Any]] = (),
    *,
    day: str = "",
    at: str = "",
) -> list[dict]:
    """从对话原话里认出「送礼」的草稿；返回候选，不落盘、不播报、不调模型。

    规则刻意收窄：必须有给予动词 + 双人指向 + 能洗出来的物件名；
    愿望 / 假设 / 亲昵动作 / 泛称一律放过，宁可漏也不往礼物册里塞噪声。
    """

    rows = list(existing)
    candidates: list[dict] = []
    moment_day = day or local_day_key()
    for text in texts:
        sentence = clean_text(text)
        if not sentence:
            continue
        match = _GIFT_CLAIM_RE.search(sentence)
        if not match:
            continue
        prefix = sentence[max(0, match.start() - 6) : match.start()]
        if any(word in prefix for word in _CLAIM_NEGATIONS):
            continue
        name = _object_name(match.group(1))
        if not name:
            continue
        if duplicates(rows, name) is not None:
            continue
        from_cat = match.group(0).startswith(_FROM_CAT_HEADS)
        candidate = {
            "kind": "item",
            "name": name,
            "from": "cat" if from_cat else "master",
            "to": "master" if from_cat else "cat",
            "day": moment_day,
            "at": normalize_clock(at),
            "story": "",
            "quote": sentence[:QUOTE_MAX],
            "status": "draft",
            "source": {"kind": "chat", "ref": ""},
        }
        rows.append(candidate)
        candidates.append(candidate)
    return candidates


# ── 模型输出解析（日包） ────────────────────────────────────────────


def _split_pair(text: str) -> tuple[str, str]:
    for mark in ("：", ":"):
        pos = text.find(mark)
        if pos > 0:
            return text[:pos].strip(), text[pos + 1 :].strip()
    return "", ""


def parse_model_text(text: Any) -> list[dict]:
    """解析日包给的【礼物】段：每块以「- 动作：…」开头，其余是「键：值」。"""

    blocks: list[dict] = []
    current: dict | None = None
    for raw_line in str(text or "").replace("\r\n", "\n").split("\n"):
        line = raw_line.strip()
        if not line:
            continue
        key, value = _split_pair(line.lstrip("-•· ").strip())
        field = _KEY_ALIASES.get(key)
        if not field:
            continue
        if field == "action":
            current = {"op": _ACTION_ALIASES.get(value.strip().lower(), "")}
            blocks.append(current)
            continue
        if current is None:
            current = {"op": ""}
            blocks.append(current)
        current[field] = value
    return [block for block in blocks if block.get("op")]


def _clean_targets(raw: Any) -> list[str]:
    return [
        item
        for item in re.split(r"[、,，\s]+", str(raw or ""))
        if item.strip()
    ]


def apply_model_blocks(
    day: str,
    blocks: Sequence[Mapping[str, Any]],
    gifts: Sequence[Mapping[str, Any]],
    *,
    material: str = "",
    max_add: int = PACK_DAILY_MAX,
) -> dict:
    """把模型给的礼物块换算成落盘操作（本函数不写盘）。

    返回 ``{"add": [完整记录], "update": [{"id", "changes"}], "drop": [{"id", "reason"}],
    "errors": [{"op", "reason"}]}``；不合格的块只丢自己，不牵连其他。
    """

    rows = [dict(gift) for gift in gifts]
    by_id = {gift["id"]: gift for gift in rows}
    added: list[dict] = []
    updates: list[dict] = []
    drops: list[dict] = []
    errors: list[dict] = []

    def _story_of(block: Mapping[str, Any]) -> tuple[str, str]:
        body = clamp_story(block.get("story"))
        if not body:
            return "", "empty_story"
        if len(body) < STORY_MIN:
            return "", "story_too_short"
        if material and memories_mod.overlap(body, material) < OVERLAP_MIN:
            return "", "story_off_topic"
        return body, ""

    for block in blocks:
        op = block.get("op")
        if op == "reject":
            for target_id in _clean_targets(block.get("target")):
                target = by_id.get(target_id)
                if target is None or target["status"] != "draft":
                    errors.append({"op": op, "reason": "not_draft"})
                    continue
                drops.append({"id": target_id, "reason": clean_text(block.get("reason"))[:QUOTE_MAX]})
            continue
        if op == "merge":
            targets = [
                by_id[item]
                for item in _clean_targets(block.get("target"))
                if item in by_id and by_id[item]["status"] != "hidden"
            ]
            if len(targets) < 2:
                errors.append({"op": op, "reason": "need_two"})
                continue
            keeper = targets[0]
            best = max((gift.get("story") or "" for gift in targets), key=len, default="")
            merged_story = clamp_story(block.get("story") or best)
            changes: dict[str, Any] = {}
            if merged_story and merged_story != keeper.get("story"):
                changes["story"] = merged_story
            if changes:
                updates.append({"id": keeper["id"], "changes": changes})
            for extra in targets[1:]:
                drops.append({"id": extra["id"], "reason": "merged"})
            continue
        if op == "update":
            target = by_id.get(str(block.get("target") or "").strip())
            if target is None or target["status"] == "hidden":
                errors.append({"op": op, "reason": "not_found"})
                continue
            changes = {}
            story, story_error = _story_of(block)
            if story_error and story_error != "empty_story":
                errors.append({"op": op, "reason": story_error})
                continue
            # 已定稿的只填空白，草稿才允许整段改写。
            if story and (target["status"] == "draft" or not target.get("story")):
                changes["story"] = story
            name = clean_text(block.get("name"))
            if name and target["status"] == "draft" and name != target["name"]:
                if duplicates(rows, name, skip_id=target["id"]) is not None:
                    errors.append({"op": op, "reason": "duplicate"})
                    continue
                changes["name"] = name
            when = normalize_clock(block.get("at"))
            if when and not target.get("at"):
                changes["at"] = when
            if changes:
                updates.append({"id": target["id"], "changes": changes})
                target.update(changes)
            continue
        if op != "add":
            errors.append({"op": str(op or ""), "reason": "unknown_op"})
            continue
        if len(added) >= max(0, int(max_add)):
            errors.append({"op": op, "reason": "daily_limit"})
            continue
        error = _check_name(block.get("name"))
        if error:
            errors.append({"op": op, "reason": error})
            continue
        title = clean_text(block.get("name"))
        story, story_error = _story_of(block)
        if story_error:
            errors.append({"op": op, "reason": story_error})
            continue
        if duplicates(rows, title) is not None:
            errors.append({"op": op, "reason": "duplicate"})
            continue
        direction = clean_text(block.get("direction"))
        to_cat = any(word in direction for word in ("送猫娘", "给猫娘", "送给你", "给你的", "猫娘收"))
        to_master = any(
            word in direction for word in ("送主人", "给主人", "送我", "主人收", "她送", "你送")
        )
        giver = "cat" if (to_master and not to_cat) else "master"
        record = {
            "id": new_gift_id(day, rows + added),
            "kind": "item",
            "name": title,
            "from": giver,
            "to": "master" if giver == "cat" else "cat",
            "day": day,
            "at": normalize_clock(block.get("at")),
            "story": story,
            "quote": clean_text(block.get("quote"))[:QUOTE_MAX],
            "status": "confirmed",
            "source": {"kind": "daily_pack", "ref": day},
        }
        added.append(record)
        rows.append(dict(record))

    return {"add": added, "update": updates, "drop": drops, "errors": errors}


# ── 错误文案 ────────────────────────────────────────────────────────

ADD_ERROR_TEXT = {
    "empty_name": "礼物叫什么？总得有个名字",
    "name_too_short": f"名字至少 {NAME_MIN} 个字",
    "name_too_long": f"名字最多 {NAME_MAX} 个字，说短一点",
    "duplicate": "礼物册里已经有很接近的一件了",
    "bad_kind": "这种礼物类型不认识",
    "bad_direction": "得说清是谁送给谁的",
    "bad_status": "状态不对",
    "redeem_too_short": f"券上要写清能要求什么，至少 {REDEEM_MIN} 个字",
    "redeem_too_long": f"券面最多 {REDEEM_MAX} 个字",
    "coupon_limit": f"还没兑现的券已经有 {COUPON_OPEN_LIMIT} 张了，先兑现几张再说",
}

REDEEM_ERROR_TEXT = {
    "empty": "要兑现哪一张券？说个名字吧",
    "not_found": "礼物册里没找到这一件",
    "no_match": "礼物册里没找到这一件",
    "no_seq": "礼物册里没有这个序号",
    "ambiguous": "有好几件都对得上，说清楚是哪一件吧",
    "not_coupon": "这一件不是券，兑现不了",
    "already_redeemed": "这张券已经兑现过了",
}


def add_error_text(error: str) -> str:
    return ADD_ERROR_TEXT.get(error, f"记礼物失败：{error}")


def redeem_error_text(error: str) -> str:
    return REDEEM_ERROR_TEXT.get(error) or add_error_text(error)


__all__ = [
    "ADD_ERROR_TEXT",
    "COUPON_OPEN_LIMIT",
    "GIFT_FILE_NAME",
    "KINDS",
    "LIST_LIMIT",
    "NAME_MAX",
    "NAME_MIN",
    "PACK_DAILY_MAX",
    "QUOTE_MAX",
    "REDEEM_ERROR_TEXT",
    "REDEEM_MAX",
    "REDEEM_MIN",
    "SIDES",
    "SOURCE_KINDS",
    "STATUSES",
    "STORY_MAX",
    "STORY_MIN",
    "add",
    "add_error_text",
    "apply_model_blocks",
    "assign_seq",
    "clamp_story",
    "clean_text",
    "counts",
    "coupon_open_count",
    "duplicates",
    "edit",
    "format_gift",
    "format_list",
    "hide",
    "load",
    "new_gift_id",
    "normalize",
    "normalize_clock",
    "parse_model_text",
    "path_for",
    "redeem",
    "redeem_error_text",
    "resolve_gift",
    "save",
    "scan",
    "similar_name",
    "visible",
]
