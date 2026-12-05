"""scripts/preprocess_boundaries.py の単体テスト（UT 3.1 CMP1 行政区域前処理）。

期待値は LLD 3.1・2.1〜2.4、UT 3.1、HLD 4.17.2 から導いた値で、
preprocess_boundaries や common の定数・出力から写していない。
"""

import errno
import importlib
import io
import os
import shutil
import signal
import subprocess
import sys
import tempfile
import time
import unittest
from contextlib import redirect_stderr, redirect_stdout
from pathlib import Path
from typing import NamedTuple
from unittest import mock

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
        f"国土数値情報の行政区域データ（全国）の ZIP を入手し、名前を変えずに {ref_dir} の直下に置いてから、もう一度起動する",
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
        if os.geteuid() != 0:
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


if __name__ == "__main__":
    unittest.main()
