"""scripts/common.py の単体テスト（UT 2.1 共通部品）。

期待値は LLD 2.1〜2.4 と UT 2.1 から導いた値で、common の定数や出力から写していない。
"""

import importlib
import io
import os
import sys
import tempfile
import unittest
from contextlib import redirect_stderr, redirect_stdout
from pathlib import Path
from unittest import mock

ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(ROOT / "scripts"))
common = importlib.import_module("common")


EXAMPLE = str(ROOT / "params" / "config.ini.example")

# LLD 2.1.2 の表（節ごとのキーの順と、許容範囲の文）。common の定数から写さない。
SECTION_KEYS = {
    "paths": ("data_dir", "log_dir"),
    "fetch": ("max_parallel", "interval_ms", "user_agent_email"),
    "analysis": ("prominence_primary_m", "activation_zone_drop_m", "delete_zone_max_drop_m"),
    "merge": ("prominence_final_m",),
    "match": ("sota_geojson_version", "provisional_code_max_prefix", "unmatched_summit_threshold"),
}
SECTION_OF = {key: section for section, keys in SECTION_KEYS.items() for key in keys}
RANGES = {
    "data_dir": "絶対パス",
    "log_dir": "絶対パス",
    "max_parallel": "1 以上 16 以下の整数",
    "interval_ms": "0 以上 5000 以下の整数",
    "user_agent_email": "空でなく、@ を含み、空白と ( ) を含まない連絡先のメールアドレス",
    "prominence_primary_m": "100 以上の整数（18 桁まで）",
    "activation_zone_drop_m": "25",
    "delete_zone_max_drop_m": "200 以上 300 以下の整数",
    "prominence_final_m": "150",
    "sota_geojson_version": "1 以上の整数（18 桁まで）",
    "provisional_code_max_prefix": "A〜Z の英大文字 1 字",
    "unmatched_summit_threshold": "0 以上の整数（18 桁まで）",
}


def err(what, action):
    """ERROR の 2 行（画面は標準エラー出力）。LLD 2.1.4 の表の文面に値を入れたもの。"""
    return f"ERROR: {what}\n対処: {action}\n"


def cf1(path, default):
    action = (
        f"{EXAMPLE} を複製して {path} を作り、data_dir と user_agent_email を書く"
        if default
        else "--config に渡したパスを確かめる"
    )
    return err(f"設定ファイルが無い: {path}", action)


def cf2(path, reason):
    return err(
        f"設定ファイルを読めない: {path}: {reason}", "ファイルの読み取りの権限と、UTF-8 で保存されていることを確かめる"
    )


def cf3(path, reason):
    return err(
        f"設定ファイルを INI として読めない: {path}: {reason}", f"{EXAMPLE} と見比べて、節の見出しとキーの書き方を直す"
    )


def cf4(section, path):
    return err(
        f"設定ファイルに知らない節がある: [{section}]（{path}）",
        "節の名前を確かめる。使える節は paths・fetch・analysis・merge・match",
    )


def cf5(section, key, path):
    keys = "・".join(SECTION_KEYS[section]) if section in SECTION_KEYS else None
    return err(
        f"設定ファイルに知らないキーがある: [{section}] {key}（{path}）",
        f"キーの名前と節を確かめる。[{section}] に置けるキーは {keys}",
    )


def cf6(key, value, path):
    return err(
        f"設定値が許容範囲の外にある: [{SECTION_OF[key]}] {key} = {value}（{path}）", f"次の範囲にする: {RANGES[key]}"
    )


def cf7(key, path):
    return err(
        f"必須の設定が無い: [{SECTION_OF[key]}] {key}（{path}）",
        f"[{SECTION_OF[key]}] に {key} を書く（{RANGES[key]}）",
    )


class CommonCase(unittest.TestCase):
    """各テストのクラスの基底。補助のメソッドはここに置く。"""

    def tmpdir(self):
        """一時のディレクトリ（実パス）を作り、テストの後に消す。"""
        d = tempfile.TemporaryDirectory()
        self.addCleanup(d.cleanup)
        return os.path.realpath(d.name)

    def write_config(self, dir, content, name="c.ini"):
        """dir の下に設定ファイルを書き、絶対パスを返す。content は str か bytes。"""
        path = os.path.join(dir, name)
        data = content.encode("utf-8") if isinstance(content, str) else content
        with open(path, "wb") as f:
            f.write(data)
        return path

    def call_stopping(self, fn, *args):
        """fn(*args) が sys.exit で止まることを確かめ、(終了コード, 標準出力, 標準エラー出力) を返す。"""
        out, err_ = io.StringIO(), io.StringIO()
        with redirect_stdout(out), redirect_stderr(err_):
            try:
                fn(*args)
            except SystemExit as e:
                return e.code, out.getvalue(), err_.getvalue()
        self.fail("SystemExit が上がらなかった")

    def load_ok(self, path, keys=None, required=("data_dir",)):
        """load_config が止まらずに読めることを確かめ、Config を返す（画面には何も出ない）。"""
        out, err_ = io.StringIO(), io.StringIO()
        with redirect_stdout(out), redirect_stderr(err_):
            config = common.load_config(path, common.CONFIG_KEY_NAMES if keys is None else keys, required)
        self.assertEqual((out.getvalue(), err_.getvalue()), ("", ""))
        return config


class ConstantsConvertTest(CommonCase):
    # LLD 2.4 の表 1（mesh_to_latlon）: メッシュ, 南端の緯度, 西端の経度, 北端の緯度, 東端の経度
    TABLE1 = (
        ("3036", 20.0, 136.0, 20.666666666666668, 137.0),
        ("3622", 24.0, 122.0, 24.666666666666668, 123.0),
        ("4934", 32.666666666666664, 134.0, 33.333333333333336, 135.0),
        ("5235", 34.666666666666664, 135.0, 35.333333333333336, 136.0),
        ("5339", 35.333333333333336, 139.0, 36.0, 140.0),
        ("6848", 45.333333333333336, 148.0, 46.0, 149.0),
    )

    # LLD 2.4 の表 2（latlon_to_tile）: 緯度, 経度, z, x, y
    TABLE2 = (
        (20.0, 136.0, 14, 14381, 7262),
        (20.666666666666668, 137.0, 14, 14427, 7230),
        (20.0, 136.0, 15, 28763, 14525),
        (20.666666666666668, 137.0, 15, 28854, 14460),
        (24.0, 122.0, 15, 27488, 14132),
        (24.666666666666668, 123.0, 14, 13789, 7033),
        (32.666666666666664, 134.0, 15, 28580, 13235),
        (33.333333333333336, 135.0, 14, 14336, 6581),
        (33.333333333333336, 135.0, 15, 28672, 13162),
        (34.666666666666664, 135.0, 15, 28672, 13016),
        (35.333333333333336, 139.0, 15, 29036, 12942),
        (36.0, 140.0, 15, 29127, 12867),
        (45.333333333333336, 148.0, 14, 14927, 5872),
        (46.0, 149.0, 15, 29946, 11657),
        (0.0, -180.0, 0, 0, 0),
        (0.0, 0.0, 1, 1, 1),
    )

    def test_ut_common_025(self):  # trace: UT-common-025
        self.assertEqual(common.fetch_record_path("/d"), "/d/tiles/fetch_complete.txt")

    def test_ut_common_026(self):  # trace: UT-common-026
        expected = {
            "EXIT_OK": 0,
            "EXIT_ERROR": 1,
            "EXIT_USAGE": 2,
            "EXIT_UNRESOLVED": 3,
            "EXIT_DEFECT": 4,
        }
        for name, value in expected.items():
            with self.subTest(name=name):
                self.assertEqual(getattr(common, name), value)

    def test_ut_common_027(self):  # trace: UT-common-027
        for mesh, south, west, north, east in self.TABLE1:
            with self.subTest(mesh=mesh):
                (s, w), (n, e) = common.mesh_to_latlon(mesh)
                self.assertEqual((s, w, n, e), (south, west, north, east))
                for value in (s, w, n, e):
                    self.assertIs(type(value), float)

    def test_ut_common_028(self):  # trace: UT-common-028
        for lat, lon, z, x, y in self.TABLE2:
            with self.subTest(lat=lat, lon=lon, z=z):
                self.assertEqual(common.latlon_to_tile(lat, lon, z), (x, y))

    def test_ut_common_029(self):  # trace: UT-common-029
        for mesh in ("533", "53a9"):
            with self.subTest(mesh=mesh):
                with self.assertRaises(ValueError):
                    common.mesh_to_latlon(mesh)

    def test_ut_common_042(self):  # trace: UT-common-042
        expected = (
            "data_dir",
            "log_dir",
            "max_parallel",
            "interval_ms",
            "user_agent_email",
            "prominence_primary_m",
            "activation_zone_drop_m",
            "delete_zone_max_drop_m",
            "prominence_final_m",
            "sota_geojson_version",
            "provisional_code_max_prefix",
            "unmatched_summit_threshold",
        )
        self.assertEqual(common.CONFIG_KEY_NAMES, expected)


class LogBeforeStartTest(CommonCase):
    """start_log の前のログの関数（UT-common-015）。start_log は呼ばず、_state も書き換えない。"""

    def capture(self, fn, *args):
        out, err = io.StringIO(), io.StringIO()
        with redirect_stdout(out), redirect_stderr(err):
            fn(*args)
        return out.getvalue(), err.getvalue()

    def test_ut_common_015(self):  # trace: UT-common-015
        cases = (
            # (a) 改行なし
            ("info", ("m",), "m\n", ""),
            ("warning", ("w", "a"), "", "WARNING: w\n対処: a\n"),
            ("error", ("w", "a"), "", "ERROR: w\n対処: a\n"),
            # (b) 改行を含む（接頭辞は what と action の最初の行にだけ付く）
            ("info", ("m1\nm2",), "m1\nm2\n", ""),
            ("warning", ("w1\nw2", "a1\na2"), "", "WARNING: w1\nw2\n対処: a1\na2\n"),
            ("error", ("w1\nw2", "a1\na2"), "", "ERROR: w1\nw2\n対処: a1\na2\n"),
        )
        for name, args, want_out, want_err in cases:
            with self.subTest(fn=name, args=args):
                out, err = self.capture(getattr(common, f"log_{name}"), *args)
                self.assertEqual(out, want_out)
                self.assertEqual(err, want_err)


class LoadConfigTest(CommonCase):
    """load_config・_parse_ini・_open_input（UT-common-001〜011・030・044）。同じプロセスで動かす。"""

    def data_ini(self, d):
        return f"[paths]\ndata_dir = {d}\n"

    def stop_with(self, path, keys=None, required=("data_dir",)):
        keys = common.CONFIG_KEY_NAMES if keys is None else keys
        return self.call_stopping(common.load_config, path, keys, required)

    def test_ut_common_001(self):  # trace: UT-common-001
        tmp = self.tmpdir()
        d, logs = os.path.join(tmp, "data"), os.path.join(tmp, "logs")
        with self.subTest(case="a"):
            path = self.write_config(
                tmp,
                f"[paths]\ndata_dir = {d}\nlog_dir = {logs}\n"
                "[fetch]\nmax_parallel = 4\ninterval_ms = 100\nuser_agent_email = a@b.example\n"
                "[analysis]\nprominence_primary_m = 120\nactivation_zone_drop_m = 25\ndelete_zone_max_drop_m = 260\n"
                "[merge]\nprominence_final_m = 150\n"
                "[match]\nsota_geojson_version = 31\nprovisional_code_max_prefix = B\nunmatched_summit_threshold = 5\n",
            )
            config = self.load_ok(path)
            expected = {
                "data_dir": d,
                "log_dir": logs,
                "max_parallel": 4,
                "interval_ms": 100,
                "user_agent_email": "a@b.example",
                "prominence_primary_m": 120,
                "activation_zone_drop_m": 25,
                "delete_zone_max_drop_m": 260,
                "prominence_final_m": 150,
                "sota_geojson_version": 31,
                "provisional_code_max_prefix": "B",
                "unmatched_summit_threshold": 5,
            }
            self.assertEqual(config.path, path)
            self.assertEqual(set(config.values), set(expected))
            for key, value in expected.items():
                with self.subTest(key=key):
                    self.assertEqual(config.values[key].value, value)
                    self.assertIs(type(config.values[key].value), type(value))
                    self.assertIs(config.values[key].from_file, True)
        with self.subTest(case="b"):
            work = self.tmpdir()
            self.write_config(work, self.data_ini(d))
            old = os.getcwd()
            self.addCleanup(os.chdir, old)
            os.chdir(work)
            config = self.load_ok("c.ini")
            self.assertEqual(config.path, os.path.join(os.path.realpath(work), "c.ini"))
            self.assertEqual(config.values["data_dir"].value, d)

    def test_ut_common_002(self):  # trace: UT-common-002
        tmp = self.tmpdir()
        d = os.path.join(tmp, "data")
        config = self.load_ok(self.write_config(tmp, self.data_ini(d)))
        expected = {
            "data_dir": (d, True),
            "log_dir": (os.path.join(d, "logs"), False),
            "max_parallel": (8, False),
            "interval_ms": (0, False),
            "user_agent_email": (None, False),
            "prominence_primary_m": (130, False),
            "activation_zone_drop_m": (25, False),
            "delete_zone_max_drop_m": (250, False),
            "prominence_final_m": (150, False),
            "sota_geojson_version": (None, False),
            "provisional_code_max_prefix": ("A", False),
            "unmatched_summit_threshold": (10, False),
        }
        self.assertEqual(set(config.values), set(expected))
        for key, (value, from_file) in expected.items():
            with self.subTest(key=key):
                self.assertEqual(config.values[key].value, value)
                self.assertIs(config.values[key].from_file, from_file)

    def test_ut_common_003(self):  # trace: UT-common-003
        tmp = self.tmpdir()
        other = os.path.join(tmp, "no-such-other.ini")
        default = os.path.join(tmp, "no-such-default.ini")
        with mock.patch.object(common, "DEFAULT_CONFIG_PATH", default):
            for path, is_default in ((other, False), (default, True)):
                with self.subTest(default=is_default):
                    code, out, err_ = self.stop_with(path)
                    self.assertEqual(code, 2)
                    self.assertEqual(out, "")
                    self.assertEqual(err_, cf1(path, is_default))
        self.assertEqual(os.listdir(tmp), [])

    def test_ut_common_004(self):  # trace: UT-common-004
        tmp = self.tmpdir()
        d = os.path.join(tmp, "dir")
        os.mkdir(d)
        cases = (
            ("a", b"\xff\xfe", cf2, "UTF-8 として読めない"),
            ("b", b"data_dir = /d\n", cf3, "1 行目のキーが節の見出しより前にある: data_dir = /d"),
            ("c", b"[paths]\ndata_dir = /d\ndata_dir = /e\n", cf3, "3 行目でキー data_dir が [paths] に 2 回目"),
            ("d", b"[paths]\n[paths]\n", cf3, "2 行目で節 [paths] が 2 回目"),
        )
        for name, content, make, reason in cases:
            with self.subTest(case=name):
                path = self.write_config(tmp, content, f"{name}.ini")
                code, out, err_ = self.stop_with(path)
                self.assertEqual((code, out), (2, ""))
                self.assertEqual(err_, make(path, reason))
        with self.subTest(case="e"):
            code, out, err_ = self.stop_with(d)
            self.assertEqual((code, out), (2, ""))
            self.assertEqual(err_, cf2(d, "Is a directory"))

    def test_ut_common_005(self):  # trace: UT-common-005
        tmp = self.tmpdir()
        d = os.path.join(tmp, "data")
        base = self.data_ini(d)
        cases = (
            ("a", base + "[DEFAULT]\nx = 1\n", lambda p: cf4("DEFAULT", p)),
            ("b", base + "[foo]\nx = 1\n", lambda p: cf4("foo", p)),
            ("c", base + "[fetch]\ndata_dir = /x\n", lambda p: cf5("fetch", "data_dir", p)),
            ("d", f"[paths]\ndata_dir = {d}\nData_Dir = /x\n", lambda p: cf5("paths", "Data_Dir", p)),
            ("e", base + "[analysis]\nfoo = 1\n", lambda p: cf5("analysis", "foo", p)),
        )
        for name, content, make in cases:
            with self.subTest(case=name):
                path = self.write_config(tmp, content, f"{name}.ini")
                code, out, err_ = self.stop_with(path, keys=("data_dir", "log_dir"))
                self.assertEqual((code, out), (2, ""))
                self.assertEqual(err_, make(path))

    def test_ut_common_006(self):  # trace: UT-common-006
        tmp = self.tmpdir()
        d = os.path.join(tmp, "data")
        # (キー, 書く値, 読めるか)
        cases = (
            ("prominence_primary_m", "99", False),
            ("prominence_primary_m", "100", True),
            ("prominence_final_m", "149", False),
            ("prominence_final_m", "150", True),
            ("prominence_final_m", "151", False),
            ("activation_zone_drop_m", "24", False),
            ("activation_zone_drop_m", "25", True),
            ("activation_zone_drop_m", "26", False),
            ("delete_zone_max_drop_m", "199", False),
            ("delete_zone_max_drop_m", "200", True),
            ("delete_zone_max_drop_m", "300", True),
            ("delete_zone_max_drop_m", "301", False),
            ("max_parallel", "0", False),
            ("max_parallel", "1", True),
            ("max_parallel", "16", True),
            ("max_parallel", "17", False),
            ("interval_ms", "0", True),
            ("interval_ms", "5000", True),
            ("interval_ms", "5001", False),
            ("sota_geojson_version", "0", False),
            ("sota_geojson_version", "1", True),
            ("unmatched_summit_threshold", "0", True),
            ("max_parallel", "+5", False),
            ("max_parallel", "1.5", False),
            ("max_parallel", "１０", False),  # 全角の数字の 10（U+FF11 U+FF10）
            ("max_parallel", "-1", False),
            ("max_parallel", "", False),
        )
        for i, (key, value, ok) in enumerate(cases):
            with self.subTest(key=key, value=value):
                path = self.write_config(tmp, self.data_ini(d) + f"[{SECTION_OF[key]}]\n{key} = {value}\n", f"{i}.ini")
                if ok:
                    config = self.load_ok(path)
                    self.assertEqual(config.values[key].value, int(value))
                else:
                    code, out, err_ = self.stop_with(path)
                    self.assertEqual((code, out), (2, ""))
                    self.assertEqual(err_, cf6(key, value, path))

    def test_ut_common_007(self):  # trace: UT-common-007
        tmp = self.tmpdir()
        d = os.path.join(tmp, "data")
        cases = (
            ("provisional_code_max_prefix", "A", True),
            ("provisional_code_max_prefix", "Z", True),
            ("provisional_code_max_prefix", "a", False),
            ("provisional_code_max_prefix", "AA", False),
            ("provisional_code_max_prefix", "", False),
            ("user_agent_email", "a@b.example", True),
            ("user_agent_email", "nomail", False),
            ("user_agent_email", "a b@c", False),
            ("user_agent_email", "a(b)@c", False),
            ("user_agent_email", "", False),
        )
        for i, (key, value, ok) in enumerate(cases):
            with self.subTest(key=key, value=value):
                path = self.write_config(tmp, self.data_ini(d) + f"[{SECTION_OF[key]}]\n{key} = {value}\n", f"{i}.ini")
                if ok:
                    self.assertEqual(self.load_ok(path).values[key].value, value)
                else:
                    code, out, err_ = self.stop_with(path)
                    self.assertEqual((code, out), (2, ""))
                    self.assertEqual(err_, cf6(key, value, path))

    def test_ut_common_008(self):  # trace: UT-common-008
        tmp = self.tmpdir()
        d = os.path.join(tmp, "data")
        with self.subTest(case="a"):
            path = self.write_config(tmp, self.data_ini(d), "a.ini")
            code, out, err_ = self.stop_with(path, required=("data_dir", "user_agent_email"))
            self.assertEqual((code, out), (2, ""))
            self.assertEqual(err_, cf7("user_agent_email", path))
        with self.subTest(case="b"):
            path = self.write_config(tmp, self.data_ini(d) + "[fetch]\nmax_parallel = 99\n", "b.ini")
            config = self.load_ok(path, keys=("data_dir", "log_dir"))
            self.assertEqual(set(config.values), {"data_dir", "log_dir"})

    def test_ut_common_009(self):  # trace: UT-common-009
        tmp = self.tmpdir()
        d = os.path.join(tmp, "data")
        with self.subTest(case="a"):
            path = self.write_config(tmp, self.data_ini(d) + "[fetch]\nfoo = 1\nmax_parallel = 99\n", "a.ini")
            code, out, err_ = self.stop_with(path, required=("data_dir", "user_agent_email"))
            self.assertEqual((code, out), (2, ""))
            self.assertEqual(
                err_, cf5("fetch", "foo", path) + cf6("max_parallel", "99", path) + cf7("user_agent_email", path)
            )
        with self.subTest(case="b"):
            path = self.write_config(tmp, f"[fetch]\ndata_dir = {d}\n", "b.ini")
            code, out, err_ = self.stop_with(path)
            self.assertEqual((code, out), (2, ""))
            self.assertEqual(err_, cf5("fetch", "data_dir", path) + cf7("data_dir", path))
        with self.subTest(case="c"):
            content = (
                f"[fetch]\ninterval_ms = x\nmax_parallel = y\n[analysis]\naa = 1\n[paths]\nzz = 1\ndata_dir = {d}\n"
            )
            path = self.write_config(tmp, content, "c.ini")
            code, out, err_ = self.stop_with(path)
            self.assertEqual((code, out), (2, ""))
            self.assertEqual(
                err_,
                cf5("analysis", "aa", path)
                + cf5("paths", "zz", path)
                + cf6("max_parallel", "y", path)
                + cf6("interval_ms", "x", path),
            )

    def test_ut_common_010(self):  # trace: UT-common-010
        tmp = self.tmpdir()
        path = self.write_config(tmp, "[paths]\ndata_dir = data\nlog_dir = logs\n")
        code, out, err_ = self.stop_with(path)
        self.assertEqual((code, out), (2, ""))
        self.assertEqual(err_, cf6("data_dir", "data", path) + cf6("log_dir", "logs", path))

    def test_ut_common_011(self):  # trace: UT-common-011
        tmp = self.tmpdir()
        d = os.path.join(tmp, "data")
        path = self.write_config(tmp, f"[paths]\ndata_dir = {d}\nlog_dir = {d}/l\n")
        cases = (
            ("a", ("log_dir",), ("data_dir",)),
            ("b", ("data_dir",), ("data_dir",)),
            ("c", ("data_dir", "log_dir"), ()),
            ("d", ("data_dir", "log_dir", "no_such_key"), ("data_dir",)),
            ("e", ("data_dir", "log_dir"), ("data_dir", "user_agent_email")),
        )
        for name, keys, required in cases:
            with self.subTest(case=name):
                with self.assertRaises(ValueError):
                    common.load_config(path, keys, required)

    def test_ut_common_030(self):  # trace: UT-common-030
        tmp = self.tmpdir()
        d = os.path.join(tmp, "data")
        base = self.data_ini(d).encode()
        nul_cases = (
            ("i", base + b"[\x00]\n"),
            ("ii", f"[paths]\ndata_dir = {d}".encode() + b"\x00\n"),
        )
        for name, content in nul_cases:
            with self.subTest(case=name):
                path = self.write_config(tmp, content, f"{name}.ini")
                code, out, err_ = self.stop_with(path)
                self.assertEqual((code, out), (2, ""))
                self.assertEqual(err_, cf3(path, "NUL の文字がある"))
        bad = (
            ("iii", "max_parallel", "1" * 19),
            ("v", "unmatched_summit_threshold", "1" * 19),
            ("vi", "unmatched_summit_threshold", "1" * 4301),
        )
        for name, key, value in bad:
            with self.subTest(case=name):
                path = self.write_config(
                    tmp, self.data_ini(d) + f"[{SECTION_OF[key]}]\n{key} = {value}\n", f"{name}.ini"
                )
                code, out, err_ = self.stop_with(path)
                self.assertEqual((code, out), (2, ""))
                self.assertEqual(err_, cf6(key, value, path))
        good = (
            ("iv", "0000" + "9" * 18, int("9" * 18)),
            ("vii", "0" * 4300 + "1", 1),
        )
        for name, value, want in good:
            with self.subTest(case=name):
                path = self.write_config(
                    tmp, self.data_ini(d) + f"[match]\nunmatched_summit_threshold = {value}\n", f"{name}.ini"
                )
                self.assertEqual(self.load_ok(path).values["unmatched_summit_threshold"].value, want)

    def test_ut_common_044(self):  # trace: UT-common-044
        # LLD 2.1.3 の書式のテストベクトル CV-01〜CV-27（keys は data_dir と log_dir、required は data_dir）。
        # 期待は ('ok', data_dir の値)、('cf2'|'cf3', reason)、('errors', [(記号, 引数...)の並び]) のどれか。
        bom = b"\xef\xbb\xbf"
        rows = (
            ("CV-01", b"[paths]\ndata_dir = /d\n", ("ok", "/d")),
            ("CV-02", b"[paths]\r\ndata_dir=/d\r\n", ("ok", "/d")),
            ("CV-03", bom + b"[paths]\ndata_dir = /d\n", ("ok", "/d")),
            ("CV-04", b" \t[paths] \n\tdata_dir\t=\t/d \n", ("ok", "/d")),
            ("CV-05", b"# a\n; b\n  # c\n\n[paths]\ndata_dir = /d # x ; y\n", ("ok", "/d # x ; y")),
            ("CV-06", b"[paths]\ndata_dir = /d=e\n", ("ok", "/d=e")),
            ("CV-07", b"[paths]\ndata_dir =\n", ("errors", [("cf6", "data_dir", "")])),
            ("CV-08", b"[paths]\ndata_dir=/d", ("ok", "/d")),
            ("CV-09", b"", ("errors", [("cf7", "data_dir")])),
            ("CV-10", b"[ paths ]\ndata dir = /d\n", ("errors", [("cf4", " paths "), ("cf7", "data_dir")])),
            ("CV-11", b"[DEFAULT]\nx = 1\n", ("errors", [("cf4", "DEFAULT"), ("cf7", "data_dir")])),
            ("CV-12", "[paths]\ndata_dir = /d \n".encode(), ("ok", "/d ")),
            ("CV-13", b"[paths]\ndata_dir = /d\x0c\n", ("ok", "/d\x0c")),
            ("CV-14", b"[paths]\ndata_dir: /d\n", ("cf3", "2 行目に = が無い: data_dir: /d")),
            ("CV-15", b"[paths]\ndata_dir = /d\n  more\n", ("cf3", "3 行目に = が無い: more")),
            ("CV-16", b"[paths]\ndata_dir\n", ("cf3", "2 行目に = が無い: data_dir")),
            ("CV-17", b"data_dir = /d\n", ("cf3", "1 行目のキーが節の見出しより前にある: data_dir = /d")),
            ("CV-18", b"[paths]\n[paths]\n", ("cf3", "2 行目で節 [paths] が 2 回目")),
            (
                "CV-19",
                b"[paths]\ndata_dir = /d\ndata_dir = /e\n",
                ("cf3", "3 行目でキー data_dir が [paths] に 2 回目"),
            ),
            ("CV-20", b"[paths] x\n", ("cf3", "1 行目が節の見出しの形でない: [paths] x")),
            ("CV-21", b"[]\n", ("cf3", "1 行目が節の見出しの形でない: []")),
            ("CV-22", b"[pa]ths]\n", ("cf3", "1 行目が節の見出しの形でない: [pa]ths]")),
            ("CV-23", b"[paths]\n= /d\n", ("cf3", "2 行目のキーの名前が空: = /d")),
            ("CV-24", b"[paths]\rdata_dir = /d\n", ("cf3", "1 行目が節の見出しの形でない: [paths]\rdata_dir = /d")),
            ("CV-25", b"[paths]\nda\x00ta = /d\n", ("cf3", "NUL の文字がある")),
            ("CV-26", b"\xff\xfe", ("cf2", "UTF-8 として読めない")),
            (
                "CV-27",
                bom + bom + b"[paths]\ndata_dir = /d\n",
                ("cf3", "1 行目のキーが節の見出しより前にある: ﻿[paths]"),
            ),
        )
        tmp = self.tmpdir()
        for cv, content, want in rows:
            with self.subTest(cv=cv):
                path = self.write_config(tmp, content, f"{cv}.ini")
                kind = want[0]
                if kind == "ok":
                    config = self.load_ok(path, keys=("data_dir", "log_dir"))
                    self.assertEqual(config.values["data_dir"].value, want[1])
                    continue
                code, out, err_ = self.stop_with(path, keys=("data_dir", "log_dir"))
                self.assertEqual((code, out), (2, ""))
                if kind == "cf2":
                    expected = cf2(path, want[1])
                elif kind == "cf3":
                    expected = cf3(path, want[1])
                else:
                    expected = ""
                    for item in want[1]:
                        if item[0] == "cf4":
                            expected += cf4(item[1], path)
                        elif item[0] == "cf6":
                            expected += cf6(item[1], item[2], path)
                        else:
                            expected += cf7(item[1], path)
                self.assertEqual(err_, expected)


if __name__ == "__main__":
    unittest.main()
