"""per-mesh CSV を統合して merged_peak.csv を作る（LLD 7.2）。"""

# trace: LLD-merge_peaks

import csv
import decimal
import errno
import math
import os
import re
import shlex
import stat
import sys
from collections.abc import Iterator, Sequence
from dataclasses import dataclass, replace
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


def _peak_unreadable(path: str, e: OSError | UnicodeDecodeError) -> None:
    """PM2 で止まる（戻らない）。"""
    _stop(f'per-mesh CSV を読めない: {path}: {_read_reason(e)}', f'{path} の権限を確かめてから、{_redo()}')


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
        _peak_unreadable(csv_dir, e)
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


def _peak_format_error(path: str, detail: str) -> None:
    """PM3 で止まる（戻らない）。"""
    _stop(f'per-mesh CSV の書式が違う: {path}: {detail}', _redo())


def _is_finite_decimal(s: str) -> bool:
    """有限の 10 進の数か（LLD 7.2.3 の「10 進の数の決まり」）。"""
    return _DECIMAL_RE.fullmatch(s) is not None and math.isfinite(float(s))


def _is_integer(s: str) -> bool:
    """整数の字句か。"""
    return _INTEGER_RE.fullmatch(s) is not None


def _is_zero(s: str) -> bool:
    """有限の 10 進の数で、値が 0 か。"""
    return _is_finite_decimal(s) and decimal.Decimal(s) == 0


def _check_peak_row(path: str, line_no: int, values: dict[str, str], analysis_id: str) -> None:
    """per-mesh CSV のデータの行を、LLD 7.2.3 の表の順に確かめる。最初に外れたもので PM3。"""

    def check(column: str, ok: bool, condition: str) -> None:
        if not ok:
            _peak_format_error(path, f'{line_no} 行目の {column} が {condition}: {values[column]}')

    # 後の確かめが分かれるので、key_col_resolved を先に見る
    check('key_col_resolved', values['key_col_resolved'] in ('true', 'false'), 'true か false でない')
    resolved = values['key_col_resolved'] == 'true'
    for column, axis in (('peak_lat', 'lat'), ('peak_lon', 'lon')):
        check(column, cmp5_common.is_valid_coord(values[column], axis), '座標として読めない')
    check('peak_elev', _is_finite_decimal(values['peak_elev']), '有限の 10 進の数でない')
    for column in ('col_lat', 'col_lon'):
        check(column, _is_finite_decimal(values[column]), '有限の 10 進の数でない')
        if not resolved:
            check(column, _is_zero(values[column]), '数として 0 でない')
    for column in ('col_elev', 'prominence'):
        if resolved:
            check(column, _is_finite_decimal(values[column]), '有限の 10 進の数でない')
        else:
            check(column, values[column] == '', '空欄でない')
    check('col_margin_px', _is_integer(values['col_margin_px']), '整数でない')
    check('analysis_id', values['analysis_id'] == analysis_id, 'ファイル名と違う')


def read_peak_rows(path: str, analysis_id: str, is_normal: bool) -> Iterator[PeakRow]:
    """per-mesh CSV の行を 1 行ずつ渡す。誤りは PM2・PM3 で止まる。"""
    try:
        f = _open_input(path, 'r', encoding='utf-8', newline='')
    except OSError as e:
        _peak_unreadable(path, e)
    lines: dict[tuple[int, int], int] = {}  # 画素 -> 行の番号。このファイルの中だけで持つ
    line_no = 0
    with f:
        reader = csv.reader(f, strict=True)
        while True:
            line_no += 1
            try:
                record = next(reader, None)
            except (OSError, UnicodeDecodeError) as e:
                _peak_unreadable(path, e)
            except csv.Error as e:
                _peak_format_error(path, f'{line_no} 行目を CSV として読めない: {e}')
            if line_no == 1:
                if record is None:
                    _peak_format_error(path, '見出しの行が無い')
                if record != list(_PEAK_CSV_COLUMNS):
                    _peak_format_error(path, f'見出しの行が 10 列の並びでない: {",".join(record)}')
                continue
            if record is None:
                break
            if len(record) != len(_PEAK_CSV_COLUMNS):
                _peak_format_error(path, f'{line_no} 行目の列の数が {len(record)} で、見出しの行の 10 と違う')
            values = dict(zip(_PEAK_CSV_COLUMNS, record, strict=True))
            _check_peak_row(path, line_no, values, analysis_id)
            pixel = cmp5_common.latlon_to_z15_pixel(float(values['peak_lat']), float(values['peak_lon']))
            if pixel in lines:
                _peak_format_error(
                    path, f'{lines[pixel]} 行目と {line_no} 行目が同じ Z15 の画素 ({pixel[0]}, {pixel[1]}) の行'
                )
            lines[pixel] = line_no
            resolved = values['key_col_resolved'] == 'true'
            yield PeakRow(**{**values, 'key_col_resolved': resolved}, pixel=pixel, is_normal=is_normal)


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


def _rank(row: PeakRow) -> tuple:
    """代表に選ぶ鍵（小さいほど代表）。確定、col_elev の高い順、通常、analysis_id の順（FR-008）。"""
    return (
        0 if row.key_col_resolved else 1,
        # 単項の - は 28 桁で丸めるので、符号は copy_negate で反転する
        decimal.Decimal(row.col_elev).copy_negate() if row.key_col_resolved else decimal.Decimal(0),
        0 if row.is_normal else 1,
        row.analysis_id,
    )


def pick_representative(table: dict[tuple[int, int], PeakEntry], row: PeakRow) -> dict[tuple[int, int], PeakEntry]:
    """row をピークの表に入れ、代表行と通常の行の数を更新して、同じ表を返す。"""
    entry = table.get(row.pixel)
    created = entry is None
    if created:
        entry = table[row.pixel] = PeakEntry(rep=row)
    if row.is_normal:
        entry.normal_count += 1
        if not row.key_col_resolved:
            entry.normal_unresolved = True
    if not created and _rank(row) < _rank(entry.rep):
        entry.rep = row
    return table


def _expected_count(rep: PeakRow, targets: set[str]) -> int:
    """所属メッシュを含む 3×3 の 9 つのうち、解析の対象にある数。"""
    code = latlon_to_mesh(float(rep.peak_lat), float(rep.peak_lon))
    aa, bb = int(code[:2]), int(code[2:])
    return sum(
        f'{a:02d}{b:02d}' in targets
        for a in (aa - 1, aa, aa + 1)
        for b in (bb - 1, bb, bb + 1)
        if 0 <= a <= 99 and 0 <= b <= 99
    )


def derive_stability(table: dict[tuple[int, int], PeakEntry], targets: set[str]) -> dict[tuple[int, int], PeakEntry]:
    """analysis_count・expected_count・stability を入れて、同じ表を返す。"""
    for entry in table.values():
        rep = entry.rep
        entry.analysis_count = str(entry.normal_count)
        if not rep.is_normal:
            entry.expected_count = ''
            entry.stability = '-' if rep.key_col_resolved else 'unstable'
            continue
        entry.expected_count = str(_expected_count(rep, targets))
        unstable = entry.normal_unresolved or entry.analysis_count != entry.expected_count
        entry.stability = 'unstable' if unstable else 'confirmed'
    return table


def _by_pixel(item: tuple) -> tuple[int, int]:
    """画素を先頭に持つ組（表の項目など）を画素の (gy, gx) の順に並べる鍵。"""
    gx, gy = item[0]
    return gy, gx


def apply_land_peaks(table: dict[tuple[int, int], PeakEntry], land: list[LandPeak]) -> list[tuple[str, str]]:
    """陸地最高峰の海面確定を table にその場で当て、警告の (what, action) を返す。"""
    warnings: list[tuple[str, str]] = []
    for p in land:
        lat, lon = float(p.peak_lat), float(p.peak_lon)
        hits: list[tuple[tuple[int, int], PeakEntry, float]] = []
        for pixel, e in table.items():
            d = cmp5_common.great_circle_m(lat, lon, float(e.rep.peak_lat), float(e.rep.peak_lon))
            if d <= _LAND_RADIUS_M:
                hits.append((pixel, e, d))
        hits.sort(key=_by_pixel)
        where = f'{p.path} の {p.line_no} 行目'
        row = f'{where} {p.name}（{p.peak_lat},{p.peak_lon}）'
        if len(hits) > 1:
            peaks = '、'.join(
                f'{e.rep.peak_lat},{e.rep.peak_lon} 標高 {e.rep.peak_elev} 距離 {d:.2f}m' for _, e, d in hits
            )
            _stop(
                f'陸地最高峰リストの行の 30m 以内にピークが 2 つ以上ある: {row}: {peaks}',
                f'{where}の座標を、当てたいピークの緯度経度に直してから、{_RERUN}。'
                '当たったピークどうしも 30m 以内にあって直せないときは、解析の欠陥として起票する',
            )
        if not hits:
            warnings.append(
                (
                    f'陸地最高峰リストの行の 30m 以内にピークが無い: {row}',
                    f'--mesh で範囲を絞った統合なら対処は要らない。全国の統合なら、{where}の座標を確かめる',
                )
            )
            continue
        e = hits[0][1]
        rep = e.rep
        if not rep.key_col_resolved:
            e.rep = replace(
                rep,
                key_col_resolved=True,
                col_elev=_SEA_COL_ELEV,
                prominence=rep.peak_elev,
                col_lat=_SEA_COL_COORD,
                col_lon=_SEA_COL_COORD,
                col_margin_px=_SEA_COL_MARGIN,
            )
            e.sea_fixed = True
        elif not (_is_zero(rep.col_lat) and _is_zero(rep.col_lon)):  # 陸のコルで確定したものは書き換えない
            warnings.append(
                (
                    '陸地最高峰リストの行に当たったピークは陸のコルで確定しているので書き換えなかった: '
                    f'{row}: ピーク {rep.peak_lat},{rep.peak_lon}、'
                    f'コル {rep.col_lat},{rep.col_lon} 標高 {rep.col_elev}',
                    f'{where}が島の最高峰を指しているかを確かめる',
                )
            )
    return warnings


def filter_by_prominence(
    table: dict[tuple[int, int], PeakEntry], final_m: int
) -> tuple[dict[tuple[int, int], PeakEntry], int, list[PeakEntry]]:
    """最終フィルタ。(残った表, 落とした数, 落とした広域の値) を返す。table は変えない。"""
    kept: dict[tuple[int, int], PeakEntry] = {}
    dropped: list[tuple[tuple[int, int], PeakEntry]] = []
    for pixel, entry in table.items():
        # コル未確定の行は prominence が空で、落とさない
        if entry.rep.key_col_resolved and decimal.Decimal(entry.rep.prominence) < final_m:
            dropped.append((pixel, entry))
        else:
            kept[pixel] = entry
    wide_dropped = [entry for _, entry in sorted(dropped, key=_by_pixel) if not entry.rep.is_normal]
    return kept, len(dropped), wide_dropped


def _remove_quietly(path: str) -> None:
    """一時ファイルを消す。消せないときは無視する。"""
    try:
        os.remove(path)
    except OSError:
        pass


def _write_failed(out_path: str, e: OSError) -> None:
    """MF1 で止まる（戻らない）。"""
    _stop(
        f'merged_peak.csv を書けない: {out_path}: {_read_reason(e)}',
        f'{os.path.dirname(out_path)} の空きと権限を確かめてから、{_RERUN}',
    )


def write_merged_peak(table: dict[tuple[int, int], PeakEntry], out_path: str) -> int:
    """ピークの表を画素の (gy, gx) の順に merged_peak.csv に書き、書いた行の数を返す。"""
    global _replacing
    tmp = out_path + '.tmp'
    try:
        with open(tmp, 'w', encoding='utf-8', newline='\n') as f:
            f.write(','.join(cmp5_common.MERGED_PEAK_ALL_COLUMNS) + '\n')
            for _, entry in sorted(table.items(), key=_by_pixel):
                rep = entry.rep
                values = (
                    rep.peak_lat,
                    rep.peak_lon,
                    rep.peak_elev,
                    rep.col_lat,
                    rep.col_lon,
                    rep.col_elev,
                    rep.prominence,
                    'true' if rep.key_col_resolved else 'false',
                    rep.col_margin_px,
                    rep.analysis_id,
                    entry.analysis_count,
                    entry.expected_count,
                    entry.stability,
                )
                # どの値も確かめた字句なので、引用符で囲まない
                f.write(','.join(values) + '\n')
            f.flush()
            os.fsync(f.fileno())
    except OSError as e:
        _remove_quietly(tmp)
        _write_failed(out_path, e)
    _replacing = True
    try:
        os.replace(tmp, out_path)
    except OSError as e:
        _replacing = False  # 置き換わっていない
        _remove_quietly(tmp)
        _write_failed(out_path, e)
    return len(table)


def _stopped_items(args: _Args, normal_files: int, wide_files: int, rows: int, peaks: int) -> str:
    """ML3 の {items}。止まった時点までに終えた分の件数。"""
    if args.check_land_peaks:
        if _land_count is None:
            return '陸地最高峰リストの件数はまだ数えていない'
        return f'陸地最高峰リスト {_land_count} 件'
    return f'読み終えた per-mesh CSV {normal_files} 件（通常）・{wide_files} 件（広域）、行 {rows}、ピーク {peaks}'


def _stopped_state() -> str:
    """ML3 の {state}。置き換えに入ったかで書き分ける。"""
    if _replacing:
        return 'merged_peak.csv の置き換えに入った後に止まった（書き換えたかは分からない）'
    return 'merged_peak.csv は書き換えていない'


def main() -> None:
    """起動の部分（LLD 7.2.3 の main）。"""
    global _config_opt
    start = common.StartTime.now()
    args = _parse_args(sys.argv[1:])
    config = common.load_config(args.config, _CONFIG_KEYS_USED, ('data_dir',))
    data_dir = config.values['data_dir'].value
    log_dir = config.values['log_dir'].value
    final_m = config.values['prominence_final_m'].value
    _check_cross(config)
    common.start_log(log_dir, config, 'merge_peaks', sys.argv[1:], start)
    _config_opt = '' if config.path == common.DEFAULT_CONFIG_PATH else ' --config ' + shlex.quote(config.path)

    completed = False
    code = common.EXIT_OK
    table: dict[tuple[int, int], PeakEntry] = {}
    normal_files = wide_files = rows = peaks = sea = dropped = written = 0
    land_count = 0
    try:
        land = read_land_peaks(_LAND_PEAKS_PATH)
        if args.check_land_peaks:
            land_count = len(land)
            completed = True
        else:
            nt_path = os.path.join(data_dir, 'boundaries', 'nt_excluded_meshes.txt')
            targets = read_target_meshes(_JAPAN_MESH_LIST_PATH, nt_path)
            csv_dir = os.path.join(data_dir, 'results', 'csv')
            files, skipped, missing = select_peak_csv_files(csv_dir, args.mesh_codes)
            if skipped:
                common.log_warning(
                    f'名前が解析識別子の形に合わない .csv を読まなかった: {"、".join(skipped)}',
                    f'要らないファイルなら {csv_dir} の外へ移すか消す',
                )
            if missing:
                common.log_warning(
                    f'--mesh のコードに対応する通常の per-mesh CSV が無い: {"・".join(missing)}',
                    'フェーズ2 の解析のログで、そのメッシュを解析しなかった理由を確かめる',
                )
            if not files:
                _stop(f'統合する per-mesh CSV が 1 つも無い: {csv_dir}', _redo())
            for f in files:
                for row in read_peak_rows(f.path, f.analysis_id, f.is_normal):
                    rows += 1
                    pick_representative(table, row)
                if f.is_normal:
                    normal_files += 1
                else:
                    wide_files += 1
            peaks = len(table)
            derive_stability(table, targets)
            for what, action in apply_land_peaks(table, land):
                common.log_warning(what, action)
            sea = sum(1 for e in table.values() if e.sea_fixed)
            kept, dropped, wide_dropped = filter_by_prominence(table, final_m)
            if wide_dropped:
                listed = '、'.join(
                    f'{e.rep.peak_lat},{e.rep.peak_lon} ピーク標高 {e.rep.peak_elev} コル標高 {e.rep.col_elev} '
                    f'プロミネンス {e.rep.prominence} {e.rep.analysis_id}'
                    for e in wide_dropped
                )
                fw1 = '広域解析で確定したピークを最終フィルタで落とした（プロミネンスが小さく出た見込みがある）'
                common.log_warning(
                    f'{fw1}: {listed}',
                    '一覧のピークを地形図で確かめる（merged_peak.csv は変えていない）',
                )
            written = write_merged_peak(kept, os.path.join(data_dir, 'results', 'merged_peak.csv'))
            completed = True
    finally:
        if not completed:
            items = _stopped_items(args, normal_files, wide_files, rows, len(table))
            common.log_info(f'結果の要約: 途中で止まった（{items}）。{_stopped_state()}')
        elif args.check_land_peaks:
            common.log_info(f'結果の要約: 陸地最高峰リストの書式を確かめた（{land_count} 件）')
        else:
            common.log_info(
                f'結果の要約: 読んだ per-mesh CSV {normal_files} 件（通常）・{wide_files} 件（広域）、'
                f'行 {rows}、ピーク {peaks}、海面確定 {sea}、最終フィルタで落とした {dropped}、'
                f'merged_peak.csv に書いた行 {written}'
            )
    sys.exit(code)


if __name__ == '__main__':
    main()
