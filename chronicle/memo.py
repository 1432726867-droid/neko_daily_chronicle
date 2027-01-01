"""每日备忘录与章节标题：存进 ``store.db``，支持"只追加新增部分"、可修改。

旧版是一天一个文件（``备忘录-<日期>.md`` / ``章节标题-<日期>.txt`` /
``备忘录-<日期>.tidied.json``），现在统一由 :class:`chronicle.meta_db.MetaDB`
保管；第一次打开时会自动把旧文件搬进库里、备份后删除。
"""

from __future__ import annotations

import difflib
import random
import re

from .store import ChronicleStore

#: 自动标题的最大长度（截断到一行，避免标题过长）
TITLE_MAX_CHARS = 24

#: 备忘录的两个分区标题。当天第一条（宿主快照）进「前情提要」，之后按对话生成的记录进「当天记录」。
PREFACE_HEAD = "【前情提要】"
RECORDS_HEAD = "【当天记录】"
#: 分支 2（使用对话重构备忘录）时，被顶掉的宿主记录正文挪到同文件末尾这个标记后面，
#: 平时 ``read()`` / 界面 / 素材都不返回它，只在存储里留底以便回退。
HIDDEN_HEAD = "【原记录·已隐藏】"

_PUNCT_RE = re.compile(r"[\s\u3000，。、；：！？,.;:!?—\-…“”\"'‘’（）()【】\[\]《》<>｜|]+")
_BULLET_RE = re.compile(r"^(?:[-•·*]|\d+[.、)）])\s*")


def has_sections(text: str) -> bool:
    """新版备忘录（带【前情提要】/【当天记录】标题）返回 True；旧数据是 False。"""

    raw = str(text or "")
    return PREFACE_HEAD in raw or RECORDS_HEAD in raw


def split_sections(text: str) -> tuple[str, str]:
    """拆成 ``(前情提要, 当天记录)``；旧格式（没有标题）返回 ``("", 原文)``。"""

    raw = str(text or "").strip()
    if not raw:
        return "", ""
    if not has_sections(raw):
        return "", raw
    preface: list[str] = []
    records: list[str] = []
    current = "records"
    for line in raw.splitlines():
        stripped = line.strip()
        if stripped == PREFACE_HEAD:
            current = "preface"
            continue
        if stripped == RECORDS_HEAD:
            current = "records"
            continue
        if current == "preface":
            preface.append(line)
        else:
            records.append(line)
    return "\n".join(preface).strip(), "\n".join(records).strip()


# ── 备忘录是否够用（不够就切对话分支） ──────────────────────────────

#: 对话少于这个条数时不做长度比例判断，避免短聊被误判。
MEMO_MIN_TURNS_FOR_LENGTH = 30
#: 每条对话至少应沉淀的备忘录字数（真实数据中位数约 17 字/条，这里取保守下限）。
MEMO_MIN_CHARS_PER_TURN = 4
#: 30 条对话对应的最低字数；更长的对话按 4 字/条递增。
MEMO_MIN_CHARS_FLOOR = 120
#: 单日最低字数上限，避免超长对话把门槛抬得过高。
MEMO_MIN_CHARS_CAP = 1500


def expected_memo_chars(turn_count: int) -> int:
    """按对话条数算「这份备忘录至少该有多长」；少于 30 句返回 0（不判）。"""

    count = max(0, int(turn_count or 0))
    if count < MEMO_MIN_TURNS_FOR_LENGTH:
        return 0
    return min(MEMO_MIN_CHARS_CAP, max(MEMO_MIN_CHARS_FLOOR, count * MEMO_MIN_CHARS_PER_TURN))


def memo_is_sufficient(memo_text: str, turn_count: int) -> tuple[bool, str]:
    """备忘录是否够支撑当天的标题/记忆卡/日记；返回 ``(够不够, 原因)``。"""

    raw = str(memo_text or "").strip()
    if not raw:
        return False, "memo_empty"
    preface, records = split_sections(raw)
    if preface and not records.strip():
        return False, "memo_preface_only"
    expected = expected_memo_chars(turn_count)
    if expected and len(raw) < expected:
        return False, f"memo_too_short:{len(raw)}<{expected}"
    return True, ""


def compose(preface: str, records: str) -> str:
    """把两个分区拼回一份备忘录文本。"""

    parts: list[str] = []
    head = str(preface or "").strip()
    body = str(records or "").strip()
    if head:
        parts.append(PREFACE_HEAD + "\n" + head)
    if body:
        parts.append(RECORDS_HEAD + "\n" + body)
    return "\n\n".join(parts)


def _norm_unit(text: str) -> str:
    return _PUNCT_RE.sub("", str(text or "")).lower()


def _split_units(text: str) -> list[str]:
    """按行与句末标点切成句子，太短的碎片不算一条。"""

    out: list[str] = []
    for line in str(text or "").splitlines():
        for unit in re.split(r"(?<=[。！？!?；;])", line):
            piece = unit.strip()
            if len(_norm_unit(piece)) >= 6:
                out.append(piece)
    return out


def _split_clauses(text: str) -> list[str]:
    """按小句拆宿主快照（滚动摘要常是一整句长段落，只有按逗号/分号拆开才比得出重复）。"""

    out: list[str] = []
    for piece in re.split(r"[，,；;。！？!?\n]+", str(text or "")):
        piece = piece.strip()
        if len(_norm_unit(piece)) >= 4:
            out.append(piece)
    return out


def _is_duplicate(norm: str, seen: list[str], threshold: float = 0.82) -> bool:
    """归一化后相同/包含，或字面相似度 ≥ ``threshold``，就算重复。"""

    if not norm:
        return True
    for other in seen:
        if not other:
            continue
        if norm in other or other in norm:
            return True
        if abs(len(other) - len(norm)) > max(len(other), len(norm)) * 0.5:
            continue
        matcher = difflib.SequenceMatcher(None, norm, other)
        if matcher.real_quick_ratio() < threshold or matcher.quick_ratio() < threshold:
            continue
        if matcher.ratio() >= threshold:
            return True
    return False


def _record_lines(entries) -> list[str]:
    """把模型输出/宿主快照清洗成纯条目正文（去标题行、去条目前缀与序号）。"""

    text = entries if isinstance(entries, str) else "\n".join(str(item) for item in entries)
    out: list[str] = []
    for line in str(text or "").splitlines():
        stripped = line.strip()
        if not stripped or stripped in (PREFACE_HEAD, RECORDS_HEAD):
            continue
        stripped = _BULLET_RE.sub("", stripped).strip()
        if stripped:
            out.append(stripped)
    return out


#: 本地聚类判定「像同一件事」的相似度：比去重阈值（0.82）宽得多，宁可多问模型一句。
CLUSTER_THRESHOLD = 0.55
#: 一簇最多带几句给模型（再多 prompt 变长、合并质量反而下降）
CLUSTER_MAX_MEMBERS = 3
#: 一次最多处理几簇，防止极端情况下把整篇备忘录都塞进 prompt
CLUSTER_MAX_GROUPS = 12


def _similar_for_cluster(left: str, right: str) -> bool:
    """聚类用的宽松相似度：包含关系要求长度接近，避免把短碎片并进长句。"""

    if not left or not right:
        return False
    shorter, longer = (left, right) if len(left) <= len(right) else (right, left)
    if len(shorter) < 6:
        return False
    if shorter in longer:
        return len(shorter) >= len(longer) * 0.6
    if abs(len(longer) - len(shorter)) > len(longer) * 0.5:
        return False
    matcher = difflib.SequenceMatcher(None, left, right)
    if matcher.real_quick_ratio() < CLUSTER_THRESHOLD:
        return False
    if matcher.quick_ratio() < CLUSTER_THRESHOLD:
        return False
    return matcher.ratio() >= CLUSTER_THRESHOLD


def plan_clusters(records: str) -> tuple[list[tuple[str, object]], list[list[str]]]:
    """把当天记录按行分组：互不相像的行原样保留，相像的几行凑成一簇交给模型合并。

    返回 ``(segments, clusters)``：``segments`` 保持原文顺序，元素是
    ``("keep", 原行)`` 或 ``("cluster", 簇下标)``；``clusters[i]`` 是一簇的候选原句。
    本地只判「谁和谁像」，不替模型做取舍——这样即使模型失手，也不会静默丢内容。
    """

    lines = str(records or "").splitlines()
    bodies = [_BULLET_RE.sub("", line).strip() for line in lines]
    norms = [_norm_unit(body) for body in bodies]
    assigned = [-1] * len(lines)
    clusters: list[list[str]] = []
    for index, norm in enumerate(norms):
        if not norm or assigned[index] >= 0 or len(clusters) >= CLUSTER_MAX_GROUPS:
            continue
        members = [index]
        for other in range(index + 1, len(lines)):
            if assigned[other] >= 0 or not norms[other]:
                continue
            if len(members) >= CLUSTER_MAX_MEMBERS:
                break
            # 只跟簇里第一句比，避免「A像B、B像C」把不相干的内容串成一串
            if _similar_for_cluster(norms[index], norms[other]):
                members.append(other)
        if len(members) < 2:
            continue
        group = len(clusters)
        for member in members:
            assigned[member] = group
        clusters.append([bodies[member] for member in members])
    segments: list[tuple[str, object]] = [
        ("keep", lines[index]) if group < 0 else ("cluster", group)
        for index, group in enumerate(assigned)
    ]
    return segments, clusters


def apply_clusters(
    segments: list[tuple[str, object]], clusters: list[list[str]], merged: list[str]
) -> str:
    """用模型给的「每簇一句」拼回全文：簇内其余句子被取代，位置取簇内第一句。"""

    out: list[str] = []
    placed: set[int] = set()
    for kind, value in segments:
        if kind == "keep":
            out.append(str(value))
            continue
        group = int(value)  # type: ignore[arg-type]
        if group in placed:
            continue
        placed.add(group)
        text = str(merged[group] if group < len(merged) else "").strip()
        if text:
            out.append("- " + _BULLET_RE.sub("", text).strip())
    return "\n".join(line for line in out if line.strip())


def write_preface(store: ChronicleStore, day: str, text: str) -> dict:
    """当天**第一次**抓到宿主备忘录 → 存为「前情提要」；已有内容一律不覆盖。"""

    raw = str(text or "").strip()
    if not raw:
        return {"added": False, "reason": "empty"}
    if read(store, day).strip():
        return {"added": False, "reason": "exists"}
    write(store, day, compose(raw, ""))
    return {"added": True, "section": "preface", "chars": len(raw)}


def append_records(store: ChronicleStore, day: str, entries) -> dict:
    """把条目追加进「当天记录」：与前情提要、已有记录去重后再追加，结构保持不变。"""

    lines = _record_lines(entries)
    if not lines:
        return {"added": False, "reason": "empty"}
    existing = read(store, day).strip()
    preface, records = split_sections(existing)
    seen: list[str] = [_norm_unit(unit) for unit in _split_units(preface)]
    seen.extend(_norm_unit(item) for item in _record_lines(records))
    kept: list[str] = []
    for line in lines:
        norm = _norm_unit(line)
        if _is_duplicate(norm, seen):
            continue
        seen.append(norm)
        kept.append(line)
    if not kept:
        return {"added": False, "reason": "unchanged"}
    block = "\n".join("- " + item for item in kept)
    merged = (records + "\n" + block).strip() if records else block
    write(store, day, compose(preface, merged))
    return {"added": True, "lines": kept, "tail": block}


def append_deduped(store: ChronicleStore, day: str, new_text: str) -> dict:
    """无模型兜底：把宿主快照里**真正新出现**的句子去重后追加进「当天记录」。

    宿主的 system 备忘录是一整段会被反复改写的摘要，直接追加必然堆积重复副本；
    这里按句比对（归一化后包含 / 字面相似度），只有没见过的句子才进备忘录。
    """

    raw = str(new_text or "").strip()
    if not raw:
        return {"added": False, "reason": "empty"}
    existing = read(store, day).strip()
    preface, records = split_sections(existing)
    seen: list[str] = [_norm_unit(unit) for unit in _split_units(preface)]
    seen.extend(_norm_unit(unit) for unit in _split_units(records))
    kept: list[str] = []
    for unit in _split_units(raw):
        norm = _norm_unit(unit)
        if _is_duplicate(norm, seen):
            continue
        seen.append(norm)
        kept.append(unit)
    if not kept:
        return {"added": False, "reason": "unchanged"}
    if not has_sections(existing):
        # 旧格式（升级当天已有的）保持无分区标题：不然会被当成新格式，从 0 游标把整天重总结一遍
        block = "\n".join("- " + item for item in kept)
        write(store, day, (existing + "\n" + block).strip())
        return {"added": True, "lines": kept, "tail": block, "fallback": True}
    result = append_records(store, day, kept)
    result["fallback"] = True
    return result


def append_host_snapshot(store: ChronicleStore, day: str, snapshot: str) -> dict:
    """把宿主 system 备忘录里**真正新增**的内容追加进「当天记录」。

    宿主那条「先前对话的备忘录」是整段反复改写的滚动摘要：按整句比（旧 ``append_deduped``）
    每次改写都对不上，同一件事会被换着说法抄好几遍。这里按小句（，、；。切开）比对：
    - 只与**备忘录里已经收下的内容**（含【前情提要】）去重；
    - 不再拿「上一次读到的快照」当去重池：上一版那样挡的是"宿主换个措辞重写"，
      副作用却是"上次快照里有、备忘录里没有"的小句被永久压住（当天首次抓取只留
      前情提要时，剩下整段就再也进不来；宿主改写把它挤掉后内容就永久缺了）；
    - 只有真正没见过的小句才按原顺序拼成一条追加。
    """

    raw = re.sub(r"^先前对话的备忘录\s*[:：]\s*", "", str(snapshot or "").strip())
    if not raw:
        return {"added": False, "reason": "empty"}
    existing = read(store, day).strip()
    preface, records = split_sections(existing)
    pool: list[str] = [_norm_unit(clause) for clause in _split_clauses(preface)]
    pool.extend(_norm_unit(clause) for clause in _split_clauses(records))
    fresh: list[str] = []
    for clause in _split_clauses(raw):
        norm = _norm_unit(clause)
        if len(norm) < 4 or _is_duplicate(norm, pool, threshold=0.5):
            continue
        pool.append(norm)
        fresh.append(clause)
    if not fresh:
        return {"added": False, "reason": "unchanged"}
    result = append_records(store, day, ["，".join(fresh)])
    if not result.get("added"):
        return {"added": False, "reason": "unchanged"}
    return result


def split_hidden(text: str) -> tuple[str, str]:
    """拆出 (可见备忘录, 隐藏的原记录)；没有隐藏区时后者为空串。"""

    raw = str(text or "")
    idx = raw.find(HIDDEN_HEAD)
    if idx < 0:
        # 没有隐藏区时原样返回：``read()`` 必须和存储逐字一致（旧格式迁移的换行别被吃掉）
        return raw, ""
    visible = raw[:idx].rstrip()
    hidden = raw[idx + len(HIDDEN_HEAD):].strip()
    return visible, hidden


def _raw(store: ChronicleStore, day: str) -> str:
    """存储里的完整文本（含隐藏存档），只给本模块自己拼回用。"""

    return str(store.meta.memo_get(day) or "")


def _compose_full(visible: str, hidden: str) -> str:
    body = str(visible or "").strip()
    tail = str(hidden or "").strip()
    if tail:
        return (body + "\n\n" if body else "") + HIDDEN_HEAD + "\n" + tail
    return body


def read_archived(store: ChronicleStore, day: str) -> str:
    """读当天备忘录里隐藏存档的原记录（不显示，只给回退/排查用）。"""

    return split_hidden(_raw(store, day))[1]


def archive_records(store: ChronicleStore, day: str, *, replace: bool = False) -> str:
    """把当前可见的【当天记录】挪进同文件的隐藏存档（界面/素材都看不到）。

    已有隐藏存档时不覆盖（保留最早那份宿主记录，后面反复重构也不动它），
    除非 ``replace=True``。
    """

    full = _raw(store, day).strip()
    if not full:
        return ""
    visible, hidden = split_hidden(full)
    if hidden and not replace:
        return hidden
    preface, records = split_sections(visible)
    body = records.strip()
    if not body:
        return hidden
    # 可见区只留【前情提要】，正文整段挪进隐藏区
    store.meta.memo_set(day, _compose_full(compose(preface, ""), body))
    return body


def restore_archived(store: ChronicleStore, day: str) -> bool:
    """把隐藏存档里的原记录恢复回可见区（对话重构失败时兜底），恢复后清掉隐藏区。"""

    full = _raw(store, day).strip()
    if not full:
        return False
    visible, hidden = split_hidden(full)
    if not hidden:
        return False
    preface, _records = split_sections(visible)
    store.meta.memo_set(day, compose(preface, hidden))
    return True


def read(store: ChronicleStore, day: str) -> str:
    """读当天备忘录的已存内容（空则 ``""``）；隐藏存档不返回。"""

    return split_hidden(_raw(store, day))[0]


def write(store: ChronicleStore, day: str, text: str) -> None:
    """整体写回（界面"保存"时用；会覆盖可见部分）。

    隐藏的原记录存档不算"可见部分"：新文本里不带存档时，把旧存档原样接回末尾。
    写入后旧的"已整理"标记失效。
    """

    new = str(text or "")
    if HIDDEN_HEAD in new:
        full = new.strip()
    else:
        _visible, hidden = split_hidden(_raw(store, day))
        full = _compose_full(new, hidden)
    store.meta.memo_set(day, full)
    clear_tidy_mark(store, day)


def read_tidy_mark(store: ChronicleStore, day: str) -> str:
    """读当天最近一次"整理备忘录"的时间；没有标记返回 ``""``。"""

    return store.meta.tidy_get(day)


def write_tidy_mark(store: ChronicleStore, day: str, tidied_at: str) -> None:
    store.meta.tidy_set(day, tidied_at)


def clear_tidy_mark(store: ChronicleStore, day: str) -> None:
    store.meta.tidy_clear(day)


def append_new(store: ChronicleStore, day: str, new_text: str, *, mode: str = "tail") -> dict:
    """只把**新增部分**追加到当天备忘录尾部；已有内容不修改。

    判定逻辑（按 ``mode`` 选择）：

    * ``tail``（默认）——**末段锚点定位**：以已有内容最后一段作为锚点，
      在新内容里定位该锚点，把锚点之后新增的段落追加进去。这样宿主对
      备忘录**整体重写**（条目顺序/措辞微调）时也不会重复堆积，只抓真正新出现
      的部分；找不到锚点（宿主彻底重写）才整段追加、保留旧的。
    * ``line``——逐行去重：只追加已有内容里没有的新行。
    * ``append``——旧行为：新内容以已有内容开头就追加尾段，否则整段追加。

    返回 ``{"added": bool, "tail": str, ...}``。
    """

    new_text = (new_text or "").strip()
    if not new_text:
        return {"added": False, "reason": "empty"}
    existing = read(store, day).strip()

    if not existing:
        write(store, day, new_text)
        return {"added": True, "tail": new_text}

    if mode == "append":
        return _append_prefix(store, day, existing, new_text)

    if mode == "line":
        return _append_lines(store, day, existing, new_text)

    return _append_tail_anchor(store, day, existing, new_text)


def _append_tail_anchor(
    store: ChronicleStore, day: str, existing: str, new_text: str
) -> dict:
    """末段锚点定位：以已有最后一段为锚，只追加其后新增的段落。"""

    def segments(text: str) -> list[str]:
        return [seg.strip() for seg in re.split(r"\n\s*\n|\n", text) if seg.strip()]

    old_segs = segments(existing)
    new_segs = segments(new_text)
    if not old_segs or not new_segs:
        return {"added": False, "reason": "empty"}

    anchor = old_segs[-1]
    needle = anchor if len(anchor) >= 4 else existing
    idx = new_text.find(needle)
    if idx < 0:
        write(store, day, existing + "\n" + new_text)
        return {"added": True, "tail": new_text, "appended_full": True}

    tail = new_text[idx + len(needle):].strip()
    if not tail:
        return {"added": False, "reason": "unchanged"}
    write(store, day, existing + "\n" + tail)
    return {"added": True, "tail": tail, "appended_tail": True}


def _append_lines(
    store: ChronicleStore, day: str, existing: str, new_text: str
) -> dict:
    """逐行去重：只追加已有内容里没有的新行。"""

    old_lines = [ln.strip() for ln in existing.splitlines() if ln.strip()]
    old_set = set(old_lines)
    fresh = [ln.strip() for ln in new_text.splitlines() if ln.strip() and ln.strip() not in old_set]
    if not fresh:
        return {"added": False, "reason": "unchanged"}
    write(store, day, existing + "\n" + "\n".join(fresh))
    return {"added": True, "tail": "\n".join(fresh), "appended_lines": True}


def _append_prefix(
    store: ChronicleStore, day: str, existing: str, new_text: str
) -> dict:
    """旧行为：新内容以已有内容开头 → 追加尾段；前缀不一致 → 整段追加。"""

    if new_text.startswith(existing):
        tail = new_text[len(existing):].strip()
        if not tail:
            return {"added": False, "reason": "unchanged"}
        write(store, day, existing + "\n" + tail)
        return {"added": True, "tail": tail, "appended_tail": True}
    write(store, day, existing + "\n" + new_text)
    return {"added": True, "tail": new_text, "appended_full": True}


def read_title(store: ChronicleStore, day: str) -> str:
    return store.meta.title_get(day).strip()


def write_title(store: ChronicleStore, day: str, text: str) -> None:
    store.meta.title_set(day, (text or "").strip())


def _compact(line: str, limit: int = TITLE_MAX_CHARS) -> str:
    line = " ".join(str(line).split())
    if len(line) > limit:
        return line[:limit].rstrip("，。；、,. ") + "…"
    return line


def random_title(store: ChronicleStore, day: str, *, default: str = "") -> str:
    """从当天备忘录取一条随机非空行当标题；没有则返回 ``default``。"""

    text = read(store, day)
    # 只从「当天记录」里挑（旧格式整篇都算）；跳过分区标题与前情提要
    preface, records = split_sections(text)
    source = records if has_sections(text) else text
    lines = [
        _BULLET_RE.sub("", ln.strip()).strip()
        for ln in source.splitlines()
        if ln.strip() and ln.strip() not in (PREFACE_HEAD, RECORDS_HEAD)
    ]
    lines = [ln for ln in lines if ln]
    if not lines:
        return default
    return _compact(random.choice(lines))


def effective_title(
    store: ChronicleStore,
    day: str,
    *,
    auto_from_memo: bool,
    default: str,
    suggested: str = "",
) -> str:
    """今日章节标题：用户设置 > 模型建议 > 从备忘录取随机一条 > 默认格式。"""

    manual = read_title(store, day)
    if manual:
        return manual
    if suggested:
        return _compact(suggested)
    if auto_from_memo:
        picked = random_title(store, day)
        if picked:
            return picked
    return default


__all__ = [
    "PREFACE_HEAD",
    "RECORDS_HEAD",
    "HIDDEN_HEAD",
    "TITLE_MAX_CHARS",
    "append_deduped",
    "append_host_snapshot",
    "archive_records",
    "read_archived",
    "restore_archived",
    "split_hidden",
    "append_new",
    "append_records",
    "clear_tidy_mark",
    "compose",
    "effective_title",
    "has_sections",
    "random_title",
    "read",
    "read_title",
    "read_tidy_mark",
    "split_sections",
    "write",
    "write_preface",
    "write_tidy_mark",
    "write_title",
]
