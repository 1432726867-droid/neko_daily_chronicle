"""语义检索：把每天的章节/日记导出成 basic-memory 笔记，再调它的向量检索。

只依赖标准库，不 import 宿主 SDK：

* 导出只在浏览页点「同步索引」时发生，正文由 ``store`` 里已过滤好的内容提供
  （猫娘日记的私密条目在这里拿不到，天然不会外泄）。
* 检索是一次性的 ``bm`` 子进程，没有常驻进程、没有后台定时器；
  ``bm`` 不存在或超时都只返回 ``available=False``，不抛异常。
"""

from __future__ import annotations

import json
import os
import re
import shutil
import subprocess
import sys
from pathlib import Path
from typing import Callable, Iterable, Mapping, Sequence

#: 笔记种类 → （库内子目录，中文名，frontmatter 的 type）
NOTE_KINDS: dict[str, tuple[str, str, str]] = {
    "chapter": ("chapters", "章节", "chronicle_chapter"),
    "diary": ("diary", "日记", "chronicle_diary"),
    "memo": ("memo", "备忘录", "chronicle_memo"),
    "cat_diary": ("cat_diary", "猫娘日记", "chronicle_cat_diary"),
    "card": ("cards", "记忆卡", "memory_card"),
}

#: basic-memory 库里的固定前缀（与宿主项目名无关，只影响文件位置）。
VAULT_SUBDIR = "chronicle"

DAY_RE = re.compile(r"(\d{4}-\d{2}-\d{2})")
FRONT_MATTER_RE = re.compile(r"\A---\s*\n.*?\n---\s*\n", re.S)
MARKDOWN_HEADING_RE = re.compile(r"(?m)^#{1,6}\s*")
MARKDOWN_QUOTE_RE = re.compile(r"(?m)^>\s?")
#: 章节正文开头的元信息块（共 N 句 / 出场统计 / 自动编排说明）
CHAPTER_PREAMBLE_RE = re.compile(r"^第\s*\d+\s*章.*?自动编排[^。]*。")
#: 查询切片的切分符（标点与空白都不算内容）
_GRAM_SPLIT_RE = re.compile(r"[\s，。！？、,.!?;；:：\"'“”‘’()（）\-—…]+")
SNIPPET_TRIM = " \t\r\n　"


def note_path(vault: str | Path, kind: str, day: str) -> Path:
    """某天某类内容在库里的落点。"""

    folder = NOTE_KINDS[kind][0]
    return Path(vault) / VAULT_SUBDIR / folder / f"{day}.md"


def render_note(kind: str, day: str, body: str, *, title: str = "") -> str:
    """拼出带 frontmatter 的笔记（basic-memory 靠它建索引）。"""

    _, label, type_name = NOTE_KINDS[kind]
    heading = title or f"{day} · {label}"
    head = (
        "---\n"
        f'title: "{heading}"\n'
        f"type: {type_name}\n"
        f"date: {day}\n"
        "tags:\n"
        "  - chronicle\n"
        f"  - {kind}\n"
        "---\n\n"
    )
    return head + str(body or "").strip() + "\n"


def _atomic_write(path: Path, text: str) -> None:
    tmp = path.with_name(path.name + ".tmp")
    tmp.write_text(text, encoding="utf-8")
    tmp.replace(path)


def export_notes(
    notes: Iterable[tuple[str, str, str]], vault: str | Path
) -> dict:
    """把 ``(kind, day, body)`` 写成笔记；内容没变的不重写。

    返回 ``{"written": n, "unchanged": n, "skipped": n}``。
    """

    written = unchanged = skipped = 0
    for kind, day, body in notes:
        text_body = str(body or "").strip()
        if kind not in NOTE_KINDS or not DAY_RE.fullmatch(str(day or "")) or not text_body:
            skipped += 1
            continue
        path = note_path(vault, kind, day)
        rendered = render_note(kind, day, text_body)
        if path.is_file():
            try:
                if path.read_text(encoding="utf-8", errors="replace") == rendered:
                    unchanged += 1
                    continue
            except OSError:
                pass
        path.parent.mkdir(parents=True, exist_ok=True)
        _atomic_write(path, rendered)
        written += 1
    return {"written": written, "unchanged": unchanged, "skipped": skipped}


def export_cards(cards: Iterable[Mapping], vault: str | Path) -> dict:
    """记忆卡 → 一篇一个 md（文件名用卡片 id，改标题也不会换文件）。

    只该传 ``memories.exportable()`` 过滤过的卡：草稿、归档、私密卡不进知识库。
    """

    from . import memories as memories_mod

    written = unchanged = skipped = 0
    for card in cards:
        card_id = str(card.get("id") or "").strip()
        day = str(card.get("date") or "").strip()
        title = str(card.get("title") or "").strip()
        if not card_id or not DAY_RE.fullmatch(day) or not title:
            skipped += 1
            continue
        body = memories_mod.note_markdown(card)
        path = Path(vault) / VAULT_SUBDIR / "cards" / f"{card_id}.md"
        rendered = render_note("card", day, body, title=title)
        if path.is_file():
            try:
                if path.read_text(encoding="utf-8", errors="replace") == rendered:
                    unchanged += 1
                    continue
            except OSError:
                pass
        path.parent.mkdir(parents=True, exist_ok=True)
        _atomic_write(path, rendered)
        written += 1
    return {"written": written, "unchanged": unchanged, "skipped": skipped}


def strip_front_matter(text: str) -> str:    return FRONT_MATTER_RE.sub("", str(text or ""), count=1)


def make_snippet(text: str, *, query: str = "", limit: int = 160) -> str:
    """截一小段给人看：优先围绕查询词，其次挑查询切片最密的位置。"""

    body = strip_front_matter(text)
    # 笔记正文里满是 Markdown 记号，片段里留着只会挤掉真正的字
    body = MARKDOWN_HEADING_RE.sub("", body)
    body = MARKDOWN_QUOTE_RE.sub("", body)
    body = re.sub(r"\s+", " ", body).strip()
    # 章节开头的「共 N 句 / 出场：…」只是元信息，留着会把片段挤到统计上
    body = CHAPTER_PREAMBLE_RE.sub("", body, count=1).strip()
    if not body:
        return ""
    cap = max(20, int(limit or 160))
    if len(body) <= cap:
        return body
    needle = str(query or "").strip()
    at = body.find(needle) if needle else -1
    if at < 0 and needle:
        # 语义命中往往不是原字：退一步找几个查询切片出现得最密的位置
        at = _best_offset(body, _grams(needle))
    if at < 0:
        return body[:cap].strip(SNIPPET_TRIM) + "…"
    start = max(0, at - cap // 3)
    piece = body[start : start + cap].strip(SNIPPET_TRIM)
    prefix = "…" if start > 0 else ""
    suffix = "…" if start + cap < len(body) else ""
    return prefix + piece + suffix


#: 查询切片的窗口半径：窗口内命中的切片越多，越像「相关的那个位置」。
_OFFSET_RADIUS = 240


def _grams(query: str, *, size: int = 2, cap: int = 24) -> list[str]:
    """把查询切成若干字符切片（中文按两字切），用于在正文里找最相关的位置。"""

    grams: list[str] = []
    for part in _GRAM_SPLIT_RE.split(str(query or "")):
        if len(part) < size:
            continue
        for index in range(len(part) - size + 1):
            gram = part[index : index + size]
            if gram not in grams:
                grams.append(gram)
            if len(grams) >= cap:
                return grams
    return grams


def _best_offset(body: str, grams: Sequence[str]) -> int:
    """在正文里给查询挑一个最像的位置；一个都找不到返回 -1。

    「主人」「猫娘」这类称呼在整篇里出现成百上千次，按出现次数倒数加权，
    免得片段总是落在开头的出场统计上。
    """

    if not grams:
        return -1
    weights = {}
    for gram in grams:
        count = body.count(gram)
        if count:
            weights[gram] = 1.0 / count
    if not weights:
        return -1
    # 最罕见的那个切片最像"这段在说的事"，一个窗口都凑不出两个切片时就用它
    rarest = max(weights, key=lambda item: weights[item])
    fallback_at = body.find(rarest)
    best_at, best_score = -1, 0.0
    for gram, weight in weights.items():
        at = body.find(gram)
        hits = 0
        while at >= 0 and hits < 3:
            window = body[max(0, at - _OFFSET_RADIUS) : at + _OFFSET_RADIUS]
            score = sum(1.0 for item in grams if item in window and item != gram) * weight
            if score > best_score:
                best_at, best_score = at, score
            at = body.find(gram, at + 1)
            hits += 1
    return best_at if best_at >= 0 else fallback_at


def kind_of(note: Mapping) -> str:
    """从 file_path / permalink 里反推笔记种类。"""

    where = str(note.get("file_path") or note.get("permalink") or "")
    where = where.replace("\\", "/")
    parts = where.split("/")
    for kind, (folder, _, _) in NOTE_KINDS.items():
        if folder in parts:
            return kind
    return "chapter"


def parse_results(
    payload: Mapping, *, query: str = "", snippet_limit: int = 160
) -> list[dict]:
    """把 ``bm tool search-notes --json`` 的结果整理成浏览页能直接渲染的行。"""

    rows: list[dict] = []
    seen: set[tuple[str, str]] = set()
    for item in payload.get("results") or []:
        if not isinstance(item, Mapping):
            continue
        if str(item.get("type") or "entity") != "entity":
            continue
        where = str(item.get("file_path") or item.get("permalink") or "")
        day_match = DAY_RE.search(where) or DAY_RE.search(str(item.get("title") or ""))
        day = day_match.group(1) if day_match else ""
        kind = kind_of(item)
        if not day or (kind, day) in seen:
            continue
        seen.add((kind, day))
        rows.append(
            {
                "date": day,
                "kind": kind,
                "kind_label": NOTE_KINDS.get(kind, ("", "章节", ""))[1],
                "title": str(item.get("title") or ""),
                "snippet": make_snippet(
                    str(item.get("content") or ""),
                    query=query,
                    limit=snippet_limit,
                ),
                "score": item.get("score"),
                "permalink": str(item.get("permalink") or ""),
            }
        )
    return rows


def _no_window() -> int:
    """Windows 上别给浏览页弹黑框。"""

    if sys.platform.startswith("win"):
        return getattr(subprocess, "CREATE_NO_WINDOW", 0)
    return 0


def search(
    query: str,
    *,
    cli: str,
    project: str = "",
    mode: str = "hybrid",
    page_size: int = 20,
    timeout: float = 45.0,
    snippet_limit: int = 160,
) -> dict:
    """跑一次 ``bm`` 检索。任何环境问题都折成 ``available=False``。"""

    text = str(query or "").strip()
    if not text:
        return {"available": True, "ok": False, "reason": "empty_query", "results": []}
    if not cli:
        return {"available": False, "reason": "cli_not_found", "results": []}
    cmd = [cli, "tool", "search-notes", text, "--json", "--page-size", str(max(1, int(page_size or 20)))]
    if project:
        cmd.extend(["--project", project])
    if mode == "vector":
        cmd.append("--vector")
    elif mode == "hybrid":
        cmd.append("--hybrid")
    env = os.environ.copy()
    env["PYTHONIOENCODING"] = "utf-8"
    try:
        proc = subprocess.run(
            cmd,
            capture_output=True,
            timeout=max(5.0, float(timeout or 45.0)),
            env=env,
            creationflags=_no_window(),
        )
    except FileNotFoundError:
        return {"available": False, "reason": "cli_not_found", "results": []}
    except subprocess.TimeoutExpired:
        return {"available": True, "ok": False, "reason": "timeout", "results": []}
    except OSError as exc:  # noqa: BLE001 - 权限/路径问题都不该炸浏览页
        return {"available": False, "reason": f"spawn_failed: {exc}", "results": []}
    stdout = proc.stdout.decode("utf-8", "replace") if isinstance(proc.stdout, bytes) else str(proc.stdout or "")
    if proc.returncode != 0:
        stderr = proc.stderr.decode("utf-8", "replace") if isinstance(proc.stderr, bytes) else str(proc.stderr or "")
        return {
            "available": True,
            "ok": False,
            "reason": "cli_failed",
            "detail": (stderr or stdout).strip()[-400:],
            "results": [],
        }
    payload = _loads(stdout)
    if payload is None:
        return {
            "available": True,
            "ok": False,
            "reason": "bad_json",
            "detail": stdout.strip()[:200],
            "results": [],
        }
    rows = parse_results(payload, query=text, snippet_limit=snippet_limit)
    return {
        "available": True,
        "ok": True,
        "query": text,
        "mode": mode,
        "total": payload.get("total"),
        "count": len(rows),
        "results": rows,
    }


def _loads(raw: str) -> dict | None:
    text = str(raw or "").strip()
    if not text:
        return None
    start = text.find("{")
    if start > 0:
        text = text[start:]
    try:
        data = json.loads(text)
    except (ValueError, TypeError):
        return None
    return data if isinstance(data, dict) else None


def which_cli(explicit: str = "") -> str:
    """找 ``basic-memory`` / ``bm`` 可执行文件；找不到返回空串。"""

    candidate = str(explicit or "").strip()
    if candidate:
        if Path(candidate).is_file():
            return candidate
        found = shutil.which(candidate)
        if found:
            return found
    for name in ("basic-memory", "bm"):
        found = shutil.which(name)
        if found:
            return found
    return ""


def _config_file() -> Path:
    return Path.home() / ".basic-memory" / "config.json"


def read_bm_config() -> dict:
    """读 basic-memory 自己的 config.json（只看默认项目与语义开关）。"""

    path = _config_file()
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return {}
    return data if isinstance(data, dict) else {}


def resolve_vault(explicit: str = "") -> str:
    """库目录：配置优先，否则用 basic-memory 默认项目的路径。"""

    candidate = str(explicit or "").strip()
    if candidate:
        return candidate
    config = read_bm_config()
    name = str(config.get("default_project") or "").strip()
    project = (config.get("projects") or {}).get(name) or {}
    return str(project.get("path") or "").strip()


def resolve_project(explicit: str = "") -> str:
    candidate = str(explicit or "").strip()
    if candidate:
        return candidate
    return str(read_bm_config().get("default_project") or "").strip()


def semantic_enabled_in_bm() -> bool:
    return bool(read_bm_config().get("semantic_search_enabled"))


def reindex_command(cli: str, project: str = "", *, full: bool = False) -> list[str]:
    cmd = [cli, "reindex"]
    if full:
        cmd.append("--full")
    if project:
        cmd.extend(["--project", project])
    return cmd


def run_reindex(
    cli: str, project: str = "", *, timeout: float = 900.0, full: bool = False
) -> dict:
    """让 basic-memory 重建索引 + 向量；同样不抛异常。"""

    if not cli:
        return {"ok": False, "reason": "cli_not_found"}
    cmd = reindex_command(cli, project, full=full)
    env = os.environ.copy()
    env["PYTHONIOENCODING"] = "utf-8"
    try:
        proc = subprocess.run(
            cmd,
            capture_output=True,
            timeout=max(30.0, float(timeout or 900.0)),
            env=env,
            creationflags=_no_window(),
        )
    except FileNotFoundError:
        return {"ok": False, "reason": "cli_not_found"}
    except subprocess.TimeoutExpired:
        return {"ok": False, "reason": "timeout"}
    except OSError as exc:  # noqa: BLE001
        return {"ok": False, "reason": f"spawn_failed: {exc}"}
    out = proc.stdout.decode("utf-8", "replace") if isinstance(proc.stdout, bytes) else str(proc.stdout or "")
    if proc.returncode != 0:
        err = proc.stderr.decode("utf-8", "replace") if isinstance(proc.stderr, bytes) else str(proc.stderr or "")
        return {"ok": False, "reason": "cli_failed", "detail": (err or out).strip()[-400:]}
    return {"ok": True, "detail": out.strip()[-400:]}


def collect_notes(
    days: Sequence[str], read: Callable[[str, str], str]
) -> list[tuple[str, str, str]]:
    """按天调 ``read(kind, day)`` 收集正文（读不到就跳过）。"""

    notes: list[tuple[str, str, str]] = []
    for day in days:
        for kind in NOTE_KINDS:
            try:
                body = read(kind, day)
            except Exception:  # noqa: BLE001 - 单天坏了不影响整体同步
                body = ""
            if body and str(body).strip():
                notes.append((kind, str(day), str(body)))
    return notes
