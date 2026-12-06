"""scripts/fetch_tiles.py の単体テスト（UT 4.1 CMP2 タイル取得）。

期待値は LLD 4.1・2.1〜2.4、UT 4.1、HLD 4.1 から導いた値で、
fetch_tiles や common の定数・出力から写していない。
"""

import contextlib
import email.utils
import importlib
import io
import json
import math
import os
import signal
import subprocess
import sys
import tempfile
import threading
import time
import unittest
from contextlib import redirect_stderr, redirect_stdout
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import NamedTuple
from unittest import mock

ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(ROOT / "scripts"))
common = importlib.import_module("common")
ft = importlib.import_module("fetch_tiles")


HELP_CMD = "venv/bin/python3 scripts/fetch_tiles.py --help"
RERUN_BASE = "venv/bin/python3 scripts/fetch_tiles.py"
KIND_ORDER = ("DEM10b", "DEM5a", "DEM5b", "DEM5c")
CHILD_LIMIT = 60.0  # 子の終了を待つ上限（秒。UT 1.2 の待ちの上限）
RECOVER_LIMIT = 5.0  # 止めた後の回収の上限（秒）
PB = "venv/bin/python3 scripts/preprocess_boundaries.py"
CMP1 = f"{PB} を起動して正常に終えてから、もう一度起動する"
CMP1_REBUILD = (
    f"{PB} --rebuild を起動して正常に終えてから、もう一度起動する"
    "（作り直すと取得完了の記録も消えるので、取得は日本全土をやり直す）"
)


# UT 4.1 の「小さな範囲」の表（メッシュ, ズーム）→ (x_min, x_max, y_min, y_max)
SMALL_RANGES = {
    ("5339", 14): (100, 101, 200, 201),
    ("5339", 15): (200, 203, 400, 403),
    ("5340", 14): (102, 103, 200, 201),
    ("5340", 15): (204, 207, 400, 403),
    ("6848", 14): (103, 104, 200, 201),
    ("6848", 15): (206, 209, 400, 403),
    ("5439", 14): (110, 114, 210, 214),
    ("5439", 15): (220, 229, 420, 429),
    ("5341", 14): (103, 103, 201, 201),
    ("5341", 15): (206, 207, 402, 403),
}


def small_mesh_tile_range(mesh, z):
    """UT 4.1 の「小さな範囲」の表を引く mesh_tile_range の代わり。"""
    return SMALL_RANGES[(mesh, z)]


def grid(xs, ys):
    """x の範囲と y の範囲のすべての組の集合。"""
    return {(x, y) for x in xs for y in ys}


DEFAULT_LM = "Wed, 21 Oct 2015 07:28:00 GMT"  # UNIX 時刻 1445412480
DEFAULT_LM_TS = 1445412480
TILE_PATH = "/xyz/dem_png/14/100/200.png"


class MockServer:
    """UT 4.1 の「模擬サーバー」。パスごとの台本を返し、受けた要求を記録する。"""

    def __init__(self):
        self._cond = threading.Condition()
        self._scripts = {}
        self._counts = {}
        self._records = []
        self.close_after_each = False  # UT-fetch_tiles-046: どの応答の後にもハンドラの側で接続を切る
        server = self

        class Handler(BaseHTTPRequestHandler):
            protocol_version = "HTTP/1.1"

            def do_GET(self):
                server._handle(self)

            def log_message(self, *args):
                pass

        class Server(ThreadingHTTPServer):
            def handle_error(self, request, client_address):
                # クライアントが本文を読まずに閉じたときの ConnectionResetError など。製品の出力でないので出さない
                pass

        self.httpd = Server(("127.0.0.1", 0), Handler)
        self.httpd.daemon_threads = True
        self._thread = threading.Thread(target=self.httpd.serve_forever, daemon=True)
        self._thread.start()

    def url(self):
        return f"http://127.0.0.1:{self.httpd.server_address[1]}/xyz"

    def script(self, path, responses):
        with self._cond:
            self._scripts[path] = list(responses)

    def requests(self):
        with self._cond:
            return [dict(r) for r in self._records]

    def wait_done(self, index, timeout):
        """index 番目の要求の記録が確定する（ハンドラが記録を終える）まで timeout 秒まで待つ。"""
        deadline = time.monotonic() + timeout
        with self._cond:
            while not (len(self._records) > index and self._records[index]["done"] is not None):
                left = deadline - time.monotonic()
                if left <= 0:
                    return False
                self._cond.wait(left)
            return True

    def close(self):
        with self._cond:
            for responses in self._scripts.values():
                for r in responses:
                    if "hold" in r:
                        r["hold"].set()
        self.httpd.shutdown()
        self.httpd.server_close()

    def _handle(self, h):
        received = time.monotonic()
        path = h.path
        with self._cond:
            n = self._counts.get(path, 0)
            self._counts[path] = n + 1
            script = self._scripts.get(path)
            resp = script[min(n, len(script) - 1)] if script else {}
            rec = {
                "path": path,
                "user_agent": h.headers.get("User-Agent"),
                "if_modified_since": h.headers.get("If-Modified-Since"),
                "port": h.client_address[1],
                "received": received,
                "done": None,
                "sent": None,
            }
            self._records.append(rec)
            self._cond.notify_all()
        sent = 0
        try:
            sent = self._respond(h, resp)
        except OSError:
            h.close_connection = True
        if self.close_after_each:
            h.close_connection = True
        with self._cond:
            rec["done"] = time.monotonic()
            rec["sent"] = sent
            self._cond.notify_all()

    def _respond(self, h, resp):
        """応答を送り、送った本文のバイト数を返す。応答を返さずに切るときは接続を切る印を立てる。"""
        if "delay" in resp:
            time.sleep(resp["delay"])
        if "wait_for" in resp:
            deadline = time.monotonic() + 5
            with self._cond:
                while self._counts.get(resp["wait_for"], 0) == 0 and time.monotonic() < deadline:
                    self._cond.wait(deadline - time.monotonic())
        if "hold" in resp and not resp["hold"].wait(60):
            h.close_connection = True
            return 0
        if resp.get("close"):
            h.close_connection = True
            return 0
        status = resp.get("status", 200)
        headers = dict(resp.get("headers", {}))
        if status == 200 and "Last-Modified" not in headers:
            headers["Last-Modified"] = DEFAULT_LM
        body = resp.get("body", b"PNG")
        h.send_response(status)
        for name, value in headers.items():
            if value is not None:
                h.send_header(name, value)
        if status != 304:
            h.send_header("Content-Length", str(len(body)))
        h.end_headers()
        if status == 304:
            return 0
        if "body_hold" in resp:
            time.sleep(resp["body_hold"])
            h.close_connection = True
            return 0
        if "body_cut" in resp:
            h.wfile.write(body[: resp["body_cut"]])
            h.wfile.flush()
            h.close_connection = True
            return resp["body_cut"]
        h.wfile.write(body)
        h.wfile.flush()
        return len(body)


def run_thread(fn):
    """fn を daemon のスレッドで動かし、(スレッド, 結果の入れ物) を返す。結果は box['value']。"""
    box = {}

    def target():
        box["value"] = fn()

    t = threading.Thread(target=target, daemon=True)
    t.start()
    return t, box


class ChildResult(NamedTuple):
    returncode: int
    stdout: bytes
    stderr: bytes


def fresh_tally():
    """UT 4.1 の「同じプロセス」の準備の _tally（_KIND_ORDER の各種別に 4 つの 0）。"""
    return {kind: {"取得": 0, "変更なし": 0, "未整備": 0, "削除": 0} for kind in KIND_ORDER}


def err(what, action):
    """ERROR の 2 行（画面は標準エラー出力）。LLD 4.1.4・2.1.4・2.2 の表の文面に値を入れたもの。"""
    return f"ERROR: {what}\n対処: {action}\n"


def warn(what, action):
    """WARNING の 2 行（画面は標準エラー出力）。"""
    return f"WARNING: {what}\n対処: {action}\n"


def cmp1_check(path):
    """LLD 4.1.4 の {cmp1_check}（{config_opt} は空）。"""
    return (
        f"{path} の読み取りの権限と、通常のファイルかを確かめて直してから、もう一度起動する"
        f"（直せないときは {PB} --rebuild で作り直す。作り直すと取得完了の記録も消えるので、取得は日本全土をやり直す）"
    )


def tp1(path):
    return err(f"北方領土除外タイルリストが無い: {path}", CMP1)


def tp2(path, reason):
    return err(f"北方領土除外タイルリストを読めない: {path}: {reason}", cmp1_check(path))


def tp3(path):
    return err(f"行政区域前処理の版の記録が無い（行政区域前処理が正常に終わっていない）: {path}", CMP1)


def tp4(path, detail):
    return err(f"北方領土除外タイルリストの書式が違う: {path}: {detail}", CMP1_REBUILD)


def tp5(path, reason):
    return err(
        f"行政区域前処理の版の記録を確かめられない: {path}: {reason}",
        f"{path} とその親のディレクトリの権限、シンボリックリンクならその先を確かめて直してから、もう一度起動する",
    )


def fc2_action(path):
    """LLD 2.2 の FC2 の 2 行目（{config_opt} は空）。"""
    return (
        f"{path} を消してから、{RERUN_BASE} を --mesh なしで起動し直す"
        "（--mesh を付けると、記録はそのメッシュだけになる）"
    )


def tf1(path, reason, rerun=RERUN_BASE):
    return err(
        f"取得完了の記録を書けない: {path}: {reason}",
        f"ディスクの空きと {os.path.dirname(path)} の権限を確かめてから {rerun} を起動し直す"
        "（記録はこの書き換えの前の内容のまま）",
    )


def tf_cache_action(path, rerun=RERUN_BASE):
    """TF2・TF3 の 2 行目。"""
    return f"ディスクの空きと {os.path.dirname(path)} の権限を確かめてから {rerun} を起動し直す"


def tf3(path, reason, rerun=RERUN_BASE):
    return err(f"標高タイルのキャッシュを消せない: {path}: {reason}", tf_cache_action(path, rerun))


def raiser(code):
    """errno の OSError を上げる関数（差し替え用）。"""

    def fail(*args, **kwargs):
        raise OSError(code, os.strerror(code))

    return fail


def tf2(path, reason, rerun=RERUN_BASE):
    return err(f"標高タイルのキャッシュを読み書きできない: {path}: {reason}", tf_cache_action(path, rerun))


TG_RERUN_ACTION = (
    "時間をおいて {rerun} を起動し直す（取得済みのタイルは残っていて、起動し直すと If-Modified-Since で"
    "更新のあったタイルだけを取り直す）"
)


def tg1(why, tile, url, last, retries, rerun=RERUN_BASE):
    return err(
        f"標高タイルの取得を止めた（{why}）: {tile}（{url}）: 最後の応答 {last}、再試行 {retries} 回",
        TG_RERUN_ACTION.format(rerun=rerun),
    )


def tg2(tile, url, last, rerun=RERUN_BASE):
    return err(
        f"HTTP 200 の応答に Last-Modified が無いか読めない: {tile}（{url}）: {last}",
        f"提供元の更新日を得られないので取得を止めた。時間をおいて {rerun} を起動し直し、"
        "続くなら提供元の応答の変化を確かめる（開発者に知らせる）",
    )


def td1(meshes, rerun=RERUN_BASE):
    return err(
        f"取得範囲の DEM10b のタイルがすべて未整備（HTTP 404）のメッシュがある: {meshes}",
        f"取得の誤りが疑われる。時間をおいて {rerun} を起動し直し、続けて 404 になるなら提供元の状態を確かめる",
    )


def dem5_path(kind, pos):
    """DEM5 の種別と位置の要求のパス。"""
    return tile_path(pos[0], pos[1], f"dem5{kind[-1]}_png", 15)


def tile_path(x, y, service="dem_png", z=14):
    """模擬サーバーが受ける要求のパス。"""
    return f"/xyz/{service}/{z}/{x}/{y}.png"


def read_bytes(path):
    with open(path, "rb") as f:
        return f.read()


def fc2(path, detail):
    return err(f"取得完了の記録が読めないか、書式が違う: {path}: {detail}", fc2_action(path))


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

    def write(self, path, data=b""):
        os.makedirs(os.path.dirname(path), exist_ok=True)
        with open(path, "wb") as f:
            f.write(data)

    def fresh_dir(self, label):
        """入力ごとに作り直す一時のディレクトリ（<tmp> の下に入力の名前で作る）。"""
        d = os.path.join(self.tmp, f"in-{label}")
        os.mkdir(d)
        return d

    def make_unreadable(self, path, mode):
        os.chmod(path, mode)
        self.addCleanup(os.chmod, path, 0o755)

    def use_small_ranges(self):
        """mesh_tile_range を UT 4.1 の「小さな範囲」の関数に差し替える（ケースの後に戻す）。"""
        self._patch(ft, "mesh_tile_range", small_mesh_tile_range)

    def start_server(self):
        """模擬サーバーを起こし、_BASE_URL をその URL に差し替える（ケースが途中で失敗しても止める）。"""
        server = MockServer()
        self.addCleanup(server.close)
        self._patch(ft, "_BASE_URL", server.url())
        return server

    def short_waits(self, first=0.05, cap=0.4, timeout=0.5):
        """待ちを照らすケースの定数（UT 4.1 の「同じプロセス」）。"""
        self._patch(ft, "_FIRST_WAIT_S", first)
        self._patch(ft, "_WAIT_CAP_S", cap)
        self._patch(ft, "_TIMEOUT_S", timeout)

    def skip_if_root(self):
        if os.geteuid() == 0:
            self.skipTest("root では権限の入力を確かめられない")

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

    def run_child_code(self, code, cwd=None):
        """[sys.executable, '-c', code] を自分のプロセスグループで起こし、待ちの上限の内に回収して返す。"""
        deadline = time.monotonic() + CHILD_LIMIT
        proc = subprocess.Popen(
            [sys.executable, "-c", code],
            cwd=cwd,
            stdin=subprocess.DEVNULL,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            process_group=0,
        )
        self.addCleanup(self._reap, proc)
        return self.collect_child(proc, deadline)

    def call_in_child(self, call, setup=""):
        """対象の関数を 1 つ呼ぶ式 call を子のプロセスで評価し、戻り値の repr を標準出力に書かせる。"""
        code = (
            f"import sys; sys.path.insert(0, {str(ROOT / 'scripts')!r})\n"
            f"import fetch_tiles as ft\n"
            f"{setup}\n"
            f"print(repr({call}))\n"
        )
        return self.run_child_code(code)

    def run_json_child(self, body):
        """子で _run_pool を呼ぶ試験用のプログラム（UT 1.2 の「子で関数を呼ぶ形」）を動かし、JSON の 1 行を返す。

        子は「同じプロセス」の準備の _tally・_gate の初期化をしてから body を動かす。終了コードが 0 で、
        標準出力に JSON の 1 行があることを照らす（どちらかが欠ければ不合格）。
        """
        code = (
            "import contextlib, io, json, sys, threading, time\n"
            f"sys.path.insert(0, {str(ROOT / 'scripts')!r})\n"
            "import fetch_tiles as ft\n"
            "ft._tally = {k: {'取得': 0, '変更なし': 0, '未整備': 0, '削除': 0} for k in ft._KIND_ORDER}\n"
            "ft._gate = None\n"
            f"{body}\n"
        )
        r = self.run_child_code(code)
        self.assertEqual(r.returncode, 0, r.stderr.decode("utf-8", "replace"))
        lines = r.stdout.decode("utf-8").splitlines()
        self.assertEqual(len(lines), 1, r.stdout)
        return json.loads(lines[0])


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


class InputFileTest(FetchCase):
    def test_ut_fetch_tiles_008(self):  # trace: UT-fetch_tiles-008
        contents = [
            ("a", b"207 403\n209 403\n207 403\n", {(207, 403), (209, 403)}),
            ("b", b"", set()),
            ("c", b"1 2", {(1, 2)}),
        ]
        for label, data, expected in contents:
            with self.subTest(label):
                path = os.path.join(self.fresh_dir(label), "nt_excluded_tiles.txt")
                self.write(path, data)
                value, out, stderr = self.call_capturing(ft.read_excluded_tiles, path)
                self.assertEqual(value, expected)
                self.assertEqual(stderr, "")
        bad = [
            ("d", b"1  2\n", "1 行目が「x y」の形でない: 1  2"),
            ("e", b"1 2\n\n", "2 行目が「x y」の形でない: "),
            ("f", b"1 2\r\n", "1 行目が「x y」の形でない: 1 2\r"),
            ("g", b"32768 1\n", "1 行目が「x y」の形でない: 32768 1"),
            ("h", b"x y\n", "1 行目が「x y」の形でない: x y"),
        ]
        for label, data, detail in bad:
            with self.subTest(label):
                path = os.path.join(self.fresh_dir(label), "nt_excluded_tiles.txt")
                self.write(path, data)
                code, out, stderr = self.call_stopping(ft.read_excluded_tiles, path)
                self.assertEqual((code, stderr), (1, tp4(path, detail)))
        with self.subTest("i"):
            path = os.path.join(self.fresh_dir("i"), "nt_excluded_tiles.txt")
            code, out, stderr = self.call_stopping(ft.read_excluded_tiles, path)
            self.assertEqual((code, stderr), (1, tp1(path)))
        with self.subTest("j"):
            path = os.path.join(self.fresh_dir("j"), "nt_excluded_tiles.txt")
            os.mkdir(path)
            code, out, stderr = self.call_stopping(ft.read_excluded_tiles, path)
            self.assertEqual((code, stderr), (1, tp2(path, "Is a directory")))

    def test_ut_fetch_tiles_009(self):  # trace: UT-fetch_tiles-009
        b = os.path.join(self.tmp, "b")
        version = os.path.join(b, "n03_version.txt")
        for label, data in (("a", b"20250101\n"), ("b", b"")):
            with self.subTest(label):
                self.write(version, data)
                value, out, stderr = self.call_capturing(ft.check_c1_version_record, b)
                self.assertIsNone(value)
                self.assertEqual(stderr, "")
                os.remove(version)
        with self.subTest("c"):
            code, out, stderr = self.call_stopping(ft.check_c1_version_record, b)
            self.assertEqual((code, stderr), (1, tp3(version)))
        with self.subTest("d"):
            os.mkdir(version)
            code, out, stderr = self.call_stopping(ft.check_c1_version_record, b)
            self.assertEqual((code, stderr), (1, tp3(version)))

    def test_ut_fetch_tiles_010(self):  # trace: UT-fetch_tiles-010
        with self.subTest("a"):
            path = os.path.join(self.fresh_dir("a"), "fetch_complete.txt")
            value, out, stderr = self.call_capturing(ft.read_fetch_record, path)
            self.assertEqual((value, stderr), (set(), ""))
        good = [
            ("b", b"", set()),
            ("c", b"5339\n5340", {"5339", "5340"}),
            ("d", b"5339\n5339\n", {"5339"}),
        ]
        for label, data, expected in good:
            with self.subTest(label):
                path = os.path.join(self.fresh_dir(label), "fetch_complete.txt")
                self.write(path, data)
                value, out, stderr = self.call_capturing(ft.read_fetch_record, path)
                self.assertEqual((value, stderr), (expected, ""))
        bad = [
            ("e", b"5339\n\n", "2 行目が 4 桁の数字でない: "),
            ("f", b"52a9\n", "1 行目が 4 桁の数字でない: 52a9"),
        ]
        for label, data, detail in bad:
            with self.subTest(label):
                path = os.path.join(self.fresh_dir(label), "fetch_complete.txt")
                self.write(path, data)
                code, out, stderr = self.call_stopping(ft.read_fetch_record, path)
                self.assertEqual((code, stderr), (1, fc2(path, detail)))
        with self.subTest("g"):
            path = os.path.join(self.fresh_dir("g"), "fetch_complete.txt")
            self.write(path, b"\xef\xbb\xbf5339\n")
            code, out, stderr = self.call_stopping(ft.read_fetch_record, path)
            self.assertEqual(code, 1)
            lines = stderr.splitlines(keepends=True)
            self.assertEqual(len(lines), 2)
            # UT は (g) の {detail} を「1 行目が 4 桁の数字でない:」で始まるとだけ書く
            head = f"ERROR: 取得完了の記録が読めないか、書式が違う: {path}: 1 行目が 4 桁の数字でない:"
            self.assertTrue(lines[0].startswith(head), lines[0])
            self.assertEqual(lines[1], f"対処: {fc2_action(path)}\n")
        with self.subTest("h"):
            path = os.path.join(self.fresh_dir("h"), "fetch_complete.txt")
            os.mkdir(path)
            code, out, stderr = self.call_stopping(ft.read_fetch_record, path)
            self.assertEqual((code, stderr), (1, fc2(path, "Is a directory")))

    def test_ut_fetch_tiles_050(self):  # trace: UT-fetch_tiles-050
        nt_name, record_name = "nt_excluded_tiles.txt", "fetch_complete.txt"

        def locked(label, name, data):
            lock_dir = os.path.join(self.fresh_dir(label), "locked")
            self.write(os.path.join(lock_dir, name), data)
            self.make_unreadable(lock_dir, 0o000)
            return os.path.join(lock_dir, name)

        def fifo(label, name):
            path = os.path.join(self.fresh_dir(label), name)
            os.mkfifo(path)
            return path

        def enotdir(label, name):
            d = self.fresh_dir(label)
            self.write(os.path.join(d, "plain"), b"x")
            return os.path.join(d, "plain", name)

        def check(r, code, stderr, stdout=b""):
            self.assertEqual((r.returncode, r.stdout, r.stderr.decode()), (code, stdout, stderr))

        with self.subTest("a"):
            self.skip_if_root()
            path = locked("a", nt_name, b"1 2\n")
            check(self.call_in_child(f"ft.read_excluded_tiles({path!r})"), 1, tp2(path, "Permission denied"))
        with self.subTest("b"):
            path = fifo("b", nt_name)
            check(self.call_in_child(f"ft.read_excluded_tiles({path!r})"), 1, tp2(path, "通常のファイルでない"))
        with self.subTest("c"):
            path = enotdir("c", nt_name)
            check(self.call_in_child(f"ft.read_excluded_tiles({path!r})"), 1, tp1(path))
        with self.subTest("d"):
            d = self.fresh_dir("d")
            real = os.path.join(d, "real", nt_name)
            self.write(real, b"1 2\n")
            link = os.path.join(d, nt_name)
            os.symlink(real, link)
            check(self.call_in_child(f"ft.read_excluded_tiles({link!r})"), 0, "", b"{(1, 2)}\n")
        with self.subTest("e"):
            self.skip_if_root()
            b = os.path.join(self.fresh_dir("e"), "b")
            self.write(os.path.join(b, "n03_version.txt"), b"20250101\n")
            self.make_unreadable(b, 0o000)
            version = os.path.join(b, "n03_version.txt")
            check(self.call_in_child(f"ft.check_c1_version_record({b!r})"), 1, tp5(version, "Permission denied"))
        with self.subTest("f"):
            b = os.path.join(self.fresh_dir("f"), "b")
            os.mkdir(b)
            version = os.path.join(b, "n03_version.txt")
            os.mkfifo(version)
            check(self.call_in_child(f"ft.check_c1_version_record({b!r})"), 1, tp3(version))
        with self.subTest("g"):
            path = enotdir("g", record_name)
            check(self.call_in_child(f"ft.read_fetch_record({path!r})"), 0, "", b"set()\n")
        with self.subTest("h"):
            path = fifo("h", record_name)
            check(self.call_in_child(f"ft.read_fetch_record({path!r})"), 1, fc2(path, "通常のファイルでない"))


class TileSetTest(FetchCase):
    def test_ut_fetch_tiles_011(self):  # trace: UT-fetch_tiles-011
        list_path = str(ROOT / "params" / "mesh_list_japan.txt")

        def tw1(code):
            return warn(
                f"--mesh のメッシュコードを飛ばした（日本全土1次メッシュコードリストに無い）: {code}",
                f"日本全土1次メッシュコードリスト {list_path} にあるコードを渡す（残りのメッシュは続けて取得する）",
            )

        def tw2(code):
            return warn(
                f"--mesh のメッシュコードを飛ばした（北方領土除外メッシュ）: {code}",
                "北方領土除外メッシュは取得しない（隣のメッシュと共有する境目のタイルは、隣のメッシュの取得で取る）",
            )

        japan, nt = {"5339", "5340", "6848"}, {"6848"}
        cases = [
            ("a", (None, japan, nt), {"5339", "5340"}, ""),
            ("b", ({"5339", "9999", "6848"}, japan, nt), {"5339"}, tw2("6848") + tw1("9999")),
            ("c", ({"6848"}, japan, nt), set(), tw2("6848")),
            ("d", ({"7000"}, {"5339"}, {"7000"}), set(), tw1("7000")),
        ]
        for label, args, expected, stderr_expected in cases:
            with self.subTest(label):
                value, out, stderr = self.call_capturing(ft.select_fetch_meshes, *args)
                self.assertEqual((value, stderr), (expected, stderr_expected))

    def test_ut_fetch_tiles_012(self):  # trace: UT-fetch_tiles-012
        self.use_small_ranges()
        dem10b, positions = ft.list_fetch_tiles({"5339", "5340"}, {(207, 403), (209, 403)})
        self.assertEqual(
            dem10b, {(100, 200), (100, 201), (101, 200), (101, 201), (102, 200), (102, 201), (103, 200)}
        )
        self.assertNotIn((103, 201), dem10b)
        self.assertEqual(positions, grid(range(200, 208), range(400, 404)) - {(207, 403)})
        self.assertEqual(len(positions), 31)

    def test_ut_fetch_tiles_013(self):  # trace: UT-fetch_tiles-013
        self.use_small_ranges()
        stale = ft.list_stale_tiles({"5339", "5340", "6848"}, {"6848"}, {(207, 403), (209, 403)})
        self.assertEqual(stale["DEM10b"], {(103, 201), (104, 200), (104, 201)})
        z15 = grid((208, 209), range(400, 404)) | {(207, 403)}
        self.assertEqual(len(z15), 9)
        for kind in ("DEM5a", "DEM5b", "DEM5c"):
            with self.subTest(kind):
                self.assertEqual(stale[kind], z15)

    def test_ut_fetch_tiles_032(self):  # trace: UT-fetch_tiles-032
        self.use_small_ranges()
        sea_a = grid(range(222, 228), range(422, 428))
        with self.subTest("a"):
            dem10b, positions = ft.list_fetch_tiles({"5439"}, set())
            self.assertEqual(
                ft.find_sea_positions(positions, dem10b, set(dem10b), {"5439"}, set()),
                (sea_a, [("5439", 100, 36)]),
            )
        with self.subTest("b"):
            dem10b, positions = ft.list_fetch_tiles({"5439"}, set())
            notfound = set(dem10b) - {(114, 214)}
            expected = sea_a - grid((226, 227), (426, 427))
            self.assertEqual(
                ft.find_sea_positions(positions, dem10b, notfound, {"5439"}, set()),
                (expected, [("5439", 100, 32)]),
            )
        with self.subTest("c"):
            nt = {(220, 420)}
            dem10b, positions = ft.list_fetch_tiles({"5439"}, nt)
            self.assertEqual(len(dem10b), 24)
            expected = sea_a - grid((222, 223), (422, 423))
            self.assertEqual(
                ft.find_sea_positions(positions, dem10b, set(dem10b), {"5439"}, nt),
                (expected, [("5439", 99, 32)]),
            )


class RecordCacheTest(FetchCase):
    def test_ut_fetch_tiles_014(self):  # trace: UT-fetch_tiles-014
        tiles = os.path.join(self.tmp, "data", "tiles")
        path = os.path.join(tiles, "fetch_complete.txt")
        tmp = path + ".tmp"
        os.makedirs(tiles)
        record = {"5339", "5340"}
        with self.subTest("a"):
            value = ft.remove_from_record(path, record, {"5339"}, True)
            self.assertEqual((value, read_bytes(path)), ({"5340"}, b"5340\n"))
            self.assertFalse(os.path.lexists(tmp))
        with self.subTest("b"):
            value = ft.remove_from_record(path, record, {"5339"}, False)
            self.assertEqual((value, read_bytes(path)), (set(), b""))
            self.assertFalse(os.path.lexists(tmp))
        with self.subTest("c"):
            os.remove(path)
            value = ft.remove_from_record(path, set(), {"5339"}, True)
            self.assertEqual((value, read_bytes(path)), (set(), b""))
            self.assertFalse(os.path.lexists(tmp))
        with self.subTest("d"):
            self.write(path, b"5339\n5340\n")
            with mock.patch.object(ft.os, "replace", raiser(13)):
                code, out, stderr = self.call_stopping(ft.remove_from_record, path, record, {"5339"}, True)
            self.assertEqual((code, stderr), (1, tf1(path, "Permission denied")))
            self.assertEqual(read_bytes(path), b"5339\n5340\n")
            self.assertFalse(os.path.lexists(tmp))

    def test_ut_fetch_tiles_015(self):  # trace: UT-fetch_tiles-015
        tiles = os.path.join(self.tmp, "data", "tiles")
        path = os.path.join(tiles, "fetch_complete.txt")
        tmp = path + ".tmp"
        with self.subTest("a"):
            ft.write_fetch_record(path, {"5340", "5339"})
            self.assertTrue(os.path.isdir(tiles))
            self.assertEqual(read_bytes(path), b"5339\n5340\n")
            self.assertFalse(os.path.lexists(tmp))
        with self.subTest("b"):
            ft.write_fetch_record(path, set())
            self.assertEqual(read_bytes(path), b"")
            self.assertFalse(os.path.lexists(tmp))
        with self.subTest("c"):
            os.mkdir(tmp)
            code, out, stderr = self.call_stopping(ft.write_fetch_record, path, {"5339"})
            self.assertEqual((code, stderr), (1, tf1(tmp, "Is a directory")))
            os.rmdir(tmp)
        with self.subTest("d"):
            self.write(path, b"5339\n")
            with mock.patch.object(ft.os, "replace", raiser(13)):
                code, out, stderr = self.call_stopping(ft.write_fetch_record, path, {"5340"})
            self.assertEqual((code, stderr), (1, tf1(path, "Permission denied")))
            self.assertEqual(read_bytes(path), b"5339\n")
            self.assertFalse(os.path.lexists(tmp))
        with self.subTest("e"):
            self.write(path, b"5339\n")
            with mock.patch.object(ft.os, "fsync", raiser(5)):
                code, out, stderr = self.call_stopping(ft.write_fetch_record, path, {"5340"})
            self.assertEqual((code, stderr), (1, tf1(tmp, "Input/output error")))
            self.assertEqual(read_bytes(path), b"5339\n")
            self.assertFalse(os.path.lexists(tmp))

    def test_ut_fetch_tiles_016(self):  # trace: UT-fetch_tiles-016
        tiles = os.path.join(self.tmp, "tiles")
        dem10b = os.path.join(tiles, "dem_png", "14", "100", "200.png")
        dem5a = os.path.join(tiles, "dem5a_png", "15", "200", "400.png")
        self.write(dem10b, b"PNG")
        self.write(dem5a, b"PNG")
        with self.subTest("a"):
            value = ft.delete_cached_tiles({"DEM10b": {(100, 200), (101, 200)}, "DEM5a": {(200, 400)}}, tiles)
            self.assertEqual(value, {"DEM10b": 1, "DEM5a": 1, "DEM5b": 0, "DEM5c": 0})
            self.assertFalse(os.path.lexists(dem10b))
            self.assertFalse(os.path.lexists(dem5a))
            self.assertEqual(ft._tally["DEM10b"]["削除"], 1)
            self.assertEqual(ft._tally["DEM5a"]["削除"], 1)
        with self.subTest("b"):
            self.reset_state()
            dem5b = os.path.join(tiles, "dem5b_png", "15", "200", "400.png")
            os.makedirs(dem5b)
            code, out, stderr = self.call_stopping(ft.delete_cached_tiles, {"DEM5b": {(200, 400)}}, tiles)
            self.assertEqual((code, stderr), (1, tf3(dem5b, "Is a directory")))

    def test_ut_fetch_tiles_017(self):  # trace: UT-fetch_tiles-017
        path = os.path.join(self.tmp, "t", "dem_png", "14", "1", "2.png")
        tmp = path + ".tmp"

        def check_saved():
            self.assertEqual(read_bytes(path), b"abc")
            self.assertEqual(os.stat(path).st_mtime, 1445412480)
            self.assertFalse(os.path.lexists(tmp))

        with self.subTest("a"):
            ft.save_tile(b"abc", 1445412480.0, path)
            check_saved()
        with self.subTest("b"):
            self.write(path, b"old")
            ft.save_tile(b"abc", 1445412480.0, path)
            check_saved()
        for label, name, code in (("c", "fsync", 5), ("d", "replace", 13), ("e", "utime", 1)):
            with self.subTest(label):
                self.write(path, b"old")
                with mock.patch.object(ft.os, name, raiser(code)), self.assertRaises(OSError):
                    ft.save_tile(b"abc", 1445412480.0, path)
                self.assertEqual(read_bytes(path), b"old")
                self.assertFalse(os.path.lexists(tmp))

    def test_ut_fetch_tiles_018(self):  # trace: UT-fetch_tiles-018
        with self.subTest("a"):
            with mock.patch.object(ft, "_software_version", lambda: ("v1.2.3", None)):
                value, out, stderr = self.call_capturing(ft.build_user_agent, "a@b")
            self.assertEqual((value, stderr), ("findsummits/v1.2.3 (mailto:a@b)", ""))
        with self.subTest("b"):
            with mock.patch.object(ft, "_software_version", lambda: ("unknown", "git が無い")):
                value, out, stderr = self.call_capturing(ft.build_user_agent, "a@b")
            tw3 = warn(
                "User-Agent に入れる版を git から取れない: git が無い",
                "版を unknown にして取得を続ける。"
                "ソースツリーが git の作業ツリーで、git のコマンドを使えるかを確かめる",
            )
            self.assertEqual((value, stderr), ("findsummits/unknown (mailto:a@b)", tw3))

        def completed(rc, stdout):
            return subprocess.CompletedProcess(args=[], returncode=rc, stdout=stdout, stderr="")

        def not_found(*args, **kwargs):
            raise FileNotFoundError(2, "No such file or directory", "git")

        cases = [
            ("i", not_found, ("unknown", "git が無い")),
            ("ii", lambda *a, **k: completed(128, ""), ("unknown", "git describe の終了コード 128")),
            ("iii", lambda *a, **k: completed(0, "v1 2\n"), ("unknown", "git describe の出力が版の形でない")),
            ("iv", lambda *a, **k: completed(0, "v1.2.3-4-gabcdef0-dirty\n"), ("v1.2.3-4-gabcdef0-dirty", None)),
        ]
        for label, fake, expected in cases:
            with self.subTest(f"c-{label}"):
                spy = mock.Mock(side_effect=fake)
                with mock.patch.object(ft.subprocess, "run", spy):
                    self.assertEqual(ft._software_version(), expected)
                self.assertEqual(
                    spy.call_args.args[0], ["git", "-C", str(ROOT), "describe", "--tags", "--dirty", "--always"]
                )


class FetchOneTest(FetchCase):
    def fetch(self, tiles_dir, tile=(100, 200), gate=None):
        """fetch_one_tile を DEM10b に呼び、(戻り値, キャッシュのパス, 呼んでから返るまでの秒) を返す。"""
        path = ft._cache_path(tiles_dir, "DEM10b", tile)
        start = time.monotonic()
        value = ft.fetch_one_tile("DEM10b", tile, path, "UA/1", gate if gate is not None else ft._Gate(0))
        return value, path, time.monotonic() - start

    def assert_stop(self, value, server, why, last, retries):
        """_Stop を欄ごとに照らす（path・reason は 'file' でないので None）。"""
        self.assertIsInstance(value, ft._Stop)
        url = server.url() + "/dem_png/14/100/200.png"
        self.assertEqual(
            (value.why, value.kind, value.tile, value.url, value.last, value.retries, value.path, value.reason),
            (why, "DEM10b", (100, 200), url, last, retries, None, None),
        )

    def test_ut_fetch_tiles_019(self):  # trace: UT-fetch_tiles-019
        server = self.start_server()
        value, path, _ = self.fetch(os.path.join(self.tmp, "tiles"))
        self.assertEqual(value, "fetched")
        self.assertEqual(path, os.path.join(self.tmp, "tiles", "dem_png", "14", "100", "200.png"))
        self.assertEqual(read_bytes(path), b"PNG")
        self.assertEqual(os.stat(path).st_mtime, DEFAULT_LM_TS)
        reqs = server.requests()
        self.assertEqual([r["path"] for r in reqs], [TILE_PATH])
        self.assertEqual((reqs[0]["user_agent"], reqs[0]["if_modified_since"]), ("UA/1", None))

    def test_ut_fetch_tiles_020(self):  # trace: UT-fetch_tiles-020
        server = self.start_server()
        server.script(TILE_PATH, [{"status": 304}])
        tiles = os.path.join(self.tmp, "tiles")
        path = ft._cache_path(tiles, "DEM10b", (100, 200))
        self.write(path, b"old")
        os.utime(path, (DEFAULT_LM_TS, DEFAULT_LM_TS))
        value, _, _ = self.fetch(tiles)
        self.assertEqual(value, "unchanged")
        self.assertEqual([r["if_modified_since"] for r in server.requests()], [DEFAULT_LM])
        self.assertEqual(read_bytes(path), b"old")
        self.assertEqual(os.stat(path).st_mtime, DEFAULT_LM_TS)

    def test_ut_fetch_tiles_021(self):  # trace: UT-fetch_tiles-021
        server = self.start_server()
        server.script(TILE_PATH, [{"status": 404}])
        tiles = os.path.join(self.tmp, "tiles")
        path = ft._cache_path(tiles, "DEM10b", (100, 200))
        self.write(path, b"old")
        value, _, _ = self.fetch(tiles)
        self.assertEqual(value, "missing")
        self.assertEqual(read_bytes(path), b"old")

    def test_ut_fetch_tiles_022(self):  # trace: UT-fetch_tiles-022
        cases = [
            ("a", [{"status": 403}], "immediate", "HTTP 403"),
            ("b", [{"status": 301, "headers": {"Location": "/xyz/x.png"}}], "unexpected",
             "HTTP 301（Location: /xyz/x.png）"),
            ("c", [{"status": 206}], "unexpected", "HTTP 206"),
            ("d", [{"status": 304}], "unexpected", "HTTP 304（If-Modified-Since を付けていない要求）"),
            ("e", [{"headers": {"Last-Modified": None}}], "no_last_modified", "HTTP 200（Last-Modified: なし）"),
            ("f", [{"headers": {"Last-Modified": "garbage"}}], "no_last_modified",
             "HTTP 200（Last-Modified: garbage）"),
        ]
        for label, responses, why, last in cases:
            with self.subTest(label):
                server = self.start_server()
                server.script(TILE_PATH, responses)
                tiles = os.path.join(self.fresh_dir(label), "tiles")
                path = ft._cache_path(tiles, "DEM10b", (100, 200))
                if label == "e":
                    self.write(path, b"old")
                    os.utime(path, (1000000000, 1000000000))
                value, _, _ = self.fetch(tiles)
                self.assert_stop(value, server, why, last, 0)
                self.assertEqual([r["path"] for r in server.requests()], [TILE_PATH])
                if label == "e":
                    self.assertEqual(read_bytes(path), b"old")
                    self.assertEqual(os.stat(path).st_mtime, 1000000000)
        with self.subTest("g"):
            server = self.start_server()
            tiles = os.path.join(self.fresh_dir("g"), "tiles")
            path = ft._cache_path(tiles, "DEM10b", (100, 200))
            os.makedirs(path)
            value, _, _ = self.fetch(tiles)
            self.assertIsInstance(value, ft._Stop)
            self.assertEqual((value.why, value.reason), ("file", "ファイルでない"))
            self.assertEqual(server.requests(), [])
        with self.subTest("h"):
            self.short_waits()
            server = self.start_server()
            server.script(TILE_PATH, [{"headers": {"Last-Modified": None}, "body_hold": 2.0}])
            value, _, elapsed = self.fetch(os.path.join(self.fresh_dir("h"), "tiles"))
            self.assert_stop(value, server, "no_last_modified", "HTTP 200（Last-Modified: なし）", 0)
            self.assertEqual(len(server.requests()), 1)
            self.assertLess(elapsed, 0.3)

    def test_ut_fetch_tiles_023(self):  # trace: UT-fetch_tiles-023
        self.short_waits()
        held = {"headers": {}, "body_hold": 2.0}
        with self.subTest("a"):
            server = self.start_server()
            server.script(TILE_PATH, [{"status": 503}] * 6)
            value, _, _ = self.fetch(os.path.join(self.fresh_dir("a"), "tiles"))
            self.assert_stop(value, server, "retry_exceeded", "HTTP 503", 5)
            reqs = server.requests()
            self.assertEqual(len(reqs), 6)
            for k, wait in enumerate((0.05, 0.1, 0.2, 0.4, 0.4)):
                self.assertGreaterEqual(reqs[k + 1]["received"] - reqs[k]["done"], wait - 0.02, k)
        retried = [
            ("b", [{"status": 502}, {}]),
            ("c", [{"delay": 1.0}, {}]),
            ("d", [{"close": True}, {}]),
        ]
        for label, responses in retried:
            with self.subTest(label):
                server = self.start_server()
                server.script(TILE_PATH, responses)
                value, _, _ = self.fetch(os.path.join(self.fresh_dir(label), "tiles"))
                self.assertEqual(value, "fetched")
                self.assertEqual(len(server.requests()), 2)
        with self.subTest("e"):
            server = self.start_server()
            server.script(TILE_PATH, [{"status": 500}] * 6)
            value, _, _ = self.fetch(os.path.join(self.fresh_dir("e"), "tiles"))
            self.assert_stop(value, server, "retry_exceeded", "HTTP 500", 5)
        fast = [
            ("f", {**held, "status": 403}, "immediate", "HTTP 403"),
            ("g", {**held, "status": 429, "headers": {"Retry-After": "1"}}, "retry_after",
             "HTTP 429（Retry-After: 1）"),
        ]
        for label, response, why, last in fast:
            with self.subTest(label):
                server = self.start_server()
                server.script(TILE_PATH, [response])
                value, _, elapsed = self.fetch(os.path.join(self.fresh_dir(label), "tiles"))
                self.assert_stop(value, server, why, last, 0)
                self.assertEqual(len(server.requests()), 1)
                self.assertLess(elapsed, 0.3)
        with self.subTest("h"):
            self._patch(ft, "_TIMEOUT_S", 5.0)
            server = self.start_server()
            server.script(TILE_PATH, [{"body": b"ABCDEFGHIJ", "body_cut": 3}, {}])
            tiles = os.path.join(self.fresh_dir("h"), "tiles")
            value, path, elapsed = self.fetch(tiles)
            self.assertEqual(value, "fetched")
            self.assertTrue(server.wait_done(0, 1.0))
            reqs = server.requests()
            self.assertEqual(len(reqs), 2)
            self.assertEqual(reqs[0]["sent"], 3)
            self.assertLess(elapsed, 2.0)
            self.assertEqual(read_bytes(path), b"PNG")

    def test_ut_fetch_tiles_024(self):  # trace: UT-fetch_tiles-024
        self.short_waits()
        with self.subTest("a"):
            server = self.start_server()
            server.script(TILE_PATH, [{"status": 429, "headers": {"Retry-After": "1"}}])
            value, _, elapsed = self.fetch(os.path.join(self.fresh_dir("a"), "tiles"))
            self.assert_stop(value, server, "retry_after", "HTTP 429（Retry-After: 1）", 0)
            self.assertEqual(len(server.requests()), 1)
            self.assertLess(elapsed, 0.3)
        with self.subTest("b"):
            server = self.start_server()
            server.script(TILE_PATH, [{"status": 503, "headers": {"Retry-After": "0"}}, {}])
            value, _, _ = self.fetch(os.path.join(self.fresh_dir("b"), "tiles"))
            self.assertEqual(value, "fetched")
            reqs = server.requests()
            self.assertGreaterEqual(reqs[1]["received"] - reqs[0]["done"], 0.03)

    def gate_cleanup(self, gate, events):
        """025 の後始末: 待たせている Event を set し、_Gate の stop() を別のスレッドで呼んで 5 秒まで待つ。"""
        for e in events:
            e.set()
        t, _ = run_thread(gate.stop)
        t.join(5)

    def test_ut_fetch_tiles_025(self):  # trace: UT-fetch_tiles-025
        with self.subTest("a"):
            gate, times = ft._Gate(100), []
            try:
                workers = [run_thread(lambda: [gate.send(lambda: times.append(time.monotonic())) for _ in range(2)])
                           for _ in range(2)]
                for t, _ in workers:
                    t.join(5)
                    self.assertFalse(t.is_alive())
                self.assertEqual([box["value"] for _, box in workers], [[True, True], [True, True]])
                times.sort()
                self.assertEqual(len(times), 4)
                for a, b in zip(times, times[1:], strict=False):
                    self.assertGreaterEqual(b - a, 0.09)
            finally:
                self.gate_cleanup(gate, [])
        with self.subTest("b"):
            gate, times, marks = ft._Gate(0), [], {}
            try:

                def pause():
                    marks["pause"] = time.monotonic()
                    gate.pause(0.3)

                p, _ = run_thread(pause)
                p.join(5)
                self.assertFalse(p.is_alive())
                s, box = run_thread(lambda: gate.send(lambda: times.append(time.monotonic())))
                s.join(5)
                self.assertFalse(s.is_alive())
                self.assertIs(box["value"], True)
                self.assertGreaterEqual(times[0] - marks["pause"], 0.28)
            finally:
                self.gate_cleanup(gate, [])
        with self.subTest("c"):
            gate, times, marks = ft._Gate(0), [], {}
            try:
                p, _ = run_thread(lambda: gate.pause(10))
                p.join(5)
                self.assertFalse(p.is_alive())

                def send():
                    value = gate.send(lambda: times.append(time.monotonic()))
                    marks["send_returned"] = time.monotonic()
                    return value

                s, box = run_thread(send)
                time.sleep(0.1)

                def stop():
                    marks["stop"] = time.monotonic()
                    gate.stop()

                st, _ = run_thread(stop)
                st.join(5)
                self.assertFalse(st.is_alive())
                s.join(5)
                self.assertFalse(s.is_alive())
                self.assertIs(box["value"], False)
                self.assertLess(marks["send_returned"] - marks["stop"], 0.3)
                self.assertEqual(times, [])
                sl, sbox = run_thread(lambda: gate.sleep(10))
                sl.join(5)
                self.assertFalse(sl.is_alive())
                self.assertIs(sbox["value"], False)
            finally:
                self.gate_cleanup(gate, [])
        for label in ("d", "e"):
            with self.subTest(label):
                self.check_lock_during_send(label)

    def check_lock_during_send(self, label):
        """025 の (d)(e): A の送信の途中に C の pause・stop が割り込まないこと。"""
        gate, marks = ft._Gate(0), {}
        go, entered, c_ready = threading.Event(), threading.Event(), threading.Event()
        try:

            def do_send_a():
                entered.set()
                go.wait(5)
                marks["a_end"] = time.monotonic()

            a, _ = run_thread(lambda: gate.send(do_send_a))
            self.assertTrue(entered.wait(5))

            def call_c():
                c_ready.set()
                marks["c_call"] = time.monotonic()
                if label == "d":
                    gate.pause(0.5)
                else:
                    gate.stop()
                marks["c_returned"] = time.monotonic()

            c, _ = run_thread(call_c)
            self.assertTrue(c_ready.wait(5))

            def set_go():
                marks["set"] = time.monotonic()
                go.set()

            timer = threading.Timer(0.2, set_go)
            timer.daemon = True
            timer.start()
            c.join(5)
            self.assertFalse(c.is_alive())
            self.assertLess(marks["c_call"], marks["set"])
            self.assertGreaterEqual(marks["c_returned"], marks["a_end"])
            self.assertGreaterEqual(marks["c_returned"], marks["set"])
            a.join(5)
            if label == "e":
                called = []
                b, box = run_thread(lambda: gate.send(lambda: called.append(True)))
                b.join(5)
                self.assertFalse(b.is_alive())
                self.assertIs(box["value"], False)
                self.assertEqual(called, [])
        finally:
            self.gate_cleanup(gate, [go])

    def test_ut_fetch_tiles_046(self):  # trace: UT-fetch_tiles-046
        self._patch(ft, "_FIRST_WAIT_S", 1.0)
        self._patch(ft, "_WAIT_CAP_S", 1.0)
        server = self.start_server()
        server.close_after_each = True
        gate = ft._Gate(0)
        tiles = os.path.join(self.tmp, "tiles")
        first, _, _ = self.fetch(tiles, (100, 200), gate)
        time.sleep(0.1)
        second, _, elapsed = self.fetch(tiles, (100, 201), gate)
        self.assertEqual((first, second), ("fetched", "fetched"))
        self.assertTrue(server.wait_done(1, 1.0))
        reqs = server.requests()
        self.assertEqual(len(reqs), 2)
        self.assertTrue(all(r["done"] is not None and r["sent"] == 3 for r in reqs))
        self.assertNotEqual(reqs[0]["port"], reqs[1]["port"])
        self.assertLess(elapsed, 0.5)


A_TILES = {(100, 200), (100, 201), (101, 200), (101, 201)}  # 小さな範囲の A の DEM10b の 4 枚


class PoolTest(FetchCase):
    def tiles_dir(self, label=None):
        return os.path.join(self.fresh_dir(label) if label else self.tmp, "tiles")

    def test_ut_fetch_tiles_026(self):  # trace: UT-fetch_tiles-026
        self._patch(ft, "_FIRST_WAIT_S", 0.5)
        self._patch(ft, "_WAIT_CAP_S", 1.0)
        for label, status in (("a", 429), ("b", 503)):
            with self.subTest(label):
                self.reset_state()
                server = self.start_server()
                server.script(tile_path(100, 200), [{"status": status, "wait_for": tile_path(100, 201)}, {}])
                server.script(tile_path(100, 201), [{"delay": 0.3}])
                value = ft.download_tiles(A_TILES, self.tiles_dir(label), 2, 0, "UA/1")
                self.assertEqual(value, ({"取得": 4, "変更なし": 0, "未整備": 0}, set()))
                reqs = server.requests()
                first = [r for r in reqs if r["path"] == tile_path(100, 200)]
                t = first[0]["done"]
                self.assertEqual([r for r in reqs if t < r["received"] < t + 0.45], [])
                self.assertGreaterEqual(first[1]["received"], t + 0.45)

    def test_ut_fetch_tiles_027(self):  # trace: UT-fetch_tiles-027
        server = self.start_server()
        server.script(tile_path(100, 201), [{"status": 304}])
        server.script(tile_path(101, 200), [{"status": 404}])
        server.script(tile_path(101, 201), [{"status": 404}])
        tiles = self.tiles_dir()
        self.write(ft._cache_path(tiles, "DEM10b", (100, 201)), b"old")
        kept = ft._cache_path(tiles, "DEM10b", (101, 201))
        self.write(kept, b"old")
        value, out, stderr = self.call_capturing(ft.download_tiles, A_TILES, tiles, 2, 0, "UA/1")
        self.assertEqual(value, ({"取得": 1, "変更なし": 1, "未整備": 2}, {(101, 200), (101, 201)}))
        self.assertTrue(os.path.exists(kept))
        self.assertEqual(
            out,
            "途中経過: DEM10b のタイル 1/4（25%）\n途中経過: DEM10b のタイル 2/4（50%）\n"
            "途中経過: DEM10b のタイル 3/4（75%）\n途中経過: DEM10b のタイル 4/4（100%）\n",
        )
        self.assertEqual(ft._tally["DEM10b"], {"取得": 1, "変更なし": 1, "未整備": 2, "削除": 0})

    def test_ut_fetch_tiles_028(self):  # trace: UT-fetch_tiles-028
        self._patch(ft, "_TIMEOUT_S", 2.0)
        server = self.start_server()
        server.script(tile_path(100, 200), [{"delay": 0.5}])
        server.script(tile_path(100, 201), [{"status": 403, "wait_for": tile_path(100, 200)}])
        tiles = self.tiles_dir()
        code, out, stderr = self.call_stopping(ft.download_tiles, A_TILES, tiles, 2, 0, "UA/1")
        caught = time.monotonic()
        url = server.url() + "/dem_png/14/100/201.png"
        self.assertEqual((code, stderr), (1, tg1("再試行しない応答", "DEM10b 14/100/201", url, "HTTP 403", 0)))
        reqs = server.requests()
        self.assertGreater(caught, [r for r in reqs if r["path"] == tile_path(100, 200)][0]["done"])
        path = ft._cache_path(tiles, "DEM10b", (100, 200))
        self.assertEqual(read_bytes(path), b"PNG")
        self.assertEqual(os.stat(path).st_mtime, DEFAULT_LM_TS)
        self.assertEqual([r for r in reqs if r["path"] in (tile_path(101, 200), tile_path(101, 201))], [])
        leftovers = [n for _, _, names in os.walk(tiles) for n in names if n.endswith(".tmp")]
        self.assertEqual(leftovers, [])

    def test_ut_fetch_tiles_029(self):  # trace: UT-fetch_tiles-029
        eight = grid(range(100, 104), (200, 201))
        with self.subTest("a"):
            server = self.start_server()
            for x, y in eight:
                server.script(tile_path(x, y), [{"delay": 0.2}])
            ft.download_tiles(eight, self.tiles_dir("a"), 2, 0, "UA/1")
            reqs = server.requests()
            self.assertEqual(len(reqs), 8)
            peak = max(sum(1 for o in reqs if o["received"] <= r["received"] < o["done"]) for r in reqs)
            self.assertEqual(peak, 2)
        with self.subTest("b"):
            self.reset_state()
            server = self.start_server()
            ft.download_tiles(eight, self.tiles_dir("b"), 4, 100, "UA/1")
            times = sorted(r["received"] for r in server.requests())
            self.assertEqual(len(times), 8)
            for a, b in zip(times, times[1:], strict=False):
                self.assertGreaterEqual(b - a, 0.09)

    def test_ut_fetch_tiles_030(self):  # trace: UT-fetch_tiles-030
        server = self.start_server()
        tiles = self.tiles_dir()
        self.write(os.path.join(tiles, "dem_png", "14", "100"), b"")
        code, out, stderr = self.call_stopping(ft.download_tiles, {(100, 200)}, tiles, 2, 0, "UA/1")
        path = os.path.join(tiles, "dem_png", "14", "100", "200.png")
        self.assertEqual((code, stderr), (1, tf2(path, "Not a directory")))
        self.assertEqual(server.requests(), [])

    def test_ut_fetch_tiles_047(self):  # trace: UT-fetch_tiles-047
        with self.subTest("a"):
            result = self.run_json_child(
                "barrier = threading.Barrier(3, timeout=5)\n"
                "lock, done_items, work_items, out, result = threading.Lock(), [], [], io.StringIO(), {}\n"
                "def work(item, gate):\n"
                "    with lock:\n"
                "        work_items.append(item)\n"
                "    barrier.wait()\n"
                "    return (item, None, True)\n"
                "def on_done(item, res):\n"
                "    done_items.append(item)\n"
                "    sys.exit(1)\n"
                "try:\n"
                "    with contextlib.redirect_stdout(out):\n"
                "        result['returned'] = ft._run_pool(['a', 'b', 'c'], work, 3, 0, 'x', on_done)\n"
                "except SystemExit as e:\n"
                "    result['exit'] = e.code\n"
                "result.update(on_done=done_items, work=work_items, broken=barrier.broken, stdout=out.getvalue())\n"
                "print(json.dumps(result))\n"
            )
            self.assertEqual(result["exit"], 1)
            self.assertNotIn("returned", result)
            self.assertEqual(sorted(result["on_done"]), ["a", "b", "c"])
            self.assertIs(result["broken"], False)
        with self.subTest("b"):
            result = self.run_json_child(
                "done_items, work_items, out, starts = [], [], io.StringIO(), [0]\n"
                "def work(item, gate):\n"
                "    work_items.append(item)\n"
                "    return (item, None, True)\n"
                "def on_done(item, res):\n"
                "    done_items.append(item)\n"
                "original = threading.Thread.start\n"
                "def counting(self):\n"
                "    starts[0] += 1\n"
                "    return original(self)\n"
                "threading.Thread.start = counting\n"
                "before = threading.active_count()\n"
                "with contextlib.redirect_stdout(out):\n"
                "    returned = ft._run_pool([], work, 2, 0, 'x', on_done)\n"
                "after = threading.active_count()\n"
                "threading.Thread.start = original\n"
                "print(json.dumps({'returned': returned, 'on_done': done_items, 'work': work_items,\n"
                "                  'stdout': out.getvalue(), 'before': before, 'after': after, 'starts': starts[0]}))\n"
            )
            self.assertEqual(
                (result["returned"], result["work"], result["on_done"], result["stdout"]), (None, [], [], "")
            )
            self.assertEqual(result["before"], result["after"])
            self.assertEqual(result["starts"], 0)

    def test_ut_fetch_tiles_048(self):  # trace: UT-fetch_tiles-048
        short = {"_FIRST_WAIT_S": 0.05, "_WAIT_CAP_S": 0.4, "_TIMEOUT_S": 0.5}
        cases = [
            ("a", short, [{"status": 503}] * 6,
             lambda url: tg1("再試行の上限を超えた", "DEM10b 14/100/200", url, "HTTP 503", 5)),
            ("b", {}, [{"status": 429, "headers": {"Retry-After": "901"}}],
             lambda url: tg1("Retry-After が 1 回の待ちの上限の 900 秒を超えた", "DEM10b 14/100/200", url,
                             "HTTP 429（Retry-After: 901）", 0)),
            ("c", short, [{"status": 301, "headers": {"Location": "/xyz/x.png"}}],
             lambda url: tg1("想定外の応答", "DEM10b 14/100/200", url, "HTTP 301（Location: /xyz/x.png）", 0)),
            ("d", short, [{"headers": {"Last-Modified": None}}],
             lambda url: tg2("DEM10b 14/100/200", url, "HTTP 200（Last-Modified: なし）")),
        ]
        for label, consts, responses, expected in cases:
            with self.subTest(label), mock.patch.multiple(ft, **consts) if consts else contextlib.nullcontext():
                self.reset_state()
                server = self.start_server()
                server.script(TILE_PATH, responses)
                code, out, stderr = self.call_stopping(
                    ft.download_tiles, {(100, 200)}, self.tiles_dir(label), 1, 0, "UA/1"
                )
                url = server.url() + "/dem_png/14/100/200.png"
                self.assertEqual((code, out, stderr), (1, "", expected(url)))

    def test_ut_fetch_tiles_052(self):  # trace: UT-fetch_tiles-052
        result = self.run_json_child(
            "lock, done_items, work_items, out = threading.Lock(), [], [], io.StringIO()\n"
            "state = {'first': True, 'timed_out': False}\n"
            "def work(item, gate):\n"
            "    with lock:\n"
            "        work_items.append(item)\n"
            "    return (item, None, True)\n"
            "def on_done(item, res):\n"
            "    done_items.append(item)\n"
            "    if state['first']:\n"
            "        state['first'] = False\n"
            "        deadline = time.monotonic() + 5\n"
            "        while len(work_items) < 13:\n"
            "            if time.monotonic() >= deadline:\n"
            "                state['timed_out'] = True\n"
            "                break\n"
            "            time.sleep(0.01)\n"
            "    sys.exit(1)\n"
            "before = threading.active_count()\n"
            "exc = None\n"
            "try:\n"
            "    with contextlib.redirect_stdout(out):\n"
            "        ft._run_pool(list(range(2000)), work, 4, 0, 'x', on_done)\n"
            "except BaseException as e:\n"
            "    exc = e\n"
            "after = threading.active_count()\n"
            "print(json.dumps({'exc': type(exc).__name__ if exc is not None else None,\n"
            "                  'code': getattr(exc, 'code', None), 'on_done': done_items, 'work': work_items,\n"
            "                  'stdout': out.getvalue(), 'before': before, 'after': after,\n"
            "                  'timed_out': state['timed_out']}))\n"
        )
        self.assertEqual((result["exc"], result["code"]), ("SystemExit", 1))
        self.assertEqual(len(result["on_done"]), len(set(result["on_done"])))
        self.assertEqual(set(result["on_done"]), set(result["work"]))
        self.assertEqual(len(result["work"]), 13)
        self.assertIs(result["timed_out"], False)
        self.assertEqual(result["stdout"], "")
        self.assertEqual(result["before"], result["after"])


UT012_DEM10B = {(100, 200), (100, 201), (101, 200), (101, 201), (102, 200), (102, 201), (103, 200)}
DEM5_KINDS = ("DEM5a", "DEM5b", "DEM5c")
ZERO5 = {"取得": 0, "変更なし": 0, "未整備": 0, "削除": 0}


class Dem5Test(FetchCase):
    def test_ut_fetch_tiles_031(self):  # trace: UT-fetch_tiles-031
        self.use_small_ranges()
        a_tiles = A_TILES
        with self.subTest("a"):
            tiles = os.path.join(self.fresh_dir("a"), "tiles")
            for t in a_tiles:
                self.write(ft._cache_path(tiles, "DEM10b", t), b"old")
            code, out, stderr = self.call_stopping(
                ft.check_dem10b_meshes, {"5339", "5340"}, UT012_DEM10B, a_tiles, tiles
            )
            self.assertEqual((code, stderr), (1, td1("5339（4 枚）")))
            for t in a_tiles:
                self.assertTrue(os.path.exists(ft._cache_path(tiles, "DEM10b", t)))
        with self.subTest("b"):
            self.reset_state()
            tiles = os.path.join(self.fresh_dir("b"), "tiles")
            for t in ((100, 200), (103, 200), (101, 200)):
                self.write(ft._cache_path(tiles, "DEM10b", t), b"old")
            value = ft.check_dem10b_meshes({"5339", "5340"}, UT012_DEM10B, {(100, 200), (103, 200)}, tiles)
            self.assertEqual(value, 2)
            self.assertFalse(os.path.exists(ft._cache_path(tiles, "DEM10b", (100, 200))))
            self.assertFalse(os.path.exists(ft._cache_path(tiles, "DEM10b", (103, 200))))
            self.assertTrue(os.path.exists(ft._cache_path(tiles, "DEM10b", (101, 200))))
        b_dem10b, _ = ft.list_fetch_tiles({"5340", "5341"}, {(207, 403), (209, 403)})
        with self.subTest("c"):
            self.reset_state()
            tiles = os.path.join(self.fresh_dir("c"), "tiles")
            self.assertEqual(ft.check_dem10b_meshes({"5340", "5341"}, b_dem10b, set(), tiles), 0)
        with self.subTest("d"):
            self.reset_state()
            tiles = os.path.join(self.fresh_dir("d"), "tiles")
            b_three = {(102, 200), (102, 201), (103, 200)}
            code, out, stderr = self.call_stopping(
                ft.check_dem10b_meshes, {"5340", "5341"}, b_dem10b, b_three, tiles
            )
            self.assertEqual((code, stderr), (1, td1("5340（3 枚）")))

    def test_ut_fetch_tiles_033(self):  # trace: UT-fetch_tiles-033
        p1, p2, p3, p4, p5, p6, s = (200, 400), (200, 401), (201, 400), (201, 401), (202, 400), (203, 400), (202, 401)
        server = self.start_server()
        server.script(dem5_path("DEM5a", p2), [{"status": 404}])
        server.script(dem5_path("DEM5a", p3), [{"status": 404}])
        server.script(dem5_path("DEM5b", p3), [{"status": 404}])
        server.script(dem5_path("DEM5a", p4), [{"status": 304}])
        server.script(dem5_path("DEM5a", p5), [{"status": 404}])
        server.script(dem5_path("DEM5b", p5), [{"status": 304}])
        for kind in DEM5_KINDS:
            server.script(dem5_path(kind, p6), [{"status": 404}])
        tiles = os.path.join(self.tmp, "tiles")
        placed = {p1: "bc", p2: "ac", p4: "ab", p5: "bc", p6: "b", s: "a"}
        for pos, kinds in placed.items():
            for k in kinds:
                path = ft._cache_path(tiles, f"DEM5{k}", pos)
                self.write(path, b"old")
                os.utime(path, (1000000000, 1000000000))
        value, out, stderr = self.call_capturing(
            ft.download_dem5, {p1, p2, p3, p4, p5, p6, s}, {s}, tiles, 2, 0, "UA/1"
        )
        reqs = [r["path"] for r in server.requests()]
        expected_reqs = {p1: "a", p2: "ab", p3: "abc", p4: "a", p5: "ab", p6: "abc", s: ""}
        for pos, kinds in expected_reqs.items():
            with self.subTest(requests=pos):
                mine = [p for p in reqs if p in {dem5_path(k, pos) for k in DEM5_KINDS}]
                self.assertEqual(mine, [dem5_path(f"DEM5{k}", pos) for k in kinds])
        expected_cache = {p1: "a", p2: "b", p3: "c", p4: "a", p5: "b", p6: "", s: "a"}
        for pos, kinds in expected_cache.items():
            with self.subTest(cache=pos):
                present = "".join(k for k in "abc" if os.path.exists(ft._cache_path(tiles, f"DEM5{k}", pos)))
                self.assertEqual(present, kinds)
        for pos, kind in ((p4, "DEM5a"), (p5, "DEM5b"), (s, "DEM5a")):
            with self.subTest(unchanged=(pos, kind)):
                path = ft._cache_path(tiles, kind, pos)
                self.assertEqual((read_bytes(path), os.stat(path).st_mtime), (b"old", 1000000000))
        names = ("取得", "変更なし", "未整備", "404 で削除", "下位で削除")
        self.assertEqual(
            value,
            (
                {
                    "DEM5a": dict(zip(names, (1, 1, 4, 1, 0), strict=True)),
                    "DEM5b": dict(zip(names, (1, 1, 2, 1, 2), strict=True)),
                    "DEM5c": dict(zip(names, (1, 0, 1, 0, 3), strict=True)),
                },
                1,
            ),
        )
        self.assertEqual(
            out,
            "".join(
                f"途中経過: DEM5 の位置 {n}/6（{pct}%）\n"
                for n, pct in ((1, 16), (2, 33), (3, 50), (4, 66), (5, 83), (6, 100))
            ),
        )

    def test_ut_fetch_tiles_042(self):  # trace: UT-fetch_tiles-042
        p1 = (200, 400)
        server = self.start_server()
        server.script(dem5_path("DEM5a", p1), [{"status": 404}])
        server.script(dem5_path("DEM5b", p1), [{"status": 403}])
        tiles = os.path.join(self.tmp, "tiles")
        cache = ft._cache_path(tiles, "DEM5a", p1)
        self.write(cache, b"old")
        code, out, stderr = self.call_stopping(ft.download_dem5, {p1}, set(), tiles, 1, 0, "UA/1")
        url = server.url() + "/dem5b_png/15/200/400.png"
        self.assertEqual((code, stderr), (1, tg1("再試行しない応答", "DEM5b 15/200/400", url, "HTTP 403", 0)))
        self.assertFalse(os.path.exists(cache))
        self.assertEqual(ft._tally["DEM5a"], {**ZERO5, "未整備": 1, "削除": 1})
        self.assertEqual(ft._tally["DEM5b"], ZERO5)
        self.assertEqual(out, "")

    def test_ut_fetch_tiles_045(self):  # trace: UT-fetch_tiles-045
        server = self.start_server()
        tiles = os.path.join(self.tmp, "tiles")
        ft.download_tiles({(100, 200)}, tiles, 1, 300, "UA/1")
        ft.download_dem5({(200, 400)}, set(), tiles, 1, 300, "UA/1")
        reqs = server.requests()
        self.assertEqual(len(reqs), 2)
        self.assertGreaterEqual(reqs[1]["received"] - reqs[0]["received"], 0.27)

    def test_ut_fetch_tiles_053(self):  # trace: UT-fetch_tiles-053
        p1, p2 = (200, 400), (200, 401)
        event = threading.Event()
        server = self.start_server()
        server.script(dem5_path("DEM5a", p1), [{"status": 404, "hold": event}])
        server.script(dem5_path("DEM5a", p2), [{"status": 403, "wait_for": dem5_path("DEM5a", p1)}])
        tiles = os.path.join(self.tmp, "tiles")
        cache = ft._cache_path(tiles, "DEM5a", p1)
        self.write(cache, b"old")
        marks = {"returned": False, "timed_out": False, "returned_at_set": None}

        def release():
            deadline = time.monotonic() + 5
            while True:
                gate = ft._gate
                if gate is not None:
                    with gate.cond:
                        if gate.stopping:
                            break
                if time.monotonic() >= deadline:
                    marks["timed_out"] = True
                    break
                time.sleep(0.01)
            marks["returned_at_set"] = marks["returned"]
            event.set()

        t, _ = run_thread(release)
        try:
            code, out, stderr = self.call_stopping(
                ft.download_dem5, {p1, p2}, set(), tiles, 2, 0, "UA/1"
            )
        finally:
            marks["returned"] = True
            event.set()
        t.join(5)
        url = server.url() + "/dem5a_png/15/200/401.png"
        self.assertEqual(code, 1)
        self.assertEqual(
            stderr.splitlines()[0],
            f"ERROR: 標高タイルの取得を止めた（再試行しない応答）: DEM5a 15/200/401（{url}）: "
            "最後の応答 HTTP 403、再試行 0 回",
        )
        self.assertIs(marks["timed_out"], False)
        self.assertEqual(
            sorted(r["path"] for r in server.requests()), sorted([dem5_path("DEM5a", p1), dem5_path("DEM5a", p2)])
        )
        self.assertIs(marks["returned_at_set"], False)
        self.assertFalse(os.path.exists(cache))
        self.assertEqual(ft._tally["DEM5a"], {**ZERO5, "未整備": 1, "削除": 1})
        self.assertEqual((ft._tally["DEM5b"], ft._tally["DEM5c"]), (ZERO5, ZERO5))
        self.assertEqual(out, "")


if __name__ == "__main__":
    unittest.main()
