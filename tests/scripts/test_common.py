"""scripts/common.py の単体テスト（UT 2.1 共通部品）。

期待値は LLD 2.1〜2.4 と UT 2.1 から導いた値で、common の定数や出力から写していない。
"""

import importlib
import io
import os
import re
import selectors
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


CHILD_LIMIT = 60.0  # 子が終わるのを待つ上限（秒。UT 1.2「待ちの上限」）
RECOVER_LIMIT = 5.0  # 止めた後の回収の上限（秒）
STAMPED = re.compile(r"^(\d{4}-\d{2}-\d{2}T\d{2}:\d{2}:\d{2}[+-]\d{2}:\d{2}) (.*)$")
L3_RE = re.compile(
    r"^終了: 終了コード (?P<code>\d+)(?:（(?P<sig>SIG[A-Z]+) を受けて止まった）)?"
    r"、終了時刻 (?P<end>\d{4}-\d{2}-\d{2}T\d{2}:\d{2}:\d{2}[+-]\d{2}:\d{2})"
    r"、所要時間 (?P<sec>\d+\.\d{3}) 秒$"
)


class ChildResult(NamedTuple):
    returncode: int
    stdout: bytes
    stderr: bytes


# 子の試験用のプログラムの中で差し替える物（UT 2.1 の前置き）
BAD_FILE = """
import errno
class BadFile:
    def write(self, s):
        raise OSError(errno.ENOSPC, 'No space left on device')
    def flush(self):
        pass
    def close(self):
        pass
"""
BAD_STREAM = """
class BadStream:
    def __init__(self, exc):
        self.exc = exc
    def write(self, s):
        raise self.exc
    def flush(self):
        raise self.exc
"""
FLAKY = """
import atexit, errno
class Flaky:
    def __init__(self, real, which):
        self.real, self.which = real, which
    def _check(self, name):
        if self.which == name:
            raise OSError(errno.ENOSPC, 'No space left on device')
    def write(self, s):
        self._check('write')
        return self.real.write(s)
    def flush(self):
        self._check('flush')
        return self.real.flush()
    def close(self):
        self._check('close')
        return self.real.close()
"""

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
    "user_agent_email": (
        "空でなく、@ を含み、( ) を含まない、空白と制御文字を除く ASCII の字（U+0021〜U+007E）だけの"
        "連絡先のメールアドレス"
    ),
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
    shown = re.sub(r"[\x00-\x1f\x7f]", lambda m: f"\\x{ord(m.group()):02x}", value)  # 制御文字は \xNN で見せる
    return err(
        f"設定値が許容範囲の外にある: [{SECTION_OF[key]}] {key} = {shown}（{path}）", f"次の範囲にする: {RANGES[key]}"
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
        """fn(*args) が sys.exit を 1 回だけ呼んで止まることを確かめ、(終了コード, 標準出力, 標準エラー出力) を返す。"""
        out, err_ = io.StringIO(), io.StringIO()
        with mock.patch.object(sys, "exit", wraps=sys.exit) as spy, redirect_stdout(out), redirect_stderr(err_):
            try:
                fn(*args)
            except SystemExit as e:
                self.assertEqual(spy.call_count, 1)
                return e.code, out.getvalue(), err_.getvalue()
        self.fail("SystemExit が上がらなかった")

    def load_ok(self, path, keys=None, required=("data_dir",)):
        """load_config が止まらずに読めることを確かめ、Config を返す（画面には何も出ない）。"""
        out, err_ = io.StringIO(), io.StringIO()
        with redirect_stdout(out), redirect_stderr(err_):
            config = common.load_config(path, common.CONFIG_KEY_NAMES if keys is None else keys, required)
        self.assertEqual((out.getvalue(), err_.getvalue()), ("", ""))
        return config

    # --- 子のプロセス（UT 1.2「待ちの上限」の形） ---

    def spawn_child(self, program, args=(), *, cwd=None, stdin=subprocess.DEVNULL):
        """試験用のプログラムを子のプロセスで起こす。(Popen, 期限の単調時計の値) を返す。"""
        code = f"import sys; sys.path.insert(0, {str(ROOT / 'scripts')!r})\n" + program
        deadline = time.monotonic() + CHILD_LIMIT
        proc = subprocess.Popen(
            [sys.executable, "-c", code, *args],
            stdin=stdin,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            process_group=0,
            cwd=cwd,
        )
        self.addCleanup(self._reap, proc)
        return proc, deadline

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

    def run_child(self, program, args=(), *, cwd=None):
        proc, deadline = self.spawn_child(program, args, cwd=cwd)
        return self.collect_child(proc, deadline)

    def read_line(self, proc, limit=10.0):
        """子の標準出力から 1 行読む（改行が来るまで。limit 秒を過ぎるか EOF なら stop_child）。"""
        fd = proc.stdout.fileno()
        os.set_blocking(fd, False)
        end = time.monotonic() + limit
        buf = b""
        with selectors.DefaultSelector() as sel:
            sel.register(fd, selectors.EVENT_READ)
            while b"\n" not in buf:
                remain = end - time.monotonic()
                if remain <= 0:
                    self.stop_child(proc, "子の出力に改行が来なかった（待ちの上限）")
                if not sel.select(timeout=remain):
                    continue
                chunk = os.read(fd, 4096)
                if chunk == b"":
                    self.stop_child(proc, "改行の前に子の出力が終わった")
                buf += chunk
        return buf

    def child_prelude(self, config_path, keys=("data_dir", "log_dir")):
        """子の試験用のプログラムの頭。start_log は各ケースの手順の位置で呼ぶ。"""
        return (
            "import common, sys\n"
            "start = common.StartTime.now()\n"
            f"config = common.load_config({config_path!r}, {tuple(keys)!r}, ('data_dir',))\n"
        )

    def log_lines(self, log_dir):
        """log_dir のログファイルがちょうど 1 つであることと各行の時刻を照らし、時刻を除いた文面の並びを返す。"""
        names = os.listdir(log_dir)
        self.assertEqual(len(names), 1, names)
        with open(os.path.join(log_dir, names[0]), "rb") as f:
            raw = f.read().decode("utf-8")
        self.assertTrue(raw.endswith("\n"))
        texts = []
        for line in raw[:-1].split("\n"):
            m = STAMPED.match(line)
            self.assertIsNotNone(m, line)
            texts.append(m.group(2))
        return texts

    def setup_dirs(self):
        """一時のディレクトリと、data_dir・log_dir を書いた設定ファイルを用意する。"""
        tmp = self.tmpdir()
        data, logs = os.path.join(tmp, "data"), os.path.join(tmp, "logs")
        config = self.write_config(tmp, f"[paths]\ndata_dir = {data}\nlog_dir = {logs}\n")
        return tmp, data, logs, config

    def run_logged(self, tail, program="ut", args=(), keys=("data_dir", "log_dir")):
        """設定を読み、start_log を呼び、tail を実行する子を回す。(結果, 設定ファイル, log_dir, data_dir)。"""
        tmp, data, logs, config = self.setup_dirs()
        prog = (
            self.child_prelude(config, keys)
            + f"common.start_log(config.values['log_dir'].value, config, {program!r}, sys.argv[1:], start)\n"
            + tail
        )
        return self.run_child(prog, args), config, logs, data

    def lines(self, data):
        return data.decode("utf-8").splitlines()

    def l3(self, text, code, sig=None):
        m = L3_RE.match(text)
        self.assertIsNotNone(m, text)
        self.assertEqual(int(m.group("code")), code)
        self.assertEqual(m.group("sig"), sig)
        return m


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
            ("user_agent_email", "a@例.jp", False),
            ("user_agent_email", "a@é.example", False),
            ("user_agent_email", "a\x01@b.example", False),
            ("user_agent_email", "a!@b~", True),
            ("user_agent_email", "a\x7f@b.example", False),
            ("user_agent_email", "a(b@c", False),
            ("user_agent_email", "a)b@c", False),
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


class StartLogTest(CommonCase):
    """start_log・_exit・_finish_log・_excepthook の通常の道（子のプロセス。UT-common-016〜021・032・033・045）。"""

    def test_ut_common_016(self):  # trace: UT-common-016
        tmp, data, logs, config = self.setup_dirs()
        prog = (
            self.child_prelude(config, ("data_dir", "log_dir", "max_parallel", "user_agent_email"))
            + "common.start_log(config.values['log_dir'].value, config, 'ut016', sys.argv[1:], start)\n"
            + "common.log_info('hello')\n"
            + "common.log_warning('what', 'action')\n"
        )
        self.assertFalse(os.path.exists(logs))
        res = self.run_child(prog)
        self.assertEqual(res.returncode, 0, res.stderr)
        self.assertTrue(os.path.isdir(logs))
        (name,) = os.listdir(logs)
        self.assertRegex(name, r"^ut016_\d{8}T\d{6}_\d+\.log$")
        head = [
            "開始: ut016",
            f"設定ファイル: {config}",
            f"設定: [paths] data_dir = {data}（ファイル）",
            f"設定: [paths] log_dir = {logs}（ファイル）",
            "設定: [fetch] max_parallel = 8（デフォルト）",
            "設定: [fetch] user_agent_email = 未設定（デフォルト）",
        ]
        log = self.log_lines(logs)
        self.assertEqual(log[:6], head)
        self.assertEqual(log[6:9], ["hello", "WARNING: what", "対処: action"])
        self.l3(log[9], 0)
        self.assertEqual(len(log), 10)
        out = self.lines(res.stdout)
        self.assertEqual(out[:7], head + ["hello"])
        self.assertEqual(out[7], log[9])
        self.assertEqual(len(out), 8)
        self.assertEqual(self.lines(res.stderr), ["WARNING: what", "対処: action"])
        for line in out + self.lines(res.stderr):
            self.assertIsNone(STAMPED.match(line), line)

    def test_ut_common_017(self):  # trace: UT-common-017
        cases = (
            ("sys.exit(0)", 0, b""),
            ("sys.exit(3)", 3, b""),
            ("sys.exit('msg')", 1, b"msg\n"),
            ("sys.exit()", 0, b""),
            ("pass", 0, b""),
        )
        for tail, code, err_ in cases:
            with self.subTest(tail=tail):
                res, config, logs, data = self.run_logged(tail + "\n", "ut017")
                self.assertEqual(res.returncode, code, res.stderr)
                self.assertEqual(res.stderr, err_)
                log = self.log_lines(logs)
                m = self.l3(log[-1], code)
                self.assertEqual(self.lines(res.stdout)[-1], log[-1])
                self.assertGreaterEqual(float(m.group("sec")), 0.0)
                self.assertRegex(m.group("sec"), r"^\d+\.\d{3}$")

    def test_ut_common_018(self):  # trace: UT-common-018
        res, config, logs, data = self.run_logged("raise RuntimeError('x')\n", "ut018")
        self.assertEqual(res.returncode, 1)
        err_lines = self.lines(res.stderr)
        self.assertEqual(
            err_lines[:2],
            [
                "ERROR: 予期しない例外で止まった: RuntimeError: x",
                "対処: このメッセージと続く Traceback をログファイルから"
                "（ログに書けなかったときは画面から）写して開発者に知らせる",
            ],
        )
        self.assertEqual(err_lines[2], "Traceback (most recent call last):")
        self.assertEqual(err_lines[-1], "RuntimeError: x")
        log = self.log_lines(logs)
        # 開始と設定の 4 行の後、標準エラー出力と同じ行が時刻付きで続き、最後が終了コード 1 の L3
        self.assertEqual(log[4:-1], err_lines)
        self.l3(log[-1], 1)

    def test_ut_common_020(self):  # trace: UT-common-020
        tmp, data, logs, config = self.setup_dirs()
        marker = os.path.join(tmp, "name.txt")
        prog = (
            self.child_prelude(config)
            + "import os\n"
            + "log_dir = config.values['log_dir'].value\n"
            + "name = os.path.join(log_dir, f'ut020_{start.wall:%Y%m%dT%H%M%S}_{os.getpid()}.log')\n"
            + "os.makedirs(log_dir, exist_ok=True)\n"
            + "open(name, 'w').write('keep')\n"
            + f"open({marker!r}, 'w').write(name)\n"
            + "common.start_log(log_dir, config, 'ut020', sys.argv[1:], start)\n"
        )
        res = self.run_child(prog)
        self.assertEqual(res.returncode, 1, res.stderr)
        with open(marker) as f:
            name = f.read()
        self.assertEqual(res.stdout, b"")
        self.assertEqual(
            res.stderr.decode("utf-8"),
            err(f"同じ名前のログファイルが既にある: {name}", "1 秒以上おいて起動し直す"),
        )
        with open(name) as f:
            self.assertEqual(f.read(), "keep")

    def test_ut_common_021(self):  # trace: UT-common-021
        def action(config):
            return f"設定ファイル {config} の log_dir と、ディレクトリの権限を確かめてから起動し直す"

        with self.subTest(case="a"):
            tmp, data, logs, config = self.setup_dirs()
            with open(logs, "w") as f:
                f.write("plain file")
            prog = (
                self.child_prelude(config)
                + "common.start_log(config.values['log_dir'].value, config, 'ut021', sys.argv[1:], start)\n"
            )
            res = self.run_child(prog)
            self.assertEqual(res.returncode, 1, res.stderr)
            self.assertEqual(res.stdout, b"")
            self.assertEqual(
                res.stderr.decode("utf-8"),
                err(f"ログの出力先を用意できない: {logs}: File exists", action(config)),
            )
        with self.subTest(case="b"):
            tmp, data, logs, config = self.setup_dirs()
            program = "p" * 300
            prog = (
                self.child_prelude(config)
                + f"common.start_log(config.values['log_dir'].value, config, {program!r}, sys.argv[1:], start)\n"
            )
            res = self.run_child(prog)
            self.assertEqual(res.returncode, 1, res.stderr)
            self.assertEqual(res.stdout, b"")
            lines = res.stderr.decode("utf-8").split("\n")
            self.assertEqual(len(lines), 3)
            self.assertEqual(lines[2], "")
            m = re.fullmatch(r"ERROR: ログの出力先を用意できない: (.*): File name too long", lines[0])
            self.assertIsNotNone(m, lines[0])
            self.assertRegex(m.group(1), rf"^{re.escape(logs)}/p{{300}}_\d{{8}}T\d{{6}}_\d+\.log$")
            self.assertEqual(lines[1], f"対処: {action(config)}")
            self.assertTrue(os.path.isdir(logs))
            self.assertEqual(os.listdir(logs), [])

    def test_ut_common_032(self):  # trace: UT-common-032
        args = ("--config", "/a b", "it's", "")
        res, config, logs, data = self.run_logged("pass\n", "ut032", args)
        self.assertEqual(res.returncode, 0, res.stderr)
        want = "開始: ut032 --config '/a b' 'it'\"'\"'s' ''"
        self.assertEqual(self.log_lines(logs)[0], want)
        self.assertEqual(self.lines(res.stdout)[0], want)

    def test_ut_common_033(self):  # trace: UT-common-033
        res, config, logs, data = self.run_logged("pass\n", "ut033", ("x\ny",))
        self.assertEqual(res.returncode, 0, res.stderr)
        want = ["開始: ut033 'x", "y'"]
        self.assertEqual(self.log_lines(logs)[:2], want)
        self.assertEqual(self.lines(res.stdout)[:2], want)

    def test_ut_common_045(self):  # trace: UT-common-045
        tail = (
            "try:\n"
            "    common.start_log(config.values['log_dir'].value, config, 'ut045', sys.argv[1:], start)\n"
            "except RuntimeError:\n"
            "    print('RUNTIME')\n"
            "    sys.exit(0)\n"
        )
        res, config, logs, data = self.run_logged(tail, "ut045")
        self.assertEqual(res.returncode, 0, res.stderr)
        self.assertIn("RUNTIME", self.lines(res.stdout))
        log = self.log_lines(logs)  # ログファイルが 1 つだけであることも照らす
        self.assertEqual(sum(1 for line in log if line.startswith("開始: ")), 1)
        self.l3(log[-1], 0)


class ExitPathTest(CommonCase):
    """シグナルとログの失敗の道（子のプロセス。UT-common-019・022・023・031・034・035・036・037・040・041）。"""

    def head_len(self):
        return 4  # 開始の行、設定ファイルの行、data_dir と log_dir の 2 行

    def log_path(self, logs):
        (name,) = os.listdir(logs)
        return os.path.join(logs, name)

    def g5(self, logs):
        return err(
            f"ログファイルに書けなくなった: {self.log_path(logs)}: No space left on device",
            "ディスクの空きとログファイルの権限を確かめてから起動し直す",
        )

    def g7(self, type_name, message):
        return [
            f"ERROR: 予期しない例外で止まった: {type_name}: {message}",
            "対処: このメッセージと続く Traceback をログファイルから"
            "（ログに書けなかったときは画面から）写して開発者に知らせる",
        ]

    def no_l3(self, log):
        self.assertFalse([line for line in log if L3_RE.match(line)], log)

    def test_ut_common_019(self):  # trace: UT-common-019
        body = "import os, signal\ntry:\n    os.kill(os.getpid(), signal.{sig})\nfinally:\n    print('CLEANUP')\n"
        for sig, code in (("SIGTERM", 143), ("SIGINT", 130)):
            with self.subTest(sig=sig):
                res, config, logs, data = self.run_logged(body.format(sig=sig), "ut019")
                self.assertEqual(res.returncode, code, res.stderr)
                self.assertIn("CLEANUP", self.lines(res.stdout))
                log = self.log_lines(logs)
                self.l3(log[-1], code, sig)
                self.assertEqual(self.lines(res.stdout)[-1], log[-1])

    def test_ut_common_022(self):  # trace: UT-common-022
        cases = {
            "a": "common.log_info('x')\n",
            "b": "try:\n    common.log_info('x')\nexcept Exception:\n    print('CAUGHT')\n    sys.exit(0)\n",
            "c": "try:\n    common.log_info('x')\nfinally:\n    common.log_info('要約')\n",
            "d": "raise RuntimeError('x')\n",
        }
        for name, tail in cases.items():
            with self.subTest(case=name):
                res, config, logs, data = self.run_logged(BAD_FILE + "common._state.file = BadFile()\n" + tail, "ut022")
                self.assertEqual(res.returncode, 1, res.stderr)
                stderr = res.stderr.decode("utf-8")
                self.assertEqual(stderr.count("ログファイルに書けなくなった"), 1)
                self.no_l3(self.log_lines(logs))
                out = self.lines(res.stdout)
                self.assertNotIn("CAUGHT", out)
                if name == "a":
                    self.assertEqual(stderr, self.g5(logs))
                if name in ("b", "c"):
                    self.assertEqual(out[self.head_len() :], ["x"])
                if name == "d":
                    lines = stderr.splitlines()
                    self.assertEqual(lines[0:2], self.g7("RuntimeError", "x"))
                    self.assertEqual("\n".join(lines[2:4]) + "\n", self.g5(logs))
                    self.assertEqual(lines[4], "Traceback (most recent call last):")
                    self.assertEqual(lines[-1], "RuntimeError: x")

    def test_ut_common_023(self):  # trace: UT-common-023
        for name, which in (("a", "write"), ("b", "flush"), ("c", "close")):
            with self.subTest(case=name):
                tail = (
                    FLAKY
                    + "atexit.register(\n"
                    + f"    lambda: setattr(common._state, 'file', Flaky(common._state.file, {which!r}))\n"
                    + ")\n"
                    + "sys.exit(0)\n"
                )
                res, config, logs, data = self.run_logged(tail, "ut023")
                self.assertEqual(res.returncode, 1, res.stderr)
                want = err(
                    f"ログファイルに終わりの行を書けなかった: {self.log_path(logs)}: No space left on device",
                    "ディスクの空きとログファイルの権限を確かめる。"
                    "終了コード 1 はログが欠けたことを示し、書き終えた成果物は消していない",
                )
                self.assertEqual(res.stderr.decode("utf-8"), want)

    def test_ut_common_031(self):  # trace: UT-common-031
        tail = (
            "import os, signal\n"
            "try:\n    os.kill(os.getpid(), signal.SIGTERM)\n"
            "finally:\n    os.kill(os.getpid(), signal.SIGTERM)\n    print('MARK')\n"
        )
        res, config, logs, data = self.run_logged(tail, "ut031")
        self.assertEqual(res.returncode, 143, res.stderr)
        self.assertIn("MARK", self.lines(res.stdout))
        log = self.log_lines(logs)
        self.assertEqual(len([line for line in log if L3_RE.match(line)]), 1)
        self.l3(log[-1], 143, "SIGTERM")

    def test_ut_common_034(self):  # trace: UT-common-034
        swap = (
            BAD_STREAM
            + "import atexit, errno\n"
            + "def swap():\n"
            + "    sys.stdout = BadStream({exc})\n"
            + "    sys.stderr = BadStream({exc})\n"
            + "{more}"
            + "atexit.register(swap)\n"
        )
        epipe = "OSError(errno.EPIPE, 'Broken pipe')"
        cases = (
            ("a", swap.format(exc=epipe, more="") + "sys.exit(3)\n", 3, None),
            (
                "b",
                swap.format(exc="ValueError('closed')", more="")
                + "import os, signal\nos.kill(os.getpid(), signal.SIGTERM)\n",
                143,
                "SIGTERM",
            ),
            (
                "c",
                FLAKY
                + swap.format(exc=epipe, more="    common._state.file = Flaky(common._state.file, 'write')\n")
                + "sys.exit(0)\n",
                1,
                False,
            ),
        )
        for name, tail, code, sig in cases:
            with self.subTest(case=name):
                res, config, logs, data = self.run_logged(tail, "ut034")
                self.assertEqual(res.returncode, code, res.stderr)
                log = self.log_lines(logs)
                if sig is False:
                    self.no_l3(log)
                else:
                    self.l3(log[-1], code, sig)

    def test_ut_common_035(self):  # trace: UT-common-035
        tail = (
            BAD_FILE
            + BAD_STREAM
            + "import errno\n"
            + "common._state.file = BadFile()\n"
            + "sys.stderr = BadStream(OSError(errno.EPIPE, 'Broken pipe'))\n"
            + "try:\n"
            + "    common.log_info('x')\n"
            + "except common.LogWriteError:\n"
            + "    print('LOGWRITEERROR', flush=True)\n"
            + "    raise\n"
            + "except Exception:\n"
            + "    print('CAUGHT')\n"
            + "    sys.exit(0)\n"
        )
        res, config, logs, data = self.run_logged(tail, "ut035")
        self.assertEqual(res.returncode, 1, res.stderr)
        out = self.lines(res.stdout)
        self.assertIn("LOGWRITEERROR", out)
        self.assertNotIn("CAUGHT", out)

    def test_ut_common_036(self):  # trace: UT-common-036
        tail = (
            BAD_FILE
            + "common._state.file = BadFile()\n"
            + "try:\n"
            + "    common.log_info('x')\n"
            + "except common.LogWriteError:\n"
            + "    print('CAUGHT')\n"
            + "    common.log_warning('w', 'a')\n"
            + "    sys.exit(0)\n"
        )
        res, config, logs, data = self.run_logged(tail, "ut036")
        self.assertEqual(res.returncode, 1, res.stderr)
        self.assertIn("CAUGHT", self.lines(res.stdout))
        self.assertEqual(res.stderr.decode("utf-8"), self.g5(logs) + "WARNING: w\n対処: a\n")
        log = self.log_lines(logs)
        self.no_l3(log)
        self.assertNotIn("WARNING: w", log)

    def test_ut_common_037(self):  # trace: UT-common-037
        tail = (
            "import os, signal\n"
            "try:\n    os.kill(os.getpid(), signal.SIGTERM)\n"
            "finally:\n    raise RuntimeError('cleanup')\n"
        )
        res, config, logs, data = self.run_logged(tail, "ut037")
        self.assertEqual(res.returncode, 143, res.stderr)
        err_lines = self.lines(res.stderr)
        self.assertEqual(err_lines[0:2], self.g7("RuntimeError", "cleanup"))
        self.assertEqual(err_lines[-1], "RuntimeError: cleanup")
        self.assertIn("Traceback (most recent call last):", err_lines)
        log = self.log_lines(logs)
        self.assertEqual(log[self.head_len() : -1], err_lines)
        self.l3(log[-1], 143, "SIGTERM")

    def test_ut_common_040(self):  # trace: UT-common-040
        cut = "import os\nr, w = os.pipe()\nos.dup2(w, 1)\nos.close(r)\nos.close(w)\n"
        for name, tail, code in (("a", "sys.exit(3)\n", 3), ("b", "common.log_info('x')\n", 1)):
            with self.subTest(case=name):
                res, config, logs, data = self.run_logged(cut + tail, "ut040")
                self.assertEqual(res.returncode, code, res.stderr)
                log = self.log_lines(logs)
                self.l3(log[-1], code)
                if name == "b":
                    want = self.g7("BrokenPipeError", "[Errno 32] Broken pipe")
                    self.assertIn(want[0], log)
                    at = log.index(want[0])
                    self.assertEqual(log[at : at + 2], want)

    def test_ut_common_041(self):  # trace: UT-common-041
        cut = "import os\nr, w = os.pipe()\nos.dup2(w, 2)\nos.close(r)\nos.close(w)\n"
        res, config, logs, data = self.run_logged(cut + "raise RuntimeError('x')\n", "ut041")
        self.assertEqual(res.returncode, 1, res.stderr)
        log = self.log_lines(logs)
        body = log[self.head_len() : -1]
        self.assertEqual(body[0:2], self.g7("RuntimeError", "x"))
        self.assertEqual(body[2], "Traceback (most recent call last):")
        self.assertEqual(body[-1], "RuntimeError: x")
        self.l3(log[-1], 1)


MESH_ACTION_A = "--mesh に、4 桁のメッシュコードか、メッシュコードを 1 行 1 件で書いたファイルのパスを渡す"
MESH_ACTION_LINES = "1 行に 4 桁のメッシュコードを 1 つずつ書く。空行と # で始まる行は読まない"
READ_ACTION = "ファイルの読み取りの権限と、UTF-8 で保存されていることを確かめる"


def a2(path):
    return err(f"--mesh のファイルが無い: {path}", MESH_ACTION_A)


def a3(path, reason):
    return err(f"--mesh のファイルを読めない: {path}: {reason}", READ_ACTION)


def a4(path, line_no, line):
    return err(f"--mesh のファイルの {line_no} 行目が 4 桁の数字でない: {path}: {line}", MESH_ACTION_LINES)


def a5(path):
    return err(f"--mesh のファイルにメッシュコードが 1 つも無い: {path}", MESH_ACTION_LINES)


def r_action(path, guidance):
    return guidance if guidance is not None else f"ファイル {path} があり、読み取れることを確かめる"


def r1(path, guidance=None):
    return err(f"メッシュコードのリストが無い: {path}", r_action(path, guidance))


def r2(path, reason, guidance=None):
    return err(f"メッシュコードのリストを読めない: {path}: {reason}", r_action(path, guidance))


def r3(path, line_no, line, guidance=None):
    return err(f"メッシュコードのリストの {line_no} 行目が 4 桁の数字でない: {path}: {line}", r_action(path, guidance))


# LLD 2.1.3 のメッシュの読み方のテストベクトル MV-01〜MV-21。結果は ('ok', 集合)・('err', 行番号, 行)・('utf8',)。
FULLWIDTH_5339 = "\uff15\uff13\uff13\uff19"  # 全角の数字の 5339
MESH_VECTORS = (
    ("MV-01", b"5339\n", ("ok", {"5339"})),
    ("MV-02", b" 5339 \r\n\t5340\n", ("ok", {"5339", "5340"})),
    ("MV-03", b"\xef\xbb\xbf5339\n", ("ok", {"5339"})),
    ("MV-04", b"# c\n\n5339\n5339\n", ("ok", {"5339"})),
    ("MV-05", b"5339", ("ok", {"5339"})),
    ("MV-06", b"#only\n  \n", ("ok", set())),
    ("MV-07", b"", ("ok", set())),
    ("MV-08", b"#a\x00b\n5339\n", ("ok", {"5339"})),
    ("MV-09", b"5339\n53a9\n5340\n12\n", ("err", 2, "53a9")),
    ("MV-10", b"5339\n\xef\xbb\xbf5340\n", ("err", 2, "﻿5340")),
    ("MV-11", b"\xef\xbb\xbf\xef\xbb\xbf5339\n", ("err", 1, "﻿5339")),
    ("MV-12", b"53\x0039\n", ("err", 1, "53\x0039")),
    ("MV-13", (FULLWIDTH_5339 + "\n").encode("utf-8"), ("err", 1, FULLWIDTH_5339)),
    ("MV-14", b"5339\r5340\n", ("err", 1, "5339\r5340")),
    ("MV-15", b"\x0b5339\n", ("err", 1, "\x0b5339")),
    ("MV-16", b"\xff\xfe", ("utf8",)),
    ("MV-17", b"\xed\xa0\x80\n", ("utf8",)),
    ("MV-18", b"#\xf4\x90\x80\x80\n5339\n", ("utf8",)),
    ("MV-19", b"#\xf8\x88\x80\x80\x80\n5339\n", ("utf8",)),
    ("MV-20", b"#\xc0\x80\n5339\n", ("utf8",)),
    ("MV-21", b" # c\n5339\n", ("ok", {"5339"})),
)


class MeshInputTest(CommonCase):
    """メッシュの読み込みと入力ファイルの開き方（UT-common-012・013・014・038・039・043・046）。"""

    def mesh_file(self, tmp, content, name="m.txt"):
        return self.write_config(tmp, content, name)

    def stops(self, fn, *args):
        """sys.exit で止まることを確かめ、(終了コード, 標準出力, 標準エラー出力) を返す。"""
        return self.call_stopping(fn, *args)

    def chdir(self, path):
        old = os.getcwd()
        self.addCleanup(os.chdir, old)
        os.chdir(path)

    def test_ut_common_012(self):  # trace: UT-common-012
        tmp = self.tmpdir()
        self.assertEqual(common.read_mesh_arg("5339"), {"5339"})
        self.assertEqual(common.read_mesh_arg("0123"), {"0123"})
        path = self.mesh_file(tmp, " 5339 \r\n\t5340\n\n# c\n5339\n\n")
        self.assertEqual(common.read_mesh_arg(path), {"5339", "5340"})
        near, far = self.tmpdir(), self.tmpdir()
        self.mesh_file(near, "5339\n", "rel.txt")
        self.mesh_file(far, "5340\n", "rel.txt")
        self.chdir(near)
        self.assertEqual(common.read_mesh_arg("rel.txt"), {"5339"})

    def test_ut_common_013(self):  # trace: UT-common-013
        tmp = self.tmpdir()
        action_a = MESH_ACTION_A
        missing = os.path.join(tmp, "no-such.txt")
        folder = os.path.join(tmp, "folder")
        os.mkdir(folder)
        bad = self.mesh_file(tmp, "5339\nxx\n5340\nyy\n", "bad.txt")
        wide = self.mesh_file(tmp, "5340\n" + FULLWIDTH_5339 + "\n", "wide.txt")
        empty = self.mesh_file(tmp, "# c\n\n  \n", "empty.txt")
        cases = (
            ("a", "", err("--mesh の値が空", action_a)),
            ("b", missing, a2(missing)),
            ("c", folder, a3(folder, "Is a directory")),
            ("d", bad, a4(bad, 2, "xx")),
            ("e", wide, a4(wide, 2, FULLWIDTH_5339)),
            ("f", empty, a5(empty)),
        )
        for name, value, want in cases:
            with self.subTest(case=name):
                code, out, err_ = self.stops(common.read_mesh_arg, value)
                self.assertEqual((code, out), (2, ""))
                self.assertEqual(err_, want)
        work = self.tmpdir()
        self.chdir(work)
        with self.subTest(case="g-i"):
            code, out, err_ = self.stops(common.read_mesh_arg, "533")
            self.assertEqual((code, out), (2, ""))
            self.assertEqual(err_, a2(os.path.join(work, "533")))
        with self.subTest(case="g-ii"):
            self.mesh_file(work, "5339\n", "533")
            self.assertEqual(common.read_mesh_arg("533"), {"5339"})

    def test_ut_common_014(self):  # trace: UT-common-014
        tmp = self.tmpdir()
        good = self.mesh_file(tmp, "5339\n5340\n", "good.txt")
        empty = self.mesh_file(tmp, "", "empty.txt")
        bad = self.mesh_file(tmp, "5339\nzz\n", "bad.txt")
        missing = os.path.join(tmp, "none.txt")
        folder = os.path.join(tmp, "folder")
        os.mkdir(folder)
        self.assertEqual(common.read_mesh_list_file(good, "G"), {"5339", "5340"})
        self.assertEqual(common.read_mesh_list_file(empty, None), set())
        cases = (
            ("c", missing, "案内", r1(missing, "案内")),
            ("d", missing, None, r1(missing)),
            ("e", bad, None, r3(bad, 2, "zz")),
            ("f", folder, None, r2(folder, "Is a directory")),
        )
        for name, path, guidance, want in cases:
            with self.subTest(case=name):
                code, out, err_ = self.stops(common.read_mesh_list_file, path, guidance)
                self.assertEqual((code, out), (1, ""))
                self.assertEqual(err_, want)
        with self.subTest(case="g"):
            # LLD 2.1.3: path は渡したまま開く。リンクの先の親（..）は abspath で畳むと別のファイルになる
            near, far = self.tmpdir(), self.tmpdir()
            os.mkdir(os.path.join(far, "sub"))
            os.symlink(os.path.join(far, "sub"), os.path.join(near, "link"))
            self.mesh_file(near, "5339\n", "list.txt")
            self.mesh_file(far, "5340\n", "list.txt")
            via = os.path.join(near, "link", "..", "list.txt")
            self.assertEqual(common.read_mesh_list_file(via, None), {"5340"})

    def test_ut_common_038(self):  # trace: UT-common-038
        tmp = self.tmpdir()
        bom = b"\xef\xbb\xbf"
        d = os.path.join(tmp, "data")
        config = self.write_config(tmp, bom + f"[paths]\ndata_dir = {d}\n".encode())
        self.assertEqual(self.load_ok(config).values["data_dir"].value, d)
        mesh = self.mesh_file(tmp, bom + b"5339\n", "arg.txt")
        self.assertEqual(common.read_mesh_arg(mesh), {"5339"})
        lst = self.mesh_file(tmp, bom + b"5339\n", "list.txt")
        self.assertEqual(common.read_mesh_list_file(lst, None), {"5339"})

    def test_ut_common_039(self):  # trace: UT-common-039
        tmp = self.tmpdir()
        path = self.mesh_file(tmp, b"\xff\xfe")
        code, out, err_ = self.stops(common.read_mesh_arg, path)
        self.assertEqual((code, out), (2, ""))
        self.assertEqual(err_, a3(path, "UTF-8 として読めない"))
        code, out, err_ = self.stops(common.read_mesh_list_file, path, None)
        self.assertEqual((code, out), (1, ""))
        self.assertEqual(err_, r2(path, "UTF-8 として読めない"))

    def test_ut_common_043(self):  # trace: UT-common-043
        tmp = self.tmpdir()
        for mv, content, want in MESH_VECTORS:
            path = self.mesh_file(tmp, content, f"{mv}.txt")
            with self.subTest(mv=mv, fn="read_mesh_arg"):
                if want[0] == "ok" and want[1]:
                    self.assertEqual(common.read_mesh_arg(path), want[1])
                    continue
                code, out, err_ = self.stops(common.read_mesh_arg, path)
                self.assertEqual((code, out), (2, ""))
                if want[0] == "ok":
                    self.assertEqual(err_, a5(path))
                elif want[0] == "err":
                    self.assertEqual(err_, a4(path, want[1], want[2]))
                else:
                    self.assertEqual(err_, a3(path, "UTF-8 として読めない"))
            with self.subTest(mv=mv, fn="read_mesh_list_file"):
                if want[0] == "ok":
                    self.assertEqual(common.read_mesh_list_file(path, None), want[1])
                    continue
                code, out, err_ = self.stops(common.read_mesh_list_file, path, None)
                self.assertEqual((code, out), (1, ""))
                if want[0] == "err":
                    self.assertEqual(err_, r3(path, want[1], want[2]))
                else:
                    self.assertEqual(err_, r2(path, "UTF-8 として読めない"))

    # --- UT-common-046: 入力ファイルの開き方（子で関数を 1 つ呼ぶ。start_log は呼ばない） ---

    FUNCS = ("load_config", "read_mesh_arg", "read_mesh_list_file")

    def place(self, kind, func):
        """入力の置き方（UT 1.2）で <名前> を置き、(渡すパス, 一時のディレクトリ) を返す。入力ごとに作り直す。"""
        tmp = self.tmpdir()
        content = f"[paths]\ndata_dir = {tmp}/data\n" if func == "load_config" else "5339\n"
        if kind == "permission":
            os.mkdir(os.path.join(tmp, "locked"))
            path = self.write_config(os.path.join(tmp, "locked"), content, "c.ini")
            os.chmod(os.path.join(tmp, "locked"), 0o000)
            self.addCleanup(os.chmod, os.path.join(tmp, "locked"), 0o755)
        elif kind == "pipe":
            path = os.path.join(tmp, "c.ini")
            os.mkfifo(path)
        elif kind == "enotdir":
            self.write_config(tmp, "plain", "plain")
            path = os.path.join(tmp, "plain", "c.ini")
        else:
            os.mkdir(os.path.join(tmp, "real"))
            self.write_config(os.path.join(tmp, "real"), content, "c.ini")
            path = os.path.join(tmp, "c.ini")
            os.symlink(os.path.join(tmp, "real", "c.ini"), path)
        return path, tmp

    def call_in_child(self, func, path, default_path=None):
        call = {
            "load_config": f"common.load_config({path!r}, ('data_dir', 'log_dir'), ('data_dir',))",
            "read_mesh_arg": f"common.read_mesh_arg({path!r})",
            "read_mesh_list_file": f"common.read_mesh_list_file({path!r}, None)",
        }[func]
        patch = f"common.DEFAULT_CONFIG_PATH = {default_path!r}\n" if default_path else ""
        out = "r.values['data_dir'].value" if func == "load_config" else "sorted(r)"
        prog = f"import common, sys\n{patch}r = {call}\nprint({out})\n"
        return self.run_child(prog)

    def expect_stop(self, func, path, code, text):
        res = self.call_in_child(func, path)
        self.assertEqual(res.returncode, code, res.stderr)
        self.assertEqual(res.stdout, b"")
        self.assertEqual(res.stderr.decode("utf-8"), text)

    def test_ut_common_046(self):  # trace: UT-common-046
        stop_codes = {"load_config": 2, "read_mesh_arg": 2, "read_mesh_list_file": 1}
        for kind in ("permission", "pipe", "enotdir"):
            for func in self.FUNCS:
                with self.subTest(kind=kind, func=func):
                    if kind == "permission" and os.geteuid() == 0:
                        self.skipTest("root は権限の拒否を受けない")
                    path, tmp = self.place(kind, func)
                    reason = {"permission": "Permission denied", "pipe": "通常のファイルでない"}.get(kind)
                    if kind == "enotdir":
                        text = {
                            "load_config": cf1(path, False),
                            "read_mesh_arg": a2(path),
                            "read_mesh_list_file": r1(path),
                        }[func]
                    else:
                        text = {
                            "load_config": cf2(path, reason),
                            "read_mesh_arg": a3(path, reason),
                            "read_mesh_list_file": r2(path, reason),
                        }[func]
                    self.expect_stop(func, path, stop_codes[func], text)
        with self.subTest(kind="permission", func="load_config", default=True):
            if os.geteuid() == 0:
                self.skipTest("root は権限の拒否を受けない")
            path, tmp = self.place("permission", "load_config")
            res = self.call_in_child("load_config", path, default_path=path)
            self.assertEqual(res.returncode, 2, res.stderr)
            self.assertEqual(res.stdout, b"")
            self.assertEqual(res.stderr.decode("utf-8"), cf2(path, "Permission denied"))
        for func in self.FUNCS:
            with self.subTest(kind="link", func=func):
                path, tmp = self.place("link", func)
                res = self.call_in_child(func, path)
                self.assertEqual(res.returncode, 0, res.stderr)
                want = f"{tmp}/data\n" if func == "load_config" else "['5339']\n"
                self.assertEqual(res.stdout.decode("utf-8"), want)


class LockTest(CommonCase):
    """acquire_lock（子のプロセス 3 つ。UT-common-024）。"""

    def test_ut_common_024(self):  # trace: UT-common-024
        tmp = self.tmpdir()
        logs = os.path.join(tmp, "logs")
        config = self.write_config(tmp, f"[paths]\ndata_dir = {tmp}\nlog_dir = {logs}\n")
        lock = os.path.join(tmp, "findsummits.lock")
        keys = "('data_dir', 'log_dir')"
        first = (
            "import common, sys\n"
            f"config = common.load_config({config!r}, {keys}, ('data_dir',))\n"
            "common.acquire_lock(config.values['data_dir'].value)\n"
            "print('LOCKED', flush=True)\n"
            "sys.stdin.read()\n"
        )
        proc, deadline = self.spawn_child(first, stdin=subprocess.PIPE)

        def finish_first():
            """どこで失敗しても 1 つ目の子を終わらせる（標準入力を閉じて回収。回収済みなら何もしない）。"""
            if proc.returncode is not None:
                return
            if proc.stdin and not proc.stdin.closed:
                proc.stdin.close()
            proc.wait(timeout=RECOVER_LIMIT)

        self.addCleanup(finish_first)
        self.assertEqual(self.read_line(proc), b"LOCKED\n")

        def second_prog(config_path):
            return (
                self.child_prelude(config_path)
                + "common.acquire_lock(config.values['data_dir'].value)\n"
                + "common.start_log(config.values['log_dir'].value, config, 'ut024', sys.argv[1:], start)\n"
            )

        started = time.monotonic()
        res2 = self.run_child(second_prog(config))
        self.assertLess(time.monotonic() - started, CHILD_LIMIT)
        self.assertEqual(res2.returncode, 1, res2.stderr)
        self.assertEqual(res2.stdout, b"")
        self.assertEqual(
            res2.stderr.decode("utf-8"),
            err(f"同じデータ置き場で別のコマンドが動いている: {lock}", "動いているコマンドが終わってから起動し直す"),
        )
        self.assertFalse(os.path.exists(logs))

        tmp3 = self.tmpdir()
        no_data = os.path.join(tmp3, "nodata")
        logs3 = os.path.join(tmp3, "logs")
        config3 = self.write_config(tmp3, f"[paths]\ndata_dir = {no_data}\nlog_dir = {logs3}\n")
        res3 = self.run_child(second_prog(config3))
        self.assertEqual(res3.returncode, 1, res3.stderr)
        self.assertEqual(res3.stdout, b"")
        self.assertEqual(
            res3.stderr.decode("utf-8"),
            err(
                f"ロックファイルを開けないか、ロックを掛けられない: {os.path.join(no_data, 'findsummits.lock')}"
                ": No such file or directory",
                "設定ファイルの data_dir と、そのディレクトリの書き込みの権限を確かめる",
            ),
        )
        self.assertFalse(os.path.exists(logs3))

        proc.stdin.close()
        res1 = self.collect_child(proc, deadline)
        self.assertEqual(res1.returncode, 0, res1.stderr)
        self.assertTrue(os.path.exists(lock))


if __name__ == "__main__":
    unittest.main()
