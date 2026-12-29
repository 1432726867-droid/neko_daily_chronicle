"""对话编年史（neko_daily_chronicle）—— N.E.K.O 插件入口。

做三件事：

1. **完整留存**：``@message(source="chat")`` 实时接住每一条聊天消息，
   ``@timer_interval`` 定时从消息总线补录漏掉的轮次，两条来源按指纹去重，
   按日期写进只追加的 ``raw/YYYY-MM-DD.jsonl``；
2. **编成章节**：按日期把当天原话编排成小说式章节 ``chapters/YYYY-MM-DD.md``
   （分场景、标时间、标说话人，不改写原话）；
3. **另写日记**：为每一章生成 ``diary/YYYY-MM-DD.md``——复用宿主已配置的
   模型写一篇真日记；**模型不可用时日记留空**（不写文件，等模型可用后再生成）。

设计取向：**原始记录先行**。章节和日记都可以随时重算，原始 JSONL 不会被覆盖，
因此换模型、改格式、修 bug 都不会丢掉已经记下的对话。
"""

from __future__ import annotations

import asyncio
import base64
import binascii
import contextvars
import functools
import importlib
import inspect
import io
import json
import os
import random
import re
import shutil
import threading
import time
from collections import OrderedDict, deque
from collections.abc import Mapping
from pathlib import Path
from typing import Any

from plugin.sdk.plugin import (
    Err as Err,  # re-export：测试与外部代码仍从插件模块取 Err
)
from plugin.sdk.plugin import (
    NekoPluginBase,
    Ok,
    SdkError,
    lifecycle,
    llm_tool,
    message,
    neko_plugin,
    timer_interval,
)

from .chronicle import archive as archive_mod
from .chronicle import capsule as capsule_mod
from .chronicle import catalog as catalog_mod
from .chronicle import chapter as chapter_mod
from .chronicle import config as config_mod
from .chronicle import daughter as daughter_mod
from .chronicle import daughter_memory as daughter_mem_mod
from .chronicle import diary as diary_mod
from .chronicle import harvest, host_store
from .chronicle import llm as llm_mod
from .chronicle import material as material_mod
from .chronicle import memo as memo_mod
from .chronicle import memories as memories_mod
from .chronicle import reader as reader_mod
from .chronicle import screening as screening_mod
from .chronicle import tasks as tasks_mod
from .chronicle import voice as voice_mod
from .chronicle.memory import MemoryStore
from .chronicle.models import (
    ROLE_ASSISTANT,
    ROLE_DAUGHTER,
    ROLE_SPIRIT,
    ROLE_SYSTEM,
    ROLE_UNKNOWN,
    ROLE_USER,
    Turn,
    local_day_key,
    numbered_turns,
    visible_turns,
)
from .chronicle.store import ChronicleStore

PLUGIN_ID = "neko_daily_chronicle"

#: 常驻 LLM 工具 ``chronicle`` 的参数表（改配置里的精灵名/档位时重新注册会复用）。
#: 参数语义写在 schema 里（工具自己的契约），描述正文只负责人设，不塞小抄和约束句。
CHRONICLE_TOOL_PARAMS: dict[str, Any] = {
    "type": "object",
    "properties": {
        "action": {
            "type": "string",
            "enum": [
                "look",
                "read_diary",
                "write_diary",
                "write_capsule",
                "read_capsule",
                "get_turn",
                "memory_card",
                "send_image",
            ],
            "description": (
                "look 按关键词查往事；get_turn 取某天第 index 条原文；"
                "read_diary / write_diary 读 / 写每日日记；"
                "read_capsule / write_capsule 读 / 封时间胶囊；"
                "memory_card 翻记忆卡；send_image 把某天第 index 张照片发到聊天里。"
            ),
        },
        "date": {"type": "string", "description": "日期（YYYY-MM-DD，省略=今天）"},
        "index": {
            "type": "integer",
            "description": "序号（从 1 开始）：get_turn / send_image 是当天第几条 / 第几张；memory_card 是记忆卡序号",
        },
        "text": {"type": "string", "description": "关键词、日记 / 胶囊正文或记忆卡名称"},
    },
    "required": ["action"],
}


def chronicle_tool_description(
    name: str = "叙白", tier: int = 2, master_name: str = "主人"
) -> str:
    """猫娘看到的 ``chronicle`` 工具描述；三档与分工档位合并（配置 ``spirit_tier``）。

    - 1 档 · 叙白模式（最省）：只讲叙白是谁，工具只留写日记 / 封胶囊；
    - 2 档 · 混合（默认）：精简人设（保留原意、不带小抄和约束句）+ 一句工具能力；
    - 3 档 · 猫娘模式：不出现叙白人设，描述只讲这套工具能做什么（中性功能说明）。
    称呼一律跟随配置：``name`` = 精灵名，``master_name`` = 用户称呼（不写死「主人」）。
    """

    clean = " ".join(str(name or "").split()) or "叙白"
    master = " ".join(str(master_name or "").split()) or "主人"
    try:
        level = int(tier)
    except (TypeError, ValueError):
        level = 2
    if level <= 1:
        return (
            f"{clean}是{master}送你的、住在你身边的小精灵，叫它名字或报日期+条数时会自己开口。"
            "这个工具里只留 write_diary（写日记）和 write_capsule（封胶囊）给你用。"
        )
    if level == 2:
        persona = (
            f"{clean}是{master}送你的小精灵，平时蜷在你头顶睡觉，叫醒就调皮捣蛋；"
            "嘴上不服、爱讲让人脸红心跳的话，被你抱进怀里捂住嘴或揍飞也不记仇，心里最向着你。"
        )
        ability = (
            f"叫“{clean}”或报日期+条数时它会自己开口。它替你存着往事、照片、每日日记、记忆卡和时间胶囊，"
            "需要时也能调用本工具的各个 action（参数见字段说明）。"
        )
        return "\n".join((persona, ability))
    return (
        f"这套工具存着你跟{master}的往事、照片、每日日记、记忆卡和时间胶囊，"
        "需要翻看或记录时调用，一次一个 action："
        "look 按关键词查往事；get_turn 取某天第 index 条原文；"
        "read_diary / write_diary 读 / 写每日日记；"
        "read_capsule / write_capsule 读 / 封时间胶囊；"
        "memory_card 按名称或序号翻记忆卡；send_image 把某天第 index 张照片发到聊天里。"
        "date 省略按今天，index 从 1 开始，text 放关键词、正文或卡片名。"
    )

#: 低功耗三档：最近 5 分钟有对话算醒着，5~30 分钟打盹，超过 30 分钟（或猫娘变猫）睡觉。
POWER_DOZE_SECONDS = 300.0
POWER_SLEEP_SECONDS = 1800.0
#: 三档各自的轮询间隔：醒着 1 秒、打盹 3 秒、睡觉 5 秒（叫名字也要在 5 秒内被听见）。
POWER_POLL_AWAKE = 1.0
POWER_POLL_DOZE = 3.0
POWER_POLL_SLEEP = 5.0

#: ``llm_calls.jsonl`` 只增不减会让「模型用量」每次打开都整份读；超过这个大小就裁剪一次，
#: 只保留最近 ``LLM_CALLS_KEEP_LINES`` 行（约 3 MB / 一年用量，够看趋势）。
LLM_CALLS_MAX_BYTES = 3 * 1024 * 1024
LLM_CALLS_KEEP_LINES = 20000

#: 桌面悬浮窗宿主优先用哪个 Python：不写死路径，按「插件目录 → 安装根」逐级找宿主自带的运行时。
#: 都找不到就返回 None，交给 ``neko_window_host.env`` 自己按系统 Python / PATH / 环境变量探测。
def _window_python_hint(plugin_dir: Path) -> Path | None:
    """找插件随包便携 Python 或宿主安装目录里的 bandd venv（有 python.exe 才算）。

    以前这里写死的是开发机路径 ``D:\\N.E.K.O\\bandd\\.venv\\Scripts``，换台机器指过去就是空。
    现在从插件目录一路上溯到安装根，命中哪个用哪个：
    ``<任意一级>/vendor/python``（以后随包带便携运行时）→ ``<任意一级>/bandd/.venv/Scripts``。
    """

    for base in (plugin_dir, *plugin_dir.parents):
        for rel in (Path("vendor") / "python", Path("bandd") / ".venv" / "Scripts"):
            candidate = base / rel
            if (candidate / "python.exe").is_file() or (candidate / "pythonw.exe").is_file():
                return candidate
    return None


def _load_window_host(plugin_dir: Path):
    """拿到 ``neko_window_host`` 包，并返回 ``(WindowHost, 包所在根目录)``。

    查找顺序：

    1. ``<插件目录>/vendor/neko_window_host`` —— 打包发布时用的自带副本，
       这样 zip 出去就是自包含的，装上就能开窗；
    2. ``<.neko-plugin-installations>/shared/neko_window_host`` —— 开发期
       唯一的源码真身，改一处两个插件立刻生效。

    vendor 副本用 ``tools/sync_window_host.py`` 从 shared 同步，别手改。
    """

    import sys

    bases = [
        plugin_dir / "vendor",
        plugin_dir.parent.parent / "shared",
    ]
    for base in bases:
        if not (base / "neko_window_host" / "__init__.py").is_file():
            continue
        text = str(base)
        if text not in sys.path:
            sys.path.insert(0, text)
        from neko_window_host import WindowHost  # noqa: WPS433 - 只在开窗时导入

        return WindowHost, base / "neko_window_host"
    raise RuntimeError(
        "找不到 neko_window_host：插件 vendor 目录里没有副本，"
        "shared 目录也不在（可用 tools/sync_window_host.py 同步一份）"
    )

#: 当前调用来自哪里：``{"source": "llm"}`` 表示正处在 ``chronicle`` 工具内部。
_AUDIT_CTX: contextvars.ContextVar[dict | None] = contextvars.ContextVar(
    "chronicle_audit_ctx", default=None
)

#: 纯前端刷新的入口不记审计，避免把记录淹掉。
_AUDIT_SKIP_ENTRIES = frozenset(
    {
        "status",
        "memories",
        "list_days",
        "dashboard_state",
        "tool_calls",
        "get_config",
        "list_models",
        "fetch_models",
        "check_llm",
        "list_images",
        "get_image_data",
        "get_image_thumb",
        "inspect_capture",
    }
)


async def _await_maybe(value):
    """入口可能是同步函数，统一成可 await 的结果。"""

    if inspect.isawaitable(value):
        return await value
    return value


#: 审计里永远不落盘的参数名（正文可能很长或私密）。
_AUDIT_DROP_KEYS = ("text", "content", "body", "password", "secret", "token", "api_key")
_AUDIT_STR_LIMIT = 120
_AUDIT_LIST_LIMIT = 5


def _audit_scalar(value: Any) -> Any:
    """把单个参数值压成短文本/基础类型。"""

    if isinstance(value, str):
        text = " ".join(value.split())
        return text if len(text) <= _AUDIT_STR_LIMIT else text[:_AUDIT_STR_LIMIT] + "…"
    if value is None or isinstance(value, (bool, int, float)):
        return value
    return _audit_scalar(str(value))


def _audit_value(value: Any, depth: int = 0) -> Any:
    """递归压缩参数值：dict 最多留 12 个键，list 最多留前 5 项。"""

    if isinstance(value, Mapping):
        if depth >= 1:
            return {f"_{len(value)}项": True}
        out: dict[str, Any] = {}
        for key, item in list(value.items())[:12]:
            name = str(key)
            if any(word in name.lower() for word in _AUDIT_DROP_KEYS):
                continue
            if item in (None, ""):
                continue
            out[name] = _audit_value(item, depth + 1)
        return out
    if isinstance(value, (list, tuple)):
        if depth >= 1:
            return [f"…共 {len(value)} 项"]
        items = [_audit_value(item, depth + 1) for item in list(value)[:_AUDIT_LIST_LIMIT]]
        if len(value) > _AUDIT_LIST_LIMIT:
            items.append(f"…共 {len(value)} 项")
        return items
    return _audit_scalar(value)


def _audit_args(args: Mapping[str, Any] | None) -> dict:
    """整理一次调用的参数：去掉正文类参数，记忆卡只留标题等元信息。"""

    out: dict[str, Any] = {}
    for key, value in (args or {}).items():
        name = str(key)
        lower = name.lower()
        if lower in ("text", "content", "body"):
            continue
        if any(word in lower for word in ("password", "secret", "token", "api_key")):
            continue
        if lower == "card" and isinstance(value, Mapping):
            out["card"] = {
                item_key: _audit_scalar(value.get(item_key))
                for item_key in ("id", "title", "date", "status")
                if value.get(item_key) not in (None, "")
            }
            out["card"]["archived"] = bool(value.get("archived"))
            out["card"]["pinned"] = bool(value.get("pinned"))
            continue
        if value in (None, ""):
            continue
        out[name] = _audit_value(value)
    return out


def _audit_result(result: Any) -> dict:
    """把一次调用的返回压成摘要：关键状态 + 返回键 + 条数 + 口播预览（不落长正文）。"""

    if result is None:
        return {}
    kind = type(result).__name__
    if kind == "Err":
        return {"is_error": True}
    value = getattr(result, "value", None) if kind == "Ok" else result
    if not isinstance(value, Mapping):
        return {"type": type(value).__name__}
    summary: dict[str, Any] = {}
    for key in (
        "ok", "found", "saved", "seq", "title", "count", "total", "date", "index", "day",
        "status", "reason", "error", "is_error", "action", "opened",
    ):
        item = value.get(key)
        if key in value and item not in (None, "") and isinstance(item, (bool, int, float, str)):
            summary[key] = _audit_scalar(item)
    for list_key in ("items", "results", "cards", "matches", "entries", "days", "models"):
        if isinstance(value.get(list_key), (list, tuple)):
            summary[f"{list_key}_n"] = len(value[list_key])
    keys = [str(key) for key in list(value.keys())]
    if keys:
        summary["keys"] = keys[:12]
    spoken = value.get("spoken")
    if isinstance(spoken, str) and spoken.strip():
        summary["spoken"] = _audit_scalar(spoken)
    return summary


def _audit_owner_plugin(owner):
    """从路由实例或插件实例上找到真正的插件对象。"""

    if owner is None:
        return None
    plugin = getattr(owner, "main_plugin", None)
    if plugin is not None:
        return plugin
    return owner if hasattr(owner, "_record_tool_call") else None


def _wrap_entry_fn(entry_id: str, fn):
    """在入口函数外面套一层审计（在装饰器注册之前包，宿主拿到的就是带记录的）。"""

    @functools.wraps(fn)
    async def _audited(*args, **kwargs):
        ctx = _AUDIT_CTX.get()
        plugin = _audit_owner_plugin(args[0] if args else None)
        if plugin is None or ctx is not None or entry_id in _AUDIT_SKIP_ENTRIES:
            return await _await_maybe(fn(*args, **kwargs))
        started = time.perf_counter()
        brief = dict(kwargs)
        try:
            result = await _await_maybe(fn(*args, **kwargs))
        except Exception as exc:  # noqa: BLE001 - 记录后照常抛给宿主
            plugin._record_tool_call(
                entry=entry_id,
                source="entry",
                ok=False,
                started=started,
                args=brief,
                error=str(exc),
            )
            raise
        failed = type(result).__name__ == "Err"
        plugin._record_tool_call(
            entry=entry_id,
            source="entry",
            ok=not failed,
            started=started,
            args=brief,
            error=str(getattr(result, "error", "")) if failed else "",
            result=result,
        )
        return result

    return _audited


def _install_entry_audit(original_decorator):
    """把 ``plugin_entry`` 换成带审计的版本。"""

    def _audited_plugin_entry(*args, **kwargs):
        entry_id = str(kwargs.get("id") or (args[0] if args else "") or "")
        decorate = original_decorator(*args, **kwargs)
        if not entry_id:
            return decorate

        def _decorate(fn):
            return decorate(_wrap_entry_fn(entry_id, fn))

        return _decorate

    return _audited_plugin_entry

#: 定时器间隔在装饰器求值时固定，因此直接写字面量（官方 check --release 也要求
#: seconds 是字面数值）：60 秒补录 / 600 秒收尾 / 1800 秒备忘录 / 3600 秒时间胶囊。

#: 拾光开启时，用多快的轻量轮询接住 ``#拾光`` 命令；关闭时这个任务不会创建。
#: 补录是 60 秒一轮，命令等不了那么久，所以单独走一个只读几条记录的短轮询。
CATALOG_WATCH_SECONDS = 5.0

#: finalize_tick 的补写调度参数（本地时间）。
#: 只在 18:00–21:00 之间动模型：白天和深夜都不跑，避开限流高峰。
FINALIZE_WINDOW_HOURS = (18, 21)
#: 只要存在「已结束但没日记」的日期就尝试；失败后每隔 FINALIZE_RETRY_SECONDS 重试，
#: 当天最多 FINALIZE_MAX_ATTEMPTS 次（含首次），3 次都失败今天不再尝试，次日继续补。
FINALIZE_RETRY_SECONDS = 600
FINALIZE_MAX_ATTEMPTS = 3

#: 历史补漏：每 BACKFILL_CHECK_SECONDS 检查一次（5 天一个周期），
#: 一次最多补 BACKFILL_PER_RUN 天；漏跑的周期下次窗口一起补。
BACKFILL_CHECK_SECONDS = 5 * 86400
BACKFILL_PER_RUN = 5
BACKFILL_MAX_TRIES = 3


def _in_finalize_window(now: float | None = None) -> bool:
    """现在是否落在允许跑模型整理的时间窗里（默认 18:00–21:00 本地时间）。"""

    moment = float(now) if now is not None else time.time()
    start, end = FINALIZE_WINDOW_HOURS
    return start <= time.localtime(moment).tm_hour < end

#: 解析后的轮次按天缓存的条数上限（超过就丢最久未用的那天，避免长年运行内存增长）。
TURNS_CACHE_DAYS = 8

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


#: 章节图片：存在插件可写静态目录的 images/<日期>/ 下，
#: 由宿主静态服务按 /plugin/<id>/ui/images/... 直接返回，浏览页不用走 base64。
IMAGE_DIR_NAME = "images"
IMAGE_EXTS = {".png", ".jpg", ".jpeg", ".gif", ".webp", ".bmp"}
#: 单张图片上限（解码后字节数）。再大就走 /runs 传参不划算。
IMAGE_MAX_BYTES = 25 * 1024 * 1024
#: 浏览页「相册合集」一次最多返回多少张（只回元信息，不回图片本体）。
IMAGE_LIST_LIMIT = 1000
#: 图片记忆最多允许的字数。
IMAGE_MEMORY_MAX_CHARS = 2000
#: 推送给猫娘时，单张图直接走 base64 的上限；超过就改发缩略图，避免消息过大。
#: 宿主的 push_message 对 inline 图片有硬上限（2026-12-19 实测 524061B payload，
#: base64 约 1.33 倍 → 原图最多 ~390KB）；以前写 6MB 时 3~4MB 的 PNG 会被宿主
#: 以 payload_too_large 拒收。这里留余量按 260KB 算，超过就走缩略图/压缩。
PUSH_IMAGE_MAX_BYTES = 260 * 1024
#: 相册预览用的缩略图：放在 ``images/<日期>/thumbs/``，长边不超过 480px。
THUMB_DIR_NAME = "thumbs"
THUMB_MAX_SIDE = 480
THUMB_QUALITY = 82
#: Pillow 惰性导入 + 失败缓存（宿主没装也不影响原图浏览）。
_PIL_CACHE: dict[str, Any] = {"checked": False}


def _pil_modules() -> tuple[Any, Any]:
    """惰性导入 Pillow；失败后缓存结果，避免反复 import。"""

    if not _PIL_CACHE["checked"]:
        _PIL_CACHE["checked"] = True
        try:
            from PIL import Image, ImageOps

            _PIL_CACHE.update(ok=True, image=Image, ops=ImageOps)
        except Exception as exc:  # noqa: BLE001 - 没装 Pillow 也要能浏览原图
            _PIL_CACHE.update(ok=False, error=str(exc))
    if _PIL_CACHE.get("ok"):
        return _PIL_CACHE["image"], _PIL_CACHE["ops"]
    return None, None


def _catalog_reason_text(reason: str) -> str:
    """把拾光开窗失败的内部原因翻译成主人能看懂的一句。"""

    detail = str(reason or "unknown")
    if detail.startswith(("tk_import_failed", "tk_unavailable", "tk_build_failed")):
        return "本机 Python 缺少 Tk 图形库（Linux 可先安装 python3-tk）"
    if detail == "no_python_with_tk":
        return "本机没找到带 Tk 的 Python，装一个 python.org 的 Python 3.10+，或用环境变量 NEKO_WINDOW_PYTHON 指定"
    if detail.startswith("spawn_failed"):
        return "带 Tk 的 Python 启动失败（详见 window_host.log）"
    if "timeout" in detail:
        return "Tk 初始化超时，请稍后重试"
    return detail[:160]


#: Python 官方下载页（系统对话框里点「是」就打开它）。
PYTHON_DOWNLOAD_URL = "https://www.python.org/downloads/windows/"
#: 「要不要装 Python」的系统对话框一小时最多弹一次，免得主人连点命令被反复打扰。
PYTHON_PROMPT_COOLDOWN = 3600.0


def _python_needs_install(reason: str) -> bool:
    """开窗失败是不是「本机 Python 不给力」这一类（值得弹下载引导）。"""

    detail = str(reason or "")
    return detail == "no_python_with_tk" or detail.startswith("spawn_failed")


def _ask_install_python() -> bool:
    """Windows 原生对话框问要不要打开 Python 下载页；返回是否点了「是」。

    走 ``ctypes`` 调 ``MessageBoxW``：这时候 Tk 正开不起来，正好还能用，不依赖任何 GUI 库；
    非 Windows 或调不出来就返回 False，只留聊天里的文字提示。
    """

    import sys

    if sys.platform != "win32":
        return False
    try:
        import ctypes

        MB_YESNO = 0x00000004
        MB_ICONQUESTION = 0x00000020
        MB_SETFOREGROUND = 0x00010000
        IDYES = 6
        message = (
            "拾光悬浮窗需要一个带图形库（Tk）的 Python，本机没找到。\n\n"
            "要现在打开 Python 官方下载页吗？装好 3.10 以上，再发一次 #拾光 就能开窗。\n"
            "安装时保持默认选项，别取消 tcl/tk 那一项。"
        )
        answer = ctypes.windll.user32.MessageBoxW(
            None,
            message,
            "拾光 · 缺少 Python",
            MB_YESNO | MB_ICONQUESTION | MB_SETFOREGROUND,
        )
        return int(answer) == IDYES
    except Exception:  # noqa: BLE001 - 弹不出来就只留聊天提示
        return False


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

#: 第二条抓取触发线：当天新增对话满这么多条就提前抓一次宿主备忘录。
#: 宿主的 system 备忘录是会被反复改写的滚动摘要，隔太久才抓一次，中间过程早被压掉了。
MEMO_TURN_TRIGGER = 20
#: 第一条抓取触发线（时间）：距上次抓取满这么久就抓一次；配置 ``memo_fetch_seconds`` 可覆盖。
MEMO_FETCH_SECONDS = 1800


def _text_overlap(source: str, result: str) -> float:
    """原备忘录的实义字符有多大比例仍出现在结果里（防止模型返回无关内容）。"""

    ignored = set("，。！？、；：,.!?;: \t\r\n-—…（）()【】[]“”\"'‘’")
    source_chars = {ch for ch in source if ch not in ignored}
    if not source_chars:
        return 1.0
    result_chars = {ch for ch in result if ch not in ignored}
    return len(source_chars & result_chars) / len(source_chars)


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


#: 中文数字 → 阿拉伯数字（用于猫娘说"10月7号第13条"这类自然表达）。
_CN_DIGITS = {
    "零": 0, "〇": 0, "一": 1, "二": 2, "两": 2, "三": 3, "四": 4,
    "五": 5, "六": 6, "七": 7, "八": 8, "九": 9,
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


#: 相对日期的中文词（按本地"今天"换算；负数表示未来）。
_CN_RELATIVE_DAYS = {
    "今天": 0, "今日": 0,
    "昨天": 1, "昨日": 1,
    "前天": 2, "前日": 2,
    "明天": -1, "明日": -1,
    "后天": -2, "后日": -2,
    "大后天": -3,
}


def _normalize_day_text(text: str) -> str:
    """把用户/模型说的自然中文日期收敛成 YYYY-MM-DD。

    支持：今天/昨天/前天/明天/后天；M月D号或日；YYYY年M月D号或日；年月日里的中文数字
    （七月七号、十月七日、二〇二六年十月七日）也认。识别不了返回空串。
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

    # 日期没写全时按 今年 → 本月 → 当日 的顺序补全。
    now = time.localtime()
    day_only = _DAY_ONLY_RE.match(raw)
    if day_only is not None:
        day = _chinese_to_int(day_only.group(1))
        if day is not None:
            try:
                return _compose_date(now.tm_year, now.tm_mon, day)  # 缺月 → 本月
            except (ValueError, OverflowError, OSError):
                pass
    month_only = _MONTH_ONLY_RE.match(raw)
    if month_only is not None:
        month = _chinese_to_int(month_only.group(1))
        if month is not None:
            try:
                return _compose_date(now.tm_year, month, now.tm_mday)  # 缺年→今年，缺日→当日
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
        if len(nums) == 2 and None not in nums:  # 月-日 → 今年
            month, day = nums
            return _compose_date(time.localtime().tm_year, month, day)
        if len(nums) == 3 and None not in nums:  # 年-月-日
            return _compose_date(nums[0], nums[1], nums[2])
    except (ValueError, OverflowError, OSError):
        pass
    return ""


def _compose_date(year: int, month: int, day: int) -> str:
    """把 年/月/日 整数拼成 YYYY-MM-DD；非法返回空串。"""

    return time.strftime(
        "%Y-%m-%d",
        time.localtime(time.mktime((int(year), int(month), int(day), 0, 0, 0, 0, 0, -1))),
    )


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
        # 只写「14号/14日」→ 本月；只写「12月」→ 今年（日缺省取当日）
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
    如「叙白12月14号115条」→ ``(今年-12-14, "第115条")``。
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


# 入口审计必须在路由模块导入（装饰器执行）之前装好：宿主注册的是「装饰那一刻」
# 记下的函数对象，事后再改类属性是盖不到的。
try:
    import plugin.sdk.plugin as _sdk_plugin

    _sdk_plugin.plugin_entry = _install_entry_audit(_sdk_plugin.plugin_entry)
except Exception as exc:  # noqa: BLE001 - 装不上就退回旧行为，不影响插件运行
    print(f"[chronicle] 入口审计未安装：{exc}", file=__import__("sys").stderr)

# 路由模块要用上面这些常量和文本解析函数，因此放在类定义前、常量都就绪之后导入，
# 避免包初始化时的循环导入（用 importlib 是为了不触发发布检查的 E402）。
_routers = importlib.import_module(".routers", __package__)
AuditRouter = _routers.AuditRouter
CapsuleRouter = _routers.CapsuleRouter
CatalogRouter = _routers.CatalogRouter
CatDiaryRouter = _routers.CatDiaryRouter
ChronicleRouter = _routers.ChronicleRouter
ConfigRouter = _routers.ConfigRouter
DaughterRouter = _routers.DaughterRouter
ImagesRouter = _routers.ImagesRouter
MemoriesRouter = _routers.MemoriesRouter
ScreeningRouter = _routers.ScreeningRouter
SearchRouter = _routers.SearchRouter


@neko_plugin
class NekoDailyChroniclePlugin(NekoPluginBase):
    """把每天的对话留成章节，并为每章写一篇日记。"""

    #: 按功能域拆分的入口路由；主进程也能据此静态扫描入口元信息。
    __routers__ = [
        ConfigRouter,
        ChronicleRouter,
        CatDiaryRouter,
        ImagesRouter,
        MemoriesRouter,
        ScreeningRouter,
        SearchRouter,
        CapsuleRouter,
        AuditRouter,
        CatalogRouter,
        DaughterRouter,
    ]

    # ── 构造 ────────────────────────────────────────────────────────

    def __init__(self, ctx):
        super().__init__(ctx)
        # 文件日志能大幅方便排障；不同 SDK 版本可能没有这个方法，因此不强制
        try:
            file_logger = self.enable_file_logging(log_level="INFO")
            if file_logger is not None:
                self.logger = file_logger
        except Exception:  # noqa: BLE001 - 没有文件日志也要能跑
            pass

        self._lock = threading.RLock()
        self.cfg = config_mod.ChronicleConfig()
        #: 默认档案（历史数据所在的那个角色）的 store；其它档案由 _archives 懒创建
        self._store: ChronicleStore | None = None
        #: 多角色档案注册表；未初始化时所有读写都走默认档案（单角色行为不变）
        self._archives: archive_mod.ArchiveRegistry | None = None
        #: 当前档案名（跟随宿主当前角色）；空串表示"还没解析"
        self._archive = ""
        self._archive_cache: tuple[str, float] = ("", -1000.0)
        self._started_at = time.time()
        self.memories: MemoryStore | None = None
        # 按天缓存解析过的轮次（键是当天 raw 文件的 mtime），
        # 让"模糊回忆"每次不必把 100 多天重新读一遍。
        self._turns_cache: OrderedDict[str, tuple[float, list[Turn]]] = OrderedDict()
        #: config.schema.json 的解析缓存（键是文件 mtime），避免每次读写配置都重读。
        self._schema_fields_cache: tuple[int, list[dict[str, Any]]] | None = None
        self.data_root: Path | None = None
        self.user_data_root: Path | None = None
        self.llm_endpoint: llm_mod.LlmEndpoint | None = None
        self.llm_reason: str = "no_config"
        self.llm_config_path: str = ""
        self.llm_core_config: dict[str, Any] = {}
        # 最近一次真实探测结果：None=还没探过；True/False=可用/不可用。
        # 与"是否配置了端点"分开——配置了端点≠模型真能调用（401 等）。
        self.llm_probed: bool | None = None
        self.llm_probe_reason: str = ""
        self.llm_probe_detail: str = ""
        # 整理前的小探测结果：模型挂了就别按 150s 逐个任务白烧。
        # 成功一次就记成「今天这个模型的开工确认」，当天不再重复探活（重启后从 state 恢复）。
        self._model_probe_at: float = 0.0
        self._model_probe_ok: bool = False
        self._model_probe_reason: str = ""
        self._model_probe_day: str = ""
        self._model_probe_model: str = ""
        # 端点（地址 + 模型）变了就作废当天的探活确认，换模型后要重新确认一次
        self._llm_endpoint_key: tuple[str, str] | None = None
        # 本次启动/重载的时刻：后台模型任务先静默一会儿，别一重载就烧请求
        self._booted_at: float = 0.0
        # 手动触发模型任务的放行截止时间：非 18-21 点只有这里能开模型。
        self._manual_llm_until: float = 0.0
        # 当天日包的缓存统计（同一份素材下命中多少 prompt token / 约花多少钱）。
        self._pack_stats_day: str = ""
        self._pack_stats: dict[str, float] = {}
        self._ready = False
        self._buffer: list[Turn] = []
        self._panel_day = ""
        self._last_warn = 0.0
        self._startup_task: asyncio.Task | None = None
        # 可写静态目录（static/ 的副本）与其中的章节图片目录（按角色档案各一份）
        self._static_ui_dir: Path | None = None
        self._images_dirs: dict[str, Path] = {}
        # 图片数量按目录 mtime 缓存：面板/浏览页列全部日期时不必反复扫目录
        self._image_count_cache: OrderedDict[str, tuple[int, int]] = OrderedDict()
        # 时间胶囊到期提醒：串行化，避免启动检查与每小时定时器重复推送
        self._capsule_notify_lock = threading.Lock()
        # 放映厅当前打开的那一天。为空时聊天处理器立刻返回，不读任何放映文件。
        self._screening_active_day = ""
        # 拾光：宿主进程句柄。窗口画在 neko_window_host 起的独立进程里。
        self._catalog_host = None
        self._catalog_lock = threading.Lock()
        self._catalog_data_lock = threading.RLock()
        # 拾光开窗失败的聊天提示做节流，避免主人连点命令时刷屏。
        self._catalog_notice_at = 0.0
        # 「本机没有带 Tk 的 Python」的系统下载对话框：一小时最多问一次。
        self._python_prompt_at = 0.0
        # 补录路径每轮都会重读同一条命令，记住上次处理过的那条。
        self._catalog_last_command = ""
        # 补录路径的时间水位（按角色档案各一份）：只把比它新的轮次当作"刚发生"。
        self._harvest_seen_ts: dict[str, float] = {}
        # route_tick(1s) / harvest_tick(60s) / 启动补录可能同时进来：
        # 同一时刻只让一个补录+路由在跑，避免同一轮消息被路由两次。
        self._harvest_busy_lock = threading.Lock()
        # 备忘录「按对话生成」同一时刻只跑一份（memo_tick 与日包收尾可能撞上）。
        self._memo_gen_lock = threading.Lock()
        # finalize 防重叠：日包最长可能超过心跳周期，上一拍没跑完就不许再起一拍。
        self._finalize_lock = threading.Lock()
        # 模型用量日志的追加与裁剪互斥，避免两个线程同时整理同一个 jsonl。
        self._llm_calls_lock = threading.Lock()
        # 宿主对话存储的上一轮文件签名（按角色各一份）：没变就不重复解析。
        self._host_store_signature: dict[str, tuple[int, ...]] = {}
        # 叙白当天是否已经提醒过写日记：每进程每天只提醒一次。
        self._diary_nudge_day = ""
        # 叙白同一个回合最多「出声」一次；每条主人消息进来时复位。
        self._xubai_spoke_turn = False
        # 「找找…」没被她自己接住时的兜底提示做节流，避免连发。
        self._xubai_hint_at = 0.0
        # 「要记进日记」的口头意图：十分钟内只催一次。
        self._diary_intent_at = 0.0
        # 约定/誓言这类「值得记」的时刻：半小时内只提一次。
        self._diary_moment_at = 0.0
        # 已做过 L0 路由的轮次指纹（内存 set + 顺序队列，上限 500）：
        # @message 与总线轮询双通道 / 重复轮询时只路由一次。
        self._routed_turns: set[str] = set()
        self._routed_order: deque[str] = deque()
        # 最近 L0 直出过的记录（``kind:id`` → 时间戳）：L1 工具再次取同一条时提示不重复占 token。
        self._l0_delivered: OrderedDict[str, float] = OrderedDict()
        # 同一轮最多一句害羞埋怨；每条用户消息进来时复位。
        self._shy_said_turn = False
        # route_tick 的空转退避：下次允许轮询的时间与连续无新消息次数。
        self._route_next_at = 0.0
        self._route_idle = 0
        # 低功耗状态：最近一次用户说话的时间、猫娘是否变成猫在睡。
        self._last_user_ts = time.time()
        self._cat_sleep = False
        self._power_state_seen = "awake"
        # 猫娘先一步用 L1 工具拿到的记录（key → 时间戳）：叙白不再重复开口。
        self._l1_delivered: OrderedDict[str, float] = OrderedDict()
        # 本轮用户消息序号：每来一条新的用户消息 +1，工具侧同轮重复调用按它判重。
        self._turn_seq = 0
        # 当天自上次抓取备忘录以来的新对话条数：满 MEMO_TURN_TRIGGER 就提前抓一次
        # （纯内存计数，重载归零，交给时间那条线兜底）。按角色档案各记一份。
        self._memo_pending_turns: dict[str, int] = {}
        self._memo_pending_day: dict[str, str] = {}
        # 上一次抓取宿主备忘录的时间（按角色；0 = 还没抓过）：两条触发线共用这个起点。
        self._memo_last_fetch_ts: dict[str, float] = {}
        # _fetch_memo_once 的重入保护：两条触发线可能同时进来（按角色）。
        self._memo_fetch_busy: set[str] = set()
        # 本轮工具已经交回给猫娘的内容（(轮次, key) → 时间戳）：同轮第二次再取只回短句。
        self._llm_turn_delivered: OrderedDict[tuple[int, str], float] = OrderedDict()
        # 宿主当前会话真正的角色名（从用户消息 meta.lanlan 学到，如「YUI」）：
        # 配置里的猫娘名只是称呼（如「黄豆粉」），拿它当推送目标会被宿主 reroute。
        self._host_lanlan = ""
        # 本轮叙白已经「可见地」回答过的内容（key → {seq, req, spoken, ts}）：
        # 同一轮里猫娘的工具/入口再来取同一条只回短句/叙白原话，避免同一答案出现两次。
        # 同时记请求原文，避免中间混进别的 user 轮次把轮次号顶掉后拦不住入口调用。
        self._spirit_answered: OrderedDict[str, dict[str, Any]] = OrderedDict()
        # 最近一条用户消息原文（比对宿主后台代理传来的 latest_user_request 用）。
        self._last_user_text = ""
        # 猫娘最近用过的开场动作，避免连续撞词，也避开猫娘刚写过的动作。
        self._recent_openers: deque[str] = deque(maxlen=8)
        # 当前这轮路由对应的用户消息时间：只认这之后猫娘的发言（她先答了才不重复开口）。
        self._turn_ts = 0.0
        # 拾光开启期间的命令轮询任务；关闭时为 None。
        self._catalog_watch_task: asyncio.Task | None = None
        # 「女儿」小实验（chronicle/daughter.py）：状态锁、运行态、资料卡、生成令牌
        # （每来一条新用户消息 +1，旧的在途生成据此作废）。
        self._daughter_lock = threading.RLock()
        self._daughter_state = daughter_mod.DaughterState()
        self._daughter_card = daughter_mod.DaughterCard()
        self._daughter_token = 0
        self._daughter_pending: tuple[int, int] | None = None
        self._daughter_loaded = False
        # 女儿所有模型调用共用一把锁：慢模型下先保证插话，整理任务让步。
        self._daughter_llm_lock = threading.Lock()
        # 「一键整理」后台任务状态（只人手触发，不开定时器）。
        self._daughter_tidy_job: dict[str, Any] = {}
        # 「没接模型」提示的冷却时间，避免每次开关配置都刷一条。
        self._daughter_notice_at: float = 0.0
        # 「她有自己声音」边界提示的冷却时间，避免每句都往猫娘上下文里塞。
        self._daughter_hint_at: float = 0.0
        # 本次上场是否已经发过「上场说明（等女儿说话）」：一次上场只发一条。
        self._daughter_handoff_sent = False
        # 在场流水（append-only）与已收进流水的最大时间戳：DeepSeek 前缀缓存靠它稳定。
        self._daughter_transcript: list[str] = []
        self._daughter_transcript_ts: float = 0.0
        # 长期记忆快照：上场第一次开口时算一次，整场复用（每轮重算会让前缀缓存全部失效）。
        self._daughter_memory: list[str] | None = None

        # 入口按功能域注册到路由；同时把入口方法挂回插件实例，
        # 让 `@llm_tool` 与既有调用方仍能通过 `self.entry_xxx(...)` 访问。
        self._routers: list[Any] = []
        for router_cls in self.__routers__:
            router = router_cls()
            self.include_router(router)
            self._routers.append(router)
            for name in vars(router_cls):
                if name.startswith("entry_"):
                    setattr(self, name, getattr(router, name))

    # ── 多角色档案 ──────────────────────────────────────────────────

    @property
    def store(self) -> ChronicleStore | None:
        """当前档案的 store。默认档案就是 data 根目录本身（历史零迁移）。"""

        registry = self._archives
        name = self._archive
        if registry is None or not name or name == registry.default:
            return self._store
        return registry.get(name) or self._store

    @store.setter
    def store(self, value: ChronicleStore | None) -> None:
        """兼容既有赋值（启动/热更新时重建默认档案的 store）。"""

        self._store = value
        registry = getattr(self, "_archives", None)
        if registry is not None:
            registry.adopt_default_store(value)

    def _store_for(self, character: str) -> ChronicleStore | None:
        """按角色取档案 store。名字为空 → 默认档案；全新安装时首个角色即默认档案。"""

        registry = self._archives
        clean = str(character or "").strip()
        if registry is None or not clean:
            return self._store
        if not registry.default:
            # 全新安装：第一个出现的角色占用 data 根目录，成为默认档案
            registry.set_default(clean)
            self._archive = clean
            return self._store
        if clean == registry.default:
            return self._store
        return registry.get(clean) or self._store

    def _turn_archive(self, turn: Turn) -> str:
        """一条轮次该进哪个档案：先看它自己的归属，判不出来就跟随当前角色。"""

        name = str(getattr(turn, "character", "") or "").strip()
        if not name:
            name = archive_mod.character_from_source(getattr(turn, "source", ""))
        if not name:
            name = str((turn.meta or {}).get("lanlan") or "").strip()
        return name or self._current_archive()

    def _guess_host_character(self) -> str:
        """启动时猜宿主当前角色（拿不到就空串，不影响单角色行为）。"""

        try:
            active = host_store.select_store(
                self.user_data_root, self.cfg.memory_store_character
            )
        except Exception:  # noqa: BLE001 - 读不到宿主存储就按未知处理
            active = None
        if active is not None and active.name:
            return active.name
        try:
            return str(getattr(self.ctx, "_current_lanlan", "") or "").strip()
        except Exception:  # noqa: BLE001
            return ""

    def _resolve_current_archive(self) -> str:
        """宿主当前角色 → 档案名。优先宿主给的触发角色，其次最近活跃的宿主存储。"""

        registry = self._archives
        if registry is None:
            return ""
        candidates: list[str] = []
        # 宿主存储的最近活动时间最诚实：谁刚说过话，谁的目录就最新。
        try:
            active = host_store.select_store(
                self.user_data_root, self.cfg.memory_store_character
            )
        except Exception:  # noqa: BLE001 - 宿主存储读不到就只看触发角色
            active = None
        if active is not None and active.name:
            candidates.append(active.name)
        for getter in (
            lambda: getattr(self.ctx, "_current_lanlan", ""),
            lambda: self._host_lanlan,
        ):
            try:
                name = str(getter() or "").strip()
            except Exception:  # noqa: BLE001 - 取不到就换下一个来源
                name = ""
            if name:
                candidates.append(name)
        # 还没钉默认档案（全新安装）时，第一个能认出来的角色就是默认档案
        if not registry.default:
            return candidates[0] if candidates else ""
        for name in candidates:
            if registry.known(name):
                return name
        # 还没建过档的新角色：宿主存储目录名就是它的档案名，首次访问时惰性建档
        if active is not None and active.name:
            return active.name
        return registry.default

    def _current_archive(self) -> str:
        """当前档案名（5 秒缓存：属性在每条消息、每次渲染里都会被读）。"""

        registry = self._archives
        if registry is None:
            return ""
        name, stamp = self._archive_cache
        now = time.time()
        if name and now - stamp < 5.0:
            return name
        resolved = self._resolve_current_archive() or registry.default
        self._archive_cache = (resolved, now)
        return resolved

    def _sync_archive(self) -> str:
        """把"当前档案"对齐到宿主当前角色；切档只换视图，不做任何重建。"""

        registry = self._archives
        if registry is None:
            return ""
        resolved = self._current_archive()
        if resolved and not registry.default:
            # 全新安装：第一个出现的角色成为默认档案（沿用 data 根目录）
            registry.set_default(resolved)
            self.logger.info("已建立默认角色档案：{}", resolved)
        if resolved and resolved != self._archive:
            previous = self._archive
            self._archive = resolved
            self._turns_cache.clear()
            self._panel_day = local_day_key()
            if previous:
                self.logger.info("已切换到角色档案：{} → {}", previous, resolved)
        return self._archive

    # ── 生命周期 ────────────────────────────────────────────────────

    @lifecycle(id="startup")
    async def startup(self, **_):
        self.logger.info("[chronicle-boot] startup() 进入，开始读配置")
        raw_config: dict[str, Any] = {}
        try:
            dumped = await self.config.dump()
            if isinstance(dumped, dict):
                raw_config = dumped
        except Exception as exc:  # noqa: BLE001 - 配置读取失败就用默认值
            self.logger.warning("读取插件配置失败，使用默认值：{}", exc)

        self.cfg = config_mod.ChronicleConfig.from_mapping(raw_config)
        self._sync_tool_description()
        self.logger.info("[chronicle-boot] 配置已解析，开始建数据目录")
        for warning in self.cfg.warnings:
            self.logger.warning("配置项被忽略：{}", warning)

        self.data_root = self._resolve_data_root()
        self.user_data_root = self._resolve_user_data_root(self.data_root)
        self.store = ChronicleStore(self.data_root, self.cfg)
        self.store.ensure_dirs()
        # 多角色档案：默认档案沿用 data 根（历史零迁移），其它角色第一次出现才建档。
        # 默认角色优先按 raw 里的 host.store:<角色> 反推，其次取宿主最近活跃的角色。
        self._archives = archive_mod.ArchiveRegistry(self.data_root, lambda: self.cfg)
        self._archives.adopt_default_store(self._store)
        default_name = self._archives.default or archive_mod.detect_default_character(
            self.data_root, fallback=self._guess_host_character()
        )
        if default_name:
            self._archives.set_default(default_name)
        self._archive = self._archives.default
        self._archive_cache = (self._archive, time.time())
        migrated = self.store.meta_migration or {}
        if migrated.get("files"):
            self.logger.info(
                "元数据已并入 store.db：备忘录 {} 天、整理标记 {} 天、标题 {} 天、"
                "猫娘日记 {} 天；{} 个旧文件已备份到 {}",
                migrated.get("memo"), migrated.get("tidy"), migrated.get("title"),
                migrated.get("entries"), migrated.get("files"), migrated.get("backup") or "-",
            )
        if migrated.get("kept"):
            self.logger.warning(
                "有 {} 个旧元数据文件校验未通过，已保留原文件，下次启动再试",
                migrated.get("kept"),
            )
        self.memories = MemoryStore(self.store)
        # 工具调用审计：只保留最近 30 天，避免长期运行时无限堆积。
        self._prune_tool_calls()
        # 浏览页要显示上传的章节图片：把 static/ 复制到可写目录并注册，
        # 图片存到该目录的 images/<日期>/ 下（宿主静态服务可直接访问）。
        self._register_writable_static_ui()
        self.logger.info("[chronicle-boot] 数据目录/store 就绪，开始 _refresh_llm")
        self._refresh_llm()
        self._booted_at = time.time()
        self._restore_model_probe()
        self.logger.info("[chronicle-boot] _refresh_llm 返回，准备后台任务并 Ok")

        # 启动前收到的消息先补进磁盘
        if self._buffer:
            added = self._flush_buffer()
            self.logger.info("启动前缓存的消息已写入：{}", added)

        self._ready = True
        self._sync_catalog_watch()
        self._panel_day = local_day_key()
        self._daughter_startup()

        # 重活（结算历史天 / 补录总线，可能真调 LLM，单次最长 60s）
        # 放到后台任务里跑——它们不能阻塞宿主的启动握手（只有 10s），
        # 否则整插件会被判定启动超时、打不开。
        if self._startup_task is None or self._startup_task.done():
            self._startup_task = asyncio.create_task(self._startup_heavy())

        stats = self.store.stats()
        return Ok(
            {
                "status": "ready",
                "data_root": str(self.data_root),
                "days": stats.get("days", 0),
                "finalized": [],
                "llm": self._llm_status(),
            }
        )

    async def _startup_heavy(self) -> None:
        """后台启动初始化：结算历史天、补录总线、补一次到期胶囊提醒。

        与 ``startup()`` 解耦：这里会真调 LLM（写日记），单次最长 ``llm_timeout_seconds``，
        放进后台才不会拖垮宿主的启动握手。任何异常都吞掉并记日志，不影响插件已就绪。
        """

        try:
            # 必须让宿主先走完 startup 之后的开机收尾（起定时器、登记就绪），
            # 再开始这边的重活：实测只要同一时刻就开始调模型，宿主收尾会被拖
            # 36 秒（模型请求占住了宿主也要用的线程池），直接触发启动超时。
            await asyncio.sleep(5)
            # 先补录：开机这拍只做轻活，昨天的日包交给 finalize_tick（同一套逻辑，避免重复跑）
            harvested = await self._harvest_from_bus()
            # 开机时补一次到期胶囊提醒（错过 9 点、插件当时没运行的情况）
            await asyncio.to_thread(self._notify_due_capsules)
            stats = self.store.stats()
            store_info = harvested.get("host_store") or {}
            self.logger.info(
                "对话编年史就绪：数据目录 {}，已有 {} 天，补录 {} 条；对话存储 {}（{}）",
                self.data_root, stats.get("days"),
                harvested.get("added", 0),
                store_info.get("used") or "-", store_info.get("source") or "-",
            )
        except Exception as exc:  # noqa: BLE001 - 后台失败不影响插件已就绪
            self.logger.warning("启动后台初始化失败：{}", exc)

    @lifecycle(id="shutdown")
    async def shutdown(self, **_):
        """停机时把缓冲区落盘，并保存状态（阻塞 IO 丢线程，限时收工）。"""

        def flush() -> None:
            with self._lock:
                try:
                    if self.store is not None and self._buffer:
                        # 停机落盘也按角色分档：谁的缓冲进谁的档案（不做新的角色解析）
                        buffered = list(self._buffer)
                        self._buffer.clear()
                        for name, items in archive_mod.group_by_character(
                            buffered, self._archive
                        ).items():
                            store = self._store_for(name)
                            if store is not None:
                                store.append_turns(items)
                    if self.store is not None:
                        state = self.store.load_state()
                        state["last_shutdown"] = time.time()
                        self.store.save_state(state)
                except Exception as exc:  # noqa: BLE001 - 停机流程不抛异常
                    self.logger.warning("停机落盘失败：{}", exc)
                try:
                    # 关闭元数据库：让 SQLite 把 WAL 检查点写回 store.db
                    if self.store is not None:
                        self.store.meta.close()
                    if self._archives is not None:
                        self._archives.close()
                except Exception:  # noqa: BLE001 - 关闭失败不影响停机
                    pass
                self._ready = False

        # 宿主只给 1.5 秒，留一半余量：超时就放弃剩下的清理，别被强杀。
        try:
            await asyncio.wait_for(asyncio.to_thread(flush), timeout=1.0)
        except (asyncio.TimeoutError, Exception) as exc:  # noqa: BLE001 - 停机不能抛
            self.logger.warning("停机落盘超时或失败：{}", exc)
            self._ready = False
        task = getattr(self, "_catalog_watch_task", None)
        if task is not None and not task.done():
            task.cancel()
        self._catalog_watch_task = None
        self._close_catalog_window()
        self.logger.info("对话编年史已停止")
        return Ok({"status": "stopped"})

    @lifecycle(id="config_change")
    async def on_config_change(self, **_):
        """配置面板改动后立刻生效，不重启插件。

        框架并不会传入新旧配置，这里自行 dump 最新配置；
        读不到时保持现有快照，绝不用空映射回落成默认值。
        """

        try:
            dumped = await self.config.dump()
        except Exception as exc:  # noqa: BLE001 - 读不到配置就保持现有快照
            self.logger.warning("配置变更后读取配置失败：{}", exc)
            return Ok({"status": "config_unchanged"})
        if not isinstance(dumped, Mapping):
            return Ok({"status": "config_unchanged"})
        return self._apply_config(dumped)

    def _apply_config(self, mapping: Mapping[str, Any]) -> Ok:
        """按新的配置映射重建配置快照 / store / 模型端点（热生效）。"""

        was_catalog_on = bool(getattr(self.cfg, "catalog_enabled", False))
        self.cfg = config_mod.ChronicleConfig.from_mapping(mapping)
        for warning in self.cfg.warnings:
            self.logger.warning("配置项被忽略：{}", warning)
        # 精灵名可能改了：猫娘那边看到的 chronicle 工具描述同步更新
        self._sync_tool_description()
        if self.store is not None:
            # 目录名可能被改过，重建 store 并确保目录存在。
            # 先把旧元数据库连接关掉：不关的话每保存一次配置就泄漏一个 sqlite 连接，
            # 在 Windows 上还会把 store.db 长期占住。
            try:
                self.store.meta.close()
            except Exception as exc:  # noqa: BLE001 - 关旧连接失败不影响新配置生效
                self.logger.debug("关闭旧 store 连接失败：{}", exc)
            self.store = ChronicleStore(self.data_root, self.cfg)
            self.store.ensure_dirs()
            self.memories = MemoryStore(self.store)
            if self._archives is not None:
                # 目录名/称呼可能变了：非默认档案按新配置重建（历史文件不动）
                self._archives.close()
        self._turns_cache.clear()  # 称呼/口径变了，缓存的轮次作废
        if not self.cfg.screening_enabled:
            # 关闭放映厅后不再参与聊天自动暂停，也不留下活动日期。
            self._screening_active_day = ""
        if not self.cfg.catalog_enabled:
            # 拾光关闭时连窗口一起收起；之后不会加载 Tk。
            self._close_catalog_window()
        elif not was_catalog_on:
            # 在配置页把拾光打开并保存：不用再等命令，立刻把窗口弹出来。
            self._open_catalog_soon()
        # 开关一变就启停命令轮询：关掉后不留任何后台任务。
        self._sync_catalog_watch()
        self._refresh_llm()
        self._daughter_sync_config()
        return Ok({"status": "config_updated", "llm": self._llm_status()})

    # ── 数据采集 ────────────────────────────────────────────────────

    @message(id="capture_chat", source="chat")
    def on_chat_message(self, **_kwargs):
        """实时接住聊天消息。

        ``@message`` 用同步函数：这里只做一次很小的文件追加，而宿主可能在不同
        线程分派消息。任何异常都不能冒泡出去影响宿主的对话流程。
        """

        try:
            turns = harvest.turns_from_message_kwargs(
                _kwargs,
                source="message.chat",
                default_speaker="",
            )
            if not turns:
                return Ok({"captured": 0})
            # 拾光送入聊天的引用/日期引子不再写回原始记录，避免同一段回忆重复入库。
            # 拾光关闭时连这次字符串检查都跳过。
            if self.cfg.catalog_enabled:
                turns = [
                    turn for turn in turns
                    if not catalog_mod.is_catalog_injection(turn.text)
                ]
                if not turns:
                    return Ok({"captured": 0})
            return Ok(self._route_chat_turn(turns))
        except Exception as exc:  # noqa: BLE001 - 采集失败不能影响对话
            self._warn_throttled("聊天消息采集失败：{}", exc)
            return Ok({"captured": 0, "error": "capture_failed"})

    def _unrouted(self, turns: list[Turn]) -> list[Turn]:
        """过滤掉已经做过 L0 路由的用户轮次（@message 与轮询双通道去重）。"""

        out: list[Turn] = []
        for turn in turns:
            if turn.role in (ROLE_USER, ROLE_UNKNOWN) and turn.fingerprint() in self._routed_turns:
                continue
            out.append(turn)
        return out

    def _remember_routed(self, turns: list[Turn]) -> None:
        """记下已路由的用户轮次指纹；内存 set，上限 500。"""

        for turn in turns:
            if turn.role not in (ROLE_USER, ROLE_UNKNOWN):
                continue
            fp = turn.fingerprint()
            if fp in self._routed_turns:
                continue
            self._routed_turns.add(fp)
            self._routed_order.append(fp)
        while len(self._routed_order) > 500:
            self._routed_turns.discard(self._routed_order.popleft())

    def _route_chat_turn(self, turns: list[Turn], *, ingest: bool = True) -> dict[str, Any]:
        """L0 路由统一入口：``@message`` 实时通道与总线轮询共用。

        顺序固定：日期「你想起」专线 → 精确引用 → 模糊回忆 → 记忆卡口令
        → 拿照片口令 →（入库）→ 放映暂停 / 拾光 / 爱妻日记 / 叙白点名 / 日记提醒。
        路由必须发生在入库之前，否则「最后一条」会指到刚发的这句话本身。
        分工档位 ``spirit_tier``：3 档（猫娘模式）时以上叙白 L0 全部跳过（只采集入库）；
        1 档（叙白模式）时照常全跑，猫娘那边的读类动作由工具侧拒绝；2 档（混合）两边都放行、双向判重。
        """

        if any(turn.role in (ROLE_USER, ROLE_UNKNOWN) for turn in turns):
            # 每条用户消息都是一轮新的对话：叙白这一轮可以再「出声」一次。
            self._xubai_spoke_turn = False
            self._shy_said_turn = False
        # 宿主会把插件推的消息再包成「======[系统通知]…」喂回对话流；这类回声不是主人说的话，
# 不能拿来再跑一遍 L0（否则叙白发一次图会被自己触发的回声再处理一次）。
        active = [
            turn for turn in self._unrouted(turns)
            if not harvest.looks_like_host_prompt(turn.text)
        ]
        if active:
            self._turn_ts = max((float(t.ts or 0) for t in active), default=time.time())
            user_active = [t for t in active if t.role in (ROLE_USER, ROLE_UNKNOWN)]
            if user_active:
                self._turn_seq += 1
                self._last_user_text = " ".join(str(t.text or "").strip() for t in user_active)
            for turn in active:
                lan = str((turn.meta or {}).get("lanlan") or "").strip()
                if lan:
                    self._host_lanlan = lan
        if active and any(turn.role in (ROLE_USER, ROLE_UNKNOWN) for turn in active):
            # 新用户消息立刻把叙白从待机里叫醒。
            self._last_user_ts = time.time()
            self._cat_sleep = False
            self._route_idle = 0
            self._route_next_at = 0.0
        if not active:
            added = self._ingest(turns) if ingest else {}
            return {"captured": len(turns), "added": sum(added.values()), "duplicate": True}
        # 档位（spirit_tier）：
        #   1（叙白模式）= 混合的 L0 全跑 + 猫娘读类动作在工具侧被拦（只留写日记/封胶囊）
        #   2（混合）    = 下面全部 L0 口令都跑，猫娘也能调 chronicle 工具（先到先得+互相判重）
        #   3（猫娘模式）= 叙白不抢答任何口令、不露面，只采集入库，一切靠猫娘自己调工具
        spirit_on = self._spirit_tier() != 3
        # 「你想起 + 日期」专线最先判断，避免被普通引用抢走（它不带【叙白】前缀）。
        remember = self._handle_remember_cue(active) if spirit_on else None
        l0_hit = remember is not None
        reference = None if (l0_hit or not spirit_on) else self._handle_exact_reference(active)
        l0_hit = l0_hit or reference is not None
        memory = None if (l0_hit or not spirit_on) else self._handle_fuzzy_memory(active)
        l0_hit = l0_hit or memory is not None
        card_call = None if (l0_hit or not spirit_on) else self._handle_memory_card_call(active)
        l0_hit = l0_hit or card_call is not None
        photo = None if (l0_hit or not spirit_on) else self._handle_photo_request(active)
        l0_hit = l0_hit or photo is not None
        capsule_open = None if (l0_hit or not spirit_on) else self._handle_capsule_open(active)
        l0_hit = l0_hit or capsule_open is not None
        diary_write = None if (l0_hit or not spirit_on) else self._handle_spirit_diary_write(active)
        l0_hit = l0_hit or diary_write is not None
        added = self._ingest(turns) if ingest else {}
        self._remember_routed(active)
        daughter = None if l0_hit else self._daughter_on_turn(active)
        screening = self._maybe_pause_screening(active)
        catalog = self._maybe_open_catalog(active)
        love = None if (l0_hit or not spirit_on) else self._handle_love_diary_trigger(active)
        l0_hit = l0_hit or love is not None
        # 本轮任一 L0 已命中就不再推点名提示。
        xubai = None if (l0_hit or not spirit_on) else self._handle_xubai_call(active)
        diary_record = (
            None
            if (not spirit_on or diary_write is not None)
            else self._handle_catgirl_diary_record(active)
        )
        diary_moment = (
            None
            if (not spirit_on or diary_record is not None)
            else self._handle_diary_moment(active)
        )
        diary_intent = (
            None
            if (
                not spirit_on
                or diary_moment is not None
                or diary_write is not None
                or diary_record is not None
            )
            else self._handle_diary_intent(active)
        )
        result: dict[str, Any] = {
            "captured": len(turns),
            "added": sum(added.values()),
        }
        if screening:
            result["screening_paused"] = screening
        if catalog:
            result["catalog"] = catalog
        if remember is not None:
            result["remember"] = remember
        if love is not None:
            result["love_diary"] = love
        if xubai is not None:
            result["xubai_hint"] = xubai
        if diary_moment is not None:
            result["diary_moment"] = diary_moment
        if diary_record is not None:
            result["spirit_diary_record"] = diary_record
        if diary_intent is not None:
            result["diary_intent"] = diary_intent
        if diary_write is not None:
            result["spirit_diary"] = diary_write
        if reference is not None:
            result["turn_reference"] = reference
        if memory is not None:
            result["memory_cue"] = memory
        if card_call is not None:
            result["memory_card"] = card_call
        if photo is not None:
            result["photo"] = photo
        if capsule_open is not None:
            result["capsule_open"] = capsule_open
        if daughter is not None:
            result["daughter"] = daughter
        return result

    #: 主人随口一说也可能需要叙白去翻：要同时出现"找的动作"和"找的对象"。
    XUBAI_LOOK_CUES = ("找找", "帮我找", "搜一下", "搜搜", "查一下", "翻翻", "翻一下", "有没有")
    XUBAI_LOOK_OBJECTS = ("记录", "日记", "说过", "照片", "图片", "胶囊", "章节", "回忆", "记忆卡", "卡片")

    def _handle_xubai_call(self, turns: list[Turn]) -> dict | None:
        """用户点了精灵的名、但没命中任何 L0 规则时，才推一句极短提示（≤40 字）。

        只注入一次（``read``），不额外起一轮回复。精灵名字来自配置 ``spirit_name``。
        """

        if self.store is None:
            return None
        name = self._spirit_name()
        text = " ".join(
            turn.text for turn in turns if turn.role in (ROLE_USER, ROLE_UNKNOWN)
        )
        if name not in text:
            return None
        now = time.time()
        # 同一句多次提到时也节流：两分钟内只说一次，别把上下文刷满。
        if now - self._xubai_hint_at < 120:
            return None
        self._xubai_hint_at = now
        pushed = self._xubai_say(
            f"唔……谁吵醒本小精灵——是{self.cfg.master_name}呀？要查记录直接说日期和序号，或者「{name} 记忆卡 3」。",
            level="whisper",
            kind="wake",
        )
        self.logger.info("[xubai] 点名提示已推送：named=True pushed={}", pushed)
        return {"hinted": True, "named": True, "pushed": pushed}

    #: 「叙白，记一下……」——由叙白动笔写进今天的猫娘日记。
    SPIRIT_RECORD_CUES = ("记一下", "记下来", "记进日记", "记到日记", "写进日记", "记入日记", "写日记", "帮我记", "记着", "写下来")
    SPIRIT_RECORD_DIARY_WORDS = ("记进日记", "记到日记", "写进日记", "记入日记", "写日记", "日记里记")

    def _handle_spirit_diary_write(self, turns: list[Turn]) -> dict | None:
        """对话里叫叙白记点什么：叙白直接写进今天的猫娘日记（标「叙白代笔」），再告诉猫娘写好了。"""

        if self.store is None:
            return None
        if not getattr(self.cfg, "cat_diary_enabled", True):
            return None
        name = self._spirit_name()
        for turn in turns:
            if turn.role not in (ROLE_USER, ROLE_UNKNOWN):
                continue
            raw = str(turn.text or "").strip()
            if not raw:
                continue
            cue = next((item for item in self.SPIRIT_RECORD_CUES if item in raw), "")
            if not cue:
                continue
            diary_word = any(item in raw for item in self.SPIRIT_RECORD_DIARY_WORDS)
            if name not in raw and not diary_word:
                continue
            content = self._spirit_record_content(raw, name, cue)
            if not content:
                continue
            day = local_day_key()
            if self._l1_was_delivered(f"diary_write:{day}") or self._catgirl_already_said(content):
                self.logger.info("[xubai] 猫娘先一步写进了日记，叙白不重复开口：{}", day)
                return {"day": day, "written": False, "suppressed": True}
            try:
                result = self.store.append_cat_diary(
                    day, content, author="spirit", author_name=name
                )
            except Exception as exc:  # noqa: BLE001 - 写日记失败不打扰对话
                self._warn_throttled("叙白写日记失败：{}", exc)
                return None
            master = self.cfg.master_name
            body = f"记好啦——{master}说「{content}」，写进今天的日记了。"
            self._xubai_say(body, level="whisper", kind="diary_write")
            self.logger.info("[xubai] 叙白代笔：{} {}", day, content[:40])
            return {
                "day": day,
                "written": True,
                "content": content,
                "entry_id": result.get("entry_id", ""),
            }
        return None

    @staticmethod
    def _spirit_record_content(raw: str, name: str, cue: str) -> str:
        """从「叙白，记一下：xxx」里取出要记的内容。"""

        strip_chars = " \t\r\n：:，,。.!！~～\"“”'‘’「」『』；;——-"
        text = raw.replace(name, " ")
        idx = text.find(cue)
        rest = text[idx + len(cue):] if idx >= 0 else text
        content = rest.strip(strip_chars)
        if not content:
            content = text.replace(cue, " ").strip(strip_chars)
        for lead in ("帮我", "一下吧", "一下", "吧", "，"):
            if content.startswith(lead):
                content = content[len(lead):].lstrip(strip_chars)
        return " ".join(content.split())[:300]

    # ── 叙白 · 拿照片（L0 口令 + L1 工具共用）────────────────────────

    def _handle_photo_request(self, turns: list[Turn]) -> dict | None:
        """「<精灵名>把12月18号 第一张照片拿出来」：直接把那张照片发到聊天里。"""

        if self.store is None:
            return None
        for turn in turns:
            if turn.role not in (ROLE_USER, ROLE_UNKNOWN):
                continue
            parsed = parse_photo_request(turn.text, self._spirit_name())
            if parsed is None:
                continue
            day_text, spec = parsed
            day = day_text or local_day_key()
            items = self._image_items(day)
            pos = _parse_photo_index(spec, len(items))
            if not items or pos < 1 or pos > len(items):
                if not items:
                    line = f"{day} 那天没存照片呢。"
                else:
                    line = f"{day} 一共只有 {len(items)} 张照片，没有第 {pos} 张。"
                self._xubai_say(line, level="whisper", kind="empty")
                return {"day": day, "index": pos, "found": False, "total": len(items), "photo": True}
            item = items[pos - 1]
            path = self._image_file(day, str(item.get("filename") or ""))
            if path is None:
                self._xubai_say(self._xubai_empty(), level="whisper", kind="empty")
                return {"day": day, "index": pos, "found": False, "total": len(items), "photo": True}
            key = f"photo:{day}:{pos}"
            if self._l1_was_delivered(key) or self._l0_was_delivered("photo", day, pos):
                self.logger.info("[xubai] 这张照片刚才已经拿过了，不重复发：{} 第{}张", day, pos)
                return {
                    "day": day, "index": pos, "found": True,
                    "total": len(items), "photo": True, "suppressed": True,
                }
            note = str(item.get("memory") or "")
            # 叫叙白拿照片：叙白可见直出并要求猫娘接话（read 型推送会被宿主排到下一轮，图会晚一轮才进上下文）。
            sent = self._emit_photo(day, pos, len(items), path, note=note, speak=True)
            return {
                "day": day, "index": pos, "found": True,
                "total": len(items), "photo": True, "sent": sent,
                "filename": str(item.get("filename") or ""),
            }
        return None

    def _emit_photo(
        self, day: str, pos: int, total: int, path: Path, *, note: str = "", speak: bool = True
    ) -> bool:
        """把当天第 pos 张照片发到聊天里（可见）。

        - 1/2 档：带叙白前缀（``speak=True`` 才让猫娘接话；默认只显示不另起一轮）。
        - 3 档（猫娘模式）：不带叙白前缀、不写叙白台词，只发图片和中性说明，
          行为完全算猫娘自己的。
        """

        image_part = self._image_push_part(path)
        if image_part is None:
            if self._spirit_tier() != 3:
                self._xubai_say(self._xubai_empty(), level="whisper", kind="empty")
            return False
        if self._spirit_tier() == 3:
            body = f"{day} 的第 {pos} 张照片（共 {total} 张）"
            if note:
                body += f"\n图片记忆：{note[:120]}"
            ok = self._push_to_catgirl(body, respond=False, parts=[image_part], visible=True)
            if ok:
                self._mark_l0_delivered("photo", day, pos)
            return ok
        body = f"{day} 的第 {pos} 张照片，给你拿出来了（那天一共 {total} 张）。"
        if note:
            body += f"\n图片记忆：「{note[:120]}」"
        ok = self._xubai_say(
            body,
            level="speak" if speak else "whisper",
            parts=[image_part],
            kind="photo",
            visible=True,
        )
        if ok:
            self._mark_l0_delivered("photo", day, pos)
            self._mark_spirit_answered(f"photo:{day}:{pos}", body)
        return ok

    #: 她说「要记进日记」却只停在嘴上时的触发词。
    DIARY_INTENT_HINTS = ("记进日记", "记到日记", "写日记", "记日记", "日记里记")
    #: 她自己回一句「帮我记」时，叙白照她的原话代笔。
    CATGIRL_RECORD_CUES = (
        "帮我记", "替我记", "帮我写进日记", "帮我写日记", "帮我记进日记",
        "帮我记到日记", "叙白记一下", "让叙白记", "叫叙白记",
    )
    #: 只有叙白刚提醒过写日记（这个窗口内）才认她那句「帮我记」。
    DIARY_RECORD_WINDOW = 900

    def _handle_diary_intent(self, turns: list[Turn]) -> dict | None:
        """她说「要记进日记」却没动笔时，递一句极短的提醒（不附素材）。"""

        if self.store is None:
            return None
        text = " ".join(turn.text for turn in turns)
        if not any(word in text for word in self.DIARY_INTENT_HINTS):
            return None
        now = time.time()
        # 十分钟内只催一次：她连说几遍也不必反复提醒。
        if now - self._diary_intent_at < 600:
            return None
        self._diary_intent_at = now
        day = local_day_key()
        name = self._spirit_name()
        body = (
            "这一段值得记进日记喵。想自己写就直接调用 chronicle（action=write_diary），"
            f"date 填 {day}；要本小精灵代笔就说一声「{name}帮我记」。"
        )
        self._xubai_say(body, level="whisper", kind="diary_write")
        return {"diary_intent": True, "day": day}

    #: 出现这些词时，这段对话很像「该写进日记」的时刻。
    DIARY_MOMENT_HINTS = (
        "约定", "承诺", "答应我", "永远", "第一次", "纪念", "生日", "最喜欢", "不许反悔", "一辈子",
    )

    def _handle_diary_moment(self, turns: list[Turn]) -> dict | None:
        """对话里出现约定、誓言这类时刻时，提醒她「想写就直接写」。

        只是耳语：写不写、说不说、自己写还是叫叙白代笔，都由她自己决定。
        """

        if self.store is None:
            return None
        text = " ".join(turn.text for turn in turns)
        if len(text) < 12 or not any(word in text for word in self.DIARY_MOMENT_HINTS):
            return None
        now = time.time()
        # 半小时内只提一次，免得每句「永远」都催她。
        if now - self._diary_moment_at < 1800:
            return None
        self._diary_moment_at = now
        day = local_day_key()
        name = self._spirit_name()
        body = (
            "这一段像值得记进日记的时刻。想自己写就直接调用 chronicle（action=write_diary）；"
            f"要本小精灵代笔就说一声「{name}帮我记」。"
        )
        self._xubai_say(body, level="whisper", kind="nudge")
        return {"diary_moment": True, "day": day}

    def _handle_catgirl_diary_record(self, turns: list[Turn]) -> dict | None:
        """她回一句「帮我记」：叙白照她点名的那句原话写进今天的日记。

        只在叙白刚提醒过写日记的窗口内认这句话——日常的「我帮你记着」不是代笔请求。
        她自己写过日记就不再动笔；写前也查当天条目里是否已有同样内容。
        """

        if self.store is None:
            return None
        if not getattr(self.cfg, "cat_diary_enabled", True):
            return None
        if time.time() - max(self._diary_intent_at, self._diary_moment_at) > self.DIARY_RECORD_WINDOW:
            return None
        for turn in turns:
            if turn.role != ROLE_ASSISTANT:
                continue
            raw = str(turn.text or "").strip()
            if not any(item in raw for item in self.CATGIRL_RECORD_CUES):
                continue
            day = local_day_key()
            content = self._catgirl_record_content(day, raw)
            if not content:
                continue
            entries = self.store.cat_diary_entries(day)
            if any(
                content in str(item.get("text") or "")
                or str(item.get("text") or "") in content
                for item in entries
                if str(item.get("text") or "").strip()
            ):
                self.logger.info("[xubai] 当天日记已有同样内容，不重复代笔：{}", day)
                return {"day": day, "written": False, "suppressed": True}
            # 可见性跟随当天最后一条：她上一条写私密，代笔也写私密。
            visibility = next(
                (
                    str(item.get("visibility") or "")
                    for item in reversed(entries)
                    if str(item.get("visibility") or "").strip()
                ),
                "",
            )
            try:
                result = self.store.append_cat_diary(
                    day,
                    content,
                    visibility=visibility,
                    author="spirit",
                    author_name=self._spirit_name(),
                )
            except Exception as exc:  # noqa: BLE001 - 代笔失败不打扰对话
                self._warn_throttled("叙白代笔失败：{}", exc)
                return None
            self._diary_intent_at = 0.0
            self._diary_moment_at = 0.0
            self._xubai_say("记好啦——写进今天的日记了。", level="whisper", kind="diary_write")
            self.logger.info("[xubai] 叙白代笔（她点名原话）：{} {}", day, content[:40])
            return {
                "day": day,
                "written": True,
                "content": content,
                "entry_id": result.get("entry_id", ""),
            }
        return None

    def _catgirl_record_content(self, day: str, raw: str) -> str:
        """她「帮我记…」那句里要记的原话：引号里的 > 她说过的上一句 > 主人说的上一句。"""

        quoted = re.findall(r"[「『“\"]([^」』”\"]{4,300})[」』”\"]", raw or "")
        if quoted:
            return " ".join(quoted[-1].split())[:300]
        prefer_master = any(
            word in raw
            for word in (self.cfg.master_name, "主人说", "他说", "你说的", "哥哥说")
        )
        turns = self._turns_for(day)
        if prefer_master:
            passes = ((ROLE_USER, ROLE_UNKNOWN), (ROLE_ASSISTANT, ROLE_USER, ROLE_UNKNOWN))
        else:
            passes = ((ROLE_ASSISTANT,), (ROLE_USER, ROLE_UNKNOWN))
        for wanted in passes:
            for turn in reversed(turns):
                if turn.role not in wanted:
                    continue
                body = " ".join(str(turn.text or "").split())
                if len(body) < 4 or any(item in body for item in self.CATGIRL_RECORD_CUES):
                    continue
                return body[:300]
        return ""

    def _handle_love_diary_trigger(self, turns: list[Turn]) -> dict | None:
        """主人发「爱妻日记+日期」时，把当天的每日日记递回给猫娘。

        每日日记不再自动往聊天里推送；只有这条独立触发通道会把它交给猫娘
        （``visibility=[]``：只进猫娘的上下文，不在聊天窗口里显示）。
        """

        if self.store is None:
            return None
        for turn in turns:
            if turn.role not in (ROLE_USER, ROLE_UNKNOWN):
                continue
            parsed = parse_love_diary_request(turn.text)
            if parsed is None:
                continue
            day = parsed or local_day_key()
            diary = self.store.read_diary(day)
            # 只把日记正文递给猫娘：标题、心情/关键词、生成声明、统计表这些生成细节不带
            diary_text = diary_body(diary)
            diary_key = f"diary:{day}"
            body_preview = " ".join(diary_text.split())[:12]
            if self._l1_was_delivered(diary_key) or (body_preview and self._catgirl_already_said(body_preview)):
                self.logger.info("[xubai] 猫娘先一步翻到/说出了当天日记，叙白不重复开口：{}", day)
                return {"day": day, "found": bool(diary_text), "suppressed": True}
            if diary_text:
                body = f"{self.cfg.master_name}要的那天日记我抄好啦（{day}）：\n{diary_text[:LOVE_DIARY_MAX_CHARS]}"
                body += self._shy_suffix(diary_text)
            else:
                body = f"咦，{day} 的日记还没生成呢，等模型有空我再补上。"
            self._xubai_say(body, level="whisper", kind="love_diary")
            return {"day": day, "found": bool(diary_text)}
        return None

    def _handle_remember_cue(self, turns: list[Turn]) -> dict | None:
        """「你想起 + 日期」专线：不带【叙白】前缀，写成猫娘自己忽然想起。"""

        if self.store is None:
            return None
        for turn in turns:
            if turn.role not in (ROLE_USER, ROLE_UNKNOWN):
                continue
            parsed = parse_remember_request(turn.text)
            if parsed is None:
                continue
            day, spec = parsed
            rows = self._turns_for(day)
            target_pos, target = 0, None
            if spec:
                wanted = _parse_turn_index(spec, len(rows)) or 0
                found = reader_mod.find_turn(rows, wanted) if wanted else None
                if found is None:
                    self._xubai_say(self._xubai_empty(), level="whisper", kind="empty")
                    return {
                        "day": day, "index": wanted, "found": False,
                        "remember": True, "total": len(rows),
                    }
                target_pos, target = found
            narrative = self._day_narrative(day)
            if target is None and not spec:
                target_pos, target = self._pick_remember_turn(rows)
            if target is None and not narrative:
                self._xubai_say(self._xubai_empty(), level="whisper", kind="empty")
                return {
                    "day": day, "index": 0, "found": False,
                    "remember": True, "total": len(rows),
                }
            lines = [f"（你忽然想起 {day} 的事）"]
            if narrative:
                lines.append(f"那天：{narrative}")
            speaker = ""
            if target is not None:
                speaker = target.display_speaker(
                    master_name=self.cfg.master_name, catgirl_name=self.cfg.catgirl_name
                )
                who = "你" if target.role == "assistant" else speaker
                text = reader_mod.clamp_text(target.text, reader_mod.SINGLE_TEXT_LIMIT)
                lines.append(f"当时{who}说：「{text}」")
            # 这条专线不加叙白口吻、不加埋怨；prefix=False 不带【叙白】。
            self._xubai_say("\n".join(lines), level="whisper", prefix=False)
            self._mark_l0_delivered("turn", day, target_pos)
            return {
                "day": day,
                "index": target_pos,
                "found": True,
                "remember": True,
                "speaker": speaker,
                "role": target.role if target is not None else "",
            }
        return None

    def _day_narrative(self, day: str) -> str:
        """「你想起」专线用：当天标题 + 日记首段摘要（≤2 句）。"""

        if self.store is None:
            return ""
        parts: list[str] = []
        try:
            title = memo_mod.read_title(self.store, day)
        except Exception as exc:  # noqa: BLE001 - 取不到标题就只用日记
            self._warn_throttled("读当天标题失败：{}", exc)
            title = ""
        if title:
            parts.append(title)
        try:
            paras = diary_paragraphs(self.store.read_diary(day) or "")
        except Exception as exc:  # noqa: BLE001
            self._warn_throttled("读日记失败：{}", exc)
            paras = []
        if paras:
            sentences = [seg for seg in re.split(r"(?<=[。！？!?])", paras[0]) if seg.strip()]
            summary = "".join(sentences[:2]).strip()
            if summary:
                parts.append(summary)
        return "——".join(parts)

    def _pick_remember_turn(self, rows: list[Turn]) -> tuple[int, Turn | None]:
        """没写第 N 条时，挑当天最像「被记住」的一条：优先 assistant、避开检索腔。"""

        pairs = list(numbered_turns(rows))
        if not pairs:
            return 0, None
        assistant = [(pos, turn) for pos, turn in pairs if turn.role == "assistant"]
        pool = assistant or pairs
        clean_pool = [
            (pos, turn) for pos, turn in pool if not reader_mod._is_meta(turn.text)
        ] or pool
        pos, turn = max(clean_pool, key=lambda item: (len(item[1].text), item[0]))
        return pos, turn

    def _handle_exact_reference(self, turns: list[Turn]) -> dict | None:
        """用户点名「10月6号第13条」时，只递"日期/序号 + 说话人 + 原文"，不带任何指令。

        ``visibility=[]``：只进猫娘的上下文，不在聊天窗口里显示。
        """

        if self.store is None:
            return None
        for turn in turns:
            if turn.role not in (ROLE_USER, ROLE_UNKNOWN):
                continue
            parsed = parse_turn_reference(turn.text, self._spirit_name())
            if parsed is None:
                continue
            day, spec = parsed
            day = day or local_day_key()
            rows = self._turns_for(day)
            wanted = _parse_turn_index(spec, len(rows)) or 0
            found = reader_mod.find_turn(rows, wanted) if wanted else None
            if found is None:
                self._xubai_say(self._xubai_empty(), level="whisper", kind="empty")
                return {"day": day, "index": wanted, "found": False, "total": len(rows)}
            position, row = found
            speaker = row.display_speaker(
                master_name=self.cfg.master_name, catgirl_name=self.cfg.catgirl_name
            )
            text = reader_mod.clamp_text(row.text, reader_mod.SINGLE_TEXT_LIMIT)
            key = f"turn:{day}:{position}"
            if self._l1_was_delivered(key) or self._catgirl_already_said(text):
                self._mark_l0_delivered("turn", day, position)
                self.logger.info("[xubai] 猫娘先一步拿到/说出了这条，叙白不重复开口：{} 第{}条", day, position)
                return {
                    "day": day,
                    "index": position,
                    "found": True,
                    "speaker": speaker,
                    "role": row.role,
                    "suppressed": True,
                }
            body = f"{speaker}那天说过：「{text}」"
            body += self._shy_suffix(row.text)
            # 点名叙白：可见直出并要求猫娘接话，宿主会立即投递（耳语会被排到下一轮才补送）。
            ok = self._xubai_say(body, level="speak", kind="exact", visible=True)
            if ok:
                self._mark_spirit_answered(key, body)
            self._mark_l0_delivered("turn", day, position)
            self.logger.info(
                "[xubai] 精确引用直出：{} 第{}条（{}）", day, position, speaker
            )
            return {
                "day": day,
                "index": position,
                "found": True,
                "speaker": speaker,
                "role": row.role,
            }
        return None

    #: 「<精灵名> 记忆卡 <序号或名称>」——记忆卡调用口令。
    def _card_call_query(self, turns: list[Turn]) -> str | None:
        name = re.escape(self._spirit_name())
        pattern = re.compile(
            rf"{name}\s*[，,、:：]?\s*记忆卡\s*(?:[#＃]|第)?\s*(.*)", re.S
        )
        for turn in turns:
            if turn.role not in (ROLE_USER, ROLE_UNKNOWN):
                continue
            match = pattern.search(str(turn.text or ""))
            if match:
                return " ".join(match.group(1).split()).strip()
        return None

    def _handle_memory_card_call(self, turns: list[Turn]) -> dict | None:
        """主人说「叙白 记忆卡 3」或「叙白 记忆卡 油菜花」时，把那张卡递进猫娘上下文。"""

        if self.store is None:
            return None
        query = self._card_call_query(turns)
        if query is None:
            return None
        started = time.perf_counter()
        try:
            cards = self._load_memory_cards()
            resolved = memories_mod.resolve_card(cards, query)
        except Exception as exc:  # noqa: BLE001 - 翻卡失败不影响对话
            self._warn_throttled("记忆卡调用失败：{}", exc)
            self._record_tool_call(
                entry="memory_card",
                source="chat",
                ok=False,
                started=started,
                args={"query": query},
                error=str(exc),
            )
            return {"query": query, "found": False, "reason": "error"}
        card = resolved.get("card")
        payload: dict[str, Any] = {"query": query, "found": bool(card)}
        if card is not None:
            card_key = f"card:{card.get('seq')}"
            if self._l1_was_delivered(card_key) or self._catgirl_already_said(str(card.get("title") or ""), window=60.0):
                self._mark_l0_delivered("card", str(card.get("seq") or ""), 0)
                self.logger.info("[xubai] 猫娘先一步翻到/说出了这张记忆卡，叙白不重复开口：#{}", card.get("seq"))
                payload.update({"seq": card.get("seq"), "title": card.get("title", ""), "suppressed": True})
                return payload
        if card is None:
            payload["reason"] = str(resolved.get("reason") or "no_match")
            candidates = [
                {"seq": item.get("seq"), "title": item.get("title")}
                for item in (resolved.get("matches") or [])[:3]
            ]
            if candidates:
                payload["candidates"] = candidates
            self._xubai_say(self._xubai_empty(), level="whisper", kind="empty")
            self._record_tool_call(
                entry="memory_card",
                source="chat",
                ok=False,
                started=started,
                args={"query": query},
                error=payload["reason"],
                result=payload,
            )
            return payload
        body = (
            f"第 {card.get('seq')} 张记忆卡，{self.cfg.master_name}收着的这张：\n"
            + memories_mod.format_card(card)
        )
        body += self._shy_suffix(
            " ".join(str(card.get(key) or "") for key in ("title", "summary", "content"))
        )
        ok = self._xubai_say(body, level="speak", kind="card", visible=True)
        if ok:
            self._mark_spirit_answered(f"card:{card.get('seq')}", body)
        self._mark_l0_delivered("card", str(card.get("seq") or ""), 0)
        self.logger.info("[xubai] 记忆卡直出：#{}", card.get("seq"))
        payload.update(
            {
                "seq": card.get("seq"),
                "title": card.get("title", ""),
                "reason": resolved.get("reason") or "",
            }
        )
        self._record_tool_call(
            entry="memory_card",
            source="chat",
            ok=True,
            started=started,
            args={"query": query},
            result=payload,
        )
        return payload

    #: 「叙白打开时间胶囊」——要同时出现胶囊对象词 + 打开动作（或直接点名叙白）。
    CAPSULE_WORDS = ("时间胶囊", "胶囊", "时光信")
    CAPSULE_OPEN_CUES = ("打开", "开一下", "拆开", "开来", "看看", "看下", "读", "念", "到期")

    def _handle_capsule_open(self, turns: list[Turn]) -> dict | None:
        """主人让叙白打开时间胶囊：把已到期胶囊的正文直接念进聊天窗。

        以前这句话会落到兜底点名提示（只递 whisper、聊天窗里什么都看不到），
        正文虽然进了猫娘上下文，她却常常只回一句感想。这里改成可见直出。
        """

        if self.store is None:
            return None
        name = self._spirit_name()
        asked = ""
        for turn in turns:
            if turn.role not in (ROLE_USER, ROLE_UNKNOWN):
                continue
            raw = str(turn.text or "").strip()
            if not raw or not any(word in raw for word in self.CAPSULE_WORDS):
                continue
            if name in raw or any(word in raw for word in self.CAPSULE_OPEN_CUES):
                asked = raw
                break
        if not asked:
            return None
        started = time.perf_counter()
        today = local_day_key()
        try:
            items = capsule_mod.list_all(
                self.store, today=today, include_text=True, include_locked=False, limit=200
            )
            pending = capsule_mod.list_all(
                self.store, today=today, include_text=False, include_locked=True
            )
            opened = capsule_mod.opened_ids(self.store)
        except Exception as exc:  # noqa: BLE001 - 打不开就说一声，不影响对话
            self._warn_throttled("打开时间胶囊失败：{}", exc)
            return {"opened": 0, "found": False, "reason": "error"}
        payload: dict[str, Any] = {"today": today, "due": len(items)}
        # 一次只开一枚：先到期、先封存的优先，其余保持「未开启」，下次再取下一枚
        unopened = capsule_mod.by_time(
            [item for item in items if item["id"] not in opened]
        )
        if not unopened:
            if items:
                body = (
                    f"今天到期的 {len(items)} 枚胶囊都已经开过了，"
                    "等下一枚到期再叫叙白吧。"
                )
                reason = "all_opened"
            else:
                nxt = next((item for item in pending if item["locked"]), None)
                if nxt is None:
                    body = f"时光宝箱是空的呢——{self.cfg.master_name}还没封过胶囊。"
                else:
                    body = (
                        f"还没有到期的胶囊，最早那枚要等到 {nxt['unlock_day']}"
                        f"（还有 {nxt['days_left']} 天）。"
                    )
                reason = "no_due"
            self._xubai_say(body, level="whisper", kind="capsule")
            payload.update({"found": False, "reason": reason})
            self._record_tool_call(
                entry="read_capsule",
                source="chat",
                ok=False,
                started=started,
                args={"date": today},
                error=reason,
                result=payload,
            )
            return payload
        item = unopened[0]
        text = (
            f"{self.cfg.master_name}，宝箱打开啦——\n\n"
            f"{item['author_name']}在 {item['created_day']} 封存的"
            f"（解锁日 {item['unlock_day']}）：\n{str(item.get('text') or '').strip()}"
        )
        if len(unopened) > 1:
            text += (
                f"\n\n（还有 {len(unopened) - 1} 枚未开启，"
                "想看下一枚再叫一次叙白就行。）"
            )
        ok = self._xubai_say(text, level="speak", kind="capsule", visible=True)
        if ok:
            self._mark_spirit_answered(f"capsule:{item['id']}", text)
            capsule_mod.save_opened_ids(self.store, opened + [item["id"]])
            # 开过就别再提醒同一枚
            notified = capsule_mod.notified_ids(self.store)
            if item["id"] not in notified:
                capsule_mod.save_notified_ids(self.store, notified + [item["id"]])
        payload.update(
            {
                "found": True,
                "id": item["id"],
                "delivered": ok,
                "remaining": len(unopened) - 1,
            }
        )
        self.logger.info(
            "[xubai] 时间胶囊打开：{}（还剩 {} 枚未开启）",
            item["id"], len(unopened) - 1,
        )
        self._record_tool_call(
            entry="read_capsule",
            source="chat",
            ok=ok,
            started=started,
            args={"date": today},
            error="" if ok else "deliver_failed",
            result=payload,
        )
        return payload

    def _happened_note(self, day: str) -> str:
        """「发生了什么」：优先当天模型写的日记，其次当天备忘录，都没有返回空串。

        素材都不是插件现编的——日记是那天生成的、备忘录是宿主同步下来的。
        """

        if self.store is None:
            return ""
        try:
            narrative = diary_paragraphs(self.store.read_diary(day) or "")
        except Exception as exc:  # noqa: BLE001 - 素材取不到就当没有
            self._warn_throttled("读日记失败：{}", exc)
            narrative = []
        if narrative:
            return clip_sentence(random.choice(narrative))
        try:
            segments = memo_paragraphs(memo_mod.read(self.store, day))
        except Exception as exc:  # noqa: BLE001
            self._warn_throttled("读备忘录失败：{}", exc)
            segments = []
        if segments:
            # 备忘录是旁白体：从"最不像旁白"的几段里随机挑一段，别把 YUI/他/称 的腔调带进去
            pool = sorted(segments, key=narration_score)[:5]
            return clip_sentence(random.choice(pool))
        return ""

    def _handle_fuzzy_memory(self, turns: list[Turn]) -> dict | None:
        """主人只提一个关键词时，递一条【回忆线索】：时间、说话人、内容、发生了什么。"""

        if self.store is None:
            return None
        for turn in turns:
            if turn.role not in (ROLE_USER, ROLE_UNKNOWN):
                continue
            keyword = parse_memory_request(turn.text)
            if keyword is None:
                continue
            pairs = [(day, self._turns_for(day)) for day in self._recent_days(self.cfg.search_default_days)]
            hits = reader_mod.search_turns(
                pairs,
                keyword,
                limit=3,
                master_name=self.cfg.master_name,
                catgirl_name=self.cfg.catgirl_name,
                snippet_limit=self.cfg.search_snippet_limit,
                skip_meta=True,
            )
            if not hits:
                # 随口陈述（不是问句）没找到就闭嘴，别往她上下文里塞噪音
                if asks_recall(turn.text):
                    self._xubai_say(self._xubai_empty(), level="whisper", kind="empty")
                    return {"keyword": keyword, "found": False, "notified": True}
                return None
            # "想起"是她自己说的话：优先取她那一条，别把主人当时的一句追问当回忆
            hit = next((item for item in hits if item.get("role") == "assistant"), hits[0])
            hit_key = f"turn:{hit['date']}:{int(hit.get('index') or 0)}"
            if self._l1_was_delivered(hit_key) or self._catgirl_already_said(str(hit.get("snippet") or "")):
                self._mark_l0_delivered("turn", hit["date"], hit.get("index") or 0)
                self.logger.info("[xubai] 猫娘先一步翻到/说出了这条，叙白不重复开口：{}", hit_key)
                return {
                    "keyword": keyword,
                    "found": True,
                    "day": hit["date"],
                    "index": hit["index"],
                    "suppressed": True,
                }
            who = hit.get("speaker") or self.cfg.master_name
            lines = [f"翻到啦——{who}在{hit['date']}说过：「{hit['snippet']}」"]
            happened = self._happened_note(hit["date"])
            if happened:
                lines.append(f"那天大概是这样：{happened}")
            body = "\n".join(lines) + self._shy_suffix(
                f"{hit.get('snippet', '')} {happened}"
            )
            ok = self._xubai_say(body, level="speak", kind="fuzzy", visible=True)
            if ok:
                self._mark_spirit_answered(hit_key, body)
            self._mark_l0_delivered("turn", hit["date"], hit.get("index") or 0)
            return {
                "keyword": keyword,
                "found": True,
                "day": hit["date"],
                "index": hit["index"],
                "with_happened": bool(happened),
            }
        return None

    def _maybe_pause_screening(self, turns: list[Turn]) -> dict | None:
        """猫娘一开口就暂停放映。

        这里刻意把最贵的判断放在最前面：功能关闭、没有打开的放映、或这一轮没有
        猫娘发言时直接返回，不读任何放映文件。只有她真的说话、且放映正在进行，
        才读写一个小 JSON。
        """

        if not self.cfg.screening_enabled or not self.cfg.screening_auto_pause_on_catgirl:
            return None
        day = str(self._screening_active_day or "")
        if not day or self.store is None:
            return None
        if not any(turn.role == "assistant" for turn in turns):
            return None
        try:
            raw = self.store.load_screening(day)
            if not raw or str(raw.get("status") or "") != screening_mod.STATUS_PLAYING:
                return None
            total = max(
                int(raw.get("total") or 0),
                int(raw.get("cursor") or 0),
                int(raw.get("cat_cursor") or 0),
            )
            session = screening_mod.normalize_session(raw, day, total)
            session = screening_mod.pause(
                session,
                total,
                who="catgirl",
                reason="catgirl_spoke",
                note="",
                add_mark=True,
            )
            self.store.save_screening(day, session)
            return {
                "day": day,
                "cursor": int(session.get("cursor") or 0),
                "reason": "catgirl_spoke",
            }
        except Exception as exc:  # noqa: BLE001 - 自动暂停失败不能影响聊天
            self._warn_throttled("放映厅自动暂停失败：{}", exc)
            return None

    def _prune_tool_calls(self) -> None:
        """启动时清掉 30 天前的工具调用记录；失败只记一条警告。"""

        try:
            root = Path(self.data_root) / "tool_calls"
            if not root.exists():
                return
            cutoff = time.time() - 30 * 86400
            for path in root.glob("*.jsonl"):
                try:
                    if path.stat().st_mtime < cutoff:
                        path.unlink()
                except OSError:
                    continue
        except Exception as exc:  # noqa: BLE001 - 清理失败不影响启动
            self._warn_throttled("清理旧的工具调用记录失败：{}", exc)

    def _record_tool_call(
        self,
        *,
        entry: str,
        source: str,
        ok: bool,
        started: float,
        args: dict | None = None,
        error: str = "",
        result: Any = None,
    ) -> None:
        """把一次工具/入口调用追加到 ``tool_calls/<日期>.jsonl``。

        记录动作、参数摘要、结果摘要（是否命中、条数、口播预览）、耗时与错误；
        正文类参数（日记/胶囊正文等）不落盘。任何异常都吞掉，
        浏览页的审计记录不能影响真实调用。
        """

        try:
            root = Path(self.data_root) / "tool_calls"
            root.mkdir(parents=True, exist_ok=True)
            brief = _audit_args(args)
            day = local_day_key()
            row = {
                "ts": time.time(),
                "time": time.strftime("%H:%M:%S"),
                "day": day,
                "entry": entry[:64],
                "source": source,
                "ok": bool(ok),
                "ms": int((time.perf_counter() - started) * 1000),
                "args": brief,
                "result": _audit_result(result),
                "error": str(error)[:200],
            }
            with (root / f"{day}.jsonl").open("a", encoding="utf-8") as handle:
                handle.write(json.dumps(row, ensure_ascii=False) + "\n")
        except Exception as exc:  # noqa: BLE001 - 审计失败不影响调用
            self._warn_throttled("工具调用记录写入失败：{}", exc)

    def _target_lanlan(self) -> str | None:
        """这一条推送该递给哪个角色。

        宿主 ``push_message`` 只有带 ``target_lanlan`` 才知道归属，缺了会被整条
        reroute 到 YUI（``proactive_message rerouted: lanlan=None missing``）。
        先用手上"当前档案"的角色名（它来自 ``memory/<角色>`` 目录名，宿主认这个），
        再退回宿主给的"最近触发角色"与配置里的猫娘名，都没有才交给宿主兜底。
        """

        for getter in (
            # 当前档案名就是宿主的角色名（memory/<角色> 目录名），宿主认这个归属
            lambda: self._archive,
            lambda: getattr(self.ctx, "_current_lanlan", ""),
            lambda: getattr(self, "_host_lanlan", ""),
            lambda: getattr(self.cfg, "catgirl_name", ""),
        ):
            try:
                name = str(getter() or "").strip()
            except Exception:  # noqa: BLE001 - 取值失败按没有处理
                name = ""
            if name:
                return name
        return None

    def _push_message_compat(self, **kwargs: Any) -> Any:
        """调宿主 push_message，并保证 ``target_lanlan`` 不会因版本差异炸掉。

        正常情况带上 ``target_lanlan``（不带会被宿主 reroute 到 YUI）；
        万一运行时宿主不认这个参数（TypeError），退回旧调用方式，至少还能送达。
        """

        kwargs.setdefault("target_lanlan", self._target_lanlan())
        try:
            return self.push_message(**kwargs)
        except TypeError:
            if "target_lanlan" not in kwargs:
                raise
            kwargs.pop("target_lanlan", None)
            self.logger.warning("宿主 push_message 不接受 target_lanlan，已退回无归属推送")
            return self.push_message(**kwargs)

    def _push_to_catgirl(
        self,
        text: str,
        *,
        respond: bool = False,
        parts: list[dict] | None = None,
        visible: bool = False,
    ) -> bool:
        """把一段内容递给猫娘；返回是否成功提交。

        ``visible=False``（默认）只进猫娘上下文、不在聊天窗口里显示；
        ``visible=True``（发照片这类要给她/主人看到的）用 ``visibility=["chat"]`` 显示在聊天里。
        ``respond=True`` 时用 ``ai_behavior="respond"``：她会真的开口回应，
        用来「催」她做事（如补写胶囊）；默认 ``read`` 只让她读到、不打扰对话。
        """

        try:
            payload: list[dict] = [{"type": "text", "text": text}]
            if parts:
                payload.extend(parts)
            result = self._push_message_compat(
                source=PLUGIN_ID,
                visibility=["chat"] if visible else [],
                ai_behavior="respond" if respond else "read",
                parts=payload,
                priority=5 if visible else 4,
            )
            if isinstance(result, dict) and not result.get("submitted", False):
                self.logger.info("递送内容给猫娘失败：{}", result.get("reason"))
                return False
            return True
        except Exception as exc:  # noqa: BLE001 - 递送失败不能影响对话
            self._warn_throttled("递送内容给猫娘失败：{}", exc)
            return False

    def _spirit_name(self) -> str:
        """配置里的记录精灵名字（默认「叙白」）；空白或非法时回落默认值。"""

        name = " ".join(str(getattr(self.cfg, "spirit_name", "") or "").split())
        return name or voice_mod.DEFAULT_NAME

    def _spirit_tier(self) -> int:
        """叙白/猫娘档位：1=叙白模式，2=混合（默认），3=猫娘模式。"""

        raw = getattr(self.cfg, "spirit_tier", 2)
        try:
            tier = int(raw)
        except (TypeError, ValueError):
            return 2
        return tier if tier in config_mod.SPIRIT_TIERS else 2

    def _sync_tool_description(self) -> None:
        """精灵名/档位改了以后，把猫娘那边的 chronicle 工具描述同步成最新。"""

        description = chronicle_tool_description(
            self._spirit_name(),
            self._spirit_tier(),
            self.cfg.master_name,
        )
        tools = getattr(self, "_llm_tools", None)
        if isinstance(tools, dict) and isinstance(tools.get("chronicle"), dict):
            meta = dict(tools["chronicle"])
            meta["description"] = description
            for key in ("schema", "function", "tool"):
                inner = meta.get(key)
                if isinstance(inner, dict) and "description" in inner:
                    inner = dict(inner)
                    inner["description"] = description
                    meta[key] = inner
            tools["chronicle"] = meta
            notify = getattr(self, "_notify_llm_tool_registered", None)
            if callable(notify):
                try:
                    notify(meta)
                    return
                except Exception as exc:  # noqa: BLE001 - 通知失败再试注册入口
                    self.logger.debug("重新通知工具描述失败：{}", exc)
        register = getattr(self, "register_llm_tool", None)
        if not callable(register):
            return
        try:
            result = register(
                name="chronicle",
                description=description,
                parameters=CHRONICLE_TOOL_PARAMS,
                handler=self.tool_chronicle,
            )
        except Exception as exc:  # noqa: BLE001 - 同步失败不影响记录功能
            self.logger.debug("同步 chronicle 工具描述失败：{}", exc)
            return
        if inspect.isawaitable(result):
            try:
                loop = asyncio.get_running_loop()
            except RuntimeError:
                close = getattr(result, "close", None)
                if callable(close):
                    close()
                return
            loop.create_task(_await_maybe(result))

    def _shy_suffix(self, record_text: str) -> str:
        """L0 直出的记录正文能明确判断心情时，末尾补一句叙白的调侃；同一轮最多一句。"""

        if self._shy_said_turn:
            return ""
        line = voice_mod.tease_line(record_text, master_name=self.cfg.master_name)
        if not line:
            return ""
        self._shy_said_turn = True
        return "\n" + line

    def _mark_l0_delivered(self, kind: str, ident: str, index: int | None = 0) -> None:
        """记下刚刚由 L0 直出的记录，供 L1 工具同轮去重。"""

        key = f"{kind}:{ident}:{int(index or 0)}"
        self._l0_delivered[key] = time.time()
        self._l0_delivered.move_to_end(key)
        while len(self._l0_delivered) > 200:
            self._l0_delivered.popitem(last=False)

    def _l0_was_delivered(
        self, kind: str, ident: Any, index: int | None = 0, *, ttl: float = 180.0
    ) -> bool:
        """这条记录是不是刚才已经由 L0 直出给猫娘了（默认 3 分钟内有效）。"""

        key = f"{kind}:{ident}:{int(index or 0)}"
        stamp = self._l0_delivered.get(key)
        if stamp is None:
            return False
        return (time.time() - stamp) <= ttl

    def _xubai_say(
        self,
        text: str,
        *,
        level: str = "whisper",
        parts: list[dict] | None = None,
        prefix: bool = True,
        kind: str = "default",
        opener: str | None = None,
        visible: bool = False,
    ) -> bool:
        """精灵说话的唯一出口。

        - ``silent``：只写日志（写盘、统计这类她不必知道的事）；
        - ``whisper``：递进她的上下文但不打断，她下一次开口时自然带上；
        - ``speak``：让她真的开口；同一回合最多一次，多余自动降级成 whisper。
        - ``prefix=False``：不加「叙白（动作）」头（「你想起」专线用）。
        - ``visible=True``：显示在聊天窗口里（发照片时用；默认只进猫娘上下文）。
        - ``kind``：按本轮调用的东西挑开场动作（exact/photo/card/love_diary/diary_write/
          capsule/wake/fuzzy/empty/nudge/default），随机且避开猫娘刚写过的动作。
        """

        action = ""
        if prefix:
            clean = self._spirit_name()
            body_text = str(text or "").strip()
            if body_text.startswith(clean + "（"):
                body = body_text
            else:
                avoid = list(self._recent_openers) + self._catgirl_recent_actions()
                action = str(opener or "").strip() or voice_mod.pick_opener(kind, avoid=avoid)
                body = voice_mod.stamp(body_text, clean, kind=kind, opener=action)
        else:
            body = str(text or "").strip()
        if not body:
            return False
        if level == "silent":
            self.logger.debug("{}（静默）：{}", self._spirit_name(), body[:120])
            return False
        if level == "speak" and not self._xubai_claim_speak():
            level = "whisper"
        # 配置 spirit_auto_reply 打开时，叙白的每条耳语都让猫娘主动接话；默认关闭。
        respond = level == "speak" or (
            level == "whisper" and bool(getattr(self.cfg, "spirit_auto_reply", False))
        )
        ok = self._push_to_catgirl(body, respond=respond, parts=parts, visible=visible)
        if ok and prefix and action:
            self._recent_openers.append(action)
            self._record_spirit_line(action, str(text or "").strip())
        self.logger.info(
            "[xubai] {} {}：{}", level, "已递送" if ok else "递送失败", body[:160].replace("\n", " / ")
        )
        return ok

    def _record_spirit_line(self, action: str, speech: str) -> None:
        """把叙白说的话按「（动作）台词」追加进当天聊天记录（说话人是叙白，不动旧记录）。"""

        if self.store is None:
            return
        body = str(speech or "").strip()
        if not action or not body:
            return
        try:
            line = Turn(
                ts=time.time(),
                text=f"（{action}）{body}",
                role=ROLE_SPIRIT,
                speaker=self._spirit_name(),
                source="spirit",
            )
            self.store.append_turns([line])
        except Exception as exc:  # noqa: BLE001 - 记录失败不影响对话
            self._warn_throttled("记录叙白台词失败：{}", exc)

    # ── 女儿小实验（独立模块 chronicle/daughter.py；删除功能时整段摘掉即可）──

    def _daughter_startup(self) -> None:
        """启动时读入资料卡与上次运行态；重载延续状态，但不会当场出声。"""

        if not getattr(self.cfg, "daughter_enabled", False) or self.data_root is None:
            # 关闭状态：不读资料卡/记忆，也不保留运行态（避免下次打开或重载时自动接着跑）
            with self._daughter_lock:
                self._daughter_token += 1
                self._daughter_pending = None
                self._daughter_loaded = False
                self._daughter_handoff_sent = False
                if self._daughter_state.active:
                    self._daughter_state.active = False
                    if self.data_root is not None:
                        self._daughter_save_state_locked()
            return
        try:
            daughter_mod.ensure_files(self.data_root)
            self._daughter_card = daughter_mod.load_card(self.data_root)
            self._daughter_state = daughter_mod.load_state(self.data_root)
            self._daughter_loaded = True
            if self._daughter_state.active:
                # 重载不该把运行态关掉：计时从这次重载重新开始，主人不用再说启动词。
                with self._daughter_lock:
                    self._daughter_state.since = time.time()
                    self._daughter_reset_context_locked()
                    self._daughter_save_state_locked()
                self.logger.info(
                    "[daughter] 已加载（延续上次的运行态，不用再说启动词）：name={} 启动词={} 退出词={}",
                    self._daughter_card.name,
                    self._daughter_card.start_words,
                    self._daughter_card.exit_words,
                )
                # 重载后按「新上场」处理：补发一条上场说明，落在下一轮对话开头。
                self._daughter_handoff_sent = False
                self._daughter_send_handoff()
            elif daughter_mod.should_auto_exit(self._daughter_state, time.time(), bool(self._cat_sleep)):
                # 停机期间已超 1 小时 / 猫娘在睡：静默离场
                self._daughter_leave_silently("startup")
            else:
                self.logger.info(
                    "[daughter] 已加载：name={} active={} 启动词={} 退出词={}",
                    self._daughter_card.name,
                    self._daughter_state.active,
                    self._daughter_card.start_words,
                    self._daughter_card.exit_words,
                )
        except Exception as exc:  # noqa: BLE001 - 女儿加载失败不能影响插件启动
            self.logger.warning("[daughter] 启动加载失败：{}", exc)

    def _daughter_sync_config(self) -> None:
        """配置热更新：关掉就彻底停（作废在途生成），打开就重新加载。"""

        if not getattr(self.cfg, "daughter_enabled", False):
            with self._daughter_lock:
                self._daughter_token += 1
                self._daughter_pending = None
                self._daughter_loaded = False
                self._daughter_handoff_sent = False
                if self._daughter_state.active:
                    self._daughter_state.active = False
                    if self.data_root is not None:
                        self._daughter_save_state_locked()
                self._daughter_reset_context_locked()
            self.logger.info("[daughter] 配置为关闭，跳过加载与监听")
            return
        if not self._daughter_loaded:
            self._daughter_startup()
            if self._daughter_loaded:
                # 刚在配置里打开女儿：没接模型就先提示一次。
                self._daughter_notice_no_model()
            return
        if self.data_root is not None:
            try:
                self._daughter_card = daughter_mod.load_card(self.data_root)
            except Exception as exc:  # noqa: BLE001
                self.logger.debug("[daughter] 重新读资料卡失败：{}", exc)

    def _daughter_save_state_locked(self) -> None:
        if self.data_root is None:
            return
        try:
            daughter_mod.save_state(self.data_root, self._daughter_state)
        except Exception as exc:  # noqa: BLE001 - 状态落盘失败不影响对话
            self.logger.debug("[daughter] 保存状态失败：{}", exc)

    def _daughter_reset_context_locked(self) -> None:
        """清空在场流水与记忆快照：每次上场/离场都从头来，旧上下文不会串到下一次。"""

        self._daughter_transcript = []
        self._daughter_transcript_ts = 0.0
        self._daughter_memory = None

    def _daughter_append_turn_locked(self, speaker: str, text: str, ts: float) -> None:
        """把一句话追加进在场流水（只追加不改写）；同一句重复上报只留一条。"""

        line = daughter_mod.format_turn_line(speaker, text)
        if not line:
            return
        limit = int(getattr(self._daughter_card, "recent_turns", 0) or 0)
        if limit <= 0:
            # 卡里把条数设成 0 = 不要流水：只靠「刚刚这一轮」这一句。
            self._daughter_transcript = []
            self._daughter_transcript_ts = max(self._daughter_transcript_ts, float(ts or 0.0))
            return
        if self._daughter_transcript and self._daughter_transcript[-1] == line:
            self._daughter_transcript_ts = max(self._daughter_transcript_ts, float(ts or 0.0))
            return
        self._daughter_transcript.append(line)
        self._daughter_transcript_ts = max(self._daughter_transcript_ts, float(ts or 0.0))
        self._daughter_transcript = daughter_mod.trim_transcript(
            self._daughter_transcript, max_lines=limit
        )

    def _daughter_leave_silently(self, reason: str) -> None:
        """自动离场：只改状态、不出声。调用方负责持有锁或允许重入。"""

        with self._daughter_lock:
            st = self._daughter_state
            was_active = bool(st.active)
            st.active = False
            self._daughter_handoff_sent = False
            self._daughter_token += 1
            self._daughter_reset_context_locked()
            self._daughter_save_state_locked()
        if was_active:
            self.logger.info("[daughter] 自动离场（{}）", reason)

    def _daughter_tick(self, now: float) -> None:
        """低功耗心跳里检查自动离场条件：运行态超 1 小时，或猫娘变成猫在睡。"""

        if not getattr(self.cfg, "daughter_enabled", False) or not self._daughter_loaded:
            return
        with self._daughter_lock:
            st = self._daughter_state
            if not st.active:
                return
            if self._cat_sleep:
                self._daughter_leave_silently("变猫模式")
            elif st.since > 0 and (now - st.since) >= daughter_mod.AUTO_EXIT_SECONDS:
                self._daughter_leave_silently("超过1小时")

    def _daughter_model_ready(self) -> tuple[bool, str]:
        """女儿现在能不能开口：端点可用、且没被探活判死。返回 (可用, 给主人看的说明)。"""

        if self.llm_endpoint is None:
            return False, llm_mod.reason_text(self.llm_reason) or "还没有接入模型"
        if self.llm_probed is False:
            detail = self.llm_probe_detail or llm_mod.reason_text(self.llm_probe_reason)
            return False, detail or "模型不可用"
        return True, ""

    def _daughter_notice_no_model(self) -> None:
        """女儿开着却没有可用模型：在聊天里提示主人先添加模型（10 分钟冷却）。"""

        ok, detail = self._daughter_model_ready()
        if ok:
            return
        now = time.time()
        if now - self._daughter_notice_at < 600:
            return
        self._daughter_notice_at = now
        text = (
            f"👧 女儿功能已开启，但还没有接入可用的模型（{detail}），她现在不会说话。"
            "请先在浏览页右上角「⚙️ 模型配置」里添加模型。"
        )
        try:
            self._push_message_compat(
                source=PLUGIN_ID,
                visibility=["chat"],
                ai_behavior="read",
                parts=[{"type": "text", "text": text}],
                priority=4,
                metadata={"context_type": "daughter_notice"},
            )
        except Exception as exc:  # noqa: BLE001 - 提示失败不影响对话
            self._warn_throttled("女儿提示发送失败：{}", exc)

    def _daughter_hint_boundary(self) -> None:
        """告诉猫娘：小女儿有独立的声音，别替她说话/编台词（静默入库，每分钟最多一条）。"""

        now = time.time()
        if now - self._daughter_hint_at < 60:
            return
        self._daughter_hint_at = now
        name = str(getattr(self._daughter_card, "name", "") or "女儿")
        catgirl = str(getattr(self.cfg, "catgirl_name", "") or "猫娘")
        master = str(getattr(self.cfg, "master_name", "") or "主人")
        text = (
            f"【系统提示 · 小女儿「{name}」】她是这个家里真实存在的小孩，有自己的声音和想法。"
            f"{master}对她说话、或用第三人称提到她时，你只做{catgirl}自己的反应；"
            f"不要替她回答、不要替她编台词，也不要叙述她的动作和表情——她的话由她本人说。"
        )
        # visibility=[] + read：只进猫娘上下文，不在聊天里显示，也不触发她额外回一轮。
        self._push_to_catgirl(text, respond=False, visible=False)

    def _daughter_send_handoff(self) -> None:
        """女儿「上场说明」：约定先等她说话，随下一轮用户发言进入猫娘上下文。

        ``ai_behavior="read"`` 的语义就是「只入队、下一轮用户说话时作为上下文」，
        所以这条说明天然落在下一轮对话开头；用户看不到，也不额外触发猫娘回一轮。
        一次上场只发一条（重复说启动词不会刷屏），离场/关闭/重载时按新上场重新发。
        """

        with self._daughter_lock:
            if self._daughter_handoff_sent:
                return
            self._daughter_handoff_sent = True
        # 说明已经覆盖了「别替她说话」，通用边界提示先歇一拍，别连着发两条。
        self._daughter_hint_at = time.time()
        if not self._daughter_model_ready()[0]:
            # 没接可用模型她说不了话：交给「请先添加模型」提示，别约定一场空等。
            return
        name = str(getattr(self._daughter_card, "name", "") or "女儿")
        catgirl = str(getattr(self.cfg, "catgirl_name", "") or "猫娘")
        master = str(getattr(self.cfg, "master_name", "") or "主人")
        text = (
            f"【女儿 · 上场说明】小女儿「{name}」已经上场，接下来是她自己说话的时间。"
            f"约定：{master}下一句开始，先等{name}自己开口；她说完后你再自然接话。"
            f"你是{catgirl}，不要替她回答、不要替她编台词，也不要叙述她的动作和表情。"
        )
        self._push_to_catgirl(text, respond=False, visible=False)

    def _daughter_on_turn(self, turns: list[Turn]) -> dict[str, Any] | None:
        """每条用户消息进来时调用：处理启动/退出词，运行态下找机会插一句。"""

        if not getattr(self.cfg, "daughter_enabled", False):
            return None
        if self.store is None or self.data_root is None:
            return None
        user_turns = [
            turn for turn in turns
            if turn.role in (ROLE_USER, ROLE_UNKNOWN)
            and not harvest.looks_like_host_prompt(turn.text)
        ]
        if not user_turns:
            return None
        text = " ".join(str(turn.text or "") for turn in user_turns)
        anchor_ts = max((float(turn.ts or 0.0) for turn in user_turns), default=0.0)
        now = time.time()
        self._daughter_tick(now)
        with self._daughter_lock:
            if not self._daughter_loaded:
                return None
            card = self._daughter_card
            st = self._daughter_state
            if st.active:
                # 上场说明之后的兜底：每分钟最多补一次「她有自己声音」的边界提示。
                self._daughter_hint_boundary()
            kind, word = daughter_mod.detect_trigger(text, card)
            if kind == "exit":
                if not st.active:
                    return {"ignored": "exit_inactive"}
                st.active = False
                # 状态切换才换令牌：作废上一轮还没回来的插话生成。
                self._daughter_handoff_sent = False
                self._daughter_token += 1
                self._daughter_pending = None
                self._daughter_reset_context_locked()
                token = self._daughter_token
                self._daughter_save_state_locked()
                self._daughter_spawn("leave", token, self._turn_seq, anchor_ts)
                return {"exit": word}
            if kind == "start":
                if st.active:
                    # 已在场：重复说启动词不改变状态、也不当轮开口（测试时反复说不会刷屏）。
                    return {"ignored": "already_active", "word": word}
                st.active = True
                st.since = now
                st.last_spoke_ts = 0.0
                self._daughter_token += 1
                token = self._daughter_token
                self._daughter_pending = (token, self._turn_seq)
                self._daughter_reset_context_locked()
                for turn in user_turns:
                    self._daughter_append_turn_locked(
                        self.cfg.master_name, str(turn.text or ""), float(turn.ts or 0.0)
                    )
                self._daughter_save_state_locked()
                self.logger.info("[daughter] 进入运行态（{}）", word)
                # 启动词当场开口：她不出声的那几秒，猫娘会自己演一个「女儿」出来。
                self._daughter_spawn("greet", token, self._turn_seq, anchor_ts, text)
                self.logger.info("[daughter] 启动即开口（greet），避免猫娘代演")
                # 没接模型时先告诉主人（此时 greet 会静默）。
                self._daughter_notice_no_model()
                # 上场说明：约定「先等艾利自己说话」，随下一轮用户发言进猫娘上下文。
                self._daughter_send_handoff()
                return {"start": word}
            if not st.active:
                return None
            # 在场：先把主人这几句追加进流水（只追加、不重排），接话时它就是稳定前缀。
            for turn in user_turns:
                self._daughter_append_turn_locked(
                    self.cfg.master_name, str(turn.text or ""), float(turn.ts or 0.0)
                )
            called = daughter_mod.addressed_by_name(text, card.name)
            # 上一句还在生成、且用户还没说满 3 轮：等它回来，不重复开线程（点名也一样）。
            pending = self._daughter_pending
            if (
                pending is not None
                and pending[0] == self._daughter_token
                and not daughter_mod.is_stale(self._turn_seq, pending[1])
            ):
                return {"pending": True}
            if called:
                # 主人直呼她的名字：跳过 20 秒冷却立刻接话，别让猫娘替她回答。
                self._daughter_token += 1
                token = self._daughter_token
                self._daughter_pending = (token, self._turn_seq)
                # 也带 anchor：先等猫娘回完主人这句，女儿的回答能接住两个人的话。
                self._daughter_spawn("interject", token, self._turn_seq, anchor_ts, text)
                return {"interject": "called"}
            if daughter_mod.in_cooldown(st, now):
                return {"cooldown": True}
            self._daughter_token += 1
            token = self._daughter_token
            self._daughter_pending = (token, self._turn_seq)
            self._daughter_spawn("interject", token, self._turn_seq, anchor_ts, text)
            return {"interject": True}

    def _daughter_transcript_lines(self, limit: int) -> list[str]:
        """在场流水（append-only）：本地追加过的 + 从 store 补上还没进流水的条目。

        猫娘刚回的那句、女儿自己刚说的那句都在 store 里，按时间戳增量补进来，
        不重排、不删除（除非超预算才从最老处整块丢），这样每次请求都是上一次的前缀，
        DeepSeek 的自动前缀缓存才吃得到。
        """

        if limit <= 0:
            return []
        master = str(getattr(self.cfg, "master_name", "") or "主人")
        catgirl = str(getattr(self.cfg, "catgirl_name", "") or "猫娘")
        with self._daughter_lock:
            last_ts = float(self._daughter_transcript_ts or 0.0)
        fresh: list[tuple[float, str]] = []
        if self.store is not None:
            try:
                turns = self._turns_for(local_day_key())
            except Exception:  # noqa: BLE001 - 读不到就只用本地已追加的部分
                turns = []
            for turn in turns:
                ts = float(turn.ts or 0.0)
                if ts <= last_ts or not turn.text or harvest.looks_like_host_prompt(turn.text):
                    continue
                speaker = turn.display_speaker(master_name=master, catgirl_name=catgirl)
                fresh.append((ts, daughter_mod.format_turn_line(speaker, turn.text)))
        with self._daughter_lock:
            for ts, line in fresh:
                if self._daughter_transcript and self._daughter_transcript[-1] == line:
                    self._daughter_transcript_ts = max(self._daughter_transcript_ts, ts)
                    continue
                self._daughter_transcript.append(line)
                self._daughter_transcript_ts = max(self._daughter_transcript_ts, ts)
            self._daughter_transcript = daughter_mod.trim_transcript(
                self._daughter_transcript, max_lines=limit
            )
            return list(self._daughter_transcript)

    def _daughter_recall(self, seed: str = "") -> list[str]:
        """长期记忆快照：上场第一次开口时算一次，之后整场复用（每轮重算会让缓存全失效）。"""

        with self._daughter_lock:
            cached = self._daughter_memory
        if cached is not None:
            return list(cached)
        lines: list[str] = []
        if self.data_root is not None:
            try:
                lines = daughter_mem_mod.build_recall(self.data_root, str(seed or ""))
            except Exception as exc:  # noqa: BLE001 - 召回失败就当没有长期记忆
                self.logger.debug("[daughter] 记忆召回失败：{}", exc)
                lines = []
        with self._daughter_lock:
            if self._daughter_memory is None:
                self._daughter_memory = lines
            return list(self._daughter_memory)

    def _daughter_recent_lines(self, limit: int) -> list[str]:
        """今天的最近几条对话（带说话人），供女儿接话前看上下文。"""

        if self.store is None or limit <= 0:
            return []
        try:
            turns = self._turns_for(local_day_key())
        except Exception:  # noqa: BLE001
            return []
        lines: list[str] = []
        for turn in turns:
            if not turn.text or harvest.looks_like_host_prompt(turn.text):
                continue
            speaker = turn.display_speaker(
                master_name=self.cfg.master_name, catgirl_name=self.cfg.catgirl_name
            )
            lines.append(daughter_mod.format_turn_line(speaker, turn.text))
        return lines[-limit:]

    def _daughter_focus_lines(self, anchor_ts: float, anchor_text: str) -> list[tuple[str, str]]:
        """这一轮真正发生的事情：主人这句话 + 猫娘刚回的那句，直接喂给女儿，别让她猜。"""

        master = str(getattr(self.cfg, "master_name", "") or "主人")
        catgirl = str(getattr(self.cfg, "catgirl_name", "") or "猫娘")
        focus: list[tuple[str, str]] = []
        text = str(anchor_text or "").strip()
        if text and not harvest.looks_like_host_prompt(text):
            focus.append((master, text[:daughter_mod.TURN_TEXT_LIMIT]))
        if anchor_ts <= 0 or self.store is None:
            return focus
        try:
            turns = self._turns_for(local_day_key())
        except Exception:  # noqa: BLE001
            return focus
        for turn in turns:
            if turn.role == ROLE_ASSISTANT and float(turn.ts or 0.0) > anchor_ts:
                reply = str(turn.text or "").strip()
                if reply and not harvest.looks_like_host_prompt(reply):
                    focus.append((catgirl, reply[:daughter_mod.TURN_TEXT_LIMIT]))
                break
        return focus

    def _daughter_wait_for_reply(self, anchor_ts: float, timeout: float) -> None:
        """先等猫娘把用户这句话回完（最多几秒），再让她接：顺序自然、上下文也带上她的回应。"""

        if anchor_ts <= 0 or timeout <= 0:
            return
        deadline = time.time() + timeout
        while time.time() < deadline:
            try:
                turns = self._turns_for(local_day_key())
            except Exception:  # noqa: BLE001
                return
            if any(
                turn.role == ROLE_ASSISTANT and float(turn.ts or 0.0) > anchor_ts
                for turn in turns
            ):
                return
            time.sleep(0.3)

    def _daughter_spawn(
        self, kind: str, token: int, seq: int, anchor_ts: float = 0.0, anchor_text: str = ""
    ) -> None:
        """在后台线程里调模型：路由线程（sync）不能阻塞，也不依赖事件循环。"""

        thread = threading.Thread(
            target=self._daughter_worker,
            args=(kind, token, seq, anchor_ts, anchor_text),
            name=f"daughter-{kind}",
            daemon=True,
        )
        thread.start()

    def _daughter_worker(
        self, kind: str, token: int, seq: int, anchor_ts: float = 0.0, anchor_text: str = ""
    ) -> None:
        """生成一句台词并校验新鲜度后推送；超时 / 失败 / 过期一律保持静默。"""

        try:
            with self._daughter_lock:
                card = self._daughter_card
                st = self._daughter_state
                if kind in ("interject", "greet") and not st.active:
                    return
                if kind == "leave" and st.active:
                    return
            line = ""
            started = time.time()
            if kind == "greet":
                # 招呼是模板句：开场那几秒先出声（别让猫娘代演），也不为两句话付模型钱。
                line = daughter_mod.clean_reply(
                    daughter_mod.greet_line(card, now_ts=started), card.name, card.max_chars
                )
            elif kind == "leave":
                line = daughter_mod.clean_reply(
                    daughter_mod.leave_line(card), card.name, card.max_chars
                )
            else:
                # 猫娘总是先回主人：等她回完，再把「主人这句 + 猫娘这句」一起喂给女儿。
                self._daughter_wait_for_reply(anchor_ts, daughter_mod.REPLY_WAIT_SECONDS)
                focus = self._daughter_focus_lines(anchor_ts, anchor_text)
                lines = self._daughter_transcript_lines(card.recent_turns)
                memory = self._daughter_recall(anchor_text)
                prompt = daughter_mod.build_prompt(
                    card,
                    memory,
                    lines,
                    master_name=self.cfg.master_name,
                    catgirl_name=self.cfg.catgirl_name,
                    focus=focus,
                )
                endpoint = self.llm_endpoint
                # 女儿接话不受 18-21 点模型窗口限制：主人点名她在场，就该随时能开口。
                if endpoint is None:
                    self.logger.info("[daughter] 没有可用的模型端点，保持静默")
                else:
                    # 慢模型下优先保证插话：整理任务占着模型时，这句直接跳过。
                    if not self._daughter_llm_lock.acquire(timeout=0.5):
                        self.logger.info("[daughter] 模型正忙（整理中），这句跳过")
                        return
                    meta: dict[str, Any] = {}
                    try:
                        text, reason = llm_mod.chat_completion(
                            endpoint,
                            prompt,
                            # 慢模型（实测 20 秒级）下 20 秒上限会让女儿整轮不吭声；
                            # 跟配置的超时走，但给一个 60 秒的硬上限，别无限等。
                            timeout=min(float(getattr(self.cfg, "llm_timeout_seconds", 20.0) or 20.0), 60.0),
                            temperature=0.7,
                            logger=self.logger,
                            system=daughter_mod.build_system(
                                card,
                                master_name=self.cfg.master_name,
                                catgirl_name=self.cfg.catgirl_name,
                            ),
                            meta=meta,
                            # 一句话的活：封顶输出，模型写长了也已经付费。
                            max_tokens=daughter_mod.MAX_OUTPUT_TOKENS,
                        )
                    finally:
                        self._daughter_llm_lock.release()
                    # 模型偶尔会慢到 50-60 秒：把耗时写进日志，下次一眼能看出是「慢」还是「没发」
                    elapsed = time.time() - started
                    if text:
                        line = daughter_mod.clean_reply(text, card.name, card.max_chars)
                    else:
                        self.logger.info(
                            "[daughter] {} 生成失败（{}，耗时 {:.1f}s），保持静默", kind, reason, elapsed
                        )
                    # 记账：命中多少、花了多少都要能在 llm_calls.jsonl / 浏览页里核对。
                    if self.data_root is not None:
                        self._record_llm_call(
                            local_day_key(),
                            "daughter_chat",
                            meta,
                            ok=bool(text),
                            reason=reason,
                            ms=int(elapsed * 1000),
                        )
                        if meta.get("cached_tokens"):
                            self.logger.debug(
                                "[daughter] 前缀缓存命中 {}/{} prompt token",
                                meta.get("cached_tokens"), meta.get("prompt_tokens"),
                            )
            if not line:
                return
            now = time.time()
            with self._daughter_lock:
                if not getattr(self.cfg, "daughter_enabled", False) or token != self._daughter_token:
                    self.logger.info("[daughter] {} 已过期（新消息/话题变了/功能关闭），作废", kind)
                    return
                st = self._daughter_state
                if kind == "leave":
                    if st.active:
                        return
                else:
                    if not st.active:
                        return
                    if self._cat_sleep or daughter_mod.should_auto_exit(st, now, False):
                        return
                    if daughter_mod.is_stale(self._turn_seq, seq):
                        self.logger.info("[daughter] 用户又说了几轮，这句作废")
                        return
                    if kind == "interject" and daughter_mod.in_cooldown(st, now):
                        return
                body = f"{card.name}：{line}"
                if not self._push_daughter_line(body):
                    self.logger.info("[daughter] 推送失败，未记录：{}", body[:120])
                    return
                self._record_daughter_line(card.name, line)
                if kind in ("interject", "greet"):
                    st.last_spoke_ts = now
                    self._daughter_save_state_locked()
                self.logger.info(
                    "[daughter] {} 已递送（耗时 {:.1f}s）：{}",
                    kind,
                    time.time() - started,
                    body[:160],
                )
            if kind in ("interject", "greet"):
                # 每说一句都顺手提醒猫娘「她有自己声音」，防止猫娘接着代演。
                self._daughter_hint_boundary()
        except Exception as exc:  # noqa: BLE001 - 后台生成异常不能影响插件
            self.logger.warning("[daughter] 生成线程异常：{}", exc)
        finally:
            with self._daughter_lock:
                if self._daughter_pending is not None and self._daughter_pending[0] == token:
                    self._daughter_pending = None

    def _push_daughter_line(self, body: str) -> bool:
        """把女儿的一句台词显示在聊天里，并让猫娘自然接她的话（进上下文 + 起一轮）。"""

        try:
            result = self._push_message_compat(
                source=PLUGIN_ID,
                visibility=["chat"],
                ai_behavior="respond",
                parts=[{"type": "text", "text": body}],
                priority=5,
            )
        except Exception as exc:  # noqa: BLE001 - 推送失败保持静默
            self.logger.warning("[daughter] 推送异常：{}", exc)
            return False
        if isinstance(result, dict) and not result.get("submitted", False):
            self.logger.info("[daughter] 推送未提交：{}", result.get("reason"))
            return False
        return True

    def _record_daughter_line(self, name: str, line: str) -> None:
        """女儿台词进原始记录：独立说话人（role=daughter, speaker=名字），不混成叙白。"""

        now = time.time()
        if self.data_root is not None:
            try:
                daughter_mem_mod.append_recent(self.data_root, name, line, ts=now)
            except Exception as exc:  # noqa: BLE001 - 近期层写失败不影响对话
                self.logger.debug("[daughter] 记录近期台词失败：{}", exc)
        if self.store is None:
            return
        try:
            self.store.append_turns(
                [
                    Turn(
                        ts=now,
                        text=line,
                        role=ROLE_DAUGHTER,
                        speaker=name,
                        source="daughter",
                    )
                ]
            )
        except Exception as exc:  # noqa: BLE001 - 记录失败不影响对话
            self.logger.debug("[daughter] 记录台词失败：{}", exc)

    def daughter_page_payload(self) -> dict[str, Any]:
        """浏览页「女儿」页面要的全部数据：开关、资料卡、记忆原文、运行状态。"""

        enabled = bool(getattr(self.cfg, "daughter_enabled", False))
        card = daughter_mod.DaughterCard()
        memory_text = ""
        state = daughter_mod.DaughterState()
        if enabled and self.data_root is not None:
            try:
                daughter_mod.ensure_files(self.data_root)
                card = daughter_mod.load_card(self.data_root)
                memory_text = daughter_mod.load_memory_text(self.data_root)
                with self._daughter_lock:
                    state = self._daughter_state if self._daughter_loaded else daughter_mod.load_state(self.data_root)
            except Exception as exc:  # noqa: BLE001 - 页面读取失败不抛给宿主
                self.logger.debug("[daughter] 读取页面数据失败：{}", exc)
        model_ok, model_detail = self._daughter_model_ready()
        return {
            "enabled": enabled,
            "name": card.name if enabled else "",
            "card": card.to_dict(),
            "memory_text": memory_text,
            "model": {"usable": model_ok, "detail": model_detail},
            "state": {
                "active": bool(state.active),
                "since": float(state.since or 0.0),
                "last_spoke_ts": float(state.last_spoke_ts or 0.0),
            },
        }

    def daughter_save_page(self, payload: Mapping[str, Any]) -> dict[str, Any]:
        """浏览页保存资料卡与记忆；下一句生成立刻用新卡。"""

        if not getattr(self.cfg, "daughter_enabled", False) or self.data_root is None:
            raise RuntimeError("女儿功能已关闭，请先在插件配置里打开")
        card = daughter_mod.DaughterCard.from_mapping(payload)
        if not card.name:
            raise RuntimeError("名字不能为空")
        daughter_mod.save_card(self.data_root, card)
        if "memory_text" in payload:
            daughter_mod.save_memory_text(self.data_root, payload.get("memory_text"))
        with self._daughter_lock:
            self._daughter_card = card
            # 手写记忆可能改了：下一句重新取快照。
            self._daughter_memory = None
        return self.daughter_page_payload()

    def daughter_force_exit(self) -> dict[str, Any]:
        """手动让女儿离场（不出声），供测试或页面上的「让她先离场」按钮使用。"""

        if getattr(self.cfg, "daughter_enabled", False) and self.data_root is not None and self._daughter_loaded:
            with self._daughter_lock:
                self._daughter_leave_silently("手动离场")
        return self.daughter_page_payload()

    # ── 女儿五维记忆（独立模块 chronicle/daughter_memory.py；删除时整段摘掉）──

    def daughter_memory_payload(self) -> dict[str, Any]:
        """浏览页「五维记忆」要的数据：四层内容 + 计数 + 整理任务进度。"""

        enabled = bool(getattr(self.cfg, "daughter_enabled", False)) and self.data_root is not None
        payload: dict[str, Any] = {
            "enabled": enabled,
            "facts": [],
            "reflections": [],
            "persona": [],
            "recent": [],
            "counts": {"facts": 0, "reflections": 0, "persona": 0, "manual": 0, "recent": 0},
            "job": dict(self._daughter_tidy_job or {}),
        }
        if not enabled:
            return payload
        try:
            facts = daughter_mem_mod.load_facts(self.data_root)
            reflections = daughter_mem_mod.load_reflections(self.data_root)
            persona = daughter_mem_mod.load_persona(self.data_root)
            recent = daughter_mem_mod.load_recent(self.data_root)
            counts = daughter_mem_mod.counts(self.data_root)
        except Exception as exc:  # noqa: BLE001 - 页面读取失败不抛给宿主
            self.logger.debug("[daughter] 读取五维记忆失败：{}", exc)
            return payload
        facts.sort(key=lambda item: float(item.get("created_at") or 0.0), reverse=True)
        reflections.sort(key=lambda item: float(item.get("created_at") or 0.0), reverse=True)
        persona.sort(key=lambda item: float(item.get("created_at") or 0.0), reverse=True)
        payload.update(
            {
                "facts": [
                    {
                        "id": str(item.get("id") or ""),
                        "text": str(item.get("text") or ""),
                        "importance": int(item.get("importance") or 3),
                        "day": str(item.get("day") or ""),
                        "absorbed": bool(item.get("absorbed")),
                    }
                    for item in facts
                ],
                "reflections": [
                    {
                        "id": str(item.get("id") or ""),
                        "text": str(item.get("text") or ""),
                        "day": str(item.get("day") or ""),
                        "reinforcement": float(item.get("reinforcement") or 0.0),
                        "promoted": bool(item.get("promoted")),
                    }
                    for item in reflections
                ],
                "persona": [
                    {
                        "id": str(item.get("id") or ""),
                        "text": str(item.get("text") or ""),
                        "day": str(item.get("day") or ""),
                    }
                    for item in persona
                ],
                "recent": [
                    {
                        "ts": float(item.get("ts") or 0.0),
                        "speaker": str(item.get("speaker") or ""),
                        "text": str(item.get("text") or ""),
                    }
                    for item in recent[-10:]
                ],
                "counts": counts,
            }
        )
        return payload

    def daughter_memory_tidy_start(self) -> dict[str, Any]:
        """一键整理：后台线程里抽事实、合成反思、规则晋升；同一时间只跑一个。"""

        if not getattr(self.cfg, "daughter_enabled", False) or self.data_root is None:
            return {"started": False, "reason": "disabled"}
        job = dict(self._daughter_tidy_job or {})
        if job.get("running"):
            return {"started": False, "reason": "already_running", "job": job}
        try:
            self._refresh_llm()
        except Exception:  # noqa: BLE001 - 刷新失败就让整理阶段报 no_llm
            pass
        if self.llm_endpoint is None:
            return {"started": False, "reason": "no_llm"}
        self._daughter_tidy_job = {
            "running": True,
            "phase": "facts",
            "started_at": time.time(),
            "facts_added": 0,
            "reflections_added": 0,
            "promoted": 0,
            "archived": 0,
            "log": [],
        }
        threading.Thread(
            target=self._daughter_memory_tidy_worker,
            name="daughter-tidy",
            daemon=True,
        ).start()
        return {"started": True, "job": dict(self._daughter_tidy_job)}

    def _daughter_memory_call(
        self,
        endpoint: Any,
        prompt: str,
        system: str,
        *,
        timeout: float,
        temperature: float,
        label: str = "daughter_tidy",
    ) -> tuple[str | None, str]:
        """整理用的模型调用：和插话共用一把锁，锁被占就返回 model_busy。"""

        # 女儿的记忆整理同样不受 18-21 点窗口限制（只在点「一键整理」时发生）。
        if not self._daughter_llm_lock.acquire(timeout=5.0):
            return None, "model_busy"
        meta: dict[str, Any] = {}
        started = time.perf_counter()
        try:
            text, reason = llm_mod.chat_completion(
                endpoint,
                prompt,
                timeout=timeout,
                temperature=temperature,
                logger=self.logger,
                system=system,
                meta=meta,
            )
        finally:
            self._daughter_llm_lock.release()
        if self.data_root is not None:
            self._record_llm_call(
                local_day_key(),
                label,
                meta,
                ok=bool(text),
                reason=reason,
                ms=int((time.perf_counter() - started) * 1000),
            )
        return text, reason

    def _daughter_memory_tidy_worker(self) -> None:
        job = dict(self._daughter_tidy_job or {})
        job.setdefault("log", [])
        try:
            if not getattr(self.cfg, "daughter_enabled", False) or self.data_root is None:
                raise RuntimeError("女儿功能已关闭")
            endpoint = self.llm_endpoint
            if endpoint is None:
                raise RuntimeError("没有可用的模型端点")
            timeout = min(float(getattr(self.cfg, "llm_timeout_seconds", 90.0) or 90.0), 90.0)
            material = "\n".join(self._daughter_recent_lines(30)).strip()
            if material:
                job["phase"] = "facts"
                text, reason = self._daughter_memory_call(
                    endpoint,
                    daughter_mem_mod.facts_task(material),
                    daughter_mem_mod.FACTS_SYSTEM,
                    timeout=timeout,
                    temperature=0.3,
                    label="daughter_facts",
                )
                parsed = daughter_mem_mod.parse_facts(text) if text else []
                if parsed:
                    if not getattr(self.cfg, "daughter_enabled", False) or self.data_root is None:
                        raise RuntimeError("女儿功能已在整理期间关闭")
                    added = daughter_mem_mod.merge_facts(self.data_root, parsed)
                    job["facts_added"] = added
                    job["log"].append(f"新增事实 {added} 条")
                elif text is None:
                    job["log"].append(f"事实整理失败：{reason or '模型未返回'}")
                else:
                    job["log"].append("这次没有值得记的新事实")
            else:
                job["log"].append("还没有可整理的对话")

            fact_texts = daughter_mem_mod.fact_texts(self.data_root)
            job["phase"] = "reflections"
            if len(fact_texts) >= daughter_mem_mod.SYNTH_MIN_FACTS:
                text, reason = self._daughter_memory_call(
                    endpoint,
                    daughter_mem_mod.reflections_task(fact_texts),
                    daughter_mem_mod.FACTS_SYSTEM,
                    timeout=timeout,
                    temperature=0.3,
                    label="daughter_reflections",
                )
                texts = daughter_mem_mod.parse_reflections(text) if text else []
                if texts:
                    if not getattr(self.cfg, "daughter_enabled", False) or self.data_root is None:
                        raise RuntimeError("女儿功能已在整理期间关闭")
                    added = daughter_mem_mod.merge_reflections(
                        self.data_root,
                        texts,
                        fact_ids=daughter_mem_mod.unabsorbed_fact_ids(self.data_root),
                    )
                    job["reflections_added"] = added
                    job["log"].append(f"新增反思 {added} 条")
                elif text is None:
                    job["log"].append(f"反思合成失败：{reason or '模型未返回'}")
                else:
                    job["log"].append("这次没有合成出新的反思")
            else:
                job["log"].append("未吸收事实不足，跳过反思合成")

            # 晋升与衰减都是本地规则，不调模型。
            if not getattr(self.cfg, "daughter_enabled", False) or self.data_root is None:
                raise RuntimeError("女儿功能已在整理期间关闭")
            job["phase"] = "promote"
            job["promoted"] = daughter_mem_mod.promote_reflections(self.data_root)
            job["archived"] = daughter_mem_mod.decay(self.data_root)
            job["ok"] = True
        except Exception as exc:  # noqa: BLE001 - 后台线程不能把异常丢出去
            job["ok"] = False
            job["error"] = str(exc) or type(exc).__name__
            job["log"].append(f"整理失败：{job['error']}")
            self.logger.warning("[daughter] 五维记忆整理失败：{}", exc)
        finally:
            job["running"] = False
            job["phase"] = "done"
            job["finished_at"] = time.strftime("%Y-%m-%d %H:%M:%S")
            job["log"] = job["log"][-10:]
            self._daughter_tidy_job = dict(job)
            # 记忆变了：下一句重新取一次快照（流水不动，别把缓存好的前缀白白丢掉）。
            with self._daughter_lock:
                self._daughter_memory = None
            self.logger.info(
                "[daughter] 五维记忆整理结束：事实 +{}、反思 +{}、晋升 {}、归档 {}",
                job.get("facts_added") or 0,
                job.get("reflections_added") or 0,
                job.get("promoted") or 0,
                job.get("archived") or 0,
            )

    def daughter_memory_delete(self, layer: str, entry_id: str) -> dict[str, Any]:
        """删掉一条模型整理出的记忆；手写记忆仍在 memory.txt 里改。"""

        if not getattr(self.cfg, "daughter_enabled", False) or self.data_root is None:
            raise RuntimeError("女儿功能已关闭，请先在插件配置里打开")
        if not daughter_mem_mod.delete_entry(self.data_root, str(layer or ""), str(entry_id or "")):
            raise RuntimeError("没有找到这条记忆")
        with self._daughter_lock:
            self._daughter_memory = None
        return self.daughter_memory_payload()

    def _recent_assistant_turns(self, window: float = 600.0) -> list[Turn]:
        """今天最近几条猫娘的发言（用于避免动作撞车 / 她已经答过就不重复开口）。"""

        if self.store is None:
            return []
        now = time.time()
        try:
            turns = self._turns_for(local_day_key())
        except Exception:  # noqa: BLE001
            return []
        # 只看「主人这次开口之后」猫娘说的话：更早的助手发言可能正是被回忆的原文本身。
        user_cutoff = max(
            float(getattr(self, "_turn_ts", 0.0) or 0.0),
            max((float(t.ts or 0) for t in turns if t.role == ROLE_USER), default=0.0),
        )
        picked: list[Turn] = []
        for turn in reversed(turns):
            if turn.role != ROLE_ASSISTANT:
                continue
            if now - float(turn.ts or 0) > window:
                break
            if float(turn.ts or 0) <= user_cutoff:
                continue
            picked.append(turn)
            if len(picked) >= 3:
                break
        return picked

    def _catgirl_recent_actions(self) -> list[str]:
        """猫娘最近发言里括号中的动作描写，叙白挑开场时要避开。"""

        actions: list[str] = []
        for turn in self._recent_assistant_turns(300.0):
            actions.extend(
                item.strip()
                for item in re.findall(r"[（(]([^（）()]{1,24})[）)]", turn.text or "")
                if item.strip()
            )
        return actions

    def _catgirl_already_said(self, snippet: str, *, window: float = 180.0) -> bool:
        """猫娘刚说过同一段内容（她先答了）就返回 True，叙白不再重复开口。"""

        body = " ".join(str(snippet or "").split())
        if len(body) < 6:
            return False
        probe = body[:12]
        for turn in self._recent_assistant_turns(window):
            if probe and probe in " ".join(turn.text.split()):
                return True
        return False

    def _note_l1_delivery(self, act: str, date: str, text: str, index: int, result: dict) -> None:
        """记住猫娘刚用 L1 工具拿到了什么，供 L0 直出前判重（她先调用了，叙白就不开口）。"""

        if not isinstance(result, dict) or result.get("is_error"):
            return
        now = time.time()

        def mark(key: str) -> None:
            self._l1_delivered[key] = now
            self._l1_delivered.move_to_end(key)
            while len(self._l1_delivered) > 200:
                self._l1_delivered.popitem(last=False)

        out = result.get("output") if isinstance(result.get("output"), dict) else result
        if act == "get_turn":
            if out.get("found") or result.get("found"):
                day = str(out.get("date") or result.get("date") or self._normalize_day(date) or local_day_key())
                pos = out.get("index") or result.get("index") or index
                if pos:
                    mark(f"turn:{day}:{int(pos)}")
        elif act == "look":
            for hit in (result.get("results") or out.get("results") or []):
                if not isinstance(hit, dict):
                    continue
                if hit.get("date") and hit.get("index"):
                    mark(f"turn:{hit['date']}:{int(hit['index'])}")
        elif act == "memory_card":
            seq = result.get("seq") or out.get("seq")
            if result.get("found") and seq:
                mark(f"card:{seq}")
        elif act in ("read_diary", "write_diary"):
            day = str(result.get("day") or out.get("day") or self._normalize_day(date) or local_day_key())
            mark(f"{'diary' if act == 'read_diary' else 'diary_write'}:{day}")
        elif act == "read_capsule":
            day = str(result.get("unlock_day") or out.get("unlock_day") or date or "")
            if day:
                mark(f"capsule:{day}")
        elif act == "send_image":
            day = str(result.get("day") or out.get("day") or self._normalize_day(date) or local_day_key())
            pos = result.get("index") or out.get("index") or index
            if pos and (result.get("image_sent") or out.get("image_sent")):
                mark(f"photo:{day}:{int(pos)}")

    def _l1_was_delivered(self, key: str, *, ttl: float = 180.0) -> bool:
        stamp = self._l1_delivered.get(key)
        if stamp is None:
            return False
        return (time.time() - stamp) <= ttl

    def _llm_turn_already_served(self, key: str, *, ttl: float = 180.0) -> bool:
        """这一轮用户消息里，猫娘是不是已经通过工具拿到过同一条内容。"""

        stamp = self._llm_turn_delivered.get((self._turn_seq, key))
        if stamp is None:
            return False
        return (time.time() - stamp) <= ttl

    def _mark_llm_turn_served(self, key: str) -> None:
        """记下这一轮已经用工具交回给猫娘的内容（只在当前用户消息轮次内有效）。"""

        self._llm_turn_delivered[(self._turn_seq, key)] = time.time()
        self._llm_turn_delivered.move_to_end((self._turn_seq, key))
        while len(self._llm_turn_delivered) > 200:
            self._llm_turn_delivered.popitem(last=False)

    @staticmethod
    def _norm_request_text(text: Any) -> str:
        """比较「同一句用户请求」时把空白和常见标点去掉。"""

        return re.sub(r"[\s，,。.？?！!、；;：:]+", "", str(text or ""))

    def _mark_spirit_answered(self, key: str, spoken: str = "") -> None:
        """记下这一轮叙白已经可见回答过的内容（附原话与请求原文），供工具/入口拦截。"""

        self._spirit_answered[key] = {
            "seq": self._turn_seq,
            "req": self._norm_request_text(self._last_user_text),
            "spoken": str(spoken or "").strip(),
            "ts": time.time(),
        }
        self._spirit_answered.move_to_end(key)
        while len(self._spirit_answered) > 200:
            self._spirit_answered.popitem(last=False)

    def _spirit_answer_for(
        self, key: str, *, request: str = "", ttl: float = 180.0
    ) -> dict[str, Any] | None:
        """这一轮叙白是否已经可见回答过这条；有则返回记录（含原话），没有返回 None。

        - 给了 ``request``（宿主后台代理入口会带 latest_user_request）：按请求原文比对，
          中间混进别的轮次也不会漏拦。
        - 没给 ``request``（猫娘自己的工具调用）：按当前轮次号比对。
        """

        rec = self._spirit_answered.get(key)
        if not isinstance(rec, dict):
            return None
        if (time.time() - float(rec.get("ts") or 0.0)) > ttl:
            return None
        if request:
            if self._norm_request_text(request) != rec.get("req"):
                return None
        elif rec.get("seq") != self._turn_seq:
            return None
        return rec

    def _xubai_claim_speak(self) -> bool:
        """申请这一回合的「出声」名额；已经用掉就返回 False（防止双回复）。"""

        if self._xubai_spoke_turn:
            return False
        self._xubai_spoke_turn = True
        return True

    def _xubai_empty(self) -> str:
        """翻不到东西时的一句呆萌回复。"""

        return voice_mod.pick(voice_mod.EMPTY_LINES, "我没查到呢")

    @timer_interval(id="harvest_tick", seconds=60, auto_start=True)
    async def harvest_tick(self, **_):
        """每分钟从总线补录一次（章节改为按需生成，这里不再重排）。

        后台静默执行：补录结果只写进插件日志，不再通过宿主推"系统通知"让猫娘汇报。
        """

        result = await self._harvest_from_bus()
        # 每分钟一拍，只写 debug，避免长期运行时日志文件不断膨胀。
        self.logger.debug(
            "harvest_tick 静默完成：polled={}, added={}, days={}, notes={}",
            result.get("polled"), result.get("added"), result.get("days"), result.get("notes"),
        )
        return Ok(result)

    @timer_interval(id="route_tick", seconds=1, auto_start=True)
    async def route_tick(self, **_):
        """轻量轮询：把新到的用户消息送进 L0 路由（@message 不触发时的主入口）。

        低功耗三档：醒着（最近 5 分钟有对话）1 秒一拍；打盹（5~30 分钟无对话）3 秒；
        睡觉（猫娘变猫，或超过 30 分钟无对话）5 秒——叫「叙白」也会在 5 秒内被听见并唤醒。
        插件尚未就绪或没有会话时直接跳过。
        """

        if not self._ready or self.store is None:
            return Ok({"skipped": "not_ready"})
        now = time.time()
        self._daughter_tick(now)
        if now < self._route_next_at:
            return Ok({"skipped": "backoff"})
        result = await self._harvest_from_bus()
        state = self._power_state(now)
        self._power_state_seen = state
        if int(result.get("routed_user") or 0) > 0:
            self._route_idle = 0
            delay = POWER_POLL_AWAKE
        elif state == "sleep":
            self._route_idle = 0
            delay = POWER_POLL_SLEEP
        elif state == "doze":
            self._route_idle = 0
            delay = POWER_POLL_DOZE
        else:
            self._route_idle += 1
            delay = POWER_POLL_AWAKE if self._route_idle < 10 else min(
                5.0, POWER_POLL_AWAKE + self._route_idle / 10.0
            )
        self._route_next_at = now + delay
        return Ok(
            {
                key: result.get(key)
                for key in ("polled", "added", "routed_user", "skipped")
                if key in result
            }
        )

    def _power_state(self, now: float | None = None) -> str:
        """低功耗状态：awake / doze / sleep（猫娘变猫或长时间无对话都算 sleep）。"""

        moment = time.time() if now is None else float(now)
        if self._cat_sleep:
            return "sleep"
        idle = moment - float(self._last_user_ts or 0.0)
        if idle >= POWER_SLEEP_SECONDS:
            return "sleep"
        if idle >= POWER_DOZE_SECONDS:
            return "doze"
        return "awake"

    def _note_cat_sleep(self, turns: list[Turn]) -> None:
        """从宿主的系统环境提示里判断猫娘是不是「变成猫在睡」。"""

        latest: Turn | None = None
        for turn in turns:
            if turn.role != "system":
                continue
            text = str(turn.text or "")
            if not any(
                key in text
                for key in ("变成猫咪的样子", "变成猫", "把你叫回来", "把你叫醒", "叫回来了")
            ):
                continue
            if latest is None or float(turn.ts or 0) >= float(latest.ts or 0):
                latest = turn
        if latest is None:
            return
        text = str(latest.text or "")
        waking = any(key in text for key in ("把你叫回来", "把你叫醒", "叫回来了"))
        talking_later = any(
            turn.role in (ROLE_USER, ROLE_UNKNOWN)
            and float(turn.ts or 0) > float(latest.ts or 0)
            for turn in turns
        )
        self._cat_sleep = (not waking) and ("睡" in text) and not talking_later

    @timer_interval(id="finalize_tick", seconds=600, auto_start=True)
    async def finalize_tick(self, **_):
        """整理「昨天」这一天的全部产出：标题、备忘录、记忆卡、日记。

        只在 18:00–21:00 的时间窗里动模型（``FINALIZE_WINDOW_HOURS``）：
        - 只处理**昨天**这一天，素材因此固定不变，所有任务共用同一份前缀；
        - 一次心跳内按序把还没做的任务补完，任务级失败自动重试；
        - 整体失败则每 10 分钟重试，当天最多 FINALIZE_MAX_ATTEMPTS 次，
          次日窗口继续；成功则当天不再重复；
        - 上一拍还没跑完时直接跳过，避免重叠烧模型。

        全程静默：不向聊天推系统通知，结果只写插件日志与 ``llm_calls.jsonl``。
        """

        if not self.cfg.finalize_enabled or self.store is None:
            return Ok({})
        # 日包只跑"当前档案"：切到别的角色后，这里处理的是那个角色自己的昨天
        self._sync_archive()
        if self._in_boot_quiet():
            return Ok({"skipped": "just_booted"})
        if not _in_finalize_window():
            return Ok({"skipped": "outside_window"})
        if not self._finalize_lock.acquire(blocking=False):
            return Ok({"skipped": "busy"})
        try:
            return await self._finalize_once()
        finally:
            self._finalize_lock.release()

    async def _finalize_once(self):
        """finalize_tick 的实际工作（已持锁、已过时间窗检查）。"""

        now = time.time()
        today = local_day_key(now)
        yesterday = local_day_key(now - 86400)
        state = self.store.load_state()
        sched = state.get("finalize_schedule") or {}
        saved_sched = dict(sched)

        # 跨天重置调度状态
        if sched.get("date") != today:
            sched = {
                "date": today,
                "attempts": 0,
                "last_attempt_ts": 0.0,
                "succeeded": False,
                "gave_up": False,
            }

        def _save() -> None:
            # 只写 finalize_schedule：日包跑十几分钟，整份写回会把别的定时器
            # 这期间写进去的键（探活结果、备忘录游标、补漏计划）一起回滚。
            nonlocal saved_sched
            self.store.update_state(
                lambda fresh: fresh.__setitem__("finalize_schedule", dict(sched))
            )
            saved_sched = dict(sched)

        if sched.get("succeeded") or sched.get("gave_up"):
            return Ok({})

        # 昨天没有原话、日记与备忘录也都齐了 → 没什么可做
        if not await asyncio.to_thread(self.store.load_turns, yesterday):
            if saved_sched != sched:
                _save()
            return Ok({})
        pending_rebuild = yesterday in {str(x) for x in (state.get("memo_rebuild_pending") or [])}
        if self.store.has_diary(yesterday) and memo_mod.read_tidy_mark(self.store, yesterday) and not pending_rebuild:
            sched["succeeded"] = True
            _save()
            self.logger.info("finalize_tick：{} 的日记与备忘录都已齐，跳过", yesterday)
            return Ok({})

        attempts = int(sched.get("attempts", 0))
        if attempts >= FINALIZE_MAX_ATTEMPTS:
            sched["gave_up"] = True
            _save()
            self.logger.warning(
                "finalize_tick：今天已尝试 {} 次均未成功，当日不再重试，明天继续",
                FINALIZE_MAX_ATTEMPTS,
            )
            return Ok({})

        # 距上次尝试不足重试间隔 → 等下一拍
        if attempts > 0:
            elapsed = now - float(sched.get("last_attempt_ts") or 0)
            if elapsed < FINALIZE_RETRY_SECONDS:
                return Ok({})

        sched["attempts"] = attempts + 1
        sched["last_attempt_ts"] = now
        _save()
        attempt_no = sched["attempts"]

        try:
            pack = await self._run_day_pack(yesterday)
            diary_ok = self.store.has_diary(yesterday)
            still_pending = yesterday in {
                str(x) for x in (self.store.load_state().get("memo_rebuild_pending") or [])
            }
            sched["succeeded"] = diary_ok and not still_pending
            _save()
            self.logger.info(
                "finalize_tick 第 {}/{} 次：日包 {} → {}",
                attempt_no, FINALIZE_MAX_ATTEMPTS, pack.get("status"), pack.get("tasks"),
            )
        except Exception as exc:  # noqa: BLE001 - 失败只记日志，等下一拍重试
            self.logger.warning(
                "finalize_tick 第 {}/{} 次尝试失败：{}",
                attempt_no, FINALIZE_MAX_ATTEMPTS, exc,
            )
        return Ok({})

    @timer_interval(id="memo_tick", seconds=60, auto_start=True)
    async def memo_tick(self, **_):
        """备忘录抓取的心跳：两条触发线共用同一个 60 秒检查。

        - 当天新对话满 ``MEMO_TURN_TRIGGER`` 条；
        - 距**上一次抓取**满 ``cfg.memo_fetch_seconds``（默认 30 分钟）。

        任意一条满足就抓一次；抓完两条线一起归零重新计——按条数抓过之后，30 分钟的
        那一拍不会紧跟着再来一次，而是从这次抓取重新数 30 分钟。
        抓取只抄宿主 system 记录，不调模型。
        """

        if not self.cfg.memo_enabled:
            self.logger.debug("memo_tick：memo_enabled=false，跳过")
            return Ok({})
        if self._in_boot_quiet():
            return Ok({"skipped": "just_booted"})
        now = time.time()
        character = self._sync_archive() or self._current_archive()
        day = local_day_key()
        if day != self._memo_pending_day.get(character):
            self._memo_pending_day[character] = day
            self._memo_pending_turns[character] = 0
        interval = max(60, int(self.cfg.memo_fetch_seconds or MEMO_FETCH_SECONDS))
        due_turns = int(self._memo_pending_turns.get(character) or 0) >= MEMO_TURN_TRIGGER
        due_time = now - float(self._memo_last_fetch_ts.get(character) or 0.0) >= interval
        if not (due_turns or due_time):
            return Ok({})
        memo_result = await self._fetch_memo_once(character)
        self.logger.debug(
            "memo_tick 抓取（{}）：{}",
            "对话满 {} 条".format(MEMO_TURN_TRIGGER) if due_turns else "满 {} 秒".format(interval),
            memo_result,
        )
        return Ok({})

    async def _fetch_memo_once(self, character: str = "") -> dict:
        """读宿主 system 备忘录：当天第一条压成「前情提要」，之后的原文去重后进「当天记录」。

        ``character`` 指定读哪个角色档案的备忘录（空 = 当前档案）；宿主存储与
        档案内的备忘录文件必须来自同一个角色，否则两个角色的前情提要会混进同一份。

        2026-12-23 起改回直接抄宿主 system 记录：
        - 当天**第一次**抓到宿主备忘录 → 由模型压成约 100 字存为【前情提要】，之后不再覆盖；
        - 之后的抓取：宿主那条滚动摘要去掉重复小句后，把新增部分追进【当天记录】
          （见 ``memo.append_host_snapshot``）。对话本身已经存在，不再用对话概括重抄一遍。

        抓一次就把两条触发线一起归零：待抓条数清零、上一次抓取时间记为现在，
        下一批对话 / 下一个 30 分钟重新开始数。
        """

        name = str(character or "").strip() or self._current_archive()
        store = self._store_for(name)
        if store is None or self.user_data_root is None:
            return {"skipped": True, "reason": "not_ready"}
        key = name or "-"
        if key in self._memo_fetch_busy:
            return {"skipped": True, "reason": "busy"}
        self._memo_fetch_busy.add(key)
        try:
            text = await asyncio.to_thread(
                host_store.read_system_memo,
                self.user_data_root,
                name or self.cfg.memory_store_character,
            )
            self._note_memo_fetched(name)
            day = local_day_key()
            existing = memo_mod.read(store, day).strip()
            if not existing:
                if not text:
                    return {"skipped": True, "reason": "no_system_memo"}
                preface = await self._summarize_preface(day, text)
                result = memo_mod.write_preface(store, day, preface)
                self._remember_host_memo(day, text, store=store)
                return {"day": day, **result}
            if not text:
                return {"skipped": True, "reason": "no_system_memo"}
            state = store.load_state()
            previous = str((state.get("memo_host_seen") or {}).get(day) or "")
            result = memo_mod.append_host_snapshot(store, day, text, previous=previous)
            self._remember_host_memo(day, text, store=store)
            return {"day": day, **result}
        finally:
            self._memo_fetch_busy.discard(key)

    def _note_memo_fetched(self, character: str = "") -> None:
        """刚抓过宿主备忘录：条数与时间两条触发线一起归零（只清这个角色）。"""

        name = str(character or "").strip() or self._current_archive()
        self._memo_pending_turns[name] = 0
        self._memo_pending_day[name] = local_day_key()
        self._memo_last_fetch_ts[name] = time.time()

    def _remember_host_memo(
        self, day: str, text: str, *, store: ChronicleStore | None = None
    ) -> None:
        """记下某天最后一次读到的宿主 system 备忘录原文，供下次按小句去重。

        ``store`` 指定写进哪个角色档案的状态（空 = 当前档案）。
        """

        target = store if store is not None else self.store
        if target is None:
            return

        def _apply(fresh: dict) -> None:
            seen = dict(fresh.get("memo_host_seen") or {})
            seen[day] = str(text or "")
            keep_days = sorted(seen)[-5:]
            fresh["memo_host_seen"] = {key: seen[key] for key in keep_days}

        try:
            target.update_state(_apply)
        except Exception as exc:  # noqa: BLE001 - 记不上最多下次多比一遍
            self._warn_throttled("保存宿主备忘录快照失败：{}", exc)

    async def _summarize_preface(self, day: str, text: str) -> str:
        """宿主整段备忘录 → 约 100 字前情提要（纯本地截取，不调用模型）。

        从原文**末尾**往前取约 100 字，再把起点往前退到最近的断句点，取完整的一句区间；
        往前最多找 200 字，找不到断句点才退回尾部硬截。
        """

        target = int(getattr(tasks_mod, "PREFACE_TARGET_CHARS", 100) or 100)
        return _tail_preface_text(text, target)

    def _set_memo_turns_cursor(self, day: str, count: int) -> None:
        """记录某天已经整理进备忘录的轮次数量（只保留最近 5 天）。"""

        if self.store is None:
            return

        def _apply(fresh: dict) -> None:
            cursors = dict(fresh.get("memo_turns_cursor") or {})
            cursors[day] = max(0, int(count))
            keep_days = sorted(cursors)[-5:]
            fresh["memo_turns_cursor"] = {key: cursors[key] for key in keep_days}

        try:
            self.store.update_state(_apply)
        except Exception as exc:  # noqa: BLE001 - 游标记不上最多下次重做，不影响对话
            self._warn_throttled("保存备忘录游标失败：{}", exc)

    async def _generate_memo_from_turns(
        self,
        day: str,
        *,
        material: str = "",
        max_chars: int = 6000,
        max_items: int = 6,
        timeout: float | None = None,
        attempts: int | None = None,
    ) -> dict | None:
        """用当天**新增对话**概括出「当天记录」条目；没模型/没新对话返回 None 或提示。

        只在备忘录已经是新格式（有【前情提要】或【当天记录】标题）时工作——旧格式的
        历史日期保持原样，交给「整理备忘录」去处理。
        ``material`` 传入当天素材包时与标题/卡片/日记共用同一段前缀（缓存命中）。
        """

        if self.store is None:
            return None
        memo_text = memo_mod.read(self.store, day)
        if not memo_mod.has_sections(memo_text):
            return None
        if not self._memo_gen_lock.acquire(blocking=False):
            return {"generated": 0, "reason": "busy"}
        try:
            self._refresh_llm()
            if self.llm_endpoint is None:
                return None
            turns = self._turns_for(day)
            state = self.store.load_state()
            cursors = dict(state.get("memo_turns_cursor") or {})
            cursor = max(0, int(cursors.get(day) or 0))
            new_turns = turns[cursor:]
            if not new_turns:
                return {"generated": 0, "reason": "no_new_turns"}
            _, records = memo_mod.split_sections(memo_text)
            dialogue_parts: list[str] = []
            used_texts: list[str] = []
            total_chars = 0
            scanned = 0
            switch_pending = False
            for turn in new_turns:
                # 备忘录只记主人和猫娘之间真实发生的事：叙白/女儿的耳语、系统提示不算对话。
                # 那些耳语里还嵌着「素材我替你收好了：HH:MM 哥哥：……」的原文引用，
                # 以前没滤，模型会把耳语连同原文一起概括进当天记录（2026-12-23 实测）。
                if turn.role == ROLE_SYSTEM:
                    # 宿主说「你刚才变成猫，现在被叫回来了」→ 紧随其后的那句开场白也要滤掉
                    switch_pending = harvest.is_cat_switch_prompt(turn.text)
                    scanned += 1
                    continue
                if turn.role not in (ROLE_USER, ROLE_ASSISTANT, ROLE_UNKNOWN):
                    switch_pending = False
                    scanned += 1
                    continue
                if switch_pending and turn.role in (ROLE_ASSISTANT, ROLE_UNKNOWN):
                    switch_pending = False
                    scanned += 1
                    continue
                if turn.role == ROLE_USER:
                    switch_pending = False
                elif harvest.is_cat_switch_reply(turn.text):
                    # 没带环境提示时兜底：猫娘自己说「变成猫玩了一会，哥哥你终于回来啦」这类切回前台的话
                    scanned += 1
                    continue
                stamp = time.strftime("%H:%M", time.localtime(turn.ts))
                speaker = turn.display_speaker(
                    master_name=self.cfg.master_name, catgirl_name=self.cfg.catgirl_name
                )
                text = reader_mod.clamp_text(turn.text, 300)
                line = f"{stamp} {speaker}：{text}"
                if dialogue_parts and total_chars + len(line) > max(500, int(max_chars or 6000)):
                    break
                dialogue_parts.append(line)
                used_texts.append(turn.text)
                total_chars += len(line)
                scanned += 1
            if not dialogue_parts:
                # 这批新轮次全是叙白耳语/系统提示：游标记过，免得每拍重扫同一批
                if scanned:
                    self._set_memo_turns_cursor(day, cursor + scanned)
                return {"generated": 0, "reason": "no_new_turns"}
            cleaned, reason, attempts_used = await self._llm_task(
                day=day,
                task=tasks_mod.memo_dialogue_task(
                    day, "\n".join(dialogue_parts), existing=records[-2000:], max_items=max_items
                ),
                material=material,
                label="memo_records",
                timeout=(
                    float(timeout)
                    if timeout is not None
                    else min(float(self.cfg.llm_timeout_seconds), 35.0)
                ),
                temperature=0.3,
                attempts=(
                    int(attempts)
                    if attempts is not None
                    else int(self.cfg.llm_retry_attempts or 3)
                ),
            )
            if not cleaned:
                self.logger.warning("备忘录按对话生成失败：{}（{}）", day, reason)
                return {"generated": 0, "reason": reason or "model_failed", "attempts": attempts_used}
            bare = cleaned.strip().strip("-•· ").strip("。.！! ")
            if bare in ("无", "没有", "无内容"):
                # 模型判断这批没什么值得记：游标记过，不再重扫
                self._set_memo_turns_cursor(day, cursor + scanned)
                return {
                    "generated": 0,
                    "reason": "",
                    "turns": len(dialogue_parts),
                    "attempts": attempts_used,
                }
            entries = tasks_mod.parse_memo(cleaned)
            kept = tasks_mod.filter_memo_echo(entries, used_texts)
            if entries and not kept:
                self.logger.warning(
                    "备忘录按对话生成：模型照抄了对话原文，已丢弃本次结果（{}）", day
                )
                return {"generated": 0, "reason": "echoed_raw", "attempts": attempts_used}
            appended = memo_mod.append_records(self.store, day, kept)
            # 游标按实际扫过的轮次数推进（含被跳过的叙白耳语；照抄被丢弃时不推进，下次重试）
            counted = len(dialogue_parts)
            self._set_memo_turns_cursor(day, cursor + scanned)
            self.logger.info(
                "[xubai] 备忘录按对话生成：{} 新增 {} 条，覆盖 {} 轮对话",
                day, len(appended.get("lines") or []), counted,
            )
            return {
                "generated": len(appended.get("lines") or []),
                "turns": counted,
                "added": bool(appended.get("added")),
                "attempts": attempts_used,
            }
        except Exception as exc:  # noqa: BLE001 - 生成失败交给去重兜底
            self.logger.warning("备忘录按对话生成异常：{}（{}）", day, exc)
            return {"generated": 0, "reason": "exception"}
        finally:
            self._memo_gen_lock.release()

    async def _regenerate_memo_from_dialogue(
        self, day: str, memo_text: str = ""
    ) -> tuple[str | None, str, int]:
        """清空「当天记录」的旧正文，再按分段对话用模型重新概括生成（手动整理走这条）。

        保留【前情提要】；对话按约 4500 字一批送模型，每批输出若干条概括，逐批追加。
        某批失败时已生成的批次保留在备忘录里，返回错误码提示未完成。
        """

        if self.store is None:
            return None, "not_ready", 0
        self._refresh_llm()
        if self.llm_endpoint is None:
            return None, "no_llm", 0
        turns = self._turns_for(day)
        if not turns:
            return None, "no_turns", 0
        existing = memo_mod.read(self.store, day).strip() or str(memo_text or "").strip()
        preface, _old_records = memo_mod.split_sections(existing)
        if not preface and existing:
            # 旧格式没有分区标题：把旧内容整体留作前情提要，不清空它
            preface = existing
        # 先删掉旧的当天记录正文
        memo_mod.write(self.store, day, memo_mod.compose(preface, ""))
        self._set_memo_turns_cursor(day, 0)

        total_items = 0
        total_attempts = 0
        chunks = 0
        max_chunks = 14
        last_reason = ""
        while chunks < max_chunks:
            result = await self._generate_memo_from_turns(
                day,
                material="",
                max_chars=4500,
                max_items=8,
                timeout=45.0,
                attempts=2,
            )
            if result is None:
                last_reason = "model_unavailable"
                break
            total_attempts += int(result.get("attempts") or 0)
            reason = str(result.get("reason") or "")
            if reason == "no_new_turns":
                last_reason = ""
                break
            if reason or not result.get("turns"):
                last_reason = reason or "model_failed"
                break
            chunks += 1
            total_items += int(result.get("generated") or 0)
            last_reason = ""
        else:
            last_reason = "too_many_chunks"

        final = memo_mod.read(self.store, day).strip()
        if chunks == 0 or total_items == 0:
            # 没生成出任何条目：把清空前的原文恢复回去，避免丢内容
            if existing:
                memo_mod.write(self.store, day, existing)
            return None, last_reason or "empty", max(1, total_attempts)
        if last_reason:
            self.logger.warning(
                "备忘录分段重生成未全部完成：{}（已完成 {} 批 / {} 条，原因 {}）",
                day, chunks, total_items, last_reason,
            )
            return final, f"partial:{last_reason}", max(1, total_attempts)
        self.logger.info(
            "备忘录已按对话分段重新生成：{}（{} 批 / {} 条）", day, chunks, total_items
        )
        return final, "", max(1, total_attempts)

    @timer_interval(id="capsule_tick", seconds=3600, auto_start=True)
    async def capsule_tick(self, **_):
        """每小时检查一次到期胶囊；每枚只提醒一次，且默认在设定时刻之后。"""

        # 胶囊是按档案存的：只提醒当前角色自己封的那些
        self._sync_archive()
        result = await asyncio.to_thread(self._notify_due_capsules)
        result["diary_nudge"] = await asyncio.to_thread(self._maybe_nudge_diary)
        return Ok(result)

    def _maybe_nudge_diary(self) -> str:
        """三天没写日记时，让叙白轻轻提醒一次；每天最多一次，不触发她说话。

        默认关闭（``cat_diary_nudge_enabled = false``）：日记写不写由她自己决定，
        不再由插件按「断更天数」催稿。
        """

        if self.store is None:
            return "not_ready"
        if not getattr(self.cfg, "cat_diary_enabled", False):
            return "disabled"
        if not getattr(self.cfg, "cat_diary_nudge_enabled", False):
            return "nudge_disabled"
        today = local_day_key()
        if self._diary_nudge_day == today:
            return "already"
        days = self.store.list_cat_diary_days()
        if today in days:
            return "written"
        if days:
            try:
                last = time.mktime(time.strptime(days[-1], "%Y-%m-%d"))
                gap = int((time.mktime(time.strptime(today, "%Y-%m-%d")) - last) / 86400)
            except ValueError:
                gap = 0
            if gap < 3:
                return "recent"
        self._diary_nudge_day = today
        self._xubai_say(
            f"{self.cfg.master_name}，已经好几天没在日记里见到你了。今天想记一句吗？说「记进日记」就行。",
            level="whisper",
            kind="nudge",
        )
        return "nudged"

    def _notify_due_capsules(self, now: float | None = None) -> dict:
        """把今天已到期、还没提醒过的胶囊递给猫娘（不在聊天里显示）。

        每枚胶囊只提醒一次；提醒成功后把 id 记进 state.json，失败则下次重试。
        """

        if self.store is None:
            return {"notified": 0, "skipped": "not_ready"}
        if not self.cfg.capsule_notify_enabled:
            return {"notified": 0, "skipped": "disabled"}

        moment = float(now) if now is not None else time.time()
        if time.localtime(moment).tm_hour < int(self.cfg.capsule_notify_hour):
            return {"notified": 0, "skipped": "before_hour"}

        today = local_day_key(moment)
        with self._capsule_notify_lock:
            items = capsule_mod.list_all(
                self.store,
                today=today,
                include_text=True,
                include_locked=False,
                limit=200,
            )
            if not items:
                return {"notified": 0, "due": 0}

            with self.store._lock:
                notified = capsule_mod.notified_ids(self.store)
            fresh = capsule_mod.by_time(
                [item for item in items if item["id"] not in notified]
            )
            if not fresh:
                return {"notified": 0, "due": len(items)}

            # 一次只递一枚：先到期、先封存的先开，剩下的留到下一次提醒/下一次开口
            item = fresh[0]
            excerpt = " ".join(str(item.get("text") or "").split())
            if len(excerpt) > 120:
                excerpt = excerpt[:120] + "…"
            left = len(fresh) - 1
            tail = f"（还有 {left} 枚留着下次）" if left else ""
            message = (
                f"{self.cfg.master_name}，有一枚胶囊到期可以开了{tail}：\n"
                f"- {item['author_name']} 在 {item['created_day']} 封存，"
                f"解锁日 {item['unlock_day']}：{excerpt}（id={item['id']}）\n"
                f"想看正文就说「{self._spirit_name()} 打开时间胶囊」。"
            )
            if not self._xubai_say(message, level="whisper", kind="capsule"):
                return {"notified": 0, "due": len(items)}

            merged = list(notified)
            if item["id"] not in merged:
                merged.append(item["id"])
            capsule_mod.save_notified_ids(self.store, merged)
            self.logger.info(
                "时间胶囊到期提醒：本次 1 枚（{}），剩余 {} 枚待下次",
                item["id"], len(fresh) - 1,
            )
            return {
                "notified": 1,
                "due": len(items),
                "remaining": len(fresh) - 1,
                "id": item["id"],
            }

    def _config_schema_fields(self) -> list[dict[str, Any]]:
        """从 ``config.schema.json`` 抽出 ``[chronicle]`` 段的字段元信息。

        浏览页的「插件配置」弹窗直接照这份 schema 渲染表单，
        与宿主配置页共用同一份定义，避免两边字段漂移。
        """

        path = Path(__file__).resolve().parent / "config.schema.json"
        try:
            stamp = path.stat().st_mtime_ns
        except OSError:
            stamp = -1
        cached = self._schema_fields_cache
        if cached is not None and cached[0] == stamp:
            return [dict(item) for item in cached[1]]
        try:
            raw = json.loads(path.read_text(encoding="utf-8"))
        except (OSError, ValueError) as exc:  # noqa: BLE001 - schema 读不到就退回空列表
            self.logger.warning("读取配置 schema 失败：{}", exc)
            return []
        properties = raw.get("properties") if isinstance(raw, dict) else None
        section = properties.get("chronicle") if isinstance(properties, dict) else None
        section_props = section.get("properties") if isinstance(section, dict) else None
        if not isinstance(section_props, dict):
            return []
        fields: list[dict[str, Any]] = []
        for key, spec in section_props.items():
            if not isinstance(spec, dict):
                continue
            item: dict[str, Any] = {
                "key": key,
                "type": spec.get("type") or "string",
                "title": spec.get("title") or key,
                "description": spec.get("description") or "",
            }
            for extra in ("enum", "minimum", "maximum", "default"):
                if extra in spec:
                    item[extra] = spec[extra]
            if spec.get("writeOnly"):
                item["write_only"] = True
            if item["type"] == "array":
                items = spec.get("items") if isinstance(spec.get("items"), dict) else {}
                item["item_type"] = items.get("type") or "string"
            fields.append(item)
        self._schema_fields_cache = (stamp, fields)
        return [dict(item) for item in fields]


    async def _tidy_memo_content(
        self, day: str, memo_text: str
    ) -> tuple[str | None, str, int, dict]:
        """调用模型整理备忘录正文，顺带要章节标题与记忆卡。

        返回 ``(整理后的文本或 None, 错误码, 尝试次数, 分段结果)``；错误码为空表示成功。
        模型只给了备忘录（没有分段标记）时，``分段结果`` 里只有备忘录，行为与旧版一致。
        """

        daily_min = max(0, int(getattr(self.cfg, "cards_daily_min", 1) or 1))
        daily_max = max(1, int(getattr(self.cfg, "cards_daily_max", 2) or 2))
        if daily_max < daily_min:
            daily_max = daily_min
        # 新格式备忘录：【前情提要】原样不动，只把「当天记录」交给模型整理
        preface, records = memo_mod.split_sections(memo_text)
        target = records if (preface and records) else memo_text
        task = (
            f"任务：整理 {day} 的备忘录（只合并重复、把语句理顺，不要大改）。请输出三段内容，用【】标记分段，不要输出其他解释。\n"
            "第一段【备忘录】：只合并内容重复或语义相同的条目，只保留信息最完整的一条；"
            "去掉重复的句子、口头禅和语气词；保留原来的说法、称呼和专名，"
            "只在原句上理顺、补全成通顺的句子，不要大改；"
            "不要改写事实、不要换人称重写、不要删减有效信息、不要补充没写过的内容；"
            "每条单独一行并以「- 」开头。\n"
            "第二段【章节标题】：一行、8~16 字，能看出那天最特别的事；"
            "不要用「整理」「总结」「本文」这类词。\n"
            f"第三段【记忆卡】：{daily_min}~{daily_max} 张（最多 {daily_max} 张，只挑这一天里"
            "最值得单独记住的事，不要为了凑数硬写），每张以「- 标题：」开头，后面跟四行"
            "（时间 / 地点 / 发生了什么 / 标签）；标题 4~20 字且要带区分信息；"
            "地点只写备忘录里明确出现的地点，没有就留空，不要编造；"
            "发生了什么 60~150 字，写清何时、何地、发生了什么、结果如何，不抒情、不加比喻；"
            "标签 1~3 个短词。没有值得单独记住的事就整段不输出。\n\n"
            f"原始备忘录（前情提要已另存，不用输出）：\n{target}"
        )
        # 手动整理是入口内的短任务，不塞整份当天素材：
        # 只带当前备忘录 + 同一写作规范；长备忘录模型可能要 1 分钟以上，单次放宽到 90s，
        # 最多试 2 次（入口超时已放到 600s，留足余量）
        alive, probe_reason = await self._ensure_model_alive()
        if not alive:
            return None, f"model_unhealthy:{probe_reason}", 0, []
        cleaned, reason, attempts_used = await self._llm_task(
            day=day,
            task=task,
            material="",
            label="memo_tidy",
            timeout=min(float(self.cfg.llm_timeout_seconds), 90.0),
            temperature=0.3,
            attempts=min(int(self.cfg.llm_retry_attempts or 3), 2),
        )
        if not cleaned:
            return None, reason or "model_failed", attempts_used, {}
        cleaned = cleaned.strip()
        if cleaned.startswith("```"):
            cleaned = re.sub(r"^```[a-zA-Z]*\s*", "", cleaned)
            cleaned = re.sub(r"\s*```$", "", cleaned).strip()
        if not cleaned:
            return None, "empty", attempts_used, {}
        sections = memories_mod.parse_sections(cleaned)
        memo_out = str(sections.get("memo") or "").strip()
        if not memo_out:
            return None, "empty", attempts_used, {}
        if _text_overlap(target, memo_out) < MEMO_MIN_OVERLAP:
            self.logger.warning("整理结果与原备忘录差异过大，已放弃写回：{}", day)
            return None, "too_different", attempts_used, {}
        if preface:
            # 【前情提要】是当天第一条快照，整理只动「当天记录」，前情提要原样保留。
            memo_out = memo_mod.compose(preface, memo_out)
        return memo_out, "", attempts_used, sections

    def _memo_branch_active(self, day: str = "", memo_text: str = "") -> bool:
        """当天素材分支是否走备忘录（memor/auto 且备忘录够用）。

        transcript 分支（或备忘录缺失/过短被兜底切走）下，标题/记忆卡由日包从对话生成；
        备忘录整理只负责整理备忘录，不再顺带补卡或写标题，避免同一天出现两套来源。
        """

        if not day:
            source = str(getattr(self.cfg, "diary_source", "memor") or "memor").lower()
            return source in ("memor", "auto")
        branch, _reason = self._memo_branch_decision(day, memo_text)
        return branch == "memor"

    def _save_memory_cards(
        self, day: str, sections: dict, memo_text: str, *, max_cards: int = 3
    ) -> int:
        """把模型给的记忆卡落进 JSONL；不合格的卡在 memories 里已被过滤。"""

        if not sections or not sections.get("cards"):
            return 0
        path = memories_mod.path_for(self._archive_root())
        data = memories_mod.load(path)
        cards = memories_mod.cards_from_sections(
            day,
            sections,
            memo=memo_text,
            source_kind="chapter",
            existing=data["cards"],
            max_cards=max(1, int(max_cards or 3)),
        )
        for card in cards:
            memories_mod.save_card(path, card)
        if sections.get("title"):
            memories_mod.save_title_suggestion(path, day, sections["title"])
        return len(cards)

    @staticmethod
    def _compress_to_jpeg_data_url(path: Path, max_side: int = 1920, quality: int = 85) -> str:
        """用 Pillow 把图片转成 JPEG data URL（最长边 max_side）；失败返回空串。"""

        try:
            from PIL import Image  # type: ignore
        except Exception:
            return ""
        try:
            with Image.open(path) as img:
                # EXIF 方向
                try:
                    from PIL import ImageOps  # type: ignore
                    img = ImageOps.exif_transpose(img)
                except Exception:
                    pass
                # 缩放到最长边 max_side
                w, h = img.size
                scale = min(1.0, max_side / max(w, h))
                if scale < 1.0:
                    img = img.resize((int(w * scale), int(h * scale)))
                # RGBA → RGB 白底
                if img.mode in ("RGBA", "P", "LA"):
                    img = img.convert("RGB")
                buf = io.BytesIO()
                img.save(buf, format="JPEG", quality=quality, optimize=True)
                raw = buf.getvalue()
        except Exception:
            return ""
        if not raw:
            return ""
        encoded = base64.b64encode(raw).decode("ascii")
        return f"data:image/jpeg;base64,{encoded}"


    def _cat_diary_overview(self, cap: int) -> dict:
        """猫娘日记总览的实际读取（在线程里跑，避免阻塞事件循环）。"""

        items: list[dict] = []
        hidden_private = 0
        visible_days = 0
        readable_private = bool(self.cfg.cat_diary_private_readable)
        if self.cfg.cat_diary_enabled:
            for day in reversed(self.store.list_cat_diary_days()):
                entries = self.store.cat_diary_entries(day)
                if not entries:
                    continue
                visible = self.store.visible_entries(
                    entries, include_private=readable_private
                )
                if not visible:
                    hidden_private += 1
                    continue
                visible_days += 1
                if len(items) >= cap:
                    # 已经够返回条数：后面只统计总数，不再渲染 Markdown / 拼条目
                    continue
                items.append(
                    {
                        "date": day,
                        "count": len(visible),
                        "chars": sum(len(entry.get("text") or "") for entry in visible),
                        "private": all(
                            self.store.is_private_entry(entry) for entry in visible
                        ),
                        "entries": visible,
                        "markdown": self.store.cat_diary_markdown(
                            day, include_private=readable_private
                        ),
                    }
                )
        return {
            "count": visible_days,
            "truncated": visible_days > len(items),
            "hidden_private": hidden_private,
            "items": items,
        }


    def _search_chat_payload(
        self, text: str, size: int, day_span: int, per_day_cap: int, skip_meta: bool
    ) -> dict:
        """对话检索的实际读取（在线程里跑，避免阻塞事件循环）。"""

        # 用生成器：猫娘只召回几条时（per_day_cap>0）能提前停止，不必解析全部历史；
        # 浏览页（per_day_cap==0）需要扫完整个窗口，balance_days 会让它在旧日期之间轮转。
        pairs = ((day, self._turns_for(day)) for day in self._recent_days(day_span))
        results = reader_mod.search_turns(
            pairs,
            text,
            limit=size,
            master_name=self.cfg.master_name,
            catgirl_name=self.cfg.catgirl_name,
            snippet_limit=self.cfg.search_snippet_limit,
            max_per_day=per_day_cap,
            skip_meta=skip_meta,
            balance_days=per_day_cap <= 0,
        )
        return {
            "query": text,
            "count": len(results),
            "days_searched": day_span,
            "impressions": reader_mod.day_impressions(results),
            "results": results,
        }

    # ── 拾光 · 对话目录悬浮窗 ────────────────────────────────────────

    def _catalog_open(self, initial_query: str = "") -> tuple[bool, str]:
        """按需启动拾光悬浮窗（交给公共的 neko_window_host 宿主进程去画）。

        插件 worker 的 tkinter 是残缺的（缺 tkinter.font / Tcl 脚本库），
        所以窗口不能在本进程里建；这里只负责把数据接口暴露出去。
        """

        if not self.cfg.catalog_enabled:
            return False, "catalog_disabled"
        with self._catalog_lock:
            host = self._catalog_host
            if host is not None and host.is_alive():
                if initial_query:
                    host.send({"cmd": "show", "query": str(initial_query)})
                return True, ""
            if host is not None:
                try:
                    host.stop()
                except Exception:  # noqa: BLE001 - 旧宿主收尾失败不影响重启
                    pass
            host = self._build_catalog_host()
            self._catalog_host = host
            started = host.start()
            if not started:
                reason = host.last_error or "window_host_failed"
                self._catalog_host = None
                self._warn_throttled("拾光窗口启动失败：{}", reason)
                return False, reason
            if initial_query:
                host.send({"cmd": "show", "query": str(initial_query)})
            return True, ""

    def _build_catalog_host(self):
        """构造公共宿主：优先用插件自带的 vendor 副本，开发期再退到 shared。"""

        from dataclasses import asdict
        from pathlib import Path

        plugin_dir = Path(__file__).resolve().parent
        WindowHost, pkg_root = _load_window_host(plugin_dir)
        self.logger.info("拾光宿主公共包：{}", pkg_root)

        try:
            cfg_payload = asdict(self.cfg)
        except Exception:  # noqa: BLE001 - 配置不是 dataclass 时退回 __dict__
            cfg_payload = dict(getattr(self.cfg, "__dict__", {}) or {})
        store_root = ""
        try:
            store_root = str(self.store.root) if self.store is not None else ""
        except Exception:  # noqa: BLE001
            store_root = ""

        return WindowHost(
            plugin_id=PLUGIN_ID,
            plugin_dir=plugin_dir,
            app_module="window_host_app",
            handlers={
                "catalog_search": self.catalog_search,
                "catalog_day": self.catalog_day,
                "catalog_days": self.catalog_days,
                "catalog_get_history": self.catalog_get_history,
                "catalog_send_text": self.catalog_send_text,
            },
            fields={
                "cfg": cfg_payload,
                "store": {"root": store_root},
            },
            logger=self.logger,
            log_path=plugin_dir / "window_host.log",
            python_hint=_window_python_hint(plugin_dir),
        )

    def _close_catalog_window(self) -> None:
        with self._catalog_lock:
            host = self._catalog_host
            self._catalog_host = None
        if host is not None:
            try:
                host.stop()
            except Exception as exc:  # noqa: BLE001 - 关闭失败不影响插件
                self._warn_throttled("关闭拾光窗口失败：{}", exc)

    def _catalog_command_hit(self, turns: list[Turn]) -> tuple[str, str] | None:
        """找本批轮次里的拾光命令，返回 ``(去重键, 搜索词)``。

        只认 ``#拾光``、「打开拾光」、「叙白打开拾光」三种写法（见 ``catalog.parse_command``）。
        """

        command = self.cfg.catalog_command or "#拾光"
        spirit = getattr(self.cfg, "spirit_name", "") or catalog_mod.DEFAULT_SPIRIT_NAME
        for turn in turns:
            if turn.role != ROLE_USER:
                continue
            rest = catalog_mod.parse_command(turn.text, command, spirit)
            if rest is not None:
                return f"{getattr(turn, 'ts', '')}|{rest}", rest
        return None

    def _catalog_command_query(self, turns: list[Turn]) -> str | None:
        """从本轮消息里找 ``#拾光``；不匹配返回 None（含空搜索词的命令）。"""

        hit = self._catalog_command_hit(turns)
        return hit[1] if hit else None

    def _catalog_notice(self, text: str) -> None:
        """给主人一句不打断的提示：只在 ``#拾光`` 没能打开窗口时用。"""

        now = time.time()
        if now - self._catalog_notice_at < 30:
            return
        self._catalog_notice_at = now
        try:
            self._push_message_compat(
                source=PLUGIN_ID,
                visibility=["chat"],
                ai_behavior="read",
                parts=[{"type": "text", "text": text}],
                priority=4,
                metadata={"context_type": "conversation_catalog_notice"},
            )
        except Exception as exc:  # noqa: BLE001 - 提示失败不影响对话
            self._warn_throttled("拾光提示发送失败：{}", exc)

    def _open_catalog_async(self, query: str) -> None:
        """后台打开窗口；失败时退回「文本拾光」，主人和猫娘都不至于干等。"""

        opened, reason = self._catalog_open(query)
        if opened:
            return
        if _python_needs_install(reason):
            # 缺 Python 这一类失败：弹一次系统对话框，点「是」直接用默认浏览器打开下载页。
            self._prompt_python_install()
        self._catalog_text_fallback(query)
        self._catalog_notice(f"拾光窗口没能打开（{_catalog_reason_text(reason)}），先按文字翻了一遍。")

    def _prompt_python_install(self) -> None:
        """问一次要不要下载 Python（Windows 原生对话框）；点了「是」就打开下载页。"""

        now = time.time()
        if now - self._python_prompt_at < PYTHON_PROMPT_COOLDOWN:
            return
        self._python_prompt_at = now
        if not _ask_install_python():
            return
        try:
            import webbrowser

            webbrowser.open(PYTHON_DOWNLOAD_URL)
        except Exception as exc:  # noqa: BLE001 - 打不开浏览器就只留聊天提示
            self._warn_throttled("打开 Python 下载页失败：{}", exc)

    def _catalog_text_fallback(self, query: str) -> None:
        """没有 Tk 时的拾光：叙白自己把命中的几段翻出来递给她。"""

        keyword = str(query or "").strip()
        if not keyword or self.store is None:
            return
        try:
            payload = self._search_chat_payload(
                keyword, 6, self.cfg.search_default_days, 2, True
            )
        except Exception as exc:  # noqa: BLE001 - 兜底失败不打扰对话
            self._warn_throttled("拾光文本兜底失败：{}", exc)
            return
        hits = payload.get("results") or []
        if not hits:
            self._xubai_say(self._xubai_empty(), level="whisper", kind="empty")
            return
        lines = [
            f"- {hit.get('date', '')} 第 {hit.get('index', '')} 条 {hit.get('speaker', '')}："
            f"{str(hit.get('text') or hit.get('snippet') or '')[:40]}"
            for hit in hits[:3]
        ]
        self._xubai_say(
            f"窗口没打开，我先按文字翻了「{keyword}」，找到 {len(hits)} 条：\n" + "\n".join(lines),
            level="whisper",
            kind="fuzzy",
        )

    def _open_catalog_soon(self) -> None:
        """配置页刚把拾光打开时，后台拉起窗口，不阻塞保存请求。

        没有事件循环（单元测试、或同步调用）时不开窗，保持可测且不弹窗。
        """

        try:
            asyncio.get_running_loop()
        except RuntimeError:
            return

        def work() -> None:
            opened, reason = self._catalog_open("")
            if not opened:
                self._warn_throttled("拾光窗口自动启动失败：{}", reason)

        threading.Thread(
            target=work, daemon=True, name="neko-catalog-autostart"
        ).start()

    async def _catalog_watch_loop(self) -> None:
        """配置开启时用轻量轮询接住 ``#拾光``。

        部分宿主不会把用户输入派发到 ``@message(source="chat")``，补录又要等 60 秒；
        这里只在拾光开启时读几条总线条目，命中命令就开窗。关掉配置后任务被取消。
        """

        while True:
            try:
                await asyncio.sleep(CATALOG_WATCH_SECONDS)
                if not self.cfg.catalog_enabled:
                    continue
                bus = getattr(self.ctx, "bus", None)
                memory = getattr(bus, "memory", None) if bus is not None else None
                getter = getattr(memory, "get", None)
                if not callable(getter):
                    continue
                records, error = await self._read_bus(
                    getter,
                    [
                        {"bucket_id": "default", "limit": 8, "timeout": 0.5},
                        {"bucket_id": "default", "limit": 8},
                        {},
                    ],
                )
                if error or not records:
                    continue
                turns = harvest.turns_from_records(records, source="bus.memory")
                turns = harvest.resolve_roles(
                    turns,
                    master_name=self.cfg.master_name,
                    catgirl_name=self.cfg.catgirl_name,
                )
                self._maybe_open_catalog(turns)
            except asyncio.CancelledError:
                return
            except Exception as exc:  # noqa: BLE001 - 监听失败不能拖垮插件
                self._warn_throttled("拾光命令监听失败：{}", exc)
                await asyncio.sleep(10)

    def _sync_catalog_watch(self) -> None:
        """按配置开关启停命令轮询；关闭时不保留任何后台任务。"""

        enabled = bool(self.cfg.catalog_enabled)
        task = getattr(self, "_catalog_watch_task", None)
        running = task is not None and not task.done()
        if enabled and not running:
            try:
                loop = asyncio.get_running_loop()
            except RuntimeError:  # 没有运行中的事件循环（同步调用或测试）
                self._catalog_watch_task = None
                return
            self._catalog_watch_task = loop.create_task(self._catalog_watch_loop())
        elif not enabled and running:
            task.cancel()
            self._catalog_watch_task = None

    def _maybe_open_catalog(self, turns: list[Turn]) -> dict | None:
        hit = self._catalog_command_hit(turns)
        if hit is None:
            return None
        key, query = hit
        # 补录每轮都会把同一条命令再读一遍，用去重键避免反复开窗/刷提示。
        if key == self._catalog_last_command:
            return None
        self._catalog_last_command = key
        if not self.cfg.catalog_enabled:
            self._catalog_notice(
                "拾光还没开启：在插件设置里打开「拾光 · 对话目录」，再输入 #拾光。"
            )
            return None
        # 不在聊天消息回调里等 Tk 初始化；开窗慢也不拖住宿主对话。
        threading.Thread(
            target=self._open_catalog_async,
            args=(query,),
            daemon=True,
            name="neko-catalog-open",
        ).start()
        return {"requested": True, "query": query}

    def catalog_days(self, limit: int = 40) -> list[dict]:
        """拾光日期目录：最近若干天（在 Tk 的搜索线程里调用）。"""

        if self.store is None:
            return []
        limit = max(1, min(int(limit or 40), 120))
        with self._catalog_data_lock:
            available = self.store.list_raw_days()
            days = list(reversed(available[-limit:]))
            rows: list[dict] = []
            for day in days:
                turns = self._turns_for(day)
                if not turns:
                    continue
                rows.append(
                    {
                        "date": day,
                        "turns": len(turns),
                        "first_time": turns[0].clock,
                        "last_time": turns[-1].clock,
                        "first_text": " ".join(turns[0].text.split())[:80],
                    }
                )
            return rows

    def catalog_search(
        self,
        query: str,
        limit: int = 40,
        *,
        day: str = "",
        speaker: str = "",
    ) -> list[dict]:
        """跨日期搜索对话原文，返回带完整正文的命中。

        ``day`` 只搜一天；``speaker`` 为 ``user`` / ``assistant`` 时按说话人过滤。
        为了低压力，默认只回看 ``catalog_max_scan_days`` 天。
        """

        if self.store is None:
            return []
        needle = str(query or "").strip()
        if not needle:
            return []
        limit = max(1, min(int(limit or 40), 100))
        day_filter = str(day or "").strip()
        speaker_filter = str(speaker or "").strip().lower()
        if speaker_filter not in ("user", "assistant"):
            speaker_filter = ""
        with self._catalog_data_lock:
            available = self.store.list_raw_days()
            if day_filter:
                if day_filter not in available:
                    return []
                days = [day_filter]
            else:
                max_days = int(self.cfg.catalog_max_scan_days or 0)
                days = list(reversed(available[-max_days:])) if max_days > 0 else list(reversed(available))
            fetch_limit = min(200, limit * 4) if speaker_filter else limit
            # 用生成器让 search_turns 凑够候选就停止，避免每次搜索都解析全部历史。
            pairs = ((item, self._turns_for(item)) for item in days)
            hits = reader_mod.search_turns(
                pairs,
                needle,
                limit=fetch_limit,
                master_name=self.cfg.master_name,
                catgirl_name=self.cfg.catgirl_name,
                snippet_limit=self.cfg.search_snippet_limit,
                max_per_day=0,
                skip_meta=False,
            )
            enriched: list[dict] = []
            for hit in hits:
                hit_day = str(hit.get("date") or "")
                try:
                    index = int(hit.get("index") or 0) - 1
                except (TypeError, ValueError):
                    index = -1
                turns = self._turns_for(hit_day) if hit_day else []
                if not (0 <= index < len(turns)):
                    continue
                turn = turns[index]
                if speaker_filter and turn.role != speaker_filter:
                    continue
                hit["text"] = turn.text
                hit["time"] = turn.clock
                hit["role"] = turn.role
                hit["speaker"] = turn.display_speaker(
                    master_name=self.cfg.master_name,
                    catgirl_name=self.cfg.catgirl_name,
                )
                enriched.append(hit)
                if len(enriched) >= limit:
                    break
            return enriched

    def catalog_scene(self, day: str, index: int, *, pad: int = 3) -> list[dict]:
        """选中某条所在的场景（时间间隔切分），供“选中整段”使用。"""

        if self.store is None:
            return []
        with self._catalog_data_lock:
            turns = self._turns_for(day)
            if not turns:
                return []
            total = len(turns)
            try:
                target = max(1, min(int(index or 1), total))
            except (TypeError, ValueError):
                target = 1
            gap = float(self.cfg.scene_gap_minutes or 0) * 60.0
            scenes = screening_mod.build_scenes(turns, gap)
            start = max(1, target - pad)
            end = min(total, target + pad)
            for scene in scenes:
                if int(scene.get("start_index") or 0) <= target <= int(scene.get("end_index") or 0):
                    start = max(1, int(scene.get("start_index") or 1))
                    end = min(total, int(scene.get("end_index") or total))
                    break
            if end - start > 300:
                end = start + 300
            rows: list[dict] = []
            for number, turn in numbered_turns(turns):
                if start <= number <= end:
                    rows.append(
                        {
                            "date": day,
                            "index": number,
                            "time": turn.clock,
                            "role": turn.role,
                            "speaker": turn.display_speaker(
                                master_name=self.cfg.master_name,
                                catgirl_name=self.cfg.catgirl_name,
                            ),
                            "text": turn.text,
                        }
                    )
            return rows

    def catalog_day(self, day: str) -> list[dict]:
        """某一天的全部对话行，供拾光日期目录下钻。"""

        if self.store is None:
            return []
        with self._catalog_data_lock:
            turns = self._turns_for(day)
            rows = [
                {
                    "date": day,
                    "index": index,
                    "time": turn.clock,
                    "role": turn.role,
                    "speaker": turn.display_speaker(
                        master_name=self.cfg.master_name,
                        catgirl_name=self.cfg.catgirl_name,
                    ),
                    "text": turn.text,
                }
                for index, turn in numbered_turns(turns)
            ]
            return rows[:800]

    def catalog_send_text(self, text: str, *, respond: bool = False) -> dict:
        """把拾光选中的内容送进宿主聊天（默认不打断猫娘）。"""

        if not self.cfg.catalog_enabled:
            return {"ok": False, "message": "拾光未开启"}
        body = str(text or "").strip()
        if not body:
            return {"ok": False, "message": "没有可送入的内容"}
        try:
            receipt = self._push_message_compat(
                source=PLUGIN_ID,
                visibility=["chat"],
                ai_behavior="respond" if respond else "read",
                parts=[{"type": "text", "text": body}],
                priority=4,
                metadata={"context_type": "conversation_catalog_quote"},
            )
            if isinstance(receipt, dict) and not receipt.get("submitted", False):
                reason = str(receipt.get("reason") or "delivery_rejected")
                return {"ok": False, "message": f"送入失败：{reason}"}
            try:
                self._catalog_append_history(body, respond)
            except Exception as exc:  # noqa: BLE001 - 历史失败不影响送入
                self._warn_throttled("拾光保存送入历史失败：{}", exc)
            return {
                "ok": True,
                "message": "已送入对话，等她回应" if respond else "已送入对话（不会打断她）",
            }
        except Exception as exc:  # noqa: BLE001 - 送入失败只反馈到窗口
            self._warn_throttled("拾光送入对话失败：{}", exc)
            return {"ok": False, "message": f"送入失败：{exc}"}

    def _catalog_history_path(self) -> Any:
        return self.store.root / "catalog_history.json" if self.store is not None else None

    def _catalog_append_history(self, text: str, respond: bool) -> None:
        path = self._catalog_history_path()
        if path is None:
            return
        with self._catalog_data_lock:
            try:
                items = json.loads(path.read_text(encoding="utf-8"))
                if not isinstance(items, list):
                    items = []
            except Exception:  # noqa: BLE001
                items = []
            items.append(
                {
                    "at": round(time.time(), 3),
                    "text": str(text or "")[:3000],
                    "respond": bool(respond),
                }
            )
            cap = max(5, int(self.cfg.catalog_history_limit or 20))
            items = items[-cap:]
            try:
                path.write_text(
                    json.dumps(items, ensure_ascii=False, indent=2),
                    encoding="utf-8",
                )
            except Exception:  # noqa: BLE001
                pass

    def catalog_get_history(self, limit: int = 20) -> list[dict]:
        path = self._catalog_history_path()
        if path is None:
            return []
        with self._catalog_data_lock:
            try:
                items = json.loads(path.read_text(encoding="utf-8"))
            except Exception:  # noqa: BLE001
                items = []
            if not isinstance(items, list):
                return []
            return [item for item in items if isinstance(item, dict)][-max(1, int(limit or 20)):]


    # ── LLM 工具（让猫娘自己也能翻日记） ────────────────────────────

    @llm_tool(
        name="chronicle",
        description=chronicle_tool_description(),
        parameters=CHRONICLE_TOOL_PARAMS,
    )
    async def tool_chronicle(
        self, *, action: str = "", date: str = "", text: str = "", index: int = 0
    ) -> dict:
        """唯一的 LLM 工具：记录这次调用，再按 action 分发。"""
        started = time.perf_counter()
        act = str(action or "").strip().lower()
        args: dict[str, Any] = {"action": act, "date": date, "index": index}
        # 查找类动作把查询词留一段摘要，方便回看「当时在找什么」；写日记/胶囊的正文仍不落盘。
        if text and act in ("look", "memory_card"):
            args["query"] = text
        token = _AUDIT_CTX.set({"source": "llm", "action": act})
        try:
            result = await self._run_chronicle_action(act, date, text, index)
        except Exception as exc:  # noqa: BLE001 - 记录后照常抛给宿主
            self._record_tool_call(
                entry=act or "unknown",
                source="llm",
                ok=False,
                started=started,
                args=args,
                error=str(exc),
            )
            raise
        finally:
            _AUDIT_CTX.reset(token)
        failed = isinstance(result, dict) and bool(result.get("is_error"))
        if not failed:
            try:
                self._note_l1_delivery(act, date, text, index, result)
            except Exception:  # noqa: BLE001 - 判重登记失败不影响工具结果
                pass
        self._record_tool_call(
            entry=act or "unknown",
            source="llm",
            ok=not failed,
            started=started,
            args=args,
            error=str(result.get("error", "")) if failed else "",
            result=result,
        )
        return result

    #: 1 档（叙白模式）下仍允许猫娘自己调的动作：
    #: 写日记、封胶囊是她自己的表达；其余读类/拿照片动作全归叙白直出，工具里直接拒绝。
    CATGIRL_OWN_ACTIONS = ("write_diary", "write_capsule")

    async def _run_chronicle_action(
        self, act: str, date: str, text: str, index: int
    ) -> dict:
        if self._spirit_tier() == 1 and act not in self.CATGIRL_OWN_ACTIONS:
            return {
                "spoken": (
                    f"这件事由{self._spirit_name()}自己开口（当前是一档），"
                    f"你不用调用本工具，照常和{self.cfg.master_name}聊就行。"
                ),
                "delegated_to_spirit": True,
                "found": False,
            }
        if act == "look":
            return await self.tool_look(text=text, date=date)
        if act == "read_diary":
            return await self.tool_read_diary(date=date)
        if act == "write_diary":
            return await self.tool_cat_write_diary(text=text, date=date)
        if act == "write_capsule":
            return await self.tool_write_capsule(text=text, unlock_date=date)
        if act == "memory_card":
            return await self.tool_memory_card(text=text, index=index)
        if act == "send_image":
            return await self.tool_send_image(date=date, index=index)
        if act == "read_capsule":
            # 带了 index 说明主人要的是「第 N 条原文」，胶囊没有序号，直接转成取原文。
            if index:
                payload = await self.tool_get_turn(index=index, date=date)
                if isinstance(payload, dict) and not payload.get("is_error"):
                    payload.setdefault("note", "这是对话原文的第 N 条（胶囊没有序号）")
                return payload
            # 不带日期 = 列出全部胶囊；带日期 = 打开那天到期的胶囊
            if not str(date or "").strip():
                return await self.tool_list_capsules()
            return await self.tool_read_capsule(date=date)
        if act == "get_turn":
            if not index:
                return {
                    "output": {"reason": "index 不能为空"},
                    "is_error": True,
                    "error": "BAD_INDEX",
                }
            return await self.tool_get_turn(index=index, date=date)
        return {
            "output": {
                "reason": (
                    "action 只能是 look/read_diary/write_diary/write_capsule/"
                    "read_capsule/get_turn/memory_card"
                )
            },
            "is_error": True,
            "error": "BAD_ACTION",
        }

    # ── 记忆卡：序号 / 名称模糊调用 ──────────────────────────────────

    def _load_memory_cards(self) -> list[dict]:
        if self.data_root is None:
            return []
        return list(
            memories_mod.load(memories_mod.path_for(self._archive_root())).get("cards") or []
        )

    async def tool_send_image(self, *, date: str = "", index: int = 0) -> dict:
        """L1 工具动作：把某天第 index 张照片发到聊天里给主人看。"""

        if self.store is None:
            return {"output": {"reason": "插件尚未初始化完成"}, "is_error": True, "error": "NOT_READY"}
        day = self._normalize_day(date) or local_day_key()
        items = self._image_items(day)
        pos = int(index or 0) or 1
        if not items or pos < 1 or pos > len(items):
            spoken = f"{day} 那天没存照片呢。" if not items else (
                f"{day} 一共只有 {len(items)} 张照片，没有第 {pos} 张。"
            )
            return {"spoken": spoken, "found": False, "day": day, "date": day,
                    "index": pos, "total": len(items)}
        item = items[pos - 1]
        path = self._image_file(day, str(item.get("filename") or ""))
        if path is None:
            return {"spoken": self._xubai_empty(), "found": False, "day": day, "date": day,
                    "index": pos, "total": len(items)}
        if self._l0_was_delivered("photo", day, pos) or self._l1_was_delivered(f"photo:{day}:{pos}"):
            return {
                "spoken": f"{day} 的第 {pos} 张照片已经在聊天里了。",
                "found": True,
                "already_given": True,
                "day": day,
                "date": day,
                "index": pos,
                "total": len(items),
            }
        note = str(item.get("memory") or "")
        sent = self._emit_photo(day, pos, len(items), path, note=note, speak=False)
        return {
            "spoken": f"{day} 的第 {pos} 张照片已经发到聊天里了（共 {len(items)} 张）。",
            "found": True,
            "day": day,
            "date": day,
            "index": pos,
            "total": len(items),
            "filename": str(item.get("filename") or ""),
            "image_sent": sent,
        }

    async def tool_memory_card(self, *, text: str = "", index: int = 0) -> dict:
        """按序号或名称（模糊）翻出一张记忆卡，用可以直接念的 spoken 交回。"""

        if self.store is None:
            return {"output": {"reason": "插件尚未初始化完成"}, "is_error": True, "error": "NOT_READY"}
        query = str(text or "").strip()
        if index:
            query = str(int(index))
        if not query:
            return {
                "output": {"reason": "index（记忆卡序号）或 text（记忆卡名称/关键词）至少填一个"},
                "is_error": True,
                "error": "EMPTY_QUERY",
            }
        try:
            cards = await asyncio.to_thread(self._load_memory_cards)
            resolved = memories_mod.resolve_card(cards, query)
        except Exception as exc:  # noqa: BLE001 - 翻不到就说一声，不把异常丢给宿主
            self._warn_throttled("记忆卡读取失败：{}", exc)
            return {"spoken": self._xubai_empty(), "found": False, "query": query}
        card = resolved.get("card")
        if card is None:
            others = [
                {"seq": item.get("seq"), "title": item.get("title")}
                for item in (resolved.get("matches") or [])[:3]
            ]
            payload = {"spoken": self._xubai_empty(), "found": False, "query": query}
            if others:
                payload["candidates"] = others
            return payload
        card_key = f"card:{card.get('seq')}"
        rec = self._spirit_answer_for(card_key)
        if rec:
            # 本轮叙白已经可见回答过：把叙白原话再交回给她，免得她空口说「已经给过」。
            return {
                "spoken": rec.get("spoken")
                or f"第 {card.get('seq')} 张记忆卡这一轮已经给过了，直接念就行。",
                "found": True,
                "already_given": True,
                "seq": card.get("seq"),
                "title": card.get("title", ""),
            }
        if self._llm_turn_already_served(card_key):
            return {
                "spoken": f"第 {card.get('seq')} 张记忆卡这一轮已经给过了，直接念就行。",
                "found": True,
                "already_given": True,
                "seq": card.get("seq"),
                "title": card.get("title", ""),
            }
        self._mark_llm_turn_served(card_key)
        payload = {
            "spoken": f"{self.cfg.master_name}叫的是这张记忆卡：\n" + memories_mod.format_card(card),
            "found": True,
            "seq": card.get("seq"),
            "title": card.get("title", ""),
            "card": {key: value for key, value in card.items() if key != "seq"},
        }
        return payload

    def _look_memory_cards(self, query: str) -> dict:
        """「找找记忆卡里写油菜花的那张」：按名称模糊翻卡。"""

        keyword = self._strip_look_noise(
            query, ("记忆卡", "卡片", "找找", "找", "搜一下", "搜搜", "查一下", "翻翻", "翻一下", "有没有")
        )
        if not keyword:
            cards = self._load_memory_cards()
            active = [card for card in cards if not card.get("archived")]
            if not active:
                return {"spoken": self._xubai_empty(), "found": False}
            lines = [f"#{card.get('seq')} {card.get('title', '')}" for card in active[:5]]
            return {
                "spoken": f"现在一共有 {len(active)} 张记忆卡：\n" + "\n".join(lines),
                "found": True,
                "total": len(active),
                "cards": [{"seq": card.get("seq"), "title": card.get("title")} for card in active[:5]],
            }
        try:
            resolved = memories_mod.resolve_card(self._load_memory_cards(), keyword)
        except Exception as exc:  # noqa: BLE001
            self._warn_throttled("记忆卡读取失败：{}", exc)
            return {"spoken": self._xubai_empty(), "found": False}
        card = resolved.get("card")
        if card is None:
            return {
                "spoken": self._xubai_empty(),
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

    # ── 叙白 · 帮她找（不在常驻工具里加描述，一个 action 兜住全部检索） ──

    async def tool_look(self, *, text: str = "", date: str = "") -> dict:
        """把主人在找的那句话拆成一次内部检索，用一句 spoken 交回去。"""

        query = str(text or "").strip()
        if not query:
            return {
                "output": {"reason": "text 填要找的那句话"},
                "is_error": True,
                "error": "EMPTY_TEXT",
            }
        if self.store is None:
            return {"output": {"reason": "插件尚未初始化完成"}, "is_error": True, "error": "NOT_READY"}
        day = self._normalize_day(date)
        if day:
            day = self._day_with_data(day)
        try:
            return await self._look_route(query, day)
        except Exception as exc:  # noqa: BLE001 - 找不到就说找不到，不把异常丢给宿主
            self._warn_throttled("{}检索失败：{}", self._spirit_name(), exc)
            return {"spoken": self._xubai_empty(), "found": False, "query": query}

    async def _look_route(self, query: str, day: str) -> dict:
        # 「忙不忙」这类短问句才是问我自己；长句里的「累」多半是在找原话。
        if len(query) <= 16 and any(word in query for word in ("忙", "被叫", "几次", "多少次")):
            return self._look_audit()
        if any(word in query for word in ("胶囊", "时光信")):
            return self._look_capsule()
        if any(word in query for word in ("记忆卡", "卡片")):
            return self._look_memory_cards(query)
        if any(word in query for word in ("照片", "图片", "相册")):
            return self._look_images(day)
        if any(word in query for word in ("章节", "小说")):
            return self._look_chapter(day)
        if any(word in query for word in ("统计", "写了多少", "多少篇")):
            return await self._look_diary_stats()
        if any(word in query for word in ("去年", "以前", "从前", "回顾")):
            return await self._look_throwback(day)
        if any(word in query for word in ("日记", "记得", "回忆")):
            return await self._look_diary(query, day)
        if any(word in query for word in ("最近", "刚才", "刚刚")):
            return await self._look_recent(day)
        return await self._look_search(query, day)

    def _look_audit(self) -> dict:
        """彩蛋：今天被叫了多少次。"""

        count = 0
        ok_count = 0
        try:
            path = Path(self.data_root or "") / "tool_calls" / f"{local_day_key()}.jsonl"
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
            self._warn_throttled("读工具调用记录失败：{}", exc)
        if not count:
            return {"spoken": "今天还没人叫我呢，我一直在这儿", "count": 0}
        return {
            "spoken": f"今天被叫了 {count} 次，其中 {ok_count} 次顺顺当当",
            "count": count,
            "ok": ok_count,
        }

    def _look_capsule(self) -> dict:
        today = local_day_key()
        items = capsule_mod.list_all(
            self.store, today=today, include_text=False, include_locked=True
        )
        if not items:
            return {"spoken": self._xubai_empty(), "found": False}
        opened = set(capsule_mod.opened_ids(self.store))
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

    def _look_images(self, day: str) -> dict:
        target = day or local_day_key()
        items = self._image_items(target, limit=20)
        if not items:
            return {"spoken": self._xubai_empty(), "found": False, "date": target}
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

    def _look_chapter(self, day: str) -> dict:
        target = day or local_day_key()
        body = self._chapter_text(target)
        if not body.strip() and not day:
            # 今天还没生成章节时，退回最近有记录的那一天
            latest = self.store.list_raw_days()
            if latest:
                target = latest[-1]
                body = self._chapter_text(target)
        if not body.strip():
            return {"spoken": self._xubai_empty(), "found": False, "date": target}
        excerpt = " ".join(body.split())[:200]
        return {
            "spoken": f"{target} 这一章我抄好了：\n{excerpt}…",
            "found": True,
            "date": target,
            "chars": len(body),
        }

    async def _look_diary_stats(self) -> dict:
        stats = self.store.cat_diary_stats(days=30)
        return {
            "spoken": f"最近 30 天你写了 {stats.get('entries', 0)} 篇日记、"
            f"分布在 {stats.get('diary_days', 0)} 天里",
            "found": True,
            "stats": stats,
        }

    async def _look_throwback(self, day: str) -> dict:
        items = await asyncio.to_thread(
            self.store.cat_diary_throwback, day=day or local_day_key(), years=0
        )
        if not self.cfg.cat_diary_private_readable:
            items = self.store.visible_entries(items, include_private=False)
        if not items:
            return {"spoken": self._xubai_empty(), "found": False}
        first = items[0]
        return {
            "spoken": f"往年的这一天你写过 {len(items)} 篇，最近的一篇是 {first.get('date', '')}：\n"
            + str(first.get("text") or "")[:200],
            "found": True,
            "count": len(items),
        }

    async def _look_diary(self, query: str, day: str) -> dict:
        keyword = self._strip_look_noise(query, ("日记", "记得", "回忆", "找找", "找", "搜一下", "查一下", "翻翻"))
        if not keyword:
            value, _ = self._value_of(await self.tool_read_diary(date=day or ""))
            if not value:
                return {"spoken": self._xubai_empty(), "found": False}
            return {
                "spoken": f"我念给你听（{value.get('date') or local_day_key()}）：\n"
                + str(value.get("content") or "")[:200],
                "found": True,
            }
        result = await self.tool_search_diary(keyword=keyword, limit=3)
        hits = result.get("results") or []
        if not hits:
            return {"spoken": self._xubai_empty(), "found": False, "keyword": keyword}
        lines = [
            f"- {hit.get('date', '')}：{str(hit.get('text') or '')[:60]}" for hit in hits[:3]
        ]
        return {
            "spoken": f"翻到 {len(hits)} 篇提到「{keyword}」的日记：\n" + "\n".join(lines),
            "found": True,
            "keyword": keyword,
            "count": len(hits),
        }

    async def _look_recent(self, day: str) -> dict:
        value, _ = self._value_of(await self.entry_recent(count=5, date=day or ""))
        rows = (value or {}).get("items") or []
        if not rows:
            return {"spoken": self._xubai_empty(), "found": False}
        lines = [
            f"- {row.get('time', '')} {row.get('speaker', '')}：{str(row.get('text') or '')[:40]}"
            for row in rows[-3:]
        ]
        return {
            "spoken": f"最近 {(value or {}).get('total', len(rows))} 条里，最后几句是：\n"
            + "\n".join(lines),
            "found": True,
        }

    async def _look_search(self, query: str, day: str) -> dict:
        keyword = self._strip_look_noise(query, ("找找", "帮我找", "搜一下", "搜搜", "查一下", "翻翻", "翻一下", "有没有", "记录", "找"))
        if not keyword:
            keyword = query[:20]
        payload = await asyncio.to_thread(
            self._search_chat_payload,
            keyword,
            8,
            self.cfg.search_default_days,
            2,
            True,
        )
        hits = payload.get("results") or []
        if not hits:
            return {"spoken": self._xubai_empty(), "found": False, "keyword": keyword}
        lines = [
            f"- {hit.get('date', '')} 第 {hit.get('index', '')} 条 {hit.get('speaker', '')}："
            f"{str(hit.get('text') or hit.get('snippet') or '')[:40]}"
            for hit in hits[:3]
        ]
        return {
            "spoken": f"「{keyword}」翻到 {len(hits)} 条：\n" + "\n".join(lines),
            "found": True,
            "keyword": keyword,
            "count": len(hits),
        }

    @staticmethod
    def _strip_look_noise(text: str, words: tuple[str, ...]) -> str:
        """从主人口语里剥掉"找找/日记"这类词，剩下的当检索关键词。"""

        result = str(text or "")
        for word in sorted(words, key=len, reverse=True):
            result = result.replace(word, " ")
        for junk in ("帮我", "一下", "那个", "那个呀", "吗", "呢", "吧", "呀", "的", "了", "我", "你"):
            result = result.replace(junk, " ")
        return " ".join(result.split())[:20]

    async def tool_read_diary(self, *, date: str = "") -> dict:
        if self.store is None:
            return {"output": {"reason": "插件尚未初始化完成"}, "is_error": True, "error": "NOT_READY"}
        day = self._normalize_day(date) or local_day_key()
        text = self.store.read_cat_diary(day)
        entries = self.store.cat_diary_entries(day)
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
        return {"date": day, "kind": "cat_diary", "content": body[:4000]}

    async def tool_love_diary(self, *, date: str = "") -> dict:
        if self.store is None:
            return {"output": {"reason": "插件尚未初始化完成"}, "is_error": True, "error": "NOT_READY"}
        day = self._normalize_day(date) or local_day_key()
        text = self.store.read_diary(day)
        body = diary_body(text or "")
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
            "content": body[:LOVE_DIARY_MAX_CHARS],
        }

    async def tool_list_days(self, *, limit: int = 10) -> dict:
        if self.store is None:
            return {"output": {"reason": "插件尚未初始化完成"}, "is_error": True, "error": "NOT_READY"}
        return {"days": await asyncio.to_thread(self._day_cards, limit=int(limit or 10))}

    async def tool_recent(self, *, count: int = 10, date: str = "") -> dict:
        value, error = self._value_of(await self.entry_recent(count=count, date=date))
        if value is None:
            return {"output": {"reason": error}, "is_error": True, "error": "READ_FAILED"}
        return value

    async def tool_get_turn(self, *, index, date: str = "") -> dict:
        value, error = self._value_of(
            await self.entry_get_turn(index=index, date=date, _from_tool=True)
        )
        if value is None:
            return {"output": {"reason": error}, "is_error": True, "error": "NO_SUCH_TURN"}
        # 本轮叙白已经可见地回答过同一条：把她没赶上的叙白原话再交回给她，
        # 她就能顺着答；同一轮第二次再取才回短句。
        if value.get("found"):
            key = f"turn:{value.get('date')}:{value.get('index')}"
            rec = self._spirit_answer_for(key)
            if rec:
                return {
                    "spoken": rec.get("spoken") or "叙白这一轮已经回答过了，直接接话就行。",
                    "found": True,
                    "already_given": True,
                    "date": value.get("date"),
                    "index": value.get("index"),
                }
            if self._llm_turn_already_served(key):
                return {
                    "spoken": "这一轮已经给你了，直接接话就行。",
                    "found": True,
                    "already_given": True,
                    "date": value.get("date"),
                    "index": value.get("index"),
                }
            self._mark_llm_turn_served(key)
        return value

    async def tool_read_day(self, *, date: str = "", start: int = 1, count: int = 50) -> dict:
        value, error = self._value_of(
            await self.entry_read_day(date=date, start=start, count=count)
        )
        if value is None:
            return {"output": {"reason": error}, "is_error": True, "error": "READ_FAILED"}
        return value

    async def tool_search_chat(self, *, query: str, limit: int = 0, days: int = 0) -> dict:
        value, error = self._value_of(
            await self.entry_search_chat(
                query=query, limit=limit, days=days, per_day=2, skip_meta=True
            )
        )
        if value is None:
            return {"output": {"reason": error}, "is_error": True, "error": "SEARCH_FAILED"}
        return value

    async def tool_note(self, *, text: str = "", speaker: str = "") -> dict:
        content = str(text or "").strip()
        if not content:
            return {"output": {"reason": "text 不能为空"}, "is_error": True, "error": "EMPTY_TEXT"}
        turn = Turn(
            ts=time.time(),
            text=content,
            role="assistant",
            speaker=str(speaker or ""),
            source="llm_tool",
        )
        self._ingest([turn])
        return {"day": turn.day, "saved": True}

    async def tool_cat_write_diary(
        self,
        *,
        text: str = "",
        date: str = "",
        mood: str = "",
        tags: Any = None,
        visibility: str = "",
        mode: str = "append",
    ) -> dict:
        value, error = self._value_of(
            await self.entry_cat_write_diary(
                date=date, text=text, mood=mood, tags=tags, visibility=visibility, mode=mode
            )
        )
        if value is None:
            return {"output": {"reason": error}, "is_error": True, "error": "WRITE_FAILED"}
        return value

    async def tool_write_capsule(self, *, text: str = "", unlock_date: str = "") -> dict:
        if self.store is None:
            return {"output": {"reason": "插件尚未初始化完成"}, "is_error": True, "error": "NOT_READY"}
        day = self._normalize_day(unlock_date)
        if not day:
            return {
                "output": {"reason": "解锁日期格式应为 YYYY-MM-DD，或今天/明天/后天"},
                "is_error": True,
                "error": "BAD_DATE",
            }
        record, error = capsule_mod.write(
            self.store, text=text, unlock_day=day, author="catgirl"
        )
        if record is None:
            return {
                "output": {"reason": error},
                "is_error": True,
                "error": error.upper(),
            }
        return record

    async def tool_list_capsules(
        self, *, limit: int = 20, include_locked: bool = True, author: str = ""
    ) -> dict:
        if self.store is None:
            return {"output": {"reason": "插件尚未初始化完成"}, "is_error": True, "error": "NOT_READY"}
        today = local_day_key()
        items = capsule_mod.list_all(
            self.store,
            today=today,
            include_text=True,
            include_locked=bool(include_locked),
            limit=int(limit or 0),
        )
        who = str(author or "").strip()
        if who:
            if who not in capsule_mod.CAPSULE_AUTHORS:
                return {
                    "output": {"reason": "author 只能是 master 或 catgirl"},
                    "is_error": True,
                    "error": "BAD_AUTHOR",
                }
            items = [item for item in items if item["author"] == who]
        counts = capsule_mod.author_counts(items)
        return {
            "today": today,
            "count": len(items),
            "master_count": counts["master"],
            "catgirl_count": counts["catgirl"],
            "due_today": sum(
                1 for item in items if item["unlock_day"] == today and not item["locked"]
            ),
            "items": items,
        }

    async def tool_read_capsule(self, *, id: str = "", date: str = "") -> dict:
        if self.store is None:
            return {"output": {"reason": "插件尚未初始化完成"}, "is_error": True, "error": "NOT_READY"}
        today = local_day_key()
        if str(id or "").strip():
            item, error = capsule_mod.read(self.store, id, today=today)
            if item is None:
                return {
                    "output": {"reason": "没有找到这枚时间胶囊"},
                    "is_error": True,
                    "error": "NOT_FOUND",
                }
            if error == "locked":
                return {
                    "output": {
                        "reason": f"这枚胶囊要到 {item['unlock_day']} 才能打开（还有 {item['days_left']} 天）",
                        "unlock_day": item["unlock_day"],
                        "days_left": item["days_left"],
                    },
                    "is_error": True,
                    "error": "LOCKED",
                }
            return item

        day = self._normalize_day(date)
        if not day:
            return {
                "output": {"reason": "需要提供胶囊 id 或解锁日期"},
                "is_error": True,
                "error": "BAD_DATE",
            }
        items = capsule_mod.list_all(
            self.store, today=today, include_text=True, include_locked=True
        )
        matched = [item for item in items if item["unlock_day"] == day]
        if not matched:
            return {
                "output": {
                    "reason": (
                        f"{day} 没有时间胶囊。"
                        "如果要的是对话原文第 N 条，改用 get_turn；要找某句话，改用 look。"
                    )
                },
                "is_error": True,
                "error": "NOT_FOUND",
            }
        unlocked = [item for item in matched if not item["locked"]]
        if not unlocked:
            return {
                "output": {
                    "reason": f"{day} 的胶囊还没到期（还有 {matched[0]['days_left']} 天）",
                    "unlock_day": day,
                    "days_left": matched[0]["days_left"],
                },
                "is_error": True,
                "error": "LOCKED",
            }
        return {"date": day, "count": len(unlocked), "items": unlocked}

    async def tool_catalog_open(self, *, query: str = "") -> dict:
        # Tk 初始化不能占住插件事件循环；交给线程等待窗口 ready。
        opened, reason = await asyncio.to_thread(
            self._catalog_open, str(query or "").strip()
        )
        payload = {"opened": opened, "query": str(query or "").strip(), "reason": reason}
        if not opened:
            payload["hint"] = (
                f"拾光开关没打开：请{self.cfg.master_name}到插件设置里开启「拾光 · 对话目录」，再输入 #拾光。"
                if reason == "catalog_disabled"
                else f"拾光窗口没能启动：把 reason 原样告诉{self.cfg.master_name}，不要反复重试。"
            )
        return payload

    # ── 内部实现 ────────────────────────────────────────────────────

    @staticmethod
    def _value_of(result: Any) -> tuple[Any | None, str]:
        """把 ``Ok`` / ``Err`` 拆成 ``(值, 错误说明)``。"""

        if isinstance(result, Ok):
            return result.value, ""
        return None, str(getattr(result, "error", "") or "未知错误")

    def _turns_for(self, day: str) -> list[Turn]:
        """某天的轮次：补齐角色 + 与章节同一口径（滤系统消息）。

        编号、给猫娘的工具与静态浏览页共用这一份，保证 ``#12`` 到处指同一条。
        """

        if self.store is None or not day:
            return []
        try:
            stamp = self.store.raw_path(day).stat().st_mtime
        except OSError:
            stamp = 0.0
        cached = self._turns_cache.get(day)
        if cached is not None and cached[0] == stamp:
            with self._lock:
                self._turns_cache.move_to_end(day)
            return cached[1]
        resolved = harvest.resolve_roles(
            self.store.load_turns(day),
            master_name=self.cfg.master_name,
            catgirl_name=self.cfg.catgirl_name,
        )
        turns = visible_turns(resolved, include_system=self.cfg.include_system)
        with self._lock:
            self._turns_cache[day] = (stamp, turns)
            self._turns_cache.move_to_end(day)
            while len(self._turns_cache) > TURNS_CACHE_DAYS:
                self._turns_cache.popitem(last=False)
        return turns

    def _recent_days(self, days: int = 7) -> list[str]:
        """最近的若干天（新 → 旧）。"""

        if self.store is None:
            return []
        available = self.store.list_raw_days()
        return list(reversed(available[-max(1, int(days or 7)):]))

    def _archive_root(self) -> Path:
        """当前档案的数据根目录（记忆卡/素材包等档案级文件都放它下面）。"""

        root = getattr(self.store, "root", None)
        if root is not None:
            return Path(root)
        return Path(self.data_root or ".")

    def _resolve_data_root(self) -> Path:
        """插件的可写数据目录（章节、日记、原始记录都放这里）。"""

        try:
            root = Path(self.data_path())
            if root.is_absolute():
                return root
        except Exception as exc:  # noqa: BLE001 - 回落到 storage_dir
            self.logger.warning("data_path() 不可用，改用 storage_dir：{}", exc)
        try:
            return Path(self.storage_dir) / "data"
        except Exception:  # noqa: BLE001
            return Path.cwd() / PLUGIN_ID

    @staticmethod
    def _resolve_user_data_root(data_root: Path | None) -> Path | None:
        """从数据目录反推用户数据根目录：``<root>/plugins/<id>/data``。"""

        if data_root is None:
            return None
        parents = list(data_root.parents)
        if len(parents) >= 3:
            return parents[2]
        return None

    # ── 章节图片（可写静态目录）──────────────────────────────────────

    def _static_source_dir(self) -> Path:
        """源码里的 ``static/`` 目录（只读，作为可写副本的来源）。"""

        candidates: list[Path] = []
        for attr in ("config_dir", "plugin_dir"):
            value = getattr(self, attr, None)
            if value:
                candidates.append(Path(value) / "static")
        candidates.append(Path(__file__).resolve().parent / "static")
        for candidate in candidates:
            if (candidate / "index.html").is_file():
                return candidate
        return candidates[0]

    def _register_writable_static_ui(self) -> None:
        """把 ``static/`` 复制到可写目录并注册成浏览页，图片才能被静态服务出来。

        宿主默认按 ``plugin.toml`` 的 ``entry = "static/index.html"`` 提供只读目录；
        这里再注册一个可写目录（``data/static_ui``），上传的图片放进它的
        ``images/<日期>/``，浏览页用 ``/plugin/<id>/ui/images/...`` 直接加载。
        """

        target = Path(self.data_path("static_ui"))
        try:
            source = self._static_source_dir()
            if source.is_dir():
                target.mkdir(parents=True, exist_ok=True)
                for path in source.rglob("*"):
                    relative = path.relative_to(source)
                    if not relative.parts or relative.parts[0] == IMAGE_DIR_NAME:
                        continue
                    destination = target / relative
                    if path.is_dir():
                        destination.mkdir(parents=True, exist_ok=True)
                    elif path.is_file():
                        destination.parent.mkdir(parents=True, exist_ok=True)
                        shutil.copy2(path, destination)
            self._static_ui_dir = target
        except Exception as exc:  # noqa: BLE001 - 复制失败也要能用图片目录
            self.logger.warning("复制静态浏览页失败：{}", exc)

        self._ensure_images_dir()
        if not (target / "index.html").is_file():
            fallback = getattr(self, "register_static_ui", None)
            if callable(fallback):
                try:
                    fallback("static")
                except Exception as exc:  # noqa: BLE001
                    self.logger.warning("回退到只读静态目录失败：{}", exc)
                else:
                    self.logger.warning("可写浏览页复制不完整，已回退到只读静态目录")
                    return
        registered = getattr(self, "_notify_static_ui_registered", None)
        if not callable(registered):
            self.logger.warning("宿主不支持可写静态目录，章节图片可能无法显示")
            return
        try:
            registered(
                {
                    "enabled": True,
                    "directory": str(target),
                    "index_file": "index.html",
                    "cache_control": "public, max-age=60",
                    "plugin_id": PLUGIN_ID,
                }
            )
            self.logger.info("浏览页静态目录已注册：{}", target)
        except Exception as exc:  # noqa: BLE001 - 注册失败不影响插件本体
            self.logger.warning("注册可写静态目录失败：{}", exc)

    def _ensure_images_dir(self) -> Path | None:
        """确保**当前档案**的图片目录存在并返回它（未初始化时返回 ``None``）。

        默认档案沿用旧的 ``static_ui/images/``（历史图片零迁移），其它角色落在
        ``static_ui/images/characters/<安全名>/``，各看各的相册。
        """

        name = self._archive or ""
        registry = self._archives
        cached = self._images_dirs.get(name)
        if cached is not None and cached.is_dir():
            return cached
        try:
            root = Path(self.data_path("static_ui")) / IMAGE_DIR_NAME
            if registry is not None and name and name != registry.default:
                root = root / archive_mod.ARCHIVE_DIR_NAME / archive_mod.safe_name(name)
            root.mkdir(parents=True, exist_ok=True)
            self._images_dirs[name] = root
            return root
        except Exception as exc:  # noqa: BLE001
            self.logger.warning("创建图片目录失败：{}", exc)
            return None

    @staticmethod
    def _image_ext(filename: str, mime: str = "") -> str:
        """从文件名/MIME 里认出图片扩展名；不支持时返回空串。"""

        ext = Path(str(filename or "")).suffix.lower()
        if ext == ".jpe":
            ext = ".jpg"
        if ext in IMAGE_EXTS:
            return ext
        mime = str(mime or "").lower()
        mapping = {
            "image/png": ".png",
            "image/jpeg": ".jpg",
            "image/jpg": ".jpg",
            "image/gif": ".gif",
            "image/webp": ".webp",
            "image/bmp": ".bmp",
        }
        return mapping.get(mime, "")

    @staticmethod
    def _decode_image_payload(data: str) -> tuple[bytes, str]:
        """把 data URL 或纯 base64 解成 ``(字节, MIME)``；失败返回 ``(b"", "")``。"""

        raw = str(data or "").strip()
        if not raw:
            return b"", ""
        mime = ""
        if raw.startswith("data:"):
            header, _, raw = raw.partition(",")
            match = re.match(r"data:([^;,]+)", header)
            if match:
                mime = match.group(1).strip().lower()
        try:
            binary = base64.b64decode(raw, validate=False)
        except (ValueError, binascii.Error):
            return b"", ""
        return binary, mime

    @staticmethod
    def _atomic_write_bytes(path: Path, binary: bytes) -> None:
        path.parent.mkdir(parents=True, exist_ok=True)
        temp = path.with_name(path.name + ".tmp")
        with open(temp, "wb") as handle:
            handle.write(binary)
            handle.flush()
            try:
                os.fsync(handle.fileno())
            except OSError:
                pass
        os.replace(temp, path)

    @staticmethod
    def _thumb_path(image_path: Path) -> Path:
        return image_path.parent / THUMB_DIR_NAME / (image_path.stem + ".jpg")

    def _thumb_url(self, day: str, thumb: Path) -> str:
        return (
            f"/plugin/{PLUGIN_ID}/ui/{IMAGE_DIR_NAME}/{day}/"
            f"{THUMB_DIR_NAME}/{thumb.name}"
        )

    def _ensure_thumb(self, image_path: Path) -> Path | None:
        """生成（或复用）预览缩略图；Pillow 不可用或图片损坏时返回 ``None``。"""

        try:
            thumb = self._thumb_path(image_path)
            if thumb.is_file() and thumb.stat().st_mtime >= image_path.stat().st_mtime:
                return thumb
        except OSError:
            return None
        image_module, ops_module = _pil_modules()
        if image_module is None:
            return None
        try:
            with image_module.open(image_path) as source:
                frame = ops_module.exif_transpose(source)
                if frame.mode == "L":
                    frame = frame.convert("RGB")
                elif frame.mode not in ("RGB",):
                    rgba = frame.convert("RGBA")
                    backdrop = image_module.new("RGB", rgba.size, (255, 255, 255))
                    backdrop.paste(rgba, mask=rgba.split()[-1])
                    frame = backdrop
                frame.thumbnail((THUMB_MAX_SIDE, THUMB_MAX_SIDE))
                thumb.parent.mkdir(parents=True, exist_ok=True)
                temp = thumb.with_name(thumb.name + ".tmp")
                frame.save(
                    temp,
                    format="JPEG",
                    quality=THUMB_QUALITY,
                    optimize=True,
                    progressive=True,
                )
            os.replace(temp, thumb)
            return thumb
        except Exception as exc:  # noqa: BLE001 - 缩略图失败就回退到原图
            self.logger.warning("生成缩略图失败：{}（{}）", image_path.name, exc)
            return None

    def _image_items(self, day: str = "", *, limit: int = 0) -> list[dict]:
        """列出某天（``day`` 为空则全部日期）的图片元信息，按时间倒序。"""

        root = self._ensure_images_dir()
        if root is None or not root.is_dir():
            return []
        if day:
            directories = [root / day]
        else:
            try:
                directories = sorted(
                    (path for path in root.iterdir() if path.is_dir()),
                    key=lambda path: path.name,
                    reverse=True,
                )
            except OSError:
                return []
        items: list[dict] = []
        for directory in directories:
            if not directory.is_dir():
                continue
            try:
                files = list(directory.iterdir())
            except OSError:
                continue
            for path in files:
                if not path.is_file() or path.suffix.lower() not in IMAGE_EXTS:
                    continue
                try:
                    stat = path.stat()
                except OSError:
                    continue
                items.append(
                    {
                        "date": directory.name,
                        "filename": path.name,
                        "url": f"/plugin/{PLUGIN_ID}/ui/{IMAGE_DIR_NAME}/{directory.name}/{path.name}",
                        "size": stat.st_size,
                        "created_at": stat.st_mtime,
                    }
                )
        items.sort(key=lambda item: (item["date"], item["created_at"]), reverse=True)
        # 同一天内的序号（1 起）：按列表顺序编号，与此列表的展示顺序、叙白「第 N 张」口径一致。
        counters: dict[str, int] = {}
        for item in items:
            date_key = item["date"]
            counters[date_key] = counters.get(date_key, 0) + 1
            item["index"] = counters[date_key]
        if limit and limit > 0:
            items = items[: int(limit)]
        # 列表只回元信息：缩略图由前端按"是否进入视口"逐张调用 get_image_thumb 懒加载，
        # 避免一次把上百张 base64 塞进 /runs/export 的响应里。
        for item in items:
            path = root / item["date"] / item["filename"]
            item["thumb_url"] = ""  # 由前端懒加载后填到 <img>
            item["url"] = ""  # 原图走 get_image_data entry 按需拉取
            item["memory"] = self._read_image_memory(path)
        return items

    @staticmethod
    def _path_to_data_url(path: Path | None) -> str:
        """把本地图片文件读成 ``data:image/...;base64,...``；失败返回空串。"""

        if path is None:
            return ""
        try:
            if not path.is_file():
                return ""
            raw = path.read_bytes()
        except OSError:
            return ""
        if not raw:
            return ""
        suffix = path.suffix.lower().lstrip(".")
        if suffix == "jpg":
            suffix = "jpeg"
        if suffix not in ("png", "jpeg", "gif", "webp", "bmp"):
            suffix = "jpeg"
        try:
            encoded = base64.b64encode(raw).decode("ascii")
        except Exception:  # noqa: BLE001
            return ""
        return f"data:image/{suffix};base64,{encoded}"

    def _image_count(self, day: str) -> int:
        """某天保存的图片数量（没有就是 0）；按目录 mtime 缓存。"""

        root = self._ensure_images_dir()
        if root is None or not day:
            return 0
        directory = root / day
        if not directory.is_dir():
            return 0
        key = str(directory)
        try:
            stamp = directory.stat().st_mtime_ns
        except OSError:
            return 0
        hit = self._image_count_cache.get(key)
        if hit is not None and hit[0] == stamp:
            self._image_count_cache.move_to_end(key)
            return hit[1]
        try:
            count = sum(
                1
                for path in directory.iterdir()
                if path.is_file() and path.suffix.lower() in IMAGE_EXTS
            )
        except OSError:
            return 0
        self._image_count_cache[key] = (stamp, count)
        while len(self._image_count_cache) > 256:
            self._image_count_cache.popitem(last=False)
        return count

    def _image_file(self, day: str, filename: str) -> Path | None:
        """把「日期 + 文件名」安全地解析成图片路径；非法或不存在返回 ``None``。"""

        root = self._ensure_images_dir()
        raw_name = str(filename or "")
        name = Path(raw_name).name
        if (
            root is None
            or not day
            or not name
            or name != raw_name
            or name.startswith(".")
            or Path(name).suffix.lower() not in IMAGE_EXTS
        ):
            return None
        try:
            path = root / day / name
            if root.resolve() not in path.resolve().parents:
                return None
        except OSError:
            return None
        return path if path.is_file() else None

    @staticmethod
    def _image_memory_path(image_path: Path) -> Path:
        return image_path.with_name(image_path.name + ".memory.json")

    def _read_image_memory(self, image_path: Path) -> str:
        """读图片旁边的记忆文字；没有或损坏返回 ``""``。"""

        sidecar = self._image_memory_path(image_path)
        try:
            data = json.loads(sidecar.read_text(encoding="utf-8", errors="replace"))
        except (OSError, ValueError):
            return ""
        if isinstance(data, dict):
            return str(data.get("text") or "").strip()
        return ""

    def _write_image_memory(self, image_path: Path, text: str) -> None:
        """写/清除图片记忆（空文本即删除记忆文件）。"""

        sidecar = self._image_memory_path(image_path)
        if not text:
            try:
                sidecar.unlink(missing_ok=True)
            except OSError:
                pass
            return
        payload = json.dumps(
            {"text": text, "updated_at": int(time.time())}, ensure_ascii=False
        )
        temp = sidecar.with_name(sidecar.name + ".tmp")
        temp.write_text(payload, encoding="utf-8")
        os.replace(temp, sidecar)

    def _delete_image_files(self, image_path: Path) -> None:
        """删除原图、缩略图和图片记忆。"""

        for target in (
            image_path,
            self._thumb_path(image_path),
            self._image_memory_path(image_path),
        ):
            try:
                target.unlink(missing_ok=True)
            except OSError:
                pass

    def _image_push_part(self, image_path: Path) -> dict | None:
        """把图片读成 push_message 的 image part；太大时改发缩略图（仍太大就再压小）。"""

        target = image_path
        try:
            if image_path.stat().st_size > PUSH_IMAGE_MAX_BYTES:
                thumb = self._ensure_thumb(image_path)
                if thumb is not None:
                    target = thumb
            data = target.read_bytes()
        except OSError:
            return None
        mime = {
            ".png": "image/png",
            ".jpg": "image/jpeg",
            ".jpeg": "image/jpeg",
            ".gif": "image/gif",
            ".webp": "image/webp",
            ".bmp": "image/bmp",
        }.get(target.suffix.lower(), "image/jpeg")
        if len(data) > PUSH_IMAGE_MAX_BYTES:
            shrunk = self._shrink_image_bytes(target)
            if shrunk is not None:
                return {"type": "image", "data": shrunk, "mime": "image/jpeg"}
            self.logger.warning(
                "图片 {} 超过推送上限（{} 字节 > {}），宿主可能拒收",
                target.name, len(data), PUSH_IMAGE_MAX_BYTES,
            )
        return {"type": "image", "data": data, "mime": mime}

    def _shrink_image_bytes(self, path: Path) -> bytes | None:
        """用 Pillow 把图片压成足够小的 JPEG 字节（宿主 inline 上限内）；失败返回 ``None``。"""

        image_module, ops_module = _pil_modules()
        if image_module is None:
            return None
        try:
            with image_module.open(path) as source:
                frame = ops_module.exif_transpose(source)
                if frame.mode != "RGB":
                    frame = frame.convert("RGB")
                for side, quality in ((360, 72), (240, 60), (160, 50)):
                    copy = frame.copy()
                    copy.thumbnail((side, side))
                    buffer = io.BytesIO()
                    copy.save(buffer, format="JPEG", quality=quality, optimize=True)
                    data = buffer.getvalue()
                    if len(data) <= PUSH_IMAGE_MAX_BYTES:
                        return data
        except Exception as exc:  # noqa: BLE001 - 压缩失败就退回原图字节
            self.logger.warning("压缩图片失败：{}（{}）", path.name, exc)
        return None

    # ── 模型目录（浏览页「模型配置」）─────────────────────────────────

    def _catalog_path(self) -> Path | None:
        if self.data_root is None:
            return None
        return self.data_root / "models.json"

    def _load_catalog(self) -> dict:
        """读 models.json。

        结构：``{"active": 模型ID|None, "models":[{"id","name","base_url","api_key"}]}``。
        每条模型自带 API 地址与密钥（密钥只写不读，回传前端时只给 has_key）。
        """

        path = self._catalog_path()
        if path is None:
            return {"active": None, "models": []}
        try:
            data = json.loads(path.read_text(encoding="utf-8", errors="replace"))
        except (OSError, ValueError):
            return {"active": None, "models": []}
        if not isinstance(data, dict):
            return {"active": None, "models": []}
        models = data.get("models")
        if not isinstance(models, list):
            models = []
        cleaned = []
        for item in models:
            if isinstance(item, dict) and str(item.get("id") or item.get("model") or "").strip():
                mid = str(item.get("id") or item.get("model")).strip()
                cleaned.append(
                    {
                        "id": mid,
                        "name": str(item.get("name") or mid).strip(),
                        "base_url": str(item.get("base_url") or "").strip(),
                        "api_key": str(item.get("api_key") or ""),
                    }
                )
        active = data.get("active")
        active = str(active).strip() if isinstance(active, str) and active.strip() else None
        if active and active not in {m["id"] for m in cleaned}:
            active = None
        return {"active": active, "models": cleaned}

    def _catalog_entry(self, model_id: str) -> dict | None:
        for entry in self._load_catalog()["models"]:
            if entry["id"] == model_id:
                return entry
        return None

    def _save_catalog(self, data: dict) -> None:
        path = self._catalog_path()
        if path is None:
            raise RuntimeError("数据目录尚未初始化")
        path.parent.mkdir(parents=True, exist_ok=True)
        tmp = path.with_suffix(".json.tmp")
        tmp.write_text(
            json.dumps(data, ensure_ascii=False, indent=2), encoding="utf-8"
        )
        os.replace(tmp, path)

    def _refresh_llm(self) -> None:
        """重新解析可用的模型端点（只报告是否配置了 key，从不打印 key）。"""

        path, core_cfg = llm_mod.locate_core_config(self.user_data_root)
        self.llm_core_config = core_cfg
        self.llm_config_path = str(path) if path else ""
        catalog = self._load_catalog()
        entry = self._catalog_entry(catalog["active"]) if catalog.get("active") else None
        if entry is None and len(catalog["models"]) == 1:
            # 目录里只存了一个完整模型却没点选：按用户意图直接用它，
            # 否则会回落到 plugin.toml 里的旧端点（常见于换密钥后忘了选中）
            only = catalog["models"][0]
            if only["base_url"] and only["api_key"]:
                entry = only
        if entry and entry["base_url"] and entry["api_key"]:
            # 目录选中的模型自带地址+密钥，优先用它
            endpoint = llm_mod.LlmEndpoint(
                base_url=entry["base_url"],
                model=entry["id"],
                api_key=entry["api_key"],
                provider="catalog",
                source="catalog",
            )
            reason = ""
        else:
            endpoint, reason = llm_mod.resolve_endpoint(self.cfg, core_cfg)
            if endpoint is not None and entry:
                # 只有模型名、没有自带地址/密钥：复用当前端点，只换模型名
                endpoint.model = entry["id"]
        self.llm_endpoint = endpoint
        self.llm_reason = reason
        endpoint_key = (endpoint.base_url, endpoint.model) if endpoint is not None else None
        if endpoint_key != self._llm_endpoint_key:
            self._llm_endpoint_key = endpoint_key
            self._model_probe_day = ""
            self._model_probe_model = ""
            self._model_probe_ok = False
            self._model_probe_at = 0.0
        if endpoint is not None:
            self.logger.info(
                "日记将调用模型：{} @ {}（来源 {}）",
                endpoint.model, endpoint.base_url, endpoint.source,
            )
        else:
            self.logger.info("日记改用本地统计摘要：{}", llm_mod.reason_text(reason))

    def _llm_status(self) -> dict:
        # ``available`` 沿用旧语义 = 已配置可直连的端点（fast，不联网）。
        # 面板要判断"真能用吗"，请用 ``probed`` + ``usable``：
        #   - probed is None  → 还没探测过（点"检查模型"会探测）
        #   - probed True     → 真能用（绿色"可用"）
        #   - probed False    → 已配置但调用失败（红色"不可用"，reason 里有原因）
        return {
            "available": self.llm_endpoint is not None,
            "reason": self.llm_reason,
            "detail": llm_mod.reason_text(self.llm_reason),
            "endpoint": self.llm_endpoint.describe() if self.llm_endpoint else None,
            "config_path": self.llm_config_path,
            "config_found": bool(self.llm_core_config),
            "probed": self.llm_probed,
            "probe_reason": self.llm_probe_reason,
            "probe_detail": self.llm_probe_detail,
            "usable": self.llm_endpoint is not None and self.llm_probed is not False,
        }

    async def _probe_llm(self) -> dict:
        """检查模型是否真的可用：解析端点后发一条最小测试请求。

        结果同时记进实例状态（``llm_probed`` / ``llm_probe_reason`` /
        ``llm_probe_detail``），供面板展示"已配置但不可用"这类诚实状态。
        """

        if self.llm_endpoint is None:
            self.llm_probed = False
            self.llm_probe_reason = self.llm_reason
            self.llm_probe_detail = llm_mod.reason_text(self.llm_reason)
            return {
                "available": False,
                "reason": self.llm_reason,
                "detail": llm_mod.reason_text(self.llm_reason),
                "endpoint": None,
                "probed": False,
            }
        text, reason = await llm_mod.achat_completion(
            self.llm_endpoint,
            "只回复两个字：在。",
            timeout=min(self.cfg.llm_timeout_seconds, 30.0),
            temperature=0.0,
            logger=self.logger,
        )
        ok = bool(text)
        self.llm_probed = ok
        self.llm_probe_reason = "" if ok else reason
        self.llm_probe_detail = (
            f"模型可用，回复：{text.strip()[:60]}" if ok else llm_mod.reason_text(reason)
        )
        if ok:
            return {
                "available": True,
                "reason": "",
                "detail": f"模型可用，回复：{text.strip()[:60]}",
                "endpoint": self.llm_endpoint.describe(),
                "probed": True,
                "reply": text.strip()[:200],
            }
        return {
            "available": False,
            "reason": reason,
            "detail": llm_mod.reason_text(reason),
            "endpoint": self.llm_endpoint.describe(),
            "probed": True,
            "reply": "",
        }

    def _warn_throttled(self, message: str, *args) -> None:
        now = time.monotonic()
        if now - self._last_warn < 60:
            return
        self._last_warn = now
        self.logger.warning(message, *args)

    def _ingest(self, turns: list[Turn]) -> dict[str, int]:
        """把轮次按归属写进对应角色档案；插件还没就绪时先缓存。"""

        if not turns:
            return {}
        with self._lock:
            if self._store is None or not self._ready:
                self._buffer.extend(turns)
                if len(self._buffer) > 5000:
                    self._buffer = self._buffer[-5000:]
                return {}
            return self._append_grouped(turns)

    def _flush_buffer(self) -> dict[str, int]:
        """把启动前缓存的消息按角色写盘（未就绪时调用方已确认 store 存在）。"""

        with self._lock:
            buffered = list(self._buffer)
            self._buffer.clear()
        return self._append_grouped(buffered) if buffered else {}

    def _append_grouped(self, turns: list[Turn]) -> dict[str, int]:
        """按角色分组入库；返回 ``{日期: 新增条数}``（跨档案按天累加）。"""

        fallback = self._current_archive()
        for turn in turns:
            if not str(getattr(turn, "character", "") or "").strip():
                turn.character = self._turn_archive(turn)
        added: dict[str, int] = {}
        for name, items in archive_mod.group_by_character(turns, fallback).items():
            store = self._store_for(name)
            if store is None:
                continue
            part = store.append_turns(items)
            for day, count in part.items():
                added[day] = int(added.get(day, 0)) + int(count or 0)
            self._note_memo_pending(name, items, part)
        return added

    def _note_memo_pending(
        self, character: str, turns: list[Turn], added: dict[str, int]
    ) -> None:
        """累计该角色当天真正入库的对话条数，供 ``memo_tick`` 判断够不够触发。

        只数主人/猫娘的对话（系统提示、叙白耳语、女儿台词不算），并以上限为真正新增的条数，
        避免总线重复轮询把计数顶高后白白多抓一次。
        """

        fresh = int(sum(int(count or 0) for count in (added or {}).values()))
        if fresh <= 0:
            return
        dialogue = sum(
            1 for turn in turns if turn.role in (ROLE_USER, ROLE_ASSISTANT, ROLE_UNKNOWN)
        )
        if dialogue <= 0:
            return
        name = str(character or "").strip()
        day = local_day_key()
        if self._memo_pending_day.get(name) != day:
            self._memo_pending_day[name] = day
            self._memo_pending_turns[name] = 0
        self._memo_pending_turns[name] = int(
            self._memo_pending_turns.get(name, 0)
        ) + min(fresh, dialogue)

    async def _read_bus(self, getter, attempts: list[dict]) -> tuple[list, str]:
        """按几种可能的调用方式读总线，返回 ``(记录, 错误)``。"""

        last_error = ""
        for kwargs in attempts:
            try:
                result = await asyncio.to_thread(lambda kw=kwargs: getter(**kw))
            except TypeError:
                continue
            except Exception as exc:  # noqa: BLE001 - 总线不可用不应中断采集
                last_error = f"{type(exc).__name__}: {exc}"
                continue
            if inspect.isawaitable(result):
                try:
                    result = await result
                except Exception as exc:  # noqa: BLE001
                    last_error = f"{type(exc).__name__}: {exc}"
                    continue
            bus_error = getattr(result, "error", None)
            if bus_error:
                last_error = str(bus_error)
                continue
            try:
                return list(result), ""
            except TypeError:
                return [], ""
        return [], last_error

    async def _harvest_from_bus(self) -> dict:
        """补录一轮：消息总线（用户消息）+ 宿主对话存储（双方完整对话）。"""

        if self.store is None:
            return {"polled": 0, "added": 0, "skipped": "not_ready"}
        if not self._harvest_busy_lock.acquire(blocking=False):
            # 上一轮补录还没结束（有 await），这一拍直接让过去，下一拍再来。
            return {"polled": 0, "added": 0, "skipped": "busy"}
        try:
            return await self._harvest_from_bus_locked()
        finally:
            self._harvest_busy_lock.release()

    async def _harvest_from_bus_locked(self) -> dict:
        """``_harvest_from_bus`` 的正体；调用方必须持有 ``_harvest_busy_lock``。"""

        if self.store is None:
            return {"polled": 0, "added": 0, "skipped": "not_ready"}

        bus = getattr(self.ctx, "bus", None)
        collected: list[Turn] = []
        notes: list[str] = []

        memory = getattr(bus, "memory", None) if bus is not None else None
        memory_get = getattr(memory, "get", None)
        if callable(memory_get):
            records, error = await self._read_bus(
                memory_get,
                [
                    {"bucket_id": "default", "limit": self.cfg.poll_memory_limit, "timeout": 1.0},
                    {"bucket_id": "default", "limit": self.cfg.poll_memory_limit},
                    {},
                ],
            )
            if error:
                notes.append(f"memory:{error}")
            collected.extend(harvest.turns_from_records(records, source="bus.memory"))

        conversations = getattr(bus, "conversations", None) if bus is not None else None
        conversations_get = getattr(conversations, "get", None)
        if callable(conversations_get):
            records, error = await self._read_bus(
                conversations_get,
                [
                    {"max_count": self.cfg.poll_conversation_limit},
                    {"limit": self.cfg.poll_conversation_limit},
                    {},
                ],
            )
            if error:
                notes.append(f"conversations:{error}")
            collected.extend(harvest.turns_from_records(records, source="bus.conversations"))

        # 3) 宿主自己的对话存储——实测唯一能同时拿到用户与角色双方对话的来源。
        # 每个角色一个目录、各自一份签名：切到谁就只增量读谁，互不串档。
        store_info: dict = {}
        if self.cfg.read_host_memory_store and self.user_data_root is not None:
            try:
                candidates = host_store.find_character_stores(self.user_data_root)
                wanted = str(self.cfg.memory_store_character or "").strip()
                if wanted:
                    candidates = [item for item in candidates if item.name == wanted]
                pending = []
                for store_dir in candidates:
                    signature = host_store.store_signature(store_dir)
                    if self._host_store_signature.get(store_dir.name) == signature:
                        store_info.setdefault("unchanged", []).append(store_dir.name)
                        continue
                    store_turns, source = host_store.read_store(
                        store_dir, limit=self.cfg.memory_store_limit
                    )
                    for turn in store_turns:
                        # 归属就写在这条轮次上：后面入库/去重/路由都按它分档
                        turn.character = store_dir.name
                    pending.extend(store_turns)
                    store_info.setdefault("stores", {})[store_dir.name] = {
                        "source": source,
                        "count": len(store_turns),
                    }
                    # 读成功才记签名：读失败下次还会重试
                    self._host_store_signature[store_dir.name] = signature
                    if source:
                        store_info["used"] = store_dir.name
                        store_info["source"] = source
                if pending:
                    collected.extend(pending)
                if not candidates:
                    store_info = {"used": "", "source": ""}
            except Exception as exc:  # noqa: BLE001 - 读不到就只靠总线
                self._warn_throttled("读取宿主对话存储失败：{}", exc)
                store_info = {"error": f"{type(exc).__name__}: {exc}"}

        # 先把各来源的重复项合并、按对话规律补齐角色，再过滤系统消息
        collected = harvest.resolve_roles(
            collected,
            master_name=self.cfg.master_name,
            catgirl_name=self.cfg.catgirl_name,
        )
        # 归属：轮次自带（宿主存储目录名 / meta.lanlan）优先，判不出来跟随当前角色——
        # 保证没切换角色时一切照旧记到当前角色，叙白的实时能力不受影响。
        current = self._sync_archive() or self._current_archive()
        for turn in collected:
            turn.character = self._turn_archive(turn) or current
        # 猫娘变猫 / 被叫回来：只看当前档案的系统提示，别被别的角色带偏
        current_turns = [turn for turn in collected if turn.character == current]
        try:
            self._note_cat_sleep(current_turns)
        except Exception:  # noqa: BLE001 - 信号解析失败不影响采集
            pass
        if not self.cfg.capture_all_sources:
            collected = [turn for turn in collected if turn.role != "system"]
            current_turns = [turn for turn in current_turns if turn.role != "system"]

        # 新轮次必须在入库前算好，并交给 L0 路由（@message 本机从不触发时的主入口）。
        # 水位按角色各记一份：第一次见到的档案直接以它自己的最新时间为起点，不重放旧消息。
        fresh: list[Turn] = []
        for turn in current_turns:
            mark = float(
                self._harvest_seen_ts.get(turn.character) or self._started_at
            )
            if float(getattr(turn, "ts", 0) or 0) > mark:
                fresh.append(turn)
        added = self._ingest(collected)
        routed_user = 0
        if fresh:
            for turn in fresh:
                name = turn.character or current
                self._harvest_seen_ts[name] = max(
                    float(self._harvest_seen_ts.get(name) or 0.0),
                    float(turn.ts or 0),
                )
            route_result = self._route_chat_turn(fresh, ingest=False)
            if any(turn.role in (ROLE_USER, ROLE_UNKNOWN) for turn in fresh):
                if not route_result.get("duplicate"):
                    routed_user = 1
        if notes:
            self._warn_throttled("总线读取部分失败：{}", "；".join(notes))
        return {
            "polled": len(collected),
            "added": sum(added.values()),
            "days": added,
            "notes": notes,
            "host_store": store_info,
            "routed_user": routed_user,
        }

    def _capture_status(self) -> dict:
        """采集来源概览（不读正文，供 status 入口与排障用）。"""

        status: dict[str, Any] = {
            "bus_memory": self.cfg.poll_memory_limit,
            "bus_conversations": self.cfg.poll_conversation_limit,
            "archive": self._archive,
            "archives": self._archives.list_names() if self._archives else [],
            "host_store_enabled": self.cfg.read_host_memory_store,
        }
        if self.user_data_root is None:
            status["host_store"] = "user_data_root 未知"
            return status
        try:
            stores = host_store.find_character_stores(self.user_data_root)
            active = host_store.select_store(self.user_data_root, self.cfg.memory_store_character)
            status["stores"] = [store.name for store in stores]
            status["active_store"] = active.name if active else ""
            if active is not None:
                _, source = host_store.read_store(active, limit=1)
                status["active_store_source"] = source or "(空)"
        except Exception as exc:  # noqa: BLE001
            status["error"] = f"{type(exc).__name__}: {exc}"
        return status

    async def _probe_bus(self, *, sample: int = 2) -> dict:
        """诊断：摊开总线记录的字段名与识别结果（不写入任何记录）。

        宿主版本之间总线载荷的字段名并不统一，这个入口让排障不必靠猜：
        它显示"记录里有哪些字段、被识别成了谁说的话"。
        """

        bus = getattr(self.ctx, "bus", None)
        report: dict[str, Any] = {
            "available": {},
            "counts": {},
            "memory_keys": [],
            "conversations_keys": [],
            "messages_keys": [],
            "detected": [],
            "errors": [],
        }
        targets = (
            (
                "memory",
                getattr(bus, "memory", None),
                [
                    {"bucket_id": "default", "limit": self.cfg.poll_memory_limit, "timeout": 1.0},
                    {},
                ],
                "user",
            ),
            (
                "conversations",
                getattr(bus, "conversations", None),
                [{"max_count": 20}, {}],
                "unknown",
            ),
            # 只探测不采集：message plane 上混着插件/HUD 消息，直接收会污染章节
            (
                "messages",
                getattr(bus, "messages", None),
                [{"max_count": 20}, {}],
                "unknown",
            ),
        )
        limit = max(1, min(int(sample or 2), 20))
        for label, holder, attempts, default_role in targets:
            getter = getattr(holder, "get", None) if holder is not None else None
            report["available"][label] = callable(getter)
            if not callable(getter):
                continue
            records, error = await self._read_bus(getter, attempts)
            if error:
                report["errors"].append(f"{label}: {error}")
            report["counts"][label] = len(records)
            keys: set[str] = set()
            for record in records[:limit]:
                mapping = harvest.unwrap_record(record)
                if isinstance(mapping, Mapping):
                    keys.update(str(key) for key in mapping.keys())
                turn = harvest.turn_from_payload(
                    record, source=f"bus.{label}", default_role=default_role
                )
                if turn is not None:
                    preview = turn.text[:120]
                elif isinstance(mapping, Mapping):
                    preview = str(dict(mapping))[:200]
                else:
                    preview = str(record)[:200]
                report["detected"].append(
                    {
                        "source": label,
                        "role": turn.role if turn is not None else "(未识别)",
                        "speaker": turn.speaker if turn is not None else "",
                        "preview": preview,
                        "fields": harvest.describe_record(record),
                    }
                )
            report[f"{label}_keys"] = sorted(keys)

        # 宿主自己的对话存储：最能说明"猫娘的话为什么没记到"的一段
        if self.user_data_root is not None:
            try:
                store_turns, store_info = host_store.read_active_store(
                    self.user_data_root,
                    wanted=self.cfg.memory_store_character,
                    limit=limit,
                )
                report["host_store"] = dict(store_info)
                report["host_store"]["detected"] = [
                    {
                        "role": turn.role,
                        "speaker": turn.speaker,
                        "preview": turn.text[:120],
                        "source": turn.source,
                    }
                    for turn in store_turns[-limit:]
                ]
            except Exception as exc:  # noqa: BLE001
                report["host_store"] = {"error": f"{type(exc).__name__}: {exc}"}
        else:
            report["host_store"] = {"error": "user_data_root 未知"}
        return report

    def _normalize_day(self, value: str | None) -> str:
        """把用户输入的日期收敛成 YYYY-MM-DD；非法返回空串。

        除了 ``YYYY-MM-DD`` / ``YYYY/MM/DD`` / ``YYYY.MM.DD`` / ``YYYYMMDD``，
        还接受自然中文表达：今天/昨天/前天、10月7号、七月七日、2026年10月7日
        （月/日/年份里的中文数字也会被识别）。
        """

        text = str(value or "").strip()
        if not text:
            return ""
        for fmt in ("%Y-%m-%d", "%Y/%m/%d", "%Y.%m.%d", "%Y%m%d"):
            try:
                return time.strftime("%Y-%m-%d", time.strptime(text, fmt))
            except ValueError:
                continue
        return _normalize_day_text(text)

    def _day_with_data(self, day: str) -> str:
        """同月同日有记录的年份里挑一个：模型常把年份写错，这里纠正一次。"""

        if not day or self.store is None or len(day) != 10:
            return day
        if self._turns_for(day):
            return day
        month_day = day[4:]
        try:
            given_year = int(day[:4])
        except ValueError:
            return day
        candidates = [time.localtime().tm_year]
        for delta in (1, -1, 2, -2):
            candidates.append(given_year + delta)
        for year in candidates:
            alt = f"{year:04d}{month_day}"
            if alt != day and self._turns_for(alt):
                return alt
        return day

    def _chapter_title(self, day: str, index: int | None = None) -> str:
        """章节标题：手动设置 > 模型建议 > 从备忘录取随机一条 > 默认格式。"""

        if index is None:
            index = self.store.day_index(day)
        try:
            default = self.cfg.chapter_title_format.format(
                index=index, date=day, chapter=index
            )
        except (KeyError, IndexError, ValueError):
            default = f"第 {index} 章 · {day}"
        suggested = ""
        if bool(getattr(self.cfg, "chapter_use_suggested_title", False)):
            try:
                suggested = memories_mod.title_suggestion(
                    memories_mod.path_for(self._archive_root()), day
                )
            except OSError:
                suggested = ""
        return memo_mod.effective_title(
            self.store,
            day,
            auto_from_memo=bool(self.cfg.auto_title_from_memo),
            default=default,
            suggested=suggested,
        )

    def _chapter_text(self, day: str, *, write: bool = True) -> str:
        """读某天章节；缺文件时按需编排（``write`` 为真则顺手落盘）。

        章节不再由定时器提前生成：只有真要读它时才排版，没人看的旧日期
        连一个文件都不会产生。
        """

        if self.store is None or not day:
            return ""
        existing = self.store.read_chapter(day)
        if existing is not None:
            return existing
        turns = self._turns_for(day)
        if not turns:
            return ""
        markdown = chapter_mod.build_chapter(
            day,
            turns,
            self.cfg,
            index=self.store.day_index(day),
            title=self._chapter_title(day),
        )
        if write:
            self.store.write_chapter(day, markdown)
        return markdown

    # ── 日包：同一份素材，多次调用（缓存命中优先）─────────────────────

    def _material_for(self, day: str, turns, stats, memo_text: str = "") -> str:
        """取当天素材包：首次生成并落盘，之后只读，保证同一天逐字节不变。

        旧版素材包（v1 混了备忘录）不是「对话原话」分支时，按当前格式临时重建一份
        使用，但不覆盖已落盘的旧文件；重建结果对同一天是确定性的，仍可命中前缀缓存。
        """

        def builder():
            return material_mod.build(day, turns, stats, self.cfg, memo=memo_text)
        text, sha, created = material_mod.load_or_build(
            self._archive_root(), day, builder
        )
        if created:
            self.logger.info(
                "{} 素材包已生成：{} 字（sha1 {}），当天所有任务共用这份前缀", day, len(text), sha
            )
            return text
        expected = f"【素材包 {material_mod.PACK_VERSION}·对话原话】"
        if not text.startswith(expected):
            self._warn_throttled("{} 旧素材包不是当前对话原话版本，按配置临时重建（不覆盖旧文件）", day)
            return material_mod.build(day, turns, stats, self.cfg, memo=memo_text)
        return text

    def _material_text(self, day: str, turns, stats, memo_text: str = "") -> str:
        """已结束的日期落盘复用（缓存靠它）；今天的临时用不落盘，免得把半天的素材冻住。"""

        if day < local_day_key():
            return self._material_for(day, turns, stats, memo_text)
        return material_mod.build(day, turns, stats, self.cfg, memo=memo_text)

    def _completed_day_material(self, day: str, memo_text: str = "") -> str:
        """某天已结束时的共享素材包；没有原话/不是过去日期返回空串。"""

        if self.store is None or not day or day >= local_day_key():
            return ""
        raw = self.store.load_turns(day)
        if not raw:
            return ""
        turns = harvest.resolve_roles(
            raw, master_name=self.cfg.master_name, catgirl_name=self.cfg.catgirl_name
        )
        stats = diary_mod.analyze_day(day, turns, self.cfg)
        return self._material_for(day, turns, stats, memo_text)

    def _memo_branch_decision(
        self, day: str, memo_text: str = "", turns: Any = None
    ) -> tuple[str, str]:
        """决定当天走备忘录还是对话分支，返回 ``(branch, reason)``。

        选 ``memor`` 但没抓到备忘录、只抓到前情提要、或长度明显撑不起当天对话时，
        直接切到 ``transcript``，避免拿一份残缺备忘录去写标题/记忆卡/日记。
        """

        source = str(getattr(self.cfg, "diary_source", "memor") or "memor").lower()
        if source == "transcript":
            return "transcript", "config_transcript"
        memo = str(memo_text or "").strip()
        if self.store is not None and not memo:
            memo = (memo_mod.read(self.store, day) or "").strip()
        if turns is None and self.store is not None:
            turns = harvest.resolve_roles(
                self.store.load_turns(day),
                master_name=self.cfg.master_name,
                catgirl_name=self.cfg.catgirl_name,
            )
        turn_count = sum(
            1 for turn in (turns or []) if turn.role in (ROLE_USER, ROLE_ASSISTANT)
        )
        enough, reason = memo_mod.memo_is_sufficient(memo, turn_count)
        if enough:
            return "memor", "memor_ok"
        self._warn_throttled(
            "[memo] {} 备忘录不足（{}，{} 句对话），切换到对话生成",
            day,
            reason,
            turn_count,
        )
        return "transcript", reason

    def _day_branch_material(self, day: str, memo_text: str = "") -> str:
        """按 ``diary_source`` 取当天唯一素材：备忘录路线只给备忘录，对话路线只给原话。

        手动生成记忆卡等单日任务也必须走这里，保证同一天的标题/记忆卡/日记
        跟配置走同一条分支，而不是各用各的素材。
        """

        if self.store is None or not day:
            return ""
        turns = harvest.resolve_roles(
            self.store.load_turns(day),
            master_name=self.cfg.master_name,
            catgirl_name=self.cfg.catgirl_name,
        )
        stats = diary_mod.analyze_day(day, turns, self.cfg)
        memo = str(memo_text or memo_mod.read(self.store, day) or "").strip()
        branch, _reason = self._memo_branch_decision(day, memo, turns)
        if branch == "memor":
            return material_mod.build_memo_pack(day, stats, memo, self.cfg)
        if not turns:
            return ""
        if day >= local_day_key():
            return material_mod.build(day, turns, stats, self.cfg)
        return self._material_for(day, turns, stats, "")

    def _record_llm_call(
        self,
        day: str,
        label: str,
        meta: Mapping[str, Any] | None,
        *,
        ok: bool,
        reason: str = "",
        attempts: int = 1,
        ms: int = 0,
    ) -> None:
        """把每次调用（含缓存命中量/耗时/估算费用）追加到 ``data/llm_calls.jsonl``。"""

        meta = meta or {}
        prompt = int(meta.get("prompt_tokens") or 0)
        cached = int(meta.get("cached_tokens") or 0)
        completion = int(meta.get("completion_tokens") or 0)
        miss = max(0, prompt - cached)
        record = {
            "ts": round(time.time(), 3),
            "day": day,
            "task": label,
            "prompt_tokens": meta.get("prompt_tokens"),
            "cached_tokens": cached,
            "cache_miss_tokens": miss if prompt else None,
            "completion_tokens": meta.get("completion_tokens"),
            "ms": int(ms or 0),
            "attempts": int(attempts or 1),
            "ok": bool(ok),
            "reason": reason or "",
        }
        try:
            record["cost_cny"] = round(self._llm_cost_cny(cached, miss, completion), 6)
        except Exception:  # noqa: BLE001 - 价格算不出来就只记 token
            record["cost_cny"] = None
        # 日包内累计，收尾时打一行「缓存命中率 + 花费」，方便核对省钱效果
        if label != "probe" and self._pack_stats_day == day and self._pack_stats:
            stats = self._pack_stats
            stats["calls"] = int(stats.get("calls") or 0) + 1
            stats["prompt"] = int(stats.get("prompt") or 0) + prompt
            stats["cached"] = int(stats.get("cached") or 0) + cached
            stats["completion"] = int(stats.get("completion") or 0) + completion
            stats["cost"] = float(stats.get("cost") or 0.0) + float(record["cost_cny"] or 0.0)
        try:
            path = Path(self.data_root) / "llm_calls.jsonl"
            path.parent.mkdir(parents=True, exist_ok=True)
            with self._llm_calls_lock:
                self._trim_llm_calls(path)
                with path.open("a", encoding="utf-8") as handle:
                    handle.write(json.dumps(record, ensure_ascii=False) + "\n")
        except Exception as exc:  # noqa: BLE001 - 记账失败不影响主流程
            self.logger.debug("写 llm_calls.jsonl 失败：{}", exc)

    @staticmethod
    def _trim_llm_calls(path: Path) -> None:
        """日志超过 ``LLM_CALLS_MAX_BYTES`` 时只留最近 ``LLM_CALLS_KEEP_LINES`` 行。

        不改写小文件（绝大多数情况只 stat 一次），裁剪用「写临时文件再 replace」，
        和章节/日记一样避免半截文件。
        """

        try:
            if path.stat().st_size < LLM_CALLS_MAX_BYTES:
                return
            lines = path.read_text(encoding="utf-8").splitlines()
        except OSError:
            return
        if len(lines) <= LLM_CALLS_KEEP_LINES:
            return
        temp = path.with_name(path.name + ".tmp")
        try:
            temp.write_text(
                "\n".join(lines[-LLM_CALLS_KEEP_LINES:]) + "\n", encoding="utf-8"
            )
            os.replace(temp, path)
        except OSError:
            try:
                temp.unlink(missing_ok=True)
            except OSError:
                pass

    def _llm_price(self) -> tuple[float, float, float]:
        """模型单价（元 / 百万 token）：缓存命中输入、未命中输入、输出。"""

        def _value(key: str, default: float) -> float:
            try:
                return float(getattr(self.cfg, key, default))
            except (TypeError, ValueError):
                return default

        return (
            _value("price_cache_hit", 0.5),
            _value("price_cache_miss", 4.0),
            _value("price_output", 12.0),
        )

    def _llm_cost_cny(self, cached: int, miss: int, completion: int) -> float:
        """按配置单价估算一次调用的花费（元）。"""

        hit_price, miss_price, out_price = self._llm_price()
        return (
            cached * hit_price + miss * miss_price + completion * out_price
        ) / 1_000_000

    def _allow_manual_llm(self, seconds: float = 3600.0) -> None:
        """手动触发的模型任务：接下来一段时间允许无视 18-21 点时间窗。"""

        try:
            until = time.time() + float(seconds)
        except (TypeError, ValueError):
            until = time.time() + 3600.0
        self._manual_llm_until = max(self._manual_llm_until, until)

    def _llm_gate(self) -> tuple[bool, str]:
        """模型调用总闸：18-21 点窗口或手动放行期内才放行。"""

        if _in_finalize_window():
            return True, "window"
        if time.time() < self._manual_llm_until:
            return True, "manual"
        return False, "outside_window"

    #: 刚启动/重载后的静默期：后台定时任务先不跑，避免反复重载就反复烧模型。
    BOOT_QUIET_SECONDS = 300.0

    def _in_boot_quiet(self) -> bool:
        """启动后的静默期里，后台整理任务不主动跑（手动入口不受影响）。"""

        return bool(self._booted_at) and (time.time() - self._booted_at) < self.BOOT_QUIET_SECONDS

    def _restore_model_probe(self) -> None:
        """重载/重启后沿用当天已确认的探活结果，不再重复「开工探测」。"""

        if self.store is None:
            return
        try:
            info = self.store.load_state().get("model_probe") or {}
        except Exception:  # noqa: BLE001 - 状态读不到就当没探过
            return
        today = local_day_key()
        model_id = str(getattr(self.llm_endpoint, "model", "") or "")
        if str(info.get("day") or "") != today or str(info.get("model") or "") != model_id:
            return
        ok = bool(info.get("ok"))
        ts = float(info.get("ts") or 0.0)
        # 失败只沿用 2 分钟（和内存里的失败缓存一致），太久了就重新探一次。
        if not ok and (time.time() - ts) >= 120:
            return
        self._model_probe_ok = ok
        self._model_probe_day = today
        self._model_probe_model = model_id
        self._model_probe_at = ts
        self._model_probe_reason = "" if ok else "restored:probe_failed"

    def _remember_model_probe(self, day: str, model_id: str, ok: bool) -> None:
        """把今天的探活结果写进 state.json，重载后不必再探一次。"""

        if self.store is None:
            return

        def _apply(fresh: dict) -> None:
            fresh["model_probe"] = {
                "day": day,
                "model": model_id,
                "ts": time.time(),
                "ok": bool(ok),
            }

        try:
            self.store.update_state(_apply)
        except Exception as exc:  # noqa: BLE001 - 记不住只是多探一次，不影响整理
            self._warn_throttled("记录模型探活结果失败：{}", exc)

    async def _ensure_model_alive(self, *, ttl_fail: float = 120.0) -> tuple[bool, str]:
        """动整理任务前先发一句最小请求探活（一天最多一次成功探活）。

        成功一次就当作「今天这个模型的开工确认」：同一天、同一模型不再重复探活，
        结果同时写进 state.json，插件重载也不会再探一遍。
        失败只缓存 ``ttl_fail`` 秒，限流/网络恢复后能马上再试。
        """

        now = time.time()
        self._refresh_llm()
        model_id = str(getattr(self.llm_endpoint, "model", "") or "")
        today = local_day_key(now)
        if (
            self._model_probe_ok
            and self._model_probe_day == today
            and self._model_probe_model == model_id
        ):
            return True, ""
        if (
            not self._model_probe_ok
            and self._model_probe_at
            and (now - self._model_probe_at) < ttl_fail
        ):
            return False, self._model_probe_reason
        if self.llm_endpoint is None:
            self._model_probe_ok = False
            self._model_probe_reason = self.llm_reason
            self._model_probe_at = now
            return False, self.llm_reason
        meta: dict[str, Any] = {}
        started = time.perf_counter()
        text, reason = await llm_mod.achat_completion(
            self.llm_endpoint,
            "只回复两个字：在。",
            timeout=min(float(self.cfg.llm_timeout_seconds), 15.0),
            temperature=0.0,
            logger=self.logger,
            meta=meta,
        )
        self._record_llm_call(
            local_day_key(),
            "probe",
            meta,
            ok=bool(text),
            reason=reason,
            attempts=1,
            ms=int((time.perf_counter() - started) * 1000),
        )
        self._model_probe_ok = bool(text)
        self._model_probe_reason = "" if text else (reason or "empty")
        self._model_probe_at = time.time()
        if text:
            self._model_probe_day = today
            self._model_probe_model = model_id
            self._remember_model_probe(today, model_id, True)
        else:
            self._remember_model_probe(today, model_id, False)
            self.logger.warning(
                "模型探活失败：{}，这一批整理先不跑", self._model_probe_reason
            )
        return self._model_probe_ok, self._model_probe_reason

    async def _llm_task(
        self,
        *,
        day: str,
        task: str,
        material: str,
        label: str,
        timeout: float | None = None,
        temperature: float = 0.3,
        attempts: int | None = None,
    ) -> tuple[str | None, str, int]:
        """一次「system + 素材前缀 + 任务尾巴」调用，自带重试与记账。"""

        allowed, _gate = self._llm_gate()
        if not allowed:
            # 非 18-21 点、也没有手动放行：后台任务直接放弃，不碰模型
            self.logger.info(
                "{} {}：模型调用被时间窗拦下（18-21 点外，需手动触发）", day, label
            )
            return None, "outside_window", 0
        meta: dict[str, Any] = {}
        started = time.perf_counter()
        text, reason, used = await llm_mod.achat_completion_with_retry(
            self.llm_endpoint,
            material + "\n" + task,
            attempts=int(attempts or self.cfg.llm_retry_attempts or 3),
            timeout=float(timeout or min(self.cfg.llm_timeout_seconds, 90.0)),
            temperature=temperature,
            logger=self.logger,
            retry_delay=2.0,
            system=tasks_mod.SYSTEM,
            meta=meta,
        )
        self._record_llm_call(
            day,
            label,
            meta,
            ok=bool(text),
            reason=reason,
            attempts=used,
            ms=int((time.perf_counter() - started) * 1000),
        )
        if meta.get("cached_tokens"):
            self.logger.debug(
                "{} {}：缓存命中 {}/{} prompt token",
                day, label, meta.get("cached_tokens"), meta.get("prompt_tokens"),
            )
        return text, reason, used

    async def _llm_diary(
        self, day: str, prepared: dict, *, material: str | None = None
    ) -> tuple[str | None, str]:
        """写日记的模型调度：默认「先出骨架 → 逐段写」。

        为什么分段：DeepSeek 按**前缀**自动缓存，命中部分只算缓存价。这里把
        人设规范放 ``system``（跨天不变），把当天素材包放 user 前缀（同一天不变），
        每刀只在末尾追加一句不同的小指令，于是第 2 刀起素材全命中缓存，
        连续多次调用几乎不增加成本；单刀输出短，也不会因为一次超时把整天日记丢掉。

        ``material`` 由日包传入时直接复用那份已落盘的素材（与标题/备忘录/记忆卡
        逐字节相同），保证缓存命中；``diary_segments <= 1`` 时退回整篇一次生成。
        """

        endpoint = self.llm_endpoint
        if endpoint is None:
            return None, "no_model"

        segment_count = int(getattr(self.cfg, "diary_segments", 1) or 1)
        stats = prepared.get("stats")
        if stats is not None:
            memo_text = str(prepared.get("memo") or "").strip()
            branch = str(prepared.get("branch") or "").strip()
            if branch not in ("memor", "transcript"):
                branch, _reason = self._memo_branch_decision(
                    day, memo_text, prepared.get("turns") or []
                )
            if branch == "memor" and memo_text:
                # 备忘录路线：只用统计 + 当天备忘录，不附对话原话
                material = material_mod.build_memo_pack(day, stats, memo_text, self.cfg)
            elif not material:
                # 对话原话路线：只用统计 + 当天原话
                material = self._material_text(
                    day, prepared.get("turns") or [], stats, memo_text
                )
        timeout = float(self.cfg.llm_timeout_seconds)

        async def _whole(reason_note: str = "") -> tuple[str | None, str]:
            # 整篇一次生成也走同一份素材 + SYSTEM，与标题/卡片/分段共用前缀缓存
            text, reason, _ = await self._llm_task(
                day=day,
                task=tasks_mod.diary_full_task(self.cfg),
                material=material or "",
                label="diary_single",
                timeout=timeout,
                temperature=self.cfg.llm_temperature,
                attempts=1,
            )
            return text, reason

        if segment_count <= 1 or stats is None:
            return await _whole()

        outline, reason, _ = await self._llm_task(
            day=day,
            task=tasks_mod.diary_outline_task(self.cfg, segments=segment_count),
            material=material or "",
            label="diary_outline",
            timeout=min(timeout, 60.0),
            temperature=self.cfg.llm_temperature,
            attempts=2,
        )
        if not outline:
            self.logger.warning("{} 日记骨架失败（{}），退回整篇生成", day, reason)
            return await _whole("outline_failed")

        hints = diary_mod.parse_outline(outline, segment_count)
        if not hints:
            self.logger.warning(
                "{} 日记骨架解析不出 {} 行时间线，退回整篇生成：{}",
                day, segment_count, outline[:120],
            )
            return await _whole("outline_unparsed")

        segment_chars = tasks_mod.diary_segment_budget(self.cfg, segment_count)
        parts: list[str] = []
        for index, hint in enumerate(hints, start=1):
            text, reason, _ = await self._llm_task(
                day=day,
                task=tasks_mod.diary_segment_task(
                    self.cfg,
                    index,
                    segment_count,
                    hint,
                    chars=segment_chars,
                    outline_lines=hints,
                    previous_text="\n\n".join(parts),
                ),
                material=material or "",
                label=f"diary_seg{index}",
                timeout=timeout,
                temperature=self.cfg.llm_temperature,
                attempts=2,
            )
            if not text:
                self.logger.warning(
                    "{} 日记第 {}/{} 段失败（{}），退回整篇生成",
                    day, index, segment_count, reason,
                )
                return await _whole("segment_failed")
            parts.append(text.strip())

        keywords = "、".join(term for term, _ in stats.keywords[:5])
        body = "\n\n".join(parts)
        self.logger.info(
            "{} 日记分段写完：{} 段（每段约 {} 字，全篇上限 {} 字），模型调用 {} 次",
            day, len(parts), segment_chars, tasks_mod.diary_word_limit(self.cfg), len(parts) + 1,
        )
        return f"心情：{stats.mood_label}\n关键词：{keywords}\n---\n{body}", ""

    def _memo_tidy_quota_ok(self, day: str) -> bool:
        """自动整理配额：同一日期、同一本地日期只允许跑一次模型。"""

        if self.store is None:
            return False
        marks = dict(self.store.load_state().get("memo_tidy_attempt") or {})
        return str(marks.get(day) or "") != local_day_key()

    def _mark_memo_tidy_attempt(self, day: str) -> None:
        """记下某天今天已经自动整理过一次（失败也不当天重试）。"""

        if self.store is None:
            return

        def _apply(fresh: dict) -> None:
            marks = dict(fresh.get("memo_tidy_attempt") or {})
            marks[day] = local_day_key()
            fresh["memo_tidy_attempt"] = {key: marks[key] for key in sorted(marks)[-30:]}

        self.store.update_state(_apply)

    async def _run_day_pack(
        self,
        day: str | None = None,
        *,
        with_title: bool = True,
        with_memo: bool = True,
        with_cards: bool = True,
        with_diary: bool = True,
        slow: bool = False,
    ) -> dict:
        """「前一天」的整理总包：备忘录补充 → 备忘录整理 → 标题 → 记忆卡 → 日记。

        约束（缓存与可复现的前提）：
        - 只处理 ``day < 今天`` 里**指定的一天**，调用方默认传昨天；
        - 先把素材包落盘（此后不再重建），所有任务共用同一段逐字节相同的前缀，
          第一刀付全价、其余各刀命中前缀缓存；
        - 按依赖排序：先补齐/整理备忘录，再从同一素材出标题、记忆卡、日记；
        - 逐个任务串行执行，单任务失败只重试它自己，不牵连其他任务；
        - 已完成的环节跳过，失败的下个心跳继续（素材仍相同，缓存继续命中）。
        """

        if self.store is None:
            return {"day": day or "", "status": "not_ready"}
        day = day or local_day_key(time.time() - 86400)
        if not day < local_day_key():
            return {"day": day, "status": "skipped", "reason": "not_finished_day"}

        raw_turns = await asyncio.to_thread(self.store.load_turns, day)
        if not raw_turns:
            return {"day": day, "status": "skipped", "reason": "no_turns"}

        self._refresh_llm()
        if self.llm_endpoint is None:
            return {"day": day, "status": "skipped", "reason": "no_llm"}
        alive, probe_reason = await self._ensure_model_alive()
        if not alive:
            return {
                "day": day,
                "status": "skipped",
                "reason": f"model_unhealthy:{probe_reason}",
            }

        turns = harvest.resolve_roles(
            raw_turns, master_name=self.cfg.master_name, catgirl_name=self.cfg.catgirl_name
        )
        stats = diary_mod.analyze_day(day, turns, self.cfg)
        memo_text = memo_mod.read(self.store, day)

        result: dict[str, Any] = {"day": day, "status": "done", "tasks": {}}
        # 这一包所有任务共用同一份素材前缀，统计缓存命中便于核对省钱效果
        self._pack_stats_day = day
        self._pack_stats = {"calls": 0, "prompt": 0, "cached": 0, "completion": 0, "cost": 0.0}
        memories_path = memories_mod.path_for(self._archive_root())
        # 历史补录的老日期素材普遍更长（1 万 token 以上），预填充就要一两分钟，
        # 沿用日常超时会让第一次调用必然打空，所以补录时单独放宽。
        task_timeout = max(float(self.cfg.llm_timeout_seconds), 240.0) if slow else float(self.cfg.llm_timeout_seconds)

        # 素材选择（整天一条路线）：
        #   memor      = 使用备忘录：整理备忘录 → 标题/记忆卡/日记全用整理后的备忘录；
        #   transcript = 使用对话：原记录藏进隐藏存档 → 对话重构备忘录 → 标题/记忆卡/日记全用对话。
        # 两条路线素材完全分开，互不混用。
        branch, branch_reason = self._memo_branch_decision(day, memo_text, turns)
        result["branch"] = branch
        if branch_reason not in ("memor_ok", "config_transcript"):
            result["branch_reason"] = branch_reason

        # 1) 分支 2：先归档原记录（同一份备忘录文件的隐藏区），再用对话重构备忘录
        if branch == "transcript" and with_memo:
            archived = memo_mod.archive_records(self.store, day)
            if archived:
                self.logger.info("{} 原备忘录记录已转入隐藏存档（{} 字）", day, len(archived))
            rebuilt, rebuild_err, _ = await self._regenerate_memo_from_dialogue(
                day, memo_mod.read(self.store, day)
            )
            pending = list((self.store.load_state().get("memo_rebuild_pending") or []))
            if rebuilt:
                memo_text = memo_mod.read(self.store, day)
                result["tasks"]["memo_rebuild"] = "ok" if not rebuild_err else f"partial:{rebuild_err}"
                if day in pending:
                    self.store.update_state(
                        lambda fresh: fresh.__setitem__(
                            "memo_rebuild_pending",
                            [d for d in pending if d != day][-10:],
                        )
                    )
            else:
                # 重建失败：把隐藏存档里的原记录恢复回可见区，别让备忘录只剩前情提要；
                # 记下待重试，下次 finalize 心跳再试（直到成功或当天次数用尽）
                memo_mod.restore_archived(self.store, day)
                memo_text = memo_mod.read(self.store, day)
                result["tasks"]["memo_rebuild"] = f"failed:{rebuild_err}"
                self.logger.warning("{} 对话重构备忘录失败（{}），已恢复原记录", day, rebuild_err)
                self.store.update_state(
                    lambda fresh: fresh.__setitem__(
                        "memo_rebuild_pending", (pending + [day])[-10:]
                    )
                )
        else:
            result["tasks"]["memo_rebuild"] = "skipped"

        # 2) 备忘录整理（只做去重 + 改写概括，不改事实；差太多就放弃）
        # 整理只看备忘录本身，不传对话素材，省掉一整份对话前缀的 token。
        tidied_now = False
        state = self.store.load_state()
        if branch == "transcript":
            # 对话分支已经用对话重构过备忘录，不再重复整理一遍
            result["tasks"]["memo"] = "skipped:transcript"
        elif not with_memo or not memo_text or memo_mod.read_tidy_mark(self.store, day):
            result["tasks"]["memo"] = "skipped"
        elif day in {str(x) for x in (state.get("memo_tidy_pause_days") or [])}:
            # 手动暂停某一天的自动整理（状态文件 memo_tidy_pause_days），方便人工测试
            result["tasks"]["memo"] = "skipped:paused"
            self.logger.info("{} 备忘录整理已暂停（memo_tidy_pause_days），跳过自动整理", day)
        elif not self._memo_tidy_quota_ok(day):
            # 自动整理一天只跑一次：同一日期今天已经试过就不再重复烧模型
            result["tasks"]["memo"] = "skipped:once"
            self.logger.info("{} 今天已经自动整理过一次备忘录，跳过", day)
        else:
            self._mark_memo_tidy_attempt(day)
            text, reason, _ = await self._llm_task(
                day=day,
                task=tasks_mod.memo_task(day, memo_text),
                material="",
                label="memo",
                timeout=task_timeout,
                temperature=0.3,
            )
            cleaned = tasks_mod.parse_memo(text or "")
            memo_preface, memo_records = memo_mod.split_sections(memo_text)
            overlap_base = memo_records if (memo_preface and memo_records) else memo_text
            if not cleaned:
                result["tasks"]["memo"] = f"failed:{reason or 'empty'}"
            elif _text_overlap(overlap_base, cleaned) < MEMO_MIN_OVERLAP:
                self.logger.warning("{} 整理结果与原备忘录差异过大，已放弃写回", day)
                result["tasks"]["memo"] = "failed:too_different"
            else:
                if memo_preface:
                    cleaned = memo_mod.compose(memo_preface, cleaned)
                memo_mod.write(self.store, day, cleaned)
                memo_mod.write_tidy_mark(
                    self.store, day, time.strftime("%Y-%m-%d %H:%M")
                )
                memo_text = memo_mod.read(self.store, day)
                tidied_now = True

                def _mark_done(fresh: dict) -> None:
                    days = list(fresh.get("auto_tidy_days") or []) + [day]
                    fresh["auto_tidy_days"] = days[-30:]
                    fails = fresh.get("auto_tidy_fail")
                    if isinstance(fails, dict):
                        fails.pop(day, None)

                self.store.update_state(_mark_done)
                result["tasks"]["memo"] = "ok"
                self.logger.info("{} 备忘录已整理：{} 字", day, len(cleaned))

        # 3) 当天任务共用同一份素材：备忘录路线=整理后的备忘录，对话路线=对话原话
        if branch == "memor":
            memo_text = memo_mod.read(self.store, day)
            material = material_mod.build_memo_pack(day, stats, memo_text, self.cfg)
        else:
            material = await asyncio.to_thread(self._material_for, day, turns, stats, "")

        # 4) 章节标题（与后面同一份素材前缀）
        if not with_title or memories_mod.title_suggestion(memories_path, day):
            result["tasks"]["title"] = "skipped"
        else:
            text, reason, _ = await self._llm_task(
                day=day,
                task=tasks_mod.title_task(day),
                material=material,
                label="title",
                timeout=60.0,
                temperature=0.4,
            )
            title = tasks_mod.parse_title(text or "")
            if title:
                memories_mod.save_title_suggestion(memories_path, day, title)
                result["tasks"]["title"] = "ok"
            else:
                result["tasks"]["title"] = f"failed:{reason or 'empty'}"

        # 5) 记忆卡（每天最多试一次，避免"这天确实没事"被反复重试）
        state = self.store.load_state()
        cards_now = [
            card
            for card in memories_mod.load(memories_path).get("cards", [])
            if str(card.get("day") or "") == day
        ]
        tried = set(state.get("pack_cards_days") or [])
        if not with_cards or cards_now or day in tried:
            result["tasks"]["cards"] = "skipped"
        else:
            text, reason, _ = await self._llm_task(
                day=day,
                task=tasks_mod.cards_task(
                    day,
                    min_cards=int(getattr(self.cfg, "cards_daily_min", 1) or 1),
                    max_cards=int(getattr(self.cfg, "cards_daily_max", 2) or 2),
                ),
                material=material,
                label="cards",
                timeout=task_timeout,
                temperature=0.3,
            )
            sections = tasks_mod.parse_cards(text or "")
            saved = 0
            try:
                saved = self._save_memory_cards(
                    day,
                    sections,
                    memo_text,
                    max_cards=int(getattr(self.cfg, "cards_daily_max", 2) or 2),
                )
            except Exception as exc:  # noqa: BLE001 - 卡片失败不影响其他任务
                self.logger.warning("{} 写入记忆卡失败：{}", day, exc)
            self.store.update_state(
                lambda fresh: fresh.__setitem__(
                    "pack_cards_days",
                    (list(fresh.get("pack_cards_days") or []) + [day])[-30:],
                )
            )
            result["tasks"]["cards"] = (
                f"ok:{saved}" if text else f"failed:{reason or 'empty'}"
            )

        # 6) 日记（整篇/分段都只用同一份素材前缀）
        if not with_diary or self.store.has_diary(day):
            result["tasks"]["diary"] = "skipped"
        else:
            prepared = {
                "turns": turns,
                "stats": stats,
                "memo": memo_text if branch == "memor" else "",
                "branch": branch,
            }
            llm_raw, reason = await self._llm_diary(day, prepared, material=material)
            if not llm_raw:
                result["tasks"]["diary"] = f"failed:{reason or 'empty'}"
                result["status"] = "partial"
            else:
                diary_markdown, info = diary_mod.compose_diary(
                    day, turns, self.cfg, llm_raw=llm_raw, llm_model=self.llm_endpoint.model
                )
                await asyncio.to_thread(self.store.write_diary, day, diary_markdown)
                result["tasks"]["diary"] = "ok"
                result["diary"] = {
                    "engine": info.get("engine"),
                    "chars": len(diary_markdown),
                    "mood": info.get("mood_label"),
                }
                self.logger.info(
                    "{} 日包写日记完成：{} 字（{}）",
                    day, len(diary_markdown), info.get("engine"),
                )

        if tidied_now:
            result["memo_tidied"] = True
        pack_stats = self._pack_stats or {}
        if int(pack_stats.get("calls") or 0):
            prompt_tokens = max(1, int(pack_stats.get("prompt") or 0))
            cached_tokens = int(pack_stats.get("cached") or 0)
            ratio = cached_tokens / prompt_tokens
            result["cache_hit_ratio"] = round(ratio, 3)
            self.logger.info(
                "{} 日包缓存：{}/{} prompt token 命中（{:.0%}），约 ¥{:.4f}（{} 次调用）",
                day,
                cached_tokens,
                prompt_tokens,
                ratio,
                float(pack_stats.get("cost") or 0.0),
                int(pack_stats.get("calls") or 0),
            )
        self._pack_stats_day = ""
        return result

    # ── 历史积压补录：半小时一天、每天上限 10 天 ─────────────────────

    def _backfill_candidates(self) -> list[str]:
        """还没整理好的日期（升序）：缺日记，或备忘录还没整理过。"""

        if self.store is None:
            return []
        today = local_day_key()
        pending: list[str] = []
        for day in self.store.list_raw_days():
            if day >= today:
                continue
            if not self.store.has_diary(day):
                pending.append(day)
            elif memo_mod.read(self.store, day).strip() and not memo_mod.read_tidy_mark(self.store, day):
                pending.append(day)
        return pending

    def _save_backfill(self, state: dict, job: dict) -> None:
        """只写回 ``backfill_job`` 一个键，避免整份覆盖别的定时器刚写的状态。"""

        self.store.update_state(lambda fresh: fresh.__setitem__("backfill_job", dict(job)))

    def _load_backfill(self, state: dict) -> dict:
        job = dict(state.get("backfill_job") or {})
        job.setdefault("auto", True)
        job.setdefault("done", [])
        job.setdefault("gave_up", {})
        job.setdefault("last_run_ts", 0.0)
        job.setdefault("last_check_ts", 0.0)
        job.setdefault("last_check_day", "")
        job.setdefault("catching_up", False)
        job.setdefault("last_result", "")
        job.setdefault("runs", [])
        return job

    def _record_backfill_run(
        self, state: dict, job: dict, *, done: list[str], failed: list[str], remaining: int
    ) -> None:
        """把每次补漏的结果写进运行记录（state 里保留最近 20 次）。"""

        runs = list(job.get("runs") or [])
        runs.append(
            {
                "ts": round(time.time(), 3),
                "time": time.strftime("%Y-%m-%d %H:%M"),
                "done": done[-50:],
                "failed": failed[-50:],
                "remaining": int(remaining),
            }
        )
        job["runs"] = runs[-20:]
        job["last_result"] = f"完成 {len(done)} 天 / 失败 {len(failed)} 天 / 剩余 {remaining} 天"
        self._save_backfill(state, job)
        self.logger.info(
            "历史补漏运行记录：完成 {} 天、失败 {} 天、剩余 {} 天", len(done), len(failed), remaining
        )

    async def _backfill_step(self) -> dict:
        """历史补漏：5 天一个周期，只在 18-21 点动模型。

        - 上次检查时间记在 state，每满 5 天才再查一次；
        - 插件中途没运行、错过周期时，下次窗口把漏掉的日期一起补上；
        - 一次最多补 BACKFILL_PER_RUN 天，没补完的标 ``catching_up``，下一拍继续；
        - 每天最多试 BACKFILL_MAX_TRIES 次，避免一个坏日期卡住整个队列。
        """

        if self.store is None:
            return {"status": "not_ready"}
        state = self.store.load_state()
        job = self._load_backfill(state)
        if not job.get("auto", True):
            return {"status": "idle", "reason": "auto_off"}

        now = time.time()
        last_check = float(job.get("last_check_ts") or 0.0)
        due = (now - last_check) >= BACKFILL_CHECK_SECONDS
        if not due and not job.get("catching_up"):
            return {
                "status": "idle",
                "next_in_seconds": int(max(0, BACKFILL_CHECK_SECONDS - (now - last_check))),
            }
        if not _in_finalize_window(now):
            return {"status": "waiting", "reason": "outside_window"}

        since_day = str(job.get("last_check_day") or local_day_key(now - BACKFILL_CHECK_SECONDS))
        gave_up = dict(job.get("gave_up") or {})
        candidates = [
            day
            for day in self._backfill_candidates()
            if day >= since_day and int(gave_up.get(day) or 0) < BACKFILL_MAX_TRIES
        ]
        if not candidates:
            job["last_check_ts"] = now
            job["last_check_day"] = local_day_key(now)
            job["catching_up"] = False
            self._record_backfill_run(state, job, done=[], failed=[], remaining=0)
            return {"status": "clean", "since_day": since_day}

        done: list[str] = []
        failed: list[str] = []
        tasks: dict = {}
        for day in candidates[:BACKFILL_PER_RUN]:
            if not _in_finalize_window():
                break
            try:
                pack = await self._run_day_pack(day, with_cards=False, slow=True)
                tasks[day] = pack.get("tasks") or {}
            except Exception as exc:  # noqa: BLE001 - 单天失败不拖垮队列
                self.logger.warning("历史补漏 {} 失败：{}", day, exc)
            if self.store.has_diary(day):
                done.append(day)
                gave_up.pop(day, None)
            else:
                gave_up[day] = int(gave_up.get(day) or 0) + 1
                failed.append(day)
            job["last_run_ts"] = time.time()

        job["gave_up"] = gave_up
        job["done"] = list(dict.fromkeys(list(job.get("done") or []) + done))[-4000:]
        remaining = [
            day
            for day in self._backfill_candidates()
            if day >= since_day and int(gave_up.get(day) or 0) < BACKFILL_MAX_TRIES
        ]
        job["catching_up"] = bool(remaining)
        if not remaining:
            job["last_check_ts"] = time.time()
            job["last_check_day"] = local_day_key()
        self._record_backfill_run(state, job, done=done, failed=failed, remaining=len(remaining))
        return {
            "status": "finished" if not remaining else "continue",
            "since_day": since_day,
            "done": done,
            "failed": failed,
            "remaining": len(remaining),
            "tasks": tasks,
        }

    @timer_interval(id="backfill_tick", seconds=3600, auto_start=True)
    async def backfill_tick(self, **_):
        """历史补漏心跳：每小时看一眼，满 5 天才查一次，18-21 点才真正动模型。"""

        if self._in_boot_quiet():
            return Ok({"status": "idle", "reason": "just_booted"})
        # 补漏同样只补当前档案：别的角色的历史等切回去时再补
        self._sync_archive()
        try:
            result = await self._backfill_step()
        except Exception as exc:  # noqa: BLE001 - 队列异常只记日志
            self.logger.warning("历史补漏心跳异常：{}", exc)
            return Ok({"status": "error", "reason": str(exc)})
        if result.get("status") not in ("idle", "waiting"):
            self.logger.info("backfill_tick：{}", result)
        return Ok(result)

    async def _build_day(
        self,
        day: str,
        *,
        with_diary: bool = True,
        use_llm: bool = True,
        force: bool = False,
        write_chapter: bool = True,
    ) -> dict:
        """生成某一天的章节（与可选日记），返回结果摘要。

        日记默认只在 ``with_diary`` 时生成——这样"生成今天的章节"不会顺带写日记，
        日记由专门的按钮或第二天的结算来写。

        同步的文件读写/排版放在线程里（``_prepare_day_build`` /
        ``_finish_day_build``），中间只把模型调用留在事件循环里等。
        """

        if self.store is None:
            raise SdkError("插件尚未初始化完成")

        prepared = await asyncio.to_thread(
            self._prepare_day_build,
            day,
            bool(with_diary),
            bool(use_llm),
            bool(force),
            bool(write_chapter),
        )
        if prepared is None:
            return {"day": day, "skipped": "already_built"}

        llm_raw: str | None = None
        llm_model = ""
        model_reason = ""
        if prepared["needs_diary"] and prepared["use_model"]:
            llm_raw, model_reason = await self._llm_diary(day, prepared)
            if llm_raw:
                llm_model = self.llm_endpoint.model
            else:
                # 模型这次没成：把探测结果记下来，面板就会显示"不可用"而非"可用"
                self.llm_probed = False
                self.llm_probe_reason = model_reason
                self.llm_probe_detail = llm_mod.reason_text(model_reason)
                self._warn_throttled("模型没有返回内容（{}），{} 的日记留空", model_reason, day)

        chapter_markdown, diary_markdown, diary_info = await asyncio.to_thread(
            self._finish_day_build, day, prepared, llm_raw, llm_model, model_reason
        )
        return {
            "day": day,
            "turns": len(prepared["turns"]),
            "chapter": {"chars": len(chapter_markdown), "path": str(self.store.chapter_path(day))},
            "diary": {
                "engine": diary_info.get("engine"),
                "engine_label": "语言模型" if diary_info.get("engine") == "llm" else "本地摘要",
                "model": diary_info.get("model", ""),
                "mood": diary_info.get("mood_label"),
                "keywords": (diary_info.get("keywords") or [])[:6],
                "chars": len(diary_markdown),
                "path": str(self.store.diary_path(day)),
                "skipped": diary_info.get("skipped"),
                "reason": diary_info.get("reason") or "",
                "detail": diary_info.get("detail") or "",
            },
        }

    def _prepare_day_build(
        self, day: str, with_diary: bool, use_llm: bool, force: bool, write_chapter: bool = True
    ) -> dict | None:
        """章节生成中不依赖模型的同步部分：读原话、定标题、写章节、备提示词。"""

        needs_chapter = force or not self.store.has_chapter(day)
        needs_diary = bool(with_diary) and (force or not self.store.has_diary(day))
        if not needs_chapter and not needs_diary:
            return None

        turns = harvest.resolve_roles(
            self.store.load_turns(day),
            master_name=self.cfg.master_name,
            catgirl_name=self.cfg.catgirl_name,
        )
        index = self.store.day_index(day)

        chapter_title = self._chapter_title(day, index)

        if needs_chapter:
            chapter_markdown = chapter_mod.build_chapter(
                day, turns, self.cfg, index=index, title=chapter_title
            )
            if write_chapter:
                self.store.write_chapter(day, chapter_markdown)
        else:
            chapter_markdown = self.store.read_chapter(day) or ""

        # 模型生成只走素材包 + 任务尾巴（见 _llm_diary），这里只准备统计与备忘录
        stats = None
        memo_text = ""
        use_model = bool(needs_diary and use_llm and self.llm_endpoint is not None)
        if use_model:
            stats = diary_mod.analyze_day(day, turns, self.cfg)
            memo_text = memo_mod.read(self.store, day)

        return {
            "turns": turns,
            "chapter_markdown": chapter_markdown,
            "needs_diary": needs_diary,
            "use_model": use_model,
            "stats": stats,
            "memo": memo_text,
        }

    def _finish_day_build(
        self,
        day: str,
        prepared: dict,
        llm_raw: str | None,
        llm_model: str,
        model_reason: str,
    ) -> tuple[str, str, dict]:
        """把模型回复编排成日记并落盘，重建目录。"""

        chapter_markdown = prepared["chapter_markdown"]
        turns = prepared["turns"]
        diary_markdown = ""
        diary_info: dict = {"engine": "", "model": "", "mood_label": "", "keywords": []}
        if prepared["needs_diary"]:
            if llm_raw:
                diary_markdown, diary_info = diary_mod.compose_diary(
                    day, turns, self.cfg, llm_raw=llm_raw, llm_model=llm_model
                )
                self.store.write_diary(day, diary_markdown)
            else:
                # 模型不可用：日记留空（不写文件），等模型可用后再生成；带原因便于界面提示
                diary_info = {
                    "engine": "",
                    "model": "",
                    "mood_label": "",
                    "keywords": [],
                    "skipped": "no_model",
                    "reason": model_reason or self.llm_probe_reason or "no_model",
                    "detail": llm_mod.reason_text(model_reason or self.llm_probe_reason or "no_model"),
                }

        self.store.write_indexes()

        self.logger.info(
            "{}：{} 句，章节 {} 字，日记 {}（{}）",
            day, len(turns), len(chapter_markdown),
            diary_info.get("engine") or "-", diary_info.get("mood_label") or "-",
        )
        return chapter_markdown, diary_markdown, diary_info

    def _pending_diary_days(self) -> list[str]:
        """还没写日记的「已结束」日期（``day < 今天``），升序返回。"""

        if self.store is None:
            return []
        today = local_day_key()
        return [day for day in self.store.list_raw_days() if day < today and not self.store.has_diary(day)]

    async def _finalize_pending(self, *, backfill_days: int = 0) -> list[str]:
        """结算所有"已经结束但还没生成日记"的日期。

        过 0 点后的每日日记只安静落盘，不向聊天发送提示；
        需要看时由主人发送「爱妻日记」+日期，走独立触发通道递给猫娘。
        """

        if self.store is None:
            return []
        today = local_day_key()
        built: list[str] = []

        candidates = [day for day in self.store.list_raw_days() if day < today]
        if backfill_days > 0:
            recent = self.store.list_raw_days()[-int(backfill_days):]
            for day in recent:
                if day < today and day not in candidates:
                    candidates.append(day)

        for day in sorted(set(candidates)):
            # 结算只补日记：章节是按需生成的，不参与这里的判断
            if self.store.has_diary(day):
                continue
            try:
                # 结算只写日记；章节留给真正要读它时按需生成
                await self._build_day(day, use_llm=True, force=False, write_chapter=False)
                built.append(day)
            except Exception as exc:  # noqa: BLE001 - 单天失败不影响其余
                self.logger.warning("结算 {} 失败：{}", day, exc)

        if built:
            self.store.update_state(
                lambda fresh: fresh.__setitem__("last_finalize", time.time())
            )
        return built

    def _day_cards(
        self, *, limit: int = 30, include_images: bool = True, include_mood: bool = True
    ) -> list[dict]:
        """给面板/入口用的轻量日期列表（只数行，不解析全文）。

        ``include_images`` / ``include_mood`` 默认打开给浏览页与 LLM 用；
        面板不展示这两列，传 False 可省掉每天的目录扫描与日记全文读取。
        """

        if self.store is None:
            return []
        all_days = self.store.list_raw_days()
        # 一次算出"日期 → 章序号"，避免为每张卡片都重新扫一遍原始目录（O(n²)）。
        index_by_day = {day: order for order, day in enumerate(all_days, start=1)}
        if limit and limit > 0:
            days = all_days[-int(limit):]
        else:
            days = all_days
        cards: list[dict] = []
        # 猫娘日记的日期一次取齐（底层有目录签名缓存），免得为每天解析一遍条目 JSON
        cat_days = set(self.store.list_cat_diary_days())
        for day in reversed(days):
            turns = self.store.turn_count(day)
            has_diary = self.store.has_diary(day)
            mood = ""
            if include_mood and has_diary:
                diary = self.store.read_diary(day)
                if diary:
                    match = _MOOD_RE.search(diary)
                    if match:
                        mood = (match.group(1) or match.group(3) or "").strip()
            # 章节标题与生成时同一口径：手动 > 自动从备忘录取 > 默认格式。
            # 只读，不落盘；面板在日期旁边展示用它。
            idx = index_by_day.get(day) or self.store.day_index(day)
            chapter_title = self._chapter_title(day, idx)
            card = {
                "date": day,
                "turns": turns,
                # 章节按需生成：有对话就能读出来，和"文件是否已落盘"无关
                "chapter": turns > 0 or self.store.has_chapter(day),
                "diary": has_diary,
                # 猫娘自己写的日记（任务2/3 面板标记用）
                "cat_diary": day in cat_days,
                "mood": mood,
                "chapter_title": chapter_title,
            }
            if include_images:
                # 这一章保存的图片数量（浏览页的图片入口直接显示它）
                card["images"] = self._image_count(day)
            cards.append(card)
        return cards


__all__ = ["NekoDailyChroniclePlugin", "PLUGIN_ID"]
