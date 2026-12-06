"""scripts/run_pipeline.sh の単体テスト（UT 5.1 CMP3 run_pipeline）。

どのケースも、一時のソースツリーに写した run_pipeline.sh を子のプロセスで起動し、内部の起動口はスタブにして、
終了コード・標準出力・標準エラー出力・スタブの記録・data_dir の下のファイルを外から確かめる。
期待値は LLD 5.1.4・2.1.4・2.2、UT 5.1 から導いた値で、run_pipeline.sh の出力から写していない。
"""

import fcntl
import os
import re
import select
import shutil
import signal
import socket
import subprocess
import tempfile
import time
import unittest
from pathlib import Path
from typing import NamedTuple

ROOT = Path(__file__).resolve().parents[2]
SCRIPT = ROOT / "scripts" / "run_pipeline.sh"
CHILD_LIMIT = 60.0  # 子の終了を待つ上限（秒。UT 1.2 の待ちの上限）
RECOVER_LIMIT = 5.0  # 止めた後の回収の上限（秒）

# スタブ（UT 5.1 の共通の準備の「スタブ」の 1〜5）。python3 として呼ばれたら 1 つ目の引数のファイル名が名前。
STUB = r"""#!/usr/bin/env bash
set -u
if [[ $(basename "$0") == python3 ]]; then
  name=$(basename "$1" .py)
  shift
else
  name=analyze_terrain
fi
dir=$STUB_DIR
mkdir -p "$dir/calls"
seq=0
[[ -e $dir/seq ]] && seq=$(<"$dir/seq")
k=$((seq + 1))
printf '%s' "$k" >"$dir/seq"
printf '%s\0' "$name" "$@" >"$dir/calls/$k.args"
lockpath=$STUB_DATA_DIR/findsummits.lock
if [[ ! -e $lockpath ]]; then
  lock=nofile
else
  lrc=0
  flock -n -E 73 "$lockpath" true || lrc=$?
  if [[ $lrc == 73 ]]; then lock=locked; else lock=unlocked; fi
fi
if [[ -e /proc/self/fd/8 ]]; then fd8=fd8-open; else fd8=fd8-closed; fi
{ pwd -P; echo "$lock"; echo "$fd8"; } >"$dir/calls/$k.info"
list_files() {
  local root
  for root in results images; do
    if [[ -d $STUB_DATA_DIR/$root ]]; then
      find "$STUB_DATA_DIR/$root" -type f -printf "$root/%P\n"
    fi
  done | LC_ALL=C sort
}
list_files >"$dir/calls/$k.files"
cnt=0
[[ -e $dir/$name.count ]] && cnt=$(<"$dir/$name.count")
cnt=$((cnt + 1))
printf '%s' "$cnt" >"$dir/$name.count"
rc=0
if [[ -e $dir/$name.rcs ]]; then
  line=$(sed -n "${cnt}p" "$dir/$name.rcs")
  rc=${line:-0}
fi
if [[ -e $dir/$name.make$cnt ]]; then
  while IFS= read -r rel || [[ -n $rel ]]; do
    [[ -z $rel ]] && continue
    mkdir -p "$(dirname "$STUB_DATA_DIR/$rel")"
    : >"$STUB_DATA_DIR/$rel"
  done <"$dir/$name.make$cnt"
  list_files >"$dir/calls/$k.made"
fi
if [[ $name == resolve_config ]]; then
  [[ -e $dir/resolve_config.out ]] && cat "$dir/resolve_config.out"
  [[ -e $dir/resolve_config.err ]] && cat "$dir/resolve_config.err" >&2
elif [[ -e $dir/$name.say ]]; then
  cat "$dir/$name.say"
  cat "$dir/$name.say" >&2
fi
if [[ -e $dir/$name.wait ]]; then
  printf '%s' "$$" >"$dir/$name.started.tmp"
  mv "$dir/$name.started.tmp" "$dir/$name.started"
  deadline=$((SECONDS + 60))
  while [[ ! -e $dir/release ]]; do
    if ((SECONDS >= deadline)); then exit 1; fi
    sleep 0.1
  done
fi
exit "$rc"
"""

MESH_LIST_JAPAN = "5339\n5340\n6841\n"

# 前回の出力（UT 5.1 の共通の準備の「前回の出力」。<data> からの相対パス）
PREVIOUS_FILES = (
    ["results/csv/3-5339.csv", "results/csv/3-5339.geojson", "results/csv/3-5339.meshset"]
    + ["images/3-5339_terrain.png"]
    + [f"results/csv/{n}-5339-NW.csv" for n in (4, 5, 6)]
    + [f"results/csv/{n}-5339-SE.meshset" for n in (4, 5, 6)]
    + [f"images/{n}-5339-NE_terrain.png" for n in (4, 5, 6)]
    + [f"results/key_col_unresolved_peaks-{n}.csv" for n in (3, 4, 5, 6)]
    + ["results/merged_peak.csv", "results/merged_peak.geojson", "results/merged_summit.geojson"]
    + ["results/merged_summit.xlsx", "results/merged_viewer.html", "results/merged_viewer_data.js"]
)

# 使い方の文（LLD 5.1.4。最後の行の後にも LF）
USAGE = (
    "使い方: scripts/run_pipeline.sh [--config <パス>] [--phase 2|3|4] [--n 4|5|6] [--mesh <値>]\n"
    "       scripts/run_pipeline.sh --help\n"
    "\n"
    "解析パイプライン（フェーズ2〜4）を動かす。--phase を省くと、フェーズ2 から 4 までを通しで行う。\n"
    "\n"
    "  --config <パス>  設定ファイル（省くとソースツリーの params/config.ini）\n"
    "  --phase 2|3|4    1 つの段だけを行う"
    "（2: 通常の解析・統合・充足判定、3: --n の広域解析・統合・充足判定、4: 突合とビューアの生成）\n"
    "  --n 4|5|6        --phase 3 の広域解析の N（--phase 3 のときだけ、必ず付ける）\n"
    "  --mesh <値>      4 桁のメッシュコードか、"
    "メッシュコードを 1 行 1 件で書いたファイルのパス（通しと --phase 2 だけ）\n"
    "  --help           この使い方を出して終わる\n"
)

QUOTE_SAFE = set("ABCDEFGHIJKLMNOPQRSTUVWXYZabcdefghijklmnopqrstuvwxyz0123456789_@%+=:,./-")


class ChildResult(NamedTuple):
    returncode: int
    stdout: "bytes | None"
    stderr: "str | None"


class Call(NamedTuple):
    """スタブの記録 1 件。info は作業ディレクトリ・ロック・記述子 8、made は作った後の一覧（無ければ None）。"""

    name: str
    args: list
    cwd: str
    lock: str
    fd8: str
    files: list
    made: "list | None"


def quote(arg):
    """LLD 2.2 の引用の決まり。"""
    if arg and all(c in QUOTE_SAFE for c in arg):
        return arg
    return "'" + arg.replace("'", "'\"'\"'") + "'"


def err(what, action):
    """ERROR の 2 行（標準エラー出力）。1 行目の改行で行が分かれるときは what に改行を含めてよい。"""
    return f"ERROR: {what}\n対処: {action}\n"


PA1_ACTION = "使える引数は --config・--phase・--n・--mesh・--help（scripts/run_pipeline.sh --help で使い方を出す）"
A_MESH_ACTION = "--mesh に、4 桁のメッシュコードか、メッシュコードを 1 行 1 件で書いたファイルのパスを渡す"


def pa1(arg):
    return err(f"run_pipeline の知らない引数: {quote(arg)}", PA1_ACTION)


def pa2(option):
    return err(f"{option} の値が無い", f"{option} の後に値を書く（scripts/run_pipeline.sh --help で使い方を出す）")


def pa3(option, value):
    return err(
        f"{option} の値が違う: {quote(value)}",
        "--config は空でないパス、--phase は 2・3・4 のどれか、--n は 4・5・6 のどれかを渡す",
    )


def pa4(option):
    return err(f"{option} を 2 回渡した", f"{option} は 1 回だけ渡す")


PA5_NO_N = err("--phase 3 に --n が無い", "--phase 3 には --n 4・5・6 のどれかを付ける")
PA5_N_ONLY = err("--n は --phase 3 のときだけ使える", "--n を外すか、--phase 3 にする")


def pa5_mesh(phase):
    return err(
        f"--mesh は --phase {phase} と一緒に使えない",
        "--mesh は通しの実行か --phase 2 で使う（--phase 3・4 は日本全土を対象にする）",
    )


def a1():
    return err("--mesh の値が空", A_MESH_ACTION)


def a2(path):
    return err(f"--mesh のファイルが無い: {path}", A_MESH_ACTION)


def a3(path, reason):
    return err(
        f"--mesh のファイルを読めない: {path}: {reason}",
        "ファイルの読み取りの権限と、UTF-8 で保存されていることを確かめる",
    )


TS_RE = r"\d{4}-\d{2}-\d{2}T\d{2}:\d{2}:\d{2}[+-]\d{2}:\d{2}"  # 行の頭の時刻（UT 5.1 の 014）
LOG_NAME_RE = r"run_pipeline_\d{8}T\d{6}_\d+\.log"  # ログファイルの名前の形（UT 5.1 の 014）


def rs1(output):
    """RS1。output は受け取った標準出力の全体（NUL は CR に替えた後の値。LLD 5.1.3 の resolve_paths の 1）。"""
    return err(
        f"設定解決の出力が 2 行の形でない: {quote(output)}",
        "プログラムの欠陥として起票して調べる"
        "（resolve_config が終了コード 0 で、data_dir= と log_dir= の 2 行のほかの形を出した）",
    )


def g1(lock_path):
    return err(f"同じデータ置き場で別のコマンドが動いている: {lock_path}", "動いているコマンドが終わってから起動し直す")


def g2(lock_path, reason):
    return err(
        f"ロックファイルを開けないか、ロックを掛けられない: {lock_path}: {reason}",
        "設定ファイルの data_dir と、そのディレクトリの書き込みの権限を確かめる",
    )


def g3(path, reason, config_path):
    """G3。path に正規表現を使うときのために、1 行目と 2 行目に分けて返す（文字列 2 つ）。"""
    return (
        f"ERROR: ログの出力先を用意できない: {path}: {reason}\n",
        f"対処: 設定ファイル {config_path} の log_dir と、ディレクトリの権限を確かめてから起動し直す\n",
    )


def g4(path):
    return err(f"同じ名前のログファイルが既にある: {path}", "1 秒以上おいて起動し直す")


class PipelineCase(unittest.TestCase):
    """各テストのクラスの基底。UT 5.1 の共通の準備（一時のソースツリー・スタブ・一時の設定・前回の出力・起動）。"""

    def setUp(self):
        self.data_of = {}

    def make_tree(self, *, data_dir=None, phase34=False, previous=False):
        """一時のソースツリーと一時の設定（と、要るなら前回の出力）を作り、<tmp>（実パス）を返す。"""
        tmp = Path(os.path.realpath(tempfile.mkdtemp(prefix="rp-")))
        self.addCleanup(shutil.rmtree, tmp, True)
        src = tmp / "src"
        (src / "scripts").mkdir(parents=True)
        shutil.copyfile(SCRIPT, src / "scripts" / "run_pipeline.sh")  # リンクにしない（readlink -f で戻るため）
        (src / "scripts" / "run_pipeline.sh").chmod(0o755)
        for stub in (src / "venv" / "bin" / "python3", src / "build" / "analyze_terrain"):
            stub.parent.mkdir(parents=True, exist_ok=True)
            stub.write_text(STUB)
            stub.chmod(0o755)
        (src / "params").mkdir()
        (src / "params" / "mesh_list_japan.txt").write_text(MESH_LIST_JAPAN)
        (tmp / "work").mkdir()
        (tmp / "stub").mkdir()
        data = Path(data_dir) if data_dir is not None else tmp / "data"
        self.data_of[tmp] = data
        (tmp / "stub" / "resolve_config.out").write_text(f"data_dir={data}\nlog_dir={tmp}/logs\n")
        files = [
            ("boundaries/nt_excluded_meshes.txt", "6841\n"),
            ("tiles/fetch_complete.txt", "5339\n5340\n"),
            ("ref/summitslist.csv", ""),
            ("ref/sota_updatelist_2026.xhtml", ""),
        ]
        if phase34:
            files += [("results/merged_peak.csv", ""), ("results/merged_peak.geojson", "")]
            files += [(f"results/key_col_unresolved_peaks-{n}.csv", "") for n in (3, 4, 5)]
        if previous:
            files += [(rel, "") for rel in PREVIOUS_FILES if not any(rel == f for f, _ in files)]
        for rel, text in files:
            path = data / rel
            path.parent.mkdir(parents=True, exist_ok=True)
            path.write_text(text)
        return tmp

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

    def spawn(
        self, tmp, args=(), *, argv=None, env_add=None, stdout=subprocess.PIPE, stderr=subprocess.PIPE,
        preexec_fn=None, new_session=False,
    ):  # fmt: skip
        """UT 5.1 の「起動」で子を起こし、（Popen, 期限）を返す。"""
        env = {k: v for k, v in os.environ.items() if k not in ("BASHOPTS", "SHELLOPTS")}
        env["STUB_DIR"] = str(tmp / "stub")
        env["STUB_DATA_DIR"] = str(self.data_of.get(tmp, tmp / "data"))
        env.update(env_add or {})
        cmd = argv if argv is not None else [str(tmp / "src" / "scripts" / "run_pipeline.sh"), *args]
        deadline = time.monotonic() + CHILD_LIMIT
        proc = subprocess.Popen(
            cmd,
            cwd=tmp / "work",
            env=env,
            stdin=subprocess.DEVNULL,
            stdout=stdout,
            stderr=stderr,
            preexec_fn=preexec_fn,
            start_new_session=new_session,
            process_group=None if new_session else 0,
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

    def launch(self, tmp, args=(), **kw):
        proc, deadline = self.spawn(tmp, args, **kw)
        return self.collect(proc, deadline)

    def calls(self, tmp):
        """スタブの記録を通し番号の順に読む。"""
        found = []
        calls_dir = tmp / "stub" / "calls"
        if not calls_dir.is_dir():
            return found
        for k in sorted(int(p.stem) for p in calls_dir.glob("*.args")):
            raw = (calls_dir / f"{k}.args").read_bytes().split(b"\0")[:-1]
            cwd, lock, fd8 = (calls_dir / f"{k}.info").read_text().splitlines()
            made_path = calls_dir / f"{k}.made"
            found.append(
                Call(
                    name=raw[0].decode(),
                    args=[a.decode() for a in raw[1:]],
                    cwd=cwd,
                    lock=lock,
                    fd8=fd8,
                    files=(calls_dir / f"{k}.files").read_text().splitlines(),
                    made=made_path.read_text().splitlines() if made_path.exists() else None,
                )
            )
        return found

    def launcher_calls(self, tmp):
        """起動口の記録（resolve_config の記録を除いたもの）。"""
        return [c for c in self.calls(tmp) if c.name != "resolve_config"]

    def previous_files(self, tmp):
        """前回の出力の一覧のうち、今あるもの（<data> からの相対パス）。"""
        data = self.data_of[tmp]
        return {rel for rel in PREVIOUS_FILES if (data / rel).exists()}

    def assert_nothing_removed(self, tmp, before):
        self.assertEqual(before - self.previous_files(tmp), set(), "前回の出力が消えている")

    def assert_no_run(self, tmp, before):
        """設定解決より前に止まったケースの共通の照らし: スタブの記録が無い、ロックファイルが無い、何も消さない。"""
        self.assertEqual(self.calls(tmp), [])
        self.assertFalse((self.data_of[tmp] / "findsummits.lock").exists())
        self.assert_nothing_removed(tmp, before)

    def set_stub(self, tmp, name, content):
        """スタブの設定ファイル（<tmp>/stub/<name>。resolve_config.out・.err・.rcs など）を書く。"""
        data = content if isinstance(content, bytes) else content.encode()
        (tmp / "stub" / name).write_bytes(data)

    def fakebin_env(self, tmp):
        """UT 5.1 の「時刻の固定」: <tmp>/fakebin/date を置き、PATH の先頭に足す環境を返す。"""
        fakebin = tmp / "fakebin"
        fakebin.mkdir()
        date = fakebin / "date"
        date.write_text(
            "#!/usr/bin/env bash\n"
            'if [[ ${1-} == +%Y%m%dT%H%M%S ]]; then echo 20260101T000000; else exec /usr/bin/date "$@"; fi\n'
        )
        date.chmod(0o755)
        return {"PATH": f"{fakebin}:{os.environ['PATH']}"}

    def log_file(self, tmp):
        """<tmp>/logs の下にログファイルがちょうど 1 つあり、名前が決まりの形であることを照らして返す。"""
        files = sorted((tmp / "logs").glob("*"))
        self.assertEqual(len(files), 1, f"ログファイルが 1 つでない: {files}")
        self.assertRegex(files[0].name, f"^{LOG_NAME_RE}$")
        return files[0]

    def log_lines(self, path):
        """ログファイルの各行の頭の時刻（と空白 1 つ）を照らして除いた文面を返す。"""
        text = path.read_text(encoding="utf-8")
        self.assertTrue(text.endswith("\n"))
        lines = []
        for raw in text.split("\n")[:-1]:
            m = re.match(f"^{TS_RE} ", raw)
            self.assertIsNotNone(m, f"行の頭に時刻が無い: {raw!r}")
            lines.append(raw[m.end() :])
        return lines

    def assert_log_end(self, lines, code):
        """最後の 2 行が PL9 と L3（終了コード code。時刻と所要時間は形で照らす）であることを照らす。"""
        self.assertRegex(lines[-2], "^結果の要約: ")
        self.assertRegex(lines[-1], f"^終了: 終了コード {code}、終了時刻 {TS_RE}、所要時間 \\d+\\.\\d{{3}} 秒$")


class RunPipelineTest(PipelineCase):
    # --- 起動と準備 ---

    def test_ut_run_pipeline_001(self):  # trace: UT-run_pipeline-001
        for label, args in (("i", ["--help"]), ("ii", ["--phase", "2", "--help", "--foo"])):
            with self.subTest(label):
                tmp = self.make_tree()
                r = self.launch(tmp, args)
                self.assertEqual(r.returncode, 0)
                self.assertEqual(r.stdout, USAGE.encode())
                self.assertEqual(self.calls(tmp), [])
                self.assertFalse((tmp / "data" / "findsummits.lock").exists())
        with self.subTest("iii"):
            tmp = self.make_tree()
            r = self.launch(tmp, ["--foo", "--help"])
            self.assertEqual(r.returncode, 2)
            self.assertEqual(r.stdout, b"")
            self.assertEqual(r.stderr, pa1("--foo"))

    def test_ut_run_pipeline_002(self):  # trace: UT-run_pipeline-002
        nocase = {"BASHOPTS": "nocasematch"}
        inputs = [
            (["x"], pa1("x"), None),
            (["--foo"], pa1("--foo"), None),
            (["--"], pa1("--"), None),
            (["--phase"], pa2("--phase"), None),
            (["--phase", "1"], pa3("--phase", "1"), None),
            (["--n", "4"], PA5_N_ONLY, None),
            (["--phase", "3"], PA5_NO_N, None),
            (["--phase", "3", "--n", "7"], pa3("--n", "7"), None),
            (["--phase", "4", "--mesh", "5339"], pa5_mesh("4"), None),
            (["--phase", "2", "--phase", "2"], pa4("--phase"), None),
            (["--phase", "2", "--phase"], pa4("--phase"), None),
            (["--config", ""], pa3("--config", ""), None),
            (["--help=1"], pa1("--help=1"), None),
            (["--HELP"], pa1("--HELP"), nocase),
            (["--PHASE", "2"], pa1("--PHASE"), nocase),
        ]
        for args, expected, env_add in inputs:
            with self.subTest(args=args):
                tmp = self.make_tree(previous=True)
                before = self.previous_files(tmp)
                r = self.launch(tmp, args, env_add=env_add)
                self.assertEqual(r.returncode, 2)
                self.assertEqual(r.stdout, b"")
                self.assertEqual(r.stderr, expected)
                self.assert_no_run(tmp, before)

    def test_ut_run_pipeline_006(self):  # trace: UT-run_pipeline-006
        for value in ("", "none.txt", "d", "533"):
            with self.subTest(value=value):
                tmp = self.make_tree(previous=True)
                (tmp / "work" / "d").mkdir()
                before = self.previous_files(tmp)
                expected = {
                    "": a1(),
                    "none.txt": a2(f"{tmp}/work/none.txt"),
                    "d": a3(f"{tmp}/work/d", "Is a directory"),
                    "533": a2(f"{tmp}/work/533"),
                }[value]
                r = self.launch(tmp, ["--mesh", value])
                self.assertEqual(r.returncode, 2)
                self.assertEqual(r.stdout, b"")
                self.assertEqual(r.stderr, expected)
                self.assert_no_run(tmp, before)

    # --- 標準エラー出力が使えないとき（035 の --foo の入力。--phase 2 の入力は Task 4 で足す） ---

    def test_ut_run_pipeline_035(self):  # trace: UT-run_pipeline-035
        with self.subTest("i --foo"):
            tmp = self.make_tree()
            r_fd, w_fd = os.pipe()
            os.close(r_fd)  # 読む側を閉じてから起動する（子の最初の書き込みの時には読み手がいない）
            try:
                proc, deadline = self.spawn(tmp, ["--foo"], stdout=subprocess.PIPE, stderr=w_fd)
            finally:
                os.close(w_fd)
            r = self.collect(proc, deadline)
            self.assertEqual(r.returncode, 2)  # 1 や 141 でない
        with self.subTest("ii --foo"):
            tmp = self.make_tree()
            proc, deadline = self.spawn(
                tmp, ["--foo"], stdout=subprocess.PIPE, stderr=None, preexec_fn=lambda: os.close(2)
            )
            r = self.collect(proc, deadline)
            self.assertEqual(r.returncode, 2)

    # --- 入力ファイルの開き方（037 の (a)(b)(c)(e)。(f)(g)(h)(i) は Task 4、(d) は Task 5 で足す） ---

    def _check_mesh_stops(self, tmp, before, args, expected):
        r = self.launch(tmp, args)
        self.assertEqual(r.returncode, 2)
        self.assertEqual(r.stdout, b"")
        self.assertEqual(r.stderr, expected)
        self.assert_no_run(tmp, before)

    def test_ut_run_pipeline_037(self):  # trace: UT-run_pipeline-037
        with self.subTest("a 権限"):
            if os.geteuid() == 0:
                self.skipTest("root は権限 0o000 のディレクトリも探索できる")
            tmp = self.make_tree(previous=True)
            locked = tmp / "work" / "locked"
            locked.mkdir()
            (locked / "m.txt").write_text("5339\n")
            locked.chmod(0o000)
            self.addCleanup(locked.chmod, 0o755)
            path = f"{locked}/m.txt"
            self._check_mesh_stops(
                tmp, self.previous_files(tmp), ["--phase", "2", "--mesh", path], a3(path, "Permission denied")
            )
        with self.subTest("b パイプ"):
            tmp = self.make_tree(previous=True)
            os.mkfifo(tmp / "work" / "m.txt")
            path = f"{tmp}/work/m.txt"
            self._check_mesh_stops(
                tmp, self.previous_files(tmp), ["--phase", "2", "--mesh", path], a3(path, "通常のファイルでない")
            )
        with self.subTest("c ENOTDIR"):
            tmp = self.make_tree(previous=True)
            (tmp / "work" / "plain").write_text("x")
            path = f"{tmp}/work/plain/m.txt"
            self._check_mesh_stops(tmp, self.previous_files(tmp), ["--phase", "2", "--mesh", path], a2(path))
        with self.subTest("e /dev/tcp"):
            tmp = self.make_tree(previous=True)
            with socket.socket() as listener:
                listener.bind(("127.0.0.1", 0))
                listener.listen()
                path = f"/dev/tcp/127.0.0.1/{listener.getsockname()[1]}"
                self._check_mesh_stops(tmp, self.previous_files(tmp), ["--phase", "2", "--mesh", path], a2(path))
                readable, _, _ = select.select([listener], [], [], 0)
                self.assertEqual(readable, [], "待ち受けのソケットへ接続が来た")

    def test_ut_run_pipeline_003(self):  # trace: UT-run_pipeline-003
        inputs = [
            ("i", [], lambda tmp: f"{tmp}/src/params/config.ini"),
            ("ii", ["--config", "cfg.ini"], lambda tmp: f"{tmp}/work/cfg.ini"),
            ("iii", ["--config=/x/y.ini"], lambda tmp: "/x/y.ini"),
            ("iv", ["--config", "--help"], lambda tmp: f"{tmp}/work/--help"),
        ]
        for label, args, expected_path in inputs:
            with self.subTest(label):
                tmp = self.make_tree()
                self.set_stub(tmp, "resolve_config.rcs", "2\n")
                r = self.launch(tmp, args)
                self.assertEqual(r.returncode, 2)
                calls = self.calls(tmp)
                self.assertEqual([c.name for c in calls], ["resolve_config"])
                self.assertEqual(calls[0].args, ["--config", expected_path(tmp)])

    def test_ut_run_pipeline_007(self):  # trace: UT-run_pipeline-007
        for rc in (1, 2, 5):
            with self.subTest(rc=rc):
                tmp = self.make_tree(previous=True)
                before = self.previous_files(tmp)
                self.set_stub(tmp, "resolve_config.rcs", f"{rc}\n")
                self.set_stub(tmp, "resolve_config.err", "stub-diag\n")
                r = self.launch(tmp)
                self.assertEqual(r.returncode, rc)
                self.assertEqual(r.stderr, "stub-diag\n")  # 設定解決の診断をそのまま通し、メッセージを足さない
                self.assertFalse((tmp / "data" / "findsummits.lock").exists())
                self.assertFalse((tmp / "logs").exists())
                self.assert_nothing_removed(tmp, before)
                self.assertEqual([c.name for c in self.calls(tmp)], ["resolve_config"])

    def test_ut_run_pipeline_008(self):  # trace: UT-run_pipeline-008
        def outputs(tmp):
            data, logs = f"{tmp}/data", f"{tmp}/logs"
            good = f"data_dir={data}\nlog_dir={logs}\n"
            return {
                "a": good + "x\n",
                "b": f"data_dir={data}\n",
                "c": f"data_dir=data\nlog_dir={logs}\n",
                "d": f"data_dir=\nlog_dir={logs}\n",
                "e": good[:-1],
                "f": f"data_dir={data}\ndata_dir={data}\n",
                "g": f"data_dir={data}\r\nlog_dir={logs}\r\n",
                "h": good + "\n",
                "i": f"data_dir={tmp}/da\0ta\nlog_dir={logs}\n",
                "j": f"data_dir={data}\0log_dir={logs}\n",
            }

        for label in "abcdefghij":
            with self.subTest(label):
                tmp = self.make_tree(previous=True)
                before = self.previous_files(tmp)
                out = outputs(tmp)[label]
                self.set_stub(tmp, "resolve_config.out", out.encode())
                r = self.launch(tmp)
                self.assertEqual(r.returncode, 1)
                self.assertEqual(r.stderr, rs1(out.replace("\0", "\r")))
                self.assertFalse((tmp / "data" / "findsummits.lock").exists())
                self.assertFalse((tmp / "logs").exists())
                self.assert_nothing_removed(tmp, before)

    # --- ロックとログファイル ---

    def test_ut_run_pipeline_010(self):  # trace: UT-run_pipeline-010
        tmp = self.make_tree(previous=True)
        before = self.previous_files(tmp)
        with open(tmp / "data" / "findsummits.lock", "w") as holder:
            fcntl.flock(holder, fcntl.LOCK_EX)  # テストのプロセスがロックを持つ
            r = self.launch(tmp)
        self.assertEqual(r.returncode, 1)
        self.assertEqual(r.stderr, g1(f"{tmp}/data/findsummits.lock"))
        self.assertEqual(list((tmp / "logs").glob("*")), [])
        self.assert_nothing_removed(tmp, before)

    def test_ut_run_pipeline_011(self):  # trace: UT-run_pipeline-011
        tmp = self.make_tree()
        self.set_stub(tmp, "resolve_config.out", f"data_dir={tmp}/nodata\nlog_dir={tmp}/logs\n")
        r = self.launch(tmp)
        self.assertEqual(r.returncode, 1)
        self.assertEqual(r.stderr, g2(f"{tmp}/nodata/findsummits.lock", "No such file or directory"))
        self.assertEqual(list((tmp / "logs").glob("*")), [])

    def test_ut_run_pipeline_012(self):  # trace: UT-run_pipeline-012
        with self.subTest("a"):
            tmp = self.make_tree(previous=True)
            before = self.previous_files(tmp)
            (tmp / "logs").write_text("x")
            r = self.launch(tmp)
            first, second = g3(f"{tmp}/logs", "File exists", f"{tmp}/src/params/config.ini")
            self.assertEqual(r.returncode, 1)
            self.assertEqual(r.stdout, b"")
            self.assertEqual(r.stderr, first + second)
            self.assert_nothing_removed(tmp, before)
        with self.subTest("b"):
            if os.geteuid() == 0:
                self.skipTest("root は権限 0o555 のディレクトリにも書ける")
            tmp = self.make_tree(previous=True)
            before = self.previous_files(tmp)
            (tmp / "logs").mkdir()
            (tmp / "logs").chmod(0o555)
            self.addCleanup((tmp / "logs").chmod, 0o755)
            r = self.launch(tmp)
            first, second = g3(f"{tmp}/logs/@@", "Permission denied", f"{tmp}/src/params/config.ini")
            pattern = re.escape(first).replace("@@", LOG_NAME_RE) + re.escape(second)
            self.assertEqual(r.returncode, 1)
            self.assertEqual(r.stdout, b"")
            self.assertRegex(r.stderr, f"^{pattern}$")
            self.assertEqual(list((tmp / "logs").glob("*")), [])
            self.assert_nothing_removed(tmp, before)

    def test_ut_run_pipeline_013(self):  # trace: UT-run_pipeline-013
        tmp = self.make_tree()
        env_add = self.fakebin_env(tmp)
        command = (
            f"mkdir -p {tmp}/logs; "
            f'printf old > "{tmp}/logs/run_pipeline_20260101T000000_$$.log"; '
            f"exec {tmp}/src/scripts/run_pipeline.sh"
        )
        proc, deadline = self.spawn(tmp, argv=["bash", "-c", command], env_add=env_add)
        r = self.collect(proc, deadline)
        path = tmp / "logs" / f"run_pipeline_20260101T000000_{proc.pid}.log"
        self.assertEqual(r.returncode, 1)
        self.assertEqual(r.stderr, g4(str(path)))
        self.assertEqual(path.read_text(), "old")

    def test_ut_run_pipeline_014(self):  # trace: UT-run_pipeline-014
        def check(tmp, args, l1, r):
            self.assertEqual(r.returncode, 0)
            lines = self.log_lines(self.log_file(tmp))
            self.assertEqual(
                lines[:4],
                [l1, "起動のしかた: --phase 2", f"データ置き場: {tmp}/data", f"ログの置き場: {tmp}/logs"],
            )
            self.assert_log_end(lines, 0)
            self.assertEqual([x for x in lines if x.startswith(("設定ファイル:", "設定:"))], [])
            self.assertEqual(r.stdout.decode().split("\n")[:-1], lines)  # 標準出力は同じ文面（時刻なし）

        with self.subTest("1"):
            tmp = self.make_tree()
            args = ["--phase", "2", "--mesh", "5339", "--config", f"{tmp}/c.ini"]
            r = self.launch(tmp, args)
            check(tmp, args, f"開始: run_pipeline --phase 2 --mesh 5339 --config {tmp}/c.ini", r)
        with self.subTest("2"):
            tmp = self.make_tree()
            (tmp / "work" / "a b'c").write_text("5339\n")
            args = ["--phase=2", "--mesh", "a b'c"]
            r = self.launch(tmp, args)
            check(tmp, args, "開始: run_pipeline --phase=2 --mesh 'a b'\"'\"'c'", r)

    def test_ut_run_pipeline_015(self):  # trace: UT-run_pipeline-015
        tmp = self.make_tree()
        name = "x\ny"
        (tmp / "work" / name).write_text("5339\n")
        self.launch(tmp, ["--phase", "2", "--mesh", name])
        lines = self.log_lines(self.log_file(tmp))
        self.assertEqual(lines[:2], ["開始: run_pipeline --phase 2 --mesh 'x", "y'"])

    # --- 標準出力が読む相手のいないパイプ ---

    def test_ut_run_pipeline_034(self):  # trace: UT-run_pipeline-034
        tmp = self.make_tree()
        r_fd, w_fd = os.pipe()
        os.close(r_fd)  # 読む側を閉じてから起動する（子の最初の書き込みの時には読み手がいない）
        try:
            proc, deadline = self.spawn(tmp, ["--phase", "2"], stdout=w_fd, stderr=subprocess.PIPE)
        finally:
            os.close(w_fd)
        r = self.collect(proc, deadline)
        self.assertEqual(r.returncode, 1)  # 141 でない
        self.assert_log_end(self.log_lines(self.log_file(tmp)), 1)


if __name__ == "__main__":
    unittest.main()
