"""心愿单：写入校验、去重、达成匹配与随机递送。"""

from __future__ import annotations

import pathlib
import shutil
import unittest
import uuid

from chronicle import config as config_mod
from chronicle import models, wishes
from chronicle import store as store_mod

ROOT = pathlib.Path(__file__).resolve().parents[1]
TMP_ROOT = ROOT / ".tmp-tests"
NOW = 1_760_000_000.0
DAY = models.local_day_key(NOW)
LATER = NOW + 5 * 86400


class FixedRandom:
    """固定选第一条，方便验证「换一条」确实排除了上次那条。"""

    def __init__(self, index: int = 0) -> None:
        self.index = index

    def choice(self, seq):
        return seq[self.index % len(seq)]


class WishTests(unittest.TestCase):
    def setUp(self):
        TMP_ROOT.mkdir(parents=True, exist_ok=True)
        self.root = TMP_ROOT / f"wish-{uuid.uuid4().hex[:8]}"
        self.root.mkdir(parents=True)
        self.store = store_mod.ChronicleStore(self.root, config_mod.ChronicleConfig())
        self.store.ensure_dirs()

    def tearDown(self):
        shutil.rmtree(self.root, ignore_errors=True)

    def _write(self, text: str, now: float = NOW):
        return wishes.write(self.store, text, now=now)

    # 1. 正常写入与关键词提取
    def test_write_extracts_keyword(self):
        record, error = self._write("想去海边玩")
        self.assertEqual(error, "")
        self.assertIsNotNone(record)
        self.assertEqual(record["keyword"], "海边")
        self.assertFalse(record["achieved"])
        self.assertEqual(record["created_day"], DAY)

    # 2. 日常小事与吃的直接拒绝
    def test_small_things_rejected(self):
        for text in ("想要亲亲", "想吃蛋糕", "想抱抱你"):
            record, error = self._write(text)
            self.assertIsNone(record)
            self.assertEqual(error, "small_thing")

    # 3. 太短/太长
    def test_length_limits(self):
        self.assertEqual(self._write("看海")[1], "too_short")
        self.assertEqual(self._write("想去" + "很远很远的地方" * 10)[1], "too_long")

    # 4. 重复心愿（含已达成的那条）
    def test_duplicate_rejected(self):
        self.assertEqual(self._write("想去海边玩")[1], "")
        record, error = self._write("想去海边", now=NOW + 86400)
        self.assertIsNone(record)
        self.assertEqual(error, "duplicate")
        record, _ = self._write("想去海边玩", now=NOW + 86400)
        self.assertIsNone(record)
        wishes.achieve(self.store, "海边", now=NOW + 86400)
        record, error = self._write("想去海边玩", now=NOW + 2 * 86400)
        self.assertIsNone(record)
        self.assertEqual(error, "duplicate")

    # 5. 同一天只能写一条
    def test_daily_limit(self):
        self.assertEqual(self._write("想去海边玩")[1], "")
        record, error = self._write("想要一个秋千")
        self.assertIsNone(record)
        self.assertEqual(error, "daily_limit")

    # 6. 未达成最多 12 条
    def test_open_limit(self):
        texts = (
            "想去海边玩",
            "想要一个秋千",
            "想看一场雪",
            "想学弹钢琴",
            "想养一只猫",
            "想去看极光",
            "想坐一次热气球",
            "想去看火山",
            "想去草原骑马",
            "想学做木工",
            "想爬一次雪山",
            "想去沙漠看星星",
        )
        for index, text in enumerate(texts):
            record, error = self._write(text, now=NOW + index * 86400)
            self.assertEqual(error, "")
            self.assertIsNotNone(record)
        record, error = self._write(
            "想做第十三件大事", now=NOW + wishes.OPEN_LIMIT * 86400
        )
        self.assertIsNone(record)
        self.assertEqual(error, "open_limit")

    # 7. 对话里说「达成」自动打钩，且已达成保留
    def test_scan_marks_achieved_and_keeps_it(self):
        self._write("想去海边玩")
        done = wishes.scan(self.store, ["去海边的愿望达成"], now=LATER)
        self.assertEqual(len(done), 1)
        self.assertEqual(done[0]["text"], "想去海边玩")
        items = wishes.list_items(self.store)
        self.assertEqual(len(items), 1)
        self.assertTrue(items[0]["achieved"])
        self.assertEqual(items[0]["achieved_day"], models.local_day_key(LATER))
        # 再扫一遍不会重复打钩
        self.assertEqual(wishes.scan(self.store, ["去海边的愿望又达成了一次"], now=LATER), [])

    # 8. 否定说法不勾
    def test_negated_completion_ignored(self):
        self._write("想去海边玩")
        self.assertEqual(wishes.scan(self.store, ["去海边还没实现"], now=LATER), [])
        self.assertFalse(wishes.list_items(self.store)[0]["achieved"])

    # 9. 一句话同时命中多条时不猜，留给工具确认
    def test_ambiguous_match_skipped(self):
        self._write("想要一个秋千", now=NOW)
        self._write("想要一架钢琴", now=NOW + 86400)
        self.assertEqual(
            wishes.scan(self.store, ["秋千和钢琴都实现了"], now=LATER), []
        )

    # 10. 猫娘自己调工具打钩
    def test_achieve_by_keyword(self):
        self._write("想去海边玩")
        record, error = wishes.achieve(self.store, "海边", now=LATER)
        self.assertEqual(error, "")
        self.assertTrue(record["achieved"])
        # 只剩已达成时，再打钩找不到未达成项
        self.assertEqual(wishes.achieve(self.store, "海边", now=LATER)[1], "not_found")

    # 11. 随机递一条：再点一次自动换一条
    def test_pick_nudge_switches(self):
        self._write("想去海边玩", now=NOW)
        self._write("想要一个秋千", now=NOW + 86400)
        first, total = wishes.pick_nudge(self.store, rng=FixedRandom(0))
        self.assertEqual(total, 2)
        second, total = wishes.pick_nudge(self.store, rng=FixedRandom(0))
        self.assertEqual(total, 2)
        self.assertNotEqual(first["id"], second["id"])

    # 12. 已达成的不再被递送
    def test_pick_nudge_skips_achieved(self):
        self._write("想去海边玩", now=NOW)
        self._write("想要一个秋千", now=NOW + 86400)
        wishes.achieve(self.store, "秋千", now=LATER)
        item, total = wishes.pick_nudge(self.store, rng=FixedRandom(0))
        self.assertEqual(total, 1)
        self.assertEqual(item["text"], "想去海边玩")

    # 13. 没有心愿时递送返回空
    def test_pick_nudge_empty(self):
        item, total = wishes.pick_nudge(self.store, rng=FixedRandom(0))
        self.assertIsNone(item)
        self.assertEqual(total, 0)

    # 14. 主人添加：同一天可多条，也可写「小事」
    def test_master_write_bypasses_daily_and_small_limits(self):
        record, error = wishes.write(self.store, "想吃蛋糕", now=NOW, author="master")
        self.assertEqual(error, "")
        self.assertEqual(record["author"], "master")
        record, error = wishes.write(self.store, "想一起去迪士尼", now=NOW, author="master")
        self.assertEqual(error, "")
        self.assertEqual(wishes.counts(self.store)[0], 2)

    # 15. 主人修改：文字与关键词更新，已达成状态不变
    def test_edit_text_keeps_achieved(self):
        record, _ = self._write("想去海边玩")
        edited, error = wishes.edit(self.store, record["id"], "想去看大雪", now=LATER)
        self.assertEqual(error, "")
        self.assertEqual(edited["text"], "想去看大雪")
        self.assertEqual(edited["keyword"], "大雪")
        wishes.achieve(self.store, "大雪", now=LATER)
        again, error = wishes.edit(self.store, record["id"], "想去看极光", now=LATER)
        self.assertEqual(error, "")
        self.assertTrue(again["achieved"])
        self.assertEqual(again["achieved_day"], models.local_day_key(LATER))

    # 16. 修改的边界：找不到 / 与别条重复
    def test_edit_rejects_unknown_and_duplicate(self):
        self._write("想去海边玩")
        second, _ = self._write("想要一个秋千", now=NOW + 86400)
        self.assertEqual(wishes.edit(self.store, "nope", "想去看雪")[1], "not_found")
        self.assertEqual(
            wishes.edit(self.store, second["id"], "想去海边玩")[1], "duplicate"
        )

    # 17. 长句心愿按连接词拆成多个候选关键词
    def test_keywords_split_long_wish(self):
        keys = wishes.keywords_of("设计我们的新家，然后做一个小房子模型")
        self.assertIn("设计新家", keys)
        self.assertIn("做小房子模型", keys)
        self.assertEqual(wishes.keywords_of("想去海边玩"), ["海边"])

    # 18. 对话说出其中一段 + 完成词，就能自动打钩（长句不再永久打不上）
    def test_scan_matches_partial_segment(self):
        self._write("设计我们的新家，然后做一个小房子模型")
        done = wishes.scan(self.store, ["小房子模型完成了"], now=LATER)
        self.assertEqual(len(done), 1)
        self.assertTrue(wishes.list_items(self.store)[0]["achieved"])

    # 19. 只提一段里的几成字也算命中；提得太少则不算
    def test_match_covers_partial_keyword(self):
        item = {"id": "w1", "text": "想去看极光", "keyword": "极光"}
        self.assertIsNotNone(wishes.match_text("极光的愿望成真了", [item])[0])
        item = {"id": "w2", "text": "设计新家然后做小房子模型", "keyword": "设计新家"}
        self.assertIsNotNone(wishes.match_text("小房子模型做好了", [item])[0])
        self.assertIsNone(wishes.match_text("今天好累", [item])[0])

    # 20. 打钩也能用拆分出来的那一段定位
    def test_achieve_by_split_segment(self):
        record, _ = self._write("设计我们的新家，然后做一个小房子模型")
        hit, error = wishes.achieve(self.store, "小房子模型", now=LATER)
        self.assertEqual(error, "")
        self.assertEqual(hit["id"], record["id"])


if __name__ == "__main__":
    unittest.main()
