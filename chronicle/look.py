"""只读检索的口播层：把「帮她找」查到的东西拼成一句 spoken。

从插件入口 ``__init__.py`` 拆出来的只读逻辑。这里只做「拿到的数据 → 给猫娘看的话」，
状态一律由调用方传进来（store / 图片列表 / 章节正文），所以能脱宿主单独跑。
``@llm_tool`` 装饰器所在的方法仍留在插件类上，它们只做参数校验与转调。

``empty`` 参数由调用方传入 ``_xubai_empty()`` 的结果（随机呆萌回复留在类里）。
"""

from __future__ import annotations

import asyncio
import json
from collections.abc import Callable, Iterable
from pathlib import Path
from typing import Any

from . import capsule as capsule_mod
from . import memories as memories_mod
from .models import local_day_key

#: 「找找/日记」这类词的剥离表：剩下的才当检索关键词。
LOOK_JUNK_WORDS = ("帮我", "一下", "那个", "那个呀", "吗", "呢", "吧", "呀", "的", "了", "我", "你")


def strip_look_noise(text: str, words: tuple[str, ...]) -> str:
    """从主人口语里剥掉"找找/日记"这类词，剩下的当检索关键词。"""

    result = str(text or "")
    for word in sorted(words, key=len, reverse=True):
        result = result.replace(word, " ")
    for junk in LOOK_JUNK_WORDS:
        result = result.replace(junk, " ")
    return " ".join(result.split())[:20]


def look_audit(data_root: Path | None, *, warn: Callable[..., Any] | None = None) -> dict:
    """彩蛋：今天被叫了多少次（读 ``tool_calls/<日>.jsonl``）。"""

    count = 0
    ok_count = 0
    try:
        path = Path(data_root or "") / "tool_calls" / f"{local_day_key()}.jsonl"
        if path.is_file():
            for line in path.read_text(encoding="utf-8").splitlines():
                if not line.strip():
                    continue
                count += 1
                try:
                    if json.loads(line).get("ok"):
                        ok_count += 1
                except Exception:  # noqa: BLE001 - 坏行不计
                    continue
    except Exception as exc:  # noqa: BLE001
        if warn is not None:
            warn("读工具调用记录失败：{}", exc)
    if not count:
        return {"spoken": "今天还没人叫我呢，我一直在这儿", "count": 0}
    return {
        "spoken": f"今天被叫了 {count} 次，其中 {ok_count} 次顺顺当当",
        "count": count,
        "ok": ok_count,
    }


def look_capsule(store: Any, *, empty: str = "") -> dict:
    """胶囊清单：到期没到期的各几枚。"""

    today = local_day_key()
    items = capsule_mod.list_all(
        store, today=today, include_text=False, include_locked=True
    )
    if not items:
        return {"spoken": empty, "found": False}
    opened = set(capsule_mod.opened_ids(store))
    lines = []
    for item in items[:5]:
        if item["locked"]:
            state = "还没到期"
        else:
            state = "已开启" if item["id"] in opened else "未开启"
        lines.append(
            f"- {item['author_name']} 封的，{item['unlock_day']} 解锁（{state}）"
        )
    pending = [
        item for item in items if not item["locked"] and item["id"] not in opened
    ]
    return {
        "spoken": f"一共 {len(items)} 枚胶囊（未开启 {len(pending)} 枚）：\n"
        + "\n".join(lines),
        "found": True,
        "total": len(items),
        "unopened": len(pending),
    }


def look_images(items: list[dict], target: str, *, empty: str = "") -> dict:
    """某天的图片清单（取前 3 张，用图片记忆当说明）。"""

    if not items:
        return {"spoken": empty, "found": False, "date": target}
    names = []
    for item in items[:3]:
        memory = str(item.get("memory") or item.get("filename") or "一张图")
        names.append(f"第{item.get('index') or 1}张：{memory[:40]}")
    return {
        "spoken": f"{target} 有 {len(items)} 张图：\n" + "\n".join(f"- {name}" for name in names),
        "found": True,
        "date": target,
        "count": len(items),
    }


def look_chapter(
    day: str,
    chapter_text: Callable[[str], str],
    raw_days: Iterable[str] | Callable[[], Iterable[str]],
    *,
    empty: str = "",
) -> dict:
    """章节摘要；没指定日期且今天还没生成时，退回最近有记录的那一天。"""

    target = day or local_day_key()
    body = chapter_text(target)
    if not body.strip() and not day:
        latest = list(raw_days() if callable(raw_days) else raw_days)
        if latest:
            target = latest[-1]
            body = chapter_text(target)
    if not body.strip():
        return {"spoken": empty, "found": False, "date": target}
    excerpt = " ".join(body.split())[:200]
    return {
        "spoken": f"{target} 这一章我抄好了：\n{excerpt}…",
        "found": True,
        "date": target,
        "chars": len(body),
    }


def look_diary_stats(store: Any) -> dict:
    """最近 30 天她自己写了多少篇日记、分布在几天里。"""

    stats = store.cat_diary_stats(days=30)
    return {
        "spoken": f"最近 30 天你写了 {stats.get('entries', 0)} 篇日记、"
        f"分布在 {stats.get('diary_days', 0)} 天里",
        "found": True,
        "stats": stats,
    }


async def look_throwback(store: Any, day: str, *, include_private: bool, empty: str = "") -> dict:
    """往年的这一天写过什么（按隐私配置过滤条目）。"""

    items = await asyncio.to_thread(
        store.cat_diary_throwback, day=day or local_day_key(), years=0
    )
    if not include_private:
        items = store.visible_entries(items, include_private=False)
    if not items:
        return {"spoken": empty, "found": False}
    first = items[0]
    return {
        "spoken": f"往年的这一天你写过 {len(items)} 篇，最近的一篇是 {first.get('date', '')}：\n"
        + str(first.get("text") or "")[:200],
        "found": True,
        "count": len(items),
    }


def look_memory_cards(
    cards: list[dict], query: str, *, empty: str = ""
) -> dict:
    """「找找记忆卡里写油菜花的那张」：按名称模糊翻卡。

    ``cards`` 是调用方已经读好的记忆卡列表（``_load_memory_cards()``）。
    """

    keyword = strip_look_noise(
        query, ("记忆卡", "卡片", "找找", "找", "搜一下", "搜搜", "查一下", "翻翻", "翻一下", "有没有")
    )
    if not keyword:
        active = [card for card in cards if not card.get("archived")]
        if not active:
            return {"spoken": empty, "found": False}
        lines = [f"#{card.get('seq')} {card.get('title', '')}" for card in active[:5]]
        return {
            "spoken": f"现在一共有 {len(active)} 张记忆卡：\n" + "\n".join(lines),
            "found": True,
            "total": len(active),
            "cards": [{"seq": card.get("seq"), "title": card.get("title")} for card in active[:5]],
        }
    resolved = memories_mod.resolve_card(cards, keyword)
    card = resolved.get("card")
    if card is None:
        return {
            "spoken": empty,
            "found": False,
            "keyword": keyword,
            "candidates": [
                {"seq": item.get("seq"), "title": item.get("title")}
                for item in (resolved.get("matches") or [])[:3]
            ],
        }
    return {
        "spoken": f"翻到这张记忆卡：\n{memories_mod.format_card(card)}",
        "found": True,
        "keyword": keyword,
        "seq": card.get("seq"),
        "title": card.get("title"),
    }


def read_cat_diary(store: Any, day: str, *, max_chars: int = 4000) -> dict:
    """读某天猫娘自己写的日记正文；没有就返回错误字典。"""

    text = store.read_cat_diary(day)
    entries = store.cat_diary_entries(day)
    body = "\n\n".join(
        str(entry.get("text") or "").strip()
        for entry in entries
        if str(entry.get("text") or "").strip()
    )
    if not text or not body:
        return {
            "output": {"date": day, "reason": "这一天还没有猫娘的日记"},
            "is_error": True,
            "error": "NO_DIARY",
        }
    # 只给日记正文：标题、时间/心情/标签这些元信息不传给猫娘
    return {"date": day, "kind": "cat_diary", "content": body[:max_chars]}


def read_love_diary(store: Any, day: str, *, body_of: Callable[[str], str], max_chars: int) -> dict:
    """读某天自动生成的每日日记正文（去标题/心情/统计）；没有就返回错误字典。"""

    text = store.read_diary(day)
    body = body_of(text or "")
    if not text or not body:
        return {
            "output": {"date": day, "reason": "这一天的每日日记还没有生成"},
            "is_error": True,
            "error": "NO_DIARY",
        }
    # 只给日记正文：标题、心情/关键词、生成声明、统计表都不传给猫娘
    return {
        "date": day,
        "kind": "love_diary",
        "content": body[:max_chars],
    }
