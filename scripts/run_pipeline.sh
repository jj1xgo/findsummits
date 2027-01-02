#!/usr/bin/env bash
# trace: LLD-run_pipeline
set -euo pipefail
set +o posix +o noglob
shopt -u failglob nullglob nocasematch nocaseglob extglob
trap '' PIPE XFSZ

# 定数（LLD 5.1.2）
readonly EXIT_OK=0
readonly EXIT_ERROR=1
readonly EXIT_USAGE=2
readonly EXIT_UNRESOLVED=3
readonly EXIT_DEFECT=4
readonly LOCK_NAME=findsummits.lock
readonly FETCH_RECORD_NAME=fetch_complete.txt
SOURCE_ROOT=$(dirname "$(dirname "$(readlink -f -- "${BASH_SOURCE[0]}")")")
readonly SOURCE_ROOT
readonly DEFAULT_CONFIG_PATH="$SOURCE_ROOT/params/config.ini"
readonly JAPAN_MESH_LIST="$SOURCE_ROOT/params/mesh_list_japan.txt"
readonly PYTHON="$SOURCE_ROOT/venv/bin/python3"
readonly SCRIPTS_DIR="$SOURCE_ROOT/scripts"
readonly ANALYZE_TERRAIN="$SOURCE_ROOT/build/analyze_terrain"
START_STAMP=$(date +%Y%m%dT%H%M%S)
readonly START_STAMP
read -r START_UP _ </proc/uptime
readonly START_UP

# グローバル変数（LLD 5.1.2）
CONFIG_PATH=''
CONFIG_GIVEN=0
CONFIG_OPT=''
PHASE=''
STAGE_N=''
MESH_GIVEN=0
MESH_VALUE=''
declare -a MESH_ARG_CODES=()
declare -a JAPAN_CODES=()
declare -a EXCLUDED_CODES=()
declare -a REQUIRED_CODES=()
declare -a PRECOND_WHAT=()
declare -a PRECOND_ACTION=()
FETCH_RECORD_PATH=''
CHILD_RC=0
SATISFY_RC=0
PROBE=''
PROBE_OUT=''
DATA_DIR=''
LOG_DIR=''
LOG_PATH=''
LOG_OPEN=0
LOG_BROKEN=0
SIGNUM=''
CURRENT_STAGE=''
LAST_STAGE=''
LAST_RESULT=''
QUOTED=''
REASON=''

# --- 出力 ---

# 失敗したコマンドの標準エラー出力の最後の行の、最後の「: 」より後を REASON に入れる（LLD 1.2 の bash の規約の 6）。
_reason() {
  REASON=${1##*$'\n'}
  REASON=${REASON##*: }
}

# 文字列を LF で行に分け、標準出力（out）か標準エラー出力（err）へ出し、ログファイルが開いていれば書く。
# 標準エラー出力への書き込みの失敗は、いつも無視する（その後は必ず決まりの終了コードで止まるため）。
# 標準出力への書き込みの失敗は、2 つ目が 1 のときだけ無視する（0 なら set -e で終了コード 1 で止まる）。
_emit() {
  local stream=$1 ignore=$2 text=$3
  if [[ $stream == err ]]; then
    printf '%s\n' "$text" >&2 || true
  elif [[ $ignore == 1 ]]; then
    printf '%s\n' "$text" || true
  else
    printf '%s\n' "$text"
  fi
  if ((LOG_OPEN == 1 && LOG_BROKEN == 0)); then
    local stamp line buf='' err
    stamp=$(date +%Y-%m-%dT%H:%M:%S%:z)
    while IFS= read -r line; do
      buf+="$stamp $line"$'\n'
    done <<<"$text"
    if ! err=$( { LC_ALL=C; printf '%s' "$buf" >&8; } 2>&1); then
      LOG_BROKEN=1
      _reason "$err"
      log_error "ログファイルに書けなくなった: $LOG_PATH: $REASON" 'ディスクの空きとログファイルの権限を確かめてから起動し直す'
      exit "$EXIT_ERROR"
    fi
  fi
}

log_info() {
  _emit out 0 "$1"
}

log_warning() {
  _emit err 0 "WARNING: $1"$'\n'"対処: $2"
}

log_error() {
  _emit err 0 "ERROR: $1"$'\n'"対処: $2"
}

# 引用した文字列を QUOTED に入れる（LLD 2.2 の引用の決まり）。
_quote() {
  local s=$1
  if [[ -n $s && $s != *[!ABCDEFGHIJKLMNOPQRSTUVWXYZabcdefghijklmnopqrstuvwxyz0123456789_@%+=:,./-]* ]]; then
    QUOTED=$s
  else
    QUOTED="'${s//\'/\'\"\'\"\'}'"
  fi
}

_usage() {
  cat <<'EOF'
使い方: scripts/run_pipeline.sh [--config <パス>] [--phase 2|3|4] [--n 4|5|6] [--mesh <値>]
       scripts/run_pipeline.sh --help

解析パイプライン（フェーズ2〜4）を動かす。--phase を省くと、フェーズ2 から 4 までを通しで行う。

  --config <パス>  設定ファイル（省くとソースツリーの params/config.ini）
  --phase 2|3|4    1 つの段だけを行う（2: 通常の解析・統合・充足判定、3: --n の広域解析・統合・充足判定、4: 突合とビューアの生成）
  --n 4|5|6        --phase 3 の広域解析の N（--phase 3 のときだけ、必ず付ける）
  --mesh <値>      4 桁のメッシュコードか、メッシュコードを 1 行 1 件で書いたファイルのパス（通しと --phase 2 だけ）
  --help           この使い方を出して終わる
EOF
}

# --- 起動と準備 ---

_MESH_ACTION='--mesh に、4 桁のメッシュコードか、メッシュコードを 1 行 1 件で書いたファイルのパスを渡す'
_MESH_READ_ACTION='ファイルの読み取りの権限と、UTF-8 で保存されていることを確かめる'
_MESH_LINE_ACTION='1 行に 4 桁のメッシュコードを 1 つずつ書く。空行と # で始まる行は読まない'

# 前後の空白・タブ・CR を除いた文字列を TRIMMED に入れる。
_trim() {
  local s=$1 ws=$' \t\r'
  while [[ $s == [$ws]* ]]; do
    s=${s#?}
  done
  while [[ $s == *[$ws] ]]; do
    s=${s%?}
  done
  TRIMMED=$s
}

# メッシュのファイルの誤りを出して止まる。mode は arg（A2〜A4、終了コード 2）か list（R1〜R3、終了コード 1）。
# kind は missing・unreadable・line。unreadable は $4 が理由、line は $4 が行番号で $5 が行の中身。$6 は list の案内。
_mesh_stop() {
  local mode=$1 kind=$2 path=$3 guide=$6
  if [[ $mode == arg ]]; then
    case $kind in
      missing) log_error "--mesh のファイルが無い: $path" "$_MESH_ACTION" ;;
      unreadable) log_error "--mesh のファイルを読めない: $path: $4" "$_MESH_READ_ACTION" ;;
      line) log_error "--mesh のファイルの $4 行目が 4 桁の数字でない: $path: $5" "$_MESH_LINE_ACTION" ;;
    esac
    exit "$EXIT_USAGE"
  fi
  if [[ -z $guide ]]; then
    guide="ファイル $path があり、読み取れることを確かめる"
  fi
  case $kind in
    missing) log_error "メッシュコードのリストが無い: $path" "$guide" ;;
    unreadable) log_error "メッシュコードのリストを読めない: $path: $4" "$guide" ;;
    line) log_error "メッシュコードのリストの $4 行目が 4 桁の数字でない: $path: $5" "$guide" ;;
  esac
  exit "$EXIT_ERROR"
}

# メッシュのファイルを読み、コードを名前 $3 の配列に入れる（LLD 5.1.3 の _read_mesh_file）。
# $1 パス、$2 は arg か list、$4 は list のときの案内（空なら既定の対処）。
# 表示するパスは字の上で . と .. を畳んだもの。list は畳む前のパスで開く（link/.. の先を物理的にたどるため）。
_read_mesh_file() {
  local mode=$2 guide=${4:-} rc=0 out err reason shown path
  shown=$(realpath -s -m -- "$1")
  if [[ $mode == arg ]]; then
    path=$shown
  else
    path=$1
  fi
  out=$(LC_ALL=C stat -L -c %F -- "$path" 2>&1) || rc=$?
  if ((rc != 0)); then
    _reason "$out"
    if [[ $REASON == 'No such file or directory' || $REASON == 'Not a directory' ]]; then
      _mesh_stop "$mode" missing "$shown" '' '' "$guide"
    fi
    _mesh_stop "$mode" unreadable "$shown" "$REASON" '' "$guide"
  fi
  if [[ $out == directory ]]; then
    reason='Is a directory'
  elif [[ $out != 'regular file' && $out != 'regular empty file' ]]; then
    reason='通常のファイルでない'
  elif ! err=$( { LC_ALL=C; : <"$path"; } 2>&1); then
    _reason "$err"
    reason=$REASON
  elif ! LC_ALL=C iconv -f UTF-8 -t UTF-32LE <"$path" >/dev/null 2>&1; then
    reason='UTF-8 として読めない'
  else
    reason=''
  fi
  if [[ -n $reason ]]; then
    _mesh_stop "$mode" unreadable "$shown" "$reason" '' "$guide"
  fi

  # 誤りの行を探す（4 桁の数字・空行・# の行・行頭の BOM だけが正しい）
  local re=$'(\xef\xbb\xbf)?[ \t\r]*(#.*|[0123456789]{4}[ \t\r]*)?'
  local bad='' bad_no=0 bad_line='' item n
  rc=0
  out=$(LC_ALL=C grep -n -a -x -v -E -m 1 "$re" -- "$path" 2>&1 | tr -d '\000') || rc=$?
  if ((rc >= 2)); then
    _reason "$out"
    _mesh_stop "$mode" unreadable "$shown" "$REASON" '' "$guide"
  elif ((rc == 0)); then
    bad_no=${out%%:*}
    bad_line=${out#*:}
    bad=1
  fi
  # 2 行目以降の頭の BOM（BOM を除くのはファイルの先頭の 1 つだけ）
  rc=0
  out=$(LC_ALL=C grep -n -a -m 2 $'^\xef\xbb\xbf' -- "$path" 2>&1 | tr -d '\000') || rc=$?
  if ((rc >= 2)); then
    _reason "$out"
    _mesh_stop "$mode" unreadable "$shown" "$REASON" '' "$guide"
  elif ((rc == 0)); then
    while IFS= read -r item; do
      n=${item%%:*}
      if ((n >= 2)); then
        if [[ -z $bad ]] || ((n < bad_no)); then
          bad=1
          bad_no=$n
          bad_line=${item#*:}
        fi
        break
      fi
    done <<<"$out"
  fi
  if [[ -n $bad ]]; then
    if ((bad_no == 1)); then
      bad_line=${bad_line#$'\xef\xbb\xbf'}
    fi
    _trim "$bad_line"
    _mesh_stop "$mode" line "$shown" "$bad_no" "$TRIMMED" "$guide"
  fi

  # コードを読む（最後の行が LF で終わらなくても落とさない）
  local line first=1
  while IFS= read -r line || [[ -n $line ]]; do
    if ((first)); then
      line=${line#$'\xef\xbb\xbf'}
      first=0
    fi
    _trim "$line"
    line=$TRIMMED
    if [[ -z $line || $line == '#'* ]]; then
      continue
    fi
    printf -v "$3[10#$line]" %s "$line"
  done <"$path"
}

# メッシュコードのリストを読む（R1〜R3 は終了コード 1）。$1 パス、$2 案内（空なら既定）、$3 配列の名前。
read_mesh_list_file() {
  _read_mesh_file "$1" list "$3" "$2"
}

# --mesh の値（4 桁のコードかファイルのパス）を MESH_ARG_CODES に読む。
read_mesh_arg() {
  local value=$1 path
  if [[ -z $value ]]; then
    log_error '--mesh の値が空' "$_MESH_ACTION"
    exit "$EXIT_USAGE"
  fi
  if [[ ${#value} -eq 4 && $value != *[!0123456789]* ]]; then
    MESH_ARG_CODES[10#$value]=$value
    return
  fi
  _read_mesh_file "$value" arg MESH_ARG_CODES
  if ((${#MESH_ARG_CODES[@]} == 0)); then
    path=$(realpath -s -m -- "$value")
    log_error "--mesh のファイルにメッシュコードが 1 つも無い: $path" "$_MESH_LINE_ACTION"
    exit "$EXIT_USAGE"
  fi
}

# 引数を読む。誤りはその場で終了コード 2 で止まる。
parse_args() {
  local seen=' ' config_value='' arg name value
  while (($# > 0)); do
    arg=$1
    shift
    case $arg in
      --help)
        _usage
        exit "$EXIT_OK"
        ;;
      --config | --phase | --n | --mesh | --config=* | --phase=* | --n=* | --mesh=*)
        name=${arg%%=*}
        if [[ $seen == *" $name "* ]]; then
          log_error "$name を 2 回渡した" "$name は 1 回だけ渡す"
          exit "$EXIT_USAGE"
        fi
        seen+="$name "
        if [[ $arg == *=* ]]; then
          value=${arg#*=}
        elif (($# > 0)); then
          value=$1
          shift
        else
          log_error "$name の値が無い" "$name の後に値を書く（scripts/run_pipeline.sh --help で使い方を出す）"
          exit "$EXIT_USAGE"
        fi
        case $name in
          --config) config_value=$value ;;
          --phase) PHASE=$value ;;
          --n) STAGE_N=$value ;;
          --mesh)
            MESH_GIVEN=1
            MESH_VALUE=$value
            ;;
        esac
        ;;
      *)
        _quote "$arg"
        log_error "run_pipeline の知らない引数: $QUOTED" '使える引数は --config・--phase・--n・--mesh・--help（scripts/run_pipeline.sh --help で使い方を出す）'
        exit "$EXIT_USAGE"
        ;;
    esac
  done

  local bad_action='--config は空でないパス、--phase は 2・3・4 のどれか、--n は 4・5・6 のどれかを渡す'
  if [[ $seen == *' --config '* && -z $config_value ]]; then
    _quote "$config_value"
    log_error "--config の値が違う: $QUOTED" "$bad_action"
    exit "$EXIT_USAGE"
  fi
  if [[ $seen == *' --phase '* && $PHASE != 2 && $PHASE != 3 && $PHASE != 4 ]]; then
    _quote "$PHASE"
    log_error "--phase の値が違う: $QUOTED" "$bad_action"
    exit "$EXIT_USAGE"
  fi
  if [[ $seen == *' --n '* && $STAGE_N != 4 && $STAGE_N != 5 && $STAGE_N != 6 ]]; then
    _quote "$STAGE_N"
    log_error "--n の値が違う: $QUOTED" "$bad_action"
    exit "$EXIT_USAGE"
  fi
  if [[ $PHASE == 3 && -z $STAGE_N ]]; then
    log_error '--phase 3 に --n が無い' '--phase 3 には --n 4・5・6 のどれかを付ける'
    exit "$EXIT_USAGE"
  fi
  if [[ -n $STAGE_N && $PHASE != 3 ]]; then
    log_error '--n は --phase 3 のときだけ使える' '--n を外すか、--phase 3 にする'
    exit "$EXIT_USAGE"
  fi
  if ((MESH_GIVEN)) && [[ $PHASE == 3 || $PHASE == 4 ]]; then
    log_error "--mesh は --phase $PHASE と一緒に使えない" '--mesh は通しの実行か --phase 2 で使う（--phase 3・4 は日本全土を対象にする）'
    exit "$EXIT_USAGE"
  fi

  if [[ $seen == *' --config '* ]]; then
    CONFIG_GIVEN=1
    if [[ $config_value == /* ]]; then
      CONFIG_PATH=$config_value
    else
      CONFIG_PATH="$PWD/$config_value"
    fi
  else
    CONFIG_PATH=$DEFAULT_CONFIG_PATH
  fi
  if ((CONFIG_GIVEN)); then
    _quote "$CONFIG_PATH"
    CONFIG_OPT=" --config $QUOTED"
  fi

  if ((MESH_GIVEN)); then
    read_mesh_arg "$MESH_VALUE"
  fi
}

# 設定解決を起動して DATA_DIR・LOG_DIR を受け取る。0 以外はメッセージを足さずにその値で止まる。
resolve_paths() {
  local rc=0 out body first second
  out=$(
    trap - PIPE
    "$PYTHON" "$SCRIPTS_DIR/resolve_config.py" --config "$CONFIG_PATH" | LC_ALL=C tr '\000' '\r' && printf '.'
  ) || rc=$?
  if ((rc != 0)); then
    exit "$rc"
  fi
  out=${out%.}
  local ok=1 data='' logs='' name val line
  if [[ $out != *$'\n' ]]; then
    ok=0
  else
    body=${out%$'\n'}
    first=${body%%$'\n'*}
    second=${body#*$'\n'}
    if [[ $body != *$'\n'* || $second == *$'\n'* ]]; then
      ok=0
    else
      for line in "$first" "$second"; do
        if [[ $line != *=* ]]; then
          ok=0
          continue
        fi
        name=${line%%=*}
        val=${line#*=}
        if [[ -z $val || $val != /* || $val == *$'\r'* ]]; then
          ok=0
        fi
        case $name in
          data_dir)
            if [[ -z $data ]]; then data=$val; else ok=0; fi
            ;;
          log_dir)
            if [[ -z $logs ]]; then logs=$val; else ok=0; fi
            ;;
          *) ok=0 ;;
        esac
      done
    fi
  fi
  if ((ok == 0)) || [[ -z $data || -z $logs ]]; then
    _quote "$out"
    log_error "設定解決の出力が 2 行の形でない: $QUOTED" 'プログラムの欠陥として起票して調べる（resolve_config が終了コード 0 で、data_dir= と log_dir= の 2 行のほかの形を出した）'
    exit "$EXIT_ERROR"
  fi
  DATA_DIR=$data
  LOG_DIR=$logs
}

# ロックファイルに排他ロックを掛ける。記述子 9 は閉じない（内部の起動口に引き継ぎ、すべてが終わるまでロックを持つ）。
acquire_lock() {
  local lock_path="$DATA_DIR/$LOCK_NAME" err rc=0
  local g2_action='設定ファイルの data_dir と、そのディレクトリの書き込みの権限を確かめる'
  if ! err=$( { LC_ALL=C; : <>"$lock_path"; } 2>&1); then
    _reason "$err"
    log_error "ロックファイルを開けないか、ロックを掛けられない: $lock_path: $REASON" "$g2_action"
    exit "$EXIT_ERROR"
  fi
  if ! { exec 9<>"$lock_path"; } 2>/dev/null; then
    err=$( { LC_ALL=C; : <>"$lock_path"; } 2>&1) || true
    _reason "$err"
    log_error "ロックファイルを開けないか、ロックを掛けられない: $lock_path: $REASON" "$g2_action"
    exit "$EXIT_ERROR"
  fi
  err=$(LC_ALL=C flock -n -E 73 9 2>&1) || rc=$?
  if ((rc == 73)); then
    log_error "同じデータ置き場で別のコマンドが動いている: $lock_path" '動いているコマンドが終わってから起動し直す'
    exit "$EXIT_ERROR"
  elif ((rc != 0)); then
    _reason "$err"
    log_error "ロックファイルを開けないか、ロックを掛けられない: $lock_path: $REASON" "$g2_action"
    exit "$EXIT_ERROR"
  fi
}

_g3() {
  log_error "ログの出力先を用意できない: $1: $2" "設定ファイル $CONFIG_PATH の log_dir と、ディレクトリの権限を確かめてから起動し直す"
  exit "$EXIT_ERROR"
}

# ログファイルを作って開き（記述子 8）、trap を付け、始まりの行を書く。受け取るのは起動の引数のすべて。
open_log() {
  local err path a args='' mode
  if ! err=$(LC_ALL=C mkdir -p -- "$LOG_DIR" 2>&1); then
    _reason "$err"
    _g3 "$LOG_DIR" "$REASON"
  fi
  path="$LOG_DIR/run_pipeline_${START_STAMP}_$$.log"
  if ! err=$( { LC_ALL=C; set -C; : >"$path"; } 2>&1); then
    if [[ -e $path ]]; then
      log_error "同じ名前のログファイルが既にある: $path" '1 秒以上おいて起動し直す'
      exit "$EXIT_ERROR"
    fi
    _reason "$err"
    _g3 "$path" "$REASON"
  fi
  if ! err=$( { LC_ALL=C; : >>"$path"; } 2>&1); then
    _reason "$err"
    _g3 "$path" "$REASON"
  fi
  if ! { exec 8>>"$path"; } 2>/dev/null; then
    err=$( { LC_ALL=C; : >>"$path"; } 2>&1) || true
    _reason "$err"
    _g3 "$path" "$REASON"
  fi
  LOG_PATH=$path
  LOG_OPEN=1
  trap _on_exit EXIT
  trap '_on_signal 2' INT
  trap '_on_signal 15' TERM

  for a in "$@"; do
    _quote "$a"
    args+=" $QUOTED"
  done
  log_info "開始: run_pipeline$args"
  case $PHASE in
    '') mode='通し' ;;
    3) mode="--phase 3 --n $STAGE_N" ;;
    *) mode="--phase $PHASE" ;;
  esac
  log_info "起動のしかた: $mode"
  log_info "データ置き場: $DATA_DIR"
  log_info "ログの置き場: $LOG_DIR"
}

# シグナルを受けたら番号を覚えて、128＋番号で止まる（_on_exit が動く）。
# shellcheck disable=SC2329 # trap からだけ呼ぶ（open_log の trap）ので、shellcheck は呼ばれないと見る
_on_signal() {
  SIGNUM=$1
  exit $((128 + $1))
}

# 終わりの処理: 結果の要約（PL9）と終わりの行（L3）を書く。
# shellcheck disable=SC2329 # trap からだけ呼ぶ（open_log の trap）ので、shellcheck は呼ばれないと見る
_on_exit() {
  local code=$?
  trap '' INT TERM
  if ((LOG_BROKEN == 1)); then
    exit "$EXIT_ERROR"
  fi
  if [[ -z $CURRENT_STAGE && -z $LAST_STAGE ]]; then
    _emit out 1 '結果の要約: 段を始める前に止まった'
  elif [[ -n $CURRENT_STAGE && $CURRENT_STAGE != "$LAST_STAGE" ]]; then
    if [[ -z $LAST_STAGE ]]; then
      _emit out 1 "結果の要約: $CURRENT_STAGE の途中で止まった。最後に終えた段: なし"
    else
      _emit out 1 "結果の要約: $CURRENT_STAGE の途中で止まった。最後に終えた段: $LAST_STAGE（$LAST_RESULT）"
    fi
  else
    _emit out 1 "結果の要約: 最後に終えた段: $LAST_STAGE（$LAST_RESULT）"
  fi

  local end up cs sec text stamp buf err how=''
  end=$(date +%Y-%m-%dT%H:%M:%S%:z)
  read -r up _ </proc/uptime
  cs=$((10#${up/./} - 10#${START_UP/./}))
  printf -v sec '%d.%02d0' $((cs / 100)) $((cs % 100))
  case $SIGNUM in
    2) how='（SIGINT を受けて止まった）' ;;
    15) how='（SIGTERM を受けて止まった）' ;;
  esac
  text="終了: 終了コード ${code}${how}、終了時刻 $end、所要時間 $sec 秒"
  stamp=$(date +%Y-%m-%dT%H:%M:%S%:z)
  buf="$stamp $text"$'\n'
  if ! err=$( { LC_ALL=C; printf '%s' "$buf" >&8; } 2>&1); then
    _reason "$err"
    LOG_BROKEN=1
    log_error "ログファイルに終わりの行を書けなかった: $LOG_PATH: $REASON" 'ディスクの空きとログファイルの権限を確かめる。終了コード 1 はログが欠けたことを示し、書き終えた成果物は消していない'
    exit "$EXIT_ERROR"
  fi
  printf '%s\n' "$text" || true
  exit "$code"
}

# --- 起動前提条件 ---

# 要るメッシュを REQUIRED_CODES に入れる（HLD 4.23.2 の取得完了の記録の検査の表）。
list_required_meshes() {
  local i
  REQUIRED_CODES=()
  if [[ -z $PHASE || $PHASE == 2 ]] && ((MESH_GIVEN)); then
    for i in "${!MESH_ARG_CODES[@]}"; do
      if [[ -n ${JAPAN_CODES[i]+x} && -z ${EXCLUDED_CODES[i]+x} ]]; then
        REQUIRED_CODES[i]=${MESH_ARG_CODES[i]}
      fi
    done
  else
    for i in "${!JAPAN_CODES[@]}"; do
      if [[ -z ${EXCLUDED_CODES[i]+x} ]]; then
        REQUIRED_CODES[i]=${JAPAN_CODES[i]}
      fi
    done
  fi
}

fetch_record_path() {
  FETCH_RECORD_PATH="$DATA_DIR/tiles/$FETCH_RECORD_NAME"
}

# パスの種類を見る（LLD 2.3 の入力ファイルの開き方の 7）。
# PROBE は present・absent・error、PROBE_OUT は種類、error のとき REASON が理由。
_probe() {
  local out rc=0
  out=$(LC_ALL=C stat -L -c %F -- "$1" 2>&1) || rc=$?
  if ((rc == 0)); then
    PROBE=present
    PROBE_OUT=$out
    return
  fi
  _reason "$out"
  if [[ $REASON == 'No such file or directory' || $REASON == 'Not a directory' ]]; then
    PROBE=absent
  else
    PROBE=error
  fi
}

_add_pre() {
  PRECOND_WHAT+=("$1")
  PRECOND_ACTION+=("$2")
}

_add_pc3() {
  _add_pre "起動前提条件のファイルか置き場を確かめられない: $1: $2" "$1 とその親のディレクトリの権限、シンボリックリンクならその先を確かめて直してから、もう一度起動する"
}

# FC1 を足す。$1 は記録の有無（0 か 1）、$2 から後は出すメッシュのコード（昇順）。
_add_fc1() {
  local exists=$1 count joined='' code what
  shift
  count=$#
  for code in "$@"; do
    joined+="${joined:+ }$code"
  done
  if ((exists)); then
    what="取得完了の記録に無いメッシュがある: $FETCH_RECORD_PATH（$count 件: $joined）"
  elif ((count > 0)); then
    what="取得完了の記録が無い: $FETCH_RECORD_PATH（要るメッシュ $count 件: $joined）"
  else
    what="取得完了の記録が無い: $FETCH_RECORD_PATH"
  fi
  _add_pre "$what" "venv/bin/python3 scripts/fetch_tiles.py${CONFIG_OPT} を --mesh なしで起動して取得を終えてから、もう一度起動する（足りないメッシュだけを取るなら、それらを --mesh で指定する）"
}

_add_fc2() {
  _add_pre "取得完了の記録が読めないか、書式が違う: $FETCH_RECORD_PATH: $1" "$FETCH_RECORD_PATH を消してから、venv/bin/python3 scripts/fetch_tiles.py${CONFIG_OPT} を --mesh なしで起動し直す（--mesh を付けると、記録はそのメッシュだけになる）"
}

check_fetch_record() {
  local path=$FETCH_RECORD_PATH out err rc=0 detail='' line i
  local -a have=() missing=()
  _probe "$path"
  if [[ $PROBE == absent ]]; then
    _add_fc1 0 "${REQUIRED_CODES[@]}"
    return
  fi
  if [[ $PROBE == error ]]; then
    _add_fc2 "$REASON"
    return
  fi
  if [[ $PROBE_OUT == directory ]]; then
    detail='Is a directory'
  elif [[ $PROBE_OUT != 'regular file' && $PROBE_OUT != 'regular empty file' ]]; then
    detail='通常のファイルでない'
  elif ! err=$( { LC_ALL=C; : <"$path"; } 2>&1); then
    _reason "$err"
    detail=$REASON
  fi
  if [[ -n $detail ]]; then
    _add_fc2 "$detail"
    return
  fi
  out=$(LC_ALL=C grep -n -a -x -v -E -m 1 '[0123456789]{4}' -- "$path" 2>&1 | tr -d '\000') || rc=$?
  if ((rc == 0)); then
    _add_fc2 "${out%%:*} 行目が 4 桁の数字でない: ${out#*:}"
    return
  elif ((rc >= 2)); then
    _reason "$out"
    _add_fc2 "$REASON"
    return
  fi
  while IFS= read -r line || [[ -n $line ]]; do
    have[10#$line]=$line
  done <"$path"
  for i in "${!REQUIRED_CODES[@]}"; do
    if [[ -z ${have[i]+x} ]]; then
      missing[i]=${REQUIRED_CODES[i]}
    fi
  done
  if ((${#missing[@]} > 0)); then
    _add_fc1 1 "${missing[@]}"
  fi
}

# 山岳データ登録変更リストの有無を見る（PC2・PC3）。
_check_updatelist() {
  local ref=$DATA_DIR/ref f found=0 err before=${#PRECOND_WHAT[@]}
  _probe "$ref"
  if [[ $PROBE == error ]]; then
    _add_pc3 "$ref" "$REASON"
    return
  fi
  if [[ $PROBE == present && $PROBE_OUT == directory ]]; then
    if ! [[ -x $ref ]]; then
      _add_pc3 "$ref" 'Permission denied'
      return
    fi
    if ! err=$( { LC_ALL=C; ls -A -- "$ref" >/dev/null; } 2>&1); then
      _reason "$err"
      _add_pc3 "$ref" "$REASON"
      return
    fi
  fi
  for f in "$DATA_DIR"/ref/sota_updatelist_[0123456789][0123456789][0123456789][0123456789].xhtml; do
    _probe "$f"
    if [[ $PROBE == present ]]; then
      if [[ $PROBE_OUT == 'regular file' || $PROBE_OUT == 'regular empty file' ]]; then
        found=1
      fi
    elif [[ $PROBE == error ]]; then
      _add_pc3 "$f" "$REASON"
    fi
  done
  if ((found == 0 && ${#PRECOND_WHAT[@]} == before)); then
    _add_pre "山岳データ登録変更リストが無い: $ref/sota_updatelist_YYYY.xhtml（YYYY は半角の数字 4 桁）" "入手の入口のページ（https://little-ctc.com/sota_hp/）から年のページをブラウザで保存し、$ref の直下に sota_updatelist_YYYY.xhtml の名前で置いてから、もう一度起動する（保存のときに「ウェブページ、完全」などで別の名前にならないようにする）"
  fi
}

# 内部の起動口を前で動かし、終了状態を CHILD_RC に入れる（LLD 5.1.3 の _run_child）。
_run_child() {
  local name=$1 a args=''
  shift
  local -a cmd
  if [[ $name == analyze_terrain ]]; then
    cmd=("$ANALYZE_TERRAIN" --config "$CONFIG_PATH" "$@")
  else
    cmd=("$PYTHON" "$SCRIPTS_DIR/$name.py" --config "$CONFIG_PATH" "$@")
  fi
  for a in --config "$CONFIG_PATH" "$@"; do
    _quote "$a"
    args+=" $QUOTED"
  done
  log_info "起動: $name$args"
  CHILD_RC=0
  (
    trap - PIPE
    exec "${cmd[@]}"
  ) 8>&- || CHILD_RC=$?
  log_info "起動口の終了: $name 終了コード $CHILD_RC"
}

check_preconditions() {
  local f i prev
  local -a files=() actions=()
  if [[ $PHASE == 3 ]]; then
    files+=("$DATA_DIR/results/key_col_unresolved_peaks-$((STAGE_N - 1)).csv")
    if ((STAGE_N - 1 == 3)); then
      prev="先に scripts/run_pipeline.sh --phase 2${CONFIG_OPT} を起動する。"
    else
      prev="先に scripts/run_pipeline.sh --phase 3 --n $((STAGE_N - 1))${CONFIG_OPT} を起動する。"
    fi
    actions+=("${prev}前の段で未確定のピークが無ければ、このファイルは作られない。そのときは --phase 3 は要らず、scripts/run_pipeline.sh --phase 4${CONFIG_OPT} を起動する")
  fi
  if [[ $PHASE == 3 || $PHASE == 4 ]]; then
    files+=("$DATA_DIR/results/merged_peak.csv")
    actions+=("先に scripts/run_pipeline.sh --phase 2${CONFIG_OPT} を起動する（通しの実行でもよい）")
  fi
  if [[ $PHASE == 4 ]]; then
    files+=("$DATA_DIR/results/merged_peak.geojson")
    actions+=("先に scripts/run_pipeline.sh --phase 2${CONFIG_OPT} を起動する（通しの実行でもよい）")
  fi
  if [[ -z $PHASE || $PHASE == 4 ]]; then
    f="$DATA_DIR/ref/summitslist.csv"
    files+=("$f")
    actions+=("SOTA サミットリスト CSV を https://www.sotadata.org.uk/summitslist.csv から入手して $f に置いてから、もう一度起動する")
  fi
  for i in "${!files[@]}"; do
    _probe "${files[i]}"
    if [[ $PROBE == absent ]]; then
      _add_pre "起動前提条件のファイルが無い: ${files[i]}" "${actions[i]}"
    elif [[ $PROBE == error ]]; then
      _add_pc3 "${files[i]}" "$REASON"
    fi
  done

  if [[ -z $PHASE || $PHASE == 4 ]]; then
    _check_updatelist
  fi

  fetch_record_path
  check_fetch_record

  if ((${#PRECOND_WHAT[@]} > 0)); then
    for i in "${!PRECOND_WHAT[@]}"; do
      log_error "${PRECOND_WHAT[i]}" "${PRECOND_ACTION[i]}"
    done
    exit "$EXIT_ERROR"
  fi
  if [[ -z $PHASE || $PHASE == 2 || $PHASE == 3 ]]; then
    _run_child merge_peaks --check-land-peaks
    if ((CHILD_RC != 0)); then
      exit "$CHILD_RC"
    fi
  fi
  if [[ -z $PHASE || $PHASE == 4 ]]; then
    _run_child match_summits --check-refs
    if ((CHILD_RC != 0)); then
      exit "$CHILD_RC"
    fi
  fi
}

# --- 段の進行 ---

# 前回の出力を消す（LLD 5.1.3 の clear_outputs）。$1 は段（2・3・4）、$2 は段 3 の N。消した数を PL5 に出す。
clear_outputs() {
  local stage=$1 from=${2:-4} n f err count=0
  local -a targets=()
  if [[ $stage == 2 ]]; then
    from=4
  fi
  if [[ $stage != 4 ]]; then
    n=$from
    while ((n <= 6)); do
      targets+=("$DATA_DIR"/results/csv/"$n"-[0123456789][0123456789][0123456789][0123456789]-[NS][EW].csv)
      targets+=("$DATA_DIR"/results/csv/"$n"-[0123456789][0123456789][0123456789][0123456789]-[NS][EW].meshset)
      targets+=("$DATA_DIR"/images/"$n"-[0123456789][0123456789][0123456789][0123456789]-[NS][EW]_terrain.png)
      n=$((n + 1))
    done
    if [[ $stage == 2 ]]; then
      from=3
    fi
    n=$from
    while ((n <= 6)); do
      targets+=("$DATA_DIR/results/key_col_unresolved_peaks-$n.csv")
      n=$((n + 1))
    done
  fi
  if [[ $stage == 2 ]]; then
    targets+=("$DATA_DIR/results/merged_peak.csv" "$DATA_DIR/results/merged_peak.geojson")
  fi
  targets+=("$DATA_DIR/results/merged_summit.geojson" "$DATA_DIR/results/merged_summit.xlsx")
  targets+=("$DATA_DIR/results/merged_viewer.html" "$DATA_DIR/results/merged_viewer_data.js")
  for f in "${targets[@]}"; do
    if [[ -e $f || -L $f ]]; then
      if ! err=$(LC_ALL=C rm -f -- "$f" 2>&1); then
        _reason "$err"
        _co1 "$f"
      fi
      count=$((count + 1))
    fi
  done
  log_info "前回の出力を $count 件消した"
}

_co1() {
  log_error "前回の出力を消せない: $1: $REASON" "$1 とそのディレクトリの権限を確かめてから、もう一度起動する"
  exit "$EXIT_ERROR"
}

# 統合と充足判定（LLD 5.1.3 の run_merge）。$1 は N、$2 は --mesh の値（無ければ渡さない）。
run_merge() {
  local n=$1 f err
  local -a mesh=()
  if (($# > 1)); then
    mesh=(--mesh "$2")
  fi
  if ((n >= 4)); then
    f="$DATA_DIR/results/merged_peak.geojson"
    if [[ -e $f || -L $f ]]; then
      if ! err=$(LC_ALL=C rm -f -- "$f" 2>&1); then
        _reason "$err"
        _co1 "$f"
      fi
      log_info "統合の前に $f を消した"
    fi
  fi
  _run_child merge_peaks "${mesh[@]}"
  if ((CHILD_RC != 0)); then
    exit "$CHILD_RC"
  fi
  _run_child merge_zones "${mesh[@]}"
  if ((CHILD_RC != 0)); then
    exit "$CHILD_RC"
  fi
  _run_child check_cols --n "$n"
  if ((CHILD_RC == 0 || CHILD_RC == 3)); then
    SATISFY_RC=$CHILD_RC
  else
    exit "$CHILD_RC"
  fi
  LAST_STAGE=$CURRENT_STAGE
  LAST_RESULT="充足判定の終了コード $SATISFY_RC"
  log_info "段の終わり: $LAST_STAGE（$LAST_RESULT）"
}

run_normal_stage() {
  local -a mesh=()
  if ((MESH_GIVEN)); then
    mesh=(--mesh "$MESH_VALUE")
  fi
  _run_child analyze_terrain --mode normal --japan-mesh-list "$JAPAN_MESH_LIST" "${mesh[@]}"
  if ((CHILD_RC != 0)); then
    exit "$CHILD_RC"
  fi
  if ((MESH_GIVEN)); then
    run_merge 3 "$MESH_VALUE"
  else
    run_merge 3
  fi
}

run_wide_stage() {
  local n=$1
  _run_child analyze_terrain --mode wide --japan-mesh-list "$JAPAN_MESH_LIST" --n "$n" \
    --unresolved "$DATA_DIR/results/key_col_unresolved_peaks-$((n - 1)).csv"
  if ((CHILD_RC != 0)); then
    exit "$CHILD_RC"
  fi
  run_merge "$n"
}

run_phase4() {
  _run_child match_summits
  if ((CHILD_RC == 4)); then
    LAST_STAGE=$CURRENT_STAGE
    LAST_RESULT='突合の終了コード 4、ビューア生成は起動しない'
    log_info "段の終わり: $LAST_STAGE（$LAST_RESULT）"
    local f="$DATA_DIR/results/key_col_unresolved_peaks-6.csv"
    if [[ -e $f ]]; then
      log_warning "N=6 でも未確定のピークが残っている: $f" "merged_summit.xlsx の is_key_col_unresolved の行でピークを確かめる。島の最高峰で Key コルが海面にあたるなら、緯度経度を merged_summit.xlsx から桁を落とさずに写して、陸地最高峰リストの保守として足し、足した版を params/land_highest_peaks.csv に取り込んでから、scripts/run_pipeline.sh --phase 3 --n 6${CONFIG_OPT}、scripts/run_pipeline.sh --phase 4${CONFIG_OPT} の順に起動する。島の最高峰でなければ解析の欠陥として起票し、リストに足さない"
    fi
    exit "$EXIT_DEFECT"
  elif ((CHILD_RC != 0)); then
    exit "$CHILD_RC"
  fi
  _run_child generate_viewer
  LAST_STAGE=$CURRENT_STAGE
  LAST_RESULT="突合の終了コード 0、ビューア生成の終了コード $CHILD_RC"
  log_info "段の終わり: $LAST_STAGE（$LAST_RESULT）"
  if ((CHILD_RC != 0)); then
    exit "$CHILD_RC"
  fi
}

# 段を始める（段の名前と PL4、前回の出力を消す）。$1 は段の名前、残りは clear_outputs の引数。
begin_stage() {
  CURRENT_STAGE=$1
  shift
  log_info "段の始まり: $CURRENT_STAGE"
  clear_outputs "$@"
}

# 単独起動の案内（PG1・PG2）。$1 は N。
report_single() {
  local n=$1 path="$DATA_DIR/results/key_col_unresolved_peaks-$1.csv" action note=''
  if ((SATISFY_RC == 3)); then
    if ((n < 6)); then
      action="次に scripts/run_pipeline.sh --phase 3 --n $((n + 1))${CONFIG_OPT} を起動する"
    else
      action="次に scripts/run_pipeline.sh --phase 4${CONFIG_OPT} を起動する"
    fi
    if [[ $PHASE == 2 ]] && ((MESH_GIVEN)); then
      action+='。--phase 3 には日本全土の取得完了が要る（範囲を絞った確認は通しの実行で行う）'
    fi
    log_warning "未確定のピークが残った: $path" "$action"
    exit "$EXIT_UNRESOLVED"
  fi
  if [[ $PHASE == 2 ]] && ((MESH_GIVEN)); then
    note='。--phase 4 には日本全土の取得完了が要る（範囲を絞った確認は通しの実行で行う）'
  fi
  log_info "未確定のピークは無い。次に scripts/run_pipeline.sh --phase 4${CONFIG_OPT} を起動する$note"
  exit "$EXIT_OK"
}

# --- 本体 ---

parse_args "$@"
resolve_paths
acquire_lock
open_log "$@"
read_mesh_list_file "$JAPAN_MESH_LIST" '' JAPAN_CODES
read_mesh_list_file "$DATA_DIR/boundaries/nt_excluded_meshes.txt" "権限か種類（ディレクトリなど）が原因で読めないときは、それを直してから、もう一度起動する。無いか、中身が壊れている（UTF-8 として読めない、4 桁の数字でない行がある）ときは、venv/bin/python3 scripts/preprocess_boundaries.py${CONFIG_OPT} --rebuild を起動して正常に終えてから、もう一度起動する（作り直すと取得完了の記録も消えるので、取得は日本全土をやり直す）" EXCLUDED_CODES
list_required_meshes
check_preconditions

if [[ -z $PHASE ]]; then
  begin_stage フェーズ2 2
  run_normal_stage
  n=3
  while ((SATISFY_RC == 3 && n < 6)); do
    n=$((n + 1))
    begin_stage "フェーズ3 の N=$n" 3 "$n"
    run_wide_stage "$n"
  done
  begin_stage フェーズ4 4
  run_phase4
  exit "$EXIT_OK"
elif [[ $PHASE == 2 ]]; then
  begin_stage フェーズ2 2
  run_normal_stage
  report_single 3
elif [[ $PHASE == 3 ]]; then
  begin_stage "フェーズ3 の N=$STAGE_N" 3 "$STAGE_N"
  run_wide_stage "$STAGE_N"
  report_single "$STAGE_N"
else
  begin_stage フェーズ4 4
  run_phase4
  exit "$EXIT_OK"
fi
