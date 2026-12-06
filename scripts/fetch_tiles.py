"""CMP2 タイル取得（LLD 4.1）。国土地理院のタイルサーバーから標高タイル（DEM10b と DEM5a〜5c）を
取得してキャッシュに置き、取得を終えたメッシュを取得完了の記録に残す。"""
# trace: LLD-fetch_tiles
import contextlib
import datetime
import email.utils
import errno
import functools
import http.client
import math
import os
import queue
import re
import select
import shlex
import ssl
import stat
import subprocess
import sys
import threading
import time
import urllib.parse
from collections.abc import Callable, Iterable, Iterator, Mapping, Sequence
from dataclasses import dataclass
from typing import IO, NoReturn, cast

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


def _reason(e: OSError) -> str:
    """メッセージの {reason}（LLD 4.1.3 の前置き。OSError の strerror、無ければ str(e)）。"""
    return e.strerror or str(e)


def _cmp1(kind: str, path: str = '') -> str:
    """CMP1 の出力が足りないか壊れているときの案内。

    LLD 4.1.4 の {cmp1}（missing）・{cmp1_rebuild}（rebuild）・{cmp1_check}（check）・{cmp1_list}（list）。
    """
    pb = f'venv/bin/python3 scripts/preprocess_boundaries.py{_config_opt}'
    redo = '（作り直すと取得完了の記録も消えるので、取得は日本全土をやり直す）'
    if kind == 'missing':
        return f'{pb} を起動して正常に終えてから、もう一度起動する'
    if kind == 'rebuild':
        return f'{pb} --rebuild を起動して正常に終えてから、もう一度起動する{redo}'
    if kind == 'check':
        return (
            f'{path} の読み取りの権限と、通常のファイルかを確かめて直してから、もう一度起動する'
            f'（直せないときは {pb} --rebuild で作り直す。'
            '作り直すと取得完了の記録も消えるので、取得は日本全土をやり直す）'
        )
    return (
        '権限か種類（ディレクトリなど）が原因で読めないときは、それを直してから、もう一度起動する。'
        '無いか、中身が壊れている（UTF-8 として読めない、4 桁の数字でない行がある）ときは、'
        f'{pb} --rebuild を起動して正常に終えてから、もう一度起動する{redo}'
    )


def _cmp1_action() -> str:
    """北方領土除外メッシュリストの R1〜R3 の案内（LLD 4.1.4 の {cmp1_list}）。"""
    return _cmp1('list')


def _stop_error(what: str, action: str) -> NoReturn:
    common.log_error(what, action)
    sys.exit(common.EXIT_ERROR)


def _open_input(path: str, mode: str, **kwargs) -> IO:
    """ローカルの入力ファイルを開く（LLD 2.3「入力ファイルの開き方」の 3・4。2.1 の同名の関数と同じ形）。

    名前付きパイプでも待たないよう O_NONBLOCK で開き、fstat で種類を見る。ディレクトリと通常のファイルでない
    ものは、記述子を閉じてから IsADirectoryError・OSError(EINVAL) を上げる。呼ぶ側は with で閉じる。
    """
    fd = os.open(path, os.O_RDONLY | os.O_NONBLOCK | os.O_CLOEXEC)
    owned = False  # ファイルオブジェクトに渡したら真。渡す前に止まったとき（シグナルを含む）だけ閉じる
    try:
        st = os.fstat(fd)
        if stat.S_ISDIR(st.st_mode):
            raise IsADirectoryError(errno.EISDIR, os.strerror(errno.EISDIR), path)
        if not stat.S_ISREG(st.st_mode):
            raise OSError(errno.EINVAL, '通常のファイルでない', path)
        f = os.fdopen(fd, mode, **kwargs)
        owned = True
        return f
    finally:
        if not owned:
            try:
                os.close(fd)
            except OSError:
                pass


def _split_lines(data: bytes) -> list[bytes]:
    """最後の b'\\n' を 1 つ除いてから行に分ける（空のバイト列は呼ぶ側で扱う）。"""
    if data.endswith(b'\n'):
        data = data[:-1]
    return data.split(b'\n')


def read_excluded_tiles(path: str) -> set[tuple[int, int]]:
    """北方領土除外タイルリストを読む（LLD 4.1.3 の read_excluded_tiles）。"""
    try:
        with _open_input(path, 'rb') as f:
            data = f.read()
    except (FileNotFoundError, NotADirectoryError):
        _stop_error(f'北方領土除外タイルリストが無い: {path}', _cmp1('missing'))
    except OSError as e:
        _stop_error(f'北方領土除外タイルリストを読めない: {path}: {_reason(e)}', _cmp1('check', path))
    tiles: set[tuple[int, int]] = set()
    if not data:
        return tiles
    for line_no, line in enumerate(_split_lines(data), 1):
        m = re.fullmatch(rb'([0-9]{1,5}) ([0-9]{1,5})', line)
        if m is None or int(m.group(1)) >= 2**15 or int(m.group(2)) >= 2**15:
            shown = line.decode('utf-8', 'backslashreplace')
            _stop_error(
                f'北方領土除外タイルリストの書式が違う: {path}: {line_no} 行目が「x y」の形でない: {shown}',
                _cmp1('rebuild'),
            )
        tiles.add((int(m.group(1)), int(m.group(2))))
    return tiles


def check_c1_version_record(boundaries_dir: str) -> None:
    """CMP1 の版の記録があるかだけを見る。中身は読まない（LLD 4.1.3 の check_c1_version_record）。"""
    path = os.path.join(boundaries_dir, _C1_VERSION_NAME)
    try:
        st = os.stat(path)
    except (FileNotFoundError, NotADirectoryError):
        st = None
    except OSError as e:
        _stop_error(
            f'行政区域前処理の版の記録を確かめられない: {path}: {_reason(e)}',
            f'{path} とその親のディレクトリの権限、シンボリックリンクならその先を確かめて直してから、もう一度起動する',
        )
    if st is None or not stat.S_ISREG(st.st_mode):
        _stop_error(f'行政区域前処理の版の記録が無い（行政区域前処理が正常に終わっていない）: {path}', _cmp1('missing'))


def _fc2(path: str, detail: str) -> NoReturn:
    _stop_error(
        f'取得完了の記録が読めないか、書式が違う: {path}: {detail}',
        f'{path} を消してから、venv/bin/python3 scripts/fetch_tiles.py{_config_opt} を --mesh なしで起動し直す'
        '（--mesh を付けると、記録はそのメッシュだけになる）',
    )


def read_fetch_record(path: str) -> set[str]:
    """取得完了の記録を読む（LLD 4.1.3 の read_fetch_record、LLD 2.3 の取得完了の記録の決まり）。"""
    try:
        with _open_input(path, 'rb') as f:
            data = f.read()
    except (FileNotFoundError, NotADirectoryError):
        return set()
    except OSError as e:
        _fc2(path, _reason(e))
    codes: set[str] = set()
    if not data:
        return codes
    for line_no, line in enumerate(_split_lines(data), 1):
        if not re.fullmatch(rb'[0-9]{4}', line):
            _fc2(path, f'{line_no} 行目が 4 桁の数字でない: {line.decode("utf-8", "backslashreplace")}')
        codes.add(line.decode('ascii'))
    return codes


def select_fetch_meshes(mesh_arg: set[str] | None, japan: set[str], nt_meshes: set[str]) -> set[str]:
    """取得の対象のメッシュを決める（LLD 4.1.3 の select_fetch_meshes）。"""
    if mesh_arg is None:
        return japan - nt_meshes
    targets: set[str] = set()
    for code in sorted(mesh_arg):
        if code not in japan:
            common.log_warning(
                f'--mesh のメッシュコードを飛ばした（日本全土1次メッシュコードリストに無い）: {code}',
                f'日本全土1次メッシュコードリスト {_JAPAN_MESH_LIST_PATH} にあるコードを渡す'
                '（残りのメッシュは続けて取得する）',
            )
        elif code in nt_meshes:
            common.log_warning(
                f'--mesh のメッシュコードを飛ばした（北方領土除外メッシュ）: {code}',
                '北方領土除外メッシュは取得しない（隣のメッシュと共有する境目のタイルは、隣のメッシュの取得で取る）',
            )
        else:
            targets.add(code)
    return targets


def _range_tiles(mesh: str, z: int) -> set[tuple[int, int]]:
    """メッシュの取得範囲のタイル（位置）の集合。mesh_tile_range はモジュールの属性として引く。"""
    x_min, x_max, y_min, y_max = mesh_tile_range(mesh, z)
    return {(x, y) for x in range(x_min, x_max + 1) for y in range(y_min, y_max + 1)}


def _halve(tiles: set[tuple[int, int]]) -> set[tuple[int, int]]:
    """ズーム 15 の位置をズーム 14 のタイルにする。"""
    return {(x // 2, y // 2) for (x, y) in tiles}


def list_fetch_tiles(
    meshes: set[str], nt_tiles: set[tuple[int, int]]
) -> tuple[set[tuple[int, int]], set[tuple[int, int]]]:
    """取得する DEM10b のタイルとズーム 15 のタイルの位置（LLD 4.1.3 の list_fetch_tiles）。"""
    dem10b: set[tuple[int, int]] = set()
    positions: set[tuple[int, int]] = set()
    for mesh in meshes:
        dem10b |= _range_tiles(mesh, 14)
        positions |= _range_tiles(mesh, 15)
    return dem10b - _halve(nt_tiles), positions - nt_tiles


def _stale_in_zoom(
    japan: set[str], nt_meshes: set[str], first: set[tuple[int, int]], z: int
) -> set[tuple[int, int]]:
    """古いキャッシュのタイルの ① と ② の和（LLD 4.1.3 の list_stale_tiles の 1・2）。"""
    keep = [mesh_tile_range(mesh, z) for mesh in japan - nt_meshes]
    stale = set(first)
    for mesh in japan & nt_meshes:
        for x, y in _range_tiles(mesh, z):
            if not any(x0 <= x <= x1 and y0 <= y <= y1 for x0, x1, y0, y1 in keep):
                stale.add((x, y))
    return stale


def list_stale_tiles(
    japan: set[str], nt_meshes: set[str], nt_tiles: set[tuple[int, int]]
) -> dict[str, set[tuple[int, int]]]:
    """消す古いキャッシュのタイル（LLD 4.1.3 の list_stale_tiles）。日本全土のタイルの集合は作らない。"""
    z15 = _stale_in_zoom(japan, nt_meshes, nt_tiles, 15)
    z14 = _stale_in_zoom(japan, nt_meshes, _halve(nt_tiles), 14)
    return {'DEM10b': z14, 'DEM5a': set(z15), 'DEM5b': set(z15), 'DEM5c': set(z15)}


def find_sea_positions(
    positions: set[tuple[int, int]],
    dem10b_tiles: set[tuple[int, int]],
    notfound: set[tuple[int, int]],
    meshes: set[str],
    nt_tiles: set[tuple[int, int]],
) -> tuple[set[tuple[int, int]], list[tuple[str, int, int]]]:
    """海の位置と、メッシュごとの判定対象と海の位置の数（LLD 4.1.3 の find_sea_positions）。"""
    sea = {
        (x, y)
        for (x, y) in positions
        if all((x // 2 + dx, y // 2 + dy) in notfound for dx in (-1, 0, 1) for dy in (-1, 0, 1))
    }
    lines = []
    for mesh in sorted(meshes):
        judged = _range_tiles(mesh, 15) - nt_tiles
        lines.append((mesh, len(judged), len(judged & sea)))
    return sea, lines


def _cache_path(tiles_dir: str, kind: str, tile: tuple[int, int]) -> str:
    """キャッシュのパス（LLD 4.1.2）。"""
    service, z = _KINDS[kind]
    x, y = tile
    return os.path.join(tiles_dir, service, str(z), str(x), f'{y}.png')


def _remove_quietly(path: str) -> None:
    try:
        os.remove(path)
    except OSError:
        pass


def _tf1(path: str, e: OSError) -> NoReturn:
    _stop_error(
        f'取得完了の記録を書けない: {path}: {_reason(e)}',
        f'ディスクの空きと {os.path.dirname(path)} の権限を確かめてから {_rerun} を起動し直す'
        '（記録はこの書き換えの前の内容のまま）',
    )


def remove_from_record(path: str, record: set[str], meshes: set[str], mesh_given: bool) -> set[str]:
    """取得完了の記録から今回の対象のメッシュを外して書き直す（LLD 4.1.3 の remove_from_record）。"""
    kept = record - meshes if mesh_given else set()
    write_fetch_record(path, kept)
    return kept


def write_fetch_record(path: str, codes: set[str]) -> None:
    """取得完了の記録を一時ファイルに書いてから置き換える（LLD 4.1.3 の write_fetch_record、LLD 2.3）。"""
    try:
        os.makedirs(os.path.dirname(path), exist_ok=True)
    except OSError as e:
        _tf1(os.path.dirname(path), e)
    tmp = path + '.tmp'
    try:
        with open(tmp, 'w', encoding='utf-8', newline='\n') as f:
            f.write(''.join(f'{c}\n' for c in sorted(codes)))
            f.flush()
            os.fsync(f.fileno())
    except OSError as e:
        _remove_quietly(tmp)
        _tf1(tmp, e)
    try:
        os.replace(tmp, path)
    except OSError as e:
        _remove_quietly(tmp)
        _tf1(path, e)


def delete_cached_tiles(tiles_by_kind: Mapping[str, Iterable[tuple[int, int]]], tiles_dir: str) -> dict[str, int]:
    """キャッシュのタイルを消し、消した数を返して _tally にも足す（LLD 4.1.3 の delete_cached_tiles）。"""
    deleted = dict.fromkeys(_KIND_ORDER, 0)
    for kind in _KIND_ORDER:
        if kind not in tiles_by_kind:
            continue
        for tile in sorted(tiles_by_kind[kind]):
            path = _cache_path(tiles_dir, kind, tile)
            try:
                os.remove(path)
            except FileNotFoundError:
                continue
            except OSError as e:
                _stop_error(
                    f'標高タイルのキャッシュを消せない: {path}: {_reason(e)}',
                    f'ディスクの空きと {os.path.dirname(path)} の権限を確かめてから {_rerun} を起動し直す',
                )
            deleted[kind] += 1
            _tally[kind]['削除'] += 1
    return deleted


def save_tile(body: bytes, last_modified: float, path: str) -> None:
    """タイルを一時ファイルに書き、mtime を付けてから置き換える（LLD 4.1.3 の save_tile）。失敗は OSError のまま。"""
    os.makedirs(os.path.dirname(path), exist_ok=True)
    tmp = path + '.tmp'
    try:
        with open(tmp, 'wb') as f:
            f.write(body)
            f.flush()
            os.fsync(f.fileno())
        os.utime(tmp, (last_modified, last_modified))
        os.replace(tmp, path)
    except OSError:
        _remove_quietly(tmp)
        raise


class _Gate:
    """ワーカーの間で共有する待ちと間隔の状態（LLD 4.1.2・4.1.3 の _Gate）。属性は cond を持って読み書きする。"""

    def __init__(self, interval_ms: int) -> None:
        self.cond = threading.Condition()
        self.interval_s = interval_ms / 1000
        self.next_start = 0.0
        self.pause_until = 0.0
        self.stopping = False

    def send(self, do_send: Callable[[], None], ready: Callable[[], bool] | None = None) -> bool | None:
        """始めてよくなるまで待ち、cond を持ったまま do_send() を呼んで真を返す。止まるなら呼ばずに偽。

        始めてよくなった時点で ready() が偽なら、do_send() を呼ばず next_start も進めずに None を返す
        （呼ぶ側は is で比べる。LLD 4.1.3 の _Gate の send）。
        """
        with self.cond:
            while True:
                if self.stopping:
                    return False
                now = time.monotonic()
                t = max(self.next_start, self.pause_until)
                if now >= t:
                    if ready is not None and not ready():
                        return None
                    try:
                        do_send()
                    finally:
                        self.next_start = time.monotonic() + self.interval_s
                    return True
                self.cond.wait(t - now)

    def pause(self, seconds: float) -> None:
        """429・503 の待ちのあいだ、全ワーカーに新しい要求を出させない。"""
        with self.cond:
            self.pause_until = max(self.pause_until, time.monotonic() + seconds)
            self.cond.notify_all()

    def sleep(self, seconds: float) -> bool:
        """そのワーカーだけが待つ。止まるなら待ちを切り上げて偽を返す。"""
        deadline = time.monotonic() + seconds
        with self.cond:
            while not self.stopping and time.monotonic() < deadline:
                self.cond.wait(deadline - time.monotonic())
            return not self.stopping

    def next_item[T](self, it: Iterator[T]) -> T | None:
        """止まっていなければ次の単位を返す。止まりの確かめと取り出しを stop と同じロックの中で行う。"""
        with self.cond:
            if self.stopping:
                return None
            return next(it, None)

    def stop(self) -> None:
        with self.cond:
            self.stopping = True
            self.cond.notify_all()

    def restart(self) -> None:
        """段の始めに止まりを解く（next_start と pause_until は引き継ぐ）。"""
        with self.cond:
            self.stopping = False


def _connection() -> tuple[http.client.HTTPConnection, str]:
    """スレッドの接続と、_BASE_URL のパスの部分（LLD 4.1.3 の fetch_one_tile の「接続」）。"""
    parts = urllib.parse.urlsplit(_BASE_URL)
    key = (parts.scheme, parts.hostname, parts.port)
    if getattr(_local, 'conn', None) is not None and getattr(_local, 'key', None) != key:
        _close_connection()
    conn = getattr(_local, 'conn', None)
    if conn is None:
        if parts.scheme == 'https':
            conn = http.client.HTTPSConnection(
                parts.hostname, parts.port, timeout=_TIMEOUT_S, context=ssl.create_default_context()
            )
        else:
            conn = http.client.HTTPConnection(parts.hostname, parts.port, timeout=_TIMEOUT_S)
        _local.conn = conn
        _local.key = key
    return conn, parts.path


def _read_or_drop(resp: http.client.HTTPResponse) -> None:
    """304・404 の本文を読み捨てる。失敗は無視して接続を捨てる。"""
    try:
        resp.read()
    except (OSError, http.client.HTTPException):
        _close_connection()
        return
    if resp.will_close:
        _close_connection()


def _connection_ready(conn: http.client.HTTPConnection) -> bool:
    """送ってよいか（LLD 4.1.3 の fetch_one_tile の 2 の 2 の ready）。

    接続が無いか、使っていない keep-alive の接続にサーバーが切断か想定外のデータを送ったときは偽。
    TLS 1.3 では、手順の後にサーバーが送るセッションチケットが、切断でないのに読める状態になる
    （読むと捨てられる）ので、TLS は読める状態のときに 1 バイト読んで、切断（空）と見分ける。
    """
    sock = conn.sock
    if sock is None:
        return False
    if not select.select([sock], [], [], 0)[0]:
        return True
    if not isinstance(sock, ssl.SSLSocket):
        return False
    timeout = sock.gettimeout()
    try:
        sock.settimeout(0.0)
        sock.recv(1)
    except (ssl.SSLWantReadError, BlockingIOError):
        return True
    except OSError:
        return False
    finally:
        with contextlib.suppress(OSError):
            sock.settimeout(timeout)
    return False


def fetch_one_tile(kind: str, tile: tuple[int, int], path: str, user_agent: str, gate: _Gate) -> str | _Stop | None:
    """1 枚のタイルを要求する（LLD 4.1.3 の fetch_one_tile）。ワーカーのスレッドで動き、キャッシュは消さない。"""
    service, z = _KINDS[kind]
    x, y = tile
    tail = f'/{service}/{z}/{x}/{y}.png'
    url = f'{_BASE_URL}{tail}'
    headers = {'User-Agent': user_agent}
    try:
        st = os.stat(path)
    except FileNotFoundError:
        st = None
    except OSError as e:
        return _Stop('file', kind, tile, url, '', 0, path, _reason(e))
    if st is not None and not stat.S_ISREG(st.st_mode):
        return _Stop('file', kind, tile, url, '', 0, path, 'ファイルでない')
    has_ims = st is not None
    if has_ims:
        headers['If-Modified-Since'] = email.utils.formatdate(st.st_mtime, usegmt=True)

    retries = 0
    while True:
        conn, base_path = _connection()
        reconnected = False

        resp: http.client.HTTPResponse | None = None
        failure = None
        lm = None
        body = b''
        try:
            while True:
                do_send = functools.partial(conn.request, 'GET', base_path + tail, headers=headers)
                sent = gate.send(do_send, functools.partial(_connection_ready, conn))
                if sent is False:
                    return None
                if sent is True:
                    break
                if reconnected:
                    failure = '通信の失敗: 送る前に接続が切れた'
                    break
                if conn.sock is not None:
                    conn.close()
                conn.connect()
                reconnected = True
            if failure is None:
                resp = conn.getresponse()
                if resp.status == 200:
                    lm = _parse_http_date(resp.getheader('Last-Modified'))
                    if lm is None:
                        _close_connection()
                    else:
                        body = resp.read()
                        if resp.will_close:
                            _close_connection()
                elif resp.status in (304, 404):
                    _read_or_drop(resp)
                else:
                    _close_connection()
        except ssl.SSLCertVerificationError as e:
            _close_connection()
            detail = e.verify_message if e.verify_message is not None else 'SSLCertVerificationError'
            return _Stop('tls_verify', kind, tile, url, f'TLS の証明書の検証の失敗（{detail}）', retries)
        except TimeoutError:
            failure = f'タイムアウト（{int(_TIMEOUT_S)} 秒）'
        except (OSError, http.client.HTTPException) as e:
            failure = f'通信の失敗: {type(e).__name__}'
        finally:
            if resp is not None:
                # 状態とヘッダーは閉じた後も読める。will_close の応答は接続のソケットを持っているので、
                # これを閉じないと「接続を閉じて捨てる」が待ちのあいだ果たされない
                resp.close()
        if failure is not None:
            _close_connection()
            resp = None
            last = failure
        else:
            assert resp is not None
            s = resp.status
            last = _last_text(resp, has_ims)

            def stop(why: str, n: int = retries, last: str = last) -> _Stop:
                return _Stop(why, kind, tile, url, last, n)

            if s == 200:
                if lm is None:
                    return stop('no_last_modified')
                try:
                    save_tile(body, lm, path)
                except OSError as e:
                    return _Stop('file', kind, tile, url, last, retries, e.filename or path, _reason(e))
                return 'fetched'
            if s == 304:
                return 'unchanged' if has_ims else stop('unexpected')
            if s == 404:
                return 'missing'
            if not 500 <= s <= 599 and s != 429:
                return stop('immediate') if 400 <= s <= 499 else stop('unexpected')

        retries += 1
        if retries > _MAX_RETRIES:
            return _Stop('retry_exceeded', kind, tile, url, last, _MAX_RETRIES)
        ra = _parse_retry_after(resp.getheader('Retry-After')) if resp is not None else None
        wait = _retry_wait(retries, ra)
        if wait is None:
            return _Stop('retry_after', kind, tile, url, last, retries - 1)
        if resp is not None and resp.status in (429, 503):
            gate.pause(wait)
        elif not gate.sleep(wait):
            return None


def _last_text(resp: http.client.HTTPResponse, has_ims: bool) -> str:
    """_Stop.last の文（LLD 4.1.3 の fetch_one_tile の「last の文」）。応答があるとき。"""
    s = resp.status
    text = f'HTTP {s}'
    retry_after = resp.getheader('Retry-After')
    if retry_after is not None:
        text += f'（Retry-After: {retry_after}）'
    location = resp.getheader('Location')
    if 300 <= s <= 399 and location is not None:
        text += f'（Location: {location}）'
    if s == 304 and not has_ims:
        text += '（If-Modified-Since を付けていない要求）'
    if s == 200:
        raw = resp.getheader('Last-Modified')
        if _parse_http_date(raw) is None:
            text += f'（Last-Modified: {raw if raw is not None else "なし"}）'
    return text


def _run_pool[T](
    items: Sequence[T],
    work: Callable[[T, _Gate], tuple[object | None, _Stop | None, bool]],
    max_parallel: int,
    interval_ms: int,
    what: str,
    on_done: Callable[[T, object], None],
) -> _Stop | None:
    """ワーカーのスレッドで items を work に掛け、結果をメインのスレッドで受け取る（LLD 4.1.3 の _run_pool）。"""
    global _gate
    if not items:
        return None
    if _gate is None:
        _gate = _Gate(interval_ms)
    gate = _gate
    gate.restart()
    results: queue.Queue[tuple] = queue.Queue(maxsize=2 * max_parallel)
    it = iter(items)
    threads: list[threading.Thread] = []
    total = len(items)
    done = 0
    last_pct = 0
    first_stop: _Stop | None = None
    crash: BaseException | None = None

    def worker() -> None:
        try:
            try:
                while True:
                    item = gate.next_item(it)
                    if item is None:
                        break
                    res, stop, finished = work(item, gate)
                    if stop is not None:
                        gate.stop()  # 積む前にゲートを止める（put が待たされるあいだに新しい要求を出させない）
                        if res is not None:
                            results.put(('done', item, res, False))
                        results.put(('stop', stop))
                        break
                    if res is not None:
                        results.put(('done', item, res, finished))
                    if not finished:
                        break
            finally:
                _close_connection()
        except Exception as e:
            gate.stop()
            results.put(('crash', e))

    def receive(ev: tuple) -> None:
        nonlocal done, last_pct, first_stop, crash
        if ev[0] == 'done':
            _, item, res, finished = ev
            on_done(item, res)
            if finished:
                done += 1
                pct = done * 100 // total
                if pct > last_pct:
                    common.log_info(f'途中経過: {what} {done}/{total}（{pct}%）')
                    last_pct = pct
        elif ev[0] == 'stop':
            if first_stop is None:
                first_stop = ev[1]
        elif crash is None:
            crash = ev[1]

    def dead() -> bool:
        return all(t.ident is None or not t.is_alive() for t in threads)

    def collect() -> None:
        while True:
            was_dead = dead()
            while True:
                try:
                    ev = results.get_nowait()
                except queue.Empty:
                    break
                ok = False
                try:
                    receive(ev)
                    ok = True
                finally:
                    if not ok:
                        collect()  # 受け取りが例外で抜けたときだけ、残りの取り出しと終わりの待ちを続け直す
            if was_dead:
                return
            alive = [t for t in threads if t.ident is not None and t.is_alive()]
            if alive:
                alive[0].join(_PROGRESS_POLL_S)

    def finish() -> None:
        gate.stop()
        collect()

    try:
        try:
            for _ in range(min(max_parallel, total)):
                t = threading.Thread(target=worker, daemon=True)
                threads.append(t)
                t.start()
            while True:
                was_dead = dead()
                try:
                    ev = results.get(timeout=_PROGRESS_POLL_S)
                except queue.Empty:
                    if was_dead:
                        break
                    continue
                receive(ev)
        finally:
            finish()
    finally:
        finish()
    if crash is not None:
        raise crash  # ワーカーの例外をメインのスレッドで上げ直す（G7 と Traceback）
    return first_stop


_RESULT_NAMES = {'fetched': '取得', 'unchanged': '変更なし', 'missing': '未整備'}

_WHY_TEXTS = {
    'retry_exceeded': '再試行の上限を超えた',
    'immediate': '再試行しない応答',
    'unexpected': '想定外の応答',
}


def _report_stop(stop: _Stop) -> NoReturn:
    """止まる要因を TG1・TG2・TG3・TF2 で出して止まる（LLD 4.1.3 の download_tiles の後の _report_stop）。"""
    service, z = _KINDS[stop.kind]
    x, y = stop.tile
    tile = f'{stop.kind} {z}/{x}/{y}'
    if stop.why == 'no_last_modified':
        _stop_error(
            f'HTTP 200 の応答に Last-Modified が無いか読めない: {tile}（{stop.url}）: {stop.last}',
            f'提供元の更新日を得られないので取得を止めた。時間をおいて {_rerun} を起動し直し、'
            '続くなら提供元の応答の変化を確かめる（開発者に知らせる）',
        )
    if stop.why == 'tls_verify':
        _stop_error(
            f'標高タイルの取得を止めた（TLS の証明書を確かめられない）: {tile}（{stop.url}）: {stop.last}、'
            f'再試行 {stop.retries} 回',
            f'OS の時刻と CA 証明書（Debian では ca-certificates）を確かめてから {_rerun} を起動し直す。'
            '途中に通信を検査する装置（プロキシなど）があれば、その設定も確かめる'
            '（取得済みのタイルは残っていて、起動し直すと If-Modified-Since で更新のあったタイルだけを取り直す）'
            '。直らなければ、上の URL と失敗の理由を、通信を検査する装置の管理者か取得元に伝える',
        )
    if stop.why == 'file':
        path = stop.path or ''
        _stop_error(
            f'標高タイルのキャッシュを読み書きできない: {path}: {stop.reason}',
            f'ディスクの空きと {os.path.dirname(path)} の権限を確かめてから {_rerun} を起動し直す',
        )
    if stop.why == 'retry_after':
        why = f'Retry-After が 1 回の待ちの上限の {int(_WAIT_CAP_S)} 秒を超えた'
    else:
        why = _WHY_TEXTS[stop.why]
    _stop_error(
        f'標高タイルの取得を止めた（{why}）: {tile}（{stop.url}）: 最後の応答 {stop.last}、再試行 {stop.retries} 回',
        f'時間をおいて {_rerun} を起動し直す（取得済みのタイルは残っていて、'
        '起動し直すと If-Modified-Since で更新のあったタイルだけを取り直す）',
    )


def download_tiles(
    tiles: set[tuple[int, int]], tiles_dir: str, max_parallel: int, interval_ms: int, user_agent: str
) -> tuple[dict[str, int], set[tuple[int, int]]]:
    """DEM10b のタイルを取得する（LLD 4.1.3 の download_tiles）。404 のキャッシュはここでは消さない。"""
    counts = {'取得': 0, '変更なし': 0, '未整備': 0}
    notfound: set[tuple[int, int]] = set()

    def work(tile: tuple[int, int], gate: _Gate) -> tuple[object | None, _Stop | None, bool]:
        r = fetch_one_tile('DEM10b', tile, _cache_path(tiles_dir, 'DEM10b', tile), user_agent, gate)
        if isinstance(r, str):
            return r, None, True
        if r is None:
            return None, None, False
        return None, r, False

    def on_done(tile: tuple[int, int], res: object) -> None:
        name = _RESULT_NAMES[str(res)]
        counts[name] += 1
        _tally['DEM10b'][name] += 1
        if res == 'missing':
            notfound.add(tile)

    stop = _run_pool(sorted(tiles), work, max_parallel, interval_ms, 'DEM10b のタイル', on_done)
    if stop is not None:
        _report_stop(stop)
    return counts, notfound


def check_dem10b_meshes(
    meshes: set[str], dem10b_tiles: set[tuple[int, int]], notfound: set[tuple[int, int]], tiles_dir: str
) -> int:
    """取得範囲の DEM10b がすべて 404 のメッシュがあれば TD1 で止まり、無ければ 404 のキャッシュを消す。"""
    bad = []
    for mesh in sorted(meshes):
        mine = _range_tiles(mesh, 14) & dem10b_tiles
        if mine and mine <= notfound:
            bad.append(f'{mesh}（{len(mine)} 枚）')
    if bad:
        _stop_error(
            f'取得範囲の DEM10b のタイルがすべて未整備（HTTP 404）のメッシュがある: {"、".join(bad)}',
            f'取得の誤りが疑われる。時間をおいて {_rerun} を起動し直し、続けて 404 になるなら提供元の状態を確かめる',
        )
    return delete_cached_tiles({'DEM10b': notfound}, tiles_dir)['DEM10b']



def download_dem5(
    positions: set[tuple[int, int]],
    sea: set[tuple[int, int]],
    tiles_dir: str,
    max_parallel: int,
    interval_ms: int,
    user_agent: str,
) -> tuple[dict[str, dict[str, int]], int]:
    """海でない位置で DEM5a・5b・5c を順に取得する（LLD 4.1.3 の download_dem5）。海の位置は要求しない。"""
    counts = {kind: {'取得': 0, '変更なし': 0, '未整備': 0, '404 で削除': 0, '下位で削除': 0} for kind in _DEM5_KINDS}

    def work(pos: tuple[int, int], gate: _Gate) -> tuple[object | None, _Stop | None, bool]:
        results: list[tuple[str, str]] = []
        for kind in _DEM5_KINDS:
            r = fetch_one_tile(kind, pos, _cache_path(tiles_dir, kind, pos), user_agent, gate)
            if isinstance(r, _Stop):
                return results or None, r, False
            if r is None:
                return results or None, None, False
            results.append((kind, r))
            if r != 'missing':
                return results, None, True
        return results, None, True

    def on_done(pos: tuple[int, int], res: object) -> None:
        results = cast(list[tuple[str, str]], res)
        for kind, r in results:
            name = _RESULT_NAMES[r]
            counts[kind][name] += 1
            _tally[kind][name] += 1
        missing = [kind for kind, r in results if r == 'missing']
        if missing:
            deleted = delete_cached_tiles({kind: [pos] for kind in missing}, tiles_dir)
            for kind in missing:
                counts[kind]['404 で削除'] += deleted[kind]
        last_kind, last = results[-1]
        lower = _DEM5_KINDS[_DEM5_KINDS.index(last_kind) + 1 :]
        if last in ('fetched', 'unchanged') and lower:  # 途中で切り上げた位置（最後が missing）では呼ばない
            deleted = delete_cached_tiles({kind: [pos] for kind in lower}, tiles_dir)
            for kind in lower:
                counts[kind]['下位で削除'] += deleted[kind]

    stop = _run_pool(sorted(positions - sea), work, max_parallel, interval_ms, 'DEM5 の位置', on_done)
    if stop is not None:
        _report_stop(stop)
    return counts, len(sea)


def _software_version() -> tuple[str, str | None]:
    """User-Agent に入れる版を git から取る（LLD 4.1.3 の build_user_agent の後の _software_version）。"""
    try:
        done = subprocess.run(
            ['git', '-C', _SOURCE_ROOT, 'describe', '--tags', '--dirty', '--always'],
            stdin=subprocess.DEVNULL,
            capture_output=True,
            text=True,
            timeout=10,
        )
    except FileNotFoundError:
        return 'unknown', 'git が無い'
    except (OSError, subprocess.TimeoutExpired) as e:
        return 'unknown', 'git describe を起動できない: ' + str(e).split('\n', 1)[0]
    if done.returncode != 0:
        return 'unknown', f'git describe の終了コード {done.returncode}'
    s = done.stdout.strip()
    if not re.fullmatch(r'[0-9A-Za-z._+-]+', s):
        return 'unknown', 'git describe の出力が版の形でない'
    return s, None


def build_user_agent(user_agent_email: str) -> str:
    """User-Agent の文字列（LLD 4.1.3 の build_user_agent）。版を取れなければ TW3 を出して unknown にする。"""
    version, problem = _software_version()
    if problem is not None:
        common.log_warning(
            f'User-Agent に入れる版を git から取れない: {problem}',
            '版を unknown にして取得を続ける。ソースツリーが git の作業ツリーで、git のコマンドを使えるかを確かめる',
        )
    return f'{_TOOL_NAME}/{version} (mailto:{user_agent_email})'


def _kind_lines() -> list[str]:
    """要約の種別ごとの 4 行（_tally の値）。"""
    return [
        f'{kind}: 取得 {t["取得"]}、変更なし {t["変更なし"]}、未整備 {t["未整備"]}、削除 {t["削除"]}'
        for kind in _KIND_ORDER
        for t in (_tally[kind],)
    ]


def _summary(
    completed: bool,
    outcome: str | None,
    targets: set[str],
    removing: bool,
    removed: bool,
    sea_lines: list[tuple[str, int, int]],
    sea_skipped: int,
) -> str:
    """結果の要約（LLD 4.1.4 の TL4〜TL6）。1 回の log_info に渡す文。"""
    if completed and outcome == 'empty':
        lines = [
            '結果の要約: 対象のメッシュが 0 件なので取得しなかった（取得完了の記録は変えていない）',
            *_kind_lines(),
        ]
    elif completed:
        lines = [
            f'結果の要約: タイルの取得を終えた（取得完了の記録はこの後に書く）。対象のメッシュ {len(targets)} 件',
            *_kind_lines(),
            f'海として DEM5 を要求しなかった位置: {sea_skipped}',
        ]
        for mesh, judged, sea_n in sea_lines:
            ratio = f'{sea_n * 100 / judged:.1f}%' if judged else '-'
            lines.append(f'海の位置: {mesh} 判定対象 {judged}、海 {sea_n}、割合 {ratio}')
    else:
        lines = [f'結果の要約: 途中で止まった（{_stage}）。終えた分:', *_kind_lines()]
        if removed:
            lines.append('今回の対象のメッシュは取得完了の記録から外したまま（起動し直して正常に終えると記録に戻る）')
        elif removing:
            lines.append(
                '今回の対象のメッシュを取得完了の記録から外す段に入った後に止まった'
                '（外れていても、起動し直して正常に終えると記録に戻る）'
            )
    return '\n'.join(lines)


def main() -> None:
    """起動口（LLD 4.1.3 の main）。"""
    global _config_opt, _rerun, _tally, _stage
    start = common.StartTime.now()
    args = _parse_args(sys.argv[1:])
    mesh_arg = common.read_mesh_arg(args.mesh) if args.mesh is not None else None
    config_path = common.DEFAULT_CONFIG_PATH if args.config is None else args.config
    config = common.load_config(
        config_path,
        ('data_dir', 'log_dir', 'max_parallel', 'interval_ms', 'user_agent_email'),
        ('data_dir', 'user_agent_email'),
    )
    data_dir = config.values['data_dir'].value
    log_dir = config.values['log_dir'].value
    max_parallel = config.values['max_parallel'].value
    interval_ms = config.values['interval_ms'].value
    boundaries_dir = os.path.join(data_dir, 'boundaries')
    tiles_dir = os.path.join(data_dir, 'tiles')
    common.acquire_lock(data_dir)
    common.start_log(log_dir, config, 'fetch_tiles', sys.argv[1:], start)
    _config_opt = f' --config {shlex.quote(config.path)}' if args.config is not None else ''
    _rerun = f'venv/bin/python3 scripts/fetch_tiles.py{_config_opt}'
    if args.mesh is not None:
        shown = args.mesh if re.fullmatch(r'[0-9]{4}', args.mesh) else os.path.abspath(args.mesh)
        _rerun += f' --mesh {shlex.quote(shown)}'
    _tally = {kind: {'取得': 0, '変更なし': 0, '未整備': 0, '削除': 0} for kind in _KIND_ORDER}
    _stage = '入力の読み込み'

    completed = False
    code = common.EXIT_OK
    outcome: str | None = None
    targets: set[str] = set()
    removing = False
    removed = False
    sea_lines: list[tuple[str, int, int]] = []
    sea_skipped = 0
    record_path = ''
    kept: set[str] = set()
    try:
        japan = common.read_mesh_list_file(_JAPAN_MESH_LIST_PATH, None)
        nt_meshes = common.read_mesh_list_file(os.path.join(boundaries_dir, _NT_MESHES_NAME), _cmp1_action())
        nt_tiles = read_excluded_tiles(os.path.join(boundaries_dir, _NT_TILES_NAME))
        check_c1_version_record(boundaries_dir)
        record_path = common.fetch_record_path(data_dir)
        record = read_fetch_record(record_path)
        targets = select_fetch_meshes(mesh_arg, japan, nt_meshes)
        codes = ''.join(f' {code}' for code in sorted(targets))
        common.log_info(f'対象のメッシュ {len(targets)} 件' + (f':{codes}' if targets else ''))
        if not targets:
            _stage = '古いキャッシュの削除'
            delete_cached_tiles(list_stale_tiles(japan, nt_meshes, nt_tiles), tiles_dir)
            outcome = 'empty'
            completed = True
        else:
            _stage = '取得の準備'
            dem10b, positions = list_fetch_tiles(targets, nt_tiles)
            removing = True
            kept = remove_from_record(record_path, record, targets, mesh_arg is not None)
            removed = True
            _stage = '古いキャッシュの削除'
            delete_cached_tiles(list_stale_tiles(japan, nt_meshes, nt_tiles), tiles_dir)
            user_agent = build_user_agent(config.values['user_agent_email'].value)
            common.log_info(f'User-Agent: {user_agent}')
            _stage = 'DEM10b の取得'
            _, notfound = download_tiles(dem10b, tiles_dir, max_parallel, interval_ms, user_agent)
            _stage = 'DEM10b の検査'
            check_dem10b_meshes(targets, dem10b, notfound, tiles_dir)
            sea, sea_lines = find_sea_positions(positions, dem10b, notfound, targets, nt_tiles)
            _stage = 'DEM5 の取得'
            _, sea_skipped = download_dem5(positions, sea, tiles_dir, max_parallel, interval_ms, user_agent)
            outcome = 'fetched'
            completed = True
    finally:
        common.log_info(_summary(completed, outcome, targets, removing, removed, sea_lines, sea_skipped))
    if outcome == 'fetched':
        write_fetch_record(record_path, kept | targets)
    sys.exit(code)


if __name__ == '__main__':
    main()
