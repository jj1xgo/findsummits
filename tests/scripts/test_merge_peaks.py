"""scripts/merge_peaks.py の単体テスト（UT 7.2 per-mesh CSV の統合）。

期待値は LLD 2.1.4・2.2・2.4・7.2 と UT 7.2 から写した値で、merge_peaks の定数や出力から写していない。
"""

import contextlib
import copy
import dataclasses
import importlib
import io
import json
import math
import os
import re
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
merge_peaks = importlib.import_module("merge_peaks")
common = importlib.import_module("common")

CHILD_LIMIT = 60.0  # 子が終わるのを待つ上限（秒。UT 1.2「待ちの上限」）
RECOVER_LIMIT = 5.0  # 止めた後の回収の上限（秒）

# UT 7.2 の「per-mesh CSV の行」
PEAK_HEADER = (
    "peak_lat,peak_lon,peak_elev,col_lat,col_lon,col_elev,prominence,key_col_resolved,col_margin_px,analysis_id"
)
ROW_U = "35.36058364,138.72739077,1500.00,0.00000000,0.00000000,,,false,1,3-5338"
ROW_L = "35.36058364,138.72781992,1600.00,35.34308245,138.74884844,1000.00,600.00,true,20,3-5338"
ROW_S = "35.36058364,138.77030611,800.00,0.00000000,0.00000000,0.00,800.00,true,-1,3-5338"
ROW_E2 = "35.36058364,138.72747660,1490.00,0.00000000,0.00000000,,,false,1,3-5338"
ROW_B10 = "35.36023365,138.72739077,1800.00,35.34308245,138.74884844,1000.00,800.00,true,20,3-5338"

# LLD 2.1.4・7.2.4 の対処の行
MA1_ACTION = (
    "merge_peaks は run_pipeline が起動する内部の起動口。"
    "使える名前は --config・--mesh（値は次の引数で渡す）と --check-land-peaks（値をとらない）"
)
MESH_ACTION = "--mesh に、4 桁のメッシュコードか、メッシュコードを 1 行 1 件で書いたファイルのパスを渡す"
RERUN = "止まったコマンドを同じ引数で起動し直す"
REDO = "scripts/run_pipeline.sh を --phase なしで起動して、フェーズ2 から通しでやり直す"


def make_tmp(test: unittest.TestCase) -> str:
    """一時のディレクトリを作って絶対パスを返す。テストの後に消す。"""
    tmp = tempfile.TemporaryDirectory()
    test.addCleanup(tmp.cleanup)
    return os.path.abspath(tmp.name)


def write_file(path: str, data: bytes | str) -> str:
    """ファイルを書いてパスを返す。str は UTF-8 で、改行を変えずに書く。"""
    Path(path).write_bytes(data.encode("utf-8") if isinstance(data, str) else data)
    return path


class SameProcessTest(unittest.TestCase):
    """UT 7.2 の「同じプロセス」。"""

    def setUp(self):
        merge_peaks._config_opt = ""
        merge_peaks._replacing = False
        merge_peaks._land_count = None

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
        code, result, _, err = self.call(func, *args)
        self.assertIsNone(code, err)
        return result

    def assert_stops(self, func, args, code, what, action):
        """終了コードと、標準エラー出力の 2 行を照らして、標準出力を返す。"""
        got, _, out, err = self.call(func, *args)
        self.assertEqual(got, code, err)
        self.assertEqual(err, f"ERROR: {what}\n対処: {action}\n")
        return out


class LatlonToMeshTest(SameProcessTest):
    def test_ut_merge_peaks_001(self):  # trace: UT-merge_peaks-001
        # 2.4 の表 5
        table = (
            (35.5, 139.5, "5339"),
            (35.333333333333336, 139.0, "5339"),
            (34.666666666666664, 135.0, "5235"),
            (36.0, 140.0, "5440"),
            (35.33333334, 139.5, "5339"),
            (35.33333333, 139.5, "5239"),
            (35.5, 138.99999999, "5338"),
            (20.0, 122.0, "3022"),
            (21.33333320, 136.49999857, "3136"),
            (21.33337317, 136.49999857, "3236"),
            (26.50001531, 127.00000048, "3927"),
            (26.50001531, 126.99995756, "3926"),
            (35.99999999, 139.5, "5339"),
            (36.0, 139.5, "5439"),
            (35.5, 140.0, "5340"),
        )
        for lat, lon, want in table:
            with self.subTest(lat=lat, lon=lon):
                self.assertEqual(merge_peaks.latlon_to_mesh(lat, lon), want)

    def test_ut_merge_peaks_002(self):  # trace: UT-merge_peaks-002
        for label, lat, lon in (("a", -1.0, 139.0), ("b", 35.0, 99.5), ("c", 66.7, 139.0), ("d", 35.0, 200.0)):
            with self.subTest(label):
                with self.assertRaises(ValueError):
                    merge_peaks.latlon_to_mesh(lat, lon)
        for label, lat, lon, want in (("e", 0.5, 100.0, "0000"), ("f", 66.5, 199.5, "9999")):
            with self.subTest(label):
                self.assertEqual(merge_peaks.latlon_to_mesh(lat, lon), want)


class ParseArgsTest(SameProcessTest):
    def test_ut_merge_peaks_003(self):  # trace: UT-merge_peaks-003
        tmp = make_tmp(self)
        mesh_file = write_file(os.path.join(tmp, "m.txt"), "5338\n5339\n")
        args = merge_peaks._Args
        cases = (
            ("a", ["--config", "/a.ini"], args("/a.ini", None, False)),
            ("b", ["--mesh", "5338", "--config", "/a.ini"], args("/a.ini", {"5338"}, False)),
            ("c", ["--config", "/a.ini", "--mesh", mesh_file], args("/a.ini", {"5338", "5339"}, False)),
            ("d", ["--check-land-peaks", "--config", "/a.ini"], args("/a.ini", None, True)),
        )
        for label, argv, want in cases:
            with self.subTest(label):
                self.assertEqual(self.assert_returns(merge_peaks._parse_args, argv), want)
        with self.subTest("e"):
            self.addCleanup(os.chdir, os.getcwd())  # 後始末は逆順なので、<tmp> を消す前に戻る
            os.chdir(tmp)
            out = self.assert_stops(
                merge_peaks._parse_args,
                (["--mesh", "--x", "--config", "/a.ini"],),
                2,
                f"--mesh のファイルが無い: {os.path.join(os.getcwd(), '--x')}",
                MESH_ACTION,
            )
            self.assertEqual(out, "")

    def test_ut_merge_peaks_004(self):  # trace: UT-merge_peaks-004
        def unknown(arg):
            return f"merge_peaks の知らない引数: {arg}", MA1_ACTION

        def missing(option):
            return f"{option} の値が無い", f"{option} の後に値を渡す"

        def twice(option):
            return f"{option} を 2 回渡した", f"{option} は 1 回だけ渡す"

        def relative(value):
            return f"--config のパスが絶対パスでない: {value}", "--config に設定ファイルの絶対パスを渡す"

        no_config = ("--config が無い", "--config と設定ファイルの絶対パスを渡す")
        ma6 = (
            "--mesh は --check-land-peaks と一緒に使えない",
            "陸地最高峰リストだけを確かめるときは --mesh を渡さない",
        )
        cases = (
            ("a", [], no_config),
            ("b", ["--config"], missing("--config")),
            ("c", ["--config", "a.ini"], relative("a.ini")),
            ("d", ["--config", "/a", "--config", "/b"], twice("--config")),
            ("e", ["--config", "/a", "--help"], unknown("--help")),
            ("f", ["--config=/a"], unknown("--config=/a")),
            ("g", ["--config", "/a", "--check-land-peaks=x"], unknown("--check-land-peaks=x")),
            ("h", ["--config", "/a", "--check-land-peaks", "--mesh", "5338"], ma6),
            ("i", ["--config", "/a", "--mesh", ""], ("--mesh の値が空", MESH_ACTION)),
            ("j", ["--config", "/a", "x"], unknown("x")),
            ("k", ["--check-land-peaks", "--check-land-peaks", "--config", "/a"], twice("--check-land-peaks")),
            ("l", ["--config", ""], relative("''")),
            ("m", ["--config", "/a", "--n", "3"], unknown("--n")),
            ("n", ["--config", "/a", "--"], unknown("--")),
            ("o", ["--config", "/a", ""], unknown("''")),
            ("p", ["--config", "/a", "--config"], twice("--config")),
        )
        for label, argv, (what, action) in cases:
            with self.subTest(label):
                out = self.assert_stops(merge_peaks._parse_args, (argv,), 2, what, action)
                self.assertEqual(out, "")


class CheckCrossTest(SameProcessTest):
    def test_ut_merge_peaks_005(self):  # trace: UT-merge_peaks-005
        for label, primary in (("a", 150), ("b", 149), ("c", None)):
            with self.subTest(label):
                tmp = make_tmp(self)
                text = f"[paths]\ndata_dir = {tmp}/data\n"
                if primary is not None:
                    text += f"[analysis]\nprominence_primary_m = {primary}\n"
                path = write_file(os.path.join(tmp, "c.ini"), text)
                config = self.assert_returns(common.load_config, path, merge_peaks._CONFIG_KEYS_USED, ("data_dir",))
                if label != "a":
                    self.assertIsNone(self.assert_returns(merge_peaks._check_cross, config))
                    continue
                out = self.assert_stops(
                    merge_peaks._check_cross,
                    (config,),
                    2,
                    "プロミネンス一次フィルタ閾値が最終フィルタ閾値以上: "
                    "[analysis] prominence_primary_m = 150（ファイル）、"
                    f"[merge] prominence_final_m = 150（デフォルト）（{path}）",
                    "[analysis] prominence_primary_m を [merge] prominence_final_m より小さくする"
                    "（100 以上 150 未満の整数）",
                )
                self.assertEqual(out, "")


class ReadLandPeaksTest(SameProcessTest):
    def test_ut_merge_peaks_006(self):  # trace: UT-merge_peaks-006
        peak = merge_peaks.LandPeak
        cases = (
            (
                "a",
                b"\xef\xbb\xbf"
                + "name,peak_lat,peak_lon\n\n試験峰,35.36058364,138.72739077\n\n"
                "試験峰2,35.36023365,138.72739077\n".encode(),
                lambda p: [
                    peak("試験峰", "35.36058364", "138.72739077", 3, p),
                    peak("試験峰2", "35.36023365", "138.72739077", 5, p),
                ],
                2,
            ),
            ("b", b"name,peak_lat,peak_lon\n", lambda p: [], 0),
            (
                "c",
                "\nname,peak_lat,peak_lon\n試験峰,35.36058364,138.72739077".encode(),
                lambda p: [peak("試験峰", "35.36058364", "138.72739077", 3, p)],
                1,
            ),
        )
        for label, data, want, count in cases:
            with self.subTest(label):
                merge_peaks._land_count = None
                path = write_file(os.path.join(make_tmp(self), "land.csv"), data)
                self.assertEqual(self.assert_returns(merge_peaks.read_land_peaks, path), want(path))
                self.assertEqual(merge_peaks._land_count, count)

    def test_ut_merge_peaks_007(self):  # trace: UT-merge_peaks-007
        def after_header(row):
            return ("name,peak_lat,peak_lon\n" + row).encode()

        def lp3(detail):
            return (
                lambda p: f"陸地最高峰リストの書式が違う: {p}: {detail}",
                lambda p: f"{p} を name,peak_lat,peak_lon の見出しと 1 行 1 件の形に直してから、{RERUN}",
            )

        def lp2(reason):
            return (
                lambda p: f"陸地最高峰リストを読めない: {p}: {reason}",
                lambda p: f"{p} の読み取りの権限と、UTF-8 で保存されていることを確かめてから、{RERUN}",
            )

        lp1 = (lambda p: f"陸地最高峰リストが無い: {p}", lambda p: f"{p} を置いてから、{RERUN}")
        cases = (
            ("a", "missing", lp1),
            ("b", "directory", lp2("Is a directory")),
            ("c", b"\xff\xfe", lp2("UTF-8 として読めない")),
            ("d", b"", lp3("見出しの行が無い")),
            ("e", b"name,lat,lon\n", lp3("見出しの行が name,peak_lat,peak_lon でない: name,lat,lon")),
            ("f", after_header("試験峰,35.36058364\n"), lp3("2 行目の列の数が 2 で 3 でない")),
            ("g", after_header(",35.36058364,138.72739077\n"), lp3("2 行目の name が空")),
            ("h", after_header("試験峰,NaN,138.72739077\n"), lp3("2 行目の peak_lat が 座標として読めない: NaN")),
            (
                "i",
                after_header("試験峰,35.36058364,180.00000000\n"),
                lp3("2 行目の peak_lon が 座標として読めない: 180.00000000"),
            ),
            (
                "j",
                after_header("試験峰, 35.36058364,138.72739077\n"),
                lp3("2 行目の peak_lat が 座標として読めない:  35.36058364"),
            ),
            (
                "k",
                after_header('"試験峰,35.36058364,138.72739077\n'),
                lp3("2 行目を CSV として読めない: unexpected end of data"),
            ),
            ("l", after_header("試験峰,35.36058364,138.72739077,x\n"), lp3("2 行目の列の数が 4 で 3 でない")),
            ("m", b"\n\n", lp3("見出しの行が無い")),
        )
        for label, content, (what, action) in cases:
            with self.subTest(label):
                tmp = make_tmp(self)
                path = os.path.join(tmp, "land.csv")
                if content == "directory":
                    path = tmp
                elif content != "missing":
                    write_file(path, content)
                self.assert_stops(merge_peaks.read_land_peaks, (path,), 1, what(path), action(path))


class ReadTargetMeshesTest(SameProcessTest):
    def test_ut_merge_peaks_008(self):  # trace: UT-merge_peaks-008
        tmp = make_tmp(self)
        japan = write_file(os.path.join(tmp, "japan.txt"), "5337\n5338\n5339\n5438\n")
        excluded = write_file(os.path.join(tmp, "nt.txt"), "5438\n")
        missing = os.path.join(tmp, "none.txt")
        broken = write_file(os.path.join(tmp, "broken.txt"), "54x8\n")
        directory = os.path.join(tmp, "dir")
        os.mkdir(directory)
        japan_missing = os.path.join(tmp, "japan_none.txt")
        excluded_guidance = (
            "権限か種類（ディレクトリなど）が原因で読めないときは、それを直してから、"
            "scripts/run_pipeline.sh を --phase なしで起動して、フェーズ2 から通しでやり直す。"
            "無いか、中身が壊れている（UTF-8 として読めない、4 桁の数字でない行がある）ときは、"
            "venv/bin/python3 scripts/preprocess_boundaries.py --rebuild を起動して正常に終えてから、"
            "venv/bin/python3 scripts/fetch_tiles.py を起動し"
            "（作り直すと取得完了の記録も消えるので、取得は日本全土をやり直す）、"
            "scripts/run_pipeline.sh を --phase なしで起動して、フェーズ2 から通しでやり直す"
        )
        japan_guidance = (
            "日本全土1次メッシュコードリスト params/mesh_list_japan.txt をソースツリーの版に戻し、"
            "venv/bin/python3 scripts/preprocess_boundaries.py --rebuild を起動して正常に終えてから、"
            "venv/bin/python3 scripts/fetch_tiles.py を起動し"
            "（作り直すと取得完了の記録も消えるので、取得は日本全土をやり直す）、"
            "scripts/run_pipeline.sh を --phase なしで起動して、フェーズ2 から通しでやり直す"
        )
        excluded_guidance_with_config = (
            "権限か種類（ディレクトリなど）が原因で読めないときは、それを直してから、"
            "scripts/run_pipeline.sh --config /c.ini を --phase なしで起動して、フェーズ2 から通しでやり直す。"
            "無いか、中身が壊れている（UTF-8 として読めない、4 桁の数字でない行がある）ときは、"
            "venv/bin/python3 scripts/preprocess_boundaries.py --config /c.ini --rebuild を起動して正常に終えてから、"
            "venv/bin/python3 scripts/fetch_tiles.py --config /c.ini を起動し"
            "（作り直すと取得完了の記録も消えるので、取得は日本全土をやり直す）、"
            "scripts/run_pipeline.sh --config /c.ini を --phase なしで起動して、フェーズ2 から通しでやり直す"
        )
        with self.subTest("a"):
            got = self.assert_returns(merge_peaks.read_target_meshes, japan, excluded)
            self.assertEqual(got, {"5337", "5338", "5339"})
        cases = (
            ("b", japan, missing, f"メッシュコードのリストが無い: {missing}", excluded_guidance),
            (
                "c",
                japan,
                broken,
                f"メッシュコードのリストの 1 行目が 4 桁の数字でない: {broken}: 54x8",
                excluded_guidance,
            ),
            (
                "d",
                japan,
                directory,
                f"メッシュコードのリストを読めない: {directory}: Is a directory",
                excluded_guidance,
            ),
            ("e", japan_missing, excluded, f"メッシュコードのリストが無い: {japan_missing}", japan_guidance),
        )
        for label, japan_path, nt_path, what, action in cases:
            with self.subTest(label):
                self.assert_stops(merge_peaks.read_target_meshes, (japan_path, nt_path), 1, what, action)
        with self.subTest("f"):
            merge_peaks._config_opt = " --config /c.ini"
            self.addCleanup(setattr, merge_peaks, "_config_opt", "")
            self.assert_stops(
                merge_peaks.read_target_meshes,
                (japan, missing),
                1,
                f"メッシュコードのリストが無い: {missing}",
                excluded_guidance_with_config,
            )


class SelectPeakCsvFilesTest(SameProcessTest):
    def test_ut_merge_peaks_009(self):  # trace: UT-merge_peaks-009
        tmp = make_tmp(self)
        csv_dir = os.path.join(tmp, "csv")
        os.mkdir(csv_dir)
        for name in (
            "3-5338.csv",
            "3-5339.csv",
            "4-5338-NW.csv",
            "5338.csv",
            "3-5338-old.csv",
            "7-5338-NW.csv",
            "3-5338.CSV",
        ):
            write_file(os.path.join(csv_dir, name), PEAK_HEADER + "\n")
        for name in ("3-5338.meshset", "3-5338.geojson", "3-5340.csv.tmp"):
            write_file(os.path.join(csv_dir, name), "x")
        peak_file = merge_peaks.PeakFile
        skipped = [f"{csv_dir}/3-5338-old.csv", f"{csv_dir}/5338.csv", f"{csv_dir}/7-5338-NW.csv"]
        with self.subTest("a"):
            got = self.assert_returns(merge_peaks.select_peak_csv_files, csv_dir, None)
            files = [
                peak_file(f"{csv_dir}/3-5338.csv", "3-5338", True),
                peak_file(f"{csv_dir}/3-5339.csv", "3-5339", True),
                peak_file(f"{csv_dir}/4-5338-NW.csv", "4-5338-NW", False),
            ]
            self.assertEqual(got, (files, skipped, []))
        with self.subTest("b"):
            got = self.assert_returns(merge_peaks.select_peak_csv_files, csv_dir, {"5338", "5340"})
            self.assertEqual(got, ([peak_file(f"{csv_dir}/3-5338.csv", "3-5338", True)], skipped, ["5340"]))
        with self.subTest("c"):
            got = self.assert_returns(merge_peaks.select_peak_csv_files, os.path.join(tmp, "none"), None)
            self.assertEqual(got, ([], [], []))
        with self.subTest("d"):
            not_dir = f"{csv_dir}/5338.csv"
            self.assert_stops(
                merge_peaks.select_peak_csv_files,
                (not_dir, None),
                1,
                f"per-mesh CSV を読めない: {not_dir}: Not a directory",
                f"{not_dir} の権限を確かめてから、{REDO}",
            )
        with self.subTest("e"):
            os.makedirs(os.path.join(tmp, "real", "child"))
            os.symlink(os.path.join(tmp, "real", "child"), os.path.join(tmp, "link"))
            os.mkdir(os.path.join(tmp, "real", "csv2"))
            write_file(os.path.join(tmp, "real", "csv2", "3-5437.csv"), PEAK_HEADER + "\n")
            got = self.assert_returns(
                merge_peaks.select_peak_csv_files, os.path.join(tmp, "link", "..", "csv2"), None
            )
            self.assertEqual(got, ([peak_file(f"{tmp}/link/../csv2/3-5437.csv", "3-5437", True)], [], []))


# UT 7.2 の行の画素と、UT 14 の画素 P
PIXEL_U = (7426886, 3312429)
PIXEL_L = (7426896, 3312429)
PIXEL_S = (7427886, 3312429)
PIXEL_E2 = (7426888, 3312429)
PIXEL_B10 = (7426886, 3312439)
# UT 15 の targets（5338 の 3×3 から 5438 を除いた 8 つ）と、それを解析識別子にした「8 つの識別子」
TARGETS = {"5237", "5238", "5239", "5337", "5338", "5339", "5437", "5439"}
EIGHT_IDS = ("3-5237", "3-5238", "3-5239", "3-5337", "3-5338", "3-5339", "3-5437", "3-5439")


def peak_row(line, pixel, is_normal=True):
    """per-mesh CSV の行の字句から、PeakRow を位置の引数で作る。画素は UT の値を渡す。"""
    v = line.split(",")
    return merge_peaks.PeakRow(*v[:7], v[7] == "true", v[8], v[9], pixel, is_normal)


def edit_row(line, **columns):
    """行の字句の、指定した列だけを替える。"""
    values = dict(zip(PEAK_HEADER.split(","), line.split(","), strict=True))
    values.update(columns)
    return ",".join(values.values())


# UT 14 の行
U3 = peak_row(ROW_U, PIXEL_U)
U4 = peak_row(edit_row(ROW_U, analysis_id="3-5339"), PIXEL_U)
W5 = peak_row(edit_row(ROW_U, analysis_id="4-5338-NW"), PIXEL_U, False)


def _resolved_at_u(col_elev, analysis_id, is_normal):
    line = edit_row(ROW_L, peak_lon="138.72739077", col_elev=col_elev, analysis_id=analysis_id)
    return peak_row(line, PIXEL_U, is_normal)


R_A = _resolved_at_u("1000.0", "3-5339", True)
R_B = _resolved_at_u("1000.00", "4-5338-NW", False)
R_C = _resolved_at_u("1000.5", "5-5338-SE", False)
R_D = _resolved_at_u("1000.0", "3-5338", True)
R_E = _resolved_at_u("1000.0000000000000000000000001", "3-5339", True)
R_F = _resolved_at_u("1000.0000000000000000000000002", "4-5338-NW", False)


def make_table(*rows):
    """空の表に PeakRow を順に pick_representative で渡して作る。"""
    table = {}
    for row in rows:
        table = merge_peaks.pick_representative(table, row)
    return table


def pm2(path, reason):
    return f"per-mesh CSV を読めない: {path}: {reason}", f"{path} の権限を確かめてから、{REDO}"


def pm3(path, detail):
    return f"per-mesh CSV の書式が違う: {path}: {detail}", REDO


class ReadPeakRowsTest(SameProcessTest):
    def read_all(self, path, analysis_id="3-5338", is_normal=True):
        return list(merge_peaks.read_peak_rows(path, analysis_id, is_normal))

    def test_ut_merge_peaks_010(self):  # trace: UT-merge_peaks-010
        tmp = make_tmp(self)
        normal = write_file(os.path.join(tmp, "3-5338.csv"), "\n".join((PEAK_HEADER, ROW_U, ROW_L, ROW_S)) + "\n")
        wide = write_file(os.path.join(tmp, "4-5338-NW.csv"), PEAK_HEADER + "\n")
        row = merge_peaks.PeakRow
        want = [
            row(
                "35.36058364",
                "138.72739077",
                "1500.00",
                "0.00000000",
                "0.00000000",
                "",
                "",
                False,
                "1",
                "3-5338",
                (7426886, 3312429),
                True,
            ),
            row(
                "35.36058364",
                "138.72781992",
                "1600.00",
                "35.34308245",
                "138.74884844",
                "1000.00",
                "600.00",
                True,
                "20",
                "3-5338",
                (7426896, 3312429),
                True,
            ),
            row(
                "35.36058364",
                "138.77030611",
                "800.00",
                "0.00000000",
                "0.00000000",
                "0.00",
                "800.00",
                True,
                "-1",
                "3-5338",
                (7427886, 3312429),
                True,
            ),
        ]
        self.assertEqual(self.assert_returns(self.read_all, normal, "3-5338", True), want)
        self.assertEqual(self.assert_returns(self.read_all, wide, "4-5338-NW", False), [])

    def test_ut_merge_peaks_011(self):  # trace: UT-merge_peaks-011
        cases = (
            ("a", edit_row(ROW_U, col_elev="1000.00"), "col_elev が 空欄でない: 1000.00"),
            ("b", edit_row(ROW_U, prominence="500.00"), "prominence が 空欄でない: 500.00"),
            ("c", edit_row(ROW_U, col_lat="35.34308245"), "col_lat が 数として 0 でない: 35.34308245"),
            ("d", edit_row(ROW_U, col_lon="138.74884844"), "col_lon が 数として 0 でない: 138.74884844"),
            ("e", edit_row(ROW_L, analysis_id="3-5339"), "analysis_id が ファイル名と違う: 3-5339"),
            ("f", edit_row(ROW_L, peak_elev="NaN"), "peak_elev が 有限の 10 進の数でない: NaN"),
            ("g", edit_row(ROW_L, prominence="Infinity"), "prominence が 有限の 10 進の数でない: Infinity"),
            ("h", edit_row(ROW_L, peak_lat="85.10000000"), "peak_lat が 座標として読めない: 85.10000000"),
            ("i", edit_row(ROW_L, key_col_resolved="True"), "key_col_resolved が true か false でない: True"),
            ("j", edit_row(ROW_L, col_margin_px="20.0"), "col_margin_px が 整数でない: 20.0"),
            ("k", edit_row(ROW_L, col_elev=""), "col_elev が 有限の 10 進の数でない: "),
            (
                "l",
                edit_row(ROW_L, col_lat="x", key_col_resolved="yes"),
                "key_col_resolved が true か false でない: yes",
            ),
            ("m", edit_row(ROW_U, col_lat="1", col_lon="x"), "col_lat が 数として 0 でない: 1"),
        )
        for label, line, detail in cases:
            with self.subTest(label):
                path = write_file(os.path.join(make_tmp(self), "3-5338.csv"), f"{PEAK_HEADER}\n{line}\n")
                self.assert_stops(self.read_all, (path,), 1, *pm3(path, f"2 行目の {detail}"))

    def test_ut_merge_peaks_012(self):  # trace: UT-merge_peaks-012
        def after_header(*lines):
            return "".join(f"{line}\n" for line in (PEAK_HEADER, *lines)).encode()

        bom = b"\xef\xbb\xbf"
        cases = (
            ("a", b"", pm3, "見出しの行が無い"),
            ("b", b"lat,lon,elev\n", pm3, "見出しの行が 10 列の並びでない: lat,lon,elev"),
            ("c", bom + after_header(ROW_U), pm3, f"見出しの行が 10 列の並びでない: ﻿{PEAK_HEADER}"),
            ("d", after_header(ROW_U.rsplit(",", 1)[0]), pm3, "2 行目の列の数が 9 で、見出しの行の 10 と違う"),
            ("e", after_header("", ROW_U), pm3, "2 行目の列の数が 0 で、見出しの行の 10 と違う"),
            (
                "f",
                after_header(edit_row(ROW_U, peak_lat='"35.36058364"x')),
                pm3,
                "2 行目を CSV として読めない: ',' expected after '\"'",
            ),
            ("g", "directory", pm2, "Is a directory"),
            ("h", "missing", pm2, "No such file or directory"),
            ("i", b"\xff\xfe", pm2, "UTF-8 として読めない"),
        )
        for label, content, message, detail in cases:
            with self.subTest(label):
                tmp = make_tmp(self)
                path = os.path.join(tmp, "3-5338.csv")
                if content == "directory":
                    path = tmp
                elif content != "missing":
                    write_file(path, content)
                self.assert_stops(self.read_all, (path,), 1, *message(path, detail))

    def test_ut_merge_peaks_013(self):  # trace: UT-merge_peaks-013
        second = edit_row(ROW_L, peak_lat="35.36058000", peak_lon="138.72781992")
        path = write_file(os.path.join(make_tmp(self), "3-5338.csv"), f"{PEAK_HEADER}\n{ROW_L}\n{second}\n")
        got = []

        def read():
            for row in merge_peaks.read_peak_rows(path, "3-5338", True):
                got.append(row)

        what, action = pm3(path, "2 行目と 3 行目が同じ Z15 の画素 (7426896, 3312429) の行")
        self.assert_stops(read, (), 1, what, action)
        self.assertEqual(got, [peak_row(ROW_L, PIXEL_L)])


class PickRepresentativeTest(SameProcessTest):
    def test_ut_merge_peaks_014(self):  # trace: UT-merge_peaks-014
        cases = (
            ("a", (U3, W5), U3, 1, True),
            ("b", (U4, U3, W5), U3, 2, True),
            ("c", (R_A, R_B), R_A, 1, False),
            ("d", (R_A, R_D), R_D, 2, False),
            ("e", (R_A, R_B, R_C), R_C, 1, False),
            ("f", (U3, R_B), R_B, 1, True),
            ("g", (R_E, R_F), R_F, 1, False),
        )
        for label, rows, rep, normal_count, normal_unresolved in cases:
            for order, ordered in (("入力の順", rows), ("逆の順", rows[::-1])):
                with self.subTest(label, order=order):
                    table = {}
                    for row in ordered:
                        got = merge_peaks.pick_representative(table, row)
                        self.assertIs(got, table)
                    self.assertEqual(list(table), [PIXEL_U])
                    entry = table[PIXEL_U]
                    self.assertEqual(entry.rep, rep)
                    self.assertEqual(entry.normal_count, normal_count)
                    self.assertIs(entry.normal_unresolved, normal_unresolved)


class DeriveStabilityTest(SameProcessTest):
    def test_ut_merge_peaks_015(self):  # trace: UT-merge_peaks-015
        def with_ids(row, ids):
            return [dataclasses.replace(row, analysis_id=i) for i in ids]

        south_west = dataclasses.replace(U3, peak_lat="0.50000000", peak_lon="100.50000000")
        cases = (
            ("a", with_ids(U3, EIGHT_IDS), TARGETS, ("8", "8", "unstable")),
            ("b", [U3], TARGETS, ("1", "8", "unstable")),
            ("c", with_ids(R_D, EIGHT_IDS), TARGETS, ("8", "8", "confirmed")),
            ("d", [W5], TARGETS, ("0", "", "unstable")),
            ("e", [R_B], TARGETS, ("0", "", "-")),
            ("f", [*with_ids(R_D, EIGHT_IDS[:7]), *with_ids(U3, ["3-5439"])], TARGETS, ("8", "8", "unstable")),
            ("g", with_ids(R_D, EIGHT_IDS[:7]), TARGETS, ("7", "8", "unstable")),
            ("h", [R_A, R_C], TARGETS, ("1", "", "-")),
            ("i", [south_west], {"0000", "0001", "0100", "0101"}, ("1", "4", "unstable")),
        )
        for label, rows, targets, want in cases:
            with self.subTest(label):
                table = make_table(*rows)
                got = self.assert_returns(merge_peaks.derive_stability, table, targets)
                self.assertIs(got, table)
                entry = table[PIXEL_U]
                self.assertEqual((entry.analysis_count, entry.expected_count, entry.stability), want)
        with self.subTest("j"):
            table = make_table(dataclasses.replace(U3, peak_lat="70.00000000", peak_lon="139.00000000"))
            with self.assertRaises(ValueError):
                merge_peaks.derive_stability(table, TARGETS)


def table_of_ut16():
    """UT 16 の表。画素の (gy, gx) の昇順と逆の順で入れる（LP4 の並べ替えが効くことを見分けるため）。"""
    table = make_table(
        peak_row(ROW_B10, PIXEL_B10),
        peak_row(ROW_S, PIXEL_S),
        peak_row(ROW_L, PIXEL_L),
        peak_row(ROW_U, PIXEL_U),
    )
    return merge_peaks.derive_stability(table, TARGETS)


def land_peak(lat, lon, line_no, path):
    return merge_peaks.LandPeak("試験峰", lat, lon, line_no, path)


def lw1(path, line_no, lat, lon):
    return (
        f"陸地最高峰リストの行の 30m 以内にピークが無い: {path} の {line_no} 行目 試験峰（{lat},{lon}）",
        f"--mesh で範囲を絞った統合なら対処は要らない。全国の統合なら、{path} の {line_no} 行目の座標を確かめる",
    )


def lw2(path, line_no):
    """行 L と同じ座標の行が、陸のコルで確定した行 L に当たったときの LW2。"""
    return (
        "陸地最高峰リストの行に当たったピークは陸のコルで確定しているので書き換えなかった: "
        f"{path} の {line_no} 行目 試験峰（35.36058364,138.72781992）: "
        "ピーク 35.36058364,138.72781992、コル 35.34308245,138.74884844 標高 1000.00",
        f"{path} の {line_no} 行目が島の最高峰を指しているかを確かめる",
    )


def lp4(path, line_no, peaks):
    """行 U と同じ座標のリストの行の LP4。"""
    return (
        "陸地最高峰リストの行の 30m 以内にピークが 2 つ以上ある: "
        f"{path} の {line_no} 行目 試験峰（35.36058364,138.72739077）: {peaks}",
        f"{path} の {line_no} 行目の座標を、当てたいピークの緯度経度に直してから、{RERUN}。"
        "当たったピークどうしも 30m 以内にあって直せないときは、解析の欠陥として起票する",
    )


class ApplyLandPeaksTest(SameProcessTest):
    def test_ut_merge_peaks_016(self):  # trace: UT-merge_peaks-016
        path = os.path.join(make_tmp(self), "land.csv")
        at_u = ("35.36058364", "138.72739077")
        at_s = ("35.36058364", "138.77030611")
        at_l = ("35.36058364", "138.72781992")
        north_over = ("35.36085344", "138.72739077")
        north_under = ("35.36085343", "138.72739077")
        cases = (
            ("a", [land_peak(*at_u, 2, path)], True, []),
            ("b", [land_peak(*at_s, 2, path)], False, []),
            ("c", [land_peak(*at_l, 2, path)], False, [lw2(path, 2)]),
            ("d", [land_peak(*north_over, 2, path)], False, [lw1(path, 2, *north_over)]),
            ("e", [land_peak(*north_under, 2, path)], True, []),
            ("f", [land_peak(*at_u, 2, path), land_peak(*at_u, 3, path)], True, []),
            ("g", [land_peak(*at_l, 2, path), land_peak(*at_l, 3, path)], False, [lw2(path, 2), lw2(path, 3)]),
        )
        for label, land, fixed, warnings in cases:
            with self.subTest(label):
                table = table_of_ut16()
                want = copy.deepcopy(table)
                if fixed:
                    want[PIXEL_U].rep = dataclasses.replace(
                        want[PIXEL_U].rep,
                        key_col_resolved=True,
                        col_elev="0.00",
                        prominence="1500.00",
                        col_lat="0.00000000",
                        col_lon="0.00000000",
                        col_margin_px="-1",
                    )
                    want[PIXEL_U].sea_fixed = True
                self.assertEqual(self.assert_returns(merge_peaks.apply_land_peaks, table, land), warnings)
                self.assertEqual(table, want)
                if fixed:
                    entry = table[PIXEL_U]
                    self.assertEqual(
                        (entry.rep.peak_lat, entry.rep.peak_lon, entry.rep.peak_elev, entry.rep.analysis_id),
                        ("35.36058364", "138.72739077", "1500.00", "3-5338"),
                    )
                    self.assertEqual(
                        (entry.analysis_count, entry.expected_count, entry.stability), ("1", "8", "unstable")
                    )

    def test_ut_merge_peaks_017(self):  # trace: UT-merge_peaks-017
        path = os.path.join(make_tmp(self), "land.csv")
        land = [land_peak("35.36058364", "138.72739077", 2, path)]
        with self.subTest("a"):
            table = table_of_ut16()
            peaks = "、".join(
                (
                    "35.36058364,138.72739077 標高 1500.00 距離 30.00m",
                    "35.36058364,138.72781992 標高 1600.00 距離 30.00m",
                    "35.36058364,138.77030611 標高 800.00 距離 30.00m",
                    "35.36023365,138.72739077 標高 1800.00 距離 30.00m",
                )
            )
            with mock.patch.object(merge_peaks.cmp5_common, "great_circle_m", lambda *args: 30.0):
                self.assert_stops(merge_peaks.apply_land_peaks, (table, land), 1, *lp4(path, 2, peaks))
        with self.subTest("b"):
            table = table_of_ut16()
            want = copy.deepcopy(table)
            over = math.nextafter(30.0, math.inf)
            with mock.patch.object(merge_peaks.cmp5_common, "great_circle_m", lambda *args: over):
                got = self.assert_returns(merge_peaks.apply_land_peaks, table, land)
            self.assertEqual(got, [lw1(path, 2, "35.36058364", "138.72739077")])
            self.assertEqual(table, want)

    def test_ut_merge_peaks_018(self):  # trace: UT-merge_peaks-018
        # 画素の (gy, gx) の昇順（U、E2）と逆の順で入れる
        table = make_table(peak_row(ROW_E2, PIXEL_E2), peak_row(ROW_U, PIXEL_U))
        path = write_file(
            os.path.join(make_tmp(self), "land.csv"),
            "name,peak_lat,peak_lon\n遠い峰,35.0,135.0\n試験峰,35.36058364,138.72739077\n",
        )
        land = self.assert_returns(merge_peaks.read_land_peaks, path)
        peaks = "35.36058364,138.72739077 標高 1500.00 距離 0.00m、35.36058364,138.72747660 標高 1490.00 距離 7.78m"
        # assert_stops は標準エラー出力の全体を照らすので、遠い峰の LW1 が出ないことも確かめる
        self.assert_stops(merge_peaks.apply_land_peaks, (table, land), 1, *lp4(path, 3, peaks))


class FilterByProminenceTest(SameProcessTest):
    def test_ut_merge_peaks_019(self):  # trace: UT-merge_peaks-019
        def resolved(prominence, analysis_id, pixel, is_normal=True):
            line = edit_row(ROW_L, prominence=prominence, analysis_id=analysis_id)
            return peak_row(line, pixel, is_normal)

        def unresolved(analysis_id, pixel, is_normal):
            return peak_row(edit_row(ROW_U, analysis_id=analysis_id), pixel, is_normal)

        pixels = [(7426886 + i, 3312429) for i in range(6)]
        k1, k2, k3, k4, k5, k6 = pixels
        table = make_table(
            resolved("150.00", "3-5338", k1),
            resolved("149.99", "3-5338", k2),
            resolved("140.00", "4-5338-NW", k3, False),
            unresolved("3-5338", k4, True),
            unresolved("4-5338-NW", k5, False),
            resolved("150", "5-5338-SE", k6, False),
        )
        before = copy.deepcopy(table)
        original = dict(table)
        kept, dropped, wide_dropped = self.assert_returns(merge_peaks.filter_by_prominence, table, 150)
        self.assertEqual(list(kept), [k1, k4, k5, k6])
        for pixel in kept:
            self.assertIs(kept[pixel], original[pixel])
        self.assertEqual(dropped, 2)
        self.assertEqual(wide_dropped, [before[k3]])
        self.assertIs(wide_dropped[0], original[k3])
        self.assertEqual(list(table), pixels)
        self.assertEqual(table, before)


def table_of_ut20():
    """UT 20 の (a) の表。行 S・行 B10・行 L の代表をこの順に入れる。"""
    return {
        pixel: merge_peaks.PeakEntry(
            rep=peak_row(line, pixel), analysis_count="1", expected_count="8", stability="confirmed"
        )
        for line, pixel in ((ROW_S, PIXEL_S), (ROW_B10, PIXEL_B10), (ROW_L, PIXEL_L))
    }


MERGED_HEADER = f"{PEAK_HEADER},analysis_count,expected_count,stability\n"


class WriteMergedPeakTest(SameProcessTest):
    def make_results(self):
        results = os.path.join(make_tmp(self), "results")
        os.mkdir(results)
        return os.path.join(results, "merged_peak.csv")

    def test_ut_merge_peaks_020(self):  # trace: UT-merge_peaks-020
        with self.subTest("a"):
            out_path = self.make_results()
            write_file(out_path, "old")
            write_file(out_path + ".tmp", "x")
            self.assertEqual(self.assert_returns(merge_peaks.write_merged_peak, table_of_ut20(), out_path), 3)
            want = MERGED_HEADER + "".join(f"{line},1,8,confirmed\n" for line in (ROW_L, ROW_S, ROW_B10))
            self.assertEqual(Path(out_path).read_bytes(), want.encode("utf-8"))
            self.assertFalse(os.path.lexists(out_path + ".tmp"))
            self.assertIs(merge_peaks._replacing, True)
        with self.subTest("b"):
            out_path = self.make_results()
            self.assertEqual(self.assert_returns(merge_peaks.write_merged_peak, {}, out_path), 0)
            self.assertEqual(Path(out_path).read_bytes(), MERGED_HEADER.encode("utf-8"))

    def test_ut_merge_peaks_021(self):  # trace: UT-merge_peaks-021
        def stops(out_path, reason):
            merge_peaks._replacing = False
            self.assert_stops(
                merge_peaks.write_merged_peak,
                (table_of_ut20(), out_path),
                1,
                f"merged_peak.csv を書けない: {out_path}: {reason}",
                f"{os.path.dirname(out_path)} の空きと権限を確かめてから、{RERUN}",
            )

        with self.subTest("a"):
            stops(os.path.join(make_tmp(self), "results", "merged_peak.csv"), "No such file or directory")
        with self.subTest("b"):
            out_path = self.make_results()
            os.mkdir(out_path)
            stops(out_path, "Is a directory")
            self.assertFalse(os.path.lexists(out_path + ".tmp"))
            self.assertIs(merge_peaks._replacing, False)
        with self.subTest("c"):
            out_path = self.make_results()
            write_file(out_path, "old")
            with mock.patch("os.fsync", side_effect=OSError(28, "No space left on device")):
                stops(out_path, "No space left on device")
            self.assertFalse(os.path.lexists(out_path + ".tmp"))
            self.assertEqual(Path(out_path).read_bytes(), b"old")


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
    """UT 1.2「子で関数を呼ぶ形」。(終了コード, 標準出力, 標準エラー出力) を返す。"""
    code = f"import sys; sys.path.insert(0, {str(ROOT / 'scripts')!r})\n{program}"
    return run_proc(test, [sys.executable, "-c", code])


def run_proc(test: unittest.TestCase, argv: list[str], cwd: str | None = None) -> tuple[int, str, str]:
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


class OpenInputTest(unittest.TestCase):
    def read_land_in_child(self, path):
        """子で read_land_peaks を呼ぶ。戻れば LandPeak のフィールドを標準出力に JSON で書く。"""
        program = f"""
import dataclasses
import json
import merge_peaks
rows = merge_peaks.read_land_peaks({path!r})
print(json.dumps([dataclasses.asdict(r) for r in rows]))
"""
        return run_child(self, program)

    def test_ut_merge_peaks_028(self):  # trace: UT-merge_peaks-028
        content = "name,peak_lat,peak_lon\n試験峰,35.36058364,138.72739077\n"
        for label, kind in (("a", "permission"), ("b", "pipe"), ("c", "enotdir"), ("d", "link")):
            with self.subTest(label, func="read_land_peaks"):
                if kind == "permission" and os.geteuid() == 0:
                    self.skipTest("root は権限の拒否を受けない")
                path = place_input(self, kind, "land_peaks.csv", content)
                code, out, err = self.read_land_in_child(path)
                if kind == "link":
                    self.assertEqual(code, 0, err)
                    want = merge_peaks.LandPeak("試験峰", "35.36058364", "138.72739077", 2, path)
                    self.assertEqual(json.loads(out), [dataclasses.asdict(want)])
                    continue
                if kind == "enotdir":
                    what = f"陸地最高峰リストが無い: {path}"
                    action = f"{path} を置いてから、{RERUN}"
                else:
                    reason = "Permission denied" if kind == "permission" else "通常のファイルでない"
                    what = f"陸地最高峰リストを読めない: {path}: {reason}"
                    action = f"{path} の読み取りの権限と、UTF-8 で保存されていることを確かめてから、{RERUN}"
                self.assertEqual(code, 1, err)
                self.assertEqual(err, f"ERROR: {what}\n対処: {action}\n")
        with self.subTest("e", func="read_peak_rows"):
            path = place_input(self, "pipe", "3-5339.csv", "")
            code, _, err = run_child(
                self, f"import merge_peaks\nlist(merge_peaks.read_peak_rows({path!r}, '3-5339', True))\n"
            )
            what, action = pm2(path, "通常のファイルでない")
            self.assertEqual(code, 1, err)
            self.assertEqual(err, f"ERROR: {what}\n対処: {action}\n")


# UT 7.2 の「子のプロセス」
LAND_HEADER = "name,peak_lat,peak_lon\n"
LAND_U = "試験峰,35.36058364,138.72739077\n"
LAND_Q = "試験島,35.36058364,138.81322145\n"
LAND_FAR = "遠い峰,35.0,135.0\n"
ROW_Q = "35.36058364,138.81322145,120.00,0.00000000,0.00000000,,,false,1,3-5338"
TIME_RE = r"\d{4}-\d{2}-\d{2}T\d{2}:\d{2}:\d{2}[+-]\d{2}:\d{2}"


class Tree:
    """一時のソースツリー <tmp>/src と、設定・データ・作業の置き場。"""

    def __init__(self, test: unittest.TestCase):
        self.test = test
        self.tmp = make_tmp(test)
        tmp = self.tmp
        os.makedirs(f"{tmp}/src/scripts")
        os.makedirs(f"{tmp}/src/params")
        for name in ("merge_peaks.py", "common.py", "cmp5_common.py"):
            shutil.copy(ROOT / "scripts" / name, f"{tmp}/src/scripts/{name}")
        write_file(f"{tmp}/src/params/mesh_list_japan.txt", "".join(f"{c}\n" for c in sorted(TARGETS | {"5438"})))
        write_file(f"{tmp}/src/params/land_highest_peaks.csv", LAND_HEADER)
        self.write_ini()
        os.makedirs(f"{tmp}/data/boundaries")
        write_file(f"{tmp}/data/boundaries/nt_excluded_meshes.txt", "5438\n")
        os.makedirs(f"{tmp}/data/results/csv")
        os.makedirs(f"{tmp}/work")

    def write_ini(self, extra: str = ""):
        write_file(f"{self.tmp}/c.ini", f"[paths]\ndata_dir = {self.tmp}/data\nlog_dir = {self.tmp}/logs\n{extra}")

    @property
    def land_path(self) -> str:
        return f"{self.tmp}/src/params/land_highest_peaks.csv"

    @property
    def csv_dir(self) -> str:
        return f"{self.tmp}/data/results/csv"

    @property
    def merged_path(self) -> str:
        return f"{self.tmp}/data/results/merged_peak.csv"

    @property
    def redo(self) -> str:
        opt = f" --config {self.tmp}/c.ini"
        return f"scripts/run_pipeline.sh{opt} を --phase なしで起動して、フェーズ2 から通しでやり直す"

    def put_csv(self, name: str, *lines: str):
        write_file(f"{self.csv_dir}/{name}", PEAK_HEADER + "\n" + "".join(f"{x}\n" for x in lines))

    def run(self, *args: str, config: str | None = None) -> tuple[int, str, str]:
        """起動口を、UT 7.2 の形で起動する。"""
        config = f"{self.tmp}/c.ini" if config is None else config
        return run_proc(
            self.test,
            [sys.executable, f"{self.tmp}/src/scripts/merge_peaks.py", "--config", config, *args],
            f"{self.tmp}/work",
        )

    def run_driver(self, patch: str, *args: str) -> tuple[int, str, str]:
        """UT 7.2 の 023 (d)・029 のドライバを -c で起動する。"""
        program = (
            "import sys\n"
            f"sys.path.insert(0, {self.tmp + '/src/scripts'!r})\n"
            f"sys.argv = ['merge_peaks.py', '--config', {self.tmp + '/c.ini'!r}, *{list(args)!r}]\n"
            "import errno, os, signal, merge_peaks\n"
            f"{patch}\n"
            "merge_peaks.main()\n"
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

    def merged(self) -> bytes:
        return Path(self.merged_path).read_bytes()


def err_lines(what: str, action: str, kind: str = "ERROR") -> str:
    return f"{kind}: {what}\n対処: {action}\n"


def assert_l3(test: unittest.TestCase, line: str, code: int, signame: str | None = None):
    how = f"（{signame} を受けて止まった）" if signame else ""
    pattern = rf"^終了: 終了コード {code}{re.escape(how)}、終了時刻 {TIME_RE}、所要時間 \d+\.\d{{3}} 秒$"
    test.assertRegex(line, pattern)


def ml3(items: str, state: str = "merged_peak.csv は書き換えていない") -> str:
    return f"結果の要約: 途中で止まった（{items}）。{state}"


class MainTest(unittest.TestCase):
    def test_ut_merge_peaks_022(self):  # trace: UT-merge_peaks-022
        t = Tree(self)
        write_file(t.land_path, LAND_HEADER + LAND_U + LAND_Q + LAND_FAR)
        t.put_csv("3-5338.csv", ROW_U, ROW_L, ROW_S, ROW_Q)
        t.put_csv("4-5338-NW.csv", edit_row(ROW_B10, prominence="140.00", analysis_id="4-5338-NW"))
        write_file(f"{t.csv_dir}/5338.csv", "x")
        code, _, err = t.run()
        self.assertEqual(code, 0, err)
        want_err = (
            err_lines(
                f"名前が解析識別子の形に合わない .csv を読まなかった: {t.csv_dir}/5338.csv",
                f"要らないファイルなら {t.csv_dir} の外へ移すか消す",
                "WARNING",
            )
            + err_lines(
                f"陸地最高峰リストの行の 30m 以内にピークが無い: {t.land_path} の 4 行目 遠い峰（35.0,135.0）",
                f"--mesh で範囲を絞った統合なら対処は要らない。全国の統合なら、{t.land_path} の 4 行目の座標を確かめる",
                "WARNING",
            )
            + err_lines(
                "広域解析で確定したピークを最終フィルタで落とした（プロミネンスが小さく出た見込みがある）: "
                "35.36023365,138.72739077 ピーク標高 1800.00 コル標高 1000.00 プロミネンス 140.00 4-5338-NW",
                "一覧のピークを地形図で確かめる（merged_peak.csv は変えていない）",
                "WARNING",
            )
        )
        self.assertEqual(err, want_err)
        sea_u = "35.36058364,138.72739077,1500.00,0.00000000,0.00000000,0.00,1500.00,true,-1,3-5338,1,8,unstable"
        want = MERGED_HEADER + f"{sea_u}\n{ROW_L},1,8,unstable\n{ROW_S},1,8,unstable\n"
        self.assertEqual(t.merged(), want.encode("utf-8"))
        lines = t.log_lines()
        self.assertEqual(
            lines[-2],
            "結果の要約: 読んだ per-mesh CSV 1 件（通常）・1 件（広域）、行 5、ピーク 5、海面確定 2、"
            "最終フィルタで落とした 2、merged_peak.csv に書いた行 3",
        )
        assert_l3(self, lines[-1], 0)

    def test_ut_merge_peaks_023(self):  # trace: UT-merge_peaks-023
        bad_csv = "lat,lon,elev\n"
        for label, land, count in (("a", LAND_HEADER + LAND_U + LAND_Q, 2), ("b", LAND_HEADER, 0)):
            with self.subTest(label):
                t = Tree(self)
                write_file(f"{t.csv_dir}/3-5338.csv", bad_csv)
                write_file(t.land_path, land)
                code, _, err = t.run("--check-land-peaks")
                self.assertEqual(code, 0, err)
                self.assertEqual(t.log_lines()[-2], f"結果の要約: 陸地最高峰リストの書式を確かめた（{count} 件）")
                self.assertNotIn("per-mesh CSV の書式が違う", err)
                self.assertFalse(os.path.exists(t.merged_path))
        with self.subTest("c"):
            t = Tree(self)
            write_file(f"{t.csv_dir}/3-5338.csv", bad_csv)
            write_file(t.land_path, "name,lat,lon\n")
            code, _, err = t.run("--check-land-peaks")
            detail = "見出しの行が name,peak_lat,peak_lon でない: name,lat,lon"
            what = f"陸地最高峰リストの書式が違う: {t.land_path}: {detail}"
            action = f"{t.land_path} を name,peak_lat,peak_lon の見出しと 1 行 1 件の形に直してから、{RERUN}"
            self.assertEqual(code, 1, err)
            self.assertEqual(err, err_lines(what, action))
            lines = t.log_lines()
            want = [f"ERROR: {what}", f"対処: {action}", ml3("陸地最高峰リストの件数はまだ数えていない")]
            self.assertEqual(lines[-4:-1], want)
            assert_l3(self, lines[-1], 1)
            self.assertFalse(os.path.exists(t.merged_path))
            self.assertNotIn("per-mesh CSV の書式が違う", err)
        with self.subTest("d"):
            t = Tree(self)
            write_file(f"{t.csv_dir}/3-5338.csv", bad_csv)
            write_file(t.land_path, LAND_HEADER + LAND_U + LAND_Q)
            patch = (
                "real = merge_peaks.read_land_peaks\n"
                "def fake(path):\n"
                "    result = real(path)\n"
                "    os.kill(os.getpid(), signal.SIGTERM)\n"
                "    return result\n"
                "merge_peaks.read_land_peaks = fake\n"
            )
            code, _, err = t.run_driver(patch, "--check-land-peaks")
            self.assertEqual(code, 143, err)
            self.assertEqual([x for x in err.splitlines() if x.startswith("ERROR:")], [], err)
            lines = t.log_lines()
            self.assertEqual(lines[-2], ml3("陸地最高峰リスト 2 件"))
            assert_l3(self, lines[-1], 143, "SIGTERM")
            self.assertFalse(os.path.exists(t.merged_path))
            self.assertNotIn("per-mesh CSV の書式が違う", err)

    def test_ut_merge_peaks_024(self):  # trace: UT-merge_peaks-024
        with self.subTest("a"):
            t = Tree(self)
            t.write_ini("[analysis]\nprominence_primary_m = 150\n")
            self.assertFalse(os.path.exists(f"{t.tmp}/logs"))
            code, out, err = t.run()
            self.assertEqual(code, 2, err)
            what = (
                "プロミネンス一次フィルタ閾値が最終フィルタ閾値以上: "
                "[analysis] prominence_primary_m = 150（ファイル）、"
                f"[merge] prominence_final_m = 150（デフォルト）（{t.tmp}/c.ini）"
            )
            action = (
                "[analysis] prominence_primary_m を [merge] prominence_final_m より小さくする"
                "（100 以上 150 未満の整数）"
            )
            self.assertEqual(err, err_lines(what, action))
            self.assertEqual(out, "")
            self.assertFalse(os.path.exists(f"{t.tmp}/logs"))
        with self.subTest("b"):
            t = Tree(self)
            self.assertFalse(os.path.exists(f"{t.tmp}/logs"))
            code, out, err = t.run(config="c.ini")
            self.assertEqual(code, 2, err)
            what = "--config のパスが絶対パスでない: c.ini"
            self.assertEqual(err, err_lines(what, "--config に設定ファイルの絶対パスを渡す"))
            self.assertEqual(out, "")
            self.assertFalse(os.path.exists(f"{t.tmp}/logs"))

    def test_ut_merge_peaks_025(self):  # trace: UT-merge_peaks-025
        zero = "読み終えた per-mesh CSV 0 件（通常）・0 件（広域）、行 0、ピーク 0"
        for label in "abcd":
            with self.subTest(label):
                t = Tree(self)
                write_file(t.merged_path, "old")
                path = f"{t.csv_dir}/3-5338.csv"
                items = zero
                if label == "a":
                    what, action = f"統合する per-mesh CSV が 1 つも無い: {t.csv_dir}", t.redo
                elif label == "b":
                    t.put_csv("3-5338.csv", edit_row(ROW_L, analysis_id="3-5339"))
                    what = f"per-mesh CSV の書式が違う: {path}: 2 行目の analysis_id が ファイル名と違う: 3-5339"
                    action = t.redo
                elif label == "c":
                    nt = f"{t.tmp}/data/boundaries/nt_excluded_meshes.txt"
                    os.remove(nt)
                    opt = f" --config {t.tmp}/c.ini"
                    what = f"メッシュコードのリストが無い: {nt}"
                    action = (
                        "権限か種類（ディレクトリなど）が原因で読めないときは、それを直してから、"
                        f"scripts/run_pipeline.sh{opt} を --phase なしで起動して、フェーズ2 から通しでやり直す。"
                        "無いか、中身が壊れている（UTF-8 として読めない、4 桁の数字でない行がある）ときは、"
                        f"venv/bin/python3 scripts/preprocess_boundaries.py{opt} --rebuild を起動して正常に終えてから、"
                        f"venv/bin/python3 scripts/fetch_tiles.py{opt} を起動し"
                        "（作り直すと取得完了の記録も消えるので、取得は日本全土をやり直す）、"
                        f"scripts/run_pipeline.sh{opt} を --phase なしで起動して、フェーズ2 から通しでやり直す"
                    )
                else:
                    t.put_csv("3-5338.csv", ROW_L, edit_row(ROW_L, analysis_id="3-5339"))
                    what = f"per-mesh CSV の書式が違う: {path}: 3 行目の analysis_id が ファイル名と違う: 3-5339"
                    action = t.redo
                    items = "読み終えた per-mesh CSV 0 件（通常）・0 件（広域）、行 1、ピーク 1"
                code, _, err = t.run()
                self.assertEqual(code, 1, err)
                self.assertEqual(err, err_lines(what, action))
                lines = t.log_lines()
                self.assertEqual(lines[-4:-1], [f"ERROR: {what}", f"対処: {action}", ml3(items)])
                assert_l3(self, lines[-1], 1)
                self.assertEqual(t.merged(), b"old")

    def test_ut_merge_peaks_026(self):  # trace: UT-merge_peaks-026
        t = Tree(self)
        t.put_csv("3-5338.csv", ROW_L)
        t.put_csv("4-5338-NW.csv", edit_row(ROW_B10, analysis_id="4-5338-NW"))
        want = (MERGED_HEADER + f"{ROW_L},1,8,unstable\n").encode("utf-8")
        with self.subTest("1"):
            code, _, err = t.run("--mesh", "5338")
            self.assertEqual(code, 0, err)
            self.assertEqual(err, "")
            self.assertEqual(t.merged(), want)
        write_file(f"{t.tmp}/m.txt", "5338\n5339\n")
        pw2 = err_lines(
            "--mesh のコードに対応する通常の per-mesh CSV が無い: 5339",
            "フェーズ2 の解析のログで、そのメッシュを解析しなかった理由を確かめる",
            "WARNING",
        )
        with self.subTest("2"):
            code, _, err = t.run("--mesh", f"{t.tmp}/m.txt")
            self.assertEqual(code, 0, err)
            self.assertEqual(err, pw2)
            self.assertEqual(t.merged(), want)
        write_file(f"{t.csv_dir}/5338.csv", "x")
        pw1 = err_lines(
            f"名前が解析識別子の形に合わない .csv を読まなかった: {t.csv_dir}/5338.csv",
            f"要らないファイルなら {t.csv_dir} の外へ移すか消す",
            "WARNING",
        )
        with self.subTest("3"):
            code, _, err = t.run("--mesh", f"{t.tmp}/m.txt")
            self.assertEqual(code, 0, err)
            self.assertEqual(err, pw1 + pw2)
            self.assertEqual(t.merged(), want)

    def test_ut_merge_peaks_027(self):  # trace: UT-merge_peaks-027
        t = Tree(self)
        t.put_csv("3-5338.csv")
        code, _, err = t.run()
        self.assertEqual(code, 0, err)
        self.assertEqual(err, "")
        self.assertEqual(t.merged(), MERGED_HEADER.encode("utf-8"))
        self.assertEqual(
            t.log_lines()[-2],
            "結果の要約: 読んだ per-mesh CSV 1 件（通常）・0 件（広域）、行 0、ピーク 0、海面確定 0、"
            "最終フィルタで落とした 0、merged_peak.csv に書いた行 0",
        )

    def test_ut_merge_peaks_029(self):  # trace: UT-merge_peaks-029
        state_after = "merged_peak.csv の置き換えに入った後に止まった（書き換えたかは分からない）"
        items = "読み終えた per-mesh CSV 1 件（通常）・0 件（広域）、行 0、ピーク 0"
        after_write = (
            "real = merge_peaks.write_merged_peak\n"
            "def fake(*a, **k):\n"
            "    result = real(*a, **k)\n"
            "    os.kill(os.getpid(), signal.SIGnnn)\n"
            "    return result\n"
            "merge_peaks.write_merged_peak = fake\n"
        )
        replace_fails = (
            "real_replace = os.replace\n"
            "def fake_replace(src, dst, *a, **k):\n"
            "    if os.path.basename(dst) == 'merged_peak.csv':\n"
            "        raise OSError(errno.EIO, 'Input/output error')\n"
            "    return real_replace(src, dst, *a, **k)\n"
            "os.replace = fake_replace\n"
        )
        kill_on_remove = (
            "real_remove = os.remove\n"
            "def fake_remove(path, *a, **k):\n"
            "    real_remove(path, *a, **k)\n"
            "    if os.path.basename(str(path)) == 'merged_peak.csv.tmp':\n"
            "        os.kill(os.getpid(), signal.SIGTERM)\n"
            "os.remove = fake_remove\n"
        )
        cases = {
            "a": (after_write.replace("SIGnnn", "SIGTERM"), 143, "SIGTERM"),
            "b": (after_write.replace("SIGnnn", "SIGINT"), 130, "SIGINT"),
            "c": (replace_fails, 1, None),
            "d": (replace_fails + kill_on_remove, 143, "SIGTERM"),
        }
        for label, (patch, want_code, signame) in cases.items():
            with self.subTest(label):
                t = Tree(self)
                t.put_csv("3-5338.csv")
                write_file(t.merged_path, "old")
                code, _, err = t.run_driver(patch)
                self.assertEqual(code, want_code, err)
                self.assertEqual([n for n in os.listdir(f"{t.tmp}/data/results") if n.endswith(".tmp")], [])
                lines = t.log_lines()
                assert_l3(self, lines[-1], want_code, signame)
                if label in "ab":
                    self.assertEqual(t.merged(), MERGED_HEADER.encode("utf-8"))
                    self.assertEqual([x for x in err.splitlines() if x.startswith("ERROR:")], [], err)
                    self.assertEqual(lines[-2], ml3(items, state_after))
                    continue
                self.assertEqual(t.merged(), b"old")
                if label == "c":
                    what = f"merged_peak.csv を書けない: {t.merged_path}: Input/output error"
                    action = f"{t.tmp}/data/results の空きと権限を確かめてから、{RERUN}"
                    self.assertEqual(err, err_lines(what, action))
                    self.assertEqual(lines[-4:-1], [f"ERROR: {what}", f"対処: {action}", ml3(items)])
                else:
                    self.assertEqual([x for x in err.splitlines() if x.startswith("ERROR:")], [], err)
                    self.assertEqual(lines[-2], ml3(items))


if __name__ == "__main__":
    unittest.main()
