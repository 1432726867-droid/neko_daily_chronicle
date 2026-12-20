# -*- coding: utf-8 -*-
"""备忘录新结构：前情提要 + 当天记录（对话生成 / 无模型去重兜底），以及日记只递正文。"""

from __future__ import annotations

import asyncio
import time
import unittest
from unittest import mock

from chronicle import memo as memo_mod
from chronicle.models import Turn
from tests.test_entry_smoke import PLUGIN_MODULE


class MemoSectionTests(unittest.TestCase):
    def setUp(self) -> None:
        import pathlib
        import tempfile

        from chronicle.config import ChronicleConfig
        from chronicle.store import ChronicleStore

        self._tmp = tempfile.TemporaryDirectory()
        self.root = pathlib.Path(self._tmp.name)
        self.cfg = ChronicleConfig.from_mapping({})
        self.store = ChronicleStore(self.root, self.cfg)

    def tearDown(self) -> None:
        try:
            self.store.meta.close()
        except Exception:
            pass
        self._tmp.cleanup()

    def test_first_snapshot_is_preface_and_never_overwritten(self) -> None:
        first = memo_mod.write_preface(self.store, "2026-12-18", "先前对话的备忘录: 昨天去露营了。")
        self.assertTrue(first["added"])
        text = memo_mod.read(self.store, "2026-12-18")
        self.assertEqual(
            text, "【前情提要】\n先前对话的备忘录: 昨天去露营了。"
        )
        # 第二条快照不再覆盖前情提要，也不该直接写进前情提要
        again = memo_mod.write_preface(self.store, "2026-12-18", "别的内容")
        self.assertFalse(again["added"])
        self.assertEqual(memo_mod.read(self.store, "2026-12-18"), text)

    def test_append_deduped_skips_seen_sentences_even_if_rewritten(self) -> None:
        memo_mod.write_preface(
            self.store, "2026-12-18",
            "先前对话的备忘录: 昨天两人去露营，晚上搭好了帐篷，还生了火。",
        )
        # 宿主把整段改写后重发：只有最后一句是新的
        result = memo_mod.append_deduped(
            self.store, "2026-12-18",
            "先前对话的备忘录: 昨天两人去露营，晚上搭好了帐篷，还生了火。今天中午吃了草莓蛋糕。",
        )
        self.assertTrue(result["added"])
        self.assertIn("草莓蛋糕", memo_mod.read(self.store, "2026-12-18"))
        text = memo_mod.read(self.store, "2026-12-18")
        self.assertEqual(text.count("露营"), 1)
        # 再发一次同样的快照：一个字都不该多
        before = memo_mod.read(self.store, "2026-12-18")
        for _ in range(3):
            same = memo_mod.append_deduped(self.store, "2026-12-18", before)
            self.assertFalse(same["added"])
        self.assertEqual(memo_mod.read(self.store, "2026-12-18"), before)
        self.assertIn("【当天记录】", before)

    def test_append_records_dedupes_and_keeps_structure(self) -> None:
        memo_mod.write_preface(self.store, "2026-12-18", "之前的事。")
        memo_mod.append_records(self.store, "2026-12-18", "- 14:30 哥哥吃了蛋糕\n- 15:00 一起散步")
        memo_mod.append_records(self.store, "2026-12-18", "- 14:30 哥哥吃了蛋糕\n- 16:00 回家")
        text = memo_mod.read(self.store, "2026-12-18")
        self.assertEqual(text.count("14:30 哥哥吃了蛋糕"), 1)
        self.assertIn("16:00 回家", text)
        preface, records = memo_mod.split_sections(text)
        self.assertEqual(preface, "之前的事。")
        self.assertNotIn("前情提要", records)

    def test_memo_paragraphs_skip_preface(self) -> None:
        from tests.test_xubai_l0 import PLUGIN_MODULE

        memo_mod.write_preface(self.store, "2026-12-18", "昨天他们去露营了。")
        memo_mod.append_records(
            self.store,
            "2026-12-18",
            "- 今天中午哥哥带着黄豆粉去吃了草莓蛋糕，奶油沾到了鼻尖上。",
        )
        paras = PLUGIN_MODULE.memo_paragraphs(memo_mod.read(self.store, "2026-12-18"))
        self.assertEqual(len(paras), 1)
        self.assertIn("草莓蛋糕", paras[0])
        self.assertNotIn("露营", paras[0])

    def test_parse_memo_keeps_year(self) -> None:
        from chronicle import tasks

        cleaned = tasks.parse_memo("- 2026年12月17日，哥哥带我去露营。\n1. 2026年12月18日 吃蛋糕")
        self.assertIn("2026年12月17日", cleaned)
        self.assertIn("2026年12月18日", cleaned)


class MemoFlowAndDiaryBodyTests(unittest.TestCase):
    """端到端：抓取宿主备忘录 → 前情提要 / 对话生成 / 去重兜底；日记只递正文。"""

    def setUp(self):
        import os
        import shutil

        from tests.test_entry_smoke import PLUGIN_MODULE as PM
        from tests.test_entry_smoke import (
            _FakeCtx,
            make_temp_dir,
        )

        self.PLUGIN_MODULE = PM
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
        for name in ("NEKO_DATA_DIR", "NEKO_USER_DATA_DIR"):
            os.environ.pop(name, None)
        config_payload = {
            "chronicle": {
                "diary_engine": "auto",
                "compile_on_startup": False,
                "master_name": "哥哥",
                "catgirl_name": "黄豆粉",
                "spirit_name": "叙白",
            }
        }
        self.ctx = _FakeCtx(self.data_root, config_payload)
        self.plugin = PM.NekoDailyChroniclePlugin(self.ctx)
        self.addCleanup(shutil.rmtree, self.user_root, True)

    def _boot(self):
        async def _run():
            result = await self.plugin.startup()
            if self.plugin._startup_task is not None:
                await self.plugin._startup_task
            return result

        return asyncio.run(_run())

    def _seed_today_turns(self):
        now = time.time()
        turns = [
            Turn(ts=now - 60, text="今天中午我们去吃了草莓蛋糕", role="user", speaker=""),
            Turn(ts=now - 30, text="蛋糕上的草莓全被我吃了喵", role="assistant", speaker=""),
        ]
        self.plugin.store.append_turns(turns)
        self.plugin._turns_cache.clear()
        return turns

    def test_fetch_memo_first_is_preface_then_dialogue_generated(self) -> None:
        self._boot()
        self.plugin.user_data_root = self.user_root
        snapshot = {"text": "先前对话的备忘录: 昨天他们搭好了帐篷。"}
        calls = []

        async def fake_chat(endpoint, prompt, **kwargs):
            calls.append(prompt)
            return "- 12:10 哥哥和黄豆粉一起吃草莓蛋糕，草莓被黄豆粉吃掉了", "", 1

        with mock.patch.object(
            PLUGIN_MODULE.host_store, "read_system_memo", lambda *a, **k: snapshot["text"]
        ), mock.patch.object(PLUGIN_MODULE.llm_mod, "achat_completion_with_retry", fake_chat):
            first = asyncio.run(self.plugin._fetch_memo_once())
            day = first["day"]
            text = memo_mod.read(self.plugin.store, day)
            self.assertIn("【前情提要】", text)
            self.assertIn("搭好了帐篷", text)
            self.assertNotIn("【当天记录】", text)

            # 有了前情提要后，新一轮抓取把前情提要写进游标之前的老对话不算，只总结新增的
            self._seed_today_turns()
            self.plugin.llm_endpoint = PLUGIN_MODULE.llm_mod.LlmEndpoint(
                base_url="http://stub", model="stub"
            )
            with mock.patch.object(self.plugin, "_refresh_llm", lambda: None):
                second = asyncio.run(self.plugin._fetch_memo_once())
            self.assertTrue(second.get("added"), second)
            self.assertEqual(second.get("generated"), 1)
            text = memo_mod.read(self.plugin.store, day)
            self.assertIn("【当天记录】", text)
            self.assertIn("草莓蛋糕", text)
            self.assertIn("搭好了帐篷", text)
            # 宿主快照里的旧句子没有再被追加一遍
            self.assertEqual(text.count("搭好了帐篷"), 1)
            # 没有新对话 → 不再调模型
            with mock.patch.object(self.plugin, "_refresh_llm", lambda: None):
                third = asyncio.run(self.plugin._fetch_memo_once())
            self.assertEqual(third.get("reason"), "no_new_turns")
            self.assertEqual(len(calls), 1)

    def test_fetch_memo_without_model_uses_deduped_fallback(self) -> None:
        self._boot()
        self.plugin.user_data_root = self.user_root
        self.plugin.llm_endpoint = None
        snapshot = {"text": "先前对话的备忘录: 中午一起吃了面条。"}
        with mock.patch.object(
            PLUGIN_MODULE.host_store, "read_system_memo", lambda *a, **k: snapshot["text"]
        ), mock.patch.object(self.plugin, "_refresh_llm", lambda: None):
            first = asyncio.run(self.plugin._fetch_memo_once())
            day = first["day"]
            # 同一份快照重复抓几次：不能堆积
            for _ in range(3):
                asyncio.run(self.plugin._fetch_memo_once())
            text = memo_mod.read(self.plugin.store, day)
            self.assertEqual(text.count("面条"), 1)
            # 快照多了一句新的：只追加新句
            snapshot["text"] = "先前对话的备忘录: 中午一起吃了面条。晚上修好了帐篷。"
            asyncio.run(self.plugin._fetch_memo_once())
            text = memo_mod.read(self.plugin.store, day)
            self.assertEqual(text.count("面条"), 1)
            self.assertEqual(text.count("修好了帐篷"), 1)

    def test_love_diary_delivers_body_only(self) -> None:
        self._boot()
        day = time.strftime("%Y-%m-%d")
        raw = (
            f"# {day} · 日记\n\n"
            "> 😊 开心 ｜ 关键词：草莓 · 蛋糕 · 尾巴\n> \n"
            "> 由 语言模型 （DeepSeek-V4-Flash） 依据当天原话生成；原文见 [`../chapters/x.md`](../chapters/x.md)。\n\n"
            "今天哥哥带我去吃了草莓蛋糕，奶油沾到了鼻尖上。\n\n"
            "晚上我们沿着河边慢慢走回家，风很轻，我攥着他的手指不肯放。\n\n"
            "---\n\n"
            "### 当天数据\n\n"
            "- 对话 120 句（黄豆粉 60 ｜ 哥哥 60）\n"
            "- 时间跨度 13:00 – 23:00\n"
        )
        self.plugin.store.write_diary(day, raw)
        self.plugin.on_chat_message(text=f"爱妻日记 {day}", sender="哥哥")
        pushed = self.plugin.pushed[-1]["parts"][0]["text"]
        self.assertIn("草莓蛋糕，奶油沾到了鼻尖上", pushed)
        self.assertIn("沿着河边慢慢走回家", pushed)
        for forbidden in ("# ", "关键词", "语言模型", "当天数据", "对话 120 句", "时间跨度", "---"):
            self.assertNotIn(forbidden, pushed, forbidden)

        got = asyncio.run(self.plugin.tool_love_diary(date=day))
        self.assertEqual(got["kind"], "love_diary")
        self.assertIn("草莓蛋糕", got["content"])
        for forbidden in ("# ", "关键词", "语言模型", "当天数据"):
            self.assertNotIn(forbidden, got["content"], forbidden)

        # 猫娘日记工具同样只给正文
        asyncio.run(self.plugin.entry_cat_write_diary(text="今天吃到了草莓蛋糕喵～"))
        cat = asyncio.run(self.plugin.tool_read_diary(date=day))
        self.assertEqual(cat["kind"], "cat_diary")
        self.assertEqual(cat["content"], "今天吃到了草莓蛋糕喵～")


if __name__ == "__main__":
    unittest.main()