#!/usr/bin/env bash
# trace: LLD-run_pipeline
set -euo pipefail
set +o posix +o noglob
shopt -u failglob nullglob nocasematch nocaseglob extglob
trap '' PIPE

# 定数（LLD 5.1.2）
readonly EXIT_OK=0
readonly EXIT_ERROR=1
readonly EXIT_USAGE=2
readonly LOCK_NAME=findsummits.lock
SOURCE_ROOT=$(dirname "$(dirname "$(readlink -f -- "${BASH_SOURCE[0]}")")")
readonly SOURCE_ROOT
readonly DEFAULT_CONFIG_PATH="$SOURCE_ROOT/params/config.ini"
readonly PYTHON="$SOURCE_ROOT/venv/bin/python3"
readonly SCRIPTS_DIR="$SOURCE_ROOT/scripts"
START_STAMP=$(date +%Y%m%dT%H%M%S)
readonly START_STAMP
read -r START_UP _ </proc/uptime
readonly START_UP

# グローバル変数（LLD 5.1.2）
CONFIG_PATH=''
PHASE=''
STAGE_N=''
MESH_GIVEN=0
MESH_VALUE=''
declare -a MESH_ARG_CODES=()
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

# --mesh のファイルを読み、コードを MESH_ARG_CODES に入れる（LLD 5.1.3 の _read_mesh_file の arg の形）。
# 誤りは A2〜A4 を出して終了コード 2 で止まる。
_read_mesh_file() {
  local path rc=0 out err reason
  path=$(realpath -s -m -- "$1")
  out=$(LC_ALL=C stat -L -c %F -- "$path" 2>&1) || rc=$?
  if ((rc != 0)); then
    _reason "$out"
    if [[ $REASON == 'No such file or directory' || $REASON == 'Not a directory' ]]; then
      log_error "--mesh のファイルが無い: $path" "$_MESH_ACTION"
    else
      log_error "--mesh のファイルを読めない: $path: $REASON" "$_MESH_READ_ACTION"
    fi
    exit "$EXIT_USAGE"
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
    log_error "--mesh のファイルを読めない: $path: $reason" "$_MESH_READ_ACTION"
    exit "$EXIT_USAGE"
  fi

  # 誤りの行を探す（4 桁の数字・空行・# の行・行頭の BOM だけが正しい）
  local re=$'(\xef\xbb\xbf)?[ \t\r]*(#.*|[0123456789]{4}[ \t\r]*)?'
  local bad='' bad_no=0 bad_line='' item n
  rc=0
  out=$(LC_ALL=C grep -n -a -x -v -E -m 1 "$re" -- "$path" 2>&1 | tr -d '\000') || rc=$?
  if ((rc >= 2)); then
    _reason "$out"
    log_error "--mesh のファイルを読めない: $path: $REASON" "$_MESH_READ_ACTION"
    exit "$EXIT_USAGE"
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
    log_error "--mesh のファイルを読めない: $path: $REASON" "$_MESH_READ_ACTION"
    exit "$EXIT_USAGE"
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
    log_error "--mesh のファイルの $bad_no 行目が 4 桁の数字でない: $path: $TRIMMED" "$_MESH_LINE_ACTION"
    exit "$EXIT_USAGE"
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
    MESH_ARG_CODES[10#$line]=$line
  done <"$path"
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
  _read_mesh_file "$value"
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
    if [[ $config_value == /* ]]; then
      CONFIG_PATH=$config_value
    else
      CONFIG_PATH="$PWD/$config_value"
    fi
  else
    CONFIG_PATH=$DEFAULT_CONFIG_PATH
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
_on_signal() {
  SIGNUM=$1
  exit $((128 + $1))
}

# 終わりの処理: 結果の要約（PL9）と終わりの行（L3）を書く。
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
    log_error "ログファイルに終わりの行を書けなかった: $LOG_PATH: $REASON" 'ディスクの空きとログファイルの権限を確かめる。終了コード 1 はログが欠けたことを示し、書き終えた成果物は消していない'
    exit "$EXIT_ERROR"
  fi
  printf '%s\n' "$text" || true
  exit "$code"
}

# --- 本体 ---

parse_args "$@"
resolve_paths
acquire_lock
open_log "$@"
