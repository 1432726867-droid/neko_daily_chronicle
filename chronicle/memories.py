"""记忆卡：一张卡 = 一段可被翻出来的记忆，存在一个 JSONL 里。

为什么不一张卡一个文件：卡片数量会随时间线性增长（三年上千张），
散落成小文件会拖慢目录扫描、备份同步和杀软实时扫描；JSONL 追加写、
整文件一次读入（几百张也就几百 KB），标题检索在内存里完成。

文件里有两类记录，靠 ``kind`` 区分：

* 卡片：``{"id": "m-20261009-01", ...}``
* 章节标题建议：``{"id": "t-2026-10-09", "kind": "title", "date": ..., "title": ...}``

保存是"追加一行 + 版本号自增"，读取时同 id 取版本号最大的一条；
这样误保存也能从历史行里捞回来，且不需要重写整个文件。

只依赖标准库，不 import 宿主 SDK。
"""

from __future__ import annotations

import json
import re
import time
from collections.abc import Iterable, Mapping, Sequence
from pathlib import Path
from typing import Any

FILE_NAME = "memories.jsonl"
SOURCE_KINDS = ("chapter", "diary", "neko_diary", "manual")
STATUSES = ("draft", "ok")

TITLE_MIN, TITLE_MAX = 4, 20
SUMMARY_MIN, SUMMARY_MAX = 30, 400
TIME_MAX, PLACE_MAX = 20, 30
OVERLAP_MIN = 0.35
SIMILAR_TITLE = 0.85

META_WORDS = ("以上", "本文", "综上", "总之", "总结如下")

SECTION_MEMO = "备忘录"
SECTION_TITLE = "章节标题"
SECTION_CARD = "记忆卡"
SECTION_RE = re.compile(r"^\s*[【\[]\s*(备忘录|章节标题|记忆卡)\s*[】\]]\s*$")
CARD_START_RE = re.compile(r"^\s*[-*·]?\s*标题\s*[：:]\s*(.+)$")
PUNCT_RE = re.compile(r"[\s，。！？、,.!?;；:：\"'“”‘’()（）\-—…]+")


def path_for(root: Path | str) -> Path:
    return Path(root) / FILE_NAME


# ── 读写 ────────────────────────────────────────────────────────────


def load(path: Path | str) -> dict:
    """读整个 JSONL，返回 ``{"cards": [...], "titles": {day: title}, "raw": n}``。"""

    cards: dict[str, dict] = {}
    titles: dict[str, str] = {}
    total = 0
    file_path = Path(path)
    if not file_path.is_file():
        return {"cards": [], "titles": {}, "raw": 0}
    try:
        lines = file_path.read_text(encoding="utf-8", errors="replace").splitlines()
    except OSError:
        return {"cards": [], "titles": {}, "raw": 0}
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
        if record.get("kind") == "title":
            day = str(record.get("date") or "")
            if day:
                titles[day] = str(record.get("title") or "")
            continue
        card_id = str(record.get("id") or "")
        if not card_id:
            continue
        old = cards.get(card_id)
        if old is None or int(record.get("version") or 0) >= int(old.get("version") or 0):
            cards[card_id] = normalize(record)
    ordered = sorted(cards.values(), key=lambda item: (item["date"], item["id"]), reverse=True)
    # 序号按时间从早到晚 1..N 固定下来：新增卡只会往后排，归档也不会让旧号漂移。
    seq_by_id = assign_seq(ordered)
    for card in ordered:
        card["seq"] = seq_by_id.get(str(card.get("id") or ""), 0)
    return {"cards": ordered, "titles": titles, "raw": total}


def assign_seq(cards: Sequence[Mapping[str, Any]]) -> dict[str, int]:
    """按 ``(date, id)`` 从早到晚编号，返回 ``{id: 序号}``（含归档卡，保证序号稳定）。"""

    ordered = sorted(
        cards,
        key=lambda item: (str(item.get("date") or ""), str(item.get("id") or "")),
    )
    return {str(card.get("id") or ""): index for index, card in enumerate(ordered, 1)}


def append(path: Path | str, record: Mapping[str, Any]) -> None:
    file_path = Path(path)
    file_path.parent.mkdir(parents=True, exist_ok=True)
    with file_path.open("a", encoding="utf-8") as handle:
        handle.write(json.dumps(dict(record), ensure_ascii=False) + "\n")


def normalize(record: Mapping[str, Any]) -> dict:
    """把一行原始记录补成完整卡片（旧行缺字段也不会炸）。"""

    source = record.get("source") if isinstance(record.get("source"), Mapping) else {}
    kind = str(source.get("kind") or "manual")
    card = {
        "id": str(record.get("id") or ""),
        "date": str(record.get("date") or ""),
        "time_text": str(record.get("time_text") or ""),
        "place": str(record.get("place") or ""),
        "title": str(record.get("title") or ""),
        "aliases": [str(item) for item in (record.get("aliases") or []) if str(item).strip()],
        "summary": str(record.get("summary") or ""),
        "quotes": [item for item in (record.get("quotes") or []) if isinstance(item, Mapping)],
        "tags": [str(item) for item in (record.get("tags") or []) if str(item).strip()],
        "source": {
            "kind": kind if kind in SOURCE_KINDS else "manual",
            "day": str(source.get("day") or record.get("date") or ""),
            "private": bool(source.get("private")),
        },
        "status": str(record.get("status") or "ok")
        if str(record.get("status") or "ok") in STATUSES
        else "ok",
        "pinned": bool(record.get("pinned")),
        "archived": bool(record.get("archived")),
        "hits": int(record.get("hits") or 0),
        "version": int(record.get("version") or 1),
        "updated_at": str(record.get("updated_at") or ""),
    }
    return card


def now_text() -> str:
    return time.strftime("%Y-%m-%d %H:%M:%S")


def new_card_id(day: str, existing: Iterable[Mapping[str, Any]]) -> str:
    """``m-20261009-02``：同一天里顺延，不依赖时间戳。"""

    prefix = "m-" + str(day).replace("-", "")
    used = {str(item.get("id") or "") for item in existing}
    index = 1
    while f"{prefix}-{index:02d}" in used:
        index += 1
    return f"{prefix}-{index:02d}"


def save_card(path: Path | str, card: Mapping[str, Any]) -> dict:
    """写入一张卡：新卡 version=1，旧卡 version+1，只追加一行。"""

    data = load(path)
    current = None
    for item in data["cards"]:
        if item["id"] == str(card.get("id") or ""):
            current = item
            break
    record = normalize(card)
    record["id"] = str(card.get("id") or "") or new_card_id(
        record["date"], data["cards"]
    )
    record["version"] = (int(current["version"]) if current else 0) + 1
    record["updated_at"] = now_text()
    append(path, record)
    return record


def title_suggestion(path: Path | str, day: str) -> str:
    """读某天的章节标题建议；没有返回空串。"""

    return str(load(path)["titles"].get(str(day)) or "").strip()


def save_title_suggestion(path: Path | str, day: str, title: str) -> None:
    text = " ".join(str(title or "").split())
    if not text:
        return
    append(
        path,
        {
            "id": f"t-{day}",
            "kind": "title",
            "date": day,
            "title": text[:TITLE_MAX],
            "updated_at": now_text(),
        },
    )


# ── 校验 ────────────────────────────────────────────────────────────


def bigrams(text: str) -> set[str]:
    clean = PUNCT_RE.sub("", str(text or ""))
    return {clean[index : index + 2] for index in range(len(clean) - 1)}


def overlap(source: str, other: str) -> float:
    """两段文字的二字切片重合度（0~1），用来防模型跑偏/编造。"""

    left, right = bigrams(source), bigrams(other)
    if not left or not right:
        return 0.0
    return len(left & right) / min(len(left), len(right))


def validate_card(card: Mapping[str, Any], memo: str = "") -> list[str]:
    """返回问题列表；空列表表示这张卡可以用。"""

    errors: list[str] = []
    title = str(card.get("title") or "").strip()
    summary = str(card.get("summary") or "").strip()
    if not (TITLE_MIN <= len(title) <= TITLE_MAX):
        errors.append(f"title_length:{len(title)}")
    if any(word in title for word in META_WORDS):
        errors.append("title_meta_words")
    if not (SUMMARY_MIN <= len(summary) <= SUMMARY_MAX):
        errors.append(f"summary_length:{len(summary)}")
    if any(word in summary for word in META_WORDS):
        errors.append("summary_meta_words")
    if len(str(card.get("time_text") or "")) > TIME_MAX:
        errors.append("time_too_long")
    if len(str(card.get("place") or "")) > PLACE_MAX:
        errors.append("place_too_long")
    if str(card.get("place") or "") and memo and str(card["place"]) not in memo:
        # 地点必须能在原文里找到，防止编出"某某公园"
        errors.append("place_not_in_memo")
    if summary and memo and overlap(summary, memo) < OVERLAP_MIN:
        errors.append("summary_off_topic")
    return errors


def similar_title(
    cards: Sequence[Mapping[str, Any]], title: str, *, threshold: float = SIMILAR_TITLE
) -> Mapping[str, Any] | None:
    """找一张标题高度相似的卡；没有返回 ``None``。"""

    import difflib

    target = " ".join(str(title or "").split())
    if not target:
        return None
    best, best_ratio = None, 0.0
    for card in cards:
        ratio = difflib.SequenceMatcher(None, target, str(card.get("title") or "")).ratio()
        if ratio > best_ratio:
            best, best_ratio = card, ratio
    return best if best is not None and best_ratio >= threshold else None


# ── 检索 ────────────────────────────────────────────────────────────


def search(cards: Sequence[Mapping[str, Any]], query: str, *, limit: int = 60) -> dict:
    """标题/别名优先，其次扫摘要与标签；都是本地内存操作。"""

    text = str(query or "").strip()
    if not text:
        visible = [card for card in cards if not card.get("archived")]
        return {"title": visible[:limit], "content": []}
    hits: list[Mapping[str, Any]] = []
    others: list[Mapping[str, Any]] = []
    for card in cards:
        if card.get("archived"):
            continue
        names = [str(card.get("title") or "")] + list(card.get("aliases") or [])
        if any(text in name for name in names):
            hits.append(card)
            continue
        body = " ".join(
            [str(card.get("summary") or ""), " ".join(card.get("tags") or []), str(card.get("place") or "")]
        )
        if text in body:
            others.append(card)
    return {"title": hits[:limit], "content": others[:limit]}


#: 「记忆卡 3」「#3」「第三张」「第 3 号」这类按序号调用的写法。
CARD_INDEX_RE = re.compile(r"^[\s#＃]*第?\s*([0-9零〇一二三四五六七八九十百]+)\s*[张个号条]?\s*$")
_CN_DIGITS = {
    "零": 0, "〇": 0, "一": 1, "二": 2, "两": 2, "三": 3, "四": 4,
    "五": 5, "六": 6, "七": 7, "八": 8, "九": 9,
}


def _cn_to_int(text: str) -> int | None:
    raw = str(text or "").strip()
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
        value = 0
        for ch in raw:
            value = value * 10 + _CN_DIGITS[ch]
        return value
    return None


def _card_score(card: Mapping[str, Any], needle: str) -> float:
    """给一张卡和查询词打分（0~1）：标题/别名命中最高，其次模糊相似，最后才是正文。"""

    import difflib

    words = [str(card.get("title") or "")] + [str(item) for item in (card.get("aliases") or [])]
    names = [" ".join(word.split()).lower() for word in words if str(word or "").strip()]
    if not names:
        return 0.0
    if needle in names:
        return 1.0
    best = 0.0
    for name in names:
        if not name:
            continue
        if needle in name:
            best = max(best, 0.9 - min(0.25, (len(name) - len(needle)) / max(len(name), 1) * 0.25))
        elif name in needle:
            best = max(best, 0.82)
        else:
            best = max(best, difflib.SequenceMatcher(None, needle, name).ratio() * 0.85)
    # 相邻二字切片重合（「油菜花田」对「油菜花」这类换一两个字的说法更稳）
    card_bg = set()
    for name in names:
        card_bg |= bigrams(name)
    query_bg = bigrams(needle)
    if card_bg and query_bg:
        best = max(best, 0.75 * len(card_bg & query_bg) / len(query_bg))
    body = " ".join(
        [
            str(card.get("summary") or ""),
            str(card.get("place") or ""),
            " ".join(str(tag) for tag in (card.get("tags") or [])),
        ]
    ).lower()
    if needle and needle in body:
        best = max(best, 0.55)
    return best


def resolve_card(cards: Sequence[Mapping[str, Any]], query: str, *, limit: int = 3) -> dict:
    """按「序号」或「名称/关键词」找一张记忆卡。

    返回 ``{"card": 命中的卡或 None, "matches": 候选列表, "reason": ...}``。
    序号优先；名称走模糊匹配（标题/别名 → 相似度 → 正文），分太低的宁可不命中。
    """

    text = str(query or "").strip().strip("「」『』\"'“”‘’ ")
    if not text:
        return {"card": None, "matches": [], "reason": "empty"}
    match = CARD_INDEX_RE.match(text)
    if match:
        seq = _cn_to_int(match.group(1))
        if seq is not None:
            for card in cards:
                if int(card.get("seq") or 0) == seq:
                    return {"card": card, "matches": [card], "reason": "seq", "seq": seq}
            return {"card": None, "matches": [], "reason": "no_seq", "seq": seq}
    needle = text.lower()
    active = [card for card in cards if not card.get("archived")]
    candidates = active or list(cards)
    scored = sorted(
        ((_card_score(card, needle), card) for card in candidates),
        key=lambda pair: (pair[0], str(pair[1].get("date") or "")),
        reverse=True,
    )
    matches = [card for score, card in scored[:limit] if score >= 0.3]
    if scored and scored[0][0] >= 0.35:
        return {
            "card": scored[0][1],
            "matches": matches,
            "reason": "name",
            "score": round(float(scored[0][0]), 3),
        }
    return {"card": None, "matches": matches, "reason": "no_match"}


def format_card(card: Mapping[str, Any]) -> str:
    """把一张记忆卡排成能直接念/递给猫娘的文字。"""

    seq = card.get("seq")
    head = str(card.get("title") or "还没写标题")
    lines = [f"记忆卡 #{seq} · {head}" if seq else f"记忆卡 · {head}"]
    when = " ".join(item for item in (str(card.get("date") or ""), str(card.get("time_text") or "")) if item)
    if when:
        lines.append(f"时间：{when}")
    if card.get("place"):
        lines.append(f"地点：{card['place']}")
    if card.get("summary"):
        lines.append(f"发生了什么：{card['summary']}")
    for quote in card.get("quotes") or []:
        text = str(quote.get("text") or "").strip() if isinstance(quote, Mapping) else ""
        speaker = str(quote.get("speaker") or "").strip() if isinstance(quote, Mapping) else ""
        if text:
            lines.append(f"原话：「{text}」{'—— ' + speaker if speaker else ''}".rstrip())
    if card.get("aliases"):
        lines.append("别名：" + " / ".join(str(item) for item in card["aliases"]))
    if card.get("tags"):
        lines.append("标签：" + "、".join(str(tag) for tag in card["tags"]))
    return "\n".join(lines)


def filter_cards(
    cards: Sequence[Mapping[str, Any]],
    *,
    source: str = "",
    pinned: bool = False,
    archived: bool = False,
    limit: int = 500,
) -> list[Mapping[str, Any]]:
    rows = []
    for card in cards:
        if bool(card.get("archived")) != bool(archived):
            continue
        if pinned and not card.get("pinned"):
            continue
        if source and str((card.get("source") or {}).get("kind") or "") != source:
            continue
        rows.append(card)
    return rows[:limit]


# ── 模型输出解析 ───────────────────────────────────────────────────


def parse_sections(raw: str) -> dict:
    """解析「备忘录 / 章节标题 / 记忆卡」分段输出。

    * 没出现任何 ``【…】`` 标记时，整段按备忘录处理（兼容旧输出）。
    * 卡片段里每张卡以 ``- 标题：…`` 开头，其余字段按 ``键：值`` 读。
    """

    text = str(raw or "").replace("\r\n", "\n").strip()
    if not text:
        return {"memo": "", "title": "", "cards": []}
    lines = text.split("\n")
    memo_lines: list[str] = []
    title_lines: list[str] = []
    card_blocks: list[list[str]] = []
    section = ""
    saw_marker = False
    for line in lines:
        marker = SECTION_RE.match(line)
        if marker:
            saw_marker = True
            section = marker.group(1)
            if section == SECTION_CARD:
                card_blocks.append([])
            continue
        if section == SECTION_MEMO:
            memo_lines.append(line)
        elif section == SECTION_TITLE:
            title_lines.append(line)
        elif section == SECTION_CARD:
            if not card_blocks:
                card_blocks.append([])
            card_blocks[-1].append(line)
        else:
            memo_lines.append(line)
    memo = "\n".join(memo_lines).strip()
    if not saw_marker:
        return {"memo": text, "title": "", "cards": []}
    title = " ".join(" ".join(title_lines).split()).strip()
    cards = [card for card in (_parse_card_block(block) for block in card_blocks) if card]
    return {"memo": memo, "title": title, "cards": cards}


def _parse_card_block(lines: Sequence[str]) -> dict:
    """把一段卡片文本拆成字段；遇到第二个「标题：」就说明是下一张卡。"""

    blocks: list[list[str]] = []
    for line in lines:
        if not line.strip():
            continue
        if CARD_START_RE.match(line) and blocks:
            blocks.append([line])
            continue
        if blocks:
            blocks[-1].append(line)
        else:
            blocks.append([line])
    cards: list[dict] = []
    for block in blocks:
        fields: dict[str, str] = {}
        current = ""
        for line in block:
            match = re.match(r"^\s*[-*·]?\s*([^：:]{1,12})\s*[：:]\s*(.*)$", line)
            if match:
                current = match.group(1).strip()
                fields[current] = match.group(2).strip()
            elif current:
                fields[current] = (fields[current] + " " + line.strip()).strip()
        title = fields.get("标题", "").strip()
        if not title:
            continue
        cards.append(
            {
                "title": title,
                "time_text": fields.get("时间", "").strip(),
                "place": fields.get("地点", "").strip(),
                "summary": fields.get("发生了什么", "").strip(),
                "tags": [
                    tag
                    for tag in re.split(r"[、,，\s]+", fields.get("标签", ""))
                    if tag.strip()
                ],
            }
        )
    return cards[0] if len(cards) == 1 else {"_multi": cards}


def _flatten(parsed_cards: Sequence[Mapping[str, Any]]) -> list[dict]:
    rows: list[dict] = []
    for item in parsed_cards:
        if isinstance(item.get("_multi"), list):
            rows.extend(item["_multi"])
        else:
            rows.append(dict(item))
    return rows


def cards_from_sections(
    day: str,
    sections: Mapping[str, Any],
    *,
    memo: str,
    source_kind: str = "chapter",
    source_private: bool = False,
    existing: Sequence[Mapping[str, Any]] = (),
    max_cards: int = 3,
) -> list[dict]:
    """把模型给的卡片字段转成可入库的卡；不合格的直接丢掉。"""

    rows = _flatten(list(sections.get("cards") or []))[:max_cards]
    kept: list[dict] = []
    for row in rows:
        card = {
            "id": "",
            "date": day,
            "time_text": row.get("time_text", ""),
            "place": row.get("place", ""),
            "title": row.get("title", ""),
            "aliases": [],
            "summary": row.get("summary", ""),
            "quotes": [],
            "tags": row.get("tags", [])[:3],
            "source": {"kind": source_kind, "day": day, "private": source_private},
            "status": "ok",
            "pinned": False,
            "archived": False,
            "hits": 0,
        }
        if validate_card(card, memo):
            continue
        if similar_title(list(existing) + kept, card["title"]):
            continue
        card["id"] = new_card_id(day, list(existing) + kept)
        card["aliases"] = _aliases_from(memo, card)
        kept.append(card)
    return kept


def _aliases_from(memo: str, card: Mapping[str, Any]) -> list[str]:
    """只留标题里没出现的地点/标签，作为"想不起标题时"的备用说法。

    标题已经含了「超市」「小鱼干礼盒」时再收进别名等于没加，
    反而会让标题检索多出一堆同义命中，所以这里做去重。
    """

    title = str(card.get("title") or "")
    candidates: list[str] = []
    place = str(card.get("place") or "").strip()
    if place and place not in title:
        candidates.append(place)
    for tag in card.get("tags") or []:
        text = str(tag).strip()
        if text and text not in title and text not in candidates:
            candidates.append(text)
    return candidates[:3]


# ── 导出给知识库 ───────────────────────────────────────────────────


def note_markdown(card: Mapping[str, Any]) -> str:
    """卡片 → 笔记正文（Markdown）。"""

    lines = [f"## {card['title']}"]
    when = " · ".join(item for item in (card.get("date", ""), card.get("time_text", "")) if item)
    if when:
        lines.append(f"- 时间：{when}")
    if card.get("place"):
        lines.append(f"- 地点：{card['place']}")
    if card.get("summary"):
        lines.append("")
        lines.append(str(card["summary"]))
    for quote in card.get("quotes") or []:
        text = str(quote.get("text") or "").strip()
        speaker = str(quote.get("speaker") or "").strip()
        if text:
            lines.append("")
            lines.append(f"> 「{text}」{'—— ' + speaker if speaker else ''}".rstrip())
    if card.get("aliases"):
        lines.append("")
        lines.append("别名：" + " / ".join(card["aliases"]))
    return "\n".join(lines)


def exportable(cards: Sequence[Mapping[str, Any]]) -> list[Mapping[str, Any]]:
    """只导出正式且未归档、非私密的卡；草稿和私密卡留在本地。"""

    return [
        card
        for card in cards
        if card.get("status") == "ok"
        and not card.get("archived")
        and not (card.get("source") or {}).get("private")
    ]
