"""サミットリストと登録変更リストを merged_peak と突き合わせて merged_summit を作る（LLD 7.5）。"""

# trace: LLD-match_summits

import csv
import datetime
import errno
import os
import re
import stat
import sys
from dataclasses import dataclass
from typing import IO

import cmp5_common
import common
import shapely

# SOTA サミットリスト CSV（LLD 7.5.2）。使う列の名前と、1 行目の基準日・ValidTo・SummitCode の字句。
_SUMMITS_COLUMNS = ('SummitCode', 'SummitName', 'AltM', 'Latitude', 'Longitude', 'ValidTo')
_SUMMITS_DATE_RE = re.compile(r'SOTA Summits List \(Date=([0-9]{2})/([0-9]{2})/([0-9]{4})\)')
_DMY_RE = re.compile(r'([0-9]{2})/([0-9]{2})/([0-9]{4})')
# 整数の字句（AltM。LLD 7.1.3 の「整数」と同じ字句。fullmatch で使う）。
# 座標が読めるかは cmp5_common.is_valid_coord で確かめる（LLD 7.5.3 の「10 進の数と整数」）。
_INTEGER_RE = re.compile(r'[+-]?[0-9]+')
_SUMMIT_CODE_RE = re.compile(r'([^/]+)/([^-]+)-.+')
# 登録変更リスト（LLD 7.5.2）。ファイル名の全体。
_UPDATELIST_RE = re.compile(r'sota_updatelist_([0-9]{4})\.xhtml')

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


def _rerun4() -> str:
    """メッセージの {rerun4}。--phase 4 は引数なので、{config_opt} はその後ろに入れる。"""
    return f'scripts/run_pipeline.sh --phase 4{_config_opt} を起動し直す'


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
    return f'SOTA サミットリスト CSV を提供元から落とし直して {path} に置いてから、{_rerun4()}'


def _summits_unreadable(path: str, e: OSError | UnicodeDecodeError) -> None:
    """SS2 で止まる（戻らない）。"""
    _stop(
        f'SOTA サミットリスト CSV を読めない: {path}: {_read_reason(e)}',
        f'{path} の読み取りの権限と、UTF-8 で保存されていることを確かめるか、'
        f'提供元から落とし直して {path} に置いてから、{_rerun4()}',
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


def find_updatelist(ref_dir: str) -> str:
    """ref_dir の中の登録変更リストのうち、年が最大のもののパスを返す。誤りは UX1・UX2 で止まる。"""
    try:
        names = os.listdir(ref_dir)
    except (FileNotFoundError, NotADirectoryError):
        names = []
    except OSError as e:
        _stop(
            f'登録変更リストを読めない: {ref_dir}: {_read_reason(e)}',
            f'{ref_dir} の読み取りの権限を確かめてから、{_rerun4()}',
        )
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
            f'登録変更リストのページを元のまま保存し直して {ref_dir} に置く'
            '（ブラウザの保存の種類によっては、HTML に作り直されて XHTML として読めなくなる）。'
            f'直してから、{_rerun4()}',
        )
    return os.path.join(ref_dir, max(found)[1])
