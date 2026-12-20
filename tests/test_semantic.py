"""语义检索：笔记导出、结果整理与降级（全部离线，不碰宿主 SDK）。"""

from __future__ import annotations

import sys
import tempfile
import unittest
from pathlib import Path

from chronicle import semantic


class RenderNoteTests(unittest.TestCase):
    def test_note_path_layout(self):
        path = semantic.note_path("D:/vault", "chapter", "2026-11-30")
        self.assertEqual(path, Path("D:/vault") / "chronicle" / "chapters" / "2026-11-30.md")
        self.assertEqual(
            semantic.note_path("D:/vault", "cat_diary", "2026-11-30").parent.name, "cat_diary"
        )

    def test_render_note_has_front_matter(self):
        text = semantic.render_note("diary", "2026-11-30", "今天很安静。")
        self.assertTrue(text.startswith("---\n"))
        self.assertIn('title: "2026-11-30 · 日记"', text)
        self.assertIn("type: chronicle_diary", text)
        self.assertIn("date: 2026-11-30", text)
        self.assertTrue(text.rstrip().endswith("今天很安静。"))

    def test_render_note_custom_title(self):
        text = semantic.render_note("memo", "2026-11-30", "正文", title="第 1 章 · 2026-11-30")
        self.assertIn('title: "第 1 章 · 2026-11-30"', text)


class ExportTests(unittest.TestCase):
    def test_export_writes_and_skips_unchanged(self):
        with tempfile.TemporaryDirectory() as raw:
            vault = Path(raw)
            notes = [("chapter", "2026-11-30", "第一天的正文")]
            first = semantic.export_notes(notes, vault)
            self.assertEqual(first["written"], 1)
            second = semantic.export_notes(notes, vault)
            self.assertEqual(second["written"], 0)
            self.assertEqual(second["unchanged"], 1)
            written = vault / "chronicle" / "chapters" / "2026-11-30.md"
            self.assertIn("第一天的正文", written.read_text(encoding="utf-8"))

    def test_export_skips_empty_and_bad_day(self):
        with tempfile.TemporaryDirectory() as raw:
            counts = semantic.export_notes(
                [("chapter", "2026-11-30", "   "), ("chapter", "昨天", "正文")], raw
            )
            self.assertEqual(counts["written"], 0)
            self.assertEqual(counts["skipped"], 2)

    def test_export_rewrites_when_changed(self):
        with tempfile.TemporaryDirectory() as raw:
            semantic.export_notes([("diary", "2026-11-30", "旧内容")], raw)
            counts = semantic.export_notes([("diary", "2026-11-30", "新内容")], raw)
            self.assertEqual(counts["written"], 1)


class ParseResultTests(unittest.TestCase):
    def payload(self):
        return {
            "total": 3,
            "results": [
                {
                    "type": "entity",
                    "title": "2026-10-09 · 章节",
                    "file_path": "chronicle/chapters/2026-10-09.md",
                    "permalink": "neko/chronicle/chapters/2026-10-09",
                    "content": "---\ntitle: x\n---\n\n主人和猫娘去看了油菜花，风很大。",
                    "score": -1.2,
                },
                {
                    "type": "entity",
                    "title": "2026-10-09 · 日记",
                    "file_path": "chronicle/diary/2026-10-09.md",
                    "content": "日记正文",
                },
                {
                    "type": "observation",
                    "title": "无关的子项",
                    "file_path": "chronicle/chapters/2026-10-09.md",
                    "content": "observation 不该单独占一行",
                },
                {
                    "type": "entity",
                    "title": "2026-10-10 · 猫娘日记",
                    "file_path": "chronicle/cat_diary/2026-10-10.md",
                    "content": "猫娘今天很困。",
                },
            ],
        }

    def test_only_entities_and_one_row_per_note(self):
        rows = semantic.parse_results(self.payload(), query="油菜花")
        self.assertEqual(len(rows), 3)
        self.assertEqual([row["kind"] for row in rows], ["chapter", "diary", "cat_diary"])
        self.assertEqual([row["date"] for row in rows], ["2026-10-09", "2026-10-09", "2026-10-10"])

    def test_snippet_drops_front_matter_and_centers_on_query(self):
        rows = semantic.parse_results(self.payload(), query="油菜花", snippet_limit=12)
        self.assertNotIn("title:", rows[0]["snippet"])
        self.assertIn("油菜花", rows[0]["snippet"])

    def test_kind_of_falls_back_to_chapter(self):
        self.assertEqual(semantic.kind_of({"file_path": "chronicle/unknown/2026-10-09.md"}), "chapter")


class SnippetTests(unittest.TestCase):
    def test_short_text_untouched(self):
        self.assertEqual(semantic.make_snippet("短短一句", limit=40), "短短一句")

    def test_long_text_truncated(self):
        text = "啊" * 100
        out = semantic.make_snippet(text, limit=40)
        self.assertTrue(out.endswith("…"))
        self.assertLessEqual(len(out), 41)

    def test_markdown_marks_are_stripped(self):
        out = semantic.make_snippet(
            "# 第 1 章 · 2026-10-09\n> 共 30 句\n主人和猫娘去看了油菜花", limit=200
        )
        self.assertNotIn("#", out)
        self.assertNotIn(">", out)
        self.assertIn("油菜花", out)

    def test_fuzzy_query_finds_related_window(self):
        body = "无关内容" * 60 + "哥哥说下班要带我去上班。" + "更多无关内容" * 60
        out = semantic.make_snippet(body, query="主人说要带我去上班", limit=40)
        self.assertIn("上班", out)


class SearchFallbackTests(unittest.TestCase):
    def test_empty_query(self):
        out = semantic.search("  ", cli="basic-memory")
        self.assertFalse(out["ok"])
        self.assertEqual(out["reason"], "empty_query")

    def test_missing_cli(self):
        out = semantic.search("油菜花", cli="")
        self.assertFalse(out["available"])
        self.assertEqual(out["reason"], "cli_not_found")

    def test_bad_cli_does_not_raise(self):
        out = semantic.search("油菜花", cli="definitely-not-a-real-binary-xyz")
        self.assertFalse(out["available"])
        self.assertEqual(out["reason"], "cli_not_found")

    def test_non_bm_command_fails_softly(self):
        # 拿 python 冒充 bm：命令跑起来但退出码非 0，也不能把异常丢给浏览页
        out = semantic.search("任意", cli=sys.executable)
        self.assertTrue(out["available"])
        self.assertFalse(out["ok"])
        self.assertEqual(out["reason"], "cli_failed")


if __name__ == "__main__":
    unittest.main()
