"""サミットリストと登録変更リストを merged_peak と突き合わせて merged_summit を作る（LLD 7.5）。"""

# trace: LLD-match_summits

import csv
import datetime
import decimal
import errno
import json
import math
import os
import re
import shlex
import stat
import subprocess
import sys
import unicodedata
import xml.etree.ElementTree as ET
import xml.parsers.expat
from collections.abc import Sequence
from dataclasses import dataclass
from typing import IO

import cmp5_common
import common
import openpyxl
import shapely
import shapely.errors
import shapely.geometry

# SOTA サミットリスト CSV（LLD 7.5.2）。使う列の名前と、1 行目の基準日・ValidTo・SummitCode の字句。
_SUMMITS_COLUMNS = ('SummitCode', 'SummitName', 'AltM', 'Latitude', 'Longitude', 'ValidTo')
_SUMMITS_DATE_RE = re.compile(r'SOTA Summits List \(Date=([0-9]{2})/([0-9]{2})/([0-9]{4})\)')
_DMY_RE = re.compile(r'([0-9]{2})/([0-9]{2})/([0-9]{4})')
# 整数の字句（AltM。LLD 7.1.3 の「整数」に、先頭の 0 も数えて 18 桁までの上限を足したもの。
# int が長い数字の列で ValueError を上げるので、変換の前に桁で断る。fullmatch で使う）。
# 座標が読めるかは cmp5_common.is_valid_coord で確かめる（LLD 7.5.3 の「10 進の数と整数」）。
_INTEGER_RE = re.compile(r'[+-]?[0-9]{1,18}')
_SUMMIT_CODE_RE = re.compile(r'([^/]+)/([^-]+)-.+')
# 登録変更リスト（LLD 7.5.2）。ファイル名の全体。
_UPDATELIST_RE = re.compile(r'sota_updatelist_([0-9]{4})\.xhtml')
# 題の行・Update の日付・申請日・rowspan と colspan・山岳 ID・変更後の標高・アクション（LLD 7.5.2）
_TITLE_YEAR_RE = re.compile(r'([0-9]{4})年')
_TITLE_FULL_RE = re.compile(r'([0-9]{4})年 ?山岳データ登録変更リスト')
_TITLE_TEXT = '山岳データ登録変更リスト'
_UPDATE_DATE_RE = re.compile(r'[0-9]{4}-[0-9]{2}-[0-9]{2}')
_APPLIED_RE = re.compile(r'(?<![0-9/])([0-9]{4})/([0-9]{1,2})/([0-9]{1,2})(?![0-9/])')
_SPAN_RE = re.compile(r'[1-9][0-9]*')
_SPAN_MAX = 100  # rowspan・colspan の上限（read_updatelist の 4）
_SUMMIT_ID_RE = re.compile(r'[A-Z0-9]+/[A-Z0-9]+-[0-9]+')
_ELEV_RE = re.compile(r'[0-9]{1,18}(\.[0-9]+)?')
_ACTIONS = {'追加': 'add', '変更': 'change', '削除': 'delete'}
# 見出しで列を引く条件（LLD 7.5.2 の見出しの文字。空白をすべて除いた形）。
# (UX4 の {name}, 上の行の文字, 下の行の文字〈None は見ない〉)。この順で引き、引けない最初のものを UX4 にする
_COLUMNS = (
    ('アクション', 'アクション', None),
    ('既存山岳ID もしくは 県名', '既存山岳IDもしくは県名', None),
    ('変更後の標高', '変更後', '標高m'),
    ('位置', '新規追加詳細', '位置'),
    ('申請者・申請日', '申請者・申請日', None),
)
# 知らせる行の reason（LLD 7.5.4。read_updatelist が作るもの）
_REASON_ACTION = 'アクションの欄の語が 追加・変更・削除 のどれでもない'
_REASON_POSITION = '追加の位置が 緯度,経度 の形で読めない'
_REASON_ID = '山岳 ID が アソシエーション/地域コード-番号 の形で読めない'
_REASON_ELEV = '変更後の標高が数として読めない'
_REASON_DATE = '申請日が読めない'
_REASON_UPDATE = 'Update の日付が読めない'
_REASON_UNKNOWN_ID = '山岳 ID が SOTA サミットリストに無い'
_REASON_AMBIGUOUS_REGION = '山岳 ID の地域コードが 2 つ以上のアソシエーションにあり、サミットを決められない'
_REASON_UNMATCHED_ADD = '追加の位置がどのピークの AZ にも入らない'

# 照合と採番（LLD 7.5.2）。地域に入らないピークのアソシエーションとエリアの値と、接頭の文字 1 つが受け持つ連番の数
_ZZ = 'ZZ'
_CODE_PER_PREFIX = 100

# 属性（LLD 7.5.2）。標高バンドの算出表（(下限, ポイント) を下限の降順に並べる）
_BANDS = ((1500, 10), (1100, 8), (850, 6), (650, 4), (500, 2), (150, 1))
# 申請済みの判定（LLD 7.5.2）。pending_note の語、pending_applications の並びでアクションを比べる順、
# 知らせる行の同じ行の中で kind を比べる順
_ACTION_JA = {'add': '追加', 'change': '変更', 'delete': '削除'}
_ACTION_ORDER = {'add': 0, 'change': 1, 'delete': 2}
_KIND_ORDER = {'unreadable_row': 0, 'unknown_id': 1, 'ambiguous_region': 2, 'unmatched_add': 3, 'unreadable_update': 4}

# metadata の固定の文字列（LLD 7.5.2。FR-009 の「metadata 付与」の字句のまま）
_ATTRIBUTION = '地理院タイル（標高タイル）を加工して作成。出典: 国土地理院'
_SOURCE_URL = 'https://maps.gsi.go.jp/development/ichiran.html'
_LICENSE_URL = 'https://www.gsi.go.jp/kikakuchousei/kikakuchousei40182.html'

# XLSX（LLD 7.5.2）。列の名前と順（FR-012 の「出力カラム」の表の順）
_SHEET_COLUMNS: tuple[str, ...] = (
    'category',
    'match_status',
    'review_reason',
    'review_group_id',
    'review_decision',
    'review_note',
    'application_exclusion',
    'exclusion_note',
    'pending_match',
    'pending_note',
    'pending_return',
    'stability',
    'summit_code',
    'summit_name',
    'summit_name_jp',
    'peak_lat',
    'peak_lon',
    'peak_elev',
    'points',
    'col_lat',
    'col_lon',
    'col_elev',
    'prominence',
    'key_col_resolved',
    'col_margin_px',
    'analysis_count',
    'expected_count',
    'sota_lat',
    'sota_lon',
    'sota_alt_m',
    'sota_points',
    'is_band_change_candidate',
    'municipality',
    'region_name',
    'area_complete',
    'dominant_peak_code',
    'dominant_peak_dist_m',
)
# シートの名前と、「出典」の A1 の文（FR-012 の出典シートの文の全体）
_SHEET_NAME = 'サミット一覧'
_SOURCE_SHEET_NAME = '出典'
_SOURCE_SHEET_TEXT = (
    '地理院タイル（標高タイル）を加工して作成。出典: 国土地理院 (https://maps.gsi.go.jp/development/ichiran.html)'
)
# 数のセルの表示形式（ほかの数には付けない）
_NUMBER_FORMATS = {
    'peak_lat': '0.00000000',
    'peak_lon': '0.00000000',
    'col_lat': '0.00000000',
    'col_lon': '0.00000000',
    'peak_elev': '0.00',
    'col_elev': '0.00',
    'prominence': '0.00',
    'dominant_peak_dist_m': '0.0',
}
# XLSX に値を変えずに書けない文字列（DEC199）: (1) 書けない文字、(2) 別の文字と読まれる字句、(3) UTF-16 の単位の上限
_UNWRITABLE_CHAR_RE = re.compile(r'[\x00-\x08\x0b-\x1f\ud800-\udfff\U0000FFFE\U0000FFFF]')
_ESCAPE_LEXEME_RE = re.compile(
    r'_[xX][0-9A-Fa-f]{4}_'
    r'|&(?:[Qq][Uu][Oo][Tt]|[Aa][Pp][Oo][Ss]|[Gg][Tt]|[Ll][Tt]|[Aa][Mm][Pp]|#[Xx]?[0-9A-Fa-f]+);'
    r'|<!\[CDATA\['
)
_CELL_TEXT_MAX = 32767
# 列の取り元。行の種類（'P'＝ピークの点、'A'＝ambiguous のサミットの点、'S'＝ほかのサミットの点）から
# (取り元, 取るもの) か None（空にする列）へ
_SHEET_SOURCES: dict[str, dict[str, tuple[str, str] | None]] = {
    'category': {'P': ('self', 'category'), 'A': ('self', 'category'), 'S': ('self', 'category')},
    'match_status': {'P': ('self', 'match_status'), 'A': ('self', 'match_status'), 'S': ('self', 'match_status')},
    'review_reason': {'P': ('self', 'review_reason'), 'A': ('self', 'review_reason'), 'S': ('self', 'review_reason')},
    'review_group_id': {
        'P': ('self', 'review_group_id'),
        'A': ('self', 'review_group_id'),
        'S': ('self', 'review_group_id'),
    },
    'review_decision': {
        'P': ('self', 'review_decision'),
        'A': ('self', 'review_decision'),
        'S': ('self', 'review_decision'),
    },
    'review_note': {'P': ('self', 'review_note'), 'A': ('self', 'review_note'), 'S': ('self', 'review_note')},
    'application_exclusion': {
        'P': ('self', 'application_exclusion'),
        'A': ('self', 'application_exclusion'),
        'S': ('self', 'application_exclusion'),
    },
    'exclusion_note': {
        'P': ('self', 'exclusion_note'),
        'A': ('self', 'exclusion_note'),
        'S': ('self', 'exclusion_note'),
    },
    'pending_match': {'P': ('self', 'pending_match'), 'A': ('self', 'pending_match'), 'S': ('self', 'pending_match')},
    'pending_note': {'P': ('self', 'pending_note'), 'A': ('self', 'pending_note'), 'S': ('self', 'pending_note')},
    'pending_return': {
        'P': ('self', 'pending_return'),
        'A': ('self', 'pending_return'),
        'S': ('self', 'pending_return'),
    },
    'stability': {'P': ('self', 'stability'), 'A': ('peak', 'stability'), 'S': None},
    'summit_code': {'P': ('self', 'summit_code'), 'A': ('self', 'summit_code'), 'S': ('self', 'summit_code')},
    'summit_name': {'P': ('self', 'summit_name'), 'A': ('self', 'summit_name'), 'S': ('self', 'summit_name')},
    'summit_name_jp': {
        'P': ('self', 'summit_name_jp'),
        'A': ('self', 'summit_name_jp'),
        'S': ('self', 'summit_name_jp'),
    },
    'peak_lat': {'P': ('self', 'lat'), 'A': ('peak', 'lat'), 'S': None},
    'peak_lon': {'P': ('self', 'lon'), 'A': ('peak', 'lon'), 'S': None},
    'peak_elev': {'P': ('self', 'peak_elev'), 'A': ('peak', 'peak_elev'), 'S': None},
    'points': {'P': ('self', 'points'), 'A': ('peak', 'points'), 'S': None},
    'col_lat': {'P': ('col', 'lat'), 'A': ('col', 'lat'), 'S': None},
    'col_lon': {'P': ('col', 'lon'), 'A': ('col', 'lon'), 'S': None},
    'col_elev': {'P': ('col', 'col_elev'), 'A': ('col', 'col_elev'), 'S': None},
    'prominence': {'P': ('self', 'prominence'), 'A': ('peak', 'prominence'), 'S': None},
    'key_col_resolved': {'P': ('self', 'key_col_resolved'), 'A': ('peak', 'key_col_resolved'), 'S': None},
    'col_margin_px': {'P': ('col', 'col_margin_px'), 'A': ('col', 'col_margin_px'), 'S': None},
    'analysis_count': {'P': ('self', 'analysis_count'), 'A': ('peak', 'analysis_count'), 'S': None},
    'expected_count': {'P': ('self', 'expected_count'), 'A': ('peak', 'expected_count'), 'S': None},
    'sota_lat': {'P': ('az_summit', 'lat'), 'A': ('self', 'lat'), 'S': ('self', 'lat')},
    'sota_lon': {'P': ('az_summit', 'lon'), 'A': ('self', 'lon'), 'S': ('self', 'lon')},
    'sota_alt_m': {'P': ('az_summit', 'sota_alt_m'), 'A': ('self', 'sota_alt_m'), 'S': ('self', 'sota_alt_m')},
    'sota_points': {'P': ('az_summit', 'sota_points'), 'A': ('self', 'sota_points'), 'S': ('self', 'sota_points')},
    'is_band_change_candidate': {'P': ('self', 'is_band_change_candidate'), 'A': None, 'S': None},
    'municipality': {'P': ('self', 'municipality'), 'A': ('self', 'municipality'), 'S': ('self', 'municipality')},
    'region_name': {'P': ('self', 'region_name'), 'A': ('self', 'region_name'), 'S': ('self', 'region_name')},
    'area_complete': {'P': ('az', 'area_complete'), 'A': ('az', 'area_complete'), 'S': None},
    'dominant_peak_code': {'P': None, 'A': ('self', 'dominant_peak_code'), 'S': ('self', 'dominant_peak_code')},
    'dominant_peak_dist_m': {'P': None, 'A': ('self', 'dominant_peak_dist_m'), 'S': ('self', 'dominant_peak_dist_m')},
}

# 起動と書き出し（LLD 7.5.2）
_CONFIG_KEYS_USED = (
    'data_dir',
    'log_dir',
    'provisional_code_max_prefix',
    'unmatched_summit_threshold',
    'sota_geojson_version',
)
# 警告 GT1 の「確かめる列」（どれも _SHEET_COLUMNS にある列）
_DEFECT_COLUMNS = {
    'unmatched_over_threshold': 'match_status',
    'is_area_incomplete': 'area_complete',
    'is_key_col_unresolved': 'key_col_resolved',
}

# モジュールの状態（LLD 7.5.2）
_config_opt: str = ''  # メッセージの {config_opt}
_outputs_placed: bool = False  # write_summit_outputs が 2 つ目の置き換えまで済ませた
_replacing: bool = False  # write_summit_outputs が 1 つ目の置き換えに入った
_check_refs: bool = False  # 起動前提条件の検査で呼ばれた（--check-refs）


# --- 型（LLD 7.5.2。slots=True は付けない） ---


@dataclass(frozen=True)
class _Args:
    """起動の引数。"""

    config: str
    check_refs: bool


@dataclass(frozen=True)
class PeakZones:
    """1 つのピークの AZ と delete判定ゾーン。"""

    activation: cmp5_common.ZoneFeature
    delete: cmp5_common.ZoneFeature


@dataclass(frozen=True)
class Summit:
    """現役のサミット 1 件。"""

    code: str
    name: str
    alt_m: str
    lat: str
    lon: str
    line_no: int


@dataclass(frozen=True)
class SummitsList:
    """SOTA サミットリスト CSV を読んだ結果。"""

    ref_date: datetime.date
    summits: list[Summit]
    retired_count: int
    retired_codes: frozenset[str]
    region_assocs: dict[str, frozenset[str]]


@dataclass(frozen=True)
class Application:
    """登録変更リストの申請 1 件。"""

    action: str
    summit_id: str | None
    lat: str | None
    lon: str | None
    new_elev: str | None
    applicant: str
    applied_on: str
    years: tuple[int, ...]
    first_seen: tuple[int, int]
    action_text: str
    target_text: str


@dataclass(frozen=True)
class YearUpdate:
    """年の表の Update の日付。"""

    year: int
    update: str


@dataclass(frozen=True)
class Notice:
    """登録変更リストの知らせる行 1 件。"""

    kind: str
    reason: str
    year: int
    row: int | None
    action: str
    target: str
    applicant: str
    applied_on: str
    value: str


@dataclass(frozen=True)
class UpdateList:
    """登録変更リストを読んだ結果。"""

    file_name: str
    applications: list[Application]
    updates: list[YearUpdate]
    notices: list[Notice]
    row_count: int


@dataclass(frozen=True)
class RegionFeature:
    """地域の GeoJSON の Feature。"""

    assoc: str
    area_code: str
    region_name: str
    geometry: dict


@dataclass(frozen=True)
class MunicipalityFeature:
    """市区町村の GeoJSON の Feature。"""

    municipality: str
    code: str
    geometry: dict


@dataclass(frozen=True)
class Boundaries:
    """地域と市区町村の GeoJSON を読んだ結果。None はファイルが無い印。"""

    regions: list[RegionFeature] | None
    municipalities: list[MunicipalityFeature] | None
    warnings: list[tuple[str, str]]


@dataclass(frozen=True)
class SpatialIndex:
    """STRtree と、その位置が指すものの鍵。"""

    tree: shapely.STRtree
    keys: list


@dataclass(frozen=True)
class SpatialIndexes:
    """突き合わせと照合の索引。"""

    activation: SpatialIndex
    delete: SpatialIndex
    regions: SpatialIndex | None
    municipalities: SpatialIndex | None


@dataclass(frozen=True)
class AzOverlap:
    """2 つ以上のピークの AZ に含まれるサミット 1 件。"""

    summit: Summit
    pixels: tuple[tuple[int, int], ...]
    chosen: tuple[int, int]


@dataclass(frozen=True)
class ActivationMatch:
    """match_activation_zones の結果。"""

    summit_peak: dict[str, tuple[int, int]]
    peak_summits: dict[tuple[int, int], list[Summit]]
    peak_status: dict[tuple[int, int], str]
    overlaps: list[AzOverlap]


@dataclass(frozen=True)
class DominantPeak:
    """delete のサミットの主ピーク。"""

    pixel: tuple[int, int]
    dist_m: float


@dataclass(frozen=True)
class DeleteMatch:
    """match_delete_zones の結果。"""

    summit_status: dict[str, str]
    dominant: dict[str, DominantPeak]
    peak_status: dict[tuple[int, int], str]
    unmatched: list[Summit]


@dataclass(frozen=True)
class LocatePoint:
    """所在地を調べる点。"""

    kind: str
    key: object
    lat: str
    lon: str


@dataclass(frozen=True)
class Location:
    """点の所在地。"""

    region: RegionFeature | None
    municipality: str


@dataclass(frozen=True)
class OutsidePoint:
    """どれかの層に入らなかった点。"""

    point: LocatePoint
    layers: tuple[str, ...]


@dataclass(frozen=True)
class RegionMatch:
    """locate_regions の結果。"""

    locations: dict[tuple[str, object], Location]
    outside: list[OutsidePoint]


@dataclass(frozen=True)
class SotaNames:
    """SOTA 既存サミット GeoJSON の山岳名。"""

    names: dict[str, str]
    warnings: list[tuple[str, str]]


@dataclass(frozen=True)
class PeakAttrs:
    """1 つのピークの属性。"""

    points: int | None
    is_band_change_candidate: bool | None
    category: str
    review_reason: str
    review_group_id: str
    summit_name_jp: str
    rationale: str


@dataclass(frozen=True)
class SummitAttrs:
    """1 つのサミットの属性。"""

    match_status: str
    sota_points: int | None
    category: str
    review_reason: str
    review_group_id: str
    summit_name_jp: str
    dominant_peak_code: str
    dominant_peak_dist_m: float | None
    rationale: str


@dataclass(frozen=True)
class ReviewGroup:
    """ambiguous のピーク 1 つの確認グループ。"""

    group_id: str
    pixel: tuple[int, int]
    az_codes: tuple[str, ...]
    held_codes: tuple[str, ...]


@dataclass(frozen=True)
class NullPoints:
    """ポイントを決められなかったものの一覧（警告 PT1 の材料）。"""

    peaks: tuple[tuple[int, int], ...]
    summits: tuple[Summit, ...]
    band_false: tuple[tuple[int, int], ...]


@dataclass(frozen=True)
class Attributes:
    """derive_attributes の結果。"""

    peaks: dict[tuple[int, int], PeakAttrs]
    summits: dict[str, SummitAttrs]
    groups: list[ReviewGroup]
    null_points: NullPoints


@dataclass(frozen=True)
class PendingRow:
    """1 つの行の申請の値。"""

    applications: tuple[dict, ...]
    match: str
    note: str


@dataclass(frozen=True)
class Pending:
    """match_pending_applications の結果。"""

    rows: dict[tuple[str, object], PendingRow]
    notices: list[Notice]
    taken: int


@dataclass(frozen=True)
class Metadata:
    """build_metadata の結果。"""

    items: dict
    warnings: list[tuple[str, str]]


@dataclass(frozen=True)
class SummitFeatures:
    """build_summit_features の結果。"""

    features: list[dict]
    text: str


# --- 止まり方とメッセージ（LLD 7.5.3・7.5.4） ---


def _stop(what: str, action: str, code: int = common.EXIT_ERROR) -> None:
    """ERROR を出して止まる（戻らない）。"""
    common.log_error(what, action)
    sys.exit(code)


def _redo() -> str:
    """メッセージの {redo}。_config_opt は main が決めるので、呼ぶたびに作る。"""
    return f'scripts/run_pipeline.sh{_config_opt} を --phase なしで起動して、フェーズ2 から通しでやり直す'


def _rerun4() -> str:
    """メッセージの {rerun4}。--phase 4 は引数なので、{config_opt} はその後ろに入れる。"""
    return f'scripts/run_pipeline.sh --phase 4{_config_opt} を起動し直す'


def _rerun_refs() -> str:
    """メッセージの {rerun_refs}（SS と UX の案内の終わり）。点検は何も消していないので、同じ引数で起動し直す。"""
    return '止まったコマンドを同じ引数で起動し直す' if _check_refs else _rerun4()


def _loggable(text: str) -> str:
    """ログに書けない字を逃がす（LLD 7.5.3 の前置き）。対になっていないサロゲートを \\uXXXX の 6 字の ASCII にする。"""
    return text.encode('utf-8', 'backslashreplace').decode('utf-8')


def _cmp1() -> str:
    """メッセージの {cmp1}（地域と市区町村の GeoJSON が無いときの案内）。"""
    return (
        f'venv/bin/python3 scripts/preprocess_boundaries.py{_config_opt} で地域と市区町村の GeoJSON を作り'
        '（無いファイルがあれば --rebuild が無くても作り直す）、'
        f'venv/bin/python3 scripts/fetch_tiles.py{_config_opt} を起動して取得完了の記録を作り直してから、{_redo()}'
    )


def _cmp1_rebuild() -> str:
    """メッセージの {cmp1_rebuild}（地域と市区町村の GeoJSON の中身が壊れているときの案内）。"""
    return (
        f'venv/bin/python3 scripts/preprocess_boundaries.py{_config_opt} --rebuild'
        ' で地域と市区町村の GeoJSON を作り直し、'
        f'venv/bin/python3 scripts/fetch_tiles.py{_config_opt} を起動して取得完了の記録を作り直してから、{_redo()}'
    )


def _cmp1_check(path: str) -> str:
    """メッセージの {cmp1_check}（地域と市区町村の GeoJSON が権限や種類で読めないときの案内）。"""
    return (
        f'{path} の読み取りの権限と、通常のファイルかを確かめて直してから、{_rerun4()}'
        f'（直せないときは {_cmp1_rebuild()}）'
    )


def _read_reason(e: OSError | UnicodeDecodeError) -> str:
    """メッセージの {reason}（LLD 7.5.3 の前置き。OSError の strerror、無ければ str(e)。デコードの誤りは固定の文）。"""
    return 'UTF-8 として読めない' if isinstance(e, UnicodeDecodeError) else e.strerror or str(e)


def _open_input(path: str, mode: str, **kwargs) -> IO:
    """ローカルの入力ファイルを開く（LLD 2.3「入力ファイルの開き方」の 3・4。2.1.3 の同名の関数と同じ形）。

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


# --- 読み込み ---


def match_zones_to_peaks(
    peaks: dict[tuple[int, int], cmp5_common.MergedPeakRow],
    zones: list[cmp5_common.ZoneFeature],
    path: str,
) -> dict[tuple[int, int], PeakZones]:
    """ゾーンを Z15 の画素でピークに突き合わせる。食い違いはすべて集めて MZ1 で止まる。"""
    table = {(zone.pixel, zone.kind): zone for zone in zones}
    unknown = [zone for zone in zones if zone.pixel not in peaks]
    missing: list[tuple[tuple[int, int], tuple[str, ...]]] = []
    for pixel in peaks:
        kinds = tuple(
            kind for kind in (cmp5_common.ACTIVATION_ZONE, cmp5_common.DELETE_ZONE) if (pixel, kind) not in table
        )
        if kinds:
            missing.append((pixel, kinds))
    if unknown or missing:
        items = [
            f'{zone.properties["peak_lat"].text},{zone.properties["peak_lon"].text} の {zone.kind}'
            '（ピークが merged_peak.csv に無い）'
            for zone in unknown
        ]
        for pixel, kinds in missing:
            values = peaks[pixel].values
            items.append(
                f'{values["peak_lat"]},{values["peak_lon"]} の {"・".join(kinds)}'
                '（ゾーンが merged_peak.geojson に無い）'
            )
        _stop(f'merged_peak.geojson のゾーンが merged_peak.csv と食い違う: {path}: {"、".join(items)}', _redo())
    return {
        pixel: PeakZones(table[(pixel, cmp5_common.ACTIVATION_ZONE)], table[(pixel, cmp5_common.DELETE_ZONE)])
        for pixel in peaks
    }


def _input_error_advice(symbol: str) -> str:
    """cmp5_common.InputError の symbol に対する 2 行目の文。どれも {redo}。"""
    if symbol not in ('MP1', 'MP2', 'MP3', 'ZF1', 'ZF2', 'ZF3', 'ZF4'):
        raise ValueError(f'知らない symbol: {symbol}')
    return _redo()


def _summits_advice(path: str) -> str:
    """メッセージの {summits_advice}。"""
    return f'SOTA サミットリスト CSV を提供元から落とし直して {path} に置いてから、{_rerun_refs()}'


def _summits_unreadable(path: str, e: OSError | UnicodeDecodeError) -> None:
    """SS2 で止まる（戻らない）。"""
    _stop(
        f'SOTA サミットリスト CSV を読めない: {path}: {_read_reason(e)}',
        f'{path} の読み取りの権限と、UTF-8 で保存されていることを確かめるか、'
        f'提供元から落とし直して {path} に置いてから、{_rerun_refs()}',
    )


def _summits_format_error(path: str, detail: str) -> None:
    """SS3 で止まる（戻らない）。"""
    _stop(f'SOTA サミットリスト CSV の書式が違う: {path}: {detail}', _summits_advice(path))


def _summits_value_error(path: str, detail: str) -> None:
    """SS4 で止まる（戻らない）。"""
    _stop(f'SOTA サミットリスト CSV の値が読めない: {path}: {detail}', _summits_advice(path))


def _parse_dmy(text: str) -> datetime.date | None:
    """DD/MM/YYYY の日付。字句が合わないか、暦に無ければ None。"""
    m = _DMY_RE.fullmatch(text)
    if m is None:
        return None
    try:
        return datetime.date(int(m[3]), int(m[2]), int(m[1]))
    except ValueError:
        return None


def _check_summit_record(path: str, line_no: int, record: list[str], pos: dict[str, int]) -> datetime.date:
    """JA で始まる記録の使う列を確かめ、ValidTo の日付を返す。外れたら SS4 で止まる。"""
    need = max(pos.values()) + 1
    if len(record) < need:
        _summits_value_error(path, f'{line_no} 行目の欄が足りない: 使う列は {need} 欄目まで、この行は {len(record)} 欄')
    for name, axis in (('Latitude', 'lat'), ('Longitude', 'lon')):
        value = record[pos[name]]
        if not cmp5_common.is_valid_coord(value, axis):
            _summits_value_error(path, f'{line_no} 行目の {name} が 座標として読めない: {value}')
    alt = record[pos['AltM']]
    if not _INTEGER_RE.fullmatch(alt):
        _summits_value_error(path, f'{line_no} 行目の AltM が 整数として読めない: {alt}')
    valid_to = record[pos['ValidTo']]
    date = _parse_dmy(valid_to)
    if date is None:
        _summits_value_error(path, f'{line_no} 行目の ValidTo が DD/MM/YYYY の日付として読めない: {valid_to}')
    return date


def read_summits_list(path: str) -> SummitsList:
    """SOTA サミットリスト CSV を読む。誤りは SS1〜SS5 で止まる。"""
    try:
        f = _open_input(path, 'r', encoding='utf-8-sig', newline='')
    except (FileNotFoundError, NotADirectoryError):
        _stop(f'SOTA サミットリスト CSV が無い: {path}', _summits_advice(path))
    except OSError as e:
        _summits_unreadable(path, e)
    ref_date: datetime.date | None = None
    pos: dict[str, int] | None = None
    line_no = 0
    # JA で始まる記録: (行番号, 記録, ValidTo の日付)。ファイルの順
    checked: list[tuple[int, list[str], datetime.date]] = []
    with f:
        reader = csv.reader(f, strict=True)
        while True:
            line_no += 1
            try:
                record = next(reader, None)
            except (OSError, UnicodeDecodeError) as e:
                _summits_unreadable(path, e)
            except csv.Error as e:
                _summits_format_error(path, f'{line_no} 行目を CSV として読めない: {e}')
            if record is None:
                break
            if line_no == 1:
                first = record[0] if record else ''
                m = _SUMMITS_DATE_RE.fullmatch(first)
                if m is None:
                    _summits_format_error(path, f'1 行目が SOTA Summits List (Date=DD/MM/YYYY) の形でない: {first}')
                try:
                    ref_date = datetime.date(int(m[3]), int(m[2]), int(m[1]))
                except ValueError:
                    _summits_format_error(path, f'基準日が暦に無い: {first}')
            elif line_no == 2:
                for name in _SUMMITS_COLUMNS:
                    if name not in record:
                        _summits_format_error(path, f'見出しに列 {name} が無い')
                pos = {name: record.index(name) for name in _SUMMITS_COLUMNS}
            elif record:
                code_pos = pos['SummitCode']
                if len(record) > code_pos and record[code_pos].startswith('JA'):
                    checked.append((line_no, record, _check_summit_record(path, line_no, record, pos)))
    if ref_date is None:
        _summits_format_error(path, '基準日の行が無い')
    if pos is None:
        _summits_format_error(path, '見出しの行が無い')
    lines_of: dict[str, list[int]] = {}
    for n, record, _ in checked:
        lines_of.setdefault(record[pos['SummitCode']], []).append(n)
    duplicates = [f'{code}（{"、".join(map(str, nos))} 行目）' for code, nos in lines_of.items() if len(nos) >= 2]
    if duplicates:
        _stop(
            f'SOTA サミットリスト CSV に同じ SummitCode の行が 2 つ以上ある: {path}: {"、".join(duplicates)}',
            _summits_advice(path),
        )
    summits: list[Summit] = []
    retired_codes: set[str] = set()
    retired_count = 0
    assocs: dict[str, set[str]] = {}
    for n, record, valid_to in checked:
        code = record[pos['SummitCode']]
        if valid_to >= ref_date:
            name, alt, lat, lon = (record[pos[k]] for k in ('SummitName', 'AltM', 'Latitude', 'Longitude'))
            summits.append(Summit(code, name, alt, lat, lon, n))
        else:
            retired_count += 1
            retired_codes.add(code)
        m = _SUMMIT_CODE_RE.fullmatch(code)
        if m is not None:
            assocs.setdefault(m[2], set()).add(m[1])
    return SummitsList(
        ref_date,
        summits,
        retired_count,
        frozenset(retired_codes),
        {region: frozenset(names) for region, names in assocs.items()},
    )


def _update_advice(directory: str) -> str:
    """メッセージの {update_advice}（{dir} は directory）。"""
    return (
        f'登録変更リストのページを元のまま保存し直して {directory} に置く'
        '（ブラウザの保存の種類によっては、HTML に作り直されて XHTML として読めなくなる）。'
        f'直してから、{_rerun_refs()}'
    )


def _updatelist_unreadable(path: str, e: OSError) -> None:
    """UX2 で止まる（戻らない）。"""
    what = f'登録変更リストを読めない: {path}: {_read_reason(e)}'
    _stop(what, f'{path} の読み取りの権限を確かめてから、{_rerun_refs()}')


def find_updatelist(ref_dir: str) -> str:
    """ref_dir の中の登録変更リストのうち、年が最大のもののパスを返す。誤りは UX1・UX2 で止まる。"""
    try:
        names = os.listdir(ref_dir)
    except (FileNotFoundError, NotADirectoryError):
        names = []
    except OSError as e:
        _updatelist_unreadable(ref_dir, e)
    found: list[tuple[int, str]] = []
    for name in names:
        m = _UPDATELIST_RE.fullmatch(name)
        if m is None:
            continue
        try:
            st = os.stat(os.path.join(ref_dir, name))
        except (FileNotFoundError, NotADirectoryError):
            continue
        except OSError:
            found.append((int(m[1]), name))  # 確かめられない名前も候補に入れる。読めるかは read_updatelist が見る
            continue
        if stat.S_ISREG(st.st_mode):
            found.append((int(m[1]), name))
    if not found:
        _stop(
            f'登録変更リストが無い: {ref_dir}（ファイル名が sota_updatelist_<4 桁の年>.xhtml の形のもの）',
            _update_advice(ref_dir),
        )
    return os.path.join(ref_dir, max(found)[1])


class _UnsafeXml(Exception):
    """登録変更リストに内部サブセットか実体の宣言がある（read_updatelist の 1。内部の例外）。"""


def _reject_doctype(_name, _system_id, _public_id, has_internal_subset) -> None:
    """expat の StartDoctypeDeclHandler。内部サブセットがあれば _UnsafeXml を上げる。"""
    if has_internal_subset:
        raise _UnsafeXml('内部サブセットがある')


def _reject_entity(*_args) -> None:
    """expat の EntityDeclHandler。呼ばれたら _UnsafeXml を上げる（内部サブセットが無ければ来ない。念のため）。"""
    raise _UnsafeXml('実体の宣言がある')


def _updatelist_not_xhtml(path: str, detail: str) -> None:
    """UX3 で止まる（戻らない）。"""
    _stop(f'登録変更リストが XHTML として読めない: {path}: {detail}', _update_advice(os.path.dirname(path)))


def _updatelist_bad_table(path: str, detail: str) -> None:
    """UX4 で止まる（戻らない）。"""
    _stop(
        f'登録変更リストの表を読めず、使う列を見出しの文字で特定できない: {path}: {detail}',
        _update_advice(os.path.dirname(path)),
    )


def _local(tag: str) -> str:
    """名前空間を除いた局所名（tag の最後の } より後ろ）。"""
    return tag.rsplit('}', 1)[-1]


def _norm(text: str) -> str:
    """NFKC で揃え、空白の並び（str.split() の区切り）を半角の空白 1 つにして前後を除く。"""
    return ' '.join(unicodedata.normalize('NFKC', text).split())


def _no_space(text: str) -> str:
    """空白をすべて除く（見出しを比べる形）。"""
    return ''.join(text.split())


def _cell_text(cell: ET.Element) -> str:
    """セルの中の文字を文書の順につなぐ（局所名が br の要素は空白 1 つ）。

    入れ子が深くても再帰の上限に当たらないよう、明示のスタックで歩く。スタックの要素は、開く要素か、
    そのまま足す文字（子の tail）で、子は後ろから積む（先の子から取り出される）。
    """
    parts: list[str] = []
    stack: list[ET.Element | str] = [cell]
    while stack:
        item = stack.pop()
        if isinstance(item, str):
            parts.append(item)
        elif item is not cell and _local(item.tag) == 'br':
            parts.append(' ')
        else:
            if item.text:
                parts.append(item.text)
            for child in reversed(item):
                if child.tail:
                    stack.append(child.tail)
                stack.append(child)
    return ''.join(parts)


def _span(cell: ET.Element, name: str) -> int:
    """rowspan・colspan。_SPAN_RE.fullmatch に合えばその数、無いか合わなければ 1（上限は先に確かめてある）。"""
    value = cell.get(name)
    return int(value) if value is not None and _SPAN_RE.fullmatch(value) else 1


def _title_year(texts: list[str]) -> int | None:
    """その行自身のセルの文字（_norm した形）が題の行なら年、そうでなければ None。"""
    years = [m for t in texts if (m := _TITLE_YEAR_RE.fullmatch(t))]
    if years and any(_no_space(t) == _TITLE_TEXT for t in texts):
        return int(years[0][1])
    for t in texts:
        m = _TITLE_FULL_RE.fullmatch(t)
        if m is not None:
            return int(m[1])
    return None


def _update_date(texts: list[str]) -> str | None:
    """Update の行なら日付の字句、そうでなければ None。"""
    if 'Update' not in texts:
        return None
    for t in texts:
        if _UPDATE_DATE_RE.fullmatch(t):
            try:
                datetime.date.fromisoformat(t)
            except ValueError:
                continue
            return t
    return None


def _table_rows(table: ET.Element) -> list[list[ET.Element]]:
    """table の直下の tr と、直下の thead・tbody・tfoot の直下の tr を文書の順に集め、各 tr の直下の td・th を返す。"""
    trs: list[ET.Element] = []
    for child in table:
        name = _local(child.tag)
        if name == 'tr':
            trs.append(child)
        elif name in ('thead', 'tbody', 'tfoot'):
            trs.extend(e for e in child if _local(e.tag) == 'tr')
    return [[c for c in tr if _local(c.tag) in ('td', 'th')] for tr in trs]


def _build_grid(
    path: str, rows: list[list[ET.Element]], texts: list[list[str]], titles: list[int | None]
) -> list[list[str]]:
    """最初の題の行からの行を格子に展開する（read_updatelist の 4）。行ごとの列の文字の並びを返す。"""
    for cells in rows:
        for cell in cells:
            for name in ('rowspan', 'colspan'):
                value = cell.get(name)
                # 桁が多い値は int にする前に上限を超える（大きな字句の int の変換に頼らない）
                if (
                    value is not None
                    and _SPAN_RE.fullmatch(value)
                    and (len(value) > len(str(_SPAN_MAX)) or int(value) > _SPAN_MAX)
                ):
                    _updatelist_bad_table(path, f'rowspan か colspan の値が {_SPAN_MAX} を超える: {value}')
    grid: list[list[str]] = []
    carried: dict[int, tuple[str, int]] = {}  # 上の行から延びている列 → (文字, この行から数えて残りの行数)
    for cells, cell_texts, year in zip(rows, texts, titles, strict=True):
        if year is not None:
            carried = {}  # 題の行は、上から延びている rowspan を捨ててから置く
        line = {col: text for col, (text, _) in carried.items()}
        following = {col: (text, n - 1) for col, (text, n) in carried.items() if n > 1}
        col = 0
        for cell, text in zip(cells, cell_texts, strict=True):
            while col in carried:
                col += 1
            colspan, rowspan = _span(cell, 'colspan'), _span(cell, 'rowspan')
            for c in range(col, col + colspan):
                if c in carried:
                    _updatelist_bad_table(path, 'セルが重なる')
                line[c] = text
                if rowspan >= 2:
                    following[c] = (text, rowspan - 1)
            col += colspan
        carried = following
        grid.append([line.get(c, '') for c in range(max(line, default=-1) + 1)])
    return grid


def _applied(text: str) -> tuple[str, str]:
    """申請者・申請日の欄から (申請者, 申請日) を求める（read_updatelist の 6 の 1）。"""
    m = _APPLIED_RE.search(text)
    if m is not None:
        try:
            date = datetime.date(int(m[1]), int(m[2]), int(m[3]))
        except ValueError:
            date = None
        if date is not None:
            return _norm(text[: m.start()] + ' ' + text[m.end() :]), date.isoformat()
    return text, ''


def read_updatelist(path: str) -> UpdateList:
    """登録変更リストを読み、申請の並びを作る。誤りは UX2〜UX4 で止まる。"""
    # 1. 読む
    try:
        f = _open_input(path, 'rb')
        with f:
            data = f.read()
    except OSError as e:
        _updatelist_unreadable(path, e)
    parser = xml.parsers.expat.ParserCreate()
    parser.StartDoctypeDeclHandler = _reject_doctype
    parser.EntityDeclHandler = _reject_entity
    try:
        parser.Parse(data, True)
    except (_UnsafeXml, xml.parsers.expat.ExpatError, LookupError, ValueError) as e:
        # LookupError は知らない符号化、ValueError は expat が読めない多バイトの符号化（Shift_JIS など）の宣言
        _updatelist_not_xhtml(path, str(e))
    try:
        root = ET.fromstring(data)
    except ET.ParseError as e:
        _updatelist_not_xhtml(path, str(e))
    # 2. 表と行
    table = next((e for e in root.iter() if _local(e.tag) == 'table'), None)
    if table is None:
        _updatelist_bad_table(path, '表が無い')
    rows = _table_rows(table)
    # 3. セルの文字（その行自身のセル）。題の行の年
    texts = [[_norm(_cell_text(c)) for c in cells] for cells in rows]
    titles = [_title_year(t) for t in texts]
    first = next((i for i, y in enumerate(titles) if y is not None), None)
    if first is None:
        _updatelist_bad_table(path, '年の表の題の行が無い')
    rows, texts, titles = rows[first:], texts[first:], titles[first:]
    # 4. 格子
    grid = _build_grid(path, rows, texts, titles)
    # 5・6. 年の表ごとに見出しと申請の行を読む
    starts = [i for i, y in enumerate(titles) if y is not None] + [len(rows)]
    seen_years: set[int] = set()
    updates: list[YearUpdate] = []
    notices: list[Notice] = []
    applications: list[Application] = []
    index_of: dict[tuple, int] = {}  # 重ね合わせの鍵 → applications の添字
    row_count = 0
    for start, end in zip(starts[:-1], starts[1:], strict=True):
        year = titles[start]
        if year in seen_years:
            _updatelist_bad_table(path, f'{year} 年の表が 2 つある')
        seen_years.add(year)
        head = next((i for i in range(start + 1, end) if any(_no_space(t) == 'アクション' for t in texts[i])), None)
        if head is None or head + 1 >= end:
            _updatelist_bad_table(path, f'{year} 年の表に見出しの行（アクション のセルを持つ行）が無い')
        update = next((d for i in range(start + 1, head) if (d := _update_date(texts[i])) is not None), None)
        if update is None:
            updates.append(YearUpdate(year, ''))
            notices.append(Notice('unreadable_update', _REASON_UPDATE, year, None, '', '', '', '', ''))
        else:
            updates.append(YearUpdate(year, update))
        upper = [_no_space(t) for t in grid[head]]
        lower = [_no_space(t) for t in grid[head + 1]]
        width = max(len(upper), len(lower))
        upper += [''] * (width - len(upper))
        lower += [''] * (width - len(lower))
        cols: list[int] = []
        for name, up, low in _COLUMNS:
            col = next((c for c in range(width) if upper[c] == up and (low is None or lower[c] == low)), None)
            if col is None:
                _updatelist_bad_table(path, f'{year} 年の表の見出しで {name} の列を特定できない')
            cols.append(col)
        for row_no, i in enumerate(range(head + 2, end), start=1):
            line = grid[i]
            action_text, target, elev, position, who = (line[c] if c < len(line) else '' for c in cols)
            if not action_text:
                continue
            applicant, applied_on = _applied(who)  # どの読めない理由のときも先に求める
            action = _ACTIONS.get(action_text)
            lat = lon = summit_id = new_elev = None
            problem: tuple[str, str] | None = None  # 読めない欄の (reason, value)
            if action is None:
                problem = (_REASON_ACTION, action_text)  # row_count に数えない
            else:
                row_count += 1
                if action == 'change' and not elev:
                    continue  # 変更後の標高の欄が空の変更は、ほかの欄を読まず、取り込まず知らせない
                if action == 'add':
                    parts = [p for p in re.split(r'[,、 ]+', position) if p]
                    if (
                        len(parts) == 2
                        and cmp5_common.is_valid_coord(parts[0], 'lat')
                        and cmp5_common.is_valid_coord(parts[1], 'lon')
                    ):
                        lat, lon = parts
                    else:
                        problem = (_REASON_POSITION, position)
                elif _SUMMIT_ID_RE.fullmatch(target):
                    summit_id = target
                else:
                    problem = (_REASON_ID, target)
                if problem is None and action == 'change':
                    stripped = (elev[:-1] if elev.endswith('m') else elev).strip()
                    if _ELEV_RE.fullmatch(stripped):
                        new_elev = stripped
                    else:
                        problem = (_REASON_ELEV, elev)
                if problem is None and not applied_on:
                    problem = (_REASON_DATE, who)
            if problem is not None:
                reason, value = problem
                notices.append(
                    Notice('unreadable_row', reason, year, row_no, action_text, target, applicant, applied_on, value)
                )
                continue
            # 7. 重ね合わせ（座標と標高は 10 進の値で比べる。先の字句を残す）
            place = summit_id if summit_id is not None else (decimal.Decimal(lat), decimal.Decimal(lon))
            key = (
                action,
                place,
                decimal.Decimal(new_elev) if new_elev is not None else None,
                applicant,
                applied_on,
            )
            k = index_of.get(key)
            if k is None:
                index_of[key] = len(applications)
                applications.append(
                    Application(
                        action,
                        summit_id,
                        lat,
                        lon,
                        new_elev,
                        applicant,
                        applied_on,
                        (year,),
                        (year, row_no),
                        action_text,
                        target,
                    )
                )
            elif year not in applications[k].years:
                a = applications[k]
                applications[k] = Application(
                    a.action,
                    a.summit_id,
                    a.lat,
                    a.lon,
                    a.new_elev,
                    a.applicant,
                    a.applied_on,
                    a.years + (year,),
                    a.first_seen,
                    a.action_text,
                    a.target_text,
                )
    return UpdateList(os.path.basename(path), applications, updates, notices, row_count)


# 地域と市区町村の GeoJSON（LLD 7.5.3 の read_boundaries・build_spatial_indexes）
_REGION_NAMES = ('assoc', 'area_code', 'region_name')
_MUNICIPALITY_NAMES = ('municipality', 'code')
_GEOMETRY_ERRORS = (ValueError, shapely.errors.ShapelyError)


def _reject_constant(token: str) -> None:
    """json.load の parse_constant。NaN・Infinity・-Infinity を数として受けない。"""
    raise ValueError(f'{token} は JSON の数でない')


def _is_position(value: object) -> bool:
    """位置: 要素がすべて数（bool でない int か float）で、2 つ以上あるリスト。"""
    return isinstance(value, list) and len(value) >= 2 and all(type(v) in (int, float) for v in value)


def _is_ring(value: object) -> bool:
    """環: 位置が 4 つ以上で、最初と最後の位置が同じ値のリスト。"""
    return (
        isinstance(value, list) and len(value) >= 4 and all(_is_position(p) for p in value) and value[0] == value[-1]
    )


def _is_polygon(value: object) -> bool:
    """Polygon の coordinates: 環が 1 つ以上のリスト。"""
    return isinstance(value, list) and len(value) >= 1 and all(_is_ring(r) for r in value)


def _has_polygon_shape(kind: str, coordinates: object) -> bool:
    """json.load で読んだ coordinates が kind（Polygon か MultiPolygon）の形か。

    shapely は空の座標・true・数の文字列・閉じていない環を補って読むので、形を作る前に見る。
    見る深さは種類ごとに決まっていて、再帰しない（深い入れ子もここで偽になる）。
    """
    if kind == 'Polygon':
        return _is_polygon(coordinates)
    return isinstance(coordinates, list) and len(coordinates) >= 1 and all(_is_polygon(p) for p in coordinates)


def _plain(value):
    """座標の list を再帰して、数（JsonNumber・int・float）を float にする。有限の数にならなければ ValueError。"""
    if isinstance(value, list):
        return [_plain(v) for v in value]
    try:
        number = float(value.text if isinstance(value, cmp5_common.JsonNumber) else value)
    except OverflowError:  # float の範囲を超える整数
        number = math.inf
    if not math.isfinite(number):
        raise ValueError('座標が有限の数でない')
    return number


def _to_shape(geometry: dict) -> shapely.Geometry:
    """GeoJSON の geometry から shapely の形を作る（形を直さない。作れなければ例外のまま伝える）。"""
    return shapely.geometry.shape({'type': geometry['type'], 'coordinates': _plain(geometry['coordinates'])})


def _read_layer(path: str, target: str, names: tuple[str, ...]) -> list[dict] | None:
    """地域か市区町村の GeoJSON を読んで検査し、Feature の geometry と properties の対を返す。無ければ None。

    誤りは BD1・BD2 で止まる。無い（FileNotFoundError・NotADirectoryError）ときだけ None を返す。
    """
    try:
        f = _open_input(path, 'r', encoding='utf-8')
    except (FileNotFoundError, NotADirectoryError):
        return None
    except OSError as e:
        _stop(f'{target}の GeoJSON を読めない: {path}: {_read_reason(e)}', _cmp1_check(path))
    try:
        with f:
            data = json.load(f, parse_constant=_reject_constant)
    except UnicodeDecodeError as e:
        _stop(f'{target}の GeoJSON を読めない: {path}: {_read_reason(e)}', _cmp1_rebuild())
    except OSError as e:
        _stop(f'{target}の GeoJSON を読めない: {path}: {_read_reason(e)}', _cmp1_check(path))
    except RecursionError:
        _stop(f'{target}の GeoJSON を読めない: {path}: 入れ子が深すぎる', _cmp1_rebuild())
    except ValueError as e:
        _stop(f'{target}の GeoJSON を読めない: {path}: {e}', _cmp1_rebuild())

    def bad_format(detail: str) -> None:
        _stop(f'{target}の GeoJSON の書式が違う: {path}: {detail}', _cmp1_rebuild())

    if not (
        isinstance(data, dict) and data.get('type') == 'FeatureCollection' and isinstance(data.get('features'), list)
    ):
        bad_format('FeatureCollection でない')
    features = []
    for n, item in enumerate(data['features'], start=1):
        properties = item.get('properties') if isinstance(item, dict) else None
        if isinstance(properties, dict):
            missing = next((name for name in names if not isinstance(properties.get(name), str)), None)
        else:
            missing = names[0]
        if missing is not None:
            bad_format(f'{n} 番目の Feature の properties に {missing} が無いか文字列でない')
        geometry = item.get('geometry')
        if not (isinstance(geometry, dict) and geometry.get('type') in ('Polygon', 'MultiPolygon')):
            bad_format(f'{n} 番目の Feature の geometry が Polygon でも MultiPolygon でもない')
        if not _has_polygon_shape(geometry['type'], geometry.get('coordinates')):
            bad_format(
                f'{n} 番目の Feature の geometry を作れない: coordinates が {geometry["type"]} の形でない'
                '（作り直しても同じ所で止まるときは、元の N03 の形を確かめる）'
            )
        try:
            _to_shape(geometry)  # 作った形は捨てる（索引は build_spatial_indexes が作る）
        except _GEOMETRY_ERRORS as e:
            bad_format(f'{n} 番目の Feature の geometry を作れない: {e}')
        features.append({'geometry': geometry, 'properties': properties})
    return features


def read_boundaries(regions_path: str, municipalities_path: str) -> Boundaries:
    """地域と市区町村の GeoJSON を読む。無いファイルは None にして warnings に足し、誤りは BD1・BD2 で止まる。"""
    warnings: list[tuple[str, str]] = []
    raw = _read_layer(regions_path, '地域', _REGION_NAMES)
    regions: list[RegionFeature] | None = None
    if raw is None:
        warnings.append(
            (
                'BN1',
                f'地域の GeoJSON が無い: {regions_path}。仮サミットコードのエリアがすべて ZZ になり、'
                'region_name が空文字になる（全国の実行では仮サミットコードの連番上限で止まりうる）',
            )
        )
    else:
        regions = [
            RegionFeature(*(item['properties'][name] for name in _REGION_NAMES), item['geometry']) for item in raw
        ]
    raw = _read_layer(municipalities_path, '市区町村', _MUNICIPALITY_NAMES)
    municipalities: list[MunicipalityFeature] | None = None
    if raw is None:
        warnings.append(('BN2', f'市区町村の GeoJSON が無い: {municipalities_path}。municipality が空文字になる'))
    else:
        municipalities = [
            MunicipalityFeature(*(item['properties'][name] for name in _MUNICIPALITY_NAMES), item['geometry'])
            for item in raw
        ]
    return Boundaries(regions, municipalities, warnings)


def build_spatial_indexes(peak_zones: dict[tuple[int, int], PeakZones], boundaries: Boundaries) -> SpatialIndexes:
    """ゾーンと地域・市区町村の空間索引（STRtree）を作る。ゾーンの形を作れなければ例外のまま伝える。"""
    pixels = list(peak_zones)
    activation = SpatialIndex(
        shapely.STRtree([_to_shape(peak_zones[pixel].activation.geometry) for pixel in pixels]), pixels
    )
    delete = SpatialIndex(
        shapely.STRtree([_to_shape(peak_zones[pixel].delete.geometry) for pixel in pixels]), list(pixels)
    )
    regions = municipalities = None
    if boundaries.regions is not None:
        shapes = [_to_shape(feature.geometry) for feature in boundaries.regions]
        regions = SpatialIndex(shapely.STRtree(shapes), list(range(len(shapes))))
    if boundaries.municipalities is not None:
        shapes = [_to_shape(feature.geometry) for feature in boundaries.municipalities]
        municipalities = SpatialIndex(shapely.STRtree(shapes), list(range(len(shapes))))
    return SpatialIndexes(activation, delete, regions, municipalities)


# --- 突き合わせ ---


def z15_pixel_center_latlon(pixel: tuple[int, int]) -> tuple[float, float]:
    """Z15 の画素の中心の（緯度, 経度）。LLD 2.4 の式を、書いた順に左から計算する。"""
    gx, gy = pixel
    n = float(2**23)
    x = gx + 0.5
    y = gy + 0.5
    lon = ((x / n) * 360) - 180
    lat = (math.atan(math.sinh(math.pi * (1 - (2 * y) / n))) * 180) / math.pi
    return (lat, lon)


def is_in_zone(lat: float, lon: float, zone: shapely.Geometry) -> bool:
    """点が入る Z15 の画素の中心が、ゾーンの中にあるか（元の点は形に当てない）。"""
    center_lat, center_lon = z15_pixel_center_latlon(cmp5_common.latlon_to_z15_pixel(lat, lon))
    return bool(shapely.contains_xy(zone, center_lon, center_lat))


def _zones_containing(
    lat: float, lon: float, index: SpatialIndex, rank: dict[tuple[int, int], int]
) -> list[tuple[int, int]]:
    """点を含むゾーンのピークの画素を、peaks の鍵の順（rank の昇順）に並べて返す。索引の返す順に頼らない。"""
    center_lat, center_lon = z15_pixel_center_latlon(cmp5_common.latlon_to_z15_pixel(lat, lon))
    positions = index.tree.query(shapely.Point(center_lon, center_lat))
    found = [index.keys[i] for i in positions.tolist() if is_in_zone(lat, lon, index.tree.geometries[i])]
    return sorted(found, key=rank.__getitem__)


def _az_key(peaks: dict[tuple[int, int], cmp5_common.MergedPeakRow], pixel: tuple[int, int]) -> tuple:
    """確定していない重なりで含めるピークを選ぶ key（降順は copy_negate で作る）。"""
    v = peaks[pixel].values
    return (
        decimal.Decimal(v['peak_elev']).copy_negate(),
        decimal.Decimal(v['peak_lat']).copy_negate(),
        decimal.Decimal(v['peak_lon']),
    )


def _delete_key(peaks: dict[tuple[int, int], cmp5_common.MergedPeakRow], pixel: tuple[int, int]) -> tuple:
    """主ピークを選ぶ key。確定は prominence の小さい順、未確定は最大として扱う。"""
    v = peaks[pixel].values
    lat = decimal.Decimal(v['peak_lat']).copy_negate()
    lon = decimal.Decimal(v['peak_lon'])
    if v['key_col_resolved'] == 'true':
        return (0, decimal.Decimal(v['prominence']), lat, lon)
    return (1, decimal.Decimal(0), lat, lon)


def match_activation_zones(
    summits: list[Summit], peaks: dict[tuple[int, int], cmp5_common.MergedPeakRow], index: SpatialIndex
) -> ActivationMatch:
    """サミットを AZ に突き合わせる。確定した 2 つ以上のピークの AZ に含まれるサミットがあれば AO1 で止まる。"""
    rank = {pixel: i for i, pixel in enumerate(peaks)}
    summit_peak: dict[str, tuple[int, int]] = {}
    overlaps: list[AzOverlap] = []
    conflicts: list[tuple[Summit, list[tuple[int, int]]]] = []
    for s in summits:
        candidates = _zones_containing(float(s.lat), float(s.lon), index, rank)
        if not candidates:
            continue
        if len(candidates) == 1:
            summit_peak[s.code] = candidates[0]
            continue
        resolved = [p for p in candidates if peaks[p].values['key_col_resolved'] == 'true']
        if len(resolved) >= 2:
            conflicts.append((s, candidates))
            continue
        chosen = resolved[0] if resolved else min(candidates, key=lambda p: _az_key(peaks, p))
        overlaps.append(AzOverlap(s, tuple(candidates), chosen))
        summit_peak[s.code] = chosen
    if conflicts:
        items = []
        for s, candidates in conflicts:
            listed = '、'.join(
                f'{peaks[p].values["peak_lat"]},{peaks[p].values["peak_lon"]}'
                f'（key_col_resolved={peaks[p].values["key_col_resolved"]}）'
                for p in candidates
            )
            items.append(f'{s.code}（{s.lat},{s.lon}）: {listed}')
        _stop(
            f'2 つ以上の確定したピークの AZ に含まれるサミットがある: {"；".join(items)}',
            'AZ が互いに素であるという前提に反する、解析の欠陥の可能性がある。'
            'このメッセージを添えて解析の欠陥として起票し、原因を調べる',
        )
    by_peak: dict[tuple[int, int], list[Summit]] = {}
    for s in summits:
        if s.code in summit_peak:
            by_peak.setdefault(summit_peak[s.code], []).append(s)
    peak_summits = {pixel: by_peak[pixel] for pixel in peaks if pixel in by_peak}
    peak_status = {pixel: 'matched' if len(found) == 1 else 'ambiguous' for pixel, found in peak_summits.items()}
    return ActivationMatch(summit_peak, peak_summits, peak_status, overlaps)


def match_delete_zones(
    summits: list[Summit],
    peaks: dict[tuple[int, int], cmp5_common.MergedPeakRow],
    activation: ActivationMatch,
    index: SpatialIndex,
) -> DeleteMatch:
    """AZ に含まれないサミットを delete判定ゾーンに突き合わせ、主ピークを選ぶ。"""
    rank = {pixel: i for i, pixel in enumerate(peaks)}
    summit_status: dict[str, str] = {}
    dominant: dict[str, DominantPeak] = {}
    unmatched: list[Summit] = []
    for s in summits:
        candidates = _zones_containing(float(s.lat), float(s.lon), index, rank)
        if not candidates:
            summit_status[s.code] = 'unmatched'
            unmatched.append(s)
            continue
        summit_status[s.code] = 'delete'
        main = min(candidates, key=lambda p: _delete_key(peaks, p))
        peak_lat, peak_lon = float(peaks[main].values['peak_lat']), float(peaks[main].values['peak_lon'])
        dominant[s.code] = DominantPeak(
            main, cmp5_common.great_circle_m(peak_lat, peak_lon, float(s.lat), float(s.lon))
        )
    chosen = {d.pixel for d in dominant.values()}
    peak_status = {
        pixel: 'dominant' if pixel in chosen else 'new' for pixel in peaks if pixel not in activation.peak_summits
    }
    return DeleteMatch(summit_status, dominant, peak_status, unmatched)


# --- 照合と採番 ---


def _region_points(
    peaks: dict[tuple[int, int], cmp5_common.MergedPeakRow], summits: list[Summit]
) -> list[LocatePoint]:
    """所在地を調べる点の並び（ピーク → 陸のコル → サミット）。"""
    points = [
        LocatePoint('peak', pixel, row.values['peak_lat'], row.values['peak_lon']) for pixel, row in peaks.items()
    ]
    for pixel, row in peaks.items():
        v = row.values
        # 海面確定のコルは位置を持たず緯度経度が 0 になる。片方だけ 0 のコルは入れない。値で比べる
        if (
            v['key_col_resolved'] == 'true'
            and decimal.Decimal(v['col_lat']) != 0
            and decimal.Decimal(v['col_lon']) != 0
        ):
            points.append(LocatePoint('col', pixel, v['col_lat'], v['col_lon']))
    points.extend(LocatePoint('summit', s.code, s.lat, s.lon) for s in summits)
    return points


def _first_covering(index: SpatialIndex, point: shapely.Point) -> int | None:
    """点を覆う（境界の上を含む）形のうち、ファイルの順（添字の昇順）の最初の添字。無ければ None。"""
    for i in sorted(index.tree.query(point).tolist()):
        if shapely.covers(index.tree.geometries[i], point):
            return i
    return None


def locate_regions(points: list[LocatePoint], boundaries: Boundaries, indexes: SpatialIndexes) -> RegionMatch:
    """点の地域と市区町村を調べる。警告は出さず、入らなかった点を outside に並べて返す。"""
    locations: dict[tuple[str, object], Location] = {}
    outside: list[OutsidePoint] = []
    for point in points:
        shape = shapely.Point(float(point.lon), float(point.lat))  # 元の緯度経度の点（画素の中心ではない）
        layers: list[str] = []
        region: RegionFeature | None = None
        municipality = ''
        if boundaries.regions is not None:  # None は照合しない（BN1・BN2 が受け持つ）
            found = _first_covering(indexes.regions, shape)
            if found is None:
                layers.append('地域')
            else:
                region = boundaries.regions[indexes.regions.keys[found]]
        if boundaries.municipalities is not None:
            found = _first_covering(indexes.municipalities, shape)
            if found is None:
                layers.append('市区町村')
            else:
                municipality = boundaries.municipalities[indexes.municipalities.keys[found]].municipality
        if layers:
            outside.append(OutsidePoint(point, tuple(layers)))
        locations[(point.kind, point.key)] = Location(region, municipality)
    return RegionMatch(locations, outside)


def _code_key(peaks: dict[tuple[int, int], cmp5_common.MergedPeakRow], pixel: tuple[int, int]) -> tuple:
    """採番の順の key。降順は copy_negate で作る（単項の - は 28 桁で丸まり、差が潰れる）。"""
    v = peaks[pixel].values
    elev = decimal.Decimal(v['peak_elev']).copy_negate()
    lat = decimal.Decimal(v['peak_lat']).copy_negate()
    lon = decimal.Decimal(v['peak_lon'])
    if v['key_col_resolved'] == 'true':
        return (elev, 0, decimal.Decimal(v['prominence']).copy_negate(), lat, lon)
    return (elev, 1, decimal.Decimal(0), lat, lon)


def assign_provisional_codes(
    peak_status: dict[tuple[int, int], str],
    peaks: dict[tuple[int, int], cmp5_common.MergedPeakRow],
    locations: dict[tuple[str, object], Location],
    max_prefix: str,
    regions_missing: bool,
) -> dict[tuple[int, int], str]:
    """new・dominant のピークに、エリアごとに仮サミットコードを付ける。連番が上限を超えるエリアは PN1・PN2 で止まる。"""
    areas: dict[tuple[str, str], list[tuple[int, int]]] = {}
    for pixel in peak_status:
        region = locations[('peak', pixel)].region
        area = (region.assoc, region.area_code) if region is not None else (_ZZ, _ZZ)
        areas.setdefault(area, []).append(pixel)
    limit = (ord(max_prefix) - ord('A') + 1) * _CODE_PER_PREFIX
    exceeded = [
        (f'{assoc}/{area_code}', len(pixels)) for (assoc, area_code), pixels in areas.items() if len(pixels) > limit
    ]
    if exceeded:  # すべてのエリアを数え終えてから、超えたエリアをすべて挙げて止まる
        listing = '、'.join(
            f'{name}（{count} 件、上限を {count - limit} 件超える）' for name, count in sorted(exceeded)
        )
        if regions_missing:
            what = (
                '地域の GeoJSON が無いため、すべてのピークが ZZ のエリアに入り、仮サミットコードの連番が上限を超える'
                f'（provisional_code_max_prefix={max_prefix}、1 エリアの上限 {limit} 件）: {listing}'
            )
            _stop(_loggable(what), _cmp1())
        what = (
            '仮サミットコードの連番が上限を超えるエリアがある'
            f'（provisional_code_max_prefix={max_prefix}、1 エリアの上限 {limit} 件）: {listing}'
        )
        _stop(_loggable(what), f'provisional_code_max_prefix を上げてから、{_rerun4()}')
    codes: dict[tuple[int, int], str] = {}
    for (assoc, area_code), pixels in areas.items():
        for i, pixel in enumerate(sorted(pixels, key=lambda p: _code_key(peaks, p))):
            codes[pixel] = f'{assoc}/{area_code}-{chr(ord("A") + i // _CODE_PER_PREFIX)}{i % _CODE_PER_PREFIX:02d}'
    return {pixel: codes[pixel] for pixel in peak_status}


# --- 属性 ---


def read_sota_names(ref_dir: str, version: int | None) -> SotaNames:
    """SOTA 既存サミット GeoJSON から SummitCode → 山岳名を読む。止まらず、不備は warnings に並べて返す。"""
    warnings: list[tuple[str, str]] = []
    head = 'SOTA 既存サミット GeoJSON を使わない'
    tail = 'すべてのサミットの summit_name_jp が空文字になる'
    if version is None:
        warnings.append(('SN1', f'{head}: 設定の sota_geojson_version が未設定。{tail}'))
        return SotaNames({}, warnings)
    directory = os.path.join(ref_dir, f'geojson_v{version}')
    try:
        exists = stat.S_ISDIR(os.stat(directory).st_mode)
    except (FileNotFoundError, NotADirectoryError):
        exists = False
    except OSError:
        exists = True  # 止めない判定なので「ある」とし、各ファイルの SN2 が理由を出す
    if not exists:
        warnings.append(('SN1', f'{head}: {directory} が無い。{tail}'))
        return SotaNames({}, warnings)
    candidates: dict[str, list[str]] = {}  # code → 違う山岳名（最初に現れた順）
    for n in range(10):
        path = os.path.join(directory, f'ja{n}_v{version}.geojson')
        try:
            with _open_input(path, 'r', encoding='utf-8-sig') as f:
                data = json.load(f, parse_constant=_reject_constant)
        except (FileNotFoundError, NotADirectoryError):
            warnings.append(('SN2', f'{head}: {path}: ファイルが無い'))
            continue
        except UnicodeDecodeError as e:
            warnings.append(('SN2', f'{head}: {path}: {_read_reason(e)}'))
            continue
        except OSError as e:
            warnings.append(('SN2', f'{head}: {path}: {_read_reason(e)}'))
            continue
        except RecursionError:
            warnings.append(('SN2', f'{head}: {path}: 入れ子が深すぎる'))
            continue
        except ValueError as e:
            warnings.append(('SN2', f'{head}: {path}: {e}'))
            continue
        is_collection = isinstance(data, dict) and data.get('type') == 'FeatureCollection'
        if not (is_collection and isinstance(data.get('features'), list)):
            warnings.append(('SN2', f'{head}: {path}: FeatureCollection でない'))
            continue
        skipped = 0
        for item in data['features']:
            properties = item.get('properties') if isinstance(item, dict) else None
            name = properties.get('name') if isinstance(properties, dict) else None
            i = name.find('(') if isinstance(name, str) else -1
            if i == -1 or not name.endswith(')'):
                skipped += 1
                continue
            code, jp = name[:i], name[i + 1 : -1]
            if code == '' or jp == '':
                skipped += 1
                continue
            jps = candidates.setdefault(code, [])
            if jp not in jps:
                jps.append(jp)
        if skipped >= 1:
            skipped_head = 'SOTA 既存サミット GeoJSON の name を読めない Feature を飛ばした'
            warnings.append(('SN3', f'{skipped_head}: {path}: {skipped} 件'))
    names = {code: jps[0] if len(jps) == 1 else '' for code, jps in candidates.items()}
    differing = sorted(code for code, jps in candidates.items() if len(jps) >= 2)  # 元の文字列のまま並べる
    if differing:
        listing = '、'.join(f'{code}（{"・".join(candidates[code])}）' for code in differing)
        warnings.append(('SN4', _loggable(f'SOTA 既存サミット GeoJSON の同じコードに違う山岳名がある: {listing}')))
    return SotaNames(names, warnings)


def _band_points(h: int) -> int | None:
    """標高 h（m）のポイント。算出表に無い標高は None（DEC170）。"""
    for lower, points in _BANDS:
        if h >= lower:
            return points
    return None


def _floor_m(text: str) -> int:
    """標高の字句の小数点以下の切り捨て。浮動小数にしない。"""
    return int(decimal.Decimal(text).to_integral_value(rounding=decimal.ROUND_FLOOR))


def derive_attributes(
    peaks: dict[tuple[int, int], cmp5_common.MergedPeakRow],
    summits: list[Summit],
    activation: ActivationMatch,
    deletion: DeleteMatch,
    codes: dict[tuple[int, int], str],
    regions: RegionMatch,
    names: dict[str, str],
) -> Attributes:
    """ピークとサミットの category・ポイント・確認用の属性と rationale（※2・※4・※5）を求める。止まらない。"""
    # 1. 状態（AZ にサミットがあるピークは activation、無いピークは deletion）
    pstatus = {p: activation.peak_status.get(p) or deletion.peak_status[p] for p in peaks}
    # 2. ポイント
    peak_points = {p: _band_points(_floor_m(row.values['peak_elev'])) for p, row in peaks.items()}
    sota_points = {s.code: _band_points(int(s.alt_m)) for s in summits}
    # 3. ピークの属性
    peak_attrs: dict[tuple[int, int], PeakAttrs] = {}
    band_false: list[tuple[int, int]] = []
    for p, row in peaks.items():
        points = peak_points[p]
        status = pstatus[p]
        if status in ('new', 'dominant'):
            rationale = build_rationale('add', row, regions.locations[('peak', p)], None, None, points, '')
            peak_attrs[p] = PeakAttrs(points, None, 'add', '', '', '', rationale)
        elif status == 'matched':
            s = activation.peak_summits[p][0]
            s_points = sota_points[s.code]
            if points is None or s_points is None:
                candidate = False
                band_false.append(p)
            else:
                candidate = points != s_points
            rationale = ''
            if candidate:
                location = regions.locations[('peak', p)]
                rationale = build_rationale('change', row, location, s, s_points, points, '')
            category = 'band_change' if candidate else 'no_change'
            peak_attrs[p] = PeakAttrs(points, candidate, category, '', '', names.get(s.code, ''), rationale)
        else:  # ambiguous
            group_id = 'az:' + '|'.join(sorted(s.code for s in activation.peak_summits[p]))
            peak_attrs[p] = PeakAttrs(points, None, 'review', 'multiple_summits_in_az', group_id, '', '')
    # 4. サミットの属性
    summit_attrs: dict[str, SummitAttrs] = {}
    for s in summits:
        name_jp = names.get(s.code, '')
        points = sota_points[s.code]
        if s.code in activation.summit_peak:
            parent = peak_attrs[activation.summit_peak[s.code]]
            summit_attrs[s.code] = SummitAttrs(
                pstatus[activation.summit_peak[s.code]],
                points,
                parent.category,
                parent.review_reason,
                parent.review_group_id,
                name_jp,
                '',
                None,
                '',
            )
            continue
        status = deletion.summit_status[s.code]
        if status == 'unmatched':
            summit_attrs[s.code] = SummitAttrs(status, points, 'review', 'unmatched', '', name_jp, '', None, '')
            continue
        d = deletion.dominant[s.code]
        dist = round(d.dist_m, 1)
        main_row = peaks[d.pixel]
        if pstatus[d.pixel] == 'ambiguous':
            group_id = peak_attrs[d.pixel].review_group_id
            summit_attrs[s.code] = SummitAttrs(
                status, points, 'review', 'ambiguous_parent', group_id, name_jp, '', dist, ''
            )
        elif pstatus[d.pixel] == 'matched':
            parent_code = activation.peak_summits[d.pixel][0].code
            rationale = build_rationale('delete', main_row, None, None, None, None, parent_code)
            summit_attrs[s.code] = SummitAttrs(
                status, points, 'delete', '', '', name_jp, parent_code, dist, rationale
            )
        else:  # dominant（仮サミットコードは申請書に出さないので、rationale には追加申請するピークの座標を書かせる）
            rationale = build_rationale('delete', main_row, None, None, None, None, '')
            summit_attrs[s.code] = SummitAttrs(
                status, points, 'delete', '', '', name_jp, codes[d.pixel], dist, rationale
            )
    # 5. groups（group_id の文字列の順）
    groups = [
        ReviewGroup(
            peak_attrs[p].review_group_id,
            p,
            tuple(sorted(s.code for s in activation.peak_summits[p])),
            tuple(sorted(code for code, d in deletion.dominant.items() if d.pixel == p)),
        )
        for p in peaks
        if pstatus[p] == 'ambiguous'
    ]
    groups.sort(key=lambda g: g.group_id)
    # 6. null_points
    null_points = NullPoints(
        tuple(p for p in peaks if peak_points[p] is None),
        tuple(s for s in summits if sota_points[s.code] is None),
        tuple(band_false),
    )
    return Attributes(peak_attrs, summit_attrs, groups, null_points)


def _location_text(location: Location) -> str:
    """rationale の所在地（地域の名前と市区町村。空文字は空のまま、間の空白 1 つは残す）。"""
    region_name = '' if location.region is None else location.region.region_name
    return f'{region_name} {location.municipality}'


def build_rationale(
    kind: str,
    peak: cmp5_common.MergedPeakRow,
    location: Location | None,
    summit: Summit | None,
    sota_points: int | None,
    peak_points: int | None,
    parent_code: str,
) -> str:
    """rationale（FR-009 の ※2・※4・※5）。行は改行でつなぎ、末尾に改行を付けない。数は字句のまま入れる。"""
    v = peak.values
    if kind == 'add':
        lines = [
            '国土地理院標高タイルで解析',
            f'{v["peak_lat"]},{v["peak_lon"]}',
            f'所在地：{_location_text(location)}',
        ]
        if v['key_col_resolved'] != 'true':
            lines += ['コル位置：未確定', 'コル標高：未確定', 'プロミネンス：未確定']
        else:
            # 陸のコルは緯度と経度のどちらも 0 でない（片方だけ 0 は海面として扱う）
            is_land = decimal.Decimal(v['col_lat']) != 0 and decimal.Decimal(v['col_lon']) != 0
            where = f'{v["col_lat"]},{v["col_lon"]}' if is_land else '海面'
            lines += [f'コル位置：{where}', f'コル標高：{v["col_elev"]}m', f'プロミネンス：{v["prominence"]}m']
    elif kind == 'change':
        lines = [
            f'国土地理院 DEM 解析による標高再測定: {summit.alt_m}m ({sota_points}pt)'
            f' → {_floor_m(v["peak_elev"])}m ({peak_points}pt)',
            f'座標: {v["peak_lat"]},{v["peak_lon"]}（{_location_text(location)}）',
        ]
    else:  # delete
        ref = parent_code if parent_code != '' else f'追加申請するピーク（{v["peak_lat"]},{v["peak_lon"]}）'
        lines = [f'国土地理院標高タイルを解析し、{ref}に従属している事を確認']
    return '\n'.join(lines)


def _json_number_text(text: str) -> str:
    """JSON の数の文法が許さない字（先頭の + と整数部の先頭の余分な 0）だけを除く。10 進の値と末尾の 0 は変えない。"""
    sign = '-' if text.startswith('-') else ''
    body = text[1:] if text[:1] in ('+', '-') else text
    integer, point, fraction = body.partition('.')
    return sign + (integer.lstrip('0') or '0') + point + fraction


def build_pending_note(applications: Sequence[dict]) -> str:
    """pending_note（HLD 4.9.2 の 5）。申請ごとの文を '／' でつなぐ。年は新しい順のまま使い、申請者を含めない。"""
    return '／'.join(
        f'{_ACTION_JA[a["action"]]} {a["applied_on"]}（{"・".join(str(y) for y in a["years"])}年の表）'
        for a in applications
    )


def match_pending_applications(
    updatelist: UpdateList,
    summits_list: SummitsList,
    peaks: dict[tuple[int, int], cmp5_common.MergedPeakRow],
    activation: ActivationMatch,
    deletion: DeleteMatch,
    index: SpatialIndex,
    attrs: Attributes,
) -> Pending:
    """登録変更リストの申請を行に当てる（HLD 4.9.2 の「申請済みの判定」の 1〜4・6・7）。止まらず、警告を出さない。"""
    # 1. 準備
    rank = {key: i for i, key in enumerate(peaks)}
    active = {s.code: s for s in summits_list.summits}
    active_by_tail: dict[str, Summit] = {}
    for s in summits_list.summits:
        if '/' in s.code:
            active_by_tail.setdefault(s.code.partition('/')[2], s)
    retired_tails = {code.partition('/')[2] for code in summits_list.retired_codes if '/' in code}
    taken = 0
    collected: dict[tuple[str, object], list[tuple[tuple, dict]]] = {}
    found: list[Notice] = []

    def notice(kind: str, reason: str, a: Application, value: str) -> None:
        year, row = a.first_seen
        found.append(Notice(kind, reason, year, row, a.action_text, a.target_text, a.applicant, a.applied_on, value))

    def put(key: tuple[str, object], a: Application, code: str, new_points: int | None, match: str) -> None:
        if a.action == 'add':
            lat = cmp5_common.JsonNumber(_json_number_text(a.lat))
            lon = cmp5_common.JsonNumber(_json_number_text(a.lon))
            order = (decimal.Decimal(a.lat), decimal.Decimal(a.lon))
        else:
            lat = lon = None
            order = code
        new_alt_m = cmp5_common.JsonNumber(_json_number_text(a.new_elev)) if a.action == 'change' else None
        item = {
            'action': a.action,
            'summit_code': code,
            'lat': lat,
            'lon': lon,
            'new_alt_m': new_alt_m,
            'new_points': new_points,
            'applicant': a.applicant,
            'applied_on': a.applied_on,
            'years': sorted(a.years, reverse=True),
            'match': match,
        }
        collected.setdefault(key, []).append(((a.applied_on, _ACTION_ORDER[a.action], order, a.applicant), item))

    for a in updatelist.applications:
        if a.action == 'add':
            # 2. 追加の申請
            taken += 1
            candidates = _zones_containing(float(a.lat), float(a.lon), index, rank)
            adds = [p for p in candidates if attrs.peaks[p].category == 'add']
            if adds:
                put(('peak', min(adds, key=lambda p: _az_key(peaks, p))), a, '', None, 'same')
            elif not candidates:
                notice('unmatched_add', _REASON_UNMATCHED_ADD, a, f'{a.lat},{a.lon}')
            continue
        # 3. 変更・削除の申請の山岳 ID の照合
        sid = a.summit_id
        tail = sid.partition('/')[2]
        region_code = tail.partition('-')[0]
        if sid in active:
            summit = active[sid]
        elif sid in summits_list.retired_codes:
            continue
        elif len(summits_list.region_assocs.get(region_code, frozenset())) >= 2:
            notice('ambiguous_region', _REASON_AMBIGUOUS_REGION, a, sid)
            continue
        elif tail in active_by_tail:
            summit = active_by_tail[tail]
        elif tail in retired_tails:
            continue
        else:
            notice('unknown_id', _REASON_UNKNOWN_ID, a, sid)
            continue
        code = summit.code
        new_points = None
        if a.action == 'change':
            now_band = _band_points(int(summit.alt_m))
            new_band = _band_points(_floor_m(a.new_elev))
            if now_band is None or new_band is None or now_band == new_band:
                continue
            new_points = new_band
        taken += 1
        # 4. 行に当てる
        if code in activation.summit_peak:
            p = activation.summit_peak[code]
            if activation.peak_status[p] == 'matched' and attrs.peaks[p].category == 'band_change':
                if a.action == 'delete':
                    match = 'different'
                else:
                    match = 'same' if new_points == attrs.peaks[p].points else 'different'
                put(('peak', p), a, code, new_points, match)
        elif deletion.summit_status[code] == 'delete':
            if attrs.summits[code].category == 'delete':
                put(('summit', code), a, code, new_points, 'same' if a.action == 'delete' else 'different')
        else:  # unmatched
            put(('summit', code), a, code, new_points, 'held')
    # 5・6. 行ごとに当たり方をまとめ、鍵の順（peaks の鍵の順、続けてサミットの順）に並べる
    keys = [('peak', p) for p in peaks] + [('summit', s.code) for s in summits_list.summits]
    rows: dict[tuple[str, object], PendingRow] = {}
    for key in keys:
        if key not in collected:
            continue
        applications = [item for _, item in sorted(collected[key], key=lambda pair: pair[0])]
        matches = {item['match'] for item in applications}
        match = 'same' if 'same' in matches else 'different' if 'different' in matches else ''
        rows[key] = PendingRow(tuple(applications), match, build_pending_note(applications))
    # 7. 知らせる行をまとめる
    year_position: dict[int, int] = {}
    for position, update in enumerate(updatelist.updates):
        year_position.setdefault(update.year, position)
    notices = sorted(
        [*updatelist.notices, *found],
        key=lambda n: (
            year_position[n.year],
            0 if n.kind == 'unreadable_update' else 1,
            n.row or 0,
            _KIND_ORDER[n.kind],
        ),
    )
    # 8. 申請が 0 件なら、空の rows と updatelist.notices を同じ並びにしたものと taken 0 になる
    return Pending(rows, notices, taken)


def _tile_latest_date(tiles_dir: str) -> tuple[str, str | None]:
    """標高タイルの最新の日付（最大の mtime）と、求められなかったときの理由を返す（LLD 7.5.3 の build_metadata）。"""
    errors: list[OSError] = []
    latest: float | None = None
    latest_path = ''
    for dirpath, dirnames, filenames in os.walk(tiles_dir, onerror=errors.append):
        dirnames.sort()
        filenames.sort()
        for name in filenames:
            if not name.endswith('.png'):
                continue
            path = os.path.join(dirpath, name)
            try:
                mtime = os.stat(path).st_mtime
            except OSError as e:
                errors.append(e)
                continue
            if latest is None or mtime > latest:
                latest = mtime
                latest_path = path
    if errors:
        e = errors[0]
        path = e.filename if e.filename is not None else tiles_dir
        reason = e.strerror if e.strerror else str(e)
        return '', f'ディレクトリをたどれない: {path}: {reason}'
    if latest is None:
        return '', 'PNG が 1 枚も無い'
    try:
        date = datetime.datetime.fromtimestamp(latest, datetime.UTC)
    except (ValueError, OverflowError, OSError):  # 年 1〜9999 の外
        return '', f'更新時刻を日付にできない: {latest_path}'
    return date.strftime('%Y-%m-%dT%H:%M:%SZ'), None


def _software_version(repo_dir: str) -> tuple[str, str | None]:
    """git describe の値と、求められなかったときの理由を返す（LLD 7.5.3 の build_metadata。DEC98）。"""
    try:
        result = subprocess.run(
            ['git', 'describe', '--tags', '--dirty', '--always'],
            cwd=repo_dir,
            capture_output=True,
            text=True,
            encoding='utf-8',
            errors='replace',
            timeout=60,
            check=False,
        )
    except OSError as e:
        return 'unknown', e.strerror if e.strerror else str(e)
    except subprocess.TimeoutExpired:
        return 'unknown', '60 秒で終わらない'
    if result.returncode != 0:
        return 'unknown', f'git describe の終了コード {result.returncode}: {result.stderr.split(chr(10))[0]}'
    version = result.stdout.strip()
    if version == '':
        return 'unknown', 'git describe の出力が空'
    return version, None


def build_metadata(
    ref_date: datetime.date,
    tiles_dir: str,
    repo_dir: str,
    updatelist: UpdateList,
    notices: Sequence[Notice],
    now: datetime.datetime,
) -> Metadata:
    """merged_summit.geojson の metadata を作る（HLD 4.9.2 の「出力の組み立て」の 3）。止まらず、警告を出さない。"""
    tile_date, tile_reason = _tile_latest_date(tiles_dir)
    version, version_reason = _software_version(repo_dir)
    warnings: list[tuple[str, str]] = []
    if version_reason is not None:
        warnings.append(('MT1', f'software_version を求められない: {version_reason}。unknown を書く'))
    if tile_reason is not None:
        warnings.append(('MT2', _loggable(f'gsi_tile_latest_date を求められない: {tile_reason}。空文字を書く')))
    items = {
        'summitslist_date': ref_date.isoformat(),
        'generated_at': now.astimezone(datetime.UTC).strftime('%Y-%m-%dT%H:%M:%SZ'),
        'updatelist_file': updatelist.file_name,
        'updatelist_update': max((u.update for u in updatelist.updates if u.update), default=''),
        'updatelist_notices': [
            {
                'kind': n.kind,
                'reason': n.reason,
                'year': n.year,
                'row': n.row,
                'action': n.action,
                'target': n.target,
                'applicant': n.applicant,
                'applied_on': n.applied_on,
                'value': n.value,
            }
            for n in notices
        ],
        'gsi_tile_latest_date': tile_date,
        'attribution': _ATTRIBUTION,
        'source_url': _SOURCE_URL,
        'license_url': _LICENSE_URL,
        'software_version': version,
    }
    return Metadata(items, warnings)


def _num(text: str) -> cmp5_common.JsonNumber:
    """CSV から来る数の字句を JSON の数の字句にする（LLD 7.5.3 の build_summit_features の字句の正規化）。"""
    return cmp5_common.JsonNumber(_json_number_text(text))


def _encode_json(value: object) -> str:
    """値を 1 行の JSON の文字列にする（空白なし。LLD 7.5.3 の build_summit_features）。

    入れ子の深さが再帰の上限に左右されないよう、明示のスタックで左から右へ辿る（merge_zones._encode と同じ形）。
    """
    out: list[str] = []
    # スタックの要素: (True, 書く文字列) は出力にそのまま足す。(False, 値) はこれから書く値
    stack: list[tuple[bool, object]] = [(False, value)]
    while stack:
        is_text, item = stack.pop()
        if is_text:
            out.append(str(item))
        elif isinstance(item, cmp5_common.JsonNumber):
            out.append(item.text)
        elif isinstance(item, bool):  # int より先に見る
            out.append('true' if item else 'false')
        elif isinstance(item, int):
            out.append(str(item))
        elif isinstance(item, float):
            out.append(json.dumps(item, allow_nan=False))
        elif isinstance(item, str):
            out.append(json.dumps(item))
        elif item is None:
            out.append('null')
        elif isinstance(item, dict):
            stack.append((True, '}'))
            first = True
            for k, v in reversed(list(item.items())):
                if not first:
                    stack.append((True, ','))
                stack.append((False, v))
                stack.append((True, json.dumps(k) + ':'))
                first = False
            stack.append((True, '{'))
        elif isinstance(item, (list, tuple)):
            stack.append((True, ']'))
            first = True
            for v in reversed(item):
                if not first:
                    stack.append((True, ','))
                stack.append((False, v))
                first = False
            stack.append((True, '['))
        else:
            raise TypeError(f'JSON に書けない型: {type(item).__name__}')
    return ''.join(out)


def build_summit_features(
    peaks: dict[tuple[int, int], cmp5_common.MergedPeakRow],
    zones: dict[tuple[int, int], PeakZones],
    summits: list[Summit],
    activation: ActivationMatch,
    deletion: DeleteMatch,
    codes: dict[tuple[int, int], str],
    regions: RegionMatch,
    attrs: Attributes,
    pending: Pending,
    metadata: dict,
) -> SummitFeatures:
    """merged_summit.geojson のフィーチャと中身の文字列を組み立てる（HLD 4.9.2 の「出力の組み立て」の 4）。"""
    by_code = {s.code: s for s in summits}

    def status(p: tuple[int, int]) -> str:
        return activation.peak_status.get(p) or deletion.peak_status[p]

    def pending_of(key: tuple[str, object] | None) -> tuple[list[dict], str, str]:
        row = None if key is None else pending.rows.get(key)
        if row is None:
            return [], '', ''
        return list(row.applications), row.match, row.note

    def where(key: tuple[str, object]) -> tuple[str, str]:
        loc = regions.locations[key]
        return loc.municipality, ('' if loc.region is None else loc.region.region_name)

    def feature(head: dict, geometry: dict, review_reason: str, review_group_id: str, key) -> dict:
        applications, match, note = pending_of(key)
        props = head | {
            'review_reason': review_reason,
            'review_group_id': review_group_id,
            'review_decision': '',
            'review_note': '',
            'application_exclusion': '',
            'exclusion_note': '',
            'pending_applications': applications,
            'pending_match': match,
            'pending_note': note,
            'pending_return': False,
        }
        return {'type': 'Feature', 'properties': props, 'geometry': geometry}

    def point(lon: str, lat: str) -> dict:
        return {'type': 'Point', 'coordinates': [_num(lon), _num(lat)]}

    def line(a: list, b: list) -> dict:
        return {'type': 'LineString', 'coordinates': [list(a), list(b)]}

    def summit_point(code: str, key) -> dict:
        s, t = by_code[code], attrs.summits[code]
        municipality, region_name = where(('summit', code))
        head = {
            'feature_type': 'summit',
            'category': t.category,
            'match_status': t.match_status,
            'summit_code': code,
            'summit_name': s.name,
            'summit_name_jp': t.summit_name_jp,
            'sota_alt_m': _num(s.alt_m),
            'sota_points': t.sota_points,
            'rationale': t.rationale,
            'municipality': municipality,
            'region_name': region_name,
            'dominant_peak_code': t.dominant_peak_code if t.match_status == 'delete' else None,
            'dominant_peak_dist_m': t.dominant_peak_dist_m,
        }
        return feature(head, point(s.lon, s.lat), t.review_reason, t.review_group_id, key)

    def coord_diff(p: tuple[int, int], parent_code: str, code: str, key) -> dict:
        r = peaks[p].values
        s, t = by_code[code], attrs.summits[code]
        head = {
            'feature_type': 'coord_diff',
            'category': t.category,
            'summit_code': parent_code,
            'match_status': status(p),
        }
        geometry = line([_num(r['peak_lon']), _num(r['peak_lat'])], [_num(s.lon), _num(s.lat)])
        return feature(head, geometry, t.review_reason, attrs.peaks[p].review_group_id, key)

    def peak_code(p: tuple[int, int]) -> str:
        """ピークの点の summit_code。matched は AZ の中のサミット、new・dominant は仮のコード、ambiguous は空文字。"""
        st = status(p)
        if st == 'matched':
            return activation.peak_summits[p][0].code
        return '' if st == 'ambiguous' else codes[p]

    def terrain(p: tuple[int, int], key) -> list[dict]:
        """ピークの点、コルの点、AZ、delete判定ゾーン、ピークとコルを結ぶ線（コルのある行だけ）。"""
        r, a = peaks[p].values, attrs.peaks[p]
        st = status(p)
        code = peak_code(p)
        name = activation.peak_summits[p][0].name if st == 'matched' else ''
        resolved = r['key_col_resolved'] == 'true'
        municipality, region_name = where(('peak', p))
        head = {
            'feature_type': 'peak',
            'category': a.category,
            'match_status': st,
            'summit_code': code,
            'summit_name': name,
            'summit_name_jp': a.summit_name_jp,
            'peak_elev': _num(r['peak_elev']),
            'prominence': _num(r['prominence']) if resolved else None,
            'stability': r['stability'],
            'key_col_resolved': resolved,
            'points': a.points,
            'is_band_change_candidate': a.is_band_change_candidate,
            'rationale': a.rationale,
            'analysis_count': _num(r['analysis_count']),
            'expected_count': None if r['expected_count'] == '' else _num(r['expected_count']),
            'municipality': municipality,
            'region_name': region_name,
        }
        peak_xy = [_num(r['peak_lon']), _num(r['peak_lat'])]
        out = [feature(head, {'type': 'Point', 'coordinates': list(peak_xy)}, a.review_reason, a.review_group_id, key)]
        has_col = (
            resolved and decimal.Decimal(r['col_lat']) != 0 and decimal.Decimal(r['col_lon']) != 0
        )
        col_xy = [_num(r['col_lon']), _num(r['col_lat'])] if has_col else None
        if col_xy is not None:
            municipality, region_name = where(('col', p))
            head = {
                'feature_type': 'key_col',
                'category': a.category,
                'summit_code': code,
                'col_elev': _num(r['col_elev']),
                'points': a.points,
                'col_margin_px': _num(r['col_margin_px']),
                'municipality': municipality,
                'region_name': region_name,
            }
            out.append(
                feature(head, {'type': 'Point', 'coordinates': list(col_xy)}, a.review_reason, a.review_group_id, key)
            )
        head = {
            'feature_type': 'activation_zone',
            'category': a.category,
            'summit_code': code,
            'area_complete': zones[p].activation.area_complete,
            'points': a.points,
        }
        out.append(feature(head, zones[p].activation.geometry, a.review_reason, a.review_group_id, key))
        head = {
            'feature_type': 'delete_zone',
            'category': a.category,
            'summit_code': code,
            'area_complete': zones[p].delete.area_complete,
        }
        out.append(feature(head, zones[p].delete.geometry, a.review_reason, a.review_group_id, key))
        if col_xy is not None:
            head = {'feature_type': 'peak_col_link', 'category': a.category, 'summit_code': code}
            out.append(feature(head, line(peak_xy, col_xy), a.review_reason, a.review_group_id, key))
        return out

    # 1. 並び。点と線は対にして置く
    dominated: dict[tuple[int, int], list[str]] = {}
    for code, d in deletion.dominant.items():
        if attrs.summits[code].category == 'delete':
            dominated.setdefault(d.pixel, []).append(code)
    features: list[dict] = []
    for p in peaks:
        st = status(p)
        if st == 'ambiguous':
            continue
        features.extend(terrain(p, ('peak', p)))
        if st == 'matched':
            code = activation.peak_summits[p][0].code
            features.append(summit_point(code, ('peak', p)))
            features.append(coord_diff(p, code, code, ('peak', p)))
        for code in sorted(dominated.get(p, ())):
            features.append(summit_point(code, ('summit', code)))
            features.append(coord_diff(p, peak_code(p), code, ('summit', code)))
    for code in sorted(u.code for u in deletion.unmatched):
        features.append(summit_point(code, ('summit', code)))
    for g in attrs.groups:
        features.extend(terrain(g.pixel, None))
        for code in (*g.az_codes, *g.held_codes):
            features.append(summit_point(code, None))
            features.append(coord_diff(g.pixel, '', code, None))
    # 6. text
    lines = ['{"type":"FeatureCollection","metadata":' + _encode_json(metadata) + ',"features":[']
    lines.extend(_encode_json(f) + (',' if i < len(features) - 1 else '') for i, f in enumerate(features))
    lines.append(']}')
    return SummitFeatures(features, '\n'.join(lines) + '\n')


def _index_features(features: list[dict]) -> dict[tuple[str, str, str], list[dict]]:
    """(feature_type, 鍵の名前, 鍵の値) から、その鍵のフィーチャを features の順に並べたもの（LLD 7.5.3）。

    空でない str の鍵だけを入れる（保留組の地形のフィーチャの summit_code は空文字で、別の行に結ばない）。
    """
    index: dict[tuple[str, str, str], list[dict]] = {}
    for f in features:
        props = f.get('properties')
        if props is None or 'feature_type' not in props:
            continue
        for name in ('summit_code', 'review_group_id'):
            key = props.get(name)
            if isinstance(key, str) and key != '':
                index.setdefault((props['feature_type'], name, key), []).append(f)
    return index


def _cell_text_problem(value: str) -> str | None:
    """XLSX に値を変えずに書けない文字列（DEC199）なら、(1)・(2)・(3) の順に見て最初に当たったものの文。"""
    m = _UNWRITABLE_CHAR_RE.search(value)
    if m:
        return f'書けない文字 U+{ord(m.group()):04X} を含む'
    m = _ESCAPE_LEXEME_RE.search(value)
    if m:
        return f'別の文字と読まれる字句 {m.group()} を含む'
    if len(value) + sum(1 for c in value if ord(c) > 0xFFFF) > _CELL_TEXT_MAX:
        return '32767 字を超える'
    return None


def _write_cell(ws, row: int, col: int, value: object, number_format: str | None) -> None:
    """1 つのセルを置く。値の検査は済んでいる（build_summit_sheets の手順 4）。"""
    cell = ws.cell(row=row, column=col)
    cell.value = value
    if isinstance(value, str):
        cell.data_type = 's'  # openpyxl は = で始まる文字列を式にするので、文字列に戻す
    if number_format is not None:
        cell.number_format = number_format


def build_summit_sheets(features: list[dict]) -> openpyxl.Workbook:
    """merged_summit.xlsx のシートを組み立てる（HLD 4.12.2 の 1〜5）。

    止まるかどうかは、Workbook を作る前に、すべての行の値を控えて決める（XS1・XS2）。
    """
    # 1. 行を生む点
    rows: list[tuple[str, dict]] = []
    for f in features:
        props = f.get('properties') or {}
        feature_type, match_status = props.get('feature_type'), props.get('match_status')
        if feature_type == 'peak' and match_status in ('new', 'dominant', 'matched'):
            rows.append(('P', f))
        elif feature_type == 'summit' and match_status in ('delete', 'unmatched'):
            rows.append(('S', f))
        elif feature_type == 'summit' and match_status == 'ambiguous':
            rows.append(('A', f))
    index = _index_features(features)

    def link(kind: str, props: dict) -> tuple[dict[str, dict], list[str]]:
        """2. 結んだ相手（取り元 → フィーチャ。1 個のものだけ）と、数が合わない相手の文。"""
        if kind == 'S':
            return {}, []
        key_name = 'summit_code' if kind == 'P' else 'review_group_id'
        wanted = [('col', 'key_col'), ('az', 'activation_zone')]
        if kind == 'A':
            wanted.insert(0, ('peak', 'peak'))
        elif props['match_status'] == 'matched':
            wanted.append(('az_summit', 'summit'))
        linked: dict[str, dict] = {}
        problems: list[str] = []
        key = props.get(key_name)
        for source, feature_type in wanted:
            # 行を生む点の鍵が空文字か無ければ、相手を引かない（0 個）
            found = index.get((feature_type, key_name, key), []) if key else []
            if source == 'az_summit':
                found = [f for f in found if f['properties'].get('match_status') == 'matched']
            if len(found) == 1:
                linked[source] = found[0]
            elif found or source != 'col':  # key_col は 0 個でもよい
                problems.append(f'{feature_type} が {len(found)} 個')
        return linked, problems

    def is_provisional(column: str, value: str) -> bool:
        """仮サミットコードか（new・dominant のピークの summit_code と同じ値。SOTA サミットリスト CSV から来ない）。"""
        return column in ('summit_code', 'dominant_peak_code') and any(
            f['properties'].get('match_status') in ('new', 'dominant')
            for f in index.get(('peak', 'summit_code', value), [])
        )

    # 2〜4. 行ごとに、置くセル (row, col, value, number_format) と問題を控える。ここでは Workbook を作らない
    cells: list[tuple[int, int, object, str | None]] = []
    unlinked: list[str] = []  # XS1 の、行を生む点ごとの文
    unwritable: list[str] = []  # XS2 の、行を生む点ごとの文
    for row, (kind, point) in enumerate(rows, start=2):
        linked, link_problems = link(kind, point['properties'])
        sources = {'self': point, **linked}
        missing: list[str] = []
        texts: list[str] = []
        for col, column in enumerate(_SHEET_COLUMNS, start=1):
            source = _SHEET_SOURCES[column][kind]
            if source is None or source[0] not in sources:
                continue
            origin, name = source
            f = sources[origin]
            if name in ('lat', 'lon'):
                value = f['geometry']['coordinates'][1 if name == 'lat' else 0]
            elif name in f['properties']:
                value = f['properties'][name]
            else:
                missing.append(f'{f["properties"].get("feature_type", origin)} のプロパティ {name} が無い')
                continue
            if value is None or value == '':
                continue
            if isinstance(value, bool):  # int より先に見る
                value = 'true' if value else 'false'
            elif isinstance(value, cmp5_common.JsonNumber):
                value = decimal.Decimal(value.text)
            if isinstance(value, str):
                problem = _cell_text_problem(value)
                if problem is not None:
                    mark = '仮サミットコード、' if is_provisional(column, value) else ''
                    texts.append(f'{column}（{mark}{problem}）')
                    continue
                cells.append((row, col, value, None))
            else:
                cells.append((row, col, value, _NUMBER_FORMATS.get(column)))
        if kind == 'P':
            lon, lat = point['geometry']['coordinates'][:2]
            what = f'peak {lat.text},{lon.text}'
        else:
            what = f'summit {point["properties"].get("summit_code", "?")}'
        if link_problems or missing:
            unlinked.append(f'{what}: {"、".join(link_problems + missing)}')
        if texts:
            unwritable.append(f'{what}: {"、".join(texts)}')
    # 5. 止まる。プログラムの誤り（XS1）を先に直すため、両方に当たるときは XS1 だけを出す
    if unlinked:
        _stop(
            f'XLSX の行を結べないか、取り元のプロパティが無い: {"；".join(unlinked)}',
            'プログラムの欠陥として起票して調べる。このメッセージを添える',
        )
    if unwritable:
        _stop(
            f'XLSX に値を変えずに書けない文字列がある: {"；".join(unwritable)}',
            '当たった列の値の出どころの入力のファイル（summit_code・dominant_peak_code・summit_name は'
            ' SOTA サミットリスト CSV、summit_name_jp は SOTA 既存サミット GeoJSON）を確かめて直してから、'
            f'{_rerun4()}。'
            '列が municipality か region_name のとき（行政区域データの値）と、理由が仮サミットコードで始まるとき'
            '（地域の GeoJSON の assoc・area_code から作る値）は、直さず、プログラムの欠陥として起票して調べる。'
            'このメッセージを添える',
        )
    # 6. シートを組み立てる
    wb = openpyxl.Workbook()
    ws = wb.active
    ws.title = _SHEET_NAME
    for col, column in enumerate(_SHEET_COLUMNS, start=1):
        _write_cell(ws, 1, col, column, None)
    for row, col, value, number_format in cells:
        _write_cell(ws, row, col, value, number_format)
    _write_cell(wb.create_sheet(_SOURCE_SHEET_NAME), 1, 1, _SOURCE_SHEET_TEXT, None)
    return wb


# --- 書き出しと不備ゲート（LLD 7.5.3） ---


def _remove_quietly(path: str) -> None:
    """一時ファイルを消す。無いものと、消せない誤りは無視する（LLD 2.3）。"""
    try:
        os.remove(path)
    except OSError:
        pass


def _placed_outputs(
    xlsx_started: bool, geo_started: bool, xlsx_path: str, geo_path: str
) -> list[tuple[str, str]]:
    """置いた出力（名前, パス）を XLSX、GeoJSON の順に返す。

    置き換えの呼び出しに入る前にフラグを立て、済んだ後は一時ファイルが本来の名前になって無いことで見分ける。
    """
    placed = []
    if xlsx_started and not os.path.lexists(xlsx_path + '.tmp'):
        placed.append(('merged_summit.xlsx', xlsx_path))
    if geo_started and not os.path.lexists(geo_path + '.tmp'):
        placed.append(('merged_summit.geojson', geo_path))
    return placed


def write_summit_outputs(text: str, workbook: openpyxl.Workbook, results_dir: str) -> None:
    """merged_summit.geojson と merged_summit.xlsx を書く。2 つはそろって置くか、どちらも置かない（DEC101）。"""
    global _outputs_placed, _replacing
    geo_path = os.path.join(results_dir, 'merged_summit.geojson')
    xlsx_path = os.path.join(results_dir, 'merged_summit.xlsx')
    geo_tmp = os.path.join(results_dir, 'merged_summit.geojson.tmp')
    xlsx_tmp = os.path.join(results_dir, 'merged_summit.xlsx.tmp')
    xlsx_started = geo_started = placed_xlsx = handled = False
    placed: list[tuple[str, str]] | None = None
    _outputs_placed = False
    failed_path = geo_path
    try:
        try:
            with open(geo_tmp, 'w', encoding='utf-8', newline='\n') as f:
                f.write(text)
                f.flush()
                os.fsync(f.fileno())
            failed_path = xlsx_path
            with open(xlsx_tmp, 'wb') as f:
                workbook.save(f)
                f.flush()
                os.fsync(f.fileno())
            xlsx_started = True
            _replacing = True
            os.replace(xlsx_tmp, xlsx_path)
            placed_xlsx = True
            failed_path = geo_path
            geo_started = True
            os.replace(geo_tmp, geo_path)
            _outputs_placed = True
        except OSError as e:
            # 一時ファイルを消す前に、置いた出力を決めて控える（中断で見直さないため）
            placed = _placed_outputs(xlsx_started, geo_started, xlsx_path, geo_path)
            _replacing = False
            _remove_quietly(geo_tmp)
            _remove_quietly(xlsx_tmp)
            what = f'merged_summit.geojson か merged_summit.xlsx を書けない: {failed_path}: {_read_reason(e)}'
            action = f'{results_dir} の空きと権限を確かめてから、{_rerun4()}'
            if placed_xlsx:
                try:
                    os.remove(xlsx_path)
                except FileNotFoundError:  # もう無いなら、置いていないのと同じ
                    what += '。2 つの出力はどちらも置いていない'
                except OSError as e2:
                    what += f'。置いた merged_summit.xlsx も消せなかった: {xlsx_path}: {_read_reason(e2)}'
                    action = f'{xlsx_path} を手で消し、{results_dir} の空きと権限を確かめてから、{_rerun4()}'
                else:
                    what += '。2 つの出力はどちらも置いていない'
            else:
                what += '。2 つの出力はどちらも置いていない'
            common.log_error(what, action)
            handled = True
            sys.exit(common.EXIT_ERROR)
    finally:
        if not _outputs_placed and not handled:
            if placed is None:
                placed = _placed_outputs(xlsx_started, geo_started, xlsx_path, geo_path)
            if len(placed) < 2:
                _replacing = False
            _remove_quietly(geo_tmp)
            _remove_quietly(xlsx_tmp)
            remaining: list[tuple[str, str, str]] = []
            for name, path in placed:
                try:
                    os.remove(path)
                except FileNotFoundError:
                    pass
                except OSError as e:
                    remaining.append((name, path, _read_reason(e)))
            for name, path, reason in remaining:  # 消し終えてから知らせる（ログに書けないと、ここで抜けるため）
                common.log_warning(
                    f'中断のため、置いた {name} を消せなかった: {path}: {reason}',
                    f'{path} を手で消してから、{_rerun4()}',
                )


def check_defect_gate(
    peaks: dict[tuple[int, int], cmp5_common.MergedPeakRow],
    zones: dict[tuple[int, int], PeakZones],
    deletion: DeleteMatch,
    threshold: int,
) -> list[tuple[str, int]]:
    """書いた後に調べる不備ゲートの 3 条件（FR-009 の異常系）。当たった条件の (種類, 件数) をこの順に返す。"""
    defects: list[tuple[str, int]] = []
    if len(deletion.unmatched) > threshold:
        defects.append(('unmatched_over_threshold', len(deletion.unmatched)))
    incomplete = sum(
        1 for key in peaks if not (zones[key].activation.area_complete and zones[key].delete.area_complete)
    )
    if incomplete:
        defects.append(('is_area_incomplete', incomplete))
    unresolved = sum(1 for peak in peaks.values() if peak.values['key_col_resolved'] != 'true')
    if unresolved:
        defects.append(('is_key_col_unresolved', unresolved))
    return defects


# --- 起動の部分（LLD 7.5.3 の _parse_args と main） ---


def _parse_args(argv: Sequence[str]) -> _Args:
    """起動の引数を読む。最初に見つけた誤り 1 つで EXIT_USAGE で止まる。"""
    value: str | None = None
    check_refs = False
    i = 0
    while i < len(argv):
        arg = argv[i]
        if arg not in ('--config', '--check-refs'):
            _stop(
                f'match_summits の知らない引数: {shlex.quote(arg)}',
                'match_summits は run_pipeline が起動する内部の起動口。'
                '使える名前は --config（値は次の引数で渡す）と --check-refs（値をとらない）',
                common.EXIT_USAGE,
            )
        # 2 回目は、値の有無を見る前に誤りにする
        if (arg == '--config' and value is not None) or (arg == '--check-refs' and check_refs):
            _stop(f'{arg} を 2 回渡した', f'{arg} は 1 回だけ渡す', common.EXIT_USAGE)
        if arg == '--check-refs':
            check_refs = True
            i += 1
            continue
        if i + 1 == len(argv):
            _stop('--config の値が無い', '--config の後に値を渡す', common.EXIT_USAGE)
        value = argv[i + 1]
        i += 2
    if value is None:
        _stop('--config が無い', '--config と設定ファイルの絶対パスを渡す', common.EXIT_USAGE)
    if not os.path.isabs(value):
        _stop(
            f'--config のパスが絶対パスでない: {shlex.quote(value)}',
            '--config に設定ファイルの絶対パスを渡す',
            common.EXIT_USAGE,
        )
    return _Args(value, check_refs)


def _peak_text(peaks: dict[tuple[int, int], cmp5_common.MergedPeakRow], pixel: tuple[int, int]) -> str:
    """{peak_lat},{peak_lon}（入力の字句のまま）。"""
    values = peaks[pixel].values
    return f'{values["peak_lat"]},{values["peak_lon"]}'


def _warn_boundaries(boundaries: Boundaries) -> None:
    """BN1・BN2（Boundaries.warnings の順）。2 行目は組の記号で選ぶ。"""
    actions = {'BN1': _cmp1(), 'BN2': _cmp1()}
    for symbol, text in boundaries.warnings:
        common.log_warning(text, actions[symbol])


def _warn_overlaps(activation: ActivationMatch, peaks: dict[tuple[int, int], cmp5_common.MergedPeakRow]) -> None:
    """AO2（ActivationMatch.overlaps の順。サミット 1 件ごとに 1 組）。"""
    for overlap in activation.overlaps:
        listed = '、'.join(
            f'{_peak_text(peaks, p)}（key_col_resolved={peaks[p].values["key_col_resolved"]}）' for p in overlap.pixels
        )
        s = overlap.summit
        common.log_warning(
            f'確定していないピークの AZ が重なる: {s.code}（{s.lat},{s.lon}）: {listed}、'
            f'含めた AZ のピーク {_peak_text(peaks, overlap.chosen)}',
            'key_col_resolved=false のピークがあるので、ほかの理由で先に止まらなければ、続く不備ゲートで止まる。'
            'AZ に含めたピークのまま続ける',
        )


def _warn_unmatched(deletion: DeleteMatch) -> None:
    """UM1（unmatched のサミットがあれば 1 組）。"""
    if deletion.unmatched:
        listed = '、'.join(f'{s.code}（{s.name}、{s.lat},{s.lon}）' for s in deletion.unmatched)
        common.log_warning(
            f'unmatched のサミットがある（{len(deletion.unmatched)} 件）: {listed}',
            '止まらずに続ける。件数が unmatched_summit_threshold を超えると、ほかの理由で先に止まらなければ、'
            '続く不備ゲートで止まる。出力のそれぞれのサミットを確かめる',
        )


def _warn_outside(
    regions: RegionMatch,
    peaks: dict[tuple[int, int], cmp5_common.MergedPeakRow],
    activation: ActivationMatch,
    deletion: DeleteMatch,
    codes: dict[tuple[int, int], str],
) -> None:
    """RG1（RegionMatch.outside の順。点 1 つごとに 1 組）。1 行目は組み立て終えた全体を _loggable に通す。"""
    kinds = {'peak': 'ピーク', 'col': 'コル', 'summit': 'サミット'}
    for outside in regions.outside:
        point = outside.point
        if point.kind == 'summit':
            what = f'サミット {point.key}'
        elif point.kind == 'col':
            what = f'親のピーク {_peak_text(peaks, point.key)}'
        else:
            p = point.key
            status = activation.peak_status.get(p) or deletion.peak_status[p]
            if status in ('new', 'dominant'):
                owners = f'仮サミットコード {codes[p]}'
            else:
                owners = 'AZ の中のサミット ' + '、'.join(s.code for s in activation.peak_summits[p])
            what = f'match_status {status}、{owners}'
        layers = '・'.join(outside.layers)
        common.log_warning(
            _loggable(
                f'地域か市区町村のどれにも入らない点: {kinds[point.kind]} {point.lat},{point.lon}: '
                f'入らなかった層 {layers}: {what}'
            ),
            '止まらずに続ける。点が海上や境界の外にあるか、地域と市区町村の GeoJSON が古いかを確かめる',
        )


def _warn_sota_names(names: SotaNames) -> None:
    """SN1〜SN4（SotaNames.warnings の順）。2 行目は組の記号で選ぶ。"""
    actions = {
        'SN1': '止まらずに続ける。山岳名が要るときは、sota_geojson_version を設定して '
        f'$DATA_DIR/ref/geojson_v<版>/ に SOTA 既存サミット GeoJSON を置いてから、{_rerun4()}',
        'SN2': f'止まらずに続ける。このファイルのサミットの summit_name_jp は空文字になる。'
        f'ファイルを置き直してから、{_rerun4()}',
        'SN3': '止まらずに続ける。飛ばした Feature の山岳名は使われない。'
        'name が コード(山岳名) の形になっているかを確かめる',
        'SN4': '止まらずに続ける。該当するコードの summit_name_jp は空文字にした',
    }
    for symbol, text in names.warnings:
        common.log_warning(text, actions[symbol])


def _warn_attributes(attrs: Attributes, peaks: dict[tuple[int, int], cmp5_common.MergedPeakRow]) -> None:
    """PT1（三つの件数がすべて 0 なら出さない）と MR1（groups が空なら出さない）。"""
    null = attrs.null_points
    if null.peaks or null.summits or null.band_false:
        peak_list = '、'.join(
            f'{_peak_text(peaks, p)}（peak_elev={peaks[p].values["peak_elev"]}）' for p in null.peaks
        )
        summit_list = '、'.join(f'{s.code}（AltM={s.alt_m}）' for s in null.summits)
        band_list = '、'.join(_peak_text(peaks, p) for p in null.band_false)
        common.log_warning(
            f'標高が算出表に無く、ポイントを null にした: ピーク {len(null.peaks)} 件（{peak_list or "なし"}）；'
            f'サミット {len(null.summits)} 件（{summit_list or "なし"}）；'
            f'is_band_change_candidate を false にした matched のピーク {len(null.band_false)} 件'
            f'（{band_list or "なし"}）',
            '止まらずに続ける。算出表に無い標高のポイントは null で、バンドの比べには使わない。出力の標高を確かめる',
        )
    if attrs.groups:
        az_count = sum(len(g.az_codes) for g in attrs.groups)
        held_count = sum(len(g.held_codes) for g in attrs.groups)
        listed = '；'.join(
            f'{g.group_id}（ピーク {_peak_text(peaks, g.pixel)}、AZ 内 {"、".join(g.az_codes)}、'
            f'保留した削除候補 {"、".join(g.held_codes) or "なし"}）'
            for g in attrs.groups
        )
        common.log_warning(
            f'1 つの AZ に 2 件以上の登録がある: {len(attrs.groups)} 組'
            f'（AZ 内の登録 {az_count} 件、保留した AZ 外の削除候補 {held_count} 件）: {listed}',
            '止まらずに続ける。複数登録のフィーチャは category=review で、出力の末尾に review_group_id の順に並ぶ。'
            '登録の重なりを確かめる',
        )


def _warn_notices(notices: Sequence[Notice]) -> None:
    """UN1（Pending.notices の順。知らせる行 1 件ごとに 1 組）。空の値は（空）と書く。"""

    def shown(text: str) -> str:
        return text or '（空）'

    for n in notices:
        where = f'{n.year} 年の表' if n.row is None else f'{n.year} 年の表の {n.row} 行目'
        common.log_warning(
            f'登録変更リストの知らせる行: {n.kind}: {n.reason}: {where}、アクション {shown(n.action)}、'
            f'山岳 ID か県名 {shown(n.target)}、申請者 {shown(n.applicant)}、申請日 {shown(n.applied_on)}、'
            f'問題の値 {shown(n.value)}（全体で {len(notices)} 件）',
            '止まらずに続ける。ページの元の行を確かめて、直すか放置するかを決める',
        )


def _warn_metadata(metadata: Metadata) -> None:
    """MT1・MT2（Metadata.warnings の順）。2 行目は組の記号で選ぶ。"""
    actions = {
        'MT1': '止まらずに続ける。リポジトリの中の git が使えるか'
        f'（git が入っているか、スクリプトのあるディレクトリがリポジトリの中か）を確かめてから、{_rerun4()}',
        'MT2': '止まらずに続ける。標高タイルのディレクトリ（$DATA_DIR/tiles/）の読み取りの権限と、'
        f'タイルを取得済みかと、タイルの更新時刻を確かめてから、{_rerun4()}',
    }
    for symbol, text in metadata.warnings:
        common.log_warning(text, actions[symbol])


def _gate_error(defects: list[tuple[str, int]], threshold: int) -> None:
    """GT1（ERROR:。出すだけで、止まるのは main の終わり）。"""
    parts = []
    for kind, count in defects:
        extra = f'unmatched_summit_threshold={threshold}、' if kind == 'unmatched_over_threshold' else ''
        parts.append(f'{kind} {count} 件（{extra}確かめる列 {_DEFECT_COLUMNS[kind]}）')
    look = '確かめる列を見て'
    if any(kind == 'is_area_incomplete' for kind, _ in defects):
        look += '、merged_summit.geojson の activation_zone と delete_zone の area_complete=false も見て'
    common.log_error(
        f'不備ゲートに当たった: {"；".join(parts)}',
        f'merged_summit.geojson と merged_summit.xlsx は調査用に書いた。merged_summit.xlsx の{look}原因を調べ、'
        f'直してから、{_rerun4()}',
    )


def _status_counts(statuses: Sequence[str], names: Sequence[str]) -> list[int]:
    return [sum(1 for s in statuses if s == name) for name in names]


def _state_text() -> str:
    """SM4 の {state}。出力の状態の文。"""
    if _check_refs:
        return '点検だけの起動なので、merged_summit.geojson と merged_summit.xlsx には触れていない'
    if _outputs_placed:
        return 'merged_summit.geojson と merged_summit.xlsx は書いた'
    if _replacing:
        return (
            'merged_summit.geojson と merged_summit.xlsx の置き換えに入った後に止まった（そろえて置いたかは分からない）'
        )
    return 'merged_summit.geojson と merged_summit.xlsx はそろえて置いていない'


def main() -> None:
    """起動の部分（LLD 7.5.3 の main）。"""
    global _config_opt, _check_refs
    start = common.StartTime.now()
    args = _parse_args(sys.argv[1:])
    _check_refs = args.check_refs
    config = common.load_config(args.config, _CONFIG_KEYS_USED, ('data_dir',))
    data_dir = config.values['data_dir'].value
    log_dir = config.values['log_dir'].value
    max_prefix = config.values['provisional_code_max_prefix'].value
    threshold = config.values['unmatched_summit_threshold'].value
    sota_version = config.values['sota_geojson_version'].value
    common.start_log(log_dir, config, 'match_summits', sys.argv[1:], start)
    _config_opt = '' if config.path == common.DEFAULT_CONFIG_PATH else ' --config ' + shlex.quote(config.path)

    completed = False
    code = common.EXIT_OK
    # 結果の要約の材料（入った時機の順。まだ入っていないものは None）
    peak_count: int | None = None
    ref_date: datetime.date | None = None  # 点検の SM5 だけが使う
    summit_counts: tuple[int, int] | None = None
    update_counts: tuple[str, int] | None = None
    areas: str | None = None
    status_counts: tuple[list[int], list[int]] | None = None
    pending_counts: tuple[int, int, int, int] | None = None
    try:
        results_dir = os.path.join(data_dir, 'results')
        if not _check_refs:
            merged_path = os.path.join(results_dir, 'merged_peak.csv')
            try:
                peaks = cmp5_common.index_peaks_by_pixel(
                    cmp5_common.read_merged_peak(merged_path, cmp5_common.MERGED_PEAK_ALL_COLUMNS)
                )
            except cmp5_common.InputError as e:
                _stop(e.what, _input_error_advice(e.symbol))
            peak_count = len(peaks)
            geojson_path = os.path.join(results_dir, 'merged_peak.geojson')
            try:
                zones = cmp5_common.read_zone_features(geojson_path)
            except cmp5_common.InputError as e:
                _stop(e.what, _input_error_advice(e.symbol))
            peak_zones = match_zones_to_peaks(peaks, zones, geojson_path)
            del zones  # ゾーンの並びを持ち続けない
        ref_dir = os.path.join(data_dir, 'ref')
        summits_list = read_summits_list(os.path.join(ref_dir, 'summitslist.csv'))
        ref_date = summits_list.ref_date
        summit_counts = (len(summits_list.summits), summits_list.retired_count)
        updatelist = read_updatelist(find_updatelist(ref_dir))
        update_counts = (updatelist.file_name, updatelist.row_count)
        if _check_refs:  # 点検はここまで（警告を出さず、出力を書かない）。要約は finally が出す
            completed = True
            sys.exit(code)
        boundaries = read_boundaries(
            os.path.join(data_dir, 'boundaries', 'regions.geojson'),
            os.path.join(data_dir, 'boundaries', 'municipalities.geojson'),
        )
        _warn_boundaries(boundaries)
        indexes = build_spatial_indexes(peak_zones, boundaries)
        activation = match_activation_zones(summits_list.summits, peaks, indexes.activation)
        _warn_overlaps(activation, peaks)
        deletion = match_delete_zones(
            [s for s in summits_list.summits if s.code not in activation.summit_peak], peaks, activation, indexes.delete
        )
        _warn_unmatched(deletion)
        regions = locate_regions(_region_points(peaks, summits_list.summits), boundaries, indexes)
        codes = assign_provisional_codes(
            deletion.peak_status, peaks, regions.locations, max_prefix, boundaries.regions is None
        )
        _warn_outside(regions, peaks, activation, deletion, codes)
        per_area: dict[str, int] = {}
        for summit_code in codes.values():
            area = summit_code.rsplit('-', 1)[0]
            per_area[area] = per_area.get(area, 0) + 1
        areas = '、'.join(f'{area} {per_area[area]} 件' for area in sorted(per_area)) or 'なし'
        names = read_sota_names(ref_dir, sota_version)
        _warn_sota_names(names)
        attrs = derive_attributes(peaks, summits_list.summits, activation, deletion, codes, regions, names.names)
        _warn_attributes(attrs, peaks)
        status_counts = (
            _status_counts(
                [activation.peak_status.get(p) or deletion.peak_status[p] for p in peaks],
                ('matched', 'ambiguous', 'dominant', 'new'),
            ),
            _status_counts(
                [a.match_status for a in attrs.summits.values()], ('matched', 'ambiguous', 'delete', 'unmatched')
            ),
        )
        pending = match_pending_applications(
            updatelist, summits_list, peaks, activation, deletion, indexes.activation, attrs
        )
        _warn_notices(pending.notices)
        matches = [row.match for row in pending.rows.values()]
        pending_counts = (
            pending.taken,
            sum(1 for m in matches if m == 'same'),
            sum(1 for m in matches if m == 'different'),
            len(pending.notices),
        )
        now = datetime.datetime.now(datetime.UTC)
        metadata = build_metadata(
            summits_list.ref_date,
            os.path.join(data_dir, 'tiles'),
            os.path.dirname(os.path.abspath(__file__)),
            updatelist,
            pending.notices,
            now,
        )
        _warn_metadata(metadata)
        summit_features = build_summit_features(
            peaks,
            peak_zones,
            summits_list.summits,
            activation,
            deletion,
            codes,
            regions,
            attrs,
            pending,
            metadata.items,
        )
        workbook = build_summit_sheets(summit_features.features)
        write_summit_outputs(summit_features.text, workbook, results_dir)
        defects = check_defect_gate(peaks, peak_zones, deletion, threshold)
        if defects:
            _gate_error(defects, threshold)
            code = common.EXIT_DEFECT
        completed = True
    finally:
        if completed and _check_refs:
            assert ref_date and summit_counts and update_counts
            common.log_info(
                '結果の要約: 突合用の 2 つのファイルを確かめた。'
                f'SOTA サミットリスト CSV の基準日 {ref_date.isoformat()}、'
                f'現役のサミット {summit_counts[0]} 件（廃止済みとして除いた {summit_counts[1]} 件）、'
                f'登録変更リスト {update_counts[0]}、申請の行 {update_counts[1]} 件'
            )
        elif completed:
            assert summit_counts and update_counts and status_counts and pending_counts
            pm, pa, pd, pn = status_counts[0]
            sm, sa, sd, su = status_counts[1]
            common.log_info(
                f'結果の要約: ピーク {peak_count} 件（matched {pm}・ambiguous {pa}・dominant {pd}・new {pn}）、'
                f'現役のサミット {summit_counts[0]} 件（matched {sm}・ambiguous {sa}・delete {sd}・unmatched {su}。'
                f'廃止済みとして除いた {summit_counts[1]} 件）'
            )
            common.log_info(_loggable(f'結果の要約: 仮サミットコードの数（エリアごと）: {areas}'))
            common.log_info(
                f'結果の要約: 登録変更リスト {update_counts[0]}、申請の行 {update_counts[1]} 件、'
                f'取り込んだ申請 {pending_counts[0]} 件、pending_match が same の候補 {pending_counts[1]} 件・'
                f'different の候補 {pending_counts[2]} 件、知らせる行 {pending_counts[3]} 件'
            )
        else:
            items = []
            if peak_count is not None:
                items.append(f'ピーク {peak_count} 件')
            if summit_counts is not None:
                items.append(f'現役のサミット {summit_counts[0]} 件（廃止済みとして除いた {summit_counts[1]} 件）')
            if update_counts is not None:
                items.append(f'登録変更リスト {update_counts[0]}、申請の行 {update_counts[1]} 件')
            if areas is not None:
                items.append(f'仮サミットコードの数（エリアごと）: {areas}')
            if status_counts is not None:
                pm, pa, pd, pn = status_counts[0]
                sm, sa, sd, su = status_counts[1]
                items.append(
                    f'peak.match_status は matched {pm}・ambiguous {pa}・dominant {pd}・new {pn}、'
                    f'summit.match_status は matched {sm}・ambiguous {sa}・delete {sd}・unmatched {su}'
                )
            if pending_counts is not None:
                items.append(
                    f'取り込んだ申請 {pending_counts[0]} 件、pending_match が same の候補 {pending_counts[1]} 件・'
                    f'different の候補 {pending_counts[2]} 件、知らせる行 {pending_counts[3]} 件'
                )
            shown = '、'.join(items) or 'まだ数えたものが無い'
            common.log_info(_loggable(f'結果の要約: 途中で止まった（{shown}）。{_state_text()}'))
    sys.exit(code)


if __name__ == '__main__':
    main()
