"""サミットリストと登録変更リストを merged_peak と突き合わせて merged_summit を作る（LLD 7.5）。"""

# trace: LLD-match_summits

import datetime
import re
import sys
from dataclasses import dataclass

import cmp5_common
import common
import shapely

# 整数の字句（AltM。LLD 7.1.3 の「整数」と同じ字句。fullmatch で使う）。
# 座標が読めるかは cmp5_common.is_valid_coord で確かめる（LLD 7.5.3 の「10 進の数と整数」）。
_INTEGER_RE = re.compile(r'[+-]?[0-9]+')

# モジュールの状態（LLD 7.5.2）
_config_opt: str = ''  # メッセージの {config_opt}
_outputs_placed: bool = False  # write_summit_outputs が 2 つ目の置き換えまで済ませた
_replacing: bool = False  # write_summit_outputs が 1 つ目の置き換えに入った


# --- 型（LLD 7.5.2。slots=True は付けない） ---


@dataclass(frozen=True)
class _Args:
    """起動の引数。"""

    config: str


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
