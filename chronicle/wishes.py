"""心愿单：猫娘自己写下的、想和主人一起完成的大事。

设计要点：

* 一条心愿一个 dict，整个列表存在 ``wishes.json``（跟记忆卡、胶囊同级），
  按档案各存一份；写盘走 ``store._atomic_write``，进程内锁复用 ``store._lock``；
* 只收「大一点的事」：日常亲昵和吃的直接拒绝；同一天最多新增一条，
  未达成最多 ``OPEN_LIMIT`` 条；
* 达成后不删除：打上 ``achieved`` 与达成日期，像人生清单一样留着；
* 判定达成有两条路：对话里出现「完成词 + 心愿关键词」时本地自动打钩
  （``scan``），或猫娘自己调工具 ``achieve`` 补漏。全程不调模型。
* 关键词按连接词/标点切成多段（``keywords_of``），判定用「整串出现或覆盖 7 成」，
  否则一句长心愿要一字不差说出来才算达成，自动打钩等于不生效。
"""

from __future__ import annotations

import json
import random
import re
import time
import uuid
from collections.abc import Mapping, Sequence
from pathlib import Path
from typing import Any

from .models import local_day_key

WISH_FILE_NAME = "wishes.json"
WISH_VERSION = 1

#: 还没实现的心愿最多几条；已经实现的不计入、也不设总上限（永久保留）。
OPEN_LIMIT = 12
TEXT_MIN = 4
TEXT_MAX = 40
#: 同一天最多新增一条，避免一冲动就把心愿单刷满。
DAILY_LIMIT = 1

#: 句子里出现这些词，才认为「这件事办成了」。
COMPLETION_CUES = (
    "达成",
    "实现",
    "成真",
    "完成",
    "做到",
    "办到",
    "兑现",
    "做好",
    "搞定",
    "弄好",
    "建成",
)
#: 完成词前面紧挨着这些字，视为否定（「还没实现」「没有达成」）。
NEGATIONS = ("没", "未", "不", "别", "无")

#: 一句心愿里的连接词/停顿：先按这些切开，再各自抽关键词。
#: 不切开的话「设计新家然后做小房子模型」会变成一个 18 字的整体关键词，
#: 只有一字不差说出来才算达成，等于自动打钩永远不生效。
WISH_SPLIT_RE = re.compile(r"[，,。.；;、！!？?~～｜|/\\\s]+|然后|接着|之后再|再去做|顺便|还有|以及")
#: 释义匹配：关键词被句子「覆盖」到多少才算同一件事（整串出现直接算命中）。
WISH_COVER_RATIO = 0.7

#: 日常亲昵与吃的，不算「大一点的事」。
SMALL_THINGS = (
    "亲亲",
    "亲一下",
    "亲一口",
    "抱抱",
    "抱一下",
    "摸摸",
    "牵手",
    "撒娇",
    "哄哄",
    "夸夸",
    "吃",
    "喝",
    "糖",
    "蛋糕",
    "零食",
    "奶茶",
    "火锅",
    "巧克力",
    "冰淇淋",
    "薯片",
    "饼干",
    "甜品",
    "宵夜",
)

#: 提取关键词时先去掉的口语/虚词（按长度从长到短替换）。
STOP_TOKENS = (
    "想去看",
    "想和",
    "想跟",
    "想要",
    "想去",
    "想有",
    "希望",
    "可以",
    "能不能",
    "一个",
    "一只",
    "一次",
    "一条",
    "一场",
    "一架",
    "一台",
    "一把",
    "一本",
    "一部",
    "一双",
    "一件",
    "一份",
    "一张",
    "一座",
    "一起",
    "我们",
    "和我",
    "跟你",
    "带我",
    "陪我",
    "主人",
    "猫娘",
    "想",
    "要",
    "去",
    "和",
    "跟",
    "看",
    "玩",
    "有",
    "在",
    "是",
    "就",
    "能",
    "的",
    "了",
    "吧",
    "呢",
    "啊",
    "呀",
    "我",
    "你",
    "他",
    "她",
    "它",
)

_NON_WORD_RE = re.compile(r"[^\w\u4e00-\u9fff]+")


def _path(store: Any) -> Path:
    return Path(store.root) / WISH_FILE_NAME


def _today(now: float | None = None) -> str:
    return local_day_key(now)


def clean_text(text: Any) -> str:
    """压掉多余空白，保留原话（不改标点，心愿是她自己写的）。"""

    return " ".join(str(text or "").split())


def keyword_of(text: Any) -> str:
    """从心愿里抽出用于匹配/去重的核心词：「想去海边玩」→「海边」。"""

    body = clean_text(text).lower()
    if not body:
        return ""
    for token in sorted(STOP_TOKENS, key=len, reverse=True):
        body = body.replace(token, "")
    body = _NON_WORD_RE.sub("", body)
    return body[:20] or _NON_WORD_RE.sub("", clean_text(text).lower())[:20]


def keywords_of(text: Any) -> list[str]:
    """一条心愿的全部候选关键词：「设计新家，然后做小房子模型」→ ``["设计新家", "做小房子模型", …]``。

    ``keyword_of`` 只给一个整串（存盘/展示用），对长句几乎不可能被对话原样命中；
    判定达成与打钩都改看这里的多个候选段。
    """

    body = clean_text(text).lower()
    if not body:
        return []
    keys: list[str] = []
    for part in WISH_SPLIT_RE.split(body):
        key = keyword_of(part)
        if len(key) >= 2 and key not in keys:
            keys.append(key)
    whole = keyword_of(body)
    if len(whole) >= 2 and whole not in keys:
        keys.insert(0, whole)
    return keys


def wish_keys(item: Mapping[str, Any]) -> list[str]:
    """一条心愿记录的候选关键词：存盘的 ``keyword`` 优先，再补按句切出来的段。"""

    keys: list[str] = []
    stored = str(item.get("keyword") or "").strip().lower()
    if len(stored) >= 2:
        keys.append(stored)
    for key in keywords_of(item.get("text")):
        if key not in keys:
            keys.append(key)
    return keys


def covered_length(key: str, sentence: str) -> int:
    """关键词在句子里的命中长度：整串出现算全长，部分覆盖 ≥7 成按比例折算，否则 0。"""

    if not key or not sentence:
        return 0
    if key in sentence:
        return len(key)
    if len(key) < 3:
        return 0
    grams = _bigrams(key)
    if not grams:
        return 0
    ratio = sum(1 for gram in grams if gram in sentence) / len(grams)
    if ratio < WISH_COVER_RATIO:
        return 0
    return int(len(key) * ratio)


def is_small_thing(text: Any) -> bool:
    """是不是日常亲昵/吃的这种「小事」。"""

    body = clean_text(text).lower()
    return any(word in body for word in SMALL_THINGS)


def _bigrams(text: str) -> set[str]:
    if len(text) < 2:
        return {text} if text else set()
    return {text[index : index + 2] for index in range(len(text) - 1)}


def similar(left: Any, right: Any) -> bool:
    """两条心愿算不算同一条：相同、互相包含，或二元组重合度 ≥ 0.6。"""

    first = clean_text(left).lower()
    second = clean_text(right).lower()
    if not first or not second:
        return False
    if first == second:
        return True
    if min(len(first), len(second)) >= 2 and (first in second or second in first):
        return True
    left_grams, right_grams = _bigrams(first), _bigrams(second)
    if not left_grams or not right_grams:
        return False
    return len(left_grams & right_grams) / len(left_grams | right_grams) >= 0.6


def _load(store: Any) -> dict:
    try:
        data = json.loads(_path(store).read_text(encoding="utf-8"))
    except (OSError, ValueError):
        data = {}
    if not isinstance(data, Mapping):
        data = {}
    items: list[dict] = []
    for raw in data.get("items") or []:
        if not isinstance(raw, Mapping):
            continue
        text = clean_text(raw.get("text"))
        if not text:
            continue
        items.append(
            {
                "id": str(raw.get("id") or ""),
                "text": text,
                "keyword": str(raw.get("keyword") or keyword_of(text)),
                "author": "master" if raw.get("author") == "master" else "cat",
                "created_day": str(raw.get("created_day") or ""),
                "created_at": float(raw.get("created_at") or 0),
                "achieved": bool(raw.get("achieved")),
                "achieved_day": str(raw.get("achieved_day") or ""),
                "achieved_at": float(raw.get("achieved_at") or 0),
                "achieved_note": str(raw.get("achieved_note") or ""),
            }
        )
    return {
        "version": WISH_VERSION,
        "last_nudge_id": str(data.get("last_nudge_id") or ""),
        "items": items,
    }


def _save(store: Any, data: dict) -> None:
    path = _path(store)
    with store._lock:
        path.parent.mkdir(parents=True, exist_ok=True)
        store._atomic_write(path, json.dumps(data, ensure_ascii=False, indent=2))


def list_items(store: Any) -> list[dict]:
    """全部心愿：未达成的按写下顺序在前，已达成的按达成日期倒序在后。"""

    data = _load(store)
    open_items = sorted(
        (item for item in data["items"] if not item["achieved"]),
        key=lambda item: item["created_at"],
    )
    done_items = sorted(
        (item for item in data["items"] if item["achieved"]),
        key=lambda item: (item["achieved_day"], item["achieved_at"]),
        reverse=True,
    )
    return [dict(item) for item in open_items + done_items]


def counts(store: Any) -> tuple[int, int]:
    """返回 ``(未达成, 已达成)`` 两条数。"""

    data = _load(store)
    done = sum(1 for item in data["items"] if item["achieved"])
    return len(data["items"]) - done, done


def write(
    store: Any, text: Any, *, now: float | None = None, author: str = "cat"
) -> tuple[dict | None, str]:
    """写一条心愿；返回 ``(记录, 错误码)``，成功时错误码为空串。

    ``author="master"`` 时是主人自己在浏览页添加：不受「每天一条」和
    「日常小事」限制，但仍检查字数、重复与未达成上限。
    """

    content = clean_text(text)
    if not content:
        return None, "empty_text"
    if len(content) < TEXT_MIN:
        return None, "too_short"
    if len(content) > TEXT_MAX:
        return None, "too_long"
    by_cat = author != "master"
    if by_cat and is_small_thing(content):
        return None, "small_thing"
    key = keyword_of(content)
    today = _today(now)
    data = _load(store)
    items = data["items"]
    for item in items:
        if similar(content, item["text"]) or similar(key, item["keyword"]):
            return None, "duplicate"
    if by_cat and sum(1 for item in items if item["created_day"] == today) >= DAILY_LIMIT:
        return None, "daily_limit"
    if sum(1 for item in items if not item["achieved"]) >= OPEN_LIMIT:
        return None, "open_limit"
    stamp = float(now) if now is not None else time.time()
    record = {
        "id": time.strftime("%Y%m%d-%H%M%S", time.localtime(stamp))
        + "-"
        + uuid.uuid4().hex[:6],
        "text": content,
        "keyword": key,
        "author": "master" if not by_cat else "cat",
        "created_day": today,
        "created_at": stamp,
        "achieved": False,
        "achieved_day": "",
        "achieved_at": 0.0,
        "achieved_note": "",
    }
    items.append(record)
    _save(store, data)
    return dict(record), ""


def edit(
    store: Any, wish_id: Any, text: Any, *, now: float | None = None
) -> tuple[dict | None, str]:
    """主人修改一条心愿的文字；达成状态与达成日期保持不变。"""

    target_id = clean_text(wish_id)
    if not target_id:
        return None, "not_found"
    content = clean_text(text)
    if not content:
        return None, "empty_text"
    if len(content) < TEXT_MIN:
        return None, "too_short"
    if len(content) > TEXT_MAX:
        return None, "too_long"
    data = _load(store)
    target = next((item for item in data["items"] if item["id"] == target_id), None)
    if target is None:
        return None, "not_found"
    key = keyword_of(content)
    for item in data["items"]:
        if item["id"] == target_id:
            continue
        if similar(content, item["text"]) or similar(key, item["keyword"]):
            return None, "duplicate"
    target["text"] = content
    target["keyword"] = key
    _save(store, data)
    return dict(target), ""


def _mark(item: dict, *, note: str, now: float | None = None) -> None:
    stamp = float(now) if now is not None else time.time()
    item["achieved"] = True
    item["achieved_day"] = _today(now)
    item["achieved_at"] = stamp
    item["achieved_note"] = clean_text(note)[:80]


def achieve(store: Any, query: Any, *, now: float | None = None) -> tuple[dict | None, str]:
    """按原文/关键词把一条未达成心愿打钩；返回 ``(记录, 错误码)``。"""

    asked = clean_text(query)
    if not asked:
        return None, "empty_query"
    asked_key = keyword_of(asked)
    data = _load(store)
    open_items = [item for item in data["items"] if not item["achieved"]]
    if not open_items:
        return None, "not_found"
    exact = next((item for item in open_items if item["id"] == asked), None)
    if exact is not None:
        target = exact
    else:
        scored: list[tuple[int, dict]] = []
        for item in open_items:
            keys = wish_keys(item)
            if asked == item["text"]:
                scored.append((10_000, item))
                continue
            same = next((key for key in keys if asked_key and key == asked_key), "")
            if same:
                scored.append((len(same) + 100, item))
                continue
            contains = [
                key
                for key in keys
                if len(key) >= 2 and asked_key and (key in asked_key or asked_key in key)
            ]
            if contains:
                scored.append((max(len(key) for key in contains), item))
                continue
            cover = max(
                (covered_length(key, asked.lower()) for key in keys), default=0
            )
            if cover:
                scored.append((cover, item))
        if not scored:
            scored = [(0, item) for item in open_items if similar(asked, item["text"])]
        if not scored:
            return None, "not_found"
        scored.sort(key=lambda pair: pair[0], reverse=True)
        if len(scored) > 1 and scored[1][0] == scored[0][0]:
            return None, "ambiguous"
        target = scored[0][1]
    _mark(target, note=asked, now=now)
    _save(store, data)
    return dict(target), ""


def has_completion_cue(sentence: Any) -> bool:
    """句子里有没有「办成了」的说法；紧挨着否定词的不算。"""

    lowered = clean_text(sentence).lower()
    for cue in COMPLETION_CUES:
        start = 0
        while True:
            pos = lowered.find(cue, start)
            if pos < 0:
                break
            prefix = lowered[max(0, pos - 6) : pos]
            if not any(neg in prefix for neg in NEGATIONS):
                return True
            start = pos + 1
    return False


def match_text(text: Any, items: Sequence[Mapping[str, Any]]) -> tuple[dict | None, bool]:
    """在一句话里找它达成了哪条心愿；返回 ``(命中项, 是否歧义)``。

    命中看候选关键词（``keywords_of``）：整串出现算全长，被句子覆盖 7 成以上
    按比例折算；这样「小房子模型做好了」也能对上「做小房子模型」那一段。
    """

    sentence = clean_text(text)
    if not sentence or not items or not has_completion_cue(sentence):
        return None, False
    lowered = sentence.lower()
    scored: list[tuple[int, Mapping[str, Any]]] = []
    for item in items:
        best = max((covered_length(key, lowered) for key in wish_keys(item)), default=0)
        if best:
            scored.append((best, item))
    if not scored:
        return None, False
    scored.sort(key=lambda pair: pair[0], reverse=True)
    if len(scored) > 1 and scored[1][0] == scored[0][0]:
        return None, True
    return dict(scored[0][1]), False


def scan(
    store: Any, texts: Sequence[Any], *, now: float | None = None
) -> list[dict]:
    """扫一批对话文本，把命中的心愿自动打钩；返回这次新达成的条目。"""

    data = _load(store)
    open_items = [item for item in data["items"] if not item["achieved"]]
    if not open_items:
        return []
    done: list[dict] = []
    for text in texts:
        item, ambiguous = match_text(text, open_items)
        if item is None or ambiguous:
            continue
        target = next(
            (entry for entry in open_items if entry["id"] == item["id"]), None
        )
        if target is None:
            continue
        _mark(target, note=str(text), now=now)
        done.append(dict(target))
        open_items = [entry for entry in open_items if entry["id"] != target["id"]]
    if done:
        _save(store, data)
    return done


def pick_nudge(
    store: Any, *, rng: Any = None, now: float | None = None
) -> tuple[dict | None, int]:
    """随机挑一条未达成心愿递给她，并记下这次挑的是哪条。

    「换一条」就是再调一次：会优先避开上次递过的那条。
    返回 ``(心愿, 未达成总数)``；一条都没有时返回 ``(None, 0)``。
    """

    data = _load(store)
    open_items = [item for item in data["items"] if not item["achieved"]]
    if not open_items:
        return None, 0
    last = str(data.get("last_nudge_id") or "")
    pool = [item for item in open_items if item["id"] != last] or open_items
    picker = rng or random
    item = picker.choice(pool)
    data["last_nudge_id"] = item["id"]
    _save(store, data)
    return dict(item), len(open_items)


WRITE_ERROR_TEXT = {
    "empty_text": "心愿内容不能为空",
    "too_short": f"心愿至少 {TEXT_MIN} 个字，说具体一点吧",
    "too_long": f"心愿最多 {TEXT_MAX} 个字",
    "small_thing": "亲亲抱抱和吃的就不用写进心愿单啦，想点真正想和主人一起完成的大事",
    "duplicate": "心愿单里已经有很接近的一条了，换一个吧",
    "daily_limit": "今天已经记过一条心愿了，明天再写新的吧",
    "open_limit": f"心愿单上已经有 {OPEN_LIMIT} 条还没实现的心愿，先把它们实现再说",
}

ACHIEVE_ERROR_TEXT = {
    "empty_query": "要打钩哪一条心愿？说个关键词或原话吧",
    "not_found": "心愿单里没找到这一条",
    "ambiguous": "有好几条都对得上，说清楚是哪一条吧",
}

EDIT_ERROR_TEXT = {
    "not_found": "心愿单里没找到这一条",
}


def write_error_text(error: str) -> str:
    return WRITE_ERROR_TEXT.get(error, f"记心愿失败：{error}")


def achieve_error_text(error: str) -> str:
    return ACHIEVE_ERROR_TEXT.get(error, f"打钩失败：{error}")


def edit_error_text(error: str) -> str:
    return EDIT_ERROR_TEXT.get(error) or write_error_text(error)


__all__ = [
    "ACHIEVE_ERROR_TEXT",
    "COMPLETION_CUES",
    "DAILY_LIMIT",
    "OPEN_LIMIT",
    "SMALL_THINGS",
    "STOP_TOKENS",
    "TEXT_MAX",
    "TEXT_MIN",
    "WISH_FILE_NAME",
    "WISH_VERSION",
    "achieve",
    "achieve_error_text",
    "clean_text",
    "counts",
    "covered_length",
    "edit",
    "edit_error_text",
    "has_completion_cue",
    "is_small_thing",
    "keyword_of",
    "keywords_of",
    "list_items",
    "match_text",
    "pick_nudge",
    "scan",
    "similar",
    "wish_keys",
    "write",
    "write_error_text",
]
