"""scripts/cmp5_common.py の単体テスト（UT 7.1 CMP5 の共通部品）。

期待値は LLD 2.4・7.1 と UT 7.1 から導いた値で、cmp5_common の定数や出力から写していない。
"""

import importlib
import json
import math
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
cmp5_common = importlib.import_module("cmp5_common")

CHILD_LIMIT = 60.0  # 子が終わるのを待つ上限（秒。UT 1.2「待ちの上限」）
RECOVER_LIMIT = 5.0  # 止めた後の回収の上限（秒）

# UT 7.1 の「13 列の見出し」「13 列の 3 行」
HEADER_13 = (
    "peak_lat,peak_lon,peak_elev,col_lat,col_lon,col_elev,prominence,key_col_resolved,"
    "col_margin_px,analysis_id,analysis_count,expected_count,stability"
)
KEYS_13 = HEADER_13.split(",")
KEYS_6 = ["peak_lat", "peak_lon", "key_col_resolved", "col_lat", "col_lon", "analysis_id"]
KEYS_3 = ["peak_lat", "peak_lon", "key_col_resolved"]
ROW_A = "34.99999777,135.00002146,1234.5,35.01234568,135.10000000,1100.0,134.5,true,12,3-5235,3,9,confirmed"
ROW_B = "36.00465613,139.99880075,800.0,0.00000000,0.00000000,,,false,-1,5-5439-NW,0,,-"
ROW_C = "34.99999777,135.00006437,50.0,0.00000000,0.00000000,0.00,50.0,true,-1,3-5235,2,9,unstable"


def write_temp_file(test: unittest.TestCase, name: str, data: bytes) -> str:
    """一時のディレクトリにファイルを書いて絶対パスを返す。ディレクトリはテストの後に消す。"""
    tmp = tempfile.TemporaryDirectory()
    test.addCleanup(tmp.cleanup)
    path = os.path.join(os.path.abspath(tmp.name), name)
    with open(path, "wb") as f:
        f.write(data)
    return path


def write_lines(test: unittest.TestCase, *lines: str) -> str:
    """行末を LF にした merged_peak.csv を一時のディレクトリに書いて絶対パスを返す。"""
    return write_temp_file(test, "merged_peak.csv", "".join(line + "\n" for line in lines).encode("utf-8"))


def replaced(row: str, **values: str) -> str:
    """13 列の行の、名前を指した列の値だけを替える。"""
    fields = row.split(",")
    for column, value in values.items():
        fields[KEYS_13.index(column)] = value
    return ",".join(fields)


def place_input(test: unittest.TestCase, kind: str, name: str, content: bytes) -> str:
    """UT 1.2「入力ファイルの開き方の置き方」で <名前> を置き、渡すパスを返す。呼ぶごとに <tmp> を作り直す。"""
    tmpdir = tempfile.TemporaryDirectory()
    test.addCleanup(tmpdir.cleanup)
    tmp = os.path.abspath(tmpdir.name)
    if kind == "permission":
        locked = os.path.join(tmp, "locked")
        os.mkdir(locked)
        path = os.path.join(locked, name)
        Path(path).write_bytes(content)
        os.chmod(locked, 0o000)
        test.addCleanup(os.chmod, locked, 0o755)  # 後始末は登録の逆順なので、一時のディレクトリを消す前に戻る
    elif kind == "pipe":
        path = os.path.join(tmp, name)
        os.mkfifo(path)
    elif kind == "enotdir":
        Path(tmp, "plain").write_bytes(b"plain")
        path = os.path.join(tmp, "plain", name)
    elif kind == "link":
        os.mkdir(os.path.join(tmp, "real"))
        Path(tmp, "real", name).write_bytes(content)
        path = os.path.join(tmp, name)
        os.symlink(os.path.join(tmp, "real", name), path)
    else:
        raise ValueError(kind)
    return path


def reap_child(proc: subprocess.Popen) -> None:
    """テストが終わっても子が残っていたら、グループごと止めて回収する（後始末）。"""
    if proc.poll() is None:
        try:
            os.killpg(proc.pid, signal.SIGKILL)
        except OSError:
            proc.kill()
    for pipe in (proc.stdout, proc.stderr):
        pipe.close()
    try:
        proc.wait(timeout=RECOVER_LIMIT)
    except subprocess.TimeoutExpired:
        pass


def stop_child(test: unittest.TestCase, proc: subprocess.Popen) -> None:
    """期限を過ぎた子をプロセスグループごと SIGKILL で止めて回収し、そのケースを不合格にする。"""
    recover = time.monotonic() + RECOVER_LIMIT
    notes = ["子が上限の時間内に終わらなかった"]
    try:
        os.killpg(proc.pid, signal.SIGKILL)
    except ProcessLookupError:
        pass
    except OSError as e:
        notes.append(f"グループへの送信が失敗した（{e}）ので pid に送った")
        proc.kill()
    try:
        proc.communicate(timeout=max(0.0, recover - time.monotonic()))
    except subprocess.TimeoutExpired:
        for pipe in (proc.stdout, proc.stderr):
            pipe.close()
        try:
            proc.wait(timeout=max(0.0, recover - time.monotonic()))
        except subprocess.TimeoutExpired:
            notes.append(f"子 {proc.pid} を回収できなかった")
    test.fail("。".join(notes))


def run_child(test: unittest.TestCase, program: str) -> tuple[int, bytes, bytes]:
    """UT 1.2「子で関数を呼ぶ形」。(終了コード, 標準出力, 標準エラー出力) を返す。"""
    code = f"import sys; sys.path.insert(0, {str(ROOT / 'scripts')!r})\n" + program
    deadline = time.monotonic() + CHILD_LIMIT
    proc = subprocess.Popen(
        [sys.executable, "-c", code],
        stdin=subprocess.DEVNULL,
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        process_group=0,
    )
    test.addCleanup(reap_child, proc)
    try:
        out, err = proc.communicate(timeout=max(0.0, deadline - time.monotonic()))
    except subprocess.TimeoutExpired:
        stop_child(test, proc)
    return proc.returncode, out, err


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


class ReadMergedPeakTest(unittest.TestCase):
    def read(self, path, columns):
        return list(cmp5_common.read_merged_peak(path, columns))

    def assert_input_error(self, caught, symbol, what):
        self.assertEqual(caught.exception.symbol, symbol)
        self.assertEqual(caught.exception.what, what)

    def assert_format_error(self, caught, path, detail):
        self.assert_input_error(caught, "MP3", f"merged_peak.csv の書式が違う: {path}: {detail}")

    def test_ut_cmp5_common_009(self):  # trace: UT-cmp5_common-009
        path = write_lines(self, HEADER_13, ROW_A, ROW_B, ROW_C)
        rows = self.read(path, cmp5_common.MERGED_PEAK_ALL_COLUMNS)
        self.assertEqual(len(rows), 3)
        self.assertEqual([r.line_no for r in rows], [2, 3, 4])
        self.assertTrue(os.path.isabs(path))
        for row, text in zip(rows, (ROW_A, ROW_B, ROW_C), strict=True):
            self.assertIs(type(row), cmp5_common.MergedPeakRow)
            self.assertEqual(row.path, path)
            self.assertEqual(list(row.values), KEYS_13)
            self.assertEqual(list(row.values.values()), text.split(","))
        for column in ("col_elev", "prominence", "expected_count"):
            self.assertEqual(rows[1].values[column], "")

    def test_ut_cmp5_common_010(self):  # trace: UT-cmp5_common-010
        sets = (
            (cmp5_common.MERGED_PEAK_ZONE_COLUMNS, KEYS_6),
            (cmp5_common.MERGED_PEAK_UNRESOLVED_COLUMNS, KEYS_3),
        )
        with self.subTest("a"):
            path = write_lines(self, HEADER_13, ROW_A, ROW_B, ROW_C)
            for columns, keys in sets:
                rows = self.read(path, columns)
                self.assertEqual(len(rows), 3)
                for row in rows:
                    self.assertEqual(list(row.values), keys)
        with self.subTest("b"):
            path = write_lines(
                self,
                "analysis_id,extra,col_lon,col_lat,key_col_resolved,peak_lon,peak_lat",
                "3-5235,x,135.1,35.0,true,135.00002146,34.99999777",
            )
            rows = self.read(path, cmp5_common.MERGED_PEAK_ZONE_COLUMNS)
            self.assertEqual(len(rows), 1)
            self.assertEqual(
                list(rows[0].values.items()),
                [
                    ("peak_lat", "34.99999777"),
                    ("peak_lon", "135.00002146"),
                    ("key_col_resolved", "true"),
                    ("col_lat", "35.0"),
                    ("col_lon", "135.1"),
                    ("analysis_id", "3-5235"),
                ],
            )
            rows = self.read(path, cmp5_common.MERGED_PEAK_UNRESOLVED_COLUMNS)
            self.assertEqual(len(rows), 1)
            self.assertEqual(
                list(rows[0].values.items()),
                [("peak_lat", "34.99999777"), ("peak_lon", "135.00002146"), ("key_col_resolved", "true")],
            )
        with self.subTest("c"):
            path = write_lines(self, HEADER_13)
            for columns in (
                cmp5_common.MERGED_PEAK_ALL_COLUMNS,
                cmp5_common.MERGED_PEAK_ZONE_COLUMNS,
                cmp5_common.MERGED_PEAK_UNRESOLVED_COLUMNS,
            ):
                self.assertEqual(self.read(path, columns), [])

    def test_ut_cmp5_common_011(self):  # trace: UT-cmp5_common-011
        all_columns = cmp5_common.MERGED_PEAK_ALL_COLUMNS
        zone = cmp5_common.MERGED_PEAK_ZONE_COLUMNS
        unresolved = cmp5_common.MERGED_PEAK_UNRESOLVED_COLUMNS
        swapped = (
            "peak_lat,peak_elev,peak_lon,col_lat,col_lon,col_elev,prominence,key_col_resolved,"
            "col_margin_px,analysis_id,analysis_count,expected_count,stability"
        )
        cases = [
            ("a-13", b"", all_columns, "見出しの行が無い"),
            ("a-6", b"", zone, "見出しの行が無い"),
            ("a-3", b"", unresolved, "見出しの行が無い"),
            ("b", (swapped + "\n").encode(), all_columns, "見出しの行が 13 列の並びでない: " + swapped),
            ("c", b"peak_lat,peak_lon,key_col_resolved,col_lat,analysis_id\n", zone, "見出しに列 col_lon が無い"),
            ("d", b"peak_lat,peak_lon,key_col_resolved,peak_lat\n", unresolved, "見出しに列 peak_lat が 2 つある"),
            (
                "e",
                b"\xef\xbb\xbf" + (HEADER_13 + "\n").encode(),
                all_columns,
                "見出しの行が 13 列の並びでない: ﻿" + HEADER_13,
            ),
        ]
        for label, data, columns, detail in cases:
            with self.subTest(label):
                path = write_temp_file(self, "merged_peak.csv", data)
                with self.assertRaises(cmp5_common.InputError) as caught:
                    self.read(path, columns)
                self.assert_format_error(caught, path, detail)
        with self.subTest("f"):
            path = write_lines(self, "peak_lat,peak_lon,key_col_resolved,x,x")
            self.assertEqual(self.read(path, unresolved), [])

    def test_ut_cmp5_common_012(self):  # trace: UT-cmp5_common-012
        huge = "1" + "0" * 400
        cases = [
            (replaced(ROW_A, peak_lat="91"), "3 行目の peak_lat が 座標として読めない: 91"),
            (replaced(ROW_A, peak_elev="1e3"), "3 行目の peak_elev が 有限の 10 進の数でない: 1e3"),
            (replaced(ROW_A, peak_elev=huge), "3 行目の peak_elev が 有限の 10 進の数でない: " + huge),
            (replaced(ROW_A, key_col_resolved="True"), "3 行目の key_col_resolved が true か false でない: True"),
            (replaced(ROW_A, col_lat="x"), "3 行目の col_lat が 有限の 10 進の数でない: x"),
            (replaced(ROW_A, col_elev=""), "3 行目の col_elev が 有限の 10 進の数でない: "),
            (replaced(ROW_A, col_margin_px="1.0"), "3 行目の col_margin_px が 整数でない: 1.0"),
            (replaced(ROW_A, analysis_id=""), "3 行目の analysis_id が空"),
            (replaced(ROW_A, analysis_count=""), "3 行目の analysis_count が 整数でない: "),
            (replaced(ROW_A, expected_count="x"), "3 行目の expected_count が 整数か空欄でない: x"),
            (
                replaced(ROW_A, stability="stable"),
                "3 行目の stability が confirmed・unstable・- のどれでもない: stable",
            ),
            (replaced(ROW_B, col_lat="0.1"), "3 行目の col_lat が 数として 0 でない: 0.1"),
            (replaced(ROW_B, col_elev="1.0"), "3 行目の col_elev が 空欄でない: 1.0"),
            (
                replaced(ROW_A, key_col_resolved="yes", col_elev=""),
                "3 行目の key_col_resolved が true か false でない: yes",
            ),
        ]
        for line, detail in cases:
            with self.subTest(detail=detail[:60]):
                path = write_lines(self, HEADER_13, ROW_A, line)
                rows = cmp5_common.read_merged_peak(path, cmp5_common.MERGED_PEAK_ALL_COLUMNS)
                first = next(rows)
                self.assertEqual(first.line_no, 2)
                self.assertEqual(list(first.values.values()), ROW_A.split(","))
                with self.assertRaises(cmp5_common.InputError) as caught:
                    next(rows)
                self.assert_format_error(caught, path, detail)

    def test_ut_cmp5_common_013(self):  # trace: UT-cmp5_common-013
        zone = cmp5_common.MERGED_PEAK_ZONE_COLUMNS
        unresolved = cmp5_common.MERGED_PEAK_UNRESOLVED_COLUMNS
        cases = [
            ("a", replaced(ROW_B, col_lat="x"), None),
            ("b", replaced(ROW_A, col_lat="x"), "2 行目の col_lat が 有限の 10 進の数でない: x"),
            ("c", replaced(ROW_A, peak_elev="x", stability="x"), None),
            ("d", replaced(ROW_A, analysis_id=""), "2 行目の analysis_id が空"),
        ]
        for label, line, zone_detail in cases:
            path = write_lines(self, HEADER_13, line)
            with self.subTest(label, columns=6):
                if zone_detail is None:
                    self.assertEqual(len(self.read(path, zone)), 1)
                else:
                    with self.assertRaises(cmp5_common.InputError) as caught:
                        self.read(path, zone)
                    self.assert_format_error(caught, path, zone_detail)
            with self.subTest(label, columns=3):
                self.assertEqual(len(self.read(path, unresolved)), 1)

    def test_ut_cmp5_common_014(self):  # trace: UT-cmp5_common-014
        short = ",".join(ROW_A.split(",")[:12])
        quoted_row = replaced(ROW_A, peak_lat='"34.99999777"x')
        quoted_header = '"peak_lat"x' + HEADER_13.removeprefix("peak_lat")
        csv_error = "を CSV として読めない: ',' expected after '\"'"
        cases = [
            ("a", (HEADER_13, short), "2 行目の列の数が 12 で、見出しの行の 13 と違う"),
            ("b", (HEADER_13, ROW_A + ",x"), "2 行目の列の数が 14 で、見出しの行の 13 と違う"),
            ("c", (HEADER_13, "", ROW_A), "2 行目の列の数が 0 で、見出しの行の 13 と違う"),
            ("d", (HEADER_13, quoted_row), "2 行目" + csv_error),
            ("e", (quoted_header,), "1 行目" + csv_error),
        ]
        for label, lines, detail in cases:
            with self.subTest(label):
                path = write_lines(self, *lines)
                with self.assertRaises(cmp5_common.InputError) as caught:
                    self.read(path, cmp5_common.MERGED_PEAK_ALL_COLUMNS)
                self.assert_format_error(caught, path, detail)
        with self.subTest("f"):
            data = (HEADER_13 + "\n" + ROW_A + "\n" + '"34.99999777\nx\ny').encode("utf-8")
            path = write_temp_file(self, "merged_peak.csv", data)
            rows = cmp5_common.read_merged_peak(path, cmp5_common.MERGED_PEAK_ALL_COLUMNS)
            first = next(rows)
            self.assertEqual(first.line_no, 2)
            self.assertEqual(list(first.values.values()), ROW_A.split(","))
            with self.assertRaises(cmp5_common.InputError) as caught:
                next(rows)
            self.assert_format_error(caught, path, "3 行目を CSV として読めない: unexpected end of data")

    def test_ut_cmp5_common_015(self):  # trace: UT-cmp5_common-015
        tmpdir = tempfile.TemporaryDirectory()
        self.addCleanup(tmpdir.cleanup)
        tmp = os.path.abspath(tmpdir.name)
        missing = os.path.join(tmp, "none.csv")
        bad_bytes = write_temp_file(self, "merged_peak.csv", b"\xff\xfe")
        cases = [
            ("a", missing, "MP1", f"merged_peak.csv が無い: {missing}"),
            ("b", tmp, "MP2", f"merged_peak.csv を読めない: {tmp}: Is a directory"),
            ("c", bad_bytes, "MP2", f"merged_peak.csv を読めない: {bad_bytes}: UTF-8 として読めない"),
        ]
        for label, path, symbol, what in cases:
            with self.subTest(label):
                rows = cmp5_common.read_merged_peak(path, cmp5_common.MERGED_PEAK_ALL_COLUMNS)  # ここでは上げない
                with self.assertRaises(cmp5_common.InputError) as caught:
                    next(rows)
                self.assert_input_error(caught, symbol, what)
        with self.subTest("d"):
            os.makedirs(os.path.join(tmp, "real", "child"))
            os.symlink(os.path.join(tmp, "real", "child"), os.path.join(tmp, "link"))
            Path(tmp, "real", "m.csv").write_bytes((HEADER_13 + "\n" + ROW_A + "\n").encode("utf-8"))
            path = os.path.join(tmp, "link", "..", "m.csv")
            rows = self.read(path, cmp5_common.MERGED_PEAK_ALL_COLUMNS)
            self.assertEqual(len(rows), 1)
            self.assertEqual(list(rows[0].values.values()), ROW_A.split(","))
            self.assertEqual(rows[0].path, f"{tmp}/link/../m.csv")

    def test_ut_cmp5_common_016(self):  # trace: UT-cmp5_common-016
        path = write_lines(self, HEADER_13, ROW_A)
        for columns in (("peak_lat",), list(cmp5_common.MERGED_PEAK_ALL_COLUMNS)):
            with self.subTest(columns=columns):
                with self.assertRaises(ValueError):
                    cmp5_common.read_merged_peak(path, columns)  # next を呼ばない


class IndexPeaksByPixelTest(unittest.TestCase):
    def test_ut_cmp5_common_017(self):  # trace: UT-cmp5_common-017
        path = write_lines(self, HEADER_13, ROW_A, ROW_B, ROW_C)
        columns = cmp5_common.MERGED_PEAK_ALL_COLUMNS
        got = cmp5_common.index_peaks_by_pixel(cmp5_common.read_merged_peak(path, columns))
        self.assertIs(type(got), dict)
        # 行 A・B の鍵は 2.4 の表 6
        self.assertEqual(list(got), [(7340032, 3322709), (7456512, 3293952), (7340033, 3322709)])
        self.assertEqual(list(got.values()), list(cmp5_common.read_merged_peak(path, columns)))
        self.assertEqual([r.line_no for r in got.values()], [2, 3, 4])

    def test_ut_cmp5_common_018(self):  # trace: UT-cmp5_common-018
        path = write_lines(self, HEADER_13, ROW_A, replaced(ROW_A, peak_lat="34.999997770"))
        rows = cmp5_common.read_merged_peak(path, cmp5_common.MERGED_PEAK_ZONE_COLUMNS)
        with self.assertRaises(cmp5_common.InputError) as caught:
            cmp5_common.index_peaks_by_pixel(rows)
        self.assertEqual(caught.exception.symbol, "MP3")
        self.assertEqual(
            caught.exception.what,
            f"merged_peak.csv の書式が違う: {path}: 2 行目と 3 行目が同じ Z15 の画素 (7340032, 3322709) の行",
        )


class OpenInputTest(unittest.TestCase):
    def read_peak_in_child(self, path):
        """子で read_merged_peak を呼ぶ。InputError は symbol と what を、戻れば行を標準出力に書く。"""
        program = f"""
import json
import cmp5_common
try:
    rows = list(cmp5_common.read_merged_peak({path!r}, cmp5_common.MERGED_PEAK_ALL_COLUMNS))
except cmp5_common.InputError as e:
    print(json.dumps({{"symbol": e.symbol, "what": e.what}}))
else:
    print(json.dumps({{"rows": [list(r.values.values()) for r in rows]}}))
"""
        code, out, err = run_child(self, program)
        self.assertEqual(code, 0, err.decode("utf-8", "replace"))
        return json.loads(out)

    def test_ut_cmp5_common_025(self):  # trace: UT-cmp5_common-025
        content = (HEADER_13 + "\n" + ROW_A + "\n").encode("utf-8")
        for kind in ("permission", "pipe", "enotdir", "link"):
            with self.subTest(kind=kind, func="read_merged_peak"):
                if kind == "permission" and os.geteuid() == 0:
                    self.skipTest("root は権限の拒否を受けない")
                path = place_input(self, kind, "merged_peak.csv", content)
                got = self.read_peak_in_child(path)
                if kind == "permission":
                    want = {"symbol": "MP2", "what": f"merged_peak.csv を読めない: {path}: Permission denied"}
                elif kind == "pipe":
                    want = {"symbol": "MP2", "what": f"merged_peak.csv を読めない: {path}: 通常のファイルでない"}
                elif kind == "enotdir":
                    want = {"symbol": "MP1", "what": f"merged_peak.csv が無い: {path}"}
                else:
                    want = {"rows": [ROW_A.split(",")]}
                self.assertEqual(got, want)


if __name__ == "__main__":
    unittest.main()
