"""CMP3 設定解決（LLD 5.2）。run_pipeline が起動する内部の起動口で、設定ファイルを読み、
データ置き場とログの置き場を標準出力に 2 行で書く。"""

# trace: LLD-resolve_config

import os
import shlex
import sys
from collections.abc import Sequence
from typing import NoReturn

import common


def main() -> None:
    config_path = _parse_args(sys.argv[1:])
    try:
        config = common.load_config(config_path, common.CONFIG_KEY_NAMES, ('data_dir',))
    except (OSError, ValueError):
        _stop(common.EXIT_USAGE, [])
    errors = _check_resolved(config)
    if errors:
        _stop(common.EXIT_USAGE, errors)
    write_resolved_paths(config.values['data_dir'].value, config.values['log_dir'].value)
    sys.exit(common.EXIT_OK)


def _parse_args(argv: Sequence[str]) -> str:
    if len(argv) != 2 or argv[0] != '--config':
        args = shlex.join(argv) if argv else '（引数なし）'
        _stop(
            common.EXIT_USAGE,
            [
                (
                    f'resolve_config の引数が違う: {args}',
                    '--config と設定ファイルの絶対パスの 2 つだけを渡す'
                    '（resolve_config は run_pipeline が起動する内部の起動口）',
                )
            ],
        )
    if not os.path.isabs(argv[1]):
        _stop(
            common.EXIT_USAGE,
            [(f'--config のパスが絶対パスでない: {shlex.quote(argv[1])}', '--config に設定ファイルの絶対パスを渡す')],
        )
    return argv[1]


def _check_resolved(config: common.Config) -> list[tuple[str, str]]:
    errors = []
    for key in ('data_dir', 'log_dir'):
        item = config.values[key]
        if key == 'log_dir' and not item.from_file:
            continue
        if '\n' in item.value or '\r' in item.value:
            errors.append(
                (
                    f'設定のパスに改行がある: [paths] {key}（{config.path}）',
                    f'[paths] の {key} を 1 行の絶対パスにする（行の途中の CR は値の一部として読まれる）',
                )
            )
    primary = config.values['prominence_primary_m']
    final = config.values['prominence_final_m']
    if primary.value >= final.value:
        errors.append(
            (
                'プロミネンス一次フィルタ閾値が最終フィルタ閾値以上: '
                f'[analysis] prominence_primary_m = {primary.value}（{_source(primary)}）、'
                f'[merge] prominence_final_m = {final.value}（{_source(final)}）（{config.path}）',
                '[analysis] prominence_primary_m を [merge] prominence_final_m より小さくする'
                f'（100 以上 {final.value} 未満の整数）',
            )
        )
    return errors


def _source(item: common.ConfigValue) -> str:
    return 'ファイル' if item.from_file else 'デフォルト'


def write_resolved_paths(data_dir: str, log_dir: str) -> None:
    data = f'data_dir={data_dir}\nlog_dir={log_dir}\n'.encode()
    rest = memoryview(data)
    try:
        while rest:
            written = os.write(1, rest)
            rest = rest[written:]
    except OSError as e:
        _stop(
            common.EXIT_ERROR,
            [
                (
                    f'設定解決の結果を標準出力に書けない: {e.strerror or str(e)}',
                    'run_pipeline から起動し直す。続くときは、このメッセージを写して開発者に知らせる',
                )
            ],
        )


def _stop(code: int, messages: Sequence[tuple[str, str]]) -> NoReturn:
    try:
        for what, action in messages:
            common.log_error(what, action)
    except (OSError, ValueError):
        pass
    for name in ('stdout', 'stderr'):
        stream = getattr(sys, name)
        if stream is None:
            continue
        try:
            stream.flush()
        except (OSError, ValueError):
            setattr(sys, name, open(os.devnull, 'w'))
    sys.exit(code)


if __name__ == '__main__':
    main()
