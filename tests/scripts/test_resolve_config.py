"""scripts/resolve_config.py の単体テスト（UT 5.2 CMP3 resolve_config）。

期待値は LLD 5.2・2.1.2・2.1.4・2.2、UT 5.2 から導いた値で、
resolve_config や common の定数・出力から写していない。
どのケースも子のプロセスで動かす（引数の読み方と標準出力のバイト列は CMP3-INT1 が頼る起動の約束のため）。
"""

import errno
import os
import shutil
import signal
import subprocess
import sys
import tempfile
import time
import unittest
from pathlib import Path
from typing import NamedTuple

ROOT = Path(__file__).resolve().parents[2]
SCRIPT = str(ROOT / "scripts" / "resolve_config.py")
CHILD_LIMIT = 60.0  # 子の終了を待つ上限（秒。UT 1.2 の待ちの上限）
RECOVER_LIMIT = 5.0  # 止めた後の回収の上限（秒）
QUOTE_SAFE = set("ABCDEFGHIJKLMNOPQRSTUVWXYZabcdefghijklmnopqrstuvwxyz0123456789_@%+=:,./-")


class ChildResult(NamedTuple):
    returncode: int
    stdout: "bytes | None"
    stderr: "str | None"


def quote(arg):
    """LLD 2.2 の引用の決まり。"""
    if arg and all(c in QUOTE_SAFE for c in arg):
        return arg
    return "'" + arg.replace("'", "'\"'\"'") + "'"


def err(what, action):
    """ERROR の 2 行（標準エラー出力）。LLD 5.2.4・2.1.4・2.2 の表の文面に値を入れたもの。"""
    return f"ERROR: {what}\n対処: {action}\n"


def ra1(args):
    shown = " ".join(quote(a) for a in args) if args else "（引数なし）"
    return err(
        f"resolve_config の引数が違う: {shown}",
        "--config と設定ファイルの絶対パスの 2 つだけを渡す（resolve_config は run_pipeline が起動する内部の起動口）",
    )


def ra2(value):
    return err(f"--config のパスが絶対パスでない: {quote(value)}", "--config に設定ファイルの絶対パスを渡す")


def rp1(key, config_path):
    return err(
        f"設定のパスに改行がある: [paths] {key}（{config_path}）",
        f"[paths] の {key} を 1 行の絶対パスにする（行の途中の CR は値の一部として読まれる）",
    )


def rw1(reason):
    return err(
        f"設定解決の結果を標準出力に書けない: {reason}",
        "run_pipeline から起動し直す。続くときは、このメッセージを写して開発者に知らせる",
    )


def cx1(primary, primary_source, final, final_source, config_path):
    return err(
        "プロミネンス一次フィルタ閾値が最終フィルタ閾値以上: "
        f"[analysis] prominence_primary_m = {primary}（{primary_source}）、"
        f"[merge] prominence_final_m = {final}（{final_source}）（{config_path}）",
        f"[analysis] prominence_primary_m を [merge] prominence_final_m より小さくする（100 以上 {final} 未満の整数）",
    )


def cf1(config_path):
    return err(f"設定ファイルが無い: {config_path}", "--config に渡したパスを確かめる")


def cf6(section, key, value, config_path, range_text):
    return err(
        f"設定値が許容範囲の外にある: [{section}] {key} = {value}（{config_path}）",
        f"次の範囲にする: {range_text}",
    )


def cf7(section, key, config_path, range_text):
    return err(f"必須の設定が無い: [{section}] {key}（{config_path}）", f"[{section}] に {key} を書く（{range_text}）")


class ResolveCase(unittest.TestCase):
    """各テストのクラスの基底。UT 5.2 の共通の準備（子のプロセス・一時の設定）を置く。"""

    def new_tmp(self):
        """入力ごとの一時のディレクトリ <tmp>（実パス）。ケースの後に消す。"""
        path = os.path.realpath(tempfile.mkdtemp(prefix="rc-"))
        self.addCleanup(shutil.rmtree, path, True)
        return path

    def write_config(self, tmp, text):
        """一時の設定: <tmp>/config.ini を UTF-8（バイト列ならそのまま）で書き、パスを返す。"""
        path = os.path.join(tmp, "config.ini")
        data = text if isinstance(text, bytes) else text.encode("utf-8")
        with open(path, "wb") as f:
            f.write(data)
        return path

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

    def spawn(self, cmd, *, stdout=subprocess.PIPE, stderr=subprocess.PIPE, env_add=None, preexec_fn=None):
        """子を起こして（Popen, 期限）を返す。環境は親のまま（env_add を足す）。"""
        env = dict(os.environ)
        env.update(env_add or {})
        deadline = time.monotonic() + CHILD_LIMIT
        proc = subprocess.Popen(
            cmd,
            stdin=subprocess.DEVNULL,
            stdout=stdout,
            stderr=stderr,
            env=env,
            preexec_fn=preexec_fn,
            process_group=0 if preexec_fn is None else None,
        )
        self.addCleanup(self._reap, proc)
        return proc, deadline

    def collect(self, proc, deadline):
        """子の終了を deadline まで待ち、ChildResult にする。過ぎたら stop_child。"""
        try:
            out, err_ = proc.communicate(timeout=max(0.0, deadline - time.monotonic()))
        except subprocess.TimeoutExpired:
            self.stop_child(proc, "子が上限の時間内に終わらなかった")
        return ChildResult(proc.returncode, out, err_.decode("utf-8") if err_ is not None else None)

    def launch(self, args, **kw):
        """共通の準備の「子のプロセス」: resolve_config.py を <引数> で起動する。"""
        proc, deadline = self.spawn([sys.executable, SCRIPT, *args], **kw)
        return self.collect(proc, deadline)

    def default_args(self, tmp):
        return ["--config", os.path.join(tmp, "config.ini")]

    def paths_out(self, data_dir, log_dir):
        return f"data_dir={data_dir}\nlog_dir={log_dir}\n".encode()


class ResolveConfigTest(ResolveCase):
    # --- 正しい設定 ---

    def test_ut_resolve_config_001(self):  # trace: UT-resolve_config-001
        tmp = self.new_tmp()
        self.write_config(
            tmp,
            f"[paths]\ndata_dir = {tmp}/data\nlog_dir = {tmp}/logs\n"
            "[fetch]\nmax_parallel = 4\ninterval_ms = 100\nuser_agent_email = jj@example.com\n"
            "[analysis]\nprominence_primary_m = 130\nactivation_zone_drop_m = 25\ndelete_zone_max_drop_m = 250\n"
            "[merge]\nprominence_final_m = 150\n"
            "[match]\nsota_geojson_version = 3\nprovisional_code_max_prefix = B\nunmatched_summit_threshold = 5\n",
        )
        r = self.launch(self.default_args(tmp))
        self.assertEqual(r.returncode, 0)
        self.assertEqual(r.stdout, self.paths_out(f"{tmp}/data", f"{tmp}/logs"))
        self.assertEqual(r.stderr, "")
        self.assertFalse(os.path.lexists(f"{tmp}/data"))
        self.assertFalse(os.path.lexists(f"{tmp}/logs"))

    def test_ut_resolve_config_002(self):  # trace: UT-resolve_config-002
        tmp = self.new_tmp()
        self.write_config(tmp, f"[paths]\ndata_dir = {tmp}/data\n")
        r = self.launch(self.default_args(tmp))
        self.assertEqual(r.returncode, 0)
        self.assertEqual(r.stdout, self.paths_out(f"{tmp}/data", os.path.join(f"{tmp}/data", "logs")))
        self.assertEqual(r.stderr, "")
        self.assertFalse(os.path.lexists(f"{tmp}/data"))

    def test_ut_resolve_config_003(self):  # trace: UT-resolve_config-003
        tmp = self.new_tmp()
        value = f"{tmp}/a b/$(touch {tmp}/evil)/x=y/日本/"
        self.write_config(tmp, f"[paths]\ndata_dir = {value}\n")
        r = self.launch(self.default_args(tmp), env_add={"PYTHONIOENCODING": "ascii"})
        self.assertEqual(r.returncode, 0)
        self.assertEqual(r.stdout, self.paths_out(value, os.path.join(value, "logs")))
        self.assertFalse(os.path.lexists(f"{tmp}/evil"))

    # --- load_config の誤り ---

    def test_ut_resolve_config_004(self):  # trace: UT-resolve_config-004
        email_range = (
            "空でなく、@ を含み、( ) を含まない、"
            "空白と制御文字を除く ASCII の字（U+0021〜U+007E）だけの連絡先のメールアドレス"
        )
        # (ラベル, 設定の中身のテンプレート, 節, キー, 値, 範囲の文)。{tmp} は <tmp>
        inputs = [
            ("a", "[paths]\ndata_dir = data\n", "paths", "data_dir", "data", "絶対パス"),
            ("b", "[paths]\ndata_dir = {tmp}/data\nlog_dir = logs\n", "paths", "log_dir", "logs", "絶対パス"),
            (
                "c",
                "[paths]\ndata_dir = {tmp}/data\n[fetch]\nmax_parallel = 0\n",
                "fetch",
                "max_parallel",
                "0",
                "1 以上 16 以下の整数",
            ),
            (
                "d",
                "[paths]\ndata_dir = {tmp}/data\n[fetch]\ninterval_ms = 5001\n",
                "fetch",
                "interval_ms",
                "5001",
                "0 以上 5000 以下の整数",
            ),
            (
                "e",
                "[paths]\ndata_dir = {tmp}/data\n[fetch]\nuser_agent_email = a b@example.com\n",
                "fetch",
                "user_agent_email",
                "a b@example.com",
                email_range,
            ),
            (
                "f",
                "[paths]\ndata_dir = {tmp}/data\n[analysis]\nprominence_primary_m = 99\n",
                "analysis",
                "prominence_primary_m",
                "99",
                "100 以上の整数（18 桁まで）",
            ),
            (
                "g",
                "[paths]\ndata_dir = {tmp}/data\n[analysis]\nactivation_zone_drop_m = 26\n",
                "analysis",
                "activation_zone_drop_m",
                "26",
                "25",
            ),
            (
                "h",
                "[paths]\ndata_dir = {tmp}/data\n[analysis]\ndelete_zone_max_drop_m = 301\n",
                "analysis",
                "delete_zone_max_drop_m",
                "301",
                "200 以上 300 以下の整数",
            ),
            (
                "i",
                "[paths]\ndata_dir = {tmp}/data\n[merge]\nprominence_final_m = 151\n",
                "merge",
                "prominence_final_m",
                "151",
                "150",
            ),
            (
                "j",
                "[paths]\ndata_dir = {tmp}/data\n[match]\nsota_geojson_version = 0\n",
                "match",
                "sota_geojson_version",
                "0",
                "1 以上の整数（18 桁まで）",
            ),
            (
                "k",
                "[paths]\ndata_dir = {tmp}/data\n[match]\nprovisional_code_max_prefix = a\n",
                "match",
                "provisional_code_max_prefix",
                "a",
                "A〜Z の英大文字 1 字",
            ),
            (
                "l",
                "[paths]\ndata_dir = {tmp}/data\n[match]\nunmatched_summit_threshold = -1\n",
                "match",
                "unmatched_summit_threshold",
                "-1",
                "0 以上の整数（18 桁まで）",
            ),
        ]
        for label, template, section, key, value, range_text in inputs:
            with self.subTest(label):
                tmp = self.new_tmp()
                path = self.write_config(tmp, template.replace("{tmp}", tmp))
                r = self.launch(self.default_args(tmp))
                self.assertEqual(r.returncode, 2)
                self.assertEqual(r.stdout, b"")
                self.assertEqual(r.stderr, cf6(section, key, value, path, range_text))

    def test_ut_resolve_config_005(self):  # trace: UT-resolve_config-005
        with self.subTest("i"):
            tmp = self.new_tmp()
            none = os.path.join(tmp, "none.ini")
            r = self.launch(["--config", none])
            self.assertEqual(r.returncode, 2)
            self.assertEqual(r.stdout, b"")
            self.assertEqual(r.stderr, cf1(none))
        with self.subTest("ii"):
            tmp = self.new_tmp()
            path = self.write_config(tmp, "[fetch]\nmax_parallel = 4\n")
            r = self.launch(self.default_args(tmp))
            self.assertEqual(r.returncode, 2)
            self.assertEqual(r.stdout, b"")
            self.assertEqual(r.stderr, cf7("paths", "data_dir", path, "絶対パス"))

    # --- 相互制約・パスの改行 ---

    def test_ut_resolve_config_006(self):  # trace: UT-resolve_config-006
        with self.subTest("149"):
            tmp = self.new_tmp()
            self.write_config(tmp, f"[paths]\ndata_dir = {tmp}/data\n[analysis]\nprominence_primary_m = 149\n")
            r = self.launch(self.default_args(tmp))
            self.assertEqual(r.returncode, 0)
            self.assertEqual(r.stdout, self.paths_out(f"{tmp}/data", os.path.join(f"{tmp}/data", "logs")))
        with self.subTest("150"):
            tmp = self.new_tmp()
            path = self.write_config(tmp, f"[paths]\ndata_dir = {tmp}/data\n[analysis]\nprominence_primary_m = 150\n")
            r = self.launch(self.default_args(tmp))
            self.assertEqual(r.returncode, 2)
            self.assertEqual(r.stdout, b"")
            self.assertEqual(r.stderr, cx1(150, "ファイル", 150, "デフォルト", path))

    def test_ut_resolve_config_007(self):  # trace: UT-resolve_config-007
        # 改行は行の途中の CR（バイト列で書く）。
        with self.subTest("i"):
            tmp = self.new_tmp()
            path = self.write_config(tmp, f"[paths]\ndata_dir = {tmp}/x\ry\n".encode())
            r = self.launch(self.default_args(tmp))
            self.assertEqual(r.returncode, 2)
            self.assertEqual(r.stdout, b"")
            self.assertEqual(r.stderr, rp1("data_dir", path))
        with self.subTest("ii"):
            tmp = self.new_tmp()
            path = self.write_config(tmp, f"[paths]\ndata_dir = {tmp}/data\nlog_dir = {tmp}/l\ry\n".encode())
            r = self.launch(self.default_args(tmp))
            self.assertEqual(r.returncode, 2)
            self.assertEqual(r.stdout, b"")
            self.assertEqual(r.stderr, rp1("log_dir", path))
        with self.subTest("iii"):
            tmp = self.new_tmp()
            path = self.write_config(
                tmp,
                (
                    f"[paths]\ndata_dir = {tmp}/x\ry\nlog_dir = {tmp}/l\ry\n"
                    "[analysis]\nprominence_primary_m = 150\n"
                ).encode(),
            )
            r = self.launch(self.default_args(tmp))
            self.assertEqual(r.returncode, 2)
            self.assertEqual(r.stdout, b"")
            self.assertEqual(
                r.stderr, rp1("data_dir", path) + rp1("log_dir", path) + cx1(150, "ファイル", 150, "デフォルト", path)
            )
        with self.subTest("iv"):
            tmp = self.new_tmp()
            path = self.write_config(tmp, f"[paths]\ndata_dir = {tmp}/x\ry\n[fetch]\nmax_parallel = 0\n".encode())
            r = self.launch(self.default_args(tmp))
            self.assertEqual(r.returncode, 2)
            self.assertEqual(r.stdout, b"")
            self.assertEqual(r.stderr, cf6("fetch", "max_parallel", "0", path, "1 以上 16 以下の整数"))

    # --- 引数の誤り ---

    def test_ut_resolve_config_008(self):  # trace: UT-resolve_config-008
        def inputs(cfg):
            return [
                ("i", [], ra1([])),
                ("ii", ["--config"], ra1(["--config"])),
                ("iii", ["--config", cfg, "--extra"], ra1(["--config", cfg, "--extra"])),
                ("iv", [f"--config={cfg}"], ra1([f"--config={cfg}"])),
                ("v", ["--help"], ra1(["--help"])),
                ("vi", [cfg], ra1([cfg])),
                ("vii", ["--config", "config.ini"], ra2("config.ini")),
                ("viii", ["--config", ""], ra2("")),
                ("ix", ["--config", "--config"], ra2("--config")),
            ]

        for label in ("i", "ii", "iii", "iv", "v", "vi", "vii", "viii", "ix"):
            with self.subTest(label):
                tmp = self.new_tmp()
                cfg = self.write_config(tmp, f"[paths]\ndata_dir = {tmp}/data\n")
                args, expected = next((a, e) for (lab, a, e) in inputs(cfg) if lab == label)
                r = self.launch(args)
                self.assertEqual(r.returncode, 2)
                self.assertEqual(r.stdout, b"")
                self.assertEqual(r.stderr, expected)

    # --- 標準出力・標準エラー出力が使えないとき ---

    def test_ut_resolve_config_009(self):  # trace: UT-resolve_config-009
        tmp = self.new_tmp()
        path = self.write_config(tmp, f"[paths]\ndata_dir = {tmp}/data\n")
        with open(path, "rb") as ro:
            proc, deadline = self.spawn([sys.executable, SCRIPT, "--config", path], stdout=ro, stderr=subprocess.PIPE)
            r = self.collect(proc, deadline)
        self.assertEqual(r.returncode, 1)  # 120 でない
        self.assertEqual(r.stderr, rw1(os.strerror(errno.EBADF)))

    def test_ut_resolve_config_010(self):  # trace: UT-resolve_config-010
        tmp = self.new_tmp()
        path = self.write_config(tmp, f"[paths]\ndata_dir = {tmp}/data\n")
        prefix = (
            "import errno, os, sys\n"
            f"sys.path.insert(0, {str(ROOT / 'scripts')!r})\n"
            "import resolve_config\n"
            "real_write = os.write\n"
        )
        suffix = f"sys.argv = ['resolve_config.py', '--config', {path!r}]\nresolve_config.main()\n"
        programs = {
            "i": prefix + "os.write = lambda fd, data: real_write(fd, bytes(data)[:5])\n" + suffix,
            "ii": prefix
            + "calls = []\n"
            + "def fake_write(fd, data):\n"
            + "    calls.append(fd)\n"
            + "    if len(calls) == 1:\n"
            + "        return real_write(fd, bytes(data)[:5])\n"
            + "    raise OSError(errno.EPIPE, os.strerror(errno.EPIPE))\n"
            + "os.write = fake_write\n"
            + suffix,
        }
        full = self.paths_out(f"{tmp}/data", os.path.join(f"{tmp}/data", "logs"))
        with self.subTest("i"):
            proc, deadline = self.spawn([sys.executable, "-c", programs["i"], "--config", path])
            r = self.collect(proc, deadline)
            self.assertEqual(r.returncode, 0)
            self.assertEqual(r.stdout, full)
        with self.subTest("ii"):
            proc, deadline = self.spawn([sys.executable, "-c", programs["ii"], "--config", path])
            r = self.collect(proc, deadline)
            self.assertEqual(r.returncode, 1)
            self.assertEqual(r.stdout, full[:5])
            self.assertEqual(r.stderr, rw1(os.strerror(errno.EPIPE)))

    def _stderr_without_reader(self, tmp, args, env_add=None):
        """読む相手のいない標準エラー出力（親が読む側を閉じたパイプ）で起動する。標準出力は PIPE。"""
        r_fd, w_fd = os.pipe()
        os.close(r_fd)
        try:
            proc, deadline = self.spawn(
                [sys.executable, SCRIPT, *args], stdout=subprocess.PIPE, stderr=w_fd, env_add=env_add
            )
        finally:
            os.close(w_fd)
        return self.collect(proc, deadline)

    def test_ut_resolve_config_011(self):  # trace: UT-resolve_config-011
        with self.subTest("i"):
            tmp = self.new_tmp()
            r = self._stderr_without_reader(tmp, [])
            self.assertEqual(r.returncode, 2)  # 120 でない
            self.assertEqual(r.stdout, b"")
        with self.subTest("ii"):
            tmp = self.new_tmp()
            self.write_config(tmp, "[paths]\ndata_dir = data\n")
            r = self._stderr_without_reader(tmp, self.default_args(tmp))
            self.assertEqual(r.returncode, 2)
            self.assertEqual(r.stdout, b"")
        with self.subTest("iii"):
            tmp = self.new_tmp()
            self.write_config(tmp, f"[paths]\ndata_dir = {tmp}/data\n[analysis]\nprominence_primary_m = 150\n")
            r = self._stderr_without_reader(tmp, self.default_args(tmp))
            self.assertEqual(r.returncode, 2)
            self.assertEqual(r.stdout, b"")

    def test_ut_resolve_config_012(self):  # trace: UT-resolve_config-012
        tmp = self.new_tmp()
        path = self.write_config(tmp, f"[paths]\ndata_dir = {tmp}/data\n")
        r_fd, w_fd = os.pipe()
        os.close(r_fd)
        try:
            with open(path, "rb") as ro:
                proc, deadline = self.spawn([sys.executable, SCRIPT, "--config", path], stdout=ro, stderr=w_fd)
        finally:
            os.close(w_fd)
        r = self.collect(proc, deadline)
        self.assertEqual(r.returncode, 1)  # 120 でない

    def test_ut_resolve_config_013(self):  # trace: UT-resolve_config-013
        def close_stdout():
            os.close(1)

        def run_with_closed_stdout(args):
            proc, deadline = self.spawn(
                [sys.executable, SCRIPT, *args], stdout=None, stderr=subprocess.PIPE, preexec_fn=close_stdout
            )
            return self.collect(proc, deadline)

        with self.subTest("i"):
            r = run_with_closed_stdout([])
            self.assertEqual(r.returncode, 2)
            self.assertEqual(r.stderr, ra1([]))
            self.assertNotIn("Traceback", r.stderr)
        with self.subTest("ii"):
            tmp = self.new_tmp()
            path = self.write_config(tmp, f"[paths]\ndata_dir = {tmp}/data\n[analysis]\nprominence_primary_m = 150\n")
            r = run_with_closed_stdout(self.default_args(tmp))
            self.assertEqual(r.returncode, 2)
            self.assertEqual(r.stderr, cx1(150, "ファイル", 150, "デフォルト", path))
            self.assertNotIn("Traceback", r.stderr)
        with self.subTest("iii"):
            tmp = self.new_tmp()
            self.write_config(tmp, f"[paths]\ndata_dir = {tmp}/data\n")
            r = run_with_closed_stdout(self.default_args(tmp))
            self.assertEqual(r.returncode, 1)
            self.assertEqual(r.stderr, rw1(os.strerror(errno.EBADF)))
            self.assertNotIn("Traceback", r.stderr)


if __name__ == "__main__":
    unittest.main()
