"""scripts/cmp5_common.py の単体テスト（UT 7.1 CMP5 の共通部品）。

期待値は LLD 2.4・7.1 と UT 7.1 から導いた値で、cmp5_common の定数や出力から写していない。
"""

import importlib
import math
import os
import sys
import tempfile
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(ROOT / "scripts"))
cmp5_common = importlib.import_module("cmp5_common")


def write_temp_file(test: unittest.TestCase, name: str, data: bytes) -> str:
    """一時のディレクトリにファイルを書いて絶対パスを返す。ディレクトリはテストの後に消す。"""
    tmp = tempfile.TemporaryDirectory()
    test.addCleanup(tmp.cleanup)
    path = os.path.join(os.path.abspath(tmp.name), name)
    with open(path, "wb") as f:
        f.write(data)
    return path


class PixelAndCoordTest(unittest.TestCase):
    def test_ut_cmp5_common_001(self):  # trace: UT-cmp5_common-001
        # 2.4 の表 6
        table = [
            ("85.05112693", "-179.99997854", 0, 0),
            ("36.00465613", "139.99880075", 7456512, 3293952),
            ("34.99999777", "134.99997854", 7340031, 3322709),
            ("34.99999777", "135.00002146", 7340032, 3322709),
            ("35.0", "135.0", 7340032, 3322709),
            ("26.50001531", "127.00000048", 7153618, 3553537),
            ("26.50001531", "126.99995756", 7153617, 3553537),
            ("21.33333320", "136.49999857", 7374984, 3685300),
            ("21.33337317", "136.49999857", 7374984, 3685299),
            ("46.00457835", "148.99660349", 7666176, 2984192),
            ("0.0", "-180.0", 0, 4194304),
        ]
        for lat, lon, gx, gy in table:
            with self.subTest(lat=lat, lon=lon):
                got = cmp5_common.latlon_to_z15_pixel(float(lat), float(lon))
                self.assertEqual(got, (gx, gy))
                self.assertIs(type(got[0]), int)
                self.assertIs(type(got[1]), int)

    def test_ut_cmp5_common_002(self):  # trace: UT-cmp5_common-002
        lats = [
            "35.0",
            "85.05112693",
            "-85.0511287",
            "-85.05112877980662",
            "-85.0511287798066",
            "85.05112877980659",
            "0",
            "-0",
            "+35.5",
            "35.00000000",
        ]
        lons = ["-180", "179.99999999", "135.0", "-0.0"]
        for axis, texts in (("lat", lats), ("lon", lons)):
            for text in texts:
                with self.subTest(axis=axis, text=text):
                    self.assertIs(cmp5_common.is_valid_coord(text, axis), True)

    def test_ut_cmp5_common_003(self):  # trace: UT-cmp5_common-003
        texts = [
            "",
            " 35.0",
            "35.0 ",
            "1e3",
            "35.",
            ".5",
            "NaN",
            "nan",
            "Infinity",
            "inf",
            "1_0",
            "３５",
            "0x10",
            "35,0",
            "1" + "0" * 400,
        ]
        for text in texts:
            with self.subTest(text=text):
                self.assertIs(cmp5_common.is_valid_coord(text, "lat"), False)

    def test_ut_cmp5_common_004(self):  # trace: UT-cmp5_common-004
        lats = [
            "90",
            "-90",
            "360",
            "-360",
            "89.99999999999999999999",
            "85.05112878",
            "-85.05112878",
            "85.0511287798066",
            "85.05112877980662",
            "-85.0511287798067",
            "89.0",
            "-89.0",
            "89.5",
            "-89.9999999",
            "-89.99999999",
            "-89.9999999999999",
        ]
        lons = ["180", "-180.00000001", "179.999999999999999999", "360"]
        for axis, texts in (("lat", lats), ("lon", lons)):
            for text in texts:
                with self.subTest(axis=axis, text=text):
                    self.assertIs(cmp5_common.is_valid_coord(text, axis), False)

    def test_ut_cmp5_common_005(self):  # trace: UT-cmp5_common-005
        for axis in ("x", "LAT"):
            with self.subTest(axis=axis):
                with self.assertRaises(ValueError):
                    cmp5_common.is_valid_coord("35.0", axis)


class GreatCircleTest(unittest.TestCase):
    def test_ut_cmp5_common_006(self):  # trace: UT-cmp5_common-006
        dist = cmp5_common.great_circle_m
        with self.subTest("a"):
            self.assertEqual(dist(35.0, 135.0, 35.0, 135.0), 0.0)
        with self.subTest("b"):
            got = dist(35.0, 135.0, 36.0, 135.0)
            self.assertLessEqual(abs(got - 111195.08023353307), 1e-6)
            self.assertLessEqual(abs(got - 6371008.8 * math.pi / 180), 1e-6)
        with self.subTest("c"):
            got = dist(0.0, 0.0, 0.0, 180.0)
            self.assertLessEqual(abs(got - 20015114.442035925), 1e-6)
            self.assertLessEqual(abs(got - 6371008.8 * math.pi), 1e-6)
        with self.subTest("d"):
            got = dist(34.99999777, 135.00002146, 35.0, 135.0003)
            self.assertLessEqual(abs(got - 25.372216620090683), 1e-6)
        with self.subTest("e"):
            self.assertEqual(
                dist(35.0, 135.0003, 34.99999777, 135.00002146),
                dist(34.99999777, 135.00002146, 35.0, 135.0003),
            )


class AnalysisIdTest(unittest.TestCase):
    def test_ut_cmp5_common_007(self):  # trace: UT-cmp5_common-007
        cases = [
            ("3-5339.csv", ("3-5339", "normal")),
            ("3-0123.geojson", ("3-0123", "normal")),
            ("4-5339-NW.csv", ("4-5339-NW", "wide")),
            ("5-5339-NE.csv", ("5-5339-NE", "wide")),
            ("6-0123-SE.csv", ("6-0123-SE", "wide")),
            ("4-5339-SW.geojson", ("4-5339-SW", "wide")),
        ]
        for name, expected in cases:
            with self.subTest(name=name):
                self.assertEqual(cmp5_common.parse_analysis_id(name), expected)

    def test_ut_cmp5_common_008(self):  # trace: UT-cmp5_common-008
        names = [
            "3-533.csv",
            "3-53399.csv",
            "7-5339-NW.csv",
            "4-5339.csv",
            "3-5339-NW.csv",
            "4-5339-nw.csv",
            "4-5339-NN.csv",
            "x.csv",
            "3-５３３９.csv",
            "3-5339.csv.tmp",
            ".csv",
        ]
        for name in names:
            with self.subTest(name=name):
                self.assertEqual(cmp5_common.parse_analysis_id(name), (os.path.splitext(name)[0], "invalid"))
        with self.subTest("3-5339.csv.tmp の 1 つ目"):
            self.assertEqual(cmp5_common.parse_analysis_id("3-5339.csv.tmp")[0], "3-5339.csv")
        with self.subTest(".csv の 1 つ目"):
            self.assertEqual(cmp5_common.parse_analysis_id(".csv")[0], ".csv")


class InputErrorTest(unittest.TestCase):
    def test_ut_cmp5_common_024(self):  # trace: UT-cmp5_common-024
        e = cmp5_common.InputError("MP1", "x")
        self.assertTrue(issubclass(cmp5_common.InputError, Exception))
        self.assertEqual(e.symbol, "MP1")
        self.assertEqual(e.what, "x")
        self.assertEqual(str(e), "x")


if __name__ == "__main__":
    unittest.main()
