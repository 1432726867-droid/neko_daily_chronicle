"""「女儿」的五维记忆（迷你版）：近期 → 事实 → 反思 → 人格，全部本地纯逻辑。

这一块和 ``chronicle/daughter.py`` 一样刻意做成可整段摘除的独立模块：

- 只依赖标准库，不 import 宿主 SDK，也不 import 其他业务模块；
- 所有文件都在数据目录 ``daughter/`` 下，删掉整个目录就清干净；
- 只有「一键整理」会调用模型，平时说话/召回都是 0 次模型调用。

五层对应（参考宿主的五维记忆，但砍掉了证据仲裁、嵌入和每周自省）：

- 工作上下文：不落盘，由 ``daughter.build_prompt`` 现场拼；
- 近期记忆：``recent.json``，她最近说过的话（本地截断，不做模型摘要）；
- 事实：``facts.json``，从家庭对话里抽出的原子观察；
- 反思：``reflections.json``，多条事实合成的高层判断；
- 人格：``persona.json``（按规则晋升的稳定知识）+ 手写 ``memory.txt``（受保护）。
"""

from __future__ import annotations

import hashlib
import json
import math
import os
import re
import time
from collections.abc import Iterable, Mapping, Sequence
from pathlib import Path
from typing import Any

DIR_NAME = "daughter"
FACTS_FILE = "facts.json"
REFLECTIONS_FILE = "reflections.json"
PERSONA_FILE = "persona.json"
RECENT_FILE = "recent.json"
ARCHIVE_FILE = "archive.json"
MANUAL_FILE = "memory.txt"

SCHEMA_VERSION = 1

#: 各层热数据的硬上限；超出的按分数归档，绝不直接删除。
FACTS_LIMIT = 200
REFLECTIONS_LIMIT = 80
PERSONA_LIMIT = 30
RECENT_LIMIT = 40

#: 注入上限：人格条目最多 6 条、事实 + 反思合计最多 3 条、总字数 900。
RECALL_PERSONA_LIMIT = 6
RECALL_EVIDENCE_LIMIT = 3
RECALL_PERSONA_CHARS = 600
RECALL_TOTAL_CHARS = 900

#: 每天一次的衰减：45 天半衰期，低于 0.3 转归档。
DECAY_HALF_LIFE_DAYS = 45.0
ARCHIVE_THRESHOLD = 0.3

#: 反思晋升为人格：至少 3 条事实、跨 3 天，或被重复观察到 3 次。
PROMOTE_MIN_FACTS = 3
PROMOTE_MIN_DAYS = 3
PROMOTE_MIN_REINFORCEMENT = 3.0

#: 一次整理最多吃进/产出多少条，避免慢模型输出失控。
MAX_FACTS_PER_RUN = 5
MAX_REFLECTIONS_PER_RUN = 2
#: 未吸收事实达到这么多条才值得再合成反思（多一次模型调用）。
SYNTH_MIN_FACTS = 6

FACT_MIN_CHARS, FACT_MAX_CHARS = 4, 120
REFLECTION_MIN_CHARS, REFLECTION_MAX_CHARS = 6, 160
#: 新事实与旧事实重复时的相似度阈值。
SIMILAR_THRESHOLD = 0.82

_WS_RE = re.compile(r"\s+")
_NORM_RE = re.compile(r"[\s，。！？、,.!?;；:：\"'“”‘’()（）\-—…~～]+")
_TOKEN_RE = re.compile(r"[\u4e00-\u9fff]+|[a-zA-Z0-9]+")
_IMPORTANCE_RE = re.compile(
    r"(?:[（(]\s*(?:重要性|重要度|importance)\s*[:：=]?\s*([1-5])\s*[）)])"
    r"|(?:[|｜]\s*(?:重要性|重要度)\s*[:：=]?\s*([1-5]))",
    re.IGNORECASE,
)
_LIST_PREFIX_RE = re.compile(r"^[#>*\-\u2022\s]+")


# ── 路径与读写 ──────────────────────────────────────────────────────


def memory_dir(data_root: Path | str) -> Path:
    return Path(data_root) / DIR_NAME


def _path(data_root: Path | str, name: str) -> Path:
    return memory_dir(data_root) / name


def _read_json(path: Path, default: Mapping[str, Any]) -> dict:
    try:
        payload = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return dict(default)
    if not isinstance(payload, Mapping):
        return dict(default)
    items = payload.get("items")
    if not isinstance(items, list):
        items = []
    return {
        "version": int(payload.get("version") or SCHEMA_VERSION),
        "items": [item for item in items if isinstance(item, Mapping)],
    }


def _write_json(path: Path, items: Sequence[Mapping[str, Any]]) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    payload = {"version": SCHEMA_VERSION, "items": list(items)}
    tmp = path.with_suffix(path.suffix + ".tmp")
    tmp.write_text(json.dumps(payload, ensure_ascii=False, indent=1), encoding="utf-8")
    os.replace(tmp, path)


def load_facts(data_root: Path | str) -> list[dict]:
    return _as_rows(_read_json(_path(data_root, FACTS_FILE), {"items": []})["items"])


def save_facts(data_root: Path | str, items: Sequence[Mapping[str, Any]]) -> None:
    _write_json(_path(data_root, FACTS_FILE), items)


def load_reflections(data_root: Path | str) -> list[dict]:
    return _as_rows(_read_json(_path(data_root, REFLECTIONS_FILE), {"items": []})["items"])


def save_reflections(data_root: Path | str, items: Sequence[Mapping[str, Any]]) -> None:
    _write_json(_path(data_root, REFLECTIONS_FILE), items)


def load_persona(data_root: Path | str) -> list[dict]:
    return _as_rows(_read_json(_path(data_root, PERSONA_FILE), {"items": []})["items"])


def save_persona(data_root: Path | str, items: Sequence[Mapping[str, Any]]) -> None:
    _write_json(_path(data_root, PERSONA_FILE), items)


def load_recent(data_root: Path | str) -> list[dict]:
    return _as_rows(_read_json(_path(data_root, RECENT_FILE), {"items": []})["items"])


def save_recent(data_root: Path | str, items: Sequence[Mapping[str, Any]]) -> None:
    _write_json(_path(data_root, RECENT_FILE), items)


def load_archive(data_root: Path | str) -> list[dict]:
    return _as_rows(_read_json(_path(data_root, ARCHIVE_FILE), {"items": []})["items"])


def save_archive(data_root: Path | str, items: Sequence[Mapping[str, Any]]) -> None:
    _write_json(_path(data_root, ARCHIVE_FILE), items)


def _as_rows(items: Iterable[Any]) -> list[dict]:
    rows: list[dict] = []
    for item in items:
        if isinstance(item, Mapping):
            rows.append(dict(item))
    return rows


def read_manual_lines(data_root: Path | str) -> list[str]:
    """手写记忆：一行一条，# 开头是注释。这里只读，不写。"""

    try:
        raw = _path(data_root, MANUAL_FILE).read_text(encoding="utf-8", errors="replace")
    except OSError:
        return []
    lines: list[str] = []
    for line in raw.splitlines():
        text = _clean(line)
        if not text or text.startswith("#"):
            continue
        lines.append(text)
    return lines


# ── 文本工具 ────────────────────────────────────────────────────────


def _clean(value: Any) -> str:
    return _WS_RE.sub(" ", str(value or "")).strip()


def _norm(text: Any) -> str:
    return _NORM_RE.sub("", _clean(text)).lower()


def _similar(a: str, b: str) -> bool:
    left, right = _norm(a), _norm(b)
    if not left or not right:
        return False
    if left == right or left in right or right in left:
        return True
    shorter, longer = (left, right) if len(left) <= len(right) else (right, left)
    if len(shorter) < 6:
        return False
    hits = sum(1 for i in range(len(shorter) - 1) if shorter[i : i + 2] in longer)
    return hits / max(1, len(shorter) - 1) >= SIMILAR_THRESHOLD


def _tokens(text: Any) -> set[str]:
    out: set[str] = set()
    for run in _TOKEN_RE.findall(_clean(text)):
        if run[0].isascii():
            out.add(run.lower())
            continue
        if len(run) == 1:
            out.add(run)
        else:
            out.update(run[i : i + 2] for i in range(len(run) - 1))
    return out


def _overlap(query: set[str], text: Any) -> float:
    if not query:
        return 0.0
    return len(query & _tokens(text)) / len(query)


def _make_id(prefix: str, text: str, now: float) -> str:
    digest = hashlib.sha1(f"{text}|{now}".encode()).hexdigest()[:10]
    return f"{prefix}-{digest}"


def _day_of(ts: float) -> str:
    return time.strftime("%Y-%m-%d", time.localtime(float(ts or time.time())))


# ── 模型输出解析 ────────────────────────────────────────────────────


def _lines_from_model(text: Any) -> list[str]:
    body = str(text or "").replace("\r\n", "\n").replace("\r", "\n").strip()
    if not body:
        return []
    if body.startswith("```"):
        body = re.sub(r"^```[a-zA-Z]*\s*", "", body)
        body = re.sub(r"\s*```$", "", body)
    lines: list[str] = []
    for raw in body.split("\n"):
        line = _LIST_PREFIX_RE.sub("", raw).strip()
        if not line or line in {"无", "没有", "暂无"}:
            continue
        if line.startswith(("【", "任务", "说明")):
            continue
        lines.append(line)
    return lines


def parse_facts(text: Any) -> list[dict]:
    """解析事实抽取结果：一行一条，可带「（重要性：4）」；非法行直接丢弃。"""

    facts: list[dict] = []
    for line in _lines_from_model(text):
        importance = 3
        match = _IMPORTANCE_RE.search(line)
        if match:
            importance = int(match.group(1) or match.group(2) or 3)
            line = _IMPORTANCE_RE.sub("", line).strip()
        clean = _clean(line)
        if not (FACT_MIN_CHARS <= len(clean) <= FACT_MAX_CHARS):
            continue
        if any(_similar(clean, item["text"]) for item in facts):
            continue
        facts.append({"text": clean, "importance": max(1, min(5, importance))})
        if len(facts) >= MAX_FACTS_PER_RUN:
            break
    return facts


def parse_reflections(text: Any) -> list[str]:
    """解析反思合成结果：一行一条，最多 2 条。"""

    out: list[str] = []
    for line in _lines_from_model(text):
        clean = _clean(line)
        if not (REFLECTION_MIN_CHARS <= len(clean) <= REFLECTION_MAX_CHARS):
            continue
        if any(_similar(clean, item) for item in out):
            continue
        out.append(clean)
        if len(out) >= MAX_REFLECTIONS_PER_RUN:
            break
    return out


# ── 写入：去重、合并、晋升、衰减 ────────────────────────────────────


def merge_facts(data_root: Path | str, parsed: Sequence[Mapping[str, Any]], *, now: float | None = None) -> int:
    """合并事实：重复的只提重要性，新事实追加；返回新增条数。"""

    moment = float(now or time.time())
    items = load_facts(data_root)
    added = 0
    for row in parsed:
        text = _clean(row.get("text"))
        if not text:
            continue
        try:
            importance = max(1, min(5, int(row.get("importance") or 3)))
        except (TypeError, ValueError):
            importance = 3
        hit = next((item for item in items if _similar(text, item.get("text", ""))), None)
        if hit is not None:
            hit["importance"] = max(int(hit.get("importance") or 0), importance)
            continue
        items.append(
            {
                "id": _make_id("fact", text, moment),
                "text": text,
                "importance": importance,
                "created_at": moment,
                "day": _day_of(moment),
                "absorbed": False,
                "source": "tidy",
            }
        )
        added += 1
    items, archived = _trim_layer(data_root, "facts", items, FACTS_LIMIT, moment)
    save_facts(data_root, items)
    if archived:
        _append_archive(data_root, "facts", archived, moment)
    return added


def merge_reflections(
    data_root: Path | str,
    texts: Sequence[str],
    *,
    fact_ids: Sequence[str] | None = None,
    now: float | None = None,
) -> int:
    """合并反思：相似的只加一次强化，新的记来源事实；来源事实标记已吸收。"""

    moment = float(now or time.time())
    items = load_reflections(data_root)
    sources = [str(item) for item in (fact_ids or []) if str(item).strip()]
    added = 0
    for text in texts:
        clean = _clean(text)
        if not clean:
            continue
        hit = next((item for item in items if _similar(clean, item.get("text", ""))), None)
        if hit is not None:
            hit["reinforcement"] = min(9.9, float(hit.get("reinforcement") or 0.0) + 1.0)
            merged = list(hit.get("source_fact_ids") or [])
            for item_id in sources:
                if item_id not in merged:
                    merged.append(item_id)
            hit["source_fact_ids"] = merged
            continue
        items.append(
            {
                "id": _make_id("ref", clean, moment),
                "text": clean,
                "source_fact_ids": list(sources),
                "created_at": moment,
                "day": _day_of(moment),
                "status": "pending",
                "reinforcement": 0.0,
                "promoted": False,
            }
        )
        added += 1
    if sources:
        facts = load_facts(data_root)
        changed = False
        for fact in facts:
            if str(fact.get("id")) in sources and not fact.get("absorbed"):
                fact["absorbed"] = True
                changed = True
        if changed:
            save_facts(data_root, facts)
    items, archived = _trim_layer(data_root, "reflections", items, REFLECTIONS_LIMIT, moment)
    save_reflections(data_root, items)
    if archived:
        _append_archive(data_root, "reflections", archived, moment)
    return added


def promote_reflections(data_root: Path | str, *, now: float | None = None) -> int:
    """规则晋升：足够稳定（跨 3 天 / 被重复看到 3 次）的反思写进人格记忆。"""

    moment = float(now or time.time())
    reflections = load_reflections(data_root)
    facts = load_facts(data_root)
    fact_map = {str(item.get("id")): item for item in facts}
    persona = load_persona(data_root)
    promoted = 0
    changed = False
    for row in reflections:
        if row.get("promoted"):
            continue
        sources = [fact_map[item_id] for item_id in row.get("source_fact_ids") or [] if item_id in fact_map]
        days = {str(item.get("day") or "") for item in sources if item.get("day")}
        stable = (
            len(sources) >= PROMOTE_MIN_FACTS and len(days) >= PROMOTE_MIN_DAYS
        ) or float(row.get("reinforcement") or 0.0) >= PROMOTE_MIN_REINFORCEMENT
        if not stable:
            continue
        text = _clean(row.get("text"))
        if not text:
            continue
        if not any(_similar(text, item.get("text", "")) for item in persona):
            persona.append(
                {
                    "id": _make_id("persona", text, moment),
                    "text": text,
                    "source": "reflection",
                    "created_at": moment,
                    "day": _day_of(moment),
                }
            )
        row["promoted"] = True
        row["status"] = "confirmed"
        promoted += 1
        changed = True
    if changed:
        persona, archived = _trim_layer(data_root, "persona", persona, PERSONA_LIMIT, moment)
        save_persona(data_root, persona)
        save_reflections(data_root, reflections)
        if archived:
            _append_archive(data_root, "persona", archived, moment)
    return promoted


def decay(data_root: Path | str, *, now: float | None = None) -> int:
    """按重要性 × 新鲜度衰减；低于阈值转归档（不删除）。返回归档条数。"""

    moment = float(now or time.time())
    archived: list[dict] = []

    facts = load_facts(data_root)
    kept_facts: list[dict] = []
    for item in facts:
        score = (int(item.get("importance") or 3) / 5.0) * _freshness(item.get("created_at"), moment)
        if score < ARCHIVE_THRESHOLD:
            archived.append(item)
        else:
            kept_facts.append(item)

    reflections = load_reflections(data_root)
    kept_refs: list[dict] = []
    for item in reflections:
        base = max(0.4, min(1.0, 0.4 + 0.2 * len(item.get("source_fact_ids") or []) + float(item.get("reinforcement") or 0.0)))
        score = base * _freshness(item.get("created_at"), moment)
        if score < ARCHIVE_THRESHOLD:
            archived.append(item)
        else:
            kept_refs.append(item)

    if not archived:
        return 0
    save_facts(data_root, kept_facts)
    save_reflections(data_root, kept_refs)
    _append_archive(data_root, "mixed", archived, moment)
    return len(archived)


def _freshness(created_at: Any, now: float) -> float:
    try:
        moment = float(created_at or now)
    except (TypeError, ValueError):
        moment = now
    days = max(0.0, (now - moment) / 86400.0)
    return math.exp(-days / DECAY_HALF_LIFE_DAYS)


def _trim_layer(
    data_root: Path | str,
    layer: str,
    items: list[dict],
    limit: int,
    now: float,
) -> tuple[list[dict], list[dict]]:
    if len(items) <= limit:
        return items, []

    def weight(item: dict) -> float:
        if layer == "facts":
            return (int(item.get("importance") or 3) / 5.0) * _freshness(item.get("created_at"), now)
        if layer == "reflections":
            return float(item.get("reinforcement") or 0.0) + _freshness(item.get("created_at"), now)
        return _freshness(item.get("created_at"), now)

    ordered = sorted(items, key=weight, reverse=True)
    return ordered[:limit], ordered[limit:]


def _append_archive(data_root: Path | str, layer: str, rows: Sequence[Mapping[str, Any]], now: float) -> None:
    if not rows:
        return
    archive = load_archive(data_root)
    for row in rows:
        archive.append(dict(row, archived_layer=layer, archived_at=now))
    save_archive(data_root, archive[-500:])


# ── 召回 ────────────────────────────────────────────────────────────


def build_recall(
    data_root: Path | str,
    query: str = "",
    *,
    now: float | None = None,
    persona_limit: int = RECALL_PERSONA_LIMIT,
    evidence_limit: int = RECALL_EVIDENCE_LIMIT,
) -> list[str]:
    """拼出这次开口要带的记忆：人格常驻，事实/反思按相关性取 top N。

    纯本地计算，不调用模型；任何一层读失败都只当它不存在。
    """

    moment = float(now or time.time())
    query_tokens = _tokens(query)
    lines: list[str] = []
    used = 0

    # 1) 手写记忆受保护，排最前
    for text in read_manual_lines(data_root):
        if len(lines) >= persona_limit or used + len(text) > RECALL_PERSONA_CHARS:
            break
        lines.append(text)
        used += len(text)

    # 2) 规则晋升的人格条目，新的优先
    persona = sorted(load_persona(data_root), key=lambda item: float(item.get("created_at") or 0.0), reverse=True)
    for item in persona:
        if len(lines) >= persona_limit or used + len(str(item.get("text") or "")) > RECALL_PERSONA_CHARS:
            break
        text = _clean(item.get("text"))
        if text and not any(_similar(text, line) for line in lines):
            lines.append(text)
            used += len(text)

    # 3) 事实 + 反思一起排序，只留最相关的几条
    pool: list[tuple[float, str]] = []
    for item in load_facts(data_root):
        text = _clean(item.get("text"))
        if not text:
            continue
        score = (
            _overlap(query_tokens, text) * 0.6
            + (int(item.get("importance") or 3) / 5.0) * 0.3
            + _freshness(item.get("created_at"), moment) * 0.1
        )
        pool.append((score, text))
    for item in load_reflections(data_root):
        text = _clean(item.get("text"))
        if not text:
            continue
        score = (
            _overlap(query_tokens, text) * 0.6
            + min(1.0, 0.4 + float(item.get("reinforcement") or 0.0) / 5.0) * 0.3
            + _freshness(item.get("created_at"), moment) * 0.1
        )
        pool.append((score, text))
    pool.sort(key=lambda pair: pair[0], reverse=True)
    picked = 0
    for _, text in pool:
        if picked >= evidence_limit or used + len(text) > RECALL_TOTAL_CHARS:
            break
        if any(_similar(text, line) for line in lines):
            continue
        lines.append(text)
        used += len(text)
        picked += 1
    return lines


# ── 近期台词 ────────────────────────────────────────────────────────


def append_recent(data_root: Path | str, speaker: str, text: str, *, ts: float | None = None) -> None:
    """记下她刚说的一句，只留最近 RECENT_LIMIT 条（本地截断，不用模型）。"""

    clean = _clean(text)
    if not clean:
        return
    moment = float(ts or time.time())
    items = load_recent(data_root)
    items.append({"ts": moment, "speaker": _clean(speaker), "text": clean})
    save_recent(data_root, items[-RECENT_LIMIT:])


# ── 删除 / 清理 ─────────────────────────────────────────────────────


def delete_entry(data_root: Path | str, layer: str, entry_id: str) -> bool:
    """删掉一条模型整理出的记忆；手写 memory.txt 不在这里删。"""

    key = str(entry_id or "").strip()
    if not key:
        return False
    loaders = {"facts": load_facts, "reflections": load_reflections, "persona": load_persona}
    savers = {"facts": save_facts, "reflections": save_reflections, "persona": save_persona}
    if layer not in loaders:
        return False
    items = loaders[layer](data_root)
    kept = [item for item in items if str(item.get("id")) != key]
    if len(kept) == len(items):
        return False
    savers[layer](data_root, kept)
    return True


def counts(data_root: Path | str) -> dict[str, int]:
    return {
        "facts": len(load_facts(data_root)),
        "reflections": len(load_reflections(data_root)),
        "persona": len(load_persona(data_root)),
        "manual": len(read_manual_lines(data_root)),
        "recent": len(load_recent(data_root)),
    }


# ── 提示词（仅在「一键整理」时用） ──────────────────────────────────


FACTS_SYSTEM = "你是记忆整理助手，只输出条目本身，不解释、不寒暄。"


def facts_task(material: str) -> str:
    return (
        "下面是一段家庭对话（爸爸、姐姐和一个小女孩）。请只抽取值得长期记住的事实："
        "谁喜欢什么、有什么习惯、约定了什么、家里发生了什么。\n"
        "要求：只写对话里明确出现过的内容，不要编造；不要写寒暄和重复的话；"
        "不要把她自己说的话当成别人的特点；每条一行，以「- 」开头，40 字以内，"
        f"最多 {MAX_FACTS_PER_RUN} 条；没有值得记的就只输出「无」。\n\n"
        f"对话：\n{material}"
    )


def reflections_task(facts: Sequence[str]) -> str:
    body = "\n".join(f"- {item}" for item in facts)
    return (
        "下面是已经记下的事实。请把同一主题的多条事实合成 1~2 条更高层的判断，"
        "例如固定的相处方式、长期习惯、关系变化。\n"
        "要求：不要用「总是」「从不」这类绝对说法；不要编造事实里没有的内容；"
        "每条一行，以「- 」开头，60 字以内；合并不出新判断就只输出「无」。\n\n"
        f"事实：\n{body}"
    )


def fact_texts(data_root: Path | str, *, limit: int = 12) -> list[str]:
    """给反思合成用的未吸收事实文本（新的优先）。"""

    rows = [item for item in load_facts(data_root) if not item.get("absorbed")]
    rows.sort(key=lambda item: float(item.get("created_at") or 0.0), reverse=True)
    return [_clean(item.get("text")) for item in rows[: max(1, int(limit))] if _clean(item.get("text"))]


def unabsorbed_fact_ids(data_root: Path | str, *, limit: int = 12) -> list[str]:
    rows = [item for item in load_facts(data_root) if not item.get("absorbed")]
    rows.sort(key=lambda item: float(item.get("created_at") or 0.0), reverse=True)
    return [str(item.get("id")) for item in rows[: max(1, int(limit))] if item.get("id")]


__all__ = [
    "ARCHIVE_FILE",
    "append_recent",
    "build_recall",
    "counts",
    "decay",
    "delete_entry",
    "DIR_NAME",
    "FACTS_FILE",
    "FACTS_LIMIT",
    "FACTS_SYSTEM",
    "fact_texts",
    "facts_task",
    "load_archive",
    "load_facts",
    "load_persona",
    "load_recent",
    "load_reflections",
    "memory_dir",
    "merge_facts",
    "merge_reflections",
    "parse_facts",
    "parse_reflections",
    "PERSONA_FILE",
    "promote_reflections",
    "read_manual_lines",
    "RECENT_FILE",
    "RECENT_LIMIT",
    "REFLECTIONS_FILE",
    "reflections_task",
    "SYNTH_MIN_FACTS",
    "unabsorbed_fact_ids",
]
