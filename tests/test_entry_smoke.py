"""端到端冒烟测试：用假的 SDK 与假的宿主上下文把插件入口整条链路跑一遍。

覆盖：装饰器堆叠能否 import、startup 初始化、``@message`` 采集、总线补录与去重、
章节/日记生成（本地引擎）、模型不可用时的降级、运行时入口、LLM 工具、面板上下文。

在装了 N.E.K.O SDK 的环境里会优先用真实 SDK；否则自建一个最小替身。
"""

from __future__ import annotations

import asyncio
import base64
import importlib
import os
import pathlib
import re
import shutil
import sys
import time
import types
import unittest
import uuid
from unittest import mock

ROOT = pathlib.Path(__file__).resolve().parents[1]
TMP_ROOT = ROOT / ".tmp-tests"


def make_temp_dir() -> pathlib.Path:
    TMP_ROOT.mkdir(parents=True, exist_ok=True)
    target = TMP_ROOT / f"case-{uuid.uuid4().hex[:8]}"
    target.mkdir(parents=True)
    return target


def today() -> str:
    return time.strftime("%Y-%m-%d", time.localtime())


def latest_past_day(month: int, day: int) -> str:
    """「M月D号」在今天之前最近的那一次：今年的还没到就按去年算。"""

    now = time.localtime()
    year = now.tm_year
    if f"{year:04d}-{month:02d}-{day:02d}" > today():
        year -= 1
    return f"{year:04d}-{month:02d}-{day:02d}"


def latest_past_month_day(day: int) -> str:
    """只写「D号」时在今天之前最近的那一次：本月还没到就按上个月算。"""

    now = time.localtime()
    year, month = now.tm_year, now.tm_mon
    if day > now.tm_mday:
        if month == 1:
            year, month = year - 1, 12
        else:
            month -= 1
    return f"{year:04d}-{month:02d}-{day:02d}"


# ── 假的 SDK ────────────────────────────────────────────────────────


class _Logger:
    def __init__(self):
        self.records: list[tuple[str, str]] = []

    def _log(self, level, message, *args):
        try:
            text = message.format(*args) if args else str(message)
        except Exception:  # noqa: BLE001 - 格式化失败也要记下来
            text = f"{message} {args}"
        self.records.append((level, text))

    def info(self, message, *args):
        self._log("info", message, *args)

    def warning(self, message, *args):
        self._log("warning", message, *args)

    def error(self, message, *args):
        self._log("error", message, *args)

    def debug(self, message, *args):
        self._log("debug", message, *args)

    def messages(self, level=None):
        return [text for name, text in self.records if level is None or name == level]


def _install_fake_sdk() -> None:
    """用替身替换 SDK 模块本身，但保留宿主 ``plugin`` / ``plugin.plugins`` 包。

    在 N.E.K.O 树里 pytest 会以 ``plugin.plugins.<id>.tests.<name>`` 收集测试模块，
    整包删除 ``plugin*`` 会让后续模块导入直接 ``ModuleNotFoundError``。
    """

    for name in [n for n in sys.modules if n == "plugin.sdk" or n.startswith("plugin.sdk.")]:
        del sys.modules[name]
    plugin_pkg = sys.modules.get("plugin")
    if plugin_pkg is None:
        plugin_pkg = types.ModuleType("plugin")
        plugin_pkg.__path__ = []  # type: ignore[attr-defined]
        sys.modules["plugin"] = plugin_pkg
    sdk_pkg = types.ModuleType("plugin.sdk")
    sdk_pkg.__path__ = []  # type: ignore[attr-defined]
    plugin_pkg.sdk = sdk_pkg  # type: ignore[attr-defined]
    shared_pkg = types.ModuleType("plugin.sdk.shared")
    shared_pkg.__path__ = []  # type: ignore[attr-defined]
    core_pkg = types.ModuleType("plugin.sdk.shared.core")
    core_pkg.__path__ = []  # type: ignore[attr-defined]
    router_module = types.ModuleType("plugin.sdk.shared.core.router")
    module = types.ModuleType("plugin.sdk.plugin")

    class PluginRouter:
        """路由替身：只需要记住名字并暴露 main_plugin。"""

        def __init__(self, name="", **_kwargs):
            self.name = name
            self.main_plugin = None

    class NekoPluginBase:
        def __init__(self, ctx):
            self.ctx = ctx
            self.logger = ctx.logger
            self.config = ctx.config
            self.metadata = getattr(ctx, "metadata", {})
            self.plugin_id = getattr(ctx, "plugin_id", "neko_daily_chronicle")
            self.storage_dir = ctx.storage_dir
            self._data_root = ctx.data_root
            self.status_reports: list[dict] = []
            self.pushed: list[dict] = []
            self.routers: list[PluginRouter] = []

        def include_router(self, router):
            binder = getattr(router, "_bind", None)
            if callable(binder):
                binder(self)
            else:
                router.main_plugin = self
            self.routers.append(router)
            return router

        def data_path(self, *parts):
            return self._data_root.joinpath(*parts) if parts else self._data_root

        def report_status(self, payload):
            self.status_reports.append(payload)

        def push_message(self, **kwargs):
            self.pushed.append(kwargs)
            return {"submitted": True}

        def enable_file_logging(self, **_kwargs):
            return None

    class Ok:
        def __init__(self, value=None):
            self.value = value

        def __repr__(self):
            return f"Ok({self.value!r})"

    class Err:
        def __init__(self, error=None):
            self.error = error

        def __repr__(self):
            return f"Err({self.error!r})"

    class SdkError(Exception):
        pass

    def _passthrough_decorator(*_args, **_kwargs):
        def decorate(func):
            return func

        return decorate

    class _Ui:
        context = staticmethod(_passthrough_decorator)
        action = staticmethod(_passthrough_decorator)

    def _tr(key, default=None, **_kwargs):
        return default if default is not None else key

    module.NekoPluginBase = NekoPluginBase
    module.Ok = Ok
    module.Err = Err
    module.SdkError = SdkError
    module.neko_plugin = lambda cls: cls
    module.plugin_entry = _passthrough_decorator
    module.lifecycle = _passthrough_decorator
    module.timer_interval = _passthrough_decorator
    module.message = _passthrough_decorator
    module.llm_tool = _passthrough_decorator
    module.ui = _Ui()
    module.tr = _tr
    router_module.PluginRouter = PluginRouter

    sys.modules["plugin"] = plugin_pkg
    sys.modules["plugin.sdk"] = sdk_pkg
    sys.modules["plugin.sdk.shared"] = shared_pkg
    sys.modules["plugin.sdk.shared.core"] = core_pkg
    sys.modules["plugin.sdk.shared.core.router"] = router_module
    sys.modules["plugin.sdk.plugin"] = module


# ── 假的宿主上下文 ──────────────────────────────────────────────────


class _FakeConfig:
    def __init__(self, payload):
        self.payload = payload

    async def dump(self, **_kwargs):
        return dict(self.payload)

    async def update(self, values, **_kwargs):
        """模拟宿主的扁平点号写入（``chronicle.master_name`` → 嵌套 dict）。"""

        for key, value in values.items():
            parts = key.split(".")
            target = self.payload
            for part in parts[:-1]:
                target = target.setdefault(part, {})
            target[parts[-1]] = value
        return dict(self.payload)


class _FakeList:
    """模拟总线的列表返回（真实 SDK 会返回可 list() 的对象）。"""

    def __init__(self, records):
        self._records = list(records)

    def __iter__(self):
        return iter(self._records)


class _FakeStore:
    def __init__(self, records):
        self.records = records
        self.calls: list[dict] = []

    def get(self, **kwargs):
        self.calls.append(kwargs)
        return _FakeList(self.records)


class _FakeBus:
    def __init__(self, memory_records=None, conversation_records=None):
        self.memory = _FakeStore(memory_records or [])
        self.conversations = _FakeStore(conversation_records or [])


class _FakeCtx:
    def __init__(self, data_root, config_payload):
        self.logger = _Logger()
        self.config = _FakeConfig(config_payload)
        self.plugin_id = "neko_daily_chronicle"
        self.metadata = {"id": "neko_daily_chronicle"}
        self.data_root = data_root
        self.storage_dir = data_root.parent
        self.bus = _FakeBus()


def _load_plugin_module():
    """统一使用替身 SDK，保证在宿主 SDK 环境与纯净环境下结果一致。"""

    # 之前导入过的真 SDK 版插件模块要清掉，否则会拿到真实 SDK 的
    # PluginRouter/ConfigRouter，跟下面的假 NekoPluginBase 混用而报错。
    for name in [n for n in sys.modules if n == "neko_daily_chronicle"
                 or (n.startswith("neko_daily_chronicle.") and ".tests" not in n)]:
        del sys.modules[name]
    _install_fake_sdk()
    parent = str(ROOT.parent)
    if parent not in sys.path:
        sys.path.insert(0, parent)
    return importlib.import_module("neko_daily_chronicle")


PLUGIN_MODULE = _load_plugin_module()


class PluginSmokeTests(unittest.TestCase):
    def setUp(self):
        self.user_root = make_temp_dir()
        self.data_root = self.user_root / "plugins" / "neko_daily_chronicle" / "data"
        self.data_root.mkdir(parents=True)
        self.now = time.time()

        # 隔离模型配置探测，测试才与这台机器上装了什么无关
        self._env = mock.patch.dict(
            os.environ,
            {
                "LOCALAPPDATA": str(self.user_root / "none" / "local"),
                "APPDATA": str(self.user_root / "none" / "roaming"),
                "USERPROFILE": str(self.user_root / "none" / "home"),
                "HOME": str(self.user_root / "none" / "home"),
            },
            clear=False,
        )
        self._env.start()
        self.addCleanup(self._env.stop)
        for name in ("NEKO_DATA_DIR", "NEKO_USER_DATA_DIR"):
            os.environ.pop(name, None)

        self.config_payload = {
            "chronicle": {
                "diary_engine": "auto",
                "compile_on_startup": False,
            }
        }
        self.ctx = _FakeCtx(self.data_root, self.config_payload)
        self.plugin = PLUGIN_MODULE.NekoDailyChroniclePlugin(self.ctx)

    def tearDown(self):
        shutil.rmtree(self.user_root, ignore_errors=True)

    def _boot(self):
        """跑 startup 并在同一事件循环里等后台重活（补录/结算）跑完。

        生产里这些活故意丢到后台，避免拖垮宿主 10s 启动握手；测试里必须等它们跑完
        才能断言磁盘上的结果，所以包一层。
        """

        async def _run():
            result = await self.plugin.startup()
            if self.plugin._startup_task is not None:
                await self.plugin._startup_task
            return result

        return asyncio.run(_run())

    # ── 基础 ────────────────────────────────────────────────────────

    def test_module_decorators_and_methods_present(self):
        self.assertTrue(hasattr(PLUGIN_MODULE, "NekoDailyChroniclePlugin"))
        for name in (
            "startup",
            "shutdown",
            "on_chat_message",
            "harvest_tick",
            "finalize_tick",
            "entry_status",
            "entry_build_day",
            "entry_build_today",
            "entry_build_all",
            "entry_list_days",
            "entry_read_chapter",
            "entry_read_diary",
            "entry_search",
            "entry_capture",
            "entry_select_day",
            "tool_read_diary",
            "tool_love_diary",
            "tool_list_days",
            "tool_note",
            "entry_cat_write_diary",
            "_handle_love_diary_trigger",
        ):
            self.assertTrue(hasattr(self.plugin, name), f"缺少方法 {name}")

    def test_startup_creates_layout(self):
        result = self._boot()
        self.assertIsNotNone(result.value)
        self.assertEqual(result.value["status"], "ready")
        self.assertTrue((self.data_root / "raw").is_dir())
        self.assertTrue((self.data_root / "chapters").is_dir())
        self.assertTrue((self.data_root / "diary").is_dir())
        self.assertFalse(result.value["llm"]["available"])

    def test_message_capture_and_dedupe(self):
        self._boot()
        first = self.plugin.on_chat_message(text="早安呀", sender="主人")
        self.assertEqual(first.value["captured"], 1)
        # 同一条消息（模拟两条来源）不应重复入库
        self.plugin.on_chat_message(text="早安呀", sender="主人")
        raw = (self.data_root / "raw" / f"{today()}.jsonl").read_text(encoding="utf-8")
        self.assertEqual(len([line for line in raw.splitlines() if line.strip()]), 1)

    def test_message_handler_never_raises_on_junk(self):
        self._boot()
        self.plugin.on_chat_message()
        self.plugin.on_chat_message(无文本="x")
        self.plugin.on_chat_message(data={"content": "嵌套形态", "role": "user"})
        raw = (self.data_root / "raw" / f"{today()}.jsonl").read_text(encoding="utf-8")
        self.assertIn("嵌套形态", raw)

    def test_image_memory_delete_and_send(self):
        self._boot()
        day = "2099-01-09"
        folder = self.data_root / "static_ui" / "images" / day
        folder.mkdir(parents=True, exist_ok=True)
        png = base64.b64decode(
            "iVBORw0KGgoAAAANSUhEUgAAAAEAAAABCAYAAAAfFcSJAAAADUlEQVR42mP8"
            "z8BQDwAEhQGAhKmMIQAAAABJRU5ErkJggg=="
        )
        image = folder / "test.png"
        image.write_bytes(png)
        sidecar = folder / "test.png.memory.json"

        async def run_flow():
            saved = await self.plugin.entry_save_image_memory(
                date=day, filename="test.png", text="和主人一起拍的"
            )
            items = await self.plugin.entry_list_images(date=day)
            sent = await self.plugin.entry_send_image_to_catgirl(
                date=day, filename="test.png"
            )
            return saved, items, sent

        saved, items, sent = asyncio.run(run_flow())
        self.assertEqual(saved.value["memory"], "和主人一起拍的")
        self.assertTrue(sidecar.is_file())
        self.assertEqual(items.value["items"][0]["memory"], "和主人一起拍的")
        self.assertTrue(sent.value["image_sent"])
        pushed = self.plugin.pushed[-1]
        self.assertEqual(pushed["visibility"], ["chat"])
        self.assertEqual(pushed["ai_behavior"], "respond")
        self.assertEqual(pushed["parts"][0]["type"], "image")
        self.assertEqual(pushed["parts"][1]["text"], "和主人一起拍的")

        deleted = asyncio.run(
            self.plugin.entry_delete_image(date=day, filename="test.png")
        )
        self.assertEqual(deleted.value["count"], 0)
        self.assertFalse(image.exists())
        self.assertFalse(sidecar.exists())

    # ── 采集与生成 ──────────────────────────────────────────────────

    def test_bus_harvest_and_build(self):
        # 用宿主真实的两种记录形态：
        #   bus.memory        → {"type": "user_message", "content": ...}
        #   bus.conversations → {"type": "conversation_turn", "content": ...}（不带角色）
        self.ctx.bus = _FakeBus(
            memory_records=[
                {
                    "type": "user_message",
                    "content": "今天要复习考试",
                    "timestamp": self.now,
                    "source": "main_logic.core",
                },
            ],
            conversation_records=[
                {"type": "conversation_turn", "content": "======以下为环境提示======\n不要生成思考过程", "timestamp": self.now - 5},
                {"type": "conversation_turn", "content": "今天要复习考试", "timestamp": self.now},
                {"type": "conversation_turn", "content": "我陪你复习，别紧张", "timestamp": self.now + 20},
                {"type": "conversation_turn", "content": "谢谢你", "timestamp": self.now + 40},
                {"type": "conversation_turn", "content": "喝杯奶茶休息一下", "timestamp": self.now + 60},
            ],
        )
        self._boot()
        day = today()
        # 环境提示不算对话；同一条用户消息不重复入库
        raw_text = (self.data_root / "raw" / f"{day}.jsonl").read_text(encoding="utf-8")
        self.assertNotIn("环境提示", raw_text)
        self.assertEqual(self.plugin.store.count_turns(day), 4)

        result = asyncio.run(self.plugin.harvest_tick())
        self.assertEqual(result.value["added"], 0)

        built = asyncio.run(self.plugin._build_day(day, use_llm=False, force=True))
        self.assertEqual(built["diary"]["engine"], "")
        chapter = (self.data_root / "chapters" / f"{day}.md").read_text(encoding="utf-8")
        # 模型不可用：日记留空，不写文件（等模型可用后再生成）
        self.assertFalse(self.plugin.store.has_diary(day))
        # 角色由"提示词边界 + 一问一答交替"补出来，章节里显示配置的称呼；
        # 每句前面还带当天序号，这里把序号剥掉后比对台词本身
        plain = re.sub(r"\*\*#\d+ ", "**", chapter)
        self.assertIn("**主人**：今天要复习考试", plain)
        self.assertIn("**猫娘**：我陪你复习，别紧张", plain)
        self.assertIn("**主人**：谢谢你", plain)
        self.assertIn("**猫娘**：喝杯奶茶休息一下", plain)
        self.assertIn("**#1 主人**", chapter)
        self.assertIn("**#4 猫娘**", chapter)
        self.assertIn("第 1 章", chapter)
        self.assertTrue((self.data_root / "chapters" / "README.md").is_file())
        self.assertTrue((self.data_root / "diary" / "README.md").is_file())

    def test_llm_failure_leaves_diary_empty(self):
        self._boot()
        self.plugin.on_chat_message(text="今天很开心，喝了奶茶", sender="主人")
        # 指向一个必然连不上的端口：模型失败时日记留空，而不是降级成本地摘要
        self.plugin.llm_endpoint = PLUGIN_MODULE.llm_mod.LlmEndpoint(
            base_url="http://127.0.0.1:9/v1", model="unreachable", source="test"
        )
        built = asyncio.run(self.plugin._build_day(today(), use_llm=True, force=True))
        self.assertEqual(built["diary"]["engine"], "")
        self.assertFalse(self.plugin.store.has_diary(today()))

    def test_redaction_applies_to_chapter(self):
        self.config_payload["chronicle"]["redact"] = ["13800138000"]
        plugin = PLUGIN_MODULE.NekoDailyChroniclePlugin(self.ctx)
        asyncio.run(plugin.startup())
        plugin.on_chat_message(text="我的电话是 13800138000", sender="主人")
        asyncio.run(plugin._build_day(today(), use_llm=False, force=True))
        chapter = (self.data_root / "chapters" / f"{today()}.md").read_text(encoding="utf-8")
        self.assertNotIn("13800138000", chapter)
        self.assertIn("＊＊＊", chapter)

    # ── 入口 / 工具 / 面板 ──────────────────────────────────────────

    def test_entries_and_read_chapter(self):
        self._boot()
        self.plugin.on_chat_message(text="记得明天买猫粮", sender="主人")
        asyncio.run(self.plugin.entry_capture(text="手动补一句", role="assistant", speaker="猫娘"))
        asyncio.run(self.plugin.entry_build_today(with_diary=True))

        status = asyncio.run(self.plugin.entry_status())
        self.assertGreaterEqual(status.value["days"], 1)
        self.assertIn("llm", status.value)

        days = asyncio.run(self.plugin.entry_list_days(limit=5))
        self.assertEqual(days.value["days"][0]["date"], today())

        chapter = asyncio.run(self.plugin.entry_read_chapter(date=today()))
        self.assertTrue(chapter.value["exists"])
        self.assertIn("手动补一句", chapter.value["markdown"])

        diary = asyncio.run(self.plugin.entry_read_diary(date=today()))
        # 模型不可用：日记留空（章节照常生成）
        self.assertFalse(diary.value["exists"])

        found = asyncio.run(self.plugin.entry_search(query="猫粮", limit=5))
        self.assertGreaterEqual(found.value["count"], 1)

        empty = asyncio.run(self.plugin.entry_search(query="   ", limit=5))
        self.assertIsInstance(empty, PLUGIN_MODULE.Err)

        selected = asyncio.run(self.plugin.entry_select_day(date=today()))
        self.assertEqual(selected.value["selected"], today())

    def test_time_capsule_entries(self):
        self._boot()
        day = today()
        future = time.strftime("%Y-%m-%d", time.localtime(time.time() + 3 * 86400))

        written = asyncio.run(
            self.plugin.entry_capsule_write(text="给未来的一句话", unlock_date=day)
        )
        self.assertIsInstance(written, PLUGIN_MODULE.Ok)
        record = written.value
        self.assertFalse(record["locked"])

        listed = asyncio.run(self.plugin.entry_capsule_list())
        self.assertEqual(listed.value["count"], 1)
        # 主人自己写的不能算「猫娘写好了」
        self.assertEqual(listed.value["master_count"], 1)
        self.assertEqual(listed.value["catgirl_count"], 0)
        self.assertEqual(
            asyncio.run(self.plugin.entry_capsule_list(author="catgirl")).value["count"], 0
        )
        self.assertEqual(
            asyncio.run(self.plugin.entry_capsule_list(author="master")).value["count"], 1
        )
        self.assertIsInstance(
            asyncio.run(self.plugin.entry_capsule_list(author="someone")), PLUGIN_MODULE.Err
        )
        opened = asyncio.run(self.plugin.entry_capsule_read(id=record["id"]))
        self.assertEqual(opened.value["items"][0]["text"], "给未来的一句话")

        locked = asyncio.run(
            self.plugin.entry_capsule_write(text="还没到时间", unlock_date=future)
        )
        self.assertTrue(locked.value["locked"])
        listed = asyncio.run(self.plugin.entry_capsule_list())
        item = next(item for item in listed.value["items"] if item["id"] == locked.value["id"])
        self.assertNotIn("text", item)
        denied = asyncio.run(self.plugin.entry_capsule_read(id=locked.value["id"]))
        self.assertIsInstance(denied, PLUGIN_MODULE.Err)

        visible = asyncio.run(self.plugin.entry_capsule_list(include_locked=False))
        self.assertEqual(visible.value["count"], 1)

    def test_capsule_nudge_also_asks_for_a_new_one(self):
        self._boot()
        nudged = asyncio.run(self.plugin.entry_capsule_nudge())
        self.assertIsInstance(nudged, PLUGIN_MODULE.Ok)
        self.assertEqual(nudged.value["catgirl_count"], 0)
        self.assertTrue(nudged.value["pushed"])
        sent = self.plugin.pushed[-1]
        self.assertEqual(sent["ai_behavior"], "respond")
        self.assertIn("write_capsule", sent["parts"][0]["text"])

        # 她写过一枚之后仍要催新的一枚，并自动换一个解锁日
        asyncio.run(
            self.plugin.tool_write_capsule(text="本喵写给未来", unlock_date=today())
        )
        again = asyncio.run(self.plugin.entry_capsule_nudge())
        self.assertEqual(again.value["catgirl_count"], 1)
        self.assertTrue(again.value["pushed"])
        self.assertNotEqual(again.value["unlock_day"], today())
        text = self.plugin.pushed[-1]["parts"][0]["text"]
        self.assertIn("write_capsule", text)
        self.assertIn("再", text)

    def test_wish_list_and_nudge(self):
        self._boot()
        wrote = asyncio.run(
            self.plugin.tool_chronicle(action="write_wish", text="想去海边玩")
        )
        self.assertTrue(wrote.get("ok"))
        listed = asyncio.run(self.plugin.entry_wish_list())
        self.assertEqual(listed.value["open_count"], 1)
        nudged = asyncio.run(self.plugin.entry_wish_nudge())
        self.assertTrue(nudged.value["picked"])
        self.assertEqual(nudged.value["text"], "想去海边玩")
        self.assertTrue(nudged.value["pushed"])
        # 她调工具打钩后，未实现归零、已实现保留
        asyncio.run(self.plugin.tool_chronicle(action="achieve_wish", text="海边"))
        listed = asyncio.run(self.plugin.entry_wish_list())
        self.assertEqual(listed.value["open_count"], 0)
        self.assertEqual(listed.value["achieved_count"], 1)
        # 主人可以在浏览页添加、修改
        added = asyncio.run(self.plugin.entry_wish_add(text="想一起去看雪"))
        self.assertEqual(added.value["open_count"], 1)
        edited = asyncio.run(
            self.plugin.entry_wish_edit(
                wish_id=added.value["item"]["id"], text="想一起去看大雪"
            )
        )
        self.assertEqual(edited.value["item"]["text"], "想一起去看大雪")

    def test_gift_entries_respect_switch(self):
        self._boot()
        # 默认关闭：读入口给空结果，写入口直接拒绝
        listed = asyncio.run(self.plugin.entry_gift_list())
        self.assertFalse(listed.value["enabled"])
        self.assertEqual(listed.value["count"], 0)
        refused = asyncio.run(self.plugin.entry_gift_add(name="手织围巾"))
        self.assertIn("礼物册还没打开", str(refused.error))
        # 打开后能添加、读清单、递清单、收起
        self.plugin.cfg.gift_enabled = True
        # 首屏状态要带上开关，浏览页据此显示「🎁 礼物」按钮
        board = asyncio.run(self.plugin.entry_dashboard_state(limit=0))
        self.assertIs(board.value["status"]["gift_enabled"], True)
        added = asyncio.run(
            self.plugin.entry_gift_add(name="手织围巾", day="2027-01-01", at="20:31")
        )
        self.assertEqual(added.value["item"]["name"], "手织围巾")
        self.assertEqual(added.value["item"]["status"], "confirmed")
        listed = asyncio.run(self.plugin.entry_gift_list())
        self.assertTrue(listed.value["enabled"])
        self.assertEqual(listed.value["count"], 1)
        self.assertEqual(listed.value["counts"]["to_cat"], 1)
        nudged = asyncio.run(self.plugin.entry_gift_nudge())
        self.assertTrue(nudged.value["picked"])
        self.assertIn("手织围巾", nudged.value["text"])
        hidden = asyncio.run(
            self.plugin.entry_gift_hide(gift_id=added.value["item"]["id"], reason="认错了")
        )
        self.assertEqual(hidden.value["item"]["status"], "hidden")
        listed = asyncio.run(self.plugin.entry_gift_list())
        self.assertEqual(listed.value["count"], 0)
        self.assertEqual(listed.value["counts"]["hidden"], 1)

    def test_gift_draft_scan_from_chat(self):
        self._boot()
        path = PLUGIN_MODULE.gifts_mod.path_for(self.plugin.store.root)
        turn = PLUGIN_MODULE.Turn(
            ts=1_760_000_000.0,
            text="给你带了一条手织围巾，快围上",
            role=PLUGIN_MODULE.ROLE_USER,
        )
        # 默认关闭：一条都不记，也不建文件
        self.plugin._scan_gifts(self.plugin.store, [turn])
        self.assertFalse(path.exists())
        # 只开总开关、关掉实时识别：同样不记
        self.plugin.cfg.gift_enabled = True
        self.plugin.cfg.gift_chat_scan = False
        self.plugin._scan_gifts(self.plugin.store, [turn])
        self.assertFalse(path.exists())
        # 两个都打开：落一条草稿，带时刻与原话
        self.plugin.cfg.gift_chat_scan = True
        self.plugin._scan_gifts(self.plugin.store, [turn])
        rows = PLUGIN_MODULE.gifts_mod.load(path)["gifts"]
        self.assertEqual(len(rows), 1)
        self.assertEqual(rows[0]["name"], "手织围巾")
        self.assertEqual(rows[0]["status"], "draft")
        self.assertEqual(rows[0]["day"], PLUGIN_MODULE.local_day_key(1_760_000_000.0))
        self.assertTrue(rows[0]["at"])
        self.assertIn("手织围巾", rows[0]["quote"])
        self.assertEqual(rows[0]["source"]["kind"], "chat")
        # 同一句再扫一遍不会写第二条
        self.plugin._scan_gifts(self.plugin.store, [turn])
        self.assertEqual(len(PLUGIN_MODULE.gifts_mod.load(path)["gifts"]), 1)

    def test_save_gift_blocks_writes_book(self):
        self._boot()
        self.plugin.cfg.gift_enabled = True
        path = PLUGIN_MODULE.gifts_mod.path_for(self.plugin.store.root)
        draft, _ = PLUGIN_MODULE.gifts_mod.add(
            path, "手织围巾", day="2027-01-01", status="draft", source_kind="chat"
        )
        story = (
            "她把围巾绕在脖子上试了试，耳朵尖一下就红了，"
            "说毛线有点扎但很暖，舍不得摘下来，抱着不肯还"
        )
        material = "那天主人给猫娘带了条手织围巾。" + story
        saved = self.plugin._save_gift_blocks(
            "2027-01-01",
            [
                {"op": "update", "target": draft["id"], "story": story},
                {"op": "add", "name": "草莓蛋糕", "direction": "送猫娘", "story": story},
            ],
            material,
        )
        self.assertEqual(saved, 2)
        rows = {
            row["name"]: row
            for row in PLUGIN_MODULE.gifts_mod.load(path)["gifts"]
        }
        # 草稿被补成带故事的定稿，新增的是模型抽出来的
        self.assertEqual(rows["手织围巾"]["story"], story)
        self.assertEqual(len(rows["草莓蛋糕"]["story"]), len(story))
        self.assertEqual(rows["草莓蛋糕"]["status"], "confirmed")
        self.assertEqual(rows["草莓蛋糕"]["source"]["kind"], "daily_pack")

    def test_gift_tool_read_and_write(self):
        self._boot()
        self.plugin.cfg.gift_enabled = True
        # 她记一件「主人送我的」，名字洗成物件名、方向判成主人送的
        wrote = asyncio.run(
            self.plugin.tool_chronicle(action="write_gift", text="主人送我的小熊挂件")
        )
        self.assertTrue(wrote.get("ok"))
        self.assertEqual(wrote["gift"]["name"], "小熊挂件")
        self.assertEqual(wrote["gift"]["from"], "master")
        # 先给清单
        listed = asyncio.run(self.plugin.tool_chronicle(action="read_gift"))
        self.assertTrue(listed.get("found"))
        self.assertIn("小熊挂件", listed["spoken"])
        self.assertEqual(len(listed["gifts"]), 1)
        # 按序号再要那一件的小故事
        seq = listed["gifts"][0]["seq"]
        one = asyncio.run(self.plugin.tool_chronicle(action="read_gift", index=seq))
        self.assertTrue(one.get("found"))
        self.assertIn("小熊挂件", one["spoken"])
        self.assertIn("小故事", one["spoken"])

    def test_diary_nudge_once_a_day(self):
        self._boot()
        # 默认关闭：断更也不催
        self.assertEqual(self.plugin._maybe_nudge_diary(), "nudge_disabled")
        self.assertEqual(len(self.plugin.pushed), 0)
        # 显式打开后才会催，且一天一次
        self.plugin.cfg.cat_diary_nudge_enabled = True
        self.assertEqual(self.plugin._maybe_nudge_diary(), "nudged")
        self.assertEqual(len(self.plugin.pushed), 1)
        self.assertIn("叙白", self.plugin.pushed[-1]["parts"][0]["text"])
        self.assertEqual(self.plugin._maybe_nudge_diary(), "already")

    def test_wrong_year_is_corrected_to_a_day_with_data(self):
        self._boot()
        self.plugin.on_chat_message(text="今天聊点什么呢", sender="主人")
        today_str = today()
        wrong = "2024" + today_str[4:]
        self.assertEqual(self.plugin._day_with_data(wrong), today_str)

    def test_xubai_mention_pushes_hint(self):
        self._boot()
        # 只点名、没命中任何 L0 规则 → 推一句极短提示（不再推长操作指南）
        self.plugin.on_chat_message(text="叙白，你在吗", sender="主人")
        texts = [p["parts"][0]["text"] for p in self.plugin.pushed]
        self.assertTrue(any(t.startswith("叙白（") and "唔……谁吵醒本小精灵" in t for t in texts))
        self.assertFalse(any("chronicle" in text for text in texts))
        # 命中了 L0（精确引用）→ 不再推点名提示
        before = len(self.plugin.pushed)
        self.plugin.on_chat_message(text="叙白，帮我翻翻11月26号第9条", sender="主人")
        new_texts = [p["parts"][0]["text"] for p in self.plugin.pushed[before:]]
        self.assertTrue(new_texts)
        self.assertFalse(any("我在。" in t for t in new_texts))

    def test_xubai_speaks_once_per_turn(self):
        self._boot()
        self.plugin.on_chat_message(text="今天好累呀", sender="主人")
        self.assertTrue(self.plugin._xubai_say("第一句", level="speak"))
        self.assertEqual(self.plugin.pushed[-1]["ai_behavior"], "respond")
        # 同一回合第二次出声会被降级成 read，不会再起一轮
        self.assertTrue(self.plugin._xubai_say("第二句", level="speak"))
        self.assertEqual(self.plugin.pushed[-1]["ai_behavior"], "read")
        # 主人下一条消息之后，又能出声一次
        self.plugin.on_chat_message(text="我又来了", sender="主人")
        self.assertTrue(self.plugin._xubai_say("第三句", level="speak"))
        self.assertEqual(self.plugin.pushed[-1]["ai_behavior"], "respond")

    def test_look_action_finds_things_and_never_errors(self):
        self._boot()
        for text in ("我们去看油菜花吧", "风把花瓣吹起来了"):
            self.plugin.on_chat_message(text=text, sender="主人")

        found = asyncio.run(
            self.plugin.tool_chronicle(action="look", text="帮我找找油菜花")
        )
        self.assertTrue(found.get("found"))
        self.assertIn("油菜花", found.get("spoken") or "")

        # 找不到也只是呆萌一句，不带 is_error
        missing = asyncio.run(self.plugin.tool_chronicle(action="look", text="找找鲸鱼"))
        self.assertFalse(missing.get("is_error"))
        self.assertEqual(missing.get("found"), False)
        self.assertTrue(str(missing.get("spoken") or "").strip())

        # 「忙不忙」是叙白的彩蛋：报今天被叫了几次
        busy = asyncio.run(self.plugin.tool_chronicle(action="look", text="叙白你今天忙不忙"))
        self.assertIn("今天", busy.get("spoken") or "")

    def test_entry_calls_are_audited(self):
        """宿主按 id 触发入口时也要留下记录（不是只有 chronicle 工具）。"""

        self._boot()
        self.plugin.on_chat_message(text="第一句话", sender="主人")
        day = today()
        asyncio.run(self.plugin.entry_recent(date=day, count=5))
        logged = asyncio.run(self.plugin.entry_tool_calls())
        rows = [item for item in logged.value["items"] if item["source"] == "entry"]
        self.assertTrue(rows)
        self.assertEqual(rows[0]["entry"], "recent")
        self.assertTrue(rows[0]["ok"])
        # 纯刷新入口不记，避免把记录淹掉
        asyncio.run(self.plugin.entry_list_days(limit=0))
        after = asyncio.run(self.plugin.entry_tool_calls())
        names = [item["entry"] for item in after.value["items"] if item["source"] == "entry"]
        self.assertNotIn("list_days", names)

    def test_diary_intent_nudges_once(self):
        """她说「要记进日记」却没调用工具时，叙白只补一句「还没记上」，不教用法。"""

        self._boot()
        self.plugin.on_chat_message(text="我们去看油菜花吧", sender="主人")
        result = self.plugin.on_chat_message(
            text="（突然想起什么）对了，要记进日记！", sender="猫娘"
        )
        self.assertTrue(result.value["diary_intent"]["diary_intent"])
        body = self.plugin.pushed[-1]["parts"][0]["text"]
        # 只陈述「还没记上」：不背工具小抄、不教她怎么调，也不再给「叫我代笔」的选项
        self.assertNotIn("chronicle", body)
        self.assertNotIn("帮我记", body)
        self.assertIn("还没", body)
        # 提醒不再把最近原话塞进她的上下文
        self.assertNotIn("油菜花", body)
        # 半小时内重复说不再提
        again = self.plugin.on_chat_message(text="真的要记进日记啦", sender="猫娘")
        self.assertNotIn("diary_intent", again.value)

    def test_diary_intent_no_material_any_more(self):
        """提醒只说一句：素材不再递给模型（她的上下文里本来就有），代笔走她的口令。"""

        self._boot()
        self.plugin.on_chat_message(text="老婆快尝尝（把烫红的手藏到身后）", sender="主人")
        self.plugin.on_chat_message(text="哥哥手怎么了？疼不疼喵？", sender="猫娘")
        self.plugin.on_chat_message(text="奶茶杯太热，烫红了一点", sender="主人")
        self.plugin.on_chat_message(text="笨蛋，下次一定要先喊我喵！", sender="猫娘")
        result = self.plugin.on_chat_message(
            text="我、我想把刚才我们说的话记进日记里！", sender="猫娘"
        )
        self.assertTrue(result.value["diary_intent"]["diary_intent"])
        body = self.plugin.pushed[-1]["parts"][0]["text"]
        # 只补一句「还没记上」：不教用法、不给代笔选项、不递素材
        self.assertIn("还没", body)
        self.assertNotIn("帮我记", body)
        self.assertNotIn("chronicle", body)
        self.assertNotIn("奶茶杯太热", body)
        self.assertNotIn("下次一定要先喊我", body)

    def test_diary_moment_hint_without_announcing(self):
        """约定/誓言出现时叙白不再开口催：写不写由她自己判断（触发条件在工具描述里）。"""

        self._boot()
        pushed_before = len(self.plugin.pushed)
        self.plugin.on_chat_message(text="那哥哥要说话算话！", sender="主人")
        result = self.plugin.on_chat_message(
            text="YUI永远都要让哥哥变成最幸福的人，这是我们的约定喵", sender="猫娘"
        )
        self.assertNotIn("diary_moment", result.value)
        self.assertEqual(len(self.plugin.pushed), pushed_before)

    def test_simulated_catgirl_session(self):
        """模拟一段真实对话：点名声、翻原文、找东西、封胶囊、翻不到。"""

        self._boot()
        day = today()
        # ① 主人和猫娘各说一句（猫娘的话也进记录）
        self.plugin.on_chat_message(text="我们去看油菜花吧", sender="主人")
        self.plugin.on_chat_message(text="好呀，风把花瓣吹到我耳朵上了", sender="猫娘")

        # ② 主人点名叙白：只递一次提示，不额外起一轮
        hint = self.plugin.on_chat_message(text="叙白，帮我找找油菜花", sender="主人")
        self.assertTrue(hint.value["xubai_hint"]["pushed"])
        self.assertEqual(self.plugin.pushed[-1]["ai_behavior"], "read")

        # ③ 她照提示调用工具，拿到一句能直接念的话
        found = asyncio.run(self.plugin.tool_chronicle(action="look", text="找找油菜花"))
        self.assertTrue(found["found"])
        self.assertIn("油菜花", found["spoken"])

        # ④ 按序号取原文：主人说的「哥哥说过」，她自己说的「你说过」
        master_turn = asyncio.run(self.plugin.tool_chronicle(action="get_turn", date=day, index=1))
        self.assertTrue(master_turn["spoken"].startswith("主人说过「"))
        her_turn = asyncio.run(self.plugin.tool_chronicle(action="get_turn", date=day, index=2))
        self.assertTrue(her_turn["spoken"].startswith("你说过「"))

        # ⑤ 翻不到：呆萌一句，不报错
        missing = asyncio.run(self.plugin.tool_chronicle(action="get_turn", date=day, index=99))
        self.assertFalse(missing.get("is_error"))
        self.assertFalse(missing["found"])
        self.assertTrue(str(missing.get("spoken") or "").strip())

        # ⑥ 封一枚胶囊
        capsule = asyncio.run(
            self.plugin.tool_chronicle(action="write_capsule", text="写给未来的我们", date=day)
        )
        self.assertTrue(capsule.get("id") or capsule.get("unlock_day"))

        # ⑦ 这一整套都进了审计
        logged = asyncio.run(self.plugin.entry_tool_calls())
        actions = [item["entry"] for item in logged.value["items"]]
        self.assertIn("look", actions)
        self.assertIn("get_turn", actions)
        self.assertIn("write_capsule", actions)

    def test_read_capsule_with_index_reads_original_turn(self):
        """她说「第75条」却调了 read_capsule：插件自动当成对话原文第 N 条。"""

        self._boot()
        self.plugin.on_chat_message(text="这是第75条之前的铺垫", sender="主人")
        got = asyncio.run(
            self.plugin.tool_chronicle(action="read_capsule", date=today(), index=1)
        )
        self.assertFalse(got.get("is_error"))
        self.assertTrue(got["spoken"].startswith("主人说过「"))
        self.assertEqual(got["note"], "这是对话原文的第 N 条（胶囊没有序号）")

    def test_tool_calls_are_recorded_and_listed(self):
        self._boot()
        asyncio.run(
            self.plugin.tool_chronicle(action="write_capsule", text="审计测试", date=today())
        )
        logged = asyncio.run(self.plugin.entry_tool_calls())
        self.assertIsInstance(logged, PLUGIN_MODULE.Ok)
        self.assertEqual(logged.value["count"], 1)
        row = logged.value["items"][0]
        self.assertEqual(row["source"], "llm")
        self.assertEqual(row["entry"], "write_capsule")
        self.assertTrue(row["ok"])
        self.assertEqual(row["args"]["action"], "write_capsule")
        # 正文不落审计文件
        self.assertNotIn("text", row["args"])

        bad = asyncio.run(self.plugin.tool_chronicle(action="nope"))
        self.assertTrue(bad["is_error"])
        after = asyncio.run(self.plugin.entry_tool_calls())
        self.assertEqual(after.value["items"][0]["entry"], "nope")
        self.assertFalse(after.value["items"][0]["ok"])

    def test_audit_args_skip_host_context(self):
        brief = PLUGIN_MODULE._audit_args(
            {"_ctx": {"run_id": "abc"}, "date": "2026-12-30", "text": "私密正文"}
        )
        self.assertEqual(brief, {"date": "2026-12-30"})

    def test_llm_calls_log_is_trimmed(self):
        self._boot()
        path = self.data_root / "llm_calls.jsonl"
        path.write_text(
            "\n".join(f'{{"ts": {index}}}' for index in range(20)) + "\n",
            encoding="utf-8",
        )
        with mock.patch.object(PLUGIN_MODULE, "LLM_CALLS_MAX_BYTES", 1), \
                mock.patch.object(PLUGIN_MODULE, "LLM_CALLS_KEEP_LINES", 5):
            self.plugin._record_llm_call(today(), "unit", {"prompt_tokens": 1}, ok=True, ms=1)

        lines = path.read_text(encoding="utf-8").splitlines()
        # 裁剪到最近 5 行，再追加本次记录
        self.assertEqual(len(lines), 6)
        self.assertIn('"unit"', lines[-1])
        self.assertEqual(lines[0], '{"ts": 15}')

    def test_capsule_due_reminder_once(self):
        self._boot()
        day = today()
        written = asyncio.run(
            self.plugin.entry_capsule_write(text="到期提醒测试", unlock_date=day)
        )
        capsule_id = written.value["id"]
        noon = time.mktime(time.strptime(f"{day} 12:00", "%Y-%m-%d %H:%M"))
        morning = time.mktime(time.strptime(f"{day} 08:00", "%Y-%m-%d %H:%M"))

        before = self.plugin._notify_due_capsules(now=morning)
        self.assertEqual(before.get("skipped"), "before_hour")
        self.assertEqual(len(self.plugin.pushed), 0)

        first = self.plugin._notify_due_capsules(now=noon)
        self.assertEqual(first["notified"], 1)
        self.assertEqual(len(self.plugin.pushed), 1)
        self.assertIn(
            capsule_id, PLUGIN_MODULE.capsule_mod.notified_ids(self.plugin.store)
        )

        again = self.plugin._notify_due_capsules(now=noon)
        self.assertEqual(again["notified"], 0)
        self.assertEqual(len(self.plugin.pushed), 1)

        self.plugin.cfg.capsule_notify_enabled = False
        disabled = self.plugin._notify_due_capsules(now=noon)
        self.assertEqual(disabled.get("skipped"), "disabled")
        self.assertEqual(len(self.plugin.pushed), 1)

    def test_plugin_config_read_and_save(self):
        self._boot()
        got = asyncio.run(self.plugin.entry_get_config())
        keys = {field["key"] for field in got.value["fields"]}
        self.assertIn("master_name", keys)
        self.assertIn("search_default_days", keys)
        # 模型端点/密钥统一走浏览页「模型配置」，不再出现在插件配置里
        self.assertNotIn("llm_api_key", keys)
        self.assertNotIn("llm_provider", keys)
        self.assertNotIn("author", keys)

        saved = asyncio.run(
            self.plugin.entry_save_config(
                values={
                    "master_name": "主人大人",
                    "search_default_days": 30,
                    "cat_diary_enabled": False,
                    "llm_api_key": "",
                }
            )
        )
        self.assertTrue(saved.value["saved"])
        self.assertEqual(self.plugin.cfg.master_name, "主人大人")
        self.assertEqual(self.plugin.cfg.search_default_days, 30)
        self.assertFalse(self.plugin.cfg.cat_diary_enabled)
        # 空密钥不覆盖旧值；改动按扁平点号写回宿主配置
        self.assertNotIn("llm_api_key", saved.value["changed"])
        self.assertEqual(self.ctx.config.payload["chronicle"]["master_name"], "主人大人")
        self.assertEqual(self.ctx.config.payload["chronicle"]["search_default_days"], 30)

        # 非法值不落盘
        bad = asyncio.run(self.plugin.entry_save_config(values={"search_default_days": 0}))
        self.assertFalse(bad.value["saved"])
        self.assertEqual(self.plugin.cfg.search_default_days, 30)
        # 不认识的字段忽略；空提交报错
        unknown = asyncio.run(self.plugin.entry_save_config(values={"不存在": 1}))
        self.assertTrue(unknown.value["saved"])
        self.assertEqual(unknown.value["changed"], [])
        empty = asyncio.run(self.plugin.entry_save_config(values={}))
        self.assertIsInstance(empty, PLUGIN_MODULE.Err)
        # 清空文本字段 = 回落默认值，不算非法
        cleared = asyncio.run(
            self.plugin.entry_save_config(values={"memory_store_character": ""})
        )
        self.assertTrue(cleared.value["saved"])

    def test_llm_tools_and_edge_cases(self):
        self._boot()
        self.plugin.on_chat_message(text="今天去看了海", sender="主人")
        asyncio.run(self.plugin.entry_build_today(with_diary=True))

        # 「日记」工具现在指向猫娘自己那篇
        self.assertTrue(
            asyncio.run(self.plugin.tool_read_diary(date=today())).get("is_error")
        )
        asyncio.run(self.plugin.entry_cat_write_diary(text="今天我看了海，很开心喵～"))
        diary = asyncio.run(self.plugin.tool_read_diary(date=today()))
        self.assertEqual(diary["kind"], "cat_diary")
        self.assertIn("很开心", diary["content"])

        listing = asyncio.run(self.plugin.tool_list_days(limit=3))
        self.assertTrue(listing["days"])
        note = asyncio.run(self.plugin.tool_note(text="记一笔", speaker="猫娘"))
        self.assertTrue(note["saved"])
        missing = asyncio.run(self.plugin.tool_read_diary(date="1999-01-01"))
        self.assertTrue(missing.get("is_error"))
        empty_note = asyncio.run(self.plugin.tool_note(text="  "))
        self.assertTrue(empty_note.get("is_error"))

        # 非法日期回落到"今天"，不应报错
        bad = asyncio.run(self.plugin.entry_build_day(date="不是日期"))
        self.assertEqual(bad.value["day"], today())
        # 空 capture 报错
        bad_capture = asyncio.run(self.plugin.entry_capture(text="   "))
        self.assertIsInstance(bad_capture, PLUGIN_MODULE.Err)

    def test_love_diary_trigger_and_daily_diary_tool(self):
        self._boot()
        day = today()
        # 每日日记缺失时，「爱妻日记」工具返回 NO_DIARY
        missing = asyncio.run(self.plugin.tool_love_diary(date=day))
        self.assertEqual(missing.get("error"), "NO_DIARY")
        # 直接落一篇每日日记，再走专用通道读取
        self.plugin.store.write_diary(day, "# 每日日记\n\n今天很开心。\n")
        found = asyncio.run(self.plugin.tool_love_diary(date=day))
        self.assertEqual(found["kind"], "love_diary")
        self.assertIn("很开心", found["content"])

    def test_love_diary_chat_trigger_returns_to_catgirl(self):
        self._boot()
        day = today()
        self.plugin.store.write_diary(day, "# 每日日记\n\n主人和我在海边散步。\n")
        result = self.plugin.on_chat_message(
            text=f"爱妻日记 {day}", sender="主人"
        )
        self.assertEqual(result.value["love_diary"]["day"], day)
        self.assertTrue(result.value["love_diary"]["found"])
        self.assertEqual(len(self.plugin.pushed), 1)
        pushed = self.plugin.pushed[0]
        self.assertEqual(pushed["visibility"], [])
        self.assertEqual(pushed["ai_behavior"], "read")
        self.assertIn("海边散步", pushed["parts"][0]["text"])
        # 只给日记正文，不带"请用你自己的口吻回应"这类指令句
        text0 = pushed["parts"][0]["text"]
        self.assertRegex(text0, r"^叙白（[^）]+）")
        self.assertTrue(
            text0.split("）", 1)[1].startswith(f"主人要的那天日记我抄好啦（{day}）：\n")
        )
        self.assertNotIn("不要提到", pushed["parts"][0]["text"])

        # 普通聊天里提到「日记」不触发每日日记通道
        self.plugin.on_chat_message(text="我想看看你的日记", sender="主人")
        self.assertEqual(len(self.plugin.pushed), 1)

    def test_parse_love_diary_trigger(self):
        parse = PLUGIN_MODULE.parse_love_diary_request
        self.assertEqual(parse("爱妻日记 2026-10-22"), "2026-10-22")
        self.assertEqual(parse("爱妻日记2026年10月22日"), "2026-10-22")
        # 「M月D号」缺年时按「今年」补全，但今年的还没到就落到去年（不写死年份，跨年也不会红）
        self.assertEqual(parse("爱妻日记 10月7号"), latest_past_day(10, 7))
        self.assertEqual(parse("爱妻日记"), "")
        self.assertIsNone(parse("我想看看你的日记"))
        self.assertIsNone(parse("爱妻日记真好看"))

    def test_parse_turn_reference(self):
        parse = PLUGIN_MODULE.parse_turn_reference
        # 主人原话：我曾经在10月6号第13条和你说过（缺年取最近一次）
        self.assertEqual(parse("我曾经在10月6号第13条和你说过"), (latest_past_day(10, 6), "第13条"))
        self.assertEqual(parse("我在10月6号第13条和你说过"), (latest_past_day(10, 6), "第13条"))
        self.assertEqual(parse("2026-10-06 第13条，念给我听"), ("2026-10-06", "第13条"))
        # 省掉「号/日」的写法也要认日期（「叙白10月30 第156条 念给她听」）：
        # 认不出来会退回当日，取到今天的第 156 条，内容完全不对
        self.assertEqual(
            parse("那叙白10月30 第156条 念给她听", "叙白"),
            (latest_past_day(10, 30), "第156条"),
        )
        self.assertEqual(parse("叙白10月30 156条", "叙白"), (latest_past_day(10, 30), "第156条"))
        self.assertEqual(parse("10月30 第156条 念给她听"), (latest_past_day(10, 30), "第156条"))
        # 没写日期：带"说过/念/记得"这类词才算引用，落到今天
        self.assertEqual(parse("把最后一条念一下")[1], "最后一条")
        self.assertEqual(parse("把最后一条念一下")[0], "")
        # 普通句子不算引用
        self.assertIsNone(parse("第13条规则是什么"))
        self.assertIsNone(parse("那条我提过吗"))

    def test_parse_turn_index_forms(self):
        parse = PLUGIN_MODULE._parse_turn_index
        self.assertEqual(parse("13"), 13)
        self.assertEqual(parse("第十三"), 13)
        self.assertEqual(parse("第13条"), 13)
        self.assertEqual(parse("第 13 句"), 13)
        self.assertEqual(parse("最后一条", 7), 7)
        self.assertEqual(parse("倒数第二条", 7), 6)
        self.assertIsNone(parse("最后一条", 0))

    def test_parse_memory_request(self):
        parse = PLUGIN_MODULE.parse_memory_request
        self.assertEqual(parse("我说过油菜花吗"), "油菜花")
        self.assertEqual(parse("还记得油菜花吗"), "油菜花")
        self.assertEqual(parse("我之前和你说过油菜花"), "油菜花")
        self.assertEqual(parse("你还记得我提过小宝宝吗"), "小宝宝")
        # 带序号的走精确分支，不算模糊回忆
        self.assertIsNone(parse("10月13号第3条"))
        # 没有回忆标记的普通句子不触发
        self.assertIsNone(parse("今天油菜花开得真好"))

    def test_reader_skips_invocation_lines(self):
        from chronicle.models import Turn  # type: ignore
        from chronicle.reader import _is_invocation, search_turns  # type: ignore

        self.assertTrue(_is_invocation("我说过油菜花吗"))
        self.assertTrue(_is_invocation("10月13号第3条"))
        self.assertTrue(_is_invocation("把第13条念给我听"))
        self.assertFalse(_is_invocation("那片油菜花田好大好漂亮"))
        self.assertFalse(_is_invocation("我说过，我们一起去看油菜花"))
        # 「第三句话」这种叙述不能被当成序号调用，否则正常检索会被清空
        self.assertFalse(_is_invocation("第三句话"))

        turns = [
            Turn(ts=100.0, text="我说过油菜花吗", role="user", speaker="主人"),
            Turn(ts=101.0, text="那时候我们在油菜花田里待到天黑", role="assistant", speaker="猫娘"),
        ]
        hits = search_turns([("2026-10-06", turns)], "油菜花", limit=5)
        self.assertEqual(len(hits), 1)
        self.assertIn("待到天黑", hits[0]["snippet"])

    def test_second_character_gets_isolated_archive(self):
        """第二个角色只写自己的档案目录；默认档案（首个角色）沿用 data 根，互不串档。"""

        self._boot()
        from chronicle.models import Turn  # type: ignore

        day = today()
        added = self.plugin._ingest(
            [
                Turn(ts=self.now, text="这是默认角色的台词", role="user", character="YUI"),
                Turn(
                    ts=self.now + 1,
                    text="这是第二位角色的台词",
                    role="assistant",
                    character="芭芭拉",
                ),
            ]
        )
        self.assertEqual(sum(added.values()), 2)

        # 默认档案：还是原来的 data/raw，第二位角色一句都不许进来
        self.assertEqual(self.plugin._store_for("YUI").root, self.data_root)
        default_raw = (self.data_root / "raw" / f"{day}.jsonl").read_text(encoding="utf-8")
        self.assertIn("这是默认角色的台词", default_raw)
        self.assertNotIn("这是第二位角色的台词", default_raw)

        # 新角色：独立目录，只有它自己的话
        other_root = self.data_root / "characters" / "芭芭拉"
        self.assertTrue((other_root / "raw" / f"{day}.jsonl").is_file())
        other_raw = (other_root / "raw" / f"{day}.jsonl").read_text(encoding="utf-8")
        self.assertIn("这是第二位角色的台词", other_raw)
        self.assertNotIn("这是默认角色的台词", other_raw)

        # 注册表：默认档案钉在首个角色上，新角色登记在案
        self.assertEqual(self.plugin._archives.default, "YUI")
        self.assertTrue(self.plugin._archives.known("芭芭拉"))

        # 切角色只换视图：当前档案跟着宿主角色走，store 指向对应目录
        self.plugin.ctx._current_lanlan = "芭芭拉"
        self.plugin._archive_cache = ("", 0.0)
        self.assertEqual(self.plugin._sync_archive(), "芭芭拉")
        self.assertEqual(self.plugin.store.root, other_root)
        self.assertEqual(self.plugin.store.list_raw_days(), [day])
        # 另一个档案的天数不受影响
        self.plugin.ctx._current_lanlan = "YUI"
        self.plugin._archive_cache = ("", 0.0)
        self.plugin._sync_archive()
        self.assertEqual(self.plugin.store.root, self.data_root)

    def test_turn_reference_chat_trigger_returns_to_catgirl(self):
        self._boot()
        from chronicle.models import Turn  # type: ignore

        day = today()
        self.plugin.store.append_turns(
            [
                Turn(ts=self.now, text="第一句原话", role="user", speaker="主人"),
                Turn(ts=self.now + 1, text="第二句原话", role="assistant", speaker="猫娘"),
                Turn(ts=self.now + 2, text="第三句原话", role="user", speaker="主人"),
            ]
        )
        # 「最后一条」取的是发这句之前的那条，不是刚发的这句话本身
        result = self.plugin.on_chat_message(
            text=f"我在{day}最后一条说过什么", sender="主人"
        )
        self.assertEqual(result.value["turn_reference"]["index"], 3)
        self.assertIn("第三句原话", self.plugin.pushed[-1]["parts"][0]["text"])

        result = self.plugin.on_chat_message(
            text=f"我曾经在{day}第2条和你说过", sender="主人"
        )
        self.assertTrue(result.value["turn_reference"]["found"])
        self.assertEqual(result.value["turn_reference"]["index"], 2)
        pushed = self.plugin.pushed[-1]
        self.assertEqual(pushed["visibility"], ["chat"])
        body = pushed["parts"][0]["text"]
        # 给出日期/序号 + 说话人 + 原文，不再带指令文本
        self.assertRegex(body, r"^叙白（[^）]+）猫娘那天说过：「第二句原话」$")
        # 点名叙白：叙白可见直出并要求猫娘接话

        # 超范围：只说没找到（一句呆萌话，不是报错）
        result = self.plugin.on_chat_message(
            text=f"我在{day}第99条和你说过", sender="主人"
        )
        self.assertFalse(result.value["turn_reference"]["found"])
        miss = self.plugin.pushed[-1]["parts"][0]["text"]
        self.assertRegex(miss, r"^叙白（[^）]+）")
        self.assertIn(miss.split("）", 1)[1], PLUGIN_MODULE.voice_mod.EMPTY_LINES)

        # 普通句子不触发
        before = len(self.plugin.pushed)
        self.plugin.on_chat_message(text="第13条规则是什么", sender="主人")
        self.assertEqual(len(self.plugin.pushed), before)

    def test_fuzzy_memory_uses_diary_then_memo_then_skips(self):
        self._boot()
        from chronicle.models import Turn  # type: ignore

        day = today()
        self.plugin.store.append_turns(
            [Turn(ts=self.now, text="那片油菜花田好大好漂亮，我们待了很久", role="assistant", speaker="猫娘")]
        )
        # ① 模型写的日记（叙事段）优先
        self.plugin.store.write_diary(
            day,
            "# 日记\n\n> 由 语言模型 （X） 依据当天原话生成\n\n"
            "哥哥，今天我们在油菜花田里待到天黑，风把花瓣吹到我耳朵上了。\n",
        )
        result = self.plugin.on_chat_message(text="我说过油菜花吗", sender="主人")
        self.assertTrue(result.value["memory_cue"]["found"])
        body = self.plugin.pushed[-1]["parts"][0]["text"]
        self.assertRegex(body, r"^叙白（[^）]+）翻到啦——")
        self.assertIn(f"在{day}说过", body)
        self.assertIn("猫娘", body)
        self.assertIn("那天大概是这样：", body)
        self.assertIn("花瓣吹到我耳朵上", body)

        # ② 没有日记 → 用备忘录段落
        self.plugin.store.write_diary(day, "# 日记\n\n> 本地统计摘要（未调用语言模型）\n\n| 时间跨度 | 1 小时 |\n")
        self.plugin.store.chapters_dir.mkdir(parents=True, exist_ok=True)
        from chronicle import memo as memo_mod  # type: ignore

        memo_mod.write(
            self.plugin.store,
            day,
            "先前对话的备忘录: 下午我们在油菜花田里待到天黑，她耳朵上沾了花瓣。\n",
        )
        self.plugin.on_chat_message(text="还记得油菜花吗", sender="主人")
        body = self.plugin.pushed[-1]["parts"][0]["text"]
        self.assertIn("那天大概是这样：下午我们在油菜花田里待到天黑", body)

        # ③ 两者都没有 → 整行省略
        memo_mod.write(self.plugin.store, day, "")
        self.plugin.on_chat_message(text="我说过油菜花吗", sender="主人")
        body = self.plugin.pushed[-1]["parts"][0]["text"]
        self.assertNotIn("发生了什么", body)

        # 问句没命中 → 告诉她没找到（呆萌口吻）
        self.plugin.on_chat_message(text="我说过小宝宝吗", sender="主人")
        miss = self.plugin.pushed[-1]["parts"][0]["text"]
        self.assertRegex(miss, r"^叙白（[^）]+）")
        self.assertIn(miss.split("）", 1)[1], PLUGIN_MODULE.voice_mod.EMPTY_LINES)

        # 陈述句（非问句）没命中 → 不塞噪音
        before = len(self.plugin.pushed)
        result = self.plugin.on_chat_message(text="我之前和你说过小宝宝", sender="主人")
        self.assertIsNone(result.value.get("memory_cue"))
        self.assertEqual(len(self.plugin.pushed), before)

    def test_cat_diary_append_and_replace(self):
        self._boot()
        day = today()
        asyncio.run(self.plugin.entry_cat_write_diary(text="第一版喵～"))
        asyncio.run(self.plugin.entry_cat_write_diary(text="第二版喵～", mode="append"))
        text = self.plugin.store.read_cat_diary(day)
        self.assertIn("第一版", text)
        self.assertIn("第二版", text)

        replaced = asyncio.run(self.plugin.entry_cat_write_diary(text="重写版喵～", mode="replace"))
        self.assertTrue(replaced.value["replaced"])
        text = self.plugin.store.read_cat_diary(day)
        self.assertNotIn("第一版", text)
        self.assertIn("重写版", text)

    def test_memory_cards_crud_entries(self):
        self._boot()
        summary = "哥哥带我去了城郊的油菜花田，我在花里蹲着拍照沾了一身花粉，回家路上买了冰粉。"
        saved = asyncio.run(
            self.plugin.entry_cards_save(
                card={
                    "date": "2026-10-09",
                    "title": "第一次一起看油菜花",
                    "summary": summary,
                    "source": {"kind": "manual", "day": "2026-10-09"},
                }
            )
        )
        self.assertTrue(saved.value["saved"])
        card = saved.value["card"]
        self.assertTrue(card["id"].startswith("m-20261009-"))

        listing = asyncio.run(self.plugin.entry_cards_list())
        self.assertEqual(listing.value["total"], 1)
        self.assertEqual(listing.value["counts"]["by_source"]["manual"], 1)

        # 标题撞车：默认不保存，force 之后才落库
        similar = asyncio.run(
            self.plugin.entry_cards_save(card={"date": "2026-10-10", "title": "第一次一起看油菜花", "summary": summary})
        )
        self.assertFalse(similar.value["saved"])
        self.assertEqual(similar.value["similar"]["id"], card["id"])
        forced = asyncio.run(
            self.plugin.entry_cards_save(
                card={"date": "2026-10-10", "title": "第一次一起看油菜花", "summary": summary},
                force=True,
            )
        )
        self.assertTrue(forced.value["saved"])

        # 归档后不再出现在默认列表，但「已归档」筛选能找回
        archived = asyncio.run(
            self.plugin.entry_cards_save(card=dict(card, archived=True), force=True)
        )
        self.assertTrue(archived.value["saved"])
        self.assertEqual(asyncio.run(self.plugin.entry_cards_list()).value["total"], 1)
        self.assertEqual(
            asyncio.run(self.plugin.entry_cards_list(archived=True)).value["total"], 1
        )

        # 生成入口：没有模型时不启动
        self.assertIn(
            asyncio.run(self.plugin.entry_cards_generate(limit=2)).value.get("reason"),
            {"no_llm", "not_ready"},
        )
        # 没有在跑的任务时，停止入口直接返回未停止
        self.assertFalse(asyncio.run(self.plugin.entry_cards_stop()).value["stopped"])

    def test_memory_cards_save_respects_max_cards(self):
        self._boot()
        memo = (
            "- 08:00 我们去了城郊油菜花田，我在花田里蹲着拍照沾了一身花粉\n"
            "- 12:00 从城郊油菜花田回家路上买了冰粉，哥哥说裤子上全是花粉\n"
            "- 20:00 在厨房试做新菜，锅底糊了，满屋子都是焦味，最后点了外卖\n"
        )
        sections = {
            "cards": [
                {
                    "title": "第一次一起去油菜花田",
                    "time_text": "上午",
                    "place": "城郊油菜花田",
                    "summary": "我们去了城郊油菜花田，我在花田里蹲着拍照沾了一身花粉，哥哥笑了一路。",
                    "tags": ["出行"],
                },
                {
                    "title": "回家路上的冰粉",
                    "time_text": "中午",
                    "place": "城郊油菜花田",
                    "summary": "从城郊油菜花田回家路上买了冰粉，哥哥说裤子上全是花粉，我笑了半天。",
                    "tags": ["日常"],
                },
                {
                    "title": "厨房里的糊锅新菜",
                    "time_text": "晚上",
                    "place": "厨房",
                    "summary": "在厨房试做新菜，锅底糊了，满屋子都是焦味，最后只好点了外卖填肚子。",
                    "tags": ["日常"],
                },
            ]
        }
        saved = self.plugin._save_memory_cards("2026-10-09", sections, memo, max_cards=2)
        self.assertEqual(saved, 2)
        from chronicle import memories

        data = memories.load(memories.path_for(self.data_root))
        self.assertEqual(len(data["cards"]), 2)

    def test_cat_diary_private_readable_option(self):
        self._boot()
        day = today()
        asyncio.run(
            self.plugin.entry_cat_write_diary(
                date="2026-01-02", text="公开的一篇喵～", visibility="public"
            )
        )
        asyncio.run(
            self.plugin.entry_cat_write_diary(
                date=day, text="只给猫娘自己看的悄悄话", visibility="private"
            )
        )

        listed = asyncio.run(self.plugin.entry_list_cat_diaries())
        self.assertEqual(listed.value["count"], 2)
        self.assertEqual(listed.value["hidden_private"], 0)
        by_day = {item["date"]: item for item in listed.value["items"]}
        self.assertFalse(by_day["2026-01-02"]["private"])
        self.assertTrue(by_day[day]["private"])

        # 关掉「私密日记是否可读」：浏览页不再返回私密那篇，但猫娘自己仍读得到
        self.plugin.cfg.cat_diary_private_readable = False
        hidden = asyncio.run(self.plugin.entry_list_cat_diaries())
        self.assertEqual(hidden.value["count"], 1)
        self.assertEqual(hidden.value["hidden_private"], 1)
        self.assertEqual(hidden.value["items"][0]["date"], "2026-01-02")
        own = asyncio.run(self.plugin.entry_cat_read_diary(date=day))
        self.assertTrue(own.value["exists"])

        # 浏览页视图同样隐藏私密正文（仍报告这一天有日记）
        self.assertEqual(
            self.plugin.store.cat_diary_markdown(day, include_private=False), ""
        )
        self.assertTrue(self.plugin.store.cat_diary_entries(day))

    def test_cat_diary_entry_management_entries(self):
        self._boot()
        day = today()
        write = asyncio.run(
            self.plugin.entry_cat_write_diary(
                date=day, text="今天喝了奶茶好开心喵～", mood="happy", tags=["奶茶"]
            )
        )
        entry_id = write.value["entry_id"]
        self.assertTrue(entry_id)

        # 读取时逐条返回，带 id/时间/心情/标签/可见性
        read = asyncio.run(self.plugin.entry_cat_read_diary(date=day))
        self.assertEqual(read.value["count"], 1)
        entry = read.value["entries"][0]
        self.assertEqual(entry["id"], entry_id)
        self.assertEqual(entry["mood"], "happy")
        self.assertEqual(entry["tags"], ["奶茶"])

        # 检索 / 统计 / 往年今日
        hits = asyncio.run(self.plugin.entry_cat_search_diary(keyword="奶茶"))
        self.assertEqual(hits.value["count"], 1)
        empty = asyncio.run(self.plugin.entry_cat_search_diary(keyword="  "))
        self.assertIsInstance(empty, PLUGIN_MODULE.Err)

        stats = asyncio.run(self.plugin.entry_cat_diary_stats(days=30))
        self.assertGreaterEqual(stats.value["entries"], 1)
        self.assertEqual(stats.value["moods"][0]["mood"], "happy")

        throwback = asyncio.run(self.plugin.entry_cat_diary_throwback())
        self.assertEqual(throwback.value["count"], 0)

        # 按条修改 / 删除
        updated = asyncio.run(
            self.plugin.entry_cat_update_diary_entry(
                date=day,
                entry_id=entry_id,
                text="改写成新的喵～",
                mood="calm",
                visibility="private",
            )
        )
        self.assertTrue(updated.value["updated"])
        self.assertEqual(updated.value["entry"]["text"], "改写成新的喵～")
        self.assertEqual(updated.value["entry"]["mood"], "calm")
        self.assertEqual(updated.value["entry"]["visibility"], "private")
        missing = asyncio.run(
            self.plugin.entry_cat_update_diary_entry(date=day, entry_id="不存在", text="x")
        )
        self.assertIsInstance(missing, PLUGIN_MODULE.Err)

        deleted = asyncio.run(
            self.plugin.entry_cat_delete_diary_entry(date=day, entry_id=entry_id)
        )
        self.assertTrue(deleted.value["deleted"])
        after = asyncio.run(self.plugin.entry_cat_read_diary(date=day))
        self.assertEqual(after.value["count"], 0)

    def test_numbered_retrieval_entries_and_tools(self):
        self._boot()
        for text in ("第一句话", "第二句话", "第三句话"):
            self.plugin.on_chat_message(text=text, sender="主人")
        day = today()

        rows = asyncio.run(self.plugin.entry_read_day(date=day, start=1, count=10))
        self.assertEqual(rows.value["total"], 3)
        self.assertEqual([row["index"] for row in rows.value["items"]], [1, 2, 3])
        self.assertTrue(rows.value["items"][0]["time"])

        single = asyncio.run(self.plugin.entry_get_turn(date=day, index=2))
        self.assertEqual(single.value["index"], 2)
        self.assertEqual(single.value["text"], "第二句话")
        self.assertEqual(single.value["total"], 3)

        # 取到的原文附带叙白的口吻：哥哥说的 → 「哥哥说过…」
        self.assertTrue(single.value["spoken"].startswith("主人说过「"))
        self.assertTrue(single.value["spoken"].endswith("第二句话」"))

        recent = asyncio.run(self.plugin.entry_recent(count=2, date=day))
        self.assertEqual([row["index"] for row in recent.value["items"]], [2, 3])

        found = asyncio.run(self.plugin.entry_search_chat(query="第三句", limit=5, days=3))
        self.assertGreaterEqual(found.value["count"], 1)
        self.assertEqual(found.value["results"][0]["index"], 3)

        # 越界不算失败：返回 found=False + 一句呆萌回复，宿主不会弹「任务执行失败」；
        # 空查询仍然要返回 Err，而不是抛异常。
        missing = asyncio.run(self.plugin.entry_get_turn(date=day, index=99))
        self.assertIsInstance(missing, PLUGIN_MODULE.Ok)
        self.assertFalse(missing.value["found"])
        self.assertEqual(missing.value["total"], 3)
        self.assertTrue(str(missing.value["spoken"]).strip())
        self.assertIsInstance(asyncio.run(self.plugin.entry_search_chat(query="   ")), PLUGIN_MODULE.Err)

        # 给猫娘用的工具：同一个序号口径
        self.assertEqual(asyncio.run(self.plugin.tool_get_turn(index=1, date=day))["text"], "第一句话")
        self.assertEqual(asyncio.run(self.plugin.tool_read_day(date=day, start=1, count=2))["count"], 2)
        self.assertEqual(
            [row["index"] for row in asyncio.run(self.plugin.tool_recent(count=1, date=day))["items"]],
            [3],
        )
        self.assertTrue(asyncio.run(self.plugin.tool_search_chat(query="第二句"))["results"])
        # 越界时工具也不报错，直接把叙白那句呆萌回复交给她
        absent = asyncio.run(self.plugin.tool_get_turn(index=99, date=day))
        self.assertFalse(absent.get("is_error"))
        self.assertFalse(absent.get("found"))
        self.assertTrue(str(absent.get("spoken") or "").strip())

        # 章节里的编号与接口口径一致
        asyncio.run(self.plugin.entry_build_today(with_diary=True))
        chapter = (self.data_root / "chapters" / f"{day}.md").read_text(encoding="utf-8")
        self.assertIn("#1 ", chapter)
        self.assertIn("#3 ", chapter)

    def test_numbering_matches_between_reader_and_chapter(self):
        """系统消息被章节滤掉，读取接口也必须滤掉，否则序号会整体错开一位。"""

        self.ctx.bus = _FakeBus(
            conversation_records=[
                {"type": "conversation_turn", "content": "======以下为环境提示======\n不要生成思考过程", "timestamp": self.now},
                {"type": "conversation_turn", "content": "第一句话", "timestamp": self.now + 10},
                {"type": "conversation_turn", "content": "第二句话", "timestamp": self.now + 20},
            ],
        )
        self._boot()
        day = today()

        rows = asyncio.run(self.plugin.entry_read_day(date=day, start=1, count=10))
        self.assertEqual(rows.value["total"], 2)
        self.assertEqual(rows.value["items"][0]["text"], "第一句话")

        built = asyncio.run(self.plugin._build_day(day, use_llm=False, force=True))
        self.assertEqual(built["turns"], rows.value["total"])
        chapter = (self.data_root / "chapters" / f"{day}.md").read_text(encoding="utf-8")
        self.assertIn("**#1 ", chapter)
        self.assertIn("第一句话", chapter.split("**#1 ")[1].splitlines()[0])
        self.assertNotIn("环境提示", chapter)

    def test_memory_and_diary_button(self):
        self._boot()
        for text in ("早安呀", "今天去看了海", "很开心的说"):
            self.plugin.on_chat_message(text=text, sender="主人")
        day = today()

        # 收藏一条 → 回忆录里能看到
        saved = asyncio.run(self.plugin.entry_toggle_memory(date=day, index=2, on=True))
        self.assertTrue(saved.value["saved"])
        self.assertEqual(saved.value["total"], 1)
        mem = asyncio.run(self.plugin.entry_memories())
        self.assertEqual(mem.value["count"], 1)
        self.assertEqual(mem.value["items"][0]["index"], 2)
        self.assertEqual(mem.value["items"][0]["text"], "今天去看了海")
        # 取消收藏
        removed = asyncio.run(self.plugin.entry_toggle_memory(date=day, index=2, on=False))
        self.assertEqual(removed.value["total"], 0)
        self.assertEqual(asyncio.run(self.plugin.entry_memories()).value["count"], 0)
        # 越界/缺参数报错
        self.assertIsInstance(
            asyncio.run(self.plugin.entry_toggle_memory(date=day, index=99)), PLUGIN_MODULE.Err
        )

        # 生成章节（with_diary=False）不写日记；立即生成日记才写第一人称日记
        asyncio.run(self.plugin.entry_build_today(with_diary=False))
        self.assertTrue(self.plugin.store.has_chapter(day))
        self.assertFalse(self.plugin.store.has_diary(day))
        asyncio.run(self.plugin.entry_generate_diary(date=day))
        # 模型不可用：立即生成日记也不写（日记留空，等模型可用后再生成）
        self.assertFalse(self.plugin.store.has_diary(day))

    def test_trailing_mark_favorite_into_recall(self):
        """句尾 ``/`` 收猫娘上一句、``*`` 收自己这一句，带数字就从下往上数。"""
        self._boot()
        self.plugin.on_chat_message(text="今天去看海吧", sender="主人")
        self.plugin.on_chat_message(text="好呀好呀喵！", sender="猫娘")
        self.plugin.on_chat_message(text="记得带伞哦", sender="猫娘")

        # 「/」= 收藏猫娘上一句
        self.plugin.on_chat_message(text="这句要留着/", sender="主人")
        mem = asyncio.run(self.plugin.entry_memories())
        self.assertEqual(mem.value["count"], 1)
        kept = mem.value["items"][0]
        self.assertEqual(kept["text"], "记得带伞哦")
        self.assertEqual(kept["role"], "assistant")

        # 「/2」= 从下往上数猫娘第 2 句
        self.plugin.on_chat_message(text="再往前那句/2", sender="主人")
        mem = asyncio.run(self.plugin.entry_memories())
        self.assertEqual(mem.value["count"], 2)
        self.assertEqual(
            [item["text"] for item in mem.value["items"] if item["role"] == "assistant"].count("好呀好呀喵！"),
            1,
        )

        # 「*」= 收藏自己这一句；写进回忆录时去掉句尾符号
        self.plugin.on_chat_message(text="我今天很想你*", sender="主人")
        mem = asyncio.run(self.plugin.entry_memories())
        self.assertEqual(mem.value["count"], 3)
        mine = [item for item in mem.value["items"] if item["role"] == "user"]
        self.assertEqual([item["text"] for item in mine], ["我今天很想你"])

        # 「*3」= 从下往上数自己第 3 句（这句本身算第 1 句）
        self.plugin.on_chat_message(text="刚才那句也要*3", sender="主人")
        mem = asyncio.run(self.plugin.entry_memories())
        self.assertEqual(mem.value["count"], 4)
        mine = [item["text"] for item in mem.value["items"] if item["role"] == "user"]
        self.assertIn("再往前那句", mine)

        # 再收一次不会把已收藏的取消掉（只收藏，不取消）
        self.plugin.on_chat_message(text="再收一次/", sender="主人")
        self.plugin.on_chat_message(text="再收一次/", sender="主人")
        self.assertEqual(asyncio.run(self.plugin.entry_memories()).value["count"], 4)

        # 章节里也不该留下符号（raw 原始记录仍保留主人打的原样）
        asyncio.run(self.plugin._build_day(today(), use_llm=False, force=True))
        chapter = (self.data_root / "chapters" / f"{today()}.md").read_text(encoding="utf-8")
        self.assertIn("我今天很想你", chapter)
        self.assertNotIn("很想你*", chapter)

        # 整句只有口令：当口令用，不当作对话入库
        raw_path = self.data_root / "raw" / f"{today()}.jsonl"
        before = len([line for line in raw_path.read_text(encoding="utf-8").splitlines() if line.strip()])
        self.plugin.on_chat_message(text="／", sender="主人")
        self.plugin.on_chat_message(text="/2", sender="主人")
        after = len([line for line in raw_path.read_text(encoding="utf-8").splitlines() if line.strip()])
        self.assertEqual(before, after)

    def test_favorite_marks_follow_config(self):
        """符号可在插件配置里改；改完解析与显示都跟着换。"""

        self.config_payload["chronicle"]["favorite_prev_mark"] = "收"
        self.config_payload["chronicle"]["favorite_self_mark"] = "@"
        self._boot()
        self.plugin.on_chat_message(text="一起去散步吧", sender="主人")
        self.plugin.on_chat_message(text="好呀好呀喵！", sender="猫娘")

        self.plugin.on_chat_message(text="这句收", sender="主人")
        mem = asyncio.run(self.plugin.entry_memories())
        self.assertEqual(mem.value["count"], 1)
        self.assertEqual(mem.value["items"][0]["text"], "好呀好呀喵！")

        # 换过符号后默认的 / 与 * 不再触发收藏
        self.plugin.on_chat_message(text="这句不收了/", sender="主人")
        self.assertEqual(asyncio.run(self.plugin.entry_memories()).value["count"], 1)

        # 章节显示时也按自定义符号去掉口令
        asyncio.run(self.plugin._build_day(today(), use_llm=False, force=True))
        chapter = (self.data_root / "chapters" / f"{today()}.md").read_text(encoding="utf-8")
        self.assertIn("这句", chapter)
        self.assertNotIn("这句收", chapter)

    def test_build_all_and_status_reporting(self):
        self._boot()
        asyncio.run(self.plugin.entry_capture(text="第一天的话", role="user", speaker="主人"))
        # 造出另一天的记录，验证 build_all 会逐天处理并上报进度
        from chronicle.models import Turn  # type: ignore

        self.plugin.store.append_turns(
            [Turn(ts=self.now - 3 * 86400, text="三天前说的话", role="user", speaker="主人")]
        )
        result = asyncio.run(self.plugin.entry_build_all(with_diary=False, limit=0))
        # 失败原因放进断言消息：单天抛异常时 days 会少一天，看 failed 才知道是哪天、为什么
        self.assertGreaterEqual(result.value["days"], 2, result.value["failed"])
        self.assertEqual(result.value["failed"], [])
        self.assertTrue(self.plugin.status_reports)

    def test_finalize_writes_silently_without_notification(self):
        self._boot()
        from chronicle.models import Turn  # type: ignore

        yesterday = Turn(ts=self.now - 86400, text="昨天说的话", role="user", speaker="主人")
        self.plugin.store.append_turns([yesterday])
        built = asyncio.run(self.plugin._finalize_pending())
        self.assertEqual(built, [yesterday.day])
        # 章节改为按需生成：结算只补日记，不再预写章节文件
        self.assertFalse(self.plugin.store.has_chapter(yesterday.day))
        self.assertFalse(self.plugin.pushed)

        # 真要读章节时才现排并落盘
        chapter = asyncio.run(self.plugin.entry_read_chapter(date=yesterday.day))
        self.assertTrue(chapter.value["exists"])
        self.assertIn("昨天说的话", chapter.value["markdown"])
        self.assertTrue(self.plugin.store.has_chapter(yesterday.day))

        asyncio.run(self.plugin._finalize_pending())
        # 重复结算也不会推送提示
        self.assertFalse(self.plugin.pushed)

    def test_config_change_and_shutdown(self):
        self._boot()
        # 框架不传新旧配置：变更后由插件自行 dump 最新值
        self.ctx.config.payload["chronicle"].update(
            {"diary_engine": "local", "master_name": "阿岚"}
        )
        changed = asyncio.run(self.plugin.on_config_change())
        self.assertEqual(changed.value["status"], "config_updated")
        self.assertEqual(self.plugin.cfg.master_name, "阿岚")
        self.assertEqual(self.plugin.cfg.diary_engine, "local")
        self.plugin.on_chat_message(text="停机前的一句话", sender="主人")
        stop = asyncio.run(self.plugin.shutdown())
        self.assertEqual(stop.value["status"], "stopped")

    def test_screening_flow_and_auto_pause(self):
        self.config_payload["chronicle"]["screening_enabled"] = True
        self._boot()
        texts = [
            ("第一句话", "主人"),
            ("第二句话", "猫娘"),
            ("第三句话", "主人"),
            ("第四句话", "猫娘"),
            ("第五句话", "主人"),
        ]
        for text, sender in texts:
            self.plugin.on_chat_message(text=text, sender=sender)
        day = today()

        opened = asyncio.run(self.plugin.entry_screening_open(date=day))
        self.assertIsInstance(opened, PLUGIN_MODULE.Ok)
        self.assertEqual(opened.value["total"], 5)
        self.assertEqual(opened.value["session"]["cursor"], 0)
        self.assertFalse(opened.value["enabled"] is False)

        started = asyncio.run(
            self.plugin.entry_screening_control(
                date=day, action="resume", driver="big", who="master"
            )
        )
        self.assertEqual(started.value["session"]["status"], "playing")
        self.assertEqual(started.value["session"]["driver"], "big")

        advanced = asyncio.run(
            self.plugin.entry_screening_control(
                date=day, action="advance", count=1, auto=True, driver="big"
            )
        )
        self.assertEqual(advanced.value["session"]["cursor"], 1)

        # 别的窗口不能重复推进
        other = asyncio.run(
            self.plugin.entry_screening_control(
                date=day, action="advance", count=1, auto=True, driver="mini"
            )
        )
        self.assertTrue(other.value["ignored"])
        self.assertEqual(other.value["session"]["cursor"], 1)

        # 猫娘在聊天里开口 → 自动暂停
        self.plugin.on_chat_message(text="我想说句话", sender="猫娘")
        current = asyncio.run(self.plugin.entry_screening_state(date=day))
        self.assertEqual(current.value["session"]["status"], "paused")
        self.assertEqual(
            current.value["session"]["last_pause_reason"], "catgirl_spoke"
        )

        # 手记 + 停靠点
        noted = asyncio.run(
            self.plugin.entry_screening_comment(
                date=day, text="这一段我记得喵～", index=1, who="catgirl"
            )
        )
        self.assertEqual(noted.value["session"]["status"], "paused")
        self.assertEqual(noted.value["session"]["marks"][-1]["text"], "这一段我记得喵～")

        stopped = asyncio.run(
            self.plugin.entry_screening_control(
                date=day, action="pause", to=2, stop_at=2, note="先看到这里"
            )
        )
        self.assertEqual(stopped.value["session"]["stop_at"], 2)
        self.assertEqual(stopped.value["session"]["cursor"], 2)

        resumed = asyncio.run(
            self.plugin.entry_screening_control(
                date=day, action="resume", driver="big"
            )
        )
        self.assertEqual(resumed.value["session"]["stop_at"], 0)
        self.assertEqual(resumed.value["session"]["status"], "playing")

        watched = asyncio.run(
            self.plugin.entry_screening_control(
                date=day,
                action="advance",
                count=2,
                mode="line",
                auto=False,
                driver="",
                who="catgirl",
            )
        )
        self.assertEqual(watched.value["session"]["cursor"], 4)
        self.assertEqual(watched.value["session"]["cat_cursor"], 4)

        invited = asyncio.run(self.plugin.entry_screening_invite(date=day))
        self.assertTrue(invited.value["invited"])
        self.assertEqual(invited.value["session"]["status"], "paused")
        self.assertTrue(self.plugin.pushed)

        # 关闭功能后入口立刻静默：不再读写放映状态
        self.ctx.config.payload["chronicle"]["screening_enabled"] = False
        self.plugin._apply_config(self.ctx.config.payload)
        self.plugin._screening_active_day = ""
        disabled = asyncio.run(self.plugin.entry_screening_open(date=day))
        self.assertIsInstance(disabled, PLUGIN_MODULE.Ok)
        self.assertFalse(disabled.value["enabled"])
        self.assertIsInstance(
            asyncio.run(self.plugin.entry_screening_control(date=day, action="resume")),
            PLUGIN_MODULE.Err,
        )

    def test_catalog_is_silent_until_enabled_and_send_defaults_to_read(self):
        self._boot()
        self.assertFalse(self.plugin.cfg.catalog_enabled)
        self.assertIsNone(self.plugin._catalog_host)
        # Tk 在独立子进程里画窗口：插件进程不开窗就不加载 tkinter
        self.assertFalse(
            any(name == "tkinter" or name.startswith("tkinter.") for name in sys.modules)
        )
        disabled = asyncio.run(self.plugin.tool_catalog_open(query=""))
        self.assertFalse(disabled["opened"])
        self.assertEqual(disabled["reason"], "catalog_disabled")

        for text, sender in (("第一句话", "主人"), ("第二句话", "猫娘"), ("第三句话", "主人")):
            self.plugin.on_chat_message(text=text, sender=sender)
        day = today()
        rows = self.plugin.catalog_day(day)
        self.assertEqual(len(rows), 3)
        self.assertEqual(rows[1]["text"], "第二句话")
        self.assertTrue(any(item["date"] == day for item in self.plugin.catalog_days(10)))
        hits = self.plugin.catalog_search("第二句", 10)
        self.assertTrue(any(item.get("text") == "第二句话" for item in hits))
        only_cat = self.plugin.catalog_search("第", 10, speaker="assistant")
        self.assertTrue(all(item.get("role") == "assistant" for item in only_cat))
        scene = self.plugin.catalog_scene(day, 2)
        self.assertTrue(scene)
        self.assertGreaterEqual(len(scene), 3)

        self.ctx.config.payload["chronicle"]["catalog_enabled"] = True
        self.plugin._apply_config(self.ctx.config.payload)
        self.assertTrue(self.plugin.cfg.catalog_enabled)
        self.assertEqual(
            self.plugin._catalog_command_query(
                [types.SimpleNamespace(role="user", text="#拾光 雨天")]
            ),
            "雨天",
        )
        self.assertIsNone(
            self.plugin._catalog_command_query(
                [types.SimpleNamespace(role="assistant", text="#拾光")]
            )
        )

        sent = self.plugin.catalog_send_text(
            "【拾光 · 回忆片段】\n2026-11-03 18:22 主人：今天好累。", respond=False
        )
        self.assertTrue(sent["ok"])
        self.assertEqual(self.plugin.pushed[-1]["visibility"], ["chat"])
        self.assertEqual(self.plugin.pushed[-1]["ai_behavior"], "read")
        self.assertIn("不会打断", sent["message"])
        history = self.plugin.catalog_get_history(5)
        self.assertTrue(history)
        self.assertIn("今天好累", history[-1]["text"])

    def test_catalog_opens_from_natural_phrase(self):
        """说「打开拾光」也能开窗（不只有 #拾光）；长句里提到拾光不误触。"""

        self._boot()
        self.ctx.config.payload["chronicle"]["catalog_enabled"] = True
        self.plugin._apply_config(self.ctx.config.payload)
        calls: list[str] = []
        self.plugin._open_catalog_async = lambda query: calls.append(query)

        result = self.plugin.on_chat_message(text="打开拾光", sender="主人")
        self.assertTrue(result.value.get("catalog", {}).get("requested"))
        deadline = time.time() + 2
        while not calls and time.time() < deadline:
            time.sleep(0.05)
        self.assertEqual(calls, [""], "「打开拾光」应该按空搜索词开窗")

        quiet = self.plugin.on_chat_message(
            text="我们今天聊了拾光这个功能还挺好用的我觉得还行", sender="主人"
        )
        self.assertNotIn("catalog", quiet.value)

    def test_screening_review_and_scene_cover(self):
        self.config_payload["chronicle"]["screening_enabled"] = True
        self._boot()
        for text, sender in (
            ("第一句话", "主人"),
            ("第二句话", "猫娘"),
            ("第三句话", "主人"),
            ("第四句话", "猫娘"),
            ("第五句话", "主人"),
        ):
            self.plugin.on_chat_message(text=text, sender=sender)
        day = today()

        # 放一张最小 PNG 进当天图集，作为可选封面
        image_dir = self.data_root / "static_ui" / "images" / day
        image_dir.mkdir(parents=True, exist_ok=True)
        (image_dir / "cover.png").write_bytes(
            base64.b64decode(
                "iVBORw0KGgoAAAANSUhEUgAAAAEAAAABCAQAAAC1HAwCAAAAC0lEQVR42mP8"
                "/x8AAwMCAO+ip1sAAAAASUVORK5CYII="
            )
        )

        asyncio.run(self.plugin.entry_screening_open(date=day))
        asyncio.run(
            self.plugin.entry_screening_control(
                date=day, action="resume", driver="big"
            )
        )
        advanced = asyncio.run(
            self.plugin.entry_screening_control(
                date=day, action="advance", count=3, mode="line"
            )
        )
        self.assertEqual(advanced.value["session"]["cursor"], 3)

        selected = asyncio.run(
            self.plugin.entry_screening_set_cover(
                date=day, scene_no=1, filename="cover.png"
            )
        )
        self.assertEqual(selected.value["cover"]["filename"], "cover.png")
        self.assertTrue(selected.value["cover"]["manual"])

        cleared = asyncio.run(
            self.plugin.entry_screening_set_cover(date=day, scene_no=1, filename="")
        )
        self.assertFalse(cleared.value["cover"]["manual"])
        self.assertEqual(cleared.value["cover"]["filename"], "cover.png")

        self.assertIsInstance(
            asyncio.run(
                self.plugin.entry_screening_set_cover(
                    date=day, scene_no=1, filename="not-exist.png"
                )
            ),
            PLUGIN_MODULE.Err,
        )

        first = asyncio.run(self.plugin.entry_screening_reflection(date=day))
        self.assertIsInstance(first, PLUGIN_MODULE.Ok)
        review = first.value["review"]
        self.assertEqual(review["source"], "local")
        self.assertIn("放映厅", review["text"])
        self.assertEqual(first.value["session"]["status"], "paused")
        self.assertEqual(len(first.value["session"]["reviews"]), 1)
        self.assertTrue(
            (self.data_root / "screenings" / "reviews" / f"{day}.md").is_file()
        )

        again = asyncio.run(
            self.plugin.entry_screening_reflection(date=day, regenerate=True)
        )
        self.assertIsInstance(again, PLUGIN_MODULE.Ok)
        self.assertEqual(len(again.value["session"]["reviews"]), 2)


    # ── 日包：一次素材，多任务共用（缓存命中）───────────────────────

    def test_day_pack_shares_one_material_and_runs_in_order(self):
        self._boot()
        from chronicle.models import Turn  # type: ignore

        yesterday = Turn(ts=self.now - 86400, text="昨天买了小鱼干", role="user", speaker="主人")
        self.plugin.store.append_turns([yesterday])
        day = yesterday.day
        PLUGIN_MODULE.memo_mod.write(
            self.plugin.store, day, "- 主人说昨天买了小鱼干\n- 主人说昨天买了小鱼干"
        )

        seen: list[tuple[str, str]] = []

        async def fake_retry(endpoint, prompt, *, attempts=3, timeout=60.0, temperature=0.4,
                             logger=None, retry_delay=1.0, system=None, meta=None,
                             max_tokens=None, pacer=None):
            # 记下整段 prompt；任务尾巴在最后
            seen.append((prompt, prompt.rsplit("\n", 1)[-1]))
            if meta is not None:
                meta.update({"prompt_tokens": 1000, "cached_tokens": 900 if len(seen) > 1 else 0})
            if "章节标题" in prompt:
                return "小鱼干之夜", "", 1
            if "备忘录里有几组意思重复的句子" in prompt:
                # 本地已把两行重复聚成一簇，模型只需给一簇一句
                return "1. 主人说昨天买了小鱼干", "", 1
            if "记忆卡" in prompt:
                return "无", "", 1
            if "先不要写日记" in prompt:
                return "1. 下午买鱼\n2. 晚上吃鱼\n3. 夜里聊天", "", 1
            return f"第{len(seen)}段正文", "", 1

        async def fake_single(endpoint, prompt, *, timeout=60.0, temperature=0.4,
                              logger=None, system=None, meta=None):
            return "", "should_not_reach"

        self.plugin.llm_endpoint = PLUGIN_MODULE.llm_mod.LlmEndpoint(
            base_url="http://stub", model="stub-model"
        )
        with mock.patch.object(PLUGIN_MODULE, "_in_finalize_window", lambda now=None: True), \
                mock.patch.object(self.plugin, "_refresh_llm", lambda: None), \
                mock.patch.object(
                    self.plugin,
                    "_ensure_model_alive",
                    mock.AsyncMock(return_value=(True, "")),
                ), \
                mock.patch.object(PLUGIN_MODULE.llm_mod, "achat_completion_with_retry", fake_retry), \
                mock.patch.object(PLUGIN_MODULE.llm_mod, "achat_completion", fake_single):
            result = asyncio.run(self.plugin._run_day_pack(day))

        self.assertEqual(result["status"], "done")
        # 标题 / 备忘录 / 记忆卡 / 日记 全部走完
        self.assertEqual(result["tasks"]["title"], "ok")
        self.assertEqual(result["tasks"]["memo"], "ok:changed")
        self.assertEqual(result["tasks"]["diary"], "ok")
        # 默认素材选择=使用备忘录：整理只看备忘录（不挂对话素材），之后标题/卡片/日记
        # 整天共用同一份「整理后的备忘录」素材前缀；对话原话素材不落盘、不混用
        material_path = self.data_root / "material" / f"{day}.txt"
        self.assertFalse(material_path.exists(), "备忘录路线不该再生成对话素材包")
        memo_pack = seen[1][0].rsplit("\n", 1)[0]
        self.assertIn("【素材包 v2·备忘录】", memo_pack)
        self.assertNotIn("【当天对话原话", memo_pack)
        for prompt, _ in seen[1:]:
            self.assertTrue(
                prompt.startswith(memo_pack), "标题/卡片/日记应共用同一份备忘录素材前缀"
            )
        # 只把重复的几簇交给模型合并（其余条目原样保留、不进 prompt）
        self.assertIn("备忘录里有几组意思重复的句子", seen[0][0])
        self.assertNotIn("【当天对话原话", seen[0][0], "整理备忘录不该带对话素材")
        # 日记已写，且调用顺序是 备忘录整理 → 标题 → 卡片 → 骨架 → 分段
        self.assertTrue(self.plugin.store.has_diary(day))
        self.assertEqual(len(seen), 7)  # 备忘录 + 标题 + 卡片 + 骨架 + 3 段日记
        self.assertIn("章节标题", seen[1][0])
        self.assertIn("记忆卡", seen[2][0])
        self.assertIn("先不要写日记", seen[3][0])
        # 记账文件留下了缓存命中量
        ledger = (self.data_root / "llm_calls.jsonl").read_text(encoding="utf-8").splitlines()
        self.assertGreaterEqual(len(ledger), 4)
        self.assertIn("cached_tokens", ledger[0])


    def test_day_pack_transcript_branch_archives_old_records_and_uses_dialogue(self):
        """素材选择=使用对话：原记录藏进隐藏区、用对话重构备忘录，标题/卡片/日记只用对话素材。"""
        self._boot()
        from chronicle.models import Turn  # type: ignore

        yesterday = Turn(ts=self.now - 86400, text="昨天在营地烤了小鱼", role="user", speaker="主人")
        self.plugin.store.append_turns([yesterday])
        day = yesterday.day
        old_records = "- 14:30 主人烤了小鱼"
        PLUGIN_MODULE.memo_mod.write(
            self.plugin.store,
            day,
            PLUGIN_MODULE.memo_mod.compose("前一天的事。", old_records),
        )
        self.plugin.cfg.diary_source = "transcript"

        seen: list[str] = []

        async def fake_retry(endpoint, prompt, *, attempts=3, timeout=60.0, temperature=0.4,
                             logger=None, retry_delay=1.0, system=None, meta=None,
                             max_tokens=None, pacer=None):
            seen.append(prompt)
            if "新增的这几段对话" in prompt:
                return "- 14:05 主人和猫娘在营地烤小鱼", "", 1
            if "任务：整理" in prompt:
                return "- 14:05 主人和猫娘在营地烤小鱼", "", 1
            if "章节标题" in prompt:
                return "烤小鱼的长夜", "", 1
            if "记忆卡" in prompt:
                return "无", "", 1
            if "先不要写日记" in prompt:
                return "1. 烤鱼\n2. 聊天\n3. 睡觉", "", 1
            return f"第{len(seen)}段正文", "", 1

        self.plugin.llm_endpoint = PLUGIN_MODULE.llm_mod.LlmEndpoint(
            base_url="http://stub", model="stub-model"
        )
        with mock.patch.object(PLUGIN_MODULE, "_in_finalize_window", lambda now=None: True), \
                mock.patch.object(self.plugin, "_refresh_llm", lambda: None), \
                mock.patch.object(
                    self.plugin,
                    "_ensure_model_alive",
                    mock.AsyncMock(return_value=(True, "")),
                ), \
                mock.patch.object(PLUGIN_MODULE.llm_mod, "achat_completion_with_retry", fake_retry):
            result = asyncio.run(self.plugin._run_day_pack(day))

        self.assertEqual(result["branch"], "transcript")
        self.assertEqual(result["tasks"]["memo_rebuild"], "ok")
        visible = PLUGIN_MODULE.memo_mod.read(self.plugin.store, day)
        self.assertIn("营地烤小鱼", visible)
        self.assertNotIn("主人烤了小鱼", visible, "旧的当天记录不该还留在可见区")
        archived = PLUGIN_MODULE.memo_mod.read_archived(self.plugin.store, day)
        self.assertIn("主人烤了小鱼", archived, "原记录应留在同文件的隐藏存档里")
        material_path = self.data_root / "material" / f"{day}.txt"
        self.assertTrue(material_path.is_file(), "对话路线素材包应落盘")
        material_text = material_path.read_text(encoding="utf-8")
        # 重构备忘录不挂素材；对话分支不再重复整理备忘录；标题、卡片、日记都只用对话素材包
        self.assertIn("新增的这几段对话", seen[0])
        self.assertFalse(any("任务：整理" in prompt for prompt in seen), "对话分支不该再整理一遍备忘录")
        for prompt in seen[1:]:
            self.assertTrue(prompt.startswith(material_text), "对话路线应共用对话原话素材")
            self.assertNotIn("【当天备忘录", prompt)
        # 界面读到的可见备忘录仍是正常结构，且不带隐藏存档标记
        self.assertNotIn(PLUGIN_MODULE.memo_mod.HIDDEN_HEAD, visible)

    def test_day_branch_material_follows_diary_source(self):
        self._boot()
        from chronicle.models import Turn  # type: ignore

        turn = Turn(ts=self.now - 86400, text="昨天一起烤了小鱼", role="user", speaker="主人")
        self.plugin.store.append_turns([turn])
        day = turn.day
        PLUGIN_MODULE.memo_mod.write(
            self.plugin.store,
            day,
            PLUGIN_MODULE.memo_mod.compose("前一天的事。", "- 晚上一起烤了小鱼"),
        )

        self.plugin.cfg.diary_source = "memor"
        memo_pack = self.plugin._day_branch_material(day)
        self.assertTrue(memo_pack.startswith("【素材包 v2·备忘录】"))
        self.assertNotIn("【当天对话原话", memo_pack)

        self.plugin.cfg.diary_source = "transcript"
        conv_pack = self.plugin._day_branch_material(day)
        self.assertTrue(conv_pack.startswith("【素材包 v2·对话原话】"))
        self.assertNotIn("【当天备忘录", conv_pack)

    def test_memo_branch_falls_back_when_memo_too_short(self):
        self._boot()
        from chronicle.models import Turn  # type: ignore

        base = self.now - 86400
        turns = [
            Turn(
                ts=base + i,
                text=f"聊天 {i}",
                role="user" if i % 2 == 0 else "assistant",
                speaker="主人" if i % 2 == 0 else "猫娘",
            )
            for i in range(60)
        ]
        self.plugin.store.append_turns(turns)
        day = turns[0].day
        PLUGIN_MODULE.memo_mod.write(
            self.plugin.store, day, PLUGIN_MODULE.memo_mod.compose("前情", "- 一起烤鱼")
        )
        self.plugin.cfg.diary_source = "memor"

        branch, reason = self.plugin._memo_branch_decision(day)
        self.assertEqual(branch, "transcript")
        self.assertTrue(reason.startswith("memo_too_short"), reason)
        self.assertTrue(
            self.plugin._day_branch_material(day).startswith("【素材包 v2·对话原话】")
        )

    def test_memo_branch_uses_memo_when_long_enough(self):
        self._boot()
        from chronicle.models import Turn  # type: ignore

        base = self.now - 86400
        turns = [
            Turn(
                ts=base + i,
                text=f"聊天 {i}",
                role="user" if i % 2 == 0 else "assistant",
                speaker="主人" if i % 2 == 0 else "猫娘",
            )
            for i in range(60)
        ]
        self.plugin.store.append_turns(turns)
        day = turns[0].day
        PLUGIN_MODULE.memo_mod.write(
            self.plugin.store,
            day,
            PLUGIN_MODULE.memo_mod.compose(
                "前情", "- " + "一起烤鱼，火很小，鱼烤得很香。" * 20
            ),
        )
        self.plugin.cfg.diary_source = "memor"

        branch, reason = self.plugin._memo_branch_decision(day)
        self.assertEqual(branch, "memor", reason)
        self.assertTrue(
            self.plugin._day_branch_material(day).startswith("【素材包 v2·备忘录】")
        )

    def test_legacy_material_pack_rebuilt_for_transcript_without_overwrite(self):
        self._boot()
        from chronicle.models import Turn  # type: ignore

        turn = Turn(ts=self.now - 86400, text="昨天一起烤了小鱼", role="user", speaker="主人")
        self.plugin.store.append_turns([turn])
        day = turn.day
        path = self.data_root / "material" / f"{day}.txt"
        path.parent.mkdir(parents=True, exist_ok=True)
        legacy = (
            "【素材包 v1】\n"
            f"【日期】{day}\n"
            "【当天备忘录（线索，可能有重复）】\n旧备忘不该进对话分支\n"
            "【当天对话原话（事实来源，按时间顺序）】\n"
        )
        path.write_text(legacy, encoding="utf-8")

        self.plugin.cfg.diary_source = "transcript"
        material = self.plugin._day_branch_material(day)
        self.assertTrue(material.startswith("【素材包 v2·对话原话】"))
        self.assertNotIn("旧备忘不该进对话分支", material)
        self.assertEqual(path.read_text(encoding="utf-8"), legacy, "旧素材文件不应被覆盖")

    def test_backfill_catches_up_missed_days_in_window(self):
        self._boot()
        from chronicle.models import Turn  # type: ignore

        # 三天历史缺口：有原话、有备忘录，没日记也没整理过
        days = []
        for offset in (10, 9, 8):
            turn = Turn(ts=self.now - offset * 86400, text=f"第{offset}天的话", role="user", speaker="主人")
            self.plugin.store.append_turns([turn])
            PLUGIN_MODULE.memo_mod.write(self.plugin.store, turn.day, "- 一句备忘")
            days.append(turn.day)
        days.sort()

        async def fake_pack(day=None, **kwargs):
            self.plugin.store.write_diary(day, f"# {day}\n")
            PLUGIN_MODULE.memo_mod.write_tidy_mark(self.plugin.store, day, "now")
            return {"day": day, "status": "done", "tasks": {"diary": "ok"}}

        with mock.patch.object(self.plugin, "_run_day_pack", fake_pack), mock.patch.object(
            PLUGIN_MODULE, "_in_finalize_window", lambda now=None: True
        ):
            # 自动补漏关掉 → idle
            state = self.plugin.store.load_state()
            job = self.plugin._load_backfill(state)
            job["auto"] = False
            self.plugin._save_backfill(state, job)
            self.assertEqual(asyncio.run(self.plugin._backfill_step())["status"], "idle")

            # 打开自动、水位清空：一个窗口把漏掉的 3 天一起补完
            state = self.plugin.store.load_state()
            job = self.plugin._load_backfill(state)
            job.update({"auto": True, "last_check_ts": 0.0, "last_check_day": days[0]})
            self.plugin._save_backfill(state, job)

            first = asyncio.run(self.plugin._backfill_step())
            self.assertEqual(first["status"], "finished")
            self.assertEqual(len(first["done"]), 3)
            for day in days:
                self.assertTrue(self.plugin.store.has_diary(day))

            state = self.plugin.store.load_state()
            job = self.plugin._load_backfill(state)
            self.assertTrue(job.get("runs"), "补漏要留下运行记录")
            self.assertGreater(float(job.get("last_check_ts") or 0), 0)
            self.assertFalse(job.get("catching_up"))

            # 5 天周期内不再重复跑
            self.assertEqual(asyncio.run(self.plugin._backfill_step())["status"], "idle")

    def test_backfill_retry_does_not_consume_daily_quota(self):
        self._boot()
        from chronicle.models import Turn  # type: ignore

        turn = Turn(ts=self.now - 10 * 86400, text="一天的话", role="user", speaker="主人")
        self.plugin.store.append_turns([turn])
        PLUGIN_MODULE.memo_mod.write(self.plugin.store, turn.day, "- 一句备忘")

        async def fake_pack(day=None, **kwargs):
            return {"day": day, "status": "failed", "tasks": {"memo": "failed:timeout"}}

        with mock.patch.object(self.plugin, "_run_day_pack", fake_pack), mock.patch.object(
            PLUGIN_MODULE, "_in_finalize_window", lambda now=None: True
        ):
            state = self.plugin.store.load_state()
            job = self.plugin._load_backfill(state)
            job.update({"auto": True, "last_check_ts": 0.0, "last_check_day": turn.day})
            self.plugin._save_backfill(state, job)

            first = asyncio.run(self.plugin._backfill_step())
            self.assertEqual(first["status"], "continue")
            self.assertEqual(first["failed"], [turn.day])
            self.assertFalse(self.plugin.store.has_diary(turn.day))

            # 连续失败到上限后放弃这一天，周期收尾
            asyncio.run(self.plugin._backfill_step())
            last = asyncio.run(self.plugin._backfill_step())
            self.assertEqual(last["status"], "finished")
            state = self.plugin.store.load_state()
            job = self.plugin._load_backfill(state)
            self.assertGreaterEqual(int(job["gave_up"].get(turn.day) or 0), 3)

    def test_push_to_catgirl_carries_target_lanlan(self):
        self._boot()
        self.plugin.cfg.catgirl_name = "黄豆粉"
        self.plugin.ctx._current_lanlan = "黄豆粉"

        self.assertTrue(self.plugin._push_to_catgirl("该记日记了"))
        call = self.plugin.pushed[-1]
        self.assertEqual(call.get("target_lanlan"), "黄豆粉")
        self.assertEqual(call.get("visibility"), [])

    def test_push_message_compat_falls_back_when_host_rejects_target(self):
        self._boot()
        self.plugin.cfg.catgirl_name = "黄豆粉"
        seen: dict = {}

        def strict(**kwargs):
            if "target_lanlan" in kwargs:
                raise TypeError("unexpected keyword argument 'target_lanlan'")
            seen.update(kwargs)
            return {"submitted": True}

        with mock.patch.object(self.plugin, "push_message", strict):
            ok = self.plugin._push_to_catgirl("该记日记了")

        self.assertTrue(ok)
        self.assertNotIn("target_lanlan", seen)
        self.assertEqual(seen.get("source"), "neko_daily_chronicle")

    def test_spirit_name_config_and_tool_description_sync(self):
        self._boot()
        self.assertEqual(self.plugin._spirit_name(), "叙白")
        # 模拟宿主里已注册的 chronicle 工具元信息
        self.plugin._llm_tools = {"chronicle": {"name": "chronicle", "description": "旧描述"}}
        notified = []
        self.plugin._notify_llm_tool_registered = notified.append
        self.ctx.config.payload["chronicle"]["spirit_name"] = "小抄"
        self.plugin._apply_config(self.ctx.config.payload)
        self.assertEqual(self.plugin.cfg.spirit_name, "小抄")
        self.assertTrue(notified)
        self.assertIn("小抄是主人送你的小精灵", notified[-1]["description"])
        self.assertNotIn("叙白", notified[-1]["description"])
        # 配置里的名字会写进说话前缀、点名触发
        pushed = self.plugin.on_chat_message(text="小抄，你在吗", sender="主人")
        self.assertTrue(pushed.value.get("xubai") or pushed.value.get("hinted") or self.plugin.pushed)
        self.assertRegex(self.plugin.pushed[-1]["parts"][0]["text"], r"^小抄（[^）]+）")
        # 名字太长/非法回落默认
        self.ctx.config.payload["chronicle"]["spirit_name"] = "   "
        self.plugin._apply_config(self.ctx.config.payload)
        self.assertEqual(self.plugin._spirit_name(), "叙白")

    def test_memory_card_seq_and_fuzzy_call(self):
        self._boot()
        asyncio.run(
            self.plugin.entry_cards_save(
                card={
                    "date": "2026-10-09",
                    "title": "第一次一起看油菜花",
                    "summary": "在城郊油菜花田拍照沾了花粉",
                }
            )
        )
        asyncio.run(
            self.plugin.entry_cards_save(
                card={
                    "date": "2026-10-12",
                    "title": "雨夜一起吃烧鹅",
                    "summary": "晚饭在巷口烧鹅店躲雨",
                }
            )
        )
        listed = asyncio.run(self.plugin.entry_cards_list())
        seqs = sorted(card["seq"] for card in listed.value["cards"])
        self.assertEqual(seqs, [1, 2])

        # 聊天口令：序号
        result = self.plugin.on_chat_message(text="叙白 记忆卡 1", sender="主人")
        self.assertTrue(result.value["memory_card"]["found"])
        self.assertEqual(result.value["memory_card"]["seq"], 1)
        self.assertIn("记忆卡 #1", self.plugin.pushed[-1]["parts"][0]["text"])
        self.assertIn("油菜花", self.plugin.pushed[-1]["parts"][0]["text"])
        # 聊天口令：模糊名称
        result2 = self.plugin.on_chat_message(text="叙白 记忆卡 烧鹅", sender="主人")
        self.assertTrue(result2.value["memory_card"]["found"])
        self.assertEqual(result2.value["memory_card"]["seq"], 2)
        # 没找到也不报错
        result3 = self.plugin.on_chat_message(text="叙白 记忆卡 量子物理", sender="主人")
        self.assertFalse(result3.value["memory_card"]["found"])
        self.assertEqual(result3.value["memory_card"]["reason"], "no_match")
        # 工具 action=memory_card 也支持序号/名称
        by_seq = asyncio.run(self.plugin.tool_memory_card(index=1))
        self.assertTrue(by_seq["found"])
        self.assertEqual(by_seq["seq"], 1)
        by_name = asyncio.run(self.plugin.tool_chronicle(action="memory_card", text="油菜花田"))
        self.assertTrue(by_name["found"])
        self.assertEqual(by_name["seq"], 1)
        # 审计记录里带上了查询词与结果摘要
        audit = asyncio.run(self.plugin.entry_tool_calls(day=today(), limit=30))
        rows = audit.value["items"]
        look_rows = [row for row in rows if row.get("entry") == "memory_card"]
        self.assertTrue(look_rows)
        self.assertEqual(look_rows[0]["args"].get("query"), "油菜花田")
        self.assertTrue(look_rows[0]["result"].get("found"))
        self.assertEqual(look_rows[0]["result"].get("seq"), 1)


if __name__ == "__main__":
    unittest.main(verbosity=2)
