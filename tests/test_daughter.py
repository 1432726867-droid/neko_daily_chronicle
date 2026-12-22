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

    def test_build_prompt_has_memory_and_context(self):
        card = d.DaughterCard()
        prompt = d.build_prompt(
            card,
            ["爸爸最近在学 ESP32"],
            ["哥哥：我回来啦", "黄豆粉：欢迎回家～"],
            kind="interject",
            master_name="哥哥",
            catgirl_name="黄豆粉",
            now_ts=time.time(),
        )
        self.assertIn("你记得的事", prompt)
        self.assertIn("爸爸最近在学 ESP32", prompt)
        self.assertIn("哥哥：我回来啦", prompt)
        self.assertIn("凑过来", prompt)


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
            # 启动词说完不当场出声
            self.assertEqual(spawned, [])
            # 已在场时重复说启动词：不改状态、不当轮开口
            self.assertEqual(self._say("女儿回来啦，女儿来啦")["ignored"], "already_active")
            self.assertEqual(spawned, [])
            # 退出词：离场并发起一句离场的话
            self.assertEqual(self._say("好了女儿去玩吧"), {"exit": "女儿去玩吧"})
            self.assertFalse(self.plugin._daughter_state.active)
            self.assertEqual(spawned, ["leave"])

    def test_active_turn_schedules_one_interjection_with_cooldown(self):
        self._boot()
        spawned = []
        with mock.patch.object(self.plugin, "_daughter_spawn", side_effect=lambda k, t, s, *rest: spawned.append((k, t, s))):
            self._say("女儿出来玩")
            res = self._say("今天晚饭吃什么")
            self.assertEqual(res, {"interject": True})
            self.assertEqual([k for k, _, _ in spawned], ["interject"])
            self.plugin._daughter_state.last_spoke_ts = time.time()
            self.assertEqual(self._say("我想吃面"), {"cooldown": True})
            self.assertEqual(len(spawned), 1)

    def test_pending_kept_within_three_rounds_then_replaced(self):
        self._boot()
        spawned = []
        with mock.patch.object(self.plugin, "_daughter_spawn", side_effect=lambda k, t, s, *r: spawned.append((k, t, s))):
            self._say("女儿回来啦")
            self.plugin._turn_seq = 1
            self.assertEqual(self._say("第一句"), {"interject": True})
            self.plugin._turn_seq = 2
            self.assertEqual(self._say("第二句"), {"pending": True})
            self.plugin._turn_seq = 3
            self.assertEqual(self._say("第三句"), {"pending": True})
            self.plugin._turn_seq = 4  # 距第一次调度已过 3 轮，旧生成作废，重新开一次
            self.assertEqual(self._say("第四句"), {"interject": True})
            self.assertEqual(len(spawned), 2)

    def test_new_user_message_invalidates_old_token(self):
        self._boot()
        with mock.patch.object(self.plugin, "_daughter_spawn"):
            self._say("女儿回来啦")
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
        # 模拟重载：新实例读同一个数据目录，不应在启动时出声
        plugin2 = PLUGIN_MODULE.NekoDailyChroniclePlugin(self.ctx)
        with mock.patch.object(plugin2, "_daughter_spawn") as spawn2:
            self._boot(ctx=self.ctx, plugin=plugin2)
            self.assertTrue(plugin2._daughter_state.active)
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
        token = self.plugin._daughter_token
        fake = mock.Mock()
        fake.describe.return_value = {"model": "x"}
        self.plugin.llm_endpoint = fake
        with (
            mock.patch.object(PLUGIN_MODULE.llm_mod, "chat_completion", return_value=("小满：爸爸你回来啦！\n下一句不要", "")),
            mock.patch.object(self.plugin, "_push_message_compat", return_value={"submitted": True}) as push,
        ):
            self.plugin._daughter_worker("interject", token, self.plugin._turn_seq)
        push.assert_called_once()
        kwargs = push.call_args.kwargs
        self.assertEqual(kwargs["visibility"], ["chat"])
        self.assertEqual(kwargs["ai_behavior"], "respond")
        self.assertEqual(kwargs["parts"][0]["text"], "小满：爸爸你回来啦！")
        today_texts = [t.text for t in self.plugin.store.load_turns(time.strftime("%Y-%m-%d"))]
        self.assertIn("爸爸你回来啦！", today_texts)

    def test_worker_discards_when_token_stale(self):
        self._boot()
        with mock.patch.object(self.plugin, "_daughter_spawn"):
            self._say("女儿回来啦")
        self.plugin._daughter_state.active = True
        self.plugin._daughter_state.last_spoke_ts = 0.0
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