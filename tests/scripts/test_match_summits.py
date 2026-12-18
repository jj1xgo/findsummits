"""scripts/match_summits.py の単体テスト（UT 7.5 サミットリストの突合と申請内容反映版の生成）。

期待値は LLD 7.5・2.2・7.1 と UT 7.5 から写した値で、match_summits の定数や出力から写していない。
"""

import contextlib
import dataclasses
import datetime
import importlib
import io
import json
import os
import signal
import subprocess
import sys
import tempfile
import time
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(ROOT / "scripts"))
match_summits = importlib.import_module("match_summits")
cmp5_common = importlib.import_module("cmp5_common")

JN = cmp5_common.JsonNumber

AZ = cmp5_common.ACTIVATION_ZONE
DZ = cmp5_common.DELETE_ZONE

CHILD_LIMIT = 60.0  # 子が終わるのを待つ上限（秒。UT 1.2「待ちの上限」）
RECOVER_LIMIT = 5.0  # 止めた後の回収の上限（秒）

# UT 7.5 の共通の準備「同じプロセス」の {redo}・{rerun4}
REDO = "scripts/run_pipeline.sh を --phase なしで起動して、フェーズ2 から通しでやり直す"
RERUN4 = "scripts/run_pipeline.sh --phase 4 を起動し直す"

# UT 7.5 の共通の準備「SOTA サミットリスト CSV」
SUMMITS_LINE1 = "SOTA Summits List (Date=18/10/2026)"
SUMMITS_HEADER = (
    "SummitCode,AssociationName,RegionName,SummitName,AltM,AltFt,GridRef1,GridRef2,"
    "Longitude,Latitude,Points,BonusPoints,ValidFrom,ValidTo,ActivationCount,ActivationDate,ActivationCall"
)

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


def write_file(path: str, data: bytes | str) -> str:
    """ファイルを書いてパスを返す。str は UTF-8 で、改行を変えずに書く。"""
    Path(path).write_bytes(data.encode("utf-8") if isinstance(data, str) else data)
    return path


def row(code, name, alt, lon, lat, valid_to):
    """UT 7.5「SOTA サミットリスト CSV」のデータの行（17 欄。使う列は 0・3・4・8・9・13 欄目）。"""
    return f"{code},A,R,{name},{alt},0,0,0,{lon},{lat},1,0,01/01/2020,{valid_to},0,,"


def summits_text(*lines, line1=SUMMITS_LINE1, header=SUMMITS_HEADER):
    """1 行目、見出し、データの行（改行は LF）。lines の要素 1 つが 1 行で、空文字列は空行。"""
    return "\n".join([line1, header, *lines]) + "\n"


def summits_file(test, data):
    """新しい <tmp> に SOTA サミットリスト CSV を書いて絶対パスを返す。"""
    return write_file(os.path.join(make_tmp(test), "s.csv"), data)


def summits_advice(path):
    """UT 7.5 の {summits_advice}。"""
    return f"SOTA サミットリスト CSV を提供元から落とし直して {path} に置いてから、{RERUN4}"


def summits_unreadable_action(path):
    """UT 7.5 の SS2 の 2 行目。"""
    return (
        f"{path} の読み取りの権限と、UTF-8 で保存されていることを確かめるか、"
        f"提供元から落とし直して {path} に置いてから、{RERUN4}"
    )


def update_advice(directory):
    """UT 7.5 の {update_advice}。"""
    return (
        f"登録変更リストのページを元のまま保存し直して {directory} に置く"
        f"（ブラウザの保存の種類によっては、HTML に作り直されて XHTML として読めなくなる）。直してから、{RERUN4}"
    )


def ux1(directory):
    """UT 7.5 の UX1 の (1 行目, 2 行目)。"""
    return (
        f"登録変更リストが無い: {directory}（ファイル名が sota_updatelist_<4 桁の年>.xhtml の形のもの）",
        update_advice(directory),
    )


def place_link(tmp):
    """UT 7.5「リンクの置き場」。<tmp>/real/child を作り、<tmp>/link から指す。<tmp>/link/.. は <tmp>/real になる。"""
    os.makedirs(os.path.join(tmp, "real", "child"))
    os.symlink(os.path.join(tmp, "real", "child"), os.path.join(tmp, "link"))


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

    def assert_stops_with_prefix(self, func, args, code, what_prefix, action):
        """終了コードと、1 行目が what_prefix で始まること、2 行目の全文を照らす（UT が「…で始まる」と書いたもの）。"""
        got, _, _, err = self.call(func, *args)
        self.assertEqual(got, code, err)
        lines = err.split("\n")
        self.assertEqual(len(lines), 3, err)
        self.assertEqual(lines[2], "")
        self.assertTrue(lines[0].startswith(f"ERROR: {what_prefix}"), lines[0])
        self.assertEqual(lines[1], f"対処: {action}")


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


# UT 7.5 004 の (a)。3 行目から 9 行目（空行）まで
SUMMITS_004_LINES = (
    row("JA/HS-001", "山A", "100", "132.5", "34.5", "31/12/2099"),
    row("JA/HS-002", "山B", "200", "132.6", "34.6", "18/10/2026"),
    row("JA/HS-003", "山C", "300", "132.7", "34.7", "17/10/2026"),
    row("JA5/KC-001", "山D", "400", "132.8", "34.8", "31/12/2099"),
    row("JA/KC-002", "山E", "500", "132.9", "34.9", "01/01/2000"),
    row("W7W/LC-001", "Peak", "x", "xx", "yy", "bad"),
    "",
)


class ReadSummitsListTest(SameProcessTest):
    def test_ut_match_summits_004(self):  # trace: UT-match_summits-004
        text = summits_text(*SUMMITS_004_LINES)
        tmp_c = make_tmp(self)
        place_link(tmp_c)
        write_file(os.path.join(tmp_c, "real", "s.csv"), text)
        inputs = (
            ("a", summits_file(self, text)),
            ("b", summits_file(self, b"\xef\xbb\xbf" + text.encode("utf-8"))),
            ("c", os.path.join(tmp_c, "link", "..", "s.csv")),
        )
        for label, path in inputs:
            with self.subTest(label):
                got = self.assert_returns(match_summits.read_summits_list, path)
                self.assertIsInstance(got, match_summits.SummitsList)
                self.assertEqual(got.ref_date, datetime.date(2026, 10, 18))
                self.assertEqual(
                    got.summits,
                    [
                        match_summits.Summit("JA/HS-001", "山A", "100", "34.5", "132.5", 3),
                        match_summits.Summit("JA/HS-002", "山B", "200", "34.6", "132.6", 4),
                        match_summits.Summit("JA5/KC-001", "山D", "400", "34.8", "132.8", 6),
                    ],
                )
                self.assertEqual(got.retired_count, 2)
                self.assertEqual(got.retired_codes, frozenset({"JA/HS-003", "JA/KC-002"}))
                self.assertEqual(got.region_assocs, {"HS": frozenset({"JA"}), "KC": frozenset({"JA", "JA5"})})

    def test_ut_match_summits_005(self):  # trace: UT-match_summits-005
        head = "SOTA サミットリスト CSV の書式が違う: "
        fmt = "1 行目が SOTA Summits List (Date=DD/MM/YYYY) の形でない: "
        file_cases = (
            ("c", b"\xff\xfe\x00", "UTF-8 として読めない", "ss2"),
            ("d", b"", "基準日の行が無い", "ss3"),
            ("e", summits_text(line1="Hello"), fmt + "Hello", "ss3"),
            (
                "f",
                summits_text(line1="SOTA Summits List (Date=31/02/2026)"),
                "基準日が暦に無い: SOTA Summits List (Date=31/02/2026)",
                "ss3",
            ),
            ("g", SUMMITS_LINE1 + "\n", "見出しの行が無い", "ss3"),
            ("h", summits_text(header=SUMMITS_HEADER.replace(",ValidTo", "")), "見出しに列 ValidTo が無い", "ss3"),
            ("j", "\n" + SUMMITS_LINE1 + "\n", fmt, "ss3"),
        )
        with self.subTest("a"):
            path = os.path.join(make_tmp(self), "none.csv")
            self.assert_stops(
                match_summits.read_summits_list,
                (path,),
                1,
                f"SOTA サミットリスト CSV が無い: {path}",
                summits_advice(path),
            )
        with self.subTest("b"):
            path = make_tmp(self)
            self.assert_stops(
                match_summits.read_summits_list,
                (path,),
                1,
                f"SOTA サミットリスト CSV を読めない: {path}: Is a directory",
                summits_unreadable_action(path),
            )
        for label, data, detail, kind in file_cases:
            with self.subTest(label):
                path = summits_file(self, data)
                if kind == "ss2":
                    what = f"SOTA サミットリスト CSV を読めない: {path}: {detail}"
                    action = summits_unreadable_action(path)
                else:
                    what = f"{head}{path}: {detail}"
                    action = summits_advice(path)
                self.assert_stops(match_summits.read_summits_list, (path,), 1, what, action)
        with self.subTest("i"):
            path = summits_file(self, summits_text('JA/HS-001,"abc"x'))
            self.assert_stops_with_prefix(
                match_summits.read_summits_list,
                (path,),
                1,
                f"{head}{path}: 3 行目を CSV として読めない:",
                summits_advice(path),
            )

    def test_ut_match_summits_006(self):  # trace: UT-match_summits-006
        names = ("code", "name", "alt", "lon", "lat", "valid_to")
        good = dict(zip(names, ("JA/HS-001", "山A", "100", "132.5", "34.5", "31/12/2099"), strict=True))

        def line(**changed):
            return row(*({**good, **changed}[n] for n in names))

        head = "SOTA サミットリスト CSV の値が読めない: "
        date_detail = "の ValidTo が DD/MM/YYYY の日付として読めない: "
        cases = (
            ("a", (line(lat=" 34.5"),), "3 行目の Latitude が 座標として読めない:  34.5"),
            ("b", (line(lon="abc"),), "3 行目の Longitude が 座標として読めない: abc"),
            ("c", (line(alt="1.5"),), "3 行目の AltM が 整数として読めない: 1.5"),
            ("d", (line(valid_to="1/1/2020"),), f"3 行目{date_detail}1/1/2020"),
            ("e", (line(valid_to="31/02/2026"),), f"3 行目{date_detail}31/02/2026"),
            (
                "f",
                ("JA/HS-001,A,R,山A,100,0,0,0,132.5,34.5",),
                "3 行目の欄が足りない: 使う列は 14 欄目まで、この行は 10 欄",
            ),
            (
                "h",
                (line(lat="abc"), line(code="JA/HS-002", alt="1.5")),
                "3 行目の Latitude が 座標として読めない: abc",
            ),
        )
        for label, lines, detail in cases:
            with self.subTest(label):
                path = summits_file(self, summits_text(*lines))
                self.assert_stops(
                    match_summits.read_summits_list, (path,), 1, f"{head}{path}: {detail}", summits_advice(path)
                )
        with self.subTest("g"):
            path = summits_file(self, summits_text("JA/HS-001,A,R,山A,100,0,0,0,132.5,34.5,1,0,01/01/2020,31/12/2099"))
            got = self.assert_returns(match_summits.read_summits_list, path)
            self.assertEqual(len(got.summits), 1)

    def test_ut_match_summits_007(self):  # trace: UT-match_summits-007
        def r(code, valid_to="31/12/2099", alt="100"):
            return row(code, "山", alt, "132.5", "34.5", valid_to)

        head = "SOTA サミットリスト CSV に同じ SummitCode の行が 2 つ以上ある: "
        a_lines = (r("JA/HS-001"), r("JA/HS-002"), r("JA/HS-001"), r("JA/HS-002"), r("JA/HS-002"))
        ss5 = (
            ("a", a_lines, "JA/HS-001（3、5 行目）、JA/HS-002（4、6、7 行目）"),
            ("b", (r("JA/HS-001"), r("JA/HS-001", "01/01/2000")), "JA/HS-001（3、4 行目）"),
            (
                "e",
                (r("JA/HS-002"), r("JA/HS-001"), r("JA/HS-001"), r("JA/HS-002")),
                "JA/HS-002（3、6 行目）、JA/HS-001（4、5 行目）",
            ),
        )
        for label, lines, listing in ss5:
            with self.subTest(label):
                path = summits_file(self, summits_text(*lines))
                self.assert_stops(
                    match_summits.read_summits_list, (path,), 1, f"{head}{path}: {listing}", summits_advice(path)
                )
        with self.subTest("c"):
            path = summits_file(self, summits_text(*a_lines, r("JA/HS-009", alt="1.5")))
            self.assert_stops(
                match_summits.read_summits_list,
                (path,),
                1,
                f"SOTA サミットリスト CSV の値が読めない: {path}: 8 行目の AltM が 整数として読めない: 1.5",
                summits_advice(path),
            )
        with self.subTest("d"):
            path = summits_file(self, summits_text(r("W7W/LC-001"), r("W7W/LC-001")))
            self.assert_returns(match_summits.read_summits_list, path)


class FindUpdatelistTest(SameProcessTest):
    def test_ut_match_summits_008(self):  # trace: UT-match_summits-008
        tmp = make_tmp(self)
        ref = os.path.join(tmp, "ref")
        os.mkdir(ref)
        for name in (
            "sota_updatelist_2024.xhtml",
            "sota_updatelist_2025.xhtml",
            "sota_updatelist_\uff12\uff10\uff12\uff16.xhtml",  # 年が全角の数字
            "sota_updatelist_2026.xhtml.bak",
            "sota_updatelist_202.xhtml",
            "Sota_updatelist_2028.xhtml",
        ):
            write_file(os.path.join(ref, name), "")
        os.mkdir(os.path.join(ref, "sota_updatelist_2027.xhtml"))
        with self.subTest("a"):
            got = self.assert_returns(match_summits.find_updatelist, ref)
            self.assertEqual(got, f"{tmp}/ref/sota_updatelist_2025.xhtml")
        os.remove(os.path.join(ref, "sota_updatelist_2025.xhtml"))
        os.remove(os.path.join(ref, "sota_updatelist_2024.xhtml"))
        for label, directory in (("b", ref), ("c", os.path.join(tmp, "none"))):
            with self.subTest(label):
                what, action = ux1(directory)
                self.assert_stops(match_summits.find_updatelist, (directory,), 1, what, action)
        with self.subTest("d"):
            tmp_d = make_tmp(self)
            place_link(tmp_d)
            os.makedirs(os.path.join(tmp_d, "real", "ref"))
            write_file(os.path.join(tmp_d, "real", "ref", "sota_updatelist_2025.xhtml"), "")
            os.makedirs(os.path.join(tmp_d, "ref"))
            write_file(os.path.join(tmp_d, "ref", "sota_updatelist_2026.xhtml"), "")
            got = self.assert_returns(match_summits.find_updatelist, os.path.join(tmp_d, "link", "..", "ref"))
            self.assertEqual(got, f"{tmp_d}/link/../ref/sota_updatelist_2025.xhtml")


# --- 入力ファイルの開き方（UT 7.5 082。UT 1.2「入力ファイルの開き方の置き方」の「子で関数を呼ぶ形」） ---


def place_input(test: unittest.TestCase, kind: str, name: str, content: str) -> str:
    """UT 1.2「入力ファイルの開き方の置き方」の 4 つの置き方。呼ぶごとに <tmp> を作り直し、渡すパスを返す。"""
    tmp = make_tmp(test)
    if kind == "permission":
        locked = os.path.join(tmp, "locked")
        os.mkdir(locked)
        path = write_file(os.path.join(locked, name), content)
        os.chmod(locked, 0o000)
        test.addCleanup(os.chmod, locked, 0o755)  # 後始末は逆順なので、<tmp> を消す前に戻る
        return path
    if kind == "pipe":
        path = os.path.join(tmp, name)
        os.mkfifo(path)
        return path
    if kind == "enotdir":
        write_file(os.path.join(tmp, "plain"), "plain")
        return os.path.join(tmp, "plain", name)
    if kind == "link":
        os.mkdir(os.path.join(tmp, "real"))
        real = write_file(os.path.join(tmp, "real", name), content)
        path = os.path.join(tmp, name)
        os.symlink(real, path)
        return path
    raise ValueError(kind)


def kill_group(proc: subprocess.Popen) -> str:
    """子のプロセスグループに SIGKILL を送る。送れなければ pid に送り、不合格の理由に足す文を返す。"""
    try:
        os.killpg(proc.pid, signal.SIGKILL)
    except ProcessLookupError:
        pass
    except OSError as e:
        proc.kill()
        return f"。グループへの送信が失敗した（{e}）"
    return ""


def reap(proc: subprocess.Popen) -> None:
    """後始末: 子が残っていたらグループごと止めて回収する。"""
    if proc.poll() is None:
        kill_group(proc)
    proc.stdout.close()
    proc.stderr.close()
    with contextlib.suppress(subprocess.TimeoutExpired):
        proc.wait(timeout=RECOVER_LIMIT)


def run_child(test: unittest.TestCase, program: str) -> tuple[int, str, str]:
    """UT 1.2「子で関数を呼ぶ形」と「待ちの上限」。(終了コード, 標準出力, 標準エラー出力) を返す。"""
    code = f"import sys; sys.path.insert(0, {str(ROOT / 'scripts')!r})\n{program}"
    deadline = time.monotonic() + CHILD_LIMIT
    proc = subprocess.Popen(
        [sys.executable, "-c", code],
        stdin=subprocess.DEVNULL,
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        process_group=0,
    )
    test.addCleanup(reap, proc)
    try:
        out, err = proc.communicate(timeout=max(0.0, deadline - time.monotonic()))
    except subprocess.TimeoutExpired:
        recover = time.monotonic() + RECOVER_LIMIT
        note = "子が上限の時間内に終わらなかった" + kill_group(proc)
        try:
            proc.communicate(timeout=max(0.0, recover - time.monotonic()))
        except subprocess.TimeoutExpired:
            proc.stdout.close()
            proc.stderr.close()
            try:
                proc.wait(timeout=max(0.0, recover - time.monotonic()))
            except subprocess.TimeoutExpired:
                note += f"。子 {proc.pid} を回収できなかった"
        test.fail(note)
    return proc.returncode, out.decode("utf-8"), err.decode("utf-8")


class OpenInputTest(unittest.TestCase):
    def read_summits_in_child(self, path):
        """子で read_summits_list を呼ぶ。戻れば Summit のフィールドを標準出力に JSON で書く。"""
        program = f"""
import dataclasses
import json
import match_summits
result = match_summits.read_summits_list({path!r})
print(json.dumps([dataclasses.asdict(s) for s in result.summits]))
"""
        return run_child(self, program)

    def find_updatelist_in_child(self, directory):
        """子で find_updatelist を呼ぶ。戻れば戻り値を標準出力に書く。"""
        program = f"""
import match_summits
print(match_summits.find_updatelist({directory!r}))
"""
        return run_child(self, program)

    def assert_child_stops(self, got, what, action):
        code, _, err = got
        self.assertEqual(code, 1, err)
        self.assertEqual(err, f"ERROR: {what}\n対処: {action}\n")

    def test_ut_match_summits_082(self):  # trace: UT-match_summits-082
        content = summits_text(row("JA/HS-001", "山A", "100", "132.5", "34.5", "31/12/2099"))
        # read_summits_list の (a)〜(d)
        for label, kind in (("a", "permission"), ("b", "pipe"), ("c", "enotdir"), ("d", "link")):
            with self.subTest(label, func="read_summits_list"):
                if kind == "permission" and os.geteuid() == 0:
                    self.skipTest("root は権限の拒否を受けない")
                path = place_input(self, kind, "summitslist.csv", content)
                got = self.read_summits_in_child(path)
                if kind == "link":
                    code, out, err = got
                    self.assertEqual(code, 0, err)
                    want = match_summits.Summit("JA/HS-001", "山A", "100", "34.5", "132.5", 3)
                    self.assertEqual(json.loads(out), [dataclasses.asdict(want)])
                elif kind == "enotdir":
                    self.assert_child_stops(got, f"SOTA サミットリスト CSV が無い: {path}", summits_advice(path))
                else:
                    reason = "Permission denied" if kind == "permission" else "通常のファイルでない"
                    self.assert_child_stops(
                        got, f"SOTA サミットリスト CSV を読めない: {path}: {reason}", summits_unreadable_action(path)
                    )
        # find_updatelist の (e)(f)
        with self.subTest("e", func="find_updatelist"):
            if os.geteuid() == 0:
                self.skipTest("root は権限の拒否を受けない")
            ref = os.path.join(make_tmp(self), "ref")
            os.mkdir(ref)
            write_file(os.path.join(ref, "sota_updatelist_2026.xhtml"), "")
            os.chmod(ref, 0o000)
            self.addCleanup(os.chmod, ref, 0o755)
            self.assert_child_stops(
                self.find_updatelist_in_child(ref),
                f"登録変更リストを読めない: {ref}: Permission denied",
                f"{ref} の読み取りの権限を確かめてから、{RERUN4}",
            )
        with self.subTest("f", func="find_updatelist"):
            ref = os.path.join(make_tmp(self), "ref")
            os.mkdir(ref)
            os.mkfifo(os.path.join(ref, "sota_updatelist_2026.xhtml"))
            what, action = ux1(ref)
            self.assert_child_stops(self.find_updatelist_in_child(ref), what, action)


if __name__ == "__main__":
    unittest.main()
