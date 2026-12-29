"""拾光对话目录的纯逻辑测试（不启动 Tk）。"""

from __future__ import annotations

import pathlib
import unittest

from chronicle import catalog
from chronicle import config as config_mod

ROOT = pathlib.Path(__file__).resolve().parents[1]


class CatalogCommandTests(unittest.TestCase):
    def test_parse_bare_and_query(self):
        self.assertEqual(catalog.parse_command("#拾光"), "")
        self.assertEqual(catalog.parse_command("#拾光 雨天"), "雨天")
        self.assertEqual(catalog.parse_command("#拾光：猫"), "猫")
        self.assertEqual(catalog.parse_command("#拾光  猫"), "猫")
        self.assertIsNone(catalog.parse_command("今天想聊聊"))
        # 自然说法只认两种固定写法
        self.assertEqual(catalog.parse_command("打开拾光"), "")
        self.assertEqual(catalog.parse_command("打开拾光 雨天"), "雨天")
        self.assertEqual(catalog.parse_command("叙白打开拾光"), "")
        self.assertEqual(catalog.parse_command("叙白打开拾光 蛋糕"), "蛋糕")
        # 别的说法一律不算命令，避免误触
        self.assertIsNone(catalog.parse_command("拾光"))
        self.assertIsNone(catalog.parse_command("拾光 蛋糕"))
        self.assertIsNone(catalog.parse_command("帮我打开拾光 雨天"))
        self.assertIsNone(catalog.parse_command("启动拾光"))
        self.assertIsNone(catalog.parse_command("开启一下拾光"))
        self.assertIsNone(catalog.parse_command("拾光这个功能还挺好用的我觉得还行"))

    def test_custom_spirit_name(self):
        self.assertEqual(catalog.parse_command("小明打开拾光", "#拾光", "小明"), "")
        # 改成别的名字后，「叙白打开拾光」依然认
        self.assertEqual(catalog.parse_command("叙白打开拾光", "#拾光", "小明"), "")

    def test_custom_command(self):
        self.assertEqual(catalog.parse_command("/catalog 旧事", "/catalog"), "旧事")
        self.assertIsNone(catalog.parse_command("#拾光", "/catalog"))

    def test_trailing_particles_are_not_search_words(self):
        """「打开拾光吧」不该去搜一个「吧」。"""

        self.assertEqual(catalog.parse_command("打开拾光吧"), "")
        self.assertEqual(catalog.parse_command("打开拾光呀"), "")
        self.assertEqual(catalog.parse_command("叙白打开拾光啦"), "")
        self.assertEqual(catalog.parse_command("#拾光 雨天吧"), "雨天")
        self.assertEqual(catalog.parse_command("打开拾光，蛋糕呀"), "蛋糕")

    def test_injection_markers(self):
        self.assertTrue(catalog.is_catalog_quote(catalog.QUOTE_MARKER + "\n内容"))
        self.assertTrue(
            catalog.is_catalog_injection(catalog.DAY_PROMPT_MARKER + "\n2026-11-03")
        )
        self.assertFalse(catalog.is_catalog_injection("普通聊天"))


class CatalogFormatTests(unittest.TestCase):
    def test_quote_sorts_and_skips_duplicates(self):
        rows = [
            {"date": "2026-11-03", "index": 2, "time": "18:02", "role": "assistant",
             "speaker": "猫娘", "text": "第二句"},
            {"date": "2026-11-03", "index": 1, "time": "18:01", "role": "user",
             "speaker": "主人", "text": "第一句"},
            {"date": "2026-11-03", "index": 2, "time": "18:02", "role": "assistant",
             "speaker": "猫娘", "text": "第二句"},
        ]
        text = catalog.format_quote(rows)
        self.assertIn(catalog.QUOTE_MARKER, text)
        self.assertLess(text.index("第一句"), text.index("第二句"))
        self.assertEqual(text.count("第二句"), 1)
        self.assertIn(catalog.QUOTE_FOOTER, text)

    def test_quote_caps_lines_and_chars(self):
        rows = [
            {"date": "2026-11-03", "index": index, "time": "18:01",
             "role": "user", "speaker": "主人", "text": "第" * 400}
            for index in range(1, 40)
        ]
        text = catalog.format_quote(rows)
        self.assertIn("没有放进来", text)
        self.assertLessEqual(len(text), catalog.MAX_SEND_CHARS + 200)

    def test_day_prompt(self):
        text = catalog.format_day_prompt("2026-11-03", turns=5)
        self.assertIn(catalog.DAY_PROMPT_MARKER, text)
        self.assertIn("2026-11-03", text)
        self.assertIn("5 句", text)

    def test_topic_template(self):
        rows = [
            {"date": "2026-11-03", "index": 1, "time": "18:01",
             "role": "user", "speaker": "主人", "text": "今天好累。"}
        ]
        text = catalog.format_quote(rows, template="topic")
        self.assertIn(catalog.TOPIC_LEAD, text)
        self.assertIn(catalog.TOPIC_FOOTER, text)
        self.assertNotIn(catalog.QUOTE_FOOTER, text)

    def test_template_text_override(self):
        rows = [
            {"date": "2026-11-03", "index": 1, "time": "18:01",
             "role": "user", "speaker": "主人", "text": "今天好累。"}
        ]
        text = catalog.format_quote(rows, footer="（自定义结尾）")
        self.assertIn("（自定义结尾）", text)
        self.assertNotIn(catalog.QUOTE_FOOTER, text)

        topic = catalog.format_quote(rows, template="topic", lead="（自定义开头）", footer="")
        self.assertIn("（自定义开头）", topic)
        self.assertNotIn(catalog.TOPIC_LEAD, topic)
        self.assertNotIn(catalog.TOPIC_FOOTER, topic)

    def test_mark_query(self):
        text = catalog.mark_query("我今天想起了雨天的那句话", "雨天", limit=20)
        self.assertIn("⟦雨天⟧", text)
        self.assertTrue(text.startswith("…") or len(text) <= 20)
        self.assertEqual(catalog.mark_query("没有命中", "雨天", limit=10), "没有命中")

    def test_empty_quote(self):
        self.assertEqual(catalog.format_quote([]), "")


class CatalogConfigTests(unittest.TestCase):
    def test_defaults_are_silent(self):
        cfg = config_mod.ChronicleConfig()
        self.assertFalse(cfg.catalog_enabled)
        self.assertEqual(cfg.catalog_command, "#拾光")
        self.assertFalse(cfg.catalog_send_respond)
        self.assertEqual(cfg.catalog_max_scan_days, 365)
        self.assertEqual(cfg.catalog_idle_close_minutes, 10)
        self.assertTrue(cfg.catalog_restore_last_search)

    def test_parse_enabled(self):
        cfg = config_mod.ChronicleConfig.from_mapping(
            {
                "chronicle": {
                    "catalog_enabled": True,
                    "catalog_command": "/拾光",
                    "catalog_send_respond": True,
                    "catalog_width": 360,
                    "catalog_ball_size": 56,
                }
            }
        )
        self.assertTrue(cfg.catalog_enabled)
        self.assertEqual(cfg.catalog_command, "/拾光")
        self.assertTrue(cfg.catalog_send_respond)
        self.assertEqual(cfg.catalog_width, 360)
        self.assertEqual(cfg.catalog_ball_size, 56)


class CatalogWindowEnvTests(unittest.TestCase):
    """开窗环境：Python 路径不写死（按安装根逐级找），失败原因给出人话。"""

    def _plugin(self):
        from tests.test_entry_smoke import PLUGIN_MODULE

        return PLUGIN_MODULE

    def test_python_hint_walks_up_to_install_root(self):
        import tempfile

        plugin_mod = self._plugin()
        with tempfile.TemporaryDirectory() as tmp:
            root = pathlib.Path(tmp)
            scripts = root / "bandd" / ".venv" / "Scripts"
            scripts.mkdir(parents=True)
            (scripts / "python.exe").write_bytes(b"")
            plugin_dir = root / ".neko-plugin-installations" / "plugins" / "neko_daily_chronicle"
            plugin_dir.mkdir(parents=True)
            self.assertEqual(plugin_mod._window_python_hint(plugin_dir), scripts)

    def test_python_hint_prefers_vendored_runtime(self):
        import tempfile

        plugin_mod = self._plugin()
        with tempfile.TemporaryDirectory() as tmp:
            root = pathlib.Path(tmp)
            vendored = root / "vendor" / "python"
            vendored.mkdir(parents=True)
            (vendored / "pythonw.exe").write_bytes(b"")
            plugin_dir = root / "plugins" / "neko_daily_chronicle"
            plugin_dir.mkdir(parents=True)
            self.assertEqual(plugin_mod._window_python_hint(plugin_dir), vendored)

    def test_python_hint_none_when_nothing_installed(self):
        import tempfile

        plugin_mod = self._plugin()
        with tempfile.TemporaryDirectory() as tmp:
            plugin_dir = pathlib.Path(tmp) / "plugins" / "neko_daily_chronicle"
            plugin_dir.mkdir(parents=True)
            self.assertIsNone(plugin_mod._window_python_hint(plugin_dir))

    def test_reason_text_is_human_readable(self):
        plugin_mod = self._plugin()
        no_python = plugin_mod._catalog_reason_text("no_python_with_tk")
        self.assertIn("Python", no_python)
        self.assertIn("NEKO_WINDOW_PYTHON", no_python)
        self.assertNotIn("no_python_with_tk", no_python)
        spawn = plugin_mod._catalog_reason_text("spawn_failed -> pythonw.exe: popen_failed")
        self.assertIn("启动失败", spawn)
        self.assertNotIn("spawn_failed", spawn)
        self.assertIn("Tk 图形库", plugin_mod._catalog_reason_text("tk_unavailable: boom"))
        self.assertIn("超时", plugin_mod._catalog_reason_text("ready_timeout"))

    def test_python_install_reasons(self):
        plugin_mod = self._plugin()
        self.assertTrue(plugin_mod._python_needs_install("no_python_with_tk"))
        self.assertTrue(plugin_mod._python_needs_install("spawn_failed -> py.exe: no tkinter.font"))
        self.assertFalse(plugin_mod._python_needs_install("tk_unavailable: boom"))
        self.assertFalse(plugin_mod._python_needs_install("ready_timeout"))
        self.assertFalse(plugin_mod._python_needs_install(""))

    def test_prompt_python_install_opens_download_page_once(self):
        """点「是」打开官方下载页；一小时内再失败不重复弹窗。"""

        import time
        import types
        from unittest import mock

        plugin_mod = self._plugin()
        fake = types.SimpleNamespace(_python_prompt_at=0.0)
        fake._warn_throttled = lambda *a, **k: None
        method = plugin_mod.NekoDailyChroniclePlugin._prompt_python_install

        with mock.patch.object(plugin_mod, "_ask_install_python", return_value=False) as ask:
            method(fake)
            ask.assert_called_once()
        # 用户点了「否」也算问过：冷却期内不再弹
        with mock.patch.object(plugin_mod, "_ask_install_python", return_value=True) as ask:
            method(fake)
            ask.assert_not_called()

        fake._python_prompt_at = 0.0
        with mock.patch.object(
            plugin_mod, "_ask_install_python", return_value=True
        ), mock.patch("webbrowser.open") as opened:
            method(fake)
            opened.assert_called_once_with(plugin_mod.PYTHON_DOWNLOAD_URL)
        self.assertGreater(fake._python_prompt_at, time.time() - 5)


    @unittest.skipUnless(__import__("sys").platform == "win32", "只在 Windows 上验证 MessageBoxW")
    def test_ask_install_python_uses_messagebox(self):
        """原生对话框问一次：点「是」返回 True，点「否」返回 False。"""

        from unittest import mock

        plugin_mod = self._plugin()
        with mock.patch("ctypes.windll", create=True) as windll:
            windll.user32.MessageBoxW.return_value = 6
            self.assertTrue(plugin_mod._ask_install_python())
            text = windll.user32.MessageBoxW.call_args[0][1]
            self.assertIn("Python", text)
            self.assertIn("tcl/tk", text)
            windll.user32.MessageBoxW.return_value = 7
            self.assertFalse(plugin_mod._ask_install_python())


if __name__ == "__main__":
    unittest.main()
