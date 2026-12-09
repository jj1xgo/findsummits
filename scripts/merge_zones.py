"""per-mesh ピーク候補 GeoJSON を統合して merged_peak.geojson を作る（LLD 7.3）。"""

# trace: LLD-merge_zones

import decimal
import json
import os
import re
import shlex
import sys
from collections.abc import Sequence
from dataclasses import dataclass

import cmp5_common
import common

_CONFIG_KEYS_USED = ('data_dir', 'log_dir')
_JSON_NUMBER_RE = re.compile(r'-?(0|[1-9][0-9]*)(\.[0-9]+)?')

# HLD 4.16.2 の表のスタイル（表の順）
_STYLES: dict[str, tuple[tuple[str, object], ...]] = {
    'peak_col_link': (
        ('_color', '#616161'),
        ('_weight', cmp5_common.JsonNumber('2')),
        ('_opacity', cmp5_common.JsonNumber('1')),
    ),
    'key_col': (
        ('_markerType', 'CircleMarker'),
        ('_radius', cmp5_common.JsonNumber('5')),
        ('_color', '#ffffff'),
        ('_weight', cmp5_common.JsonNumber('1')),
        ('_opacity', cmp5_common.JsonNumber('1')),
        ('_fillColor', '#1565c0'),
        ('_fillOpacity', cmp5_common.JsonNumber('1')),
    ),
    'peak': (
        ('_markerType', 'CircleMarker'),
        ('_radius', cmp5_common.JsonNumber('6')),
        ('_color', '#ffffff'),
        ('_weight', cmp5_common.JsonNumber('1')),
        ('_opacity', cmp5_common.JsonNumber('1')),
        ('_fillColor', '#d32f2f'),
        ('_fillOpacity', cmp5_common.JsonNumber('1')),
    ),
}
_UNRESOLVED_FILL = '#7b1fa2'
_ZONE_KINDS = (cmp5_common.ACTIVATION_ZONE, cmp5_common.DELETE_ZONE)

# モジュールの状態（LLD 7.3.2）
_config_opt: str = ''  # メッセージの {config_opt}
_replacing: bool = False  # merged_peak.geojson の置き換えに入った

_PeakTable = dict[tuple[int, int], cmp5_common.MergedPeakRow]


@dataclass(frozen=True)
class _Args:
    """起動の引数。"""

    config: str
    mesh_codes: set[str] | None


@dataclass(frozen=True)
class ZoneFile:
    """読むゾーンのファイル。"""

    path: str
    analysis_id: str


@dataclass(frozen=True)
class ZoneChoice:
    """採ったゾーンと、それを読んだファイルの解析識別子。"""

    zone: cmp5_common.ZoneFeature
    analysis_id: str


_CandidateTable = dict[tuple[tuple[int, int], str], ZoneChoice]


def _stop(what: str, action: str, code: int = common.EXIT_ERROR) -> None:
    """ERROR を出して止まる（戻らない）。"""
    common.log_error(what, action)
    sys.exit(code)


def _redo() -> str:
    """メッセージの {redo}。_config_opt は main が決めるので、呼ぶたびに作る。"""
    return f'scripts/run_pipeline.sh{_config_opt} を --phase なしで起動して、フェーズ2 から通しでやり直す'


def _parse_args(argv: Sequence[str]) -> _Args:
    """起動の引数を読む。最初に見つけた誤り 1 つで EXIT_USAGE で止まる。"""
    values: dict[str, str] = {}
    i = 0
    while i < len(argv):
        arg = argv[i]
        if arg not in ('--config', '--mesh'):
            _stop(
                f'merge_zones の知らない引数: {shlex.quote(arg)}',
                'merge_zones は run_pipeline が起動する内部の起動口。'
                '使える名前は --config・--mesh（値は次の引数で渡す）',
                common.EXIT_USAGE,
            )
        # 2 回目は、値の有無を見る前に誤りにする
        if arg in values:
            _stop(f'{arg} を 2 回渡した', f'{arg} は 1 回だけ渡す', common.EXIT_USAGE)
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
    # ファイルを読むのは、引数の形の誤りを見た後
    mesh_codes = common.read_mesh_arg(values['--mesh']) if '--mesh' in values else None
    return _Args(config, mesh_codes)


def select_zone_geojson_files(csv_dir: str, mesh_codes: set[str] | None) -> list[ZoneFile]:
    """読む per-mesh ピーク候補 GeoJSON を選ぶ（通常の解析のものだけ。名前の昇順）。"""
    try:
        names = os.listdir(csv_dir)
    except FileNotFoundError:
        return []
    except OSError as e:
        _stop(
            f'per-mesh ピーク候補 GeoJSON の置き場を読めない: {csv_dir}: {e.strerror or str(e)}',
            f'{csv_dir} の権限を確かめてから、{_redo()}',
        )
    files: list[ZoneFile] = []
    for name in sorted(names):
        if not name.endswith('.geojson'):
            continue
        stem, kind = cmp5_common.parse_analysis_id(name)
        if kind == cmp5_common.ANALYSIS_NORMAL and (mesh_codes is None or stem[2:6] in mesh_codes):
            files.append(ZoneFile(os.path.join(csv_dir, name), stem))
    return files


def _draws_col(r: dict[str, str]) -> bool:
    """接続線とコルを出す行か（確定していて、col_lat・col_lon がどちらも数として 0 でない）。"""
    return (
        r['key_col_resolved'] == 'true'
        and decimal.Decimal(r['col_lat']) != 0
        and decimal.Decimal(r['col_lon']) != 0
    )


def _check_peak_lexemes(table: _PeakTable) -> None:
    """座標の字句が JSON の数の書き方か確かめる。合わなければ ZN1 で止まる。"""
    for row in table.values():
        r = row.values
        columns = ['peak_lat', 'peak_lon']
        if _draws_col(r):
            columns += ['col_lat', 'col_lon']
        for column in columns:
            if not _JSON_NUMBER_RE.fullmatch(r[column]):
                _stop(
                    f'merged_peak.csv の書式が違う: {row.path}: {row.line_no} 行目の {column} が'
                    f' JSON の数の書き方でない: {shlex.quote(r[column])}',
                    _redo(),
                )


def _zone_rank(choice: ZoneChoice, rep_id: str) -> tuple[int, int, str]:
    """ゾーンの優先の順（小さいほど優先）。"""
    return (0 if choice.zone.area_complete else 1, 0 if choice.analysis_id == rep_id else 1, choice.analysis_id)


def pick_zones(
    peaks: _PeakTable, candidates: _CandidateTable, zones: list[cmp5_common.ZoneFeature], analysis_id: str
) -> _CandidateTable:
    """1 つのファイルのゾーンを、ピークと種類ごとの候補の表に入れる。"""
    for z in zones:
        if z.pixel not in peaks:
            continue
        key = (z.pixel, z.kind)
        new = ZoneChoice(z, analysis_id)
        rep_id = peaks[z.pixel].values['analysis_id']
        if key not in candidates or _zone_rank(new, rep_id) < _zone_rank(candidates[key], rep_id):
            candidates[key] = new
    return candidates


def check_zones_complete(peaks: _PeakTable, candidates: _CandidateTable) -> None:
    """どのピークにも 2 種類のゾーンがあるか確かめる。欠けがあれば ZM1 で止まる。"""
    items: list[str] = []
    for pixel, row in peaks.items():
        missing = [kind for kind in _ZONE_KINDS if (pixel, kind) not in candidates]
        if missing:
            r = row.values
            items.append(
                f'{r["peak_lat"]},{r["peak_lon"]} の {"・".join(missing)}（代表行の analysis_id {r["analysis_id"]}）'
            )
    if items:
        _stop(f'ゾーンの欠けたピークがある: {"、".join(items)}', _redo())


def build_peak_features(peaks: _PeakTable, candidates: _CandidateTable) -> list[dict]:
    """HLD 4.18.2 の順（delete_zone、activation_zone、接続線、コル、ピーク）に Feature を並べる。"""
    num = cmp5_common.JsonNumber
    features: list[dict] = []
    for kind in (cmp5_common.DELETE_ZONE, cmp5_common.ACTIVATION_ZONE):
        for pixel in peaks:
            z = candidates[(pixel, kind)].zone
            features.append({'type': 'Feature', 'properties': z.properties, 'geometry': z.geometry})

    def head(r: dict[str, str], feature_type: str) -> dict:
        return {'peak_lat': num(r['peak_lat']), 'peak_lon': num(r['peak_lon']), 'feature_type': feature_type}

    drawn = [row.values for row in peaks.values() if _draws_col(row.values)]
    for r in drawn:
        features.append(
            {
                'type': 'Feature',
                'properties': head(r, 'peak_col_link') | dict(_STYLES['peak_col_link']),
                'geometry': {
                    'type': 'LineString',
                    'coordinates': [[num(r['peak_lon']), num(r['peak_lat'])], [num(r['col_lon']), num(r['col_lat'])]],
                },
            }
        )
    for r in drawn:
        features.append(
            {
                'type': 'Feature',
                'properties': head(r, 'key_col') | dict(_STYLES['key_col']),
                'geometry': {'type': 'Point', 'coordinates': [num(r['col_lon']), num(r['col_lat'])]},
            }
        )
    for row in peaks.values():
        r = row.values
        style = dict(_STYLES['peak'])
        if r['key_col_resolved'] == 'false':
            style['_fillColor'] = _UNRESOLVED_FILL
        features.append(
            {
                'type': 'Feature',
                'properties': head(r, 'peak') | style,
                'geometry': {'type': 'Point', 'coordinates': [num(r['peak_lon']), num(r['peak_lat'])]},
            }
        )
    return features


def _encode(value: object) -> str:
    """値を 1 行の JSON の文字列にする（空白なし、数は読んだ字句のまま）。

    入れ子の深さが再帰の上限に左右されないよう、明示のスタックで左から右へ辿る。
    """
    out: list[str] = []
    # スタックの要素: (True, 書く文字列) は出力にそのまま足す。(False, 値) はこれから書く値
    stack: list[tuple[bool, object]] = [(False, value)]
    while stack:
        is_text, item = stack.pop()
        if is_text:
            out.append(str(item))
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
        elif isinstance(item, list):
            stack.append((True, ']'))
            first = True
            for v in reversed(item):
                if not first:
                    stack.append((True, ','))
                stack.append((False, v))
                first = False
            stack.append((True, '['))
        elif isinstance(item, cmp5_common.JsonNumber):
            out.append(item.text)
        elif isinstance(item, str):
            out.append(json.dumps(item))
        elif item is True:
            out.append('true')
        elif item is False:
            out.append('false')
        elif item is None:
            out.append('null')
        else:
            raise TypeError(f'JSON に書けない型: {type(item).__name__}')
    return ''.join(out)


def _remove_quietly(path: str) -> None:
    """一時ファイルを消す。消せないときは無視する。"""
    try:
        os.remove(path)
    except OSError:
        pass


def _write_failed(out_path: str, e: OSError) -> None:
    """ZO1 で止まる（戻らない）。"""
    _stop(
        f'merged_peak.geojson を書けない: {out_path}: {e.strerror or str(e)}',
        f'{os.path.dirname(out_path)} の空きと権限を確かめてから、{_redo()}',
    )


def write_merged_peak_geojson(features: list[dict], out_path: str) -> None:
    """Feature を merged_peak.geojson に書く（一時ファイルに書いて置き換える）。"""
    global _replacing
    # 一時ファイルを開く前に全部組み立てる（TypeError で止まるとき、一時ファイルも前の出力も触らない）
    lines = ['{"type":"FeatureCollection","features":[']
    lines.extend(_encode(f) + (',' if i < len(features) - 1 else '') for i, f in enumerate(features))
    lines.append(']}')
    text = '\n'.join(lines) + '\n'
    tmp = out_path + '.tmp'
    try:
        with open(tmp, 'w', encoding='utf-8', newline='\n') as f:
            f.write(text)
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


def _stopped_state() -> str:
    """ZL2 の {state}。置き換えに入ったかで書き分ける。"""
    if _replacing:
        return 'merged_peak.geojson の置き換えに入った後に止まった（書き換えたかは分からない）'
    return 'merged_peak.geojson は書き換えていない'


def main() -> None:
    """起動の部分（LLD 7.3.3 の main）。"""
    global _config_opt
    start = common.StartTime.now()
    args = _parse_args(sys.argv[1:])
    config = common.load_config(args.config, _CONFIG_KEYS_USED, ('data_dir',))
    data_dir = config.values['data_dir'].value
    log_dir = config.values['log_dir'].value
    common.start_log(log_dir, config, 'merge_zones', sys.argv[1:], start)
    _config_opt = '' if config.path == common.DEFAULT_CONFIG_PATH else ' --config ' + shlex.quote(config.path)

    completed = False
    code = common.EXIT_OK
    files_read = peaks = az_false = dz_false = 0
    counts = {'delete_zone': 0, 'activation_zone': 0, 'peak_col_link': 0, 'key_col': 0, 'peak': 0}
    try:
        csv_dir = os.path.join(data_dir, 'results', 'csv')
        files = select_zone_geojson_files(csv_dir, args.mesh_codes)
        if not files:
            _stop(f'統合する per-mesh ピーク候補 GeoJSON が 1 つも無い: {csv_dir}', _redo())
        merged_path = os.path.join(data_dir, 'results', 'merged_peak.csv')
        try:
            table = cmp5_common.index_peaks_by_pixel(
                cmp5_common.read_merged_peak(merged_path, cmp5_common.MERGED_PEAK_ZONE_COLUMNS)
            )
        except cmp5_common.InputError as e:
            _stop(e.what, _redo())
        peaks = len(table)
        if table:
            _check_peak_lexemes(table)
            candidates: _CandidateTable = {}
            for f in files:
                try:
                    zones = cmp5_common.read_zone_features(f.path)
                except cmp5_common.InputError as e:
                    _stop(e.what, _redo())
                files_read += 1
                pick_zones(table, candidates, zones, f.analysis_id)
                del zones  # 次のファイルを読む間に、前のファイルの並びを持たない
            check_zones_complete(table, candidates)
            az_false = sum(
                1
                for c in candidates.values()
                if c.zone.kind == cmp5_common.ACTIVATION_ZONE and not c.zone.area_complete
            )
            dz_false = sum(
                1 for c in candidates.values() if c.zone.kind == cmp5_common.DELETE_ZONE and not c.zone.area_complete
            )
            features = build_peak_features(table, candidates)
        else:
            features = []
        for feature in features:
            counts[feature['properties']['feature_type']] += 1
        write_merged_peak_geojson(features, os.path.join(data_dir, 'results', 'merged_peak.geojson'))
        completed = True
    finally:
        if completed:
            common.log_info(
                f'結果の要約: 読んだ per-mesh ピーク候補 GeoJSON {files_read} 件、ピーク {peaks}、'
                f'area_complete=false のゾーンしか無かったピーク activation_zone {az_false}・delete_zone {dz_false}、'
                f'merged_peak.geojson に書いたフィーチャ delete_zone {counts["delete_zone"]}・'
                f'activation_zone {counts["activation_zone"]}・peak_col_link {counts["peak_col_link"]}・'
                f'key_col {counts["key_col"]}・peak {counts["peak"]}'
            )
        else:
            common.log_info(
                f'結果の要約: 途中で止まった（読んだ per-mesh ピーク候補 GeoJSON {files_read} 件、ピーク {peaks}）。'
                f'{_stopped_state()}'
            )
    sys.exit(code)


if __name__ == '__main__':
    main()
