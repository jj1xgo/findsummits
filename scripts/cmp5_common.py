"""CMP5（統合・突合）のコンポーネント内の共通部品（LLD 7.1）。"""

# trace: LLD-cmp5_common

import math
import os
import re
from dataclasses import dataclass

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

_DECIMAL_RE = re.compile(r'[+-]?[0-9]+(\.[0-9]+)?')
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
