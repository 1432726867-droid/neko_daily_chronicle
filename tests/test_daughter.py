"""「女儿」小实验的单元测试（chronicle/daughter.py + 路由状态机）。"""

from __future__ import annotations

import asyncio
import json
import os
import shutil
import time
import unittest
from unittest import mock

from chronicle import daughter as d
from chronicle import daughter_memory as dm
from chronicle.models import Turn
from tests.test_entry_smoke import PLUGIN_MODULE, _FakeCtx, make_temp_dir


class DaughterModuleTests(unittest.TestCase):
    def setUp(self):
        self.root = make_temp_dir()
        self.addCleanup(lambda: shutil.rmtree(self.root, ignore_errors=True))

    def test_ensure_files_and_reload_card(self):
        folder = d.ensure_files(self.root)
        card_path = folder / d.CARD_FILE
        self.assertTrue(card_path.is_file())
        self.assertTrue((folder / d.MEMORY_FILE).is_file())

        card = d.load_card(self.root)
        self.assertEqual(card.name, d.DEFAULT_NAME)
        self.assertEqual(len(card.start_words), 3)
        self.assertEqual(len(card.exit_words), 3)

        # 用户改过的卡不会被 ensure_files 覆盖
        data = card.to_dict()
        data["name"] = "小满二号"
        data["start_words"] = ["闺女来啦", "闺女来", "闺女出来"]
        card_path.write_text(json.dumps(data, ensure_ascii=False), encoding="utf-8")
        d.ensure_files(self.root)
        self.assertEqual(d.load_card(self.root).name, "小满二号")
        self.assertEqual(d.load_card(self.root).start_words[0], "闺女来啦")

    def test_corrupt_card_falls_back_without_overwrite(self):
        folder = d.daughter_dir(self.root)
        folder.mkdir(parents=True)
        card_path = folder / d.CARD_FILE
        card_path.write_text("{坏掉的 json", encoding="utf-8")
        card = d.load_card(self.root)
        self.assertEqual(card.name, d.DEFAULT_NAME)
        self.assertEqual(card_path.read_text(encoding="utf-8"), "{坏掉的 json")

    def test_trigger_needs_whole_phrase_in_sentence(self):
        card = d.DaughterCard()
        self.assertEqual(d.detect_trigger("女儿回来了吗", card), ("", ""))
        self.assertEqual(d.detect_trigger("今天好累啊，女儿回来啦！", card), ("start", "女儿回来啦"))
        self.assertEqual(d.detect_trigger("女儿去玩吧，早点睡", card), ("exit", "女儿去玩吧"))
        # 同一句里退出词优先
        self.assertEqual(
            d.detect_trigger("女儿回来啦，算了女儿去玩吧", card), ("exit", "女儿去玩吧")
        )

    def test_memory_reading_and_caps(self):
        d.ensure_files(self.root)
        path = d.daughter_dir(self.root) / d.MEMORY_FILE
        path.write_text("# 注释\n爸爸喜欢喝乌龙茶\n\n姐姐周末带我去公园\n", encoding="utf-8")
        self.assertEqual(d.load_memory(self.root), ["爸爸喜欢喝乌龙茶", "姐姐周末带我去公园"])

    def test_state_roundtrip_and_auto_exit(self):
        state = d.DaughterState(active=True, since=1000.0, last_spoke_ts=1200.0)
        d.save_state(self.root, state)
        loaded = d.load_state(self.root)
        self.assertTrue(loaded.active)
        self.assertAlmostEqual(loaded.since, 1000.0)
        self.assertFalse(d.should_auto_exit(loaded, 1000.0 + 1800, False))
        self.assertTrue(d.should_auto_exit(loaded, 1000.0 + d.AUTO_EXIT_SECONDS + 1, False))
        self.assertTrue(d.should_auto_exit(loaded, 1001.0, True))
        self.assertFalse(d.should_auto_exit(d.DaughterState(), 999999.0, True))

    def test_clean_reply_takes_one_line_and_caps_length(self):
        name = "小满"
        self.assertEqual(d.clean_reply("小满：爸爸你回来啦！\n姐姐呢？", name), "爸爸你回来啦！")
        self.assertEqual(d.clean_reply("「哼，才没有呢」", name), "哼，才没有呢")
        self.assertEqual(d.clean_reply("- 小满（叉腰）：才不等你呢", name), "才不等你呢")
        self.assertEqual(d.clean_reply("", name), "")
        long_line = "啊" * 120
        self.assertLessEqual(len(d.clean_reply(long_line, name, 60)), 60)

    def test_build_system_replaces_placeholders(self):
        card = d.DaughterCard()
        system = d.build_system(card, master_name="哥哥", catgirl_name="黄豆粉")
        self.assertIn("哥哥", system)
        self.assertIn("黄豆粉", system)
        self.assertNotIn("{master}", system)
        # 输出约束写进稳定前缀（system），而不是每轮都变的「此刻」里
        self.assertIn("一次只说一句", system)

    def test_build_prompt_has_memory_and_context(self):
        card = d.DaughterCard()
        prompt = d.build_prompt(
            card,
            ["爸爸最近在学 ESP32"],
            ["哥哥：我回来啦", "黄豆粉：欢迎回家～"],
            master_name="哥哥",
            catgirl_name="黄豆粉",
            now_ts=time.time(),
        )
        self.assertIn("你记得的事", prompt)
        self.assertIn("爸爸最近在学 ESP32", prompt)
        self.assertIn("哥哥：我回来啦", prompt)
        self.assertIn("凑过来", prompt)
        # 「稳定 → 追加 → 变化」：记忆在最前、此刻在最后，前缀缓存才吃得到
        self.assertLess(prompt.index("你记得的事"), prompt.index("哥哥：我回来啦"))
        self.assertGreater(prompt.index("【此刻】"), prompt.index("哥哥：我回来啦"))

    def test_build_prompt_skips_duplicate_focus(self):
        """流水里已经有这一轮，就别再塞一遍【刚刚这一轮】（重复 token 也破坏缓存）。"""

        card = d.DaughterCard()
        prompt = d.build_prompt(
            card,
            [],
            ["哥哥：我回来啦"],
            master_name="哥哥",
            focus=[("哥哥", "我回来啦")],
            now_ts=time.time(),
        )
        self.assertNotIn("【刚刚这一轮】", prompt)
        # 流水还没写进去时才补一刀
        prompt2 = d.build_prompt(
            card,
            [],
            ["哥哥：我回来啦"],
            master_name="哥哥",
            focus=[("黄豆粉", "欢迎回家～")],
            now_ts=time.time(),
        )
        self.assertIn("【刚刚这一轮】", prompt2)
        self.assertIn("黄豆粉：欢迎回家～", prompt2)

    def test_trim_transcript_drops_from_front(self):
        lines = ["a" * 10, "b" * 10, "c" * 10]
        self.assertEqual(d.trim_transcript(lines, max_lines=2), ["b" * 10, "c" * 10])
        kept = d.trim_transcript(lines, max_lines=0, max_chars=25)
        self.assertEqual(kept[-1], "c" * 10)
        self.assertLessEqual(len(kept), 2)

    def test_greet_and_leave_lines_are_templates(self):
        card = d.DaughterCard()
        self.assertTrue(d.greet_line(card, now_ts=time.time()))
        self.assertEqual(d.leave_line(card), d.DEFAULT_LEAVE_FALLBACK)
        self.assertEqual(d.greet_line(d.DaughterCard(greet_fallback="我来啦")), "我来啦")
        # 直呼名字（点名）才立刻接话；泛指「女儿」不算点名
        self.assertTrue(d.addressed_by_name("小满你在吗", card.name))
        self.assertFalse(d.addressed_by_name("今天吃什么", card.name))
        self.assertFalse(d.addressed_by_name("", card.name))


class DaughterMemoryTests(unittest.TestCase):
    """五维记忆纯逻辑：解析 / 去重 / 召回 / 晋升 / 衰减 / 删除。"""

    def setUp(self):
        self.root = make_temp_dir()
        self.addCleanup(lambda: shutil.rmtree(self.root, ignore_errors=True))

    def test_parse_facts_strips_bullets_and_importance(self):
        text = "- 爸爸最近在学 ESP32（重要性：4）\n- 姐姐答应周末带我去公园\n- 无\n- 太短"
        facts = dm.parse_facts(text)
        self.assertEqual([item["text"] for item in facts], ["爸爸最近在学 ESP32", "姐姐答应周末带我去公园"])
        self.assertEqual(facts[0]["importance"], 4)
        self.assertEqual(facts[1]["importance"], 3)

    def test_merge_facts_dedupes_and_bumps_importance(self):
        dm.merge_facts(self.root, [{"text": "爸爸喜欢喝乌龙茶", "importance": 2}])
        added = dm.merge_facts(self.root, [{"text": "爸爸喜欢喝乌龙茶。", "importance": 5}])
        self.assertEqual(added, 0)
        facts = dm.load_facts(self.root)
        self.assertEqual(len(facts), 1)
        self.assertEqual(facts[0]["importance"], 5)

    def test_build_recall_prefers_relevant_evidence(self):
        dm.save_facts(
            self.root,
            [
                {"id": "f1", "text": "爸爸最近在学 ESP32", "importance": 4, "created_at": time.time(), "day": "2026-12-20"},
                {"id": "f2", "text": "姐姐喜欢吃草莓", "importance": 3, "created_at": time.time(), "day": "2026-12-20"},
                {"id": "f3", "text": "周末一起去公园", "importance": 3, "created_at": time.time(), "day": "2026-12-20"},
            ],
        )
        lines = dm.build_recall(self.root, "ESP32 学得怎么样", persona_limit=1, evidence_limit=2)
        self.assertIn("爸爸最近在学 ESP32", lines)
        self.assertLessEqual(len(lines), 3)

    def test_promote_requires_three_distinct_days(self):
        dm.save_facts(
            self.root,
            [
                {"id": f"f{i}", "text": f"爸爸晚上学习第{i}天", "importance": 3, "created_at": time.time(), "day": f"2026-12-0{i + 1}"}
                for i in range(3)
            ],
        )
        dm.save_reflections(
            self.root,
            [
                {
                    "id": "r1",
                    "text": "爸爸有晚上学习的习惯",
                    "source_fact_ids": ["f0", "f1", "f2"],
                    "created_at": time.time(),
                    "day": "2026-12-03",
                    "reinforcement": 0.0,
                    "promoted": False,
                }
            ],
        )
        self.assertEqual(dm.promote_reflections(self.root), 1)
        self.assertTrue(dm.load_reflections(self.root)[0]["promoted"])
        self.assertEqual(len(dm.load_persona(self.root)), 1)

    def test_decay_archives_old_low_importance_fact(self):
        dm.save_facts(
            self.root,
            [
                {
                    "id": "fact-old",
                    "text": "很久以前的一件小事",
                    "importance": 1,
                    "created_at": time.time() - 86400 * 200,
                    "day": "2026-01-01",
                }
            ],
        )
        self.assertEqual(dm.decay(self.root), 1)
        self.assertEqual(dm.load_facts(self.root), [])
        self.assertTrue(dm.load_archive(self.root))

    def test_delete_entry_and_recent_cap(self):
        dm.merge_facts(self.root, [{"text": "爸爸喜欢喝乌龙茶", "importance": 4}])
        fact_id = dm.load_facts(self.root)[0]["id"]
        self.assertTrue(dm.delete_entry(self.root, "facts", fact_id))
        self.assertFalse(dm.delete_entry(self.root, "facts", fact_id))
        for i in range(dm.RECENT_LIMIT + 5):
            dm.append_recent(self.root, "小满", f"第 {i} 句台词")
        self.assertEqual(len(dm.load_recent(self.root)), dm.RECENT_LIMIT)


class DaughterPluginFlowTests(unittest.TestCase):
    """路由层状态机：启动词/退出词/重复启动词/重载延续/自动离场。"""

    def setUp(self):
        self.user_root = make_temp_dir()
        self.data_root = self.user_root / "plugins" / "neko_daily_chronicle" / "data"
        self.data_root.mkdir(parents=True)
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
        self.config_payload = {
            "chronicle": {
                "diary_engine": "auto",
                "compile_on_startup": False,
                "daughter_enabled": True,
            }
        }
        self.ctx = _FakeCtx(self.data_root, self.config_payload)
        self.plugin = PLUGIN_MODULE.NekoDailyChroniclePlugin(self.ctx)

    def tearDown(self):
        shutil.rmtree(self.user_root, ignore_errors=True)

    def _boot(self, ctx=None, plugin=None):
        plugin = plugin or self.plugin

        async def _run():
            result = await plugin.startup()
            if plugin._startup_task is not None:
                await plugin._startup_task
            return result

        return asyncio.run(_run())

    def _say(self, text, ts=None):
        turn = Turn(ts=ts or time.time(), text=text, role="user", speaker="")
        return self.plugin._daughter_on_turn([turn])

    def test_start_then_duplicate_start_then_exit(self):
        self._boot()
        spawned = []
        with mock.patch.object(self.plugin, "_daughter_spawn", side_effect=lambda k, t, s, *rest: spawned.append(k)):
            self.assertEqual(self._say("今天好累，女儿回来啦"), {"start": "女儿回来啦"})
            self.assertTrue(self.plugin._daughter_state.active)
            self.assertTrue(self.plugin._daughter_state.since > 0)
            # 启动词当场开口（greet）：不留空窗让猫娘自己演一个女儿出来
            self.assertEqual(spawned, ["greet"])
            # 已在场时重复说启动词：不改状态、不当轮开口
            self.assertEqual(self._say("女儿回来啦，女儿来啦")["ignored"], "already_active")
            self.assertEqual(spawned, ["greet"])
            # 退出词：离场并发起一句离场的话
            self.assertEqual(self._say("好了女儿去玩吧"), {"exit": "女儿去玩吧"})
            self.assertFalse(self.plugin._daughter_state.active)
            self.assertEqual(spawned, ["greet", "leave"])

    def test_active_turn_schedules_one_interjection_with_cooldown(self):
        self._boot()
        spawned = []
        with mock.patch.object(self.plugin, "_daughter_spawn", side_effect=lambda k, t, s, *rest: spawned.append((k, t, s))):
            self._say("女儿出来玩")
            self.plugin._daughter_pending = None  # 模拟 greet 已经生成完
            res = self._say("今天晚饭吃什么")
            self.assertEqual(res, {"interject": True})
            self.assertEqual([k for k, _, _ in spawned], ["greet", "interject"])
            self.plugin._daughter_pending = None  # 模拟刚才那句也已经生成完
            self.plugin._daughter_state.last_spoke_ts = time.time()
            self.assertEqual(self._say("我想吃面"), {"cooldown": True})
            self.assertEqual(len(spawned), 2)

    def test_handoff_notice_sent_once_per_activation(self):
        self._boot()
        self.plugin.llm_endpoint = mock.Mock()  # 有可用端点才会约定「等她说话」
        with (
            mock.patch.object(self.plugin, "_daughter_spawn"),
            mock.patch.object(self.plugin, "_push_message_compat", return_value={"submitted": True}) as push,
        ):
            self._say("女儿回来啦")
            self._say("女儿回来啦")  # 重复启动词不重复发
            handoffs = [
                call for call in push.call_args_list
                if "上场说明" in str(call.kwargs.get("parts"))
            ]
            self.assertEqual(len(handoffs), 1)
            kwargs = handoffs[0].kwargs
            # 静默入库：用户看不到、猫娘下一轮说话时作为上下文，不额外触发回一轮
            self.assertEqual(kwargs["visibility"], [])
            self.assertEqual(kwargs["ai_behavior"], "read")
            text = kwargs["parts"][0]["text"]
            self.assertIn("先等", text)
            self.assertIn(d.DEFAULT_NAME, text)
            # 离场后重新上场：再来一条
            self._say("女儿去玩吧")
            self._say("女儿回来啦")
        handoffs = [
            call for call in push.call_args_list
            if "上场说明" in str(call.kwargs.get("parts"))
        ]
        self.assertEqual(len(handoffs), 2)

    def test_pending_kept_within_three_rounds_then_replaced(self):
        self._boot()
        spawned = []
        with mock.patch.object(self.plugin, "_daughter_spawn", side_effect=lambda k, t, s, *r: spawned.append((k, t, s))):
            self._say("女儿回来啦")
            self.plugin._daughter_pending = None  # 模拟 greet 已经生成完
            self.plugin._turn_seq = 1
            self.assertEqual(self._say("第一句"), {"interject": True})
            self.plugin._turn_seq = 2
            self.assertEqual(self._say("第二句"), {"pending": True})
            self.plugin._turn_seq = 3
            self.assertEqual(self._say("第三句"), {"pending": True})
            self.plugin._turn_seq = 4  # 距第一次调度已过 3 轮，旧生成作废，重新开一次
            self.assertEqual(self._say("第四句"), {"interject": True})
            self.assertEqual(len(spawned), 3)

    def test_call_by_name_skips_cooldown(self):
        self._boot()
        spawned = []
        with mock.patch.object(self.plugin, "_daughter_spawn", side_effect=lambda k, t, s, *r: spawned.append(k)):
            self._say("女儿回来啦")
            self.plugin._daughter_pending = None  # 模拟 greet 已经生成完
            # 刚说过一句还在冷却：普通消息被冷却挡住，点名她则立刻接
            self.plugin._daughter_state.last_spoke_ts = time.time()
            self.assertEqual(self._say("今天吃什么好呢"), {"cooldown": True})
            self.assertEqual(self._say(f"{d.DEFAULT_NAME}你在吗"), {"interject": "called"})
            self.assertEqual(spawned, ["greet", "interject"])

    def test_new_user_message_invalidates_old_token(self):
        self._boot()
        with mock.patch.object(self.plugin, "_daughter_spawn"):
            self._say("女儿回来啦")
            self.plugin._daughter_pending = None  # 模拟 greet 已经生成完
            self.plugin._turn_seq = 1
            self._say("第一句")
            token_after_first = self.plugin._daughter_token
            self.plugin._turn_seq = 4  # 三轮过去，旧的作废、重新开一次
            self.assertEqual(self._say("第四句"), {"interject": True})
            self.assertGreater(self.plugin._daughter_token, token_after_first)

    def test_reload_keeps_active_state_but_does_not_speak(self):
        self._boot()
        with mock.patch.object(self.plugin, "_daughter_spawn"):
            self._say("女儿回来啦")
        self.assertTrue(self.plugin._daughter_state.active)
        # 模拟「运行态已经很久（超过 1 小时）才重载」：运行态要保住，计时从重载重新算
        self.plugin._daughter_state.since = time.time() - d.AUTO_EXIT_SECONDS - 600
        self.plugin._daughter_save_state_locked()
        # 模拟重载：新实例读同一个数据目录，不应在启动时出声
        plugin2 = PLUGIN_MODULE.NekoDailyChroniclePlugin(self.ctx)
        with mock.patch.object(plugin2, "_daughter_spawn") as spawn2:
            self._boot(ctx=self.ctx, plugin=plugin2)
            self.assertTrue(plugin2._daughter_state.active)
            self.assertGreater(plugin2._daughter_state.since, time.time() - 60)
            spawn2.assert_not_called()

    def test_auto_exit_after_one_hour_and_cat_sleep(self):
        self._boot()
        with mock.patch.object(self.plugin, "_daughter_spawn"):
            self._say("女儿回来啦")
        self.plugin._daughter_state.since = time.time() - d.AUTO_EXIT_SECONDS - 1
        self.plugin._daughter_tick(time.time())
        self.assertFalse(self.plugin._daughter_state.active)
        # 重新进入，变猫模式自动离场
        with mock.patch.object(self.plugin, "_daughter_spawn"):
            self._say("女儿回来啦")
        self.assertTrue(self.plugin._daughter_state.active)
        self.plugin._cat_sleep = True
        self.plugin._daughter_tick(time.time())
        self.assertFalse(self.plugin._daughter_state.active)

    def test_disabled_feature_is_fully_silent(self):
        self.config_payload["chronicle"]["daughter_enabled"] = False
        self.ctx = _FakeCtx(self.data_root, self.config_payload)
        self.plugin = PLUGIN_MODULE.NekoDailyChroniclePlugin(self.ctx)
        self._boot()
        self.assertFalse(d.daughter_dir(self.data_root).exists())
        self.assertIsNone(self._say("女儿回来啦"))
        self.assertFalse(self.plugin._daughter_state.active)

    def test_worker_pushes_and_records_line(self):
        self._boot()
        with mock.patch.object(self.plugin, "_daughter_spawn"):
            self._say("女儿回来啦")
        self.plugin._daughter_state.active = True
        self.plugin._daughter_state.last_spoke_ts = 0.0
        # 模型总闸默认只在 18-21 点放行；单测固定在"手动放行"里，避免按运行时刻时好时坏
        self.plugin._manual_llm_until = time.time() + 600
        token = self.plugin._daughter_token
        fake = mock.Mock()
        fake.describe.return_value = {"model": "x"}
        self.plugin.llm_endpoint = fake
        with (
            mock.patch.object(PLUGIN_MODULE.llm_mod, "chat_completion", return_value=("小满：爸爸你回来啦！\n下一句不要", "")),
            mock.patch.object(self.plugin, "_push_message_compat", return_value={"submitted": True}) as push,
        ):
            self.plugin._daughter_worker("interject", token, self.plugin._turn_seq)
        # 第一发是女儿台词，之后可能跟一条给猫娘的边界提示（同一入口）
        push.assert_called()
        kwargs = push.call_args_list[0].kwargs
        self.assertEqual(kwargs["visibility"], ["chat"])
        self.assertEqual(kwargs["ai_behavior"], "respond")
        self.assertEqual(kwargs["parts"][0]["text"], "小满：爸爸你回来啦！")
        today_texts = [t.text for t in self.plugin.store.load_turns(time.strftime("%Y-%m-%d"))]
        self.assertIn("爸爸你回来啦！", today_texts)

    def test_focus_lines_carry_master_and_catgirl(self):
        self._boot()
        anchor = time.time() - 2
        self.plugin.store.append_turns(
            [
                Turn(
                    ts=anchor + 0.8,
                    text="小满今天可乖了，还帮我拿了拖鞋",
                    role="assistant",
                    speaker="ai",
                    source="host",
                )
            ]
        )
        focus = self.plugin._daughter_focus_lines(anchor, "小满，今天乖不乖呀")
        self.assertEqual(len(focus), 2)
        self.assertEqual(focus[0], (self.plugin.cfg.master_name, "小满，今天乖不乖呀"))
        self.assertEqual(focus[1][0], self.plugin.cfg.catgirl_name)
        self.assertIn("拖鞋", focus[1][1])

    def test_worker_prompt_includes_current_turn(self):
        """猫娘先回、女儿再接：主人的话和猫娘刚回的话都要进女儿上下文。"""

        self._boot()
        anchor = time.time() - 2
        self.plugin.store.append_turns(
            [
                Turn(
                    ts=anchor + 0.8,
                    text="我买了草莓蛋糕回来哦",
                    role="assistant",
                    speaker="ai",
                    source="host",
                )
            ]
        )
        with mock.patch.object(self.plugin, "_daughter_spawn"):
            self._say("女儿回来啦")
        self.plugin._daughter_state.active = True
        self.plugin._manual_llm_until = time.time() + 600
        token = self.plugin._daughter_token
        captured = {}
        fake = mock.Mock()
        self.plugin.llm_endpoint = fake

        def _fake_llm(endpoint, prompt, **kwargs):
            captured["prompt"] = prompt
            return "我也要吃蛋糕！", ""

        with (
            mock.patch.object(PLUGIN_MODULE.llm_mod, "chat_completion", side_effect=_fake_llm),
            mock.patch.object(self.plugin, "_push_message_compat", return_value={"submitted": True}),
        ):
            self.plugin._daughter_worker(
                "interject", token, self.plugin._turn_seq, anchor, "艾利你想吃蛋糕吗"
            )
        prompt = captured["prompt"]
        self.assertIn("【刚刚这一轮】", prompt)
        self.assertIn("艾利你想吃蛋糕吗", prompt)
        self.assertIn("草莓蛋糕", prompt)

    def test_worker_discards_when_token_stale(self):
        self._boot()
        with mock.patch.object(self.plugin, "_daughter_spawn"):
            self._say("女儿回来啦")
        self.plugin._daughter_state.active = True
        self.plugin._daughter_state.last_spoke_ts = 0.0
        # 同上：固定在"手动放行"里，别被 18-21 点窗口左右
        self.plugin._manual_llm_until = time.time() + 600
        self.plugin._daughter_pending = None  # 模拟 greet 已经生成完
        stale_token = self.plugin._daughter_token
        with mock.patch.object(self.plugin, "_daughter_spawn"):
            self._say("新话题")
        fake = mock.Mock()
        self.plugin.llm_endpoint = fake
        with (
            mock.patch.object(PLUGIN_MODULE.llm_mod, "chat_completion", return_value=("爸爸你看！", "")),
            mock.patch.object(self.plugin, "_push_message_compat") as push,
        ):
            self.plugin._daughter_worker("interject", stale_token, self.plugin._turn_seq)
        push.assert_not_called()

    def test_page_payload_load_and_save(self):
        self._boot()
        payload = self.plugin.daughter_page_payload()
        self.assertTrue(payload["enabled"])
        self.assertEqual(payload["name"], d.DEFAULT_NAME)
        self.assertEqual(len(payload["card"]["start_words"]), 3)
        self.assertIn("#", payload["memory_text"])
        saved = self.plugin.daughter_save_page(
            {
                "name": "小满",
                "persona": "你是小满，{master}的女儿。",
                "start_words": ["女儿来啦", "", "  "],
                "exit_words": ["女儿拜拜", "女儿走啦"],
                "leave_fallback": "拜拜～",
                "max_chars": 40,
                "recent_turns": 5,
                "memory_text": "# 注释\n爸爸喜欢喝茶\n",
            }
        )
        self.assertEqual(saved["card"]["start_words"], ["女儿来啦"])
        self.assertEqual(saved["card"]["max_chars"], 40)
        self.assertEqual(saved["memory_text"], "# 注释\n爸爸喜欢喝茶\n")
        self.assertEqual(self.plugin._daughter_card.name, "小满")
        self.assertEqual(d.load_memory(self.data_root), ["爸爸喜欢喝茶"])
        # 手动离场
        self.plugin._daughter_state.active = True
        after = self.plugin.daughter_force_exit()
        self.assertFalse(after["state"]["active"])
        self.assertFalse(self.plugin._daughter_state.active)

    def test_memory_payload_tidy_and_delete(self):
        self._boot()
        plugin = self.plugin
        dm.merge_facts(self.data_root, [{"text": "爸爸喜欢喝乌龙茶", "importance": 4}])
        payload = plugin.daughter_memory_payload()
        self.assertTrue(payload["enabled"])
        self.assertEqual(payload["counts"]["facts"], 1)
        fact_id = payload["facts"][0]["id"]
        after = plugin.daughter_memory_delete("facts", fact_id)
        self.assertEqual(after["counts"]["facts"], 0)

    def test_memory_tidy_worker_extracts_facts_and_reflections(self):
        self._boot()
        plugin = self.plugin
        plugin.llm_endpoint = mock.Mock()
        # 整理任务同样受 18-21 点总闸限制：固定手动放行，结果不随运行时刻变化
        plugin._manual_llm_until = time.time() + 600
        now = time.time()
        plugin.store.append_turns(
            [
                Turn(ts=now, text="爸爸最近在学 ESP32", role="user", speaker=""),
                Turn(ts=now, text="姐姐答应周末带我去公园", role="assistant", speaker="猫娘"),
            ]
        )
        dm.merge_facts(
            self.data_root,
            [
                {"text": "爸爸周一加班到很晚", "importance": 3},
                {"text": "姐姐周末带她去公园", "importance": 3},
                {"text": "家里新买了草莓", "importance": 3},
                {"text": "爸爸爱吃甜的", "importance": 3},
                {"text": "姐姐在学做饭", "importance": 3},
                {"text": "周末一起看电影", "importance": 3},
            ],
        )
        replies = iter(
            [
                ("- 爸爸最近在学 ESP32（重要性：4）\n- 姐姐答应周末带我去公园", ""),
                ("- 爸爸和姐姐都愿意陪她玩", ""),
            ]
        )
        with mock.patch.object(
            PLUGIN_MODULE.llm_mod, "chat_completion", side_effect=lambda *a, **k: next(replies)
        ):
            plugin._daughter_memory_tidy_worker()
        self.assertFalse(plugin._daughter_tidy_job.get("running", False))
        self.assertGreaterEqual(len(dm.load_facts(self.data_root)), 7)
        self.assertGreaterEqual(len(dm.load_reflections(self.data_root)), 1)

    def test_worker_recall_uses_manual_memory(self):
        self._boot()
        with mock.patch.object(self.plugin, "_daughter_spawn"):
            self._say("女儿回来啦")
        self.plugin._daughter_state.active = True
        self.plugin._daughter_state.last_spoke_ts = 0.0
        self.plugin.llm_endpoint = mock.Mock()
        # 模型总闸固定为手动放行，避免测试结果随 18-21 点窗口变化
        self.plugin._manual_llm_until = time.time() + 600
        d.save_memory_text(self.data_root, "爸爸喜欢喝乌龙茶\n")
        with (
            mock.patch.object(
                PLUGIN_MODULE.llm_mod, "chat_completion", return_value=("小满：好呀", "")
            ) as call,
            mock.patch.object(self.plugin, "_push_message_compat", return_value={"submitted": True}),
        ):
            self.plugin._daughter_worker(
                "interject", self.plugin._daughter_token, self.plugin._turn_seq
            )
        self.assertIn("爸爸喜欢喝乌龙茶", call.call_args.args[1])

    def test_worker_timeout_stays_silent(self):
        self._boot()
        with mock.patch.object(self.plugin, "_daughter_spawn"):
            self._say("女儿回来啦")
        self.plugin._daughter_state.active = True
        self.plugin._daughter_state.last_spoke_ts = 0.0
        fake = mock.Mock()
        self.plugin.llm_endpoint = fake
        with (
            mock.patch.object(PLUGIN_MODULE.llm_mod, "chat_completion", return_value=(None, "timeout")),
            mock.patch.object(self.plugin, "_push_message_compat") as push,
        ):
            self.plugin._daughter_worker("interject", self.plugin._daughter_token, self.plugin._turn_seq)
        push.assert_not_called()


if __name__ == "__main__":
    unittest.main()
