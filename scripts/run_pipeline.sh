#!/usr/bin/env bash
# trace: LLD-run_pipeline
set -euo pipefail
set +o posix +o noglob
shopt -u failglob nullglob nocasematch nocaseglob extglob
trap '' PIPE

# 定数（LLD 5.1.2）
readonly EXIT_OK=0
readonly EXIT_USAGE=2

# グローバル変数（LLD 5.1.2）
PHASE=''
STAGE_N=''
MESH_GIVEN=0
MESH_VALUE=''
QUOTED=''

# --- 出力 ---

# 文字列を LF で行に分け、標準出力（out）か標準エラー出力（err）へ出す。
# 標準エラー出力への書き込みの失敗は、いつも無視する（その後は必ず決まりの終了コードで止まるため）。
_emit() {
  local stream=$1 text=$3
  if [[ $stream == err ]]; then
    printf '%s\n' "$text" >&2 || true
  else
    printf '%s\n' "$text"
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

# パスを読んで集合に入れる（LLD 5.1.3 の _read_mesh_file。ここは `arg` の、有無と種類を見る所まで）。
_read_mesh_file() {
  local path
  path=$(realpath -s -m -- "$1")
  local rc=0 out reason
  out=$(LC_ALL=C stat -L -c %F -- "$path" 2>&1) || rc=$?
  if ((rc != 0)); then
    reason=${out##*$'\n'}
    reason=${reason##*: }
    if [[ $reason == 'No such file or directory' || $reason == 'Not a directory' ]]; then
      log_error "--mesh のファイルが無い: $path" "$_MESH_ACTION"
    else
      log_error "--mesh のファイルを読めない: $path: $reason" 'ファイルの読み取りの権限と、UTF-8 で保存されていることを確かめる'
    fi
    exit "$EXIT_USAGE"
  fi
  if [[ $out == directory ]]; then
    log_error "--mesh のファイルを読めない: $path: Is a directory" 'ファイルの読み取りの権限と、UTF-8 で保存されていることを確かめる'
    exit "$EXIT_USAGE"
  fi
  if [[ $out != 'regular file' && $out != 'regular empty file' ]]; then
    log_error "--mesh のファイルを読めない: $path: 通常のファイルでない" 'ファイルの読み取りの権限と、UTF-8 で保存されていることを確かめる'
    exit "$EXIT_USAGE"
  fi
}

# --mesh の値を読む（ここは、値が空の誤りと、ファイルの有無と種類を見る所まで）。
read_mesh_arg() {
  local value=$1
  if [[ -z $value ]]; then
    log_error '--mesh の値が空' "$_MESH_ACTION"
    exit "$EXIT_USAGE"
  fi
  _read_mesh_file "$value"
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

  if ((MESH_GIVEN)); then
    read_mesh_arg "$MESH_VALUE"
  fi
}

# --- 本体 ---

parse_args "$@"
