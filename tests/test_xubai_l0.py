"""叙白 L0 直出与说话人归一化的单元测试（需求结论见 KNOWLEDGE.md §3 / §9）。"""

from __future__ import annotations

import asyncio
import base64
import json
import os
import re
import shutil
import time
import unittest
from unittest import mock

from chronicle import wishes as wishes_mod
from chronicle.models import Turn, visible_turns
from tests.test_entry_smoke import (
    PLUGIN_MODULE,
    _FakeBus,
    _FakeCtx,
    latest_past_day,
    latest_past_month_day,
    make_temp_dir,
    today,
)

# 「10月10日」这类说法由 `_normalize_day_text` 补全：今年的还没到就落到去年那次，
# 所以样例日期跟着"最近一次的 10 月 10 日"走，跨年也不会和解析结果对不上。
DAY = latest_past_day(10, 10)


def _ts(day: str, hhmm: str = "12:00") -> float:
    return time.mktime(time.strptime(f"{day} {hhmm}", "%Y-%m-%d %H:%M"))


class XubaiL0Tests(unittest.TestCase):
    def setUp(self):
        self.user_root = make_temp_dir()
        self.data_root = self.user_root / "plugins" / "neko_daily_chronicle" / "data"
        self.data_root.mkdir(parents=True)
        self.now = time.time()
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
                "master_name": "哥哥",
                "catgirl_name": "黄豆粉",
                "spirit_name": "叙白",
            }
        }
        self.ctx = _FakeCtx(self.data_root, self.config_payload)
        self.plugin = PLUGIN_MODULE.NekoDailyChroniclePlugin(self.ctx)

    def tearDown(self):
        shutil.rmtree(self.user_root, ignore_errors=True)

    def _boot(self):
        async def _run():
            result = await self.plugin.startup()
            if self.plugin._startup_task is not None:
                await self.plugin._startup_task
            return result

        return asyncio.run(_run())

    def _seed_day(self):
        turns = [
            Turn(ts=_ts(DAY, "10:00"), text="早安，今天去公园", role="user", speaker=""),
            Turn(ts=_ts(DAY, "10:01"), text="好呀，我们去看油菜花", role="assistant", speaker=""),
            Turn(ts=_ts(DAY, "10:02"), text="亲亲我的小宝贝", role="user", speaker=""),
        ]
        self.plugin.store.append_turns(turns)
        self.plugin._turns_cache.clear()

    def _last_text(self) -> str:
        return self.plugin.pushed[-1]["parts"][0]["text"]

    # 1. 「10月10日第13条」→ L0 直接给原文，不调工具
    def test_route_chat_turn_exact_reference(self):
        self._boot()
        self._seed_day()
        turn = Turn(ts=self.now, text="10月10日第2条", role="user", speaker="")
        result = self.plugin._route_chat_turn([turn])
        self.assertTrue(result["turn_reference"]["found"])
        body = self._last_text()
        self.assertRegex(body, r"^叙白（[^）]{1,12}）")
        self.assertIn("黄豆粉那天说过：「好呀，我们去看油菜花」", body)
        self.assertNotIn("主人", body)
        self.assertNotIn("宿主", body)
        # 这一轮没有产生 llm 工具调用
        audit = self.data_root / "tool_calls" / f"{today()}.jsonl"
        if audit.exists():
            rows = [json.loads(x) for x in audit.read_text(encoding="utf-8").splitlines() if x.strip()]
            self.assertFalse([r for r in rows if r.get("source") == "llm"])

    # 号/日被省掉的写法（「叙白10月30 第156条 念给她听」）也要取到那一天，
    # 不能因为日期解析失败退回今天、念出今天的同号条目
    def test_exact_reference_without_day_suffix(self):
        self._boot()
        self._seed_day()
        if today() != DAY:
            self.plugin.store.append_turns(
                [
                    Turn(ts=self.now - 60, text="今天的第一条", role="user", speaker=""),
                    Turn(ts=self.now, text="今天的第二条", role="assistant", speaker=""),
                ]
            )
            self.plugin._turns_cache.clear()
        turn = Turn(ts=self.now, text="那叙白10月10 第2条 念给她听", role="user", speaker="")
        result = self.plugin._route_chat_turn([turn])
        self.assertEqual(result["turn_reference"]["day"], DAY)
        self.assertIn("好呀，我们去看油菜花", self._last_text())
        self.assertNotIn("今天的第二条", self._last_text())

    # 1.5 心愿单：猫娘能自己读回来（read_wish），不必等叙白递送
    def test_tool_read_wish_lists_items(self):
        self._boot()
        wishes_mod.write(self.plugin.store, "想去海边玩")
        wishes_mod.write(self.plugin.store, "想要一个秋千", author="master")
        result = asyncio.run(self.plugin.tool_read_wish())
        self.assertTrue(result["found"])
        self.assertIn("想去海边玩", result["spoken"])
        self.assertIn("想要一个秋千", result["spoken"])
        hit = asyncio.run(self.plugin.tool_read_wish(text="海边"))
        self.assertEqual(hit["count"], 1)
        self.assertIn("想去海边玩", hit["spoken"])
        self.assertNotIn("想要一个秋千", hit["spoken"])

    # 2. 「你想起10月10日第13条」→ 无【叙白】前缀、不含叙白
    def test_remember_cue_no_prefix(self):
        self._boot()
        self._seed_day()
        turn = Turn(ts=self.now, text="你想起10月10日第2条的事", role="user", speaker="")
        result = self.plugin._route_chat_turn([turn])
        self.assertTrue(result["remember"]["found"])
        body = self._last_text()
        self.assertFalse(body.startswith("叙白"))
        self.assertNotIn("叙白", body)
        self.assertIn(f"你忽然想起 {DAY}", body)
        self.assertIn("好呀，我们去看油菜花", body)

    # T3 无序号：取标题/日记或当天最像被记住的一条
    def test_remember_cue_day_only(self):
        self._boot()
        self._seed_day()
        from chronicle import memo as memo_mod

        memo_mod.write_title(self.plugin.store, DAY, "公园与油菜花")
        turn = Turn(ts=self.now, text="你想起10月10日", role="user", speaker="")
        result = self.plugin._route_chat_turn([turn])
        self.assertTrue(result["remember"]["found"])
        body = self._last_text()
        self.assertNotIn("叙白", body)
        self.assertIn("公园与油菜花", body)
        self.assertIn("当时你说", body)

    # 3. 说话人归一
    def test_display_speaker_normalization(self):
        self.assertEqual(
            Turn(ts=1, text="a", role="user", speaker="human").display_speaker(
                master_name="哥哥", catgirl_name="黄豆粉"
            ),
            "哥哥",
        )
        self.assertEqual(
            Turn(ts=1, text="a", role="assistant", speaker="ai").display_speaker(
                master_name="哥哥", catgirl_name="黄豆粉"
            ),
            "黄豆粉",
        )
        self.assertEqual(
            Turn(ts=1, text="a", role="user", speaker="").display_speaker(
                master_name="哥哥", catgirl_name="黄豆粉"
            ),
            "哥哥",
        )
        # 记录里本来就是自定义名字：原样保留
        self.assertEqual(
            Turn(ts=1, text="a", role="user", speaker="阿白").display_speaker(
                master_name="哥哥", catgirl_name="黄豆粉"
            ),
            "阿白",
        )
        system_turn = Turn(ts=1, text="环境提示", role="system", speaker="")
        self.assertEqual(visible_turns([system_turn]), [])

    # 4. 害羞埋怨
    def test_shy_line_only_for_shy_record(self):
        self._boot()
        self._seed_day()
        self.plugin._route_chat_turn([Turn(ts=self.now, text="10月10日第3条", role="user")])
        shy_body = self._last_text()
        last_line = shy_body.splitlines()[-1]
        self.assertIn(last_line, PLUGIN_MODULE.voice_mod.SHY_LINES)
        self.assertIn("亲亲", shy_body)

        # 普通记录不加埋怨
        self.plugin._route_chat_turn([Turn(ts=self.now + 1, text="10月10日第1条", role="user")])
        plain_body = self._last_text()
        self.assertNotIn(plain_body.splitlines()[-1], PLUGIN_MODULE.voice_mod.SHY_LINES)
        self.assertIn("那天说过：「早安，今天去公园」", plain_body)

    # 5. 轮询去重：同一轮次喂两次只注入一次
    def test_polling_dedupe_same_turn(self):
        self._boot()
        self._seed_day()
        ts = time.time() + 5
        self.ctx.bus = _FakeBus(
            memory_records=[
                {"type": "user_message", "content": "10月10日第2条", "timestamp": ts, "source": "main_logic.core"},
            ],
            conversation_records=[],
        )
        before = len(self.plugin.pushed)
        first = asyncio.run(self.plugin._harvest_from_bus())
        self.assertEqual(first["routed_user"], 1)
        self.assertEqual(len(self.plugin.pushed), before + 1)
        # 第二次轮询：同一轮次不应再注入
        second = asyncio.run(self.plugin._harvest_from_bus())
        self.assertEqual(second["routed_user"], 0)
        self.assertEqual(len(self.plugin.pushed), before + 1)
        # 即使时间水位被回拨（模拟 @message 与轮询双通道），指纹去重仍然生效
        # （水位按角色档案各一份：这里把当前档案的水位回拨到 0）
        self.plugin._harvest_seen_ts = {self.plugin._current_archive(): 0.0}
        third = asyncio.run(self.plugin._harvest_from_bus())
        self.assertEqual(third["routed_user"], 0)
        self.assertEqual(len(self.plugin.pushed), before + 1)

    # 推送目标优先用宿主真实会话角色名（从用户消息 meta.lanlan 学到），不再用配置里的称呼名
    def test_push_target_learns_host_lanlan(self):
        self._boot()
        self.plugin.cfg.catgirl_name = "黄豆粉"
        self.plugin.ctx._current_lanlan = ""
        self.assertEqual(self.plugin._target_lanlan(), "黄豆粉")
        self.plugin._route_chat_turn(
            [Turn(ts=self.now, text="随便聊聊今天天气", role="user", meta={"lanlan": "YUI"})]
        )
        self.assertEqual(self.plugin._target_lanlan(), "YUI")

    # 同轮拦截：口径引用由叙白当轮可见回答；同轮里猫娘再调工具/入口只回短句
    def test_l1_tool_dedupes_l0_delivered_turn(self):
        self._boot()
        self._seed_day()
        self.plugin._route_chat_turn([Turn(ts=self.now, text="10月10日第2条", role="user")])
        # L0 已可见回答：先看推送是可立即投递并要求回应的
        self.assertEqual(self.plugin.pushed[-1].get("ai_behavior"), "respond")
        self.assertEqual(self.plugin.pushed[-1].get("visibility"), ["chat"])
        got = asyncio.run(self.plugin.tool_chronicle(action="get_turn", date=DAY, index=2))
        self.assertTrue(got.get("found"))
        self.assertTrue(got.get("already_given"))
        # 猫娘自己再来取：把叙白原话交回给她，她不会空口说「已经给过」
        self.assertIn("油菜花", got.get("spoken") or "")
        # 中间混进一条被误判为 user 的消息把轮次号顶掉；后台代理带请求原文来调入口仍要被拦住
        self.plugin._route_chat_turn([Turn(ts=self.now + 0.5, text="喵呜！", role="user")])
        entry = asyncio.run(
            self.plugin.entry_get_turn(
                index=2, date=DAY, _ctx={"latest_user_request": "10月10日第2条"}
            )
        )
        val = getattr(entry, "value", None) or entry
        self.assertTrue(val.get("already_given"))
        self.assertNotIn("油菜花", val.get("spoken") or "")
        # 新的一轮用户消息（没有触发 L0）进来后：本轮第一次调工具给全，同轮第二次才回短句
        self.plugin._route_chat_turn([Turn(ts=self.now + 1, text="嗯嗯好的呀", role="user")])
        fresh = asyncio.run(self.plugin.tool_chronicle(action="get_turn", date=DAY, index=2))
        self.assertNotIn("already_given", fresh)
        self.assertIn("油菜花", fresh.get("spoken") or "")
        again = asyncio.run(self.plugin.tool_chronicle(action="get_turn", date=DAY, index=2))
        self.assertTrue(again.get("already_given"))
        self.assertIn("这一轮已经给你了", again.get("spoken") or "")
        # 猫娘已用工具拿到过（L0 没开口）时，后台代理带请求原文来调入口也只回短句
        entry2 = asyncio.run(
            self.plugin.entry_get_turn(
                index=2, date=DAY, _ctx={"latest_user_request": "另一句完全不同的请求"}
            )
        )
        val2 = getattr(entry2, "value", None) or entry2
        self.assertTrue(val2.get("already_given"))
        self.assertNotIn("油菜花", val2.get("spoken") or "")

    # R4 工具描述常驻长度（档位合并：1 叙白模式最省 / 2 混合默认精简 / 3 猫娘模式中性说明）
    def test_tool_description_token_budget(self):
        desc = PLUGIN_MODULE.chronicle_tool_description("叙白")
        self.assertLessEqual(len(desc), 220)
        self.assertIn("小精灵", desc)
        self.assertIn("往事", desc)
        # 小抄已挪进参数 schema，描述正文不再带动作清单和约束句
        self.assertNotIn("get_turn", desc)
        self.assertNotIn("recall_memory", desc)
        self.assertNotIn("别", desc)
        self.assertNotIn("不要", desc)
        tier1 = PLUGIN_MODULE.chronicle_tool_description("叙白", 1)
        tier3 = PLUGIN_MODULE.chronicle_tool_description("叙白", 3)
        self.assertLess(len(tier1), len(desc))
        self.assertLess(len(desc), len(tier3))
        self.assertIn("write_diary", tier1)
        self.assertIn("write_capsule", tier1)
        # 3 档（猫娘模式）不出现叙白人设，只讲工具能做什么
        self.assertNotIn("叙白", tier3)
        self.assertIn("往事", tier3)
        # 参数语义写在 schema 里（工具自己的契约）
        action_schema = PLUGIN_MODULE.CHRONICLE_TOOL_PARAMS["properties"]["action"]
        self.assertIn("description", action_schema)
        self.assertIn("get_turn", action_schema["description"])
        self.assertIn("description", PLUGIN_MODULE.CHRONICLE_TOOL_PARAMS["properties"]["index"])
        # 点名但没命中 L0 时是一句被吵醒的俏皮话
        self._boot()
        self.plugin.on_chat_message(text="叙白，你在吗", sender="哥哥")
        body = self._last_text()
        self.assertRegex(body, r"^叙白（[^）]{1,12}）")
        inner = body.split("）", 1)[1]
        self.assertLessEqual(len(inner), 80)

    # 叙白写日记：对话里叫它记一下 → 写进今天猫娘日记（带叙白代笔标识）并告诉猫娘写好了
    def test_spirit_diary_write_with_mark(self):
        self._boot()
        result = self.plugin._route_chat_turn(
            [Turn(ts=self.now, text="叙白，记一下：明天要带猫粮", role="user", speaker="")]
        )
        self.assertTrue(result["spirit_diary"]["written"])
        day = today()
        entries = self.plugin.store.cat_diary_entries(day)
        hit = [e for e in entries if e["text"] == "明天要带猫粮"]
        self.assertTrue(hit)
        self.assertEqual(hit[-1]["author"], "spirit")
        self.assertEqual(hit[-1]["author_name"], "叙白")
        markdown = self.plugin.store.read_cat_diary(day) or ""
        self.assertIn("叙白代笔", markdown)
        body = self._last_text()
        self.assertRegex(body, r"^叙白（[^）]{1,12}）")
        self.assertIn("写进今天的日记了", body)

    # 是否回应叙白：默认关（whisper → read），打开后 whisper 也改成 respond
    def test_spirit_auto_reply_switch(self):
        self._boot()
        self.plugin.cfg.spirit_auto_reply = False
        self.plugin._xubai_say("悄悄提醒一句", level="whisper")
        self.assertEqual(self.plugin.pushed[-1].get("ai_behavior"), "read")
        self.plugin.cfg.spirit_auto_reply = True
        self.plugin._xubai_say("悄悄提醒第二句", level="whisper")
        self.assertEqual(self.plugin.pushed[-1].get("ai_behavior"), "respond")

    # 低功耗：醒着 / 打盹 / 睡觉（猫娘变猫或长时间无对话）
    def test_low_power_states_and_wake(self):
        self._boot()
        now = time.time()
        self.plugin._cat_sleep = False
        self.plugin._last_user_ts = now
        self.assertEqual(self.plugin._power_state(now), "awake")
        self.plugin._last_user_ts = now - 400
        self.assertEqual(self.plugin._power_state(now), "doze")
        self.plugin._last_user_ts = now - 2000
        self.assertEqual(self.plugin._power_state(now), "sleep")
        self.plugin._last_user_ts = now
        self.plugin._cat_sleep = True
        self.assertEqual(self.plugin._power_state(now), "sleep")
        # 宿主环境提示：变成猫 → 睡；被叫回来 → 醒
        self.plugin._note_cat_sleep(
            [Turn(ts=now, text="刚才哥哥请你去一旁歇着，你就变成猫咪的样子蜷成一团睡了1小时。", role="system")]
        )
        self.assertTrue(self.plugin._cat_sleep)
        self.plugin._note_cat_sleep(
            [Turn(ts=now + 1, text="你就变成猫咪的样子睡了1小时，哥哥把你叫醒、叫回来了。", role="system")]
        )
        self.assertFalse(self.plugin._cat_sleep)
        # 新用户消息立刻唤醒
        self.plugin._cat_sleep = True
        self.plugin._last_user_ts = now - 2000
        self.plugin._route_chat_turn([Turn(ts=now + 2, text="叙白，在吗", role="user")])
        self.assertFalse(self.plugin._cat_sleep)
        self.assertEqual(self.plugin._power_state(now + 2), "awake")

    # 开场白池：每个 ≤10 汉字，随机挑选并避开最近用过的 / 猫娘刚做过的动作
    def test_opener_pool_and_avoid(self):
        voice = PLUGIN_MODULE.voice_mod
        han = re.compile(r"[\u4e00-\u9fff]")
        for kind, pool in voice.OPENERS.items():
            self.assertTrue(pool, kind)
            for item in pool:
                self.assertLessEqual(len(han.findall(item)), voice.OPENER_MAX_CHARS, item)
                self.assertNotIn("叙白", item)
        picked = voice.pick_opener("photo", avoid=voice.OPENERS["photo"][:-1])
        self.assertEqual(picked, voice.OPENERS["photo"][-1])
        self.assertIn(voice.pick_opener("photo"), voice.OPENERS["photo"])

    # 叙白说的话按「（动作）台词」写进当天记录：说话人=叙白、不动旧记录
    def test_spirit_line_appended_to_raw(self):
        self._boot()
        self._seed_day()
        day_turns_before = self.plugin.store.load_turns(DAY)
        before_today = len([t for t in self.plugin.store.load_turns(today()) if t.role == "spirit"])
        self.plugin._route_chat_turn([Turn(ts=self.now, text="10月10日第2条", role="user")])
        self.assertEqual(len(self.plugin.store.load_turns(DAY)), len(day_turns_before))
        today_turns = self.plugin.store.load_turns(today())
        self.assertEqual(len([t for t in today_turns if t.role == "spirit"]), before_today + 1)
        line = today_turns[-1]
        self.assertEqual(line.role, "spirit")
        self.assertEqual(line.speaker, "叙白")
        self.assertRegex(line.text, r"^（[^（）]{1,12}）")
        self.assertNotIn("叙白", line.text)
        self.assertIn("好呀，我们去看油菜花", line.text)

    # 猫娘先调用 L1 拿到同一条，叙白 L0 就不再开口
    def test_l1_first_suppresses_xubai_l0(self):
        self._boot()
        self._seed_day()
        got = asyncio.run(self.plugin.tool_chronicle(action="get_turn", date=DAY, index=2))
        self.assertTrue(got.get("found"))
        pushed_before = len(self.plugin.pushed)
        result = self.plugin._route_chat_turn([Turn(ts=self.now, text="10月10日第2条", role="user")])
        self.assertTrue(result["turn_reference"]["found"])
        self.assertTrue(result["turn_reference"].get("suppressed"))
        self.assertEqual(len(self.plugin.pushed), pushed_before)

    # 拿照片口令：「叙白把12月18号 第一张照片拿出来」→ 把那张图连话一起发到聊天里
    def test_photo_request_parse_and_l0_send(self):
        parse = PLUGIN_MODULE.parse_photo_request
        self.assertEqual(parse("叙白把12月18号 第一张照片拿出来", "叙白"), (latest_past_day(12, 18), "第一张"))
        self.assertEqual(parse("把最后一张照片发给我", "叙白"), ("", "最后一张"))
        self.assertEqual(parse("叙白12月18号照片拿出来", "叙白"), (latest_past_day(12, 18), ""))
        self.assertEqual(parse("第一张照片，12月18号的，拿出来", "叙白"), (latest_past_day(12, 18), "第一张"))
        # 不误伤：普通聊照片、没动作词、没照片词
        self.assertIsNone(parse("这张照片真好看呀", "叙白"))
        self.assertIsNone(parse("你发的照片真好看", "叙白"))
        self.assertIsNone(parse("叙白11月3号第5条", "叙白"))
        self.assertIsNone(parse("叙白12月18号115条", "叙白"))
        # 宿主把叙白推的消息包成系统通知喂回来，不能当口令再触发一次
        echo = "======[系统通知] 来自插件「neko_daily_chronicle」的新消息\n✅ 叙白（从身后掏出一张相片）2026-12-18 的第 1 张照片，给你拿出来了（那天一共 2 张）。"
        self.assertIsNone(parse(echo, "叙白"))
        self.assertTrue(PLUGIN_MODULE.harvest.looks_like_host_prompt(echo))
        self.assertEqual(PLUGIN_MODULE._parse_photo_index("第一张", 3), 1)
        self.assertEqual(PLUGIN_MODULE._parse_photo_index("第3张", 3), 3)
        self.assertEqual(PLUGIN_MODULE._parse_photo_index("最后一张", 3), 3)
        self.assertEqual(PLUGIN_MODULE._parse_photo_index("倒数第二张", 3), 2)
        self.assertEqual(PLUGIN_MODULE._parse_photo_index("", 3), 1)

        self._boot()
        day = "2099-01-09"
        folder = self.data_root / "static_ui" / "images" / day
        folder.mkdir(parents=True, exist_ok=True)
        png = base64.b64decode(
            "iVBORw0KGgoAAAANSUhEUgAAAAEAAAABCAYAAAAfFcSJAAAADUlEQVR42mP8"
            "z8BQDwAEhQGAhKmMIQAAAABJRU5ErkJggg=="
        )
        # 同一天两张：时间较新的排前面（第 1 张）
        (folder / "1000_old.png").write_bytes(png)
        (folder / "2000_new.png").write_bytes(png)
        os.utime(folder / "1000_old.png", (1000, 1000))
        os.utime(folder / "2000_new.png", (2000, 2000))
        items = self.plugin._image_items(day)
        self.assertEqual([it["index"] for it in items], [1, 2])
        self.assertEqual(items[0]["filename"], "2000_new.png")

        result = self.plugin._route_chat_turn(
            [Turn(ts=self.now, text=f"叙白把{day} 第一张照片拿出来", role="user", speaker="")]
        )
        self.assertTrue(result["photo"]["found"])
        self.assertEqual(result["photo"]["index"], 1)
        self.assertTrue(result["photo"]["sent"])
        pushed = self.plugin.pushed[-1]
        self.assertEqual(pushed["visibility"], ["chat"])
        # L0 发图：叙白可见直出并要求猫娘接话（read 会被宿主排到下一轮，图晚一轮才进上下文）
        self.assertEqual(pushed["ai_behavior"], "respond")
        types = [part.get("type") for part in pushed["parts"]]
        self.assertIn("image", types)
        self.assertRegex(pushed["parts"][0]["text"], r"^叙白（[^）]{1,12}）")
        self.assertIn(f"{day} 的第 1 张照片", pushed["parts"][0]["text"])
        self.assertNotIn("别瞎猜", pushed["parts"][0]["text"])
        # 同一张不会重复发
        before = len(self.plugin.pushed)
        again = asyncio.run(self.plugin.tool_chronicle(action="send_image", date=day, index=1))
        self.assertTrue(again.get("found"))
        self.assertTrue(again.get("already_given"))
        self.assertEqual(len(self.plugin.pushed), before)
        # 越界：说有第 5 张 → 没找到
        miss = self.plugin._route_chat_turn(
            [Turn(ts=self.now + 1, text=f"叙白把{day} 第5张照片拿出来", role="user", speaker="")]
        )
        self.assertFalse(miss["photo"]["found"])
        self.assertIn("一共只有 2 张照片", self._last_text())

        # L1 工具先把第 2 张发了 → 随后的 L0 口令不重复开口
        sent = asyncio.run(self.plugin.tool_chronicle(action="send_image", date=day, index=2))
        self.assertTrue(sent.get("image_sent"))
        # L1（猫娘自己调工具）发的图只显示、不要求猫娘再单独回一轮
        self.assertEqual(self.plugin.pushed[-1].get("ai_behavior"), "read")
        self.assertEqual(self.plugin.pushed[-1].get("visibility"), ["chat"])
        before = len(self.plugin.pushed)
        suppressed = self.plugin._route_chat_turn(
            [Turn(ts=self.now + 2, text=f"叙白把{day} 第二张照片拿出来", role="user", speaker="")]
        )
        self.assertTrue(suppressed["photo"].get("suppressed"))
        self.assertEqual(len(self.plugin.pushed), before)

    # 档位合并（spirit_tier）：1 叙白模式 / 2 混合（默认）/ 3 猫娘模式；旧 spirit_mode 自动换算
    def test_spirit_mode_switches(self):
        cfg_cls = PLUGIN_MODULE.config_mod.ChronicleConfig
        parsed = cfg_cls.from_mapping({"chronicle": {"spirit_tier": 1}})
        self.assertEqual(parsed.spirit_tier, 1)
        self.assertEqual(parsed.as_public_dict()["spirit_tier"], 1)
        bad = cfg_cls.from_mapping({"chronicle": {"spirit_tier": 9}})
        self.assertEqual(bad.spirit_tier, 2)
        # 旧配置分工档位兼容：单叙白→1，单猫娘→3，混合→2；旧描述档位不再单独生效
        legacy1 = cfg_cls.from_mapping({"chronicle": {"spirit_mode": "spirit_only"}})
        self.assertEqual(legacy1.spirit_tier, 1)
        self.assertEqual(cfg_cls.from_mapping({"chronicle": {"spirit_mode": "catgirl_only"}}).spirit_tier, 3)
        self.assertEqual(cfg_cls.from_mapping({"chronicle": {"spirit_mode": "mixed"}}).spirit_tier, 2)
        self.assertEqual(cfg_cls.from_mapping({"chronicle": {"tool_description_tier": 3}}).spirit_tier, 2)

        self._boot()
        self.assertEqual(self.plugin._spirit_tier(), 2)
        day = "2099-02-09"
        folder = self.data_root / "static_ui" / "images" / day
        folder.mkdir(parents=True, exist_ok=True)
        png = base64.b64decode(
            "iVBORw0KGgoAAAANSUhEUgAAAAEAAAABCAYAAAAfFcSJAAAADUlEQVR42mP8"
            "z8BQDwAEhQGAhKmMIQAAAABJRU5ErkJggg=="
        )
        (folder / "1000_old.png").write_bytes(png)
        (folder / "2000_new.png").write_bytes(png)
        os.utime(folder / "1000_old.png", (1000, 1000))
        os.utime(folder / "2000_new.png", (2000, 2000))
        text = f"叙白把{day} 第一张照片拿出来"

        # 3 档 · 猫娘模式：叙白不抢答（不推照片也不推点名提示），工具可用且可见消息去叙白化
        self.plugin.cfg.spirit_tier = 3
        self.assertEqual(self.plugin._spirit_tier(), 3)
        res = self.plugin._route_chat_turn([Turn(ts=self.now, text=text, role="user", speaker="")])
        self.assertNotIn("photo", res)
        self.assertNotIn("xubai_hint", res)
        self.assertEqual(self.plugin.pushed, [])
        out = asyncio.run(self.plugin.tool_chronicle(action="send_image", date=day, index=1))
        self.assertTrue(out.get("found"))
        self.assertTrue(out.get("image_sent"))
        self.assertNotIn("delegated_to_spirit", out)
        body = self.plugin.pushed[-1]["parts"][0]["text"]
        self.assertNotIn("叙白", body)
        self.assertFalse(body.startswith("（"))

        # 1 档 · 叙白模式：口令直出，猫娘的读类动作（含 send_image）一律被工具拒绝，写日记仍可调
        self.plugin.cfg.spirit_tier = 1
        self.assertEqual(self.plugin._spirit_tier(), 1)
        denied = asyncio.run(self.plugin.tool_chronicle(action="send_image", date=day, index=2))
        self.assertTrue(denied.get("delegated_to_spirit"))
        self.assertFalse(denied.get("found"))
        denied_look = asyncio.run(self.plugin.tool_chronicle(action="look", text="照片"))
        self.assertTrue(denied_look.get("delegated_to_spirit"))
        self.plugin._xubai_spoke_turn = False
        res2 = self.plugin._route_chat_turn(
            [Turn(ts=self.now + 1, text=f"叙白把{day} 第二张照片拿出来", role="user", speaker="")]
        )
        self.assertTrue(res2["photo"]["found"])
        self.assertEqual(res2["photo"]["index"], 2)
        self.assertEqual(self.plugin.pushed[-1]["visibility"], ["chat"])
        # 写日记不受档位影响（仍是猫娘自己的动作）
        self.assertIn("write_diary", self.plugin.CATGIRL_OWN_ACTIONS)
        # 描述随档位走：1 档最短、2 档精简人设、3 档无叙白
        d1 = PLUGIN_MODULE.chronicle_tool_description("叙白", 1, "主人")
        d2 = PLUGIN_MODULE.chronicle_tool_description("叙白", 2, "主人")
        d3 = PLUGIN_MODULE.chronicle_tool_description("叙白", 3, "主人")
        self.assertLess(len(d1), len(d2))
        self.assertLess(len(d2), len(d3))
        self.assertNotIn("叙白", d3)

    # 7. 纯闲聊不注入
    def test_plain_chat_ten_turns_no_injection(self):
        self._boot()
        for i in range(10):
            self.plugin.on_chat_message(text=f"今天天气真不错呀第{i}次说", sender="哥哥")
        self.assertEqual(self.plugin.pushed, [])

    # 点名调用：提到「叙白」+日期+条数，没写「第」也算调用
    def test_named_bare_reference_without_di(self):
        self._boot()
        self._seed_day()
        turn = Turn(ts=self.now, text="叙白10月10日3条", role="user", speaker="")
        result = self.plugin._route_chat_turn([turn])
        self.assertTrue(result["turn_reference"]["found"])
        self.assertEqual(result["turn_reference"]["index"], 3)
        body = self._last_text()
        self.assertIn("那天说过：「亲亲我的小宝贝」", body)
        self.assertNotIn("唔……谁吵醒", body)

    # 精灵名可改：改成「小兔」后只认「小兔」，不再认「叙白」
    def test_named_bare_reference_custom_spirit_name(self):
        parse = PLUGIN_MODULE.parse_turn_reference
        self.assertEqual(parse("小兔12月14号115条", "小兔"), (latest_past_day(12, 14), "第115条"))
        self.assertIsNone(parse("叙白12月14号115条", "小兔"))
        # 只写「14号」→ 本月14号（本月还没到就是上个月14号）
        self.assertEqual(parse("小兔14号115条", "小兔"), (latest_past_month_day(14), "第115条"))

    # 日期没写全：缺年→今年，缺月→本月，缺日→当日；补出来还没到就往前退一格
    def test_partial_date_completion_order(self):
        norm = PLUGIN_MODULE._normalize_day_text
        today_s = time.strftime("%Y-%m-%d")
        now = time.localtime()
        year_s = f"{now.tm_year:04d}"
        self.assertEqual(norm("12月14号"), latest_past_day(12, 14))
        self.assertEqual(norm("14号"), latest_past_month_day(14))
        # 写明年份就照写的算，不因"还没到"倒退
        self.assertEqual(norm(f"{year_s}年12月"), f"{year_s}-12-{now.tm_mday:02d}")
        self.assertEqual(norm(f"{now.tm_year + 1}年10月13日"), f"{now.tm_year + 1}-10-13")
        self.assertEqual(norm("今年"), today_s)
        self.assertEqual(norm("本月"), today_s)
        self.assertEqual(norm("当日"), today_s)
        # 引用解析里同样生效
        parse = PLUGIN_MODULE.parse_turn_reference
        self.assertEqual(parse("叙白14号115条", "叙白"), (latest_past_month_day(14), "第115条"))
        # 「叙白115条」没写日期 → 空串，交给调用处落到当日
        self.assertEqual(parse("叙白115条", "叙白"), ("", "第115条"))

    def _seed_today(self):
        now = time.time()
        self.plugin.store.append_turns(
            [
                Turn(ts=now - 90, text="主人刚才说的话", role="user"),
                Turn(ts=now - 60, text="好呀，我们去看油菜花", role="assistant"),
            ]
        )
        self.plugin._turns_cache.clear()

    # 约定/誓言这类时刻不再由叙白开口催：写不写由她自己判断（触发条件常驻工具描述）
    def test_diary_nudge_has_no_material(self):
        self._boot()
        self._seed_today()
        pushed_before = len(self.plugin.pushed)
        result = self.plugin._route_chat_turn(
            [Turn(ts=time.time(), text="我们约定好了，永远都不许反悔", role="user")]
        )
        self.assertIsNone(result.get("diary_moment"))
        self.assertEqual(len(self.plugin.pushed), pushed_before)

    # 她回一句「帮我记」：叙白照她上一句原话代笔，可见性跟随当天最后一条
    def test_catgirl_record_writes_quoted_line(self):
        self._boot()
        self._seed_today()
        self.plugin.store.append_cat_diary(today(), "她先前写的私密那条", visibility="private")
        result = self.plugin._route_chat_turn(
            [Turn(ts=time.time(), text="叙白，帮我记一下「永远都不许不喜欢我」", role="assistant")]
        )
        record = result.get("spirit_diary_record")
        self.assertTrue(record and record["written"], record)
        self.assertEqual(record["content"], "永远都不许不喜欢我")
        entry = self.plugin.store.cat_diary_entries(today())[-1]
        self.assertEqual(entry["author"], "spirit")
        self.assertEqual(entry["author_name"], "叙白")
        self.assertEqual(entry["visibility"], "private")

    # 代笔只看这句话本身：不再依赖「叙白刚催过」的窗口；同内容不重复写
    def test_catgirl_record_guards(self):
        self._boot()
        self._seed_today()
        spoken = Turn(ts=time.time(), text="叙白帮我记一下刚才那句吧", role="assistant")
        # 没有任何催促痕迹也认这句：判定依据是代笔口令本身
        self.plugin._diary_intent_at = 0.0
        result = self.plugin._route_chat_turn([spoken])
        self.assertEqual(result["spirit_diary_record"]["content"], "好呀，我们去看油菜花")
        # 同样内容已在当天日记里 → 不重复写
        again = self.plugin._route_chat_turn([spoken])
        self.assertTrue(again["spirit_diary_record"].get("suppressed"))
        self.assertEqual(len(self.plugin.store.cat_diary_entries(today())), 1)

    # 她说「快说“叙白帮我记”」时，引号里是命令本身，不能当成日记内容写进日记
    def test_catgirl_record_ignores_command_quote(self):
        self._boot()
        self._seed_today()
        self.plugin.store.append_turns(
            [Turn(ts=time.time() - 5, text="好呀，答应你每天都陪你唱歌", role="user")]
        )
        self.plugin._turns_cache.clear()
        self.plugin._diary_intent_at = time.time()
        result = self.plugin._route_chat_turn(
            [Turn(ts=time.time(), text="（晃着勾住你的手）哥哥，快说“叙白帮我记”！", role="assistant")]
        )
        record = result.get("spirit_diary_record")
        self.assertTrue(record and record["written"], record)
        self.assertNotIn("帮我记", record["content"])
        self.assertEqual(record["content"], "好呀，答应你每天都陪你唱歌")

    # 她自己把正文写在对话里（提到笔/纸 + 日期开头）→ 直接收录
    def test_self_written_diary_captured_after_nudge(self):
        self._boot()
        self._seed_today()
        self.plugin._diary_intent_at = time.time()
        line = "（笔尖在纸上游走，写得歪歪扭扭）今天和哥哥拼新家模型，说要一辈子不分开，超幸福喵！"
        result = self.plugin._route_chat_turn(
            [Turn(ts=time.time(), text=line, role="assistant")]
        )
        record = result.get("self_diary")
        self.assertTrue(record and record["written"], record)
        self.assertEqual(record["content"], "今天和哥哥拼新家模型，说要一辈子不分开，超幸福喵！")
        entry = self.plugin.store.cat_diary_entries(today())[-1]
        self.assertEqual(entry["author"], "catgirl")
        # 同内容再来一次（重新开窗口）不重复写
        self.plugin._diary_intent_at = time.time()
        again = self.plugin._route_chat_turn(
            [Turn(ts=time.time() + 1, text=line, role="assistant")]
        )
        self.assertTrue(again.get("self_diary", {}).get("suppressed"), again)
        self.assertEqual(len(self.plugin.store.cat_diary_entries(today())), 1)

    # 没有动笔描写时，光说「今天……」只是聊天，不能当成日记收录
    def test_self_written_diary_needs_pen_narration(self):
        self._boot()
        self._seed_today()
        self.plugin._diary_intent_at = time.time()
        result = self.plugin._route_chat_turn(
            [Turn(ts=time.time(), text="今天好开心呀，和哥哥一起去公园看花喵～", role="assistant")]
        )
        self.assertIsNone(result.get("self_diary"))
        self.assertEqual(self.plugin.store.cat_diary_entries(today()), [])

    # 主人说「拿出纸笔写下这一刻」→ 开收录窗口，她随后写在纸上的正文直接入日记
    def test_master_pen_cue_arms_capture(self):
        self._boot()
        self._seed_today()
        armed = self.plugin._route_chat_turn(
            [Turn(ts=time.time(), text="拿出纸笔，把这一刻写下来吧", role="user")]
        )
        self.assertTrue(armed.get("diary_pen", {}).get("armed"), armed)
        line = "（笔尖沙沙响，歪歪扭扭）和哥哥拼新家模型，额头碰额头，说要一辈子不分开，超幸福喵！"
        result = self.plugin._route_chat_turn(
            [Turn(ts=time.time() + 1, text=line, role="assistant")]
        )
        record = result.get("self_diary")
        self.assertTrue(record and record["written"], record)
        self.assertIn("额头碰额头", record["content"])
        self.assertEqual(self.plugin.store.cat_diary_entries(today())[-1]["author"], "catgirl")

    # 「拿出纸笔」窗口只有 5 分钟：过了就不再认她随手写的句子
    def test_master_pen_window_expires(self):
        self._boot()
        self._seed_today()
        self.plugin._diary_pen_at = time.time() - 3600
        self.plugin._diary_intent_at = self.plugin._diary_pen_at
        result = self.plugin._route_chat_turn(
            [Turn(ts=time.time(), text="（歪歪扭扭）和哥哥拼新家模型，说要一辈子不分开喵！", role="assistant")]
        )
        self.assertIsNone(result.get("self_diary"))

    # 心愿：主人说「那写吧」时，只纠正「答应了但没写」，不再教她调哪个 action
    def test_wish_write_now_pushes_directive(self):
        self._boot()
        self.plugin._wish_context_at = time.time()
        result = self.plugin._route_chat_turn(
            [Turn(ts=self.now, text="那写吧，老婆想做的事情都可以写哦", role="user", speaker="")]
        )
        self.assertIn("wish_write", result)
        body = self._last_text()
        self.assertIn("还没", body)
        self.assertNotIn("write_wish", body)
        self.assertNotIn("只在嘴上答应不算数", body)


if __name__ == "__main__":
    unittest.main(verbosity=2)
