"""scripts/match_summits.py の単体テスト（UT 7.5 サミットリストの突合と申請内容反映版の生成）。

期待値は LLD 7.5・2.2・7.1 と UT 7.5 から写した値で、match_summits の定数や出力から写していない。
"""

import contextlib
import copy
import dataclasses
import datetime
import decimal
import errno
import hashlib
import importlib
import io
import json
import os
import re
import shlex
import shutil
import signal
import subprocess
import sys
import tempfile
import time
import types
import unittest
import zipfile
from pathlib import Path
from unittest import mock

import numpy
import openpyxl
import shapely

ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(ROOT / "scripts"))
match_summits = importlib.import_module("match_summits")
cmp5_common = importlib.import_module("cmp5_common")
common = importlib.import_module("common")

JN = cmp5_common.JsonNumber

AZ = cmp5_common.ACTIVATION_ZONE
DZ = cmp5_common.DELETE_ZONE

CHILD_LIMIT = 60.0  # 子が終わるのを待つ上限（秒。UT 1.2「待ちの上限」）
RECOVER_LIMIT = 5.0  # 止めた後の回収の上限（秒）


# config_opt は {config_opt} の値
def redo(config_opt: str = "") -> str:
    """LLD 7.5.4 の {redo}。"""
    return f"scripts/run_pipeline.sh{config_opt} を --phase なしで起動して、フェーズ2 から通しでやり直す"


def rerun4(config_opt: str = "") -> str:
    """LLD 7.5.4 の {rerun4}。"""
    return f"scripts/run_pipeline.sh --phase 4{config_opt} を起動し直す"


# UT 7.5 の共通の準備「同じプロセス」の {redo}・{rerun4}
REDO = redo()
RERUN4 = rerun4()
# LLD 7.5.4 の {rerun_refs} の、--check-refs で呼んだときの文
RERUN = "止まったコマンドを同じ引数で起動し直す"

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


def ux2_action(path):
    """UT 7.5 の UX2 の 2 行目。"""
    return f"{path} の読み取りの権限を確かめてから、{RERUN4}"


# UT 7.5 の共通の準備「登録変更リストの XHTML」。値は XML の字句のまま埋める（012 (g) の <br/> を含む）
XHTML_HEAD = '<?xml version="1.0" encoding="UTF-8"?><html xmlns="http://www.w3.org/1999/xhtml"><body><table><tbody>'
XHTML_TAIL = "</tbody></table></body></html>"


def tr(*cells):
    """<td> の並びの <tr>。cells は <td> の中身。"""
    return "<tr>" + "".join(f"<td>{c}</td>" for c in cells) + "</tr>"


def xhtml(*rows):
    """xhtml(*rows)。rows は <tr> の文字列（head() は 2 行分）。"""
    return XHTML_HEAD + "".join(rows) + XHTML_TAIL


def title(y):
    return tr("", f"{y}年", "山岳データ登録変更リスト")


def upd(d):
    return tr("", d, "Update")


def marker():
    return tr("", "", "↑↑↑↑↑ ここまでは2025年7月1日版に反映済 ↑↑↑↑↑")


def head():
    """見出しの 2 行。"""
    row1 = (
        '<tr><td rowspan="2">アクション</td><td rowspan="2">既存山岳ID もしくは 県名</td>'
        '<td colspan="3">変更前</td><td colspan="3">変更後</td><td rowspan="2">備考</td>'
        '<td rowspan="2">申請者・申請日</td><td colspan="6">新規追加詳細</td></tr>'
    )
    names = ("山岳名(日本語)", "山岳名(英文読み)", "標高m") * 2
    row2 = tr(*names, "位置", "所在地", "コル位置", "比較SOTA-ID", "コル標高", "プロミネンス")
    return row1 + row2


def app(action, target, elev, who, pos, note=""):
    """16 個の <td>。0 列目 action、1 列目 target、7 列目 elev、8 列目 note、9 列目 who、10 列目 pos。"""
    cells = [""] * 16
    cells[0], cells[1], cells[7], cells[8], cells[9], cells[10] = action, target, elev, note, who, pos
    return tr(*cells)


def replaced(test, text, old, new):
    """text の最初の old を new に替える。old が無ければ不合格（準備の誤りを見逃さない）。"""
    test.assertIn(old, text)
    return text.replace(old, new, 1)


def updatelist_file(test, data):
    """新しい <tmp> に sota_updatelist_2026.xhtml を書いて絶対パスを返す。"""
    return write_file(os.path.join(make_tmp(test), "sota_updatelist_2026.xhtml"), data)


def place_link(tmp):
    """UT 7.5「リンクの置き場」。<tmp>/real/child を作り、<tmp>/link から指す。<tmp>/link/.. は <tmp>/real になる。"""
    os.makedirs(os.path.join(tmp, "real", "child"))
    os.symlink(os.path.join(tmp, "real", "child"), os.path.join(tmp, "link"))


# UT 7.5 の共通の準備「地域と市区町村の GeoJSON」と LLD 7.5.4 の {cmp1_check}・{cmp1_rebuild}
# config_opt は {config_opt} の値
def cmp1_rebuild(config_opt: str = "") -> str:
    """LLD 7.5.4 の {cmp1_rebuild}。"""
    return (
        f"venv/bin/python3 scripts/preprocess_boundaries.py{config_opt} --rebuild"
        " で地域と市区町村の GeoJSON を作り直し、"
        f"venv/bin/python3 scripts/fetch_tiles.py{config_opt} を起動して取得完了の記録を作り直してから、"
        f"{redo(config_opt)}"
    )


def cmp1_check(path, config_opt: str = "") -> str:
    """LLD 7.5.4 の {cmp1_check}。"""
    return (
        f"{path} の読み取りの権限と、通常のファイルかを確かめて直してから、{rerun4(config_opt)}"
        f"（直せないときは {cmp1_rebuild(config_opt)}）"
    )


def bn1_text(path):
    """LLD 7.5.4 の BN1 の 1 行目（ERROR:/WARNING: の後）。"""
    return (
        f"地域の GeoJSON が無い: {path}。仮サミットコードのエリアがすべて ZZ になり、region_name が空文字になる"
        "（全国の実行では仮サミットコードの連番上限で止まりうる）"
    )


def bn2_text(path):
    """LLD 7.5.4 の BN2 の 1 行目。"""
    return f"市区町村の GeoJSON が無い: {path}。municipality が空文字になる"


def ring(x0, y0, x1, y1):
    return [[x0, y0], [x1, y0], [x1, y1], [x0, y1], [x0, y0]]


def polygon(x0, y0, x1, y1):
    return {"type": "Polygon", "coordinates": [ring(x0, y0, x1, y1)]}


def multipolygon(*boxes):
    return {"type": "MultiPolygon", "coordinates": [[ring(*box)] for box in boxes]}


def feature(properties, geometry):
    return {"type": "Feature", "properties": properties, "geometry": geometry}


def collection(*features):
    return {"type": "FeatureCollection", "features": list(features)}


def region_props(assoc="JA", area_code="HS", region_name="広島県"):
    return {"assoc": assoc, "area_code": area_code, "region_name": region_name}


def municipality_props(municipality="廿日市市", code="34210"):
    return {"municipality": municipality, "code": code}


def without(properties, name):
    return {k: v for k, v in properties.items() if k != name}


def geojson_text(obj):
    return json.dumps(obj, ensure_ascii=False)


# UT-016 (a) の 2 つのファイルの中身（ジオメトリは小数も整数も含む）
REGION_GEOMETRIES = (polygon(132.25, 34.0, 133, 35.5), polygon(138, 35, 139.5, 36))
MUNICIPALITY_GEOMETRIES = (multipolygon((132, 34, 132.5, 34.5), (133, 35, 133.25, 35.5)), polygon(138, 35, 138.5, 35.5))
REGIONS_A = collection(
    feature(region_props("JA", "YN", "山梨県"), REGION_GEOMETRIES[1]),
    feature(region_props("JA", "HS", "広島県"), REGION_GEOMETRIES[0]),
)
MUNICIPALITIES_A = collection(
    feature(municipality_props("廿日市市", "34210"), MUNICIPALITY_GEOMETRIES[0]),
    feature(municipality_props("南巨摩郡富士川町", "19364"), MUNICIPALITY_GEOMETRIES[1]),
)
DIRECTORY = object()  # boundary_paths に渡すと、そのパスにディレクトリを置く


def boundary_paths(test, regions=None, municipalities=None):
    """新しい <tmp> に地域と市区町村の GeoJSON を置き、(地域のパス, 市区町村のパス) を返す。None は置かない。"""
    tmp = make_tmp(test)
    paths = []
    for name, data in (("regions.geojson", regions), ("municipalities.geojson", municipalities)):
        path = os.path.join(tmp, name)
        if data is DIRECTORY:
            os.mkdir(path)
        elif data is not None:
            write_file(path, geojson_text(data) if isinstance(data, dict) else data)
        paths.append(path)
    return paths[0], paths[1]


class SameProcessTest(unittest.TestCase):
    """UT 7.5 の「同じプロセス」。"""

    def setUp(self):
        match_summits._config_opt = ""
        match_summits._outputs_placed = False
        match_summits._replacing = False
        match_summits._check_refs = False

    def call(self, func, *args):
        """func を呼ぶ。(終了コード〈戻れば None〉, 戻り値, 標準出力, 標準エラー出力) を返す。"""
        out, err = io.StringIO(), io.StringIO()
        code, result = None, None
        with contextlib.redirect_stdout(out), contextlib.redirect_stderr(err):
            try:
                result = func(*args)
            except SystemExit as e:
                code = 0 if e.code is None else e.code  # 引数なしの sys.exit() は終了コード 0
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
            ("i", (line(alt="1" * 19),), f"3 行目の AltM が 整数として読めない: {'1' * 19}"),
            ("k", (line(alt="0" * 18 + "1"),), f"3 行目の AltM が 整数として読めない: {'0' * 18}1"),
            ("l", (line(alt="1" * 4301),), f"3 行目の AltM が 整数として読めない: {'1' * 4301}"),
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
        with self.subTest("j"):
            path = summits_file(self, summits_text(line(alt="1" * 18), line(code="JA/HS-002", alt="+" + "1" * 18)))
            got = self.assert_returns(match_summits.read_summits_list, path)
            self.assertEqual([s.alt_m for s in got.summits], ["1" * 18, "+" + "1" * 18])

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


def zen(text):
    """ASCII の ! 〜 ~ を chr(ord(c) + 0xFEE0) の全角にし、空白を U+3000 にする（UT 7.5 010）。"""
    return "".join("\u3000" if c == " " else chr(ord(c) + 0xFEE0) if "!" <= c <= "~" else c for c in text)


# UT 7.5 014 (f) の監査フック。フックは外せないので、1 度だけ登録して旗で記録を切り替える
AUDIT_PREFIXES = (
    "socket.",
    "urllib.",
    "subprocess.",
    "os.system",
    "os.exec",
    "os.spawn",
    "os.posix_spawn",
    "os.fork",
    "os.forkpty",
    "pty.",
)
audit_state = {"added": False, "on": False, "events": []}


def audit_hook(event, _args):
    if audit_state["on"] and event.startswith(AUDIT_PREFIXES):
        audit_state["events"].append(event)


UX3_HEAD = "登録変更リストが XHTML として読めない: "
UX4_HEAD = "登録変更リストの表を読めず、使う列を見出しの文字で特定できない: "
# UT 7.5 012 などの (a) の申請の行と、その Application
APP_A = ("追加", "県", "", "A 2026/1/1", "35.1,138.2")
BASE_2026 = (title(2026), upd("2026-10-14"), head())


def app_a_expected():
    return match_summits.Application(
        "add", None, "35.1", "138.2", None, "A", "2026-01-01", (2026,), (2026, 1), "追加", "県"
    )


class ReadUpdatelistTest(SameProcessTest):
    def read(self, path):
        """read_updatelist を呼び、止まらずに戻ることを照らして戻り値を返す（属性は呼ぶときに引く）。"""
        return self.assert_returns(match_summits.read_updatelist, path)

    def assert_ux(self, head_text, path, detail):
        """終了コード 1 と、UX3・UX4 の 2 行（2 行目は {update_advice}、{dir} は <tmp>）の全文。"""
        self.assert_stops(
            match_summits.read_updatelist,
            (path,),
            1,
            f"{head_text}{path}: {detail}",
            update_advice(os.path.dirname(path)),
        )

    def test_ut_match_summits_009(self):  # trace: UT-match_summits-009
        a = match_summits.Application
        data = xhtml(
            title(2026),
            upd("2026-10-14"),
            head(),
            app("追加", "東京都", "", "7M3XYZ 2026/10/19", "35.1,138.2"),
            app("変更", "JA/HS-185", "468m", "JK1VUZ 2026/02/14", ""),
            app("削除", "JA/YG-263", "", "JA1ABC 2026/3/5", ""),
            app("削除", "JA/YG-263", "", "JA1ABD 2026/3/5", ""),
            app("削除", "JA/YG-263", "", "JA1ABC 2026/3/6", ""),
            marker(),
            title(2025),
            upd("2026-02-04"),
            head(),
            app("追加", "東京都", "", "7M3XYZ 2026/10/19", "35.10,138.20"),
            app("変更", "JA/HS-185", "468.0", "JK1VUZ 2026/02/14", ""),
            app("変更", "JA/HS-185", "469m", "JK1VUZ 2026/02/14", ""),
        )
        tmp_b = make_tmp(self)
        place_link(tmp_b)
        write_file(os.path.join(tmp_b, "real", "sota_updatelist_2026.xhtml"), data)
        want = match_summits.UpdateList(
            "sota_updatelist_2026.xhtml",
            [
                a(
                    "add",
                    None,
                    "35.1",
                    "138.2",
                    None,
                    "7M3XYZ",
                    "2026-10-19",
                    (2026, 2025),
                    (2026, 1),
                    "追加",
                    "東京都",
                ),
                a(
                    "change",
                    "JA/HS-185",
                    None,
                    None,
                    "468",
                    "JK1VUZ",
                    "2026-02-14",
                    (2026, 2025),
                    (2026, 2),
                    "変更",
                    "JA/HS-185",
                ),
                a(
                    "delete",
                    "JA/YG-263",
                    None,
                    None,
                    None,
                    "JA1ABC",
                    "2026-03-05",
                    (2026,),
                    (2026, 3),
                    "削除",
                    "JA/YG-263",
                ),
                a(
                    "delete",
                    "JA/YG-263",
                    None,
                    None,
                    None,
                    "JA1ABD",
                    "2026-03-05",
                    (2026,),
                    (2026, 4),
                    "削除",
                    "JA/YG-263",
                ),
                a(
                    "delete",
                    "JA/YG-263",
                    None,
                    None,
                    None,
                    "JA1ABC",
                    "2026-03-06",
                    (2026,),
                    (2026, 5),
                    "削除",
                    "JA/YG-263",
                ),
                a(
                    "change",
                    "JA/HS-185",
                    None,
                    None,
                    "469",
                    "JK1VUZ",
                    "2026-02-14",
                    (2025,),
                    (2025, 3),
                    "変更",
                    "JA/HS-185",
                ),
            ],
            [match_summits.YearUpdate(2026, "2026-10-14"), match_summits.YearUpdate(2025, "2026-02-04")],
            [],
            8,
        )
        inputs = (
            ("a", updatelist_file(self, data)),
            ("b", os.path.join(tmp_b, "link", "..", "sota_updatelist_2026.xhtml")),
        )
        for label, path in inputs:
            with self.subTest(label):
                got = self.read(path)
                self.assertIsInstance(got, match_summits.UpdateList)
                self.assertEqual(got, want)

    def test_ut_match_summits_010(self):  # trace: UT-match_summits-010
        rows = (
            app("追加", "県", "", zen("7M3XYZ 2026/10/19"), zen("35.1,138.2")),
            app("追加", "県", "", "A 2026/1/2", "35.1、138.2"),
            app("追加", "県", "", "B 2026/1/3", "35.1 138.2"),
            app("変更", "JA/HS-185", zen("123m"), "C 2026/1/4", ""),
            app("変更", "JA/HS-186", "123 m", "D 2026/1/5", ""),
            app("追加", "県", "", "E 2026/10/190", "35.1,138.2"),
            app("追加", "県", "", "JG2WGK 2025/01/08JQ3AJX", "35.2,138.3"),
            app("追加", "県", "", "2026/1/6", "35.3,138.4"),
            app("追加", "県", "", "F 12026/1/7", "35.4,138.5"),
            app("追加", "県", "", "G /2026/1/8", "35.5,138.6"),
            app("追加", "県", "", "H 2026/1/9/", "35.6,138.7"),
        )
        got = self.read(updatelist_file(self, xhtml(*BASE_2026, *rows)))
        apps = got.applications
        self.assertEqual(len(apps), 7)
        # 順は (1)(2)(3)(4)(5)(7)(8)
        self.assertEqual([x.applicant for x in apps], ["7M3XYZ", "A", "B", "C", "D", "JG2WGK JQ3AJX", ""])
        self.assertEqual((apps[0].lat, apps[0].lon, apps[0].applied_on), ("35.1", "138.2", "2026-10-19"))
        self.assertEqual((apps[1].lat, apps[1].lon, apps[1].applied_on), ("35.1", "138.2", "2026-01-02"))
        self.assertEqual((apps[2].lat, apps[2].lon, apps[2].applied_on), ("35.1", "138.2", "2026-01-03"))
        self.assertEqual(apps[3].new_elev, "123")
        self.assertEqual(apps[4].new_elev, "123")
        self.assertEqual(apps[5].applied_on, "2025-01-08")
        self.assertEqual(apps[6].applied_on, "2026-01-06")
        n = match_summits.Notice
        date = "申請日が読めない"
        self.assertEqual(
            got.notices,
            [
                n("unreadable_row", date, 2026, 6, "追加", "県", "E 2026/10/190", "", "E 2026/10/190"),
                n("unreadable_row", date, 2026, 9, "追加", "県", "F 12026/1/7", "", "F 12026/1/7"),
                n("unreadable_row", date, 2026, 10, "追加", "県", "G /2026/1/8", "", "G /2026/1/8"),
                n("unreadable_row", date, 2026, 11, "追加", "県", "H 2026/1/9/", "", "H 2026/1/9/"),
            ],
        )
        self.assertEqual(got.row_count, 11)

    def test_ut_match_summits_011(self):  # trace: UT-match_summits-011
        rows = (
            app("追加", "県", "", "A 2026/1/1", "abc"),
            app("追加", "県", "", "A 2026/1/2", "35.1,138.2,5"),
            app("変更", "JA/HS", "100", "A 2026/1/3", ""),
            app("変更", "JA/HS-185", "1.2.3", "A 2026/1/4", ""),
            app("削除", "JA/YG-263", "", "", ""),
            app("移動", "JA/YG-263", "", "A 2026/1/6", ""),
            app("変更", "", "", "", ""),
            app("変更", "JA/HS-185", "", "2026/13/45", ""),
            app("", "", "", "memo", ""),
            app("追加", "県", "", "A 2026/1/10", "35.5,138.5"),
            app("削除", "JA/YG-263", "", "A 2026/1/11", ""),
            app("追加", "県", "", "2026/13/1", "abc"),
            app("変更", "JA/HS", "1.2.3", "2026/13/2", ""),
            # セルが足りない行
            tr("追加"),
            tr("削除", "JA/YG-263"),
            tr("変更", "JA/HS-185"),
            app("変更", "JA/HS-185", "1" * 19 + "m", "A 2026/1/17", ""),
            app("変更", "JA/HS-185", "1" * 18 + ".5m", "A 2026/1/18", ""),
            app("変更", "JA/HS-185", "0" * 18 + "1m", "A 2026/1/19", ""),
            app("変更", "JA/HS-185", "1" * 4301 + "m", "A 2026/1/20", ""),
        )
        got = self.read(updatelist_file(self, xhtml(*BASE_2026, *rows)))
        n = match_summits.Notice
        pos = "追加の位置が 緯度,経度 の形で読めない"
        sid = "山岳 ID が アソシエーション/地域コード-番号 の形で読めない"
        notices = got.notices
        self.assertEqual(len(notices), 13)
        # 通し番号 1〜6・12〜15・17・19・20 の 13 件（(7)(8)(9)(16) は知らせない）
        self.assertEqual([x.row for x in notices], [1, 2, 3, 4, 5, 6, 12, 13, 14, 15, 17, 19, 20])
        self.assertEqual(notices[0], n("unreadable_row", pos, 2026, 1, "追加", "県", "A", "2026-01-01", "abc"))
        self.assertEqual((notices[1].reason, notices[1].value), (pos, "35.1,138.2,5"))
        self.assertEqual(notices[1].applied_on, "2026-01-02")
        self.assertEqual((notices[2].reason, notices[2].value, notices[2].target), (sid, "JA/HS", "JA/HS"))
        self.assertEqual((notices[3].reason, notices[3].value), ("変更後の標高が数として読めない", "1.2.3"))
        self.assertEqual(notices[4], n("unreadable_row", "申請日が読めない", 2026, 5, "削除", "JA/YG-263", "", "", ""))
        self.assertEqual(
            (notices[5].reason, notices[5].action, notices[5].value, notices[5].applied_on),
            ("アクションの欄の語が 追加・変更・削除 のどれでもない", "移動", "移動", "2026-01-06"),
        )
        self.assertEqual(notices[6], n("unreadable_row", pos, 2026, 12, "追加", "県", "2026/13/1", "", "abc"))
        self.assertEqual(notices[7], n("unreadable_row", sid, 2026, 13, "変更", "JA/HS", "2026/13/2", "", "JA/HS"))
        self.assertEqual(notices[8], n("unreadable_row", pos, 2026, 14, "追加", "", "", "", ""))
        self.assertEqual(notices[9], n("unreadable_row", "申請日が読めない", 2026, 15, "削除", "JA/YG-263", "", "", ""))
        elev = "変更後の標高が数として読めない"
        self.assertEqual((notices[10].reason, notices[10].value), (elev, "1" * 19 + "m"))
        self.assertEqual((notices[11].reason, notices[11].value), (elev, "0" * 18 + "1m"))
        self.assertEqual((notices[12].reason, notices[12].value), (elev, "1" * 4301 + "m"))
        # applications は (10)(11)(18) の 3 件
        self.assertEqual([x.first_seen for x in got.applications], [(2026, 10), (2026, 11), (2026, 18)])
        self.assertEqual(got.applications[2].new_elev, "1" * 18 + ".5")
        self.assertEqual(got.row_count, 18)

    def test_ut_match_summits_012(self):  # trace: UT-match_summits-012
        a = match_summits.Application
        app_a = app(*APP_A)
        row_e = replaced(
            self, app("追加", "県", "", "C 2026/1/4", "35.3,138.4"), "</tr>", "<td></td>" * 5 + "<td>削除</td></tr>"
        )
        row_f = replaced(
            self,
            app("追加", "県", "", "D 2026/1/5", "35.4,138.5"),
            "<tr><td>追加</td>",
            '<tr><td rowspan="4">追加</td>',
        )
        who_g = "JA1<br/>2026/1/7"
        inputs = {
            "a": xhtml(*BASE_2026, app_a),
            "b": xhtml("<tr><td>2026年 山岳データ登録変更リスト</td></tr>", upd("2026-10-14"), head(), app_a),
            "c": xhtml(*BASE_2026, app_a, app("変更", "JA/HS-185", "468", "A 2026/1/2", "", "2022年分再申請")),
            "d": xhtml(*BASE_2026, app_a, marker(), app("追加", "県", "", "B 2026/1/3", "35.2,138.3")),
            "e": xhtml(*BASE_2026, row_e),
            "f": xhtml(
                *BASE_2026,
                row_f,
                title(2025),
                upd("2025-01-31"),
                head(),
                app("追加", "県", "", "E 2025/1/6", "35.5,138.6"),
            ),
            "g": xhtml(*BASE_2026, app("追加", "県", "", who_g, "35.6,138.7")),
            "h": xhtml(*BASE_2026, app("追加", "県", "", "<span>" * 5000 + who_g + "</span>" * 5000, "35.6,138.7")),
            "i": xhtml(*BASE_2026, app_a, app_a),
        }
        results = {}
        for label, data in inputs.items():
            with self.subTest(label):
                got = results[label] = self.read(updatelist_file(self, data))
                if label in ("a", "b"):
                    self.assertEqual(got.applications, [app_a_expected()])
                    self.assertEqual(got.updates, [match_summits.YearUpdate(2026, "2026-10-14")])
                    self.assertEqual(got.notices, [])
                    self.assertEqual(got.row_count, 1)
                elif label == "c":
                    self.assertEqual(
                        got.applications[1],
                        a(
                            "change",
                            "JA/HS-185",
                            None,
                            None,
                            "468",
                            "A",
                            "2026-01-02",
                            (2026,),
                            (2026, 2),
                            "変更",
                            "JA/HS-185",
                        ),
                    )
                elif label == "d":
                    self.assertEqual(got.applications[1].first_seen, (2026, 3))
                    self.assertEqual(got.row_count, 2)
                    self.assertEqual(got.notices, [])
                elif label == "e":
                    self.assertEqual(len(got.applications), 1)
                    self.assertEqual(got.applications[0].action, "add")
                elif label == "f":
                    self.assertEqual(
                        [x for x in got.applications if x.first_seen[0] == 2025],
                        [a("add", None, "35.5", "138.6", None, "E", "2025-01-06", (2025,), (2025, 1), "追加", "県")],
                    )
                    self.assertEqual(len(got.updates), 2)
                elif label == "g":
                    self.assertEqual(
                        (got.applications[0].applicant, got.applications[0].applied_on), ("JA1", "2026-01-07")
                    )
                elif label == "h":
                    want = results["g"]
                    self.assertEqual(got.applications, want.applications)
                    self.assertEqual(got.notices, want.notices)
                    self.assertEqual(got.row_count, want.row_count)
                else:
                    self.assertEqual(got.applications, [app_a_expected()])
                    self.assertEqual(got.notices, [])
                    self.assertEqual(got.row_count, 2)

    def test_ut_match_summits_013(self):  # trace: UT-match_summits-013
        app_a = app(*APP_A)
        action_cell = '<td rowspan="2">アクション</td>'
        name_cell = "<td>山岳名(日本語)</td>"
        base = "".join(BASE_2026)
        no_who_column = replaced(self, base, "申請者・申請日", "申請者")  # (e)(n)
        overlapped = replaced(self, base, name_cell, '<td colspan="8">山岳名(日本語)</td>')  # (i)(m)
        stops = {
            "b": ('<html xmlns="http://www.w3.org/1999/xhtml"><body><p>x</p></body></html>', "表が無い"),
            "c": (xhtml(head(), app_a), "年の表の題の行が無い"),
            "d": (
                xhtml(title(2026), upd("2026-10-14")),
                "2026 年の表に見出しの行（アクション のセルを持つ行）が無い",
            ),
            "e": (
                xhtml(no_who_column),
                "2026 年の表の見出しで 申請者・申請日 の列を特定できない",
            ),
            "h": (
                xhtml(replaced(self, base, action_cell, '<td rowspan="101">アクション</td>')),
                "rowspan か colspan の値が 100 を超える: 101",
            ),
            "i": (xhtml(overlapped), "セルが重なる"),
            "j": (xhtml(*BASE_2026, app_a, *BASE_2026), "2026 年の表が 2 つある"),
            "k": (
                xhtml(replaced(self, base, name_cell, '<td colspan="101">山岳名(日本語)</td>')),
                "rowspan か colspan の値が 100 を超える: 101",
            ),
            "l": (
                xhtml(
                    *BASE_2026,
                    app_a,
                    title(2025),
                    upd("2025-10-14"),
                    head(),
                    app("追加", "県", "", "A 2025/1/1", "35.1,138.2"),
                    *BASE_2026,
                ),
                "2026 年の表が 2 つある",
            ),
            "m": (
                xhtml(
                    overlapped,
                    title(2025),
                    upd("2025-10-14"),
                    replaced(self, head(), action_cell, '<td rowspan="101">アクション</td>'),
                ),
                "rowspan か colspan の値が 100 を超える: 101",
            ),
            "n": (
                xhtml(no_who_column, *BASE_2026),
                "2026 年の表の見出しで 申請者・申請日 の列を特定できない",
            ),
            "o": (
                xhtml(replaced(self, base, name_cell, '<td colspan="300" rowspan="200">山岳名(日本語)</td>')),
                "rowspan か colspan の値が 100 を超える: 200",
            ),
        }
        with self.subTest("a"):
            got = self.read(updatelist_file(self, xhtml(*BASE_2026)))
            self.assertEqual(got.applications, [])
            self.assertEqual(got.updates, [match_summits.YearUpdate(2026, "2026-10-14")])
            self.assertEqual(got.notices, [])
            self.assertEqual(got.row_count, 0)
        no_update = {
            "f": xhtml(title(2026), head(), app_a),
            "g": xhtml(title(2026), upd("2026-13-45"), head(), app_a),
        }
        for label, data in no_update.items():
            with self.subTest(label):
                got = self.read(updatelist_file(self, data))
                self.assertEqual(got.updates, [match_summits.YearUpdate(2026, "")])
                self.assertEqual(
                    got.notices,
                    [
                        match_summits.Notice(
                            "unreadable_update", "Update の日付が読めない", 2026, None, "", "", "", "", ""
                        )
                    ],
                )
                self.assertEqual(len(got.applications), 1)
        for label, (data, detail) in stops.items():
            with self.subTest(label):
                self.assert_ux(UX4_HEAD, updatelist_file(self, data), detail)

    def test_ut_match_summits_014(self):  # trace: UT-match_summits-014
        outer = (
            '<?xml version="1.0" encoding="{enc}"?>{doctype}<html xmlns="http://www.w3.org/1999/xhtml">'
            "<body>{body}<table><tbody>{rows}</tbody></table></body></html>"
        )
        internal = '<!DOCTYPE html [<!ENTITY e "X">]>'
        external = (
            '<!DOCTYPE html PUBLIC "-//W3C//DTD XHTML 1.1 plus MathML 2.0//EN" '
            '"http://www.w3.org/Math/DTD/mathml2/xhtml-math11-f.dtd">'
        )

        def doc(enc, doctype, body="", rows=""):
            return outer.format(enc=enc, doctype=doctype, body=body, rows=rows)

        utf16 = doc("UTF-16", internal)
        rows_f = "".join(BASE_2026)
        subset = {
            "a": doc("UTF-8", internal).encode("utf-8"),
            "b": utf16.encode("utf-16"),
            "c": utf16.encode("utf-16-le"),
            "d": utf16.encode("utf-16-be"),
            "e": doc("UTF-8", "<!DOCTYPE html [<!ELEMENT html ANY>]>").encode("utf-8"),
        }
        for label, data in subset.items():
            with self.subTest(label):
                self.assert_ux(UX3_HEAD, updatelist_file(self, data), "内部サブセットがある")
        with self.subTest("f"):
            if not audit_state["added"]:
                sys.addaudithook(audit_hook)
                audit_state["added"] = True
            path = updatelist_file(self, doc("UTF-8", external, rows=rows_f).encode("utf-8"))
            func = match_summits.read_updatelist
            audit_state["events"] = []
            audit_state["on"] = True
            try:
                code, got, _, err = self.call(func, path)
            finally:
                audit_state["on"] = False
            self.assertIsNone(code, err)
            self.assertEqual(len(got.updates), 1)
            self.assertEqual(audit_state["events"], [])
        prefixed = {
            "g": (doc("UTF-8", external, body="<p>a&nbsp;b</p>", rows=rows_f).encode("utf-8"), "undefined entity"),
            "h": (b"<html><body></html>", "mismatched tag"),
            "i": (b"", "no element found"),
        }
        for label, (data, start) in prefixed.items():
            with self.subTest(label):
                path = updatelist_file(self, data)
                self.assert_stops_with_prefix(
                    match_summits.read_updatelist,
                    (path,),
                    1,
                    f"{UX3_HEAD}{path}: {start}",
                    update_advice(os.path.dirname(path)),
                )
        with self.subTest("j"):
            path = updatelist_file(self, doc("x-unknown", "").encode("utf-8"))
            self.assert_ux(UX3_HEAD, path, "unknown encoding: x-unknown")
        with self.subTest("k"):
            path = updatelist_file(self, doc("Shift_JIS", "").encode("shift_jis"))
            self.assert_ux(UX3_HEAD, path, "multi-byte encodings are not supported")

    def test_ut_match_summits_015(self):  # trace: UT-match_summits-015
        tmp_b = make_tmp(self)
        directory = os.path.join(tmp_b, "d")
        os.mkdir(directory)
        inputs = (
            ("a", os.path.join(make_tmp(self), "none.xhtml"), "No such file or directory"),
            ("b", directory, "Is a directory"),
        )
        for label, path, reason in inputs:
            with self.subTest(label):
                self.assert_stops(
                    match_summits.read_updatelist,
                    (path,),
                    1,
                    f"登録変更リストを読めない: {path}: {reason}",
                    ux2_action(path),
                )

    def test_ut_match_summits_020(self):  # trace: UT-match_summits-020
        four = (*BASE_2026, app(*APP_A))
        head_c = replaced(self, head(), '<td rowspan="2">アクション</td>', '<td rowspan="100">アクション</td>')
        inputs = {
            "a": xhtml('<tr><td rowspan="101">前書き</td><td>x</td></tr>', *four),
            "b": xhtml('<tr><td>x</td><td rowspan="2">a</td></tr><tr><td colspan="3">b</td></tr>', *four),
            "c": xhtml(title(2026), upd("2026-10-14"), head_c),
        }
        for label, data in inputs.items():
            with self.subTest(label):
                got = self.read(updatelist_file(self, data))
                self.assertEqual(got.updates, [match_summits.YearUpdate(2026, "2026-10-14")])
                if label == "c":
                    self.assertEqual(got.applications, [])
                    self.assertEqual(got.row_count, 0)
                else:
                    self.assertEqual(got.applications, [app_a_expected()])
                    self.assertEqual(got.notices, [])
                    self.assertEqual(got.row_count, 1)
        with self.subTest("d"):
            zones = square_zones(1, (1, 1), 0, 1, 0, 2)
            bad_ring = zones.activation.geometry["coordinates"][0]
            bad_ring[1][0] = JN("1e999")  # 座標の 1 つが有限でない
            with self.assertRaises(ValueError) as caught:  # SystemExit でなく ValueError が上がる
                match_summits.build_spatial_indexes({(1, 1): zones}, match_summits.Boundaries(None, None, []))
            self.assertEqual(str(caught.exception), "座標が有限の数でない")


def square_ring(lo, hi):
    """lo〜hi の四角の環。座標は JsonNumber（ゾーンの座標。UT 7.5「ピークとゾーン」）。"""
    a, b = JN(str(lo)), JN(str(hi))
    return [[a, a], [b, a], [b, b], [a, b], [a, a]]


def square_zones(index, pixel, az_lo, az_hi, delete_lo, delete_hi):
    """AZ が az_lo〜az_hi、delete判定ゾーンが delete_lo〜delete_hi の四角の PeakZones（delete は index + 1）。"""
    return match_summits.PeakZones(
        cmp5_common.ZoneFeature(
            index, AZ, pixel, True, {"type": "Polygon", "coordinates": [square_ring(az_lo, az_hi)]}, {}
        ),
        cmp5_common.ZoneFeature(
            index + 1, DZ, pixel, True, {"type": "Polygon", "coordinates": [square_ring(delete_lo, delete_hi)]}, {}
        ),
    )


class ReadBoundariesTest(SameProcessTest):
    def test_ut_match_summits_016(self):  # trace: UT-match_summits-016
        regions_a = [
            match_summits.RegionFeature("JA", "YN", "山梨県", REGION_GEOMETRIES[1]),
            match_summits.RegionFeature("JA", "HS", "広島県", REGION_GEOMETRIES[0]),
        ]
        municipalities_a = [
            match_summits.MunicipalityFeature("廿日市市", "34210", MUNICIPALITY_GEOMETRIES[0]),
            match_summits.MunicipalityFeature("南巨摩郡富士川町", "19364", MUNICIPALITY_GEOMETRIES[1]),
        ]

        def check_layers(got, regions, municipalities):
            self.assertIsInstance(got, match_summits.Boundaries)
            self.assertEqual(got.regions, regions)
            self.assertEqual(got.municipalities, municipalities)
            for layer, want in ((got.regions, regions), (got.municipalities, municipalities)):
                if want:
                    self.assertIsInstance(layer, list)
                    # geometry は読んだ dict のまま（数の型も変えない: 1 と 1.0 を区別する）
                    for feature_got, feature_want in zip(layer, want, strict=True):
                        self.assertEqual(json.dumps(feature_got.geometry), json.dumps(feature_want.geometry))

        with self.subTest("a"):
            rp, mp = boundary_paths(self, REGIONS_A, MUNICIPALITIES_A)
            got = self.assert_returns(match_summits.read_boundaries, rp, mp)
            check_layers(got, regions_a, municipalities_a)
            self.assertEqual(got.warnings, [])
        with self.subTest("b"):
            rp, mp = boundary_paths(self)
            got = self.assert_returns(match_summits.read_boundaries, rp, mp)
            self.assertIsNone(got.regions)
            self.assertIsNone(got.municipalities)
            self.assertEqual(got.warnings, [("BN1", bn1_text(rp)), ("BN2", bn2_text(mp))])
        with self.subTest("c"):
            rp, mp = boundary_paths(self, REGIONS_A)
            got = self.assert_returns(match_summits.read_boundaries, rp, mp)
            self.assertEqual(got.regions, regions_a)
            self.assertIsInstance(got.regions, list)
            self.assertEqual(len(got.regions), 2)
            self.assertIsNone(got.municipalities)
            self.assertEqual(got.warnings, [("BN2", bn2_text(mp))])
        with self.subTest("d"):
            rp, mp = boundary_paths(self, collection(), collection())
            got = self.assert_returns(match_summits.read_boundaries, rp, mp)
            self.assertIsNotNone(got.regions)
            self.assertIsNotNone(got.municipalities)
            self.assertEqual(got.regions, [])
            self.assertEqual(got.municipalities, [])
            self.assertIsInstance(got.regions, list)
            self.assertIsInstance(got.municipalities, list)
            self.assertEqual(got.warnings, [])
        with self.subTest("e"):
            tmp = make_tmp(self)
            place_link(tmp)
            write_file(os.path.join(tmp, "real", "r.geojson"), geojson_text(REGIONS_A))
            write_file(os.path.join(tmp, "real", "m.geojson"), geojson_text(MUNICIPALITIES_A))
            got = self.assert_returns(
                match_summits.read_boundaries,
                os.path.join(tmp, "link", "..", "r.geojson"),
                os.path.join(tmp, "link", "..", "m.geojson"),
            )
            check_layers(got, regions_a, municipalities_a)
            self.assertEqual(got.warnings, [])
        with self.subTest("f"):
            holed = {
                "type": "Polygon",
                "coordinates": [[[0, 0], [4, 0], [4, 4], [0, 4], [0, 0]], [[1, 1], [2, 1], [2, 2], [1, 1]]],
            }
            with_height = {"type": "Polygon", "coordinates": [[[0, 0, 5], [1, 0, 5], [1, 1, 5], [0, 0, 5]]]}
            regions_f = collection(
                feature(region_props("JA", "HS", "広島県"), holed),
                feature(region_props("JA", "YN", "山梨県"), with_height),
            )
            rp, mp = boundary_paths(self, regions_f, MUNICIPALITIES_A)
            got = self.assert_returns(match_summits.read_boundaries, rp, mp)
            check_layers(
                got,
                [
                    match_summits.RegionFeature("JA", "HS", "広島県", holed),
                    match_summits.RegionFeature("JA", "YN", "山梨県", with_height),
                ],
                municipalities_a,
            )
            self.assertEqual(got.warnings, [])

    def test_ut_match_summits_017(self):  # trace: UT-match_summits-017
        sq = polygon(0, 0, 1, 1)
        ok_regions = collection(feature(region_props(), sq))
        ok_municipalities = collection(feature(municipality_props(), sq))

        def collection_text(*features):
            return '{"type":"FeatureCollection","features":' + json.dumps(list(features), ensure_ascii=False) + "}"

        def deep_text():
            return '{"type":"FeatureCollection","features":' + "[" * 100000 + "]" * 100000 + "}"

        nan_text = '{"type":"FeatureCollection","features":[{"a":NaN}]}'
        inf_text = nan_text.replace("NaN", "Infinity")
        neg_inf_text = nan_text.replace("NaN", "-Infinity")

        def shape_text(coordinates, kind="Polygon"):
            """1 つ目の Feature の coordinates を JSON の字句で書いた地域のファイル。"""
            return (
                '{"type":"FeatureCollection","features":[{"type":"Feature","properties":'
                + json.dumps(region_props(), ensure_ascii=False)
                + f',"geometry":{{"type":"{kind}","coordinates":{coordinates}}}}}]}}'
            )

        not_finite = "1 番目の Feature の geometry を作れない: 座標が有限の数でない"

        def not_shape(kind="Polygon"):
            return (
                f"1 番目の Feature の geometry を作れない: coordinates が {kind} の形でない"
                "（作り直しても同じ所で止まるときは、元の N03 の形を確かめる）"
            )

        # (ラベル, 地域のファイル, 市区町村のファイル, {target}, 記号, 1 行目の末尾, 2 行目)
        # 2 行目は "check"（{cmp1_check}）か "rebuild"（{cmp1_rebuild}）
        r, m = "地域", "市区町村"
        bd1, bd2 = "BD1", "BD2"
        not_fc = "FeatureCollection でない"
        cases = [
            ("a", "x", ok_municipalities, r, bd1, "Expecting value: line 1 column 1 (char 0)", "rebuild"),
            ("b", nan_text, ok_municipalities, r, bd1, "NaN は JSON の数でない", "rebuild"),
            ("c", DIRECTORY, ok_municipalities, r, bd1, "Is a directory", "check"),
            ("d", b"\xff\xfe\x00", ok_municipalities, r, bd1, "UTF-8 として読めない", "rebuild"),
            ("e", '{"type":"Feature"}', ok_municipalities, r, bd2, not_fc, "rebuild"),
            ("f", '{"type":"FeatureCollection"}', ok_municipalities, r, bd2, not_fc, "rebuild"),
            (
                "g",
                collection(feature(region_props(), sq), feature(without(region_props(), "region_name"), sq)),
                ok_municipalities,
                r,
                bd2,
                "2 番目の Feature の properties に region_name が無いか文字列でない",
                "rebuild",
            ),
            (
                "h",
                collection(feature(region_props(region_name=5), sq)),
                ok_municipalities,
                r,
                bd2,
                "1 番目の Feature の properties に region_name が無いか文字列でない",
                "rebuild",
            ),
            (
                "i",
                collection(feature(region_props(), {"type": "Point", "coordinates": [0, 0]})),
                ok_municipalities,
                r,
                bd2,
                "1 番目の Feature の geometry が Polygon でも MultiPolygon でもない",
                "rebuild",
            ),
            (
                "j",
                collection(feature(region_props(), {"type": "Polygon", "coordinates": "x"})),
                ok_municipalities,
                r,
                bd2,
                not_shape(),
                "rebuild",
            ),
            ("k1", ok_regions, "x", m, bd1, "Expecting value: line 1 column 1 (char 0)", "rebuild"),
            ("k2", ok_regions, '{"type":"Feature"}', m, bd2, not_fc, "rebuild"),
            (
                "l",
                shape_text("[[[0,0],[1e999,0],[1,1],[0,0]]]"),
                ok_municipalities,
                r,
                bd2,
                not_finite,
                "rebuild",
            ),
            ("m", deep_text(), ok_municipalities, r, bd1, "入れ子が深すぎる", "rebuild"),
            ("n", inf_text, ok_municipalities, r, bd1, "Infinity は JSON の数でない", "rebuild"),
            ("o", neg_inf_text, ok_municipalities, r, bd1, "-Infinity は JSON の数でない", "rebuild"),
            (
                "p",
                ok_regions,
                collection(feature(without(municipality_props(), "code"), sq)),
                m,
                bd2,
                "1 番目の Feature の properties に code が無いか文字列でない",
                "rebuild",
            ),
            (
                "q",
                collection_text(5),
                ok_municipalities,
                r,
                bd2,
                "1 番目の Feature の properties に assoc が無いか文字列でない",
                "rebuild",
            ),
            (
                "r",
                collection(feature(None, sq)),
                ok_municipalities,
                r,
                bd2,
                "1 番目の Feature の properties に assoc が無いか文字列でない",
                "rebuild",
            ),
            (
                "s",
                collection({"type": "Feature", "properties": region_props()}),
                ok_municipalities,
                r,
                bd2,
                "1 番目の Feature の geometry が Polygon でも MultiPolygon でもない",
                "rebuild",
            ),
            (
                "t",
                collection(feature(region_props(), {"type": "Polygon"})),
                ok_municipalities,
                r,
                bd2,
                not_shape(),
                "rebuild",
            ),
            (
                "u",
                ok_regions,
                collection(feature({"municipality": 5}, sq)),
                m,
                bd2,
                "1 番目の Feature の properties に municipality が無いか文字列でない",
                "rebuild",
            ),
            (
                "v",
                ok_regions,
                collection(feature(without(municipality_props(), "municipality"), sq)),
                m,
                bd2,
                "1 番目の Feature の properties に municipality が無いか文字列でない",
                "rebuild",
            ),
            (
                "w",
                ok_regions,
                collection(feature(municipality_props(code=34210), sq)),
                m,
                bd2,
                "1 番目の Feature の properties に code が無いか文字列でない",
                "rebuild",
            ),
        ]
        malformed = (
            ("x", "[[[0,0],[1" + "0" * 400 + ",0],[1,1],[0,0]]]", "Polygon", not_finite),
            ("y", "[" * 3000 + "]" * 3000, "Polygon", not_shape()),
            ("z", "[[[[0,0],[1,0],[1,1],[0,0]]],[]]", "MultiPolygon", not_shape("MultiPolygon")),
            ("aa", "null", "Polygon", not_shape()),
            ("ab", "[]", "Polygon", not_shape()),
            ("ac", "[[[0,0],[true,0],[1,1],[0,0]]]", "Polygon", not_shape()),
            ("ad", '[[[0,0],["1",0],[1,1],[0,0]]]', "Polygon", not_shape()),
            ("ae", "[[[0,0],[1,0],[1,1],[0,1]]]", "Polygon", not_shape()),  # 閉じていない環
            ("af", "[[[0,0],[1,0],[0,0]]]", "Polygon", not_shape()),  # 位置が 3 つの環
            ("ag", "[[[0],[1,0],[1,1],[0]]]", "Polygon", not_shape()),  # 数が 1 つの位置
            ("ah", "[[[0,0],[1,0],[1,1],[0,0]],[]]", "Polygon", not_shape()),  # 空の穴
        )
        for label, coordinates, kind, text in malformed:
            cases.append((label, shape_text(coordinates, kind), ok_municipalities, r, bd2, text, "rebuild"))
        for label, regions, municipalities, target, symbol, text, action_kind in cases:
            with self.subTest(label):
                rp, mp = boundary_paths(self, regions, municipalities)
                path = rp if target == r else mp
                if symbol == bd1:
                    what = f"{target}の GeoJSON を読めない: {path}: {text}"
                else:
                    what = f"{target}の GeoJSON の書式が違う: {path}: {text}"
                action = cmp1_check(path) if action_kind == "check" else cmp1_rebuild()
                self.assert_stops(match_summits.read_boundaries, (rp, mp), 1, what, action)
        with self.subTest("ai"):
            rp, mp = boundary_paths(self, ok_regions, ok_municipalities)
            open_input = match_summits._open_input

            def read_fails(path, *args, **kwargs):
                """本物で開き、地域のファイルだけ read を失敗させる（with で本物が閉じる）。"""
                f = open_input(path, *args, **kwargs)
                if path == rp:
                    f.read = mock.Mock(side_effect=OSError(errno.EIO, "Input/output error"))
                return f

            with mock.patch("match_summits._open_input", side_effect=read_fails):
                self.assert_stops(
                    match_summits.read_boundaries,
                    (rp, mp),
                    1,
                    f"地域の GeoJSON を読めない: {rp}: Input/output error",
                    cmp1_check(rp),
                )
        with self.subTest("aj"):
            rp, mp = boundary_paths(self, '{"type":"Feature"}', ok_municipalities)
            with mock.patch.object(match_summits, "_config_opt", " --config /a.ini"):
                self.assert_stops(
                    match_summits.read_boundaries,
                    (rp, mp),
                    1,
                    f"地域の GeoJSON の書式が違う: {rp}: {not_fc}",
                    "venv/bin/python3 scripts/preprocess_boundaries.py --config /a.ini --rebuild"
                    " で地域と市区町村の GeoJSON を作り直し、"
                    "venv/bin/python3 scripts/fetch_tiles.py --config /a.ini を起動して取得完了の記録を作り直してから、"
                    "scripts/run_pipeline.sh --config /a.ini を --phase なしで起動して、フェーズ2 から通しでやり直す",
                )

    def test_ut_match_summits_018(self):  # trace: UT-match_summits-018
        peak_zones = {
            (1, 1): square_zones(1, (1, 1), 0, 1, 0, 2),
            (2, 2): square_zones(3, (2, 2), 10, 11, 10, 12),
        }
        boundaries = match_summits.Boundaries(
            [
                match_summits.RegionFeature("JA", "HS", "広島県", polygon(0, 0, 1, 1)),
                match_summits.RegionFeature("JA", "YN", "山梨県", polygon(10, 10, 11, 11)),
            ],
            None,
            [],
        )
        got = self.assert_returns(match_summits.build_spatial_indexes, peak_zones, boundaries)

        def hits(index, x, y):
            return index.tree.query(shapely.Point(x, y), predicate="intersects").tolist()

        self.assertEqual(got.activation.keys, [(1, 1), (2, 2)])
        self.assertEqual(hits(got.activation, 0.5, 0.5), [0])
        self.assertEqual(hits(got.activation, 10.5, 10.5), [1])
        self.assertEqual(hits(got.activation, 5, 5), [])
        self.assertEqual(got.delete.keys, [(1, 1), (2, 2)])
        self.assertEqual(hits(got.delete, 1.5, 1.5), [0])
        self.assertEqual(hits(got.delete, 11.5, 11.5), [1])
        self.assertEqual(got.regions.keys, [0, 1])
        self.assertEqual(hits(got.regions, 10.5, 10.5), [1])
        self.assertIsNone(got.municipalities)


# --- 突き合わせ（UT 7.5 021〜030。共通の準備「突き合わせ以降の入力」） ---

K1, K2, K3 = (1, 1), (2, 2), (3, 3)
AZ_1 = shapely.box(138.0, 35.0, 138.2, 35.2)
AZ_2 = shapely.box(138.1, 35.1, 138.3, 35.3)
AZ_3 = shapely.box(139.0, 36.0, 139.2, 36.2)
DZ_BOX = shapely.box(138.0, 35.0, 138.5, 35.5)

# AO1 の 2 行目 {report_analysis}（LLD 7.5.4）
REPORT_ANALYSIS = (
    "AZ が互いに素であるという前提に反する、解析の欠陥の可能性がある。"
    "このメッセージを添えて解析の欠陥として起票し、原因を調べる"
)


def sindex(*pairs):
    """索引。pairs は (ピークの鍵, shapely の形) の並びで、STRtree に渡す並びと keys を一緒に作る。"""
    return match_summits.SpatialIndex(shapely.STRtree([shape for _, shape in pairs]), [key for key, _ in pairs])


def mrow(n, lat, lon, elev="100", prominence="1", resolved="true", col_lat="0.00000000", col_lon="0.00000000"):
    """突き合わせの入力のピークの行（使う列だけ）。"""
    return cmp5_common.MergedPeakRow(
        "m.csv",
        n,
        {
            "peak_lat": lat,
            "peak_lon": lon,
            "peak_elev": elev,
            "prominence": prominence,
            "key_col_resolved": resolved,
            "col_lat": col_lat,
            "col_lon": col_lon,
        },
    )


def smt(code, lat, lon, line_no):
    """突き合わせの入力のサミット（名前 n、標高 100）。"""
    return match_summits.Summit(code, "n", "100", lat, lon, line_no)


class Z15PixelCenterTest(SameProcessTest):
    def test_ut_match_summits_021(self):  # trace: UT-match_summits-021
        # LLD 2.4 の表 7（gx, gy, 緯度, 経度）
        table = [
            (0, 0, 85.05112692872285, -179.99997854232788),
            (7456512, 3293952, 36.004656128107385, 139.99880075454712),
            (7340031, 3322709, 34.99999776698518, 134.99997854232788),
            (7340032, 3322709, 34.99999776698518, 135.00002145767212),
            (7153617, 3553537, 26.50001530614219, 126.99995756149292),
            (7153618, 3553537, 26.50001530614219, 127.00000047683716),
            (7374984, 3685299, 21.333373174657144, 136.49999856948853),
            (7374984, 3685300, 21.333333199888905, 136.49999856948853),
            (7666176, 2984192, 46.004578351228716, 148.99660348892212),
        ]
        self.assertEqual(len(table), 9)
        for gx, gy, lat, lon in table:
            with self.subTest(gx=gx, gy=gy):
                got = self.assert_returns(match_summits.z15_pixel_center_latlon, (gx, gy))
                self.assertIsInstance(got, tuple)
                self.assertEqual(len(got), 2)
                self.assertLessEqual(abs(got[0] - lat), 1e-12)
                self.assertEqual(got[1], lon)


class IsInZoneTest(SameProcessTest):
    def test_ut_match_summits_022(self):  # trace: UT-match_summits-022
        p_hole = shapely.Polygon(
            [(138.0, 35.0), (138.2, 35.0), (138.2, 35.2), (138.0, 35.2), (138.0, 35.0)],
            holes=[[(138.08, 35.08), (138.12, 35.08), (138.12, 35.12), (138.08, 35.12), (138.08, 35.08)]],
        )
        multi = shapely.MultiPolygon([shapely.box(138.0, 35.0, 138.1, 35.1), shapely.box(139.0, 36.0, 139.1, 36.1)])
        cases = [
            ("a", 35.05, 138.05, AZ_1, True),
            ("b", 37.0, 140.0, AZ_1, False),
            ("c", 35.1, 138.1, p_hole, False),
            ("d", 35.02, 138.02, p_hole, True),
            ("e", 36.05, 139.05, multi, True),
            ("f", 35.05, 138.05, multi, True),
            ("g", 36.5, 139.5, multi, False),
        ]
        for name, lat, lon, zone_shape, expected in cases:
            with self.subTest(name):
                got = self.assert_returns(match_summits.is_in_zone, lat, lon, zone_shape)
                self.assertIs(got, expected)

    def test_ut_match_summits_023(self):  # trace: UT-match_summits-023
        lat_c = 34.99999776698518
        zone_shape = shapely.box(135.0, lat_c - 0.0001, 135.00004291534424, lat_c + 0.0001)
        with self.subTest("a"):
            self.assertIs(self.assert_returns(match_summits.is_in_zone, lat_c, 135.0, zone_shape), True)
        with self.subTest("b"):
            self.assertIs(self.assert_returns(match_summits.is_in_zone, lat_c, 135.00004291534424, zone_shape), False)
        with self.subTest("c"):
            self.assertFalse(shapely.contains_xy(zone_shape, 135.0, lat_c))


class MatchActivationZonesTest(SameProcessTest):
    def ut024_input(self, pairs):
        peaks = {
            K1: mrow(2, "35.10000000", "138.10000000", "1000", "300"),
            K2: mrow(3, "36.10000000", "139.10000000", "900", "200"),
        }
        summits = [
            smt("JA/HS-002", "36.05", "139.05", 4),
            smt("JA/HS-001", "35.05", "138.05", 3),
            smt("JA/HS-003", "36.15", "139.15", 5),
            smt("JA/HS-004", "37.0", "140.0", 6),
        ]
        return summits, peaks, sindex(*pairs)

    def test_ut_match_summits_024(self):  # trace: UT-match_summits-024
        summits, peaks, index = self.ut024_input([(K1, AZ_1), (K2, AZ_3)])
        got = self.assert_returns(match_summits.match_activation_zones, summits, peaks, index)
        s1, s2, s3 = summits[1], summits[0], summits[2]
        self.assertEqual(
            list(got.summit_peak.items()), [("JA/HS-002", K2), ("JA/HS-001", K1), ("JA/HS-003", K2)]
        )
        self.assertEqual(list(got.peak_summits.items()), [(K1, [s1]), (K2, [s2, s3])])
        self.assertEqual(list(got.peak_status.items()), [(K1, "matched"), (K2, "ambiguous")])
        self.assertEqual(got.overlaps, [])
        self.assertNotIn("JA/HS-004", got.summit_peak)

    def test_ut_match_summits_025(self):  # trace: UT-match_summits-025
        peaks = {
            K1: mrow(2, "35.10000000", "138.10000000", "1000", "300"),
            K2: mrow(3, "35.20000000", "138.20000000", "900", "200"),
        }
        summits = [
            smt("JA/HS-001", "35.15", "138.15", 3),
            smt("JA/HS-002", "35.05", "138.05", 4),
            smt("JA/HS-003", "35.12", "138.12", 5),
        ]
        index = sindex((K1, AZ_1), (K2, AZ_2))
        peaks_text = (
            "35.10000000,138.10000000（key_col_resolved=true）、35.20000000,138.20000000（key_col_resolved=true）"
        )
        what = (
            "2 つ以上の確定したピークの AZ に含まれるサミットがある: "
            f"JA/HS-001（35.15,138.15）: {peaks_text}；JA/HS-003（35.12,138.12）: {peaks_text}"
        )
        with self.subTest("a"):
            self.assert_stops(match_summits.match_activation_zones, (summits, peaks, index), 1, what, REPORT_ANALYSIS)
        # (b) 確定していない K3 を peaks の先頭に足し、AZ_2 を K2 と共有させる
        peaks_b = {K3: mrow(4, "35.16000000", "138.16000000", "800", "", "false")} | peaks
        index_b = sindex((K1, AZ_1), (K2, AZ_2), (K3, AZ_2))
        peaks_text_b = f"35.16000000,138.16000000（key_col_resolved=false）、{peaks_text}"
        what_b = (
            "2 つ以上の確定したピークの AZ に含まれるサミットがある: "
            f"JA/HS-001（35.15,138.15）: {peaks_text_b}；JA/HS-003（35.12,138.12）: {peaks_text_b}"
        )
        with self.subTest("b"):
            args = (summits, peaks_b, index_b)
            self.assert_stops(match_summits.match_activation_zones, args, 1, what_b, REPORT_ANALYSIS)

    def test_ut_match_summits_026(self):  # trace: UT-match_summits-026
        summit = smt("JA/HS-001", "35.15", "138.15", 3)

        def table(k1, k2):
            """k1・k2 は (peak_lat, peak_lon, peak_elev, key_col_resolved)。prominence は K1 が 300、K2 が 200。"""
            return {
                K1: mrow(2, k1[0], k1[1], k1[2], "300", k1[3]),
                K2: mrow(3, k2[0], k2[1], k2[2], "200", k2[3]),
            }

        l1, o1, l2, o2 = "35.10000000", "138.10000000", "35.20000000", "138.20000000"
        e1, e2 = "1000.0000000000000000000000001", "1000.0000000000000000000000002"
        cases = [
            ("a", table((l1, o1, "1000", "false"), (l2, o2, "1001", "false")), K2),
            ("b", table((l1, o1, "1000", "false"), (l2, o2, "1000", "false")), K2),
            ("c", table((l1, o2, "1000", "false"), (l1, o1, "1000", "false")), K2),
            ("d", table((l1, o1, "1000", "true"), (l2, o2, "1001", "false")), K1),
            ("e", table((l1, o1, "1001", "false"), (l2, o2, "1000", "true")), K2),
            ("f", table((l2, o2, e1, "false"), (l1, o1, e2, "false")), K2),
        ]
        indexes = {
            "K1,K2": sindex((K1, AZ_1), (K2, AZ_2)),
            "K2,K1": sindex((K2, AZ_2), (K1, AZ_1)),
        }
        for name, peaks, chosen in cases:
            results = []
            for order, index in indexes.items():
                with self.subTest(name, index=order):
                    got = self.assert_returns(match_summits.match_activation_zones, [summit], peaks, index)
                    results.append(got)
                    self.assertEqual(got.summit_peak, {"JA/HS-001": chosen})
                    self.assertEqual(got.peak_summits, {chosen: [summit]})
                    self.assertEqual(got.peak_status, {chosen: "matched"})
                    self.assertEqual(got.overlaps, [match_summits.AzOverlap(summit, (K1, K2), chosen)])
            with self.subTest(name, check="2 つの索引で等しい"):
                self.assertEqual(len(results), 2)
                self.assertEqual(results[0], results[1])

    def test_ut_match_summits_027(self):  # trace: UT-match_summits-027
        with self.subTest("a"):
            summits, peaks, index = self.ut024_input([(K1, AZ_1), (K2, AZ_3)])
            base = self.assert_returns(match_summits.match_activation_zones, summits, peaks, index)
            summits, peaks, index = self.ut024_input([(K2, AZ_3), (K1, AZ_1)])
            got = self.assert_returns(match_summits.match_activation_zones, summits, peaks, index)
            self.assertEqual(got, base)
            self.assertEqual(list(got.summit_peak.items()), list(base.summit_peak.items()))
            self.assertEqual(list(got.peak_summits), [K1, K2])
            self.assertEqual(list(got.peak_status), [K1, K2])
        empty = match_summits.ActivationMatch({}, {}, {}, [])
        with self.subTest("b"):
            index = match_summits.SpatialIndex(shapely.STRtree([]), [])
            got = self.assert_returns(
                match_summits.match_activation_zones, [smt("JA/HS-001", "35.05", "138.05", 3)], {}, index
            )
            self.assertEqual(got, empty)
        with self.subTest("c"):
            peaks = {K1: mrow(2, "35.10000000", "138.10000000", "1000", "300")}
            got = self.assert_returns(match_summits.match_activation_zones, [], peaks, sindex((K1, AZ_1)))
            self.assertEqual(got, empty)
        with self.subTest("d"):
            summits, peaks, index = self.ut024_input([(K1, AZ_1), (K2, AZ_3)])
            swapped = {K2: peaks[K2], K1: peaks[K1]}
            got = self.assert_returns(match_summits.match_activation_zones, summits, swapped, index)
            s1, s2, s3 = summits[1], summits[0], summits[2]
            self.assertEqual(
                list(got.summit_peak.items()), [("JA/HS-002", K2), ("JA/HS-001", K1), ("JA/HS-003", K2)]
            )
            self.assertEqual(list(got.peak_summits.items()), [(K2, [s2, s3]), (K1, [s1])])
            self.assertEqual(list(got.peak_status.items()), [(K2, "ambiguous"), (K1, "matched")])
            self.assertEqual(got.overlaps, [])
        # (e) UT-026 (a) の値を K2・K1 の順にしたピークの表。3 つ目の索引は K1・K2 の順に返すものに固定する
        peaks = {
            K2: mrow(3, "35.20000000", "138.20000000", "1001", "200", "false"),
            K1: mrow(2, "35.10000000", "138.10000000", "1000", "300", "false"),
        }
        summit = smt("JA/HS-001", "35.15", "138.15", 3)
        fixed_tree = types.SimpleNamespace(
            geometries=numpy.array([AZ_1, AZ_2], dtype=object), query=lambda *args, **kwargs: numpy.array([0, 1])
        )
        indexes = {
            "K1,K2": sindex((K1, AZ_1), (K2, AZ_2)),
            "K2,K1": sindex((K2, AZ_2), (K1, AZ_1)),
            "固定": match_summits.SpatialIndex(fixed_tree, [K1, K2]),
        }
        for order, index in indexes.items():
            with self.subTest("e", index=order):
                got = self.assert_returns(match_summits.match_activation_zones, [summit], peaks, index)
                self.assertEqual(got.summit_peak, {"JA/HS-001": K2})
                self.assertEqual(got.peak_summits, {K2: [summit]})
                self.assertEqual(got.peak_status, {K2: "matched"})
                self.assertEqual(got.overlaps, [match_summits.AzOverlap(summit, (K2, K1), K2)])


class MatchDeleteZonesTest(SameProcessTest):
    def test_ut_match_summits_028(self):  # trace: UT-match_summits-028
        peaks = {
            K1: mrow(2, "35.10000000", "138.10000000", "1000", "10.5"),
            K2: mrow(3, "35.20000000", "138.20000000", "900", "9.75"),
            K3: mrow(4, "36.10000000", "139.10000000", "800", "5"),
        }
        index = sindex((K1, DZ_BOX), (K2, DZ_BOX), (K3, AZ_3))
        activation = match_summits.ActivationMatch(
            {}, {K3: [smt("JA/HS-009", "36.15", "139.15", 9)]}, {K3: "matched"}, []
        )
        summits = [
            smt("JA/HS-001", "35.30", "138.30", 3),
            smt("JA/HS-002", "37.0", "140.0", 4),
            smt("JA/HS-000", "37.1", "140.1", 5),
        ]
        got = self.assert_returns(match_summits.match_delete_zones, summits, peaks, activation, index)
        self.assertEqual(
            list(got.summit_status.items()),
            [("JA/HS-001", "delete"), ("JA/HS-002", "unmatched"), ("JA/HS-000", "unmatched")],
        )
        self.assertEqual(list(got.dominant), ["JA/HS-001"])
        dominant = got.dominant["JA/HS-001"]
        self.assertEqual(dominant.pixel, K2)
        self.assertEqual(dominant.dist_m, cmp5_common.great_circle_m(35.2, 138.2, 35.3, 138.3))
        self.assertEqual(list(got.peak_status.items()), [(K1, "new"), (K2, "dominant")])
        self.assertNotIn(K3, got.peak_status)
        self.assertEqual(
            got.unmatched,
            [
                match_summits.Summit("JA/HS-002", "n", "100", "37.0", "140.0", 4),
                match_summits.Summit("JA/HS-000", "n", "100", "37.1", "140.1", 5),
            ],
        )

    def test_ut_match_summits_029(self):  # trace: UT-match_summits-029
        summit = smt("JA/HS-001", "35.30", "138.30", 3)
        index = sindex((K1, DZ_BOX), (K2, DZ_BOX))
        none = match_summits.ActivationMatch({}, {}, {}, [])

        def table(k1, k2):
            """k1・k2 は (peak_lat, peak_lon, prominence, key_col_resolved)。peak_elev は 1000 と 900。"""
            return {
                K1: mrow(2, k1[0], k1[1], "1000", k1[2], k1[3]),
                K2: mrow(3, k2[0], k2[1], "900", k2[2], k2[3]),
            }

        lat1, lon1, lat2, lon2 = "35.10000000", "138.10000000", "35.20000000", "138.20000000"
        in_az = match_summits.ActivationMatch(
            {},
            {
                K1: [smt("JA/HS-101", "35.0", "138.0", 4)],
                K2: [smt("JA/HS-102", "35.0", "138.0", 5), smt("JA/HS-103", "35.0", "138.0", 6)],
            },
            {K1: "matched", K2: "ambiguous"},
            [],
        )
        both_new = {K1: "new", K2: "dominant"}
        cases = [
            ("a", table((lat1, lon1, "", "false"), (lat2, lon2, "9999", "true")), none, K2, both_new),
            ("b", table((lat1, lon1, "10.5", "true"), (lat2, lon2, "10.50", "true")), none, K2, None),
            ("c", table(("35.10", "138.2", "10.5", "true"), ("35.1", "138.1", "10.5", "true")), none, K2, None),
            ("d", table((lat1, lon1, "5", "true"), (lat2, lon2, "6", "true")), in_az, K1, {}),
            ("e", table((lat1, lon1, "6", "true"), (lat2, lon2, "5", "true")), in_az, K2, {}),
            ("f", table((lat1, lon1, "", "false"), (lat2, lon2, "", "false")), none, K2, both_new),
            ("g", table(("35.10", "138.2", "", "false"), ("35.1", "138.1", "", "false")), none, K2, both_new),
        ]
        for name, peaks, activation, chosen, status in cases:
            with self.subTest(name):
                got = self.assert_returns(match_summits.match_delete_zones, [summit], peaks, activation, index)
                self.assertEqual(list(got.dominant), ["JA/HS-001"])
                self.assertEqual(got.dominant["JA/HS-001"].pixel, chosen)
                if status is not None:
                    self.assertEqual(list(got.peak_status.items()), list(status.items()))

    def test_ut_match_summits_030(self):  # trace: UT-match_summits-030
        none = match_summits.ActivationMatch({}, {}, {}, [])
        with self.subTest("a"):
            index = match_summits.SpatialIndex(shapely.STRtree([]), [])
            summit = smt("JA/HS-001", "35.30", "138.30", 3)
            got = self.assert_returns(match_summits.match_delete_zones, [summit], {}, none, index)
            self.assertEqual(got.summit_status, {"JA/HS-001": "unmatched"})
            self.assertEqual(got.dominant, {})
            self.assertEqual(got.peak_status, {})
            self.assertEqual(got.unmatched, [match_summits.Summit("JA/HS-001", "n", "100", "35.30", "138.30", 3)])
        with self.subTest("b"):
            peaks = {K1: mrow(2, "35.1", "138.1", "1", "1")}
            got = self.assert_returns(match_summits.match_delete_zones, [], peaks, none, sindex((K1, DZ_BOX)))
            self.assertEqual(got.summit_status, {})
            self.assertEqual(got.dominant, {})
            self.assertEqual(got.unmatched, [])
            self.assertEqual(got.peak_status, {K1: "new"})


class RegionPointsTest(SameProcessTest):
    def test_ut_match_summits_031(self):  # trace: UT-match_summits-031
        peaks = {
            K1: mrow(2, "35.1", "138.1", "1000", "10", "true", "35.0", "138.0"),
            K2: mrow(3, "35.2", "138.2", "900", "9", "true", "0.0", "0.0"),
            K3: mrow(4, "35.3", "138.3", "800", "8", "true", "0", "0.00000000"),
            (4, 4): mrow(5, "35.4", "138.4", "700", "", "false", "35.1", "138.1"),
            (5, 5): mrow(6, "35.5", "138.5", "600", "7", "true", "0", "138.0"),
            (6, 6): mrow(7, "35.6", "138.6", "500", "6", "true", "35.0", "0.00"),
        }
        summits = [smt("JA/HS-001", "35.05", "138.05", 3), smt("JA/HS-002", "36", "139", 4)]
        got = self.assert_returns(match_summits._region_points, peaks, summits)
        L = match_summits.LocatePoint
        self.assertEqual(
            got,
            [
                L("peak", K1, "35.1", "138.1"),
                L("peak", K2, "35.2", "138.2"),
                L("peak", K3, "35.3", "138.3"),
                L("peak", (4, 4), "35.4", "138.4"),
                L("peak", (5, 5), "35.5", "138.5"),
                L("peak", (6, 6), "35.6", "138.6"),
                L("col", K1, "35.0", "138.0"),
                L("summit", "JA/HS-001", "35.05", "138.05"),
                L("summit", "JA/HS-002", "36", "139"),
            ],
        )
        self.assertEqual(len(got), 9)
        self.assertEqual([p.key for p in got if p.kind == "col"], [K1])

    def ut032_input(self):
        r1 = match_summits.RegionFeature("JA", "HS", "広島県", {})
        r2 = match_summits.RegionFeature("JA", "YN", "山梨県", {})
        m1 = match_summits.MunicipalityFeature("廿日市市", "34210", {})
        regions = sindex((0, shapely.box(0, 0, 10, 10)), (1, shapely.box(5, 5, 15, 15)))
        municipalities = sindex((0, shapely.box(0, 0, 8, 8)))
        L = match_summits.LocatePoint
        points = [
            L("peak", K1, "5", "10"),
            L("peak", K2, "12", "12"),
            L("summit", "JA/HS-001", "20", "20"),
            L("col", K1, "9", "12"),
            L("peak", K3, "3", "3"),
        ]
        return r1, r2, m1, regions, municipalities, points

    def test_ut_match_summits_032(self):  # trace: UT-match_summits-032
        r1, r2, m1, regions, municipalities, points = self.ut032_input()
        boundaries = match_summits.Boundaries([r1, r2], [m1], [])
        indexes = match_summits.SpatialIndexes(None, None, regions, municipalities)
        Loc = match_summits.Location
        Out = match_summits.OutsidePoint
        L = match_summits.LocatePoint
        with self.subTest("a"):
            got = self.assert_returns(match_summits.locate_regions, points, boundaries, indexes)
            self.assertEqual(
                list(got.locations),
                [("peak", K1), ("peak", K2), ("summit", "JA/HS-001"), ("col", K1), ("peak", K3)],
            )
            self.assertEqual(
                list(got.locations.values()),
                [Loc(r1, ""), Loc(r2, ""), Loc(None, ""), Loc(r2, ""), Loc(r1, "廿日市市")],
            )
            self.assertEqual(
                got.outside,
                [
                    Out(points[0], ("市区町村",)),
                    Out(points[1], ("市区町村",)),
                    Out(points[2], ("地域", "市区町村")),
                    Out(points[3], ("市区町村",)),
                ],
            )
        with self.subTest("b"):
            boundaries = match_summits.Boundaries([r1], [m1], [])
            # 経度 5〜10、緯度 0〜4 の正方形でない四角（緯度と経度を入れ替えると中と外が逆になる）
            box = shapely.box(5, 0, 10, 4)
            indexes = match_summits.SpatialIndexes(None, None, sindex((0, box)), sindex((0, box)))
            points = [L("peak", K1, "3", "7"), L("peak", K2, "7", "3")]
            got = self.assert_returns(match_summits.locate_regions, points, boundaries, indexes)
            self.assertEqual(
                list(got.locations.items()),
                [(("peak", K1), Loc(r1, "廿日市市")), (("peak", K2), Loc(None, ""))],
            )
            self.assertEqual(got.outside, [Out(points[1], ("地域", "市区町村"))])
        with self.subTest("c"):
            r3 = match_summits.RegionFeature("JA", "KN", "神奈川県", {})
            # 索引の返す順は版で変わりうるので、最初の地域が最後に来る順に固定する
            boxes = numpy.array([shapely.box(10 - i, 0, 20 - i, 10) for i in range(3)], dtype=object)
            tree = types.SimpleNamespace(geometries=boxes, query=lambda *args, **kwargs: numpy.array([2, 1, 0]))
            index = match_summits.SpatialIndex(tree, [0, 1, 2])
            boundaries = match_summits.Boundaries([r1, r2, r3], None, [])
            indexes = match_summits.SpatialIndexes(None, None, index, None)
            got = self.assert_returns(match_summits.locate_regions, [L("peak", K1, "5", "10.5")], boundaries, indexes)
            self.assertIs(got.locations[("peak", K1)].region, r1)
        with self.subTest("d"):
            pixel = (7427646, 3312731)
            self.assertEqual(cmp5_common.latlon_to_z15_pixel(35.35, 138.76), pixel)
            self.assertGreater(match_summits.z15_pixel_center_latlon(pixel)[0], 35.350005)
            index = sindex((0, shapely.box(138, 35, 139, 35.350005)), (1, shapely.box(138, 35.350005, 139, 36)))
            boundaries = match_summits.Boundaries([r1, r2], None, [])
            indexes = match_summits.SpatialIndexes(None, None, index, None)
            points = [L("peak", pixel, "35.35", "138.76")]
            got = self.assert_returns(match_summits.locate_regions, points, boundaries, indexes)
            self.assertEqual(got.locations, {("peak", pixel): Loc(r1, "")})

    def test_ut_match_summits_033(self):  # trace: UT-match_summits-033
        r1, r2, m1, regions, municipalities, points = self.ut032_input()
        Loc = match_summits.Location
        Out = match_summits.OutsidePoint
        with self.subTest("a"):
            boundaries = match_summits.Boundaries(None, None, [])
            indexes = match_summits.SpatialIndexes(None, None, None, None)
            got = self.assert_returns(match_summits.locate_regions, points, boundaries, indexes)
            self.assertEqual(
                got.locations,
                {
                    ("peak", K1): Loc(None, ""),
                    ("peak", K2): Loc(None, ""),
                    ("summit", "JA/HS-001"): Loc(None, ""),
                    ("col", K1): Loc(None, ""),
                    ("peak", K3): Loc(None, ""),
                },
            )
            self.assertEqual(got.outside, [])
        with self.subTest("b"):
            boundaries = match_summits.Boundaries([r1], None, [])
            indexes = match_summits.SpatialIndexes(None, None, sindex((0, shapely.box(0, 0, 10, 10))), None)
            got = self.assert_returns(match_summits.locate_regions, points[:3], boundaries, indexes)
            self.assertEqual(
                got.locations,
                {
                    ("peak", K1): Loc(r1, ""),
                    ("peak", K2): Loc(None, ""),
                    ("summit", "JA/HS-001"): Loc(None, ""),
                },
            )
            self.assertEqual(got.outside, [Out(points[1], ("地域",)), Out(points[2], ("地域",))])
        with self.subTest("c"):
            boundaries = match_summits.Boundaries([r1, r2], [m1], [])
            indexes = match_summits.SpatialIndexes(None, None, regions, municipalities)
            got = self.assert_returns(match_summits.locate_regions, [], boundaries, indexes)
            self.assertEqual(got, match_summits.RegionMatch({}, []))
        with self.subTest("d"):
            boundaries = match_summits.Boundaries([], [], [])
            empty = match_summits.SpatialIndex(shapely.STRtree([]), [])
            indexes = match_summits.SpatialIndexes(None, None, empty, empty)
            got = self.assert_returns(match_summits.locate_regions, points[:1], boundaries, indexes)
            self.assertEqual(got.locations, {("peak", K1): Loc(None, "")})
            self.assertEqual(got.outside, [Out(points[0], ("地域", "市区町村"))])


def cmp1():
    """LLD 7.5.4 の {cmp1}（{config_opt} は空）。"""
    return (
        "venv/bin/python3 scripts/preprocess_boundaries.py で地域と市区町村の GeoJSON を作り"
        "（無いファイルがあれば --rebuild が無くても作り直す）、"
        f"venv/bin/python3 scripts/fetch_tiles.py を起動して取得完了の記録を作り直してから、{REDO}"
    )


def pn1_what(listing):
    """LLD 7.5.4 の PN1 の 1 行目（prefix は A、上限 100 件）。"""
    return (
        "仮サミットコードの連番が上限を超えるエリアがある（provisional_code_max_prefix=A、1 エリアの上限 100 件）: "
        f"{listing}"
    )


def pn2_what(listing):
    """LLD 7.5.4 の PN2 の 1 行目（prefix は A、上限 100 件）。"""
    return (
        "地域の GeoJSON が無いため、すべてのピークが ZZ のエリアに入り、仮サミットコードの連番が上限を超える"
        f"（provisional_code_max_prefix=A、1 エリアの上限 100 件）: {listing}"
    )


class AssignProvisionalCodesTest(SameProcessTest):
    def ut034_input(self, rows, locations=None):
        """rows は (画素, peak_lat, peak_lon, 標高, prominence, key_col_resolved, peak_status の値) の並び。"""
        rh = match_summits.RegionFeature("JA", "HS", "広島県", {})
        peaks = {r[0]: mrow(n + 2, r[1], r[2], r[3], r[4], r[5]) for n, r in enumerate(rows)}
        status = {r[0]: r[6] for r in rows}
        located = {("peak", r[0]): match_summits.Location(rh, "") for r in rows}
        located.update(locations or {})
        return status, peaks, located

    def test_ut_match_summits_034(self):  # trace: UT-match_summits-034
        rows = [
            (K1, "35.10000000", "138.10000000", "1000", "50", "true", "new"),
            (K2, "35.20000000", "138.20000000", "1000", "60", "true", "dominant"),
            (K3, "35.30000000", "138.30000000", "1000", "", "false", "new"),
            ((4, 4), "35.40000000", "138.40000000", "1100", "10", "true", "new"),
            ((5, 5), "35.20000000", "138.10000000", "1000", "60", "true", "new"),
        ]
        with self.subTest("a"):
            status, peaks, located = self.ut034_input(rows)
            got = self.assert_returns(match_summits.assign_provisional_codes, status, peaks, located, "A", False)
            self.assertEqual(
                list(got.items()),
                [
                    (K1, "JA/HS-A03"),
                    (K2, "JA/HS-A02"),
                    (K3, "JA/HS-A04"),
                    ((4, 4), "JA/HS-A00"),
                    ((5, 5), "JA/HS-A01"),
                ],
            )
        with self.subTest("b"):
            outside = match_summits.Location(None, "")
            status, peaks, located = self.ut034_input(rows, {("peak", K3): outside, ("peak", (5, 5)): outside})
            got = self.assert_returns(match_summits.assign_provisional_codes, status, peaks, located, "A", False)
            self.assertEqual(
                got,
                {K1: "JA/HS-A02", K2: "JA/HS-A01", K3: "ZZ/ZZ-A01", (4, 4): "JA/HS-A00", (5, 5): "ZZ/ZZ-A00"},
            )
        with self.subTest("c"):
            _, peaks, located = self.ut034_input(rows)
            got = self.assert_returns(match_summits.assign_provisional_codes, {}, peaks, located, "A", False)
            self.assertEqual(got, {})
        with self.subTest("d"):
            two = [
                (K1, "35.10000000", "138.10000000", "1000", "60", "true", "new"),
                (K2, "35.20000000", "138.10000000", "1000", "60", "true", "new"),
            ]
            status, peaks, located = self.ut034_input(two)
            got = self.assert_returns(match_summits.assign_provisional_codes, status, peaks, located, "A", False)
            self.assertEqual(list(got.items()), [(K1, "JA/HS-A01"), (K2, "JA/HS-A00")])
        with self.subTest("e"):
            status, peaks, located = self.ut034_input(two)
            status = {K2: "new", K1: "new"}
            got = self.assert_returns(match_summits.assign_provisional_codes, status, peaks, located, "A", False)
            self.assertEqual(list(got.items()), [(K2, "JA/HS-A00"), (K1, "JA/HS-A01")])

    def many(self, locations):
        """ピーク (i, i)。locations は i 番目の Location の並び。(peak_status, ピークの表, locations) を返す。"""
        peaks = {(i, i): mrow(i + 2, "35.10000000", "138.10000000", str(5000 - i), "1") for i in range(len(locations))}
        status = {pixel: "new" for pixel in peaks}
        return status, peaks, {("peak", pixel): loc for pixel, loc in zip(peaks, locations, strict=True)}

    def test_ut_match_summits_035(self):  # trace: UT-match_summits-035
        rh = match_summits.RegionFeature("JA", "HS", "広島県", {})
        ry = match_summits.RegionFeature("JA", "YN", "山梨県", {})
        rj = match_summits.RegionFeature("J\ud800", "HS", "広島県", {})
        rk = match_summits.RegionFeature("Ja", "HS", "広島県", {})
        loc = match_summits.Location
        act = match_summits.assign_provisional_codes
        retry = f"provisional_code_max_prefix を上げてから、{RERUN4}"
        with self.subTest("a"):
            got = self.assert_returns(act, *self.many([loc(rh, "")] * 100), "A", False)
            self.assertEqual(got[(0, 0)], "JA/HS-A00")
            self.assertEqual(got[(99, 99)], "JA/HS-A99")
        with self.subTest("b"):
            got = self.assert_returns(act, *self.many([loc(rh, "")] * 101), "B", False)
            self.assertEqual(got[(99, 99)], "JA/HS-A99")
            self.assertEqual(got[(100, 100)], "JA/HS-B00")
        with self.subTest("c"):
            self.assert_stops(
                act,
                (*self.many([loc(rh, "")] * 101), "A", False),
                1,
                pn1_what("JA/HS（101 件、上限を 1 件超える）"),
                retry,
            )
        two_areas = "JA/HS（101 件、上限を 1 件超える）、JA/YN（102 件、上限を 2 件超える）"
        with self.subTest("d"):
            self.assert_stops(
                act,
                (*self.many([loc(rh, "")] * 101 + [loc(ry, "")] * 102), "A", False),
                1,
                pn1_what(two_areas),
                retry,
            )
        with self.subTest("e"):
            self.assert_stops(
                act,
                (*self.many([loc(None, "")] * 101), "A", True),
                1,
                pn2_what("ZZ/ZZ（101 件、上限を 1 件超える）"),
                cmp1(),
            )
        with self.subTest("f"):
            self.assert_stops(
                act,
                (*self.many([loc(ry, "")] * 102 + [loc(rh, "")] * 101), "A", False),
                1,
                pn1_what(two_areas),
                retry,
            )
        with self.subTest("g"):
            args = (*self.many([loc(rj, "")] * 101 + [loc(rk, "")] * 101), "A", False)
            listing = "Ja/HS（101 件、上限を 1 件超える）、J\\ud800/HS（101 件、上限を 1 件超える）"
            self.assert_stops(act, args, 1, pn1_what(listing), retry)
            _, _, _, err = self.call(act, *args)
            err.encode("utf-8")  # 例外を上げない

    def test_ut_match_summits_036(self):  # trace: UT-match_summits-036
        rh = match_summits.RegionFeature("JA", "HS", "広島県", {})
        peaks = {
            K1: mrow(2, "35.20000000", "138.20000000", "1000.0000000000000000000000001", "1"),
            K2: mrow(3, "35.10000000", "138.10000000", "1000.0000000000000000000000002", "1"),
        }
        status = {K1: "new", K2: "dominant"}
        located = {("peak", K1): match_summits.Location(rh, ""), ("peak", K2): match_summits.Location(rh, "")}
        got = self.assert_returns(match_summits.assign_provisional_codes, status, peaks, located, "A", False)
        self.assertEqual(got, {K1: "JA/HS-A01", K2: "JA/HS-A00"})


# --- 属性（UT 7.5 037〜045・054） ---

K4, K5, K6 = (4, 4), (5, 5), (6, 6)
RH = match_summits.RegionFeature("JA", "HS", "広島県", {})

# UT 044・045 の戻り値の全文（041・042 の rationale の期待にも使う）
RATIONALE_044_A = (
    "国土地理院標高タイルで解析\n35.10,138.10\n所在地：広島県 廿日市市\n"
    "コル位置：35.00,138.00\nコル標高：950.40m\nプロミネンス：50m"
)
RATIONALE_044_B = (
    "国土地理院標高タイルで解析\n35.20,138.20\n所在地：広島県 廿日市市\n"
    "コル位置：海面\nコル標高：0.00m\nプロミネンス：60m"
)
RATIONALE_044_CD = (
    "国土地理院標高タイルで解析\n35.10,138.20\n所在地：広島県 市\n"
    "コル位置：海面\nコル標高：10.5m\nプロミネンス：12.5m"
)
RATIONALE_045_A = "国土地理院 DEM 解析による標高再測定: 900m (6pt) → 1300m (8pt)\n座標: 35.40,138.40（広島県 廿日市市）"
RATIONALE_045_B = "国土地理院標高タイルを解析し、JA/AB-002に従属している事を確認"
RATIONALE_045_C = "国土地理院標高タイルを解析し、追加申請するピーク（35.20,138.20）に従属している事を確認"

SN1_TAIL = "すべてのサミットの summit_name_jp が空文字になる"
SN2_HEAD = "SOTA 既存サミット GeoJSON を使わない"
SN4_HEAD = "SOTA 既存サミット GeoJSON の同じコードに違う山岳名がある"


def nf(name):
    """UT 7.5「SOTA 既存サミット GeoJSON」の Feature。"""
    return {"type": "Feature", "properties": {"name": name}}


def sota_files(test, files, ensure_ascii=False):
    """新しい <tmp> の geojson_v3/ に ja<N>_v3.geojson を書く。files は {N: Feature の list か中身か DIRECTORY}。"""
    tmp = make_tmp(test)
    directory = os.path.join(tmp, "geojson_v3")
    os.mkdir(directory)
    for n, data in files.items():
        path = os.path.join(directory, f"ja{n}_v3.geojson")
        if data is DIRECTORY:
            os.mkdir(path)
        elif isinstance(data, list):
            text = json.dumps({"type": "FeatureCollection", "features": data}, ensure_ascii=ensure_ascii)
            write_file(path, text)
        else:
            write_file(path, data)
    return tmp, directory


def sn2(directory, n, reason, name_fmt="ja{}_v3.geojson"):
    """警告の組 SN2（ja<N> のファイル 1 つ）。"""
    return ("SN2", f"{SN2_HEAD}: {directory}/{name_fmt.format(n)}: {reason}")


def arow(n, peak_lat, peak_lon, peak_elev, prominence, key_col_resolved, col_lat, col_lon, col_elev):
    """UT 7.5「属性の入力」のピークの行。"""
    return cmp5_common.MergedPeakRow(
        "p",
        n,
        {
            "peak_lat": peak_lat,
            "peak_lon": peak_lon,
            "peak_elev": peak_elev,
            "prominence": prominence,
            "key_col_resolved": key_col_resolved,
            "col_lat": col_lat,
            "col_lon": col_lon,
            "col_elev": col_elev,
        },
    )


def attribute_input():
    """UT 7.5「属性の入力」の 7 つの引数 (peaks, summits, activation, deletion, codes, regions, names)。"""
    peaks = {
        K1: arow(2, "35.10", "138.10", "1000.60", "50", "true", "35.00", "138.00", "950.40"),
        K2: arow(3, "35.20", "138.20", "1200.00", "60", "true", "0.00000000", "0.00000000", "0.00"),
        K3: arow(4, "35.30", "138.30", "149.99", "5", "false", "0.0", "0.0", ""),
        K4: arow(5, "35.40", "138.40", "1300.50", "9", "true", "35.1", "138.1", "1100.00"),
        K5: arow(6, "35.50", "138.50", "1000.0", "9", "true", "35.2", "138.2", "900"),
        K6: arow(7, "35.60", "138.60", "800.9", "9", "true", "35.3", "138.3", "700"),
    }
    summits = [
        match_summits.Summit(code, "n", alt, lat, lon, line_no)
        for code, alt, lat, lon, line_no in (
            ("JA/AB-010", "140", "35.31", "138.31", 3),
            ("JA/AB-002", "900", "35.41", "138.41", 4),
            ("JA/AB-020", "1000", "35.51", "138.51", 5),
            ("JA/AB-003", "1001", "35.52", "138.52", 6),
            ("JA/AB-030", "700", "35.61", "138.61", 7),
            ("JA/CD-001", "600", "36.0", "139.0", 8),
            ("JA/CD-002", "149", "36.1", "139.1", 9),
            ("JA/CD-003", "500", "36.2", "139.2", 10),
            ("JA/CD-004", "300", "36.3", "139.3", 11),
        )
    ]
    s = {x.code: x for x in summits}
    activation = match_summits.ActivationMatch(
        {"JA/AB-010": K3, "JA/AB-002": K4, "JA/AB-020": K5, "JA/AB-003": K5, "JA/AB-030": K6},
        {
            K3: [s["JA/AB-010"]],
            K4: [s["JA/AB-002"]],
            K5: [s["JA/AB-020"], s["JA/AB-003"]],
            K6: [s["JA/AB-030"]],
        },
        {K3: "matched", K4: "matched", K5: "ambiguous", K6: "matched"},
        [],
    )
    deletion = match_summits.DeleteMatch(
        {"JA/CD-001": "delete", "JA/CD-002": "delete", "JA/CD-003": "delete", "JA/CD-004": "unmatched"},
        {
            "JA/CD-001": match_summits.DominantPeak(K2, 1234.56),
            "JA/CD-002": match_summits.DominantPeak(K4, 0.04),
            "JA/CD-003": match_summits.DominantPeak(K5, 10.25),
        },
        {K1: "new", K2: "dominant"},
        [s["JA/CD-004"]],
    )
    codes = {K1: "JA/HS-A01", K2: "JA/HS-A00"}
    here = match_summits.Location(RH, "廿日市市")
    regions = match_summits.RegionMatch(
        {("peak", K1): here, ("peak", K2): here, ("peak", K3): here, ("peak", K4): here, ("peak", K5): here}
        | {("peak", K6): match_summits.Location(None, "")},
        [],
    )
    names = {"JA/AB-002": "山B", "JA/AB-010": "山J", "JA/AB-003": "山三"}
    return peaks, summits, activation, deletion, codes, regions, names


GROUP_ID_K5 = "az:JA/AB-003|JA/AB-020"


def attribute_input_b():
    """UT 041 (b) の 7 つの引数 (peaks, summits, activation, deletion, codes, regions, names)。"""
    peaks = {
        K1: arow(2, "35.10", "138.10", "800.90", "50", "true", "35.00", "138.00", "700"),
        K2: arow(3, "35.20", "138.20", "1000", "60", "true", "35.10", "138.10", "900"),
    }
    summits = [
        match_summits.Summit(code, "n", alt, lat, lon, line_no)
        for code, alt, lat, lon, line_no in (
            ("JA/AB-001", "900", "35.11", "138.11", 3),
            ("JA/AB-002", "1000", "35.21", "138.21", 4),
            ("JA/AB-003", "1000", "35.22", "138.22", 5),
            ("JA/CD-009", "500", "35.30", "138.30", 6),
            ("JA/CD-003", "500", "35.31", "138.31", 7),
        )
    ]
    s = {x.code: x for x in summits}
    activation = match_summits.ActivationMatch(
        {"JA/AB-001": K1, "JA/AB-002": K2, "JA/AB-003": K2},
        {K1: [s["JA/AB-001"]], K2: [s["JA/AB-002"], s["JA/AB-003"]]},
        {K1: "matched", K2: "ambiguous"},
        [],
    )
    deletion = match_summits.DeleteMatch(
        {"JA/CD-009": "delete", "JA/CD-003": "delete"},
        {"JA/CD-009": match_summits.DominantPeak(K2, 20.0), "JA/CD-003": match_summits.DominantPeak(K2, 30.0)},
        {},
        [],
    )
    here = match_summits.Location(RH, "市")
    regions = match_summits.RegionMatch({("peak", K1): here, ("peak", K2): here}, [])
    return peaks, summits, activation, deletion, {}, regions, {}


GROUP_ID_K2 = "az:JA/AB-002|JA/AB-003"
RATIONALE_041_B = "国土地理院 DEM 解析による標高再測定: 900m (6pt) → 800m (4pt)\n座標: 35.10,138.10（広島県 市）"


class BandPointsTest(SameProcessTest):
    def test_ut_match_summits_037(self):  # trace: UT-match_summits-037
        heights = (149, 150, 499, 500, 649, 650, 849, 850, 1099, 1100, 1499, 1500)
        with self.subTest("a"):
            got = [match_summits._band_points(h) for h in heights]
            self.assertEqual(got, [None, 1, 1, 2, 2, 4, 4, 6, 6, 8, 8, 10])
        with self.subTest("b"):
            # 末尾の 2 つは、浮動小数にすると 150・1500 になる
            texts = ("149.99", "150.00", "1000.60", "0150", "149.99999999999999999", "1499.99999999999999999")
            got = [match_summits._floor_m(text) for text in texts]
            self.assertEqual(got, [149, 150, 1000, 150, 149, 1499])
            for value in got:
                self.assertIsInstance(value, int)
        with self.subTest("c"):
            got = [
                match_summits._band_points(match_summits._floor_m("149.99")),
                match_summits._band_points(match_summits._floor_m("150.00")),
            ]
            self.assertEqual(got, [None, 1])


class ReadSotaNamesTest(SameProcessTest):
    def test_ut_match_summits_038(self):  # trace: UT-match_summits-038
        with self.subTest("a"):
            tmp = make_tmp(self)
            got = self.assert_returns(match_summits.read_sota_names, tmp, None)
            self.assertIsInstance(got, match_summits.SotaNames)
            self.assertEqual(got.names, {})
            self.assertEqual(got.warnings, [("SN1", f"{SN2_HEAD}: 設定の sota_geojson_version が未設定。{SN1_TAIL}")])
            got = self.assert_returns(match_summits.read_sota_names, tmp, 3)
            self.assertEqual(got.names, {})
            self.assertEqual(got.warnings, [("SN1", f"{SN2_HEAD}: {tmp}/geojson_v3 が無い。{SN1_TAIL}")])
        with self.subTest("b"):
            tmp, directory = sota_files(self, {})
            got = self.assert_returns(match_summits.read_sota_names, tmp, 3)
            self.assertEqual(got.names, {})
            self.assertEqual(got.warnings, [sn2(directory, n, "ファイルが無い") for n in range(10)])
        with self.subTest("c"):
            tmp = make_tmp(self)
            place_link(tmp)
            os.makedirs(os.path.join(tmp, "real", "geojson_v3"))
            text = json.dumps({"type": "FeatureCollection", "features": [nf("JA/XX-001(山岳名)")]}, ensure_ascii=False)
            write_file(os.path.join(tmp, "real", "geojson_v3", "ja0_v3.geojson"), text)
            got = self.assert_returns(match_summits.read_sota_names, f"{tmp}/link/..", 3)
            self.assertEqual(got.names, {"JA/XX-001": "山岳名"})
            directory = f"{tmp}/link/../geojson_v3"
            self.assertEqual(got.warnings, [sn2(directory, n, "ファイルが無い") for n in range(1, 10)])
            self.assertNotIn("SN1", [symbol for symbol, _ in got.warnings])
        with self.subTest("d"):
            tmp = make_tmp(self)
            write_file(os.path.join(tmp, "geojson_v3"), "x")
            got = self.assert_returns(match_summits.read_sota_names, tmp, 3)
            self.assertEqual(got.names, {})
            self.assertEqual(got.warnings, [("SN1", f"{SN2_HEAD}: {tmp}/geojson_v3 が無い。{SN1_TAIL}")])
        with self.subTest("e"):
            tmp = make_tmp(self)
            write_file(os.path.join(tmp, "ref"), "x")
            got = self.assert_returns(match_summits.read_sota_names, f"{tmp}/ref", 3)
            self.assertEqual(got.names, {})
            self.assertEqual(got.warnings, [("SN1", f"{SN2_HEAD}: {tmp}/ref/geojson_v3 が無い。{SN1_TAIL}")])

    def test_ut_match_summits_039(self):  # trace: UT-match_summits-039
        with self.subTest("a"):
            ja0 = [
                nf("JA/XX-001(山岳名)"),
                nf("JA/XX-002(山(北))"),
                nf("JA/XX-003"),
                nf("JA/XX-004(xy"),
                nf("JA/XX-005()"),
                nf("(abc)"),
                {"type": "Feature", "properties": {"name": 5}},
                {"type": "Feature"},
                nf("JA/XX-006( 山 )"),
                nf("JA/XX-007(甲)"),
                nf("JA/XX-007(乙)"),
                nf("JA/XX-007(甲)"),
                nf("JA/XX-008(丙)"),
            ]
            ja3 = [nf("JA/XX-008(丙)"), nf("JA/XX-009(丁)")]
            tmp, directory = sota_files(self, {0: ja0, 3: ja3})
            got = self.assert_returns(match_summits.read_sota_names, tmp, 3)
            self.assertEqual(
                list(got.names.items()),
                [
                    ("JA/XX-001", "山岳名"),
                    ("JA/XX-002", "山(北)"),
                    ("JA/XX-006", " 山 "),
                    ("JA/XX-007", ""),
                    ("JA/XX-008", "丙"),
                    ("JA/XX-009", "丁"),
                ],
            )
            sn3_head = "SOTA 既存サミット GeoJSON の name を読めない Feature を飛ばした"
            want = [("SN3", f"{sn3_head}: {directory}/ja0_v3.geojson: 6 件")]
            want += [sn2(directory, n, "ファイルが無い") for n in (1, 2, 4, 5, 6, 7, 8, 9)]
            want += [("SN4", f"{SN4_HEAD}: JA/XX-007（甲・乙）")]
            self.assertEqual(got.warnings, want)
        with self.subTest("b"):
            ja0 = [
                nf("JA/\ud800-001(山)"),
                nf("JA/\ud800-001(川)"),
                nf("JA/a-001(甲)"),
                nf("JA/a-001(乙)"),
                nf("JA/\\ud800-001(谷)"),
            ]
            tmp, directory = sota_files(self, {0: ja0}, ensure_ascii=True)
            got = self.assert_returns(match_summits.read_sota_names, tmp, 3)
            self.assertEqual(
                list(got.names.items()),
                [("JA/\ud800-001", ""), ("JA/a-001", ""), ("JA/\\ud800-001", "谷")],
            )
            want = [sn2(directory, n, "ファイルが無い") for n in range(1, 10)]
            want += [("SN4", f"{SN4_HEAD}: JA/a-001（甲・乙）、JA/\\ud800-001（山・川）")]
            self.assertEqual(got.warnings, want)
            for _, text in got.warnings:
                text.encode("utf-8")  # 対になっていないサロゲートが残っていれば UnicodeEncodeError
        with self.subTest("c"):
            ja0 = [
                nf("JA/XX-001(山\udc00)"),
                nf("JA/XX-001(山)"),
                nf("JA/XX-002(谷\udc00)"),
                nf("JA/XX-002(谷\\udc00)"),
                nf("JA/XX-003(岳\ud800)"),
            ]
            tmp, directory = sota_files(self, {0: ja0}, ensure_ascii=True)
            got = self.assert_returns(match_summits.read_sota_names, tmp, 3)
            self.assertEqual(
                list(got.names.items()),
                [("JA/XX-001", ""), ("JA/XX-002", ""), ("JA/XX-003", "岳\ud800")],
            )
            want = [sn2(directory, n, "ファイルが無い") for n in range(1, 10)]
            want += [("SN4", f"{SN4_HEAD}: JA/XX-001（山\\udc00・山）、JA/XX-002（谷\\udc00・谷\\udc00）")]
            self.assertEqual(got.warnings, want)
            for _, text in got.warnings:
                text.encode("utf-8")
        with self.subTest("d"):
            tmp, directory = sota_files(self, {0: ["a", None, {"properties": []}]})
            got = self.assert_returns(match_summits.read_sota_names, tmp, 3)
            self.assertEqual(got.names, {})
            sn3_head = "SOTA 既存サミット GeoJSON の name を読めない Feature を飛ばした"
            want = [("SN3", f"{sn3_head}: {directory}/ja0_v3.geojson: 3 件")]
            want += [sn2(directory, n, "ファイルが無い") for n in range(1, 10)]
            self.assertEqual(got.warnings, want)
        with self.subTest("e"):
            bom = b"\xef\xbb\xbf"
            data = {"type": "FeatureCollection", "features": [nf("JA/XX-001(山岳名)")]}
            raw = json.dumps(data, ensure_ascii=False).encode("utf-8")
            tmp, directory = sota_files(self, {0: bom + raw, 1: bom + bom + raw})
            got = self.assert_returns(match_summits.read_sota_names, tmp, 3)
            self.assertEqual(got.names, {"JA/XX-001": "山岳名"})
            want = [sn2(directory, 1, "Unexpected UTF-8 BOM (decode using utf-8-sig): line 1 column 1 (char 0)")]
            want += [sn2(directory, n, "ファイルが無い") for n in range(2, 10)]
            self.assertEqual(got.warnings, want)

    def test_ut_match_summits_040(self):  # trace: UT-match_summits-040
        deep = '{"type":"FeatureCollection","features":' + "[" * 100000 + "]" * 100000 + "}"
        files = {
            0: [nf("JA/XX-001(山岳名)")],
            1: '{"type":"FeatureCollection","features":[{"a":NaN}]}',
            2: b"\xff\xfe\x00",
            3: "x",
            4: DIRECTORY,
            5: '{"type":"Feature"}',
            6: '{"type":"FeatureCollection"}',
            7: '{"type":"FeatureCollection","features":[]}',
            8: deep,
            9: '{"type":"FeatureCollection","features":[{"a":Infinity}]}',
        }
        tmp, directory = sota_files(self, files)
        got = self.assert_returns(match_summits.read_sota_names, tmp, 3)
        self.assertEqual(got.names, {"JA/XX-001": "山岳名"})
        self.assertEqual(
            got.warnings,
            [
                sn2(directory, 1, "NaN は JSON の数でない"),
                sn2(directory, 2, "UTF-8 として読めない"),
                sn2(directory, 3, "Expecting value: line 1 column 1 (char 0)"),
                sn2(directory, 4, "Is a directory"),
                sn2(directory, 5, "FeatureCollection でない"),
                sn2(directory, 6, "FeatureCollection でない"),
                sn2(directory, 8, "入れ子が深すぎる"),
                sn2(directory, 9, "Infinity は JSON の数でない"),
            ],
        )
        self.assertEqual(len(got.warnings), 8)


class DeriveAttributesTest(SameProcessTest):
    def derive(self, *args):
        return self.assert_returns(match_summits.derive_attributes, *args)

    def test_ut_match_summits_041(self):  # trace: UT-match_summits-041
        with self.subTest("a"):
            got = self.derive(*attribute_input()).peaks
            self.assertEqual(list(got), [K1, K2, K3, K4, K5, K6])
            want = {
                K1: match_summits.PeakAttrs(6, None, "add", "", "", "", RATIONALE_044_A),
                K2: match_summits.PeakAttrs(8, None, "add", "", "", "", RATIONALE_044_B),
                K3: match_summits.PeakAttrs(None, False, "no_change", "", "", "山J", ""),
                K4: match_summits.PeakAttrs(8, True, "band_change", "", "", "山B", RATIONALE_045_A),
                K5: match_summits.PeakAttrs(6, None, "review", "multiple_summits_in_az", GROUP_ID_K5, "", ""),
                K6: match_summits.PeakAttrs(4, False, "no_change", "", "", "", ""),
            }
            for key, attrs in want.items():
                with self.subTest(key=key):
                    self.assertEqual(got[key], attrs)
                    self.assertIs(got[key].is_band_change_candidate, attrs.is_band_change_candidate)
        with self.subTest("b"):
            got = self.derive(*attribute_input_b()).peaks
            self.assertEqual(list(got), [K1, K2])
            want = {
                K1: match_summits.PeakAttrs(4, True, "band_change", "", "", "", RATIONALE_041_B),
                K2: match_summits.PeakAttrs(6, None, "review", "multiple_summits_in_az", GROUP_ID_K2, "", ""),
            }
            for key, attrs in want.items():
                with self.subTest(key=key):
                    self.assertEqual(got[key], attrs)
                    self.assertIs(got[key].is_band_change_candidate, attrs.is_band_change_candidate)

    def test_ut_match_summits_042(self):  # trace: UT-match_summits-042
        with self.subTest("a"):
            args = attribute_input()
            got = self.derive(*args)
            s = {x.code: x for x in args[1]}
            self.assertEqual(
                list(got.summits),
                [
                    "JA/AB-010",
                    "JA/AB-002",
                    "JA/AB-020",
                    "JA/AB-003",
                    "JA/AB-030",
                    "JA/CD-001",
                    "JA/CD-002",
                    "JA/CD-003",
                    "JA/CD-004",
                ],
            )
            review5 = "multiple_summits_in_az"
            want = {
                "JA/AB-010": ("matched", None, "no_change", "", "", "山J", "", None, ""),
                "JA/AB-002": ("matched", 6, "band_change", "", "", "山B", "", None, ""),
                "JA/AB-020": ("ambiguous", 6, "review", review5, GROUP_ID_K5, "", "", None, ""),
                "JA/AB-003": ("ambiguous", 6, "review", review5, GROUP_ID_K5, "山三", "", None, ""),
                "JA/AB-030": ("matched", 4, "no_change", "", "", "", "", None, ""),
                "JA/CD-001": ("delete", 2, "delete", "", "", "", "JA/HS-A00", 1234.6, RATIONALE_045_C),
                "JA/CD-002": ("delete", None, "delete", "", "", "", "JA/AB-002", 0.0, RATIONALE_045_B),
                "JA/CD-003": ("delete", 2, "review", "ambiguous_parent", GROUP_ID_K5, "", "", 10.2, ""),
                "JA/CD-004": ("unmatched", 1, "review", "unmatched", "", "", "", None, ""),
            }
            for code, values in want.items():
                with self.subTest(code=code):
                    self.assertEqual(got.summits[code], match_summits.SummitAttrs(*values))
                    self.assertEqual(got.summits[code].dominant_peak_dist_m, values[7])
            group = match_summits.ReviewGroup(GROUP_ID_K5, K5, ("JA/AB-003", "JA/AB-020"), ("JA/CD-003",))
            self.assertEqual(got.groups, [group])
            self.assertEqual(got.null_points, match_summits.NullPoints((K3,), (s["JA/AB-010"], s["JA/CD-002"]), (K3,)))
        with self.subTest("b"):
            got = self.derive(*attribute_input_b())
            self.assertEqual(
                list(got.summits), ["JA/AB-001", "JA/AB-002", "JA/AB-003", "JA/CD-009", "JA/CD-003"]
            )
            review = "multiple_summits_in_az"
            parent = "ambiguous_parent"
            want = {
                "JA/AB-001": ("matched", 6, "band_change", "", "", "", "", None, ""),
                "JA/AB-002": ("ambiguous", 6, "review", review, GROUP_ID_K2, "", "", None, ""),
                "JA/AB-003": ("ambiguous", 6, "review", review, GROUP_ID_K2, "", "", None, ""),
                "JA/CD-009": ("delete", 2, "review", parent, GROUP_ID_K2, "", "", 20.0, ""),
                "JA/CD-003": ("delete", 2, "review", parent, GROUP_ID_K2, "", "", 30.0, ""),
            }
            for code, values in want.items():
                with self.subTest(code=code):
                    self.assertEqual(got.summits[code], match_summits.SummitAttrs(*values))
            # 保留した削除の候補は、サミットの順（009、003）でなく文字列の順
            group = match_summits.ReviewGroup(
                GROUP_ID_K2, K2, ("JA/AB-002", "JA/AB-003"), ("JA/CD-003", "JA/CD-009")
            )
            self.assertEqual(got.groups, [group])
            self.assertEqual(got.null_points, match_summits.NullPoints((), (), ()))

    def test_ut_match_summits_043(self):  # trace: UT-match_summits-043
        with self.subTest("a"):
            peaks = {
                K1: arow(2, "35.10", "138.10", "1000", "50", "true", "35.00", "138.00", "950"),
                K2: arow(3, "35.20", "138.20", "900", "60", "true", "35.10", "138.10", "850"),
            }
            s1 = match_summits.Summit("JA/ZZ-009", "n", "600", "35.10", "138.10", 2)
            s2 = match_summits.Summit("JA/ZZ-001", "n", "600", "35.11", "138.11", 3)
            s3 = match_summits.Summit("JA/AA-005", "n", "600", "35.20", "138.20", 4)
            s4 = match_summits.Summit("JA/AA-002", "n", "600", "35.21", "138.21", 5)
            activation = match_summits.ActivationMatch(
                {"JA/ZZ-009": K1, "JA/ZZ-001": K1, "JA/AA-005": K2, "JA/AA-002": K2},
                {K1: [s1, s2], K2: [s3, s4]},
                {K1: "ambiguous", K2: "ambiguous"},
                [],
            )
            deletion = match_summits.DeleteMatch({}, {}, {}, [])
            here = match_summits.Location(RH, "市")
            regions = match_summits.RegionMatch({("peak", K1): here, ("peak", K2): here}, [])
            got = self.derive(peaks, [s1, s2, s3, s4], activation, deletion, {}, regions, {})
            self.assertEqual([g.group_id for g in got.groups], ["az:JA/AA-002|JA/AA-005", "az:JA/ZZ-001|JA/ZZ-009"])
        with self.subTest("b"):
            empty_activation = match_summits.ActivationMatch({}, {}, {}, [])
            empty_deletion = match_summits.DeleteMatch({}, {}, {}, [])
            got = self.derive({}, [], empty_activation, empty_deletion, {}, match_summits.RegionMatch({}, []), {})
            self.assertEqual(got, match_summits.Attributes({}, {}, [], match_summits.NullPoints((), (), ())))

    def test_ut_match_summits_054(self):  # trace: UT-match_summits-054
        k1 = arow(2, "35.10", "138.10", "800.90", "50", "true", "35.00", "138.00", "700")
        k2 = arow(3, "35.20", "138.20", "149.99", "5", "false", "0.0", "0.0", "")
        s1 = match_summits.Summit("JA/AB-001", "n", "140", "35.11", "138.11", 3)
        s2 = match_summits.Summit("JA/AB-002", "n", "800", "35.21", "138.21", 4)
        activation = match_summits.ActivationMatch(
            {"JA/AB-001": K1, "JA/AB-002": K2},
            {K1: [s1], K2: [s2]},
            {K1: "matched", K2: "matched"},
            [],
        )
        deletion = match_summits.DeleteMatch({}, {}, {}, [])
        none_here = match_summits.Location(None, "")
        regions = match_summits.RegionMatch({("peak", K1): none_here, ("peak", K2): none_here}, [])
        got = self.derive({K1: k1, K2: k2}, [s1, s2], activation, deletion, {}, regions, {})
        self.assertEqual(got.peaks[K1], match_summits.PeakAttrs(4, False, "no_change", "", "", "", ""))
        self.assertEqual(got.peaks[K2], match_summits.PeakAttrs(None, False, "no_change", "", "", "", ""))
        self.assertIs(got.peaks[K1].is_band_change_candidate, False)
        self.assertIs(got.peaks[K2].is_band_change_candidate, False)
        self.assertEqual(
            got.summits["JA/AB-001"], match_summits.SummitAttrs("matched", None, "no_change", "", "", "", "", None, "")
        )
        self.assertEqual(
            got.summits["JA/AB-002"], match_summits.SummitAttrs("matched", 4, "no_change", "", "", "", "", None, "")
        )
        self.assertEqual(got.null_points, match_summits.NullPoints((K2,), (s1,), (K1, K2)))


class BuildRationaleTest(SameProcessTest):
    def test_ut_match_summits_044(self):  # trace: UT-match_summits-044
        peaks = attribute_input()[0]
        here = match_summits.Location(RH, "廿日市市")
        city = match_summits.Location(RH, "市")
        cases = (
            ("a", peaks[K1], here, 6, RATIONALE_044_A),
            ("b", peaks[K2], here, 8, RATIONALE_044_B),
            (
                "c",
                arow(1, "35.10", "138.20", "300", "12.5", "true", "35.0", "0", "10.5"),
                city,
                1,
                RATIONALE_044_CD,
            ),
            (
                "d",
                arow(1, "35.10", "138.20", "300", "12.5", "true", "0.0", "138.0", "10.5"),
                city,
                1,
                RATIONALE_044_CD,
            ),
            (
                "e",
                arow(1, "35.10", "138.20", "300", "", "false", "0.0", "0.0", ""),
                match_summits.Location(None, ""),
                1,
                "国土地理院標高タイルで解析\n35.10,138.20\n所在地： \n"
                "コル位置：未確定\nコル標高：未確定\nプロミネンス：未確定",
            ),
        )
        for label, peak, location, points, want in cases:
            with self.subTest(label):
                got = match_summits.build_rationale("add", peak, location, None, None, points, "")
                self.assertEqual(got, want)

    def test_ut_match_summits_045(self):  # trace: UT-match_summits-045
        args = attribute_input()
        peaks = args[0]
        ab002 = next(s for s in args[1] if s.code == "JA/AB-002")
        with self.subTest("a"):
            got = match_summits.build_rationale(
                "change", peaks[K4], match_summits.Location(RH, "廿日市市"), ab002, 6, 8, ""
            )
            self.assertEqual(got, RATIONALE_045_A)
        with self.subTest("b"):
            got = match_summits.build_rationale("delete", peaks[K4], None, None, None, None, "JA/AB-002")
            self.assertEqual(got, RATIONALE_045_B)
        with self.subTest("c"):
            got = match_summits.build_rationale("delete", peaks[K2], None, None, None, None, "")
            self.assertEqual(got, RATIONALE_045_C)


# --- 申請済みの判定（UT 7.5 046〜053・076。共通の準備「申請の入力」） ---

# LLD 7.5.4 の表の知らせる行の文（reason）
REASON_UNKNOWN_ID = "山岳 ID が SOTA サミットリストに無い"
REASON_AMBIGUOUS_REGION = "山岳 ID の地域コードが 2 つ以上のアソシエーションにあり、サミットを決められない"
REASON_UNMATCHED_ADD = "追加の位置がどのピークの AZ にも入らない"

ACTION_WORDS = {"add": "追加", "change": "変更", "delete": "削除"}

# DEC189 の申請 1 つの dict のキーの順（UT 050 (a)）
APPLICATION_KEYS = [
    "action",
    "summit_code",
    "lat",
    "lon",
    "new_alt_m",
    "new_points",
    "applicant",
    "applied_on",
    "years",
    "match",
]


def ap(
    action,
    summit_id=None,
    lat=None,
    lon=None,
    new_elev=None,
    applicant="X",
    applied_on="2026-10-01",
    years=(2026,),
    row=1,
):
    """UT 7.5「申請の入力」の関数 ap。"""
    return match_summits.Application(
        action,
        summit_id,
        lat,
        lon,
        new_elev,
        applicant,
        applied_on,
        years,
        (years[0], row),
        ACTION_WORDS[action],
        summit_id or "",
    )


PENDING_PEAK_VALUES = {
    K1: ("35.10000000", "138.10000000", "1000.60"),
    K2: ("35.20000000", "138.20000000", "1200.00"),
    K4: ("35.40", "138.40", "1300.50"),
    K5: ("35.50", "138.50", "1000.0"),
    K6: ("35.60", "138.60", "800.9"),
}


def pending_args(applications, notices=None, alt=None, summit_attrs=None, peak_values=None, index_keys=(K1, K2, K4)):
    """UT 7.5「申請の入力」の match_pending_applications の 7 つの引数。
    alt は {code: 新しい AltM}、summit_attrs は足すサミットの属性、
    peak_values は {画素: (緯度, 経度, 標高)} の差し替え。"""
    base = attribute_input()
    summits = list(base[1]) + [
        match_summits.Summit("JA/KC-027", "n", "700", "36.5", "139.5", 12),
        match_summits.Summit("JA/MM-200", "n", "700", "36.6", "139.6", 13),
    ]
    if alt:
        summits = [dataclasses.replace(s, alt_m=alt[s.code]) if s.code in alt else s for s in summits]
    by_code = {s.code: s for s in summits}
    values = PENDING_PEAK_VALUES | (peak_values or {})
    peaks = {pixel: mrow(n, *values[pixel]) for n, pixel in enumerate((K1, K2, K4, K5, K6), start=2)}
    summits_list = match_summits.SummitsList(
        datetime.date(2026, 10, 18),
        summits,
        4,
        frozenset({"JA/ZZ-777", "JA/KC-050", "JA/MM-900", "JA5/MM-100"}),
        {
            "AB": frozenset({"JA"}),
            "CD": frozenset({"JA"}),
            "KC": frozenset({"JA"}),
            "ZZ": frozenset({"JA"}),
            "MM": frozenset({"JA", "JA5"}),
        },
    )
    activation = match_summits.ActivationMatch(
        {"JA/AB-002": K4, "JA/AB-020": K5, "JA/AB-003": K5, "JA/AB-030": K6},
        {K4: [by_code["JA/AB-002"]], K5: [by_code["JA/AB-020"], by_code["JA/AB-003"]], K6: [by_code["JA/AB-030"]]},
        {K4: "matched", K5: "ambiguous", K6: "matched"},
        [],
    )
    deletion = match_summits.DeleteMatch(
        dict(base[3].summit_status) | {"JA/KC-027": "unmatched", "JA/MM-200": "unmatched"},
        base[3].dominant,
        base[3].peak_status,
        [by_code["JA/CD-004"], by_code["JA/KC-027"], by_code["JA/MM-200"]],
    )
    peak_attrs = {
        K1: match_summits.PeakAttrs(None, None, "add", "", "", "", ""),
        K2: match_summits.PeakAttrs(None, None, "add", "", "", "", ""),
        K4: match_summits.PeakAttrs(8, None, "band_change", "", "", "", ""),
        K5: match_summits.PeakAttrs(None, None, "review", "", "", "", ""),
        K6: match_summits.PeakAttrs(4, None, "no_change", "", "", "", ""),
    }

    def sattrs(status, category):
        return match_summits.SummitAttrs(status, None, category, "", "", "", "", None, "")

    summit_attr_map = {
        "JA/AB-002": sattrs("matched", "band_change"),
        "JA/AB-030": sattrs("matched", "no_change"),
        "JA/AB-020": sattrs("ambiguous", "review"),
        "JA/CD-001": sattrs("delete", "delete"),
        "JA/CD-004": sattrs("unmatched", "review"),
        "JA/KC-027": sattrs("unmatched", "review"),
        "JA/MM-200": sattrs("unmatched", "review"),
    } | (summit_attrs or {})
    attrs = match_summits.Attributes(peak_attrs, summit_attr_map, [], match_summits.NullPoints((), (), ()))
    updatelist = match_summits.UpdateList(
        "f.xhtml",
        applications,
        [match_summits.YearUpdate(2026, "2026-10-14"), match_summits.YearUpdate(2025, "")],
        [] if notices is None else notices,
        0,
    )
    zones = (AZ_1, AZ_2, AZ_3)
    index = sindex(*zip(index_keys, zones, strict=True))
    return updatelist, summits_list, peaks, activation, deletion, index, attrs


class MatchPendingApplicationsTest(SameProcessTest):
    def pend(self, applications, **kwargs):
        return self.assert_returns(match_summits.match_pending_applications, *pending_args(applications, **kwargs))

    def test_ut_match_summits_046(self):  # trace: UT-match_summits-046
        with self.subTest("a"):
            apps = [
                ap("delete", "JA/AB-002", row=1),
                ap("delete", "JA/ZZ-777", row=2),
                ap("delete", "JA5/KC-027", row=3),
                ap("delete", "JA5/MM-001", row=4),
                ap("delete", "JA6/KC-050", row=5),
                ap("delete", "JA/XX-999", row=6),
                ap("delete", "JA/MM-900", row=7),
                ap("delete", "JA5/MM-200", row=8),
            ]
            got = self.pend(apps)
            self.assertEqual(list(got.rows), [("peak", K4), ("summit", "JA/KC-027")])
            self.assertEqual([a["summit_code"] for a in got.rows[("peak", K4)].applications], ["JA/AB-002"])
            kc = got.rows[("summit", "JA/KC-027")]
            self.assertEqual([a["summit_code"] for a in kc.applications], ["JA/KC-027"])
            self.assertEqual([a["match"] for a in kc.applications], ["held"])
            self.assertEqual(kc.match, "")
            for row in got.rows.values():
                for a in row.applications:
                    self.assertNotEqual(a["summit_code"], "JA5/KC-027")
            self.assertEqual(
                got.notices,
                [
                    match_summits.Notice(
                        "ambiguous_region",
                        REASON_AMBIGUOUS_REGION,
                        2026,
                        4,
                        "削除",
                        "JA5/MM-001",
                        "X",
                        "2026-10-01",
                        "JA5/MM-001",
                    ),
                    match_summits.Notice(
                        "unknown_id", REASON_UNKNOWN_ID, 2026, 6, "削除", "JA/XX-999", "X", "2026-10-01", "JA/XX-999"
                    ),
                    match_summits.Notice(
                        "ambiguous_region",
                        REASON_AMBIGUOUS_REGION,
                        2026,
                        8,
                        "削除",
                        "JA5/MM-200",
                        "X",
                        "2026-10-01",
                        "JA5/MM-200",
                    ),
                ],
            )
        with self.subTest("b"):
            args = list(
                pending_args(
                    [
                        ap("delete", "JA/KC-027", row=1),
                        ap("delete", "JA/MM-200", row=2),
                        ap("delete", "JA/AB-002", row=3),
                    ]
                )
            )
            summits = args[1].summits
            swapped = summits[:-2] + [summits[-1], summits[-2]]
            self.assertEqual([s.code for s in swapped[-2:]], ["JA/MM-200", "JA/KC-027"])
            args[1] = dataclasses.replace(args[1], summits=swapped)
            got = self.assert_returns(match_summits.match_pending_applications, *args)
            self.assertEqual(list(got.rows), [("peak", K4), ("summit", "JA/MM-200"), ("summit", "JA/KC-027")])
            self.assertEqual(got.notices, [])

    def test_ut_match_summits_047(self):  # trace: UT-match_summits-047
        for name, new_elev in (("a", "0150"), ("b", "1300.99"), ("e", "1500")):
            with self.subTest(name):
                got = self.pend([ap("change", "JA/AB-002", new_elev=new_elev)])
                (a,) = got.rows[("peak", K4)].applications
                want = {
                    "a": (1, JN("150"), "different"),
                    "b": (8, JN("1300.99"), "same"),
                    "e": (10, JN("1500"), "different"),
                }[name]
                self.assertEqual((a["new_points"], a["new_alt_m"], a["match"]), want)
        for name, new_elev in (("c", "950"), ("d", "149.99")):
            with self.subTest(name):
                got = self.pend([ap("change", "JA/AB-002", new_elev=new_elev)])
                self.assertEqual(got.rows, {})
                self.assertEqual(got.notices, [])
        with self.subTest("f"):
            got = self.pend([ap("change", "JA/CD-004", new_elev="1300")], alt={"JA/CD-004": "140"})
            self.assertEqual(got.rows, {})
            self.assertEqual(got.notices, [])

    def test_ut_match_summits_048(self):  # trace: UT-match_summits-048
        cd003 = {"JA/CD-003": match_summits.SummitAttrs("delete", None, "review", "", "", "", "", None, "")}

        def pair(code):
            return [ap("delete", code, row=1), ap("change", code, new_elev="2000", row=2)]

        def matches(row):
            return {a["action"]: a["match"] for a in row.applications}

        with self.subTest("a"):
            got = self.pend(pair("JA/CD-001"))
            self.assertEqual(list(got.rows), [("summit", "JA/CD-001")])
            row = got.rows[("summit", "JA/CD-001")]
            self.assertEqual([a["action"] for a in row.applications], ["change", "delete"])
            self.assertEqual(matches(row), {"delete": "same", "change": "different"})
            self.assertEqual(row.match, "same")
        with self.subTest("b"):
            got = self.pend([ap("delete", "JA/AB-002", row=1), ap("change", "JA/AB-002", new_elev="1300", row=2)])
            self.assertEqual(list(got.rows), [("peak", K4)])
            row = got.rows[("peak", K4)]
            self.assertEqual([a["action"] for a in row.applications], ["change", "delete"])
            self.assertEqual(matches(row), {"delete": "different", "change": "same"})
            self.assertEqual(row.match, "same")
        for name, code in (("c", "JA/AB-030"), ("d", "JA/AB-020")):
            with self.subTest(name):
                got = self.pend(pair(code))
                self.assertEqual(got.rows, {})
                self.assertEqual(got.notices, [])
        with self.subTest("e"):
            got = self.pend(pair("JA/CD-004"))
            self.assertEqual(list(got.rows), [("summit", "JA/CD-004")])
            row = got.rows[("summit", "JA/CD-004")]
            self.assertEqual(matches(row), {"delete": "held", "change": "held"})
            self.assertEqual(len(row.applications), 2)
            self.assertEqual(row.match, "")
        with self.subTest("f"):
            got = self.pend(pair("JA/CD-003"), summit_attrs=cd003)
            self.assertEqual(got.rows, {})
            self.assertEqual(got.notices, [])

    def test_ut_match_summits_049(self):  # trace: UT-match_summits-049
        swapped = {K1: PENDING_PEAK_VALUES[K1][:2] + ("1200.00",), K2: PENDING_PEAK_VALUES[K2][:2] + ("1000.60",)}
        same_elev = {K2: PENDING_PEAK_VALUES[K2][:2] + ("1000.60",)}
        k2_low_lon = {K2: ("35.10000000", "138.00000000", "1000.60")}
        with self.subTest("a"):
            got = self.pend([ap("add", lat="35.05", lon="138.05")])
            self.assertEqual(list(got.rows), [("peak", K1)])
            row = got.rows[("peak", K1)]
            (a,) = row.applications
            self.assertEqual(a["match"], "same")
            self.assertEqual(row.match, "same")
        with self.subTest("b"):
            got = self.pend([ap("add", lat="35.15", lon="138.15")])
            self.assertEqual(list(got.rows), [("peak", K2)])
        with self.subTest("b swapped"):
            got = self.pend([ap("add", lat="35.15", lon="138.15")], peak_values=swapped)
            self.assertEqual(list(got.rows), [("peak", K1)])
        with self.subTest("c"):
            got = self.pend([ap("add", lat="36.10", lon="139.10")])
            self.assertEqual(got.rows, {})
            self.assertEqual(got.notices, [])
        with self.subTest("d"):
            got = self.pend([ap("add", lat="40.0", lon="140.0")])
            self.assertEqual(got.rows, {})
            self.assertEqual(
                got.notices,
                [
                    match_summits.Notice(
                        "unmatched_add", REASON_UNMATCHED_ADD, 2026, 1, "追加", "", "X", "2026-10-01", "40.0,140.0"
                    )
                ],
            )
        with self.subTest("e"):
            got = self.pend([ap("add", lat="35.25", lon="138.25")], index_keys=(K1, K5, K4))
            self.assertEqual(got.rows, {})
            self.assertEqual(got.notices, [])
        with self.subTest("f"):
            got = self.pend([ap("add", lat="35.15", lon="138.15")], peak_values=same_elev)
            self.assertEqual(list(got.rows), [("peak", K2)])
        with self.subTest("g"):
            got = self.pend([ap("add", lat="35.15", lon="138.15")], peak_values=k2_low_lon)
            self.assertEqual(list(got.rows), [("peak", K2)])
        with self.subTest("h"):
            # AZ_2 を matched の K4 の AZ にする。K4 の方が高いが、add でないので候補にしない
            got = self.pend([ap("add", lat="35.15", lon="138.15")], index_keys=(K1, K4, K2))
            self.assertEqual(list(got.rows), [("peak", K1)])

    def test_ut_match_summits_050(self):  # trace: UT-match_summits-050
        def ordered(got, key):
            return got.rows[key].applications

        with self.subTest("a"):
            got = self.pend(
                [
                    ap("delete", "JA/CD-001", applicant="F", row=2),
                    ap("change", "JA/CD-001", new_elev="2000", applicant="G", row=3),
                    ap("change", "JA/CD-001", new_elev="1800", applicant="G", row=4),
                ]
            )
            applications = ordered(got, ("summit", "JA/CD-001"))
            self.assertEqual(
                [(a["action"], a["new_alt_m"]) for a in applications],
                [("change", JN("2000")), ("change", JN("1800")), ("delete", None)],
            )
            for a in applications:
                self.assertEqual(list(a), APPLICATION_KEYS)
        with self.subTest("b"):
            got = self.pend(
                [
                    ap("add", lat="+35.050", lon="0138.050", applicant="B", applied_on="2026-10-02"),
                    ap("add", lat="35.15", lon="138.15", applicant="A", applied_on="2026-10-02", row=2),
                ]
            )
            (k1,) = ordered(got, ("peak", K1))
            self.assertEqual(
                (k1["lat"], k1["lon"], k1["summit_code"], k1["new_alt_m"], k1["new_points"]),
                (JN("35.050"), JN("138.050"), "", None, None),
            )
            (k2,) = ordered(got, ("peak", K2))
            self.assertEqual(k2["lat"], JN("35.15"))
        with self.subTest("c"):
            got = self.pend(
                [
                    ap("change", "JA/AB-002", new_elev="0150", applied_on="2026-09-02", years=(2026, 2025), row=1),
                    ap("delete", "JA/AB-002", applied_on="2026-09-01", row=2),
                    ap("change", "JA/AB-002", new_elev="1300", applied_on="2026-09-01", row=3),
                ]
            )
            row = got.rows[("peak", K4)]
            applications = row.applications
            self.assertEqual(
                [(a["applied_on"], a["action"], a["new_alt_m"]) for a in applications],
                [
                    ("2026-09-01", "change", JN("1300")),
                    ("2026-09-01", "delete", None),
                    ("2026-09-02", "change", JN("150")),
                ],
            )
            self.assertEqual(applications[2]["years"], [2026, 2025])
            self.assertEqual([a["match"] for a in applications], ["same", "different", "different"])
            self.assertEqual(row.match, "same")
        for name, first, second, want in (
            ("d", ("35.07", "138.05", "A"), ("35.05", "138.07", "B"), [("35.05", "138.07"), ("35.07", "138.05")]),
            ("e", ("35.05", "138.07", "A"), ("35.05", "138.05", "B"), [("35.05", "138.05"), ("35.05", "138.07")]),
            ("f", ("35.05", "138.05", "B"), ("35.050", "138.050", "A"), [("35.050", "138.050"), ("35.05", "138.05")]),
        ):
            with self.subTest(name):
                got = self.pend(
                    [
                        ap("add", lat=first[0], lon=first[1], applicant=first[2], row=2),
                        ap("add", lat=second[0], lon=second[1], applicant=second[2], row=3),
                    ]
                )
                got_pairs = [(a["lat"], a["lon"]) for a in ordered(got, ("peak", K1))]
                self.assertEqual(got_pairs, [(JN(la), JN(lo)) for la, lo in want])
        with self.subTest("g"):
            got = self.pend(
                [
                    ap(
                        "change",
                        "JA/AB-002",
                        new_elev="1300",
                        applicant="W",
                        applied_on="2026-09-01",
                        years=(2025, 2026),
                    ),
                    ap("delete", "JA/AB-002", applicant="V", applied_on="2026-09-02"),
                ]
            )
            row = got.rows[("peak", K4)]
            self.assertIsInstance(row.applications, tuple)
            self.assertEqual(
                row.applications,
                (
                    {
                        "action": "change",
                        "summit_code": "JA/AB-002",
                        "lat": None,
                        "lon": None,
                        "new_alt_m": JN("1300"),
                        "new_points": 8,
                        "applicant": "W",
                        "applied_on": "2026-09-01",
                        "years": [2026, 2025],
                        "match": "same",
                    },
                    {
                        "action": "delete",
                        "summit_code": "JA/AB-002",
                        "lat": None,
                        "lon": None,
                        "new_alt_m": None,
                        "new_points": None,
                        "applicant": "V",
                        "applied_on": "2026-09-02",
                        "years": [2026],
                        "match": "different",
                    },
                ),
            )
            self.assertEqual(row.match, "same")
            self.assertEqual(row.note, "変更 2026-09-01（2026・2025年の表）／削除 2026-09-02（2026年の表）")
        with self.subTest("h"):
            got = [match_summits._json_number_text(text) for text in ("0.5", "-035.1")]
            self.assertEqual(got, ["0.5", "-35.1"])

    def test_ut_match_summits_051(self):  # trace: UT-match_summits-051
        def read_notice(kind, year, row):
            return match_summits.Notice(kind, "r", year, row, "追加", "県", "A", "2026-01-01", "v")

        read_notices = [
            read_notice("unreadable_row", 2025, 2),
            read_notice("unreadable_update", 2025, None),
            read_notice("unreadable_row", 2026, 16),
        ]
        got = self.pend(
            [
                # 2 つの年の表に出る申請。最初に出た表は 2026 年
                ap("delete", "JA/XX-999", row=20, years=(2026, 2025)),
                ap("delete", "JA5/MM-001", row=17),
                ap("add", lat="40.0", lon="140.0", row=4),
            ],
            notices=read_notices,
        )
        self.assertEqual(
            [(n.year, n.row, n.kind) for n in got.notices],
            [
                (2026, 4, "unmatched_add"),
                (2026, 16, "unreadable_row"),
                (2026, 17, "ambiguous_region"),
                (2026, 20, "unknown_id"),
                (2025, None, "unreadable_update"),
                (2025, 2, "unreadable_row"),
            ],
        )

    def test_ut_match_summits_052(self):  # trace: UT-match_summits-052
        notice = match_summits.Notice("unreadable_update", "r", 2026, None, "", "", "", "", "")
        got = self.pend([], notices=[notice])
        self.assertIsInstance(got.rows, dict)
        self.assertEqual(got.rows, {})
        self.assertEqual(got.notices, [notice])
        self.assertEqual(got.taken, 0)

    def test_ut_match_summits_076(self):  # trace: UT-match_summits-076
        with self.subTest("a"):
            got = self.pend(
                [
                    ap("add", lat="35.05", lon="138.05", row=1),
                    ap("add", lat="40.0", lon="140.0", row=2),
                    ap("add", lat="36.10", lon="139.10", row=3),
                    ap("change", "JA/AB-002", new_elev="1300.99", row=4),
                    ap("change", "JA/AB-002", new_elev="950", row=5),
                    ap("change", "JA/AB-002", new_elev="149.99", row=6),
                    ap("delete", "JA/ZZ-777", row=7),
                    ap("delete", "JA/XX-999", row=8),
                    ap("delete", "JA5/MM-001", row=9),
                    ap("delete", "JA/CD-001", row=10),
                    ap("delete", "JA/AB-030", row=11),
                    ap("delete", "JA5/KC-027", row=12),
                ]
            )
            self.assertEqual(got.taken, 7)
            self.assertEqual(
                [(n.kind, n.row) for n in got.notices],
                [("unmatched_add", 2), ("unknown_id", 8), ("ambiguous_region", 9)],
            )
        with self.subTest("b"):
            got = self.pend([ap("delete", "JA/CD-001", years=(2026, 2025))])
            self.assertEqual(got.taken, 1)
        with self.subTest("c"):
            got = self.pend([])
            self.assertEqual(got.taken, 0)


class BuildPendingNoteTest(SameProcessTest):
    def test_ut_match_summits_053(self):  # trace: UT-match_summits-053
        change = {"action": "change", "applicant": "JK1VUZ", "applied_on": "2026-01-02", "years": [2026]}
        delete = {"action": "delete", "applicant": "JA1ABC", "applied_on": "2026-03-05", "years": [2026]}
        add = {"action": "add", "applicant": "7M3XYZ", "applied_on": "2026-10-19", "years": [2026, 2025]}
        with self.subTest("a"):
            self.assertEqual(match_summits.build_pending_note([]), "")
        with self.subTest("b"):
            self.assertEqual(match_summits.build_pending_note([change]), "変更 2026-01-02（2026年の表）")
        with self.subTest("c"):
            self.assertEqual(
                match_summits.build_pending_note([change, delete]),
                "変更 2026-01-02（2026年の表）／削除 2026-03-05（2026年の表）",
            )
        with self.subTest("d"):
            self.assertEqual(match_summits.build_pending_note([add]), "追加 2026-10-19（2026・2025年の表）")


# --- 組み立て: metadata（UT 7.5 055〜057） ---

# UT 7.5「組み立ての入力（metadata）」。(階層, ファイル名, mtime)。ファイルは空
TILE_FILES = (
    ("1", "a.png", 1700000000),
    ("2", "b.png", 1760000000.7),
    ("2", "c.PNG", 1790000000),
    ("2", "d.txt", 1795000000),
)
META_NOTICE1 = match_summits.Notice(
    "unreadable_row", "追加の位置が 緯度,経度 の形で読めない", 2026, 3, "追加", "東京都", "A", "2026-01-01", "abc"
)
META_NOTICE2 = match_summits.Notice("unreadable_update", "Update の日付が読めない", 2025, None, "", "", "", "", "")
META_NOTICE_KEYS = ["kind", "reason", "year", "row", "action", "target", "applicant", "applied_on", "value"]
META_ITEM_KEYS = [
    "summitslist_date",
    "generated_at",
    "updatelist_file",
    "updatelist_update",
    "updatelist_notices",
    "gsi_tile_latest_date",
    "attribution",
    "source_url",
    "license_url",
    "software_version",
]
META_NOW = datetime.datetime(2026, 11, 3, 9, 5, 7, 987654, tzinfo=datetime.timezone(datetime.timedelta(hours=9)))


def meta_updatelist(updates=None, notices=None):
    """UT 7.5 の metadata の入力の updatelist。updates・notices を替えられる。"""
    if updates is None:
        updates = [match_summits.YearUpdate(2026, "2026-10-14"), match_summits.YearUpdate(2025, "")]
    if notices is None:
        notices = []
    return match_summits.UpdateList("sota_updatelist_2026.xhtml", [], updates, notices, 0)


def place_tiles(tmp, names=None):
    """<tmp>/tiles の下にタイルのファイルを mtime を決めて置く（names があればその名前だけ）。"""
    os.makedirs(os.path.join(tmp, "tiles"), exist_ok=True)
    for directory, name, mtime in TILE_FILES:
        if names is not None and name not in names:
            continue
        folder = os.path.join(tmp, "tiles", "15", directory)
        os.makedirs(folder, exist_ok=True)
        path = write_file(os.path.join(folder, name), b"")
        os.utime(path, (mtime, mtime))


@contextlib.contextmanager
def fake_mtimes(table):
    """os.stat を本物を呼び、名前が table にあるファイルだけ st_mtime を替えた結果を返す関数にする（UT 056）。"""
    real_stat = os.stat

    def stat(path, *args, **kwargs):
        result = real_stat(path, *args, **kwargs)
        name = os.path.basename(path) if isinstance(path, str) else None
        if name in table:
            return types.SimpleNamespace(st_mtime=table[name])
        return result

    with mock.patch("match_summits.os.stat", stat):
        yield


def run_git(test, cwd, *args, env=None):
    """UT 7.5 の git の呼び出し（identity の -c を付け、UT 1.2「待ちの上限」の形で起動して終了コード 0 を確かめる）。"""
    argv = ["git", "-c", "user.name=u", "-c", "user.email=u@example.com", *args]
    proc = subprocess.Popen(
        argv,
        cwd=cwd,
        env=env,
        stdin=subprocess.DEVNULL,
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        process_group=0,
    )
    test.addCleanup(reap, proc)
    out, err = communicate_limited(test, proc, time.monotonic() + CHILD_LIMIT)
    if proc.returncode != 0:
        test.fail(f"git {' '.join(args)} が終了コード {proc.returncode}: {err}")
    return out


def place_repo(test, tmp):
    """<tmp>/repo にタグ付きの commit 1 つのリポジトリを作る。"""
    repo = os.path.join(tmp, "repo")
    os.mkdir(repo)
    run_git(test, repo, "init")
    write_file(os.path.join(repo, "f"), "x\n")
    run_git(test, repo, "add", "f")
    run_git(test, repo, "commit", "-m", "m")
    run_git(test, repo, "tag", "-a", "v0.1.0", "-m", "v0.1.0")
    return repo


class MetadataTest(SameProcessTest):
    def setUp(self):
        super().setUp()
        self.tmp = make_tmp(self)
        env = {
            "GIT_CONFIG_GLOBAL": os.devnull,
            "GIT_CONFIG_NOSYSTEM": "1",
            "GIT_CEILING_DIRECTORIES": os.path.dirname(self.tmp),
            "LC_ALL": "C",
        }
        patcher = mock.patch.dict(os.environ, env)
        patcher.start()
        self.addCleanup(patcher.stop)

    def build(self, tiles=None, repo=None, updatelist=None, notices=None, now=META_NOW):
        """build_metadata を UT の入力で呼ぶ（既定は UT-055 (a)）。"""
        tiles = os.path.join(self.tmp, "tiles") if tiles is None else tiles
        repo = os.path.join(self.tmp, "repo") if repo is None else repo
        updatelist = meta_updatelist() if updatelist is None else updatelist
        notices = [META_NOTICE1, META_NOTICE2] if notices is None else notices
        return self.assert_returns(
            match_summits.build_metadata, datetime.date(2026, 10, 18), tiles, repo, updatelist, notices, now
        )

    def fresh(self, tiles=True, repo=True):
        """新しい <tmp> にタイルとリポジトリを置く。"""
        self.setUp()
        if tiles:
            place_tiles(self.tmp)
        if repo:
            place_repo(self, self.tmp)

    def test_ut_match_summits_055(self):  # trace: UT-match_summits-055
        self.fresh()
        with self.subTest("a"):
            got = self.build()
            self.assertIsInstance(got, match_summits.Metadata)
            self.assertEqual(list(got.items), META_ITEM_KEYS)
            self.assertEqual(
                list(got.items.items()),
                [
                    ("summitslist_date", "2026-10-18"),
                    ("generated_at", "2026-11-03T00:05:07Z"),
                    ("updatelist_file", "sota_updatelist_2026.xhtml"),
                    ("updatelist_update", "2026-10-14"),
                    (
                        "updatelist_notices",
                        [
                            {
                                "kind": "unreadable_row",
                                "reason": "追加の位置が 緯度,経度 の形で読めない",
                                "year": 2026,
                                "row": 3,
                                "action": "追加",
                                "target": "東京都",
                                "applicant": "A",
                                "applied_on": "2026-01-01",
                                "value": "abc",
                            },
                            {
                                "kind": "unreadable_update",
                                "reason": "Update の日付が読めない",
                                "year": 2025,
                                "row": None,
                                "action": "",
                                "target": "",
                                "applicant": "",
                                "applied_on": "",
                                "value": "",
                            },
                        ],
                    ),
                    ("gsi_tile_latest_date", "2025-10-09T08:53:20Z"),
                    ("attribution", "地理院タイル（標高タイル）を加工して作成。出典: 国土地理院"),
                    ("source_url", "https://maps.gsi.go.jp/development/ichiran.html"),
                    ("license_url", "https://www.gsi.go.jp/kikakuchousei/kikakuchousei40182.html"),
                    ("software_version", "v0.1.0"),
                ],
            )
            self.assertIsInstance(got.items["updatelist_update"], str)
            self.assertEqual([list(d) for d in got.items["updatelist_notices"]], [META_NOTICE_KEYS] * 2)
            self.assertIs(got.items["updatelist_notices"][1]["row"], None)
            self.assertEqual(got.warnings, [])
        with self.subTest("b"):
            now = datetime.datetime(2026, 11, 3, 0, 5, 7, tzinfo=datetime.UTC)
            self.assertEqual(self.build(now=now).items["generated_at"], "2026-11-03T00:05:07Z")
        with self.subTest("c"):
            got = self.build(updatelist=meta_updatelist(notices=[META_NOTICE1]), notices=[])
            self.assertEqual(got.items["updatelist_notices"], [])
        with self.subTest("d"):
            updates = [
                match_summits.YearUpdate(2026, ""),
                match_summits.YearUpdate(2025, "2025-12-01"),
                match_summits.YearUpdate(2024, "2026-01-10"),
                match_summits.YearUpdate(2023, "2025-06-01"),
            ]
            got = self.build(updatelist=meta_updatelist(updates=updates))
            self.assertEqual(got.items["updatelist_update"], "2026-01-10")
        with self.subTest("e"):
            updates = [match_summits.YearUpdate(2026, ""), match_summits.YearUpdate(2025, "")]
            self.assertEqual(self.build(updatelist=meta_updatelist(updates=updates)).items["updatelist_update"], "")
        with self.subTest("f"):
            self.assertEqual(self.build(updatelist=meta_updatelist(updates=[])).items["updatelist_update"], "")

    def test_ut_match_summits_056(self):  # trace: UT-match_summits-056
        latest = match_summits._tile_latest_date
        with self.subTest("a"):
            self.fresh(repo=False)
            self.assertEqual(latest(os.path.join(self.tmp, "tiles")), ("2025-10-09T08:53:20Z", None))
        with self.subTest("b"):
            self.fresh(repo=False)
            os.remove(os.path.join(self.tmp, "tiles", "15", "2", "b.png"))
            self.assertEqual(latest(os.path.join(self.tmp, "tiles")), ("2023-11-14T22:13:20Z", None))
        with self.subTest("c"):
            self.setUp()
            place_tiles(self.tmp, names=("c.PNG", "d.txt"))
            self.assertEqual(latest(os.path.join(self.tmp, "tiles")), ("", "PNG が 1 枚も無い"))
        with self.subTest("d"):
            self.setUp()
            os.mkdir(os.path.join(self.tmp, "tiles"))
            self.assertEqual(latest(os.path.join(self.tmp, "tiles")), ("", "PNG が 1 枚も無い"))
        with self.subTest("e"):
            self.setUp()
            none = os.path.join(self.tmp, "none")
            self.assertEqual(
                latest(none), ("", f"ディレクトリをたどれない: {none}: {os.strerror(errno.ENOENT)}")
            )
        with self.subTest("f"):
            self.setUp()
            place_tiles(self.tmp, names=("c.PNG", "d.txt"))
            place_repo(self, self.tmp)
            got = self.build(tiles=os.path.join(self.tmp, "tiles"))
            self.assertEqual(got.items["gsi_tile_latest_date"], "")
            self.assertEqual(
                got.warnings,
                [("MT2", "gsi_tile_latest_date を求められない: PNG が 1 枚も無い。空文字を書く")],
            )
            none = os.path.join(self.tmp, "none")
            got = self.build(tiles=none)
            self.assertEqual(got.items["gsi_tile_latest_date"], "")
            self.assertEqual(
                got.warnings,
                [
                    (
                        "MT2",
                        "gsi_tile_latest_date を求められない: "
                        f"ディレクトリをたどれない: {none}: {os.strerror(errno.ENOENT)}。空文字を書く",
                    )
                ],
            )
        with self.subTest("g"):
            if os.geteuid() == 0:
                self.skipTest("root は権限の拒否を受けない")
            self.fresh(repo=False)
            locked = os.path.join(self.tmp, "tiles", "15", "3")
            os.mkdir(locked)
            os.chmod(locked, 0)
            self.addCleanup(os.chmod, locked, 0o755)
            self.assertEqual(
                latest(os.path.join(self.tmp, "tiles")),
                ("", f"ディレクトリをたどれない: {locked}: {os.strerror(errno.EACCES)}"),
            )
        with self.subTest("h"):
            if os.geteuid() == 0:
                self.skipTest("root は権限の拒否を受けない")
            if sys.getfilesystemencoding() != "utf-8":
                self.skipTest("ファイルシステムの符号化が UTF-8 でない")
            self.setUp()
            place_tiles(self.tmp)
            place_repo(self, self.tmp)
            locked = os.fsencode(os.path.join(self.tmp, "tiles", "15")) + b"/\xff"
            try:
                os.mkdir(locked)
            except OSError:
                self.skipTest("ファイルシステムがこの名前を拒む")
            os.chmod(locked, 0)
            self.addCleanup(os.chmod, locked, 0o755)
            e = os.strerror(errno.EACCES)
            path = f"{self.tmp}/tiles/15/\udcff"
            self.assertEqual(
                latest(os.path.join(self.tmp, "tiles")),
                ("", f"ディレクトリをたどれない: {path}: {e}"),
            )
            got = self.build()
            self.assertEqual(got.items["gsi_tile_latest_date"], "")
            self.assertEqual(
                got.warnings,
                [
                    (
                        "MT2",
                        "gsi_tile_latest_date を求められない: "
                        f"ディレクトリをたどれない: {self.tmp}/tiles/15/\\udcff: {e}。空文字を書く",
                    )
                ],
            )
        with self.subTest("i"):
            if os.geteuid() == 0:
                self.skipTest("root は権限の拒否を受けない")
            self.fresh(repo=False)
            for name in ("3", "4"):
                locked = os.path.join(self.tmp, "tiles", "15", name)
                os.mkdir(locked)
                os.chmod(locked, 0)
                self.addCleanup(os.chmod, locked, 0o755)
            first = os.path.join(self.tmp, "tiles", "15", "3")
            self.assertEqual(
                latest(os.path.join(self.tmp, "tiles")),
                ("", f"ディレクトリをたどれない: {first}: {os.strerror(errno.EACCES)}"),
            )
        with self.subTest("j"):
            self.fresh(repo=False)
            tiles = os.path.join(self.tmp, "tiles")

            def walk_errors(top, onerror=None):
                names = ["4", "3"]
                yield tiles, names, []
                for name in names:
                    onerror(OSError(errno.EACCES, "Permission denied", f"{tiles}/{name}"))

            with mock.patch("match_summits.os.walk", walk_errors):
                got = latest(tiles)
            self.assertEqual(got, ("", f"ディレクトリをたどれない: {tiles}/3: Permission denied"))
        for label, table, name in (
            ("k", {"b.png": 253402300800.0}, ("2", "b.png")),
            ("l", {"b.png": 1e17}, ("2", "b.png")),
            ("m", {"b.png": 1e19}, ("2", "b.png")),
            ("o", {"a.png": 1e17, "b.png": 1e17}, ("1", "a.png")),
        ):
            with self.subTest(label):
                self.fresh(repo=False)
                path = os.path.join(self.tmp, "tiles", "15", *name)
                with fake_mtimes(table):
                    got = latest(os.path.join(self.tmp, "tiles"))
                self.assertEqual(got, ("", f"更新時刻を日付にできない: {path}"))
        with self.subTest("n"):
            self.fresh(repo=False)
            with fake_mtimes({"b.png": 253402300799.0}):
                got = latest(os.path.join(self.tmp, "tiles"))
            self.assertEqual(got, ("9999-12-31T23:59:59Z", None))
        with self.subTest("p"):
            self.fresh()
            path = os.path.join(self.tmp, "tiles", "15", "2", "b.png")
            with fake_mtimes({"b.png": 1e17}):
                got = self.build()
            self.assertEqual(got.items["gsi_tile_latest_date"], "")
            self.assertEqual(
                got.warnings,
                [("MT2", f"gsi_tile_latest_date を求められない: 更新時刻を日付にできない: {path}。空文字を書く")],
            )
        with self.subTest("q"):
            self.fresh(repo=False)
            tiles = os.path.join(self.tmp, "tiles")

            def walk_files(top, onerror=None):
                yield tiles, [], ["b.png", "a.png"]

            with mock.patch("match_summits.os.walk", walk_files):
                got = latest(tiles)
            self.assertEqual(got, ("", f"ディレクトリをたどれない: {tiles}/a.png: {os.strerror(errno.ENOENT)}"))
        with self.subTest("r"):
            self.fresh(repo=False)
            with fake_mtimes({"a.png": -62135596801.0}):
                got = latest(os.path.join(self.tmp, "tiles"))
            self.assertEqual(got, ("2025-10-09T08:53:20Z", None))

    def test_ut_match_summits_057(self):  # trace: UT-match_summits-057
        place_tiles(self.tmp)
        repo = place_repo(self, self.tmp)
        version = match_summits._software_version
        with self.subTest("a"):
            self.assertEqual(version(repo), ("v0.1.0", None))
        with self.subTest("b"):
            write_file(os.path.join(repo, "f"), "yy\n")
            run_git(self, repo, "add", "f")
            run_git(self, repo, "commit", "-m", "m2")
            value, reason = version(repo)
            self.assertIsNone(reason)
            self.assertRegex(value, r"v0\.1\.0-1-g[0-9a-f]{7,}")
            self.assertIsNotNone(re.fullmatch(r"v0\.1\.0-1-g[0-9a-f]{7,}", value), value)
        with self.subTest("c"):
            write_file(os.path.join(repo, "f"), "zzz\n")
            value, reason = version(repo)
            self.assertIsNone(reason)
            self.assertIsNotNone(re.fullmatch(r"v0\.1\.0-1-g[0-9a-f]{7,}-dirty", value), value)
        with self.subTest("d"):
            ng = os.path.join(self.tmp, "ng")
            os.mkdir(ng)
            value, reason = version(ng)
            self.assertEqual(value, "unknown")
            self.assertTrue(reason.startswith("git describe の終了コード 128: fatal: not a git repository"), reason)
        with self.subTest("e"):
            self.assertEqual(version(os.path.join(self.tmp, "nodir")), ("unknown", "No such file or directory"))
        with self.subTest("f"):
            results = []
            for kwargs in (
                {"side_effect": FileNotFoundError(2, "No such file or directory")},
                {"side_effect": subprocess.TimeoutExpired("git", 60)},
                {"return_value": subprocess.CompletedProcess(["git"], 0, stdout="\n", stderr="")},
                {"return_value": subprocess.CompletedProcess(["git"], 128, stdout="", stderr="")},
                {"return_value": subprocess.CompletedProcess(["git"], 128, stdout="", stderr="a\nb\n")},
            ):
                with mock.patch("match_summits.subprocess.run", **kwargs):
                    results.append(version(repo))
            self.assertEqual(
                results,
                [
                    ("unknown", "No such file or directory"),
                    ("unknown", "60 秒で終わらない"),
                    ("unknown", "git describe の出力が空"),
                    ("unknown", "git describe の終了コード 128: "),
                    ("unknown", "git describe の終了コード 128: a"),
                ],
            )
        with self.subTest("g"):
            got = self.build(repo=os.path.join(self.tmp, "ng"))
            self.assertEqual(got.items["software_version"], "unknown")
            self.assertEqual(len(got.warnings), 1)
            symbol, text = got.warnings[0]
            self.assertEqual(symbol, "MT1")
            prefix = "software_version を求められない: git describe の終了コード 128: fatal: not a git repository"
            self.assertTrue(text.startswith(prefix), text)
            self.assertTrue(text.endswith("。unknown を書く"), text)
        with self.subTest("h"):
            none = os.path.join(self.tmp, "none")
            got = self.build(tiles=none, repo=os.path.join(self.tmp, "nodir"))
            self.assertEqual(got.items["gsi_tile_latest_date"], "")
            self.assertEqual(got.items["software_version"], "unknown")
            self.assertEqual(
                got.warnings,
                [
                    ("MT1", "software_version を求められない: No such file or directory。unknown を書く"),
                    (
                        "MT2",
                        "gsi_tile_latest_date を求められない: "
                        f"ディレクトリをたどれない: {none}: No such file or directory。空文字を書く",
                    ),
                ],
            )


# --- 組み立て: フィーチャ（UT 7.5 058〜062） ---


class EncodeJsonTest(SameProcessTest):
    def test_ut_match_summits_058(self):  # trace: UT-match_summits-058
        encode = match_summits._encode_json
        with self.subTest("a"):
            self.assertEqual(
                encode({"a": [1, 2.5, 0.0, True, None, "é", JN("1.50")]}),
                r'{"a":[1,2.5,0.0,true,null,"\u00e9",1.50]}',
            )
        with self.subTest("b"):
            self.assertEqual(encode((1, "x")), '[1,"x"]')
        with self.subTest("c"):
            self.assertEqual(encode(True), "true")
            self.assertEqual(encode(1), "1")
        with self.subTest("d"):
            self.assertEqual(encode(1234.6), "1234.6")
            self.assertEqual(encode(1.0), "1.0")
        with self.subTest("e"):
            with self.assertRaises(TypeError):
                encode(set())
        with self.subTest("f"):
            with self.assertRaises(ValueError):
                encode(float("nan"))
            with self.assertRaises(ValueError):
                encode(float("inf"))
        with self.subTest("g"):
            deep = []
            for _ in range(2999):
                deep = [deep]
            got = encode(deep)
            self.assertTrue(got == "[" * 3000 + "]" * 3000, (len(got), got[:20], got[-20:]))


# UT 7.5「組み立ての入力（フィーチャと XLSX）」。キーの順の正本は UT 060 と LLD 7.5.3
GID = "az:JA/HS-005|JA/HS-006"
COMMON_KEYS = [
    "review_reason",
    "review_group_id",
    "review_decision",
    "review_note",
    "application_exclusion",
    "exclusion_note",
    "pending_applications",
    "pending_match",
    "pending_note",
    "pending_return",
]
PROPERTY_KEYS = {
    "peak": [
        "feature_type",
        "category",
        "match_status",
        "summit_code",
        "summit_name",
        "summit_name_jp",
        "peak_elev",
        "prominence",
        "stability",
        "key_col_resolved",
        "points",
        "is_band_change_candidate",
        "rationale",
        "analysis_count",
        "expected_count",
        "municipality",
        "region_name",
    ],
    "key_col": [
        "feature_type",
        "category",
        "summit_code",
        "col_elev",
        "points",
        "col_margin_px",
        "municipality",
        "region_name",
    ],
    "summit": [
        "feature_type",
        "category",
        "match_status",
        "summit_code",
        "summit_name",
        "summit_name_jp",
        "sota_alt_m",
        "sota_points",
        "rationale",
        "municipality",
        "region_name",
        "dominant_peak_code",
        "dominant_peak_dist_m",
    ],
    "activation_zone": ["feature_type", "category", "summit_code", "area_complete", "points"],
    "delete_zone": ["feature_type", "category", "summit_code", "area_complete"],
    "peak_col_link": ["feature_type", "category", "summit_code"],
    "coord_diff": ["feature_type", "category", "summit_code", "match_status"],
}
# 059 の並びの順の添字 → feature_type（UT 060 の添字の表）
INDEXES_OF = {
    "peak": (0, 5, 12, 21, 28),
    "key_col": (1, 13, 29),
    "summit": (8, 10, 17, 19, 24, 26, 27, 33, 35, 37),
    "activation_zone": (2, 6, 14, 22, 30),
    "delete_zone": (3, 7, 15, 23, 31),
    "peak_col_link": (4, 16, 32),
    "coord_diff": (9, 11, 18, 20, 25, 34, 36, 38),
}


def prow(
    n,
    peak_lat,
    peak_lon,
    peak_elev,
    prominence,
    key_col_resolved,
    col_lat,
    col_lon,
    col_elev,
    col_margin_px,
    stability,
    analysis_count,
    expected_count,
):
    """UT 7.5 の関数 prow。ピークの行（12 の鍵）。"""
    values = {
        "peak_lat": peak_lat,
        "peak_lon": peak_lon,
        "peak_elev": peak_elev,
        "prominence": prominence,
        "key_col_resolved": key_col_resolved,
        "col_lat": col_lat,
        "col_lon": col_lon,
        "col_elev": col_elev,
        "col_margin_px": col_margin_px,
        "stability": stability,
        "analysis_count": analysis_count,
        "expected_count": expected_count,
    }
    return cmp5_common.MergedPeakRow("p", n, values)


def poly(x):
    """UT 7.5 の poly(x)。数は JsonNumber。"""
    pts = [(x, 0), (x + 1, 0), (x + 1, 1), (x, 1), (x, 0)]
    return {"type": "Polygon", "coordinates": [[[JN(str(a)), JN(str(b))] for a, b in pts]]}


def appl(action, summit_code, lat, lon, new_alt_m, new_points, applicant, applied_on, years, match):
    """申請（DEC189 のキーの順の dict）。"""
    return {
        "action": action,
        "summit_code": summit_code,
        "lat": lat,
        "lon": lon,
        "new_alt_m": new_alt_m,
        "new_points": new_points,
        "applicant": applicant,
        "applied_on": applied_on,
        "years": years,
        "match": match,
    }


def feature_scene(k1=None, reverse=False):
    """UT 7.5「組み立ての入力（フィーチャと XLSX）」の場面を、読み込み以降の関数を呼ばずに直接作る。

    k1 は K1 の行の替え、reverse は summits と deletion の 3 つの並びを逆にする（UT-059 (b)）。
    """
    sea, zero = "0.00000000", "0.00"
    peaks = {
        K1: k1 or prow(2, "35.10000000", "138.10000000", "1000.60", "50.00", "true", "35.00000000", "138.00000000",
                       "950.40", "120", "confirmed", "4", ""),
        K2: prow(3, "35.20000000", "138.20000000", "900.00", "60.00", "true", sea, sea, zero, "0", "-", "1", "1"),
        K3: prow(4, "35.30000000", "138.30000000", "1200.50", "70.00", "true", "35.20000000", "138.20000000",
                 "1100.00", "30", "unstable", "2", "2"),
        K4: prow(5, "35.40000000", "138.40000000", "700.00", "", "false", sea, sea, "", "", "unstable", "3", "3"),
        K5: prow(6, "35.50000000", "138.50000000", "1300.00", "80.00", "true", "35.30000000", "138.30000000",
                 "1250.00", "40", "confirmed", "5", "5"),
    }
    zones = {}
    for i, pixel in enumerate(peaks):
        v = peaks[pixel].values
        props = {"peak_lat": JN(v["peak_lat"]), "peak_lon": JN(v["peak_lon"])}
        zones[pixel] = match_summits.PeakZones(
            cmp5_common.ZoneFeature(2 * i + 1, AZ, pixel, True, poly(10 * i), dict(props)),
            cmp5_common.ZoneFeature(2 * i + 2, DZ, pixel, pixel != K4, poly(10 * i + 5), dict(props)),
        )
    S = match_summits.Summit
    summits = [
        S("JA/HS-011", "Mt D1", "100", "35.2100", "138.2100", 3),
        S("JA/HS-010", "Mt D2", "0200", "+35.2200", "138.2200", 4),
        S("JA/HS-003", "Mt A3", "1000", "35.3100", "138.3100", 5),
        S("JA/HS-013", "Mt D3", "300", "35.3200", "138.3200", 6),
        S("JA/HS-004", "Mt A4", "650", "35.4100", "138.4100", 7),
        S("JA/HS-005", "Mt A5", "800", "35.5100", "138.5100", 8),
        S("JA/HS-006", "Mt A6", "900", "35.5200", "138.5200", 9),
        S("JA/HS-020", "Mt H1", "400", "35.6000", "138.6000", 10),
        S("JA/HS-032", "Mt U1", "120", "35.7000", "138.7000", 11),
        S("JA/HS-031", "Mt U2", "500", "35.7100", "138.7100", 12),
    ]
    by_code = {s.code: s for s in summits}
    activation = match_summits.ActivationMatch(
        {"JA/HS-003": K3, "JA/HS-004": K4, "JA/HS-005": K5, "JA/HS-006": K5},
        {K3: [by_code["JA/HS-003"]], K4: [by_code["JA/HS-004"]], K5: [by_code["JA/HS-005"], by_code["JA/HS-006"]]},
        {K3: "matched", K4: "matched", K5: "ambiguous"},
        [],
    )
    status = {
        "JA/HS-011": "delete",
        "JA/HS-010": "delete",
        "JA/HS-013": "delete",
        "JA/HS-020": "delete",
        "JA/HS-032": "unmatched",
        "JA/HS-031": "unmatched",
    }
    dominant = {
        "JA/HS-011": match_summits.DominantPeak(K2, 1234.6),
        "JA/HS-010": match_summits.DominantPeak(K2, 20.0),
        "JA/HS-013": match_summits.DominantPeak(K3, 0.0),
        "JA/HS-020": match_summits.DominantPeak(K5, 55.5),
    }
    unmatched = [by_code["JA/HS-032"], by_code["JA/HS-031"]]
    if reverse:
        summits = summits[::-1]
        status = dict(reversed(list(status.items())))
        dominant = dict(reversed(list(dominant.items())))
        unmatched = unmatched[::-1]
    deletion = match_summits.DeleteMatch(status, dominant, {K1: "new", K2: "dominant"}, unmatched)
    codes = {K1: "JA/HS-A00", K2: "JA/HS-A01"}
    R = match_summits.RegionFeature("JA", "HS", "広島県", {})
    L, M = match_summits.Location, "廿日市市"
    locations = {("peak", p): L(R, M) for p in (K1, K2, K3, K4, K5)}
    locations.update({("summit", s.code): L(R, M) for s in summits})
    locations[("summit", "JA/HS-031")] = L(None, "")
    locations[("summit", "JA/HS-003")] = L(R, "大竹市")
    locations[("summit", "JA/HS-005")] = L(R, "大竹市")
    for p in (K1, K3, K5):
        locations[("col", p)] = L(R, "大竹市")
    regions = match_summits.RegionMatch(locations, [])
    PA, SA = match_summits.PeakAttrs, match_summits.SummitAttrs
    attrs = match_summits.Attributes(
        {
            K1: PA(6, None, "add", "", "", "", "R-add"),
            K2: PA(6, None, "add", "", "", "", "R-add2"),
            K3: PA(8, True, "band_change", "", "", "A3山", "R-change"),
            K4: PA(4, False, "no_change", "", "", "A4山", ""),
            K5: PA(10, None, "review", "multiple_summits_in_az", GID, "", ""),
        },
        {
            "JA/HS-011": SA("delete", 1, "delete", "", "", "D1山", "JA/HS-A01", 1234.6, "R-del1"),
            "JA/HS-010": SA("delete", 2, "delete", "", "", "", "JA/HS-A01", 20.0, "R-del2"),
            "JA/HS-003": SA("matched", 6, "band_change", "", "", "A3山", "", None, ""),
            "JA/HS-013": SA("delete", 4, "delete", "", "", "", "JA/HS-003", 0.0, "R-del3"),
            "JA/HS-004": SA("matched", 4, "no_change", "", "", "A4山", "", None, ""),
            "JA/HS-005": SA("ambiguous", 6, "review", "multiple_summits_in_az", GID, "", "", None, ""),
            "JA/HS-006": SA("ambiguous", 6, "review", "multiple_summits_in_az", GID, "", "", None, ""),
            "JA/HS-020": SA("delete", 1, "review", "ambiguous_parent", GID, "", "", 55.5, ""),
            "JA/HS-032": SA("unmatched", 1, "review", "unmatched", "", "", "", None, ""),
            "JA/HS-031": SA("unmatched", 2, "review", "unmatched", "", "", "", None, ""),
        },
        [match_summits.ReviewGroup(GID, K5, ("JA/HS-005", "JA/HS-006"), ("JA/HS-020",))],
        match_summits.NullPoints((), (), ()),
    )
    add = appl("add", "", JN("35.1"), JN("138.1"), None, None, "W", "2026-10-04", [2026], "same")
    change = appl("change", "JA/HS-003", None, None, JN("1200"), 8, "X", "2026-10-01", [2026], "same")
    delete = appl("delete", "JA/HS-013", None, None, None, None, "Z", "2026-10-03", [2025], "same")
    held = appl("delete", "JA/HS-031", None, None, None, None, "Y", "2026-10-02", [2026, 2025], "held")
    PR = match_summits.PendingRow
    pending = match_summits.Pending(
        {
            ("peak", K1): PR((add,), "same", "追加 2026-10-04（2026年の表）"),
            ("peak", K3): PR((change,), "same", "変更 2026-10-01（2026年の表）"),
            ("summit", "JA/HS-013"): PR((delete,), "same", "削除 2026-10-03（2025年の表）"),
            ("summit", "JA/HS-031"): PR((held,), "", "削除 2026-10-02（2026・2025年の表）"),
        },
        [],
        4,
    )
    return types.SimpleNamespace(
        peaks=peaks,
        zones=zones,
        summits=summits,
        activation=activation,
        deletion=deletion,
        codes=codes,
        regions=regions,
        attrs=attrs,
        pending=pending,
        metadata={"summitslist_date": "2026-10-18", "n": 1},
        applications={"add": add, "change": change, "delete": delete, "held": held},
    )


def build_features(scene):
    """UT 7.5 の呼び方: build_summit_features に 10 個の引数を渡す。"""
    return match_summits.build_summit_features(
        scene.peaks,
        scene.zones,
        scene.summits,
        scene.activation,
        scene.deletion,
        scene.codes,
        scene.regions,
        scene.attrs,
        scene.pending,
        scene.metadata,
    )


def feature_scene_059d():
    """UT 059 (d): (a) の Pending の rows の末尾に、保留組のサミットとピークの行を足したもの。"""
    scene = feature_scene()
    apps = scene.applications
    row = match_summits.PendingRow
    scene.pending.rows[("summit", "JA/HS-020")] = row((apps["held"],), "", "N1")
    scene.pending.rows[("peak", K5)] = row((apps["add"],), "same", "N2")
    return scene


def feature_order(features):
    """UT 7.5 の「並び」。(feature_type, summit_code, 終点のサミットの code) の組。ほかは空文字。"""
    by_point = {
        tuple(f["geometry"]["coordinates"]): f["properties"]["summit_code"]
        for f in features
        if f["properties"]["feature_type"] == "summit"
    }
    order = []
    for f in features:
        props = f["properties"]
        end = ""
        if props["feature_type"] == "coord_diff":
            end = by_point[tuple(f["geometry"]["coordinates"][1])]
        order.append((props["feature_type"], props["summit_code"], end))
    return order


EXPECTED_ORDER = [
    # K1
    ("peak", "JA/HS-A00", ""),
    ("key_col", "JA/HS-A00", ""),
    ("activation_zone", "JA/HS-A00", ""),
    ("delete_zone", "JA/HS-A00", ""),
    ("peak_col_link", "JA/HS-A00", ""),
    # K2（海面のコルなのでコルの点と線が無い）
    ("peak", "JA/HS-A01", ""),
    ("activation_zone", "JA/HS-A01", ""),
    ("delete_zone", "JA/HS-A01", ""),
    ("summit", "JA/HS-010", ""),
    ("coord_diff", "JA/HS-A01", "JA/HS-010"),
    ("summit", "JA/HS-011", ""),
    ("coord_diff", "JA/HS-A01", "JA/HS-011"),
    # K3
    ("peak", "JA/HS-003", ""),
    ("key_col", "JA/HS-003", ""),
    ("activation_zone", "JA/HS-003", ""),
    ("delete_zone", "JA/HS-003", ""),
    ("peak_col_link", "JA/HS-003", ""),
    ("summit", "JA/HS-003", ""),
    ("coord_diff", "JA/HS-003", "JA/HS-003"),
    ("summit", "JA/HS-013", ""),
    ("coord_diff", "JA/HS-003", "JA/HS-013"),
    # K4（コルが未確定でコルの点と線が無い）
    ("peak", "JA/HS-004", ""),
    ("activation_zone", "JA/HS-004", ""),
    ("delete_zone", "JA/HS-004", ""),
    ("summit", "JA/HS-004", ""),
    ("coord_diff", "JA/HS-004", "JA/HS-004"),
    # unmatched（code の順）
    ("summit", "JA/HS-031", ""),
    ("summit", "JA/HS-032", ""),
    # 保留組（K5）
    ("peak", "", ""),
    ("key_col", "", ""),
    ("activation_zone", "", ""),
    ("delete_zone", "", ""),
    ("peak_col_link", "", ""),
    ("summit", "JA/HS-005", ""),
    ("coord_diff", "", "JA/HS-005"),
    ("summit", "JA/HS-006", ""),
    ("coord_diff", "", "JA/HS-006"),
    ("summit", "JA/HS-020", ""),
    ("coord_diff", "", "JA/HS-020"),
]


# UT 062 (d) の text の 2 行目（K1 のピークの点）と 3 行目（K1 のコルの点）の全文
TEXT_LINE_062_PEAK = (
    r'{"type":"Feature","properties":{"feature_type":"peak","category":"add","match_status":"new",'
    r'"summit_code":"JA/HS-A00","summit_name":"","summit_name_jp":"","peak_elev":1000.60,'
    r'"prominence":50.00,"stability":"confirmed","key_col_resolved":true,"points":6,'
    r'"is_band_change_candidate":null,"rationale":"R-add","analysis_count":12,"expected_count":4,'
    r'"municipality":"\u5eff\u65e5\u5e02\u5e02","region_name":"\u5e83\u5cf6\u770c","review_reason":"",'
    r'"review_group_id":"","review_decision":"","review_note":"","application_exclusion":"",'
    r'"exclusion_note":"","pending_applications":[{"action":"add","summit_code":"","lat":35.1,"lon":138.1,'
    r'"new_alt_m":null,"new_points":null,"applicant":"W","applied_on":"2026-10-04","years":[2026],'
    r'"match":"same"}],"pending_match":"same",'
    r'"pending_note":"\u8ffd\u52a0 2026-10-04\uff082026\u5e74\u306e\u8868\uff09","pending_return":false},'
    r'"geometry":{"type":"Point","coordinates":[138.10000000,35.10000000]}},'
)
TEXT_LINE_062_COL = (
    r'{"type":"Feature","properties":{"feature_type":"key_col","category":"add","summit_code":"JA/HS-A00",'
    r'"col_elev":950.40,"points":6,"col_margin_px":120,"municipality":"\u5927\u7af9\u5e02",'
    r'"region_name":"\u5e83\u5cf6\u770c","review_reason":"","review_group_id":"","review_decision":"",'
    r'"review_note":"","application_exclusion":"","exclusion_note":"",'
    r'"pending_applications":[{"action":"add","summit_code":"","lat":35.1,"lon":138.1,"new_alt_m":null,'
    r'"new_points":null,"applicant":"W","applied_on":"2026-10-04","years":[2026],"match":"same"}],'
    r'"pending_match":"same","pending_note":"\u8ffd\u52a0 2026-10-04\uff082026\u5e74\u306e\u8868\uff09",'
    r'"pending_return":false},"geometry":{"type":"Point","coordinates":[138.00000000,35.00000000]}},'
)


class BuildSummitFeaturesTest(SameProcessTest):
    def assert_value(self, got, want, msg):
        """None と真偽は同一性で、ほかは == で照らす（1 と True、0 と False を取り違えない）。"""
        if want is None or isinstance(want, bool):
            self.assertIs(got, want, msg)
        else:
            self.assertEqual(got, want, msg)

    def build(self, scene):
        got = self.assert_returns(build_features, scene)
        self.assertIsInstance(got, match_summits.SummitFeatures)
        return got

    def test_ut_match_summits_059(self):  # trace: UT-match_summits-059
        sea_col = prow(
            2, "35.10000000", "138.10000000", "1000.60", "50.00", "true", "0.00000000", "138.00000000", "950.40",
            "120", "confirmed", "4", "",
        )
        without_col = [
            x for x in EXPECTED_ORDER if x not in (("key_col", "JA/HS-A00", ""), ("peak_col_link", "JA/HS-A00", ""))
        ]
        for label, scene, expected, count in (
            ("a", feature_scene(), EXPECTED_ORDER, 39),
            ("b", feature_scene(reverse=True), EXPECTED_ORDER, 39),
            ("c", feature_scene(k1=sea_col), without_col, 37),
            ("d", feature_scene_059d(), EXPECTED_ORDER, 39),
        ):
            with self.subTest(label):
                features = self.build(scene).features
                self.assertEqual(len(features), count)
                self.assertEqual(feature_order(features), expected)
                for kind, zone in (("activation_zone", "activation"), ("delete_zone", "delete")):
                    found = [f for f in features if f["properties"]["feature_type"] == kind]
                    for f, pixel in zip(found, (K1, K2, K3, K4, K5), strict=True):
                        self.assertIs(f["geometry"], getattr(scene.zones[pixel], zone).geometry)

    def test_ut_match_summits_060(self):  # trace: UT-match_summits-060
        features = self.build(feature_scene()).features
        expected = {
            0: {
                "category": "add",
                "match_status": "new",
                "summit_code": "JA/HS-A00",
                "summit_name": "",
                "summit_name_jp": "",
                "peak_elev": JN("1000.60"),
                "prominence": JN("50.00"),
                "stability": "confirmed",
                "key_col_resolved": True,
                "points": 6,
                "is_band_change_candidate": None,
                "rationale": "R-add",
                "analysis_count": JN("4"),
                "expected_count": None,
                "municipality": "廿日市市",
                "region_name": "広島県",
            },
            5: {"summit_code": "JA/HS-A01", "stability": "-", "expected_count": JN("1"), "rationale": "R-add2"},
            12: {
                "summit_name": "Mt A3",
                "summit_name_jp": "A3山",
                "points": 8,
                "is_band_change_candidate": True,
                "rationale": "R-change",
            },
            21: {
                "prominence": None,
                "key_col_resolved": False,
                "points": 4,
                "is_band_change_candidate": False,
                "rationale": "",
            },
            28: {
                "category": "review",
                "summit_code": "",
                "review_reason": "multiple_summits_in_az",
                "review_group_id": GID,
            },
            2: {"area_complete": True},
            3: {"area_complete": True},
            23: {"area_complete": False},
            13: {"col_elev": JN("1100.00"), "points": 8, "col_margin_px": JN("30"), "municipality": "大竹市"},
            17: {
                "sota_alt_m": JN("1000"),
                "sota_points": 6,
                "dominant_peak_code": None,
                "dominant_peak_dist_m": None,
                "municipality": "大竹市",
                "region_name": "広島県",
            },
            8: {
                "category": "delete",
                "sota_alt_m": JN("200"),
                "dominant_peak_code": "JA/HS-A01",
                "dominant_peak_dist_m": 20.0,
            },
            37: {
                "category": "review",
                "review_reason": "ambiguous_parent",
                "review_group_id": GID,
                "dominant_peak_code": "",
                "dominant_peak_dist_m": 55.5,
            },
            26: {"municipality": "", "region_name": "", "review_reason": "unmatched"},
            33: {"municipality": "大竹市", "region_name": "広島県"},
            9: {
                "category": "delete",
                "summit_code": "JA/HS-A01",
                "match_status": "dominant",
                "review_reason": "",
                "review_group_id": "",
            },
            18: {"category": "band_change", "summit_code": "JA/HS-003", "match_status": "matched"},
            20: {"category": "delete", "summit_code": "JA/HS-003", "match_status": "matched", "review_reason": ""},
            34: {
                "category": "review",
                "summit_code": "",
                "match_status": "ambiguous",
                "review_reason": "multiple_summits_in_az",
                "review_group_id": GID,
            },
            38: {
                "category": "review",
                "summit_code": "",
                "match_status": "ambiguous",
                "review_reason": "ambiguous_parent",
                "review_group_id": GID,
            },
        }
        with self.subTest("キーの順"):
            for kind, indexes in INDEXES_OF.items():
                for i in indexes:
                    self.assertEqual(list(features[i]["properties"]), PROPERTY_KEYS[kind] + COMMON_KEYS, (kind, i))
        with self.subTest("feature_type"):
            for kind, indexes in INDEXES_OF.items():
                for i in indexes:
                    self.assertEqual(features[i]["properties"]["feature_type"], kind, (kind, i))
        with self.subTest("値"):
            for i, want in expected.items():
                for key, value in want.items():
                    self.assert_value(features[i]["properties"][key], value, (i, key))
        with self.subTest("全フィーチャ"):
            for i, f in enumerate(features):
                props = f["properties"]
                for key in ("review_decision", "review_note", "application_exclusion", "exclusion_note"):
                    self.assertEqual(props[key], "", (i, key))
                self.assertIs(props["pending_return"], False, i)
        with self.subTest("area_complete"):
            for i in INDEXES_OF["activation_zone"] + INDEXES_OF["delete_zone"]:
                self.assertIs(features[i]["properties"]["area_complete"], i != 23, i)

    def test_ut_match_summits_061(self):  # trace: UT-match_summits-061
        for label, scene in (("a", feature_scene()), ("b", feature_scene_059d())):
            features = self.build(scene).features
            self.assert_pending_of_061(label, features, scene.applications)

    def assert_pending_of_061(self, label, features, apps):
        """UT 061 の期待結果（添字 0〜38 の 3 つのプロパティ）。"""
        expected = {}
        for i in range(39):
            expected[i] = ([], "", "")
        for i in range(0, 5):
            expected[i] = ([apps["add"]], "same", "追加 2026-10-04（2026年の表）")
        for i in range(12, 19):
            expected[i] = ([apps["change"]], "same", "変更 2026-10-01（2026年の表）")
        for i in (19, 20):
            expected[i] = ([apps["delete"]], "same", "削除 2026-10-03（2025年の表）")
        expected[26] = ([apps["held"]], "", "削除 2026-10-02（2026・2025年の表）")
        for i, (applications, match, note) in expected.items():
            props = features[i]["properties"]
            with self.subTest(label, i=i):
                self.assertIsInstance(props["pending_applications"], list)
                self.assertEqual(props["pending_applications"], applications)
                for got, want in zip(props["pending_applications"], applications, strict=True):
                    self.assertIs(got, want)
                self.assertEqual(props["pending_match"], match)
                self.assertEqual(props["pending_note"], note)

    def test_ut_match_summits_062(self):  # trace: UT-match_summits-062
        with self.subTest("a"):
            scene = feature_scene()
            got = self.build(scene)
            self.assertEqual(got.features[8]["geometry"]["coordinates"], [JN("138.2200"), JN("35.2200")])
            self.assertEqual(list(got.features[8]["geometry"]), ["type", "coordinates"])
            self.assertEqual(got.features[8]["properties"]["sota_alt_m"], JN("200"))
            self.assertEqual(got.features[0]["geometry"]["coordinates"], [JN("138.10000000"), JN("35.10000000")])
            self.assertEqual(got.features[0]["properties"]["peak_elev"], JN("1000.60"))
            text = got.text
            lines = text.split("\n")
            self.assertEqual(lines[-1], "")
            lines = lines[:-1]
            self.assertEqual(len(lines), 41)
            self.assertEqual(
                lines[0],
                '{"type":"FeatureCollection","metadata":{"summitslist_date":"2026-10-18","n":1},"features":[',
            )
            self.assertEqual(lines[-1], "]}")
            for n, line in enumerate(lines[1:40]):
                last = n == 38
                self.assertEqual(line.endswith(","), not last, n)
                self.assertEqual(json.loads(line.rstrip(","))["type"], "Feature", n)
            self.assertTrue(text.endswith("\n"))
            self.assertNotIn("\r", text)
            self.assertFalse(text.startswith("\ufeff"))
            self.assertTrue(text.isascii())
            self.assertEqual(len(json.loads(text)["features"]), 39)
            for snippet in (
                '"peak_elev":1000.60',
                '"points":6',
                '"dominant_peak_dist_m":20.0',
                '"dominant_peak_dist_m":1234.6',
                '"dominant_peak_dist_m":0.0',
                '"expected_count":null',
                '"key_col_resolved":true',
                r'"municipality":"\u5eff\u65e5\u5e02\u5e02"',
                '"geometry":{"type":"Point","coordinates":[138.2200,35.2200]}',
            ):
                self.assertIn(snippet, text)
        with self.subTest("b"):
            k1 = prow(
                2, "35.10000000", "138.10000000", "1000.60", "50.00", "true", "35.00000000", "138.00000000",
                "950.40", "+0120", "confirmed", "+12", "",
            )
            got = self.build(feature_scene(k1=k1))
            self.assertEqual(got.features[1]["properties"]["col_margin_px"], JN("120"))
            self.assertEqual(got.features[0]["properties"]["analysis_count"], JN("12"))
        with self.subTest("c"):
            M = match_summits
            got = self.assert_returns(
                M.build_summit_features,
                {},
                {},
                [],
                M.ActivationMatch({}, {}, {}, []),
                M.DeleteMatch({}, {}, {}, []),
                {},
                M.RegionMatch({}, []),
                M.Attributes({}, {}, [], M.NullPoints((), (), ())),
                M.Pending({}, [], 0),
                {"a": 1},
            )
            self.assertEqual(got.features, [])
            self.assertEqual(got.text, '{"type":"FeatureCollection","metadata":{"a":1},"features":[\n]}\n')
        with self.subTest("d"):
            k1 = prow(
                2, "+35.10000000", "0138.10000000", "+1000.60", "050.00", "true", "+35.00000000", "0138.00000000",
                "0950.40", "+0120", "confirmed", "+12", "+04",
            )
            lines = self.build(feature_scene(k1=k1)).text.split("\n")
            self.assertEqual(lines[1], TEXT_LINE_062_PEAK)
            self.assertEqual(lines[2], TEXT_LINE_062_COL)


# UT 7.5 の XLSX（063〜067・085・086）。見出しの 37 列の順の正本は LLD 7.5.2 の _SHEET_COLUMNS
D = decimal.Decimal
SHEET_COLUMNS = [
    "category",
    "match_status",
    "review_reason",
    "review_group_id",
    "review_decision",
    "review_note",
    "application_exclusion",
    "exclusion_note",
    "pending_match",
    "pending_note",
    "pending_return",
    "stability",
    "summit_code",
    "summit_name",
    "summit_name_jp",
    "peak_lat",
    "peak_lon",
    "peak_elev",
    "points",
    "col_lat",
    "col_lon",
    "col_elev",
    "prominence",
    "key_col_resolved",
    "col_margin_px",
    "analysis_count",
    "expected_count",
    "sota_lat",
    "sota_lon",
    "sota_alt_m",
    "sota_points",
    "is_band_change_candidate",
    "municipality",
    "region_name",
    "area_complete",
    "dominant_peak_code",
    "dominant_peak_dist_m",
]
SOURCE_TEXT = (
    "地理院タイル（標高タイル）を加工して作成。出典: 国土地理院 (https://maps.gsi.go.jp/development/ichiran.html)"
)
XS1_HEAD = "ERROR: XLSX の行を結べないか、取り元のプロパティが無い: "
XS2_HEAD = "ERROR: XLSX に値を変えずに書けない文字列がある: "


def place_of(municipality="廿日市市"):
    """UT 063 の「所在地」の 2 列。"""
    return {"municipality": municipality, "region_name": "広島県"}


def ambiguous_row(code, name, lat, lon, alt_m, municipality):
    """UT 063 の 11・12 行目（ピークとコルを反復する行）。"""
    return {
        "category": "review",
        "match_status": "ambiguous",
        "review_reason": "multiple_summits_in_az",
        "review_group_id": GID,
        "stability": "confirmed",
        "summit_code": code,
        "summit_name": name,
        "peak_lat": D("35.50000000"),
        "peak_lon": D("138.50000000"),
        "peak_elev": D("1300.00"),
        "points": 10,
        "col_lat": D("35.30000000"),
        "col_lon": D("138.30000000"),
        "col_elev": D("1250.00"),
        "prominence": D("80.00"),
        "key_col_resolved": "true",
        "col_margin_px": D("40"),
        "analysis_count": D("5"),
        "expected_count": D("5"),
        "sota_lat": D(lat),
        "sota_lon": D(lon),
        "sota_alt_m": D(alt_m),
        "sota_points": 6,
        **place_of(municipality),
        "area_complete": "true",
    }


# 2〜13 行目の、セルが入る列と値（UT 063。全行にある pending_return は下で足す）
EXPECTED_ROWS = [
    {
        "category": "add",
        "match_status": "new",
        "pending_match": "same",
        "pending_note": "追加 2026-10-04（2026年の表）",
        "stability": "confirmed",
        "summit_code": "JA/HS-A00",
        "peak_lat": D("35.10000000"),
        "peak_lon": D("138.10000000"),
        "peak_elev": D("1000.60"),
        "points": 6,
        "col_lat": D("35.00000000"),
        "col_lon": D("138.00000000"),
        "col_elev": D("950.40"),
        "prominence": D("50.00"),
        "key_col_resolved": "true",
        "col_margin_px": D("120"),
        "analysis_count": D("4"),
        **place_of(),
        "area_complete": "true",
    },
    {
        "category": "add",
        "match_status": "dominant",
        "stability": "-",
        "summit_code": "JA/HS-A01",
        "peak_lat": D("35.20000000"),
        "peak_lon": D("138.20000000"),
        "peak_elev": D("900.00"),
        "points": 6,
        "prominence": D("60.00"),
        "key_col_resolved": "true",
        "analysis_count": D("1"),
        "expected_count": D("1"),
        **place_of(),
        "area_complete": "true",
    },
    {
        "category": "delete",
        "match_status": "delete",
        "summit_code": "JA/HS-010",
        "summit_name": "Mt D2",
        "sota_lat": D("35.2200"),
        "sota_lon": D("138.2200"),
        "sota_alt_m": D("200"),
        "sota_points": 2,
        **place_of(),
        "dominant_peak_code": "JA/HS-A01",
        "dominant_peak_dist_m": 20.0,
    },
    {
        "category": "delete",
        "match_status": "delete",
        "summit_code": "JA/HS-011",
        "summit_name": "Mt D1",
        "summit_name_jp": "D1山",
        "sota_lat": D("35.2100"),
        "sota_lon": D("138.2100"),
        "sota_alt_m": D("100"),
        "sota_points": 1,
        **place_of(),
        "dominant_peak_code": "JA/HS-A01",
        "dominant_peak_dist_m": 1234.6,
    },
    {
        "category": "band_change",
        "match_status": "matched",
        "pending_match": "same",
        "pending_note": "変更 2026-10-01（2026年の表）",
        "stability": "unstable",
        "summit_code": "JA/HS-003",
        "summit_name": "Mt A3",
        "summit_name_jp": "A3山",
        "peak_lat": D("35.30000000"),
        "peak_lon": D("138.30000000"),
        "peak_elev": D("1200.50"),
        "points": 8,
        "col_lat": D("35.20000000"),
        "col_lon": D("138.20000000"),
        "col_elev": D("1100.00"),
        "prominence": D("70.00"),
        "key_col_resolved": "true",
        "col_margin_px": D("30"),
        "analysis_count": D("2"),
        "expected_count": D("2"),
        "sota_lat": D("35.3100"),
        "sota_lon": D("138.3100"),
        "sota_alt_m": D("1000"),
        "sota_points": 6,
        "is_band_change_candidate": "true",
        **place_of(),
        "area_complete": "true",
    },
    {
        "category": "delete",
        "match_status": "delete",
        "pending_match": "same",
        "pending_note": "削除 2026-10-03（2025年の表）",
        "summit_code": "JA/HS-013",
        "summit_name": "Mt D3",
        "sota_lat": D("35.3200"),
        "sota_lon": D("138.3200"),
        "sota_alt_m": D("300"),
        "sota_points": 4,
        **place_of(),
        "dominant_peak_code": "JA/HS-003",
        "dominant_peak_dist_m": 0.0,
    },
    {
        "category": "no_change",
        "match_status": "matched",
        "stability": "unstable",
        "summit_code": "JA/HS-004",
        "summit_name": "Mt A4",
        "summit_name_jp": "A4山",
        "peak_lat": D("35.40000000"),
        "peak_lon": D("138.40000000"),
        "peak_elev": D("700.00"),
        "points": 4,
        "key_col_resolved": "false",
        "analysis_count": D("3"),
        "expected_count": D("3"),
        "sota_lat": D("35.4100"),
        "sota_lon": D("138.4100"),
        "sota_alt_m": D("650"),
        "sota_points": 4,
        "is_band_change_candidate": "false",
        **place_of(),
        "area_complete": "true",
    },
    {
        "category": "review",
        "match_status": "unmatched",
        "review_reason": "unmatched",
        "pending_note": "削除 2026-10-02（2026・2025年の表）",
        "summit_code": "JA/HS-031",
        "summit_name": "Mt U2",
        "sota_lat": D("35.7100"),
        "sota_lon": D("138.7100"),
        "sota_alt_m": D("500"),
        "sota_points": 2,
    },
    {
        "category": "review",
        "match_status": "unmatched",
        "review_reason": "unmatched",
        "summit_code": "JA/HS-032",
        "summit_name": "Mt U1",
        "sota_lat": D("35.7000"),
        "sota_lon": D("138.7000"),
        "sota_alt_m": D("120"),
        "sota_points": 1,
        **place_of(),
    },
    ambiguous_row("JA/HS-005", "Mt A5", "35.5100", "138.5100", "800", "大竹市"),
    ambiguous_row("JA/HS-006", "Mt A6", "35.5200", "138.5200", "900", "廿日市市"),
    {
        "category": "review",
        "match_status": "delete",
        "review_reason": "ambiguous_parent",
        "review_group_id": GID,
        "summit_code": "JA/HS-020",
        "summit_name": "Mt H1",
        "sota_lat": D("35.6000"),
        "sota_lon": D("138.6000"),
        "sota_alt_m": D("400"),
        "sota_points": 1,
        **place_of(),
        "dominant_peak_dist_m": 55.5,
    },
]
for expected_row in EXPECTED_ROWS:
    expected_row["pending_return"] = "false"


def pick(features, feature_type, **props):
    """feature_type と、挙げたプロパティの値が合う Feature の添字。ちょうど 1 つのときだけ返す。"""
    want = {"feature_type": feature_type, **props}
    (index,) = [
        i for i, f in enumerate(features) if all(f["properties"].get(k, ...) == v for k, v in want.items())
    ]
    return index


def props_of(features, feature_type, **props):
    """pick が選ぶ Feature の properties。"""
    return features[pick(features, feature_type, **props)]["properties"]


def drop(features, feature_type, **props):
    del features[pick(features, feature_type, **props)]


def duplicate(features, feature_type, **props):
    i = pick(features, feature_type, **props)
    features.insert(i + 1, copy.deepcopy(features[i]))


def sheet_cell(ws, row_number, name):
    """見出し（1 行目）の名前で列を引いたセル。"""
    names = [c.value for c in ws[1]]
    return ws.cell(row_number, names.index(name) + 1)


class BuildSummitSheetsTest(SameProcessTest):
    def setUp(self):
        super().setUp()
        self.scene_features = self.assert_returns(build_features, feature_scene()).features

    def fresh(self):
        """UT-059 (a) の features の新しい写し。"""
        return copy.deepcopy(self.scene_features)

    def sheets(self, features):
        wb = self.assert_returns(match_summits.build_summit_sheets, features)
        self.assertIsInstance(wb, openpyxl.Workbook)
        return wb

    def reload_file(self, wb):
        """一時のファイルに保存して読み直す（UT 066 の (b)、086）。"""
        path = os.path.join(make_tmp(self), "x.xlsx")
        wb.save(path)
        return openpyxl.load_workbook(path)

    def assert_first_line(self, features, line):
        """終了コード 1 と、標準エラー出力の 1 行目の全文を照らす。"""
        code, _, _, err = self.call(match_summits.build_summit_sheets, features)
        self.assertEqual(code, 1, err)
        self.assertEqual(err.split("\n")[0], line)

    def assert_rows_of_063(self, ws, rows=EXPECTED_ROWS):
        """UT 063 の期待結果（見出し、行の数と並び、行ごとのセルの列と値と型）。"""
        # ws.cell・ws[...] は読むだけでセルを作るので、置かれたセルの位置を先に控える
        placed = {}
        for row_number, col in ws._cells:
            placed.setdefault(row_number, set()).add(SHEET_COLUMNS[col - 1])
        self.assertEqual(ws.max_row, 13)
        self.assertEqual([c.value for c in ws[1]], SHEET_COLUMNS)
        self.assertEqual(
            [sheet_cell(ws, n, "summit_code").value for n in range(2, 14)],
            [
                "JA/HS-A00",
                "JA/HS-A01",
                "JA/HS-010",
                "JA/HS-011",
                "JA/HS-003",
                "JA/HS-013",
                "JA/HS-004",
                "JA/HS-031",
                "JA/HS-032",
                "JA/HS-005",
                "JA/HS-006",
                "JA/HS-020",
            ],
        )
        for n, want in enumerate(rows, start=2):
            self.assertEqual(placed[n], set(want), n)
            for name, value in want.items():
                got = sheet_cell(ws, n, name).value
                self.assertEqual(got, value, (n, name))
                self.assertIs(type(got), type(value), (n, name))

    def test_ut_match_summits_063(self):  # trace: UT-match_summits-063
        with self.subTest("a"):
            self.assert_rows_of_063(self.sheets(self.scene_features)["サミット一覧"])
        with self.subTest("b"):
            features = self.fresh()
            for props in ({"summit_code": "JA/HS-A00"}, {"review_group_id": GID}):
                props_of(features, "activation_zone", **props)["area_complete"] = False
            props_of(features, "summit", summit_code="JA/HS-010").update(summit_name_jp="別名1", region_name="別県1")
            props_of(features, "summit", summit_code="JA/HS-005").update(summit_name_jp="別名2", region_name="別県2")
            rows = copy.deepcopy(EXPECTED_ROWS)  # rows[i] は i + 2 行目
            for n in (2, 11, 12):
                rows[n - 2]["area_complete"] = "false"
            rows[4 - 2].update(summit_name_jp="別名1", region_name="別県1")
            rows[11 - 2].update(summit_name_jp="別名2", region_name="別県2")
            self.assert_rows_of_063(self.sheets(features)["サミット一覧"], rows)

    def test_ut_match_summits_064(self):  # trace: UT-match_summits-064
        def save(wb):
            buffer = io.BytesIO()
            wb.save(buffer)
            return buffer

        saved = save(self.sheets(self.scene_features))
        with zipfile.ZipFile(saved) as z:
            xml = z.read("xl/worksheets/sheet1.xml").decode("utf-8")
        wb2 = openpyxl.load_workbook(saved)
        ws2 = wb2["サミット一覧"]
        with self.subTest("a"):
            self.assertNotIn('<c r="AA2"', xml)
            self.assertIn('<c r="A2"', xml)
            values = [c.value for cells in ws2.iter_rows(min_row=2, max_row=13) for c in cells]
            self.assertEqual(sum(v is not None for v in values), 221)
        with self.subTest("b"):
            coords = ("peak_lat", "peak_lon", "col_lat", "col_lon")
            elevs = ("peak_elev", "col_elev", "prominence")
            sota = ("sota_lat", "sota_lon", "sota_alt_m", "sota_points")
            formats = {
                2: {
                    **dict.fromkeys(coords, "0.00000000"),
                    **dict.fromkeys(elevs, "0.00"),
                    **dict.fromkeys(("points", "col_margin_px", "analysis_count"), "General"),
                },
                5: {"dominant_peak_dist_m": "0.0", **dict.fromkeys(sota, "General")},
                6: dict.fromkeys(("expected_count", "sota_lon", "sota_alt_m", "sota_points"), "General"),
                11: {
                    **dict.fromkeys(coords, "0.00000000"),
                    **dict.fromkeys(elevs, "0.00"),
                    **dict.fromkeys(("expected_count", *sota), "General"),
                },
            }
            for n, by_name in formats.items():
                for name, number_format in by_name.items():
                    cell = sheet_cell(ws2, n, name)
                    self.assertEqual(cell.number_format, number_format, (n, name))
                    self.assertEqual(cell.data_type, "n", (n, name))
            self.assertEqual(sheet_cell(ws2, 5, "dominant_peak_dist_m").value, 1234.6)
        with self.subTest("c"):
            booleans = [
                (2, "key_col_resolved", "true"),
                (2, "area_complete", "true"),
                (8, "key_col_resolved", "false"),
                (8, "is_band_change_candidate", "false"),
                (6, "is_band_change_candidate", "true"),
                *((n, "pending_return", "false") for n in range(2, 14)),
            ]
            for n, name, value in booleans:
                cell = sheet_cell(ws2, n, name)
                self.assertEqual(cell.value, value, (n, name))
                self.assertEqual(cell.data_type, "s", (n, name))
        with self.subTest("d"):
            features = self.fresh()
            props_of(features, "summit", summit_code="JA/HS-010")["summit_name"] = "=1+1"
            wb = self.sheets(features)
            cell = sheet_cell(wb["サミット一覧"], 4, "summit_name")
            self.assertEqual(cell.value, "=1+1")
            self.assertEqual(cell.data_type, "s")
            again = openpyxl.load_workbook(save(wb))
            cell = sheet_cell(again["サミット一覧"], 4, "summit_name")
            self.assertEqual(cell.value, "=1+1")
            self.assertEqual(cell.data_type, "s")
        with self.subTest("e"):
            self.assertEqual(wb2.sheetnames, ["サミット一覧", "出典"])
            self.assertEqual(wb2["出典"]["A1"].value, SOURCE_TEXT)
            self.assertEqual([c.value for c in ws2[1]], SHEET_COLUMNS)
        with self.subTest("f"):
            wb = self.sheets([])
            self.assertEqual(wb.sheetnames, ["サミット一覧", "出典"])
            self.assertEqual(wb["サミット一覧"].max_row, 1)
            self.assertEqual([c.value for c in wb["サミット一覧"][1]], SHEET_COLUMNS)
            self.assertEqual(wb["出典"]["A1"].value, SOURCE_TEXT)
        with self.subTest("g"):
            features = self.fresh()
            peak = next(f for f in features if f["properties"].get("match_status") == "new")
            number = cmp5_common.JsonNumber
            peak["properties"] |= {"peak_elev": number("0.69"), "prominence": number("512.06")}
            peak["geometry"]["coordinates"] = [number("138.1234567890123"), number("35.12345678901234")]
            ws = self.reload_file(self.sheets(features))["サミット一覧"]
            written = json.loads(match_summits._encode_json(peak))
            lon, lat = written["geometry"]["coordinates"]
            want = {name: written["properties"][name] for name in ("peak_elev", "prominence")}
            want |= {"peak_lat": lat, "peak_lon": lon}
            self.assertEqual(list(want.values()), [0.69, 512.06, 35.12345678901234, 138.1234567890123])
            self.assertEqual({name: sheet_cell(ws, 2, name).value for name in want}, want)

    def test_ut_match_summits_065(self):  # trace: UT-match_summits-065
        def az_removed(features):
            drop(features, "activation_zone", summit_code="JA/HS-A00")

        def col_doubled(features):
            duplicate(features, "key_col", summit_code="JA/HS-A00")

        def prominence_removed(features):
            del props_of(features, "peak", summit_code="JA/HS-A01")["prominence"]

        def a_b_c_and_group_az_removed(features):
            az_removed(features)
            col_doubled(features)
            prominence_removed(features)
            drop(features, "activation_zone", review_group_id=GID)

        def matched_summit_removed(features):
            drop(features, "summit", summit_code="JA/HS-004", match_status="matched")

        def az_removed_and_unwritable(features):
            az_removed(features)
            props_of(features, "summit", summit_code="JA/HS-010")["summit_name"] = "a\x01b"

        def az_doubled(features):
            duplicate(features, "activation_zone", summit_code="JA/HS-A00")

        def matched_summit_doubled(features):
            duplicate(features, "summit", summit_code="JA/HS-003", match_status="matched")

        def group_peak_removed(features):
            drop(features, "peak", review_group_id=GID)

        def group_peak_doubled(features):
            duplicate(features, "peak", review_group_id=GID)

        def group_col_doubled(features):
            duplicate(features, "key_col", review_group_id=GID)

        def group_az_doubled(features):
            duplicate(features, "activation_zone", review_group_id=GID)

        def group_prominence_removed(features):
            del props_of(features, "peak", review_group_id=GID)["prominence"]

        def group_peak_az_removed_col_doubled(features):
            group_peak_removed(features)
            drop(features, "activation_zone", review_group_id=GID)
            group_col_doubled(features)

        def two_keys_removed(features):
            props = props_of(features, "peak", summit_code="JA/HS-A01")
            del props["peak_elev"], props["stability"]

        cases = [
            ("a", az_removed, "peak 35.10000000,138.10000000: activation_zone が 0 個"),
            ("b", col_doubled, "peak 35.10000000,138.10000000: key_col が 2 個"),
            ("c", prominence_removed, "peak 35.20000000,138.20000000: peak のプロパティ prominence が無い"),
            (
                "d",
                a_b_c_and_group_az_removed,
                "peak 35.10000000,138.10000000: key_col が 2 個、activation_zone が 0 個；"
                "peak 35.20000000,138.20000000: peak のプロパティ prominence が無い；"
                "summit JA/HS-005: activation_zone が 0 個；"
                "summit JA/HS-006: activation_zone が 0 個",
            ),
            ("e", matched_summit_removed, "peak 35.40000000,138.40000000: summit が 0 個"),
            ("f", az_removed_and_unwritable, "peak 35.10000000,138.10000000: activation_zone が 0 個"),
            ("g", az_doubled, "peak 35.10000000,138.10000000: activation_zone が 2 個"),
            ("h", matched_summit_doubled, "peak 35.30000000,138.30000000: summit が 2 個"),
            ("i", group_peak_removed, "summit JA/HS-005: peak が 0 個；summit JA/HS-006: peak が 0 個"),
            ("j", group_peak_doubled, "summit JA/HS-005: peak が 2 個；summit JA/HS-006: peak が 2 個"),
            ("k", group_col_doubled, "summit JA/HS-005: key_col が 2 個；summit JA/HS-006: key_col が 2 個"),
            (
                "l",
                group_az_doubled,
                "summit JA/HS-005: activation_zone が 2 個；summit JA/HS-006: activation_zone が 2 個",
            ),
            (
                "m",
                group_prominence_removed,
                "summit JA/HS-005: peak のプロパティ prominence が無い；"
                "summit JA/HS-006: peak のプロパティ prominence が無い",
            ),
            (
                "n",
                group_peak_az_removed_col_doubled,
                "summit JA/HS-005: peak が 0 個、key_col が 2 個、activation_zone が 0 個；"
                "summit JA/HS-006: peak が 0 個、key_col が 2 個、activation_zone が 0 個",
            ),
            (
                "o",
                two_keys_removed,
                "peak 35.20000000,138.20000000: peak のプロパティ stability が無い、peak のプロパティ peak_elev が無い",
            ),
        ]
        for label, change, listing in cases:
            with self.subTest(label):
                features = self.fresh()
                change(features)
                # 標準エラー出力の全体を照らすので、(f) に XS2 が出ないことも含む
                self.assert_stops(
                    match_summits.build_summit_sheets,
                    (features,),
                    1,
                    f"XLSX の行を結べないか、取り元のプロパティが無い: {listing}",
                    "プログラムの欠陥として起票して調べる。このメッセージを添える",
                )

    def test_ut_match_summits_066(self):  # trace: UT-match_summits-066
        with self.subTest("a"):
            features = self.fresh()
            props_of(features, "summit", summit_code="JA/HS-010")["summit_name"] = "a\x01b"
            props_of(features, "summit", summit_code="JA/HS-013")["summit_name_jp"] = "x" * 32768
            self.assert_stops(
                match_summits.build_summit_sheets,
                (features,),
                1,
                "XLSX に値を変えずに書けない文字列がある: "
                "summit JA/HS-010: summit_name（書けない文字 U+0001 を含む）；"
                "summit JA/HS-013: summit_name_jp（32767 字を超える）",
                "当たった列の値の出どころの入力のファイル（summit_code・dominant_peak_code・summit_name は"
                " SOTA サミットリスト CSV、summit_name_jp は SOTA 既存サミット GeoJSON）を確かめて直してから、"
                f"{RERUN4}。"
                "列が municipality か region_name のとき（行政区域データの値）と、理由が仮サミットコードで始まるとき"
                "（地域の GeoJSON の assoc・area_code から作る値）は、直さず、プログラムの欠陥として起票して調べる。"
                "このメッセージを添える",
            )
        with self.subTest("b"):
            features = self.fresh()
            props_of(features, "summit", summit_code="JA/HS-013")["summit_name_jp"] = "x" * 32767
            ws = self.reload_file(self.sheets(features))["サミット一覧"]
            self.assertEqual(len(sheet_cell(ws, 7, "summit_name_jp").value), 32767)
        with self.subTest("c"):
            features = self.fresh()
            props_of(features, "summit", summit_code="JA/HS-013")["summit_name_jp"] = "x" * 32768
            props_of(features, "summit", summit_code="JA/HS-010").update(summit_name="a\x01b", summit_name_jp="\x02")
            props_of(features, "peak", summit_code="JA/HS-A00").update(stability="\x0b", rationale="a\nb\t")
            self.assert_first_line(
                features,
                XS2_HEAD + "peak 35.10000000,138.10000000: stability（書けない文字 U+000B を含む）；"
                "summit JA/HS-010: summit_name（書けない文字 U+0001 を含む）、"
                "summit_name_jp（書けない文字 U+0002 を含む）；"
                "summit JA/HS-013: summit_name_jp（32767 字を超える）",
            )
        with self.subTest("d"):
            features = self.fresh()
            props_of(features, "peak", summit_code="JA/HS-A00")["summit_name"] = "=1+1"
            props_of(features, "summit", summit_code="JA/HS-010")["summit_name"] = "\nMt D2"
            ws = self.sheets(features)["サミット一覧"]
            self.assertEqual(sheet_cell(ws, 2, "summit_code").value, "JA/HS-A00")
            self.assertEqual(sheet_cell(ws, 2, "summit_name").value, "=1+1")
            self.assertEqual(sheet_cell(ws, 2, "summit_name").data_type, "s")
            self.assertEqual(sheet_cell(ws, 4, "summit_code").value, "JA/HS-010")
            self.assertEqual(sheet_cell(ws, 4, "summit_name").value, "\nMt D2")
        with self.subTest("e"):
            features = self.fresh()
            props_of(features, "summit", summit_code="JA/HS-010")["summit_name"] = "\x01" + "x" * 32768
            self.assert_first_line(
                features, XS2_HEAD + "summit JA/HS-010: summit_name（書けない文字 U+0001 を含む）"
            )
        with self.subTest("f"):
            features = self.fresh()
            swaps = {"JA/HS-A01": "JA/HS-A\ud800", "JA/HS-003": "JA/HS-\ud801", "JA/HS-A00": "JA/HS-A\ud802"}
            for f in features:
                for name, value in f["properties"].items():
                    if isinstance(value, str) and value in swaps:
                        f["properties"][name] = swaps[value]
            self.assert_first_line(
                features,
                XS2_HEAD
                + "peak 35.10000000,138.10000000: summit_code（仮サミットコード、書けない文字 U+D802 を含む）；"
                "peak 35.20000000,138.20000000: summit_code（仮サミットコード、書けない文字 U+D800 を含む）；"
                "summit JA/HS-010: dominant_peak_code（仮サミットコード、書けない文字 U+D800 を含む）；"
                "summit JA/HS-011: dominant_peak_code（仮サミットコード、書けない文字 U+D800 を含む）；"
                "peak 35.30000000,138.30000000: summit_code（書けない文字 U+D801 を含む）；"
                "summit JA/HS-013: dominant_peak_code（書けない文字 U+D801 を含む）",
            )

    def test_ut_match_summits_067(self):  # trace: UT-match_summits-067
        with self.subTest("a"):
            features = self.fresh()
            props_of(features, "peak", summit_code="JA/HS-A00")["summit_code"] = ""
            self.assert_first_line(
                features, XS1_HEAD + "peak 35.10000000,138.10000000: activation_zone が 0 個"
            )
        with self.subTest("b"):
            features = self.fresh()
            del props_of(features, "summit", summit_code="JA/HS-005")["review_group_id"]
            self.assert_first_line(
                features,
                XS1_HEAD + "summit JA/HS-005: peak が 0 個、activation_zone が 0 個、"
                "summit のプロパティ review_group_id が無い",
            )
        with self.subTest("c"):
            features = self.fresh()
            del props_of(features, "peak", summit_code="JA/HS-003")["summit_code"]
            self.assert_first_line(
                features,
                XS1_HEAD + "peak 35.30000000,138.30000000: activation_zone が 0 個、summit が 0 個、"
                "peak のプロパティ summit_code が無い",
            )
        with self.subTest("d"):
            features = self.fresh()
            geometry = {"type": "Point", "coordinates": [JN("138.1"), JN("35.1")]}
            features.append({"type": "Feature", "geometry": dict(geometry)})
            features.append(
                {"type": "Feature", "properties": {"summit_code": "JA/HS-A00"}, "geometry": dict(geometry)}
            )
            for kind in ("peak", "summit"):
                props = {"feature_type": kind, "summit_code": "JA/HS-099"}
                features.append({"type": "Feature", "properties": props, "geometry": dict(geometry)})
            self.assert_rows_of_063(self.sheets(features)["サミット一覧"])
        with self.subTest("e"):
            features = self.fresh()
            del props_of(features, "summit", summit_code="JA/HS-010")["summit_code"]
            self.assert_first_line(features, XS1_HEAD + "summit ?: summit のプロパティ summit_code が無い")

    def test_ut_match_summits_085(self):  # trace: UT-match_summits-085
        cases = [
            ("a", "a\rb", "書けない文字 U+000D を含む"),
            ("b", "a\U0000fffeb", "書けない文字 U+FFFE を含む"),
            ("c", "a\U0000ffffb", "書けない文字 U+FFFF を含む"),
            ("d", "a\ud800b", "書けない文字 U+D800 を含む"),
            ("e", "a\udc00b", "書けない文字 U+DC00 を含む"),
            ("f", "a_x0041_b", "別の文字と読まれる字句 _x0041_ を含む"),
            ("g", "a_X0041_b", "別の文字と読まれる字句 _X0041_ を含む"),
            ("h", "a_x005F_b", "別の文字と読まれる字句 _x005F_ を含む"),
            ("i", "_x0041_\x01", "書けない文字 U+0001 を含む"),
            ("j", "_x0041_" + "x" * 32768, "別の文字と読まれる字句 _x0041_ を含む"),
            ("k", "\x02a\x01", "書けない文字 U+0002 を含む"),
            ("l", "\U0001f600" * 16384, "32767 字を超える"),
            ("m", "x&amp;y", "別の文字と読まれる字句 &amp; を含む"),
            ("n", "x&#65;y", "別の文字と読まれる字句 &#65; を含む"),
            ("o", "x&#X41;y", "別の文字と読まれる字句 &#X41; を含む"),
            ("p", "x&AMP;y", "別の文字と読まれる字句 &AMP; を含む"),
            ("q", "x&#1A;y", "別の文字と読まれる字句 &#1A; を含む"),
            ("r", "<![CDATA[A]]>", "別の文字と読まれる字句 <![CDATA[ を含む"),
            ("s", "a&lt;b_x0041_", "別の文字と読まれる字句 &lt; を含む"),
            ("t", "a\x00b", "書けない文字 U+0000 を含む"),
            ("u", "a\x1fb", "書けない文字 U+001F を含む"),
            ("v", "a\udfffb", "書けない文字 U+DFFF を含む"),
            ("w", "x&quot;y", "別の文字と読まれる字句 &quot; を含む"),
            ("x", "x&apos;y", "別の文字と読まれる字句 &apos; を含む"),
            ("y", "x&gt;y", "別の文字と読まれる字句 &gt; を含む"),
            ("z", "x&LT;y", "別の文字と読まれる字句 &LT; を含む"),
            ("aa", "x&#x41;y", "別の文字と読まれる字句 &#x41; を含む"),
            ("ab", "x&#x4A;y", "別の文字と読まれる字句 &#x4A; を含む"),
            ("ac", "x&#x4a;y", "別の文字と読まれる字句 &#x4a; を含む"),
            ("ad", "a_x004a_b", "別の文字と読まれる字句 _x004a_ を含む"),
            ("ae", "x&QUOT;y", "別の文字と読まれる字句 &QUOT; を含む"),
            ("af", "x&APOS;y", "別の文字と読まれる字句 &APOS; を含む"),
            ("ag", "x&GT;y", "別の文字と読まれる字句 &GT; を含む"),
            ("ah", "a\x08b", "書けない文字 U+0008 を含む"),
        ]
        for label, value, why in cases:
            with self.subTest(label):
                features = self.fresh()
                props_of(features, "summit", summit_code="JA/HS-010")["summit_name"] = value
                self.assert_first_line(features, XS2_HEAD + f"summit JA/HS-010: summit_name（{why}）")

    def test_ut_match_summits_086(self):  # trace: UT-match_summits-086
        cases = [
            ("a", "a\tb\nc"),
            ("b", "\U0001f600" * 16383 + "x"),
            ("c", "_x004g_"),
            ("d", "ax005F_b"),
            ("e", "\U0001f600"),
            ("f", "\x7f\x85\U00002028\U0000feff\U0000fdd0\U0001fffe"),
            ("g", "x&y &nbsp; &#; &#65 &amp <![cdata[ ]]> &#xG1;"),
            ("h", "\ud7ff\ue000\ufffd\U00010000"),
        ]
        for label, value in cases:
            with self.subTest(label):
                features = self.fresh()
                props_of(features, "summit", summit_code="JA/HS-010")["summit_name"] = value
                ws = self.reload_file(self.sheets(features))["サミット一覧"]
                (n,) = [n for n in range(2, 14) if sheet_cell(ws, n, "summit_code").value == "JA/HS-010"]
                self.assertEqual(sheet_cell(ws, n, "summit_name").value, value)


# --- write_summit_outputs・check_defect_gate（UT 7.5 077・078） ---

REAL_REPLACE = os.replace  # 差し替える前の本物（モジュールを読んだ時点）
REAL_REMOVE = os.remove
REAL_FSYNC = os.fsync
REAL_LSTAT = os.lstat
GEOJSON_TEXT = '{"a":"é"}\n'
SW_HEAD = "merged_summit.geojson か merged_summit.xlsx を書けない: "


class WriteSummitOutputsTest(SameProcessTest):
    def setUp(self):
        super().setUp()
        self.tmp = make_tmp(self)
        self.workbook = openpyxl.Workbook()
        self.geo = os.path.join(self.tmp, "merged_summit.geojson")
        self.xlsx = os.path.join(self.tmp, "merged_summit.xlsx")

    def names(self):
        return sorted(os.listdir(self.tmp))

    def write(self):
        """write_summit_outputs を呼ぶ。(終了コード, 標準エラー出力) を返す。"""
        code, _, out, err = self.call(match_summits.write_summit_outputs, GEOJSON_TEXT, self.workbook, self.tmp)
        self.assertEqual(out, "")
        return code, err

    def write_raises(self, exc_type):
        """例外が SystemExit にならずそのまま伝わることと、標準エラー出力に何も出ないことを照らす。"""
        out, err = io.StringIO(), io.StringIO()
        with contextlib.redirect_stdout(out), contextlib.redirect_stderr(err):
            with self.assertRaises(exc_type) as cm:
                match_summits.write_summit_outputs(GEOJSON_TEXT, self.workbook, self.tmp)
        self.assertEqual(out.getvalue(), "")
        self.assertEqual(err.getvalue(), "")
        return cm.exception

    def patch_replace(self, second):
        """os.replace を差し替える。1 回目は本物、2 回目は second(src, dst)（None 以外を返せば本物は呼ばない）。"""
        calls = []

        def fake(src, dst):
            calls.append(dst)
            if len(calls) == 2:
                second(src, dst)
                return None
            return REAL_REPLACE(src, dst)

        return mock.patch("match_summits.os.replace", side_effect=fake)

    @staticmethod
    def raising(exc):
        def second(src, dst):
            raise exc

        return second

    def assert_flags(self, replacing, outputs_placed):
        """呼んだ後（例外の後）のモジュールの状態。"""
        self.assertIs(match_summits._replacing, replacing)
        self.assertIs(match_summits._outputs_placed, outputs_placed)

    def patch_remove(self, fake):
        return mock.patch("match_summits.os.remove", side_effect=fake)

    def remove_xlsx_denied(self, path):
        """os.remove の merged_summit.xlsx への呼び出しだけ EACCES、ほかは本物。"""
        if os.path.basename(path) == "merged_summit.xlsx":
            raise OSError(errno.EACCES, "Permission denied")
        REAL_REMOVE(path)

    def put_old_outputs(self):
        write_file(self.geo, b"old-g")
        write_file(self.xlsx, b"old-x")

    def assert_old_outputs(self):
        """前の中身の 2 つの出力だけが残っていること。"""
        self.assertEqual(self.names(), ["merged_summit.geojson", "merged_summit.xlsx"])
        self.assertEqual(Path(self.geo).read_bytes(), b"old-g")
        self.assertEqual(Path(self.xlsx).read_bytes(), b"old-x")

    def signal_at_second_replace(self, src, dst):
        raise common.SignalStop(15)

    def test_ut_match_summits_077(self):  # trace: UT-match_summits-077
        # (a) そのまま
        with self.subTest("a"):
            got = self.assert_returns(match_summits.write_summit_outputs, GEOJSON_TEXT, self.workbook, self.tmp)
            self.assertIsNone(got)
            self.assertEqual(self.names(), ["merged_summit.geojson", "merged_summit.xlsx"])
            self.assert_flags(replacing=True, outputs_placed=True)
            self.assertEqual(Path(self.geo).read_bytes(), GEOJSON_TEXT.encode("utf-8"))
            openpyxl.load_workbook(self.xlsx).close()
        # (b) <tmp>/merged_summit.xlsx.tmp というディレクトリ
        with self.subTest("b"):
            self.setUp()
            os.mkdir(os.path.join(self.tmp, "merged_summit.xlsx.tmp"))
            code, err = self.write()
            self.assertEqual(code, 1, err)
            self.assertEqual(
                err,
                f"ERROR: {SW_HEAD}{self.xlsx}: Is a directory。2 つの出力はどちらも置いていない\n"
                f"対処: {self.tmp} の空きと権限を確かめてから、{RERUN4}\n",
            )
            self.assertEqual(self.names(), ["merged_summit.xlsx.tmp"])
            self.assertTrue(os.path.isdir(os.path.join(self.tmp, "merged_summit.xlsx.tmp")))
        # (c) <tmp>/merged_summit.geojson というディレクトリ
        with self.subTest("c"):
            self.setUp()
            os.mkdir(self.geo)
            code, err = self.write()
            self.assertEqual(code, 1, err)
            self.assertEqual(
                err.split("\n")[0], f"ERROR: {SW_HEAD}{self.geo}: Is a directory。2 つの出力はどちらも置いていない"
            )
            self.assertFalse(os.path.lexists(self.xlsx))
            self.assertFalse(os.path.lexists(self.xlsx + ".tmp"))
            self.assertFalse(os.path.lexists(self.geo + ".tmp"))
            self.assert_flags(replacing=False, outputs_placed=False)
        # (d) 2 回目の置き換えが EIO、置いた XLSX を消せない
        with self.subTest("d"):
            self.setUp()
            eio = OSError(errno.EIO, "Input/output error")
            with self.patch_replace(self.raising(eio)), self.patch_remove(self.remove_xlsx_denied):
                code, err = self.write()
            self.assertEqual(code, 1, err)
            self.assertEqual(
                err,
                f"ERROR: {SW_HEAD}{self.geo}: Input/output error。"
                f"置いた merged_summit.xlsx も消せなかった: {self.xlsx}: Permission denied\n"
                f"対処: {self.xlsx} を手で消し、{self.tmp} の空きと権限を確かめてから、{RERUN4}\n",
            )
            self.assertNotIn("どちらも置いていない", err)
            self.assertTrue(os.path.isfile(self.xlsx))
            self.assertFalse(os.path.lexists(self.xlsx + ".tmp"))
            self.assertFalse(os.path.lexists(self.geo + ".tmp"))
            self.assert_flags(replacing=False, outputs_placed=False)
        # (e) (d) から os.remove の差し替えを除く
        with self.subTest("e"):
            self.setUp()
            with self.patch_replace(self.raising(OSError(errno.EIO, "Input/output error"))):
                code, err = self.write()
            self.assertEqual(code, 1, err)
            self.assertEqual(
                err.split("\n")[0],
                f"ERROR: {SW_HEAD}{self.geo}: Input/output error。2 つの出力はどちらも置いていない",
            )
            self.assertEqual(self.names(), [])
            self.assert_flags(replacing=False, outputs_placed=False)
        # (f) 2 回目の置き換えで SignalStop（本物は呼ばない）
        with self.subTest("f"):
            self.setUp()
            with self.patch_replace(self.signal_at_second_replace):
                exc = self.write_raises(common.SignalStop)
            self.assertEqual(exc.signum, 15)
            self.assertEqual(self.names(), [])
            self.assert_flags(replacing=False, outputs_placed=False)
        # (g) workbook.save が ValueError
        with self.subTest("g"):
            self.setUp()
            with mock.patch.object(self.workbook, "save", side_effect=ValueError("x")):
                exc = self.write_raises(ValueError)
            self.assertEqual(str(exc), "x")
            self.assertEqual(self.names(), [])
            self.assert_flags(replacing=False, outputs_placed=False)
        # (h) 1 回目の置き換えの直後に SignalStop
        with self.subTest("h"):
            self.setUp()
            replaced = []

            def replace_then_signal(src, dst):
                REAL_REPLACE(src, dst)
                replaced.append(dst)
                raise common.SignalStop(15)

            with mock.patch("match_summits.os.replace", side_effect=replace_then_signal):
                self.write_raises(common.SignalStop)
            self.assertEqual(replaced, [self.xlsx])
            self.assertEqual(self.names(), [])
            self.assert_flags(replacing=False, outputs_placed=False)
        # (i) 2 回目の置き換えの直後に SignalStop
        with self.subTest("i"):
            self.setUp()

            def replace_second_then_signal(src, dst):
                REAL_REPLACE(src, dst)
                raise common.SignalStop(15)

            with self.patch_replace(replace_second_then_signal):
                self.write_raises(common.SignalStop)
            self.assertEqual(self.names(), [])
            self.assert_flags(replacing=True, outputs_placed=False)
        # (j) (f) に、置いた XLSX を消せない差し替えを足す
        with self.subTest("j"):
            self.setUp()
            out, err = io.StringIO(), io.StringIO()
            with self.patch_replace(self.signal_at_second_replace), self.patch_remove(self.remove_xlsx_denied):
                with contextlib.redirect_stdout(out), contextlib.redirect_stderr(err):
                    with self.assertRaises(common.SignalStop):
                        match_summits.write_summit_outputs(GEOJSON_TEXT, self.workbook, self.tmp)
            self.assertEqual(out.getvalue(), "")
            self.assertEqual(
                err.getvalue(),
                f"WARNING: 中断のため、置いた merged_summit.xlsx を消せなかった: {self.xlsx}: Permission denied\n"
                f"対処: {self.xlsx} を手で消してから、{RERUN4}\n",
            )
            self.assertTrue(os.path.isfile(self.xlsx))
            self.assertFalse(os.path.lexists(self.xlsx + ".tmp"))
            self.assertFalse(os.path.lexists(self.geo + ".tmp"))
        # (k) (c) のディレクトリに、GeoJSON の一時ファイルを消した直後の SignalStop
        with self.subTest("k"):
            self.setUp()
            os.mkdir(self.geo)

            def remove_then_signal(path):
                REAL_REMOVE(path)
                if os.path.basename(path) == "merged_summit.geojson.tmp":
                    raise common.SignalStop(15)

            with self.patch_remove(remove_then_signal):
                self.write_raises(common.SignalStop)
            self.assertEqual(self.names(), ["merged_summit.geojson"])
            self.assertTrue(os.path.isdir(self.geo))
        # (l) 一時ファイルを書く段の失敗（os.fsync）
        with self.subTest("l"):
            self.setUp()
            with mock.patch("match_summits.os.fsync", side_effect=OSError(errno.ENOSPC, "No space left on device")):
                code, err = self.write()
            self.assertEqual(code, 1, err)
            self.assertEqual(
                err.split("\n")[0],
                f"ERROR: {SW_HEAD}{self.geo}: No space left on device。2 つの出力はどちらも置いていない",
            )
            self.assertEqual(self.names(), [])
        # (m) 前の XLSX があり、1 回目の置き換えが EIO、XLSX の一時ファイルを消した直後に SignalStop
        with self.subTest("m"):
            self.setUp()
            write_file(self.xlsx, b"old")
            calls = []

            def replace_fails(src, dst):
                calls.append(dst)
                raise OSError(errno.EIO, "Input/output error")

            removed = []

            def remove_tmp_then_signal(path):
                REAL_REMOVE(path)
                if os.path.basename(path) == "merged_summit.xlsx.tmp" and not removed:
                    removed.append(path)
                    raise common.SignalStop(15)

            with mock.patch("match_summits.os.replace", side_effect=replace_fails):
                with self.patch_remove(remove_tmp_then_signal):
                    self.write_raises(common.SignalStop)
            self.assertEqual(calls, [self.xlsx])
            self.assertEqual(self.names(), ["merged_summit.xlsx"])
            self.assertEqual(Path(self.xlsx).read_bytes(), b"old")
        # (n) 前の XLSX があり、1 回目の置き換えが EIO（os.remove は差し替えない）
        with self.subTest("n"):
            self.setUp()
            write_file(self.xlsx, b"old")
            eio = OSError(errno.EIO, "Input/output error")
            with mock.patch("match_summits.os.replace", side_effect=eio) as fake_replace:
                code, err = self.write()
            self.assertEqual(fake_replace.call_count, 1)
            self.assertEqual(code, 1, err)
            self.assertEqual(
                err.split("\n")[0],
                f"ERROR: {SW_HEAD}{self.xlsx}: Input/output error。2 つの出力はどちらも置いていない",
            )
            self.assertEqual(self.names(), ["merged_summit.xlsx"])
            self.assertEqual(Path(self.xlsx).read_bytes(), b"old")
            self.assert_flags(replacing=False, outputs_placed=False)
        # (o) (c) のディレクトリに、置いた XLSX を消した直後の SignalStop
        with self.subTest("o"):
            self.setUp()
            os.mkdir(self.geo)

            def remove_xlsx_then_signal(path):
                REAL_REMOVE(path)
                if os.path.basename(path) == "merged_summit.xlsx":
                    raise common.SignalStop(15)

            with self.patch_remove(remove_xlsx_then_signal):
                self.write_raises(common.SignalStop)
            self.assertEqual(self.names(), ["merged_summit.geojson"])
            self.assertTrue(os.path.isdir(self.geo))
            self.assert_flags(replacing=False, outputs_placed=False)
        # (p) 2 回目の os.fsync〈XLSX〉だけ ENOSPC
        with self.subTest("p"):
            self.setUp()
            synced = []

            def fsync_second_fails(fd):
                synced.append(fd)
                if len(synced) == 2:
                    raise OSError(errno.ENOSPC, "No space left on device")
                REAL_FSYNC(fd)

            with mock.patch("match_summits.os.fsync", side_effect=fsync_second_fails):
                code, err = self.write()
            self.assertEqual(code, 1, err)
            self.assertEqual(
                err.split("\n")[0],
                f"ERROR: {SW_HEAD}{self.xlsx}: No space left on device。2 つの出力はどちらも置いていない",
            )
            self.assertEqual(self.names(), [])
            self.assert_flags(replacing=False, outputs_placed=False)
        # (q) 前の 2 つの出力があり、1 回目の os.fsync で SignalStop
        with self.subTest("q"):
            self.setUp()
            self.put_old_outputs()
            with mock.patch("match_summits.os.fsync", side_effect=common.SignalStop(15)):
                self.write_raises(common.SignalStop)
            self.assert_old_outputs()
        # (u) (i) に、置いた XLSX を消せず、その知らせでログにも書けない差し替えを足す
        with self.subTest("u"):
            self.setUp()
            stop = common.LogWriteError("<log>")
            with (
                self.patch_replace(replace_second_then_signal),
                self.patch_remove(self.remove_xlsx_denied),
                mock.patch("match_summits.common.log_warning", side_effect=stop) as warned,
            ):
                self.write_raises(common.LogWriteError)
            self.assertEqual(warned.call_count, 1)
            self.assertEqual(self.names(), ["merged_summit.xlsx"])
            self.assert_flags(replacing=True, outputs_placed=False)
        # (r) 前の 2 つの出力があり、最初の一時ファイルを開く所で SignalStop
        with self.subTest("r"):
            self.setUp()
            self.put_old_outputs()

            def open_signals(path, *args, **kwargs):
                if os.path.basename(path) == "merged_summit.geojson.tmp":
                    raise common.SignalStop(15)
                return open(path, *args, **kwargs)

            with mock.patch("match_summits.open", side_effect=open_signals, create=True):
                self.write_raises(common.SignalStop)
            self.assert_old_outputs()
        # (s) 2 回目の置き換えが、置いた XLSX を消してから EIO（片づけの時点で XLSX がもう無い）
        with self.subTest("s"):
            self.setUp()

            def lose_xlsx_then_fail(src, dst):
                REAL_REMOVE(self.xlsx)
                raise OSError(errno.EIO, "Input/output error")

            with self.patch_replace(lose_xlsx_then_fail):
                code, err = self.write()
            self.assertEqual(code, 1, err)
            self.assertEqual(
                err.split("\n")[0],
                f"ERROR: {SW_HEAD}{self.geo}: Input/output error。2 つの出力はどちらも置いていない",
            )
            self.assertEqual(self.names(), [])
            self.assert_flags(replacing=False, outputs_placed=False)
        # (t) 2 回目の置き換え、XLSX の os.remove と os.lstat がどれも EIO（有無を確かめる呼び出しも失敗する障害）
        with self.subTest("t"):
            self.setUp()

            def xlsx_eio(real):
                def fake(path, *args, **kwargs):
                    if os.path.basename(path) == "merged_summit.xlsx":
                        raise OSError(errno.EIO, "Input/output error")
                    return real(path, *args, **kwargs)

                return fake

            eio = OSError(errno.EIO, "Input/output error")
            with self.patch_replace(self.raising(eio)), self.patch_remove(xlsx_eio(REAL_REMOVE)):
                with mock.patch("match_summits.os.lstat", side_effect=xlsx_eio(REAL_LSTAT)):
                    code, err = self.write()
            self.assertEqual(code, 1, err)
            self.assertEqual(
                err,
                f"ERROR: {SW_HEAD}{self.geo}: Input/output error。"
                f"置いた merged_summit.xlsx も消せなかった: {self.xlsx}: Input/output error\n"
                f"対処: {self.xlsx} を手で消し、{self.tmp} の空きと権限を確かめてから、{RERUN4}\n",
            )
            self.assertEqual(self.names(), ["merged_summit.xlsx"])
            self.assert_flags(replacing=False, outputs_placed=False)


K1 = (1, 1)
K2 = (2, 2)


def gate_peaks(*keys, resolved=None):
    resolved = resolved or {}
    return {
        key: cmp5_common.MergedPeakRow(
            "p", n, {"peak_lat": "x", "peak_lon": "y", "key_col_resolved": resolved.get(key, "true")}
        )
        for n, key in enumerate(keys, start=2)
    }


def gate_zones(*keys, false_az=(), false_dz=()):
    return {
        key: match_summits.PeakZones(
            cmp5_common.ZoneFeature(2 * i, AZ, key, key not in false_az, {}, {}),
            cmp5_common.ZoneFeature(2 * i + 1, DZ, key, key not in false_dz, {}, {}),
        )
        for i, key in enumerate(keys, start=1)
    }


def gate_deletion(n):
    unmatched = [match_summits.Summit(f"JA/HS-{i:03d}", "山", "100", "35.0", "138.0", i + 2) for i in range(n)]
    return match_summits.DeleteMatch({}, {}, {}, unmatched)


class CheckDefectGateTest(SameProcessTest):
    def gate(self, peaks, zones, deletion, threshold=2):
        return self.assert_returns(match_summits.check_defect_gate, peaks, zones, deletion, threshold)

    def test_ut_match_summits_078(self):  # trace: UT-match_summits-078
        peaks = gate_peaks(K1, K2)
        cases = [
            ("a", gate_zones(K1, K2), 2, 2, [], peaks),
            ("b", gate_zones(K1, K2), 3, 2, [("unmatched_over_threshold", 3)], peaks),
            ("c", gate_zones(K1, K2, false_dz=(K1,)), 0, 2, [("is_area_incomplete", 1)], peaks),
            ("d", gate_zones(K1, K2, false_az=(K1,), false_dz=(K1,)), 0, 2, [("is_area_incomplete", 1)], peaks),
            ("e", gate_zones(K1, K2, false_az=(K1,), false_dz=(K2,)), 0, 2, [("is_area_incomplete", 2)], peaks),
            ("f", gate_zones(K1, K2), 0, 2, [("is_key_col_unresolved", 1)], gate_peaks(K1, K2, resolved={K2: "false"})),
            (
                "g",
                gate_zones(K1, K2, false_az=(K1,), false_dz=(K1, K2)),
                3,
                2,
                [("unmatched_over_threshold", 3), ("is_area_incomplete", 2), ("is_key_col_unresolved", 2)],
                gate_peaks(K1, K2, resolved={K1: "false", K2: "false"}),
            ),
            ("h", {}, 0, 0, [], {}),
            ("i", gate_zones(K1, K2), 0, 2, [("is_key_col_unresolved", 1)], gate_peaks(K1, K2, resolved={K1: ""})),
            ("j", gate_zones(K1, K2), 0, 2, [("is_key_col_unresolved", 1)], gate_peaks(K1, K2, resolved={K1: "x"})),
        ]
        for label, zones, unmatched, threshold, want, case_peaks in cases:
            with self.subTest(label):
                got = self.gate(case_peaks, zones, gate_deletion(unmatched), threshold)
                self.assertIsInstance(got, list)
                self.assertEqual(got, want)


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


def communicate_limited(test: unittest.TestCase, proc: subprocess.Popen, deadline: float) -> tuple[str, str]:
    """UT 1.2「待ちの上限」。期限（単調時計）までに終わらなければグループを止めて回収し、不合格にする。"""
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
    return out.decode("utf-8"), err.decode("utf-8")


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
    out, err = communicate_limited(test, proc, deadline)
    return proc.returncode, out, err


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

    def read_updatelist_in_child(self, path):
        """子で read_updatelist を呼ぶ。戻れば戻り値を標準出力に書く。"""
        program = f"""
import match_summits
print(repr(match_summits.read_updatelist({path!r})))
"""
        return run_child(self, program)

    def read_boundaries_in_child(self, regions_path, municipalities_path):
        """子で read_boundaries を呼ぶ。戻れば地域の件数（None は None）と warnings を標準出力に JSON で書く。"""
        program = f"""
import json
import match_summits
result = match_summits.read_boundaries({regions_path!r}, {municipalities_path!r})
regions = None if result.regions is None else len(result.regions)
print(json.dumps({{"regions": regions, "warnings": result.warnings}}))
"""
        return run_child(self, program)

    def read_sota_names_in_child(self, ref_dir, version):
        """子で read_sota_names を呼ぶ。戻れば names と warnings を標準出力に JSON で書く。"""
        program = f"""
import json
import match_summits
result = match_summits.read_sota_names({ref_dir!r}, {version!r})
print(json.dumps({{"names": result.names, "warnings": result.warnings}}))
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
        # read_boundaries の (g)(h)(i)
        regions_content = geojson_text(collection(feature(region_props(), polygon(0, 0, 1, 1))))
        for label, kind in (("g", "permission"), ("h", "pipe"), ("i", "enotdir")):
            with self.subTest(label, func="read_boundaries"):
                if kind == "permission" and os.geteuid() == 0:
                    self.skipTest("root は権限の拒否を受けない")
                path = place_input(self, kind, "regions.geojson", regions_content)
                municipalities = write_file(
                    os.path.join(make_tmp(self), "municipalities.geojson"),
                    geojson_text(collection(feature(municipality_props(), polygon(0, 0, 1, 1)))),
                )
                got = self.read_boundaries_in_child(path, municipalities)
                if kind == "enotdir":
                    code, out, err = got
                    self.assertEqual(code, 0, err)
                    self.assertEqual(json.loads(out), {"regions": None, "warnings": [["BN1", bn1_text(path)]]})
                else:
                    reason = "Permission denied" if kind == "permission" else "通常のファイルでない"
                    self.assert_child_stops(got, f"地域の GeoJSON を読めない: {path}: {reason}", cmp1_check(path))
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
        # read_updatelist の (l)(m)
        with self.subTest("l", func="read_updatelist"):
            path = place_input(self, "pipe", "sota_updatelist_2026.xhtml", "")
            self.assert_child_stops(
                self.read_updatelist_in_child(path),
                f"登録変更リストを読めない: {path}: 通常のファイルでない",
                ux2_action(path),
            )
        with self.subTest("m", func="find_updatelist, read_updatelist"):
            if os.geteuid() == 0:
                self.skipTest("root は権限の拒否を受けない")
            ref = os.path.join(make_tmp(self), "ref")
            os.mkdir(ref)
            write_file(os.path.join(ref, "sota_updatelist_2026.xhtml"), "")
            os.chmod(ref, 0o400)
            self.addCleanup(os.chmod, ref, 0o755)
            path = f"{ref}/sota_updatelist_2026.xhtml"
            code, out, err = self.find_updatelist_in_child(ref)
            self.assertEqual(code, 0, err)
            self.assertEqual(out, f"{path}\n")
            self.assert_child_stops(
                self.read_updatelist_in_child(out.removesuffix("\n")),  # 返ったパスを渡す
                f"登録変更リストを読めない: {path}: Permission denied",
                ux2_action(path),
            )
        # read_sota_names の (j)(k)
        with self.subTest("j", func="read_sota_names"):
            if os.geteuid() == 0:
                self.skipTest("root は権限の拒否を受けない")
            ref = os.path.join(make_tmp(self), "ref")
            os.makedirs(os.path.join(ref, "geojson_v1"))
            write_file(os.path.join(ref, "geojson_v1", "ja0_v1.geojson"), geojson_text(collection()))
            os.chmod(ref, 0o000)
            self.addCleanup(os.chmod, ref, 0o755)
            code, out, err = self.read_sota_names_in_child(ref, 1)
            self.assertEqual(code, 0, err)
            self.assertEqual(
                json.loads(out)["warnings"],  # SN1 は無く、10 組の SN2 だけ
                [list(sn2(f"{ref}/geojson_v1", n, "Permission denied", "ja{}_v1.geojson")) for n in range(10)],
            )
        with self.subTest("k", func="read_sota_names"):
            ref = os.path.join(make_tmp(self), "ref")
            os.makedirs(os.path.join(ref, "geojson_v1"))
            os.mkfifo(os.path.join(ref, "geojson_v1", "ja0_v1.geojson"))
            code, out, err = self.read_sota_names_in_child(ref, 1)
            self.assertEqual(code, 0, err)
            want = [list(sn2(f"{ref}/geojson_v1", 0, "通常のファイルでない", "ja{}_v1.geojson"))]
            want += [list(sn2(f"{ref}/geojson_v1", n, "ファイルが無い", "ja{}_v1.geojson")) for n in range(1, 10)]
            self.assertEqual(json.loads(out)["warnings"], want)


# --- _parse_args・main と起動の部分（UT 7.5 068〜075・079〜081・083・084・087〜092） ---

TIME_RE = r"\d{4}-\d{2}-\d{2}T\d{2}:\d{2}:\d{2}[+-]\d{2}:\d{2}"
ABSENT = object()  # プロパティが無いことを表す印


class Prefix(str):
    """前方一致で照らす期待（UT が「…で始まる」と書いたもの）。"""


class ParseArgsTest(SameProcessTest):
    def test_ut_match_summits_068(self):  # trace: UT-match_summits-068
        cases = (
            ("a", ["--config", "/a.ini"], "/a.ini", False),
            ("b", ["--config", "/a b.ini"], "/a b.ini", False),
            ("c", ["--config", "/a.ini", "--check-refs"], "/a.ini", True),
            ("d", ["--check-refs", "--config", "/a.ini"], "/a.ini", True),
        )
        for label, argv, config, check_refs in cases:
            with self.subTest(label):
                self.assertEqual(match_summits._parse_args(argv), match_summits._Args(config, check_refs))


# UT 7.5 の共通の準備「起動の場面」
LON_K2 = "138.77030611"
LON_K1 = "138.81322145"
MERGED_HEADER = ",".join(cmp5_common.MERGED_PEAK_ALL_COLUMNS)
ROW_K2 = "35.36058364,138.77030611,800.00,0.00000000,0.00000000,0.00,800.00,true,-1,3-5338,1,9,unstable"
ROW_K1 = "35.36058364,138.81322145,1500.00,35.34308245,138.74884844,1000.00,500.00,true,20,3-5338,1,9,unstable"
ROW_K3 = "35.36058364,138.77459764,140.00,0.00000000,0.00000000,,,false,1,3-5338,1,9,unstable"
BOX_K2_AZ = ("138.7683", "35.3586", "138.7723", "35.3626")
BOX_K2_DZ = ("138.7603", "35.3506", "138.7803", "35.3706")
BOX_K1_AZ = ("138.8112", "35.3586", "138.8152", "35.3626")
BOX_K1_DZ = ("138.8032", "35.3506", "138.8232", "35.3706")


def zone_line(lon, kind, box, complete=True):
    """UT 7.5「起動の場面」の merged_peak.geojson の Feature 1 行（数は字句のまま）。"""
    w, s, e, n = box
    flag = "true" if complete else "false"
    ring_text = f"[[{w},{s}],[{e},{s}],[{e},{n}],[{w},{n}],[{w},{s}]]"
    return (
        f'{{"type":"Feature","properties":{{"peak_lat":35.36058364,"peak_lon":{lon},"feature_type":"{kind}",'
        f'"area_complete":{flag}}},"geometry":{{"type":"Polygon","coordinates":[{ring_text}]}}}}'
    )


def zones_text(lines):
    """1 行目、Feature を 1 行に 1 つ（最後のほかは行末に ,）、最後の行 ]}。どの行も LF。"""
    return '{"type":"FeatureCollection","features":[\n' + ",\n".join(lines) + "\n]}\n"


def scene_zone_lines():
    return [
        zone_line(LON_K2, "activation_zone", BOX_K2_AZ),
        zone_line(LON_K2, "delete_zone", BOX_K2_DZ),
        zone_line(LON_K1, "activation_zone", BOX_K1_AZ),
        zone_line(LON_K1, "delete_zone", BOX_K1_DZ),
    ]


SCENE_RING = [
    [138.74, 35.335],
    [138.83, 35.335],
    [138.83, 35.37],
    [138.80, 35.37],
    [138.80, 35.355],
    [138.74, 35.355],
    [138.74, 35.335],
]
SCENE_UPDATELIST = xhtml(
    title(2026),
    upd("2026-10-14"),
    head(),
    app("追加", "県", "", "A 2026/1/1", "abc"),
    app("変更", "JA/HS-001", "1400", "B 2026/10/1", ""),
)


def scene_files():
    """UT 7.5「起動の場面」の <tmp>/data/ の下のファイル（相対パス → 中身）。"""
    return {
        "results/merged_peak.csv": MERGED_HEADER + "\n" + ROW_K2 + "\n" + ROW_K1 + "\n",
        "results/merged_peak.geojson": zones_text(scene_zone_lines()),
        "ref/summitslist.csv": summits_text(
            row("JA/HS-001", "S1", "1500", "138.8142", "35.3610", "31/12/2099"),
            row("JA/HS-002", "S2", "600", "138.95", "35.45", "31/12/2099"),
        ),
        "ref/sota_updatelist_2026.xhtml": SCENE_UPDATELIST,
        "boundaries/regions.geojson": geojson_text(
            collection(feature(region_props("JA", "HS", "広島県"), {"type": "Polygon", "coordinates": [SCENE_RING]}))
        ),
        "boundaries/municipalities.geojson": geojson_text(
            collection(
                feature(
                    municipality_props("廿日市市", "34210"), {"type": "MultiPolygon", "coordinates": [[SCENE_RING]]}
                )
            )
        ),
    }


def scene_084_files():
    """UT 7.5 084 の入力（起動の場面から替える・足す）。c.ini の [match] は別（unmatched_summit_threshold = 0）。"""
    files = scene_files()
    k1 = "35.36058364,138.81322145,1500.00,35.36000000,138.79000000,1000.00,500.00,true,20,3-5338,1,9,unstable"
    files["results/merged_peak.csv"] = "\n".join([MERGED_HEADER, ROW_K2, ROW_K3, k1]) + "\n"
    lines = scene_zone_lines()
    k3 = [
        zone_line("138.77459764", "activation_zone", ("138.7713", "35.3586", "138.7779", "35.3626")),
        zone_line("138.77459764", "delete_zone", ("138.7666", "35.3526", "138.7826", "35.3686"), complete=False),
    ]
    files["results/merged_peak.geojson"] = zones_text(lines[:2] + k3 + lines[2:])
    files["ref/summitslist.csv"] = summits_text(
        row("JA/HS-001", "S1", "1500", "138.8142", "35.3610", "31/12/2099"),
        row("JA/HS-002", "S2", "600", "138.95", "35.45", "31/12/2099"),
        row("JA/HS-003", "S3", "100", "138.7718", "35.3610", "31/12/2099"),
        row("JA/HS-004", "S4", "1400", "138.8122", "35.3600", "31/12/2099"),
        row("JA/HS-005", "S5", "1000", "138.8062", "35.3650", "31/12/2099"),
    )
    return files


# UT 7.5 の期待する文（{config_opt} を含まないもの）
MARKS = ("WARNING: ", "ERROR: ")
UM1_LINE = "WARNING: unmatched のサミットがある（1 件）: JA/HS-002（S2、35.45,138.95）"
UM1_ACTION = (
    "止まらずに続ける。件数が unmatched_summit_threshold を超えると、ほかの理由で先に止まらなければ、"
    "続く不備ゲートで止まる。出力のそれぞれのサミットを確かめる"
)
SN1_LINE = (
    "WARNING: SOTA 既存サミット GeoJSON を使わない: 設定の sota_geojson_version が未設定。"
    "すべてのサミットの summit_name_jp が空文字になる"
)
UN1_LINE = (
    "WARNING: 登録変更リストの知らせる行: unreadable_row: 追加の位置が 緯度,経度 の形で読めない: "
    "2026 年の表の 1 行目、アクション 追加、山岳 ID か県名 県、申請者 A、申請日 2026-01-01、問題の値 abc"
    "（全体で 1 件）"
)
MT1_PREFIX = Prefix("WARNING: software_version を求められない:")
RG1_ACTION = "止まらずに続ける。点が海上や境界の外にあるか、地域と市区町村の GeoJSON が古いかを確かめる"
UN1_ACTION = "止まらずに続ける。ページの元の行を確かめて、直すか放置するかを決める"
PT1_ACTION = (
    "止まらずに続ける。算出表に無い標高のポイントは null で、バンドの比べには使わない。出力の標高を確かめる"
)
MR1_ACTION = (
    "止まらずに続ける。複数登録のフィーチャは category=review で、出力の末尾に review_group_id の順に並ぶ。"
    "登録の重なりを確かめる"
)
AO2_ACTION = (
    "key_col_resolved=false のピークがあるので、ほかの理由で先に止まらなければ、続く不備ゲートで止まる。"
    "AZ に含めたピークのまま続ける"
)


def rg1(kind_where, layers, what):
    """RG1 の 1 行目（WARNING: 付き）。"""
    return f"WARNING: 地域か市区町村のどれにも入らない点: {kind_where}: 入らなかった層 {layers}: {what}"


RG1_K2 = rg1(
    "ピーク 35.36058364,138.77030611", "地域・市区町村", "match_status new、仮サミットコード ZZ/ZZ-A00"
)
RG1_S2 = rg1("サミット 35.45,138.95", "地域・市区町村", "サミット JA/HS-002")
SM1_TEXT = (
    "結果の要約: ピーク 2 件（matched 1・ambiguous 0・dominant 0・new 1）、"
    "現役のサミット 2 件（matched 1・ambiguous 0・delete 0・unmatched 1。廃止済みとして除いた 0 件）"
)
SM2_TEXT = "結果の要約: 仮サミットコードの数（エリアごと）: ZZ/ZZ 1 件"
SM3_TEXT = (
    "結果の要約: 登録変更リスト sota_updatelist_2026.xhtml、申請の行 2 件、取り込んだ申請 1 件、"
    "pending_match が same の候補 0 件・different の候補 0 件、知らせる行 1 件"
)
STATE_NOT_PLACED = "merged_summit.geojson と merged_summit.xlsx はそろえて置いていない"
STATE_WROTE = "merged_summit.geojson と merged_summit.xlsx は書いた"
STATE_REPLACING = (
    "merged_summit.geojson と merged_summit.xlsx の置き換えに入った後に止まった（そろえて置いたかは分からない）"
)
ITEMS_PEAKS = "ピーク 2 件"
ITEMS_SUMMITS = "現役のサミット 2 件（廃止済みとして除いた 0 件）"
ITEMS_075 = (
    "ピーク 2 件、現役のサミット 2 件（廃止済みとして除いた 0 件）、登録変更リスト sota_updatelist_2026.xhtml、"
    "申請の行 2 件、仮サミットコードの数（エリアごと）: ZZ/ZZ 1 件、"
    "peak.match_status は matched 1・ambiguous 0・dominant 0・new 1、"
    "summit.match_status は matched 1・ambiguous 0・delete 0・unmatched 1、"
    "取り込んだ申請 1 件、pending_match が same の候補 0 件・different の候補 0 件、知らせる行 1 件"
)


def sm4(items, state=STATE_NOT_PLACED):
    return f"結果の要約: 途中で止まった（{items}）。{state}"


class Launch:
    """UT 7.5 の「子のプロセス」の準備: ソースツリー、設定（既定は <tmp>/c.ini）、データ、作業ディレクトリ。"""

    def __init__(self, test: unittest.TestCase, match_lines: tuple[str, ...] = (), config: str = "c.ini"):
        self.test = test
        self.tmp = make_tmp(test)
        tmp = self.tmp
        os.makedirs(f"{tmp}/src/scripts")
        for name in ("match_summits.py", "common.py", "cmp5_common.py"):
            shutil.copy(ROOT / "scripts" / name, f"{tmp}/src/scripts/{name}")
        text = f"[paths]\ndata_dir = {tmp}/data\nlog_dir = {tmp}/logs\n"
        if match_lines:
            text += "[match]\n" + "".join(f"{line}\n" for line in match_lines)
        self.config = f"{tmp}/{config}"
        os.makedirs(os.path.dirname(self.config), exist_ok=True)
        write_file(self.config, text)
        os.makedirs(f"{tmp}/data")
        os.makedirs(f"{tmp}/work")
        self.env = {**os.environ, "GIT_CEILING_DIRECTORIES": tmp, "LC_ALL": "C"}

    @property
    def data(self) -> str:
        return f"{self.tmp}/data"

    @property
    def results(self) -> str:
        return f"{self.tmp}/data/results"

    @property
    def opt(self) -> str:
        """{config_opt}。既定の設定ファイル（<tmp>/src/params/config.ini）に置いたときの空の形は扱わない。"""
        return " --config " + shlex.quote(self.config)

    @property
    def redo(self) -> str:
        return redo(self.opt)

    @property
    def rerun4(self) -> str:
        return rerun4(self.opt)

    @property
    def cmp1(self) -> str:
        return (
            f"venv/bin/python3 scripts/preprocess_boundaries.py{self.opt} で地域と市区町村の GeoJSON を作り"
            "（無いファイルがあれば --rebuild が無くても作り直す）、"
            f"venv/bin/python3 scripts/fetch_tiles.py{self.opt} を起動して取得完了の記録を作り直してから、{self.redo}"
        )

    @property
    def update_advice(self) -> str:
        return update_advice(f"{self.tmp}/data/ref").replace(RERUN4, self.rerun4)

    def put(self, files: dict[str, str | bytes | None]) -> None:
        """<tmp>/data/ の下にファイルを書く。None は置かない。"""
        for rel, content in files.items():
            if content is None:
                continue
            path = f"{self.data}/{rel}"
            os.makedirs(os.path.dirname(path), exist_ok=True)
            write_file(path, content)

    def run(self) -> tuple[int, str, str]:
        """子のプロセスで match_summits.py を <引数> が ['--config', <設定のパス>] で起動する。"""
        return self.run_with(["--config", self.config])

    def run_with(self, argv: list[str]) -> tuple[int, str, str]:
        """子のプロセスで match_summits.py を argv（空でもよい）で起動する。"""
        return self.spawn([sys.executable, f"{self.tmp}/src/scripts/match_summits.py", *argv], None)

    def run_driver(self, body: str, cwd: str | None = None, args: tuple[str, ...] = ()) -> tuple[int, str, str]:
        """ドライバ（-c）を起動する。body は import 行から main() の前まで。"""
        program = (
            "import sys\n"
            f"sys.path.insert(0, {self.tmp + '/src/scripts'!r})\n"
            f"sys.argv = ['match_summits.py', '--config', {self.config!r}, *{list(args)!r}]\n"
            f"{body}\n"
            "match_summits.main()\n"
        )
        return self.spawn([sys.executable, "-c", program], cwd)

    def spawn(self, argv: list[str], cwd: str | None) -> tuple[int, str, str]:
        proc = subprocess.Popen(
            argv,
            cwd=cwd or f"{self.tmp}/work",
            env=self.env,
            stdin=subprocess.DEVNULL,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            process_group=0,
        )
        self.test.addCleanup(reap, proc)
        out, err = communicate_limited(self.test, proc, time.monotonic() + CHILD_LIMIT)
        return proc.returncode, out, err

    def log_lines(self) -> list[str]:
        """ログファイルの行から、先頭の時刻と空白 1 つを照らして除いたもの。"""
        names = os.listdir(f"{self.tmp}/logs")
        self.test.assertEqual(len(names), 1, names)
        text = Path(f"{self.tmp}/logs/{names[0]}").read_bytes().decode("utf-8")
        lines = []
        for line in text.splitlines():
            m = re.match(rf"{TIME_RE} ", line)
            self.test.assertIsNotNone(m, line)
            lines.append(line[m.end() :])
        return lines

    def result_names(self) -> list[str]:
        return sorted(os.listdir(self.results))

    def assert_outputs(self, placed: bool) -> None:
        """results/ の merged_summit.geojson・merged_summit.xlsx の有無と、.tmp で終わる名前が無いこと。"""
        names = self.result_names()
        for name in ("merged_summit.geojson", "merged_summit.xlsx"):
            self.test.assertEqual(name in names, placed, names)
        self.test.assertEqual([n for n in names if n.endswith(".tmp")], [], names)


def marked(err: str) -> list[str]:
    """標準エラー出力のうち WARNING: か ERROR: で始まる行（警告と誤りの 1 行目）。"""
    return [line for line in err.split("\n") if line.startswith(MARKS)]


def assert_marked(test: unittest.TestCase, err: str, expected: list[str]) -> None:
    """WARNING:・ERROR: の行の並びと、それぞれの文（Prefix は前方一致、ほかは全文）を照らす。"""
    got = marked(err)
    test.assertEqual(len(got), len(expected), got)
    for line, want in zip(got, expected, strict=True):
        if isinstance(want, Prefix):
            test.assertTrue(line.startswith(want), line)
        else:
            test.assertEqual(line, want)


def action_lines(err: str) -> list[str]:
    """WARNING:・ERROR: の行のそれぞれの、すぐ次の行（2 行目）。"""
    lines = err.split("\n")
    return [lines[i + 1] for i, line in enumerate(lines) if line.startswith(MARKS)]


def assert_action(test: unittest.TestCase, err: str, line: str, action: str) -> None:
    """1 行目が line の組の 2 行目の全文を照らす。"""
    test.assertEqual(action_lines(err)[marked(err).index(line)], f"対処: {action}")


def summary_lines(t: Launch, kind: str) -> list[str]:
    """ログファイルの結果の要約の行のうち、kind で始まるもの。"""
    return [x for x in t.log_lines() if x.startswith(f"結果の要約: {kind}")]


def mt2_line(t: Launch) -> str:
    """MT2 の 1 行目（<tmp>/data/tiles が無い）。"""
    return (
        f"WARNING: gsi_tile_latest_date を求められない: ディレクトリをたどれない: {t.data}/tiles: "
        "No such file or directory。空文字を書く"
    )


def gt1_action(t: Launch, area: bool = False) -> str:
    """GT1 の 2 行目（対処: の後）。area は is_area_incomplete に当たったとき。"""
    look = (
        "、merged_summit.geojson の activation_zone と delete_zone の area_complete=false も見て" if area else ""
    )
    return (
        "merged_summit.geojson と merged_summit.xlsx は調査用に書いた。"
        f"merged_summit.xlsx の確かめる列を見て{look}原因を調べ、直してから、{t.rerun4}"
    )


GT1_084 = (
    "ERROR: 不備ゲートに当たった: "
    "unmatched_over_threshold 1 件（unmatched_summit_threshold=0、確かめる列 match_status）；"
    "is_area_incomplete 1 件（確かめる列 area_complete）；"
    "is_key_col_unresolved 1 件（確かめる列 key_col_resolved）"
)


def pair(what: str, action: str, level: str = "ERROR") -> str:
    return f"{level}: {what}\n対処: {action}\n"


def assert_tail(test: unittest.TestCase, err: str, what: str, action: str) -> None:
    """標準エラー出力の最後の 2 行（ERROR: と 対処:）の全文を照らす。"""
    test.assertEqual(err.split("\n")[-3:], [f"ERROR: {what}", f"対処: {action}", ""])


def assert_last_log(test: unittest.TestCase, line: str, code: int | None, signame: str | None = None) -> None:
    """ログの最後の行（L3）。code が None なら「終了:」で始まることだけ（UT がそう書いたもの）。"""
    test.assertTrue(line.startswith("終了: " if code is None else f"終了: 終了コード {code}"), line)
    if signame is not None:
        test.assertIn(signame, line)


def read_xlsx(path: str):
    wb = openpyxl.load_workbook(path)
    return wb


class MainTest(unittest.TestCase):
    def test_ut_match_summits_069(self):  # trace: UT-match_summits-069
        cases = {
            "a": ([], "--config が無い", "--config と設定ファイルの絶対パスを渡す"),
            "b": (["--config"], "--config の値が無い", "--config の後に値を渡す"),
            "c": (
                ["--config", "a.ini"],
                "--config のパスが絶対パスでない: a.ini",
                "--config に設定ファイルの絶対パスを渡す",
            ),
            "d": (["--config", "/a", "--config", "/b"], "--config を 2 回渡した", "--config は 1 回だけ渡す"),
            "e": (["--config", "/a", "--mesh", "5338"], None, None),
            "f": (["--config=/a"], None, None),
            "g": (
                ["--config", ""],
                "--config のパスが絶対パスでない: ''",
                "--config に設定ファイルの絶対パスを渡す",
            ),
            "h": (["x"], None, None),
            "i": (["--config", "/a", "--help"], None, None),
            "j": (["--config", "/a", ""], None, None),
            "k": (["--"], None, None),
            "l": (["--config", "/a", "--config"], "--config を 2 回渡した", "--config は 1 回だけ渡す"),
            "m": (
                ["--config", "/a", "--check-refs", "--check-refs"],
                "--check-refs を 2 回渡した",
                "--check-refs は 1 回だけ渡す",
            ),
            "n": (["--config", "/a", "--check-refs=x"], None, None),
            "o": (["--check-refs"], "--config が無い", "--config と設定ファイルの絶対パスを渡す"),
            "p": (
                ["--config", "--check-refs"],
                "--config のパスが絶対パスでない: --check-refs",
                "--config に設定ファイルの絶対パスを渡す",
            ),
        }
        sa1_args = {"e": "--mesh", "f": "--config=/a", "h": "x", "i": "--help", "j": "''", "k": "--"}
        sa1_args["n"] = "--check-refs=x"
        sa1_action = (
            "match_summits は run_pipeline が起動する内部の起動口。"
            "使える名前は --config（値は次の引数で渡す）と --check-refs（値をとらない）"
        )
        for label, (args, what, action) in cases.items():
            with self.subTest(label):
                t = Launch(self)
                if what is None:
                    what, action = f"match_summits の知らない引数: {sa1_args[label]}", sa1_action
                code, out, err = t.run_with(args)
                self.assertEqual(code, 2, err)
                self.assertEqual(out, "")
                self.assertEqual(err, pair(what, action))
                self.assertFalse(os.path.exists(f"{t.tmp}/logs"))

    def assert_070_files(self, t, t0, t1):
        """UT 070 の merged_summit.geojson と merged_summit.xlsx の期待（072・071 は出力の有無だけ）。"""
        raw = Path(f"{t.results}/merged_summit.geojson").read_bytes().decode("utf-8")
        found = re.findall(r'"generated_at":"([^"]*)"', raw)
        self.assertEqual(len(found), 1)
        generated = found[0]
        self.assertIsNotNone(re.fullmatch(r"\d{4}-\d{2}-\d{2}T\d{2}:\d{2}:\d{2}Z", generated), generated)
        text = raw.replace(f'"generated_at":"{generated}"', '"generated_at":"T"', 1)
        g = datetime.datetime.strptime(generated, "%Y-%m-%dT%H:%M:%SZ").replace(tzinfo=datetime.UTC)
        self.assertLessEqual(t0.replace(microsecond=0), g)
        self.assertLessEqual(g, t1)
        notice = {
            "kind": "unreadable_row",
            "reason": "追加の位置が 緯度,経度 の形で読めない",
            "year": 2026,
            "row": 1,
            "action": "追加",
            "target": "県",
            "applicant": "A",
            "applied_on": "2026-01-01",
            "value": "abc",
        }
        want1 = (
            '{"type":"FeatureCollection","metadata":{"summitslist_date":"2026-10-18","generated_at":"T",'
            '"updatelist_file":"sota_updatelist_2026.xhtml","updatelist_update":"2026-10-14","updatelist_notices":['
            + json.dumps(notice, separators=(",", ":"))
            + '],"gsi_tile_latest_date":"","attribution":'
            + json.dumps("地理院タイル（標高タイル）を加工して作成。出典: 国土地理院")
            + ',"source_url":"https://maps.gsi.go.jp/development/ichiran.html",'
            '"license_url":"https://www.gsi.go.jp/kikakuchousei/kikakuchousei40182.html",'
            '"software_version":"unknown"},"features":['
        )
        lines = text.split("\n")
        self.assertEqual(lines[0], want1)
        self.assertEqual(len(lines), 14)  # 13 行と、最後の LF の後の空
        self.assertEqual(text.count("\n"), 13)
        self.assertEqual(lines[12], "]}")
        self.assertEqual(lines[13], "")
        feature_lines = lines[1:12]
        self.assertTrue(all(x.endswith(",") for x in feature_lines[:10]))
        self.assertFalse(feature_lines[10].endswith(","))
        got = []
        for x in feature_lines:
            props = json.loads(x.removesuffix(","))["properties"]
            got.append(
                (
                    props["feature_type"],
                    props["category"],
                    props["summit_code"],
                    props["match_status"] if "match_status" in props else ABSENT,
                )
            )
        a = ABSENT
        self.assertEqual(
            got,
            [
                ("peak", "add", "ZZ/ZZ-A00", "new"),
                ("activation_zone", "add", "ZZ/ZZ-A00", a),
                ("delete_zone", "add", "ZZ/ZZ-A00", a),
                ("peak", "no_change", "JA/HS-001", "matched"),
                ("key_col", "no_change", "JA/HS-001", a),
                ("activation_zone", "no_change", "JA/HS-001", a),
                ("delete_zone", "no_change", "JA/HS-001", a),
                ("peak_col_link", "no_change", "JA/HS-001", a),
                ("summit", "no_change", "JA/HS-001", "matched"),
                ("coord_diff", "no_change", "JA/HS-001", "matched"),
                ("summit", "review", "JA/HS-002", "unmatched"),
            ],
        )
        self.assertEqual(len(text.encode("utf-8")), 7051)
        self.assertEqual(
            hashlib.sha256(text.encode("utf-8")).hexdigest(),
            "b52377f62fb10b8c5c7fc80c126c98ef4040f06fcd222bd175133a71fe0342c0",
        )
        wb = read_xlsx(f"{t.results}/merged_summit.xlsx")
        self.assertEqual(wb.sheetnames, ["サミット一覧", "出典"])
        self.assertEqual(wb["サミット一覧"].max_row, 4)

    def test_ut_match_summits_070(self):  # trace: UT-match_summits-070
        t = Launch(self)
        t.put(scene_files())
        t0 = datetime.datetime.now(datetime.UTC)
        code, _, err = t.run()
        t1 = datetime.datetime.now(datetime.UTC)
        self.assertLessEqual(t0, t1, "時計が戻った")
        self.assertEqual(code, 0, err)
        assert_marked(self, err, [UM1_LINE, RG1_K2, RG1_S2, SN1_LINE, UN1_LINE, MT1_PREFIX, mt2_line(t)])
        actions = [
            UM1_ACTION,
            RG1_ACTION,
            RG1_ACTION,
            "止まらずに続ける。山岳名が要るときは、sota_geojson_version を設定して $DATA_DIR/ref/geojson_v<版>/ に "
            f"SOTA 既存サミット GeoJSON を置いてから、{t.rerun4}",
            UN1_ACTION,
            "止まらずに続ける。リポジトリの中の git が使えるか"
            "（git が入っているか、スクリプトのあるディレクトリがリポジトリの中か）を確かめてから、"
            f"{t.rerun4}",
            "止まらずに続ける。標高タイルのディレクトリ（$DATA_DIR/tiles/）の読み取りの権限と、タイルを取得済みかと、"
            f"タイルの更新時刻を確かめてから、{t.rerun4}",
        ]
        self.assertEqual(action_lines(err), [f"対処: {x}" for x in actions])
        t.assert_outputs(True)
        self.assert_070_files(t, t0, t1)
        log = t.log_lines()
        self.assertEqual(log[0], f"開始: match_summits --config {t.tmp}/c.ini")
        self.assertEqual(log[-4:-1], [SM1_TEXT, SM2_TEXT, SM3_TEXT])
        assert_last_log(self, log[-1], None)

    def test_ut_match_summits_071(self):  # trace: UT-match_summits-071
        for label in "ab":
            with self.subTest(label):
                t = Launch(self)
                files = scene_files()
                if label == "a":
                    files["boundaries/regions.geojson"] = None
                    first = (
                        f"WARNING: 地域の GeoJSON が無い: {t.data}/boundaries/regions.geojson。"
                        "仮サミットコードのエリアがすべて ZZ になり、region_name が空文字になる"
                        "（全国の実行では仮サミットコードの連番上限で止まりうる）"
                    )
                    layers = "市区町村"
                else:
                    files["boundaries/municipalities.geojson"] = None
                    first = (
                        f"WARNING: 市区町村の GeoJSON が無い: {t.data}/boundaries/municipalities.geojson。"
                        "municipality が空文字になる"
                    )
                    layers = "地域"
                t.put(files)
                code, _, err = t.run()
                self.assertEqual(code, 0, err)
                lines = err.split("\n")
                self.assertEqual(lines[0], first)
                self.assertEqual(lines[1], f"対処: {t.cmp1}")
                assert_marked(
                    self,
                    err,
                    [
                        first,
                        UM1_LINE,
                        rg1("ピーク 35.36058364,138.77030611", layers, "match_status new、仮サミットコード ZZ/ZZ-A00"),
                        rg1("サミット 35.45,138.95", layers, "サミット JA/HS-002"),
                        SN1_LINE,
                        UN1_LINE,
                        MT1_PREFIX,
                        mt2_line(t),
                    ],
                )
                t.assert_outputs(True)
                self.assertIn(SM2_TEXT, t.log_lines())

    def test_ut_match_summits_072(self):  # trace: UT-match_summits-072
        with self.subTest("a"):
            t = Launch(self, ("unmatched_summit_threshold = 0",))
            t.put(scene_files())
            code, _, err = t.run()
            self.assertEqual(code, 4, err)
            t.assert_outputs(True)
            what = (
                "不備ゲートに当たった: "
                "unmatched_over_threshold 1 件（unmatched_summit_threshold=0、確かめる列 match_status）"
            )
            assert_tail(self, err, what, gt1_action(t))
            log = t.log_lines()
            self.assertEqual(log[-4:-1], [SM1_TEXT, SM2_TEXT, SM3_TEXT])
            assert_last_log(self, log[-1], 4)
        with self.subTest("b"):
            t = Launch(self, ("unmatched_summit_threshold = 1",))
            t.put(scene_files())
            code, _, err = t.run()
            self.assertEqual(code, 0, err)
            self.assertEqual([x for x in err.split("\n") if "不備ゲートに当たった" in x], [])
        with self.subTest("c"):
            t = Launch(self)
            files = scene_files()
            lines = scene_zone_lines()
            lines[1] = replaced(self, lines[1], '"area_complete":true', '"area_complete":false')
            files["results/merged_peak.geojson"] = zones_text(lines)
            t.put(files)
            code, _, err = t.run()
            self.assertEqual(code, 4, err)
            t.assert_outputs(True)
            what = "不備ゲートに当たった: is_area_incomplete 1 件（確かめる列 area_complete）"
            assert_tail(self, err, what, gt1_action(t, area=True))
            collected = json.loads(Path(f"{t.results}/merged_summit.geojson").read_bytes().decode("utf-8"))
            falses = [
                f for f in collected["features"] if f["properties"]["feature_type"] == "delete_zone"
                and f["properties"]["area_complete"] is False
            ]
            self.assertTrue(falses)
            ws = read_xlsx(f"{t.results}/merged_summit.xlsx")["サミット一覧"]
            column = [c.value for c in ws[1]].index("area_complete") + 1
            for r in (2, 3):
                self.assertEqual(ws.cell(r, column).value, "true")
                self.assertIsInstance(ws.cell(r, column).value, str)
            self.assertIsNone(ws.cell(4, column).value)

    def test_ut_match_summits_073(self):  # trace: UT-match_summits-073
        configs = {"d": "src/params/config.ini", "e": "a b.ini"}  # ほかは <tmp>/c.ini
        for label in "abcdef":
            with self.subTest(label):
                t = Launch(self, config=configs.get(label, "c.ini"))
                files = scene_files()
                items = "ピーク 2 件"
                if label == "b":
                    files["ref/summitslist.csv"] = None
                    path = f"{t.data}/ref/summitslist.csv"
                    what = f"SOTA サミットリスト CSV が無い: {path}"
                    action = f"SOTA サミットリスト CSV を提供元から落とし直して {path} に置いてから、{t.rerun4}"
                elif label == "c":
                    files["results/merged_peak.geojson"] = None
                    what = f"ピーク候補 GeoJSON が無い: {t.results}/merged_peak.geojson"
                    action = t.redo
                else:
                    files["results/merged_peak.csv"] = None
                    what = f"merged_peak.csv が無い: {t.results}/merged_peak.csv"
                    # (d) は既定の設定ファイルなので空、(e) は空白のあるパスを一重引用符で囲む
                    config_opt = {"a": f" --config {t.tmp}/c.ini", "d": "", "e": f" --config '{t.tmp}/a b.ini'"}
                    action = redo(config_opt.get(label, f" --config {t.tmp}/c.ini"))
                    items = "まだ数えたものが無い"
                if label == "f":  # 2 つ誤っていても、突合では merged_peak.csv が先
                    files["ref/summitslist.csv"] = files["ref/summitslist.csv"].replace(",ValidTo", "")
                t.put(files)
                code, _, err = t.run()
                self.assertEqual(code, 1, err)
                t.assert_outputs(False)
                self.assertEqual(err, pair(what, action))
                self.assertEqual(summary_lines(t, ""), [sm4(items)])

    def test_ut_match_summits_074(self):  # trace: UT-match_summits-074
        t = Launch(self)
        files = scene_files()
        files["ref/sota_updatelist_2026.xhtml"] = None
        t.put(files)
        code, _, err = t.run()
        self.assertEqual(code, 1, err)
        what = (
            f"登録変更リストが無い: {t.data}/ref（ファイル名が sota_updatelist_<4 桁の年>.xhtml の形のもの）"
        )
        assert_tail(self, err, what, t.update_advice)
        self.assertIn(sm4(f"{ITEMS_PEAKS}、{ITEMS_SUMMITS}"), t.log_lines())

    def test_ut_match_summits_075(self):  # trace: UT-match_summits-075
        t = Launch(self)
        t.put(scene_files())
        os.makedirs(f"{t.results}/merged_summit.geojson")
        code, _, err = t.run()
        self.assertEqual(code, 1, err)
        what = (
            f"merged_summit.geojson か merged_summit.xlsx を書けない: {t.results}/merged_summit.geojson: "
            "Is a directory。2 つの出力はどちらも置いていない"
        )
        assert_tail(self, err, what, f"{t.results} の空きと権限を確かめてから、{t.rerun4}")
        self.assertNotIn("merged_summit.xlsx", t.result_names())
        self.assertEqual([n for n in t.result_names() if n.endswith(".tmp")], [])
        self.assertEqual([x for x in t.log_lines() if x.startswith("結果の要約:")], [sm4(ITEMS_075)])

    # --- UT 079・083: シグナルで止まる ---

    def test_ut_match_summits_079(self):  # trace: UT-match_summits-079
        for label, signame, want_code in (("a", "SIGTERM", 143), ("b", "SIGINT", 130)):
            with self.subTest(label):
                t = Launch(self)
                t.put(scene_files())
                body = (
                    "import os, signal, match_summits\n"
                    "real = os.replace\n"
                    "def fake(src, dst, *args, **kwargs):\n"
                    "    real(src, dst, *args, **kwargs)\n"
                    "    if os.path.basename(dst) == 'merged_summit.xlsx':\n"
                    f"        os.kill(os.getpid(), signal.{signame})\n"
                    "os.replace = fake"
                )
                code, _, err = t.run_driver(body, cwd=t.tmp)
                self.assertEqual(code, want_code, err)
                t.assert_outputs(False)
                self.assertEqual([x for x in err.split("\n") if x.startswith("ERROR:")], [])
                self.assertEqual([x for x in err.split("\n") if "中断のため、置いた" in x], [])
                log = t.log_lines()
                self.assertEqual(log[-2], sm4(ITEMS_075))
                assert_last_log(self, log[-1], None, signame)

    def driver_083(self, label):
        sig = "SIGINT" if label == "b" else "SIGTERM"
        if label in "ab":
            return (
                "import os, signal, match_summits\n"
                "real = match_summits.write_summit_outputs\n"
                "def fake(*args, **kwargs):\n"
                "    result = real(*args, **kwargs)\n"
                f"    os.kill(os.getpid(), signal.{sig})\n"
                "    return result\n"
                "match_summits.write_summit_outputs = fake"
            )
        body = (
            "import errno, os, signal, match_summits\n"
            "real = os.replace\n"
            "def fake(src, dst, *args, **kwargs):\n"
            "    real(src, dst, *args, **kwargs)\n"
            "    if os.path.basename(dst) == 'merged_summit.geojson':\n"
            "        os.kill(os.getpid(), signal.SIGTERM)\n"
            "os.replace = fake"
        )
        if label == "d":
            body += (
                "\nreal_remove = os.remove\n"
                "def fake_remove(path, *args, **kwargs):\n"
                "    if os.path.basename(path) in ('merged_summit.xlsx', 'merged_summit.geojson'):\n"
                "        raise OSError(errno.EACCES, 'Permission denied')\n"
                "    return real_remove(path, *args, **kwargs)\n"
                "os.remove = fake_remove"
            )
        return body

    def test_ut_match_summits_083(self):  # trace: UT-match_summits-083
        cases = (("a", "SIGTERM", 143), ("b", "SIGINT", 130), ("c", "SIGTERM", 143), ("d", "SIGTERM", 143))
        for label, signame, want_code in cases:
            with self.subTest(label):
                t = Launch(self)
                t.put(scene_files())
                code, _, err = t.run_driver(self.driver_083(label), cwd=t.tmp)
                self.assertEqual(code, want_code, err)
                self.assertEqual([x for x in err.split("\n") if x.startswith("ERROR:")], [])
                names = t.result_names()
                self.assertEqual([n for n in names if n.endswith(".tmp")], [], names)
                for name in ("merged_summit.xlsx", "merged_summit.geojson"):
                    self.assertEqual(name in names, label != "c", names)
                log = t.log_lines()
                state = STATE_WROTE if label in "ab" else STATE_REPLACING
                self.assertEqual(log[-2], sm4(ITEMS_075, state))
                assert_last_log(self, log[-1], None, signame)
                sw3 = [x for x in err.split("\n") if "中断のため、置いた" in x]
                if label != "d":
                    self.assertEqual(sw3, [])
                else:
                    lines = []
                    for name in ("merged_summit.xlsx", "merged_summit.geojson"):
                        path = f"{t.results}/{name}"
                        lines += [
                            f"WARNING: 中断のため、置いた {name} を消せなかった: {path}: Permission denied",
                            f"対処: {path} を手で消してから、{t.rerun4}",
                        ]
                    self.assertEqual(err.split("\n")[-5:], [*lines, ""])
                    self.assertEqual(len(sw3), 2)

    # --- UT 080・081: ドライバで置き換えと呼び出しを見る ---

    def test_ut_match_summits_080(self):  # trace: UT-match_summits-080
        t = Launch(self, ("sota_geojson_version = 1",))
        t.put(basic_080_files())
        os.utime(f"{t.data}/tiles/15/1/a.png", (1700000000, 1700000000))
        git_env = {**os.environ, "GIT_CONFIG_GLOBAL": os.devnull, "GIT_CONFIG_NOSYSTEM": "1"}
        t.env = {**t.env, "GIT_CONFIG_GLOBAL": os.devnull, "GIT_CONFIG_NOSYSTEM": "1"}
        src = f"{t.tmp}/src"
        run_git(self, src, "init", env=git_env)
        run_git(self, src, "add", "scripts", env=git_env)
        run_git(self, src, "commit", "-m", "m", env=git_env)
        run_git(self, src, "tag", "-a", "v0.1.0", "-m", "v0.1.0", env=git_env)
        before = snapshot(t.data)
        seen = f"{t.tmp}/seen.json"
        body = (
            "import errno, json, os, sys\n"
            "real_replace = os.replace\n"
            "replaced = []\n"
            "def fake_replace(src, dst, *args, **kwargs):\n"
            f"    if os.path.basename(dst) == 'merged_summit.geojson' and not os.path.lexists({seen!r}):\n"
            f"        with open({seen!r}, 'w') as f:\n"
            "            json.dump([replaced, sorted(os.listdir(os.path.dirname(dst))), "
            "os.path.relpath(src, os.path.dirname(dst))], f)\n"
            "        raise OSError(errno.EIO, 'Input/output error')\n"
            "    real_replace(src, dst, *args, **kwargs)\n"
            "    replaced.append([os.path.basename(src), os.path.basename(dst)])\n"
            "os.replace = fake_replace\n"
            "import match_summits"
        )
        code, _, err = t.run_driver(body)
        self.assertEqual(code, 1, err)
        self.assertEqual(
            json.loads(Path(seen).read_bytes().decode("utf-8")),
            [
                [["merged_summit.xlsx.tmp", "merged_summit.xlsx"]],
                ["merged_peak.csv", "merged_peak.geojson", "merged_summit.geojson.tmp", "merged_summit.xlsx"],
                "merged_summit.geojson.tmp",
            ],
        )
        self.assertEqual(snapshot(t.data), before)
        what = (
            f"merged_summit.geojson か merged_summit.xlsx を書けない: {t.results}/merged_summit.geojson: "
            "Input/output error。2 つの出力はどちらも置いていない"
        )
        action = f"{t.results} の空きと権限を確かめてから、{t.rerun4}"
        self.assertEqual(err, pair(what, action))
        sm4_080 = sm4(
            "ピーク 2 件、現役のサミット 1 件（廃止済みとして除いた 0 件）、登録変更リスト sota_updatelist_2026.xhtml、"
            "申請の行 0 件、仮サミットコードの数（エリアごと）: JA/YN 1 件、"
            "peak.match_status は matched 1・ambiguous 0・dominant 0・new 1、"
            "summit.match_status は matched 1・ambiguous 0・delete 0・unmatched 0、"
            "取り込んだ申請 0 件、pending_match が same の候補 0 件・different の候補 0 件、知らせる行 0 件"
        )
        log = t.log_lines()
        self.assertEqual(log[-4:-1], [f"ERROR: {what}", f"対処: {action}", sm4_080])
        assert_last_log(self, log[-1], 1)

    def test_ut_match_summits_081(self):  # trace: UT-match_summits-081
        t = Launch(self)
        t.put(scene_files())
        seen = f"{t.tmp}/seen.json"
        body = (
            "import json, match_summits\n"
            "real = match_summits.match_delete_zones\n"
            "def fake(*args, **kwargs):\n"
            f"    with open({seen!r}, 'w') as f:\n"
            "        json.dump([s.code for s in args[0]], f)\n"
            "    return real(*args, **kwargs)\n"
            "match_summits.match_delete_zones = fake"
        )
        code, _, err = t.run_driver(body)
        self.assertEqual(code, 0, err)
        self.assertEqual(json.loads(Path(seen).read_bytes().decode("utf-8")), ["JA/HS-002"])

    # --- UT 084・088: 警告の順と文面 ---

    def lines_084(self, t, s2="S2"):
        ao2 = (
            "WARNING: 確定していないピークの AZ が重なる: JA/HS-003（35.3610,138.7718）: "
            "35.36058364,138.77030611（key_col_resolved=true）、35.36058364,138.77459764（key_col_resolved=false）、"
            "含めた AZ のピーク 35.36058364,138.77030611"
        )
        um1 = f"WARNING: unmatched のサミットがある（1 件）: JA/HS-002（{s2}、35.45,138.95）"
        rg = [
            rg1(
                "ピーク 35.36058364,138.77030611",
                "地域・市区町村",
                "match_status matched、AZ の中のサミット JA/HS-003",
            ),
            rg1(
                "ピーク 35.36058364,138.77459764",
                "地域・市区町村",
                "match_status new、仮サミットコード ZZ/ZZ-A00",
            ),
            rg1("コル 35.36000000,138.79000000", "地域・市区町村", "親のピーク 35.36058364,138.81322145"),
            rg1("サミット 35.45,138.95", "地域・市区町村", "サミット JA/HS-002"),
            rg1("サミット 35.3610,138.7718", "地域・市区町村", "サミット JA/HS-003"),
        ]
        pt1 = (
            "WARNING: 標高が算出表に無く、ポイントを null にした: "
            "ピーク 1 件（35.36058364,138.77459764（peak_elev=140.00））；"
            "サミット 1 件（JA/HS-003（AltM=100））；"
            "is_band_change_candidate を false にした matched のピーク 1 件（35.36058364,138.77030611）"
        )
        mr1 = (
            "WARNING: 1 つの AZ に 2 件以上の登録がある: 1 組（AZ 内の登録 2 件、保留した AZ 外の削除候補 1 件）: "
            "az:JA/HS-001|JA/HS-004（ピーク 35.36058364,138.81322145、AZ 内 JA/HS-001、JA/HS-004、"
            "保留した削除候補 JA/HS-005）"
        )
        return ao2, um1, rg, pt1, mr1

    def test_ut_match_summits_084(self):  # trace: UT-match_summits-084
        t = Launch(self, ("unmatched_summit_threshold = 0",))
        t.put(scene_084_files())
        seen = f"{t.tmp}/seen.json"
        body = (
            "import json, match_summits\n"
            "firsts = []\n"
            "warn = match_summits.common.log_warning\n"
            "real = match_summits.derive_attributes\n"
            "def fake_warn(*args, **kwargs):\n"
            "    firsts.append(args[0])\n"
            "    return warn(*args, **kwargs)\n"
            "def fake_derive(*args, **kwargs):\n"
            f"    with open({seen!r}, 'w') as f:\n"
            "        json.dump(firsts, f)\n"
            "    return real(*args, **kwargs)\n"
            "match_summits.common.log_warning = fake_warn\n"
            "match_summits.derive_attributes = fake_derive"
        )
        code, _, err = t.run_driver(body)
        self.assertEqual(code, 4, err)
        t.assert_outputs(True)
        ao2, um1, rg, pt1, mr1 = self.lines_084(t)
        assert_marked(self, err, [ao2, um1, *rg, SN1_LINE, pt1, mr1, UN1_LINE, MT1_PREFIX, mt2_line(t), GT1_084])
        assert_action(self, err, ao2, AO2_ACTION)
        assert_action(self, err, pt1, PT1_ACTION)
        assert_action(self, err, mr1, MR1_ACTION)
        self.assertEqual(err.split("\n")[-3:], [GT1_084, f"対処: {gt1_action(t, area=True)}", ""])
        want_seen = [x.removeprefix("WARNING: ") for x in [ao2, um1, *rg, SN1_LINE]]
        self.assertEqual(json.loads(Path(seen).read_bytes().decode("utf-8")), want_seen)
        self.assertEqual(
            summary_lines(t, "ピーク"),
            [
                "結果の要約: ピーク 3 件（matched 1・ambiguous 1・dominant 0・new 1）、"
                "現役のサミット 5 件（matched 1・ambiguous 2・delete 1・unmatched 1。廃止済みとして除いた 0 件）"
            ],
        )

    # --- UT 087・088・089: 止まる前に出した警告 ---

    def test_ut_match_summits_087(self):  # trace: UT-match_summits-087
        with self.subTest("a"):
            t = Launch(self)
            t.put(scene_087_files())
            code, _, err = t.run()
            self.assertEqual(code, 1, err)
            t.assert_outputs(False)
            expected = [
                f"WARNING: 地域の GeoJSON が無い: {t.data}/boundaries/regions.geojson。"
                "仮サミットコードのエリアがすべて ZZ になり、region_name が空文字になる"
                "（全国の実行では仮サミットコードの連番上限で止まりうる）",
                f"対処: {t.cmp1}",
                "WARNING: 確定していないピークの AZ が重なる: JA/HS-003（35.3610,138.7686）: "
                "35.36058364,138.76601458（key_col_resolved=false）、35.36058364,138.77030611（key_col_resolved=true）、"
                "含めた AZ のピーク 35.36058364,138.77030611",
                f"対処: {AO2_ACTION}",
                UM1_LINE,
                f"対処: {UM1_ACTION}",
                "ERROR: 地域の GeoJSON が無いため、すべてのピークが ZZ のエリアに入り、"
                "仮サミットコードの連番が上限を超える"
                "（provisional_code_max_prefix=A、1 エリアの上限 100 件）: ZZ/ZZ（101 件、上限を 1 件超える）",
                f"対処: {t.cmp1}",
            ]
            self.assertEqual(err, "".join(f"{x}\n" for x in expected))
            log = t.log_lines()
            self.assertEqual([x for x in log if x.startswith(("WARNING: ", "ERROR: ", "対処: "))], expected)
            self.assertEqual(
                log[-2],
                sm4(
                    "ピーク 103 件、現役のサミット 3 件（廃止済みとして除いた 0 件）、"
                    "登録変更リスト sota_updatelist_2026.xhtml、申請の行 2 件"
                ),
            )
            assert_last_log(self, log[-1], 1)
        # (b) 上限を B にすると 1 エリアの上限が 200 件になり、採番で止まらない
        with self.subTest("b"):
            t = Launch(self, ("provisional_code_max_prefix = B",))
            t.put(scene_087_files())
            code, _, err = t.run()
            self.assertEqual(code, 4, err)
            t.assert_outputs(True)
            self.assertEqual(
                [x for x in marked(err) if x.startswith("WARNING: 地域か市区町村のどれにも入らない点: ")][0],
                rg1(
                    "ピーク 35.36058364,138.76601458", "市区町村", "match_status new、仮サミットコード ZZ/ZZ-B00"
                ),
            )
            gt1 = "ERROR: 不備ゲートに当たった: is_key_col_unresolved 1 件（確かめる列 key_col_resolved）"
            self.assertEqual([x for x in marked(err) if x.startswith("ERROR: ")], [gt1])  # PN2 が出ない
            self.assertEqual(err.split("\n")[-3:], [gt1, f"対処: {gt1_action(t)}", ""])

    def test_ut_match_summits_088(self):  # trace: UT-match_summits-088
        t = Launch(self, ("unmatched_summit_threshold = 0",))
        files = scene_084_files()
        files["ref/summitslist.csv"] = replaced(
            self,
            files["ref/summitslist.csv"],
            row("JA/HS-002", "S2", "600", "138.95", "35.45", "31/12/2099"),
            row("JA/HS-002", "S_x0041_2", "600", "138.95", "35.45", "31/12/2099"),
        )
        t.put(files)
        code, _, err = t.run()
        self.assertEqual(code, 1, err)
        t.assert_outputs(False)
        ao2, um1, rg, pt1, mr1 = self.lines_084(t, "S_x0041_2")
        xs2 = (
            "ERROR: XLSX に値を変えずに書けない文字列がある: summit JA/HS-002: "
            "summit_name（別の文字と読まれる字句 _x0041_ を含む）"
        )
        assert_marked(self, err, [ao2, um1, *rg, SN1_LINE, pt1, mr1, UN1_LINE, MT1_PREFIX, mt2_line(t), xs2])
        lines = err.split("\n")
        self.assertEqual(lines[lines.index(ao2) + 1], f"対処: {AO2_ACTION}")
        self.assertEqual(lines[-3:], [xs2, f"対処: {xs2_action(t)}", ""])
        log = t.log_lines()
        self.assertEqual([x for x in log if x.startswith(("WARNING: ", "ERROR: ", "対処: "))], lines[:-1])
        assert_last_log(self, log[-1], 1)

    def test_ut_match_summits_089(self):  # trace: UT-match_summits-089
        t = Launch(self)
        files = scene_files()
        files["boundaries/regions.geojson"] = (
            r'{"type":"FeatureCollection","features":[{"type":"Feature","properties":{"assoc":"J\ud800",'
            r'"area_code":"HS","region_name":"広島県"},"geometry":{"type":"Polygon","coordinates":'
            r"[[[138.74,35.335],[138.83,35.335],[138.83,35.37],[138.74,35.37],[138.74,35.335]]]}}]}"
        )
        t.put(files)
        code, _, err = t.run()
        self.assertEqual(code, 1, err)
        t.assert_outputs(False)
        rg1_k2 = rg1(
            "ピーク 35.36058364,138.77030611", "市区町村", "match_status new、仮サミットコード J\\ud800/HS-A00"
        )
        xs2 = (
            "ERROR: XLSX に値を変えずに書けない文字列がある: peak 35.36058364,138.77030611: "
            "summit_code（仮サミットコード、書けない文字 U+D800 を含む）"
        )
        assert_marked(self, err, [UM1_LINE, rg1_k2, RG1_S2, SN1_LINE, UN1_LINE, MT1_PREFIX, mt2_line(t), xs2])
        self.assertEqual(err.split("\n")[-3:], [xs2, f"対処: {xs2_action(t)}", ""])
        self.assertEqual([x for x in err.split("\n") if "予期しない例外" in x], [])
        log = t.log_lines()
        self.assertIn(rg1_k2, log)
        sm4_089 = sm4(ITEMS_075.replace("ZZ/ZZ 1 件", "J\\ud800/HS 1 件"))
        self.assertEqual(log[-2], sm4_089)
        assert_last_log(self, log[-1], 1)

    def test_ut_match_summits_090(self):  # trace: UT-match_summits-090
        t = Launch(self)
        files = scene_files()
        k1 = "35.36058364,138.81322145,1500.00,0.00000000,0.00000000,,,false,1,3-5338,1,9,unstable"
        files["results/merged_peak.csv"] = "\n".join([MERGED_HEADER, ROW_K2, k1]) + "\n"
        files["ref/summitslist.csv"] = summits_text(
            row("JA/HS-001", "S1", "1500", "138.8142", "35.3610", "31/12/2099"),
            row("JA/HS-002", "S2", "600", "138.95", "35.45", "31/12/2099"),
            row("JA/HS-004", "S4", "1400", "138.8122", "35.3600", "31/12/2099"),
        )
        t.put(files)
        code, _, err = t.run()
        self.assertEqual(code, 4, err)
        t.assert_outputs(True)
        what = "不備ゲートに当たった: is_key_col_unresolved 1 件（確かめる列 key_col_resolved）"
        assert_tail(self, err, what, gt1_action(t))
        collected = json.loads(Path(f"{t.results}/merged_summit.geojson").read_bytes().decode("utf-8"))
        found = [
            f["properties"]
            for f in collected["features"]
            if f["properties"]["feature_type"] == "peak" and f["geometry"]["coordinates"] == [138.81322145, 35.36058364]
        ]
        self.assertEqual(len(found), 1)
        self.assertEqual(found[0]["match_status"], "ambiguous")
        self.assertIs(found[0]["key_col_resolved"], False)

    # --- UT 091・092: 複数の警告の文と、結果の要約の数 ---

    def test_ut_match_summits_091(self):  # trace: UT-match_summits-091
        t = Launch(self, ("unmatched_summit_threshold = 3", "sota_geojson_version = 1"))
        t.put(scene_091_files())
        code, _, err = t.run()
        self.assertEqual(code, 0, err)
        t.assert_outputs(True)
        um1 = (
            "WARNING: unmatched のサミットがある（3 件）: JA/HS-002（S2、35.45,138.95）、"
            "JA/HS-005（S5、35.34,138.745）、JA/HS-006（S6、35.34,138.75）"
        )
        rg1_k2 = rg1(
            "ピーク 35.36058364,138.77030611", "地域・市区町村", "match_status dominant、仮サミットコード ZZ/ZZ-A00"
        )
        sota = f"{t.data}/ref/geojson_v1"
        sn2_line = f"WARNING: SOTA 既存サミット GeoJSON を使わない: {sota}/ja0_v1.geojson: ファイルが無い"
        sn3_line = (
            "WARNING: SOTA 既存サミット GeoJSON の name を読めない Feature を飛ばした: "
            f"{sota}/ja1_v1.geojson: 1 件"
        )
        sn4_line = "WARNING: SOTA 既存サミット GeoJSON の同じコードに違う山岳名がある: JA/HS-001（甲・乙）"
        pt1 = (
            "WARNING: 標高が算出表に無く、ポイントを null にした: ピーク 0 件（なし）；"
            "サミット 2 件（JA/HS-005（AltM=120）、JA/HS-006（AltM=100））；"
            "is_band_change_candidate を false にした matched のピーク 0 件（なし）"
        )
        un1 = [
            "WARNING: 登録変更リストの知らせる行: unreadable_row: 追加の位置が 緯度,経度 の形で読めない: "
            "2026 年の表の 1 行目、アクション 追加、山岳 ID か県名 県、申請者 A、申請日 2026-01-01、問題の値 abc"
            "（全体で 3 件）",
            "WARNING: 登録変更リストの知らせる行: unknown_id: 山岳 ID が SOTA サミットリストに無い: "
            "2026 年の表の 3 行目、アクション 削除、山岳 ID か県名 JA/XX-999、申請者 A、申請日 2026-01-01、"
            "問題の値 JA/XX-999（全体で 3 件）",
            "WARNING: 登録変更リストの知らせる行: unreadable_update: Update の日付が読めない: "
            "2025 年の表、アクション （空）、山岳 ID か県名 （空）、申請者 （空）、申請日 （空）、問題の値 （空）"
            "（全体で 3 件）",
        ]
        assert_marked(
            self, err, [um1, rg1_k2, RG1_S2, sn2_line, sn3_line, sn4_line, pt1, *un1, MT1_PREFIX, mt2_line(t)]
        )
        assert_action(
            self,
            err,
            sn2_line,
            "止まらずに続ける。このファイルのサミットの summit_name_jp は空文字になる。"
            f"ファイルを置き直してから、{t.rerun4}",
        )
        assert_action(
            self,
            err,
            sn3_line,
            "止まらずに続ける。飛ばした Feature の山岳名は使われない。"
            "name が コード(山岳名) の形になっているかを確かめる",
        )
        assert_action(self, err, sn4_line, "止まらずに続ける。該当するコードの summit_name_jp は空文字にした")
        self.assertEqual(
            t.log_lines()[-4:-1],
            [
                "結果の要約: ピーク 4 件（matched 1・ambiguous 0・dominant 1・new 2）、"
                "現役のサミット 6 件（matched 1・ambiguous 0・delete 2・unmatched 3。廃止済みとして除いた 2 件）",
                "結果の要約: 仮サミットコードの数（エリアごと）: JA/HS 2 件、ZZ/ZZ 1 件",
                "結果の要約: 登録変更リスト sota_updatelist_2026.xhtml、申請の行 6 件、取り込んだ申請 4 件、"
                "pending_match が same の候補 2 件・different の候補 1 件、知らせる行 3 件",
            ],
        )

    def test_ut_match_summits_092(self):  # trace: UT-match_summits-092
        t = Launch(self, ("unmatched_summit_threshold = 0",))
        files = scene_084_files()
        files["ref/summitslist.csv"] = (
            replaced(
                self,
                files["ref/summitslist.csv"],
                row("JA/HS-003", "S3", "100", "138.7718", "35.3610", "31/12/2099"),
                row("JA/HS-003", "S3", "800", "138.7718", "35.3610", "31/12/2099"),
            )
            + row("JA/HS-006", "S6", "800", "138.7719", "35.3605", "31/12/2099")
            + "\n"
        )
        t.put(files)
        code, _, err = t.run()
        self.assertEqual(code, 4, err)
        t.assert_outputs(True)
        ao2_s3, um1, rg_084, _, _ = self.lines_084(t)
        ao2_s6 = (
            "WARNING: 確定していないピークの AZ が重なる: JA/HS-006（35.3605,138.7719）: "
            "35.36058364,138.77030611（key_col_resolved=true）、35.36058364,138.77459764（key_col_resolved=false）、"
            "含めた AZ のピーク 35.36058364,138.77030611"
        )
        rg = [
            rg1(
                "ピーク 35.36058364,138.77030611",
                "地域・市区町村",
                "match_status ambiguous、AZ の中のサミット JA/HS-003、JA/HS-006",
            ),
            *rg_084[1:],  # K3、K1 のコル、S2、S3 は 084 と同じ
            rg1("サミット 35.3605,138.7719", "地域・市区町村", "サミット JA/HS-006"),
        ]
        pt1 = (
            "WARNING: 標高が算出表に無く、ポイントを null にした: "
            "ピーク 1 件（35.36058364,138.77459764（peak_elev=140.00））；サミット 0 件（なし）；"
            "is_band_change_candidate を false にした matched のピーク 0 件（なし）"
        )
        mr1 = (
            "WARNING: 1 つの AZ に 2 件以上の登録がある: 2 組（AZ 内の登録 4 件、保留した AZ 外の削除候補 1 件）: "
            "az:JA/HS-001|JA/HS-004（ピーク 35.36058364,138.81322145、AZ 内 JA/HS-001、JA/HS-004、"
            "保留した削除候補 JA/HS-005）；"
            "az:JA/HS-003|JA/HS-006（ピーク 35.36058364,138.77030611、AZ 内 JA/HS-003、JA/HS-006、"
            "保留した削除候補 なし）"
        )
        assert_marked(
            self,
            err,
            [ao2_s3, ao2_s6, um1, *rg, SN1_LINE, pt1, mr1, UN1_LINE, MT1_PREFIX, mt2_line(t), GT1_084],
        )
        self.assertEqual(err.split("\n")[-3:], [GT1_084, f"対処: {gt1_action(t, area=True)}", ""])
        self.assertEqual(
            summary_lines(t, "ピーク"),
            [
                "結果の要約: ピーク 3 件（matched 0・ambiguous 2・dominant 0・new 1）、"
                "現役のサミット 6 件（matched 0・ambiguous 4・delete 1・unmatched 1。廃止済みとして除いた 0 件）"
            ],
        )


def scene_091_files():
    """UT 7.5 091 の入力（起動の場面から替える・足す）。c.ini の [match] は別。"""
    files = scene_files()
    lon_k4, lon_k5 = "138.82500000", "138.82800000"
    k4 = f"35.36058364,{lon_k4},900.00,0.00000000,0.00000000,0.00,900.00,true,-1,3-5338,1,9,unstable"
    k5 = f"35.36058364,{lon_k5},700.00,0.00000000,0.00000000,0.00,700.00,true,-1,3-5338,1,9,unstable"
    files["results/merged_peak.csv"] += f"{k4}\n{k5}\n"
    files["results/merged_peak.geojson"] = zones_text(
        [
            *scene_zone_lines(),
            zone_line(lon_k4, "activation_zone", ("138.8245", "35.3600", "138.8255", "35.3612")),
            zone_line(lon_k4, "delete_zone", ("138.8240", "35.3595", "138.8260", "35.3617")),
            zone_line(lon_k5, "activation_zone", ("138.8275", "35.3600", "138.8285", "35.3612")),
            zone_line(lon_k5, "delete_zone", ("138.8270", "35.3595", "138.8290", "35.3617")),
        ]
    )
    summits = [
        row("JA/HS-003", "S3", "700", "138.765", "35.354", "31/12/2099"),
        row("JA/HS-004", "S4", "700", "138.766", "35.3545", "31/12/2099"),
        row("JA/HS-005", "S5", "120", "138.745", "35.34", "31/12/2099"),
        row("JA/HS-006", "S6", "100", "138.75", "35.34", "31/12/2099"),
        row("JA/HS-090", "S90", "600", "138.95", "35.45", "31/12/2020"),
        row("JA/HS-091", "S91", "600", "138.95", "35.45", "31/12/2020"),
    ]
    files["ref/summitslist.csv"] += "".join(f"{x}\n" for x in summits)
    files["ref/sota_updatelist_2026.xhtml"] = xhtml(
        title(2026),
        upd("2026-10-14"),
        head(),
        app("追加", "県", "", "A 2026/1/1", "abc"),
        app("削除", "JA/HS-003", "", "A 2026/1/1", ""),
        app("削除", "JA/XX-999", "", "A 2026/1/1", ""),
        app("変更", "JA/HS-004", "1400", "A 2026/1/1", ""),
        app("追加", "県", "", "A 2026/1/1", "35.3606,138.8250"),
        app("削除", "JA/HS-002", "", "A 2026/1/1", ""),
        title(2025),
        head(),
    )
    sota = {1: [nf("x")], 2: [nf("JA/HS-001(甲)"), nf("JA/HS-001(乙)")]}  # ja0 は置かない
    for n in range(1, 10):
        files[f"ref/geojson_v1/ja{n}_v1.geojson"] = json.dumps(
            {"type": "FeatureCollection", "features": sota.get(n, [])}, ensure_ascii=False
        )
    return files


def xs2_action(t: Launch) -> str:
    """UT 7.5 088 の XS2 の 2 行目（対処: の後）。"""
    return (
        "当たった列の値の出どころの入力のファイル"
        "（summit_code・dominant_peak_code・summit_name は SOTA サミットリスト CSV、"
        "summit_name_jp は SOTA 既存サミット GeoJSON）を確かめて直してから、"
        f"{t.rerun4}。列が municipality か region_name のとき（行政区域データの値）と、"
        "理由が仮サミットコードで始まるとき（地域の GeoJSON の assoc・area_code から作る値）は、"
        "直さず、プログラムの欠陥として起票して調べる。このメッセージを添える"
    )


def scene_087_files():
    """UT 7.5 087 の入力（起動の場面から替える・足す）。"""
    files = scene_files()
    files["boundaries/regions.geojson"] = None
    k0 = "35.36058364,138.76601458,140.00,0.00000000,0.00000000,,,false,1,3-5338,1,9,unstable"
    rows = [k0, ROW_K2]
    lines = [
        zone_line("138.76601458", "activation_zone", ("138.7640", "35.3586", "138.7690", "35.3626")),
        zone_line("138.76601458", "delete_zone", ("138.7600", "35.3526", "138.7760", "35.3686")),
        *scene_zone_lines(),
    ]
    for i in range(1, 101):
        lon = str(decimal.Decimal("138.77030611") + i * decimal.Decimal("0.00004292"))
        rows.append(f"35.36058364,{lon},800.00,0.00000000,0.00000000,0.00,800.00,true,-1,3-5338,1,9,unstable")
        lines.append(zone_line(lon, "activation_zone", ("139.5000", "36.0000", "139.5010", "36.0010")))
        lines.append(zone_line(lon, "delete_zone", ("139.4990", "35.9990", "139.5020", "36.0020")))
    rows.append(ROW_K1)
    files["results/merged_peak.csv"] = "\n".join([MERGED_HEADER, *rows]) + "\n"
    files["results/merged_peak.geojson"] = zones_text(lines)
    files["ref/summitslist.csv"] = summits_text(
        row("JA/HS-001", "S1", "1500", "138.8142", "35.3610", "31/12/2099"),
        row("JA/HS-002", "S2", "600", "138.95", "35.45", "31/12/2099"),
        row("JA/HS-003", "S3", "1000", "138.7686", "35.3610", "31/12/2099"),
    )
    return files


PNG_1X1 = bytes.fromhex(
    "89504e470d0a1a0a0000000d49484452000000010000000108000000003a7e9b550000000a4944415478da6360000000020001e527defc"
    "0000000049454e44ae426082"
)


def basic_080_files():
    """UT 7.5 の「基本の入力」（UT-match_summits-080）。起動の場面のファイルは置かない。"""
    p1 = "35.36058364,138.72739077,1500.00,35.34308245,138.74884844,1000.00,500.00,true,20,3-5338,1,1,confirmed"
    p2 = "35.36058364,138.77030611,1400.00,35.34308245,138.74884844,1000.00,400.00,true,20,3-5338,1,1,confirmed"
    y = ("35.36049614276988", "35.36067113569001")  # AZ の南北
    y_dz = ("35.360216153308784", "35.36095112357335")  # delete判定ゾーンの南北
    boxes = [
        ("138.72739077", "activation_zone", ("138.7272834777832", y[0], "138.7274980545044", y[1])),
        ("138.72739077", "delete_zone", ("138.7269401550293", y_dz[0], "138.7278413772583", y_dz[1])),
        ("138.77030611", "activation_zone", ("138.77019882202148", y[0], "138.77041339874268", y[1])),
        ("138.77030611", "delete_zone", ("138.76985549926758", y_dz[0], "138.77075672149658", y_dz[1])),
    ]
    lines = [zone_line(lon, kind, box) for lon, kind, box in boxes]
    west = {"type": "Polygon", "coordinates": [ring(138.0, 35.33333333, 138.75, 36.0)]}
    east = {"type": "Polygon", "coordinates": [ring(138.75, 35.33333333, 139.0, 36.0)]}
    files = {
        "results/merged_peak.csv": "\n".join([MERGED_HEADER, p1, p2]) + "\n",
        "results/merged_peak.geojson": zones_text(lines),
        "ref/summitslist.csv": (
            "SOTA Summits List (Date=01/10/2026)\n"
            "SummitCode,SummitName,AltM,Latitude,Longitude,ValidTo\n"
            "JA/SO-001,Test Peak,1500,35.36058364,138.72739077,31/12/2099\n"
        ),
        "ref/sota_updatelist_2026.xhtml": xhtml(title(2026), upd("2026-10-14"), head()),
        "boundaries/regions.geojson": geojson_text(
            collection(
                feature(region_props("JA", "SO", "静岡県"), west), feature(region_props("JA", "YN", "山梨県"), east)
            )
        ),
        "boundaries/municipalities.geojson": geojson_text(
            collection(
                feature(municipality_props("試験町", "19999"), east),
                feature(municipality_props("試験市", "22999"), west),
            )
        ),
        "tiles/15/1/a.png": PNG_1X1,
    }
    for n in range(10):
        features = [nf("JA/SO-001(試験山)")] if n == 2 else []
        files[f"ref/geojson_v1/ja{n}_v1.geojson"] = json.dumps(
            {"type": "FeatureCollection", "features": features}, ensure_ascii=False
        )
    return files


OLD_OUTPUTS = ("merged_summit.geojson", "merged_summit.xlsx", "merged_viewer.html", "merged_viewer_data.js")
STATE_CHECK_REFS = "点検だけの起動なので、merged_summit.geojson と merged_summit.xlsx には触れていない"
NO_ITEMS = "まだ数えたものが無い"


class CheckRefsTest(unittest.TestCase):
    """UT 7.5 の 093・094（--check-refs）。"""

    def prepare(self, changes=None, match_lines=()):
        """起動の場面に changes を重ね、前回の出力を置く。(Launch, 起動の前の results/) を返す。"""
        t = Launch(self, match_lines)
        files = scene_files()
        files.update(changes or {})
        t.put(files)
        for name in OLD_OUTPUTS:
            write_file(f"{t.results}/{name}", f"old-{name}")
        return t, snapshot(t.results)

    def run_check(self, t):
        return t.run_with(["--config", t.config, "--check-refs"])

    def assert_ok(self, t, before, code, out, err, sm5):
        self.assertEqual(code, 0, err)
        self.assertEqual(err, "")
        lines = out.split("\n")[:-1]
        self.assertEqual(lines[0], f"開始: match_summits --config {t.config} --check-refs")
        self.assertEqual(lines[1], f"設定ファイル: {t.config}")
        keys = [x.split(" = ")[0] for x in lines[2:-2]]
        paths = ["設定: [paths] data_dir", "設定: [paths] log_dir"]
        match = ("sota_geojson_version", "provisional_code_max_prefix", "unmatched_summit_threshold")
        self.assertEqual(keys, paths + [f"設定: [match] {key}" for key in match], lines)
        self.assertEqual(lines[-2], sm5)
        assert_last_log(self, lines[-1], 0)
        self.assertEqual(summary_lines(t, ""), [sm5])
        self.assertEqual([x for x in t.log_lines() if x.startswith("WARNING: ")], [])
        self.assertEqual(snapshot(t.results), before)

    def assert_stopped(self, t, before, code, err, what, action, items):
        """1 組の ERROR:・対処:、SM4、前回の出力。what が Prefix なら 1 行目は前方一致。"""
        self.assertEqual(code, 1, err)
        lines = err.split("\n")
        self.assertEqual(len(lines), 3, err)
        assert_marked(self, err, [what if isinstance(what, Prefix) else f"ERROR: {what}"])
        self.assertEqual(lines[1:], [f"対処: {action}", ""])
        self.assertEqual(summary_lines(t, ""), [sm4(items, STATE_CHECK_REFS)])
        self.assertEqual(snapshot(t.results), before)

    def test_ut_match_summits_093(self):  # trace: UT-match_summits-093
        summits_base = scene_files()["ref/summitslist.csv"]
        no_valid_to = summits_base.replace(",ValidTo", "")
        bad_updatelist = SCENE_UPDATELIST.replace("アクション", "種別")
        broken = "<html><body>"
        retired = row("JA/HS-003", "S3", "100", "138.7718", "35.3610", "01/01/2001")
        ignored_broken = {
            "results/merged_peak.csv": "x",
            "results/merged_peak.geojson": "x",
            "boundaries/regions.geojson": "x",
            "boundaries/municipalities.geojson": "x",
            "ref/summitslist.csv": summits_base + retired + "\n",
        }
        counted = "現役のサミット 2 件（廃止済みとして除いた 0 件）"

        def sm5(active, retired_count, name, rows):
            return (
                "結果の要約: 突合用の 2 つのファイルを確かめた。SOTA サミットリスト CSV の基準日 2026-10-18、"
                f"現役のサミット {active} 件（廃止済みとして除いた {retired_count} 件）、登録変更リスト {name}、"
                f"申請の行 {rows} 件"
            )

        with self.subTest("a"):
            t, before = self.prepare(ignored_broken)
            code, out, err = self.run_check(t)
            self.assert_ok(t, before, code, out, err, sm5(2, 1, "sota_updatelist_2026.xhtml", 2))

        def paths(t):
            return f"{t.data}/ref/summitslist.csv", f"{t.data}/ref/sota_updatelist_2026.xhtml"

        def summits_advice_of(t):
            return f"SOTA サミットリスト CSV を提供元から落とし直して {paths(t)[0]} に置いてから、{RERUN}"

        def update_advice_of(t):
            return t.update_advice.replace(t.rerun4, RERUN)

        def unreadable_advice_of(t):
            return (
                f"{paths(t)[0]} の読み取りの権限と、UTF-8 で保存されていることを確かめるか、"
                f"提供元から落とし直して {paths(t)[0]} に置いてから、{RERUN}"
            )

        ss3 = "SOTA サミットリスト CSV の書式が違う: {}: 見出しに列 ValidTo が無い"
        stops = {
            "b": ({"ref/summitslist.csv": no_valid_to}, lambda t: ss3.format(paths(t)[0]), summits_advice_of, NO_ITEMS),
            "c": (
                {"ref/summitslist.csv": summits_base.encode("utf-8") + b"\xff"},
                lambda t: f"SOTA サミットリスト CSV を読めない: {paths(t)[0]}: UTF-8 として読めない",
                unreadable_advice_of,
                NO_ITEMS,
            ),
            "d": (
                {"ref/sota_updatelist_2026.xhtml": bad_updatelist},
                lambda t: f"{UX4_HEAD}{paths(t)[1]}: 2026 年の表に見出しの行（アクション のセルを持つ行）が無い",
                update_advice_of,
                counted,
            ),
            "f": (
                {"ref/summitslist.csv": no_valid_to, "ref/sota_updatelist_2026.xhtml": bad_updatelist},
                lambda t: ss3.format(paths(t)[0]),
                summits_advice_of,
                NO_ITEMS,
            ),
            "g": (
                {"ref/sota_updatelist_2026.xhtml": None},
                lambda t: (
                    f"登録変更リストが無い: {t.data}/ref（ファイル名が sota_updatelist_<4 桁の年>.xhtml の形のもの）"
                ),
                update_advice_of,
                counted,
            ),
            "i": (
                {"ref/sota_updatelist_2026.xhtml": broken, "ref/sota_updatelist_2025.xhtml": SCENE_UPDATELIST},
                lambda t: Prefix(f"ERROR: {UX3_HEAD}{paths(t)[1]}: "),
                update_advice_of,
                counted,
            ),
        }
        bad_altm = row("JA/HS-003", "S3", "x", "138.7718", "35.3610", "31/12/2099")
        same_code = row("JA/HS-001", "S1", "1500", "138.8142", "35.3610", "01/01/2001")
        stops["l"] = (
            {"ref/summitslist.csv": None},
            lambda t: f"SOTA サミットリスト CSV が無い: {paths(t)[0]}",
            summits_advice_of,
            NO_ITEMS,
        )
        stops["m"] = (
            {"ref/summitslist.csv": summits_base + bad_altm + "\n"},
            lambda t: f"SOTA サミットリスト CSV の値が読めない: {paths(t)[0]}: 5 行目の AltM が 整数として読めない: x",
            summits_advice_of,
            NO_ITEMS,
        )
        stops["n"] = (
            {"ref/summitslist.csv": summits_base + same_code + "\n"},
            lambda t: (
                "SOTA サミットリスト CSV に同じ SummitCode の行が 2 つ以上ある: "
                f"{paths(t)[0]}: JA/HS-001（3、5 行目）"
            ),
            summits_advice_of,
            NO_ITEMS,
        )
        for label, (changes, what, action, items) in stops.items():
            with self.subTest(label):
                t, before = self.prepare(changes)
                code, out, err = self.run_check(t)
                self.assert_stopped(t, before, code, err, what(t), action(t), items)

        with self.subTest("e"):
            if os.geteuid() == 0:
                self.skipTest("root は権限 0 のファイルも読める")
            t, before = self.prepare()
            path = paths(t)[1]
            os.chmod(path, 0)
            self.addCleanup(os.chmod, path, 0o644)
            code, out, err = self.run_check(t)
            what = f"登録変更リストを読めない: {path}: Permission denied"
            action = f"{path} の読み取りの権限を確かめてから、{RERUN}"
            self.assert_stopped(t, before, code, err, what, action, counted)
        with self.subTest("h"):
            three_rows = xhtml(
                title(2026),
                upd("2026-10-14"),
                head(),
                app("追加", "県", "", "A 2026/1/1", "abc"),
                app("変更", "JA/HS-001", "1400", "B 2026/10/1", ""),
                app("追加", "県", "", "C 2026/10/2", ""),
            )
            changes = {"ref/sota_updatelist_2026.xhtml": three_rows, "ref/sota_updatelist_2025.xhtml": broken}
            t, before = self.prepare(changes)
            code, out, err = self.run_check(t)
            self.assert_ok(t, before, code, out, err, sm5(2, 0, "sota_updatelist_2026.xhtml", 3))
        with self.subTest("j"):
            summits = summits_text(
                row("JA/HS-001", "S1", "1500", "138.8142", "35.3610", "01/01/2001"),
                row("JA/HS-002", "S2", "600", "138.95", "35.45", "01/01/2001"),
            )
            empty = xhtml(title(2026), upd("2026-10-14"), head())
            t, before = self.prepare({"ref/summitslist.csv": summits, "ref/sota_updatelist_2026.xhtml": empty})
            code, out, err = self.run_check(t)
            self.assert_ok(t, before, code, out, err, sm5(0, 2, "sota_updatelist_2026.xhtml", 0))
        with self.subTest("k"):  # 日本語山名と境界の GeoJSON、ピーク候補の CSV と GeoJSON を読まない
            t, before = self.prepare(ignored_broken, ("sota_geojson_version = 1",))
            calls = f"{t.tmp}/calls"  # 呼ばれたら名前を足す（呼んで例外を捨てても残る）
            body = (
                "import cmp5_common, match_summits\n"
                "def fake(name):\n"
                "    def called(*args, **kwargs):\n"
                f"        with open({calls!r}, 'a') as f:\n"
                "            f.write(name + '\\n')\n"
                "        raise AssertionError(name)\n"
                "    return called\n"
                "for module, name in (\n"
                "    (match_summits, 'read_sota_names'),\n"
                "    (match_summits, 'read_boundaries'),\n"
                "    (cmp5_common, 'read_merged_peak'),\n"
                "    (cmp5_common, 'read_zone_features'),\n"
                "):\n"
                "    setattr(module, name, fake(name))"
            )
            code, out, err = t.run_driver(body, args=("--check-refs",))
            self.assert_ok(t, before, code, out, err, sm5(2, 1, "sota_updatelist_2026.xhtml", 2))
            self.assertFalse(os.path.exists(calls))

    def test_ut_match_summits_094(self):  # trace: UT-match_summits-094
        inside = (
            "import os, signal, match_summits\n"
            "real = match_summits.find_updatelist\n"
            "def fake(*args, **kwargs):\n"
            "    os.kill(os.getpid(), signal.SIGTERM)\n"
            "    return real(*args, **kwargs)\n"
            "match_summits.find_updatelist = fake"
        )
        before_return = (
            "import os, signal, match_summits\n"
            "real = match_summits.read_summits_list\n"
            "def fake(*args, **kwargs):\n"
            "    result = real(*args, **kwargs)\n"
            "    os.kill(os.getpid(), signal.SIGTERM)\n"
            "    return result\n"
            "match_summits.read_summits_list = fake"
        )
        counted = "現役のサミット 2 件（廃止済みとして除いた 0 件）"
        for label, body, items in (("a", inside, counted), ("b", before_return, NO_ITEMS)):
            with self.subTest(label):
                t, before = self.prepare()
                code, _, err = t.run_driver(body, args=("--check-refs",))
                self.assertEqual(code, 143, err)
                self.assertEqual([x for x in err.split("\n") if x.startswith("ERROR:")], [])
                log = t.log_lines()
                self.assertEqual(log[-2], sm4(items, STATE_CHECK_REFS))
                assert_last_log(self, log[-1], None, "SIGTERM")
                self.assertEqual(snapshot(t.results), before)


def snapshot(root: str) -> dict[str, bytes | None]:
    """root の下のディレクトリ（値 None）とファイル（値はバイト列）の相対パスの一覧。"""
    found: dict[str, bytes | None] = {}
    for base, dirs, names in os.walk(root):
        for d in dirs:
            found[os.path.relpath(os.path.join(base, d), root)] = None
        for n in names:
            path = os.path.join(base, n)
            found[os.path.relpath(path, root)] = Path(path).read_bytes()
    return found


if __name__ == "__main__":
    unittest.main()
