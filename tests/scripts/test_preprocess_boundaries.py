"""scripts/preprocess_boundaries.py の単体テスト（UT 3.1 CMP1 行政区域前処理）。

期待値は LLD 3.1・2.1〜2.4、UT 3.1、HLD 4.17.2 から導いた値で、
preprocess_boundaries や common の定数・出力から写していない。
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
pb = importlib.import_module("preprocess_boundaries")


HELP_CMD = "venv/bin/python3 scripts/preprocess_boundaries.py --help"


def err(what, action):
    """ERROR の 2 行（画面は標準エラー出力）。LLD 3.1.4・2.1.4・2.2 の表の文面に値を入れたもの。"""
    return f"ERROR: {what}\n対処: {action}\n"


def warn(what, action):
    """WARNING の 2 行（画面は標準エラー出力）。"""
    return f"WARNING: {what}\n対処: {action}\n"


class BoundariesCase(unittest.TestCase):
    """各テストのクラスの基底。補助のメソッドはここに置く。

    同じプロセスのケースの前提（UT 3.1）: <tmp> をケースごとに作り、tempfile.tempdir を <tmp>/t に差し替える。
    モジュールの状態 _n03_source・_config_opt も空で始める。
    """

    def setUp(self):
        td = tempfile.TemporaryDirectory()
        self.addCleanup(td.cleanup)
        self.tmp = os.path.realpath(td.name)
        os.mkdir(os.path.join(self.tmp, "t"))
        self._patch(tempfile, "tempdir", os.path.join(self.tmp, "t"))
        self._patch(pb, "_n03_source", "", create=True)
        self._patch(pb, "_config_opt", "", create=True)

    def _patch(self, target, name, value, **kwargs):
        patcher = mock.patch.object(target, name, value, **kwargs)
        patcher.start()
        self.addCleanup(patcher.stop)

    def tmpdir(self):
        """このケースの <tmp>（実パス）。ケースの後に消す。"""
        return self.tmp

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


class ArgsTileTest(BoundariesCase):
    def test_ut_preprocess_boundaries_001(self):  # trace: UT-preprocess_boundaries-001
        cases = [
            ("a", [], (None, False)),
            ("b", ["--config", "a.ini"], ("a.ini", False)),
            ("c", ["--config=a=b.ini", "--rebuild"], ("a=b.ini", True)),
            ("d", ["--rebuild", "--config", "--help"], ("--help", True)),
        ]
        for label, argv, expected in cases:
            with self.subTest(label):
                args = pb._parse_args(argv)
                self.assertEqual((args.config, args.rebuild), expected)

    def test_ut_preprocess_boundaries_002(self):  # trace: UT-preprocess_boundaries-002
        usage = f"使える引数は --config・--rebuild・--help（{HELP_CMD} で使い方を出す）"

        def ba1(arg):
            return err(f"preprocess_boundaries の知らない引数: {arg}", usage)

        def ba2(option):
            return err(f"{option} の値が無い", f"{option} の後に値を書く（{HELP_CMD} で使い方を出す）")

        ba3 = err("--config の値が違う: ''", "--config には空でないパスを渡す")

        def ba4(option):
            return err(f"{option} を 2 回渡した", f"{option} は 1 回だけ渡す")

        cases = [
            ("a", ["foo"], ba1("foo")),
            ("b", ["--foo"], ba1("--foo")),
            ("c", ["--rebuild=x"], ba1("--rebuild=x")),
            ("d", ["--help=x"], ba1("--help=x")),
            ("e", ["--"], ba1("--")),
            ("f", ["--conf", "a.ini"], ba1("--conf")),
            ("g", ["--config"], ba2("--config")),
            ("h", ["--config", ""], ba3),
            ("i", ["--config="], ba3),
            ("j", ["--rebuild", "--rebuild"], ba4("--rebuild")),
            ("k", ["--config", "a", "--config", "b"], ba4("--config")),
            ("l", ["--config", "a", "--config"], ba4("--config")),
            ("m", ["--rebuild", "--rebuild=x"], ba1("--rebuild=x")),
        ]
        for label, argv, expected in cases:
            with self.subTest(label):
                code, out, stderr = self.call_stopping(pb._parse_args, argv)
                self.assertEqual(code, 2)
                self.assertEqual(out, "")
                self.assertEqual(stderr, expected)

    def test_ut_preprocess_boundaries_020(self):  # trace: UT-preprocess_boundaries-020
        # LLD 2.4 の表 3（戻り値は（北西端の緯度, 北西端の経度））
        rows = [
            (0, 0, 0, 85.05112877980659, -180.0),
            (1, 1, 0, -85.05112877980659, 180.0),
            (1, 1, 1, 0.0, 0.0),
            (14381, 7262, 14, 20.014645445341362, 135.98876953125),
            (29127, 12867, 15, 36.00467348670187, 139.998779296875),
            (29128, 12868, 15, 35.99578538642033, 140.009765625),
            (28672, 13162, 15, 33.33970700424027, 135.0),
            (29946, 11657, 15, 46.004593255744815, 148.99658203125),
            (29127.5, 12867.5, 15, 36.000229561780024, 140.0042724609375),
        ]
        for x, y, z, lat, lon in rows:
            with self.subTest(x=x, y=y, z=z):
                got_lat, got_lon = pb.tile_to_latlon(x, y, z)
                self.assertEqual(got_lon, lon)
                self.assertLessEqual(abs(got_lat - lat), 1e-12)


if __name__ == "__main__":
    unittest.main()
