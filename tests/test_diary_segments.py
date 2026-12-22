# -*- coding: utf-8 -*-
"""分段写日记的提示词：前缀必须稳定（DeepSeek 缓存命中靠的就是逐字节相同）。"""

from __future__ import annotations

import pathlib
import tempfile
import unittest

from chronicle import diary as diary_mod
from chronicle import material as material_mod
from chronicle import tasks as tasks_mod
from chronicle.config import ChronicleConfig
from chronicle.models import ROLE_USER, Turn


class _Cfg:
    master_name = "哥哥"
    catgirl_name = "黄豆粉"
    diary_style = "first_person"
    diary_language = "zh-CN"
    diary_word_limit = 400
    diary_source = "memor"
    llm_max_chars = 24000


class DiarySegmentPromptTests(unittest.TestCase):
    def setUp(self) -> None:
        self.cfg = _Cfg()
        self.turns = [
            Turn(ts=1764900000.0, text="我们去买小鱼干吧", role=ROLE_USER),
            Turn(ts=1764900060.0, text="好呀，本喵要吃十条喵"),
        ]
        self.stats = diary_mod.analyze_day("2026-12-03", self.turns, self.cfg)

    def test_system_prompt_is_stable_across_days(self) -> None:
        first = diary_mod.diary_system_prompt(self.cfg)
        second = diary_mod.diary_system_prompt(self.cfg)
        self.assertEqual(first, second)
        self.assertIn("黄豆粉", first)

    def test_material_block_is_byte_identical_for_same_day(self) -> None:
        a = diary_mod.build_material_block(
            "2026-12-03", self.turns, self.stats, self.cfg, memo="- 买了小鱼干"
        )
        b = diary_mod.build_material_block(
            "2026-12-03", self.turns, self.stats, self.cfg, memo="- 买了小鱼干"
        )
        self.assertEqual(a, b)
        self.assertIn("【当天对话原话】", a)
        self.assertIn("买小鱼干", a)

    def test_tasks_differ_only_in_tail(self) -> None:
        first = diary_mod.build_segment_task(1, 3, "1. 上午买鱼")
        second = diary_mod.build_segment_task(2, 3, "2. 下午回家")
        self.assertNotEqual(first, second)
        self.assertIn("第 1/3 段", first)
        self.assertIn("第 2/3 段", second)
        self.assertIn("1. 上午买鱼", first)
        self.assertNotIn("2. 下午回家", first)

    def test_outline_task_asks_for_short_list(self) -> None:
        task = diary_mod.build_outline_task(segments=3)
        self.assertIn("3 段", task)
        self.assertIn("不要抒情", task)

    def test_parse_outline_takes_numbered_lines_only(self) -> None:
        raw = "以下是时间线：\n1. 13:20-18:40 家里聊天\n2. 18:40-19:43 电梯里出发\n3. 19:43-23:36 车上\n祝写作顺利"
        lines = diary_mod.parse_outline(raw, 3)
        self.assertEqual(len(lines), 3)
        self.assertIn("13:20-18:40", lines[0])
        self.assertIn("19:43-23:36", lines[2])
        # 行数不够就返回空，让调用方退回整篇生成，而不是塞空提示
        self.assertEqual(diary_mod.parse_outline("1. 只有一段", 3), [])

    def test_segment_task_sees_boundaries_and_previous_text(self) -> None:
        outline = ["1. 上午买鱼", "2. 下午回家", "3. 晚上睡觉"]
        task = diary_mod.build_segment_task(
            2, 3, outline[1], outline_lines=outline, previous_text="上午我们一起买了小鱼干。"
        )
        self.assertIn("只写日记的第 2/3 段", task)
        self.assertIn("1. 上午买鱼", task)
        self.assertIn("3. 晚上睡觉", task)
        self.assertIn("不要重复里面的情节", task)
        self.assertIn("上午我们一起买了小鱼干。", task)
        # 前一段不存在时不出现前文块
        first = diary_mod.build_segment_task(1, 3, outline[0], outline_lines=outline)
        self.assertNotIn("已写好的前文", first)

    def test_config_defaults_enable_segments(self) -> None:
        cfg = ChronicleConfig.from_mapping({})
        self.assertEqual(cfg.diary_segments, 3)
        self.assertGreaterEqual(cfg.llm_timeout_seconds, 120.0)

    def test_segment_budget_and_prompt_respect_total_limit(self) -> None:
        cfg = _Cfg()
        budget = tasks_mod.diary_segment_budget(cfg, 3)
        self.assertLessEqual(budget * 3, 400)
        self.assertGreaterEqual(budget, 40)
        task = tasks_mod.diary_segment_task(cfg, 1, 3, "1. 上午买鱼", chars=budget)
        self.assertIn("全篇日记正文合计不超过 400 字", task)
        outline_task = tasks_mod.diary_outline_task(cfg, segments=3)
        self.assertIn("400 字", outline_task)
        full = tasks_mod.diary_full_task(cfg)
        self.assertIn("不超过 400 字", full)

    def test_compose_diary_clamps_body_to_word_limit(self) -> None:
        cfg = _Cfg()
        long_body = "今天我们一起买了好多小鱼干。" * 40
        raw = f"心情：开心\n关键词：小鱼干\n---\n{long_body}"
        markdown, info = diary_mod.compose_diary(
            "2026-12-03", self.turns, cfg, llm_raw=raw, llm_model="stub"
        )
        self.assertEqual(info["engine"], "llm")
        body = markdown.split("---", 1)[1].split("### 当天数据", 1)[0].strip()
        self.assertLessEqual(len(body), 400)

    def test_memo_echo_lines_are_filtered(self) -> None:
        raw_turn = "哥哥！你终于忙完啦喵！本喵刚才变成猫咪乖乖等了你七分钟哦！"
        cleaned = (
            "- 13:19 黄豆粉：哥哥！你终于忙完啦喵！本喵刚才变成猫咪乖乖等了你七分钟哦！\n"
            "- 13:30 哥哥和黄豆粉一起看了昨天的照片，发现红薯比脑袋还大。"
        )
        kept = tasks_mod.filter_memo_echo(cleaned, [raw_turn])
        self.assertNotIn("黄豆粉：", kept)
        self.assertIn("一起看了昨天的照片", kept)


class DayMaterialTests(unittest.TestCase):
    """素材包是缓存命中的地基：必须可复现、落盘后不再变。"""

    def setUp(self) -> None:
        self.cfg = _Cfg()
        self.turns = [
            Turn(ts=1764900000.0, text="我们去买小鱼干吧", role=ROLE_USER),
            Turn(ts=1764900060.0, text="好呀，本喵要吃十条喵"),
        ]
        self.stats = diary_mod.analyze_day("2026-12-03", self.turns, self.cfg)

    def test_build_is_reproducible(self) -> None:
        a = material_mod.build(
            "2026-12-03", self.turns, self.stats, self.cfg, memo="- 买小鱼干"
        )
        b = material_mod.build(
            "2026-12-03", self.turns, self.stats, self.cfg, memo="- 买小鱼干"
        )
        self.assertEqual(a, b)
        self.assertEqual(material_mod.digest(a), material_mod.digest(b))
        self.assertIn("【素材包", a)

    def test_load_or_build_never_rewrites(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = pathlib.Path(tmp)
            first, sha_first, created = material_mod.load_or_build(
                root, "2026-12-03", lambda: "原始素材"
            )
            self.assertTrue(created)
            # 第二次即使 builder 给出不同内容，也必须读回同一份
            second, sha_second, created_again = material_mod.load_or_build(
                root, "2026-12-03", lambda: "被改过的素材"
            )
            self.assertFalse(created_again)
            self.assertEqual(first, second)
            self.assertEqual(sha_first, sha_second)

    def test_system_prompt_has_no_day_specific_text(self) -> None:
        # 日期/心情出现在 system 里会让前缀每天都不同，缓存全废
        self.assertNotIn("2026", tasks_mod.SYSTEM)
        self.assertNotIn("心情", tasks_mod.SYSTEM)

    def test_parsers(self) -> None:
        self.assertEqual(tasks_mod.parse_title("「小鱼干之夜」\n多余的话"), "小鱼干之夜")
        memo = tasks_mod.parse_memo("1. 买了小鱼干\n- 看了电影\n\n")
        self.assertIn("- 买了小鱼干", memo)
        self.assertIn("- 看了电影", memo)
        self.assertEqual(tasks_mod.parse_cards("无"), {"cards": []})


if __name__ == "__main__":
    unittest.main()
