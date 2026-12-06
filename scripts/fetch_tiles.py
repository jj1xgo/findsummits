"""CMP2 タイル取得（LLD 4.1）。国土地理院のタイルサーバーから標高タイル（DEM10b と DEM5a〜5c）を
取得してキャッシュに置き、取得を終えたメッシュを取得完了の記録に残す。"""
# trace: LLD-fetch_tiles
import datetime
import email.utils
import math
import os
import re
import shlex
import sys
import threading
import time
from collections.abc import Sequence
from dataclasses import dataclass
from typing import NoReturn

import common

# 定数（LLD 4.1.2。どれも内部。テストが差し替えるものは、使うたびにモジュールの属性として引く）
_SOURCE_ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
_JAPAN_MESH_LIST_PATH = os.path.join(_SOURCE_ROOT, 'params', 'mesh_list_japan.txt')
_BASE_URL = 'https://cyberjapandata.gsi.go.jp/xyz'
_KINDS = {'DEM10b': ('dem_png', 14), 'DEM5a': ('dem5a_png', 15), 'DEM5b': ('dem5b_png', 15), 'DEM5c': ('dem5c_png', 15)}
_KIND_ORDER = ('DEM10b', 'DEM5a', 'DEM5b', 'DEM5c')
_DEM5_KINDS = ('DEM5a', 'DEM5b', 'DEM5c')
_FIRST_WAIT_S = 60.0
_WAIT_FACTOR = 2.0
_WAIT_CAP_S = 900.0
_MAX_RETRIES = 5
_TIMEOUT_S = 30.0
_TOOL_NAME = 'findsummits'
_NT_TILES_NAME = 'nt_excluded_tiles.txt'
_NT_MESHES_NAME = 'nt_excluded_meshes.txt'
_C1_VERSION_NAME = 'n03_version.txt'
_PROGRESS_POLL_S = 0.2

_HELP_CMD = 'venv/bin/python3 scripts/fetch_tiles.py --help'
_HELP_TEXT = (
    '使い方: venv/bin/python3 scripts/fetch_tiles.py [--config <パス>] [--mesh <メッシュコードかファイル>]\n'
    '       venv/bin/python3 scripts/fetch_tiles.py --help\n'
    '\n'
    '国土地理院のタイルサーバーから標高タイル（DEM10b と DEM5a〜5c）を取得してキャッシュに置き、'
    '取得を終えたメッシュを取得完了の記録に残す。\n'
    '\n'
    '  --config <パス>  設定ファイル（省くとソースツリーの params/config.ini）\n'
    '  --mesh <値>      取得するメッシュ。4 桁のメッシュコードか、1 行 1 件で書いたファイルのパス（省くと日本全土）\n'
    '  --help           この使い方を出して終わる\n'
)


@dataclass(frozen=True)
class _Args:
    """引数（LLD 4.1.2）。"""

    config: str | None
    mesh: str | None


@dataclass(frozen=True)
class _Stop:
    """取得を止める要因（LLD 4.1.2）。ワーカーのスレッドが作ってメインのスレッドへ返す。"""

    why: str
    kind: str
    tile: tuple[int, int]
    url: str
    last: str
    retries: int
    path: str | None = None
    reason: str | None = None


# モジュールの状態（LLD 4.1.2）
_config_opt = ''
_rerun = ''
_tally: dict[str, dict[str, int]] = {}
_stage = '入力の読み込み'
_gate = None
_local = threading.local()


def _close_connection() -> None:
    """呼んだスレッドの接続を閉じて捨てる（LLD 4.1.2）。"""
    conn = getattr(_local, 'conn', None)
    if conn is not None:
        conn.close()
    _local.conn = None
    _local.key = None


def _usage_error(what: str, action: str) -> NoReturn:
    common.log_error(what, action)
    sys.exit(common.EXIT_USAGE)


def _parse_args(argv: Sequence[str]) -> _Args:
    """引数を左から 1 つずつ読む（LLD 4.1.3 の _parse_args、LLD 1.2 の利用者向けのコマンドの引数の受け方）。"""
    values: dict[str, str] = {}
    i = 0
    while i < len(argv):
        arg = argv[i]
        i += 1
        name, eq, value = arg.partition('=')
        if name == '--help' and not eq:
            sys.stdout.write(_HELP_TEXT)
            sys.stdout.flush()
            sys.exit(common.EXIT_OK)
        if name in ('--config', '--mesh'):
            if name in values:
                _usage_error(f'{name} を 2 回渡した', f'{name} は 1 回だけ渡す')
            if eq:
                values[name] = value
            elif i < len(argv):
                values[name] = argv[i]
                i += 1
            else:
                _usage_error(f'{name} の値が無い', f'{name} の後に値を書く（{_HELP_CMD} で使い方を出す）')
        else:
            _usage_error(
                f'fetch_tiles の知らない引数: {shlex.quote(arg)}',
                f'使える引数は --config・--mesh・--help（{_HELP_CMD} で使い方を出す）',
            )
    config = values.get('--config')
    if config == '':
        _usage_error(f'--config の値が違う: {shlex.quote(config)}', '--config には空でないパスを渡す')
    return _Args(config=config, mesh=values.get('--mesh'))


def _retry_wait(n: int, retry_after: float | None) -> float | None:
    """n 回目の再試行の前の待ち（秒）。Retry-After が 1 回の待ちの上限を超えれば None（LLD 4.1.3）。"""
    exp = min(_FIRST_WAIT_S * _WAIT_FACTOR ** (n - 1), _WAIT_CAP_S)
    if retry_after is None:
        return exp
    if retry_after > _WAIT_CAP_S:
        return None
    return max(exp, retry_after)


def _parse_retry_after(value: str | None) -> float | None:
    """Retry-After の値を待ちの秒にする。読めなければ None（LLD 4.1.3）。"""
    if value is None:
        return None
    v = value.strip()
    if re.fullmatch(r'[0-9]+', v):
        d = v.lstrip('0') or '0'
        if len(d) >= 19:
            return math.inf
        return float(int(d))
    when = _parse_http_date(v)
    if when is None:
        return None
    return max(0.0, when - time.time())


def _parse_http_date(value: str | None) -> float | None:
    """HTTP の日付を UNIX 時刻の秒にする。読めなければ None（LLD 4.1.3）。"""
    if not value:
        return None
    try:
        when = email.utils.parsedate_to_datetime(value)
    except (TypeError, ValueError, IndexError, OverflowError):
        return None
    if when.tzinfo is None:
        when = when.replace(tzinfo=datetime.UTC)  # 時差の無い時刻（-0000）は UTC
    return when.timestamp()


def mesh_tile_range(mesh: str, z: int) -> tuple[int, int, int, int]:
    """1 次メッシュの取得範囲 (x_min, x_max, y_min, y_max)。両端を含む（LLD 2.4 の「メッシュの取得範囲の決まり」）。"""
    (s, w), (n, e) = common.mesh_to_latlon(mesh)
    x_min, y_min = common.latlon_to_tile(n, w, z)
    x_e, y_max = common.latlon_to_tile(s, e, z)
    x_max = x_e - 1 if ((x_e / 2**z) * 360) - 180 == e else x_e
    return x_min, x_max, y_min, y_max


def _cache_path(tiles_dir: str, kind: str, tile: tuple[int, int]) -> str:
    """キャッシュのパス（LLD 4.1.2）。"""
    service, z = _KINDS[kind]
    x, y = tile
    return os.path.join(tiles_dir, service, str(z), str(x), f'{y}.png')


def main() -> None:
    """起動口（LLD 4.1.3 の main）。"""


if __name__ == '__main__':
    main()
