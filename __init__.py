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
import importlib
import inspect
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
from .chronicle import audit_hook as audit_hook_mod
from .chronicle import capsule as capsule_mod
from .chronicle import catalog as catalog_mod
from .chronicle import chapter as chapter_mod
from .chronicle import config as config_mod
from .chronicle import daughter as daughter_mod
from .chronicle import daughter_memory as daughter_mem_mod
from .chronicle import diary as diary_mod
from .chronicle import gifts as gifts_mod
from .chronicle import harvest, host_store
from .chronicle import imaging as imaging_mod
from .chronicle import llm as llm_mod
from .chronicle import look as look_mod
from .chronicle import material as material_mod
from .chronicle import memo as memo_mod
from .chronicle import memories as memories_mod
from .chronicle import reader as reader_mod
from .chronicle import screening as screening_mod
from .chronicle import tasks as tasks_mod
from .chronicle import text_parse as text_parse_mod
from .chronicle import voice as voice_mod
from .chronicle import wishes as wishes_mod
from .chronicle.memory import MemoryStore
from .chronicle.models import (
    FAVORITE_SELF,
    ROLE_ASSISTANT,
    ROLE_DAUGHTER,
    ROLE_SPIRIT,
    ROLE_SYSTEM,
    ROLE_UNKNOWN,
    ROLE_USER,
    Turn,
    configure_favorite_marks,
    format_clock,
    is_favorite_marker_only,
    local_day_key,
    numbered_turns,
    split_favorite_marker,
    visible_turns,
)
from .chronicle.store import ChronicleStore

# ── 已下沉到 chronicle/ 的纯函数层：这里按原名再导出 ────────────────────
# ``routers/`` 用 ``from .. import ...`` 取这些符号，测试用 ``PLUGIN_MODULE.xxx``；
# 保留同名绑定后，调用点一行都不用改。新增解析逻辑请写进 chronicle/text_parse.py。
_MOOD_RE = text_parse_mod._MOOD_RE
LOVE_DIARY_TRIGGER = text_parse_mod.LOVE_DIARY_TRIGGER
LOVE_DIARY_MAX_CHARS = text_parse_mod.LOVE_DIARY_MAX_CHARS
REFERENCE_HINTS = text_parse_mod.REFERENCE_HINTS
REFERENCE_UNITS = text_parse_mod.REFERENCE_UNITS
_TURN_INDEX_RE = text_parse_mod._TURN_INDEX_RE
_TURN_LAST_RE = text_parse_mod._TURN_LAST_RE
_TURN_BARE_INDEX_RE = text_parse_mod._TURN_BARE_INDEX_RE
_DAY_ONLY_RE = text_parse_mod._DAY_ONLY_RE
_DAY_HINT_RE = text_parse_mod._DAY_HINT_RE
_MONTH_ONLY_RE = text_parse_mod._MONTH_ONLY_RE
_TODAY_WORDS = text_parse_mod._TODAY_WORDS
_REMEMBER_CUE_RE = text_parse_mod._REMEMBER_CUE_RE
_MEMORY_CUE_RE = text_parse_mod._MEMORY_CUE_RE
_MEMORY_NOISE = text_parse_mod._MEMORY_NOISE
_MEMORY_SUBJECTS = text_parse_mod._MEMORY_SUBJECTS
DIARY_LLM_MARK = text_parse_mod.DIARY_LLM_MARK
DIARY_LOCAL_MARK = text_parse_mod.DIARY_LOCAL_MARK
HAPPENED_MAX_CHARS = text_parse_mod.HAPPENED_MAX_CHARS
MEMO_LINE_PREFIX = text_parse_mod.MEMO_LINE_PREFIX
MEMO_LEAD_TIME = text_parse_mod.MEMO_LEAD_TIME
_NARRATION_MARKS = text_parse_mod._NARRATION_MARKS
PHOTO_NOUNS = text_parse_mod.PHOTO_NOUNS
PHOTO_ACTION_WORDS = text_parse_mod.PHOTO_ACTION_WORDS
_PHOTO_INDEX_RE = text_parse_mod._PHOTO_INDEX_RE
_PHOTO_LAST_RE = text_parse_mod._PHOTO_LAST_RE
_CN_DIGITS = text_parse_mod._CN_DIGITS
_CN_RELATIVE_DAYS = text_parse_mod._CN_RELATIVE_DAYS
_chinese_to_int = text_parse_mod._chinese_to_int
_compose_date = text_parse_mod._compose_date
_normalize_day_text = text_parse_mod._normalize_day_text
parse_love_diary_request = text_parse_mod.parse_love_diary_request
_parse_turn_index = text_parse_mod._parse_turn_index
_reference_day = text_parse_mod._reference_day
parse_turn_reference = text_parse_mod.parse_turn_reference
parse_remember_request = text_parse_mod.parse_remember_request
_parse_photo_index = text_parse_mod._parse_photo_index
parse_photo_request = text_parse_mod.parse_photo_request
parse_memory_request = text_parse_mod.parse_memory_request
asks_recall = text_parse_mod.asks_recall
diary_paragraphs = text_parse_mod.diary_paragraphs
diary_body = text_parse_mod.diary_body
memo_paragraphs = text_parse_mod.memo_paragraphs
narration_score = text_parse_mod.narration_score
clip_sentence = text_parse_mod.clip_sentence
_as_tag_list = text_parse_mod._as_tag_list
_clamp_preface_text = text_parse_mod._clamp_preface_text
PREFACE_TAIL_TARGET = text_parse_mod.PREFACE_TAIL_TARGET
PREFACE_TAIL_MAX = text_parse_mod.PREFACE_TAIL_MAX
_PREFACE_BREAKS = text_parse_mod._PREFACE_BREAKS
_tail_preface_text = text_parse_mod._tail_preface_text
MEMO_MIN_OVERLAP = text_parse_mod.MEMO_MIN_OVERLAP
_text_overlap = text_parse_mod._text_overlap

# 入口审计（装饰器包装）同样下沉；安装调用仍留在下面原来那一行，顺序不能动。
_AUDIT_CTX = audit_hook_mod._AUDIT_CTX
_AUDIT_SKIP_ENTRIES = audit_hook_mod._AUDIT_SKIP_ENTRIES
_AUDIT_DROP_KEYS = audit_hook_mod._AUDIT_DROP_KEYS
_AUDIT_STR_LIMIT = audit_hook_mod._AUDIT_STR_LIMIT
_AUDIT_LIST_LIMIT = audit_hook_mod._AUDIT_LIST_LIMIT
_await_maybe = audit_hook_mod._await_maybe
_audit_scalar = audit_hook_mod._audit_scalar
_audit_value = audit_hook_mod._audit_value
_audit_args = audit_hook_mod._audit_args
_audit_result = audit_hook_mod._audit_result
_audit_owner_plugin = audit_hook_mod._audit_owner_plugin
_wrap_entry_fn = audit_hook_mod._wrap_entry_fn
_install_entry_audit = audit_hook_mod._install_entry_audit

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
                "read_wish",
                "write_wish",
                "achieve_wish",
                "read_gift",
                "write_gift",
            ],
            "description": (
                "look 按关键词查往事；get_turn 取某天第 index 条原文；"
                "read_diary / write_diary 读 / 写每日日记；"
                "read_capsule / write_capsule 读 / 封时间胶囊；"
                "memory_card 翻记忆卡；send_image 把某天第 index 张照片发到聊天里；"
                "read_wish / write_wish / achieve_wish 看心愿单 / 写心愿 / 给实现的心愿打钩。"
                "write_wish 的 text 填一句完整心愿（4–40 字）；答应主人写心愿时必须真的调用它。"
                "read_gift 看礼物册（先给清单，挑序号再出那一件的小故事）；"
                "write_gift 记一件礼物或兑现一张券，text 填礼物名。"
            ),
        },
        "date": {"type": "string", "description": "日期（YYYY-MM-DD，省略=今天）"},
        "index": {
            "type": "integer",
            "description": "序号（从 1 开始）：get_turn / send_image 是当天第几条 / 第几张；memory_card 是记忆卡序号",
        },
        "text": {
            "type": "string",
            "description": "关键词、日记 / 胶囊正文、记忆卡名称；write_wish 时填一句 4–40 字的心愿",
        },
        "repeat": {
            "type": "boolean",
            "description": "写胶囊时是否每年重复（生日 / 纪念日）",
        },
        "op": {
            "type": "string",
            "enum": ["add", "redeem"],
            "description": "write_gift 用：add 记一件新礼物（默认），redeem 兑现一张承诺券",
        },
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
            "这个工具里只留 write_diary（写日记）、write_capsule（封胶囊）、"
            "write_wish / achieve_wish（写心愿 / 打钩）给你用；"
            "该写的时候当场就写，不用先问，只在嘴上答应不算。"
        )
    if level == 2:
        persona = (
            f"{clean}是{master}送你的小精灵，平时蜷在你头顶睡觉，叫醒就调皮捣蛋；"
            "嘴上不服、爱讲让人脸红心跳的话，被你抱进怀里捂住嘴或揍飞也不记仇，心里最向着你。"
        )
        ability = (
            f"叫“{clean}”或报日期+条数时它会自己开口。它替你存着往事、照片、每日日记、记忆卡、心愿单和时间胶囊。"
            "说到约定、纪念日、生日、以后想一起做的事，或你自己想留住这一刻——不用先问，当场就写；"
            "问起过去的事、说过的话、看过的照片——先查再答。"
            "只在嘴上答应，什么都不会留下。"
        )
        return "\n".join((persona, ability))
    return (
        f"这套工具存着你跟{master}的往事、照片、每日日记、记忆卡、心愿单和时间胶囊，"
        "需要翻看或记录时调用，一次一个 action："
        "look 按关键词查往事；get_turn 取某天第 index 条原文；"
        "read_diary / write_diary 读 / 写每日日记；"
        "read_capsule / write_capsule 读 / 封时间胶囊；"
        "read_wish / write_wish / achieve_wish 看心愿单 / 写心愿 / 给实现的心愿打钩；"
        "memory_card 按名称或序号翻记忆卡；send_image 把某天第 index 张照片发到聊天里。"
        "date 省略按今天，index 从 1 开始，text 放关键词、正文或卡片名。"
        "遇到约定、纪念日、生日、以后想一起做的事，或想留住这一刻时，不用先问，当场就写；"
        "被问起往事时先查再答，不要凭印象编。只在嘴上答应，什么都不会留下。"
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


#: 定时器间隔在装饰器求值时固定，因此直接写字面量（官方 check --release 也要求
#: seconds 是字面数值）：60 秒补录 / 600 秒收尾 / 1800 秒备忘录 / 3600 秒时间胶囊。

#: 拾光开启时，用多快的轻量轮询接住 ``#拾光`` 命令；关闭时这个任务不会创建。
#: 补录是 60 秒一轮，命令等不了那么久，所以单独走一个只读几条记录的短轮询。
CATALOG_WATCH_SECONDS = 5.0

#: finalize_tick 的补写调度参数（本地时间）。
#: 只在 18:00–21:00 之间动模型：白天和深夜都不跑，避开限流高峰。
FINALIZE_WINDOW_HOURS = (18, 21)
#: 日包开工时刻在窗口内的随机范围（分钟）：18:00 起随机挑一刻，留最后一小时给
#: 「失败重试」，别把重试挤出 21 点。每天只在第一次开工前掷一次，结果写进 state.json。
FINALIZE_RANDOM_SPAN_MINUTES = 120
#: 日包内两刀之间的最小间隔（秒）。端点按「4 请求/分钟」这类窗口限流，原来 2 秒一发
#: 连发七八刀必然撞一次 429；抬到 20 秒，一包就摊到三四分钟里，正常不会撞窗。
#: 拉长间隔不增加花费：素材前缀逐字节不变，DeepSeek 的前缀缓存几小时内都还在。
PACK_REQUEST_GAP_SECONDS = 20.0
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


def _finalize_target_ts(now: float | None = None) -> float:
    """当天日包的随机开工时刻（18 点起 ``FINALIZE_RANDOM_SPAN_MINUTES`` 分钟内随机）。

    为什么随机：以前窗口第一拍（18:00 后那一次心跳）就开工，每天几乎固定在同一分钟
    连发一整包，最容易和宿主的其他模型任务撞进同一个限流窗口。挑一刻再开工，等于把
    整包挪开；挑完写进 ``state.json``，当天不重掷，重试也仍然从这一刻起算。
    """

    moment = float(now) if now is not None else time.time()
    start_hour, _end_hour = FINALIZE_WINDOW_HOURS
    lt = time.localtime(moment)
    base = time.mktime((lt.tm_year, lt.tm_mon, lt.tm_mday, start_hour, 0, 0, 0, 0, -1))
    span = max(0, int(FINALIZE_RANDOM_SPAN_MINUTES))
    return base + random.randint(0, span) * 60

#: 解析后的轮次按天缓存的条数上限（超过就丢最久未用的那天，避免长年运行内存增长）。
TURNS_CACHE_DAYS = 8


#: 章节图片的常量与 Pillow 探测已下沉到 chronicle/imaging.py；这里保留同名绑定，
#: routers/images.py、routers/screening.py 的 ``from .. import`` 都不用改。
IMAGE_DIR_NAME = imaging_mod.IMAGE_DIR_NAME
IMAGE_EXTS = imaging_mod.IMAGE_EXTS
IMAGE_MAX_BYTES = imaging_mod.IMAGE_MAX_BYTES
IMAGE_LIST_LIMIT = imaging_mod.IMAGE_LIST_LIMIT
IMAGE_MEMORY_MAX_CHARS = imaging_mod.IMAGE_MEMORY_MAX_CHARS
PUSH_IMAGE_MAX_BYTES = imaging_mod.PUSH_IMAGE_MAX_BYTES
THUMB_DIR_NAME = imaging_mod.THUMB_DIR_NAME
THUMB_MAX_SIDE = imaging_mod.THUMB_MAX_SIDE
THUMB_QUALITY = imaging_mod.THUMB_QUALITY
_pil_modules = imaging_mod.pil_modules


def _catalog_reason_text(reason: str) -> str:
    """把拾光开窗失败的内部原因翻译成主人能看懂的一句。"""

    detail = str(reason or "unknown")
    if detail.startswith(("tk_import_failed", "tk_unavailable", "tk_build_failed")):
        return "本机 Python 缺少 Tk 图形库（Linux 可先安装 python3-tk）"
    if detail == "no_python_with_tk":
        return (
            "本机没找到能画窗口的 Python（宿主内核自带的是精简版，画不了窗）；"
            "装个 python.org 的 3.10+（保留 tcl/tk）或用 NEKO_WINDOW_PYTHON 指过去，"
            "不装也能用文字拾光"
        )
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
            "拾光悬浮窗要用一个带图形库（Tk）的完整 Python 来画，\n"
            "N.E.K.O 内核自带的解释器是精简版，画不了窗口，本机也没找到别的 Python。\n\n"
            "点「是」打开 python.org 下载页：装 3.10 以上，安装时保持默认勾选的 tcl/tk，"
            "装完再发一次 #拾光 就能开窗（不用重启）。\n\n"
            "点「否」也不影响用：叙白会直接把翻到的几条对话递到聊天里。\n"
            "（已经装过还提示？把环境变量 NEKO_WINDOW_PYTHON 指向 python.exe 再试。）"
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


#: 第二条抓取触发线：当天新增对话满这么多条就提前抓一次宿主备忘录。
#: 宿主的 system 备忘录是会被反复改写的滚动摘要，隔太久才抓一次，中间过程早被压掉了。
MEMO_TURN_TRIGGER = 20
#: 第一条抓取触发线（时间）：距上次抓取满这么久就抓一次；配置 ``memo_fetch_seconds`` 可覆盖。
MEMO_FETCH_SECONDS = 1800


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
GiftsRouter = _routers.GiftsRouter
ImagesRouter = _routers.ImagesRouter
MemoriesRouter = _routers.MemoriesRouter
ScreeningRouter = _routers.ScreeningRouter
SearchRouter = _routers.SearchRouter
WishesRouter = _routers.WishesRouter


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
        WishesRouter,
        GiftsRouter,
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
        # 模型调用单闸：错峰发请求 + 429 冷场。免费端点按分钟限流，
        # 日包连发七八刀不排队必然打空；冷场期内直接不发请求。
        self._llm_pacer = llm_mod.RateLimiter()
        # 宿主对话存储的上一轮文件签名（按角色各一份）：没变就不重复解析。
        self._host_store_signature: dict[str, tuple[int, ...]] = {}
        # 叙白当天是否已经提醒过写日记：每进程每天只提醒一次。
        self._diary_nudge_day = ""
        # 叙白同一个回合最多「出声」一次；每条主人消息进来时复位。
        self._xubai_spoke_turn = False
        # 「找找…」没被她自己接住时的兜底提示做节流，避免连发。
        self._xubai_hint_at = 0.0
        # 「要记进日记」的口头意图：半小时内只纠正一次。
        self._diary_intent_at = 0.0
        # 心愿话题最近出现的时间（只做上下文锚点，不推送） / 「写吧」纠正的冷却。
        self._wish_context_at = 0.0
        self._wish_write_hint_ts = 0.0
        # 主人直接让她「拿出纸笔写下这一刻」：动笔指令的时间戳，等她写出正文就收录。
        self._diary_pen_at = 0.0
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
        # 宿主对话存储的签名（按角色档案记，别和 harvest 那份按存储名的混用）：变了就在
        # 下一拍直接抓备忘录，不必等 30 分钟。
        self._memo_host_store_sig: dict[str, tuple[int, ...]] = {}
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
                self.user_data_root,
                self.cfg.memory_store_character,
                self.cfg.memory_store_root,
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
                self.user_data_root,
                self.cfg.memory_store_character,
                self.cfg.memory_store_root,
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
        # 句尾收藏符号跟着配置走：解析口令与章节/回忆录显示清洗共用这一对符号
        configure_favorite_marks(self.cfg.favorite_prev_mark, self.cfg.favorite_self_mark)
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
        except (TimeoutError, Exception) as exc:  # noqa: BLE001 - 停机不能抛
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
        configure_favorite_marks(self.cfg.favorite_prev_mark, self.cfg.favorite_self_mark)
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
        wish_switch = None if (l0_hit or not spirit_on) else self._handle_wish_switch(active)
        l0_hit = l0_hit or wish_switch is not None
        gift_call = None if (l0_hit or not spirit_on) else self._handle_gift_call(active)
        l0_hit = l0_hit or gift_call is not None
        diary_write = None if (l0_hit or not spirit_on) else self._handle_spirit_diary_write(active)
        l0_hit = l0_hit or diary_write is not None
        added = self._ingest(turns) if ingest else {}
        self._remember_routed(active)
        # 句尾收藏（``/``、``*``）与档位无关：这是主人对回忆录的直接指令，
        # 必须放在入库之后，才能按当天序号找到"刚说的这一句"。
        favorite = self._handle_quick_favorite(active)
        daughter = None if l0_hit else self._daughter_on_turn(active)
        screening = self._maybe_pause_screening(active)
        catalog = self._maybe_open_catalog(active)
        love = None if (l0_hit or not spirit_on) else self._handle_love_diary_trigger(active)
        l0_hit = l0_hit or love is not None
        # 本轮任一 L0 已命中就不再推点名提示。
        xubai = None if (l0_hit or not spirit_on) else self._handle_xubai_call(active)
        # 主人「拿出纸笔写下这一刻」：先把收录窗口打开，她随后写出的正文才会被收。
        diary_pen = (
            None
            if (not spirit_on or diary_write is not None)
            else self._handle_diary_pen_cue(active)
        )
        diary_record = (
            None
            if (not spirit_on or diary_write is not None)
            else self._handle_catgirl_diary_record(active)
        )
        self_diary = (
            None
            if (not spirit_on or diary_write is not None or diary_record is not None)
            else self._handle_catgirl_self_diary(active)
        )
        diary_intent = (
            None
            if (
                not spirit_on
                or diary_write is not None
                or diary_record is not None
                or self_diary is not None
                or diary_pen is not None
            )
            else self._handle_diary_intent(active)
        )
        wish_intent = (
            None if (l0_hit or not spirit_on) else self._handle_wish_intent(active)
        )
        wish_write = (
            None
            if (l0_hit or not spirit_on or wish_intent is not None)
            else self._handle_wish_write_now(active)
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
        if diary_pen is not None:
            result["diary_pen"] = diary_pen
        if self_diary is not None:
            result["self_diary"] = self_diary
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
        if wish_switch is not None:
            result["wish_switch"] = wish_switch
        if wish_intent is not None:
            result["wish_intent"] = wish_intent
        if wish_write is not None:
            result["wish_write"] = wish_write
        if daughter is not None:
            result["daughter"] = daughter
        if favorite:
            result["favorite"] = favorite
        return result

    # ── 句尾收藏（L0，静默）─────────────────────────────────────────

    def _handle_quick_favorite(self, turns: list[Turn]) -> dict[str, int]:
        """句尾符号收藏：``…/`` 收猫娘上一句，``…*`` 收主人这一句。

        只往回忆录（``memories.json``）里加一条，不在聊天里回话、也不递进猫娘
        上下文；重复收藏是幂等的（只收藏，不取消）。与 ``spirit_tier`` 无关——
        这是主人对回忆录的直接指令，哪个档位都照做。
        """

        if self.memories is None:
            return {}
        counts: dict[str, int] = {}
        for turn in turns:
            if turn.role not in (ROLE_USER, ROLE_UNKNOWN):
                continue
            cue = split_favorite_marker(turn.text)
            if cue is None:
                continue
            # 整句只有一个 ``*`` 没有内容可收；``/`` 单独发仍然收猫娘上一句
            if cue.kind == FAVORITE_SELF and not cue.body:
                continue
            day = str(turn.day or "").strip()
            if not day:
                continue
            try:
                rows = reader_mod.day_rows(
                    self._turns_for(day),
                    master_name=self.cfg.master_name,
                    catgirl_name=self.cfg.catgirl_name,
                    text_limit=0,
                )
            except Exception as exc:  # noqa: BLE001 - 收藏失败不能影响对话
                self._warn_throttled("句尾收藏读取当天记录失败：{}", exc)
                continue
            row = self._favorite_row(
                rows,
                kind=cue.kind,
                count=cue.count,
                stamp=float(turn.ts or 0),
            )
            if row is None:
                continue
            try:
                self.memories.toggle(row, on=True)
            except (OSError, ValueError) as exc:
                self._warn_throttled("句尾收藏写回忆录失败：{}", exc)
                continue
            counts[cue.kind] = counts.get(cue.kind, 0) + 1
        return counts

    @staticmethod
    def _favorite_row(
        rows: list[dict],
        *,
        kind: str,
        count: int,
        stamp: float,
    ) -> dict | None:
        """在当天记录里找到要收藏的那一条。

        ``prev`` 找猫娘说过的话、``self`` 找主人自己说的话，都只看到这句口令为止；
        ``count`` 是从下往上数第几条（``/3`` = 倒数第 3 句），找不到就什么也不做。
        按时间戳定位而不是按序号，这样整句只有符号、没入库的口令也能用。
        """

        if not rows:
            return None

        def moment(row: dict) -> float:
            try:
                return float(row.get("timestamp") or 0)
            except (TypeError, ValueError):
                return 0.0

        roles = (ROLE_USER, ROLE_UNKNOWN) if kind == FAVORITE_SELF else (ROLE_ASSISTANT,)
        said = [
            row
            for row in rows
            if row.get("role") in roles and moment(row) <= stamp + 1
        ]
        position = len(said) - max(1, int(count or 1))
        return said[position] if position >= 0 else None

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
            f"唔……谁吵醒本小精灵——是{self.cfg.master_name}呀？想听哪天的事，把日期说给我就好。",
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
    #: 她说「要记进日记」/ 主人让她动笔之后，认定她真的写下正文的收录窗口。
    DIARY_RECORD_WINDOW = 900
    #: 漏调用纠正的冷却：同一段对话只纠正一次。
    DIARY_HINT_COOLDOWN = 1800.0

    def _diary_hint_allowed(self, now: float) -> bool:
        """漏调用纠正的冷却：同一段对话只提一次。"""

        return now - self._diary_intent_at >= self.DIARY_HINT_COOLDOWN

    def _handle_diary_intent(self, turns: list[Turn]) -> dict | None:
        """她说「要记进日记」却没真的调用工具时，只补一句「还没记上」。

        只说事实、不教用法（既不劝她怎么想，也不提「叫我代笔」）——触发条件常驻在
        ``chronicle`` 工具描述里，靠模型自己判断什么时候该调用。
        """

        if self.store is None:
            return None
        text = " ".join(turn.text for turn in turns)
        if not any(word in text for word in self.DIARY_INTENT_HINTS):
            return None
        now = time.time()
        if not self._diary_hint_allowed(now):
            return None
        self._diary_intent_at = now
        day = local_day_key()
        body = "刚才说要记下的那段，还没落到日记里。"
        self._xubai_say(body, level="whisper", kind="diary_write")
        return {"diary_intent": True, "day": day}

    def _handle_catgirl_diary_record(self, turns: list[Turn]) -> dict | None:
        """她回一句「帮我记」：叙白照她点名的那句原话写进今天的日记。

        判定只看这句话本身是不是代笔请求（``CATGIRL_RECORD_CUES``），不再依赖
        「叙白刚催过」的时间窗口——叙白已经不再主动催她写日记了。
        她自己写过日记就不再动笔；写前也查当天条目里是否已有同样内容。
        """

        if self.store is None:
            return None
        if not getattr(self.cfg, "cat_diary_enabled", True):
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
            self._xubai_say("记好啦——写进今天的日记了。", level="whisper", kind="diary_write")
            self.logger.info("[xubai] 叙白代笔（她点名原话）：{} {}", day, content[:40])
            return {
                "day": day,
                "written": True,
                "content": content,
                "entry_id": result.get("entry_id", ""),
            }
        return None

    #: 主人直接让她动笔的指令（「拿出纸笔写下这一刻」这类）：命中即开窗口等她写。
    DIARY_PEN_CUES = (
        "拿出纸笔", "拿起纸笔", "拿起笔", "纸和笔", "纸笔",
        "写在纸上", "写在日记本", "写进日记本", "记在日记本", "翻开日记本",
    )
    #: 她动笔写日记时，正文常见的开头（日期 / 今天）。
    SELF_DIARY_LEAD_RE = re.compile(
        r"(20\s*\d{2}\s*年(?:\s*\d{1,2}\s*月(?:\s*\d{1,2}\s*[日号])?)?"
        r"|\d{1,2}\s*月\s*\d{1,2}\s*[日号]|今天|当日)"
    )
    #: 她写出正文前常见的动作描写：命中才算「她真的动笔写了」。
    SELF_DIARY_PEN_HINTS = ("笔尖", "纸上", "日记本", "歪歪扭扭", "写下", "写得", "写好了", "落笔")
    #: 主人吩咐动笔后，等她写出正文的时长上限。
    DIARY_PEN_WINDOW = 300.0

    def _handle_diary_pen_cue(self, turns: list[Turn]) -> dict | None:
        """主人说「拿出纸笔写下来」：当成动笔指令，打开收录窗口等她写出正文。

        不再另外提醒（主人已经吩咐过），只是让她的正文能被收录，
        并让「叙白帮我记」的代笔窗口也认这一轮。
        """

        if self.store is None:
            return None
        if not getattr(self.cfg, "cat_diary_enabled", True):
            return None
        for turn in turns:
            if turn.role not in (ROLE_USER, ROLE_UNKNOWN):
                continue
            raw = str(turn.text or "").strip()
            if not raw:
                continue
            if not any(item in raw for item in self.DIARY_PEN_CUES):
                continue
            self._diary_pen_at = time.time()
            self._diary_intent_at = self._diary_pen_at
            self.logger.info("[xubai] 主人让她动笔写日记，等她的正文：{}", raw[:40])
            return {"day": local_day_key(), "armed": True}
        return None

    def _handle_catgirl_self_diary(self, turns: list[Turn]) -> dict | None:
        """她自己在对话里把日记写出来（叙白提醒过、或主人让她动笔）：直接收录。

        正文按她的原样存成 ``author=catgirl`` 的条目；当天已有同样内容就跳过，
        收录成功后关掉窗口，避免「叙白帮我记」再代笔一次。
        """

        if self.store is None:
            return None
        if not getattr(self.cfg, "cat_diary_enabled", True):
            return None
        now = time.time()
        pen_window = now - self._diary_pen_at <= self.DIARY_PEN_WINDOW
        if now - max(self._diary_intent_at, self._diary_pen_at) > self.DIARY_RECORD_WINDOW:
            return None
        day = local_day_key()
        for turn in turns:
            if turn.role != ROLE_ASSISTANT:
                continue
            raw = str(turn.text or "").strip()
            if not raw or any(item in raw for item in self.CATGIRL_RECORD_CUES):
                continue
            content = self._self_written_content(raw, loose=pen_window)
            if not content:
                continue
            existing = [
                str(item.get("text") or "").strip()
                for item in self.store.cat_diary_entries(day)
            ]
            if any(text and (content in text or text in content) for text in existing):
                self.logger.info("[xubai] 当天日记已有同样内容，不重复收录：{}", day)
                return {"day": day, "written": False, "suppressed": True}
            try:
                result = self.store.append_cat_diary(
                    day, content, visibility=self.cfg.cat_diary_default_visibility
                )
            except Exception as exc:  # noqa: BLE001 - 收录失败不打扰对话
                self._warn_throttled("收录她自己的日记失败：{}", exc)
                return None
            self._diary_intent_at = 0.0
            self._diary_pen_at = 0.0
            self.logger.info("[xubai] 收录她自己的日记：{} {}", day, content[:40])
            return {
                "day": day,
                "written": True,
                "content": content,
                "entry_id": result.get("entry_id", ""),
                "self_written": True,
            }
        return None

    @classmethod
    def _self_written_content(cls, raw: str, *, loose: bool = False) -> str:
        """从她「在纸上写字」的回复里取出日记正文。

        默认只认「动作描写 + 日期/今天开头」的正文段；主人明确让她动笔时
        （``loose``）退一步，剥掉动作括号后以日期/今天开头的整段也收。
        """

        text = str(raw or "")
        match = cls.SELF_DIARY_LEAD_RE.search(text)
        if match:
            narrated = any(hint in text[: match.start()] for hint in cls.SELF_DIARY_PEN_HINTS)
            if not (narrated or loose):
                return ""
            body = re.split(r"[（(][^）)]{0,60}[）)]\s*$", text[match.start():])[0]
            body = " ".join(body.split()).strip(" 　")
            if len(body) < 12:
                return ""
            return body[:300]
        if not loose:
            return ""
        if not any(hint in text for hint in cls.SELF_DIARY_PEN_HINTS):
            return ""
        plain = re.sub(r"[（(][^）)]{0,80}[）)]", " ", text)
        plain = " ".join(plain.split()).strip(" 　")
        if len(plain) < 20:
            return ""
        return plain[:300]

    def _catgirl_record_content(self, day: str, raw: str) -> str:
        """她「帮我记…」那句里要记的原话：引号里的 > 她说过的上一句 > 主人说的上一句。"""

        quoted = re.findall(r"[「『“\"]([^」』”\"]{4,300})[」』”\"]", raw or "")
        for item in reversed(quoted):
            text = " ".join(item.split())[:300]
            # 引号里就是「叙白帮我记」这类命令本身时，它不是要记的内容，继续往下找上一句。
            if text and not self._is_record_command(text):
                return text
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

    def _is_record_command(self, text: str) -> bool:
        """整句只由「叙白 / 帮我记 / 一下吧」这类命令词拼成时，它是指令而不是要记的内容。"""

        rest = str(text or "").replace(self._spirit_name(), " ")
        for word in self.CATGIRL_RECORD_CUES:
            rest = rest.replace(word, " ")
        for word in ("记一下", "记下来", "写下来", "一下吧", "一下", "吧"):
            rest = rest.replace(word, " ")
        rest = re.sub(r"[\s，。！？、,.!?;；:：\"'“”‘’「」『』~～—-]+", "", rest)
        return len(rest) < 4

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

    #: 「换一条心愿」这类口令；写心愿本身由她调 chronicle，不占用 L0。
    WISH_SWITCH_CUES = (
        "换一条心愿",
        "换条心愿",
        "换个心愿",
        "换一个心愿",
        "换一条愿望",
        "换个愿望",
    )
    #: 主人聊到这些词时只记上下文时间戳（不开口、不调模型），供漏调用纠正判断。
    WISH_WORDS = ("心愿", "愿望", "以后想", "将来想", "想一起", "愿望单")
    #: 主人顺着心愿话题说「写吧 / 记下来」时，纠正「答应了但没写」。
    WISH_WRITE_CUES = (
        "写吧",
        "那就写",
        "写进心愿单",
        "写进心愿",
        "记到心愿单",
        "记进心愿单",
        "记下来",
        "写心愿",
        "可以写",
        "写进去",
    )
    WISH_WRITE_WINDOW = 1800.0
    WISH_WRITE_COOLDOWN = 600.0

    def _handle_gift_call(self, turns: list[Turn]) -> dict | None:
        """「叙白，礼物」「礼物第 3 件」「看看撒娇券」→ 直出清单或那一件的小故事。

        先念清单（带稳定序号），主人挑一件再看故事，和记忆卡的序号口径一致。
        名字认不出来就静默放过：可能是「打开那张券」这种顺手提到词的话，别硬凑。
        """

        if self.store is None or not getattr(self.cfg, "gift_enabled", False):
            return None
        text = ""
        for turn in reversed(turns):
            if turn.role == ROLE_USER:
                text = str(turn.text or "").strip()
                break
        if not text:
            return None
        parsed = text_parse_mod.parse_gift_request(text, self._spirit_name())
        if parsed is None:
            return None
        kind, query = parsed
        path = gifts_mod.path_for(self._archive_root())
        try:
            book = gifts_mod.visible(gifts_mod.load(path)["gifts"])
        except Exception as exc:  # noqa: BLE001 - 翻礼物册失败不打断对话
            self._warn_throttled("礼物册读取失败：{}", exc)
            return None
        if not book:
            if kind == "list":
                self._xubai_say(
                    "礼物册还是空的，还没有谁送过谁东西呢。", level="speak", kind="gift"
                )
                return {"query": "", "found": False}
            return None
        if kind == "list":
            self._xubai_say(gifts_mod.format_list(book), level="speak", kind="gift")
            return {"query": "", "found": True, "count": len(book)}
        resolved = gifts_mod.resolve_gift(book, query)
        gift = resolved.get("gift")
        if gift is None:
            return None
        self._xubai_say(gifts_mod.format_gift(gift), level="speak", kind="gift")
        return {"query": query, "found": True, "seq": gift.get("seq")}

    def _handle_wish_switch(self, turns: list[Turn]) -> dict | None:
        """「换一条心愿」：重新随机递一条（优先避开上次那条），走叙白的口吻。"""

        if self.store is None:
            return None
        asked = ""
        for turn in turns:
            if turn.role not in (ROLE_USER, ROLE_UNKNOWN):
                continue
            raw = str(turn.text or "").strip()
            if raw and any(cue in raw for cue in self.WISH_SWITCH_CUES):
                asked = raw
                break
        if not asked:
            return None
        try:
            item, total = wishes_mod.pick_nudge(self.store)
        except Exception as exc:  # noqa: BLE001 - 心愿单读失败不能影响对话
            self._warn_throttled("读取心愿单失败：{}", exc)
            return {"switched": False, "reason": "error"}
        if item is None:
            self._xubai_say(
                "心愿单上还没有没实现的心愿，等她写新的吧。",
                level="speak",
                kind="wish",
            )
            return {"switched": False, "reason": "empty", "open_count": 0}
        self._xubai_say(
            f"换好啦——她还有 {total} 条心愿没实现，这条是「{item['text']}」。",
            level="speak",
            kind="wish",
        )
        return {"switched": True, "text": item["text"], "open_count": total}

    def _handle_wish_intent(self, turns: list[Turn]) -> dict | None:
        """主人聊到「心愿/愿望/以后想」时只记一个上下文时间戳，不开口提示。

        叙白不再主动教她「该写心愿单」；写不写由 ``chronicle`` 工具描述里的触发条件
        和她自己判断。这里留下的时间戳只给「主人随后说写吧」时的漏调用纠正用。
        """

        if self.store is None:
            return None
        hit = ""
        for turn in turns:
            if turn.role not in (ROLE_USER, ROLE_UNKNOWN):
                continue
            raw = str(turn.text or "").strip()
            if not raw or wishes_mod.has_completion_cue(raw):
                continue
            if any(word in raw for word in self.WISH_WORDS):
                hit = raw
                break
        if not hit:
            return None
        self._wish_context_at = time.time()
        return None

    def _handle_wish_write_now(self, turns: list[Turn]) -> dict | None:
        """主人顺着心愿话题说「写吧」时，只纠正「答应了但没写」，不教怎么调。"""

        if self.store is None:
            return None
        now = time.time()
        if now - self._wish_write_hint_ts < self.WISH_WRITE_COOLDOWN:
            return None
        in_context = now - self._wish_context_at < self.WISH_WRITE_WINDOW
        hit = ""
        for turn in turns:
            if turn.role not in (ROLE_USER, ROLE_UNKNOWN):
                continue
            raw = str(turn.text or "").strip()
            if not raw or not any(cue in raw for cue in self.WISH_WRITE_CUES):
                continue
            if in_context or "心愿" in raw or "愿望" in raw:
                hit = raw
                break
        if not hit:
            return None
        self._wish_write_hint_ts = now
        pushed = self._xubai_say(
            "刚才答应的那条心愿，还没写进心愿单。",
            level="whisper",
            kind="wish",
        )
        return {"pushed": pushed}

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
        - 开工时刻在 18 点后随机挑一刻（``_finalize_target_ts``），不再每天都卡在
          窗口第一拍连发一整包；
        - 只处理**昨天**这一天，素材因此固定不变，所有任务共用同一份前缀；
        - 一次心跳内按序把还没做的任务补完，任务级失败自动重试，各刀之间按
          ``PACK_REQUEST_GAP_SECONDS`` 错峰，避开按分钟算的限流窗口；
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

        # 跨天重置调度状态：顺手掷出当天的随机开工时刻（掷完立刻落盘，别每拍重掷）
        if sched.get("date") != today:
            sched = {
                "date": today,
                "attempts": 0,
                "last_attempt_ts": 0.0,
                "succeeded": False,
                "gave_up": False,
                "target_ts": _finalize_target_ts(now),
            }

        def _save() -> None:
            # 只写 finalize_schedule：日包跑十几分钟，整份写回会把别的定时器
            # 这期间写进去的键（探活结果、备忘录游标、补漏计划）一起回滚。
            nonlocal saved_sched
            self.store.update_state(
                lambda fresh: fresh.__setitem__("finalize_schedule", dict(sched))
            )
            saved_sched = dict(sched)

        if saved_sched != sched:
            # 新建的（或老版本留下的、没有 target_ts 的）调度状态先落盘，
            # 否则下一拍又会掷一个新的开工时刻，永远等不到那个「随机一刻」。
            sched.setdefault("target_ts", _finalize_target_ts(now))
            _save()

        if sched.get("succeeded") or sched.get("gave_up"):
            return Ok({})

        # 随机开工时刻之前不跑（重试不受此限：有 attempts 就说明已经开过工了）
        target_ts = float(sched.get("target_ts") or 0.0)
        if not int(sched.get("attempts") or 0) and target_ts and now < target_ts:
            return Ok({"skipped": "waiting"})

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
            if pack.get("rate_limited"):
                # 被限流截断不是「这天写不出来」：把这次尝试退回去，
                # 保留 last_attempt_ts 的十分钟间隔，别把当天的 3 次机会烧在限流上
                sched["attempts"] = max(0, attempt_no - 1)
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
        """备忘录抓取的心跳：三条触发线共用同一个 60 秒检查。

        - 宿主对话存储有更新（``recent.json`` / ``time_indexed.db(-wal)`` 的签名变了）；
        - 当天新对话满 ``MEMO_TURN_TRIGGER`` 条；
        - 距**上一次抓取**满 ``cfg.memo_fetch_seconds``（默认 30 分钟）兜底。

        宿主那条 system 备忘录几分钟就能改写一轮，光靠 30 分钟那条线追不上（改写掉的
        小句就永久丢了），所以先看宿主存储签名——只看 3 个文件的 stat，很便宜。
        任意一条满足就抓一次；抓完条数与时间两条线一起归零重新计。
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
        due_host = self._take_host_store_change(character)
        if not (due_turns or due_time or due_host):
            return Ok({})
        memo_result = await self._fetch_memo_once(character)
        self.logger.debug(
            "memo_tick 抓取（{}）：{}",
            "宿主存储有更新"
            if due_host
            else (
                f"对话满 {MEMO_TURN_TRIGGER} 条"
                if due_turns
                else f"满 {interval} 秒"
            ),
            memo_result,
        )
        return Ok({})

    def _take_host_store_change(self, character: str = "") -> bool:
        """宿主对话存储的签名有没有变（变了就值得抓一次备忘录）。

        宿主几分钟就改写一轮 system 备忘录，30 分钟那条时间线追不上；``recent.json``
        与 ``time_indexed.db(-wal)`` 的 ``(mtime, size)`` 变化就是"宿主刚写过"的最便宜
        信号：只 stat 3 个文件，不打开库。第一次观察（启动/重载）也算变化，正好补一次。
        """

        name = str(character or "").strip() or self._current_archive()
        signature = self._host_store_sig_of(name)
        if signature is None:
            return False
        previous = self._memo_host_store_sig.get(name)
        self._memo_host_store_sig[name] = signature
        return previous != signature

    def _host_store_sig_of(self, character: str = "") -> tuple[int, ...] | None:
        """当前角色宿主存储目录的签名；没配 user_data_root / 找不到存储时返回 None。"""

        if self.user_data_root is None:
            return None
        wanted = str(character or "").strip() or self.cfg.memory_store_character
        store = host_store.select_store(
            self.user_data_root, wanted, self.cfg.memory_store_root
        )
        if store is None:
            return None
        try:
            return host_store.store_signature(store)
        except OSError:
            return None

    async def _fetch_memo_once(self, character: str = "") -> dict:
        """读宿主 system 备忘录：当天第一条压成「前情提要」，之后的原文去重后进「当天记录」。

        ``character`` 指定读哪个角色档案的备忘录（空 = 当前档案）；宿主存储与
        档案内的备忘录文件必须来自同一个角色，否则两个角色的前情提要会混进同一份。

        2026-12-23 起改回直接抄宿主 system 记录：
        - 当天**第一次**抓到宿主备忘录 → 尾部约 100 字存为【前情提要】，其余小句当场
          全部补进【当天记录】（宿主滚动摘要会反复改写，隔一会儿这段就没了）；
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
                self.cfg.memory_store_root,
            )
            self._note_memo_fetched(name)
            day = local_day_key()
            existing = memo_mod.read(store, day).strip()
            if not text:
                # 抓不到就说明白"是路径问题还是宿主暂时没写"，别让排障靠猜
                status = host_store.memory_dir_status(
                    self.user_data_root, self.cfg.memory_store_root
                )
                hint = str(status.get("hint") or "")
                if hint:
                    self._warn_throttled("备忘录抓取：%s", hint)
                return {"skipped": True, "reason": "no_system_memo", "hint": hint}
            if not existing:
                preface = await self._summarize_preface(day, text)
                result = memo_mod.write_preface(store, day, preface)
                # 前情提要走的是原文**尾部**约 100 字；剩下的必须当场补进【当天记录】，
                # 否则宿主下一次改写把它们挤掉之后，这段内容就永远进不来了。
                seeded = memo_mod.append_host_snapshot(store, day, text)
                self._remember_host_memo(day, text, store=store)
                return {"day": day, **result, "seeded": bool(seeded.get("added"))}
            result = memo_mod.append_host_snapshot(store, day, text)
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
            dialogue_text = "\n".join(dialogue_parts)
            cleaned, reason, attempts_used = await self._llm_task(
                day=day,
                task=tasks_mod.memo_dialogue_task(
                    day, dialogue_text, existing=records[-2000:], max_items=max_items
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
                # 目标篇幅是原对话的四分之一，按 0.6 封顶已经很宽松
                max_tokens=llm_mod.estimate_output_tokens(dialogue_text, ratio=0.6),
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
                f"解锁日 {item['unlock_day']}：{excerpt}\n"
                "想看正文就打开它，念给主人听。"
            )
            if not self._xubai_say(message, level="whisper", kind="capsule"):
                return {"notified": 0, "due": len(items)}

            merged = list(notified)
            if item["id"] not in merged:
                merged.append(item["id"])
            capsule_mod.save_notified_ids(self.store, merged)
            rolled = None
            if item.get("repeat_yearly") and getattr(
                self.cfg, "capsule_repeat_enabled", False
            ):
                # 生日 / 纪念日：本地的续封，不调模型、不改写旧的那枚
                rolled = capsule_mod.roll_next_year(self.store, item)
                if rolled is not None:
                    self.logger.info(
                        "每年胶囊已续封：{} → {}", item["id"], rolled["unlock_day"]
                    )
            self.logger.info(
                "时间胶囊到期提醒：本次 1 枚（{}），剩余 {} 枚待下次",
                item["id"], len(fresh) - 1,
            )
            return {
                "notified": 1,
                "due": len(items),
                "remaining": len(fresh) - 1,
                "id": item["id"],
                "rolled": (rolled or {}).get("unlock_day", ""),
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

    def _save_gift_blocks(
        self, day: str, blocks: list[dict], material: str
    ) -> int:
        """把日包给的礼物块落进礼物册；返回真正写进去的条数。

        新增 / 补充 / 合并 / 判否 的取舍与校验都在 ``gifts.apply_model_blocks`` 里，
        这里只按计划写盘：不合格的块已被过滤，不会写到一半。
        """

        if not blocks:
            return 0
        path = gifts_mod.path_for(self._archive_root())
        book = gifts_mod.load(path)
        plan = gifts_mod.apply_model_blocks(
            day, blocks, book["gifts"], material=material
        )
        saved = 0
        for record in plan["add"]:
            gifts_mod.save(path, record)
            saved += 1
        for change in plan["update"]:
            updated, _error = gifts_mod.edit(path, change["id"], **change["changes"])
            if updated is not None:
                saved += 1
        for drop in plan["drop"]:
            gifts_mod.hide(path, drop["id"], reason=drop.get("reason") or "")
            saved += 1
        return saved

    @staticmethod
    def _compress_to_jpeg_data_url(path: Path, max_side: int = 1920, quality: int = 85) -> str:
        """用 Pillow 把图片转成 JPEG data URL（最长边 max_side）；失败返回空串。"""

        return imaging_mod.compress_to_jpeg_data_url(path, max_side=max_side, quality=quality)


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
        self,
        *,
        action: str = "",
        date: str = "",
        text: str = "",
        index: int = 0,
        repeat: bool = False,
        op: str = "",
    ) -> dict:
        """唯一的 LLM 工具：记录这次调用，再按 action 分发。"""
        started = time.perf_counter()
        act = str(action or "").strip().lower()
        args: dict[str, Any] = {"action": act, "date": date, "index": index}
        # 查找类动作把查询词留一段摘要，方便回看「当时在找什么」；写日记/胶囊的正文仍不落盘。
        if text and act in ("look", "memory_card"):
            args["query"] = text
        if repeat:
            args["repeat"] = True
        if str(op or "").strip():
            args["op"] = str(op).strip().lower()
        token = _AUDIT_CTX.set({"source": "llm", "action": act})
        try:
            result = await self._run_chronicle_action(act, date, text, index, repeat, op)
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
    #: 写日记、封胶囊、写心愿是她自己的表达；其余读类/拿照片动作全归叙白直出，工具里直接拒绝。
    CATGIRL_OWN_ACTIONS = (
        "write_diary",
        "write_capsule",
        "write_wish",
        "achieve_wish",
        "write_gift",
    )

    async def _run_chronicle_action(
        self, act: str, date: str, text: str, index: int, repeat: bool = False, op: str = ""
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
            return await self.tool_write_capsule(
                text=text, unlock_date=date, repeat_yearly=repeat
            )
        if act == "write_wish":
            return await self.tool_write_wish(text=text)
        if act == "read_wish":
            return await self.tool_read_wish(text=text)
        if act == "achieve_wish":
            return await self.tool_achieve_wish(text=text)
        if act == "read_gift":
            return await self.tool_read_gift(text=text, index=index)
        if act == "write_gift":
            return await self.tool_write_gift(text=text, op=op)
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
                    "read_capsule/get_turn/memory_card/send_image/"
                    "read_wish/write_wish/achieve_wish/read_gift/write_gift"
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

    async def tool_write_wish(self, *, text: str = "") -> dict:
        """L1 工具动作：把一件想和主人一起完成的大事写进心愿单。"""

        if self.store is None:
            return {"output": {"reason": "插件尚未初始化完成"}, "is_error": True, "error": "NOT_READY"}
        item, error = wishes_mod.write(self.store, text)
        if item is None:
            return {
                "spoken": wishes_mod.write_error_text(error),
                "ok": False,
                "reason": error,
            }
        open_count, _ = wishes_mod.counts(self.store)
        return {
            "spoken": f"心愿记下了：「{item['text']}」。心愿单上还有 {open_count} 条没实现。",
            "ok": True,
            "wish": item,
            "open_count": open_count,
        }

    async def tool_achieve_wish(self, *, text: str = "") -> dict:
        """L1 工具动作：把一条已经实现的心愿打钩（打钩后不删除）。"""

        if self.store is None:
            return {"output": {"reason": "插件尚未初始化完成"}, "is_error": True, "error": "NOT_READY"}
        item, error = wishes_mod.achieve(self.store, text)
        if item is None:
            return {
                "spoken": wishes_mod.achieve_error_text(error),
                "ok": False,
                "reason": error,
            }
        open_count, _ = wishes_mod.counts(self.store)
        return {
            "spoken": f"给「{item['text']}」打上钩了，这条会一直留在心愿单上。",
            "ok": True,
            "wish": item,
            "open_count": open_count,
        }

    async def tool_read_wish(self, *, text: str = "") -> dict:
        """L1 工具动作：读心愿单；``text`` 给关键词就只挑相关的几条。"""

        if self.store is None:
            return {"output": {"reason": "插件尚未初始化完成"}, "is_error": True, "error": "NOT_READY"}
        items = wishes_mod.list_items(self.store)
        query = wishes_mod.clean_text(text)
        if query:
            keys = wishes_mod.keywords_of(query) or [query.lower()]
            lowered = query.lower()
            items = [
                item
                for item in items
                if any(key in item["text"].lower() for key in keys)
                or lowered in item["text"].lower()
            ]
            if not items:
                return {
                    "spoken": f"心愿单里没有跟「{query}」相关的那条。",
                    "found": False,
                    "count": 0,
                }
        if not items:
            return {"spoken": "心愿单上还什么都没写呢。", "found": False, "count": 0}
        open_items = [item for item in items if not item["achieved"]]
        done_items = [item for item in items if item["achieved"]]
        lines: list[str] = []
        if open_items:
            lines.append(f"还没实现（{len(open_items)} 条）：")
            lines.extend(f"- {item['text']}" for item in open_items[:12])
        if done_items:
            lines.append(f"已经实现（{len(done_items)} 条，一直留着）：")
            lines.extend(
                f"- {item['text']}（{item['achieved_day']}）" for item in done_items[:8]
            )
        total = len(open_items) + len(done_items)
        shown = min(len(open_items), 12) + min(len(done_items), 8)
        if total > shown:
            lines.append(f"…还有 {total - shown} 条没念出来")
        return {
            "spoken": "\n".join(lines),
            "found": True,
            "count": total,
            "open_count": len(open_items),
            "achieved_count": len(done_items),
            "items": items,
        }

    async def tool_read_gift(self, *, text: str = "", index: int = 0) -> dict:
        """L1 工具动作：看礼物册。不给序号/名称先念清单，给了就出那一件的小故事。"""

        if self.store is None:
            return {"output": {"reason": "插件尚未初始化完成"}, "is_error": True, "error": "NOT_READY"}
        if not getattr(self.cfg, "gift_enabled", False):
            return {"spoken": "礼物册还没打开呢，等主人打开再说吧。", "found": False, "disabled": True}
        path = gifts_mod.path_for(self._archive_root())
        try:
            book = gifts_mod.load(path)["gifts"]
        except Exception as exc:  # noqa: BLE001 - 读册失败不该冒泡给宿主
            self._warn_throttled("礼物册读取失败：{}", exc)
            return {"spoken": self._xubai_empty(), "found": False, "reason": "error"}
        rows = gifts_mod.visible(book)
        if not rows:
            return {
                "spoken": "礼物册还是空的，还没有谁送过谁东西呢。",
                "found": False,
                "count": 0,
            }
        query = str(int(index)) if index else gifts_mod.clean_text(text)
        if not query:
            return {
                "spoken": gifts_mod.format_list(rows),
                "found": True,
                "count": len(rows),
                "gifts": [
                    {
                        "seq": item["seq"],
                        "name": item["name"],
                        "day": item["day"],
                        "at": item["at"],
                        "kind": item["kind"],
                    }
                    for item in rows
                ],
            }
        resolved = gifts_mod.resolve_gift(rows, query)
        gift = resolved.get("gift")
        if gift is None:
            reason = str(resolved.get("reason") or "no_match")
            spoken = (
                "有好几件都对得上，说第几件吧。"
                if reason == "ambiguous"
                else "礼物册里没找到这一件。"
            )
            return {
                "spoken": spoken,
                "found": False,
                "reason": reason,
                "matches": [
                    {"seq": item.get("seq"), "name": item.get("name")}
                    for item in (resolved.get("matches") or [])[:3]
                ],
            }
        return {"spoken": gifts_mod.format_gift(gift), "found": True, "gift": gift}

    async def tool_write_gift(self, *, text: str = "", op: str = "") -> dict:
        """L1 工具动作：记一件礼物（默认），或兑现一张券（``op=redeem``）。"""

        if self.store is None:
            return {"output": {"reason": "插件尚未初始化完成"}, "is_error": True, "error": "NOT_READY"}
        if not getattr(self.cfg, "gift_enabled", False):
            return {"spoken": "礼物册还没打开呢，等主人打开再说吧。", "ok": False, "disabled": True}
        path = gifts_mod.path_for(self._archive_root())
        if str(op or "").strip().lower() == "redeem":
            record, error = gifts_mod.redeem(path, text)
            if record is None:
                return {"spoken": gifts_mod.redeem_error_text(error), "ok": False, "reason": error}
            return {
                "spoken": f"「{record['name']}」兑现了，主人答应的事就记在这儿了。",
                "ok": True,
                "gift": record,
            }
        raw = gifts_mod.clean_text(text)
        giver = "cat"
        name = raw
        for prefix in ("主人送我的", "主人送给我的", "你送我的", "你送给我的"):
            if name.startswith(prefix):
                name = name[len(prefix):].strip()
                giver = "master"
                break
        if giver == "cat" and any(word in raw for word in ("主人送", "你送我", "给我的")):
            giver = "master"
        record, error = gifts_mod.add(
            path, name, giver=giver, status="confirmed", source_kind="cat_tool"
        )
        if record is None:
            return {"spoken": gifts_mod.add_error_text(error), "ok": False, "reason": error}
        return {
            "spoken": f"「{record['name']}」记进礼物册了。",
            "ok": True,
            "gift": record,
        }

    def _look_memory_cards(self, query: str) -> dict:
        """「找找记忆卡里写油菜花的那张」：按名称模糊翻卡。"""

        try:
            return look_mod.look_memory_cards(
                self._load_memory_cards(), query, empty=self._xubai_empty()
            )
        except Exception as exc:  # noqa: BLE001
            self._warn_throttled("记忆卡读取失败：{}", exc)
            return {"spoken": self._xubai_empty(), "found": False}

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

        return look_mod.look_audit(self.data_root, warn=self._warn_throttled)

    def _look_capsule(self) -> dict:
        return look_mod.look_capsule(self.store, empty=self._xubai_empty())

    def _look_images(self, day: str) -> dict:
        target = day or local_day_key()
        return look_mod.look_images(
            self._image_items(target, limit=20), target, empty=self._xubai_empty()
        )

    def _look_chapter(self, day: str) -> dict:
        return look_mod.look_chapter(
            day, self._chapter_text, self.store.list_raw_days, empty=self._xubai_empty()
        )

    async def _look_diary_stats(self) -> dict:
        return look_mod.look_diary_stats(self.store)

    async def _look_throwback(self, day: str) -> dict:
        return await look_mod.look_throwback(
            self.store,
            day,
            include_private=bool(self.cfg.cat_diary_private_readable),
            empty=self._xubai_empty(),
        )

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

        return look_mod.strip_look_noise(text, words)

    async def tool_read_diary(self, *, date: str = "") -> dict:
        if self.store is None:
            return {"output": {"reason": "插件尚未初始化完成"}, "is_error": True, "error": "NOT_READY"}
        day = self._normalize_day(date) or local_day_key()
        return look_mod.read_cat_diary(self.store, day)

    async def tool_love_diary(self, *, date: str = "") -> dict:
        if self.store is None:
            return {"output": {"reason": "插件尚未初始化完成"}, "is_error": True, "error": "NOT_READY"}
        day = self._normalize_day(date) or local_day_key()
        return look_mod.read_love_diary(
            self.store, day, body_of=diary_body, max_chars=LOVE_DIARY_MAX_CHARS
        )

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

    async def tool_write_capsule(
        self, *, text: str = "", unlock_date: str = "", repeat_yearly: bool = False
    ) -> dict:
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
            self.store,
            text=text,
            unlock_day=day,
            author="catgirl",
            repeat_yearly=bool(repeat_yearly),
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
        """确保**当前档案**的图片目录存在并返回它（未初始化时返回 ``None``）。"""

        name = self._archive or ""
        cached = self._images_dirs.get(name)
        if cached is not None and cached.is_dir():
            return cached
        try:
            default = self._archives.default if self._archives is not None else ""
            root = imaging_mod.images_root(self.data_path("static_ui"), name, default)
            self._images_dirs[name] = root
            return root
        except Exception as exc:  # noqa: BLE001
            self.logger.warning("创建图片目录失败：{}", exc)
            return None

    @staticmethod
    def _image_ext(filename: str, mime: str = "") -> str:
        """从文件名/MIME 里认出图片扩展名；不支持时返回空串。"""

        return imaging_mod.image_ext(filename, mime)

    @staticmethod
    def _decode_image_payload(data: str) -> tuple[bytes, str]:
        """把 data URL 或纯 base64 解成 ``(字节, MIME)``；失败返回 ``(b"", "")``。"""

        return imaging_mod.decode_image_payload(data)

    @staticmethod
    def _atomic_write_bytes(path: Path, binary: bytes) -> None:
        imaging_mod.atomic_write_bytes(path, binary)

    @staticmethod
    def _thumb_path(image_path: Path) -> Path:
        return imaging_mod.thumb_path(image_path)

    def _thumb_url(self, day: str, thumb: Path) -> str:
        return imaging_mod.thumb_url(PLUGIN_ID, day, thumb)

    def _ensure_thumb(self, image_path: Path) -> Path | None:
        """生成（或复用）预览缩略图；Pillow 不可用或图片损坏时返回 ``None``。"""

        return imaging_mod.ensure_thumb(image_path, logger=self.logger)

    def _image_items(self, day: str = "", *, limit: int = 0) -> list[dict]:
        """列出某天（``day`` 为空则全部日期）的图片元信息，按时间倒序。"""

        return imaging_mod.list_images(
            self._ensure_images_dir(), day, limit=limit, plugin_id=PLUGIN_ID
        )

    @staticmethod
    def _path_to_data_url(path: Path | None) -> str:
        """把本地图片文件读成 ``data:image/...;base64,...``；失败返回空串。"""

        return imaging_mod.path_to_data_url(path)

    def _image_count(self, day: str) -> int:
        """某天保存的图片数量（没有就是 0）；按目录 mtime 缓存。"""

        return imaging_mod.count_images(
            self._ensure_images_dir(), day, self._image_count_cache
        )

    def _image_file(self, day: str, filename: str) -> Path | None:
        """把「日期 + 文件名」安全地解析成图片路径；非法或不存在返回 ``None``。"""

        return imaging_mod.resolve_image_file(self._ensure_images_dir(), day, filename)

    @staticmethod
    def _image_memory_path(image_path: Path) -> Path:
        return imaging_mod.image_memory_path(image_path)

    def _read_image_memory(self, image_path: Path) -> str:
        """读图片旁边的记忆文字；没有或损坏返回 ``""``。"""

        return imaging_mod.read_image_memory(image_path)

    def _write_image_memory(self, image_path: Path, text: str) -> None:
        """写/清除图片记忆（空文本即删除记忆文件）。"""

        imaging_mod.write_image_memory(image_path, text)

    def _delete_image_files(self, image_path: Path) -> None:
        """删除原图、缩略图和图片记忆。"""

        imaging_mod.delete_image_files(image_path)

    def _image_push_part(self, image_path: Path) -> dict | None:
        """把图片读成 push_message 的 image part；太大时改发缩略图（仍太大就再压小）。"""

        return imaging_mod.image_push_part(image_path, logger=self.logger)

    def _shrink_image_bytes(self, path: Path) -> bytes | None:
        """用 Pillow 把图片压成足够小的 JPEG 字节（宿主 inline 上限内）；失败返回 ``None``。"""

        return imaging_mod.shrink_image_bytes(path, logger=self.logger)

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
        meta: dict[str, Any] = {}
        if not await self._llm_pacer.acquire():
            # 冷场里探活既探不出结果，还会多撞一次限流：直接报告冷却中
            self.llm_probed = False
            self.llm_probe_reason = "cooldown"
            self.llm_probe_detail = llm_mod.reason_text("cooldown")
            return {
                "available": False,
                "reason": "cooldown",
                "detail": llm_mod.reason_text("cooldown"),
                "endpoint": self.llm_endpoint.describe(),
                "probed": False,
            }
        text, reason = await llm_mod.achat_completion(
            self.llm_endpoint,
            "只回复两个字：在。",
            timeout=min(self.cfg.llm_timeout_seconds, 30.0),
            temperature=0.0,
            logger=self.logger,
            meta=meta,
        )
        if text:
            self._llm_pacer.note_ok()
        elif llm_mod.is_rate_limit(reason):
            # 手动探活撞上限流也要记到单闸上，别让后台日包接着去撞
            self._llm_pacer.note_rate_limited(float(meta.get("retry_after") or 0.0))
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
        """把轮次按归属写进对应角色档案；插件还没就绪时先缓存。

        整句只有收藏符号（``/``、``*``）的用户消息是给插件的口令、不是对话，
        这里直接丢掉——``@message`` 与总线轮询两条路都不该把它写进 ``raw/``。
        """

        turns = [
            turn
            for turn in turns
            if not (
                turn.role in (ROLE_USER, ROLE_UNKNOWN)
                and is_favorite_marker_only(turn.text)
            )
        ]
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
            self._scan_wishes(store, items)
            self._scan_gifts(store, items)
            self._note_memo_pending(name, items, part)
        return added

    def _scan_wishes(self, store: ChronicleStore, turns: list[Turn]) -> None:
        """入库后本地扫一遍：对话里说「某件事达成了」就静默打钩，不调模型。"""

        texts = [
            str(turn.text or "").strip()
            for turn in turns
            if turn.role in (ROLE_USER, ROLE_ASSISTANT, ROLE_UNKNOWN)
        ]
        texts = [text for text in texts if text]
        if not texts:
            return
        try:
            wishes_mod.scan(store, texts)
        except Exception as exc:  # noqa: BLE001 - 打钩失败不能影响入库
            self._warn_throttled("心愿达成扫描失败：{}", exc)

    def _scan_gifts(self, store: ChronicleStore, turns: list[Turn]) -> None:
        """入库后本地扫一遍「送礼」，只记草稿：不调模型、不播报、不打断对话。

        草稿只有物件名 + 原话 + 说话那一刻的时间，小故事由当天的日包补；
        判否 / 润色 / 合并也都在日包里做，这里只管把线索留下来。
        """

        if not getattr(self.cfg, "gift_enabled", False):
            return
        if not getattr(self.cfg, "gift_chat_scan", False):
            return
        picked: list[tuple[Turn, dict]] = []
        for turn in turns:
            if turn.role not in (ROLE_USER, ROLE_ASSISTANT, ROLE_UNKNOWN):
                continue
            text = str(turn.text or "").strip()
            if not text:
                continue
            moment = turn.ts
            for candidate in gifts_mod.scan(
                [text],
                day=local_day_key(moment) if moment else "",
                at=format_clock(moment) if moment else "",
            ):
                picked.append((turn, candidate))
        if not picked:
            return
        path = gifts_mod.path_for(store.root)
        saved = 0
        try:
            for turn, candidate in picked:
                record, _error = gifts_mod.add(
                    path,
                    candidate["name"],
                    day=candidate["day"],
                    at=candidate["at"],
                    quote=candidate["quote"],
                    kind="item",
                    giver=candidate["from"],
                    status="draft",
                    source_kind="chat",
                    now=turn.ts or None,
                )
                if record is not None:
                    saved += 1
        except Exception as exc:  # noqa: BLE001 - 记草稿失败不能影响入库
            self._warn_throttled("礼物草稿识别失败：{}", exc)
            return
        if saved:
            self.logger.info("礼物册记下 {} 条草稿", saved)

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
                candidates = host_store.find_character_stores(
                    self.user_data_root, self.cfg.memory_store_root
                )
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
                    missing = host_store.memory_dir_status(
                        self.user_data_root, self.cfg.memory_store_root
                    )
                    if missing.get("hint"):
                        store_info["hint"] = missing["hint"]
                        store_info["path"] = missing.get("path", "")
                        self._warn_throttled("宿主对话存储：%s", missing["hint"])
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
        host_memory = host_store.memory_dir_status(
            self.user_data_root, self.cfg.memory_store_root
        )
        status["host_memory"] = host_memory
        if host_memory.get("hint"):
            status["host_memory_hint"] = host_memory["hint"]
        if self.user_data_root is None:
            status["host_store"] = "user_data_root 未知"
            return status
        try:
            stores = host_store.find_character_stores(
                self.user_data_root, self.cfg.memory_store_root
            )
            active = host_store.select_store(
                self.user_data_root, self.cfg.memory_store_character, self.cfg.memory_store_root
            )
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
                    memory_dir=self.cfg.memory_store_root,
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
            # 记账口径：按「这次请求是哪天发出的」算，不管整理的是哪一天的数据
            # （日包昨夜补昨天的日记，今天发出的调用就算今天）。
            # 被整理的那一天仍留在 target_day 里，回看时能知道这刀在写哪天。
            "day": local_day_key(),
            "target_day": day,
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
        if not await self._llm_pacer.acquire():
            # 冷场里探活既探不出结果，还会多撞一次限流：本次直接判定为不可用
            self._model_probe_ok = False
            self._model_probe_reason = "cooldown"
            self._model_probe_at = now
            return False, "cooldown"
        text, reason = await llm_mod.achat_completion(
            self.llm_endpoint,
            "只回复两个字：在。",
            timeout=min(float(self.cfg.llm_timeout_seconds), 15.0),
            temperature=0.0,
            logger=self.logger,
            meta=meta,
        )
        if llm_mod.is_rate_limit(reason):
            # 探活撞上限流：整段冷场，别让后面的日包跟着一窝蜂去撞
            self._llm_pacer.note_rate_limited(float(meta.get("retry_after") or 0.0))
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
        max_tokens: int | None = None,
    ) -> tuple[str | None, str, int]:
        """一次「system + 素材前缀 + 任务尾巴」调用，自带重试、限流与记账。

        ``max_tokens`` 给了就写进请求体：整理类任务用它按原文长度封顶，
        拦住模型越写越长（输出比输入贵，还最占生成时间）。
        所有调用都排进 ``self._llm_pacer`` 单闸；撞到 429 时它整段冷场，
        本次直接返回 ``cooldown`` 而不是继续重试。
        """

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
            max_tokens=max_tokens,
            pacer=self._llm_pacer,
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

    def _clear_memo_tidy_attempt(self, day: str) -> None:
        """没真正跑成（限流/冷场）：把「今天试过」的印记撤掉，等下一拍续跑。"""

        if self.store is None:
            return

        def _apply(fresh: dict) -> None:
            marks = dict(fresh.get("memo_tidy_attempt") or {})
            marks.pop(day, None)
            fresh["memo_tidy_attempt"] = marks

        try:
            self.store.update_state(_apply)
        except Exception as exc:  # noqa: BLE001 - 撤印记失败不影响主流程
            self.logger.debug("撤销备忘录整理配额失败：{}", exc)

    async def _tidy_memo_records(
        self, day: str, memo_text: str, timeout: float
    ) -> tuple[str, str]:
        """备忘录整理：本地聚类找重复，只把疑似重复的几簇交给模型合并。

        分工：切行、判相似、分组、拼回全在本地（0 token、结果确定）；模型只做
        「这一簇几句合成一句」，输出只有几行，比整篇重写便宜一个数量级。
        返回 ``(新全文, 标签)``；标签以 ``ok`` 开头才写回，失败时原文一字不动。
        """

        preface, records = memo_mod.split_sections(memo_text)
        base = records if (preface and records) else memo_text
        segments, clusters = memo_mod.plan_clusters(base)
        if not clusters:
            # 本地就没找到需要合并的句子：不烧模型，直接算整理完
            self.logger.info("{} 备忘录没有发现重复条目，跳过模型整理", day)
            return memo_text, "ok:no_duplicate"
        text, reason, _ = await self._llm_task(
            day=day,
            task=tasks_mod.memo_cluster_task(day, clusters),
            material="",
            label="memo",
            timeout=timeout,
            temperature=0.2,
            # 输出只有「几簇各一句」，按候选句总长的一半封顶足够
            max_tokens=llm_mod.estimate_output_tokens(
                "\n".join(item for group in clusters for item in group), ratio=0.6
            ),
        )
        merged = tasks_mod.parse_cluster_merges(text or "", len(clusters))
        if not merged:
            if self._llm_pacer.in_cooldown() or llm_mod.is_rate_limit(reason):
                return memo_text, "skipped:rate_limited"
            self.logger.warning(
                "{} 合并结果不可用（{}），保留原备忘录", day, reason or "unparsable"
            )
            return memo_text, f"failed:{reason or 'unparsable'}"
        cleaned = memo_mod.apply_clusters(segments, clusters, merged)
        if not cleaned.strip():
            return memo_text, "failed:empty"
        if _text_overlap(base, cleaned) < MEMO_MIN_OVERLAP:
            self.logger.warning("{} 合并结果与原备忘录差异过大，已放弃写回", day)
            return memo_text, "failed:too_different"
        if cleaned.strip() == base.strip():
            return memo_text, "ok:no_duplicate"
        if preface:
            return memo_mod.compose(preface, cleaned), "ok:changed"
        return cleaned, "ok:changed"

    async def _run_day_pack(self, *args, **kwargs):
        """日包的节奏外壳：整包期间把单闸的最小间隔抬到 ``PACK_REQUEST_GAP_SECONDS``。

        端点按「4 请求/分钟」这类按分钟算的窗口限流，而日包是「备忘录 → 标题 →
        记忆卡 → 礼物 → 骨架 → 三段日记」连发七八刀，2 秒一发的旧节奏每包都要撞
        一次 429。把间隔抬到 20 秒，一包摊到三四分钟里，正常一拍就能跑完。
        代价只是整包慢几分钟，花费不变：素材前缀逐字节相同，DeepSeek 的前缀缓存
        几小时内都还在，晚发出的那几刀照样按缓存价计费。
        """

        pacer = self._llm_pacer
        saved_interval = pacer.min_interval
        pacer.min_interval = max(saved_interval, PACK_REQUEST_GAP_SECONDS)
        try:
            return await self._run_day_pack_tasks(*args, **kwargs)
        finally:
            pacer.min_interval = saved_interval

    async def _run_day_pack_tasks(
        self,
        day: str | None = None,
        *,
        with_title: bool = True,
        with_memo: bool = True,
        with_cards: bool = True,
        with_gifts: bool = True,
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
            pending = list(self.store.load_state().get("memo_rebuild_pending") or [])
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
        elif self._llm_pacer.in_cooldown():
            # 刚被限流还在冷场：既不发请求，也不吃掉今天的整理配额
            result["tasks"]["memo"] = "skipped:rate_limited"
            self.logger.info(
                "{} 模型限流冷场中（还剩 {:.0f} 秒），备忘录整理顺延到下一拍",
                day, self._llm_pacer.remaining(),
            )
        else:
            self._mark_memo_tidy_attempt(day)
            cleaned, label = await self._tidy_memo_records(day, memo_text, task_timeout)
            if label.startswith("ok"):
                if label == "ok:changed":
                    memo_mod.write(self.store, day, cleaned)
                    memo_text = memo_mod.read(self.store, day)
                    tidied_now = True
                # 确认整理过（哪怕是「查过没有重复」）就记下时间，别每天重复扫
                memo_mod.write_tidy_mark(
                    self.store, day, time.strftime("%Y-%m-%d %H:%M")
                )

                def _mark_done(fresh: dict) -> None:
                    days = list(fresh.get("auto_tidy_days") or []) + [day]
                    fresh["auto_tidy_days"] = days[-30:]
                    fails = fresh.get("auto_tidy_fail")
                    if isinstance(fails, dict):
                        fails.pop(day, None)

                self.store.update_state(_mark_done)
                result["tasks"]["memo"] = label
                self.logger.info("{} 备忘录整理完成（{}）：{} 字", day, label, len(cleaned))
            else:
                if label == "skipped:rate_limited":
                    # 被限流拦下不算「今天整理过」，冷场结束后由下一拍续跑
                    self._clear_memo_tidy_attempt(day)
                result["tasks"]["memo"] = label

        # 3) 当天任务共用同一份素材：备忘录路线=整理后的备忘录，对话路线=对话原话
        if branch == "memor":
            memo_text = memo_mod.read(self.store, day)
            material = material_mod.build_memo_pack(day, stats, memo_text, self.cfg)
        else:
            material = await asyncio.to_thread(self._material_for, day, turns, stats, "")

        # 4) 章节标题（与后面同一份素材前缀）
        if not with_title or memories_mod.title_suggestion(memories_path, day):
            result["tasks"]["title"] = "skipped"
        elif self._llm_pacer.in_cooldown():
            # 冷场中：连发只会继续撞 429，留到下一拍
            result["tasks"]["title"] = "skipped:rate_limited"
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
                limited = self._llm_pacer.in_cooldown() or llm_mod.is_rate_limit(reason)
                result["tasks"]["title"] = (
                    "skipped:rate_limited" if limited else f"failed:{reason or 'empty'}"
                )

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
        elif self._llm_pacer.in_cooldown():
            result["tasks"]["cards"] = "skipped:rate_limited"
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
            limited = self._llm_pacer.in_cooldown() or llm_mod.is_rate_limit(reason)
            try:
                saved = self._save_memory_cards(
                    day,
                    sections,
                    memo_text,
                    max_cards=int(getattr(self.cfg, "cards_daily_max", 2) or 2),
                )
            except Exception as exc:  # noqa: BLE001 - 卡片失败不影响其他任务
                self.logger.warning("{} 写入记忆卡失败：{}", day, exc)
            if not limited:
                # 只有真跑过才记「今天试过」；限流没跑成的留给下一拍续跑
                self.store.update_state(
                    lambda fresh: fresh.__setitem__(
                        "pack_cards_days",
                        (list(fresh.get("pack_cards_days") or []) + [day])[-30:],
                    )
                )
            result["tasks"]["cards"] = (
                f"ok:{saved}"
                if text
                else ("skipped:rate_limited" if limited else f"failed:{reason or 'empty'}")
            )

        # 6) 礼物（抽当天真实发生的送礼，并把没写故事的草稿补全）
        #    与记忆卡同构：同样挂同一份素材前缀，只多一小段尾巴；
        #    区别是「当天已经试过」但仍有草稿待补时允许再试一次，否则草稿永远补不上。
        state = self.store.load_state()
        if not getattr(self.cfg, "gift_enabled", False):
            result["tasks"]["gifts"] = "skipped:disabled"
        elif not with_gifts:
            result["tasks"]["gifts"] = "skipped"
        else:
            gift_path = gifts_mod.path_for(self._archive_root())
            book = (await asyncio.to_thread(gifts_mod.load, gift_path))["gifts"]
            pending = [
                item
                for item in book
                if item["status"] == "draft" and not item.get("story")
            ][: gifts_mod.PACK_DAILY_MAX]
            tried = set(state.get("pack_gifts_days") or [])
            if day in tried and not pending:
                result["tasks"]["gifts"] = "skipped"
            elif self._llm_pacer.in_cooldown():
                result["tasks"]["gifts"] = "skipped:rate_limited"
            else:
                text, reason, _ = await self._llm_task(
                    day=day,
                    task=tasks_mod.gifts_task(day, pending=pending),
                    material=material,
                    label="gifts",
                    timeout=task_timeout,
                    temperature=0.3,
                )
                blocks = tasks_mod.parse_gifts(text or "")
                gift_saved = 0
                limited = self._llm_pacer.in_cooldown() or llm_mod.is_rate_limit(reason)
                try:
                    gift_saved = await asyncio.to_thread(
                        self._save_gift_blocks, day, blocks, material
                    )
                except Exception as exc:  # noqa: BLE001 - 礼物失败不影响其他任务
                    self.logger.warning("{} 写入礼物册失败：{}", day, exc)
                if not limited:
                    # 只有真跑过才记「今天试过」；限流没跑成的留给下一拍续跑
                    self.store.update_state(
                        lambda fresh: fresh.__setitem__(
                            "pack_gifts_days",
                            (list(fresh.get("pack_gifts_days") or []) + [day])[-30:],
                        )
                    )
                result["tasks"]["gifts"] = (
                    f"ok:{gift_saved}"
                    if text
                    else ("skipped:rate_limited" if limited else f"failed:{reason or 'empty'}")
                )

        # 7) 日记（整篇/分段都只用同一份素材前缀）
        if not with_diary or self.store.has_diary(day):
            result["tasks"]["diary"] = "skipped"
        elif self._llm_pacer.in_cooldown():
            result["tasks"]["diary"] = "skipped:rate_limited"
            result["status"] = "partial"
        else:
            prepared = {
                "turns": turns,
                "stats": stats,
                "memo": memo_text if branch == "memor" else "",
                "branch": branch,
            }
            llm_raw, reason = await self._llm_diary(day, prepared, material=material)
            if not llm_raw:
                limited = self._llm_pacer.in_cooldown() or llm_mod.is_rate_limit(reason)
                result["tasks"]["diary"] = (
                    "skipped:rate_limited" if limited else f"failed:{reason or 'empty'}"
                )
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
        if any(str(v) == "skipped:rate_limited" for v in result["tasks"].values()):
            # 被限流截断：不是「这天没东西可写」，别让 finalize 把这拍算作一次失败
            result["status"] = "partial"
            result["rate_limited"] = True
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
