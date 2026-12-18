"""scripts/match_summits.py の単体テスト（UT 7.5 サミットリストの突合と申請内容反映版の生成）。

期待値は LLD 7.5・2.2・7.1 と UT 7.5 から写した値で、match_summits の定数や出力から写していない。
"""

import contextlib
import importlib
import io
import os
import sys
import tempfile
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(ROOT / "scripts"))
match_summits = importlib.import_module("match_summits")
cmp5_common = importlib.import_module("cmp5_common")

JN = cmp5_common.JsonNumber

AZ = cmp5_common.ACTIVATION_ZONE
DZ = cmp5_common.DELETE_ZONE

# UT 7.5 の共通の準備「同じプロセス」の {redo}
REDO = "scripts/run_pipeline.sh を --phase なしで起動して、フェーズ2 から通しでやり直す"

# UT 7.5 の共通の準備「ピークとゾーン」: ピークは P1・P2 と、表に無い画素 (9, 9)
P1 = ((1, 1), "35.10000000", "138.10000000")
P2 = ((2, 2), "35.20000000", "138.20000000")
P9 = ((9, 9), "36.00000000", "139.00000000")


def make_tmp(test: unittest.TestCase) -> str:
    """一時のディレクトリを作って絶対パスを返す。テストの後に消す。"""
    tmp = tempfile.TemporaryDirectory()
    test.addCleanup(tmp.cleanup)
    return os.path.abspath(tmp.name)


def peak_table(*peaks):
    """ピークの表。値は使う 2 つの鍵だけ（UT 7.5「ピークとゾーン」）。"""
    return {
        pixel: cmp5_common.MergedPeakRow("m.csv", n + 2, {"peak_lat": lat, "peak_lon": lon})
        for n, (pixel, lat, lon) in enumerate(peaks)
    }


def zone(index, peak, kind):
    """ゾーン。geometry は x（= index）を左端とする一辺 1 の四角で、数は JsonNumber。"""
    pixel, lat, lon = peak
    x = JN(str(index))
    x1 = JN(str(index + 1))
    zero, one = JN("0"), JN("1")
    geometry = {"type": "Polygon", "coordinates": [[[x, zero], [x1, zero], [x1, one], [x, one], [x, zero]]]}
    properties = {"peak_lat": JN(lat), "peak_lon": JN(lon)}
    return cmp5_common.ZoneFeature(index, kind, pixel, True, geometry, properties)


def zones_of(*specs):
    """(ピーク, 種類) の並びから、index を 1 から振ったゾーンの並びを作る。"""
    return [zone(i, peak, kind) for i, (peak, kind) in enumerate(specs, start=1)]


class SameProcessTest(unittest.TestCase):
    """UT 7.5 の「同じプロセス」。"""

    def setUp(self):
        match_summits._config_opt = ""
        match_summits._outputs_placed = False
        match_summits._replacing = False

    def call(self, func, *args):
        """func を呼ぶ。(終了コード〈戻れば None〉, 戻り値, 標準出力, 標準エラー出力) を返す。"""
        out, err = io.StringIO(), io.StringIO()
        code, result = None, None
        with contextlib.redirect_stdout(out), contextlib.redirect_stderr(err):
            try:
                result = func(*args)
            except SystemExit as e:
                code = e.code
        return code, result, out.getvalue(), err.getvalue()

    def assert_returns(self, func, *args):
        """止まらずに戻ることを照らして、戻り値を返す。"""
        code, result, _, err = self.call(func, *args)
        self.assertIsNone(code, err)
        return result

    def assert_stops(self, func, args, code, what, action):
        """終了コードと、標準エラー出力の 2 行（ERROR: と 対処:）の全文を照らす。"""
        got, _, _, err = self.call(func, *args)
        self.assertEqual(got, code, err)
        self.assertEqual(err, f"ERROR: {what}\n対処: {action}\n")


class MatchZonesToPeaksTest(SameProcessTest):
    def test_ut_match_summits_001(self):  # trace: UT-match_summits-001
        peaks = peak_table(P1, P2)
        path = os.path.join(make_tmp(self), "merged_peak.geojson")
        zones = zones_of((P1, AZ), (P1, DZ), (P2, AZ), (P2, DZ))
        for label, ordered in (("a", zones), ("b", [zones[3], zones[2], zones[1], zones[0]])):
            with self.subTest(label):
                got = self.assert_returns(match_summits.match_zones_to_peaks, peaks, ordered, path)
                self.assertIsInstance(got, dict)
                self.assertEqual(list(got), [(1, 1), (2, 2)])
                self.assertEqual(got[(1, 1)], match_summits.PeakZones(zones[0], zones[1]))
                self.assertEqual(got[(2, 2)], match_summits.PeakZones(zones[2], zones[3]))
                self.assertEqual(got[(1, 1)].activation.index, 1)
                self.assertEqual(got[(1, 1)].delete.index, 2)
                self.assertEqual(got[(2, 2)].activation.index, 3)
                self.assertEqual(got[(2, 2)].delete.index, 4)

    def test_ut_match_summits_002(self):  # trace: UT-match_summits-002
        peaks = peak_table(P1, P2)
        path = os.path.join(make_tmp(self), "merged_peak.geojson")
        head = f"merged_peak.geojson のゾーンが merged_peak.csv と食い違う: {path}: "
        p9_az = "36.00000000,139.00000000 の activation_zone（ピークが merged_peak.csv に無い）"
        p9_dz = "36.00000000,139.00000000 の delete_zone（ピークが merged_peak.csv に無い）"
        p1_both = "35.10000000,138.10000000 の activation_zone・delete_zone（ゾーンが merged_peak.geojson に無い）"
        p2_both = "35.20000000,138.20000000 の activation_zone・delete_zone（ゾーンが merged_peak.geojson に無い）"
        p2_dz = "35.20000000,138.20000000 の delete_zone（ゾーンが merged_peak.geojson に無い）"
        cases = (
            ("a", ((P1, AZ), (P1, DZ), (P9, AZ), (P2, AZ)), f"{p9_az}、{p2_dz}"),
            ("b", ((P1, AZ), (P1, DZ), (P2, AZ), (P2, DZ), (P9, AZ), (P9, DZ)), f"{p9_az}、{p9_dz}"),
            ("c", ((P1, AZ), (P1, DZ)), p2_both),
            ("d", ((P1, AZ), (P1, DZ), (P2, AZ), (P2, DZ), (P9, DZ), (P9, AZ)), f"{p9_dz}、{p9_az}"),
            ("e", ((P2, AZ),), f"{p1_both}、{p2_dz}"),
        )
        for label, specs, list_text in cases:
            with self.subTest(label):
                self.assert_stops(
                    match_summits.match_zones_to_peaks,
                    (peaks, zones_of(*specs), path),
                    1,
                    head + list_text,
                    REDO,
                )

    def test_ut_match_summits_003(self):  # trace: UT-match_summits-003
        path = os.path.join(make_tmp(self), "merged_peak.geojson")
        head = f"merged_peak.geojson のゾーンが merged_peak.csv と食い違う: {path}: "
        with self.subTest("a"):
            got = self.assert_returns(match_summits.match_zones_to_peaks, {}, [], path)
            self.assertIsInstance(got, dict)
            self.assertEqual(got, {})
        with self.subTest("b"):
            self.assert_stops(
                match_summits.match_zones_to_peaks,
                (peak_table(P1), [], path),
                1,
                head
                + "35.10000000,138.10000000 の activation_zone・delete_zone（ゾーンが merged_peak.geojson に無い）",
                REDO,
            )
        with self.subTest("c"):
            self.assert_stops(
                match_summits.match_zones_to_peaks,
                ({}, zones_of((P1, AZ), (P1, DZ)), path),
                1,
                head
                + "35.10000000,138.10000000 の activation_zone（ピークが merged_peak.csv に無い）、"
                + "35.10000000,138.10000000 の delete_zone（ピークが merged_peak.csv に無い）",
                REDO,
            )


class InputErrorAdviceTest(SameProcessTest):
    def test_ut_match_summits_019(self):  # trace: UT-match_summits-019
        symbols = ("MP1", "MP2", "MP3", "ZF1", "ZF2", "ZF3", "ZF4")
        for symbol in symbols:
            with self.subTest("a", symbol=symbol):
                match_summits._config_opt = ""
                self.assertEqual(match_summits._input_error_advice(symbol), REDO)
        with self.subTest("b"):
            match_summits._config_opt = " --config /a.ini"
            self.assertEqual(
                match_summits._input_error_advice("MP3"),
                "scripts/run_pipeline.sh --config /a.ini を --phase なしで起動して、フェーズ2 から通しでやり直す",
            )
            match_summits._config_opt = ""
        with self.subTest("c"):
            with self.assertRaises(ValueError):
                match_summits._input_error_advice("XX")


if __name__ == "__main__":
    unittest.main()
