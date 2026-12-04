"""findsummits の共通部品（LLD 2.1）。標準ライブラリだけを使う。"""

# trace: LLD-common

import math
import os
import re
import sys
import time
from dataclasses import dataclass
from datetime import datetime
from typing import NamedTuple, TextIO

# 終了コード（HLD 2.5.1）
EXIT_OK = 0
EXIT_ERROR = 1
EXIT_USAGE = 2
EXIT_UNRESOLVED = 3
EXIT_DEFECT = 4

# ファイルの名前（LLD 2.3。bash の run_pipeline と同じ値）
_LOCK_NAME = 'findsummits.lock'
_FETCH_RECORD_NAME = 'fetch_complete.txt'

# ソースツリーのパス
_SOURCE_ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
DEFAULT_CONFIG_PATH = os.path.join(_SOURCE_ROOT, 'params', 'config.ini')
_EXAMPLE_CONFIG_PATH = os.path.join(_SOURCE_ROOT, 'params', 'config.ini.example')


@dataclass(frozen=True)
class ConfigValue:
    """設定の 1 つの値。value は None なら未設定。from_file はファイルに書いてあった値かどうか。"""

    value: int | str | None
    from_file: bool


@dataclass(frozen=True)
class Config:
    """load_config の結果。path は設定ファイルの絶対パス。"""

    path: str
    values: dict[str, ConfigValue]


@dataclass(frozen=True)
class StartTime:
    """プログラムの起動の時刻。wall は時差付きのローカル時刻、mono は所要時間を測る単調時計。"""

    wall: datetime
    mono: float

    @classmethod
    def now(cls) -> 'StartTime':
        return cls(wall=datetime.now().astimezone(), mono=time.monotonic())


class LogWriteError(BaseException):
    """ログファイルに書けなくなった。Exception・OSError の子にしない（呼ぶ側の except に捕まらないため）。"""

    def __init__(self, path: str):
        super().__init__(path)
        self.path = path


class SignalStop(BaseException):
    """SIGINT・SIGTERM を受けた。"""

    def __init__(self, signum: int):
        super().__init__(signum)
        self.signum = signum


class _KeySpec(NamedTuple):
    """設定のキーの表の 1 行（LLD 2.1.2）。

    kind は 'path'・'int'・'email'・'alpha'。minimum・maximum は整数の範囲（None は下限・上限なし）。
    default が _DEFAULT_LOG_DIR のときは data_dir の値から求める（load_config）。
    """

    section: str
    key: str
    kind: str
    default: int | str | None
    range_text: str
    minimum: int | None = None
    maximum: int | None = None


_DEFAULT_LOG_DIR = '<data_dir>/logs'

_CONFIG_KEYS: tuple[_KeySpec, ...] = (
    _KeySpec('paths', 'data_dir', 'path', None, '絶対パス'),
    _KeySpec('paths', 'log_dir', 'path', _DEFAULT_LOG_DIR, '絶対パス'),
    _KeySpec('fetch', 'max_parallel', 'int', 8, '1 以上 16 以下の整数', 1, 16),
    _KeySpec('fetch', 'interval_ms', 'int', 0, '0 以上 5000 以下の整数', 0, 5000),
    _KeySpec(
        'fetch',
        'user_agent_email',
        'email',
        None,
        '空でなく、@ を含み、空白と ( ) を含まない連絡先のメールアドレス',
    ),
    _KeySpec('analysis', 'prominence_primary_m', 'int', 130, '100 以上の整数（18 桁まで）', 100, None),
    _KeySpec('analysis', 'activation_zone_drop_m', 'int', 25, '25', 25, 25),
    _KeySpec('analysis', 'delete_zone_max_drop_m', 'int', 250, '200 以上 300 以下の整数', 200, 300),
    _KeySpec('merge', 'prominence_final_m', 'int', 150, '150', 150, 150),
    _KeySpec('match', 'sota_geojson_version', 'int', None, '1 以上の整数（18 桁まで）', 1, None),
    _KeySpec('match', 'provisional_code_max_prefix', 'alpha', 'A', 'A〜Z の英大文字 1 字'),
    _KeySpec('match', 'unmatched_summit_threshold', 'int', 10, '0 以上の整数（18 桁まで）', 0, None),
)

CONFIG_KEY_NAMES: tuple[str, ...] = tuple(spec.key for spec in _CONFIG_KEYS)


def fetch_record_path(data_dir: str) -> str:
    """取得完了の記録のパスを返す。ファイルの有無は見ない。"""
    return os.path.join(data_dir, 'tiles', _FETCH_RECORD_NAME)


def mesh_to_latlon(mesh: str) -> tuple[tuple[float, float], tuple[float, float]]:
    """1 次メッシュコードを ((南端の緯度, 西端の経度), (北端の緯度, 東端の経度)) にする。範囲は見ない。"""
    if not re.fullmatch(r'[0-9]{4}', mesh):
        raise ValueError(f'メッシュコードは数字 4 字: {mesh!r}')
    aa = int(mesh[:2])
    bb = int(mesh[2:])
    south = (2 * aa) / 3
    north = (2 * (aa + 1)) / 3
    west = float(100 + bb)
    east = float(101 + bb)
    return (south, west), (north, east)


def latlon_to_tile(lat: float, lon: float, z: int) -> tuple[int, int]:
    """緯度経度を XYZ タイル番号 (x, y) にする。引数は検査しない。"""
    n = float(2**z)
    x = math.floor(((lon + 180) / 360) * n)
    r = (lat * math.pi) / 180
    y = math.floor(((1 - math.log(math.tan(r) + 1 / math.cos(r)) / math.pi) / 2) * n)
    return x, y


@dataclass
class _State:
    """モジュールの状態（LLD 2.1.2）。_state という 1 つのインスタンスで持つ。"""

    file: TextIO | None = None  # ログファイル
    path: str | None = None  # ログファイルの絶対パス
    program: str = ''
    start: StartTime | None = None
    broken: bool = False  # ログファイルに書けなくなった
    exit_code: int | None = None  # 記録した終了コード
    signum: int | None = None  # 受けたシグナル（_on_signal の 1 回目で入れる）
    lock_fd: int | None = None  # ロックファイルの記述子（閉じないために持つ）


_state = _State()


def _emit(lines: list[str], stream: TextIO, ignore_screen_errors: bool = False) -> None:
    """渡された全行を、改行で分けてから画面（stream）へ時刻なしで出して flush する。

    ログファイルへの書き込みは、ログを始めた後（start_log）の道で足す。
    """
    split = [part for line in lines for part in line.split('\n')]
    stream.write(''.join(f'{line}\n' for line in split))
    stream.flush()


def log_info(message: str) -> None:
    """message を標準出力に出す（改行があれば、分けたそれぞれが 1 行）。"""
    _emit([message], sys.stdout)


def log_warning(what: str, action: str) -> None:
    """`WARNING: {what}` と `対処: {action}` を標準エラー出力に出す。"""
    _emit([f'WARNING: {what}', f'対処: {action}'], sys.stderr)


def log_error(what: str, action: str) -> None:
    """`ERROR: {what}` と `対処: {action}` を標準エラー出力に出す。"""
    _emit([f'ERROR: {what}', f'対処: {action}'], sys.stderr)
