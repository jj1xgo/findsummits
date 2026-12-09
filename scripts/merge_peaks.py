"""per-mesh CSV を統合して merged_peak.csv を作る（LLD 7.2）。"""

# trace: LLD-merge_peaks

import csv
import errno
import math
import os
import re
import shlex
import stat
import sys
from collections.abc import Sequence
from dataclasses import dataclass
from typing import IO

import cmp5_common
import common

_SOURCE_ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
_JAPAN_MESH_LIST_PATH = os.path.join(_SOURCE_ROOT, 'params', 'mesh_list_japan.txt')
_LAND_PEAKS_PATH = os.path.join(_SOURCE_ROOT, 'params', 'land_highest_peaks.csv')
# per-mesh CSV の 10 列
_PEAK_CSV_COLUMNS = cmp5_common.MERGED_PEAK_ALL_COLUMNS[:10]
_LAND_HEADER = ('name', 'peak_lat', 'peak_lon')
_LAND_RADIUS_M = 30.0
# 海面確定の値（HLD 4.8.2 の 5）
_SEA_COL_ELEV = '0.00'
_SEA_COL_COORD = '0.00000000'
_SEA_COL_MARGIN = '-1'
_DECIMAL_RE = re.compile(r'[+-]?[0-9]+(\.[0-9]+)?')
_INTEGER_RE = re.compile(r'[+-]?[0-9]+')
_CONFIG_KEYS_USED = ('data_dir', 'log_dir', 'prominence_primary_m', 'prominence_final_m')

_RERUN = '止まったコマンドを同じ引数で起動し直す'

# モジュールの状態（LLD 7.2.2）
_config_opt: str = ''  # メッセージの {config_opt}
_replacing: bool = False  # merged_peak.csv の置き換えに入った
_land_count: int | None = None  # 読んで確かめ終えた陸地最高峰リストの件数


@dataclass(frozen=True)
class _Args:
    """起動の引数。"""

    config: str
    mesh_codes: set[str] | None
    check_land_peaks: bool


@dataclass(frozen=True)
class LandPeak:
    """陸地最高峰リストの 1 行。"""

    name: str
    peak_lat: str
    peak_lon: str
    line_no: int  # 記録の番号（見出しの記録が 1）
    path: str


@dataclass(frozen=True)
class PeakFile:
    """読む per-mesh CSV。"""

    path: str
    analysis_id: str
    is_normal: bool


@dataclass(frozen=True)
class PeakRow:
    """per-mesh CSV の 1 行。"""

    peak_lat: str
    peak_lon: str
    peak_elev: str
    col_lat: str
    col_lon: str
    col_elev: str
    prominence: str
    key_col_resolved: bool
    col_margin_px: str
    analysis_id: str
    pixel: tuple[int, int]
    is_normal: bool


@dataclass
class PeakEntry:
    """ピークの表の値。"""

    rep: PeakRow
    normal_count: int = 0
    normal_unresolved: bool = False
    analysis_count: str = ''
    expected_count: str = ''
    stability: str = ''
    sea_fixed: bool = False


def _stop(what: str, action: str, code: int = common.EXIT_ERROR) -> None:
    """ERROR を出して止まる（戻らない）。"""
    common.log_error(what, action)
    sys.exit(code)


def _read_reason(e: OSError | UnicodeDecodeError) -> str:
    """読めないときのメッセージの {reason}。"""
    return 'UTF-8 として読めない' if isinstance(e, UnicodeDecodeError) else e.strerror or str(e)


def _redo() -> str:
    """メッセージの {redo}。_config_opt は main が決めるので、呼ぶたびに作る。"""
    return f'scripts/run_pipeline.sh{_config_opt} を --phase なしで起動して、フェーズ2 から通しでやり直す'


def _parse_args(argv: Sequence[str]) -> _Args:
    """起動の引数を読む。最初に見つけた誤り 1 つで EXIT_USAGE で止まる。"""
    values: dict[str, str] = {}
    check_land_peaks = False
    i = 0
    while i < len(argv):
        arg = argv[i]
        if arg not in ('--config', '--mesh', '--check-land-peaks'):
            _stop(
                f'merge_peaks の知らない引数: {shlex.quote(arg)}',
                'merge_peaks は run_pipeline が起動する内部の起動口。'
                '使える名前は --config・--mesh（値は次の引数で渡す）と --check-land-peaks（値をとらない）',
                common.EXIT_USAGE,
            )
        # 2 回目は、値の有無を見る前に誤りにする
        if arg in values or (arg == '--check-land-peaks' and check_land_peaks):
            _stop(f'{arg} を 2 回渡した', f'{arg} は 1 回だけ渡す', common.EXIT_USAGE)
        if arg == '--check-land-peaks':
            check_land_peaks = True
            i += 1
            continue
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
    if '--mesh' in values and check_land_peaks:
        _stop(
            '--mesh は --check-land-peaks と一緒に使えない',
            '陸地最高峰リストだけを確かめるときは --mesh を渡さない',
            common.EXIT_USAGE,
        )
    # ファイルを読むのは、引数の形の誤りを見た後
    mesh_codes = common.read_mesh_arg(values['--mesh']) if '--mesh' in values else None
    return _Args(config, mesh_codes, check_land_peaks)


def _check_cross(config: common.Config) -> None:
    """一次フィルタ閾値が最終フィルタ閾値より小さいことを確かめる（CX1）。"""
    primary = config.values['prominence_primary_m']
    final = config.values['prominence_final_m']
    if primary.value < final.value:
        return
    primary_source = 'ファイル' if primary.from_file else 'デフォルト'
    final_source = 'ファイル' if final.from_file else 'デフォルト'
    _stop(
        'プロミネンス一次フィルタ閾値が最終フィルタ閾値以上: '
        f'[analysis] prominence_primary_m = {primary.value}（{primary_source}）、'
        f'[merge] prominence_final_m = {final.value}（{final_source}）（{config.path}）',
        '[analysis] prominence_primary_m を [merge] prominence_final_m より小さくする'
        f'（100 以上 {final.value} 未満の整数）',
        common.EXIT_USAGE,
    )


def _land_unreadable(path: str, e: OSError | UnicodeDecodeError) -> None:
    """LP2 で止まる（戻らない）。"""
    _stop(
        f'陸地最高峰リストを読めない: {path}: {_read_reason(e)}',
        f'{path} の読み取りの権限と、UTF-8 で保存されていることを確かめてから、{_RERUN}',
    )


def _land_format_error(path: str, detail: str) -> None:
    """LP3 で止まる（戻らない）。"""
    _stop(
        f'陸地最高峰リストの書式が違う: {path}: {detail}',
        f'{path} を name,peak_lat,peak_lon の見出しと 1 行 1 件の形に直してから、{_RERUN}',
    )


def _check_land_row(path: str, line_no: int, record: list[str]) -> None:
    """陸地最高峰リストのデータの行を確かめる。最初に外れたもので LP3。"""
    if len(record) != len(_LAND_HEADER):
        _land_format_error(path, f'{line_no} 行目の列の数が {len(record)} で 3 でない')
    name, peak_lat, peak_lon = record
    if name == '':
        _land_format_error(path, f'{line_no} 行目の name が空')
    for column, value, axis in (('peak_lat', peak_lat, 'lat'), ('peak_lon', peak_lon, 'lon')):
        if not cmp5_common.is_valid_coord(value, axis):
            _land_format_error(path, f'{line_no} 行目の {column} が 座標として読めない: {value}')


def read_land_peaks(path: str) -> list[LandPeak]:
    """陸地最高峰リストをファイルの順に返す。誤りは LP1〜LP3 で止まる。"""
    global _land_count
    try:
        f = _open_input(path, 'r', encoding='utf-8-sig', newline='')
    except (FileNotFoundError, NotADirectoryError):
        _stop(f'陸地最高峰リストが無い: {path}', f'{path} を置いてから、{_RERUN}')
    except OSError as e:
        _land_unreadable(path, e)
    peaks: list[LandPeak] = []
    has_header = False
    line_no = 0
    with f:
        reader = csv.reader(f, strict=True)
        while True:
            line_no += 1
            try:
                record = next(reader, None)
            except (OSError, UnicodeDecodeError) as e:
                _land_unreadable(path, e)
            except csv.Error as e:
                _land_format_error(path, f'{line_no} 行目を CSV として読めない: {e}')
            if record is None:
                break
            if not record:  # 空行は見出しの前でも後でも飛ばす
                continue
            if not has_header:
                if record != list(_LAND_HEADER):
                    _land_format_error(path, f'見出しの行が name,peak_lat,peak_lon でない: {",".join(record)}')
                has_header = True
                continue
            _check_land_row(path, line_no, record)
            peaks.append(LandPeak(*record, line_no, path))
    if not has_header:
        _land_format_error(path, '見出しの行が無い')
    _land_count = len(peaks)
    return peaks


def _japan_list_guidance() -> str:
    """日本全土1次メッシュコードリストの R1〜R3 の案内。"""
    return (
        '日本全土1次メッシュコードリスト params/mesh_list_japan.txt をソースツリーの版に戻し、'
        f'venv/bin/python3 scripts/preprocess_boundaries.py{_config_opt} --rebuild を起動して正常に終えてから、'
        f'venv/bin/python3 scripts/fetch_tiles.py{_config_opt} を起動し'
        f'（作り直すと取得完了の記録も消えるので、取得は日本全土をやり直す）、{_redo()}'
    )


def _excluded_guidance() -> str:
    """北方領土除外メッシュリストの R1〜R3 の案内。"""
    return (
        f'権限か種類（ディレクトリなど）が原因で読めないときは、それを直してから、{_redo()}。'
        '無いか、中身が壊れている（UTF-8 として読めない、4 桁の数字でない行がある）ときは、'
        f'venv/bin/python3 scripts/preprocess_boundaries.py{_config_opt} --rebuild を起動して正常に終えてから、'
        f'venv/bin/python3 scripts/fetch_tiles.py{_config_opt} を起動し'
        f'（作り直すと取得完了の記録も消えるので、取得は日本全土をやり直す）、{_redo()}'
    )


def read_target_meshes(japan_path: str, nt_path: str) -> set[str]:
    """解析の対象のメッシュ（日本全土のリストから北方領土除外メッシュを引いたもの）を返す。"""
    japan = common.read_mesh_list_file(japan_path, _japan_list_guidance())
    excluded = common.read_mesh_list_file(nt_path, _excluded_guidance())
    return japan - excluded


def select_peak_csv_files(csv_dir: str, mesh_codes: set[str] | None) -> tuple[list[PeakFile], list[str], list[str]]:
    """読む per-mesh CSV を選ぶ。

    (読むファイル, 名前が解析識別子の形でない .csv のパス, 通常のファイルが無い --mesh のコード) を返す。
    """
    try:
        names = os.listdir(csv_dir)
    except FileNotFoundError:
        names = []
    except OSError as e:
        _stop(
            f'per-mesh CSV を読めない: {csv_dir}: {_read_reason(e)}',
            f'{csv_dir} の権限を確かめてから、{_redo()}',
        )
    files: list[PeakFile] = []
    skipped: list[str] = []
    found: set[str] = set()  # 通常のファイルがあったメッシュコード
    for name in sorted(names):
        if not name.endswith('.csv'):
            continue
        stem, kind = cmp5_common.parse_analysis_id(name)
        path = os.path.join(csv_dir, name)
        if kind == cmp5_common.ANALYSIS_INVALID:
            skipped.append(path)
        elif kind == cmp5_common.ANALYSIS_NORMAL:
            if mesh_codes is None or stem[2:6] in mesh_codes:
                files.append(PeakFile(path, stem, True))
                found.add(stem[2:6])
        elif mesh_codes is None:  # 広域は --mesh があれば読まない
            files.append(PeakFile(path, stem, False))
    missing = [] if mesh_codes is None else sorted(mesh_codes - found)
    return files, skipped, missing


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


def latlon_to_mesh(lat: float, lon: float) -> str:
    """緯度経度の所属する 1 次メッシュコード（LLD 2.4 の計算の決まり）。番号が 0〜99 の外なら ValueError。"""
    aa = math.floor((lat * 3) / 2)
    bb = math.floor(lon) - 100
    if not (0 <= aa <= 99 and 0 <= bb <= 99):
        raise ValueError(f'1 次メッシュの番号の範囲の外: lat={lat!r}, lon={lon!r}')
    return f'{aa:02d}{bb:02d}'
