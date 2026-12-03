"""像元型号表的单元测试（纯 Python，不需要相机/位移台）。

运行：
    python -m unittest discover -s tests -v
"""

from __future__ import annotations

import json
import os
import sys
import tempfile
import unittest
from pathlib import Path

APP_DIR = Path(__file__).resolve().parents[1] / "app"
sys.path.insert(0, str(APP_DIR))

import pixel_size_table as pst  # noqa: E402


class PixelSizeTableTest(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self._tmp.cleanup)
        self.table = Path(self._tmp.name) / "pixel_sizes.json"
        self._previous = os.environ.get(pst.FILE_ENV)
        os.environ[pst.FILE_ENV] = str(self.table)
        pst.load(refresh=True)

    def tearDown(self) -> None:
        if self._previous is None:
            os.environ.pop(pst.FILE_ENV, None)
        else:
            os.environ[pst.FILE_ENV] = self._previous
        pst.load(refresh=True)

    def test_table_path_follows_env(self) -> None:
        self.assertEqual(pst.table_path(), self.table)

    def test_builtin_lookup(self) -> None:
        self.assertEqual(pst.lookup("ZYLA-5.5-USB3"), (6.5, "ZYLA-5.5-USB3"))
        self.assertEqual(pst.lookup("pco.panda 26"), (2.5, "pco.panda 26"))

    def test_lookup_ignores_case_and_punctuation(self) -> None:
        self.assertEqual(pst.lookup("zyla 5.5 usb3")[0], 6.5)
        self.assertEqual(pst.lookup("ZYLA_5.5_USB3")[0], 6.5)

    def test_prefix_match_when_values_agree(self) -> None:
        # ZYLA-5.5 会命中 USB3 / CL 两行，都是 6.5，允许直接采用
        self.assertEqual(pst.lookup("ZYLA-5.5")[0], 6.5)

    def test_unknown_model_returns_none(self) -> None:
        self.assertIsNone(pst.lookup("SFT-1000"))
        self.assertIsNone(pst.lookup(""))
        self.assertIsNone(pst.lookup("   "))

    def test_remember_writes_file_and_matches_later(self) -> None:
        path = pst.remember("SIMCAM CMOS", 6.5)
        self.assertEqual(path, self.table)
        self.assertTrue(self.table.exists())
        self.assertEqual(json.loads(self.table.read_text("utf-8"))["SIMCAM CMOS"], 6.5)
        self.assertEqual(pst.lookup("simcam cmos"), (6.5, "SIMCAM CMOS"))

    def test_remember_keeps_existing_entries(self) -> None:
        pst.remember("CAM-A", 3.45)
        pst.remember("CAM-B", 9.0)
        data = json.loads(self.table.read_text("utf-8"))
        self.assertEqual(data, {"CAM-A": 3.45, "CAM-B": 9.0})

    def test_file_overrides_builtin(self) -> None:
        self.table.write_text(json.dumps({"ZYLA-5.5-USB3": 3.0}), "utf-8")
        pst.load(refresh=True)
        self.assertEqual(pst.lookup("ZYLA-5.5-USB3")[0], 3.0)

    def test_invalid_values_rejected(self) -> None:
        for bad in (0, -1, 1e9, float("nan")):
            with self.assertRaises(ValueError):
                pst.remember("BAD", bad)

    def test_invalid_file_entries_ignored(self) -> None:
        self.table.write_text(
            json.dumps({"GOOD": 4.0, "TEXT": "abc", "TOOBIG": 5000}), "utf-8"
        )
        pst.load(refresh=True)
        self.assertEqual(pst.lookup("GOOD")[0], 4.0)
        self.assertIsNone(pst.lookup("TEXT"))
        self.assertIsNone(pst.lookup("TOOBIG"))

    def test_corrupt_file_falls_back_to_builtin(self) -> None:
        self.table.write_text("{ not json", "utf-8")
        pst.load(refresh=True)
        self.assertEqual(pst.lookup("ZYLA-5.5-USB3")[0], 6.5)


if __name__ == "__main__":
    unittest.main()
