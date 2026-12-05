"""scripts/preprocess_boundaries.py の単体テスト（UT 3.1 CMP1 行政区域前処理）。

期待値は LLD 3.1・2.1〜2.4、UT 3.1、HLD 4.17.2 から導いた値で、
preprocess_boundaries や common の定数・出力から写していない。
"""

import contextlib
import errno
import importlib
import io
import json
import os
import re
import select
import shlex
import shutil
import signal
import subprocess
import sys
import tempfile
import time
import unittest
import zipfile
from contextlib import redirect_stderr, redirect_stdout
from pathlib import Path
from typing import NamedTuple
from unittest import mock

import shapely
import shapely.errors
import shapely.geometry

ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(ROOT / "scripts"))
common = importlib.import_module("common")
pb = importlib.import_module("preprocess_boundaries")


HELP_CMD = "venv/bin/python3 scripts/preprocess_boundaries.py --help"
REBUILD_CMD = "venv/bin/python3 scripts/preprocess_boundaries.py --rebuild"
OUTPUT_NAMES = ("regions.geojson", "municipalities.geojson", "nt_excluded_tiles.txt", "nt_excluded_meshes.txt")
CHILD_LIMIT = 60.0  # 子の終了を待つ上限（秒。UT 1.2 の待ちの上限）
RECOVER_LIMIT = 5.0  # 止めた後の回収の上限（秒）


class ChildResult(NamedTuple):
    returncode: int
    stdout: bytes
    stderr: bytes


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

    def call_capturing(self, fn, *args):
        """fn(*args) が止まらずに戻ることを確かめ、(戻り値, 標準出力, 標準エラー出力) を返す。"""
        out, err_ = io.StringIO(), io.StringIO()
        with redirect_stdout(out), redirect_stderr(err_):
            value = fn(*args)
        return value, out.getvalue(), err_.getvalue()

    # --- 子のプロセス（UT 1.2「待ちの上限」「子で関数を呼ぶ形」） ---

    def _reap(self, proc):
        """テストが終わっても子が残っていたら、グループごと止めて回収する（後始末）。"""
        if proc.poll() is None:
            try:
                os.killpg(proc.pid, signal.SIGKILL)
            except OSError:
                proc.kill()
        for pipe in (proc.stdin, proc.stdout, proc.stderr):
            if pipe is not None:
                pipe.close()
        try:
            proc.wait(timeout=RECOVER_LIMIT)
        except subprocess.TimeoutExpired:
            pass

    def stop_child(self, proc, reason):
        """子のプロセスグループに SIGKILL を送って回収し、そのケースを不合格にする。"""
        recover = time.monotonic() + RECOVER_LIMIT
        notes = [reason]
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
            for pipe in (proc.stdin, proc.stdout, proc.stderr):
                if pipe is not None:
                    pipe.close()
            try:
                proc.wait(timeout=max(0.0, recover - time.monotonic()))
            except subprocess.TimeoutExpired:
                notes.append(f"子 {proc.pid} を回収できなかった")
        self.fail("。".join(notes))

    def collect_child(self, proc, deadline):
        """子の終了を deadline まで待ち、ChildResult にする。過ぎたら stop_child。"""
        try:
            out, err_ = proc.communicate(timeout=max(0.0, deadline - time.monotonic()))
        except subprocess.TimeoutExpired:
            self.stop_child(proc, "子が上限の時間内に終わらなかった")
        return ChildResult(proc.returncode, out, err_)

    def call_in_child(self, call):
        """対象の関数を 1 つ呼ぶ式 call を子のプロセスで評価し、戻り値の repr を標準出力に書かせる。"""
        code = (
            f"import sys; sys.path.insert(0, {str(ROOT / 'scripts')!r})\n"
            f"import preprocess_boundaries as pb\n"
            f"print(repr({call}))\n"
        )
        deadline = time.monotonic() + CHILD_LIMIT
        proc = subprocess.Popen(
            [sys.executable, "-c", code],
            stdin=subprocess.DEVNULL,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            process_group=0,
        )
        self.addCleanup(self._reap, proc)
        return self.collect_child(proc, deadline)

    def write_zip(self, data_dir, n03, *, zip_date="20250101", member=None):
        """UT 3.1 の「一時の ZIP」。member が "" なら N03 の項目を置かない。ZIP のパスを返す。"""
        ref = os.path.join(data_dir, "ref")
        os.makedirs(ref, exist_ok=True)
        path = os.path.join(ref, f"N03-{zip_date}_GML.zip")
        body = n03 if isinstance(n03, bytes) else json.dumps(n03, ensure_ascii=False).encode("utf-8")
        name = f"N03-{zip_date}.geojson" if member is None else member
        with zipfile.ZipFile(path, "w", zipfile.ZIP_DEFLATED) as zf:
            if name:
                zf.writestr(name, body)
            zf.writestr(f"N03-{zip_date}_prefecture.geojson", b"{}")
        return path

    def load_small(self, n03):
        data = os.path.join(self.tmp, "data")
        zip_path = self.write_zip(data, n03)
        return pb.load_n03_features(zip_path, "20250101")

    def fresh_data(self):
        data = os.path.join(self.tmp, "data")
        if os.path.lexists(data):
            shutil.rmtree(data)
        os.makedirs(data)
        return data

    def assert_tmp_empty(self):
        self.assertEqual(os.listdir(os.path.join(self.tmp, "t")), [])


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


def bl1(path, date, size):
    return f"N03 行政区域 ZIP: {path}（版 {date}、{size} バイト）\n"


def bz2(path, reason):
    return err(
        f"N03 行政区域 ZIP か、ZIP を探す場所を読めない: {path}: {reason}",
        f"{path} の読み取りの権限を確かめてから、もう一度起動する",
    )


def bz1(ref_dir):
    return err(
        f"N03 行政区域 ZIP が無い: {ref_dir}/N03-YYYYMMDD_GML.zip（YYYYMMDD は半角の数字 8 桁）",
        "国土数値情報の行政区域データ（全国）の ZIP を入手し、名前を変えずに"
        f" {ref_dir} の直下に置いてから、もう一度起動する",
    )


def bl2_not_readable(path):
    return f"作り直す: 版の記録が読めないか、8 桁の数字の 1 行でない: {path}\n"


def snapshot(root):
    """root の下のすべてのファイルとディレクトリの（相対パス, 種類, 中身）。"""
    found = {}
    for dirpath, dirnames, filenames in os.walk(root):
        for name in dirnames:
            found[os.path.relpath(os.path.join(dirpath, name), root)] = ("dir", None)
        for name in filenames:
            full = os.path.join(dirpath, name)
            with open(full, "rb") as f:
                found[os.path.relpath(full, root)] = ("file", f.read())
    return found


class ZipVersionTest(BoundariesCase):
    def write(self, path, data=b""):
        os.makedirs(os.path.dirname(path), exist_ok=True)
        with open(path, "wb") as f:
            f.write(data)

    def lay_boundaries(self, version=b"20250101\n"):
        """<tmp>/b を作り直し、4 つの出力の名前の空のファイルと版の記録を置く。"""
        b = os.path.join(self.tmp, "b")
        if os.path.lexists(b):
            shutil.rmtree(b)
        os.makedirs(b)
        for name in OUTPUT_NAMES:
            self.write(os.path.join(b, name))
        if version is not None:
            self.write(os.path.join(b, "n03_version.txt"), version)
        return b

    def make_unreadable(self, path, mode):
        os.chmod(path, mode)
        self.addCleanup(os.chmod, path, 0o755)

    def test_ut_preprocess_boundaries_004(self):  # trace: UT-preprocess_boundaries-004
        ref = os.path.join(self.tmp, "ref")
        self.write(os.path.join(ref, "N03-20250101_GML.zip"), b"abc")
        self.write(os.path.join(ref, "N03-20260101_GML.zip"), b"abcde")
        for name in (
            "N03-2026010_GML.zip",
            "N03-20270101_GML.ZIP",
            "N03-20270101_GML.zip.bak",
            "N03-" + "".join(chr(0xFF10 + int(d)) for d in "20290101") + "_GML.zip",
        ):
            self.write(os.path.join(ref, name))
        os.mkdir(os.path.join(ref, "N03-20280101_GML.zip"))
        value, out, stderr = self.call_capturing(pb.find_n03_zip, ref)
        path = os.path.join(ref, "N03-20260101_GML.zip")
        self.assertEqual(value, (path, "20260101"))
        self.assertEqual(out, bl1(path, "20260101", 5))
        self.assertEqual(stderr, "")

    def test_ut_preprocess_boundaries_005(self):  # trace: UT-preprocess_boundaries-005
        def run(label, arg, expected):
            with self.subTest(label):
                code, out, stderr = self.call_stopping(pb.find_n03_zip, arg)
                self.assertEqual(code, 1)
                self.assertEqual(stderr, expected)
                return out

        empty = os.path.join(self.tmp, "empty")
        os.mkdir(empty)
        run("a", empty, bz1(empty))
        missing = os.path.join(self.tmp, "missing")
        run("b", missing, bz1(missing))
        plain = os.path.join(self.tmp, "plain")
        self.write(plain, b"x")
        run("c", plain, bz1(plain))
        with self.subTest("d"):
            if os.geteuid() == 0:
                self.skipTest("root では (d) の権限を試せない")
            locked = os.path.join(self.tmp, "locked")
            os.mkdir(locked)
            self.make_unreadable(locked, 0o000)
            run("d", locked, bz2(locked, "Permission denied"))
        ref = os.path.join(self.tmp, "ref")
        self.write(os.path.join(ref, "N03-20250101_GML.zip"), b"abc")
        denied = OSError(errno.EACCES, os.strerror(errno.EACCES))
        with mock.patch.object(pb.os.path, "getsize", side_effect=denied):
            out = run("e", ref, bz2(os.path.join(ref, "N03-20250101_GML.zip"), "Permission denied"))
        self.assertEqual(out, "")

    def test_ut_preprocess_boundaries_006(self):  # trace: UT-preprocess_boundaries-006
        b = self.lay_boundaries()
        warning = warn(
            "記録した版より新しい N03 行政区域 ZIP がある: 記録した版 20250101、置いてある最新の版 20260101",
            "新しい版を使うなら venv/bin/python3 scripts/preprocess_boundaries.py --rebuild を起動する"
            "（作り直すと取得完了の記録が消えるので、タイル取得からやり直す）",
        )
        kept = "作り直さない: 出力と版の記録がそろっている（版 20250101）\n"
        cases = [
            ("a", False, "20250101", False, kept, ""),
            ("b", False, "20260101", False, kept, warning),
            ("c", False, "20240101", False, kept, ""),
            ("d", True, "20250101", True, "作り直す: --rebuild を付けた\n", ""),
        ]
        for label, rebuild, date, expected, out_text, err_text in cases:
            with self.subTest(label):
                value, out, stderr = self.call_capturing(pb.needs_rebuild, b, rebuild, date)
                self.assertIs(value, expected)
                self.assertEqual(out, out_text)
                self.assertEqual(stderr, err_text)

    def test_ut_preprocess_boundaries_007(self):  # trace: UT-preprocess_boundaries-007
        def drop(name):
            return lambda b: os.remove(os.path.join(b, name))

        def as_dir(name):
            def go(b):
                os.remove(os.path.join(b, name))
                os.mkdir(os.path.join(b, name))

            return go

        cases = [
            ("a", drop("regions.geojson"), "regions.geojson"),
            ("b", drop("municipalities.geojson"), "municipalities.geojson"),
            ("c", drop("nt_excluded_tiles.txt"), "nt_excluded_tiles.txt"),
            ("d", drop("nt_excluded_meshes.txt"), "nt_excluded_meshes.txt"),
            ("e", as_dir("nt_excluded_tiles.txt"), "nt_excluded_tiles.txt"),
            ("f", shutil.rmtree, "regions.geojson"),
        ]
        for label, change, missing in cases:
            with self.subTest(label):
                b = self.lay_boundaries()
                change(b)
                before = snapshot(b) if os.path.isdir(b) else None
                value, out, _ = self.call_capturing(pb.needs_rebuild, b, False, "20250101")
                self.assertIs(value, True)
                self.assertEqual(out, f"作り直す: {os.path.join(b, missing)} が無い\n")
                after = snapshot(b) if os.path.isdir(b) else None
                self.assertEqual(before, after)

    def test_ut_preprocess_boundaries_008(self):  # trace: UT-preprocess_boundaries-008
        fullwidth = "".join(chr(0xFF10 + int(d)) for d in "20250101").encode("utf-8") + b"\n"
        cases = [
            ("a", b"20250101", False),
            ("b", b"20250101\n", False),
            ("c", b"2025010\n", True),
            ("d", b"20250101\n20250101\n", True),
            ("e", b"20250101\r\n", True),
            ("f", b"20250101\n\n", True),
            ("g", b"\xef\xbb\xbf20250101\n", True),
            ("h", b"", True),
            ("i", fullwidth, True),
            ("j", None, True),
            ("k", "dir", True),
        ]
        for label, content, rebuild in cases:
            with self.subTest(label):
                b = self.lay_boundaries(version=None if content in (None, "dir") else content)
                record = os.path.join(b, "n03_version.txt")
                if content == "dir":
                    os.mkdir(record)
                value, out, _ = self.call_capturing(pb.needs_rebuild, b, False, "20250101")
                self.assertIs(value, rebuild)
                if rebuild:
                    self.assertEqual(out, bl2_not_readable(record))
                else:
                    self.assertEqual(out, "作り直さない: 出力と版の記録がそろっている（版 20250101）\n")

    def test_ut_preprocess_boundaries_034(self):  # trace: UT-preprocess_boundaries-034
        os.makedirs(os.path.join(self.tmp, "real", "child"))
        os.makedirs(os.path.join(self.tmp, "real", "ref"))
        os.symlink(os.path.join(self.tmp, "real", "child"), os.path.join(self.tmp, "link"))
        self.write(os.path.join(self.tmp, "real", "ref", "N03-20250101_GML.zip"), b"abc")
        ref = os.path.join(self.tmp, "link", "..", "ref")
        value, out, _ = self.call_capturing(pb.find_n03_zip, ref)
        path = os.path.join(self.tmp, "link", "..", "ref", "N03-20250101_GML.zip")
        self.assertEqual(value, (path, "20250101"))
        self.assertEqual(out, bl1(path, "20250101", 3))

    def test_ut_preprocess_boundaries_037(self):  # trace: UT-preprocess_boundaries-037
        # (a) パイプ
        fifo_dir = os.path.join(self.tmp, "a")
        os.mkdir(fifo_dir)
        fifo = os.path.join(fifo_dir, "n03_version.txt")
        os.mkfifo(fifo)
        with self.subTest("a"):
            r = self.call_in_child(f"pb._read_version({fifo!r})")
            self.assertEqual((r.returncode, r.stdout, r.stderr), (0, b"None\n", b""))
        # (b) ENOTDIR
        plain = os.path.join(self.tmp, "plain")
        self.write(plain, b"x")
        with self.subTest("b"):
            r = self.call_in_child(f"pb._read_version({os.path.join(plain, 'n03_version.txt')!r})")
            self.assertEqual((r.returncode, r.stdout, r.stderr), (0, b"None\n", b""))
        # (c) リンク
        self.write(os.path.join(self.tmp, "real", "n03_version.txt"), b"20250101\n")
        link = os.path.join(self.tmp, "n03_version.txt")
        os.symlink(os.path.join(self.tmp, "real", "n03_version.txt"), link)
        with self.subTest("c"):
            r = self.call_in_child(f"pb._read_version({link!r})")
            self.assertEqual((r.returncode, r.stdout, r.stderr), (0, b"'20250101'\n", b""))
        # (d) ZIP のパスが名前付きパイプ
        zip_dir = os.path.join(self.tmp, "d")
        os.mkdir(zip_dir)
        zip_fifo = os.path.join(zip_dir, "N03-20250101_GML.zip")
        os.mkfifo(zip_fifo)
        with self.subTest("d"):
            r = self.call_in_child(f"pb.load_n03_features({zip_fifo!r}, '20250101')")
            expected = err(
                f"N03 行政区域 ZIP を読めない: {zip_fifo}: 通常のファイルでない",
                "ZIP を国土数値情報から入手し直して置き換える。"
                "タイル取得とパイプライン制御を起動する前に"
                " venv/bin/python3 scripts/preprocess_boundaries.py --rebuild を起動し、正常に終える",
            )
            self.assertEqual((r.returncode, r.stdout, r.stderr.decode()), (1, b"", expected))
        # (e) ref の中の ZIP の名前が名前付きパイプ
        ref_e = os.path.join(self.tmp, "ref_e")
        os.mkdir(ref_e)
        os.mkfifo(os.path.join(ref_e, "N03-20250101_GML.zip"))
        with self.subTest("e"):
            r = self.call_in_child(f"pb.find_n03_zip({ref_e!r})")
            self.assertEqual((r.returncode, r.stdout, r.stderr.decode()), (1, b"", bz1(ref_e)))
        if os.geteuid() == 0:
            self.skipTest("root では (f)(g) の権限を試せない")
        # (f) boundaries の権限が 000
        b = self.lay_boundaries()
        self.make_unreadable(b, 0o000)
        with self.subTest("f"):
            r = self.call_in_child(f"pb.needs_rebuild({b!r}, False, '20250101')")
            self.assertEqual(r.returncode, 0)
            self.assertEqual(r.stdout.decode(), bl2_not_readable(os.path.join(b, "n03_version.txt")) + "True\n")
        # (g) ref の権限が 0o400
        ref_g = os.path.join(self.tmp, "ref_g")
        self.write(os.path.join(ref_g, "N03-20250101_GML.zip"), b"abc")
        self.make_unreadable(ref_g, 0o400)
        with self.subTest("g"):
            r = self.call_in_child(f"pb.find_n03_zip({ref_g!r})")
            expected = bz2(os.path.join(ref_g, "N03-20250101_GML.zip"), "Permission denied")
            self.assertEqual((r.returncode, r.stdout, r.stderr.decode()), (1, b"", expected))


# HLD 4.17.2 の「地域と SOTA のコード」の表の 60 行（N03 の名前, assoc, area_code）。表から機械的に写した
HLD_REGIONS = (
    ("愛知県", "JA", "AC"),
    ("青森県", "JA", "AM"),
    ("秋田県", "JA", "AT"),
    ("千葉県", "JA", "CB"),
    ("福井県", "JA", "FI"),
    ("福島県", "JA", "FS"),
    ("岐阜県", "JA", "GF"),
    ("群馬県", "JA", "GM"),
    ("兵庫県", "JA", "HG"),
    ("広島県", "JA", "HS"),
    ("茨城県", "JA", "IB"),
    ("石川県", "JA", "IK"),
    ("岩手県", "JA", "IT"),
    ("神奈川県", "JA", "KN"),
    ("京都府", "JA", "KT"),
    ("三重県", "JA", "ME"),
    ("宮城県", "JA", "MG"),
    ("新潟県", "JA", "NI"),
    ("長野県", "JA", "NN"),
    ("奈良県", "JA", "NR"),
    ("大阪府", "JA", "OS"),
    ("岡山県", "JA", "OY"),
    ("滋賀県", "JA", "SI"),
    ("島根県", "JA", "SN"),
    ("静岡県", "JA", "SO"),
    ("埼玉県", "JA", "ST"),
    ("栃木県", "JA", "TG"),
    ("東京都", "JA", "TK"),
    ("鳥取県", "JA", "TT"),
    ("富山県", "JA", "TY"),
    ("和歌山県", "JA", "WK"),
    ("山口県", "JA", "YG"),
    ("山形県", "JA", "YM"),
    ("山梨県", "JA", "YN"),
    ("愛媛県", "JA5", "EH"),
    ("香川県", "JA5", "KA"),
    ("高知県", "JA5", "KC"),
    ("徳島県", "JA5", "TS"),
    ("福岡県", "JA6", "FO"),
    ("鹿児島県", "JA6", "KG"),
    ("熊本県", "JA6", "KM"),
    ("宮崎県", "JA6", "MZ"),
    ("長崎県", "JA6", "NS"),
    ("沖縄県", "JA6", "ON"),
    ("大分県", "JA6", "OT"),
    ("佐賀県", "JA6", "SG"),
    ("日高振興局", "JA8", "HD"),
    ("檜山振興局", "JA8", "HY"),
    ("胆振総合振興局", "JA8", "IR"),
    ("石狩振興局", "JA8", "IS"),
    ("上川総合振興局", "JA8", "KK"),
    ("釧路総合振興局", "JA8", "KR"),
    ("根室振興局", "JA8", "NM"),
    ("オホーツク総合振興局", "JA8", "OH"),
    ("渡島総合振興局", "JA8", "OM"),
    ("留萌振興局", "JA8", "RM"),
    ("後志総合振興局", "JA8", "SB"),
    ("空知総合振興局", "JA8", "SC"),
    ("宗谷総合振興局", "JA8", "SY"),
    ("十勝総合振興局", "JA8", "TC"),
)


def small_n03():
    """UT 3.1 の「小さな N03」（67 フィーチャ）。呼ぶたびに新しい辞書を返す。"""

    def feature(n03_001, n03_002, n03_004, n03_007, w, s, e, n):
        ring = [[w, s], [e, s], [e, n], [w, n], [w, s]]
        return {
            "type": "Feature",
            "properties": {
                "N03_001": n03_001,
                "N03_002": n03_002,
                "N03_003": None,
                "N03_004": n03_004,
                "N03_005": None,
                "N03_007": n03_007,
            },
            "geometry": {"type": "MultiPolygon", "coordinates": [[ring]]},
        }

    features = []
    for i, (name, assoc, _code) in enumerate(HLD_REGIONS):
        w = 120 + 0.2 * (i % 10)
        s = 25 + 0.2 * (i // 10)
        e, n = w + 0.1, s + 0.1
        if name == "根室振興局":
            w, s, e, n = 147.5, 44.8, 147.6, 44.9
        if assoc == "JA8":
            features.append(feature("北海道", name, f"市{i:02d}", f"9{i:04d}", w, s, e, n))
        else:
            features.append(feature(name, None, f"市{i:02d}", f"9{i:04d}", w, s, e, n))
    for k in range(6):
        w = 148.1 + 0.1 * k
        features.append(feature("北海道", "根室振興局", f"村{k}", f"{1695 + k:05d}", w, 45.5, w + 0.05, 45.55))
    features.append(feature("北海道", "根室振興局", "村0", "01695", 147.1, 44.8, 147.15, 44.85))
    return {"type": "FeatureCollection", "features": features}


RERUN = (
    "タイル取得とパイプライン制御を起動する前に"
    " venv/bin/python3 scripts/preprocess_boundaries.py --rebuild を起動し、正常に終える"
)
BV_ACTION = f"ZIP を国土数値情報から入手し直して置き換える。{RERUN}"


def bv(first_line):
    return f"ERROR: {first_line}\n対処: {BV_ACTION}\n"


class LoadN03Test(BoundariesCase):
    def test_ut_preprocess_boundaries_009(self):  # trace: UT-preprocess_boundaries-009
        n03 = small_n03()
        zip_path = self.write_zip(os.path.join(self.tmp, "data"), n03)
        extracted = []
        orig = zipfile.ZipFile.extract

        def extract(zf, member, path=None, pwd=None):
            extracted.append(member)
            return orig(zf, member, path, pwd)

        extract_all = mock.Mock()
        with (
            mock.patch.object(zipfile.ZipFile, "extract", extract),
            mock.patch.object(zipfile.ZipFile, "extractall", extract_all),
        ):
            feats, out, _ = self.call_capturing(pb.load_n03_features, zip_path, "20250101")
        self.assertEqual(len(feats), 67)
        for position, (feat, raw) in enumerate(zip(feats, n03["features"], strict=True), start=1):
            props = raw["properties"]
            got = (feat.index, feat.n03_001, feat.n03_002, feat.n03_004, feat.n03_005, feat.n03_007)
            want = (position, props["N03_001"], props["N03_002"], props["N03_004"], props["N03_005"], props["N03_007"])
            self.assertEqual(got, want)
            self.assertEqual(feat.geom_type, "MultiPolygon")
            self.assertEqual(len(feat.polygons), 1)
        self.assertEqual(extracted, ["N03-20250101.geojson"])
        extract_all.assert_not_called()
        self.assert_tmp_empty()
        self.assertEqual(out, "")

    def test_ut_preprocess_boundaries_010(self):  # trace: UT-preprocess_boundaries-010
        member = "N03-20250101.geojson"

        def with_first_coord(text):
            doc = small_n03()
            doc["features"][0]["geometry"]["coordinates"][0][0][0][0] = "__X__"
            return json.dumps(doc, ensure_ascii=False).replace('"__X__"', text).encode("utf-8")

        def doc_with(change):
            doc = small_n03()
            change(doc)
            return doc

        def set_coords(doc):
            doc["features"][0]["geometry"]["coordinates"] = [[[1]]]

        def not_a_zip(data):
            path = os.path.join(data, "ref", "N03-20250101_GML.zip")
            os.makedirs(os.path.dirname(path))
            with open(path, "wb") as f:
                f.write(b"not a zip")
            return path

        def corrupted(data):
            path = self.write_zip(data, small_n03())
            with zipfile.ZipFile(path) as zf:
                info = zf.getinfo(member)
            with open(path, "r+b") as f:
                f.seek(info.header_offset + 26)
                name_len = int.from_bytes(f.read(2), "little")
                extra_len = int.from_bytes(f.read(2), "little")
                f.seek(info.header_offset + 30 + name_len + extra_len)
                f.write(b"\x00" * 16)
            return path

        def plain(body, **kw):
            return lambda data: self.write_zip(data, body, **kw)

        bom = b"\xef\xbb\xbf" + json.dumps(small_n03(), ensure_ascii=False).encode("utf-8")
        deep = b"[" * 100000 + b"]" * 100000
        no_member = f"N03 行政区域 ZIP の最上位に {member} が無い: "
        read_ng = "N03 の GeoJSON を読めない: {src}: "
        # (ラベル, ZIP を置く関数, 期待する 1 行目の前方一致（{zip} は ZIP のパス、{src} は読む項目）, 完全一致か)
        cases = [
            ("a", not_a_zip, "N03 行政区域 ZIP を読めない: {zip}: ", False),
            ("b", plain(small_n03(), member=""), no_member + "{zip}", True),
            ("c", plain(small_n03(), member="x/" + member), no_member + "{zip}", True),
            ("d", plain(b"\xff\xfe"), read_ng + "UTF-8 として読めない", True),
            ("e", plain(b"{"), read_ng, False),
            ("f", plain(with_first_coord("NaN")), read_ng + "NaN は JSON の数でない", True),
            ("g", plain(b"[]"), read_ng + "FeatureCollection でない", True),
            (
                "h",
                plain(b'{"type":"FeatureCollection","features":{}}'),
                read_ng + "features が配列でない",
                True,
            ),
            (
                "i",
                plain(b'{"type":"FeatureCollection","features":[1]}'),
                read_ng + "1 番目のフィーチャがオブジェクトでない",
                True,
            ),
            ("j", plain(doc_with(set_coords)), read_ng + "1 番目のフィーチャの幾何の座標を読めない: ", False),
            ("k", plain(bom), read_ng, False),
            ("l", plain(with_first_coord("Infinity")), read_ng + "Infinity は JSON の数でない", True),
            ("m", plain(with_first_coord("-Infinity")), read_ng + "-Infinity は JSON の数でない", True),
            ("n", plain(deep), read_ng + "入れ子が深すぎる", True),
            ("o", plain(small_n03()), read_ng + "Input/output error", True),
            ("p", corrupted, "N03 行政区域 ZIP を読めない: {zip}: ", False),
        ]
        for label, prepare, first, exact in cases:
            with self.subTest(label):
                data = self.fresh_data()
                zip_path = prepare(data)
                src = f"{zip_path} の {member}"
                expected = first.format(zip=zip_path, src=src)
                ctx = contextlib.nullcontext()
                if label == "o":
                    orig_open = pb._open_input

                    def fake_open(path, mode, _orig=orig_open, **kwargs):
                        if os.path.basename(path) == member:
                            raise OSError(errno.EIO, os.strerror(errno.EIO))
                        return _orig(path, mode, **kwargs)

                    ctx = mock.patch.object(pb, "_open_input", fake_open)
                with ctx:
                    code, out, stderr = self.call_stopping(pb.load_n03_features, zip_path, "20250101")
                self.assertEqual(code, 1)
                self.assertEqual(out, "")
                lines = stderr.split("\n")
                self.assertEqual(len(lines), 3)
                self.assertEqual(lines[2], "")
                self.assertTrue(lines[0].startswith("ERROR: "))
                self.assertEqual(lines[1], f"対処: {BV_ACTION}")
                got = lines[0][len("ERROR: "):]
                if exact:
                    self.assertEqual(got, expected)
                else:
                    self.assertTrue(got.startswith(expected), got)
                    self.assertGreater(len(got), len(expected))
                self.assert_tmp_empty()

    def test_ut_preprocess_boundaries_035(self):  # trace: UT-preprocess_boundaries-035
        zip_path = self.write_zip(os.path.join(self.tmp, "data"), small_n03())
        action = f"ディスクの空きと一時ディレクトリ（環境変数 TMPDIR）の権限を確かめる。{RERUN}"
        full = OSError(errno.ENOSPC, os.strerror(errno.ENOSPC))
        with self.subTest("a"):
            with mock.patch.object(pb.tempfile, "TemporaryDirectory", side_effect=full):
                code, out, stderr = self.call_stopping(pb.load_n03_features, zip_path, "20250101")
            first = (
                "N03 の GeoJSON を作業用のディレクトリに展開できない: "
                f"{tempfile.gettempdir()}: No space left on device"
            )
            self.assertEqual((code, out, stderr), (1, "", err(first, action)))
            self.assert_tmp_empty()
        with self.subTest("b"):
            with mock.patch.object(zipfile.ZipFile, "extract", side_effect=full):
                code, out, stderr = self.call_stopping(pb.load_n03_features, zip_path, "20250101")
            self.assertEqual((code, out), (1, ""))
            lines = stderr.split("\n")
            prefix = "ERROR: N03 の GeoJSON を作業用のディレクトリに展開できない: "
            self.assertTrue(lines[0].startswith(prefix + os.path.join(self.tmp, "t", "findsummits-n03-")), lines[0])
            self.assertTrue(lines[0].endswith(": No space left on device"), lines[0])
            self.assertEqual(lines[1], f"対処: {action}")
            self.assert_tmp_empty()



ACTION_ZIP_OK = f"N03 行政区域 ZIP が正しいかを確かめる（入手し直して置き換える）。{RERUN}"
ACTION_TABLE = (
    "N03 行政区域 ZIP が正しいかを確かめる。正しければ、都道府県か振興局の再編か改称なので、"
    f"preprocess_boundaries の地域の対応表を直す（開発者に知らせる）。{RERUN}"
)
ACTION_NT = (
    "N03 行政区域 ZIP が正しいかを確かめる。正しければ、行政区域コードの変更なので、"
    f"preprocess_boundaries の北方領土 6 村のコードを直す（開発者に知らせる）。{RERUN}"
)
MORE = "ほか 1 件"


class ValidateTest(BoundariesCase):
    """validate_n03 のケース。"""

    def source(self):
        return os.path.join(self.tmp, "data", "ref", "N03-20250101_GML.zip") + " の N03-20250101.geojson"

    def validate_stop(self, change):
        """小さな N03 に change を当てて読み（止まらないこと）、validate_n03 が止まる結果を返す。"""
        doc = small_n03()
        change(doc["features"])
        feats, _, _ = self.call_capturing(self.load_small, doc)
        return self.call_stopping(pb.validate_n03, feats)

    def region_index(self, name):
        return [row[0] for row in HLD_REGIONS].index(name)

    def test_ut_preprocess_boundaries_012(self):  # trace: UT-preprocess_boundaries-012
        def prop(key, value):
            def go(f):
                f[2]["properties"][key] = value

            return go

        def drop_key(f):
            del f[2]["properties"]["N03_007"]

        def geometry(value):
            def go(f):
                f[2]["geometry"] = value

            return go

        def two(f):
            f[1]["properties"]["N03_007"] = None
            f[2]["geometry"] = None

        def no_type(f):
            del f[2]["geometry"]["type"]

        cases = [
            ("a", prop("N03_001", None), 3, "N03_001 が空でない文字列でない"),
            ("b", prop("N03_004", ""), 3, "N03_004 が空でない文字列でない"),
            ("c", drop_key, 3, "N03_007 が空でない文字列でない"),
            ("d", prop("N03_002", 1), 3, "N03_002 が文字列でも null でもない"),
            ("e", prop("N03_005", []), 3, "N03_005 が文字列でも null でもない"),
            ("f", geometry(None), 3, "幾何が無い"),
            ("g", geometry({"type": "Point", "coordinates": [0, 0]}), 3, '幾何の種類が "Point"'),
            ("h", two, 2, "N03_007 が空でない文字列でない"),
            ("i", no_type, 3, "幾何が無い"),
        ]
        for label, change, index, detail in cases:
            with self.subTest(label):
                self.fresh_data()
                code, out, stderr = self.validate_stop(change)
                expected = err(
                    "N03 の GeoJSON に属性か幾何の欠けたフィーチャがある: "
                    f"{self.source()} の {index} 番目のフィーチャ（{detail}）",
                    ACTION_ZIP_OK,
                )
                self.assertEqual((code, out, stderr), (1, "", expected))

    def test_ut_preprocess_boundaries_013(self):  # trace: UT-preprocess_boundaries-013
        aichi = self.region_index("愛知県")
        ishikari = self.region_index("石狩振興局")

        def rename(index, key, value):
            def go(f):
                f[index]["properties"][key] = value

            return go

        def eleven(f):
            for i in range(11):
                f[i]["properties"]["N03_001"] = "県" + "ABCDEFGHIJK"[i]

        def dup(f):
            for i, name in enumerate(("県B", "県A", "県B")):
                f[i]["properties"]["N03_001"] = name

        cases = [
            ("a", rename(aichi, "N03_001", "テスト県"), "テスト県"),
            ("b", rename(ishikari, "N03_002", "石狩支庁"), "北海道/石狩支庁"),
            ("c", rename(ishikari, "N03_002", "東京都"), "北海道/東京都"),
            ("d", rename(aichi, "N03_001", "石狩振興局"), "石狩振興局"),
            ("e", eleven, "・".join("県" + c for c in "ABCDEFGHIJ") + " " + MORE),
            ("f", dup, "県A・県B"),
        ]
        for label, change, names in cases:
            with self.subTest(label):
                self.fresh_data()
                code, out, stderr = self.validate_stop(change)
                expected = err(
                    f"N03 の都道府県名か振興局名が地域の対応表に無い: {names}（{self.source()}）", ACTION_TABLE
                )
                self.assertEqual((code, out, stderr), (1, "", expected))

    def test_ut_preprocess_boundaries_014(self):  # trace: UT-preprocess_boundaries-014
        def add_nt(key, value):
            def go(f):
                copy = json.loads(json.dumps(f[61]))  # 01696 のフィーチャ
                copy["properties"][key] = value
                f.append(copy)

            return go

        def eleven_copies(f):
            originals = [json.loads(json.dumps(f[i])) for i in range(11)]
            for orig in reversed(originals):
                orig["properties"]["N03_004"] = "村9"
                f.append(orig)

        cases = [
            ("a", add_nt("N03_004", "村9"), "01696"),
            ("b", add_nt("N03_005", ""), "01696"),
            ("c", add_nt("N03_001", "青森県"), "01696"),
            ("d", eleven_copies, "・".join(f"9{i:04d}" for i in range(10)) + " " + MORE),
        ]
        for label, change, codes in cases:
            with self.subTest(label):
                self.fresh_data()
                code, out, stderr = self.validate_stop(change)
                expected = err(
                    f"同じ行政区域コードで都道府県名か市区町村名が食い違う: {codes}（{self.source()}）", ACTION_ZIP_OK
                )
                self.assertEqual((code, out, stderr), (1, "", expected))

    def test_ut_preprocess_boundaries_015(self):  # trace: UT-preprocess_boundaries-015
        aichi = self.region_index("愛知県")
        tokachi = self.region_index("十勝総合振興局")
        nt_1698 = 60 + 3

        def remove(*indexes):
            def go(f):
                for i in sorted(indexes, reverse=True):
                    del f[i]

            return go

        def geometry(index, value):
            def go(f):
                f[index]["geometry"] = value

            return go

        empty_multi = {"type": "MultiPolygon", "coordinates": []}
        empty_poly = {"type": "Polygon", "coordinates": []}
        bv7 = "ポリゴンが 1 つも無い地域がある: {}（{}）"
        bv8 = "北方領土 6 村のポリゴンが N03 に無い: {}（{}）"
        cases = [
            ("a", remove(aichi), bv7, "愛知県", ACTION_TABLE),
            ("b", remove(aichi, tokachi), bv7, "愛知県・十勝総合振興局", ACTION_TABLE),
            ("c", geometry(aichi, empty_multi), bv7, "愛知県", ACTION_TABLE),
            ("d", remove(nt_1698), bv8, "01698", ACTION_NT),
            ("e", remove(nt_1698, aichi), bv7, "愛知県", ACTION_TABLE),
            ("f", geometry(aichi, empty_poly), bv7, "愛知県", ACTION_TABLE),
            ("g", geometry(nt_1698, empty_poly), bv8, "01698", ACTION_NT),
        ]
        for label, change, template, names, action in cases:
            with self.subTest(label):
                self.fresh_data()
                code, out, stderr = self.validate_stop(change)
                expected = err(template.format(names, self.source()), action)
                self.assertEqual((code, out, stderr), (1, "", expected))



NT_CODES = ("01695", "01696", "01697", "01698", "01699", "01700")


class BuildTest(BoundariesCase):
    """build_regions・build_municipalities・split_nt_polygons のケース。"""

    def feature_index(self, name):
        return [row[0] for row in HLD_REGIONS].index(name)

    def load(self, doc):
        feats, _, _ = self.call_capturing(self.load_small, doc)
        return feats

    def source(self):
        return os.path.join(self.tmp, "data", "ref", "N03-20250101_GML.zip") + " の N03-20250101.geojson"

    def test_ut_preprocess_boundaries_016(self):  # trace: UT-preprocess_boundaries-016
        doc = small_n03()
        aichi = doc["features"][self.feature_index("愛知県")]
        extra = json.loads(json.dumps(aichi))
        extra["properties"].update({"N03_001": "愛知県", "N03_004": "市60", "N03_007": "90060"})
        w, s, e, n = 120.1, 25.0, 120.15, 25.1
        extra["geometry"]["coordinates"] = [[[[w, s], [e, s], [e, n], [w, n], [w, s]]]]
        doc["features"].append(extra)
        miyagi = doc["features"][self.feature_index("宮城県")]
        ring = miyagi["geometry"]["coordinates"][0][0]
        (mw, ms), (me, mn) = ring[0], ring[2]
        cx, cy = (mw + me) / 2, (ms + mn) / 2
        outer = [[mw, ms], [mw, mn], [me, mn], [me, ms], [mw, ms]]  # 時計回り
        d = 0.01
        hole = [[cx - d, cy - d], [cx + d, cy - d], [cx + d, cy + d], [cx - d, cy + d], [cx - d, cy - d]]  # 反時計回り
        miyagi["geometry"]["coordinates"] = [[outer, hole]]
        feats = self.load(doc)
        result = pb.build_regions(feats)
        self.assertEqual(len(result), 60)
        got = [tuple(f["properties"].values()) for f in result]
        want = [(a, c, name) for name, a, c in sorted(HLD_REGIONS, key=lambda r: (r[1], r[2]))]
        self.assertEqual(got, want)
        self.assertEqual(got[0][:2], ("JA", "AC"))
        self.assertEqual(got[-1][:2], ("JA8", "TC"))
        for f in result:
            self.assertEqual(list(f), ["type", "properties", "geometry"])
            self.assertEqual(f["type"], "Feature")
            self.assertEqual(list(f["properties"]), ["assoc", "area_code", "region_name"])
        by_name = {f["properties"]["region_name"]: f for f in result}
        nemuro = by_name["根室振興局"]["geometry"]
        self.assertEqual(nemuro["type"], "MultiPolygon")
        self.assertEqual(len(nemuro["coordinates"]), 8)
        aichi_geom = by_name["愛知県"]["geometry"]
        self.assertEqual(aichi_geom["type"], "Polygon")
        expected = shapely.union_all([shapely.box(120.0, 25.0, 120.1, 25.1), shapely.box(w, s, e, n)])
        self.assertTrue(shapely.geometry.shape(aichi_geom).equals(expected))
        self.assertTrue(shapely.LinearRing(aichi_geom["coordinates"][0]).is_ccw)
        miyagi_geom = by_name["宮城県"]["geometry"]
        self.assertEqual(miyagi_geom["type"], "Polygon")
        self.assertEqual(len(miyagi_geom["coordinates"]), 2)
        self.assertTrue(shapely.LinearRing(miyagi_geom["coordinates"][0]).is_ccw)
        self.assertFalse(shapely.LinearRing(miyagi_geom["coordinates"][1]).is_ccw)

    def municipality_codes(self, skip=()):
        return [c for c in (*NT_CODES, *(f"9{i:04d}" for i in range(60))) if c not in skip]

    def test_ut_preprocess_boundaries_017(self):  # trace: UT-preprocess_boundaries-017
        doc = small_n03()
        doc["features"][0]["properties"].update({"N03_004": "札幌市", "N03_005": "中央区"})
        doc["features"][1]["properties"]["N03_005"] = ""
        ring = doc["features"][2]["geometry"]["coordinates"][0][0]
        (w, s), (e, n) = ring[0], ring[2]
        cw = [[w, s], [w, n], [e, n], [e, s], [w, s]]
        doc["features"][2]["geometry"]["coordinates"] = [[cw]]
        result = pb.build_municipalities(self.load(doc))
        codes = [f["properties"]["code"] for f in result]
        self.assertEqual(len(result), 66)
        self.assertEqual(codes, self.municipality_codes())
        self.assertEqual((codes[0], codes[-1]), ("01695", "90059"))
        by_code = {f["properties"]["code"]: f for f in result}
        self.assertEqual(len(by_code["01695"]["geometry"]["coordinates"]), 2)
        for f in result:
            self.assertEqual(f["geometry"]["type"], "MultiPolygon")
            self.assertEqual(list(f), ["type", "properties", "geometry"])
            self.assertEqual(list(f["properties"]), ["prefecture", "municipality", "code"])
        self.assertEqual(by_code["90000"]["properties"]["municipality"], "札幌市中央区")
        self.assertEqual(by_code["90001"]["properties"]["municipality"], "市01")
        coords = json.loads(json.dumps(by_code["90002"]["geometry"]["coordinates"]))
        self.assertEqual(coords, [[cw]])

    def test_ut_preprocess_boundaries_019(self):  # trace: UT-preprocess_boundaries-019
        nt, other = pb.split_nt_polygons(self.load(small_n03()))
        self.assertEqual((len(nt), len(other)), (7, 60))

    def test_ut_preprocess_boundaries_033(self):  # trace: UT-preprocess_boundaries-033
        doc = small_n03()
        doc["features"][5]["geometry"] = {"type": "Polygon", "coordinates": []}
        result = pb.build_municipalities(self.load(doc))
        codes = [f["properties"]["code"] for f in result]
        self.assertEqual(len(result), 65)
        self.assertNotIn("90005", codes)
        self.assertEqual(codes, self.municipality_codes(skip=("90005",)))

    def test_ut_preprocess_boundaries_036(self):  # trace: UT-preprocess_boundaries-036
        feats = self.load(small_n03())
        nt, other = pb.split_nt_polygons(feats)
        action = f"このメッセージを写して開発者に知らせる（N03 のポリゴンが不正な形かもしれない）。{RERUN}"
        geos = shapely.errors.GEOSException("x")
        cases = [
            (
                "a",
                "union_all",
                mock.Mock(side_effect=geos),
                pb.build_regions,
                (feats,),
                "地域 愛知県 を合わせる（dissolve）: x",
            ),
            (
                "b",
                "union_all",
                mock.Mock(return_value=shapely.GeometryCollection()),
                pb.build_regions,
                (feats,),
                "地域 愛知県 を合わせる（dissolve）: 合わせた結果が面でない: GeometryCollection",
            ),
            (
                "c",
                "relate_pattern",
                mock.Mock(side_effect=geos),
                pb.list_excluded_tiles,
                (nt,),
                "除外タイルを求める: x",
            ),
            (
                "d",
                "relate_pattern",
                mock.Mock(side_effect=geos),
                pb.list_excluded_meshes,
                ({"6848"}, nt, other),
                "除外メッシュを求める: x",
            ),
        ]
        for label, target, fake, fn, args, middle in cases:
            with self.subTest(label), mock.patch.object(pb.shapely, target, fake):
                code, out, stderr = self.call_stopping(fn, *args)
                self.assertEqual((code, out), (1, ""))
                lines = stderr.split("\n")
                self.assertTrue(lines[0].startswith(f"ERROR: ポリゴンの計算ができない: {middle}（"), lines[0])
                self.assertTrue(lines[0].endswith(f"（{self.source()}）"), lines[0])
                self.assertEqual(lines[1], f"対処: {action}")



class ExcludedTest(BoundariesCase):
    """list_excluded_tiles・list_excluded_meshes のケース。"""

    def test_ut_preprocess_boundaries_021(self):  # trace: UT-preprocess_boundaries-021
        n0, w0 = pb.tile_to_latlon(29127, 12867, 15)
        s0, e0 = pb.tile_to_latlon(29128, 12868, 15)
        dw, dn = e0 - w0, n0 - s0
        whole = shapely.box(w0, s0, e0, n0)
        small = shapely.box(w0 + dw * 0.25, s0 + dn * 0.25, w0 + dw * 0.75, s0 + dn * 0.75)
        wide = shapely.box(w0 + dw * 0.5, s0 + dn * 0.25, e0 + dw * 0.5, s0 + dn * 0.75)
        one = [(29127, 12867)]
        orig = pb.common.latlon_to_tile

        def shifted(lat, lon, z):
            x, y = orig(lat, lon, z)
            return x + 1, y + 1

        cases = [
            ("a", [whole], one, None),
            ("b", [small], one, None),
            ("c", [wide], [(29127, 12867), (29128, 12867)], None),
            ("d", [whole, small], one, None),
            ("e", [whole], one, shifted),
        ]
        for label, polygons, expected, patch in cases:
            with self.subTest(label):
                ctx = mock.patch.object(pb.common, "latlon_to_tile", patch) if patch else contextlib.nullcontext()
                with ctx:
                    self.assertEqual(pb.list_excluded_tiles(polygons), expected)

    def test_ut_preprocess_boundaries_022(self):  # trace: UT-preprocess_boundaries-022
        nt = shapely.box(148.1, 45.5, 148.15, 45.55)
        cases = [
            ("a", {"6848", "6747", "3720"}, [nt], [shapely.box(147.5, 44.8, 147.6, 44.9)], ["6848"]),
            ("b", {"6848"}, [nt], [shapely.box(148.5, 45.5, 148.6, 45.6)], []),
            ("c", {"6848", "6849"}, [shapely.box(148.9, 45.5, 149.0, 45.6)], [], ["6848"]),
            ("d", {"6848"}, [nt], [shapely.box(147.9, 45.5, 148.0, 45.6)], ["6848"]),
        ]
        for label, japan, nt_polygons, others, expected in cases:
            with self.subTest(label):
                self.assertEqual(pb.list_excluded_meshes(japan, nt_polygons, others), expected)



EMPTY_COLLECTION = '{"type":"FeatureCollection","features":[]}\n'


def bf4(path, reason):
    return err(
        f"出力を置き換えられない: {path}: {reason}",
        f"{path} とそのディレクトリの権限を確かめる（版の記録を消した後なら、次の起動で作り直す）。{RERUN}",
    )


class OutputTest(BoundariesCase):
    """write_temp_outputs・replace_outputs のケース。"""

    def read(self, path):
        with open(path, "rb") as f:
            return f.read()

    def write(self, path, data):
        os.makedirs(os.path.dirname(path), exist_ok=True)
        with open(path, "wb") as f:
            f.write(data)

    def tmp_paths(self, directory):
        return [os.path.join(directory, name + ".tmp") for name in OUTPUT_NAMES]

    def test_ut_preprocess_boundaries_018(self):  # trace: UT-preprocess_boundaries-018
        results = {}
        for label in ("a", "b"):
            doc = small_n03()
            if label == "b":
                doc["features"].reverse()
            data = os.path.join(self.tmp, label)
            zip_path = self.write_zip(data, doc)
            feats, _, _ = self.call_capturing(pb.load_n03_features, zip_path, "20250101")
            nt, other = pb.split_nt_polygons(feats)
            regions = pb.build_regions(feats)
            municipalities = pb.build_municipalities(feats)
            tiles = pb.list_excluded_tiles(nt)
            meshes = pb.list_excluded_meshes({"3720", "6747", "6848"}, nt, other)
            paths = pb.write_temp_outputs(regions, municipalities, tiles, meshes, os.path.join(data, "boundaries"))
            results[label] = [self.read(p) for p in paths]
        for position, name in enumerate(OUTPUT_NAMES):
            with self.subTest(name):
                self.assertEqual(results["a"][position], results["b"][position])

    def test_ut_preprocess_boundaries_023(self):  # trace: UT-preprocess_boundaries-023
        b = os.path.join(self.tmp, "b")
        with self.subTest("a"):
            paths = pb.write_temp_outputs([], [], [(1, 2), (3, 4)], ["6848"], b)
            self.assertEqual(paths, self.tmp_paths(b))
            self.assertTrue(os.path.isdir(b))
            got = [self.read(p) for p in paths]
            want = [EMPTY_COLLECTION.encode(), EMPTY_COLLECTION.encode(), b"1 2\n3 4\n", b"6848\n"]
            self.assertEqual(got, want)
        shutil.rmtree(b)
        os.mkdir(b)
        self.write(os.path.join(b, "nt_excluded_meshes.txt.tmp"), b"old")
        tokyo = {
            "type": "Feature",
            "properties": {"assoc": "JA", "area_code": "TK", "region_name": "東京都"},
            "geometry": shapely.geometry.mapping(shapely.box(0, 0, 1, 1)),
        }
        with self.subTest("b"):
            paths = pb.write_temp_outputs([tokyo], [], [], [], b)
            want = (
                '{"type":"FeatureCollection","features":[{"type":"Feature","properties":'
                '{"assoc":"JA","area_code":"TK","region_name":"東京都"},"geometry":{"type":"Polygon",'
                '"coordinates":[[[1.0,0.0],[1.0,1.0],[0.0,1.0],[0.0,0.0],[1.0,0.0]]]}}]}\n'
            )
            self.assertEqual(self.read(paths[0]), want.encode("utf-8"))
            self.assertEqual(self.read(paths[3]), b"")
        shutil.rmtree(b)
        os.mkdir(b)
        for name in OUTPUT_NAMES:
            self.write(os.path.join(b, name), b"old")
        self.write(os.path.join(b, "n03_version.txt"), b"20240101\n")
        record = os.path.join(self.tmp, "data", "tiles", "fetch_complete.txt")
        self.write(record, b"6848\n")
        before = {p: self.read(p) for p in [os.path.join(b, n) for n in OUTPUT_NAMES] + [record]}
        before[os.path.join(b, "n03_version.txt")] = b"20240101\n"
        with self.subTest("c"):
            paths = pb.write_temp_outputs([], [], [], [], b)
            self.assertEqual(paths, self.tmp_paths(b))
            self.assertTrue(all(os.path.isfile(p) for p in paths))
            for path, content in before.items():
                self.assertEqual(self.read(path), content)

    def test_ut_preprocess_boundaries_024(self):  # trace: UT-preprocess_boundaries-024
        b = os.path.join(self.tmp, "b")
        action = f"ディスクの空きと {b} の権限を確かめる（前の出力は残っている）。{RERUN}"
        self.write(b, b"x")  # (a) b を通常のファイルにする
        with self.subTest("a"):
            code, out, stderr = self.call_stopping(pb.write_temp_outputs, [], [], [], [], b)
            lines = stderr.split("\n")
            self.assertEqual((code, out), (1, ""))
            self.assertTrue(lines[0].startswith(f"ERROR: 出力を一時ファイルに書けない: {b}: "), lines[0])
            self.assertGreater(len(lines[0]), len(f"ERROR: 出力を一時ファイルに書けない: {b}: "))
            self.assertEqual(lines[1], f"対処: {action}")
        os.remove(b)
        os.makedirs(os.path.join(b, "nt_excluded_tiles.txt.tmp"))
        with self.subTest("b"):
            bad = os.path.join(b, "nt_excluded_tiles.txt.tmp")
            code, out, stderr = self.call_stopping(pb.write_temp_outputs, [], [], [], [], b)
            lines = stderr.split("\n")
            self.assertEqual((code, out), (1, ""))
            self.assertTrue(lines[0].startswith(f"ERROR: 出力を一時ファイルに書けない: {bad}: "), lines[0])
            self.assertEqual(lines[1], f"対処: {action}")
            self.assertFalse(os.path.exists(os.path.join(b, "regions.geojson.tmp")))
            self.assertFalse(os.path.exists(os.path.join(b, "municipalities.geojson.tmp")))

    # --- replace_outputs（025・026） ---

    def prepare_replace(self, with_records=True):
        """4 つの出力（old）・版の記録・取得完了の記録を置き、4 つの一時ファイルを書き終える。"""
        data = os.path.join(self.tmp, "data")
        if os.path.lexists(data):
            shutil.rmtree(data)
        b = os.path.join(data, "boundaries")
        os.makedirs(b)
        self.record = os.path.join(data, "tiles", "fetch_complete.txt")
        self.version = os.path.join(b, "n03_version.txt")
        if with_records:
            for name in OUTPUT_NAMES:
                self.write(os.path.join(b, name), b"old")
            self.write(self.version, b"20240101\n")
            self.write(self.record, b"6848\n")
        temps = pb.write_temp_outputs([], [], [], [], b)
        return data, b, temps

    def outputs_are_new(self, b):
        want = [EMPTY_COLLECTION.encode(), EMPTY_COLLECTION.encode(), b"", b""]
        self.assertEqual([self.read(os.path.join(b, n)) for n in OUTPUT_NAMES], want)

    def tmp_files(self, b):
        return sorted(n for n in os.listdir(b) if n.endswith(".tmp"))

    def test_ut_preprocess_boundaries_025(self):  # trace: UT-preprocess_boundaries-025
        data, b, temps = self.prepare_replace()
        calls = []
        real_remove, real_replace = os.remove, os.replace

        def remove(path, *a, **k):
            calls.append(("remove", path))
            return real_remove(path, *a, **k)

        def replace(src, dst, *a, **k):
            calls.append(("replace", src, dst))
            return real_replace(src, dst, *a, **k)

        with mock.patch.object(pb.os, "remove", remove), mock.patch.object(pb.os, "replace", replace):
            pb.replace_outputs(temps, data, "20250101")
        want = [("remove", self.version), ("remove", self.record)]
        want += [("replace", os.path.join(b, n + ".tmp"), os.path.join(b, n)) for n in OUTPUT_NAMES]
        want.append(("replace", self.version + ".tmp", self.version))
        self.assertEqual(calls, want)
        self.assertEqual(self.read(self.version), b"20250101\n")
        self.assertFalse(os.path.exists(self.record))
        self.outputs_are_new(b)
        self.assertEqual(self.tmp_files(b), [])

    def test_ut_preprocess_boundaries_026(self):  # trace: UT-preprocess_boundaries-026
        eacces = OSError(errno.EACCES, os.strerror(errno.EACCES))
        real_replace, real_remove = os.replace, os.remove
        with self.subTest("a"):
            data, b, temps = self.prepare_replace(with_records=False)
            pb.replace_outputs(temps, data, "20250101")
            self.assertEqual(self.read(self.version), b"20250101\n")
        with self.subTest("b"):
            data, b, temps = self.prepare_replace()
            count = []

            def third_fails(src, dst, *a, **k):
                count.append(dst)
                if len(count) == 3:
                    raise eacces
                return real_replace(src, dst, *a, **k)

            with mock.patch.object(pb.os, "replace", third_fails):
                code, out, stderr = self.call_stopping(pb.replace_outputs, temps, data, "20250101")
            dest = os.path.join(b, "nt_excluded_tiles.txt")
            self.assertEqual((code, out, stderr), (1, "", bf4(dest, "Permission denied")))
            self.assertFalse(os.path.exists(self.version))
            self.assertFalse(os.path.exists(self.record))
        with self.subTest("c"):
            data, b, temps = self.prepare_replace()
            eio = OSError(errno.EIO, os.strerror(errno.EIO))
            with mock.patch.object(pb.os, "fsync", side_effect=eio):
                code, out, stderr = self.call_stopping(pb.replace_outputs, temps, data, "20250101")
            self.assertEqual((code, out, stderr), (1, "", bf4(self.version + ".tmp", "Input/output error")))
            self.assertFalse(os.path.exists(self.version + ".tmp"))
            self.assertFalse(os.path.exists(self.version))
            self.assertFalse(os.path.exists(self.record))
            self.outputs_are_new(b)
        with self.subTest("d"):
            data, b, temps = self.prepare_replace()
            first = []

            def first_fails(path, *a, **k):
                first.append(path)
                if len(first) == 1:
                    raise eacces
                return real_remove(path, *a, **k)

            with mock.patch.object(pb.os, "remove", first_fails):
                code, out, stderr = self.call_stopping(pb.replace_outputs, temps, data, "20250101")
            self.assertEqual((code, out, stderr), (1, "", bf4(self.version, "Permission denied")))
            self.assertEqual(self.read(self.version), b"20240101\n")
            self.assertEqual(self.read(self.record), b"6848\n")
            self.assertEqual([self.read(os.path.join(b, n)) for n in OUTPUT_NAMES], [b"old"] * 4)
            self.assertEqual(self.tmp_files(b), sorted(n + ".tmp" for n in OUTPUT_NAMES))
        with self.subTest("e"):
            data, b, temps = self.prepare_replace()

            def version_fails(src, dst, *a, **k):
                if dst.endswith("n03_version.txt"):
                    raise eacces
                return real_replace(src, dst, *a, **k)

            with mock.patch.object(pb.os, "replace", version_fails):
                code, out, stderr = self.call_stopping(pb.replace_outputs, temps, data, "20250101")
            self.assertEqual((code, out, stderr), (1, "", bf4(self.version, "Permission denied")))
            self.assertEqual(self.read(self.version + ".tmp"), b"20250101\n")
            self.assertFalse(os.path.exists(self.version))
            self.assertFalse(os.path.exists(self.record))
            self.outputs_are_new(b)



HELP_TEXT = (
    "使い方: venv/bin/python3 scripts/preprocess_boundaries.py [--config <パス>] [--rebuild]\n"
    "       venv/bin/python3 scripts/preprocess_boundaries.py --help\n"
    "\n"
    "N03 行政区域 ZIP から、地域と市区町村の GeoJSON、北方領土除外タイルリスト、"
    "北方領土除外メッシュリストを作る。出力と版の記録がそろっていれば作り直さない。\n"
    "\n"
    "  --config <パス>  設定ファイル（省くとソースツリーの params/config.ini）\n"
    "  --rebuild        出力と版の記録がそろっていても作り直す\n"
    "  --help           この使い方を出して終わる\n"
)
STAMP = re.compile(r"^\d{4}-\d{2}-\d{2}T\d{2}:\d{2}:\d{2}[+-]\d{2}:\d{2} ")
L3_ZERO = re.compile(
    r"^終了: 終了コード 0、終了時刻 \d{4}-\d{2}-\d{2}T\d{2}:\d{2}:\d{2}[+-]\d{2}:\d{2}、所要時間 \d+\.\d{3} 秒$"
)
L3_TERM = re.compile(
    r"^終了: 終了コード 143（SIGTERM を受けて止まった）、終了時刻 "
    r"\d{4}-\d{2}-\d{2}T\d{2}:\d{2}:\d{2}[+-]\d{2}:\d{2}、所要時間 \d+\.\d{3} 秒$"
)
BL5_NONE = "結果の要約: 途中で止まった。終えた分: なし"


class MainTest(BoundariesCase):
    """main のケース（子のプロセス）。"""

    def make_tree(self):
        """UT 3.1 の「子のプロセス」の準備。(<tmp>, <tmp>/src/scripts/preprocess_boundaries.py) を返す。"""
        tmp = self.tmp
        scripts = os.path.join(tmp, "src", "scripts")
        os.makedirs(scripts)
        for name in ("preprocess_boundaries.py", "common.py"):
            shutil.copy(ROOT / "scripts" / name, scripts)
        os.makedirs(os.path.join(tmp, "src", "params"))
        with open(os.path.join(tmp, "src", "params", "mesh_list_japan.txt"), "w", encoding="utf-8") as f:
            f.write("3720\n6747\n6848\n")
        with open(os.path.join(tmp, "c.ini"), "w", encoding="utf-8") as f:
            f.write(f"[paths]\ndata_dir = {tmp}/data\nlog_dir = {tmp}/logs\n")
        self.zip_path = self.write_zip(os.path.join(tmp, "data"), small_n03())
        os.mkdir(os.path.join(tmp, "work"))
        return tmp, os.path.join(scripts, "preprocess_boundaries.py")

    def reset_tmp(self):
        """<tmp> の下を、作業用の <tmp>/t だけ残して空にする（入力ごとに作り直す）。"""
        for entry in os.listdir(self.tmp):
            if entry != "t":
                path = os.path.join(self.tmp, entry)
                if os.path.isdir(path):
                    shutil.rmtree(path)
                else:
                    os.remove(path)

    def spawn(self, argv):
        """子のプロセスを cwd=<tmp>/work、TMPDIR=<tmp>/t で起こす。(Popen, 期限) を返す。"""
        deadline = time.monotonic() + CHILD_LIMIT
        proc = subprocess.Popen(
            argv,
            cwd=os.path.join(self.tmp, "work"),
            env={**os.environ, "TMPDIR": os.path.join(self.tmp, "t")},
            stdin=subprocess.DEVNULL,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            process_group=0,
        )
        self.addCleanup(self._reap, proc)
        return proc, deadline

    def run_script(self, args=("--config", "../c.ini")):
        script = os.path.join(self.tmp, "src", "scripts", "preprocess_boundaries.py")
        return self.collect_child(*self.spawn([sys.executable, script, *args]))

    def run_program(self, program):
        return self.collect_child(*self.spawn([sys.executable, "-c", program]))

    def read(self, path):
        with open(path, "rb") as f:
            return f.read()

    def boundaries(self, name=""):
        return os.path.join(self.tmp, "data", "boundaries", name)

    def log_names(self, log_dir=None):
        log_dir = log_dir or os.path.join(self.tmp, "logs")
        return set(os.listdir(log_dir)) if os.path.isdir(log_dir) else set()

    def new_log_lines(self, before):
        log_dir = os.path.join(self.tmp, "logs")
        new = self.log_names(log_dir) - before
        self.assertEqual(len(new), 1, new)
        with open(os.path.join(log_dir, new.pop()), encoding="utf-8") as f:
            lines = f.read().split("\n")
        self.assertEqual(lines[-1], "")
        stripped = []
        for line in lines[:-1]:
            self.assertRegex(line, STAMP)
            stripped.append(STAMP.sub("", line, count=1))
        return stripped

    def head_lines(self, args="--config ../c.ini"):
        """L1・L2 の 4 行。"""
        return [
            f"開始: preprocess_boundaries {args}",
            f"設定ファイル: {self.tmp}/c.ini",
            f"設定: [paths] data_dir = {self.tmp}/data（ファイル）",
            f"設定: [paths] log_dir = {self.tmp}/logs（ファイル）",
        ]

    def zip_bl1(self, zip_path):
        date = os.path.basename(zip_path)[4:12]
        return f"N03 行政区域 ZIP: {zip_path}（版 {date}、{os.path.getsize(zip_path)} バイト）"

    def tile_lines(self):
        text = self.read(self.boundaries("nt_excluded_tiles.txt")).decode("utf-8")
        return text.split("\n")[:-1]

    def build_first(self):
        """027 と同じ起動（取得完了の記録を置いて、初めて作る）。終了コード 0 を確かめる。"""
        self.make_tree()
        self.put_record()
        r = self.run_script()
        self.assertEqual(r.returncode, 0, r.stderr.decode())

    def put_record(self):
        record = os.path.join(self.tmp, "data", "tiles", "fetch_complete.txt")
        os.makedirs(os.path.dirname(record), exist_ok=True)
        with open(record, "wb") as f:
            f.write(b"6848\n")
        return record

    def outputs_state(self):
        state = {}
        for name in (*OUTPUT_NAMES, "n03_version.txt"):
            path = self.boundaries(name)
            state[name] = (self.read(path), os.stat(path).st_mtime_ns)
        return state

    def test_ut_preprocess_boundaries_003(self):  # trace: UT-preprocess_boundaries-003
        self.make_tree()
        for label, args in (("a", ["--rebuild", "--help", "--foo"]), ("c", ["--config", "", "--help"])):
            with self.subTest(label):
                r = self.run_script(args)
                self.assertEqual((r.returncode, r.stdout.decode(), r.stderr), (0, HELP_TEXT, b""))
                self.assertFalse(os.path.exists(os.path.join(self.tmp, "data", "findsummits.lock")))
                self.assertFalse(os.path.exists(os.path.join(self.tmp, "logs")))
        with self.subTest("b"):
            r = self.run_script(["--foo", "--help"])
            expected = err(
                "preprocess_boundaries の知らない引数: --foo",
                f"使える引数は --config・--rebuild・--help（{HELP_CMD} で使い方を出す）",
            )
            self.assertEqual((r.returncode, r.stdout, r.stderr.decode()), (2, b"", expected))

    def test_ut_preprocess_boundaries_011(self):  # trace: UT-preprocess_boundaries-011
        self.make_tree()
        program = (
            "import json, os, signal, sys\n"
            f"sys.path.insert(0, {os.path.join(self.tmp, 'src', 'scripts')!r})\n"
            "import preprocess_boundaries\n"
            "orig = json.load\n"
            "def fake(*a, **k):\n"
            "    os.kill(os.getpid(), signal.SIGTERM)\n"
            "    return orig(*a, **k)\n"
            "json.load = fake\n"
            f"sys.argv = ['preprocess_boundaries.py', '--config', {os.path.join(self.tmp, 'c.ini')!r}]\n"
            "preprocess_boundaries.main()\n"
        )
        before = self.log_names()
        r = self.run_program(program)
        self.assertEqual(r.returncode, 143, r.stderr.decode())
        self.assertEqual(os.listdir(os.path.join(self.tmp, "t")), [])
        self.assertFalse(os.path.exists(self.boundaries()))
        lines = self.new_log_lines(before)
        self.assertEqual(lines[-2], BL5_NONE)
        self.assertRegex(lines[-1], L3_TERM)

    def test_ut_preprocess_boundaries_027(self):  # trace: UT-preprocess_boundaries-027
        self.make_tree()
        record = self.put_record()
        before = self.log_names()
        r = self.run_script()
        self.assertEqual(r.returncode, 0, r.stderr.decode())
        for name in OUTPUT_NAMES:
            self.assertTrue(os.path.isfile(self.boundaries(name)), name)
        self.assertEqual(self.read(self.boundaries("n03_version.txt")), b"20250101\n")
        regions = json.loads(self.read(self.boundaries("regions.geojson")))
        municipalities = json.loads(self.read(self.boundaries("municipalities.geojson")))
        self.assertEqual((len(regions["features"]), len(municipalities["features"])), (60, 66))
        self.assertEqual(self.read(self.boundaries("nt_excluded_meshes.txt")), b"6848\n")
        tiles = self.tile_lines()
        self.assertGreaterEqual(len(tiles), 1)
        pairs = []
        for line in tiles:
            self.assertRegex(line, r"^[0-9]+ [0-9]+$")
            x, y = line.split(" ")
            pairs.append((int(x), int(y)))
        self.assertEqual(pairs, sorted(set(pairs)))
        self.assertFalse(os.path.exists(record))
        self.assertEqual(os.listdir(os.path.join(self.tmp, "t")), [])
        self.assertTrue(os.path.isfile(os.path.join(self.tmp, "data", "findsummits.lock")))
        lines = self.new_log_lines(before)
        want = [
            *self.head_lines(),
            self.zip_bl1(self.zip_path),
            f"作り直す: {self.boundaries('regions.geojson')} が無い",
            f"結果の要約: 作り直した（版 20250101）。地域 60、市区町村 66、除外タイル {len(tiles)}、除外メッシュ 1",
        ]
        self.assertEqual(lines[:-1], want)
        self.assertRegex(lines[-1], L3_ZERO)
        out = r.stdout.decode().split("\n")
        self.assertEqual(out[-1], "")
        self.assertEqual(out[:-2], want)
        self.assertRegex(out[-2], L3_ZERO)
        self.assertEqual(r.stderr, b"")

    def test_ut_preprocess_boundaries_028(self):  # trace: UT-preprocess_boundaries-028
        for label in ("a", "b"):
            with self.subTest(label):
                self.reset_tmp()
                self.build_first()
                record = self.put_record()
                state = self.outputs_state()
                zip_path = self.zip_path
                if label == "b":
                    zip_path = self.write_zip(os.path.join(self.tmp, "data"), small_n03(), zip_date="20260101")
                before = self.log_names()
                r = self.run_script()
                self.assertEqual(r.returncode, 0, r.stderr.decode())
                self.assertEqual(self.outputs_state(), state)
                self.assertEqual(self.read(record), b"6848\n")
                lines = self.new_log_lines(before)
                kept = "作り直さない: 出力と版の記録がそろっている（版 20250101）"
                if label == "a":
                    summary = "結果の要約: 作り直さなかった。採用した ZIP の版 20250101、版の記録 20250101"
                    want = [*self.head_lines(), self.zip_bl1(zip_path), kept, summary]
                    self.assertEqual(r.stderr, b"")
                else:
                    warning = [
                        "WARNING: 記録した版より新しい N03 行政区域 ZIP がある:"
                        " 記録した版 20250101、置いてある最新の版 20260101",
                        "対処: 新しい版を使うなら venv/bin/python3 scripts/preprocess_boundaries.py"
                        f" --config {shlex.quote(self.tmp + '/c.ini')} --rebuild を起動する"
                        "（作り直すと取得完了の記録が消えるので、タイル取得からやり直す）",
                    ]
                    summary = "結果の要約: 作り直さなかった。採用した ZIP の版 20260101、版の記録 20250101"
                    want = [*self.head_lines(), self.zip_bl1(zip_path), kept, *warning, summary]
                    self.assertEqual(r.stderr.decode(), "\n".join(warning) + "\n")
                self.assertEqual(lines[:-1], want)
                self.assertRegex(lines[-1], L3_ZERO)

    def test_ut_preprocess_boundaries_029(self):  # trace: UT-preprocess_boundaries-029
        self.build_first()
        record = self.put_record()
        before = self.log_names()
        r = self.run_script(["--config", "../c.ini", "--rebuild"])
        self.assertEqual(r.returncode, 0, r.stderr.decode())
        self.assertIn("作り直す: --rebuild を付けた", self.new_log_lines(before))
        self.assertFalse(os.path.exists(record))
        self.assertEqual(self.read(self.boundaries("n03_version.txt")), b"20250101\n")

    def test_ut_preprocess_boundaries_030(self):  # trace: UT-preprocess_boundaries-030
        self.build_first()
        record = self.put_record()
        state = self.outputs_state()
        doc = small_n03()
        doc["features"][0]["properties"]["N03_001"] = "テスト県"
        self.write_zip(os.path.join(self.tmp, "data"), doc)
        before = self.log_names()
        r = self.run_script(["--config", "../c.ini", "--rebuild"])
        self.assertEqual(r.returncode, 1)
        rerun = (
            "タイル取得とパイプライン制御を起動する前に venv/bin/python3 scripts/preprocess_boundaries.py"
            f" --config {shlex.quote(self.tmp + '/c.ini')} --rebuild を起動し、正常に終える"
        )
        first = f"N03 の都道府県名か振興局名が地域の対応表に無い: テスト県（{self.zip_path} の N03-20250101.geojson）"
        second = (
            "N03 行政区域 ZIP が正しいかを確かめる。正しければ、都道府県か振興局の再編か改称なので、"
            f"preprocess_boundaries の地域の対応表を直す（開発者に知らせる）。{rerun}"
        )
        self.assertEqual(r.stderr.decode(), f"ERROR: {first}\n対処: {second}\n")
        lines = self.new_log_lines(before)
        self.assertIn(f"ERROR: {first}", lines)
        self.assertIn(f"対処: {second}", lines)
        self.assertEqual(lines[-2], BL5_NONE)
        self.assertEqual(self.outputs_state(), state)
        self.assertEqual(self.read(record), b"6848\n")
        self.assertEqual(os.listdir(os.path.join(self.tmp, "t")), [])

    def test_ut_preprocess_boundaries_031(self):  # trace: UT-preprocess_boundaries-031
        with self.subTest("a"):
            self.make_tree()
            r = self.run_script(["--config", "../none.ini"])
            expected = err(f"設定ファイルが無い: {self.tmp}/none.ini", "--config に渡したパスを確かめる")
            self.assertEqual((r.returncode, r.stdout, r.stderr.decode()), (2, b"", expected))
            self.assertFalse(os.path.exists(os.path.join(self.tmp, "data", "findsummits.lock")))
            self.assertFalse(os.path.exists(os.path.join(self.tmp, "logs")))
        with self.subTest("b"):
            lock_path = os.path.join(self.tmp, "data", "findsummits.lock")
            holder_code = (
                "import fcntl, sys\n"
                f"fd = open({lock_path!r}, 'a')\n"
                "fcntl.flock(fd, fcntl.LOCK_EX)\n"
                "print('LOCKED', flush=True)\n"
                "sys.stdin.read()\n"
            )
            holder = subprocess.Popen(
                [sys.executable, "-c", holder_code],
                stdin=subprocess.PIPE,
                stdout=subprocess.PIPE,
                stderr=subprocess.PIPE,
                process_group=0,
            )
            self.addCleanup(self._reap, holder)
            self.assertEqual(self.read_line(holder), b"LOCKED\n")
            r = self.run_script()
            holder.stdin.close()
            expected = err(
                f"同じデータ置き場で別のコマンドが動いている: {lock_path}", "動いているコマンドが終わってから起動し直す"
            )
            self.assertEqual((r.returncode, r.stdout, r.stderr.decode()), (1, b"", expected))
            self.assertFalse(os.path.exists(os.path.join(self.tmp, "logs")))
        for label in ("c", "d"):
            with self.subTest(label):
                self.reset_tmp()
                self.make_tree()
                if label == "c":
                    os.remove(os.path.join(self.tmp, "src", "params", "mesh_list_japan.txt"))
                else:
                    os.remove(self.zip_path)
                before = self.log_names()
                r = self.run_script()
                self.assertEqual(r.returncode, 1)
                lines = self.new_log_lines(before)
                self.assertEqual(lines[-2], BL5_NONE)
                if label == "c":
                    path = os.path.join(self.tmp, "src", "params", "mesh_list_japan.txt")
                    expected = err(
                        f"メッシュコードのリストが無い: {path}", f"ファイル {path} があり、読み取れることを確かめる"
                    )
                    self.assertFalse(os.path.exists(self.boundaries()))
                else:
                    ref = os.path.join(self.tmp, "data", "ref")
                    expected = err(
                        f"N03 行政区域 ZIP が無い: {ref}/N03-YYYYMMDD_GML.zip（YYYYMMDD は半角の数字 8 桁）",
                        "国土数値情報の行政区域データ（全国）の ZIP を入手し、名前を変えずに"
                        f" {ref} の直下に置いてから、もう一度起動する",
                    )
                self.assertEqual(r.stderr.decode(), expected)

    def read_line(self, proc, limit=10.0):
        """proc の標準出力から改行までの 1 行を、limit 秒の期限で読む（非ブロッキング）。"""
        fd = proc.stdout.fileno()
        os.set_blocking(fd, False)
        deadline = time.monotonic() + limit
        data = b""
        while b"\n" not in data:
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                self.fail(f"{limit} 秒の内に 1 行が読めなかった: {data!r}")
            ready, _, _ = select.select([fd], [], [], remaining)
            if ready:
                chunk = os.read(fd, 4096)
                if not chunk:
                    self.fail(f"行の終わりの前に閉じた: {data!r}")
                data += chunk
        return data

    def test_ut_preprocess_boundaries_032(self):  # trace: UT-preprocess_boundaries-032
        self.build_first()
        tiles = len(self.tile_lines())
        program = (
            "import os, signal, sys\n"
            f"sys.path.insert(0, {os.path.join(self.tmp, 'src', 'scripts')!r})\n"
            "import preprocess_boundaries\n"
            "orig = os.replace\n"
            "calls = []\n"
            "def fake(src, dst, *a, **k):\n"
            "    calls.append(dst)\n"
            "    if len(calls) == 3:\n"
            "        os.kill(os.getpid(), signal.SIGTERM)\n"
            "        return None\n"
            "    return orig(src, dst, *a, **k)\n"
            "os.replace = fake\n"
            f"sys.argv = ['preprocess_boundaries.py', '--config', {os.path.join(self.tmp, 'c.ini')!r}, '--rebuild']\n"
            "preprocess_boundaries.main()\n"
        )
        before = self.log_names()
        r = self.run_program(program)
        self.assertEqual(r.returncode, 143, r.stderr.decode())
        lines = self.new_log_lines(before)
        self.assertEqual(
            lines[-2],
            f"結果の要約: 途中で止まった。終えた分: 地域 60、市区町村 66、除外タイル {tiles}、除外メッシュ 1。"
            "出力の置き換えに入った後に止まった（版の記録が消えていれば、次の起動で作り直す）",
        )
        self.assertFalse(os.path.exists(self.boundaries("n03_version.txt")))
        for name in OUTPUT_NAMES:
            self.assertTrue(os.path.isfile(self.boundaries(name)), name)
        before = self.log_names()
        r = self.run_script()
        self.assertEqual(r.returncode, 0, r.stderr.decode())
        lines = self.new_log_lines(before)
        self.assertIn(
            f"作り直す: 版の記録が読めないか、8 桁の数字の 1 行でない: {self.boundaries('n03_version.txt')}", lines
        )


if __name__ == "__main__":
    unittest.main()
