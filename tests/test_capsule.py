"""时间胶囊：锁定语义、到期读取与输入校验。"""

from __future__ import annotations

import json
import pathlib
import shutil
import unittest
import uuid

from chronicle import capsule, models
from chronicle import config as config_mod
from chronicle import store as store_mod

ROOT = pathlib.Path(__file__).resolve().parents[1]

TMP_ROOT = ROOT / ".tmp-tests"
NOW = 1_760_000_000.0
TODAY = models.local_day_key(NOW)
FUTURE = models.local_day_key(NOW + 3 * 86400)
PAST = models.local_day_key(NOW - 86400)


def make_temp_dir() -> pathlib.Path:
    TMP_ROOT.mkdir(parents=True, exist_ok=True)
    target = TMP_ROOT / f"case-{uuid.uuid4().hex[:8]}"
    target.mkdir(parents=True)
    return target


class CapsuleTests(unittest.TestCase):
    def setUp(self):
        self.root = make_temp_dir()
        self.store = store_mod.ChronicleStore(self.root, config_mod.ChronicleConfig())
        self.store.ensure_dirs()

    def tearDown(self):
        shutil.rmtree(self.root, ignore_errors=True)

    def _write(self, text="写给未来的话", day=FUTURE, author="master"):
        return capsule.write(self.store, text=text, unlock_day=day, author=author, now=NOW)

    def test_locked_capsule_hides_text_everywhere(self):
        record, error = self._write()
        self.assertEqual(error, "")
        self.assertTrue(record["locked"])
        self.assertNotIn("text", record)

        items = capsule.list_all(self.store, today=TODAY, include_text=True)
        self.assertEqual(len(items), 1)
        self.assertTrue(items[0]["locked"])
        self.assertNotIn("text", items[0])
        self.assertEqual(items[0]["chars"], len("写给未来的话"))

    def test_read_returns_locked_then_unlocks(self):
        record, _ = self._write(text="三天后再读")
        item, error = capsule.read(self.store, record["id"], today=TODAY)
        self.assertEqual(error, "locked")
        self.assertNotIn("text", item)
        self.assertEqual(item["unlock_day"], FUTURE)

        item, error = capsule.read(self.store, record["id"], today=FUTURE)
        self.assertEqual(error, "")
        self.assertEqual(item["text"], "三天后再读")

    def test_list_includes_unlocked_text_and_author(self):
        record, _ = self._write(text="猫娘封存", author="catgirl")
        items = capsule.list_all(self.store, today=FUTURE, include_text=True)
        self.assertEqual(len(items), 1)
        self.assertFalse(items[0]["locked"])
        self.assertEqual(items[0]["text"], "猫娘封存")
        self.assertEqual(items[0]["author"], "catgirl")
        self.assertEqual(items[0]["author_name"], self.store.config.catgirl_name)

    def test_include_locked_can_be_hidden(self):
        self._write()
        self.assertEqual(
            capsule.list_all(self.store, today=TODAY, include_locked=False), []
        )

    def test_rejects_past_date_empty_text_and_too_long(self):
        _, error = self._write(day=PAST)
        self.assertEqual(error, "unlock_in_past")
        _, error = self._write(text="   ")
        self.assertEqual(error, "empty_text")
        _, error = self._write(text="x" * (capsule.CAPSULE_MAX_CHARS + 1))
        self.assertEqual(error, "too_long")

    def test_normalize_day_accepts_separators(self):
        self.assertEqual(capsule.normalize_day("2027/07/12"), "2027-07-12")
        self.assertEqual(capsule.normalize_day("2027.07.12"), "2027-07-12")
        self.assertEqual(capsule.normalize_day("不是日期"), "")

    def test_author_counts_separate_master_and_catgirl(self):
        self._write(text="主人写的")
        self._write(text="猫娘写的", author="catgirl")
        items = capsule.list_all(self.store, today=TODAY)
        counts = capsule.author_counts(items)
        self.assertEqual(counts, {"master": 1, "catgirl": 1})

    def test_corrupt_file_is_ignored(self):
        path = self.root / "capsules" / "broken-file-1234.json"
        path.write_text("{not json", encoding="utf-8")
        self.assertEqual(capsule.list_all(self.store, today=TODAY), [])

    def test_repeat_yearly_flag_is_public(self):
        record, error = capsule.write(
            self.store,
            text="每年生日都说一句",
            unlock_day=FUTURE,
            author="master",
            now=NOW,
            repeat_yearly=True,
        )
        self.assertEqual(error, "")
        self.assertTrue(record["repeat_yearly"])
        self.assertTrue(capsule.list_all(self.store, today=TODAY)[0]["repeat_yearly"])

    def test_next_year_day_handles_leap_day(self):
        self.assertEqual(capsule.next_year_day("2027-05-20"), "2028-05-20")
        self.assertEqual(capsule.next_year_day("2028-02-29"), "2029-02-28")
        self.assertEqual(capsule.next_year_day("不是日期"), "")

    def test_roll_next_year_copies_once(self):
        record, _ = capsule.write(
            self.store,
            text="生日快乐",
            unlock_day=FUTURE,
            author="catgirl",
            now=NOW,
            repeat_yearly=True,
        )
        item, error = capsule.read(self.store, record["id"], today=FUTURE)
        self.assertEqual(error, "")
        rolled = capsule.roll_next_year(self.store, item, now=NOW)
        self.assertIsNotNone(rolled)
        self.assertEqual(rolled["unlock_day"], capsule.next_year_day(FUTURE))
        self.assertTrue(rolled["repeat_yearly"])
        # 同一枚源胶囊只续一次：重复提醒不会一年叠一枚
        self.assertIsNone(capsule.roll_next_year(self.store, item, now=NOW))
        self.assertEqual(len(capsule.list_all(self.store, today=FUTURE)), 2)

    def test_roll_skips_plain_capsule(self):
        record, _ = self._write()
        item, _ = capsule.read(self.store, record["id"], today=FUTURE)
        self.assertIsNone(capsule.roll_next_year(self.store, item, now=NOW))

    def test_roll_skips_missed_years(self):
        old = models.local_day_key(NOW - 3 * 365 * 86400)
        path = self.root / "capsules" / "old-repeat-1234.json"
        path.write_text(
            json.dumps(
                {
                    "id": "old-repeat-1234",
                    "unlock_day": old,
                    "author": "master",
                    "text": "生日快乐",
                    "repeat_yearly": True,
                },
                ensure_ascii=False,
            ),
            encoding="utf-8",
        )
        item, error = capsule.read(self.store, "old-repeat-1234", today=TODAY)
        self.assertEqual(error, "")
        rolled = capsule.roll_next_year(self.store, item, now=NOW)
        self.assertIsNotNone(rolled)
        # 好几年没开机也只会续出一枚未来日期，不会把过期的补一堆
        self.assertGreater(rolled["unlock_day"], TODAY)


if __name__ == "__main__":
    unittest.main()
