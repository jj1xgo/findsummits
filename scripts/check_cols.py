"""merged_peak.csv の未確定のピークを key_col_unresolved_peaks-<N>.csv に書く（LLD 7.4）。"""

# trace: LLD-check_cols

import os
import shlex
import sys
from collections.abc import Iterable, Iterator, Sequence
from dataclasses import dataclass

import cmp5_common
import common

_CONFIG_KEYS_USED = ('data_dir', 'log_dir')
_N_VALUES = ('3', '4', '5', '6')
_LIST_HEADER = 'peak_lat,peak_lon'

# モジュールの状態（LLD 7.4.2）
_config_opt: str = ''  # メッセージの {config_opt}
_replacing: bool = False  # リストの置き換えに入った


@dataclass(frozen=True)
class _Args:
    """起動の引数。"""

    config: str
    n: int


@dataclass
class _Counter:
    """main が数える件数。"""

    peaks: int = 0
    unresolved: int = 0


def _stop(what: str, action: str, code: int = common.EXIT_ERROR) -> None:
    """ERROR を出して止まる（戻らない）。"""
    common.log_error(what, action)
    sys.exit(code)


def _redo(n: int, symbol: str) -> str:
    """メッセージの {redo}。_config_opt は main が決めるので、呼ぶたびに作る。"""
    if n == 3:
        return (
            f'止まったときと同じ起動の形で scripts/run_pipeline.sh{_config_opt} を起動し直し、フェーズ2 からやり直す'
            '（通しで止まったなら --phase なし、--phase 2 で止まったなら --phase 2。'
            '--mesh を付けていたなら同じ値を付ける）'
        )
    if symbol == 'MP1':
        return (
            'merged_peak.csv が無いので --phase 3 は起動前提条件で止まる。フェーズ2 からやり直す。'
            '通しで止まったなら同じ通し（--mesh を付けていたなら同じ値）で、'
            '--phase 3 で止まったなら --phase 2（--mesh なし）か通しで、'
            f'scripts/run_pipeline.sh{_config_opt} を起動する'
        )
    return (
        f'scripts/run_pipeline.sh --phase 3 --n {n}{_config_opt} を起動し直し、'
        'その後はその段の結果の案内（未確定あり・未確定なし）に従って続ける。'
        '通しの実行に --mesh を付けていたときは、'
        f'代わりに scripts/run_pipeline.sh{_config_opt} を同じ --mesh で --phase なしで起動し、'
        'フェーズ2 から通しでやり直す'
    )


def _parse_args(argv: Sequence[str]) -> _Args:
    """起動の引数を読む。最初に見つけた誤り 1 つで EXIT_USAGE で止まる。"""
    values: dict[str, str] = {}
    i = 0
    while i < len(argv):
        arg = argv[i]
        if arg not in ('--config', '--n'):
            _stop(
                f'check_cols の知らない引数: {shlex.quote(arg)}',
                'check_cols は run_pipeline が起動する内部の起動口。使える名前は --config・--n（値は次の引数で渡す）',
                common.EXIT_USAGE,
            )
        # 2 回目は、値の有無を見る前に誤りにする
        if arg in values:
            _stop(f'{arg} を 2 回渡した', f'{arg} は 1 回だけ渡す', common.EXIT_USAGE)
        if i + 1 == len(argv):
            _stop(f'{arg} の値が無い', f'{arg} の後に値を渡す', common.EXIT_USAGE)
        values[arg] = argv[i + 1]
        i += 2
    if '--config' not in values:
        _stop('--config が無い', '--config と設定ファイルの絶対パスを渡す', common.EXIT_USAGE)
    config = values['--config']
    if not os.path.isabs(config):
        _stop(
            f'--config のパスが絶対パスでない: {shlex.quote(config)}',
            '--config に設定ファイルの絶対パスを渡す',
            common.EXIT_USAGE,
        )
    if '--n' not in values:
        _stop('--n が無い', '--n と生成段階タグ（3・4・5・6 のどれか）を渡す', common.EXIT_USAGE)
    n = values['--n']
    if n not in _N_VALUES:
        _stop(
            f'--n の値が 3・4・5・6 のどれでもない: {shlex.quote(n)}',
            '--n に 3・4・5・6 のどれかを渡す',
            common.EXIT_USAGE,
        )
    return _Args(config, int(n))


def _count_rows(
    rows: Iterable[cmp5_common.MergedPeakRow], counter: _Counter
) -> Iterator[cmp5_common.MergedPeakRow]:
    """行を数えながらそのまま渡す。"""
    for row in rows:
        counter.peaks += 1
        if row.values['key_col_resolved'] == 'false':
            counter.unresolved += 1
        yield row


def collect_unresolved(rows: Iterable[cmp5_common.MergedPeakRow]) -> list[tuple[str, str]]:
    """key_col_resolved が false の行の (peak_lat, peak_lon) を、行の順に、字句のまま集める。"""
    pairs: list[tuple[str, str]] = []
    for row in rows:
        if row.values['key_col_resolved'] == 'false':
            pairs.append((row.values['peak_lat'], row.values['peak_lon']))
    return pairs


def _write_failed(n: int, path: str, out_dir: str, e: OSError, tmp: str) -> None:
    """一時ファイルを消して、KW1 か KW2 で止まる（戻らない）。"""
    reason = e.strerror or str(e)
    what = f'key_col_unresolved_peaks-{n}.csv を書けない: {path}: {reason}'
    try:
        os.remove(tmp)
    except OSError as r:
        if os.path.lexists(tmp):
            _stop(
                f'{what}。書きかけのリストも消せなかった: {tmp}: {r.strerror or str(r)}',
                f'{tmp} を消し、{out_dir} の空きと権限を確かめてから、{_redo(n, "KW2")}',
            )
    _stop(what, f'{out_dir} の空きと権限を確かめてから、{_redo(n, "KW1")}')


def write_unresolved_list(pairs: list[tuple[str, str]], n: int, out_dir: str) -> None:
    """未確定のリストを一時ファイルに書いて置き換える。"""
    global _replacing
    path = os.path.join(out_dir, f'key_col_unresolved_peaks-{n}.csv')
    tmp = path + '.tmp'
    text = _LIST_HEADER + '\n' + ''.join(f'{lat},{lon}\n' for lat, lon in pairs)
    try:
        with open(tmp, 'w', encoding='utf-8', newline='\n') as f:
            f.write(text)
            f.flush()
            os.fsync(f.fileno())
    except OSError as e:
        _write_failed(n, path, out_dir, e, tmp)
    _replacing = True
    try:
        os.replace(tmp, path)
    except OSError as e:
        _replacing = False  # 置き換わっていない
        _write_failed(n, path, out_dir, e, tmp)


def main() -> None:
    """起動の部分（LLD 7.4.3 の main）。"""
    global _config_opt
    start = common.StartTime.now()
    args = _parse_args(sys.argv[1:])
    config = common.load_config(args.config, _CONFIG_KEYS_USED, ('data_dir',))
    data_dir = config.values['data_dir'].value
    log_dir = config.values['log_dir'].value
    common.start_log(log_dir, config, 'check_cols', sys.argv[1:], start)
    _config_opt = '' if config.path == common.DEFAULT_CONFIG_PATH else ' --config ' + shlex.quote(config.path)

    completed = False
    code = common.EXIT_OK
    counter = _Counter()
    list_path = ''
    try:
        results_dir = os.path.join(data_dir, 'results')
        merged_path = os.path.join(results_dir, 'merged_peak.csv')
        try:
            pairs = collect_unresolved(
                _count_rows(
                    cmp5_common.read_merged_peak(merged_path, cmp5_common.MERGED_PEAK_UNRESOLVED_COLUMNS), counter
                )
            )
        except cmp5_common.InputError as e:
            _stop(e.what, _redo(args.n, e.symbol))
        if pairs:
            write_unresolved_list(pairs, args.n, results_dir)
            list_path = os.path.join(results_dir, f'key_col_unresolved_peaks-{args.n}.csv')
            code = common.EXIT_UNRESOLVED
        completed = True
    finally:
        n = args.n
        if not completed:
            if _replacing:
                state = f'key_col_unresolved_peaks-{n}.csv の置き換えに入った後に止まった（書いたかは分からない）'
            else:
                state = f'key_col_unresolved_peaks-{n}.csv は書いていない'
            common.log_info(
                f'結果の要約: 途中で止まった（N={n}、読んだピーク {counter.peaks}、'
                f'そのうち未確定 {counter.unresolved}）。{state}'
            )
        elif code == common.EXIT_OK:
            common.log_info(
                f'結果の要約: N={n}、ピーク {counter.peaks}、未確定のピーク 0。'
                f'key_col_unresolved_peaks-{n}.csv は書いていない'
            )
        else:
            common.log_info(
                f'結果の要約: N={n}、ピーク {counter.peaks}、'
                f'未確定のピーク {counter.unresolved}、書いたリスト {list_path}'
            )
    sys.exit(code)


if __name__ == '__main__':
    main()
