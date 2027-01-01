"""插件配置解析（纯函数，便于单元测试）。

配置来自 ``plugin.toml`` / 用户运行配置里的 ``[chronicle]`` 段。
任何非法值都回落到默认值并在 ``warnings`` 里说明，绝不抛异常——
一个写错的配置项不应该让记录功能整体失效。
"""

from __future__ import annotations

from collections.abc import Mapping
from dataclasses import dataclass, field
from typing import Any

from .catalog import QUOTE_FOOTER as _QUOTE_FOOTER
from .catalog import TOPIC_FOOTER as _TOPIC_FOOTER
from .catalog import TOPIC_LEAD as _TOPIC_LEAD
from .diary import MOODS as _DIARY_MOODS
from .models import resolve_favorite_marks

#: 运行配置里允许出现的两个段名，前者优先。
SECTION_NAMES = ("chronicle", "neko_daily_chronicle")

DIARY_ENGINES = ("auto", "local", "llm")
DIARY_STYLES = ("first_person", "third_person", "record")
LLM_PROVIDERS = ("auto", "host", "plugin")
DIARY_SOURCES = ("memor", "transcript", "auto")
MEMO_APPEND_MODES = ("tail", "line", "append")
SCREENING_MODES = ("line", "scene")
#: 叙白 / 猫娘档位（合并了原来的分工档位与描述档位）：
#: 1=叙白模式（口令全由叙白直出，猫娘只留写日记/封胶囊）；2=混合（默认，口令直出+猫娘也能调工具）；
#: 3=猫娘模式（叙白不抢答、不露面，全靠猫娘自己调用工具）。
SPIRIT_TIERS = (1, 2, 3)
#: 旧版分工档位 -> 新档位（向后兼容旧配置）。
LEGACY_SPIRIT_MODE_TIERS = {"spirit_only": 1, "mixed": 2, "catgirl_only": 3}

#: 猫娘日记的可见性取值（``private`` = 仅自己可见，但猫娘仍读得到）。
CAT_DIARY_VISIBILITIES = ("public", "private")
#: 猫娘日记允许的心情键（与 :data:`chronicle.diary.MOODS` 保持一致）。
CAT_DIARY_MOODS: tuple[str, ...] = ("neutral", *_DIARY_MOODS.keys())


def _parse_bool(value: Any) -> bool | None:
    """解析布尔值；无法识别时返回 None（由调用方记警告并回落默认值）。"""

    if isinstance(value, bool):
        return value
    if isinstance(value, (int, float)):
        return bool(value)
    if isinstance(value, str):
        text = value.strip().lower()
        if text in ("1", "true", "yes", "on", "y"):
            return True
        if text in ("0", "false", "no", "off", "n"):
            return False
    return None


def _parse_int(value: Any, *, minimum: int | None = None, maximum: int | None = None) -> int | None:
    if isinstance(value, bool):
        return None
    try:
        number = int(float(value))
    except (TypeError, ValueError):
        return None
    if minimum is not None and number < minimum:
        return None
    if maximum is not None and number > maximum:
        return None
    return number


def _parse_float(value: Any, *, minimum: float | None = None, maximum: float | None = None) -> float | None:
    if isinstance(value, bool):
        return None
    try:
        number = float(value)
    except (TypeError, ValueError):
        return None
    if minimum is not None and number < minimum:
        return None
    if maximum is not None and number > maximum:
        return None
    return number


def _parse_str(value: Any) -> str | None:
    if value is None:
        return None
    text = str(value).strip()
    return text or None


def _parse_str_list(value: Any) -> list[str] | None:
    if value is None:
        return None
    if isinstance(value, str):
        parts = [item.strip() for item in value.replace("，", ",").split(",")]
        return [item for item in parts if item]
    if isinstance(value, (list, tuple)):
        return [str(item).strip() for item in value if str(item).strip()]
    return None


@dataclass
class ChronicleConfig:
    """一次运行的完整配置快照。"""

    # 存档布局（相对于插件 data 目录）
    raw_dir: str = "raw"
    chapters_dir: str = "chapters"
    diary_dir: str = "diary"
    capsule_dir: str = "capsules"
    #: 时间胶囊到期提醒：默认每天指定时刻后检查一次，只把提醒递给猫娘。
    capsule_notify_enabled: bool = True
    capsule_notify_hour: int = 9
    #: 生日 / 纪念日胶囊：开着才把「每年」胶囊到期后自动续封下一年
    capsule_repeat_enabled: bool = False

    # 章节编排
    scene_gap_minutes: int = 30
    chapter_title_format: str = "第 {index} 章 · {date}"
    include_system: bool = False
    max_turn_chars: int = 4000

    # 日记
    diary_engine: str = "auto"
    diary_style: str = "first_person"
    diary_language: str = "zh-CN"
    diary_title_format: str = "{date} · 日记"
    keyword_top_n: int = 8
    highlight_top_n: int = 5
    llm_max_chars: int = 24000
    llm_timeout_seconds: float = 120.0
    #: 单次模型请求失败后的重试次数上限（含第一次，共尝试这么多次）。
    llm_retry_attempts: int = 3
    llm_temperature: float = 0.4
    #: 模型单价（元 / 百万 token）：缓存命中输入、未命中输入、输出。
    #: 默认取 DeepSeek 官方人民币价，换供应商时改这三项即可让用量看板重新估算。
    price_cache_hit: float = 0.5
    price_cache_miss: float = 4.0
    price_output: float = 12.0
    diary_source: str = "memor"
    memo_append_mode: str = "tail"

    # 检索是"想起"用的，窗口要够长、返回要够少：默认扫全部已有记录，最多回 8 条。
    # 7 天窗口会让"你之前说过油菜花"这种回忆直接查不到（命中 0 条）。
    search_default_days: int = 365
    search_default_limit: int = 8
    search_snippet_limit: int = 120
    search_include_diary: bool = True
    search_trigger_words: list[str] = field(
        default_factory=lambda: ["我说过", "我提过", "是不是说过", "之前说过"]
    )

    cat_diary_enabled: bool = True
    cat_diary_dir: str = "neko_diary"
    cat_diary_word_limit: int = 500
    #: 猫娘日记没写可见性时的默认值（public/private）。
    cat_diary_default_visibility: str = "public"
    #: 猫娘日记没写心情时的默认值（见 CAT_DIARY_MOODS）。
    cat_diary_default_mood: str = "neutral"
    #: 猫娘标了「私密」的日记是否可读（浏览页 / 插件面板）；猫娘自己始终读得到。
    cat_diary_private_readable: bool = True
    #: 断更催稿：连着几天没写日记就让叙白轻声提醒一次。默认关闭——写不写由她自己决定。
    cat_diary_nudge_enabled: bool = False

    # 放映厅：低频功能，只在打开放映页时读写；关闭时不启动任何后台任务。
    #: 放映厅总开关：默认关闭，重载后按保存的配置决定是否启用（关闭时不显示入口、不读写放映状态）
    screening_enabled: bool = False
    screening_dir: str = "screenings"
    screening_page_size: int = 60
    screening_default_mode: str = "line"
    #: 自动播放每一句的间隔秒数（由打开着的放映窗口自己计时）。
    screening_auto_interval: float = 2.5
    #: 猫娘在聊天里开口时自动暂停放映。
    screening_auto_pause_on_catgirl: bool = True
    #: 放映厅观后感的字数上限与标题格式。
    screening_review_word_limit: int = 300
    screening_review_title_format: str = "{date} · 放映厅观后感"

    # 拾光 · 对话目录悬浮窗：默认关闭；只有开启并输入 #拾光 才启动 Tk 窗口。
    catalog_enabled: bool = False
    catalog_command: str = "#拾光"
    catalog_send_respond: bool = False
    catalog_search_limit: int = 40
    catalog_width: int = 420
    catalog_height: int = 560
    catalog_ball_size: int = 64
    catalog_always_on_top: bool = True
    #: 搜索最多回看多少天；0 = 全部历史。默认限制，避免冷门词扫全库。
    catalog_max_scan_days: int = 365
    #: 窗口无操作多少分钟后自动缩球；再次闲置同样时间后关闭并释放 Tk 线程。
    catalog_idle_close_minutes: int = 10
    #: 送入对话历史保留条数。
    catalog_history_limit: int = 20
    #: 重新打开拾光时是否恢复上次搜索。
    catalog_restore_last_search: bool = True
    #: 送入聊天时模板的首尾文案；填空字符串表示不要这一段。
    catalog_quote_footer: str = _QUOTE_FOOTER
    catalog_topic_lead: str = _TOPIC_LEAD
    catalog_topic_footer: str = _TOPIC_FOOTER

    # 浏览页「点内容复制」的短语片段：拼成
    #   {copy_phrase_prefix} {date} {copy_phrase_mid} {index} {copy_phrase_index_unit} {copy_phrase_suffix}
    # 例如默认 → "把 2026-10-07 的第 13 条念给我听"。四段都可在配置里自定义。
    copy_phrase_prefix: str = "把"
    copy_phrase_mid: str = "的第"
    copy_phrase_index_unit: str = "条"
    copy_phrase_suffix: str = "念给我听"

    # 直接调用模型的端点（留空表示自动复用宿主配置）
    llm_provider: str = "auto"
    llm_base_url: str = ""
    llm_model: str = ""
    llm_api_key: str = ""

    # 采集
    capture_all_sources: bool = False
    poll_memory_limit: int = 50
    poll_conversation_limit: int = 200
    # 宿主自己的对话存储（memory/<角色>/time_indexed.db + recent.json）——
    # 这是唯一能同时拿到用户与角色双方对话的来源
    read_host_memory_store: bool = True
    memory_store_limit: int = 200
    memory_store_character: str = ""
    # 宿主记忆根目录（放 recent.json / time_indexed.db 的那一层）。留空 = <用户数据根>/memory；
    # 宿主换了位置或目录名不叫 memory 时在这里填，抓备忘录/补录都跟着走。
    memory_store_root: str = ""
    compile_on_startup: bool = True
    startup_backfill_days: int = 3
    finalize_enabled: bool = True

    # 每日备忘录（抓宿主 recent.json 的 system 备忘录，只追加新增段）
    memo_enabled: bool = True
    # 距上次抓取满这么多秒就抓一次（另一条线是同一天新对话满 20 条也抓；抓完两条线一起归零）
    memo_fetch_seconds: int = 1800
    auto_title_from_memo: bool = True
    #: 用模型整理备忘录时顺带给出的章节标题；关掉就回落到随机备忘录行/模板
    chapter_use_suggested_title: bool = True

    # 记忆卡：一次手动批量生成最多落库几张；之后每天整理昨日备忘录时自动补 1~2 张
    cards_run_limit: int = 5
    cards_daily_min: int = 1
    cards_daily_max: int = 2

    # 称呼（写进章节/日记的展示名）
    master_name: str = "主人"
    catgirl_name: str = "猫娘"
    #: 记录精灵的名字（默认「叙白」）：说话前缀、工具描述、点名触发都用它。
    spirit_name: str = "叙白"
    #: 叙白开口后是否让猫娘主动接话（默认关：只挂进上下文，等主人下一次说话一起带进去）。
    spirit_auto_reply: bool = False
    #: 叙白 / 猫娘档位：1=叙白模式；2=混合（默认）；3=猫娘模式。描述详略跟着档位走。
    spirit_tier: int = 2
    #: 句尾收藏符号：``prev`` 收猫娘上一句、``own`` 收主人这一句；
    #: 句尾再跟数字表示"从下往上第几条"（``/3`` = 猫娘倒数第 3 句）。
    favorite_prev_mark: str = "/"
    favorite_self_mark: str = "*"
    #: 「女儿」小实验总开关（默认关闭）：关闭后不监听启动/退出词、不读写 daughter/ 下的文件、不调模型。
    daughter_enabled: bool = False
    #: 礼物册总开关（默认关闭）：关闭后不扫对话、日包不抽礼物、浏览页不显示入口。
    gift_enabled: bool = False
    #: 总开关打开后，是否允许对话入库时本地识别「送礼」草稿（关掉只靠日包与手动）。
    gift_chat_scan: bool = True
    # 日记字数上限（本地第一人称日记按此截断）
    diary_word_limit: int = 400
    #: 分段写日记的段数：1=整篇一次生成；2~4=先出骨架再逐段写（共享同一份素材前缀，
    #: DeepSeek 前缀缓存命中后每段只付缓存价，长日记不会因单次超时而失败）。
    diary_segments: int = 3
    #: 分段写日记时每段的字数上限（实际还会按 diary_word_limit ÷ 段数 收紧，保证全篇不超限）。
    diary_segment_chars: int = 130

    # 隐私
    redact: list[str] = field(default_factory=list)

    warnings: list[str] = field(default_factory=list)

    # ── 构造 ────────────────────────────────────────────────────────

    @classmethod
    def from_mapping(cls, config: Mapping[str, Any] | None) -> ChronicleConfig:
        cfg = cls()
        warnings: list[str] = []
        if not isinstance(config, Mapping):
            cfg.warnings = ["配置无法读取（不是映射），全部使用默认值"]
            return cfg

        section: Mapping[str, Any] | None = None
        for name in SECTION_NAMES:
            candidate = config.get(name)
            if isinstance(candidate, Mapping):
                section = candidate
                break
        if section is None:
            cfg.warnings = ["未找到 [chronicle] 配置段，全部使用默认值"]
            return cfg
        # 宿主把配置页保存写成「根级扁平键」（"chronicle.daughter_enabled" = true），
        # 而 [chronicle] 段落里只有安装时快照的一部分键。冷启动若只认段落，
        # 段里没有的新键（女儿/放映厅/拾光/记忆卡开关…）会全部回落默认值——
        # 症状就是「配置页保存后生效，重载插件又变回关闭」。扁平键是配置页
        # 最近一次真正保存的值，优先级高于段落。
        flat: dict[str, Any] = {}
        for name in SECTION_NAMES:
            prefix = f"{name}."
            for key, value in config.items():
                if isinstance(key, str) and key.startswith(prefix) and len(key) > len(prefix):
                    flat[key[len(prefix):]] = value
        if flat:
            section = {**section, **flat}

        def note(key: str, value: Any, fallback: Any) -> None:
            warnings.append(f"{key}={value!r} 非法，已回落到 {fallback!r}")

        def int_field(key: str, current: int, *, minimum: int | None = None, maximum: int | None = None) -> int:
            if key not in section:
                return current
            parsed = _parse_int(section[key], minimum=minimum, maximum=maximum)
            if parsed is None:
                note(key, section[key], current)
                return current
            return parsed

        def float_field(key: str, current: float, *, minimum: float | None = None, maximum: float | None = None) -> float:
            if key not in section:
                return current
            parsed = _parse_float(section[key], minimum=minimum, maximum=maximum)
            if parsed is None:
                note(key, section[key], current)
                return current
            return parsed

        def bool_field(key: str, current: bool) -> bool:
            if key not in section:
                return current
            parsed = _parse_bool(section[key])
            if parsed is None:
                note(key, section[key], current)
                return current
            return parsed

        def str_field(key: str, current: str) -> str:
            if key not in section:
                return current
            parsed = _parse_str(section[key])
            if parsed is None:
                note(key, section[key], current)
                return current
            return parsed

        def blankable_field(key: str, current: str) -> str:
            """允许显式写成空串的文本项（表示"把这段模板文案关掉"）。"""

            if key not in section:
                return current
            return _parse_str(section[key]) or ""

        def enum_field(key: str, current: str, allowed: tuple[str, ...]) -> str:
            if key not in section:
                return current
            parsed = _parse_str(section[key])
            if parsed is None:
                return current
            if parsed not in allowed:
                note(key, parsed, current)
                return current
            return parsed

        def list_field(key: str, current: list[str]) -> list[str]:
            if key not in section:
                return current
            parsed = _parse_str_list(section[key])
            if parsed is None:
                note(key, section[key], current)
                return current
            return parsed

        # 字符串类
        cfg.raw_dir = str_field("raw_dir", cfg.raw_dir)
        cfg.chapters_dir = str_field("chapters_dir", cfg.chapters_dir)
        cfg.diary_dir = str_field("diary_dir", cfg.diary_dir)
        cfg.capsule_dir = str_field("capsule_dir", cfg.capsule_dir)
        cfg.screening_dir = str_field("screening_dir", cfg.screening_dir)
        cfg.screening_review_title_format = str_field(
            "screening_review_title_format", cfg.screening_review_title_format
        )
        cfg.catalog_command = str_field("catalog_command", cfg.catalog_command) or "#拾光"
        cfg.catalog_quote_footer = blankable_field(
            "catalog_quote_footer", cfg.catalog_quote_footer
        )
        cfg.catalog_topic_lead = blankable_field("catalog_topic_lead", cfg.catalog_topic_lead)
        cfg.catalog_topic_footer = blankable_field(
            "catalog_topic_footer", cfg.catalog_topic_footer
        )
        cfg.chapter_title_format = str_field("chapter_title_format", cfg.chapter_title_format)
        cfg.diary_title_format = str_field("diary_title_format", cfg.diary_title_format)
        cfg.diary_language = str_field("diary_language", cfg.diary_language)
        cfg.master_name = str_field("master_name", cfg.master_name)
        cfg.catgirl_name = str_field("catgirl_name", cfg.catgirl_name)
        if "spirit_name" in section:
            parsed_name = _parse_str(section["spirit_name"])
            if parsed_name is None:
                note("spirit_name", section["spirit_name"], cfg.spirit_name)
            else:
                clean_name = " ".join(parsed_name.split())
                if not (1 <= len(clean_name) <= 12) or any(ch in clean_name for ch in "【】[]\n\r\t"):
                    note("spirit_name", section["spirit_name"], cfg.spirit_name)
                else:
                    cfg.spirit_name = clean_name
        cfg.spirit_auto_reply = bool_field("spirit_auto_reply", cfg.spirit_auto_reply)
        # 合并档位：优先读 spirit_tier；旧配置的 spirit_mode（单叙白/混合/单猫娘）自动换算；
        # 旧的 tool_description_tier 只影响当年描述详略，不再单独生效，统一落回默认 2 档。
        if "spirit_tier" in section:
            parsed_tier = _parse_int(section["spirit_tier"], minimum=1, maximum=3)
            if parsed_tier is None:
                note("spirit_tier", section["spirit_tier"], cfg.spirit_tier)
            else:
                cfg.spirit_tier = parsed_tier
        elif "spirit_mode" in section:
            legacy_mode = str(section.get("spirit_mode") or "").strip().lower()
            cfg.spirit_tier = LEGACY_SPIRIT_MODE_TIERS.get(legacy_mode, 2)
        # 句尾收藏符号：只收单个非字母数字字符，两个符号相同就退回默认的一对
        raw_prev = section.get("favorite_prev_mark", cfg.favorite_prev_mark)
        raw_self = section.get("favorite_self_mark", cfg.favorite_self_mark)
        marks = resolve_favorite_marks(raw_prev, raw_self)
        if marks.prev != raw_prev:
            note("favorite_prev_mark", raw_prev, marks.prev)
        if marks.own != raw_self:
            note("favorite_self_mark", raw_self, marks.own)
        cfg.favorite_prev_mark = marks.prev
        cfg.favorite_self_mark = marks.own
        cfg.daughter_enabled = bool_field("daughter_enabled", cfg.daughter_enabled)
        cfg.gift_enabled = bool_field("gift_enabled", cfg.gift_enabled)
        cfg.gift_chat_scan = bool_field("gift_chat_scan", cfg.gift_chat_scan)
        cfg.memory_store_character = blankable_field("memory_store_character", cfg.memory_store_character)
        cfg.memory_store_root = blankable_field("memory_store_root", cfg.memory_store_root)
        cfg.memo_enabled = bool_field("memo_enabled", cfg.memo_enabled)
        cfg.memo_fetch_seconds = int_field(
            "memo_fetch_seconds", cfg.memo_fetch_seconds, minimum=60, maximum=86400
        )
        cfg.auto_title_from_memo = bool_field("auto_title_from_memo", cfg.auto_title_from_memo)
        cfg.chapter_use_suggested_title = bool_field(
            "chapter_use_suggested_title", cfg.chapter_use_suggested_title
        )
        cfg.cards_run_limit = int_field(
            "cards_run_limit", cfg.cards_run_limit, minimum=1, maximum=50
        )
        cfg.cards_daily_min = int_field(
            "cards_daily_min", cfg.cards_daily_min, minimum=0, maximum=10
        )
        cfg.cards_daily_max = int_field(
            "cards_daily_max", cfg.cards_daily_max, minimum=1, maximum=10
        )
        if cfg.cards_daily_max < cfg.cards_daily_min:
            note("cards_daily_max", cfg.cards_daily_max, cfg.cards_daily_min)
            cfg.cards_daily_max = cfg.cards_daily_min
        cfg.llm_base_url = str_field("llm_base_url", "")
        cfg.llm_model = str_field("llm_model", "")
        cfg.llm_api_key = str_field("llm_api_key", "")

        # 枚举类
        cfg.diary_engine = enum_field("diary_engine", cfg.diary_engine, DIARY_ENGINES)
        cfg.diary_style = enum_field("diary_style", cfg.diary_style, DIARY_STYLES)
        cfg.llm_provider = enum_field("llm_provider", cfg.llm_provider, LLM_PROVIDERS)
        cfg.diary_source = enum_field("diary_source", cfg.diary_source, DIARY_SOURCES)
        cfg.memo_append_mode = enum_field(
            "memo_append_mode", cfg.memo_append_mode, MEMO_APPEND_MODES
        )
        cfg.cat_diary_default_visibility = enum_field(
            "cat_diary_default_visibility",
            cfg.cat_diary_default_visibility,
            CAT_DIARY_VISIBILITIES,
        )
        cfg.cat_diary_default_mood = enum_field(
            "cat_diary_default_mood", cfg.cat_diary_default_mood, CAT_DIARY_MOODS
        )
        cfg.screening_default_mode = enum_field(
            "screening_default_mode", cfg.screening_default_mode, SCREENING_MODES
        )

        # 数值类
        cfg.scene_gap_minutes = int_field(
            "scene_gap_minutes", cfg.scene_gap_minutes, minimum=0, maximum=1440
        )
        cfg.max_turn_chars = int_field(
            "max_turn_chars", cfg.max_turn_chars, minimum=100, maximum=200000
        )
        cfg.keyword_top_n = int_field("keyword_top_n", cfg.keyword_top_n, minimum=0, maximum=50)
        cfg.highlight_top_n = int_field("highlight_top_n", cfg.highlight_top_n, minimum=0, maximum=50)
        cfg.llm_max_chars = int_field(
            "llm_max_chars", cfg.llm_max_chars, minimum=1000, maximum=400000
        )
        cfg.llm_temperature = float_field(
            "llm_temperature", cfg.llm_temperature, minimum=0.0, maximum=2.0
        )
        cfg.llm_timeout_seconds = float_field(
            "llm_timeout_seconds", cfg.llm_timeout_seconds, minimum=1.0, maximum=600.0
        )
        cfg.llm_retry_attempts = int_field(
            "llm_retry_attempts", cfg.llm_retry_attempts, minimum=1, maximum=5
        )
        cfg.price_cache_hit = float_field(
            "price_cache_hit", cfg.price_cache_hit, minimum=0.0, maximum=1000.0
        )
        cfg.price_cache_miss = float_field(
            "price_cache_miss", cfg.price_cache_miss, minimum=0.0, maximum=1000.0
        )
        cfg.price_output = float_field(
            "price_output", cfg.price_output, minimum=0.0, maximum=1000.0
        )
        cfg.poll_memory_limit = int_field(
            "poll_memory_limit", cfg.poll_memory_limit, minimum=1, maximum=500
        )
        cfg.poll_conversation_limit = int_field(
            "poll_conversation_limit", cfg.poll_conversation_limit, minimum=1, maximum=2000
        )
        cfg.memory_store_limit = int_field(
            "memory_store_limit", cfg.memory_store_limit, minimum=1, maximum=5000
        )
        cfg.diary_word_limit = int_field(
            "diary_word_limit", cfg.diary_word_limit, minimum=80, maximum=2000
        )
        cfg.diary_segments = int_field("diary_segments", cfg.diary_segments, minimum=1, maximum=4)
        cfg.diary_segment_chars = int_field(
            "diary_segment_chars", cfg.diary_segment_chars, minimum=80, maximum=800
        )
        cfg.startup_backfill_days = int_field(
            "startup_backfill_days", cfg.startup_backfill_days, minimum=0, maximum=90
        )
        cfg.search_default_days = int_field(
            "search_default_days", cfg.search_default_days, minimum=1, maximum=3650
        )
        cfg.search_default_limit = int_field(
            "search_default_limit", cfg.search_default_limit, minimum=1, maximum=200
        )
        cfg.search_snippet_limit = int_field(
            "search_snippet_limit", cfg.search_snippet_limit, minimum=20, maximum=2000
        )
        cfg.search_trigger_words = list_field("search_trigger_words", cfg.search_trigger_words)
        cfg.cat_diary_enabled = bool_field("cat_diary_enabled", cfg.cat_diary_enabled)
        cfg.capsule_notify_enabled = bool_field(
            "capsule_notify_enabled", cfg.capsule_notify_enabled
        )
        cfg.capsule_repeat_enabled = bool_field(
            "capsule_repeat_enabled", cfg.capsule_repeat_enabled
        )
        cfg.cat_diary_private_readable = bool_field(
            "cat_diary_private_readable", cfg.cat_diary_private_readable
        )
        cfg.cat_diary_nudge_enabled = bool_field(
            "cat_diary_nudge_enabled", cfg.cat_diary_nudge_enabled
        )
        cfg.screening_enabled = bool_field("screening_enabled", cfg.screening_enabled)
        cfg.screening_auto_pause_on_catgirl = bool_field(
            "screening_auto_pause_on_catgirl", cfg.screening_auto_pause_on_catgirl
        )
        cfg.catalog_enabled = bool_field("catalog_enabled", cfg.catalog_enabled)
        cfg.catalog_send_respond = bool_field(
            "catalog_send_respond", cfg.catalog_send_respond
        )
        cfg.catalog_always_on_top = bool_field(
            "catalog_always_on_top", cfg.catalog_always_on_top
        )
        cfg.catalog_restore_last_search = bool_field(
            "catalog_restore_last_search", cfg.catalog_restore_last_search
        )

        # 目录窗 / 采集 / 日记 / 放映厅（用户可配）
        cfg.cat_diary_dir = str_field("cat_diary_dir", cfg.cat_diary_dir)
        cfg.cat_diary_word_limit = int_field(
            "cat_diary_word_limit", cfg.cat_diary_word_limit, minimum=50, maximum=5000
        )
        cfg.screening_page_size = int_field(
            "screening_page_size", cfg.screening_page_size, minimum=10, maximum=200
        )
        cfg.screening_auto_interval = float_field(
            "screening_auto_interval",
            cfg.screening_auto_interval,
            minimum=1.0,
            maximum=10.0,
        )
        cfg.screening_review_word_limit = int_field(
            "screening_review_word_limit",
            cfg.screening_review_word_limit,
            minimum=80,
            maximum=2000,
        )
        cfg.catalog_search_limit = int_field(
            "catalog_search_limit", cfg.catalog_search_limit, minimum=10, maximum=100
        )
        cfg.catalog_width = int_field(
            "catalog_width", cfg.catalog_width, minimum=340, maximum=900
        )
        cfg.catalog_height = int_field(
            "catalog_height", cfg.catalog_height, minimum=420, maximum=900
        )
        cfg.catalog_ball_size = int_field(
            "catalog_ball_size", cfg.catalog_ball_size, minimum=48, maximum=96
        )
        cfg.catalog_max_scan_days = int_field(
            "catalog_max_scan_days", cfg.catalog_max_scan_days, minimum=0, maximum=5000
        )
        cfg.catalog_idle_close_minutes = int_field(
            "catalog_idle_close_minutes",
            cfg.catalog_idle_close_minutes,
            minimum=0,
            maximum=240,
        )
        cfg.catalog_history_limit = int_field(
            "catalog_history_limit", cfg.catalog_history_limit, minimum=5, maximum=100
        )
        cfg.capsule_notify_hour = int_field(
            "capsule_notify_hour", cfg.capsule_notify_hour, minimum=0, maximum=23
        )
        cfg.copy_phrase_prefix = str_field("copy_phrase_prefix", cfg.copy_phrase_prefix)
        cfg.copy_phrase_mid = str_field("copy_phrase_mid", cfg.copy_phrase_mid)
        cfg.copy_phrase_index_unit = str_field("copy_phrase_index_unit", cfg.copy_phrase_index_unit)
        cfg.copy_phrase_suffix = str_field("copy_phrase_suffix", cfg.copy_phrase_suffix)
        cfg.include_system = bool_field("include_system", cfg.include_system)
        cfg.capture_all_sources = bool_field("capture_all_sources", cfg.capture_all_sources)
        cfg.read_host_memory_store = bool_field(
            "read_host_memory_store", cfg.read_host_memory_store
        )
        cfg.compile_on_startup = bool_field("compile_on_startup", cfg.compile_on_startup)
        cfg.finalize_enabled = bool_field("finalize_enabled", cfg.finalize_enabled)
        cfg.search_include_diary = bool_field("search_include_diary", cfg.search_include_diary)

        # 列表类
        cfg.redact = list_field("redact", cfg.redact)

        cfg.warnings = warnings
        return cfg

    # ── 派生 ────────────────────────────────────────────────────────

    def llm_configured(self) -> bool:
        """用户是否在插件配置里显式填了可直连的端点。"""

        return bool(self.llm_base_url and self.llm_model)

    def as_public_dict(self) -> dict:
        """给 UI 用的安全快照（不含 api_key，只报告是否已设置）。"""

        return {
            "raw_dir": self.raw_dir,
            "chapters_dir": self.chapters_dir,
            "diary_dir": self.diary_dir,
            "capsule_dir": self.capsule_dir,
            "capsule_notify_enabled": self.capsule_notify_enabled,
            "capsule_notify_hour": self.capsule_notify_hour,
            "capsule_repeat_enabled": self.capsule_repeat_enabled,
            "scene_gap_minutes": self.scene_gap_minutes,
            "chapter_title_format": self.chapter_title_format,
            "include_system": self.include_system,
            "max_turn_chars": self.max_turn_chars,
            "diary_engine": self.diary_engine,
            "diary_style": self.diary_style,
            "diary_language": self.diary_language,
            "diary_title_format": self.diary_title_format,
            "keyword_top_n": self.keyword_top_n,
            "highlight_top_n": self.highlight_top_n,
            "llm_max_chars": self.llm_max_chars,
            "llm_timeout_seconds": self.llm_timeout_seconds,
            "llm_retry_attempts": self.llm_retry_attempts,
            "llm_temperature": self.llm_temperature,
            "price_cache_hit": self.price_cache_hit,
            "price_cache_miss": self.price_cache_miss,
            "price_output": self.price_output,
            "capture_all_sources": self.capture_all_sources,
            "poll_memory_limit": self.poll_memory_limit,
            "poll_conversation_limit": self.poll_conversation_limit,
            "startup_backfill_days": self.startup_backfill_days,
            "compile_on_startup": self.compile_on_startup,
            "redact": list(self.redact),
            "read_host_memory_store": self.read_host_memory_store,
            "memory_store_limit": self.memory_store_limit,
            "memory_store_character": self.memory_store_character,
            "memory_store_root": self.memory_store_root,
            "finalize_enabled": self.finalize_enabled,
            "master_name": self.master_name,
            "catgirl_name": self.catgirl_name,
            "spirit_name": self.spirit_name,
            "spirit_auto_reply": self.spirit_auto_reply,
            "spirit_tier": self.spirit_tier,
            "favorite_prev_mark": self.favorite_prev_mark,
            "favorite_self_mark": self.favorite_self_mark,
            "daughter_enabled": self.daughter_enabled,
            "gift_enabled": self.gift_enabled,
            "gift_chat_scan": self.gift_chat_scan,
            "diary_word_limit": self.diary_word_limit,
            "diary_segments": self.diary_segments,
            "diary_segment_chars": self.diary_segment_chars,
            "memo_enabled": self.memo_enabled,
            "memo_fetch_seconds": self.memo_fetch_seconds,
            "auto_title_from_memo": self.auto_title_from_memo,
            "chapter_use_suggested_title": self.chapter_use_suggested_title,
            "cards_run_limit": self.cards_run_limit,
            "cards_daily_min": self.cards_daily_min,
            "cards_daily_max": self.cards_daily_max,
            "memo_append_mode": self.memo_append_mode,
            "diary_source": self.diary_source,
            "search_default_days": self.search_default_days,
            "search_default_limit": self.search_default_limit,
            "search_snippet_limit": self.search_snippet_limit,
            "search_include_diary": self.search_include_diary,
            "search_trigger_words": list(self.search_trigger_words),
            "cat_diary_enabled": self.cat_diary_enabled,
            "cat_diary_dir": self.cat_diary_dir,
            "cat_diary_word_limit": self.cat_diary_word_limit,
            "cat_diary_default_visibility": self.cat_diary_default_visibility,
            "cat_diary_default_mood": self.cat_diary_default_mood,
            "cat_diary_private_readable": self.cat_diary_private_readable,
            "cat_diary_nudge_enabled": self.cat_diary_nudge_enabled,
            "screening_enabled": self.screening_enabled,
            "screening_dir": self.screening_dir,
            "screening_page_size": self.screening_page_size,
            "screening_default_mode": self.screening_default_mode,
            "screening_auto_interval": self.screening_auto_interval,
            "screening_auto_pause_on_catgirl": self.screening_auto_pause_on_catgirl,
            "screening_review_word_limit": self.screening_review_word_limit,
            "screening_review_title_format": self.screening_review_title_format,
            "catalog_enabled": self.catalog_enabled,
            "catalog_command": self.catalog_command,
            "catalog_send_respond": self.catalog_send_respond,
            "catalog_search_limit": self.catalog_search_limit,
            "catalog_width": self.catalog_width,
            "catalog_height": self.catalog_height,
            "catalog_ball_size": self.catalog_ball_size,
            "catalog_always_on_top": self.catalog_always_on_top,
            "catalog_max_scan_days": self.catalog_max_scan_days,
            "catalog_idle_close_minutes": self.catalog_idle_close_minutes,
            "catalog_history_limit": self.catalog_history_limit,
            "catalog_restore_last_search": self.catalog_restore_last_search,
            "catalog_quote_footer": self.catalog_quote_footer,
            "catalog_topic_lead": self.catalog_topic_lead,
            "catalog_topic_footer": self.catalog_topic_footer,
            "copy_phrase_prefix": self.copy_phrase_prefix,
            "copy_phrase_mid": self.copy_phrase_mid,
            "copy_phrase_index_unit": self.copy_phrase_index_unit,
            "copy_phrase_suffix": self.copy_phrase_suffix,
            "llm_provider": self.llm_provider,
            "llm_base_url": self.llm_base_url,
            "llm_model": self.llm_model,
            "llm_api_key_set": bool(self.llm_api_key),
            "warnings": list(self.warnings),
        }
