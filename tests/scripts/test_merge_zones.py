"""scripts/merge_zones.py の単体テスト（UT 7.3 per-mesh ピーク候補 GeoJSON の統合）の関数のケース 001〜016。

期待値は LLD 2.1.4・2.2・7.3 と UT 7.3 と HLD 4.16.2 から写した値で、merge_zones の定数や出力から写していない。
"""

import contextlib
import errno
import importlib
import io
import os
import re
import shlex
import shutil
import signal
import subprocess
import sys
import tempfile
import time
import unittest
from pathlib import Path
from unittest import mock

ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(ROOT / "scripts"))
merge_zones = importlib.import_module("merge_zones")
cmp5_common = importlib.import_module("cmp5_common")
common = importlib.import_module("common")

JN = cmp5_common.JsonNumber

CHILD_LIMIT = 60.0  # 子が終わるのを待つ上限（秒。UT 1.2「待ちの上限」）
RECOVER_LIMIT = 5.0  # 止めた後の回収の上限（秒）

MESH_ACTION = "--mesh に、4 桁のメッシュコードか、メッシュコードを 1 行 1 件で書いたファイルのパスを渡す"
ZA1_ACTION = "merge_zones は run_pipeline が起動する内部の起動口。使える名前は --config・--mesh（値は次の引数で渡す）"
REDO = "scripts/run_pipeline.sh を --phase なしで起動して、フェーズ2 から通しでやり直す"

# UT 7.3 の「merged_peak.csv の行」（13 列）
HEADER = ",".join(
    (
        "peak_lat",
        "peak_lon",
        "peak_elev",
        "col_lat",
        "col_lon",
        "col_elev",
        "prominence",
        "key_col_resolved",
        "col_margin_px",
        "analysis_id",
        "analysis_count",
        "expected_count",
        "stability",
    )
)
ROW_U = "35.36058364,138.72739077,1500.00,0.00000000,0.00000000,,,false,1,3-5338,1,9,unstable"
ROW_S = "35.36058364,138.77030611,800.00,0.00000000,0.00000000,0.00,800.00,true,-1,3-5338,1,9,unstable"
ROW_L = "35.36058364,138.81322145,1500.00,35.34308245,138.74884844,1000.00,500.00,true,20,3-5338,1,9,unstable"
ROW_P = "35.36058364,138.72739077,1500.00,35.34308245,138.74884844,1000.00,500.00,true,20,3-5338,1,9,unstable"
ROW_S2 = "35.36058364,138.77030611,800.00,35.34308245,138.74884844,1000.00,500.00,true,20,3-5338,1,9,unstable"
ROW_M1 = ROW_P  # 行 L の座標を G0 にしたもの
# 行 L の座標を E1000 にしたもの
ROW_M2 = "35.36058364,138.77030611,1500.00,35.34308245,138.74884844,1000.00,500.00,true,20,3-5338,1,9,unstable"
ROW_M3 = ROW_L  # 行 L の座標を E2000 にしたもの

# 画素（UT 7.3 の末尾の注）
PIX_G0 = (7426886, 3312429)
PIX_E10 = (7426896, 3312429)
PIX_E1000 = (7427886, 3312429)
PIX_E2000 = (7428886, 3312429)

AZ = cmp5_common.ACTIVATION_ZONE
DZ = cmp5_common.DELETE_ZONE

ZONE_COLUMNS = cmp5_common.MERGED_PEAK_ZONE_COLUMNS


def make_tmp(test: unittest.TestCase) -> str:
    """一時のディレクトリを作って絶対パスを返す。テストの後に消す。"""
    tmp = tempfile.TemporaryDirectory()
    test.addCleanup(tmp.cleanup)
    return os.path.abspath(tmp.name)


def write_file(path: str, data: bytes | str) -> str:
    """ファイルを書いてパスを返す。str は UTF-8 で、改行を変えずに書く。"""
    Path(path).write_bytes(data.encode("utf-8") if isinstance(data, str) else data)
    return path


def with_analysis_id(row: str, analysis_id: str) -> str:
    """10 列目の analysis_id だけを替える。"""
    cols = row.split(",")
    cols[9] = analysis_id
    return ",".join(cols)


def replace_cols(row: str, **changes: str) -> str:
    """列の名前で値を替える。"""
    names = HEADER.split(",")
    cols = row.split(",")
    for name, value in changes.items():
        cols[names.index(name)] = value
    return ",".join(cols)


def peak_table(test: unittest.TestCase, *rows: str) -> dict:
    """merged_peak.csv に書いて、読んで画素の表にする。"""
    tmp = make_tmp(test)
    path = write_file(os.path.join(tmp, "merged_peak.csv"), HEADER + "\n" + "".join(r + "\n" for r in rows))
    return cmp5_common.index_peaks_by_pixel(cmp5_common.read_merged_peak(path, ZONE_COLUMNS))


def zone(pixel: tuple[int, int], kind: str, n: int, area_complete: bool = True) -> "cmp5_common.ZoneFeature":
    """ゾーンの Feature。geometry の R(n) で見分ける。"""
    geometry = {
        "type": "Polygon",
        "coordinates": [[[JN(str(n)), JN("0")], [JN(str(n)), JN("1")], [JN(str(n)), JN("2")], [JN(str(n)), JN("0")]]],
    }
    lon = {PIX_G0: "138.72739077", PIX_E10: "138.72781992", PIX_E1000: "138.77030611", PIX_E2000: "138.81322145"}[pixel]
    if kind == cmp5_common.DELETE_ZONE:
        style = {"_color": "#ef6c00", "_weight": JN("2"), "_opacity": JN("1"), "_fill": False}
    else:
        style = {
            "_color": "#2e7d32",
            "_weight": JN("1"),
            "_opacity": JN("1"),
            "_fillColor": "#2e7d32",
            "_fillOpacity": JN("0.3"),
        }
    properties = {
        "peak_lat": JN("35.36058364"),
        "peak_lon": JN(lon),
        "feature_type": kind,
        "area_complete": area_complete,
    } | style
    return cmp5_common.ZoneFeature(n, kind, pixel, area_complete, geometry, properties)


class SameProcessTest(unittest.TestCase):
    """UT 7.3 の「同じプロセス」。"""

    def setUp(self):
        merge_zones._config_opt = ""
        merge_zones._replacing = False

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
        """止まらず戻り、標準出力と標準エラー出力が空であることを照らして、戻り値を返す。"""
        code, result, out, err = self.call(func, *args)
        self.assertIsNone(code, err)
        self.assertEqual(out, "")
        self.assertEqual(err, "")
        return result

    def assert_stops(self, func, args, code, what, action):
        """終了コードと、標準エラー出力の 2 行を照らして、標準出力を返す。"""
        got, _, out, err = self.call(func, *args)
        self.assertEqual(got, code, err)
        self.assertEqual(err, f"ERROR: {what}\n対処: {action}\n")
        return out


class ParseArgsTest(SameProcessTest):
    def test_ut_merge_zones_001(self):  # trace: UT-merge_zones-001
        tmp = make_tmp(self)
        mesh_file = write_file(os.path.join(tmp, "m.txt"), "5338\n5339\n")
        args = merge_zones._Args
        cases = (
            ("a", ["--config", "/a.ini"], args("/a.ini", None)),
            ("b", ["--mesh", "5338", "--config", "/a.ini"], args("/a.ini", {"5338"})),
            ("c", ["--config", "/a.ini", "--mesh", mesh_file], args("/a.ini", {"5338", "5339"})),
        )
        for label, argv, want in cases:
            with self.subTest(label):
                got = self.assert_returns(merge_zones._parse_args, argv)
                self.assertEqual(got, want)
                self.assertEqual(got.config, want.config)
                self.assertEqual(got.mesh_codes, want.mesh_codes)

    def test_ut_merge_zones_002(self):  # trace: UT-merge_zones-002
        def unknown(arg):
            return f"merge_zones の知らない引数: {arg}", ZA1_ACTION

        def missing(option):
            return f"{option} の値が無い", f"{option} の後に値を渡す"

        def twice(option):
            return f"{option} を 2 回渡した", f"{option} は 1 回だけ渡す"

        def relative(value):
            return f"--config のパスが絶対パスでない: {value}", "--config に設定ファイルの絶対パスを渡す"

        cases = (
            ("a", [], ("--config が無い", "--config と設定ファイルの絶対パスを渡す")),
            ("b", ["--config"], missing("--config")),
            ("c", ["--config", "a.ini"], relative("a.ini")),
            ("d", ["--config", "/a", "--config", "/b"], twice("--config")),
            ("e", ["--config", "/a", "--check-land-peaks"], unknown("--check-land-peaks")),
            ("f", ["--config=/a"], unknown("--config=/a")),
            ("g", ["--config", "/a", "--mesh", ""], ("--mesh の値が空", MESH_ACTION)),
            ("h", ["--config", ""], relative("''")),
            ("i", ["--mesh", "5338", "--mesh", "5339", "--config", "/a"], twice("--mesh")),
            ("k", ["--config", "/a", "x"], unknown("x")),
            ("l", ["--config", "/a", "--help"], unknown("--help")),
            ("m", ["--config", "/a", "--"], unknown("--")),
            ("n", ["--config", "/a", ""], unknown("''")),
            ("o", ["--config", "/a", "--config"], twice("--config")),
        )
        for label, argv, (what, action) in cases:
            with self.subTest(label):
                out = self.assert_stops(merge_zones._parse_args, (argv,), 2, what, action)
                self.assertEqual(out, "")
        with self.subTest("j"):
            tmp = make_tmp(self)
            self.addCleanup(os.chdir, os.getcwd())  # 後始末は逆順なので、<tmp> を消す前に戻る
            os.chdir(tmp)
            out = self.assert_stops(
                merge_zones._parse_args,
                (["--mesh", "--x", "--config", "/a.ini"],),
                2,
                f"--mesh のファイルが無い: {os.path.join(os.getcwd(), '--x')}",
                MESH_ACTION,
            )
            self.assertEqual(out, "")


class SelectFilesTest(SameProcessTest):
    def test_ut_merge_zones_003(self):  # trace: UT-merge_zones-003
        tmp = make_tmp(self)
        csv_dir = os.path.join(tmp, "csv")
        os.mkdir(csv_dir)
        for name in (
            "3-5338.geojson",
            "3-5339.geojson",
            "4-5338-NW.geojson",
            "5338.geojson",
            "3-5338-old.geojson",
            "3-5338.GEOJSON",
            "3-5338.csv",
            "3-5340.geojson.tmp",
        ):
            write_file(os.path.join(csv_dir, name), "x")
        os.makedirs(os.path.join(tmp, "real", "child"))
        os.symlink(os.path.join(tmp, "real", "child"), os.path.join(tmp, "link"))
        os.makedirs(os.path.join(tmp, "real", "csv2"))
        write_file(os.path.join(tmp, "real", "csv2", "3-5437.geojson"), "x")
        zf = merge_zones.ZoneFile
        with self.subTest("a"):
            got = self.assert_returns(merge_zones.select_zone_geojson_files, csv_dir, None)
            self.assertEqual(
                got,
                [
                    zf(os.path.join(csv_dir, "3-5338.geojson"), "3-5338"),
                    zf(os.path.join(csv_dir, "3-5339.geojson"), "3-5339"),
                ],
            )
            self.assertTrue(all(os.path.isabs(f.path) for f in got))
        with self.subTest("b"):
            got = self.assert_returns(merge_zones.select_zone_geojson_files, csv_dir, {"5338", "5340"})
            self.assertEqual(got, [zf(os.path.join(csv_dir, "3-5338.geojson"), "3-5338")])
        with self.subTest("c"):
            got = self.assert_returns(merge_zones.select_zone_geojson_files, os.path.join(tmp, "none"), None)
            self.assertEqual(got, [])
        with self.subTest("d"):
            bad = os.path.join(csv_dir, "3-5338.csv")
            self.assert_stops(
                merge_zones.select_zone_geojson_files,
                (bad, None),
                1,
                f"per-mesh ピーク候補 GeoJSON の置き場を読めない: {bad}: {os.strerror(errno.ENOTDIR)}",
                f"{bad} の権限を確かめてから、{REDO}",
            )
        with self.subTest("e"):
            via = os.path.join(tmp, "link", "..", "csv2")
            got = self.assert_returns(merge_zones.select_zone_geojson_files, via, None)
            self.assertEqual(got, [zf(os.path.join(tmp, "link", "..", "csv2", "3-5437.geojson"), "3-5437")])
            self.assertEqual(got[0].path, tmp + "/link/../csv2/3-5437.geojson")


class CheckLexemesTest(SameProcessTest):
    def test_ut_merge_zones_004(self):  # trace: UT-merge_zones-004
        tmp = make_tmp(self)
        path = os.path.join(tmp, "merged_peak.csv")

        def table_of(row: str, **changes: str) -> dict:
            values = dict(zip(HEADER.split(","), replace_cols(row, **changes).split(","), strict=True))
            values = {k: values[k] for k in ZONE_COLUMNS}
            return {PIX_G0: cmp5_common.MergedPeakRow(path, 2, values)}

        def zn1(column: str, value: str):
            return (
                f"merged_peak.csv の書式が違う: {path}: 2 行目の {column} が JSON の数の書き方でない: {value}",
                REDO,
            )

        cases = (
            ("a", table_of(ROW_P), None),
            ("b", table_of(ROW_P, peak_lat="+35.36058364"), zn1("peak_lat", "+35.36058364")),
            ("c", table_of(ROW_P, peak_lon="0138.72739077"), zn1("peak_lon", "0138.72739077")),
            ("d", table_of(ROW_P, col_lon="+138.74884844"), zn1("col_lon", "+138.74884844")),
            ("e", table_of(ROW_U, col_lat="+35.34308245", col_lon="+138.74884844"), None),
            ("f", table_of(ROW_S, col_lat="-0.0", col_lon="+0.00000000"), None),
            ("g", table_of(ROW_P, col_lat="+0", col_lon="+138.74884844"), None),
            ("h", table_of(ROW_P, col_lat="+35.34308245", col_lon="+0"), None),
        )
        for label, table, want in cases:
            with self.subTest(label):
                if want is None:
                    self.assertIsNone(self.assert_returns(merge_zones._check_peak_lexemes, table))
                else:
                    out = self.assert_stops(merge_zones._check_peak_lexemes, (table,), 1, *want)
                    self.assertEqual(out, "")


class PickZonesTest(SameProcessTest):
    def test_ut_merge_zones_005(self):  # trace: UT-merge_zones-005
        ids = ("3-5338", "3-5339", "3-5438")
        cases = (
            ("a", "3-5339", (True, True, True), (True, True, True), "3-5339", "3-5339"),
            ("b", "3-5339", (True, False, True), (True, False, True), "3-5338", "3-5338"),
            ("c", "3-5339", (False, False, False), (False, False, False), "3-5339", "3-5339"),
            ("d", "3-5339", (False, False, True), (True, False, True), "3-5438", "3-5338"),
            ("e", "4-5338-NW", (False, True, True), (False, True, True), "3-5339", "3-5339"),
        )
        for label, rep_id, az_flags, dz_flags, want_az, want_dz in cases:
            peaks = peak_table(self, with_analysis_id(ROW_P, rep_id))
            for order_name, order in (("forward", (0, 1, 2)), ("reverse", (2, 1, 0))):
                with self.subTest(label, order=order_name):
                    files = {}
                    for i, analysis_id in enumerate(ids):
                        n = 10 * (i + 1)
                        files[analysis_id] = [
                            zone(PIX_G0, AZ, n + 1, az_flags[i]),
                            zone(PIX_G0, DZ, n + 2, dz_flags[i]),
                        ]
                    candidates: dict = {}
                    for i in order:
                        got = self.assert_returns(merge_zones.pick_zones, peaks, candidates, files[ids[i]], ids[i])
                        self.assertIs(got, candidates)
                    self.assertEqual(set(candidates), {(PIX_G0, AZ), (PIX_G0, DZ)})
                    for kind, want in ((AZ, want_az), (DZ, want_dz)):
                        choice = candidates[(PIX_G0, kind)]
                        self.assertEqual(choice.analysis_id, want)
                        self.assertIs(choice.zone, files[want][0 if kind == AZ else 1])

    def test_ut_merge_zones_006(self):  # trace: UT-merge_zones-006
        peaks = peak_table(self, ROW_P)
        zones = [zone(PIX_G0, AZ, 1), zone(PIX_E10, AZ, 2), zone(PIX_E10, DZ, 3)]
        got = self.assert_returns(merge_zones.pick_zones, peaks, {}, zones, "3-5338")
        self.assertEqual(list(got), [(PIX_G0, AZ)])


class CheckCompleteTest(SameProcessTest):
    def test_ut_merge_zones_007(self):  # trace: UT-merge_zones-007
        peaks = peak_table(self, ROW_M1, ROW_M2, ROW_M3)
        self.assertEqual(list(peaks), [PIX_G0, PIX_E1000, PIX_E2000])
        choice = merge_zones.ZoneChoice
        candidates_a = {
            (PIX_G0, AZ): choice(zone(PIX_G0, AZ, 1), "3-5338"),
            (PIX_E2000, AZ): choice(zone(PIX_E2000, AZ, 2), "3-5338"),
            (PIX_E2000, DZ): choice(zone(PIX_E2000, DZ, 3), "3-5338"),
        }
        candidates_b = dict(candidates_a)
        for pix, kind, n in ((PIX_G0, DZ, 4), (PIX_E1000, AZ, 5), (PIX_E1000, DZ, 6)):
            candidates_b[(pix, kind)] = choice(zone(pix, kind, n), "3-5338")
        with self.subTest("a"):
            out = self.assert_stops(
                merge_zones.check_zones_complete,
                (peaks, candidates_a),
                1,
                "ゾーンの欠けたピークがある: 35.36058364,138.72739077 の delete_zone（代表行の analysis_id 3-5338）、"
                "35.36058364,138.77030611 の activation_zone・delete_zone（代表行の analysis_id 3-5338）",
                REDO,
            )
            self.assertEqual(out, "")
        with self.subTest("b"):
            self.assertIsNone(self.assert_returns(merge_zones.check_zones_complete, peaks, candidates_b))


# HLD 4.16.2 の表のスタイル（属性の順）
LINK_STYLE = {"_color": "#616161", "_weight": JN("2"), "_opacity": JN("1")}
COL_STYLE = {
    "_markerType": "CircleMarker",
    "_radius": JN("5"),
    "_color": "#ffffff",
    "_weight": JN("1"),
    "_opacity": JN("1"),
    "_fillColor": "#1565c0",
    "_fillOpacity": JN("1"),
}


def peak_style(fill: str) -> dict:
    return {
        "_markerType": "CircleMarker",
        "_radius": JN("6"),
        "_color": "#ffffff",
        "_weight": JN("1"),
        "_opacity": JN("1"),
        "_fillColor": fill,
        "_fillOpacity": JN("1"),
    }


class BuildFeaturesTest(SameProcessTest):
    def check(self, rows: tuple[str, ...], pixel_order: list[tuple[int, int]], col_pixels: set[tuple[int, int]]):
        """rows の順の表で組み立て、Feature の全体を並びと中身で照らして返す。"""
        peaks = peak_table(self, *rows)
        self.assertEqual(list(peaks), pixel_order)
        candidates = {}
        n = 0
        for pix in peaks:
            for kind in (AZ, DZ):
                n += 1
                candidates[(pix, kind)] = merge_zones.ZoneChoice(zone(pix, kind, n), "3-5338")
        features = self.assert_returns(merge_zones.build_peak_features, peaks, candidates)
        count, links = len(rows), len(col_pixels)
        want_types = [DZ] * count + [AZ] * count + ["peak_col_link"] * links + ["key_col"] * links + ["peak"] * count
        self.assertEqual([f["properties"]["feature_type"] for f in features], want_types)
        pos = 0
        for kind in (DZ, AZ):
            for pix in pixel_order:
                f = features[pos]
                pos += 1
                self.assertEqual(list(f), ["type", "properties", "geometry"])
                self.assertEqual(f["type"], "Feature")
                self.assertIs(f["properties"], candidates[(pix, kind)].zone.properties)
                self.assertIs(f["geometry"], candidates[(pix, kind)].zone.geometry)
        drawn = [pix for pix in pixel_order if pix in col_pixels]
        for pix in drawn:
            r = peaks[pix].values
            f = features[pos]
            pos += 1
            self.assertEqual(list(f), ["type", "properties", "geometry"])
            self.assertEqual(
                f["properties"],
                {"peak_lat": JN(r["peak_lat"]), "peak_lon": JN(r["peak_lon"]), "feature_type": "peak_col_link"}
                | LINK_STYLE,
            )
            self.assertEqual(
                list(f["properties"]), ["peak_lat", "peak_lon", "feature_type", "_color", "_weight", "_opacity"]
            )
            self.assertEqual(
                f["geometry"],
                {
                    "type": "LineString",
                    "coordinates": [[JN(r["peak_lon"]), JN(r["peak_lat"])], [JN(r["col_lon"]), JN(r["col_lat"])]],
                },
            )
        for pix in drawn:
            r = peaks[pix].values
            f = features[pos]
            pos += 1
            self.assertEqual(
                f["properties"],
                {"peak_lat": JN(r["peak_lat"]), "peak_lon": JN(r["peak_lon"]), "feature_type": "key_col"} | COL_STYLE,
            )
            self.assertEqual(list(f["properties"]), ["peak_lat", "peak_lon", "feature_type", *COL_STYLE])
            self.assertEqual(f["geometry"], {"type": "Point", "coordinates": [JN(r["col_lon"]), JN(r["col_lat"])]})
        for pix in pixel_order:
            r = peaks[pix].values
            f = features[pos]
            pos += 1
            fill = "#7b1fa2" if r["key_col_resolved"] == "false" else "#d32f2f"
            self.assertEqual(
                f["properties"],
                {"peak_lat": JN(r["peak_lat"]), "peak_lon": JN(r["peak_lon"]), "feature_type": "peak"}
                | peak_style(fill),
            )
            self.assertEqual(list(f["properties"]), ["peak_lat", "peak_lon", "feature_type", *peak_style(fill)])
            self.assertEqual(f["geometry"], {"type": "Point", "coordinates": [JN(r["peak_lon"]), JN(r["peak_lat"])]})
        self.assertEqual(pos, len(features))
        return features

    def test_ut_merge_zones_008(self):  # trace: UT-merge_zones-008
        with self.subTest("a"):
            features = self.check((ROW_U, ROW_S, ROW_L), [PIX_G0, PIX_E1000, PIX_E2000], {PIX_E2000})
            self.assertEqual(len(features), 11)
            link = features[6]["geometry"]["coordinates"]
            self.assertEqual(
                [[c.text for c in pt] for pt in link],
                [["138.81322145", "35.36058364"], ["138.74884844", "35.34308245"]],
            )
        with self.subTest("b"):
            features = self.check((ROW_L, ROW_U, ROW_S), [PIX_E2000, PIX_G0, PIX_E1000], {PIX_E2000})
            self.assertEqual(len(features), 11)
        with self.subTest("c"):
            features = self.check((ROW_L, ROW_S2), [PIX_E2000, PIX_E1000], {PIX_E2000, PIX_E1000})
            self.assertEqual(len(features), 10)
        # (d)(e) 片方だけ 0 のコル、(f) false の行で座標が 0 でない。どれも接続線とコルを出さない（Feature は 3 個）
        for label, row, pix in (
            ("d", replace_cols(ROW_L, col_lon="0"), PIX_E2000),
            ("e", replace_cols(ROW_L, col_lat="-0.0"), PIX_E2000),
            ("f", replace_cols(ROW_U, col_lat="35.34308245", col_lon="138.74884844"), PIX_G0),
        ):
            with self.subTest(label):
                features = self.check((row,), [pix], set())
                self.assertEqual(len(features), 3)


class EncodeDepthTest(SameProcessTest):
    """`_encode` が深い入れ子を再帰の上限に頼らず書けること（取り込み前レビュー F1）。UT の ID には紐づけない。"""

    def test_deeply_nested_array(self):
        depth = 900
        value: object = JN("0")
        for _ in range(depth):
            value = [value]
        self.assertEqual(merge_zones._encode(value), "[" * depth + "0" + "]" * depth)


class WriteTest(SameProcessTest):
    F1 = {
        "type": "Feature",
        "properties": {
            "peak_lat": JN("35.10"),
            "s": 'é"',
            "n": None,
            "b": False,
            "a": [JN("1E5"), JN("-0")],
        },
        "geometry": {"type": "Point", "coordinates": [JN("138.7274766"), JN("35.10")]},
    }

    def f2(self) -> dict:
        return dict(self.F1, properties=dict(self.F1["properties"], b=True))

    def prepare(self, results: str) -> tuple[str, str]:
        """前回の出力（old）と前の起動の一時ファイル（x）を置く。"""
        os.makedirs(results, exist_ok=True)
        out_path = os.path.join(results, "merged_peak.geojson")
        write_file(out_path, "old")
        write_file(out_path + ".tmp", "x")
        return out_path, out_path + ".tmp"

    def test_ut_merge_zones_009(self):  # trace: UT-merge_zones-009
        f1_line = (
            r'{"type":"Feature","properties":{"peak_lat":35.10,"s":"\u00e9\"","n":null,"b":false,"a":[1E5,-0]},'
            r'"geometry":{"type":"Point","coordinates":[138.7274766,35.10]}}'
        )
        f2_line = f1_line.replace('"b":false', '"b":true')
        head = '{"type":"FeatureCollection","features":[\n'
        with self.subTest("a"):
            tmp = make_tmp(self)
            out_path, tmp_path = self.prepare(os.path.join(tmp, "results"))
            merge_zones._replacing = False
            self.assert_returns(merge_zones.write_merged_peak_geojson, [self.F1, self.f2()], out_path)
            self.assertEqual(Path(out_path).read_bytes(), (head + f1_line + ",\n" + f2_line + "\n]}\n").encode("ascii"))
            self.assertFalse(os.path.exists(tmp_path))
            self.assertIs(merge_zones._replacing, True)
        with self.subTest("b"):
            tmp = make_tmp(self)
            out_path, tmp_path = self.prepare(os.path.join(tmp, "results"))
            self.assert_returns(merge_zones.write_merged_peak_geojson, [], out_path)
            self.assertEqual(Path(out_path).read_bytes(), (head + "]}\n").encode("ascii"))
            self.assertFalse(os.path.exists(tmp_path))
        with self.subTest("c"):
            tmp = make_tmp(self)
            out_path, tmp_path = self.prepare(os.path.join(tmp, "results"))
            bad = dict(self.F1, properties=dict(self.F1["properties"], peak_lat=1.5))
            with self.assertRaises(TypeError):
                merge_zones.write_merged_peak_geojson([bad], out_path)
            self.assertEqual(Path(out_path).read_bytes(), b"old")
            self.assertEqual(Path(tmp_path).read_bytes(), b"x")
        with self.subTest("d"):
            tmp = make_tmp(self)
            out_path, tmp_path = self.prepare(os.path.join(tmp, "results"))
            deep = []
            for _ in range(2999):
                deep = [deep]
            f1 = dict(self.F1, properties=dict(self.F1["properties"], a=deep))
            self.assert_returns(merge_zones.write_merged_peak_geojson, [f1], out_path)
            line = f1_line.replace("[1E5,-0]", "[" * 3000 + "]" * 3000)
            got = Path(out_path).read_bytes()
            self.assertTrue(got == (head + line + "\n]}\n").encode("ascii"), (len(got), got[:200]))
            self.assertFalse(os.path.exists(tmp_path))

    def test_ut_merge_zones_010(self):  # trace: UT-merge_zones-010
        features = [self.F1, self.f2()]

        def zo1(out_path: str, reason: str):
            return (
                f"merged_peak.geojson を書けない: {out_path}: {reason}",
                f"{os.path.dirname(out_path)} の空きと権限を確かめてから、{REDO}",
            )

        with self.subTest("a"):
            tmp = make_tmp(self)
            out_path = os.path.join(tmp, "results", "merged_peak.geojson")
            out = self.assert_stops(
                merge_zones.write_merged_peak_geojson,
                (features, out_path),
                1,
                *zo1(out_path, "No such file or directory"),
            )
            self.assertEqual(out, "")
        with self.subTest("b"):
            tmp = make_tmp(self)
            out_path = os.path.join(tmp, "results", "merged_peak.geojson")
            os.makedirs(out_path)
            merge_zones._replacing = False
            out = self.assert_stops(
                merge_zones.write_merged_peak_geojson,
                (features, out_path),
                1,
                *zo1(out_path, os.strerror(errno.EISDIR)),
            )
            self.assertEqual(out, "")
            self.assertFalse(os.path.exists(out_path + ".tmp"))
            self.assertIs(merge_zones._replacing, False)
        with self.subTest("c"):
            tmp = make_tmp(self)
            out_path, tmp_path = self.prepare(os.path.join(tmp, "results"))
            os.remove(tmp_path)
            with mock.patch("os.fsync", side_effect=OSError(28, "No space left on device")):
                out = self.assert_stops(
                    merge_zones.write_merged_peak_geojson,
                    (features, out_path),
                    1,
                    *zo1(out_path, "No space left on device"),
                )
            self.assertEqual(out, "")
            self.assertFalse(os.path.exists(tmp_path))
            self.assertEqual(Path(out_path).read_bytes(), b"old")


# ---- 子のプロセス（UT 7.3 の 011〜016） ----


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


def run_proc(test: unittest.TestCase, argv: list[str], cwd: str) -> tuple[int, str, str]:
    """UT 1.2「待ちの上限」の形で子を起こして待つ。(終了コード, 標準出力, 標準エラー出力) を返す。"""
    deadline = time.monotonic() + CHILD_LIMIT
    proc = subprocess.Popen(
        argv,
        stdin=subprocess.DEVNULL,
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        cwd=cwd,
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


TIME_RE = r"\d{4}-\d{2}-\d{2}T\d{2}:\d{2}:\d{2}[+-]\d{2}:\d{2}"
EMPTY_GEOJSON = '{"type":"FeatureCollection","features":[\n]}\n'

LAT = "35.36058364"
LON_U, LON_S, LON_L = "138.72739077", "138.77030611", "138.81322145"
LON_E10 = "138.72781992"
COL_LAT, COL_LON = "35.34308245", "138.74884844"

DZ_STYLE = '"_color":"#ef6c00","_weight":2,"_opacity":1,"_fill":false'
AZ_STYLE = '"_color":"#2e7d32","_weight":1,"_opacity":1,"_fillColor":"#2e7d32","_fillOpacity":0.3'
PEAK_STYLE = (
    '"_markerType":"CircleMarker","_radius":6,"_color":"#ffffff","_weight":1,"_opacity":1,'
    '"_fillColor":"%s","_fillOpacity":1'
)
COL_STYLE_TEXT = (
    '"_markerType":"CircleMarker","_radius":5,"_color":"#ffffff","_weight":1,"_opacity":1,'
    '"_fillColor":"#1565c0","_fillOpacity":1'
)
LINK_STYLE_TEXT = '"_color":"#616161","_weight":2,"_opacity":1'


def r_geometry(n: str) -> str:
    """UT 7.3 の R(n)。"""
    ring = ",".join(f"[{n},{i}]" for i in (0, 1, 2, 0))
    return '{"type":"Polygon","coordinates":[[' + ring + "]]}"


def feature_line(lon: str, feature_type: str, tail: str, geometry: str) -> str:
    """Feature の 1 行（行末の , なし）。tail は feature_type の後の properties の続き。"""
    return (
        '{"type":"Feature","properties":{"peak_lat":'
        + LAT
        + ',"peak_lon":'
        + lon
        + ',"feature_type":"'
        + feature_type
        + '",'
        + tail
        + '},"geometry":'
        + geometry
        + "}"
    )


def zone_line(lon: str, kind: str, n: str, complete: bool = True) -> str:
    """per-mesh ピーク候補 GeoJSON のゾーンの Feature の 1 行（LLD 6.8.3 の書き方）。"""
    style = DZ_STYLE if kind == "delete_zone" else AZ_STYLE
    tail = '"area_complete":' + ("true" if complete else "false") + "," + style
    return feature_line(lon, kind, tail, r_geometry(n))


def point(lon: str, lat: str) -> str:
    return '{"type":"Point","coordinates":[' + lon + "," + lat + "]}"


def peak_line(lon: str, fill: str = "#d32f2f") -> str:
    return feature_line(lon, "peak", PEAK_STYLE % fill, point(lon, LAT))


def col_line(lon: str) -> str:
    return feature_line(lon, "key_col", COL_STYLE_TEXT, point(COL_LON, COL_LAT))


def link_line(lon: str) -> str:
    coordinates = f"[[{lon},{LAT}],[{COL_LON},{COL_LAT}]]"
    return feature_line(
        lon, "peak_col_link", LINK_STYLE_TEXT, '{"type":"LineString","coordinates":' + coordinates + "}"
    )


def collection(lines: list[str]) -> str:
    """Feature の行から FeatureCollection の文書を作る（行末の , は最後以外）。"""
    body = ",\n".join(lines)
    return '{"type":"FeatureCollection","features":[\n' + (body + "\n" if lines else "") + "]}\n"


def zl1(files: int, peaks: int, az_false: int, dz_false: int, n: tuple[int, int, int, int, int]) -> str:
    return (
        f"結果の要約: 読んだ per-mesh ピーク候補 GeoJSON {files} 件、ピーク {peaks}、"
        f"area_complete=false のゾーンしか無かったピーク activation_zone {az_false}・delete_zone {dz_false}、"
        f"merged_peak.geojson に書いたフィーチャ delete_zone {n[0]}・activation_zone {n[1]}・"
        f"peak_col_link {n[2]}・key_col {n[3]}・peak {n[4]}"
    )


def zl2(files: int, peaks: int, state: str = "merged_peak.geojson は書き換えていない") -> str:
    return f"結果の要約: 途中で止まった（読んだ per-mesh ピーク候補 GeoJSON {files} 件、ピーク {peaks}）。{state}"


def err_lines(what: str, action: str) -> str:
    return f"ERROR: {what}\n対処: {action}\n"


def assert_l3(test: unittest.TestCase, line: str, code: int, signame: str | None = None):
    how = f"（{signame} を受けて止まった）" if signame else ""
    pattern = rf"^終了: 終了コード {code}{re.escape(how)}、終了時刻 {TIME_RE}、所要時間 \d+\.\d{{3}} 秒$"
    test.assertRegex(line, pattern)


class Tree:
    """一時のソースツリー <tmp>/src と、設定・データ・作業の置き場（UT 7.3 の「子のプロセス」）。"""

    def __init__(self, test: unittest.TestCase):
        self.test = test
        self.tmp = make_tmp(test)
        tmp = self.tmp
        os.makedirs(f"{tmp}/src/scripts")
        for name in ("merge_zones.py", "common.py", "cmp5_common.py"):
            shutil.copy(ROOT / "scripts" / name, f"{tmp}/src/scripts/{name}")
        write_file(f"{tmp}/c.ini", f"[paths]\ndata_dir = {tmp}/data\nlog_dir = {tmp}/logs\n")
        os.makedirs(f"{tmp}/data/results/csv")
        os.makedirs(f"{tmp}/work")

    @property
    def csv_dir(self) -> str:
        return f"{self.tmp}/data/results/csv"

    @property
    def merged_path(self) -> str:
        return f"{self.tmp}/data/results/merged_peak.csv"

    @property
    def out_path(self) -> str:
        return f"{self.tmp}/data/results/merged_peak.geojson"

    @property
    def redo(self) -> str:
        opt = "scripts/run_pipeline.sh --config " + shlex.quote(f"{self.tmp}/c.ini")
        return f"{opt} を --phase なしで起動して、フェーズ2 から通しでやり直す"

    def put_peaks(self, *rows: str):
        write_file(self.merged_path, HEADER + "\n" + "".join(r + "\n" for r in rows))

    def put_zones(self, name: str, lines: list[str] | str):
        write_file(f"{self.csv_dir}/{name}", lines if isinstance(lines, str) else collection(lines))

    def run(self, *args: str, config: str | None = None) -> tuple[int, str, str]:
        config = f"{self.tmp}/c.ini" if config is None else config
        return run_proc(
            self.test,
            [sys.executable, f"{self.tmp}/src/scripts/merge_zones.py", "--config", config, *args],
            f"{self.tmp}/work",
        )

    def run_driver(self, patch: str) -> tuple[int, str, str]:
        """UT 7.3 の 016 のドライバを -c で起動する。"""
        program = (
            "import sys\n"
            f"sys.path.insert(0, {self.tmp + '/src/scripts'!r})\n"
            f"sys.argv = ['merge_zones.py', '--config', {self.tmp + '/c.ini'!r}]\n"
            "import errno, os, signal, merge_zones\n"
            f"{patch}\n"
            "merge_zones.main()\n"
        )
        return run_proc(self.test, [sys.executable, "-c", program], f"{self.tmp}/work")

    def log_lines(self) -> list[str]:
        """ログファイルの行から、先頭の時刻と空白 1 つを照らして除いたもの。"""
        names = os.listdir(f"{self.tmp}/logs")
        self.test.assertEqual(len(names), 1, names)
        text = Path(f"{self.tmp}/logs/{names[0]}").read_text(encoding="utf-8")
        lines = []
        for line in text.splitlines():
            m = re.match(rf"({TIME_RE}) ", line)
            self.test.assertIsNotNone(m, line)
            lines.append(line[m.end() :])
        return lines

    def out_text(self) -> str:
        return Path(self.out_path).read_bytes().decode("utf-8")


class MainTest(unittest.TestCase):
    def test_ut_merge_zones_011(self):  # trace: UT-merge_zones-011
        t = Tree(self)
        t.put_peaks(ROW_U, ROW_S, ROW_L)
        zones = [
            zone_line(LON_L, "delete_zone", "1"),
            zone_line(LON_U, "delete_zone", "2"),
            zone_line(LON_S, "delete_zone", "3"),
            zone_line(LON_L, "activation_zone", "4"),
            zone_line(LON_U, "activation_zone", "5").replace(
                r_geometry("5"), '{"type":"Polygon","coordinates":[[[1.50,0],[1.50,1],[1.50,2],[1.50,0]]]}'
            ),
            zone_line(LON_S, "activation_zone", "6"),
        ]
        points = [peak_line(LON_U), peak_line(LON_S), peak_line(LON_L), col_line(LON_L), link_line(LON_L)]
        t.put_zones("3-5338.geojson", zones + points)
        t.put_zones(
            "3-5339.geojson",
            [
                zone_line(LON_L, "delete_zone", "7", False),
                zone_line(LON_L, "activation_zone", "8", False),
                zone_line(LON_E10, "delete_zone", "9", False),
                zone_line(LON_E10, "activation_zone", "10", False),
            ],
        )
        code, _, err = t.run()
        self.assertEqual(code, 0, err)
        self.assertEqual(err, "")
        text = t.out_text()
        self.assertTrue(text.endswith("]}\n"))
        lines = text.split("\n")
        self.assertEqual(len(lines), 14)  # 13 行と、最後の LF の後の空
        self.assertEqual(lines[0], '{"type":"FeatureCollection","features":[')
        self.assertEqual(lines[12], "]}")
        self.assertEqual(lines[13], "")
        features = lines[1:12]
        self.assertTrue(all(x.endswith(",") for x in features[:10]))
        self.assertFalse(features[10].endswith(","))
        features = [x.removesuffix(",") for x in features]
        # ゾーンの 6 行は 3-5338.geojson の行と同じ文字列で、DZ・AZ とも U・S・L の順
        self.assertEqual(features[:6], [zones[1], zones[2], zones[0], zones[4], zones[5], zones[3]])
        want_link = (
            '{"type":"Feature","properties":{"peak_lat":35.36058364,"peak_lon":138.81322145,'
            '"feature_type":"peak_col_link","_color":"#616161","_weight":2,"_opacity":1},'
            '"geometry":{"type":"LineString","coordinates":[[138.81322145,35.36058364],[138.74884844,35.34308245]]}}'
        )
        self.assertEqual(features[6], want_link)
        self.assertEqual(features[7], col_line(LON_L))
        self.assertEqual(features[8:], [peak_line(LON_U, "#7b1fa2"), peak_line(LON_S), peak_line(LON_L)])
        log = t.log_lines()
        self.assertEqual(log[-2], zl1(2, 3, 0, 0, (3, 3, 1, 1, 3)))
        assert_l3(self, log[-1], 0)

    def test_ut_merge_zones_012(self):  # trace: UT-merge_zones-012
        with self.subTest("a"):
            t = Tree(self)
            t.put_peaks()
            t.put_zones("3-5338.geojson", "x")
            code, _, err = t.run()
            self.assertEqual(code, 0, err)
            self.assertEqual(Path(t.out_path).read_bytes(), EMPTY_GEOJSON.encode("ascii"))
            self.assertEqual(t.log_lines()[-2], zl1(0, 0, 0, 0, (0, 0, 0, 0, 0)))
        with self.subTest("b"):
            t = Tree(self)
            t.put_peaks()
            code, _, err = t.run()
            self.assertEqual(code, 1)
            what = f"統合する per-mesh ピーク候補 GeoJSON が 1 つも無い: {t.csv_dir}"
            self.assertEqual(err, err_lines(what, t.redo))
            log = t.log_lines()
            self.assertEqual(log[-4:-1], [f"ERROR: {what}", f"対処: {t.redo}", zl2(0, 0)])
            assert_l3(self, log[-1], 1)
            self.assertFalse(os.path.exists(t.out_path))

    def test_ut_merge_zones_013(self):  # trace: UT-merge_zones-013
        both_p = [zone_line(LON_U, "delete_zone", "1"), zone_line(LON_U, "activation_zone", "2")]
        for label in "abcde":
            with self.subTest(label):
                t = Tree(self)
                write_file(t.out_path, "old")
                redo = t.redo
                config = None
                if label in "ae":
                    t.put_zones("3-5338.geojson", both_p)
                    if label == "e":
                        os.makedirs(f"{t.tmp}/a b")
                        shutil.copy(f"{t.tmp}/c.ini", f"{t.tmp}/a b/c.ini")
                        config = f"{t.tmp}/a b/c.ini"
                        quoted = shlex.quote(config)
                        redo = (
                            f"scripts/run_pipeline.sh --config {quoted} を --phase なしで起動して、"
                            "フェーズ2 から通しでやり直す"
                        )
                        if shlex.quote(t.tmp) == t.tmp:
                            self.assertIn("'" + config + "'", redo)
                    what = f"merged_peak.csv が無い: {t.merged_path}"
                    items = (0, 0)
                elif label == "b":
                    t.put_peaks(ROW_P)
                    t.put_zones("3-5338.geojson", "x")
                    t.put_zones("3-5339.geojson", both_p)
                    what = (
                        f"ピーク候補 GeoJSON の書式が違う: {t.csv_dir}/3-5338.geojson: "
                        "JSON として読めない: Expecting value: line 1 column 1 (char 0)"
                    )
                    items = (0, 1)
                elif label == "c":
                    t.put_peaks(ROW_M1, ROW_M2, ROW_M3)
                    t.put_zones(
                        "3-5338.geojson",
                        [
                            zone_line(LON_U, "activation_zone", "1"),
                            zone_line(LON_L, "delete_zone", "2"),
                            zone_line(LON_L, "activation_zone", "3"),
                        ],
                    )
                    what = (
                        "ゾーンの欠けたピークがある: "
                        "35.36058364,138.72739077 の delete_zone（代表行の analysis_id 3-5338）、"
                        "35.36058364,138.77030611 の activation_zone・delete_zone（代表行の analysis_id 3-5338）"
                    )
                    items = (1, 3)
                else:
                    t.put_peaks(replace_cols(ROW_P, peak_lat="+35.36058364"))
                    t.put_zones("3-5338.geojson", "x")
                    what = (
                        f"merged_peak.csv の書式が違う: {t.merged_path}: "
                        "2 行目の peak_lat が JSON の数の書き方でない: +35.36058364"
                    )
                    items = (0, 1)
                code, _, err = t.run(config=config)
                self.assertEqual(code, 1, err)
                self.assertEqual(t.out_text(), "old")
                self.assertEqual(err, err_lines(what, redo))
                log = t.log_lines()
                self.assertEqual(log[-4:-1], [f"ERROR: {what}", f"対処: {redo}", zl2(*items)])
                assert_l3(self, log[-1], 1)

    def test_ut_merge_zones_014(self):  # trace: UT-merge_zones-014
        t = Tree(self)
        code, out, err = t.run(config="c.ini")
        self.assertEqual(code, 2)
        what = "--config のパスが絶対パスでない: c.ini"
        self.assertEqual(err, err_lines(what, "--config に設定ファイルの絶対パスを渡す"))
        self.assertEqual(out, "")
        self.assertFalse(os.path.exists(f"{t.tmp}/logs"))

    def test_ut_merge_zones_015(self):  # trace: UT-merge_zones-015
        both_p = [zone_line(LON_U, "delete_zone", "1"), zone_line(LON_U, "activation_zone", "2")]
        # in_*: 3-5339.geojson に書く area_complete、want_*: 出力に選ばれたゾーンの area_complete
        for label, args, n, files, in_dz, in_az, want_dz, want_az in (
            ("a", (), ("1", "2"), 2, False, False, True, True),
            ("b", ("--mesh", "5339"), ("3", "4"), 1, False, False, False, False),
            ("c", ("--mesh", "5339"), ("3", "4"), 1, True, False, True, False),
            ("d", ("--mesh", "5339"), ("3", "4"), 1, False, True, False, True),
        ):
            with self.subTest(label):
                t = Tree(self)
                t.put_peaks(with_analysis_id(ROW_P, "3-5339"))
                t.put_zones("3-5338.geojson", both_p)
                t.put_zones(
                    "3-5339.geojson",
                    [zone_line(LON_U, "delete_zone", "3", in_dz), zone_line(LON_U, "activation_zone", "4", in_az)],
                )
                code, _, err = t.run(*args)
                self.assertEqual(code, 0, err)
                dz = zone_line(LON_U, "delete_zone", n[0], want_dz)
                az = zone_line(LON_U, "activation_zone", n[1], want_az)
                want = collection([dz, az, link_line(LON_U), col_line(LON_U), peak_line(LON_U)])
                self.assertEqual(t.out_text(), want)
                self.assertEqual(
                    t.log_lines()[-2], zl1(files, 1, int(not want_az), int(not want_dz), (1, 1, 1, 1, 1))
                )

    def test_ut_merge_zones_016(self):  # trace: UT-merge_zones-016
        state_after = "merged_peak.geojson の置き換えに入った後に止まった（書き換えたかは分からない）"
        after_write = (
            "real = merge_zones.write_merged_peak_geojson\n"
            "def fake(*a, **k):\n"
            "    result = real(*a, **k)\n"
            "    os.kill(os.getpid(), signal.SIGnnn)\n"
            "    return result\n"
            "merge_zones.write_merged_peak_geojson = fake\n"
        )
        replace_fails = (
            "real_replace = os.replace\n"
            "def fake_replace(src, dst, *a, **k):\n"
            "    if os.path.basename(dst) == 'merged_peak.geojson':\n"
            "        raise OSError(errno.EIO, 'Input/output error')\n"
            "    return real_replace(src, dst, *a, **k)\n"
            "os.replace = fake_replace\n"
        )
        kill_on_remove = (
            "real_remove = os.remove\n"
            "def fake_remove(path, *a, **k):\n"
            "    real_remove(path, *a, **k)\n"
            "    if os.path.basename(str(path)) == 'merged_peak.geojson.tmp':\n"
            "        os.kill(os.getpid(), signal.SIGTERM)\n"
            "os.remove = fake_remove\n"
        )
        replace_kill = (
            "real_replace = os.replace\n"
            "def fake_replace(src, dst, *a, **k):\n"
            "    result = real_replace(src, dst, *a, **k)\n"
            "    if os.path.basename(dst) == 'merged_peak.geojson':\n"
            "        os.kill(os.getpid(), signal.SIGTERM)\n"
            "    return result\n"
            "os.replace = fake_replace\n"
        )
        cases = {
            "a": (after_write.replace("SIGnnn", "SIGTERM"), 143, "SIGTERM"),
            "b": (after_write.replace("SIGnnn", "SIGINT"), 130, "SIGINT"),
            "c": (replace_fails, 1, None),
            "d": (replace_fails + kill_on_remove, 143, "SIGTERM"),
            "e": (replace_kill, 143, "SIGTERM"),
        }
        for label, (patch, want_code, signame) in cases.items():
            with self.subTest(label):
                t = Tree(self)
                t.put_peaks()
                t.put_zones("3-5338.geojson", "x")
                write_file(t.out_path, "old")
                code, _, err = t.run_driver(patch)
                self.assertEqual(code, want_code, err)
                self.assertEqual([n for n in os.listdir(f"{t.tmp}/data/results") if n.endswith(".tmp")], [])
                lines = t.log_lines()
                assert_l3(self, lines[-1], want_code, signame)
                if label in "abe":
                    self.assertEqual(Path(t.out_path).read_bytes(), EMPTY_GEOJSON.encode("ascii"))
                    self.assertEqual([x for x in err.splitlines() if x.startswith("ERROR:")], [], err)
                    self.assertEqual(lines[-2], zl2(0, 0, state_after))
                    continue
                self.assertEqual(t.out_text(), "old")
                if label == "c":
                    what = f"merged_peak.geojson を書けない: {t.out_path}: Input/output error"
                    action = f"{t.tmp}/data/results の空きと権限を確かめてから、{t.redo}"
                    self.assertEqual(err, err_lines(what, action))
                    self.assertEqual(lines[-4:-1], [f"ERROR: {what}", f"対処: {action}", zl2(0, 0)])
                else:
                    self.assertEqual([x for x in err.splitlines() if x.startswith("ERROR:")], [], err)
                    self.assertEqual(lines[-2], zl2(0, 0))


if __name__ == "__main__":
    unittest.main()
