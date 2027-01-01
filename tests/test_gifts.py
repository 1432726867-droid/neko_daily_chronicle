"""礼物册：校验、去重、序号、软删、券兑现、本地识别与模型块换算。"""

from __future__ import annotations

import pathlib
import shutil
import unittest
import uuid

from chronicle import gifts, models
from chronicle import tasks as tasks_mod
from chronicle import text_parse as tp

ROOT = pathlib.Path(__file__).resolve().parents[1]
TMP_ROOT = ROOT / ".tmp-tests"
NOW = 1_760_000_000.0
DAY = models.local_day_key(NOW)
LATER = NOW + 86400
LATER_DAY = models.local_day_key(LATER)

STORY = "她把围巾绕在脖子上试了试，耳朵尖一下就红了，说毛线有点扎但很暖，舍不得摘下来，抱着不肯还"
MATERIAL = (
    "那天主人给猫娘带了条手织围巾。她把围巾绕在脖子上试了试，耳朵尖一下就红了，"
    "说毛线有点扎但很暖，舍不得摘下来，抱着不肯还。"
)
COUPONS = (
    ("撒娇券", "可以要求主人做一件事，不许拒绝"),
    ("免洗碗券", "今天一整天都不用洗碗，主人全包"),
    ("陪熬夜券", "可以要求主人陪你熬夜到想睡为止"),
    ("讲故事券", "睡前要讲一个专门为猫娘编的故事"),
    ("唱歌券", "点一首歌，主人必须完整唱完不跑调"),
    ("散步券", "陪猫娘去楼下走一圈，不许催"),
)


class GiftTestCase(unittest.TestCase):
    def setUp(self):
        TMP_ROOT.mkdir(parents=True, exist_ok=True)
        self.root = TMP_ROOT / f"gift-{uuid.uuid4().hex[:8]}"
        self.root.mkdir(parents=True)
        self.path = gifts.path_for(self.root)

    def tearDown(self):
        shutil.rmtree(self.root, ignore_errors=True)

    def _add(self, name, **kwargs):
        kwargs.setdefault("now", NOW)
        return gifts.add(self.path, name, **kwargs)

    def _rows(self):
        return gifts.load(self.path)["gifts"]


class GiftFileTests(GiftTestCase):
    def test_add_basic(self):
        record, error = self._add(
            "手织围巾", day=DAY, at="20:31", story=STORY, quote="给你织了条围巾"
        )
        self.assertEqual(error, "")
        self.assertIsNotNone(record)
        self.assertEqual(record["id"], f"g-{DAY.replace('-', '')}-01")
        self.assertEqual(record["version"], 1)
        self.assertEqual(record["from"], "master")
        self.assertEqual(record["to"], "cat")
        self.assertEqual(record["status"], "confirmed")
        self.assertEqual(record["at"], "20:31")
        self.assertEqual(record["source"]["kind"], "manual")
        self.assertEqual(len(self._rows()), 1)

    def test_add_rejects_duplicate(self):
        self._add("手织围巾", day=DAY)
        record, error = self._add("手织围巾", day=LATER_DAY)
        self.assertIsNone(record)
        self.assertEqual(error, "duplicate")

    def test_add_rejects_bad_name(self):
        self.assertEqual(self._add("围")[1], "name_too_short")
        self.assertEqual(self._add("  ")[1], "empty_name")

    def test_coupon_needs_promise(self):
        record, error = self._add("撒娇券", kind="coupon", redeem_text="随便", day=DAY)
        self.assertIsNone(record)
        self.assertEqual(error, "redeem_too_short")
        record, error = self._add(
            "撒娇券", kind="coupon", redeem_text="可以要求主人做一件事，不许拒绝", day=DAY
        )
        self.assertEqual(error, "")
        self.assertEqual(record["kind"], "coupon")
        self.assertFalse(record["redeemed"])

    def test_coupon_open_limit(self):
        for index, (name, promise) in enumerate(COUPONS):
            record, error = self._add(
                name, kind="coupon", redeem_text=promise, day=DAY, now=NOW + index
            )
            if index < gifts.COUPON_OPEN_LIMIT:
                self.assertEqual(error, "", name)
            else:
                self.assertIsNone(record)
                self.assertEqual(error, "coupon_limit")

    def test_story_clamped_to_100(self):
        long_story = "她把围巾抱在怀里，一遍遍摸着毛线。" * 8
        clamped = gifts.clamp_story(long_story)
        self.assertLessEqual(len(clamped), gifts.STORY_MAX)
        self.assertTrue(clamped.endswith("。"))
        # 通篇没有句读时按 100 字硬砍
        self.assertEqual(len(gifts.clamp_story("她" * 300)), gifts.STORY_MAX)
        self.assertEqual(gifts.clamp_story(STORY), STORY)

    def test_edit_bumps_version_and_keeps_one_row(self):
        record, _ = self._add("手织围巾", day=DAY, story=STORY)
        updated, error = gifts.edit(self.path, record["id"], story="她抱着围巾睡着了。", now=LATER)
        self.assertEqual(error, "")
        self.assertEqual(updated["version"], 2)
        self.assertEqual(updated["story"], "她抱着围巾睡着了。")
        self.assertEqual(updated["created_at"], record["created_at"])
        rows = self._rows()
        self.assertEqual(len(rows), 1)
        self.assertEqual(rows[0]["version"], 2)

    def test_edit_rejects_duplicate_name(self):
        first, _ = self._add("手织围巾", day=DAY)
        self._add("草莓蛋糕", day=DAY)
        updated, error = gifts.edit(self.path, first["id"], name="草莓蛋糕")
        self.assertIsNone(updated)
        self.assertEqual(error, "duplicate")

    def test_hide_keeps_file_but_hides_from_counts(self):
        record, _ = self._add("手织围巾", day=DAY)
        hidden, error = gifts.hide(self.path, record["id"], reason="认错了", now=LATER)
        self.assertEqual(error, "")
        self.assertEqual(hidden["status"], "hidden")
        rows = self._rows()
        self.assertEqual(len(rows), 1)
        self.assertEqual(rows[0]["status"], "hidden")
        stat = gifts.counts(rows)
        self.assertEqual(stat["total"], 0)
        self.assertEqual(stat["hidden"], 1)

    def test_seq_stable_after_hide(self):
        first, _ = self._add("手织围巾", day=DAY, at="10:00")
        self._add("草莓蛋糕", day=DAY, at="12:00")
        seq = {row["name"]: row["seq"] for row in self._rows()}
        self.assertEqual(seq["手织围巾"], 1)
        self.assertEqual(seq["草莓蛋糕"], 2)
        gifts.hide(self.path, first["id"], now=LATER)
        seq = {row["name"]: row["seq"] for row in self._rows()}
        self.assertEqual(seq["草莓蛋糕"], 2)

    def test_redeem_coupon(self):
        coupon, _ = self._add(
            "撒娇券", kind="coupon", redeem_text="可以要求主人做一件事，不许拒绝", day=DAY
        )
        redeemed, error = gifts.redeem(self.path, "撒娇券", note="要主人陪我打游戏", now=LATER)
        self.assertEqual(error, "")
        self.assertEqual(redeemed["redeemed_day"], LATER_DAY)
        self.assertEqual(redeemed["redeemed_note"], "要主人陪我打游戏")
        again, error = gifts.redeem(self.path, "撒娇券", now=LATER)
        self.assertIsNone(again)
        self.assertEqual(error, "already_redeemed")

    def test_redeem_rejects_plain_item(self):
        self._add("手织围巾", day=DAY)
        record, error = gifts.redeem(self.path, "手织围巾", now=LATER)
        self.assertIsNone(record)
        self.assertEqual(error, "not_coupon")

    def test_normalize_clock(self):
        self.assertEqual(gifts.normalize_clock("20:31"), "20:31")
        self.assertEqual(gifts.normalize_clock("晚上 8点5分"), "08:05")
        self.assertEqual(gifts.normalize_clock("早上"), "")


class GiftQueryTests(GiftTestCase):
    def test_resolve_by_seq_and_name(self):
        self._add("手织围巾", day=DAY, at="10:00")
        self._add("草莓蛋糕", day=DAY, at="12:00")
        rows = self._rows()
        self.assertEqual(gifts.resolve_gift(rows, "2")["gift"]["name"], "草莓蛋糕")
        self.assertEqual(gifts.resolve_gift(rows, "第二件")["gift"]["name"], "草莓蛋糕")
        self.assertEqual(gifts.resolve_gift(rows, "围巾")["gift"]["name"], "手织围巾")
        self.assertEqual(gifts.resolve_gift(rows, "9")["reason"], "no_seq")
        self.assertEqual(gifts.resolve_gift(rows, "")["reason"], "empty")

    def test_resolve_ambiguous(self):
        self._add("手织围巾", day=DAY, at="10:00")
        self._add("蓝色围巾", day=DAY, at="12:00")
        found = gifts.resolve_gift(self._rows(), "围巾")
        self.assertIsNone(found["gift"])
        self.assertEqual(found["reason"], "ambiguous")
        self.assertEqual(len(found["matches"]), 2)

    def test_format_list_has_seq_and_hint(self):
        self._add("手织围巾", day=DAY, at="10:00")
        self._add("草莓蛋糕", day=DAY, at="12:00")
        text = gifts.format_list(self._rows())
        self.assertIn("我送你的（2 件）", text)
        self.assertIn("1. 手织围巾", text)
        self.assertIn("2. 草莓蛋糕", text)
        self.assertIn("想看哪一件的小故事", text)

    def test_format_list_empty(self):
        self.assertIn("空的", gifts.format_list([]))

    def test_format_list_respects_limit(self):
        self._add("手织围巾", day=DAY, at="10:00")
        self._add("草莓蛋糕", day=DAY, at="12:00")
        text = gifts.format_list(self._rows(), limit=1)
        # 只念最近的一件，序号仍是稳定的全局编号
        self.assertIn("2. 草莓蛋糕", text)
        self.assertNotIn("手织围巾", text)
        self.assertIn("…还有 1 件没念出来", text)

    def test_format_gift_contains_story(self):
        record, _ = self._add("手织围巾", day=DAY, at="10:00", story=STORY)
        text = gifts.format_gift(dict(record, seq=1))
        self.assertIn("礼物 #1 · 手织围巾", text)
        self.assertIn(f"小故事：{STORY}", text)

    def test_format_coupon_shows_state(self):
        coupon, _ = self._add(
            "撒娇券", kind="coupon", redeem_text="可以要求主人做一件事，不许拒绝", day=DAY
        )
        text = gifts.format_gift(dict(coupon, seq=1))
        self.assertIn("可以要求：可以要求主人做一件事", text)
        self.assertIn("还没兑现", text)


class GiftScanTests(GiftTestCase):
    def test_scan_master_gift(self):
        out = gifts.scan(["给你带了一条手织围巾，快围上"], day=DAY, at="20:31")
        self.assertEqual(len(out), 1)
        self.assertEqual(out[0]["name"], "手织围巾")
        self.assertEqual(out[0]["from"], "master")
        self.assertEqual(out[0]["to"], "cat")
        self.assertEqual(out[0]["status"], "draft")
        self.assertEqual(out[0]["at"], "20:31")
        self.assertEqual(out[0]["source"]["kind"], "chat")

    def test_scan_cat_gift(self):
        out = gifts.scan(["我收到你送的小熊挂件啦"], day=DAY)
        self.assertEqual(len(out), 1)
        self.assertEqual(out[0]["name"], "小熊挂件")
        self.assertEqual(out[0]["from"], "cat")
        self.assertEqual(out[0]["to"], "master")

    def test_scan_skips_small_things_and_wishes(self):
        for text in ("送你一个亲亲", "给你讲个故事", "想要你送我一束花", "下次送你回家"):
            self.assertEqual(gifts.scan([text], day=DAY), [], text)

    def test_scan_skips_existing(self):
        self._add("手织围巾", day=DAY)
        out = gifts.scan(["给你带了条手织围巾"], existing=self._rows(), day=DAY)
        self.assertEqual(out, [])

    def test_scan_dedupes_within_one_batch(self):
        out = gifts.scan(
            ["给你带了一条手织围巾", "这条手织围巾是给你买的"], day=DAY
        )
        self.assertEqual(len(out), 1)


class GiftModelBlockTests(GiftTestCase):
    RAW = "\n".join(
        [
            "【礼物】",
            "- 动作：新增",
            "  名称：手织围巾",
            "  方向：送猫娘",
            "  时间：20:31",
            f"  故事：{STORY}",
            "  原话：给你织了条围巾",
            "- 动作：补充",
            "  对应：g-20270101-01",
            f"  故事：{STORY}",
            "- 动作：判否",
            "  对应：g-20270101-02",
            "  原因：只是随口说说",
        ]
    )

    def test_parse_model_text(self):
        blocks = gifts.parse_model_text(self.RAW)
        self.assertEqual(len(blocks), 3)
        self.assertEqual(blocks[0]["op"], "add")
        self.assertEqual(blocks[0]["name"], "手织围巾")
        self.assertEqual(blocks[0]["direction"], "送猫娘")
        self.assertEqual(blocks[0]["at"], "20:31")
        self.assertEqual(blocks[1]["op"], "update")
        self.assertEqual(blocks[1]["target"], "g-20270101-01")
        self.assertEqual(blocks[2]["op"], "reject")
        self.assertEqual(blocks[2]["reason"], "只是随口说说")

    def test_parse_model_text_ignores_junk(self):
        self.assertEqual(gifts.parse_model_text("随便说点什么"), [])

    def test_apply_add(self):
        result = gifts.apply_model_blocks(
            DAY,
            [
                {
                    "op": "add",
                    "name": "手织围巾",
                    "direction": "送猫娘",
                    "at": "20:31",
                    "story": STORY,
                    "quote": "给你织了条围巾",
                }
            ],
            [],
            material=MATERIAL,
        )
        self.assertEqual(result["errors"], [])
        self.assertEqual(len(result["add"]), 1)
        record = result["add"][0]
        self.assertEqual(record["status"], "confirmed")
        self.assertEqual(record["from"], "master")
        self.assertEqual(record["day"], DAY)
        self.assertEqual(record["source"]["kind"], "daily_pack")
        self.assertEqual(record["id"], f"g-{DAY.replace('-', '')}-01")

    def test_apply_add_marks_cat_direction(self):
        result = gifts.apply_model_blocks(
            DAY,
            [{"op": "add", "name": "小熊挂件", "direction": "她送我", "story": STORY}],
            [],
            material=MATERIAL,
        )
        self.assertEqual(result["add"][0]["from"], "cat")
        self.assertEqual(result["add"][0]["to"], "master")

    def test_apply_rejects_short_and_off_topic_story(self):
        off_topic = "夜里忽然下起了大雨，两个人在屋檐下躲了很久，最后一起跑回家，衣服全湿透了也笑得开心。"
        result = gifts.apply_model_blocks(
            DAY,
            [
                {"op": "add", "name": "手织围巾", "story": "太短了"},
                {"op": "add", "name": "小熊挂件", "story": off_topic},
            ],
            [],
            material=MATERIAL,
        )
        self.assertEqual(result["add"], [])
        reasons = [item["reason"] for item in result["errors"]]
        self.assertIn("story_too_short", reasons)
        self.assertIn("story_off_topic", reasons)

    def test_apply_update_only_fills_draft_or_blank(self):
        draft, _ = gifts.add(
            self.path, "手织围巾", day=DAY, status="draft", source_kind="chat", now=NOW
        )
        filled, _ = self._add("小熊挂件", day=DAY, story=STORY)
        done = gifts.edit(self.path, filled["id"], story="她已经把小熊挂件别在包上了，出门一定要带着。")
        result = gifts.apply_model_blocks(
            DAY,
            [
                {"op": "update", "target": draft["id"], "story": STORY},
                {"op": "update", "target": done[0]["id"], "story": STORY},
            ],
            self._rows(),
            material=MATERIAL,
        )
        self.assertEqual(len(result["update"]), 1)
        self.assertEqual(result["update"][0]["id"], draft["id"])
        self.assertEqual(result["update"][0]["changes"]["story"], STORY)

    def test_apply_update_fills_blank_story_of_confirmed(self):
        record, _ = self._add("手织围巾", day=DAY)
        result = gifts.apply_model_blocks(
            DAY,
            [{"op": "update", "target": record["id"], "story": STORY}],
            self._rows(),
            material=MATERIAL,
        )
        self.assertEqual(result["update"][0]["changes"]["story"], STORY)

    def test_apply_skips_hidden(self):
        record, _ = self._add("手织围巾", day=DAY, story=STORY)
        gifts.hide(self.path, record["id"], now=LATER)
        result = gifts.apply_model_blocks(
            DAY,
            [{"op": "update", "target": record["id"], "story": STORY}],
            self._rows(),
            material=MATERIAL,
        )
        self.assertEqual(result["update"], [])
        self.assertEqual(result["errors"][0]["reason"], "not_found")

    def test_apply_reject_and_merge(self):
        first, _ = gifts.add(self.path, "手织围巾", day=DAY, status="draft", now=NOW)
        second, _ = gifts.add(self.path, "蓝色围巾", day=DAY, status="draft", now=NOW)
        rows = self._rows()
        rejected = gifts.apply_model_blocks(
            DAY, [{"op": "reject", "target": first["id"], "reason": "随口说的"}], rows
        )
        self.assertEqual(rejected["drop"], [{"id": first["id"], "reason": "随口说的"}])
        merged = gifts.apply_model_blocks(
            DAY,
            [{"op": "merge", "target": f"{second['id']}、{first['id']}"}],
            rows,
        )
        self.assertEqual(merged["drop"], [{"id": first["id"], "reason": "merged"}])
        self.assertEqual(len(merged["update"]), 0)

    def test_apply_merge_keeps_longest_story(self):
        first, _ = gifts.add(self.path, "手织围巾", day=DAY, status="draft", now=NOW)
        second, _ = gifts.add(self.path, "蓝色围巾", day=DAY, status="draft", now=NOW)
        gifts.edit(self.path, second["id"], story=STORY)
        merged = gifts.apply_model_blocks(
            DAY,
            [{"op": "merge", "target": f"{first['id']}、{second['id']}"}],
            self._rows(),
        )
        self.assertEqual(merged["update"][0]["id"], first["id"])
        self.assertEqual(merged["update"][0]["changes"]["story"], STORY)

    def test_apply_daily_limit(self):
        blocks = [
            {"op": "add", "name": name, "direction": "送猫娘", "story": STORY}
            for name in ("手织围巾", "草莓蛋糕", "小熊挂件", "手工相框")
        ]
        result = gifts.apply_model_blocks(DAY, blocks, [], material=MATERIAL)
        self.assertEqual(len(result["add"]), gifts.PACK_DAILY_MAX)
        self.assertEqual(result["errors"][0]["reason"], "daily_limit")

    def test_apply_never_creates_coupon(self):
        result = gifts.apply_model_blocks(
            DAY,
            [
                {
                    "op": "add",
                    "name": "撒娇券",
                    "direction": "送猫娘",
                    "story": STORY,
                    "redeem_text": "可以要求主人做一件事，不许拒绝",
                }
            ],
            [],
            material=MATERIAL,
        )
        self.assertEqual(result["add"][0]["kind"], "item")


class GiftTaskTests(unittest.TestCase):
    """日包任务尾巴与【礼物】段解析（第 2 步）。"""

    def test_gifts_task_mentions_rules(self):
        text = tasks_mod.gifts_task(DAY)
        self.assertIn(f"最多 {gifts.PACK_DAILY_MAX} 件", text)
        self.assertIn("送猫娘 / 送主人", text)
        self.assertIn(f"{gifts.STORY_MIN}~{gifts.STORY_MAX}", text)
        self.assertIn("不要新增承诺券", text)
        self.assertIn("- 动作：新增", text)
        self.assertNotIn("已经记下", text)

    def test_gifts_task_respects_max_add(self):
        self.assertIn("最多 1 件", tasks_mod.gifts_task(DAY, max_add=1))

    def test_gifts_task_with_pending(self):
        pending = [
            {"id": "g-20270101-01", "name": "手织围巾", "day": DAY, "at": "20:31", "story": ""},
            {"id": "g-20270101-02", "name": "小熊挂件", "day": "", "at": "", "story": STORY},
        ]
        text = tasks_mod.gifts_task(DAY, pending=pending)
        self.assertIn("g-20270101-01 手织围巾", text)
        self.assertIn("还没有故事", text)
        self.assertIn("故事已有，不要改写", text)
        self.assertIn("时间没记", text)
        self.assertIn("- 动作：补充", text)
        self.assertIn("- 动作：判否", text)

    def test_parse_gifts(self):
        raw = "\n".join(
            [
                "【礼物】",
                "- 动作：新增",
                "  名称：手织围巾",
                "  方向：送猫娘",
                f"  故事：{STORY}",
                "- 动作：判否",
                "  对应：g-20270101-02",
                "  原因：随口说说",
            ]
        )
        blocks = tasks_mod.parse_gifts(raw)
        self.assertEqual([block["op"] for block in blocks], ["add", "reject"])
        self.assertEqual(blocks[0]["name"], "手织围巾")
        self.assertEqual(blocks[1]["target"], "g-20270101-02")

    def test_parse_gifts_returns_empty_for_nothing(self):
        self.assertEqual(tasks_mod.parse_gifts(""), [])
        self.assertEqual(tasks_mod.parse_gifts("无"), [])
        self.assertEqual(tasks_mod.parse_gifts("今天很开心"), [])


class GiftCallParseTests(unittest.TestCase):
    """L0 口令解析（第 6 步）：整句才认，随口提到不误开。"""

    def test_list_and_item(self):
        self.assertEqual(tp.parse_gift_request("叙白，礼物", "叙白"), ("list", ""))
        self.assertEqual(tp.parse_gift_request("看看礼物册", "叙白"), ("list", ""))
        self.assertEqual(tp.parse_gift_request("礼物第 3 件", "叙白"), ("item", "3"))
        self.assertEqual(tp.parse_gift_request("礼物第三件", "叙白"), ("item", "三"))

    def test_named(self):
        self.assertEqual(tp.parse_gift_request("看看撒娇券", "叙白"), ("name", "撒娇券"))
        self.assertEqual(tp.parse_gift_request("叙白，打开围巾礼物", "叙白")[0], "name")

    def test_ignores_plain_chat(self):
        for text in ("我送你一个礼物", "打开台灯", "想要你给我买礼物呀"):
            self.assertIsNone(tp.parse_gift_request(text, "叙白"), text)


if __name__ == "__main__":
    unittest.main()
