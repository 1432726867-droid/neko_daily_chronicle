"""多角色档案：目录解析、默认档案探测、惰性建档（纯逻辑，不依赖宿主 SDK）。"""

from __future__ import annotations

import json
import pathlib
import shutil
import tempfile
import unittest

from chronicle import archive as archive_mod
from chronicle import config as config_mod
from chronicle.models import Turn
from chronicle.store import ChronicleStore


def make_temp_dir() -> pathlib.Path:
    return pathlib.Path(tempfile.mkdtemp(prefix="chronicle-archive-"))


class SafeNameTests(unittest.TestCase):
    def test_illegal_chars_become_underscores(self) -> None:
        self.assertEqual(archive_mod.safe_name('a/b\\c:d*e?f"g<h>i|j'), "a_b_c_d_e_f_g_h_i_j")

    def test_blank_and_long_names(self) -> None:
        self.assertEqual(archive_mod.safe_name("   "), "")
        self.assertEqual(archive_mod.safe_name("..."), "")
        long_name = "角" * 80
        self.assertLessEqual(len(archive_mod.safe_name(long_name)), 48)

    def test_character_from_source(self) -> None:
        self.assertEqual(archive_mod.character_from_source("host.store:YUI"), "YUI")
        self.assertEqual(archive_mod.character_from_source("bus.memory"), "")
        self.assertEqual(archive_mod.character_from_source(""), "")


class DetectDefaultCharacterTests(unittest.TestCase):
    def setUp(self) -> None:
        self.root = make_temp_dir()
        self.addCleanup(lambda: shutil.rmtree(self.root, ignore_errors=True))

    def _write(self, day: str, rows: list[dict]) -> None:
        raw = self.root / "raw"
        raw.mkdir(parents=True, exist_ok=True)
        payload = "\n".join(json.dumps(row, ensure_ascii=False) for row in rows)
        (raw / f"{day}.jsonl").write_text(payload + "\n", encoding="utf-8")

    def test_picks_most_common_host_store(self) -> None:
        self._write(
            "2026-12-01",
            [
                {"source": "host.store:YUI", "text": "a"},
                {"source": "host.store:YUI", "text": "b"},
                {"source": "bus.memory", "text": "c"},
            ],
        )
        self.assertEqual(archive_mod.detect_default_character(self.root), "YUI")

    def test_latest_day_wins(self) -> None:
        self._write("2026-12-01", [{"source": "host.store:YUI", "text": "a"}])
        self._write("2026-12-02", [{"source": "host.store:花蕾", "text": "b"}])
        self.assertEqual(archive_mod.detect_default_character(self.root), "花蕾")

    def test_no_hint_falls_back(self) -> None:
        self.assertEqual(archive_mod.detect_default_character(self.root, "YUI"), "YUI")
        self.assertEqual(archive_mod.detect_default_character(None, "YUI"), "YUI")
        self.assertEqual(archive_mod.detect_default_character(self.root), "")


class RegistryTests(unittest.TestCase):
    def setUp(self) -> None:
        self.root = make_temp_dir()
        self.addCleanup(lambda: shutil.rmtree(self.root, ignore_errors=True))
        self.cfg = config_mod.ChronicleConfig()
        self.registry = archive_mod.ArchiveRegistry(self.root, lambda: self.cfg)
        default_store = ChronicleStore(self.root, self.cfg)
        default_store.ensure_dirs()
        self.registry.adopt_default_store(default_store)
        self.registry.set_default("YUI")

    def test_default_uses_data_root_itself(self) -> None:
        self.assertEqual(self.registry.root("YUI"), self.root)
        self.assertIs(self.registry.get("YUI"), self.registry.get(""))
        store = self.registry.get("YUI")
        self.assertEqual(store.root, self.root)
        self.assertTrue((self.root / "raw").is_dir())

    def test_other_character_lazily_created(self) -> None:
        other = self.registry.root("芭芭拉")
        self.assertEqual(other, self.root / "characters" / "芭芭拉")
        self.assertFalse(other.exists())
        store = self.registry.get("芭芭拉")
        self.assertIsNotNone(store)
        self.assertTrue((other / "raw").is_dir())
        self.assertTrue(self.registry.known("芭芭拉"))
        self.assertIn("YUI", self.registry.list_names())
        self.assertIn("芭芭拉", self.registry.list_names())

    def test_unsafe_name_is_used_as_directory(self) -> None:
        store = self.registry.get("a/b")
        self.assertEqual(store.root, self.root / "characters" / "a_b")

    def test_default_survives_reload(self) -> None:
        self.registry.get("芭芭拉")
        again = archive_mod.ArchiveRegistry(self.root, lambda: self.cfg)
        self.assertEqual(again.default, "YUI")
        self.assertIn("芭芭拉", again.list_names())

    def test_group_by_character_falls_back(self) -> None:
        turns = [
            Turn(ts=1.0, text="一", character="YUI"),
            Turn(ts=2.0, text="二"),
            Turn(ts=3.0, text="三", character="芭芭拉"),
        ]
        grouped = archive_mod.group_by_character(turns, "YUI")
        self.assertEqual(sorted(grouped), ["YUI", "芭芭拉"])
        self.assertEqual(len(grouped["YUI"]), 2)
        self.assertEqual(len(grouped["芭芭拉"]), 1)


class TurnCharacterTests(unittest.TestCase):
    def test_roundtrip_keeps_character(self) -> None:
        turn = Turn(ts=1.0, text="台词", role="user", character="芭芭拉")
        self.assertEqual(turn.to_json()["character"], "芭芭拉")
        self.assertEqual(Turn.from_json(turn.to_json()).character, "芭芭拉")

    def test_old_rows_without_character(self) -> None:
        turn = Turn.from_json({"ts": 1.0, "text": "旧数据", "role": "user"})
        self.assertEqual(turn.character, "")


if __name__ == "__main__":
    unittest.main()
