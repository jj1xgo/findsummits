"""CMP5（統合・突合）のコンポーネント内の共通部品（LLD 7.1）。"""

# trace: LLD-cmp5_common

import csv
import decimal
import errno
import json
import math
import os
import re
import stat
from collections.abc import Iterable, Iterator
from dataclasses import dataclass
from typing import IO

import common

# merged_peak.csv の列の組（HLD 4.8.2・4.18.2・4.22.2）
MERGED_PEAK_ALL_COLUMNS = (
    'peak_lat',
    'peak_lon',
    'peak_elev',
    'col_lat',
    'col_lon',
    'col_elev',
    'prominence',
    'key_col_resolved',
    'col_margin_px',
    'analysis_id',
    'analysis_count',
    'expected_count',
    'stability',
)
MERGED_PEAK_ZONE_COLUMNS = ('peak_lat', 'peak_lon', 'key_col_resolved', 'col_lat', 'col_lon', 'analysis_id')
MERGED_PEAK_UNRESOLVED_COLUMNS = ('peak_lat', 'peak_lon', 'key_col_resolved')

# ゾーンの種類（HLD 4.16.2 の feature_type の値）
ACTIVATION_ZONE = 'activation_zone'
DELETE_ZONE = 'delete_zone'

# 解析識別子の別（parse_analysis_id が返す）
ANALYSIS_NORMAL = 'normal'
ANALYSIS_WIDE = 'wide'
ANALYSIS_INVALID = 'invalid'

# ピーク候補 GeoJSON の feature_type の 5 種類（HLD 4.16.2）
_FEATURE_TYPES = frozenset({'activation_zone', 'delete_zone', 'peak', 'key_col', 'peak_col_link'})
_DECIMAL_RE = re.compile(r'[+-]?[0-9]+(\.[0-9]+)?')
_INTEGER_RE = re.compile(r'[+-]?[0-9]+')
_NORMAL_ID_RE = re.compile(r'3-[0-9]{4}')
_WIDE_ID_RE = re.compile(r'[456]-[0-9]{4}-(NW|NE|SW|SE)')
_FORMULA_LAT_MAX = 89.0  # is_valid_coord が式に入れる緯度の絶対値の上限
_PIXEL_MAX = 8388607  # 2**23 - 1
_EARTH_RADIUS_M = 6371008.8


@dataclass(frozen=True)
class MergedPeakRow:
    """merged_peak.csv の 1 行。"""

    path: str
    line_no: int  # 記録の番号（見出しの記録が 1）
    values: dict[str, str]


@dataclass(frozen=True)
class JsonNumber:
    """JSON の数の字句のまま。"""

    text: str


@dataclass(frozen=True)
class ZoneFeature:
    """ピーク候補 GeoJSON のゾーンの Feature。"""

    index: int  # features の配列の中の位置（1 から）
    kind: str
    pixel: tuple[int, int]
    area_complete: bool
    geometry: dict
    properties: dict


class InputError(Exception):
    """入力の誤り。呼ぶ側が捕まえてメッセージを出す（LLD 7.1.3 の「止まり方」）。"""

    def __init__(self, symbol: str, what: str) -> None:
        super().__init__(what)
        self.symbol = symbol
        self.what = what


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


def _read_reason(e: OSError | UnicodeDecodeError) -> str:
    """読めないときのメッセージの {reason}（LLD 7.1.3 の前置き）。"""
    return 'UTF-8 として読めない' if isinstance(e, UnicodeDecodeError) else e.strerror or str(e)


def _csv_unreadable(path: str, e: OSError | UnicodeDecodeError) -> InputError:
    """merged_peak.csv を読めないときの MP2。"""
    return InputError('MP2', f'merged_peak.csv を読めない: {path}: {_read_reason(e)}')


def _csv_format_error(path: str, detail: str) -> InputError:
    """merged_peak.csv の書式が違うときの MP3。"""
    return InputError('MP3', f'merged_peak.csv の書式が違う: {path}: {detail}')


def _next_record(reader: Iterator[list[str]], path: str, line_no: int) -> list[str] | None:
    """次の記録を読む。終わりなら None。line_no は読もうとしている記録の番号。"""
    try:
        return next(reader, None)
    except (OSError, UnicodeDecodeError) as e:
        raise _csv_unreadable(path, e) from e
    except csv.Error as e:
        raise _csv_format_error(path, f'{line_no} 行目を CSV として読めない: {e}') from e


def _column_positions(path: str, header: list[str], columns: tuple[str, ...]) -> dict[str, int]:
    """見出しの行を確かめて、列の組の名前から位置への対応を返す（キーの順は列の組の順）。"""
    if columns == MERGED_PEAK_ALL_COLUMNS:
        if header != list(columns):
            raise _csv_format_error(path, f'見出しの行が 13 列の並びでない: {",".join(header)}')
    else:
        for column in columns:
            if column not in header:
                raise _csv_format_error(path, f'見出しに列 {column} が無い')
            if header.count(column) > 1:
                raise _csv_format_error(path, f'見出しに列 {column} が 2 つある')
    return {column: header.index(column) for column in columns}


def _value_condition(column: str, values: dict[str, str], all_columns: bool) -> str | None:
    """列の値が確かめ（LLD 7.1.3 の read_merged_peak の 5 の表）に外れれば {condition}、合えば None。

    col_lat・col_lon・col_elev・prominence は key_col_resolved で分かれるので、それを先に確かめてから呼ぶ。
    """
    v = values[column]
    if column in ('peak_lat', 'peak_lon'):
        return None if is_valid_coord(v, column.removeprefix('peak_')) else '座標として読めない'
    if column == 'peak_elev':
        return None if _is_finite_decimal(v) else '有限の 10 進の数でない'
    if column in ('col_lat', 'col_lon'):
        resolved = values['key_col_resolved'] == 'true'
        if not resolved and not all_columns:
            return None
        if not _is_finite_decimal(v):
            return '有限の 10 進の数でない'
        return None if resolved or decimal.Decimal(v) == 0 else '数として 0 でない'
    if column in ('col_elev', 'prominence'):
        if values['key_col_resolved'] == 'true':
            return None if _is_finite_decimal(v) else '有限の 10 進の数でない'
        return None if v == '' else '空欄でない'
    if column == 'key_col_resolved':
        return None if v in ('true', 'false') else 'true か false でない'
    if column in ('col_margin_px', 'analysis_count'):
        return None if _INTEGER_RE.fullmatch(v) else '整数でない'
    if column == 'analysis_id':
        return None if v else '空'
    if column == 'expected_count':
        return None if v == '' or _INTEGER_RE.fullmatch(v) else '整数か空欄でない'
    # 残るのは stability
    return None if v in ('confirmed', 'unstable', '-') else 'confirmed・unstable・- のどれでもない'


def _check_values(path: str, line_no: int, values: dict[str, str], all_columns: bool) -> None:
    """1 行の値を確かめる。key_col_resolved を最初に、残りを列の組の順に見て、最初に外れたもので MP3。"""
    # 安定ソートなので、key_col_resolved が先頭に来るほかは列の組の順のまま
    for column in sorted(values, key=lambda c: c != 'key_col_resolved'):
        condition = _value_condition(column, values, all_columns)
        if condition is None:
            continue
        if column == 'analysis_id':
            raise _csv_format_error(path, f'{line_no} 行目の analysis_id が空')
        raise _csv_format_error(path, f'{line_no} 行目の {column} が {condition}: {values[column]}')


def _iter_merged_peak(path: str, columns: tuple[str, ...]) -> Iterator[MergedPeakRow]:
    """read_merged_peak の中身。最初の next でファイルを開き、1 行ずつ確かめて渡す。"""
    try:
        f = _open_input(path, 'r', encoding='utf-8', newline='')
    except (FileNotFoundError, NotADirectoryError) as e:
        raise InputError('MP1', f'merged_peak.csv が無い: {path}') from e
    except OSError as e:
        raise _csv_unreadable(path, e) from e
    with f:
        reader = csv.reader(f, strict=True)
        header = _next_record(reader, path, 1)
        if header is None:
            raise _csv_format_error(path, '見出しの行が無い')
        positions = _column_positions(path, header, columns)
        all_columns = columns == MERGED_PEAK_ALL_COLUMNS
        # 記録の番号は物理行の数（reader.line_num）でなく、記録ごとに数える
        line_no = 2
        while (record := _next_record(reader, path, line_no)) is not None:
            if len(record) != len(header):
                detail = f'{line_no} 行目の列の数が {len(record)} で、見出しの行の {len(header)} と違う'
                raise _csv_format_error(path, detail)
            values = {column: record[i] for column, i in positions.items()}
            _check_values(path, line_no, values, all_columns)
            yield MergedPeakRow(path, line_no, values)
            line_no += 1


def read_merged_peak(path: str, columns: tuple[str, ...]) -> Iterator[MergedPeakRow]:
    """merged_peak.csv を 1 行ずつ渡す。columns は MERGED_PEAK_*_COLUMNS のどれか。

    列の組の誤りは呼んだ時点で ValueError。ファイルは最初の next で開き、入力の誤りは InputError（MP1〜MP3）。
    """
    if columns not in (MERGED_PEAK_ALL_COLUMNS, MERGED_PEAK_ZONE_COLUMNS, MERGED_PEAK_UNRESOLVED_COLUMNS):
        raise ValueError(f'columns: {columns!r}')
    return _iter_merged_peak(path, columns)


def index_peaks_by_pixel(rows: Iterable[MergedPeakRow]) -> dict[tuple[int, int], MergedPeakRow]:
    """行をピークの Z15 の画素 (gx, gy) の表にする（順は渡された行の順）。同じ画素の行があれば MP3。"""
    table: dict[tuple[int, int], MergedPeakRow] = {}
    for row in rows:
        pixel = latlon_to_z15_pixel(float(row.values['peak_lat']), float(row.values['peak_lon']))
        if pixel in table:
            gx, gy = pixel
            detail = f'{table[pixel].line_no} 行目と {row.line_no} 行目が同じ Z15 の画素 ({gx}, {gy}) の行'
            raise _csv_format_error(row.path, detail)
        table[pixel] = row
    return table


def _reject_constant(token: str):
    """NaN・Infinity・-Infinity を誤りにする（json.loads の parse_constant）。"""
    raise ValueError(f'{token} は JSON の数でない')


def _unique_object(pairs: list[tuple[str, object]]) -> dict:
    """同じキーが 2 つ以上あるオブジェクトを誤りにする（json.loads の object_pairs_hook）。"""
    seen = set()
    for key, _ in pairs:
        if key in seen:
            raise ValueError(f'同じオブジェクトにキー {key} が 2 つある')
        seen.add(key)
    return dict(pairs)


def _zone_unreadable(path: str, e: OSError | UnicodeDecodeError) -> InputError:
    """ピーク候補 GeoJSON を読めないときの ZF2。"""
    return InputError('ZF2', f'ピーク候補 GeoJSON を読めない: {path}: {_read_reason(e)}')


def _zone_format_error(path: str, detail: str) -> InputError:
    """ピーク候補 GeoJSON の書式が違うときの ZF3。"""
    return InputError('ZF3', f'ピーク候補 GeoJSON の書式が違う: {path}: {detail}')


def _load_geojson(path: str) -> object:
    """ピーク候補 GeoJSON を読んで JSON の値にする。数は字句のまま JsonNumber にする。"""
    try:
        with _open_input(path, 'rb') as f:
            data = f.read()
    except (FileNotFoundError, NotADirectoryError) as e:
        raise InputError('ZF1', f'ピーク候補 GeoJSON が無い: {path}') from e
    except OSError as e:
        raise _zone_unreadable(path, e) from e
    try:
        text = data.decode('utf-8')  # BOM は除かない（json.loads が誤りにする）
    except UnicodeDecodeError as e:
        raise _zone_unreadable(path, e) from e
    try:
        return json.loads(
            text,
            parse_float=JsonNumber,
            parse_int=JsonNumber,
            parse_constant=_reject_constant,
            object_pairs_hook=_unique_object,
        )
    except ValueError as e:  # json.JSONDecodeError を含む
        raise _zone_format_error(path, f'JSON として読めない: {e}') from e
    except RecursionError as e:
        raise _zone_format_error(path, 'JSON として読めない: 入れ子が深すぎる') from e


def _is_position(value: object) -> bool:
    """位置: 要素がすべて JsonNumber で、2 つ以上あるリスト。"""
    return isinstance(value, list) and len(value) >= 2 and all(isinstance(v, JsonNumber) for v in value)


def _is_ring(value: object) -> bool:
    """環: 位置が 4 つ以上で、最初と最後の位置が同じ字句のリスト。"""
    return (
        isinstance(value, list)
        and len(value) >= 4
        and all(_is_position(p) for p in value)
        and [n.text for n in value[0]] == [n.text for n in value[-1]]
    )


def _is_polygon(value: object) -> bool:
    """Polygon の coordinates: 環が 1 つ以上のリスト。"""
    return isinstance(value, list) and len(value) >= 1 and all(_is_ring(r) for r in value)


def _is_multi_polygon(value: object) -> bool:
    """MultiPolygon の coordinates: Polygon の coordinates の形のものが 1 つ以上のリスト。"""
    return isinstance(value, list) and len(value) >= 1 and all(_is_polygon(p) for p in value)


def _zone_feature(path: str, index: int, feature: object) -> ZoneFeature | None:
    """features の 1 要素を確かめる。ゾーンなら ZoneFeature、点と線なら None。"""
    if not isinstance(feature, dict) or feature.get('type') != 'Feature':
        raise _zone_format_error(path, f'{index} 番目の Feature がオブジェクトでないか、type が Feature でない')
    properties = feature.get('properties')
    if not isinstance(properties, dict):
        raise _zone_format_error(path, f'{index} 番目の Feature の properties がオブジェクトでない')
    kind = properties.get('feature_type')
    # 配列やオブジェクトは集合で引けないので、先に文字列かを見る
    if not isinstance(kind, str) or kind not in _FEATURE_TYPES:
        detail = (
            f'{index} 番目の Feature の feature_type が '
            'activation_zone・delete_zone・peak・key_col・peak_col_link のどれでもない'
        )
        raise _zone_format_error(path, detail)
    if kind not in (ACTIVATION_ZONE, DELETE_ZONE):
        return None
    label = f'{index} 番目の Feature（{kind}）'
    for key in ('peak_lat', 'peak_lon', 'area_complete'):
        if key not in properties:
            raise _zone_format_error(path, f'{label}の properties に {key} が無い')
    peak_lat = properties['peak_lat']
    peak_lon = properties['peak_lon']
    for key, value, axis in (('peak_lat', peak_lat, 'lat'), ('peak_lon', peak_lon, 'lon')):
        if not isinstance(value, JsonNumber) or not is_valid_coord(value.text, axis):
            raise _zone_format_error(path, f'{label}の {key} が座標として読めない')
    area_complete = properties['area_complete']
    if type(area_complete) is not bool:
        raise _zone_format_error(path, f'{label}の area_complete が true か false でない')
    geometry = feature.get('geometry')
    if not isinstance(geometry, dict) or geometry.get('type') not in ('Polygon', 'MultiPolygon'):
        raise _zone_format_error(path, f'{label}のジオメトリが Polygon でも MultiPolygon でもない')
    shape = geometry['type']
    has_shape = _is_polygon if shape == 'Polygon' else _is_multi_polygon
    if not has_shape(geometry.get('coordinates')):
        raise _zone_format_error(path, f'{label}の coordinates が {shape} の形でない')
    pixel = latlon_to_z15_pixel(float(peak_lat.text), float(peak_lon.text))
    return ZoneFeature(index, kind, pixel, area_complete, geometry, properties)


def _check_zone_overlap(path: str, zones: list[ZoneFeature]) -> None:
    """同じ種類と画素のゾーンが 2 つ以上あれば、すべての組を挙げて ZF4。"""
    # 表の順は組の最初の Feature の順（= 組の中で最も小さい index の順）
    groups: dict[tuple[str, tuple[int, int]], list[ZoneFeature]] = {}
    for zone in zones:
        groups.setdefault((zone.kind, zone.pixel), []).append(zone)
    found = []
    for group in groups.values():
        if len(group) < 2:
            continue
        first = group[0]
        lat = first.properties['peak_lat'].text
        lon = first.properties['peak_lon'].text
        indexes = '・'.join(str(zone.index) for zone in group)
        found.append(f'{lat},{lon} の {first.kind}（{indexes} 番目）')
    if found:
        pairs = '、'.join(found)
        what = f'ピーク候補 GeoJSON に同じピークの同じ種類のゾーンが 2 つ以上ある: {path}: {pairs}'
        raise InputError('ZF4', what)


def read_zone_features(path: str) -> list[ZoneFeature]:
    """ピーク候補 GeoJSON のゾーンの Feature をファイルの順に返す。入力の誤りは InputError（ZF1〜ZF4）。"""
    document = _load_geojson(path)
    if (
        not isinstance(document, dict)
        or document.get('type') != 'FeatureCollection'
        or not isinstance(document.get('features'), list)
    ):
        raise _zone_format_error(path, 'FeatureCollection でない')
    zones = []
    for index, feature in enumerate(document['features'], start=1):
        zone = _zone_feature(path, index, feature)
        if zone is not None:
            zones.append(zone)
    _check_zone_overlap(path, zones)  # 書式の誤りが無いと分かってから見る
    return zones


def latlon_to_z15_pixel(lat: float, lon: float) -> tuple[int, int]:
    """緯度経度を全球の Z15 の画素の座標 (gx, gy) にする。引数は確かめない。"""
    return common.latlon_to_tile(lat, lon, 23)


def _is_finite_decimal(text: str) -> bool:
    """有限の 10 進の数か（LLD 7.1.3 の「10 進の数の決まり」）。"""
    return _DECIMAL_RE.fullmatch(text) is not None and math.isfinite(float(text))


def is_valid_coord(text: str, axis: str) -> bool:
    """文字列が座標として読めるか。axis は 'lat' か 'lon'。"""
    if axis not in ('lat', 'lon'):
        raise ValueError(f'axis: {axis!r}')
    if not _is_finite_decimal(text):
        return False
    v = float(text)
    if axis == 'lat':
        if not -90.0 < v < 90.0:
            return False
        if abs(v) > _FORMULA_LAT_MAX:
            return False
        pixel = common.latlon_to_tile(v, 0.0, 23)[1]
    else:
        if not -180.0 <= v < 180.0:
            return False
        pixel = common.latlon_to_tile(0.0, v, 23)[0]
    return 0 <= pixel <= _PIXEL_MAX


def great_circle_m(lat1: float, lon1: float, lat2: float, lon2: float) -> float:
    """半径 _EARTH_RADIUS_M の球の大円距離（m）を haversine の式で求める。"""
    p1 = math.radians(lat1)
    p2 = math.radians(lat2)
    dp = p2 - p1
    dl = math.radians(lon2 - lon1)
    h = math.sin(dp / 2) ** 2 + math.cos(p1) * math.cos(p2) * math.sin(dl / 2) ** 2
    return 2 * _EARTH_RADIUS_M * math.asin(min(1.0, math.sqrt(h)))


def parse_analysis_id(name: str) -> tuple[str, str]:
    """ファイル名から (解析識別子, その別) を返す。"""
    stem = os.path.splitext(name)[0]
    if _NORMAL_ID_RE.fullmatch(stem):
        return stem, ANALYSIS_NORMAL
    if _WIDE_ID_RE.fullmatch(stem):
        return stem, ANALYSIS_WIDE
    return stem, ANALYSIS_INVALID
