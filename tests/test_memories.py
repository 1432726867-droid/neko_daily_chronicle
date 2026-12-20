"""记忆卡：JSONL 读写、模型分段解析、校验与检索（全部离线）。"""

from __future__ import annotations

import json
import tempfile
import unittest
from pathlib import Path

from chronicle import memories


MEMO = (
    "- 08:12 哥哥起床，问我要不要一起出门\n"
    "- 09:40 在城郊油菜花田拍照，哥哥说裤子上沾了花粉\n"
    "- 12:30 回家路上买了冰粉\n"
)


class JsonlTests(unittest.TestCase):
    def test_save_and_load_round_trip(self):
        with tempfile.TemporaryDirectory() as raw:
            path = memories.path_for(raw)
            saved = memories.save_card(
                path, {"date": "2026-10-09", "title": "第一次一起看油菜花", "summary": "正文"}
            )
            self.assertTrue(saved["id"].startswith("m-20261009-"))
            data = memories.load(path)
            self.assertEqual(len(data["cards"]), 1)
            self.assertEqual(data["cards"][0]["title"], "第一次一起看油菜花")
            self.assertEqual(data["cards"][0]["version"], 1)

    def test_update_bumps_version_and_keeps_history(self):
        with tempfile.TemporaryDirectory() as raw:
            path = memories.path_for(raw)
            first = memories.save_card(path, {"date": "2026-10-09", "title": "旧标题", "summary": "正文"})
            second = memories.save_card(path, dict(first, title="新标题"))
            self.assertEqual(second["version"], 2)
            data = memories.load(path)
            self.assertEqual(len(data["cards"]), 1)
            self.assertEqual(data["cards"][0]["title"], "新标题")
            self.assertEqual(data["raw"], 2)  # 两行都在，历史可回捞

    def test_title_suggestion_round_trip(self):
        with tempfile.TemporaryDirectory() as raw:
            path = memories.path_for(raw)
            memories.save_title_suggestion(path, "2026-10-09", "油菜花田里的花粉")
            data = memories.load(path)
            self.assertEqual(data["titles"]["2026-10-09"], "油菜花田里的花粉")
            self.assertEqual(data["cards"], [])

    def test_legacy_record_without_fields_is_normalized(self):
        with tempfile.TemporaryDirectory() as raw:
            path = memories.path_for(raw)
            path.write_text(
                json.dumps({"id": "m-1", "title": "旧卡"}, ensure_ascii=False) + "\n",
                encoding="utf-8",
            )
            card = memories.load(path)["cards"][0]
            self.assertEqual(card["source"]["kind"], "manual")
            self.assertEqual(card["status"], "ok")
            self.assertFalse(card["archived"])


class ParseSectionTests(unittest.TestCase):
    def test_without_markers_is_legacy_memo(self):
        parsed = memories.parse_sections("- 今天没发生什么特别的事")
        self.assertEqual(parsed["memo"], "- 今天没发生什么特别的事")
        self.assertEqual(parsed["title"], "")
        self.assertEqual(parsed["cards"], [])

    def test_three_sections(self):
        raw = (
            "【备忘录】\n- 早上去看油菜花\n- 回家买了冰粉\n\n"
            "【章节标题】\n油菜花田里的花粉\n\n"
            "【记忆卡】\n- 标题：第一次一起看油菜花\n"
            "- 时间：10 月 9 日上午\n- 地点：城郊油菜花田\n"
            "- 发生了什么：哥哥临时起意带我出门，我在花田里蹲着拍照沾了一身花粉，回家路上买了冰粉。\n"
            "- 标签：出行、第一次\n"
        )
        parsed = memories.parse_sections(raw)
        self.assertIn("早上去看油菜花", parsed["memo"])
        self.assertNotIn("【", parsed["memo"])
        self.assertEqual(parsed["title"], "油菜花田里的花粉")
        cards = memories._flatten(parsed["cards"])
        self.assertEqual(len(cards), 1)
        self.assertEqual(cards[0]["place"], "城郊油菜花田")
        self.assertEqual(cards[0]["tags"], ["出行", "第一次"])

    def test_multiple_cards_under_one_marker(self):
        raw = (
            "【记忆卡】\n- 标题：第一次一起看油菜花\n- 时间：上午\n"
            "- 发生了什么：我们在油菜花田里拍照，沾了一身花粉，回家买了冰粉吃。\n"
            "- 标题：冰箱里的半块蛋糕\n- 时间：晚上\n"
            "- 发生了什么：我说明天想吃，哥哥半夜把它藏到最下层还贴了纸条别偷吃。\n"
        )
        cards = memories._flatten(memories.parse_sections(raw)["cards"])
        self.assertEqual([card["title"] for card in cards], ["第一次一起看油菜花", "冰箱里的半块蛋糕"])


class ValidateTests(unittest.TestCase):
    def card(self, **kwargs):
        base = {
            "title": "第一次一起看油菜花",
            "summary": "哥哥临时起意带我出门，我在花田里蹲着拍照沾了一身花粉，回家路上买了冰粉。",
            "time_text": "上午",
            "place": "城郊油菜花田",
            "tags": ["出行"],
        }
        base.update(kwargs)
        return base

    def test_good_card_passes(self):
        self.assertEqual(memories.validate_card(self.card(), MEMO), [])

    def test_title_too_short(self):
        self.assertTrue(memories.validate_card(self.card(title="看花"), MEMO))

    def test_meta_words_rejected(self):
        self.assertIn(
            "summary_meta_words",
            memories.validate_card(self.card(summary="以上是今天的记录，我们去了油菜花田拍照，还买了冰粉。"), MEMO),
        )

    def test_place_must_exist_in_memo(self):
        self.assertIn("place_not_in_memo", memories.validate_card(self.card(place="西湖"), MEMO))

    def test_off_topic_summary_rejected(self):
        self.assertIn(
            "summary_off_topic",
            memories.validate_card(
                self.card(summary="今天在实验室调试服务器，排查网络延迟和内存泄漏问题，最后写了报告。"),
                MEMO,
            ),
        )


class CardsFromSectionsTests(unittest.TestCase):
    def sections(self):
        return {
            "title": "油菜花田里的花粉",
            "cards": [
                {
                    "title": "第一次一起看油菜花",
                    "time_text": "上午",
                    "place": "城郊油菜花田",
                    "summary": "哥哥临时起意带我出门，我在花田里蹲着拍照沾了一身花粉，回家路上买了冰粉。",
                    "tags": ["出行"],
                }
            ],
        }

    def test_generates_card_with_source(self):
        cards = memories.cards_from_sections("2026-10-09", self.sections(), memo=MEMO)
        self.assertEqual(len(cards), 1)
        self.assertEqual(cards[0]["source"], {"kind": "chapter", "day": "2026-10-09", "private": False})
        self.assertTrue(cards[0]["id"].startswith("m-20261009-"))

    def test_aliases_skip_words_already_in_title(self):
        cards = memories.cards_from_sections("2026-10-09", self.sections(), memo=MEMO)
        self.assertEqual(cards[0]["aliases"], ["城郊油菜花田", "出行"])

    def test_aliases_keep_new_place_and_tags(self):
        rain_memo = "雨太大打不到车，我们挤在车站的伞下等了二十分钟，哥哥把外套给了我。"
        sections = {
            "cards": [
                {
                    "title": "雨夜等末班车",
                    "time_text": "深夜",
                    "place": "车站",
                    "summary": rain_memo,
                    "tags": ["出行"],
                }
            ]
        }
        cards = memories.cards_from_sections("2026-11-03", sections, memo=rain_memo)
        self.assertEqual(cards[0]["aliases"], ["车站", "出行"])
        duplicated = {
            "cards": [
                {
                    "title": "车站雨夜等末班车",
                    "time_text": "深夜",
                    "place": "车站",
                    "summary": rain_memo,
                    "tags": ["出行"],
                }
            ]
        }
        again = memories.cards_from_sections("2026-11-03", duplicated, memo=rain_memo)
        self.assertEqual(again[0]["aliases"], ["出行"])

    def test_skips_similar_to_existing(self):
        existing = [{"id": "m-1", "title": "第一次一起看油菜花", "date": "2026-10-01"}]
        cards = memories.cards_from_sections(
            "2026-10-09", self.sections(), memo=MEMO, existing=existing
        )
        self.assertEqual(cards, [])

    def test_skips_invalid_card(self):
        sections = self.sections()
        sections["cards"][0]["title"] = "看花"
        self.assertEqual(memories.cards_from_sections("2026-10-09", sections, memo=MEMO), [])


class SearchTests(unittest.TestCase):
    def cards(self):
        return [
            {
                "id": "m-1",
                "title": "第一次一起看油菜花",
                "aliases": ["油菜花那天"],
                "summary": "哥哥带我出门。",
                "tags": ["出行"],
                "place": "城郊油菜花田",
                "archived": False,
            },
            {
                "id": "m-2",
                "title": "冰箱里的半块蛋糕",
                "aliases": [],
                "summary": "我说明天想吃，哥哥半夜藏起来。",
                "tags": ["日常"],
                "place": "家里",
                "archived": False,
            },
        ]

    def test_title_hit_before_content_hit(self):
        found = memories.search(self.cards(), "油菜花那天")
        self.assertEqual([card["id"] for card in found["title"]], ["m-1"])
        self.assertEqual(found["content"], [])

    def test_content_hit(self):
        found = memories.search(self.cards(), "藏起来")
        self.assertEqual(found["title"], [])
        self.assertEqual([card["id"] for card in found["content"]], ["m-2"])

    def test_archived_hidden(self):
        cards = self.cards()
        cards[0]["archived"] = True
        self.assertEqual(memories.search(cards, "油菜花")["title"], [])
        self.assertEqual(len(memories.filter_cards(cards, archived=True)), 1)


class ExportTests(unittest.TestCase):
    def test_only_ok_public_cards_export(self):
        cards = [
            {"id": "m-1", "status": "ok", "source": {"private": False}, "archived": False},
            {"id": "m-2", "status": "draft", "source": {"private": False}, "archived": False},
            {"id": "m-3", "status": "ok", "source": {"private": True}, "archived": False},
            {"id": "m-4", "status": "ok", "source": {"private": False}, "archived": True},
        ]
        self.assertEqual([card["id"] for card in memories.exportable(cards)], ["m-1"])

    def test_note_markdown_contains_when_where_what(self):
        text = memories.note_markdown(
            {
                "id": "m-1",
                "date": "2026-10-09",
                "time_text": "上午",
                "place": "城郊油菜花田",
                "title": "第一次一起看油菜花",
                "summary": "哥哥带我出门。",
                "quotes": [{"text": "裤子上全是花粉", "speaker": "哥哥"}],
                "aliases": ["油菜花那天"],
            }
        )
        for piece in ("第一次一起看油菜花", "2026-10-09", "城郊油菜花田", "哥哥带我出门", "裤子上全是花粉"):
            self.assertIn(piece, text)


class TitleSuggestionTests(unittest.TestCase):
    class _Meta:
        def title_get(self, day):
            return ""

    class _Store:
        meta = None

        def __init__(self):
            self.meta = TitleSuggestionTests._Meta()

    def test_suggested_title_beats_random_memo(self):
        from chronicle import memo

        store = self._Store()
        picked = memo.effective_title(
            store,
            "2026-10-09",
            auto_from_memo=True,
            default="第 3 章 · 2026-10-09",
            suggested="油菜花田里的花粉",
        )
        self.assertEqual(picked, "油菜花田里的花粉")

    def test_manual_title_still_wins(self):
        from chronicle import memo

        store = self._Store()
        store.meta.title_get = lambda day: "我自己的标题"
        picked = memo.effective_title(
            store,
            "2026-10-09",
            auto_from_memo=True,
            default="第 3 章",
            suggested="油菜花田里的花粉",
        )
        self.assertEqual(picked, "我自己的标题")

    def test_title_suggestion_reader(self):
        with tempfile.TemporaryDirectory() as raw:
            path = memories.path_for(raw)
            memories.save_title_suggestion(path, "2026-10-09", "油菜花田里的花粉")
            self.assertEqual(memories.title_suggestion(path, "2026-10-09"), "油菜花田里的花粉")
            self.assertEqual(memories.title_suggestion(path, "2026-10-08"), "")


class PathTests(unittest.TestCase):
    def test_single_file(self):
        self.assertEqual(memories.path_for(Path("D:/data")).name, "memories.jsonl")


class NumberAndResolveTests(unittest.TestCase):
    def _cards(self):
        with tempfile.TemporaryDirectory() as raw:
            path = memories.path_for(raw)
            memories.save_card(
                path,
                {
                    "date": "2026-10-09",
                    "title": "第一次一起看油菜花",
                    "summary": "在城郊油菜花田拍照沾了花粉",
                    "tags": ["出行"],
                    "aliases": ["油菜花田"],
                },
            )
            memories.save_card(
                path,
                {
                    "date": "2026-10-12",
                    "title": "雨夜一起吃烧鹅",
                    "summary": "晚饭在巷口烧鹅店躲雨",
                },
            )
            return memories.load(path)["cards"]

    def test_seq_is_stable_by_date(self):
        cards = self._cards()
        by_title = {card["title"]: card for card in cards}
        self.assertEqual(by_title["第一次一起看油菜花"]["seq"], 1)
        self.assertEqual(by_title["雨夜一起吃烧鹅"]["seq"], 2)

    def test_resolve_by_seq_and_fuzzy_name(self):
        cards = self._cards()
        self.assertEqual(memories.resolve_card(cards, "1")["card"]["title"], "第一次一起看油菜花")
        self.assertEqual(memories.resolve_card(cards, "第二张")["card"]["title"], "雨夜一起吃烧鹅")
        # 名称没有全对：模糊也能找到
        self.assertEqual(memories.resolve_card(cards, "油菜花")["card"]["title"], "第一次一起看油菜花")
        self.assertEqual(memories.resolve_card(cards, "油菜花田")["card"]["title"], "第一次一起看油菜花")
        self.assertEqual(memories.resolve_card(cards, "烧鹅")["card"]["title"], "雨夜一起吃烧鹅")
        # 正文命中兜底
        self.assertEqual(memories.resolve_card(cards, "躲雨")["card"]["title"], "雨夜一起吃烧鹅")
        # 序号不存在 / 完全不沾边 → 不命中
        self.assertIsNone(memories.resolve_card(cards, "99")["card"])
        self.assertIsNone(memories.resolve_card(cards, "量子物理")["card"])

    def test_format_card_contains_seq_and_body(self):
        cards = self._cards()
        text = memories.format_card(cards[-1])
        self.assertIn("记忆卡 #1", text)
        self.assertIn("第一次一起看油菜花", text)
        self.assertIn("油菜花田", text)


if __name__ == "__main__":
    unittest.main()
