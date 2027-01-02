"""scripts/run_pipeline.sh の単体テスト（UT 5.1 CMP3 run_pipeline）。

どのケースも、一時のソースツリーに写した run_pipeline.sh を子のプロセスで起動し、内部の起動口はスタブにして、
終了コード・標準出力・標準エラー出力・スタブの記録・data_dir の下のファイルを外から確かめる。
期待値は LLD 5.1.4・2.1.4・2.2、UT 5.1 から導いた値で、run_pipeline.sh の出力から写していない。
"""

import errno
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
STATE_LIMIT = 10.0  # 状態の待ちの上限（秒。UT 1.2）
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


def config_opt(path):
    """{config_opt}。--config を渡したときは空白 1 つと --config と空白 1 つと設定ファイルのパス（引用）。"""
    return f" --config {quote(path)}" if path else ""


def fc1(path, codes, *, record_exists, opt=""):
    """FC1。codes は記録に無いコード（昇順）か、記録が無いときは要るメッシュ。"""
    joined = " ".join(codes)
    if record_exists:
        what = f"取得完了の記録に無いメッシュがある: {path}（{len(codes)} 件: {joined}）"
    elif codes:
        what = f"取得完了の記録が無い: {path}（要るメッシュ {len(codes)} 件: {joined}）"
    else:
        what = f"取得完了の記録が無い: {path}"
    return err(
        what,
        f"venv/bin/python3 scripts/fetch_tiles.py{opt} を --mesh なしで起動して取得を終えてから、"
        "もう一度起動する（足りないメッシュだけを取るなら、それらを --mesh で指定する）",
    )


def fc2(path, detail, opt=""):
    return err(
        f"取得完了の記録が読めないか、書式が違う: {path}: {detail}",
        f"{path} を消してから、venv/bin/python3 scripts/fetch_tiles.py{opt} を --mesh なしで起動し直す"
        "（--mesh を付けると、記録はそのメッシュだけになる）",
    )


def pc1(path, action):
    return err(f"起動前提条件のファイルが無い: {path}", action)


def pc1_key_col(path, n_minus_1, opt=""):
    """PC1 の未確定リスト。n_minus_1 が 3 なら --phase 2、4 以上なら --phase 3 --n {n_minus_1}。"""
    first = f"--phase 2{opt}" if n_minus_1 == 3 else f"--phase 3 --n {n_minus_1}{opt}"
    return pc1(
        path,
        f"先に scripts/run_pipeline.sh {first} を起動する。前の段で未確定のピークが無ければ、このファイルは作られない。"
        f"そのときは --phase 3 は要らず、scripts/run_pipeline.sh --phase 4{opt} を起動する",
    )


def pc1_merged(path, opt=""):
    return pc1(path, f"先に scripts/run_pipeline.sh --phase 2{opt} を起動する（通しの実行でもよい）")


def pc1_summits(path):
    return pc1(
        path,
        "SOTA サミットリスト CSV を https://www.sotadata.org.uk/summitslist.csv から入手して "
        f"{path} に置いてから、もう一度起動する",
    )


def pc2(ref_dir):
    return err(
        f"山岳データ登録変更リストが無い: {ref_dir}/sota_updatelist_YYYY.xhtml（YYYY は半角の数字 4 桁）",
        f"入手の入口のページ（https://little-ctc.com/sota_hp/）から年のページをブラウザで保存し、{ref_dir} の直下に "
        "sota_updatelist_YYYY.xhtml の名前で置いてから、もう一度起動する"
        "（保存のときに「ウェブページ、完全」などで別の名前にならないようにする）",
    )


def pc3(path, reason):
    return err(
        f"起動前提条件のファイルか置き場を確かめられない: {path}: {reason}",
        f"{path} とその親のディレクトリの権限、シンボリックリンクならその先を確かめて直してから、もう一度起動する",
    )


def excluded_guide(opt=""):
    return (
        "権限か種類（ディレクトリなど）が原因で読めないときは、それを直してから、もう一度起動する。"
        "無いか、中身が壊れている（UTF-8 として読めない、4 桁の数字でない行がある）ときは、"
        f"venv/bin/python3 scripts/preprocess_boundaries.py{opt} --rebuild を起動して正常に終えてから、もう一度起動する"
        "（作り直すと取得完了の記録も消えるので、取得は日本全土をやり直す）"
    )


def default_guide(path):
    return f"ファイル {path} があり、読み取れることを確かめる"


def r1(path, guide):
    return err(f"メッシュコードのリストが無い: {path}", guide)


def r2(path, reason, guide):
    return err(f"メッシュコードのリストを読めない: {path}: {reason}", guide)


def r3(path, line_no, line, guide):
    return err(f"メッシュコードのリストの {line_no} 行目が 4 桁の数字でない: {path}: {line}", guide)


def a4(path, line_no, line):
    """A4。line が None のときは {line} を比べない（NUL を含む行）ので、正規表現を返す。"""
    action = "1 行に 4 桁のメッシュコードを 1 つずつ書く。空行と # で始まる行は読まない"
    if line is None:
        head = re.escape(f"ERROR: --mesh のファイルの {line_no} 行目が 4 桁の数字でない: {path}: ")
        return re.compile(f"^{head}[^\n]*\n{re.escape(f'対処: {action}')}\n$")
    return err(f"--mesh のファイルの {line_no} 行目が 4 桁の数字でない: {path}: {line}", action)


def a5(path):
    return err(
        f"--mesh のファイルにメッシュコードが 1 つも無い: {path}",
        "1 行に 4 桁のメッシュコードを 1 つずつ書く。空行と # で始まる行は読まない",
    )


# メッシュの読み方のテストベクトル（LLD 2.1.3。ID・ファイルの中身・結果）。
# 結果: コードの集合、(誤りの行の番号, {line}。None は比べない)、"utf8"（UTF-8 として読めない）
BOM = b"\xef\xbb\xbf"
MESH_VECTORS = [
    ("MV-01", b"5339\n", {"5339"}),
    ("MV-02", b" 5339 \r\n\t5340\n", {"5339", "5340"}),
    ("MV-03", BOM + b"5339\n", {"5339"}),
    ("MV-04", b"# c\n\n5339\n5339\n", {"5339"}),
    ("MV-05", b"5339", {"5339"}),
    ("MV-06", b"#only\n  \n", set()),
    ("MV-07", b"", set()),
    ("MV-08", b"#a\x00b\n5339\n", {"5339"}),
    ("MV-09", b"5339\n53a9\n5340\n12\n", (2, "53a9")),
    ("MV-10", b"5339\n" + BOM + b"5340\n", (2, "\ufeff5340")),
    ("MV-11", BOM + BOM + b"5339\n", (1, "\ufeff5339")),
    ("MV-12", b"53\x0039\n", (1, None)),
    ("MV-13", "５３３９\n".encode(), (1, "５３３９")),
    ("MV-14", b"5339\r5340\n", (1, "5339\r5340")),
    ("MV-15", b"\x0b5339\n", (1, "\x0b5339")),
    ("MV-16", b"\xff\xfe", "utf8"),
    ("MV-17", b"\xed\xa0\x80\n", "utf8"),
    ("MV-18", b"#\xf4\x90\x80\x80\n5339\n", "utf8"),
    ("MV-19", b"#\xf8\x88\x80\x80\x80\n5339\n", "utf8"),
    ("MV-20", b"#\xc0\x80\n5339\n", "utf8"),
    ("MV-21", b" # c\n5339\n", {"5339"}),
]


def wide(*ns):
    """広域の N ごとの出力 3 つ（<data> からの相対パス）。"""
    out = []
    for n in ns:
        out += [f"results/csv/{n}-5339-NW.csv", f"results/csv/{n}-5339-SE.meshset", f"images/{n}-5339-NE_terrain.png"]
    return out


def unresolved(*ns):
    return [f"results/key_col_unresolved_peaks-{n}.csv" for n in ns]


SUMMIT4 = [
    "results/merged_summit.geojson",
    "results/merged_summit.xlsx",
    "results/merged_viewer.html",
    "results/merged_viewer_data.js",
]
MERGED_PEAK2 = ["results/merged_peak.csv", "results/merged_peak.geojson"]
NORMAL3 = ["results/csv/3-5339.csv", "results/csv/3-5339.geojson", "results/csv/3-5339.meshset"]
NORMAL3 += ["images/3-5339_terrain.png"]
LATER_OUTPUTS = wide(4, 5, 6) + unresolved(3, 4, 5, 6) + SUMMIT4  # 充足判定が作る後段の出力


def cfg_of(tmp, config=None):
    return config if config else f"{tmp}/src/params/config.ini"


def refs_of(tmp):
    """突合用の 2 ファイルの点検の引数（UT 5.1 の REFS）。"""
    return ["--config", cfg_of(tmp), "--check-refs"]


def pg1(path, action):
    return f"WARNING: 未確定のピークが残った: {path}\n対処: {action}\n"


def pg3(path, opt=""):
    return (
        f"WARNING: N=6 でも未確定のピークが残っている: {path}\n"
        "対処: merged_summit.xlsx の is_key_col_unresolved の行でピークを確かめる。"
        "島の最高峰で Key コルが海面にあたるなら、緯度経度を merged_summit.xlsx から桁を落とさずに写して、"
        "陸地最高峰リストの保守として足し、足した版を params/land_highest_peaks.csv に取り込んでから、"
        f"scripts/run_pipeline.sh --phase 3 --n 6{opt}、scripts/run_pipeline.sh --phase 4{opt} の順に起動する。"
        "島の最高峰でなければ解析の欠陥として起票し、リストに足さない\n"
    )


def co1(path, reason):
    return err(
        f"前回の出力を消せない: {path}: {reason}", f"{path} とそのディレクトリの権限を確かめてから、もう一度起動する"
    )


MESH_NOTE_3 = "。--phase 3 には日本全土の取得完了が要る（範囲を絞った確認は通しの実行で行う）"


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

    def data(self, tmp):
        return self.data_of[tmp]

    def put(self, tmp, rel, content=""):
        """<data>/<rel> を書く（親のディレクトリも作る。bytes ならそのまま）。"""
        path = self.data(tmp) / rel
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_bytes(content if isinstance(content, bytes) else content.encode())
        return path

    def remove(self, tmp, rel):
        (self.data(tmp) / rel).unlink()

    def assert_msg(self, actual, expected):
        """メッセージの照らし。expected は文字列（完全一致）か、{line} を比べないときの正規表現。"""
        if isinstance(expected, re.Pattern):
            self.assertRegex(actual, expected)
        else:
            self.assertEqual(actual, expected)

    def assert_stops(self, tmp, r, rc, expected, before):
        """起動前提条件で止まるケースの共通の照らし: 終了コード、標準エラー出力、起動口の記録が無い、何も消さない。"""
        self.assertEqual(r.returncode, rc)
        self.assert_msg(r.stderr, expected)
        self.assertEqual(self.launcher_calls(tmp), [])
        self.assert_nothing_removed(tmp, before)

    def assert_passes(self, tmp, r, phase4=False):
        """「前提を通る」の照らし（UT が照らし方を書いていない入力）。"""
        if phase4:
            for text in (
                "起動前提条件のファイル",
                "山岳データ登録変更リスト",
                "取得完了の記録",
                "メッシュコードのリスト",
            ):
                self.assertNotIn(text, r.stderr)
            calls = self.launcher_calls(tmp)
            self.assertGreaterEqual(len(calls), 1, f"起動口が起動されていない: {r.stderr!r}")
            self.assertEqual(calls[0].name, "match_summits")  # merge_peaks の検査は起動しない
            self.assertEqual(calls[0].args, refs_of(tmp))
        else:
            calls = self.launcher_calls(tmp)
            self.assertGreaterEqual(len(calls), 1, f"起動口が起動されていない: {r.stderr!r}")
            self.assertEqual(calls[0].name, "merge_peaks")
            self.assertEqual(calls[0].args, ["--config", f"{tmp}/src/params/config.ini", "--check-land-peaks"])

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

        for label, make_stderr in (("i", "pipe"), ("ii", "closed")):
            with self.subTest(f"{label} --phase 2"):
                tmp = self.make_tree()
                self.put(tmp, "tiles/fetch_complete.txt", "5339\n")
                if make_stderr == "pipe":
                    r_fd, w_fd = os.pipe()
                    os.close(r_fd)
                    try:
                        proc, deadline = self.spawn(tmp, ["--phase", "2"], stdout=subprocess.PIPE, stderr=w_fd)
                    finally:
                        os.close(w_fd)
                else:
                    proc, deadline = self.spawn(
                        tmp, ["--phase", "2"], stdout=subprocess.PIPE, stderr=None, preexec_fn=lambda: os.close(2)
                    )
                r = self.collect(proc, deadline)
                self.assertEqual(r.returncode, 1)  # 141 でない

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
        with self.subTest("d リンク"):
            tmp = self.make_tree(previous=True)
            (tmp / "work" / "real").mkdir()
            (tmp / "work" / "real" / "m.txt").write_text("5339\n")
            os.symlink(tmp / "work" / "real" / "m.txt", tmp / "work" / "m.txt")
            path = f"{tmp}/work/m.txt"
            r = self.launch(tmp, ["--phase", "2", "--mesh", path])
            self.assertEqual(r.returncode, 0, r.stderr)
            analyze = [c for c in self.launcher_calls(tmp) if c.name == "analyze_terrain"][0]
            self.assertEqual(analyze.args[-2:], ["--mesh", path])
        with self.subTest("e /dev/tcp"):
            tmp = self.make_tree(previous=True)
            with socket.socket() as listener:
                listener.bind(("127.0.0.1", 0))
                listener.listen()
                path = f"/dev/tcp/127.0.0.1/{listener.getsockname()[1]}"
                self._check_mesh_stops(tmp, self.previous_files(tmp), ["--phase", "2", "--mesh", path], a2(path))
                readable, _, _ = select.select([listener], [], [], 0)
                self.assertEqual(readable, [], "待ち受けのソケットへ接続が来た")
        with self.subTest("f 記録がパイプ"):
            tmp = self.make_tree(previous=True)
            self.remove(tmp, "tiles/fetch_complete.txt")
            before = self.previous_files(tmp)
            os.mkfifo(self.data(tmp) / "tiles" / "fetch_complete.txt")
            r = self.launch(tmp, ["--phase", "2"])
            path = f"{tmp}/data/tiles/fetch_complete.txt"
            self.assertEqual(r.returncode, 1)
            self.assertEqual(r.stderr, fc2(path, "通常のファイルでない"))
            self.assertEqual([c.name for c in self.calls(tmp)], ["resolve_config"])
            self.assert_nothing_removed(tmp, before)
        with self.subTest("g ref の権限が 0o000"):
            if os.geteuid() == 0:
                self.skipTest("root は権限 0o000 のディレクトリも探索できる")
            tmp = self.make_tree(phase34=True, previous=True)
            before = self.previous_files(tmp)
            ref = self.data(tmp) / "ref"
            ref.chmod(0o000)
            self.addCleanup(ref.chmod, 0o755)
            r = self.launch(tmp, ["--phase", "4"])
            expected = pc3(f"{tmp}/data/ref/summitslist.csv", "Permission denied") + pc3(
                f"{tmp}/data/ref", "Permission denied"
            )
            self.assertEqual(r.returncode, 1)
            self.assertEqual(r.stderr, expected)
            self.assertEqual([c.name for c in self.calls(tmp)], ["resolve_config"])
            self.assert_nothing_removed(tmp, before)
        with self.subTest("h tiles が通常のファイル"):
            tmp = self.make_tree(previous=True)
            before = self.previous_files(tmp)
            shutil.rmtree(self.data(tmp) / "tiles")
            (self.data(tmp) / "tiles").write_text("x")
            r = self.launch(tmp, ["--phase", "2"])
            expected = fc1(f"{tmp}/data/tiles/fetch_complete.txt", ["5339", "5340"], record_exists=False)
            self.assertEqual(r.returncode, 1)
            self.assertEqual(r.stderr, expected)
            self.assertEqual([c.name for c in self.calls(tmp)], ["resolve_config"])
            self.assert_nothing_removed(tmp, before)
        with self.subTest("i 登録変更リストが読めないリンク"):
            if os.geteuid() == 0:
                self.skipTest("root は権限 0o000 のディレクトリも探索できる")
            tmp = self.make_tree(phase34=True, previous=True)
            before = self.previous_files(tmp)
            locked = tmp / "locked"
            locked.mkdir()
            (locked / "x").write_text("x")
            locked.chmod(0o000)
            self.addCleanup(locked.chmod, 0o755)
            self.put(tmp, "ref/sota_updatelist_2025.xhtml")
            self.remove(tmp, "ref/sota_updatelist_2026.xhtml")
            os.symlink(locked / "x", self.data(tmp) / "ref" / "sota_updatelist_2026.xhtml")
            r = self.launch(tmp, ["--phase", "4"])
            self.assertEqual(r.returncode, 1)
            self.assertEqual(r.stderr, pc3(f"{tmp}/data/ref/sota_updatelist_2026.xhtml", "Permission denied"))
            self.assertEqual([c.name for c in self.calls(tmp)], ["resolve_config"])
            self.assert_nothing_removed(tmp, before)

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
        # {reason}: UT は文を固定しない。無いディレクトリを開いたときの文を、同じ libc の strerror から求める
        self.assertEqual(r.stderr, g2(f"{tmp}/nodata/findsummits.lock", os.strerror(errno.ENOENT)))
        self.assertEqual(list((tmp / "logs").glob("*")), [])

    def test_ut_run_pipeline_012(self):  # trace: UT-run_pipeline-012
        with self.subTest("a"):
            tmp = self.make_tree(previous=True)
            before = self.previous_files(tmp)
            (tmp / "logs").write_text("x")
            # {reason}: 起動と同じ環境・作業ディレクトリで独立に動かした mkdir の出力から、LLD 規約 6 の取り方で求める
            probe = self.launch(tmp, argv=["mkdir", "-p", "--", f"{tmp}/logs"], env_add={"LC_ALL": "C"})
            self.assertNotEqual(probe.returncode, 0)
            self.assertNotEqual(probe.stderr, "")
            reason = probe.stderr.rstrip("\n").split("\n")[-1].rpartition(": ")[2]
            r = self.launch(tmp)
            first, second = g3(f"{tmp}/logs", reason, f"{tmp}/src/params/config.ini")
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
            self.assertRegex(r.stderr, f"\\A{pattern}\\Z")  # `$` は末尾の LF を 1 個許すので使わない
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

    # --- 起動前提条件 ---

    def test_ut_run_pipeline_005(self):  # trace: UT-run_pipeline-005
        for vid, content, result in MESH_VECTORS:
            with self.subTest(f"a {vid}"):  # --mesh として読む
                tmp = self.make_tree(previous=True)
                before = self.previous_files(tmp)
                (tmp / "work" / "v.txt").write_bytes(content)
                path = f"{tmp}/work/v.txt"
                if result:
                    self.put(tmp, "tiles/fetch_complete.txt", "")  # 空の記録（読んだ集合を外から見る）
                r = self.launch(tmp, ["--phase", "2", "--mesh", "v.txt"])
                if isinstance(result, set) and result:
                    expected = fc1(f"{tmp}/data/tiles/fetch_complete.txt", sorted(result), record_exists=True)
                    self.assert_stops(tmp, r, 1, expected, before)
                elif isinstance(result, set):
                    self.assert_stops(tmp, r, 2, a5(path), before)
                    self.assertEqual(r.stdout, b"")
                elif result == "utf8":
                    self.assert_stops(tmp, r, 2, a3(path, "UTF-8 として読めない"), before)
                    self.assertEqual(r.stdout, b"")
                else:
                    self.assert_stops(tmp, r, 2, a4(path, *result), before)
                    self.assertEqual(r.stdout, b"")
            with self.subTest(f"b {vid}"):  # 日本全土のリストとして読む
                tmp = self.make_tree(previous=True)
                before = self.previous_files(tmp)
                list_path = tmp / "src" / "params" / "mesh_list_japan.txt"
                list_path.write_bytes(content)
                self.put(tmp, "tiles/fetch_complete.txt", "")
                r = self.launch(tmp, [])
                guide = default_guide(str(list_path))
                if isinstance(result, set) and result:
                    expected = fc1(f"{tmp}/data/tiles/fetch_complete.txt", sorted(result), record_exists=True)
                    self.assert_stops(tmp, r, 1, expected, before)
                elif isinstance(result, set):
                    self.assertNotIn("メッシュコードのリスト", r.stderr)  # 空の集合は止まらない（要るメッシュが 0 件）
                    self.assert_passes(tmp, r)
                elif result == "utf8":
                    self.assert_stops(tmp, r, 1, r2(str(list_path), "UTF-8 として読めない", guide), before)
                elif result[1] is None:
                    head = re.escape(
                        f"ERROR: メッシュコードのリストの {result[0]} 行目が 4 桁の数字でない: {list_path}: "
                    )
                    expected = re.compile(f"^{head}[^\\n]*\\n{re.escape(f'対処: {guide}')}\\n$")
                    self.assert_stops(tmp, r, 1, expected, before)
                else:
                    self.assert_stops(tmp, r, 1, r3(str(list_path), *result, guide), before)

    def test_ut_run_pipeline_009(self):  # trace: UT-run_pipeline-009
        probe = self.make_tree()
        data = f"{probe}/a b/$(touch {probe}/evil)/x=y"
        tmp = self.make_tree(data_dir=data, phase34=True)
        self.remove(tmp, "results/merged_peak.csv")
        self.set_stub(tmp, "resolve_config.out", f"log_dir={tmp}/l g\ndata_dir={data}\n")
        r = self.launch(tmp, ["--phase", "4"])
        self.assertEqual(r.returncode, 1)
        self.assertEqual(r.stderr, pc1_merged(f"{data}/results/merged_peak.csv"))  # PC2 は出ない
        self.assertFalse((tmp / "evil").exists())
        self.assertFalse((probe / "evil").exists())
        self.assertTrue((Path(data) / "findsummits.lock").exists())
        self.assertEqual(len(list((tmp / "l g").glob("run_pipeline_*.log"))), 1)

    def test_ut_run_pipeline_017(self):  # trace: UT-run_pipeline-017
        with self.subTest("i"):
            tmp = self.make_tree(previous=True)
            r = self.launch(tmp, ["--phase", "2"])
            self.assert_passes(tmp, r)
        with self.subTest("ii"):
            tmp = self.make_tree(previous=True)
            self.put(tmp, "tiles/fetch_complete.txt", "5339\n")
            before = self.previous_files(tmp)
            r = self.launch(tmp, ["--phase", "2"])
            expected = fc1(f"{tmp}/data/tiles/fetch_complete.txt", ["5340"], record_exists=True)
            self.assert_stops(tmp, r, 1, expected, before)
        with self.subTest("iii"):
            tmp = self.make_tree(previous=True)
            self.put(tmp, "tiles/fetch_complete.txt", "5339\n")
            (tmp / "work" / "m.txt").write_text("5339\n1234\n6841\n")
            r = self.launch(tmp, ["--phase", "2", "--mesh", "m.txt"])
            self.assert_passes(tmp, r)
        with self.subTest("iv"):
            tmp = self.make_tree(previous=True)
            self.put(tmp, "tiles/fetch_complete.txt", "5339\n")
            r = self.launch(tmp, ["--phase", "2", "--mesh", "1234"])
            self.assert_passes(tmp, r)
        with self.subTest("v"):
            tmp = self.make_tree(phase34=True, previous=True)
            self.put(tmp, "tiles/fetch_complete.txt", "5339\n")
            before = self.previous_files(tmp)
            r = self.launch(tmp, ["--phase", "4"])
            expected = fc1(f"{tmp}/data/tiles/fetch_complete.txt", ["5340"], record_exists=True)
            self.assert_stops(tmp, r, 1, expected, before)
        with self.subTest("vi"):
            tmp = self.make_tree(previous=True)
            self.put(tmp, "tiles/fetch_complete.txt", "5339\n")
            before = self.previous_files(tmp)
            r = self.launch(tmp, ["--phase", "2", "--config", f"{tmp}/c.ini"])
            opt = config_opt(f"{tmp}/c.ini")
            expected = fc1(f"{tmp}/data/tiles/fetch_complete.txt", ["5340"], record_exists=True, opt=opt)
            self.assert_stops(tmp, r, 1, expected, before)

    def test_ut_run_pipeline_018(self):  # trace: UT-run_pipeline-018
        two = ["5339", "5340"]
        inputs = [
            ("a", None, ["--phase", "2"], "fc1", (two, False)),
            ("b", "dir", ["--phase", "2"], "fc2", "Is a directory"),
            ("c", "5339\n53a9\n", ["--phase", "2"], "fc2", "2 行目が 4 桁の数字でない: 53a9"),
            ("d", "5339\n\n", ["--phase", "2"], "fc2", "2 行目が 4 桁の数字でない: "),
            ("e", "5339\r\n", ["--phase", "2"], "fc2", "1 行目が 4 桁の数字でない: 5339\r"),
            ("f", "5339\n5340", ["--phase", "2"], "pass", None),
            ("g", "", ["--phase", "2", "--mesh", "1234"], "pass", None),
            ("h", None, ["--phase", "2", "--mesh", "1234"], "fc1", ([], False)),
            ("i", "dir", ["--phase", "2", "--mesh", "1234"], "fc2", "Is a directory"),
            ("j", "dir", ["--phase", "2", "--config", "@c.ini"], "fc2", "Is a directory"),
        ]
        for label, record, args, kind, expect in inputs:
            with self.subTest(label):
                tmp = self.make_tree(previous=True)
                before = self.previous_files(tmp)
                path = f"{tmp}/data/tiles/fetch_complete.txt"
                self.remove(tmp, "tiles/fetch_complete.txt")
                if record == "dir":
                    Path(path).mkdir()
                elif record is not None:
                    self.put(tmp, "tiles/fetch_complete.txt", record)
                args = [a.replace("@", f"{tmp}/") for a in args]
                opt = config_opt(f"{tmp}/c.ini") if "--config" in args else ""
                r = self.launch(tmp, args)
                if kind == "pass":
                    self.assert_passes(tmp, r)
                elif kind == "fc1":
                    self.assert_stops(tmp, r, 1, fc1(path, expect[0], record_exists=expect[1], opt=opt), before)
                else:
                    self.assert_stops(tmp, r, 1, fc2(path, expect, opt), before)

    def test_ut_run_pipeline_019(self):  # trace: UT-run_pipeline-019
        excluded = "boundaries/nt_excluded_meshes.txt"
        with self.subTest("a"):
            tmp = self.make_tree(previous=True)
            self.remove(tmp, excluded)
            before = self.previous_files(tmp)
            r = self.launch(tmp, ["--phase", "2"])
            self.assert_stops(tmp, r, 1, r1(f"{tmp}/data/{excluded}", excluded_guide()), before)
        with self.subTest("b"):
            tmp = self.make_tree(previous=True)
            before = self.previous_files(tmp)
            list_path = f"{tmp}/src/params/mesh_list_japan.txt"
            Path(list_path).unlink()
            r = self.launch(tmp, ["--phase", "2"])
            self.assert_stops(tmp, r, 1, r1(list_path, default_guide(list_path)), before)
        with self.subTest("c"):
            tmp = self.make_tree(previous=True)
            self.put(tmp, excluded, "68x1\n")
            before = self.previous_files(tmp)
            r = self.launch(tmp, ["--phase", "2"])
            self.assert_stops(tmp, r, 1, r3(f"{tmp}/data/{excluded}", 1, "68x1", excluded_guide()), before)
        for label in ("d", "e"):
            with self.subTest(label):
                probe = self.make_tree()
                tmp = self.make_tree(data_dir=str(probe / "real"), previous=True)  # 設定のファイルは real の下に置く
                real = self.data(tmp)
                (real / "x").mkdir()
                os.symlink(real / "x", tmp / "link")
                linked = f"{tmp}/link/.."
                self.data_of[tmp] = Path(linked)
                self.set_stub(tmp, "resolve_config.out", f"data_dir={linked}\nlog_dir={tmp}/logs\n")
                before = self.previous_files(tmp)
                if label == "e":
                    (real / excluded).unlink()
                r = self.launch(tmp, ["--phase", "2"])
                if label == "d":
                    self.assert_passes(tmp, r)
                else:
                    # {path} は字の上で .. を除いた値（<tmp>/link/.. → <tmp>）
                    self.assert_stops(tmp, r, 1, r1(f"{tmp}/{excluded}", excluded_guide()), before)
        with self.subTest("f"):
            tmp = self.make_tree(previous=True)
            self.remove(tmp, excluded)
            before = self.previous_files(tmp)
            r = self.launch(tmp, ["--phase", "2", "--config", f"{tmp}/c.ini"])
            expected = r1(f"{tmp}/data/{excluded}", excluded_guide(config_opt(f"{tmp}/c.ini")))
            self.assert_stops(tmp, r, 1, expected, before)

    def test_ut_run_pipeline_020(self):  # trace: UT-run_pipeline-020
        key3, key4 = "results/key_col_unresolved_peaks-3.csv", "results/key_col_unresolved_peaks-4.csv"
        with self.subTest("a"):
            tmp = self.make_tree(phase34=True, previous=True)
            self.remove(tmp, key3)
            before = self.previous_files(tmp)
            r = self.launch(tmp, ["--phase", "3", "--n", "4"])
            self.assert_stops(tmp, r, 1, pc1_key_col(f"{tmp}/data/{key3}", 3), before)
        with self.subTest("b"):
            tmp = self.make_tree(phase34=True, previous=True)
            self.remove(tmp, key4)
            before = self.previous_files(tmp)
            r = self.launch(tmp, ["--phase", "3", "--n", "5"])
            self.assert_stops(tmp, r, 1, pc1_key_col(f"{tmp}/data/{key4}", 4), before)
        with self.subTest("c"):
            tmp = self.make_tree(phase34=True, previous=True)
            self.remove(tmp, "results/merged_peak.csv")
            before = self.previous_files(tmp)
            r = self.launch(tmp, ["--phase", "3", "--n", "4"])
            self.assert_stops(tmp, r, 1, pc1_merged(f"{tmp}/data/results/merged_peak.csv"), before)
        with self.subTest("d"):
            tmp = self.make_tree(phase34=True, previous=True)
            self.remove(tmp, "results/merged_peak.geojson")
            r = self.launch(tmp, ["--phase", "3", "--n", "4"])
            self.assert_passes(tmp, r)
        with self.subTest("e"):
            tmp = self.make_tree(phase34=True, previous=True)
            self.remove(tmp, "ref/summitslist.csv")
            self.remove(tmp, "ref/sota_updatelist_2026.xhtml")
            r = self.launch(tmp, ["--phase", "3", "--n", "4"])
            self.assert_passes(tmp, r)
        with self.subTest("f"):
            tmp = self.make_tree(phase34=True, previous=True)
            self.remove(tmp, key3)
            before = self.previous_files(tmp)
            r = self.launch(tmp, ["--phase", "3", "--n", "4", "--config", f"{tmp}/c.ini"])
            expected = pc1_key_col(f"{tmp}/data/{key3}", 3, config_opt(f"{tmp}/c.ini"))
            self.assert_stops(tmp, r, 1, expected, before)

    def test_ut_run_pipeline_021(self):  # trace: UT-run_pipeline-021
        def decoys(tmp):
            self.remove(tmp, "ref/sota_updatelist_2026.xhtml")
            for name in (
                "sota_updatelist_２０２６.xhtml",
                "sota_updatelist_2026.xhtml.html",
                "sota_updatelist_2026Xxhtml",
                "sota_updatelist_202.xhtml",
            ):
                self.put(tmp, f"ref/{name}")

        def dir_named(tmp):
            self.remove(tmp, "ref/sota_updatelist_2026.xhtml")
            (self.data(tmp) / "ref" / "sota_updatelist_2026.xhtml").mkdir()

        inputs = [
            ("a", ["--phase", "4"], lambda t: self.remove(t, "results/merged_peak.geojson"), "geojson"),
            ("b", ["--phase", "4"], lambda t: self.remove(t, "ref/summitslist.csv"), "summits"),
            ("c", [], lambda t: self.remove(t, "ref/summitslist.csv"), "summits"),
            ("d", ["--phase", "4"], decoys, "pc2"),
            ("e", [], decoys, "pc2"),
            ("f", ["--phase", "4"], lambda t: self.put(t, "ref/sota_updatelist_2025.xhtml"), "pass"),
            ("g", ["--phase", "4"], dir_named, "pc2"),
            ("h", [], dir_named, "pc2"),
        ]
        for label, args, prep, kind in inputs:
            with self.subTest(label):
                tmp = self.make_tree(phase34=True, previous=True)
                prep(tmp)
                before = self.previous_files(tmp)
                r = self.launch(tmp, args)
                data = f"{tmp}/data"
                if kind == "pass":
                    self.assert_passes(tmp, r, phase4=True)
                    continue
                expected = {
                    "geojson": pc1_merged(f"{data}/results/merged_peak.geojson"),
                    "summits": pc1_summits(f"{data}/ref/summitslist.csv"),
                    "pc2": pc2(f"{data}/ref"),
                }[kind]
                self.assert_stops(tmp, r, 1, expected, before)

    def test_ut_run_pipeline_022(self):  # trace: UT-run_pipeline-022
        tmp = self.make_tree(phase34=True, previous=True)
        for rel in ("results/merged_peak.csv", "ref/summitslist.csv", "ref/sota_updatelist_2026.xhtml"):
            self.remove(tmp, rel)
        self.put(tmp, "tiles/fetch_complete.txt", "5339\n")
        before = self.previous_files(tmp)
        r = self.launch(tmp, ["--phase", "4"])
        data = f"{tmp}/data"
        expected = (
            pc1_merged(f"{data}/results/merged_peak.csv")
            + pc1_summits(f"{data}/ref/summitslist.csv")
            + pc2(f"{data}/ref")
            + fc1(f"{data}/tiles/fetch_complete.txt", ["5340"], record_exists=True)
        )
        self.assert_stops(tmp, r, 1, expected, before)  # 1 回だけ止まり、merge_peaks を起動しない
        lines = self.log_lines(self.log_file(tmp))
        self.assertEqual(lines[-2], "結果の要約: 段を始める前に止まった")
        self.assert_log_end(lines, 1)

    def test_ut_run_pipeline_023(self):  # trace: UT-run_pipeline-023
        for args in ([], ["--phase", "2"], ["--phase", "3", "--n", "4"], ["--phase", "4"]):
            with self.subTest(f"a {args}"):
                tmp = self.make_tree(phase34=True, previous=True)
                self.set_stub(tmp, "merge_peaks.rcs", "0\n")
                r = self.launch(tmp, args)
                if args == ["--phase", "4"]:
                    self.assert_passes(tmp, r, phase4=True)  # merge_peaks を起動しない
                    self.assertNotIn("merge_peaks", [c.name for c in self.launcher_calls(tmp)])
                else:
                    self.assert_passes(tmp, r)  # 最初の起動口の記録が merge_peaks --config <パス> --check-land-peaks
        for rc in (1, 2):
            with self.subTest(f"b/c rc={rc}"):
                tmp = self.make_tree(previous=True)
                before = self.previous_files(tmp)
                self.set_stub(tmp, "merge_peaks.rcs", f"{rc}\n")
                r = self.launch(tmp, ["--phase", "2"])
                self.assertEqual(r.returncode, rc)
                self.assertEqual(len(self.launcher_calls(tmp)), 1)  # その後の起動口の記録が無い
                self.assert_nothing_removed(tmp, before)

    def test_ut_run_pipeline_029(self):  # trace: UT-run_pipeline-029
        tmp = self.make_tree()
        r = self.launch(tmp, ["--phase", "2"])
        calls = self.calls(tmp)
        self.assertEqual(calls[0].name, "resolve_config")
        self.assertEqual(calls[0].lock, "nofile")
        launcher = self.launcher_calls(tmp)
        self.assertGreaterEqual(len(launcher), 1, r.stderr)  # 起動口が起動されている（空の照らしにしない）
        for c in launcher:
            self.assertEqual((c.lock, c.fd8), ("locked", "fd8-closed"))
        lock_path = tmp / "data" / "findsummits.lock"
        self.assertTrue(lock_path.exists())
        with open(lock_path, "w") as f:
            fcntl.flock(f, fcntl.LOCK_EX | fcntl.LOCK_NB)  # 終わった後は待たずに掛けられる

    def assert_files(self, call, present, absent, tmp):
        """起動口の時点の .files に present がすべてあり、absent のどれも無いことを照らす。"""
        have = set(call.files)
        for rel in present:
            self.assertIn(rel, have, f"{call.name} の時点で残るはずのファイルが無い")
        for rel in absent:
            self.assertNotIn(rel, have, f"{call.name} の時点で消えるはずのファイルが残っている")

    def assert_records(self, tmp, expected):
        """起動口の記録の（名前、引数）を通し番号の順に照らす。"""
        got = [(c.name, c.args) for c in self.launcher_calls(tmp)]
        self.assertEqual(got, expected)

    def stage_expected(self, tmp, cfg, n, mesh=None):
        """フェーズ2 か N の段（n=3 が通常）の（名前、引数）の並び。"""
        listing = f"{tmp}/src/params/mesh_list_japan.txt"
        tail = ["--mesh", mesh] if mesh else []
        if n == 3:
            first = ("analyze_terrain", ["--config", cfg, "--mode", "normal", "--japan-mesh-list", listing, *tail])
            rest = [("merge_peaks", ["--config", cfg, *tail]), ("merge_zones", ["--config", cfg, *tail])]
        else:
            data = self.data_of[tmp]
            first = (
                "analyze_terrain",
                ["--config", cfg, "--mode", "wide", "--japan-mesh-list", listing, "--n", str(n)]
                + ["--unresolved", f"{data}/results/key_col_unresolved_peaks-{n - 1}.csv"],
            )
            rest = [("merge_peaks", ["--config", cfg]), ("merge_zones", ["--config", cfg])]
        return [first, *rest, ("check_cols", ["--config", cfg, "--n", str(n)])]

    def log_text(self, tmp):
        return self.log_lines(self.log_file(tmp))

    # --- 段の進行 ---

    def test_ut_run_pipeline_004(self):  # trace: UT-run_pipeline-004
        tmp = self.make_tree(previous=True)
        (tmp / "work" / "m.txt").write_bytes(b" 5339 \r\n\t5340\n")
        r = self.launch(tmp, ["--phase", "2", "--mesh", "m.txt"])
        self.assertEqual(r.returncode, 0, r.stderr)
        calls = {}
        for c in self.launcher_calls(tmp):
            calls.setdefault(c.name, []).append(c)
        self.assertEqual(calls["analyze_terrain"][0].args[-2:], ["--mesh", "m.txt"])
        for c in (calls["merge_peaks"][1], calls["merge_zones"][0]):
            self.assertEqual(c.args[-2:], ["--mesh", "m.txt"])
        for c in self.calls(tmp):
            self.assertEqual(c.cwd, f"{tmp}/work")

    def test_ut_run_pipeline_016(self):  # trace: UT-run_pipeline-016
        tmp = self.make_tree(previous=True)
        self.set_stub(tmp, "check_cols.rcs", "3\n3\n3\n3")
        script = f'ulimit -f 1; exec {tmp}/src/scripts/run_pipeline.sh'
        r = self.launch(tmp, [], argv=["bash", "-c", script])
        self.assertEqual(r.returncode, 1)
        log_path = self.log_file(tmp)
        g5 = (
            f"ERROR: ログファイルに書けなくなった: {log_path}: File too large\n"
            "対処: ディスクの空きとログファイルの権限を確かめてから起動し直す\n"
        )
        self.assertEqual(r.stderr.count("ログファイルに書けなくなった"), 1)
        self.assertEqual(r.stderr.count(g5), 1)
        last = log_path.read_bytes().rstrip(b"\n").split(b"\n")[-1]
        self.assertNotIn("終了: ".encode(), last)  # 途中まで書けたログでも、最後の行は L3 でない

    def test_ut_run_pipeline_024(self):  # trace: UT-run_pipeline-024
        phase2_gone = wide(4, 5, 6) + unresolved(3, 4, 5, 6) + MERGED_PEAK2 + SUMMIT4
        inputs = [
            ("a", ["--phase", "2"], None, 0, False),
            ("b", ["--phase", "2"], "3", 3, False),
            ("c", ["--phase", "2", "--mesh", "5339"], "3", 3, False),
            ("d", ["--phase", "2", "--mesh", "5339"], None, 0, False),
            ("e", ["--phase", "2", "--config", "@c.ini"], "3", 3, True),
        ]
        for label, args, rcs, rc, config in inputs:
            with self.subTest(label):
                tmp = self.make_tree(previous=True)
                if rcs:
                    self.set_stub(tmp, "check_cols.rcs", rcs)
                args = [a.replace("@", f"{tmp}/") for a in args]
                cfg = cfg_of(tmp, f"{tmp}/c.ini" if config else None)
                opt = f" --config {tmp}/c.ini" if config else ""
                mesh = "5339" if "--mesh" in args else None
                r = self.launch(tmp, args)
                self.assertEqual(r.returncode, rc, r.stderr)
                expected = [("merge_peaks", ["--config", cfg, "--check-land-peaks"])]
                self.assert_records(tmp, expected + self.stage_expected(tmp, cfg, 3, mesh))
                self.assert_files(self.launcher_calls(tmp)[1], NORMAL3, phase2_gone, tmp)
                data = f"{tmp}/data"
                if rc == 0:
                    pg2 = f"未確定のピークは無い。次に scripts/run_pipeline.sh --phase 4{opt} を起動する"
                    if mesh:
                        pg2 += "。--phase 4 には日本全土の取得完了が要る（範囲を絞った確認は通しの実行で行う）"
                    self.assertIn(pg2, r.stdout.decode().split("\n"))
                else:
                    action = f"次に scripts/run_pipeline.sh --phase 3 --n 4{opt} を起動する"
                    if mesh:
                        action += MESH_NOTE_3
                    self.assertEqual(r.stderr, pg1(f"{data}/results/key_col_unresolved_peaks-3.csv", action))
                if label == "a":
                    self.assertIn("前回の出力を 19 件消した", self.log_text(tmp))

    def test_ut_run_pipeline_025(self):  # trace: UT-run_pipeline-025
        for label, args, rcs, rc in (
            ("a", ["--phase", "3", "--n", "5"], None, 0),
            ("b", ["--phase", "3", "--n", "6"], "3", 3),
            ("c", ["--phase", "3", "--n", "4"], "3", 3),
        ):
            with self.subTest(label):
                n = int(args[-1])
                tmp = self.make_tree(previous=True)
                if rcs:
                    self.set_stub(tmp, "check_cols.rcs", rcs)
                cfg = cfg_of(tmp)
                r = self.launch(tmp, args)
                self.assertEqual(r.returncode, rc, r.stderr)
                expected = [("merge_peaks", ["--config", cfg, "--check-land-peaks"])]
                self.assert_records(tmp, expected + self.stage_expected(tmp, cfg, n))
                calls = self.launcher_calls(tmp)
                gone = wide(*range(n, 7)) + unresolved(*range(n, 7)) + SUMMIT4
                kept = MERGED_PEAK2 + wide(*range(4, n)) + unresolved(n - 1) + NORMAL3
                self.assert_files(calls[1], kept, gone, tmp)
                self.assertNotIn("results/merged_peak.geojson", calls[2].files)  # merge_peaks（2 回目）
                self.assertIn("results/merged_peak.csv", calls[2].files)
                data = f"{tmp}/data"
                if rc == 0:
                    self.assertIn("統合の前に " + f"{data}/results/merged_peak.geojson を消した", self.log_text(tmp))
                    pg2 = "未確定のピークは無い。次に scripts/run_pipeline.sh --phase 4 を起動する"
                    self.assertIn(pg2, r.stdout.decode().split("\n"))
                elif n == 6:
                    action = "次に scripts/run_pipeline.sh --phase 4 を起動する"
                    self.assertEqual(r.stderr, pg1(f"{data}/results/key_col_unresolved_peaks-6.csv", action))
                else:
                    action = "次に scripts/run_pipeline.sh --phase 3 --n 5 を起動する"
                    self.assertEqual(r.stderr, pg1(f"{data}/results/key_col_unresolved_peaks-4.csv", action))

    def test_ut_run_pipeline_026(self):  # trace: UT-run_pipeline-026
        for label, rcs, makes, mesh, ns in (
            ("a", "3\n3\n3\n3", (1, 2, 3, 4), None, (4, 5, 6)),
            ("b", "0", (1,), None, ()),
            ("c", "3\n0", (1, 2), None, (4,)),
            ("d", "3\n3\n3\n3", (1, 2, 3, 4), "5339", (4, 5, 6)),
        ):
            with self.subTest(label):
                tmp = self.make_tree(previous=True)
                self.set_stub(tmp, "check_cols.rcs", rcs)
                for k in makes:
                    self.set_stub(tmp, f"check_cols.make{k}", "".join(f"{rel}\n" for rel in LATER_OUTPUTS))
                for k in (2, 3, 4, 5):
                    self.set_stub(tmp, f"merge_peaks.make{k}", "".join(f"{rel}\n" for rel in MERGED_PEAK2))
                corner3 = ["results/csv/3-5339-NW.csv", "results/csv/3-5339-SE.meshset", "images/3-5339-NE_terrain.png"]
                for rel in corner3:
                    self.put(tmp, rel)  # 通常（N=3）の広域の形のファイルも置く（通しの段の始まりで消えない）
                r = self.launch(tmp, ["--mesh", mesh] if mesh else [])
                self.assertEqual(r.returncode, 0, r.stderr)
                cfg = cfg_of(tmp)
                expected = [("merge_peaks", ["--config", cfg, "--check-land-peaks"]), ("match_summits", refs_of(tmp))]
                expected += self.stage_expected(tmp, cfg, 3, mesh)
                for n in ns:
                    expected += self.stage_expected(tmp, cfg, n)
                expected += [("match_summits", ["--config", cfg]), ("generate_viewer", ["--config", cfg])]
                self.assert_records(tmp, expected)
                calls = self.launcher_calls(tmp)
                by = {}
                for c in calls:
                    by.setdefault(c.name, []).append(c)
                for c in calls:
                    self.assert_files(c, NORMAL3 + corner3, [], tmp)  # 通常の出力は通しの段の始まりで消えない
                phase2_start = wide(4, 5, 6) + unresolved(3, 4, 5, 6) + MERGED_PEAK2 + SUMMIT4
                self.assert_files(by["analyze_terrain"][0], NORMAL3, phase2_start, tmp)
                self.assertIsNotNone(by["check_cols"][0].made)
                for j, n in enumerate(ns):
                    a = by["analyze_terrain"][j + 1]
                    gone = wide(*range(n, 7)) + unresolved(*range(n, 7)) + SUMMIT4
                    kept = wide(*range(4, n)) + unresolved(*range(3, n)) + MERGED_PEAK2
                    self.assert_files(a, kept, gone, tmp)  # フェーズ3 の段の始まりは merged_peak を消さない
                if label in ("a", "d"):
                    for k in range(len(ns) + 1):
                        for rel in LATER_OUTPUTS:
                            self.assertIn(rel, by["check_cols"][k].made)
                    self.assertNotIn("results/merged_peak.csv", by["merge_peaks"][1].files)  # フェーズ2 の統合
                    self.assertNotIn("results/merged_peak.geojson", by["merge_peaks"][1].files)
                    for j in range(len(ns)):
                        mp = by["merge_peaks"][j + 2]  # N の統合: csv はあり geojson は統合の直前に消える
                        self.assertIn("results/merged_peak.csv", mp.files)
                        self.assertNotIn("results/merged_peak.geojson", mp.files)
                    ms = by["match_summits"][1]
                    self.assert_files(ms, wide(4, 5, 6) + unresolved(3, 4, 5, 6) + MERGED_PEAK2, SUMMIT4, tmp)
                else:
                    ms = by["match_summits"][1]
                    self.assert_files(ms, [r for r in LATER_OUTPUTS if r not in SUMMIT4], SUMMIT4, tmp)

    def test_ut_run_pipeline_027(self):  # trace: UT-run_pipeline-027
        for label, rcs, vrc, drop6, rc in (  # match_summits の 1 回目は点検、2 回目が突合
            ("a", "0\n0", None, False, 0),
            ("b", "0\n4", None, True, 4),
            ("c", "0\n4", None, False, 4),
            ("d", "0\n1", None, False, 1),
            ("e", "0\n0", "2", False, 2),
        ):
            with self.subTest(label):
                tmp = self.make_tree(previous=True)
                self.set_stub(tmp, "match_summits.rcs", rcs)
                if vrc:
                    self.set_stub(tmp, "generate_viewer.rcs", vrc)
                if drop6:
                    self.remove(tmp, "results/key_col_unresolved_peaks-6.csv")
                r = self.launch(tmp, ["--phase", "4"])
                self.assertEqual(r.returncode, rc, r.stderr)
                calls = self.launcher_calls(tmp)
                self.assertEqual((calls[0].name, calls[0].args), ("match_summits", refs_of(tmp)))
                self.assertEqual((calls[1].name, calls[1].args), ("match_summits", ["--config", cfg_of(tmp)]))
                self.assert_files(calls[1], MERGED_PEAK2, SUMMIT4, tmp)
                viewer = [c for c in calls if c.name == "generate_viewer"]
                self.assertEqual(len(viewer), 1 if label in ("a", "e") else 0)
                path = f"{tmp}/data/results/key_col_unresolved_peaks-6.csv"
                if label == "c":
                    self.assertEqual(r.stderr, pg3(path))
                else:
                    self.assertNotIn("N=6 でも未確定のピークが残っている", r.stderr)
                if label == "e":
                    lines = self.log_text(tmp)
                    result = "突合の終了コード 0、ビューア生成の終了コード 2"
                    self.assertEqual(lines[-3], f"段の終わり: フェーズ4（{result}）")
                    self.assertEqual(lines[-2], f"結果の要約: 最後に終えた段: フェーズ4（{result}）")
                    self.assertRegex(lines[-1], f"^終了: 終了コード 2、終了時刻 {TS_RE}、所要時間 \\d+\\.\\d{{3}} 秒$")

    def test_ut_run_pipeline_028(self):  # trace: UT-run_pipeline-028
        inputs = [
            ("a", {"analyze_terrain.rcs": "1"}, 1, "analyze_terrain"),
            ("b", {"merge_peaks.rcs": "0\n2"}, 2, "merge_peaks"),
            ("c", {"check_cols.rcs": "1"}, 1, "check_cols"),
            ("d", {"check_cols.rcs": "4"}, 4, "check_cols"),
            ("e", {"analyze_terrain.rcs": "137"}, 137, "analyze_terrain"),
            ("f", {"merge_zones.rcs": "1"}, 1, "merge_zones"),
            ("g", {"check_cols.rcs": "3", "analyze_terrain.rcs": "0\n1"}, 1, "analyze_terrain"),
        ]
        for label, stubs, rc, last in inputs:
            with self.subTest(label):
                tmp = self.make_tree(previous=True)
                for name, content in stubs.items():
                    self.set_stub(tmp, name, content)
                r = self.launch(tmp, [])
                self.assertEqual(r.returncode, rc)
                names = [c.name for c in self.launcher_calls(tmp)]
                self.assertEqual(names[-1], last)
                self.assertEqual(self.launcher_calls(tmp)[1].args, refs_of(tmp))
                stage2 = ["merge_peaks", "match_summits", "analyze_terrain", "merge_peaks", "merge_zones", "check_cols"]
                upto = {
                    "a": 3,
                    "b": 4,
                    "c": 6,
                    "d": 6,
                    "e": 3,
                    "f": 5,
                    "g": 6,
                }[label]
                expected = stage2[:upto]
                if label == "g":
                    expected = [*stage2, "analyze_terrain"]
                self.assertEqual(names, expected)
                lines = self.log_text(tmp)
                if label == "g":
                    pl9 = "結果の要約: フェーズ3 の N=4 の途中で止まった。"
                    pl9 += "最後に終えた段: フェーズ2（充足判定の終了コード 3）"
                else:
                    pl9 = "結果の要約: フェーズ2 の途中で止まった。最後に終えた段: なし"
                self.assertEqual(lines[-2], pl9)
                self.assertRegex(lines[-1], f"^終了: 終了コード {rc}、終了時刻 {TS_RE}、所要時間 \\d+\\.\\d{{3}} 秒$")

    def test_ut_run_pipeline_030(self):  # trace: UT-run_pipeline-030
        tmp = self.make_tree(previous=True)
        self.set_stub(tmp, "check_cols.rcs", "3\n0")
        self.set_stub(tmp, "analyze_terrain.say", "stub-say\n")
        r = self.launch(tmp, [])
        self.assertEqual(r.returncode, 0, r.stderr)
        cfg = cfg_of(tmp)
        listing = f"{tmp}/src/params/mesh_list_japan.txt"
        data = f"{tmp}/data"

        def child(name, *args):
            joined = " ".join(["--config", cfg, *args])
            return [f"起動: {name} {joined}", f"起動口の終了: {name} 終了コード " + "{rc}"]

        def run(name, rc, *args):
            a, b = child(name, *args)
            return [a, b.format(rc=rc)]

        expected = run("merge_peaks", 0, "--check-land-peaks")
        expected += run("match_summits", 0, "--check-refs")
        expected += ["段の始まり: フェーズ2", "前回の出力を 19 件消した"]
        expected += run("analyze_terrain", 0, "--mode", "normal", "--japan-mesh-list", listing)
        expected += run("merge_peaks", 0) + run("merge_zones", 0) + run("check_cols", 3, "--n", "3")
        expected += ["段の終わり: フェーズ2（充足判定の終了コード 3）"]
        expected += ["段の始まり: フェーズ3 の N=4", "前回の出力を 0 件消した"]
        unresolved3 = f"{data}/results/key_col_unresolved_peaks-3.csv"
        wide_args = ("--mode", "wide", "--japan-mesh-list", listing, "--n", "4", "--unresolved", unresolved3)
        expected += run("analyze_terrain", 0, *wide_args)
        expected += run("merge_peaks", 0) + run("merge_zones", 0) + run("check_cols", 0, "--n", "4")
        expected += ["段の終わり: フェーズ3 の N=4（充足判定の終了コード 0）"]
        expected += ["段の始まり: フェーズ4", "前回の出力を 0 件消した"]
        expected += run("match_summits", 0) + run("generate_viewer", 0)
        result = "突合の終了コード 0、ビューア生成の終了コード 0"
        expected += [f"段の終わり: フェーズ4（{result}）", f"結果の要約: 最後に終えた段: フェーズ4（{result}）"]
        lines = self.log_text(tmp)
        start = lines.index(expected[0])
        self.assertEqual(lines[start:-1], expected)
        self.assertRegex(lines[-1], f"^終了: 終了コード 0、終了時刻 {TS_RE}、所要時間 \\d+\\.\\d{{3}} 秒$")
        self.assertNotIn("stub-say", "\n".join(lines))
        self.assertEqual(r.stdout.decode().count("stub-say\n"), 2)
        self.assertEqual(r.stderr.count("stub-say\n"), 2)

    def _wait_started(self, tmp, proc):
        started = tmp / "stub" / "analyze_terrain.started"
        deadline = time.monotonic() + STATE_LIMIT
        while not started.exists():
            if proc.poll() is not None or time.monotonic() > deadline:
                self.stop_child(proc, "スタブが起動の印を作らなかった")
            time.sleep(0.05)
        return int(started.read_text())

    def test_ut_run_pipeline_031(self):  # trace: UT-run_pipeline-031
        for label in ("a", "b"):
            with self.subTest(label):
                tmp = self.make_tree(previous=True)
                self.set_stub(tmp, "analyze_terrain.wait", "")
                proc, deadline = self.spawn(tmp, ["--phase", "2"], new_session=True)
                stub_pid = self._wait_started(tmp, proc)
                if label == "a":
                    os.kill(proc.pid, signal.SIGTERM)
                    time.sleep(1)
                    self.assertIsNone(proc.poll(), "run_pipeline が起動口の終わりを待たずに止まった")
                    stat = Path(f"/proc/{stub_pid}/stat").read_text()
                    fields = stat[stat.rindex(")") + 2 :].split()
                    self.assertNotEqual(fields[0], "Z")
                    self.assertEqual(int(fields[1]), proc.pid)
                    (tmp / "stub" / "release").write_text("")
                else:
                    os.killpg(proc.pid, signal.SIGINT)
                r = self.collect(proc, deadline)
                code, how = (143, "SIGTERM") if label == "a" else (130, "SIGINT")
                self.assertEqual(r.returncode, code)
                lines = self.log_text(tmp)
                self.assertEqual(lines[-2], "結果の要約: フェーズ2 の途中で止まった。最後に終えた段: なし")
                pattern = f"^終了: 終了コード {code}（{how} を受けて止まった）、終了時刻 {TS_RE}、"
                pattern += "所要時間 \\d+\\.\\d{3} 秒$"
                self.assertRegex(lines[-1], pattern)

    def test_ut_run_pipeline_032(self):  # trace: UT-run_pipeline-032
        tmp = self.make_tree(previous=True)
        (tmp / "bin").mkdir()
        os.symlink(tmp / "src" / "scripts" / "run_pipeline.sh", tmp / "bin" / "rp")
        r = self.launch(tmp, argv=[str(tmp / "bin" / "rp"), "--phase", "2"])
        self.assertEqual(r.returncode, 0, r.stderr)
        calls = self.launcher_calls(tmp)
        self.assertGreaterEqual(len(calls), 2)
        analyze = [c for c in calls if c.name == "analyze_terrain"][0]
        index = analyze.args.index("--japan-mesh-list")
        self.assertEqual(analyze.args[index + 1], f"{tmp}/src/params/mesh_list_japan.txt")

    def test_ut_run_pipeline_033(self):  # trace: UT-run_pipeline-033
        phase2_gone = wide(4, 5, 6) + unresolved(3, 4, 5, 6) + MERGED_PEAK2 + SUMMIT4
        for label, args, rcs in (("a", ["--phase", "2"], None), ("b", [], "0")):
            with self.subTest(label):
                tmp = self.make_tree(previous=True)
                data = tmp / "d a[t]a*"
                shutil.move(tmp / "data", data)
                self.data_of[tmp] = data
                self.set_stub(tmp, "resolve_config.out", f"data_dir={data}\nlog_dir={tmp}/logs\n")
                for decoy in ("d", "a[t]a"):
                    (tmp / decoy).mkdir()
                    (tmp / decoy / "x").write_text("")
                if rcs:
                    self.set_stub(tmp, "check_cols.rcs", rcs)
                r = self.launch(tmp, args)
                self.assertEqual(r.returncode, 0, r.stderr)
                if label == "a":
                    self.assert_files(self.launcher_calls(tmp)[1], NORMAL3, phase2_gone, tmp)
                else:
                    self.assertNotIn("山岳データ登録変更リストが無い", r.stderr)
                    self.assert_passes(tmp, r)
                for decoy in ("d", "a[t]a"):
                    self.assertTrue((tmp / decoy / "x").exists())

    def test_ut_run_pipeline_036(self):  # trace: UT-run_pipeline-036
        tmp = self.make_tree(phase34=True, previous=True)
        xlsx = self.data(tmp) / "results" / "merged_summit.xlsx"
        xlsx.unlink()
        xlsx.mkdir()
        (xlsx / "x").write_text("")
        r = self.launch(tmp, ["--phase", "4"])
        self.assertEqual(r.returncode, 1)
        self.assertEqual(r.stderr, co1(str(xlsx), "Is a directory"))
        self.assert_records(tmp, [("match_summits", refs_of(tmp))])  # --check-refs の無い match_summits は起動しない
        lines = self.log_text(tmp)
        self.assertEqual(lines[-2], "結果の要約: フェーズ4 の途中で止まった。最後に終えた段: なし")
        self.assertRegex(lines[-1], f"^終了: 終了コード 1、終了時刻 {TS_RE}、所要時間 \\d+\\.\\d{{3}} 秒$")
        self.assertTrue((xlsx / "x").exists())

    def test_ut_run_pipeline_038(self):  # trace: UT-run_pipeline-038
        def mark(tmp):
            """前回の出力の 1 つずつに中身を書き、(相対パス → バイト列) を返す。"""
            for rel in PREVIOUS_FILES:
                self.put(tmp, rel, f"old-{rel}")
            return contents(tmp)

        def contents(tmp):
            return {rel: (self.data(tmp) / rel).read_bytes() for rel in self.previous_files(tmp)}

        land = ("merge_peaks", ["--check-land-peaks"])
        with self.subTest("a"):
            tmp = self.make_tree(previous=True)
            before = self.previous_files(tmp)
            r = self.launch(tmp, [])
            self.assertEqual(r.returncode, 0, r.stderr)
            calls = self.launcher_calls(tmp)
            self.assertEqual((calls[0].name, calls[0].args), (land[0], ["--config", cfg_of(tmp), *land[1]]))
            self.assertEqual((calls[1].name, calls[1].args), ("match_summits", refs_of(tmp)))
            self.assert_files(calls[1], sorted(before), [], tmp)
        with self.subTest("b"):
            tmp = self.make_tree(phase34=True, previous=True)
            r = self.launch(tmp, ["--phase", "4"])
            self.assertEqual(r.returncode, 0, r.stderr)
            calls = self.launcher_calls(tmp)
            self.assertEqual((calls[0].name, calls[0].args), ("match_summits", refs_of(tmp)))
            self.assert_files(calls[0], SUMMIT4, [], tmp)
            self.assertEqual((calls[1].name, calls[1].args), ("match_summits", ["--config", cfg_of(tmp)]))
            self.assert_files(calls[1], [], SUMMIT4, tmp)
        for args in (["--phase", "2"], ["--phase", "3", "--n", "4"]):
            with self.subTest(f"c {args}"):
                tmp = self.make_tree(phase34=True, previous=True)
                r = self.launch(tmp, args)
                self.assertEqual(r.returncode, 0, r.stderr)
                calls = self.launcher_calls(tmp)
                self.assertGreaterEqual(len(calls), 1)
                self.assertEqual([c.name for c in calls if "--check-refs" in c.args], [])
        for label, args in (("d", []), ("e", ["--phase", "4"])):
            for rc in (1, 2):
                with self.subTest(f"{label} rc={rc}"):
                    tmp = self.make_tree(phase34=label == "e", previous=True)
                    before = mark(tmp)
                    self.set_stub(tmp, "match_summits.rcs", f"{rc}\n")
                    r = self.launch(tmp, args)
                    self.assertEqual(r.returncode, rc, r.stderr)
                    expected = [("match_summits", refs_of(tmp))]
                    if label == "d":
                        expected.insert(0, (land[0], ["--config", cfg_of(tmp), *land[1]]))
                    self.assert_records(tmp, expected)
                    self.assertEqual(contents(tmp), before)
                    self.assertEqual(self.log_text(tmp)[-2], "結果の要約: 段を始める前に止まった")
        with self.subTest("f"):
            tmp = self.make_tree(previous=True)
            self.set_stub(tmp, "merge_peaks.rcs", "1\n")
            r = self.launch(tmp, [])
            self.assertEqual(r.returncode, 1, r.stderr)
            self.assert_records(tmp, [(land[0], ["--config", cfg_of(tmp), *land[1]])])
        with self.subTest("g"):
            tmp = self.make_tree(previous=True)
            cfg = f"{tmp}/work/a b.ini"
            r = self.launch(tmp, ["--config", "a b.ini"])
            self.assertEqual(r.returncode, 0, r.stderr)
            calls = self.launcher_calls(tmp)
            self.assertEqual((calls[0].name, calls[0].args), (land[0], ["--config", cfg, *land[1]]))
            self.assertEqual((calls[1].name, calls[1].args), ("match_summits", ["--config", cfg, "--check-refs"]))


if __name__ == "__main__":
    unittest.main()
