"""scripts/fetch_tiles.py の単体テスト（UT 4.1 CMP2 タイル取得）。

期待値は LLD 4.1・2.1〜2.4、UT 4.1、HLD 4.1 から導いた値で、
fetch_tiles や common の定数・出力から写していない。
"""

import contextlib
import email.utils
import fcntl
import importlib
import io
import json
import math
import os
import re
import select
import shutil
import signal
import socket
import ssl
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

    def __init__(self, idle_timeout=None, tls=None):
        """idle_timeout: 要求を待つアイドルの接続を切る秒数（None なら切らない）。
        tls: (証明書のパス, 鍵のパス)。与えると TLS で待ち受ける。"""
        self._cond = threading.Condition()
        self._scripts = {}
        self._counts = {}
        self._records = []
        self._sockets = []
        self.connections = 0  # 受け入れた接続の数（TLS は手順を終えたもの）
        self.handshakes = 0  # TLS の手順を始めた接続の数
        self.tls = tls is not None
        self.close_after_each = False  # UT-fetch_tiles-046: どの応答の後にもハンドラの側で接続を切る
        server = self

        class Handler(BaseHTTPRequestHandler):
            protocol_version = "HTTP/1.1"
            timeout = idle_timeout

            def setup(self):
                if server.tls:
                    with server._cond:
                        server.handshakes += 1
                    # 既定の包み方は accept() の中で手順を済ませるので、タイムアウトを付けてからここで行う
                    self.request.settimeout(5)
                    self.request.do_handshake()
                    self.request.settimeout(idle_timeout)
                super().setup()
                with server._cond:
                    server.connections += 1
                    server._sockets.append(self.request)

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
        if tls is not None:
            context = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)
            context.load_cert_chain(*tls)
            self.httpd.socket = context.wrap_socket(self.httpd.socket, server_side=True, do_handshake_on_connect=False)
        self._thread = threading.Thread(target=self.httpd.serve_forever, daemon=True)
        self._thread.start()

    def url(self):
        scheme = "https" if self.tls else "http"
        return f"{scheme}://127.0.0.1:{self.httpd.server_address[1]}/xyz"

    def close_connections(self):
        """開いている受け入れた接続を、サーバーの側からすべて切る。"""
        with self._cond:
            sockets = list(self._sockets)
        for sock in sockets:
            with contextlib.suppress(OSError):
                sock.shutdown(socket.SHUT_RDWR)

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
                "status": None,  # 応答を全部返し終えたときだけ、その状態コード
            }
            self._records.append(rec)
            self._cond.notify_all()
        sent = 0
        try:
            sent = self._respond(h, resp, rec)
        except OSError:
            h.close_connection = True
        if self.close_after_each:
            h.close_connection = True
        with self._cond:
            rec["done"] = time.monotonic()
            rec["sent"] = sent
            self._cond.notify_all()

    def _respond(self, h, resp, rec):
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
            rec["status"] = status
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
        rec["status"] = status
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


def tg3(tile, url, last, retries, rerun=RERUN_BASE):
    return err(
        f"標高タイルの取得を止めた（TLS の証明書を確かめられない）: {tile}（{url}）: {last}、再試行 {retries} 回",
        f"OS の時刻と CA 証明書（Debian では ca-certificates）を確かめてから {rerun} を起動し直す。"
        "途中に通信を検査する装置（プロキシなど）があれば、その設定も確かめる"
        "（取得済みのタイルは残っていて、起動し直すと If-Modified-Since で更新のあったタイルだけを取り直す）"
        "。直らなければ、上の URL と失敗の理由を、通信を検査する装置の管理者か取得元に伝える",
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

    def make_cert(self):
        """openssl で自己署名の証明書と鍵を <tmp> に作り、(証明書, 鍵) のパスを返す（UT 4.1 の前置き）。"""
        cert, key = os.path.join(self.tmp, "cert.pem"), os.path.join(self.tmp, "key.pem")
        subprocess.run(
            ["openssl", "req", "-x509", "-newkey", "ec", "-pkeyopt", "ec_paramgen_curve:P-256", "-nodes",
             "-days", "1", "-subj", "/CN=127.0.0.1", "-addext", "subjectAltName=IP:127.0.0.1",
             "-keyout", key, "-out", cert],
            check=True, capture_output=True, timeout=60,
        )
        return cert, key

    def start_server(self, **options):
        """模擬サーバーを起こし、_BASE_URL をその URL に差し替える（ケースが途中で失敗しても止める）。"""
        server = MockServer(**options)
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
        with self.subTest("f"):
            gate, called = ft._Gate(100), []
            try:
                first, second, nexts, owned = {}, {}, [], []

                def ready_with(value):
                    def ready():
                        owned.append(gate.cond._is_owned())
                        return value

                    return ready

                def run_f():
                    with gate.cond:
                        nexts.append(gate.next_start)
                    first["value"] = gate.send(lambda: called.append("first"), ready_with(False))
                    with gate.cond:
                        nexts.append(gate.next_start)
                    first["called"] = list(called)
                    second["value"] = gate.send(lambda: called.append("second"), ready_with(True))

                t, _ = run_thread(run_f)
                t.join(5)
                self.assertFalse(t.is_alive())
                self.assertIsNone(first["value"])
                self.assertEqual(first["called"], [])
                self.assertEqual(nexts, [0.0, 0.0])
                self.assertIs(second["value"], True)
                self.assertEqual(called, ["second"])
                self.assertEqual(owned, [True, True])
            finally:
                self.gate_cleanup(gate, [])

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

    def test_ut_fetch_tiles_054(self):  # trace: UT-fetch_tiles-054
        self._patch(ft, "_FIRST_WAIT_S", 2.0)
        self._patch(ft, "_WAIT_CAP_S", 2.0)
        self._patch(ft, "_TIMEOUT_S", 0.5)
        tiles = os.path.join(self.tmp, "tiles")
        with self.subTest("a"):
            server = self.start_server()
            gate = ft._Gate(0)
            w, d, marks = threading.Event(), threading.Event(), {}

            class WaitHook:
                """gate.cond の包み。wait の最初の呼び出しで W を set し、D の set を待ってから元の wait に渡す。"""

                def __init__(self, inner):
                    self.inner = inner

                def __enter__(self):
                    return self.inner.__enter__()

                def __exit__(self, *exc):
                    return self.inner.__exit__(*exc)

                def wait(self, timeout=None):
                    if not w.is_set():
                        w.set()
                        marks["d_in_time"] = d.wait(5)
                    return self.inner.wait(timeout)

                def notify_all(self):
                    self.inner.notify_all()

            gate.cond = WaitHook(gate.cond)
            try:
                first, _, _ = self.fetch(tiles, (100, 200), gate)

                def kill():
                    marks["w_in_time"] = w.wait(5)
                    server.close_connections()
                    d.set()

                k, _ = run_thread(kill)
                gate.pause(1.0)
                second, _, elapsed = self.fetch(tiles, (100, 201), gate)
                k.join(5)
                self.assertFalse(k.is_alive())
            finally:
                d.set()
                self.gate_cleanup(gate, [])
            self.assertTrue(marks.get("w_in_time") and marks.get("d_in_time"))
            self.assertEqual((first, second), ("fetched", "fetched"))
            self.assertTrue(server.wait_done(1, 1.0))
            reqs = server.requests()
            self.assertEqual(len(reqs), 2)
            self.assertTrue(all(r["done"] is not None and r["sent"] == 3 for r in reqs))
            self.assertNotEqual(reqs[0]["port"], reqs[1]["port"])
            self.assertLess(elapsed, 1.8)
            ft._close_connection()
        with self.subTest("b"):
            server = self.start_server(idle_timeout=0.3)
            server.script(TILE_PATH, [{"status": 503, "headers": {"Retry-After": "1"}}, {}])
            value, _, elapsed = self.fetch(os.path.join(self.tmp, "tiles-b"))
            self.assertEqual(value, "fetched")
            self.assertTrue(server.wait_done(1, 1.0))
            reqs = server.requests()
            self.assertEqual(len(reqs), 2)
            self.assertTrue(all(r["done"] is not None for r in reqs))
            self.assertEqual(server.connections, 2)
            self.assertEqual([r["status"] for r in reqs], [503, 200])
            self.assertGreaterEqual(reqs[1]["received"] - reqs[0]["done"], 1.8)
            self.assertLess(elapsed, 3.5)
            ft._close_connection()
        with self.subTest("c"):
            self._patch(ft, "_FIRST_WAIT_S", 0.5)
            self._patch(ft, "_WAIT_CAP_S", 0.5)
            server = self.start_server()

            class FlakyGate(ft._Gate):
                """send が 1 回目と 2 回目は ready も do_send も呼ばずに None を返し、3 回目からは元の send を呼ぶ。"""

                def __init__(self, interval_ms):
                    super().__init__(interval_ms)
                    self.calls = 0
                    self.order = []

                def send(self, do_send, ready=None):
                    self.calls += 1
                    self.order.append("send")
                    if self.calls <= 2:
                        return None
                    return super().send(do_send, ready)

                def sleep(self, seconds):
                    self.order.append("sleep")
                    return super().sleep(seconds)

            flaky = FlakyGate(0)
            value, _, elapsed = self.fetch(os.path.join(self.tmp, "tiles-c"), gate=flaky)
            self.assertEqual(flaky.order, ["send", "send", "sleep", "send", "send"])
            self.assertEqual(value, "fetched")
            self.assertEqual(len(server.requests()), 1)
            self.assertGreaterEqual(elapsed, 0.48)
            ft._close_connection()
        with self.subTest("d"):
            cert, key = self.make_cert()
            server = self.start_server(tls=(cert, key))
            original = ft.ssl.create_default_context

            def trusting_context(*args, **kwargs):
                context = original(*args, **kwargs)
                context.load_verify_locations(cert)
                return context

            self._patch(ft.ssl, "create_default_context", trusting_context)

            class SlowSecondSend(ft._Gate):
                """send の 2 回目だけ、0.3 秒眠ってから元の send を呼ぶ（張った直後の接続にチケットが届くのを待つ）。"""

                calls = 0
                seen = None

                def send(self, do_send, ready=None):
                    self.calls += 1
                    if self.calls == 2:
                        time.sleep(0.3)
                        sock = ft._local.conn.sock
                        self.seen = (sock.version(), bool(select.select([sock], [], [], 0)[0]))
                    return super().send(do_send, ready)

            slow = SlowSecondSend(0)
            value, _, elapsed = self.fetch(os.path.join(self.tmp, "tiles-d"), gate=slow)
            self.assertEqual(slow.seen, ("TLSv1.3", True))  # チケットが届いていること
            self.assertEqual(value, "fetched")
            self.assertEqual(len(server.requests()), 1)
            self.assertEqual(server.connections, 1)
            self.assertLess(elapsed, 0.6)
            ft._close_connection()
        with self.subTest("e"):
            self._patch(ft, "_FIRST_WAIT_S", 0.5)
            self._patch(ft, "_WAIT_CAP_S", 0.5)
            server = self.start_server()

            class CutBeforeSecondSend(ft._Gate):
                """send の 2 回目（張り直した後の最初の send）の前に、サーバーの側から接続を切る。"""

                calls = 0

                def send(self, do_send, ready=None):
                    self.calls += 1
                    if self.calls == 2:
                        time.sleep(0.1)
                        server.close_connections()
                        time.sleep(0.1)
                    return super().send(do_send, ready)

            value, _, elapsed = self.fetch(os.path.join(self.tmp, "tiles-e"), gate=CutBeforeSecondSend(0))
            self.assertEqual(value, "fetched")
            self.assertEqual(len(server.requests()), 1)
            self.assertEqual(server.connections, 2)
            self.assertGreaterEqual(elapsed, 0.48)
            ft._close_connection()

    def test_ut_fetch_tiles_055(self):  # trace: UT-fetch_tiles-055
        cert, key = self.make_cert()
        self._patch(ft, "_FIRST_WAIT_S", 1.0)
        self._patch(ft, "_WAIT_CAP_S", 1.0)
        self._patch(ft, "_TIMEOUT_S", 0.5)
        server = self.start_server(tls=(cert, key))
        with self.subTest("a"):
            value, _, elapsed = self.fetch(os.path.join(self.tmp, "tiles-a"))
            self.assert_stop(value, server, "tls_verify", "TLS の証明書の検証の失敗（self-signed certificate）", 0)
            self.assertEqual(server.requests(), [])
            self.assertEqual(server.handshakes, 1)
            self.assertLess(elapsed, 0.9)
        self.reset_state()
        ft._close_connection()
        with self.subTest("b"):
            url = server.url() + "/dem_png/14/100/200.png"
            code, out, stderr = self.call_stopping(
                ft.download_tiles, {(100, 200)}, os.path.join(self.tmp, "tiles-b"), 1, 0, "UA/1"
            )
            self.assertEqual(
                (code, out, stderr),
                (1, "", tg3("DEM10b 14/100/200", url, "TLS の証明書の検証の失敗（self-signed certificate）", 0)),
            )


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


# LLD 4.1.4 の使い方の文（最後の行の後にも LF）
HELP_TEXT = (
    "使い方: venv/bin/python3 scripts/fetch_tiles.py [--config <パス>] [--mesh <メッシュコードかファイル>]\n"
    "       venv/bin/python3 scripts/fetch_tiles.py --help\n"
    "\n"
    "国土地理院のタイルサーバーから標高タイル（DEM10b と DEM5a〜5c）を取得してキャッシュに置き、"
    "取得を終えたメッシュを取得完了の記録に残す。\n"
    "\n"
    "  --config <パス>  設定ファイル（省くとソースツリーの params/config.ini）\n"
    "  --mesh <値>      取得するメッシュ。4 桁のメッシュコードか、1 行 1 件で書いたファイルのパス（省くと日本全土）\n"
    "  --help           この使い方を出して終わる\n"
)
STAMP = re.compile(r"^\d{4}-\d{2}-\d{2}T\d{2}:\d{2}:\d{2}[+-]\d{2}:\d{2} ")
UA = "findsummits/v0-test (mailto:test@example.com)"
TL6_KEPT = "今回の対象のメッシュは取得完了の記録から外したまま（起動し直して正常に終えると記録に戻る）"
TL6_REMOVING = (
    "今回の対象のメッシュを取得完了の記録から外す段に入った後に止まった"
    "（外れていても、起動し直して正常に終えると記録に戻る）"
)
MESH_ACTION = "--mesh に、4 桁のメッシュコードか、メッシュコードを 1 行 1 件で書いたファイルのパスを渡す"


def l3(code, how=""):
    """L3 の行の形（終了時刻と所要時間は形で照らす）。"""
    return re.compile(
        rf"^終了: 終了コード {code}{re.escape(how)}、終了時刻 "
        r"\d{4}-\d{2}-\d{2}T\d{2}:\d{2}:\d{2}[+-]\d{2}:\d{2}、所要時間 \d+\.\d{3} 秒$"
    )


L3_TERM = l3(143, "（SIGTERM を受けて止まった）")


def assert_kind_forms(case, lines):
    """TL4〜TL6 の種別ごとの 4 行が、種別の順と形に合うこと（値は問わない）。"""
    case.assertEqual(len(lines), len(KIND_ORDER))
    for kind, line in zip(KIND_ORDER, lines, strict=True):
        case.assertRegex(line, rf"^{kind}: 取得 \d+、変更なし \d+、未整備 \d+、削除 \d+$")


def kind_lines(values=None):
    """TL4〜TL6 の種別ごとの 4 行。values は種別 → (取得, 変更なし, 未整備, 削除)。書かない種別は 0。"""
    values = values or {}
    return [
        "{}: 取得 {}、変更なし {}、未整備 {}、削除 {}".format(k, *values.get(k, (0, 0, 0, 0))) for k in KIND_ORDER
    ]


def tl6(stage, values=None, last=None):
    return [f"結果の要約: 途中で止まった（{stage}）。終えた分:", *kind_lines(values), *([last] if last else [])]


class MainTest(FetchCase):
    """main のケース（UT 4.1 の「子のプロセス」）。"""

    def make_tree(self, label="t"):
        """UT 4.1 の「子のプロセス」の準備（入力ごとに作り直す）。<tmp> を返す。"""
        root = self.fresh_dir(label)
        scripts = os.path.join(root, "src", "scripts")
        os.makedirs(scripts)
        for name in ("fetch_tiles.py", "common.py"):
            shutil.copy(ROOT / "scripts" / name, scripts)
        self.write(os.path.join(root, "src", "params", "mesh_list_japan.txt"), b"5339\n5340\n6848\n")
        self.write(
            os.path.join(root, "c.ini"),
            (
                f"[paths]\ndata_dir = {root}/data\nlog_dir = {root}/logs\n"
                "[fetch]\nuser_agent_email = test@example.com\nmax_parallel = 2\ninterval_ms = 0\n"
            ).encode(),
        )
        boundaries = os.path.join(root, "data", "boundaries")
        self.write(os.path.join(boundaries, "nt_excluded_tiles.txt"), b"207 403\n209 403\n")
        self.write(os.path.join(boundaries, "nt_excluded_meshes.txt"), b"6848\n")
        self.write(os.path.join(boundaries, "n03_version.txt"), b"20250101\n")
        os.mkdir(os.path.join(root, "work"))
        return root

    def child_program(self, root, server, args, extra=""):
        """試験用の短いプログラム。引数の前に --config ../c.ini を付ける（ケースが --config を書いたときを除く）。"""
        argv = list(args) if "--config" in args else ["--config", "../c.ini", *args]
        return (
            "import sys\n"
            f"sys.path.insert(0, {os.path.join(root, 'src', 'scripts')!r})\n"
            "import fetch_tiles\n"
            f"fetch_tiles._BASE_URL = {server.url()!r}\n"
            "fetch_tiles._FIRST_WAIT_S = 0.05\n"
            "fetch_tiles._WAIT_CAP_S = 0.4\n"
            "fetch_tiles._TIMEOUT_S = 1.0\n"
            f"_RANGES = {SMALL_RANGES!r}\n"
            "def _small_mesh_tile_range(mesh, z):\n"
            "    return _RANGES[(mesh, z)]\n"
            "fetch_tiles.mesh_tile_range = _small_mesh_tile_range\n"
            "fetch_tiles._software_version = lambda: ('v0-test', None)\n"
            f"{extra}\n"
            f"sys.argv = ['fetch_tiles.py', *{argv!r}]\n"
            "fetch_tiles.main()\n"
        )

    def spawn_program(self, root, program):
        """子を cwd=<tmp>/work・自分のプロセスグループで起こす。(Popen, 期限) を返す。"""
        deadline = time.monotonic() + CHILD_LIMIT
        proc = subprocess.Popen(
            [sys.executable, "-c", program],
            cwd=os.path.join(root, "work"),
            stdin=subprocess.DEVNULL,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            process_group=0,
        )
        self.addCleanup(self._reap, proc)
        return proc, deadline

    def run_program(self, root, program):
        return self.run_child_code(program, cwd=os.path.join(root, "work"))

    def log_names(self, log_dir):
        return set(os.listdir(log_dir)) if os.path.isdir(log_dir) else set()

    def new_log_lines(self, log_dir, before=frozenset()):
        """新しくできたログファイル 1 つの行を、先頭の時刻と空白を除いて返す。"""
        new = self.log_names(log_dir) - set(before)
        self.assertEqual(len(new), 1, new)
        with open(os.path.join(log_dir, new.pop()), encoding="utf-8") as f:
            lines = f.read().split("\n")
        self.assertEqual(lines[-1], "")
        stripped = []
        for line in lines[:-1]:
            self.assertRegex(line, STAMP)
            stripped.append(STAMP.sub("", line, count=1))
        return stripped

    def logs(self, root):
        return self.new_log_lines(os.path.join(root, "logs"))

    def record(self, root):
        return os.path.join(root, "data", "tiles", "fetch_complete.txt")

    def cache(self, root, kind, tile):
        return ft._cache_path(os.path.join(root, "data", "tiles"), kind, tile)

    def rerun(self, root, mesh=None):
        return f"{RERUN_BASE} --config {root}/c.ini" + (f" --mesh {mesh}" if mesh is not None else "")

    def tmp_leftovers(self, root):
        tiles = os.path.join(root, "data", "tiles")
        return [n for _, _, names in os.walk(tiles) for n in names if n.endswith(".tmp")]

    def snapshot(self, *paths):
        return {p: (read_bytes(p), os.stat(p).st_mtime_ns) for p in paths}

    def assert_tail(self, lines, summary, l3_pattern):
        """ログの最後が L3 で、その前が要約の行（summary）であること。"""
        self.assertRegex(lines[-1], l3_pattern)
        self.assertEqual(lines[-1 - len(summary) : -1], summary)

    def test_ut_fetch_tiles_003(self):  # trace: UT-fetch_tiles-003
        helps = [("a", ["--mesh", "5339", "--help", "--foo"]), ("c", ["--config", "", "--help"]),
                 ("d", ["--mesh", "", "--help"])]
        for label, args in helps:
            with self.subTest(label):
                root = self.make_tree(label)
                server = self.start_server()
                r = self.run_program(root, self.child_program(root, server, args))
                self.assertEqual((r.returncode, r.stdout.decode(), r.stderr), (0, HELP_TEXT, b""))
                self.assertFalse(os.path.lexists(os.path.join(root, "data", "findsummits.lock")))
                self.assertFalse(os.path.lexists(os.path.join(root, "logs")))
                self.assertEqual(server.requests(), [])
        with self.subTest("b"):
            root = self.make_tree("b")
            server = self.start_server()
            r = self.run_program(root, self.child_program(root, server, ["--foo", "--help"]))
            expected = err(
                "fetch_tiles の知らない引数: --foo",
                f"使える引数は --config・--mesh・--help（{HELP_CMD} で使い方を出す）",
            )
            self.assertEqual((r.returncode, r.stdout, r.stderr.decode()), (2, b"", expected))
        with self.subTest("e"):
            root = self.make_tree("e")
            server = self.start_server()
            r = self.run_program(root, self.child_program(root, server, ["--mesh", ""]))
            self.assertEqual(
                (r.returncode, r.stdout, r.stderr.decode()), (2, b"", err("--mesh の値が空", MESH_ACTION))
            )
            self.assertFalse(os.path.lexists(os.path.join(root, "data", "findsummits.lock")))
            self.assertFalse(os.path.lexists(os.path.join(root, "logs")))
            self.assertEqual(server.requests(), [])

    def test_ut_fetch_tiles_034(self):  # trace: UT-fetch_tiles-034
        root = self.make_tree()
        server = self.start_server()
        r = self.run_program(root, self.child_program(root, server, ["--mesh", "5339"]))
        self.assertEqual(r.returncode, 0, r.stderr.decode())
        self.assertEqual(read_bytes(self.record(root)), b"5339\n")
        reqs = server.requests()
        dem10b = [q for q in reqs if q["path"].startswith("/xyz/dem_png/")]
        dem5a = [q for q in reqs if q["path"].startswith("/xyz/dem5a_png/")]
        self.assertEqual(sorted(q["path"] for q in dem10b), sorted(tile_path(x, y) for x, y in A_TILES))
        self.assertEqual(
            sorted(q["path"] for q in dem5a),
            sorted(dem5_path("DEM5a", p) for p in grid(range(200, 204), range(400, 404))),
        )
        self.assertEqual(len(reqs), 20)
        self.assertTrue(all(q["user_agent"] == UA and q["if_modified_since"] is None for q in reqs))
        self.assertLessEqual(max(q["done"] for q in dem10b), min(q["received"] for q in dem5a))
        pngs = [os.path.join(d, n) for d, _, names in os.walk(os.path.join(root, "data", "tiles"))
                for n in names if n.endswith(".png")]
        self.assertEqual(len(pngs), 20)
        self.assertTrue(all(os.stat(p).st_mtime == DEFAULT_LM_TS for p in pngs))
        expected = [
            "開始: fetch_tiles --config ../c.ini --mesh 5339",
            f"設定ファイル: {root}/c.ini",
            f"設定: [paths] data_dir = {root}/data（ファイル）",
            f"設定: [paths] log_dir = {root}/logs（ファイル）",
            "設定: [fetch] max_parallel = 2（ファイル）",
            "設定: [fetch] interval_ms = 0（ファイル）",
            "設定: [fetch] user_agent_email = test@example.com（ファイル）",
            "対象のメッシュ 1 件: 5339",
            f"User-Agent: {UA}",
            *(f"途中経過: DEM10b のタイル {n}/4（{n * 25}%）" for n in range(1, 5)),
            *(f"途中経過: DEM5 の位置 {n}/16（{n * 100 // 16}%）" for n in range(1, 17)),
            "結果の要約: タイルの取得を終えた（取得完了の記録はこの後に書く）。対象のメッシュ 1 件",
            *kind_lines({"DEM10b": (4, 0, 0, 0), "DEM5a": (16, 0, 0, 0)}),
            "海として DEM5 を要求しなかった位置: 0",
            "海の位置: 5339 判定対象 16、海 0、割合 0.0%",
        ]
        lines = self.logs(root)
        self.assertEqual(lines[:-1], expected)
        self.assertRegex(lines[-1], l3(0))
        out = r.stdout.decode().split("\n")
        self.assertEqual(out[-1], "")
        self.assertEqual(out[:-2], expected)
        self.assertRegex(out[-2], l3(0))

    def test_ut_fetch_tiles_035(self):  # trace: UT-fetch_tiles-035
        with self.subTest("a"):
            root = self.make_tree("a")
            self.write(self.record(root), b"5339\n")
            server = self.start_server()
            r = self.run_program(root, self.child_program(root, server, ["--mesh", "5340"]))
            self.assertEqual(r.returncode, 0, r.stderr.decode())
            self.assertEqual(read_bytes(self.record(root)), b"5339\n5340\n")
            reqs = [q["path"] for q in server.requests()]
            self.assertEqual(
                sorted(p for p in reqs if p.startswith("/xyz/dem_png/")),
                sorted(tile_path(x, y) for x, y in ((102, 200), (102, 201), (103, 200))),
            )
            b16 = grid(range(204, 208), range(400, 404)) - {(207, 403)}
            self.assertEqual(
                sorted(p for p in reqs if p.startswith("/xyz/dem5a_png/")),
                sorted(dem5_path("DEM5a", p) for p in b16),
            )
            self.assertEqual(len(b16), 15)
            self.assertEqual(len(reqs), 18)
        with self.subTest("b"):
            root = self.make_tree("b")
            self.write(self.record(root), b"5339\n9999\n")
            server = self.start_server()
            r = self.run_program(root, self.child_program(root, server, []))
            self.assertEqual(r.returncode, 0, r.stderr.decode())
            self.assertEqual(read_bytes(self.record(root)), b"5339\n5340\n")

    def test_ut_fetch_tiles_036(self):  # trace: UT-fetch_tiles-036
        root = self.make_tree()
        record = self.record(root)
        self.write(record, b"5339\n")
        before = self.snapshot(record)
        stale = [self.cache(root, "DEM10b", (104, 200)), self.cache(root, "DEM5a", (208, 400)),
                 self.cache(root, "DEM5b", (207, 403))]
        kept = self.cache(root, "DEM5a", (205, 400))
        for p in (*stale, kept):
            self.write(p, b"old")
        self.write(os.path.join(root, "work", "m.txt"), b"9999\n6848\n")
        server = self.start_server()
        r = self.run_program(root, self.child_program(root, server, ["--mesh", "m.txt"]))
        self.assertEqual(r.returncode, 0, r.stderr.decode())
        list_path = f"{root}/src/params/mesh_list_japan.txt"
        expected_err = warn(
            "--mesh のメッシュコードを飛ばした（北方領土除外メッシュ）: 6848",
            "北方領土除外メッシュは取得しない（隣のメッシュと共有する境目のタイルは、隣のメッシュの取得で取る）",
        ) + warn(
            "--mesh のメッシュコードを飛ばした（日本全土1次メッシュコードリストに無い）: 9999",
            f"日本全土1次メッシュコードリスト {list_path} にあるコードを渡す（残りのメッシュは続けて取得する）",
        )
        self.assertEqual(r.stderr.decode(), expected_err)
        self.assertEqual(server.requests(), [])
        self.assertEqual(self.snapshot(record), before)
        for p in stale:
            self.assertFalse(os.path.lexists(p), p)
        self.assertTrue(os.path.exists(kept))
        lines = self.logs(root)
        self.assertIn("対象のメッシュ 0 件", lines)
        summary = [
            "結果の要約: 対象のメッシュが 0 件なので取得しなかった（取得完了の記録は変えていない）",
            *kind_lines({"DEM10b": (0, 0, 0, 1), "DEM5a": (0, 0, 0, 1), "DEM5b": (0, 0, 0, 1)}),
        ]
        self.assert_tail(lines, summary, l3(0))

    def test_ut_fetch_tiles_037(self):  # trace: UT-fetch_tiles-037
        def boundaries(root, name):
            return os.path.join(root, "data", "boundaries", name)

        def opt(root):
            return f" --config {root}/c.ini"

        cmp1 = "{pb}{opt} を起動して正常に終えてから、もう一度起動する"

        def case_a(root):
            path = boundaries(root, "nt_excluded_tiles.txt")
            os.remove(path)
            return err(f"北方領土除外タイルリストが無い: {path}", cmp1.format(pb=PB, opt=opt(root)))

        def case_b(root):
            path = boundaries(root, "nt_excluded_meshes.txt")
            os.remove(path)
            os.mkdir(path)
            return err(
                f"メッシュコードのリストを読めない: {path}: Is a directory",
                "権限か種類（ディレクトリなど）が原因で読めないときは、それを直してから、もう一度起動する。"
                "無いか、中身が壊れている（UTF-8 として読めない、4 桁の数字でない行がある）ときは、"
                f"{PB}{opt(root)} --rebuild を起動して正常に終えてから、もう一度起動する"
                "（作り直すと取得完了の記録も消えるので、取得は日本全土をやり直す）",
            )

        def case_c(root):
            path = boundaries(root, "n03_version.txt")
            os.remove(path)
            return err(
                f"行政区域前処理の版の記録が無い（行政区域前処理が正常に終わっていない）: {path}",
                cmp1.format(pb=PB, opt=opt(root)),
            )

        def case_d(root):
            path = self.record(root)
            self.write(path, b"52a9\n")
            return err(
                f"取得完了の記録が読めないか、書式が違う: {path}: 1 行目が 4 桁の数字でない: 52a9",
                f"{path} を消してから、{RERUN_BASE}{opt(root)} を --mesh なしで起動し直す"
                "（--mesh を付けると、記録はそのメッシュだけになる）",
            )

        def case_e(root):
            path = os.path.join(root, "src", "params", "mesh_list_japan.txt")
            os.remove(path)
            return err(f"メッシュコードのリストが無い: {path}", f"ファイル {path} があり、読み取れることを確かめる")

        def case_f(root):
            path = boundaries(root, "n03_version.txt")
            os.remove(path)
            os.symlink(path, path)
            return tp5(path, "Too many levels of symbolic links")

        for label, prepare in (("a", case_a), ("b", case_b), ("c", case_c), ("d", case_d), ("e", case_e),
                               ("f", case_f)):
            with self.subTest(label):
                root = self.make_tree(label)
                record = self.record(root)
                self.write(record, b"5339\n")
                cache = self.cache(root, "DEM10b", (100, 200))
                self.write(cache, b"old")
                expected = prepare(root)
                before = self.snapshot(record, cache)
                server = self.start_server()
                r = self.run_program(root, self.child_program(root, server, ["--mesh", "5339"]))
                self.assertEqual((r.returncode, r.stderr.decode()), (1, expected))
                self.assertEqual(server.requests(), [])
                self.assertEqual(self.snapshot(record, cache), before)
                self.assert_tail(self.logs(root), tl6("入力の読み込み"), l3(1))

    def test_ut_fetch_tiles_038(self):  # trace: UT-fetch_tiles-038
        for label, mesh_arg, shown in (("a", "5339", "5339"), ("b", "m.txt", None)):
            with self.subTest(label):
                root = self.make_tree(label)
                shown = shown or f"{root}/work/m.txt"
                self.write(self.record(root), b"5339\n5340\n")
                cache = self.cache(root, "DEM10b", (100, 200))
                self.write(cache, b"old")
                self.write(os.path.join(root, "work", "m.txt"), b"5339\n")
                server = self.start_server()
                for x, y in A_TILES:
                    server.script(tile_path(x, y), [{"status": 404}])
                r = self.run_program(root, self.child_program(root, server, ["--mesh", mesh_arg]))
                self.assertEqual(
                    (r.returncode, r.stderr.decode()), (1, td1("5339（4 枚）", rerun=self.rerun(root, shown)))
                )
                self.assertEqual([q for q in server.requests() if "/dem5" in q["path"]], [])
                self.assertEqual(read_bytes(self.record(root)), b"5340\n")
                self.assertTrue(os.path.exists(cache))
                self.assert_tail(
                    self.logs(root), tl6("DEM10b の検査", {"DEM10b": (0, 0, 4, 0)}, TL6_KEPT), l3(1)
                )

    def test_ut_fetch_tiles_039(self):  # trace: UT-fetch_tiles-039
        root = self.make_tree()
        self.write(self.record(root), b"5339\n")
        server = self.start_server()
        event = threading.Event()
        server.script(tile_path(100, 200), [{"hold": event}])
        program = self.child_program(root, server, ["--mesh", "5339"])
        proc = None
        try:
            proc, deadline = self.spawn_program(root, program)
            wanted = {tile_path(x, y) for x, y in A_TILES}
            until = time.monotonic() + 10
            while not wanted <= {q["path"] for q in server.requests()}:
                if time.monotonic() >= until:
                    self.fail("A の DEM10b の 4 枚の要求が 10 秒の内にそろわなかった")
                time.sleep(0.01)
            term_at = time.monotonic()
            os.kill(proc.pid, signal.SIGTERM)
            time.sleep(0.3)
            alive_at_set = proc.poll() is None
            event.set()
            r = self.collect_child(proc, deadline)
        finally:
            try:
                if proc is not None:
                    try:
                        os.killpg(proc.pid, signal.SIGKILL)
                    except ProcessLookupError:
                        pass
            finally:
                event.set()
        self.assertEqual(r.returncode, 143, r.stderr.decode())
        self.assertTrue(alive_at_set)
        self.assertEqual([q for q in server.requests() if q["received"] > term_at + 0.1], [])
        self.assert_tail(
            self.logs(root), tl6("DEM10b の取得", {"DEM10b": (4, 0, 0, 0)}, TL6_KEPT), L3_TERM
        )
        self.assertEqual(read_bytes(self.record(root)), b"")
        cache = self.cache(root, "DEM10b", (100, 200))
        self.assertEqual((read_bytes(cache), os.stat(cache).st_mtime), (b"PNG", DEFAULT_LM_TS))
        self.assertEqual(self.tmp_leftovers(root), [])

    def test_ut_fetch_tiles_040(self):  # trace: UT-fetch_tiles-040
        root = self.make_tree()
        lock_path = os.path.join(root, "data", "findsummits.lock")
        fd = os.open(lock_path, os.O_RDWR | os.O_CREAT, 0o644)
        self.addCleanup(os.close, fd)
        fcntl.flock(fd, fcntl.LOCK_EX)
        server = self.start_server()
        r = self.run_program(root, self.child_program(root, server, ["--mesh", "5339"]))
        expected = err(
            f"同じデータ置き場で別のコマンドが動いている: {lock_path}", "動いているコマンドが終わってから起動し直す"
        )
        self.assertEqual((r.returncode, r.stderr.decode()), (1, expected))
        self.assertFalse(os.path.lexists(os.path.join(root, "logs")))
        self.assertEqual(server.requests(), [])

    def test_ut_fetch_tiles_041(self):  # trace: UT-fetch_tiles-041
        root = self.make_tree()
        self.write(self.record(root), b"5339\n")
        server = self.start_server()
        extra = (
            "def _boom(*args, **kwargs):\n"
            "    raise RuntimeError('boom')\n"
            "fetch_tiles.save_tile = _boom\n"
        )
        r = self.run_program(root, self.child_program(root, server, ["--mesh", "5339"], extra))
        self.assertEqual(r.returncode, 1)
        stderr = r.stderr.decode().split("\n")
        self.assertIn("ERROR: 予期しない例外で止まった: RuntimeError: boom", stderr)
        self.assertIn("Traceback (most recent call last):", stderr)
        lines = self.logs(root)
        head = lines.index(tl6("DEM10b の取得")[0])
        assert_kind_forms(self, lines[head + 1 : head + 5])
        self.assertEqual(lines[head + 5], TL6_KEPT)
        self.assertRegex(lines[-1], l3(1))
        self.assertEqual(read_bytes(self.record(root)), b"")

    def test_ut_fetch_tiles_043(self):  # trace: UT-fetch_tiles-043
        root = self.make_tree()
        record = self.record(root)
        self.write(record, b"5339\n")
        server = self.start_server()
        extra = (
            "import errno, os\n"
            "_real_replace = os.replace\n"
            "_calls = [0]\n"
            "def _replace(src, dst, *args, **kwargs):\n"
            "    if os.path.basename(dst) == 'fetch_complete.txt':\n"
            "        _calls[0] += 1\n"
            "        if _calls[0] == 2:\n"
            "            raise OSError(errno.EACCES, os.strerror(errno.EACCES))\n"
            "    return _real_replace(src, dst, *args, **kwargs)\n"
            "os.replace = _replace\n"
        )
        r = self.run_program(root, self.child_program(root, server, ["--mesh", "5339"], extra))
        self.assertEqual(r.returncode, 1, r.stderr.decode())
        lines = self.logs(root)
        tf1_lines = tf1(record, "Permission denied", rerun=self.rerun(root, "5339")).split("\n")[:-1]
        self.assertEqual(lines[-3:-1], tf1_lines)
        self.assertRegex(lines[-1], l3(1))
        self.assertEqual(
            lines[-10], "結果の要約: タイルの取得を終えた（取得完了の記録はこの後に書く）。対象のメッシュ 1 件"
        )
        self.assertEqual(read_bytes(record), b"")
        pngs = [n for _, _, names in os.walk(os.path.join(root, "data", "tiles")) for n in names
                if n.endswith(".png")]
        self.assertEqual(len(pngs), 20)
        self.assertFalse(os.path.lexists(record + ".tmp"))

    def test_ut_fetch_tiles_044(self):  # trace: UT-fetch_tiles-044
        root = self.make_tree()
        self.write(self.record(root), b"5339\n")
        server = self.start_server()
        server.script(tile_path(100, 200), [{"delay": 0.5}])
        extra = (
            "import os, signal, threading\n"
            "_real_start = threading.Thread.start\n"
            "_starts = [0]\n"
            "def _start(self):\n"
            "    _real_start(self)\n"
            "    _starts[0] += 1\n"
            "    if _starts[0] == 1:\n"
            "        os.kill(os.getpid(), signal.SIGTERM)\n"
            "threading.Thread.start = _start\n"
        )
        r = self.run_program(root, self.child_program(root, server, ["--mesh", "5339"], extra))
        self.assertEqual(r.returncode, 143, r.stderr.decode())
        lines = self.logs(root)
        self.assertRegex(lines[-1], L3_TERM)
        self.assertEqual(lines[-7], tl6("DEM10b の取得")[0])
        assert_kind_forms(self, lines[-6:-2])
        self.assertEqual(lines[-2], TL6_KEPT)
        reqs = server.requests()
        self.assertLessEqual(len(reqs), 1)
        self.assertTrue(all(q["done"] is not None and q["status"] == 200 for q in reqs))
        self.assertEqual(self.tmp_leftovers(root), [])

    def test_ut_fetch_tiles_049(self):  # trace: UT-fetch_tiles-049
        root = self.make_tree()
        self.write(self.record(root), b"5339\n")
        server = self.start_server()
        event = threading.Event()
        server.script(dem5_path("DEM5a", (200, 400)), [{"status": 404, "wait_for": dem5_path("DEM5a", (200, 401))}])
        server.script(dem5_path("DEM5a", (200, 401)), [{"hold": event}])
        joined = os.path.join(root, "joined")
        target = self.cache(root, "DEM5a", (200, 400))
        extra = (
            "import errno, os, signal, threading\n"
            "fetch_tiles._TIMEOUT_S = 15.0\n"
            "_real_remove = os.remove\n"
            "def _remove(path, *args, **kwargs):\n"
            f"    if path == {target!r}:\n"
            "        raise OSError(errno.EACCES, os.strerror(errno.EACCES))\n"
            "    return _real_remove(path, *args, **kwargs)\n"
            "fetch_tiles.os.remove = _remove\n"
            "_real_join = threading.Thread.join\n"
            "_joined = [False]\n"
            "def _join(self, *args, **kwargs):\n"
            "    if fetch_tiles._stage == 'DEM5 の取得' and not _joined[0]:\n"
            "        _joined[0] = True\n"
            "        try:\n"
            "            os.kill(os.getpid(), signal.SIGTERM)\n"
            "        finally:\n"
            f"            open({joined!r}, 'w').close()\n"
            "    return _real_join(self, *args, **kwargs)\n"
            "threading.Thread.join = _join\n"
        )
        holder, marks = {}, {"timed_out": False, "alive_at_set": None}

        def release():
            until = time.monotonic() + 10
            while not os.path.exists(joined):
                if time.monotonic() >= until:
                    marks["timed_out"] = True
                    break
                time.sleep(0.01)
            proc = holder.get("proc")
            marks["alive_at_set"] = proc is not None and proc.poll() is None
            event.set()

        releaser, _ = run_thread(release)
        program = self.child_program(root, server, ["--mesh", "5339"], extra)
        try:
            proc, deadline = self.spawn_program(root, program)
            holder["proc"] = proc
            r = self.collect_child(proc, deadline)
        finally:
            event.set()
        releaser.join(5)
        self.assertEqual(r.returncode, 143, r.stderr.decode())
        lines = self.logs(root)
        tf3_lines = tf3(target, "Permission denied", rerun=self.rerun(root, "5339")).split("\n")[:-1]
        index = lines.index(tf3_lines[0])
        self.assertEqual(lines[index + 1], tf3_lines[1])
        self.assertRegex(lines[-1], L3_TERM)
        self.assertEqual(lines[-7], tl6("DEM5 の取得")[0])
        assert_kind_forms(self, lines[-6:-2])
        self.assertEqual(lines[-2], TL6_KEPT)
        served = server.requests()
        for kind, line in (("DEM5a", lines[-5]), ("DEM5b", lines[-4])):
            with self.subTest(kind):
                m = re.fullmatch(rf"{kind}: 取得 (\d+)、変更なし \d+、未整備 (\d+)、削除 \d+", line)
                self.assertIsNotNone(m, line)
                prefix = f"/xyz/dem5{kind[-1]}_png/"
                ok = sum(1 for q in served if q["path"].startswith(prefix) and q["status"] == 200)
                missing = sum(1 for q in served if q["path"].startswith(prefix) and q["status"] == 404)
                self.assertEqual((int(m.group(1)), int(m.group(2))), (ok, missing))
        self.assertIs(marks["timed_out"], False)
        self.assertIs(marks["alive_at_set"], True)
        self.assertEqual(self.tmp_leftovers(root), [])

    def test_ut_fetch_tiles_051(self):  # trace: UT-fetch_tiles-051
        drivers = {
            "a": (
                "import errno, os\n"
                "_real_replace = os.replace\n"
                "def _replace(src, dst, *args, **kwargs):\n"
                "    if os.path.basename(dst) == 'fetch_complete.txt':\n"
                "        raise OSError(errno.EIO, 'Input/output error')\n"
                "    return _real_replace(src, dst, *args, **kwargs)\n"
                "os.replace = _replace\n"
            ),
            "b": (
                "import os, signal\n"
                "_real_replace = os.replace\n"
                "def _replace(src, dst, *args, **kwargs):\n"
                "    _real_replace(src, dst, *args, **kwargs)\n"
                "    if os.path.basename(dst) == 'fetch_complete.txt':\n"
                "        os.kill(os.getpid(), signal.SIGTERM)\n"
                "os.replace = _replace\n"
            ),
        }
        for label, extra in drivers.items():
            with self.subTest(label):
                root = self.make_tree(label)
                record = self.record(root)
                self.write(record, b"5339\n5340\n")
                self.write(os.path.join(root, "work", "m.txt"), b"5339\n")
                server = self.start_server()
                r = self.run_program(root, self.child_program(root, server, ["--mesh", "m.txt"], extra))
                lines = self.logs(root)
                if label == "a":
                    expected = tf1(record, "Input/output error", rerun=self.rerun(root, f"{root}/work/m.txt"))
                    self.assertEqual((r.returncode, r.stderr.decode()), (1, expected))
                    self.assertEqual(read_bytes(record), b"5339\n5340\n")
                    self.assert_tail(lines, tl6("取得の準備", None, TL6_REMOVING), l3(1))
                else:
                    self.assertEqual(r.returncode, 143, r.stderr.decode())
                    self.assertEqual(read_bytes(record), b"5340\n")
                    self.assert_tail(lines, tl6("取得の準備", None, TL6_REMOVING), L3_TERM)
                self.assertEqual(self.tmp_leftovers(root), [])
                self.assertEqual(server.requests(), [])


if __name__ == "__main__":
    unittest.main()
