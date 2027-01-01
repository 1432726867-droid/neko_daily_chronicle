"""一天一份「素材包」：所有模型任务共用同一段逐字节稳定的前缀。

DeepSeek 的前缀缓存按**字节**匹配，命中部分按缓存价计费。要做到
"调用次数可以多、素材只付一次钱"，就只有一条纪律：

    同一天的所有任务，material 必须逐字节相同。

因此这个模块负责：
- 用固定算法把当天的统计、备忘录、原话拼成一段文本（不含时间戳、不排序随机）；
- 落盘到 ``data/material/<day>.txt``，之后**只读不重建**，重试/重启都复用同一份；
- 用 sha1 记录指纹，方便在日志与面板里核对"是不是同一份素材"。
"""

from __future__ import annotations

import hashlib
import pathlib
from collections.abc import Sequence
from typing import Any

from . import diary as diary_mod

#: 素材包格式版本：改拼接方式时递增，旧文件会按新版本重建一次。
PACK_VERSION = "v2"

#: 备忘录路线素材里备忘录的长度上限。
MEMO_CHAR_LIMIT = 6000


def _stats_line(day: str, stats: Any, config: Any) -> str:
    keyword_text = "、".join(term for term, _ in stats.keywords[:6]) or "无"
    return (
        f"【统计】共 {stats.total} 句；{diary_mod._span_text(stats)}；"
        f"本地心情推测 {stats.mood_emoji}{stats.mood_label}；本地关键词 {keyword_text}"
    )


def build(day: str, turns: Sequence[Any], stats: Any, config: Any, *, memo: str = "") -> str:
    """拼出当天素材包（原话路线）：只含统计 + 当天对话原话，不放备忘录。

    备忘录是当天对话的下游摘要，再塞回素材会和原话重复计费、也容易把旧摘要的错误
    带进日记；需要「使用备忘录生成」时走 ``build_memo_pack``，两条路线互斥。
    同样的输入必须得到同样的字符串（可复现）。
    """

    master = getattr(config, "master_name", "主人") or "主人"
    catgirl = getattr(config, "catgirl_name", "猫娘") or "猫娘"
    lines = [
        f"【素材包 {PACK_VERSION}·对话原话】",
        f"【日期】{day}",
        f"【称呼】主人={master}；猫娘={catgirl}",
        _stats_line(day, stats, config),
        "",
        "【当天对话原话（事实来源，按时间顺序）】",
        diary_mod.build_transcript(turns, config),
        "",
    ]
    return "\n".join(lines)


def build_memo_pack(day: str, stats: Any, memo: str, config: Any) -> str:
    """拼出「备忘录路线」素材：只含统计 + 当天备忘录，不附对话原话。"""

    master = getattr(config, "master_name", "主人") or "主人"
    catgirl = getattr(config, "catgirl_name", "猫娘") or "猫娘"
    memo_body = str(memo or "").strip()
    if len(memo_body) > MEMO_CHAR_LIMIT:
        memo_body = memo_body[:MEMO_CHAR_LIMIT] + "…"
    lines = [
        f"【素材包 {PACK_VERSION}·备忘录】",
        f"【日期】{day}",
        f"【称呼】主人={master}；猫娘={catgirl}",
        _stats_line(day, stats, config),
        "",
        "【当天备忘录（唯一依据）】",
        memo_body,
        "",
    ]
    return "\n".join(lines)


def digest(text: str) -> str:
    return hashlib.sha1(text.encode("utf-8")).hexdigest()[:16]


def material_path(data_root: pathlib.Path, day: str) -> pathlib.Path:
    path = pathlib.Path(data_root) / "material" / f"{day}.txt"
    path.parent.mkdir(parents=True, exist_ok=True)
    return path


def load_or_build(data_root: pathlib.Path, day: str, builder) -> tuple[str, str, bool]:
    """读已落盘的素材包；不存在才调用 ``builder()`` 生成并写盘。

    返回 ``(文本, sha1, 是否新建)``。已存在时**永不重建**——重建会改变字节，
    把当天的缓存前缀全部作废。
    """

    path = material_path(data_root, day)
    if path.exists():
        try:
            text = path.read_text(encoding="utf-8")
            if text.strip():
                return text, digest(text), False
        except OSError:
            pass
    text = builder()
    path.write_text(text, encoding="utf-8")
    return text, digest(text), True
