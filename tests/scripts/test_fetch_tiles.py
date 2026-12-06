"""scripts/fetch_tiles.py の単体テスト（UT 4.1 CMP2 タイル取得）。

期待値は LLD 4.1・2.1〜2.4、UT 4.1、HLD 4.1 から導いた値で、
fetch_tiles や common の定数・出力から写していない。
"""

import email.utils
import importlib
import io
import math
import os
import sys
import tempfile
import time
import unittest
from contextlib import redirect_stderr, redirect_stdout
from pathlib import Path
from unittest import mock

ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(ROOT / "scripts"))
common = importlib.import_module("common")
ft = importlib.import_module("fetch_tiles")


HELP_CMD = "venv/bin/python3 scripts/fetch_tiles.py --help"
RERUN_BASE = "venv/bin/python3 scripts/fetch_tiles.py"
KIND_ORDER = ("DEM10b", "DEM5a", "DEM5b", "DEM5c")


def fresh_tally():
    """UT 4.1 の「同じプロセス」の準備の _tally（_KIND_ORDER の各種別に 4 つの 0）。"""
    return {kind: {"取得": 0, "変更なし": 0, "未整備": 0, "削除": 0} for kind in KIND_ORDER}


def err(what, action):
    """ERROR の 2 行（画面は標準エラー出力）。LLD 4.1.4・2.1.4・2.2 の表の文面に値を入れたもの。"""
    return f"ERROR: {what}\n対処: {action}\n"


def warn(what, action):
    """WARNING の 2 行（画面は標準エラー出力）。"""
    return f"WARNING: {what}\n対処: {action}\n"


class FetchCase(unittest.TestCase):
    """各テストのクラスの基底。補助のメソッドはここに置く。

    同じプロセスのケースの前提（UT 4.1）: <tmp> をケースごとに作り、モジュールの状態
    _tally・_config_opt・_rerun・_gate を決まった値で始め、ケースの後にテストのスレッドの接続を閉じる。
    """

    def setUp(self):
        td = tempfile.TemporaryDirectory()
        self.addCleanup(td.cleanup)
        self.tmp = os.path.realpath(td.name)
        self._patch(ft, "_tally", fresh_tally(), create=True)
        self._patch(ft, "_config_opt", "", create=True)
        self._patch(ft, "_rerun", RERUN_BASE, create=True)
        self._patch(ft, "_gate", None, create=True)
        self.addCleanup(ft._close_connection)

    def _patch(self, target, name, value, **kwargs):
        patcher = mock.patch.object(target, name, value, **kwargs)
        patcher.start()
        self.addCleanup(patcher.stop)

    def tmpdir(self):
        """このケースの <tmp>（実パス）。ケースの後に消す。"""
        return self.tmp

    def reset_state(self):
        """(a)(b) と分けた入力の前ごとに、_tally と _gate を準備の値に戻す（UT 4.1 の「同じプロセス」）。"""
        ft._tally = fresh_tally()
        ft._gate = None

    def call_stopping(self, fn, *args):
        """fn(*args) が sys.exit を 1 回だけ呼んで止まることを確かめ、(終了コード, 標準出力, 標準エラー出力) を返す。"""
        out, err_ = io.StringIO(), io.StringIO()
        with mock.patch.object(sys, "exit", wraps=sys.exit) as spy, redirect_stdout(out), redirect_stderr(err_):
            try:
                fn(*args)
            except SystemExit as e:
                self.assertEqual(spy.call_count, 1)
                return e.code, out.getvalue(), err_.getvalue()
        self.fail("SystemExit が上がらなかった")

    def call_capturing(self, fn, *args):
        """fn(*args) が止まらずに戻ることを確かめ、(戻り値, 標準出力, 標準エラー出力) を返す。"""
        out, err_ = io.StringIO(), io.StringIO()
        with redirect_stdout(out), redirect_stderr(err_):
            value = fn(*args)
        return value, out.getvalue(), err_.getvalue()


class ArgsCalcTest(FetchCase):
    def test_ut_fetch_tiles_001(self):  # trace: UT-fetch_tiles-001
        cases = [
            ("a", [], (None, None)),
            ("b", ["--config", "a.ini"], ("a.ini", None)),
            ("c", ["--config=a=b.ini", "--mesh", "5339"], ("a=b.ini", "5339")),
            ("d", ["--mesh", "--help"], (None, "--help")),
            ("e", ["--mesh=-x", "--config", "c"], ("c", "-x")),
            ("f", ["--mesh", ""], (None, "")),
        ]
        for label, argv, expected in cases:
            with self.subTest(label):
                args = ft._parse_args(argv)
                self.assertEqual((args.config, args.mesh), expected)

    def test_ut_fetch_tiles_002(self):  # trace: UT-fetch_tiles-002
        usage = f"使える引数は --config・--mesh・--help（{HELP_CMD} で使い方を出す）"

        def ta1(arg):
            return err(f"fetch_tiles の知らない引数: {arg}", usage)

        def ta2(option):
            return err(f"{option} の値が無い", f"{option} の後に値を書く（{HELP_CMD} で使い方を出す）")

        ta3 = err("--config の値が違う: ''", "--config には空でないパスを渡す")

        def ta4(option):
            return err(f"{option} を 2 回渡した", f"{option} は 1 回だけ渡す")

        cases = [
            ("a", ["foo"], ta1("foo")),
            ("b", ["--foo"], ta1("--foo")),
            ("c", ["--help=x"], ta1("--help=x")),
            ("d", ["--"], ta1("--")),
            ("e", ["--me", "5339"], ta1("--me")),
            ("f", ["--mesh"], ta2("--mesh")),
            ("g", ["--config", ""], ta3),
            ("h", ["--config="], ta3),
            ("i", ["--mesh", "5339", "--mesh", "5340"], ta4("--mesh")),
            ("j", ["--config", "a", "--config"], ta4("--config")),
        ]
        for label, argv, expected in cases:
            with self.subTest(label):
                code, out, stderr = self.call_stopping(ft._parse_args, argv)
                self.assertEqual(code, 2)
                self.assertEqual(out, "")
                self.assertEqual(stderr, expected)

    def test_ut_fetch_tiles_004(self):  # trace: UT-fetch_tiles-004
        inputs = [(1, None), (2, None), (3, None), (4, None), (5, None), (6, None),
                  (1, 1.0), (1, 120.0), (5, 0.0), (2, 900.0), (1, 900.5)]
        expected = [60.0, 120.0, 240.0, 480.0, 900.0, 900.0, 60.0, 120.0, 900.0, 900.0, None]
        self.assertEqual([ft._retry_wait(n, ra) for n, ra in inputs], expected)

    def test_ut_fetch_tiles_005(self):  # trace: UT-fetch_tiles-005
        cases = [
            ("a", None, None),
            ("b", "120", 120.0),
            ("c", " 7 ", 7.0),
            ("d", "1.5", None),
            ("e", "abc", None),
            ("f", "9" * 19, math.inf),
            ("h", "Wed, 21 Oct 2015 07:28:00 GMT", 0.0),
            ("i", "0" * 19, 0.0),
            ("j", "0" * 19 + "900", 900.0),
        ]
        for label, value, expected in cases:
            with self.subTest(label):
                self.assertEqual(ft._parse_retry_after(value), expected)
        with self.subTest("g"):
            got = ft._parse_retry_after(email.utils.formatdate(time.time() + 100, usegmt=True))
            self.assertIsNotNone(got)
            self.assertGreaterEqual(got, 98)
            self.assertLessEqual(got, 101)

    def test_ut_fetch_tiles_006(self):  # trace: UT-fetch_tiles-006
        cases = [
            ("a", "Wed, 21 Oct 2015 07:28:00 GMT", 1445412480.0),
            ("b", "Wed, 21 Oct 2015 07:28:00 -0000", 1445412480.0),
            ("c", "garbage", None),
            ("d", "", None),
            ("e", None, None),
            ("f", "Wed, 32 Oct 2015 07:28:00 GMT", None),
        ]
        for label, value, expected in cases:
            with self.subTest(label):
                self.assertEqual(ft._parse_http_date(value), expected)

    def test_ut_fetch_tiles_007(self):  # trace: UT-fetch_tiles-007
        # LLD 2.4 の表 4 の 6 行
        table4 = [
            ("4934", 15, (28580, 28671, 13162, 13235)),
            ("4934", 14, (14290, 14335, 6581, 6617)),
            ("5235", 15, (28672, 28763, 12942, 13016)),
            ("3622", 14, (13744, 13789, 7033, 7066)),
            ("5339", 15, (29036, 29127, 12867, 12942)),
            ("6848", 15, (29855, 29946, 11657, 11744)),
        ]
        for mesh, z, expected in table4:
            with self.subTest(f"{mesh} z{z}"):
                self.assertEqual(ft.mesh_tile_range(mesh, z), expected)


if __name__ == "__main__":
    unittest.main()
