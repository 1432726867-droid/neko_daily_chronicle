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

    def test_append_host_snapshot_dedupes_clauses_and_previous_wording(self) -> None:
        """宿主滚动摘要按小句去重：换个措辞重写旧事不重抄，只追加真正新增的小句。"""

        memo_mod.write_preface(self.store, "2026-12-18", "2026年12月18日傍晚，两人去露营了。")
        first = memo_mod.append_host_snapshot(
            self.store,
            "2026-12-18",
            "先前对话的备忘录: 2026年12月18日晚，两人在营地搭帐篷，哥哥哼着歌哄黄豆粉，随后一起生了火。",
        )
        self.assertTrue(first["added"], first)
        text = memo_mod.read(self.store, "2026-12-18")
        self.assertIn("搭帐篷", text)
        self.assertIn("一起生了火", text)
        self.assertEqual(text.count("露营"), 1)

        # 宿主换措辞重写同一段并新增一句：旧内容不再出现，只多出新小句
        second = memo_mod.append_host_snapshot(
            self.store,
            "2026-12-18",
            "先前对话的备忘录: 傍晚两人一起去露营，在营地支起帐篷，哥哥唱着歌哄黄豆粉，之后生了火堆，半夜还煮了热牛奶。",
        )
        self.assertTrue(second["added"], second)
        text = memo_mod.read(self.store, "2026-12-18")
        self.assertEqual(text.count("露营"), 1)
        self.assertEqual(text.count("帐篷"), 1)
        self.assertEqual(text.count("生了火"), 1)
        self.assertEqual(text.count("热牛奶"), 1)

        # 同样的快照第三次来：什么都不加
        before = memo_mod.read(self.store, "2026-12-18")
        third = memo_mod.append_host_snapshot(
            self.store,
            "2026-12-18",
            "先前对话的备忘录: 傍晚两人一起去露营，在营地支起帐篷，哥哥唱着歌哄黄豆粉，之后生了火堆，半夜还煮了热牛奶。",
        )
        self.assertFalse(third["added"])
        self.assertEqual(memo_mod.read(self.store, "2026-12-18"), before)

    def test_append_host_snapshot_backfills_snapshot_only_content(self) -> None:
        """快照里出现过、但备忘录没收下的内容必须能补进来（不能拿"上次快照"当去重池）。"""

        memo_mod.write_preface(self.store, "2026-12-18", "傍晚两人去露营了。")
        snapshot = "先前对话的备忘录: 两人在营地搭帐篷，哥哥哼着歌哄黄豆粉，随后一起生了火。"
        # 模拟首抓只留了前情提要：整段快照当时没入库
        self.assertNotIn("帐篷", memo_mod.read(self.store, "2026-12-18"))
        result = memo_mod.append_host_snapshot(self.store, "2026-12-18", snapshot)
        self.assertTrue(result["added"], result)
        text = memo_mod.read(self.store, "2026-12-18")
        self.assertIn("搭帐篷", text)
        self.assertIn("一起生了火", text)
        self.assertEqual(text.count("露营"), 1)

    def test_hidden_archive_keeps_original_records_out_of_sight(self) -> None:
        """对话重构前把原记录挪进同文件隐藏区：读不到、不显示，写回/恢复都不丢。"""

        memo_mod.write_preface(self.store, "2026-12-18", "之前的事。")
        memo_mod.append_records(self.store, "2026-12-18", "- 14:30 哥哥吃了蛋糕")
        archived = memo_mod.archive_records(self.store, "2026-12-18")
        self.assertIn("哥哥吃了蛋糕", archived)
        # 可见区只剩前情提要，归档区还在
        visible = memo_mod.read(self.store, "2026-12-18")
        self.assertNotIn("哥哥吃了蛋糕", visible)
        self.assertIn("之前的事", visible)
        self.assertIn("哥哥吃了蛋糕", memo_mod.read_archived(self.store, "2026-12-18"))
        # 界面整段保存可见文本，不能把隐藏存档冲掉
        memo_mod.write(self.store, "2026-12-18", "【当天记录】\n- 对话重构的新记录")
        self.assertNotIn("哥哥吃了蛋糕", memo_mod.read(self.store, "2026-12-18"))
        self.assertIn("哥哥吃了蛋糕", memo_mod.read_archived(self.store, "2026-12-18"))
        # 再次归档不覆盖最早那份原记录
        memo_mod.archive_records(self.store, "2026-12-18")
        self.assertIn("哥哥吃了蛋糕", memo_mod.read_archived(self.store, "2026-12-18"))
        # 恢复：原记录回到可见区，隐藏区清空
        self.assertTrue(memo_mod.restore_archived(self.store, "2026-12-18"))
        restored = memo_mod.read(self.store, "2026-12-18")
        self.assertIn("哥哥吃了蛋糕", restored)
        self.assertEqual(memo_mod.read_archived(self.store, "2026-12-18"), "")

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

    def test_fetch_memo_first_is_preface_then_snapshot_appended(self) -> None:
        """备忘录只抄宿主 system 记录：首次→前情提要，之后新增内容去重追加，不拿对话概括。"""

        self._boot()
        self.plugin.user_data_root = self.user_root
        snapshot = {"text": "先前对话的备忘录: 昨天他们搭好了帐篷。"}

        with mock.patch.object(
            PLUGIN_MODULE.host_store, "read_system_memo", lambda *a, **k: snapshot["text"]
        ):
            first = asyncio.run(self.plugin._fetch_memo_once())
            day = first["day"]
            text = memo_mod.read(self.plugin.store, day)
            self.assertIn("【前情提要】", text)
            self.assertIn("搭好了帐篷", text)
            self.assertNotIn("【当天记录】", text)

            # 同一份快照再抓：一个字都不多
            same = asyncio.run(self.plugin._fetch_memo_once())
            self.assertFalse(same.get("added"))
            self.assertEqual(memo_mod.read(self.plugin.store, day), text)

            # 宿主滚动摘要里多了一句新的：只追加这句，旧句不重抄，也不从对话生成
            snapshot["text"] = (
                "先前对话的备忘录: 昨天他们搭好了帐篷，还生了火。今天中午吃了草莓蛋糕。"
            )
            self._seed_today_turns()
            second = asyncio.run(self.plugin._fetch_memo_once())
            self.assertTrue(second.get("added"), second)
            text = memo_mod.read(self.plugin.store, day)
            self.assertIn("【当天记录】", text)
            self.assertIn("草莓蛋糕", text)
            self.assertEqual(text.count("搭好了帐篷"), 1)
            self.assertEqual(text.count("生了火"), 1)
            # 当天记录里不该出现对话原文
            self.assertNotIn("蛋糕上的草莓全被我吃了", text)

            third = asyncio.run(self.plugin._fetch_memo_once())
            self.assertFalse(third.get("added"))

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

    def test_fetch_memo_first_snapshot_seeds_whole_records(self) -> None:
        """首抓：尾部约 100 字进【前情提要】，原文其余小句当场全部进【当天记录】。"""

        self._boot()
        self.plugin.user_data_root = self.user_root
        early = "，".join(
            [
                "清早哥哥熬了一锅粥",
                "中午两人去公园散步",
                "下午一起修好了风筝",
                "雨停后院子里晒被子",
                "屋后小路上追蜻蜓",
                "午后太阳照在木地板上",
                "她抱着小鱼干睡了一会儿",
                "他切了半颗草莓拌酸奶",
                "傍晚前把晒的衣服收回来",
                "他给她扎了小辫子",
            ]
        )
        tail = "傍晚两人一起把帐篷收好，回家路上买了草莓蛋糕。"
        snapshot = {"text": f"先前对话的备忘录: {early}。{tail}"}
        with mock.patch.object(
            PLUGIN_MODULE.host_store, "read_system_memo", lambda *a, **k: snapshot["text"]
        ):
            first = asyncio.run(self.plugin._fetch_memo_once())
            self.assertTrue(first.get("seeded"), first)
            day = first["day"]
            text = memo_mod.read(self.plugin.store, day)
            preface, records = memo_mod.split_sections(text)
            self.assertIn("草莓蛋糕", preface)
            # 前情提要最多向前找 200 字取整句，再往前的内容必须进【当天记录】
            self.assertIn("清早哥哥熬了一锅粥", records)
            self.assertNotIn("清早哥哥熬了一锅粥", preface)

            # 同一份快照再抓：不重复追加
            again = asyncio.run(self.plugin._fetch_memo_once())
            self.assertFalse(again.get("added"), again)
            self.assertEqual(memo_mod.read(self.plugin.store, day), text)

    def test_memo_tick_fetches_when_host_store_signature_changes(self) -> None:
        """宿主对话存储签名一变就抓一次，不必等 30 分钟；没变就没动作。"""

        self._boot()
        self.plugin.user_data_root = self.user_root
        self.plugin._booted_at = 0.0
        host_dir = self.user_root / "memory" / "YUI"
        host_dir.mkdir(parents=True)
        recent = host_dir / "recent.json"
        recent.write_text("[]", encoding="utf-8")
        snapshot = {"text": "先前对话的备忘录: 昨天他们搭好了帐篷。"}
        reads = {"count": 0}

        def _read(*_args, **_kwargs):
            reads["count"] += 1
            return snapshot["text"]

        with mock.patch.object(PLUGIN_MODULE.host_store, "read_system_memo", _read):
            asyncio.run(self.plugin.memo_tick())
            self.assertEqual(reads["count"], 1, "第一次见到宿主存储应先抓一次")

            asyncio.run(self.plugin.memo_tick())
            self.assertEqual(reads["count"], 1, "签名没变、也没到 30 分钟，不该抓")

            recent.write_text(
                '[{"type": "human", "data": {"content": [{"text": "今天吃了草莓蛋糕"}]}}]',
                encoding="utf-8",
            )
            asyncio.run(self.plugin.memo_tick())
            self.assertEqual(reads["count"], 2, "宿主存储签名变了应立即抓")

    def test_missing_host_memory_surfaces_hint(self) -> None:
        """抓不到宿主记忆时，抓取结果与诊断状态都要带一句可照做的提示。"""

        self._boot()
        self.plugin.user_data_root = self.user_root
        result = asyncio.run(self.plugin._fetch_memo_once())
        self.assertEqual(result.get("reason"), "no_system_memo")
        self.assertIn("memory_store_root", str(result.get("hint") or ""))

        capture = self.plugin._capture_status()
        self.assertEqual(capture["host_memory"]["reason"], "not_found")
        self.assertIn("memory_store_root", str(capture.get("host_memory_hint") or ""))

    def test_fetch_trigger_counts_turns_and_resets_both_clocks(self) -> None:
        """抓一次就重新开始数：满 MEMO_TURN_TRIGGER 条先抓，抓完条数与 30 分钟时间一起归零。"""

        self._boot()
        self.plugin.user_data_root = self.user_root
        self.plugin._booted_at = 0.0  # 绕开启动静默期
        trigger = PLUGIN_MODULE.MEMO_TURN_TRIGGER
        snapshot = {"text": "先前对话的备忘录: 昨天他们搭好了帐篷。"}
        reads = {"count": 0}

        def _read(*_args, **_kwargs):
            reads["count"] += 1
            return snapshot["text"]

        def _turns(count: int, start: int = 0):
            now = time.time()
            return [
                Turn(
                    ts=now,
                    text=f"第{i}句测试对话",
                    role=("user" if i % 2 else "assistant"),
                    speaker="",
                )
                for i in range(start, start + count)
            ]

        with mock.patch.object(PLUGIN_MODULE.host_store, "read_system_memo", _read):
            # 待抓条数与上次抓取时间按角色档案各记一份（单角色时键是当前档案名）
            archive = self.plugin._current_archive()
            asyncio.run(self.plugin._fetch_memo_once())
            self.assertEqual(reads["count"], 1)
            self.assertEqual(self.plugin._memo_pending_turns.get(archive, 0), 0)

            self.plugin._ingest(_turns(trigger - 1))
            self.assertEqual(self.plugin._memo_pending_turns.get(archive, 0), trigger - 1)
            asyncio.run(self.plugin.memo_tick())
            self.assertEqual(reads["count"], 1, f"不满 {trigger} 条、也没到 30 分钟，不该抓")

            self.plugin._ingest(_turns(1, start=trigger - 1))
            self.assertEqual(self.plugin._memo_pending_turns.get(archive, 0), trigger)
            asyncio.run(self.plugin.memo_tick())
            self.assertEqual(reads["count"], 2, f"满 {trigger} 条应立刻抓一次")
            self.assertEqual(
                self.plugin._memo_pending_turns.get(archive, 0), 0, "抓完待抓条数应清零"
            )

            # 按条数抓过之后，30 分钟从这次抓取重新算：紧接着再拍一次不会再抓
            asyncio.run(self.plugin.memo_tick())
            self.assertEqual(reads["count"], 2)

            # 条数没涨，但距上次抓取已满 30 分钟：这一次也要抓，抓完条数同样清零
            self.plugin._ingest(_turns(3, start=trigger))
            archive = self.plugin._current_archive()
            self.plugin._memo_last_fetch_ts[archive] = time.time() - 1801
            asyncio.run(self.plugin.memo_tick())
            self.assertEqual(reads["count"], 3, "满 30 分钟应抓一次")
            self.assertEqual(
                self.plugin._memo_pending_turns.get(archive, 0), 0, "时间线抓完也要清零条数"
            )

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


class MemoSufficiencyTests(unittest.TestCase):
    def test_expected_length_table(self):
        self.assertEqual(memo_mod.expected_memo_chars(29), 0)
        self.assertEqual(memo_mod.expected_memo_chars(30), 120)
        self.assertEqual(memo_mod.expected_memo_chars(60), 240)
        self.assertEqual(memo_mod.expected_memo_chars(120), 480)
        self.assertEqual(
            memo_mod.expected_memo_chars(1000), memo_mod.MEMO_MIN_CHARS_CAP
        )

    def test_sufficiency(self):
        self.assertEqual(memo_mod.memo_is_sufficient("", 60), (False, "memo_empty"))

        preface_only = memo_mod.compose("很长的前情提要", "")
        ok, reason = memo_mod.memo_is_sufficient(preface_only, 60)
        self.assertFalse(ok)
        self.assertEqual(reason, "memo_preface_only")

        short = memo_mod.compose("前情", "- 一起烤鱼")
        ok, reason = memo_mod.memo_is_sufficient(short, 60)
        self.assertFalse(ok)
        self.assertTrue(reason.startswith("memo_too_short"), reason)

        long = memo_mod.compose("前情", "- " + "一起烤鱼，火很小，鱼烤得很香。" * 20)
        ok, reason = memo_mod.memo_is_sufficient(long, 60)
        self.assertTrue(ok, reason)


class MemoClusterTests(unittest.TestCase):
    """备忘录整理：本地聚类 + 只让模型合并重复的那几簇。"""

    RECORDS = "\n".join(
        [
            "- 下午和猫娘在营地烤了小鱼，她很喜欢",
            "- 下午和猫娘在营地烤了小鱼，她吃得很开心",
            "- 傍晚去湖边散步，风很大",
            "- 主人说想把放映厅的小窗拖大",
            "- 主人说想把放映厅的小窗拖大一点",
        ]
    )

    def test_plan_clusters_groups_duplicates_only(self):
        segments, clusters = memo_mod.plan_clusters(self.RECORDS)
        self.assertEqual(len(clusters), 2)
        # 独一份的句子不进簇，原样保留
        self.assertNotIn("傍晚去湖边散步，风很大", sum(clusters, []))
        self.assertEqual(len(segments), 5)
        self.assertEqual([kind for kind, _ in segments], ["cluster", "cluster", "keep", "cluster", "cluster"])

    def test_plan_clusters_skips_short_fragments(self):
        # 「嗯」「好」这类碎片不参与聚类，避免把短句并进长句
        segments, clusters = memo_mod.plan_clusters("- 嗯\n- 嗯")
        self.assertEqual(clusters, [])
        self.assertEqual([kind for kind, _ in segments], ["keep", "keep"])

    def test_apply_clusters_keeps_order_and_position(self):
        segments, clusters = memo_mod.plan_clusters(self.RECORDS)
        merged = ["下午和猫娘在营地烤了小鱼，她吃得很开心", "主人说想把放映厅的小窗拖大一点"]
        out = memo_mod.apply_clusters(segments, clusters, merged)
        lines = out.splitlines()
        self.assertEqual(len(lines), 3)
        self.assertEqual(lines[1], "- 傍晚去湖边散步，风很大")
        self.assertTrue(lines[0].startswith("- 下午和猫娘在营地烤了小鱼"))
        self.assertTrue(lines[2].startswith("- 主人说想把放映厅的小窗拖大"))

    def test_no_duplicates_means_no_clusters(self):
        segments, clusters = memo_mod.plan_clusters(
            "- 早上去看了油菜花\n- 下午在书店待了很久\n- 晚上和猫娘一起煮了汤"
        )
        self.assertEqual(clusters, [])
        self.assertTrue(all(kind == "keep" for kind, _ in segments))

    def test_cluster_task_and_parser_roundtrip(self):
        _segments, clusters = memo_mod.plan_clusters(self.RECORDS)
        task = PLUGIN_MODULE.tasks_mod.memo_cluster_task("2026-12-30", clusters)
        self.assertIn("严格输出 2 行", task)
        self.assertIn("第 1 组", task)
        self.assertIn("第 2 组", task)
        merged = PLUGIN_MODULE.tasks_mod.parse_cluster_merges(
            "1. 下午和猫娘在营地烤了小鱼，她吃得很开心\n2. 主人说想把放映厅的小窗拖大一点", 2
        )
        self.assertEqual(len(merged or []), 2)

    def test_parser_rejects_incomplete_output(self):
        # 少一组就整次作废：宁可保留原文，也不写回缺内容的半成品
        self.assertIsNone(PLUGIN_MODULE.tasks_mod.parse_cluster_merges("1. 只有一组", 2))
        self.assertIsNone(PLUGIN_MODULE.tasks_mod.parse_cluster_merges("", 1))
        self.assertIsNone(PLUGIN_MODULE.tasks_mod.parse_cluster_merges("随便说点什么", 1))


if __name__ == "__main__":
    unittest.main()
