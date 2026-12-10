"""scripts/check_cols.py の単体テスト（UT 7.4 コル充足判定）のケース 001〜011。

期待値は LLD 2.1.4・2.2・7.1.4・7.4 と UT 7.4 から写した値で、check_cols の定数や出力から写していない。
"""

import contextlib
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
check_cols = importlib.import_module("check_cols")
cmp5_common = importlib.import_module("cmp5_common")
common = importlib.import_module("common")

CHILD_LIMIT = 60.0  # 子が終わるのを待つ上限（秒。UT 1.2「待ちの上限」）
RECOVER_LIMIT = 5.0  # 止めた後の回収の上限（秒）
TIME_RE = r"\d{4}-\d{2}-\d{2}T\d{2}:\d{2}:\d{2}[+-]\d{2}:\d{2}"

KA1_ACTION = "check_cols は run_pipeline が起動する内部の起動口。使える名前は --config・--n（値は次の引数で渡す）"

# UT 7.4 の「merged_peak.csv の行」（13 列）
NAMES = (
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
HEADER = ",".join(NAMES)
KEY_INDEX = NAMES.index("key_col_resolved")
TAIL_FALSE = "1500.00,0.00000000,0.00000000,,,false,1,3-5338,1,9,unstable"
TAIL_TRUE = "1500.00,35.34308245,138.74884844,1000.00,500.00,true,20,3-5338,1,9,unstable"
R1 = f"35.36058364,138.73168230,{TAIL_FALSE}"
R2 = f"35.36058364,138.72739077,{TAIL_TRUE}"
R3 = f"35.32557747,138.72739077,{TAIL_FALSE}"
R4 = R1
R5 = "35.40000000,138.80000000,abc" + TAIL_FALSE.removeprefix("1500.00")

LIST_HEADER = "peak_lat,peak_lon\n"
PREV_LIST = LIST_HEADER + "35.00000000,139.00000000\n"
LIST_R = (
    LIST_HEADER
    + "35.36058364,138.73168230\n35.32557747,138.72739077\n35.36058364,138.73168230\n35.40000000,138.80000000\n"
)


def redo_phase2(opt: str) -> str:
    return (
        f"止まったときと同じ起動の形で scripts/run_pipeline.sh{opt} を起動し直し、フェーズ2 からやり直す"
        "（通しで止まったなら --phase なし、--phase 2 で止まったなら --phase 2。--mesh を付けていたなら同じ値を付ける）"
    )


def redo_stage(n: int, opt: str) -> str:
    return (
        f"scripts/run_pipeline.sh --phase 3 --n {n}{opt} を起動し直し、"
        "その後はその段の結果の案内（未確定あり・未確定なし）に従って続ける。"
        "通しの実行に --mesh を付けていたときは、"
        f"代わりに scripts/run_pipeline.sh{opt} を同じ --mesh で --phase なしで起動し、"
        "フェーズ2 から通しでやり直す"
    )


def redo_missing(opt: str) -> str:
    return (
        "merged_peak.csv が無いので --phase 3 は起動前提条件で止まる。フェーズ2 からやり直す。"
        "通しで止まったなら同じ通し（--mesh を付けていたなら同じ値）で、"
        "--phase 3 で止まったなら --phase 2（--mesh なし）か通しで、"
        f"scripts/run_pipeline.sh{opt} を起動する"
    )


def make_tmp(test: unittest.TestCase) -> str:
    """一時のディレクトリを作って絶対パスを返す。テストの後に消す。"""
    tmp = tempfile.TemporaryDirectory()
    test.addCleanup(tmp.cleanup)
    return os.path.abspath(tmp.name)


def write_file(path: str, data: bytes | str) -> str:
    """ファイルを書いてパスを返す。str は UTF-8 で、改行を変えずに書く。"""
    Path(path).write_bytes(data.encode("utf-8") if isinstance(data, str) else data)
    return path


def merged_text(*rows: str) -> str:
    return HEADER + "\n" + "".join(r + "\n" for r in rows)


def err_lines(what: str, action: str) -> str:
    return f"ERROR: {what}\n対処: {action}\n"


def kl1(n: int, peaks: int) -> str:
    return f"結果の要約: N={n}、ピーク {peaks}、未確定のピーク 0。key_col_unresolved_peaks-{n}.csv は書いていない"


def kl2(n: int, peaks: int, unresolved: int, list_path: str) -> str:
    return f"結果の要約: N={n}、ピーク {peaks}、未確定のピーク {unresolved}、書いたリスト {list_path}"


def kl3(n: int, peaks: int, unresolved: int, state: str | None = None) -> str:
    state = state or f"key_col_unresolved_peaks-{n}.csv は書いていない"
    return f"結果の要約: 途中で止まった（N={n}、読んだピーク {peaks}、そのうち未確定 {unresolved}）。{state}"


def assert_l3(test: unittest.TestCase, line: str, code: int, signame: str | None = None):
    how = f"（{signame} を受けて止まった）" if signame else ""
    pattern = rf"^終了: 終了コード {code}{re.escape(how)}、終了時刻 {TIME_RE}、所要時間 \d+\.\d{{3}} 秒$"
    test.assertRegex(line, pattern)


def error_lines(text: str) -> list[str]:
    return [x for x in text.splitlines() if x.startswith("ERROR:")]


class SameProcessTest(unittest.TestCase):
    """UT 7.4 の「同じプロセス」。"""

    def setUp(self):
        check_cols._config_opt = ""
        check_cols._replacing = False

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
        self.assertEqual(err, err_lines(what, action))
        return out


def peak_row(lat: str, lon: str, resolved: str, line_no: int) -> "cmp5_common.MergedPeakRow":
    return cmp5_common.MergedPeakRow(
        "/m.csv", line_no, {"peak_lat": lat, "peak_lon": lon, "key_col_resolved": resolved}
    )


class ParseArgsTest(SameProcessTest):
    def test_ut_check_cols_001(self):  # trace: UT-check_cols-001
        cases = (
            ("a", ["--config", "/a.ini", "--n", "3"], check_cols._Args("/a.ini", 3)),
            ("b", ["--n", "6", "--config", "/a.ini"], check_cols._Args("/a.ini", 6)),
        )
        for label, argv, want in cases:
            with self.subTest(label):
                got = self.assert_returns(check_cols._parse_args, argv)
                self.assertEqual(got, want)
                self.assertEqual(got.config, want.config)
                self.assertEqual(got.n, want.n)
                self.assertIsInstance(got.n, int)

    def test_ut_check_cols_002(self):  # trace: UT-check_cols-002
        def unknown(arg):
            return f"check_cols の知らない引数: {arg}", KA1_ACTION

        def missing(option):
            return f"{option} の値が無い", f"{option} の後に値を渡す"

        def twice(option):
            return f"{option} を 2 回渡した", f"{option} は 1 回だけ渡す"

        def relative(value):
            return f"--config のパスが絶対パスでない: {value}", "--config に設定ファイルの絶対パスを渡す"

        def bad_n(value):
            return f"--n の値が 3・4・5・6 のどれでもない: {value}", "--n に 3・4・5・6 のどれかを渡す"

        no_n = ("--n が無い", "--n と生成段階タグ（3・4・5・6 のどれか）を渡す")
        base = ["--config", "/a", "--n", "3"]
        cases = [
            ("a", [], ("--config が無い", "--config と設定ファイルの絶対パスを渡す")),
            ("b", ["--config", "/a", "--n"], missing("--n")),
            ("c", ["--config", "a.ini", "--n", "3"], relative("a.ini")),
            ("d", ["--config", "/a", "--n", "3", "--n", "4"], twice("--n")),
            ("e", ["--config", "/a", "--n", "3", "--mesh", "5338"], unknown("--mesh")),
            ("f", ["--config", "/a", "--n=3"], unknown("--n=3")),
            ("g", ["--config", "/a"], no_n),
        ]
        shown = (("2", "2"), ("7", "7"), ("03", "03"), ("+3", "+3"), (" 3", "' 3'"), ("3 ", "'3 '"), ("", "''"))
        for v, quoted in shown:
            cases.append((f"h:{v!r}", ["--config", "/a", "--n", v], bad_n(quoted)))
        cases += [
            ("i", ["--n", "x", "--config", "a.ini"], relative("a.ini")),
            ("j", ["--n", "--config", "--config", "/a"], bad_n("--config")),
            ("k", ["x"], unknown("x")),
            ("l", [*base, "--help"], unknown("--help")),
            ("m", [*base, "--"], unknown("--")),
            ("n", [*base, ""], unknown("''")),
            ("o", [*base, "--config", "/b"], twice("--config")),
            ("p", ["--n", "3", "--config", "/a", "--config"], twice("--config")),
            ("q", ["--config", "", "--n", "3"], relative("''")),
        ]
        for label, argv, (what, action) in cases:
            with self.subTest(label):
                out = self.assert_stops(check_cols._parse_args, (argv,), 2, what, action)
                self.assertEqual(out, "")


class CollectTest(SameProcessTest):
    def test_ut_check_cols_003(self):  # trace: UT-check_cols-003
        rows = [
            peak_row("35.36058364", "138.73168230", "false", 2),
            peak_row("35.36058364", "138.72739077", "true", 3),
            peak_row("35.32557747", "138.72739077", "false", 4),
            peak_row("35.36058364", "138.73168230", "false", 5),
            peak_row("35.40000000", "138.80000000", "false", 6),
        ]
        with self.subTest("a"):
            got = self.assert_returns(check_cols.collect_unresolved, rows)
            want = [
                ("35.36058364", "138.73168230"),
                ("35.32557747", "138.72739077"),
                ("35.36058364", "138.73168230"),
                ("35.40000000", "138.80000000"),
            ]
            self.assertEqual(got, want)
            self.assertIsInstance(got, list)
        with self.subTest("b"):
            got = self.assert_returns(check_cols.collect_unresolved, [])
            self.assertEqual(got, [])
            self.assertIsInstance(got, list)


class WriteTest(SameProcessTest):
    def prepare(self, tmp: str) -> str:
        """results/ を作り、前のリストと前の起動の .tmp を置く。results のパスを返す。"""
        results = os.path.join(tmp, "results")
        os.makedirs(results)
        write_file(os.path.join(results, "key_col_unresolved_peaks-4.csv"), PREV_LIST)
        write_file(os.path.join(results, "key_col_unresolved_peaks-4.csv.tmp"), "x")
        return results

    def test_ut_check_cols_004(self):  # trace: UT-check_cols-004
        with self.subTest("a"):
            tmp = make_tmp(self)
            results = self.prepare(tmp)
            pairs = [("35.36058364", "138.73168230"), ("+35.1", "035.10")]
            self.assert_returns(check_cols.write_unresolved_list, pairs, 4, results)
            self.assertEqual(
                Path(results, "key_col_unresolved_peaks-4.csv").read_bytes(),
                b"peak_lat,peak_lon\n35.36058364,138.73168230\n+35.1,035.10\n",
            )
            self.assertFalse(os.path.exists(os.path.join(results, "key_col_unresolved_peaks-4.csv.tmp")))
            self.assertIs(check_cols._replacing, True)
        with self.subTest("b"):
            check_cols._replacing = False
            tmp = make_tmp(self)
            results = self.prepare(tmp)
            self.assert_returns(check_cols.write_unresolved_list, [], 5, results)
            self.assertEqual(Path(results, "key_col_unresolved_peaks-5.csv").read_bytes(), b"peak_lat,peak_lon\n")
            self.assertIs(check_cols._replacing, True)
        with self.subTest("c"):
            check_cols._replacing = False
            tmp = make_tmp(self)
            self.prepare(tmp)
            os.makedirs(os.path.join(tmp, "real", "child"))
            os.symlink(os.path.join(tmp, "real", "child"), os.path.join(tmp, "link"))
            os.makedirs(os.path.join(tmp, "real", "results"))
            out_dir = os.path.join(tmp, "link", "..", "results")
            self.assert_returns(check_cols.write_unresolved_list, [("35.36058364", "138.73168230")], 6, out_dir)
            self.assertEqual(
                Path(tmp, "real", "results", "key_col_unresolved_peaks-6.csv").read_bytes(),
                b"peak_lat,peak_lon\n35.36058364,138.73168230\n",
            )
            self.assertFalse(os.path.exists(os.path.join(tmp, "results", "key_col_unresolved_peaks-6.csv")))
            self.assertFalse(os.path.exists(os.path.join(tmp, "results", "key_col_unresolved_peaks-6.csv.tmp")))
            self.assertIs(check_cols._replacing, True)

    def test_ut_check_cols_005(self):  # trace: UT-check_cols-005
        pairs = [("35.36058364", "138.73168230")]
        reasons = {
            "a": "No such file or directory",
            "b": "Is a directory",
            "c": "No space left on device",
            "d": "No space left on device",
            "e": "No space left on device",
            "f": "Not a directory",
            "g": "No such file or directory",
        }
        for label in "abcdefg":
            with self.subTest(label):
                check_cols._replacing = False
                tmp = make_tmp(self)
                real_results = os.path.join(tmp, "results")
                # (g) は out_dir に `<tmp>/link/../results` を渡す（リンクをたどると <tmp>/real/results で、作らない）
                results = os.path.join(tmp, "link", "..", "results") if label == "g" else real_results
                n = 3 if label == "e" else 4
                path = os.path.join(results, f"key_col_unresolved_peaks-{n}.csv")
                tmp_path = path + ".tmp"
                patches = []
                if label == "b":
                    os.makedirs(path)
                elif label in "cde":
                    os.makedirs(results)
                    patches.append(mock.patch("os.fsync", side_effect=OSError(28, "No space left on device")))
                    if label == "d":
                        patches.append(mock.patch("os.remove", side_effect=OSError(13, "Permission denied")))
                elif label == "f":
                    write_file(results, "")
                elif label == "g":
                    os.makedirs(real_results)
                    os.makedirs(os.path.join(tmp, "real", "child"))
                    os.symlink(os.path.join(tmp, "real", "child"), os.path.join(tmp, "link"))
                what = f"key_col_unresolved_peaks-{n}.csv を書けない: {path}: {reasons[label]}"
                redo = redo_phase2("") if label == "e" else redo_stage(4, "")
                action = f"{results} の空きと権限を確かめてから、{redo}"
                if label == "d":
                    what += f"。書きかけのリストも消せなかった: {tmp_path}: Permission denied"
                    action = f"{tmp_path} を消し、{action}"
                with contextlib.ExitStack() as stack:
                    for p in patches:
                        stack.enter_context(p)
                    out = self.assert_stops(check_cols.write_unresolved_list, (pairs, n, results), 1, what, action)
                self.assertEqual(out, "")
                if label == "c":
                    self.assertFalse(os.path.exists(path))
                    self.assertFalse(os.path.exists(tmp_path))
                if label == "d":
                    self.assertTrue(os.path.exists(tmp_path))
                    self.assertFalse(os.path.exists(path))
                if label == "g":
                    self.assertFalse(os.path.exists(os.path.join(real_results, "key_col_unresolved_peaks-4.csv")))
                    self.assertFalse(os.path.exists(os.path.join(real_results, "key_col_unresolved_peaks-4.csv.tmp")))
                self.assertIs(check_cols._replacing, False)


# ---- 子のプロセス（UT 7.4 の 006〜011） ----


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


# UT 7.4 の「書き込みの失敗のドライバ」（<scripts>・<ini>・<list_tmp>・<mode> を埋める）
DRIVER = """\
import builtins, errno, os, sys
sys.path.insert(0, @scripts@)
sys.argv = ['check_cols.py', '--config', @ini@, '--n', '4']
real_open = builtins.open
real_remove = os.remove

class Writer:
    def __init__(self, f):
        self.f = f
        self.lines = 0
    def write(self, s):
        if @mode@ == 'c':
            return self.f.write(s)
        part = ''.join(s.splitlines(keepends=True)[:2 - self.lines])
        self.f.write(part)
        self.f.flush()
        self.lines += part.count('\\n')
        if self.lines == 2:
            raise OSError(errno.ENOSPC, 'No space left on device')
        return len(s)
    def writelines(self, lines):
        for line in lines:
            self.write(line)
    def flush(self):
        self.f.flush()
        if @mode@ == 'c':
            raise OSError(errno.ENOSPC, 'No space left on device')
    def __enter__(self):
        return self
    def __exit__(self, *exc):
        self.f.close()
        return False
    def __getattr__(self, name):
        return getattr(self.f, name)

def fake_open(path, *args, **kwargs):
    f = real_open(path, *args, **kwargs)
    return Writer(f) if str(path) == @list_tmp@ else f

def fake_remove(path, *args, **kwargs):
    if @mode@ == 'b' and str(path) == @list_tmp@:
        raise OSError(errno.EACCES, 'Permission denied')
    return real_remove(path, *args, **kwargs)

builtins.open = fake_open
os.remove = fake_remove
import check_cols
check_cols.main()
"""


class Tree:
    """一時のソースツリー <tmp>/src と、設定・データ・作業の置き場（UT 7.4 の「子のプロセス」）。"""

    def __init__(self, test: unittest.TestCase):
        self.test = test
        self.tmp = make_tmp(test)
        tmp = self.tmp
        os.makedirs(f"{tmp}/src/scripts")
        for name in ("check_cols.py", "common.py", "cmp5_common.py"):
            shutil.copy(ROOT / "scripts" / name, f"{tmp}/src/scripts/{name}")
        write_file(f"{tmp}/c.ini", f"[paths]\ndata_dir = {tmp}/data\nlog_dir = {tmp}/logs\n")
        os.makedirs(f"{tmp}/data/results")
        os.makedirs(f"{tmp}/work")

    @property
    def results(self) -> str:
        return f"{self.tmp}/data/results"

    @property
    def merged_path(self) -> str:
        return f"{self.results}/merged_peak.csv"

    def list_path(self, n: int = 4) -> str:
        return f"{self.results}/key_col_unresolved_peaks-{n}.csv"

    @property
    def opt(self) -> str:
        return " --config " + shlex.quote(f"{self.tmp}/c.ini")

    def put_merged(self, *rows: str):
        write_file(self.merged_path, merged_text(*rows))

    def run(self, *args: str) -> tuple[int, str, str]:
        return run_proc(
            self.test,
            [sys.executable, f"{self.tmp}/src/scripts/check_cols.py", "--config", f"{self.tmp}/c.ini", *args],
            f"{self.tmp}/work",
        )

    def run_failing_writer(self, mode: str) -> tuple[int, str, str]:
        program = DRIVER
        for key, value in (
            ("scripts", f"{self.tmp}/src/scripts"),
            ("ini", f"{self.tmp}/c.ini"),
            ("list_tmp", self.list_path() + ".tmp"),
            ("mode", mode),
        ):
            program = program.replace(f"@{key}@", repr(value))
        return run_proc(self.test, [sys.executable, "-c", program], f"{self.tmp}/work")

    def run_patched(self, patch: str) -> tuple[int, str, str]:
        """UT 7.4 の 011 のドライバを -c で起動する。"""
        program = (
            "import sys\n"
            f"sys.path.insert(0, {self.tmp + '/src/scripts'!r})\n"
            f"sys.argv = ['check_cols.py', '--config', {self.tmp + '/c.ini'!r}, '--n', '4']\n"
            "import errno, os, signal, check_cols\n"
            f"{patch}\n"
            "check_cols.main()\n"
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


def drop_key_col(row: str) -> str:
    cols = row.split(",")
    del cols[KEY_INDEX]
    return ",".join(cols)


def with_col(row: str, index: int, value: str) -> str:
    cols = row.split(",")
    cols[index] = value
    return ",".join(cols)


class MainTest(unittest.TestCase):
    def assert_no_warning(self, out: str, err: str, log: list[str]):
        for text in (out.splitlines(), err.splitlines(), log):
            self.assertEqual([x for x in text if x.startswith("WARNING:")], [])

    def test_ut_check_cols_006(self):  # trace: UT-check_cols-006
        t = Tree(self)
        t.put_merged(R1, R2, R3, R4, R5)
        write_file(t.list_path(), PREV_LIST)
        code, out, err = t.run("--n", "4")
        self.assertEqual(code, 3, err)
        self.assertEqual(Path(t.list_path()).read_bytes(), LIST_R.encode("utf-8"))
        log = t.log_lines()
        self.assertEqual(log[-2], kl2(4, 5, 4, t.list_path()))
        assert_l3(self, log[-1], 3)
        self.assert_no_warning(out, err, log)

    def test_ut_check_cols_007(self):  # trace: UT-check_cols-007
        for label, rows, peaks in (("a", (R2,), 1), ("b", (), 0), ("c", (R2,), 1)):
            with self.subTest(label):
                t = Tree(self)
                t.put_merged(*rows)
                if label == "c":
                    write_file(t.list_path(), PREV_LIST)
                code, out, err = t.run("--n", "4")
                self.assertEqual(code, 0, err)
                if label == "c":
                    self.assertEqual(Path(t.list_path()).read_bytes(), PREV_LIST.encode("utf-8"))
                else:
                    self.assertFalse(os.path.exists(t.list_path()))
                log = t.log_lines()
                self.assertEqual(log[-2], kl1(4, peaks))
                assert_l3(self, log[-1], 0)
                self.assert_no_warning(out, err, log)

    def test_ut_check_cols_008(self):  # trace: UT-check_cols-008
        header_wo = ",".join(NAMES[:KEY_INDEX] + NAMES[KEY_INDEX + 1 :])
        # (内容, 1 行目の記号と値の組み立て, 読んだピーク数)
        cases = {
            "a": (None, "MP1", 0),
            "b": (
                header_wo + "\n" + drop_key_col(R1) + "\n" + drop_key_col(R3) + "\n",
                "MP3 見出しに列 key_col_resolved が無い",
                0,
            ),
            "c": (b"", "MP3 見出しの行が無い", 0),
            "d": (
                merged_text(R1, with_col(R3, KEY_INDEX, "TRUE")),
                "MP3 3 行目の key_col_resolved が true か false でない: TRUE",
                1,
            ),
            "e": (merged_text(R1, with_col(R3, 0, "abc")), "MP3 3 行目の peak_lat が 座標として読めない: abc", 1),
            "f": ("dir", "MP2 Is a directory", 0),
        }
        for label, (content, kind, peaks) in cases.items():
            for n in (3, 5):
                with self.subTest(f"{label}-{n}"):
                    t = Tree(self)
                    if content == "dir":
                        os.makedirs(t.merged_path)
                    elif content is not None:
                        write_file(t.merged_path, content)
                    code, _, err = t.run("--n", str(n))
                    self.assertEqual(code, 1, err)
                    symbol, _, detail = kind.partition(" ")
                    if symbol == "MP1":
                        what = f"merged_peak.csv が無い: {t.merged_path}"
                    elif symbol == "MP2":
                        what = f"merged_peak.csv を読めない: {t.merged_path}: {detail}"
                    else:
                        what = f"merged_peak.csv の書式が違う: {t.merged_path}: {detail}"
                    if n == 3:
                        action = redo_phase2(t.opt)
                    elif label == "a":
                        action = redo_missing(t.opt)
                    else:
                        action = redo_stage(n, t.opt)
                    self.assertEqual(err, err_lines(what, action))
                    for other in (3, 5):
                        self.assertFalse(os.path.exists(t.list_path(other)))
                        self.assertFalse(os.path.exists(t.list_path(other) + ".tmp"))
                    log = t.log_lines()
                    self.assertEqual(log[-4:-1], [f"ERROR: {what}", f"対処: {action}", kl3(n, peaks, peaks)])
                    assert_l3(self, log[-1], 1)
        self.check_008_g()

    def check_008_g(self):
        """UT-check_cols-008 の (g): 引用の要る設定ファイルのパスを `{config_opt}` に入れる。"""
        with self.subTest("g-5"):
            t = Tree(self)
            os.makedirs(f"{t.tmp}/a b")
            shutil.copy(f"{t.tmp}/c.ini", f"{t.tmp}/a b/c.ini")
            conf = f"{t.tmp}/a b/c.ini"
            code, _, err = run_proc(
                self,
                [sys.executable, f"{t.tmp}/src/scripts/check_cols.py", "--config", conf, "--n", "5"],
                f"{t.tmp}/work",
            )
            self.assertEqual(code, 1, err)
            opt = " --config " + shlex.quote(conf)
            if shlex.quote(t.tmp) == t.tmp:
                self.assertEqual(opt, " --config '" + conf + "'")
            what = f"merged_peak.csv が無い: {t.merged_path}"
            action = redo_missing(opt)
            self.assertEqual(err, err_lines(what, action))
            for other in (3, 5):
                self.assertFalse(os.path.exists(t.list_path(other)))
                self.assertFalse(os.path.exists(t.list_path(other) + ".tmp"))
            log = t.log_lines()
            self.assertEqual(log[-4:-1], [f"ERROR: {what}", f"対処: {action}", kl3(5, 0, 0)])
            assert_l3(self, log[-1], 1)

    def test_ut_check_cols_009(self):  # trace: UT-check_cols-009
        for label, n in (("a", "2"), ("b", "7")):
            with self.subTest(label):
                t = Tree(self)
                code, out, err = t.run("--n", n)
                self.assertEqual(code, 2, err)
                self.assertEqual(out, "")
                what = f"--n の値が 3・4・5・6 のどれでもない: {n}"
                self.assertEqual(err, err_lines(what, "--n に 3・4・5・6 のどれかを渡す"))
                self.assertFalse(os.path.exists(f"{t.tmp}/logs"))

    def test_ut_check_cols_010(self):  # trace: UT-check_cols-010
        for mode in "abc":
            with self.subTest(mode):
                t = Tree(self)
                t.put_merged(R1, R2, R3, R4, R5)
                before = Path(t.merged_path).read_bytes()
                code, _, err = t.run_failing_writer(mode)
                self.assertEqual(code, 1, err)
                self.assertFalse(os.path.exists(t.list_path()))
                self.assertEqual(Path(t.merged_path).read_bytes(), before)
                names = sorted(os.listdir(t.results))
                what = f"key_col_unresolved_peaks-4.csv を書けない: {t.list_path()}: No space left on device"
                action = f"{t.results} の空きと権限を確かめてから、{redo_stage(4, t.opt)}"
                if mode == "b":
                    self.assertEqual(names, ["key_col_unresolved_peaks-4.csv.tmp", "merged_peak.csv"])
                    self.assertEqual(
                        Path(t.list_path() + ".tmp").read_bytes(), b"peak_lat,peak_lon\n35.36058364,138.73168230\n"
                    )
                    what += f"。書きかけのリストも消せなかった: {t.list_path()}.tmp: Permission denied"
                    action = f"{t.list_path()}.tmp を消し、{action}"
                else:
                    self.assertEqual(names, ["merged_peak.csv"])
                self.assertEqual(err, err_lines(what, action))
                log = t.log_lines()
                self.assertEqual(log[-4:-1], [f"ERROR: {what}", f"対処: {action}", kl3(4, 5, 4)])
                assert_l3(self, log[-1], 1)

    def test_ut_check_cols_011(self):  # trace: UT-check_cols-011
        state_after = "key_col_unresolved_peaks-4.csv の置き換えに入った後に止まった（書いたかは分からない）"
        after_write = (
            "real = check_cols.write_unresolved_list\n"
            "def fake(*a, **k):\n"
            "    result = real(*a, **k)\n"
            "    os.kill(os.getpid(), signal.SIGnnn)\n"
            "    return result\n"
            "check_cols.write_unresolved_list = fake\n"
        )
        replace_fails = (
            "real_replace = os.replace\n"
            "def fake_replace(src, dst, *a, **k):\n"
            "    if os.path.basename(dst) == 'key_col_unresolved_peaks-4.csv':\n"
            "        raise OSError(errno.EIO, 'Input/output error')\n"
            "    return real_replace(src, dst, *a, **k)\n"
            "os.replace = fake_replace\n"
        )
        kill_on_remove = (
            "real_remove = os.remove\n"
            "def fake_remove(path, *a, **k):\n"
            "    real_remove(path, *a, **k)\n"
            "    if os.path.basename(str(path)) == 'key_col_unresolved_peaks-4.csv.tmp':\n"
            "        os.kill(os.getpid(), signal.SIGTERM)\n"
            "os.remove = fake_remove\n"
        )
        replace_kill = (
            "real_replace = os.replace\n"
            "def fake_replace(src, dst, *a, **k):\n"
            "    result = real_replace(src, dst, *a, **k)\n"
            "    if os.path.basename(dst) == 'key_col_unresolved_peaks-4.csv':\n"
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
                t.put_merged(R1, R2, R3, R4, R5)
                write_file(t.list_path(), PREV_LIST)
                code, _, err = t.run_patched(patch)
                self.assertEqual(code, want_code, err)
                self.assertEqual([n for n in os.listdir(t.results) if n.endswith(".tmp")], [])
                lines = t.log_lines()
                assert_l3(self, lines[-1], want_code, signame)
                if label in "abe":
                    self.assertEqual(Path(t.list_path()).read_bytes(), LIST_R.encode("utf-8"))
                    self.assertEqual(error_lines(err), [], err)
                    self.assertEqual(lines[-2], kl3(4, 5, 4, state_after))
                    continue
                self.assertEqual(Path(t.list_path()).read_bytes(), PREV_LIST.encode("utf-8"))
                if label == "c":
                    what = f"key_col_unresolved_peaks-4.csv を書けない: {t.list_path()}: Input/output error"
                    action = f"{t.results} の空きと権限を確かめてから、{redo_stage(4, t.opt)}"
                    self.assertEqual(err, err_lines(what, action))
                    self.assertEqual(lines[-4:-1], [f"ERROR: {what}", f"対処: {action}", kl3(4, 5, 4)])
                else:
                    self.assertEqual(error_lines(err), [], err)
                    self.assertEqual(lines[-2], kl3(4, 5, 4))


if __name__ == "__main__":
    unittest.main()
