"""CMP1 行政区域前処理（LLD 3.1）。N03 行政区域 ZIP から、地域と市区町村の GeoJSON、
北方領土除外タイルリスト、北方領土除外メッシュリスト、版の記録を作る。"""

# trace: LLD-preprocess_boundaries

import errno
import json
import math
import os
import re
import shlex
import stat
import sys
import tempfile
import zipfile
import zlib
from collections.abc import Callable, Collection, Sequence
from dataclasses import dataclass
from typing import IO, NoReturn, TextIO

import common
import shapely
import shapely.errors
import shapely.geometry
from shapely.geometry.polygon import orient

# 定数（LLD 3.1.2。どれも内部）
_SOURCE_ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
_JAPAN_MESH_LIST_PATH = os.path.join(_SOURCE_ROOT, 'params', 'mesh_list_japan.txt')
_ZIP_NAME = re.compile(r'N03-([0-9]{8})_GML\.zip')
_NT_CODES = frozenset({'01695', '01696', '01697', '01698', '01699', '01700'})
# HLD 4.17.2 の「地域と SOTA のコード」の表の 60 行（N03 の名前, assoc, area_code）。正本は HLD の表
_REGIONS: tuple[tuple[str, str, str], ...] = (
    ('愛知県', 'JA', 'AC'),
    ('青森県', 'JA', 'AM'),
    ('秋田県', 'JA', 'AT'),
    ('千葉県', 'JA', 'CB'),
    ('福井県', 'JA', 'FI'),
    ('福島県', 'JA', 'FS'),
    ('岐阜県', 'JA', 'GF'),
    ('群馬県', 'JA', 'GM'),
    ('兵庫県', 'JA', 'HG'),
    ('広島県', 'JA', 'HS'),
    ('茨城県', 'JA', 'IB'),
    ('石川県', 'JA', 'IK'),
    ('岩手県', 'JA', 'IT'),
    ('神奈川県', 'JA', 'KN'),
    ('京都府', 'JA', 'KT'),
    ('三重県', 'JA', 'ME'),
    ('宮城県', 'JA', 'MG'),
    ('新潟県', 'JA', 'NI'),
    ('長野県', 'JA', 'NN'),
    ('奈良県', 'JA', 'NR'),
    ('大阪府', 'JA', 'OS'),
    ('岡山県', 'JA', 'OY'),
    ('滋賀県', 'JA', 'SI'),
    ('島根県', 'JA', 'SN'),
    ('静岡県', 'JA', 'SO'),
    ('埼玉県', 'JA', 'ST'),
    ('栃木県', 'JA', 'TG'),
    ('東京都', 'JA', 'TK'),
    ('鳥取県', 'JA', 'TT'),
    ('富山県', 'JA', 'TY'),
    ('和歌山県', 'JA', 'WK'),
    ('山口県', 'JA', 'YG'),
    ('山形県', 'JA', 'YM'),
    ('山梨県', 'JA', 'YN'),
    ('愛媛県', 'JA5', 'EH'),
    ('香川県', 'JA5', 'KA'),
    ('高知県', 'JA5', 'KC'),
    ('徳島県', 'JA5', 'TS'),
    ('福岡県', 'JA6', 'FO'),
    ('鹿児島県', 'JA6', 'KG'),
    ('熊本県', 'JA6', 'KM'),
    ('宮崎県', 'JA6', 'MZ'),
    ('長崎県', 'JA6', 'NS'),
    ('沖縄県', 'JA6', 'ON'),
    ('大分県', 'JA6', 'OT'),
    ('佐賀県', 'JA6', 'SG'),
    ('日高振興局', 'JA8', 'HD'),
    ('檜山振興局', 'JA8', 'HY'),
    ('胆振総合振興局', 'JA8', 'IR'),
    ('石狩振興局', 'JA8', 'IS'),
    ('上川総合振興局', 'JA8', 'KK'),
    ('釧路総合振興局', 'JA8', 'KR'),
    ('根室振興局', 'JA8', 'NM'),
    ('オホーツク総合振興局', 'JA8', 'OH'),
    ('渡島総合振興局', 'JA8', 'OM'),
    ('留萌振興局', 'JA8', 'RM'),
    ('後志総合振興局', 'JA8', 'SB'),
    ('空知総合振興局', 'JA8', 'SC'),
    ('宗谷総合振興局', 'JA8', 'SY'),
    ('十勝総合振興局', 'JA8', 'TC'),
)
_OUTPUT_NAMES = ('regions.geojson', 'municipalities.geojson', 'nt_excluded_tiles.txt', 'nt_excluded_meshes.txt')
_VERSION_NAME = 'n03_version.txt'
_TILE_ZOOM = 15
_LIST_LIMIT = 10

_HELP_CMD = 'venv/bin/python3 scripts/preprocess_boundaries.py --help'

_HELP_TEXT = (
    '使い方: venv/bin/python3 scripts/preprocess_boundaries.py [--config <パス>] [--rebuild]\n'
    '       venv/bin/python3 scripts/preprocess_boundaries.py --help\n'
    '\n'
    'N03 行政区域 ZIP から、地域と市区町村の GeoJSON、北方領土除外タイルリスト、北方領土除外メッシュリストを作る。'
    '出力と版の記録がそろっていれば作り直さない。\n'
    '\n'
    '  --config <パス>  設定ファイル（省くとソースツリーの params/config.ini）\n'
    '  --rebuild        出力と版の記録がそろっていても作り直す\n'
    '  --help           この使い方を出して終わる\n'
)

# モジュールの状態（LLD 3.1.2。初めは空の文字列）
_n03_source = ''  # load_n03_features が入れる、メッセージの対象のファイルを示す文
_config_opt = ''  # main が start_log の後に入れる、メッセージの {config_opt}


@dataclass(frozen=True)
class N03Feature:
    """N03 の 1 フィーチャ（LLD 3.1.2）。属性は JSON の値のまま持ち、検査は validate_n03 が行う。"""

    index: int  # features の配列の中の位置（1 から）
    n03_001: object
    n03_002: object
    n03_004: object
    n03_005: object
    n03_007: object
    geom_type: object
    polygons: tuple  # 空でないポリゴンだけ


@dataclass(frozen=True)
class _Args:
    config: str | None
    rebuild: bool


def _usage_error(what: str, action: str) -> NoReturn:
    common.log_error(what, action)
    sys.exit(common.EXIT_USAGE)


def _parse_args(argv: Sequence[str]) -> _Args:
    """引数を左から 1 つずつ読む（LLD 3.1.3 の _parse_args、LLD 1.2 の利用者向けのコマンドの引数の受け方）。"""
    config: str | None = None
    rebuild = False
    seen: set[str] = set()
    i = 0
    while i < len(argv):
        arg = argv[i]
        i += 1
        name, eq, value = arg.partition('=')
        if name == '--help' and not eq:
            sys.stdout.write(_HELP_TEXT)
            sys.stdout.flush()
            sys.exit(common.EXIT_OK)
        if name == '--config':
            if name in seen:
                _usage_error(f'{name} を 2 回渡した', f'{name} は 1 回だけ渡す')
            seen.add(name)
            if eq:
                config = value
            elif i < len(argv):
                config = argv[i]
                i += 1
            else:
                _usage_error(f'{name} の値が無い', f'{name} の後に値を書く（{_HELP_CMD} で使い方を出す）')
        elif name == '--rebuild' and not eq:
            if name in seen:
                _usage_error(f'{name} を 2 回渡した', f'{name} は 1 回だけ渡す')
            seen.add(name)
            rebuild = True
        else:
            _usage_error(
                f'preprocess_boundaries の知らない引数: {shlex.quote(arg)}',
                f'使える引数は --config・--rebuild・--help（{_HELP_CMD} で使い方を出す）',
            )
    if config == '':
        _usage_error(f'--config の値が違う: {shlex.quote(config)}', '--config には空でないパスを渡す')
    return _Args(config=config, rebuild=rebuild)


def tile_to_latlon(x: float, y: float, z: int) -> tuple[float, float]:
    """XYZ タイル番号（小数を含む）の北西端を（緯度, 経度）にする（LLD 2.4 の計算の決まり）。引数は検査しない。"""
    n = float(2**z)
    lon = ((x / n) * 360) - 180
    lat = (math.atan(math.sinh(math.pi * (1 - (2 * y) / n))) * 180) / math.pi
    return lat, lon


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


def _read_version(path: str) -> str | None:
    """版の記録を読み、8 桁の数字（ASCII）を返す。無い・読めない・書式が違うときは None（LLD 3.1.3）。"""
    try:
        with _open_input(path, 'rb') as f:
            data = f.read()
    except OSError:
        return None
    m = re.fullmatch(rb'([0-9]{8})\n?', data)
    return m.group(1).decode('ascii') if m else None


def _zip_error_unreadable(path: str, reason: str) -> NoReturn:
    """BZ2。"""
    common.log_error(
        f'N03 行政区域 ZIP か、ZIP を探す場所を読めない: {path}: {reason}',
        f'{path} の読み取りの権限を確かめてから、もう一度起動する',
    )
    sys.exit(common.EXIT_ERROR)


def find_n03_zip(ref_dir: str) -> tuple[str, str]:
    """ref_dir から、版（YYYYMMDD）が最大の N03 行政区域 ZIP を選び、（パス, YYYYMMDD）を返す（LLD 3.1.3）。

    ref_dir は呼ぶ側が渡したまま使い、正規化しない（探す場所と読む場所を同じにするため）。
    """
    try:
        names = os.listdir(ref_dir)
    except (FileNotFoundError, NotADirectoryError):
        names = []
    except OSError as e:
        _zip_error_unreadable(ref_dir, e.strerror or str(e))
    candidates: list[tuple[str, str]] = []
    for name in names:
        m = _ZIP_NAME.fullmatch(name)
        if not m:
            continue
        try:
            st = os.stat(os.path.join(ref_dir, name))
        except (FileNotFoundError, NotADirectoryError):
            continue
        except OSError:
            candidates.append((m.group(1), name))  # 「ある」とし、getsize の BZ2 で理由を出す
            continue
        if stat.S_ISREG(st.st_mode):
            candidates.append((m.group(1), name))
    if not candidates:
        common.log_error(
            f'N03 行政区域 ZIP が無い: {ref_dir}/N03-YYYYMMDD_GML.zip（YYYYMMDD は半角の数字 8 桁）',
            '国土数値情報の行政区域データ（全国）の ZIP を入手し、名前を変えずに'
            f' {ref_dir} の直下に置いてから、もう一度起動する',
        )
        sys.exit(common.EXIT_ERROR)
    date, name = max(candidates)
    path = os.path.join(ref_dir, name)
    try:
        size = os.path.getsize(path)
    except OSError as e:
        _zip_error_unreadable(path, e.strerror or str(e))
    common.log_info(f'N03 行政区域 ZIP: {path}（版 {date}、{size} バイト）')
    return path, date


def needs_rebuild(boundaries_dir: str, rebuild: bool, zip_date: str) -> bool:
    """出力を作り直すかを決める（LLD 3.1.3）。判定の理由は BL2 で出し、新しい版の ZIP があれば BW1 を出す。"""
    if rebuild:
        common.log_info('作り直す: --rebuild を付けた')
        return True
    for name in _OUTPUT_NAMES:
        path = os.path.join(boundaries_dir, name)
        try:
            st = os.stat(path)
        except (FileNotFoundError, NotADirectoryError):
            common.log_info(f'作り直す: {path} が無い')
            return True
        except OSError:
            continue  # 「ある」として進む（LLD 2.3 の 7）
        if not stat.S_ISREG(st.st_mode):
            common.log_info(f'作り直す: {path} が無い')
            return True
    version_path = os.path.join(boundaries_dir, _VERSION_NAME)
    recorded = _read_version(version_path)
    if recorded is None:
        common.log_info(f'作り直す: 版の記録が読めないか、8 桁の数字の 1 行でない: {version_path}')
        return True
    common.log_info(f'作り直さない: 出力と版の記録がそろっている（版 {recorded}）')
    if zip_date > recorded:
        common.log_warning(
            f'記録した版より新しい N03 行政区域 ZIP がある: 記録した版 {recorded}、置いてある最新の版 {zip_date}',
            f'新しい版を使うなら venv/bin/python3 scripts/preprocess_boundaries.py{_config_opt} --rebuild を起動する'
            '（作り直すと取得完了の記録が消えるので、タイル取得からやり直す）',
        )
    return False


def _reason(e: BaseException) -> str:
    """メッセージの {reason}（LLD 3.1.3 の前置き）。"""
    if isinstance(e, RecursionError):
        return '入れ子が深すぎる'
    if isinstance(e, UnicodeDecodeError):
        return 'UTF-8 として読めない'
    if isinstance(e, OSError):
        return e.strerror or str(e)
    first = str(e).split('\n')[0]
    return first or type(e).__name__


def _rerun() -> str:
    return (
        'タイル取得とパイプライン制御を起動する前に'
        f' venv/bin/python3 scripts/preprocess_boundaries.py{_config_opt} --rebuild を起動し、正常に終える'
    )


def _stop(what: str, action: str) -> NoReturn:
    common.log_error(what, action)
    sys.exit(common.EXIT_ERROR)


def _stop_unreadable_zip(zip_path: str, reason: str) -> NoReturn:
    """BV1。"""
    _stop(
        f'N03 行政区域 ZIP を読めない: {zip_path}: {reason}',
        f'ZIP を国土数値情報から入手し直して置き換える。{_rerun()}',
    )


def _stop_unreadable_geojson(reason: str) -> NoReturn:
    """BV3。"""
    _stop(
        f'N03 の GeoJSON を読めない: {_n03_source}: {reason}',
        f'ZIP を国土数値情報から入手し直して置き換える。{_rerun()}',
    )


def _stop_cannot_extract(path: str, reason: str) -> NoReturn:
    """BF1。"""
    _stop(
        f'N03 の GeoJSON を作業用のディレクトリに展開できない: {path}: {reason}',
        f'ディスクの空きと一時ディレクトリ（環境変数 TMPDIR）の権限を確かめる。{_rerun()}',
    )


_ZIP_ERRORS = (zipfile.BadZipFile, zlib.error, EOFError, NotImplementedError)


def _reject_constant(name: str) -> NoReturn:
    """json.load の parse_constant。NaN・Infinity・-Infinity を受け付けない。"""
    raise ValueError(f'{name} は JSON の数でない')


def _read_geojson(zip_path: str, member: str):
    """ZIP の最上位の member だけを作業用のディレクトリに展開して JSON として読み、読んだ値を返す。"""
    try:
        with _open_input(zip_path, 'rb') as zfile, zipfile.ZipFile(zfile) as zf:
            if member not in zf.namelist():
                _stop(
                    f'N03 行政区域 ZIP の最上位に {member} が無い: {zip_path}',
                    f'ZIP を国土数値情報から入手し直して置き換える。{_rerun()}',
                )
            try:
                work_dir = tempfile.TemporaryDirectory(prefix='findsummits-n03-')
            except OSError as e:
                _stop_cannot_extract(tempfile.gettempdir(), _reason(e))
            with work_dir as work:
                try:
                    extracted = zf.extract(member, work)
                except OSError as e:
                    _stop_cannot_extract(work, _reason(e))
                try:
                    with _open_input(extracted, 'r', encoding='utf-8') as f:
                        return json.load(f, parse_constant=_reject_constant)
                except (OSError, ValueError, RecursionError) as e:  # UnicodeDecodeError・JSONDecodeError は ValueError
                    _stop_unreadable_geojson(_reason(e))
    except (OSError, *_ZIP_ERRORS) as e:
        _stop_unreadable_zip(zip_path, _reason(e))


def load_n03_features(zip_path: str, zip_date: str) -> list[N03Feature]:
    """ZIP の最上位の N03-<zip_date>.geojson を読み、フィーチャの並びにする（LLD 3.1.3）。"""
    global _n03_source
    member = f'N03-{zip_date}.geojson'
    _n03_source = f'{zip_path} の {member}'
    data = _read_geojson(zip_path, member)
    if not isinstance(data, dict) or data.get('type') != 'FeatureCollection':
        _stop_unreadable_geojson('FeatureCollection でない')
    features = data['features'] if 'features' in data else None
    del data
    if not isinstance(features, list):
        _stop_unreadable_geojson('features が配列でない')
    result: list[N03Feature] = []
    for pos in range(len(features)):
        index = pos + 1
        raw = features[pos]
        features[pos] = None
        if not isinstance(raw, dict):
            _stop_unreadable_geojson(f'{index} 番目のフィーチャがオブジェクトでない')
        props = raw.get('properties')
        if not isinstance(props, dict):
            props = {}
        geometry = raw.get('geometry')
        geom_type = geometry.get('type') if isinstance(geometry, dict) else None
        polygons: tuple = ()
        if geom_type == 'Polygon' or geom_type == 'MultiPolygon':
            try:
                shape = shapely.geometry.shape(geometry)
            except (ValueError, TypeError, IndexError, KeyError, AttributeError, shapely.errors.GEOSException) as e:
                _stop_unreadable_geojson(f'{index} 番目のフィーチャの幾何の座標を読めない: {_reason(e)}')
            parts = [shape] if geom_type == 'Polygon' else list(shape.geoms)
            polygons = tuple(p for p in parts if not p.is_empty)
        result.append(
            N03Feature(
                index=index,
                n03_001=props.get('N03_001'),
                n03_002=props.get('N03_002'),
                n03_004=props.get('N03_004'),
                n03_005=props.get('N03_005'),
                n03_007=props.get('N03_007'),
                geom_type=geom_type,
                polygons=polygons,
            )
        )
    return result


_HOKKAIDO = '北海道'
_REGION_INDEX_HOKKAIDO = {row[0]: i for i, row in enumerate(_REGIONS) if row[1] == 'JA8'}
_REGION_INDEX_OTHER = {row[0]: i for i, row in enumerate(_REGIONS) if row[1] != 'JA8'}


def _region_of(feature: N03Feature) -> int | None:
    """フィーチャが入る地域の _REGIONS の添字。表に無い名前なら None（LLD 3.1.3 の validate_n03 の 2）。

    北海道は n03_002 を振興局の名前で引き、ほかは n03_001 を都府県の名前で引く。
    """
    if feature.n03_001 == _HOKKAIDO:
        name, table = feature.n03_002, _REGION_INDEX_HOKKAIDO
    else:
        name, table = feature.n03_001, _REGION_INDEX_OTHER
    return table.get(name) if isinstance(name, str) else None


def _limited(items: Sequence[str]) -> str:
    """BV5・BV6 の並べ方。先頭から _LIST_LIMIT 件までを `・` でつなぎ、超えれば ` ほか {k} 件` を付ける。"""
    text = '・'.join(items[:_LIST_LIMIT])
    if len(items) > _LIST_LIMIT:
        text += f' ほか {len(items) - _LIST_LIMIT} 件'
    return text


def validate_n03(features: Sequence[N03Feature]) -> None:
    """読んだ N03 を検証し、最初に当たった誤りのメッセージで止まる（LLD 3.1.3）。BV4〜BV8 の順。"""
    check_zip = f'N03 行政区域 ZIP が正しいかを確かめる（入手し直して置き換える）。{_rerun()}'
    # 1. 属性と幾何の欠け（BV4）
    for f in features:
        detail = None
        for key, value in (('N03_001', f.n03_001), ('N03_004', f.n03_004), ('N03_007', f.n03_007)):
            if not isinstance(value, str) or value == '':
                detail = f'{key} が空でない文字列でない'
                break
        if detail is None:
            for key, value in (('N03_002', f.n03_002), ('N03_005', f.n03_005)):
                if value is not None and not isinstance(value, str):
                    detail = f'{key} が文字列でも null でもない'
                    break
        if detail is None:
            if f.geom_type is None:
                detail = '幾何が無い'
            elif f.geom_type not in ('Polygon', 'MultiPolygon'):
                detail = f'幾何の種類が {json.dumps(f.geom_type, ensure_ascii=False)}'
        if detail is not None:
            _stop(
                'N03 の GeoJSON に属性か幾何の欠けたフィーチャがある: '
                f'{_n03_source} の {f.index} 番目のフィーチャ（{detail}）',
                check_zip,
            )
    table_hint = (
        'N03 行政区域 ZIP が正しいかを確かめる。正しければ、都道府県か振興局の再編か改称なので、'
        f'preprocess_boundaries の地域の対応表を直す（開発者に知らせる）。{_rerun()}'
    )
    # 2. 表に無い名前（BV5）
    unknown: set[str] = set()
    for f in features:
        if _region_of(f) is None:
            if f.n03_001 == _HOKKAIDO:
                unknown.add(f'{_HOKKAIDO}/{"null" if f.n03_002 is None else f.n03_002}')
            else:
                unknown.add(f.n03_001)
    if unknown:
        _stop(
            f'N03 の都道府県名か振興局名が地域の対応表に無い: {_limited(sorted(unknown))}（{_n03_source}）',
            table_hint,
        )
    # 3. 同じコードでの食い違い（BV6）
    seen: dict[str, set[tuple]] = {}
    for f in features:
        seen.setdefault(f.n03_007, set()).add((f.n03_001, f.n03_004, f.n03_005))
    clashing = sorted(code for code, combos in seen.items() if len(combos) > 1)
    if clashing:
        _stop(
            f'同じ行政区域コードで都道府県名か市区町村名が食い違う: {_limited(clashing)}（{_n03_source}）',
            check_zip,
        )
    # 4. ポリゴンの無い地域（BV7）
    counts = [0] * len(_REGIONS)
    for f in features:
        counts[_region_of(f)] += len(f.polygons)
    empty = [_REGIONS[i][0] for i, n in enumerate(counts) if n == 0]
    if empty:
        _stop(f'ポリゴンが 1 つも無い地域がある: {"・".join(empty)}（{_n03_source}）', table_hint)
    # 5. 北方領土 6 村の欠け（BV8）
    nt_counts = dict.fromkeys(_NT_CODES, 0)
    for f in features:
        if f.n03_007 in nt_counts:
            nt_counts[f.n03_007] += len(f.polygons)
    missing = sorted(code for code, n in nt_counts.items() if n == 0)
    if missing:
        _stop(
            f'北方領土 6 村のポリゴンが N03 に無い: {"・".join(missing)}（{_n03_source}）',
            'N03 行政区域 ZIP が正しいかを確かめる。正しければ、行政区域コードの変更なので、'
            f'preprocess_boundaries の北方領土 6 村のコードを直す（開発者に知らせる）。{_rerun()}',
        )


def _stop_geometry(step: str, reason: str) -> NoReturn:
    """BF2。"""
    _stop(
        f'ポリゴンの計算ができない: {step}: {reason}（{_n03_source}）',
        f'このメッセージを写して開発者に知らせる（N03 のポリゴンが不正な形かもしれない）。{_rerun()}',
    )


def _by_wkb(polygons) -> list:
    """ポリゴンを WKB（リトルエンディアン）のバイト列の昇順に並べる（結果を入力の並びによらなくするため）。"""
    return sorted(polygons, key=lambda p: shapely.to_wkb(p, byte_order=1))


def build_regions(features: Sequence[N03Feature]) -> list[dict]:
    """市区町村のポリゴンを地域ごとに合わせ（dissolve）、地域のフィーチャを作る（LLD 3.1.3）。"""
    per_region: list[list] = [[] for _ in _REGIONS]
    for f in features:
        per_region[_region_of(f)].extend(f.polygons)
    result = []
    for (name, assoc, area_code), polygons in zip(_REGIONS, per_region, strict=True):
        step = f'地域 {name} を合わせる（dissolve）'
        try:
            merged = shapely.union_all(_by_wkb(polygons))
        except shapely.errors.GEOSException as e:
            _stop_geometry(step, _reason(e))
        if merged.is_empty or merged.geom_type not in ('Polygon', 'MultiPolygon'):
            _stop_geometry(step, f'合わせた結果が面でない: {merged.geom_type}')
        if merged.geom_type == 'Polygon':
            geometry = orient(merged, sign=1.0)
        else:
            geometry = shapely.geometry.MultiPolygon([orient(p, sign=1.0) for p in merged.geoms])
        result.append(
            {
                'type': 'Feature',
                'properties': {'assoc': assoc, 'area_code': area_code, 'region_name': name},
                'geometry': shapely.geometry.mapping(geometry),
            }
        )
    result.sort(key=lambda feature: (feature['properties']['assoc'], feature['properties']['area_code']))
    return result


def build_municipalities(features: Sequence[N03Feature]) -> list[dict]:
    """市区町村のフィーチャを作る。同じ行政区域コードのポリゴンは 1 つの MultiPolygon にまとめるだけで、合わせない。"""
    by_code: dict[str, list[N03Feature]] = {}
    for f in features:
        by_code.setdefault(f.n03_007, []).append(f)
    result = []
    for code in sorted(by_code):
        group = by_code[code]
        polygons = [p for f in group for p in f.polygons]
        if not polygons:
            continue
        first = group[0]
        municipality = first.n03_004 + (first.n03_005 or '')
        result.append(
            {
                'type': 'Feature',
                'properties': {'prefecture': first.n03_001, 'municipality': municipality, 'code': code},
                'geometry': shapely.geometry.mapping(shapely.geometry.MultiPolygon(_by_wkb(polygons))),
            }
        )
    return result


def split_nt_polygons(features: Sequence[N03Feature]) -> tuple[list, list]:
    """北方領土 6 村のポリゴンと、それ以外のポリゴンに分ける（フィーチャの順、フィーチャの中の順）。"""
    nt: list = []
    other: list = []
    for f in features:
        (nt if f.n03_007 in _NT_CODES else other).extend(f.polygons)
    return nt, other


def _intersects(a, b) -> bool:
    """「交差する」の判定（LLD 3.1.3 の前置き）。内部どうしが交わる（接するだけは含まない）。"""
    return bool(shapely.relate_pattern(a, b, 'T********'))


def list_excluded_tiles(nt_polygons: Sequence) -> list[tuple[int, int]]:
    """北方領土のポリゴンと交差するズーム 15 のタイル（x, y）を昇順に返す（LLD 3.1.3）。"""
    tiles: set[tuple[int, int]] = set()
    try:
        for polygon in nt_polygons:
            shapely.prepare(polygon)
            w, s, e, n = polygon.bounds
            x0, y0 = common.latlon_to_tile(n, w, _TILE_ZOOM)
            x1, y1 = common.latlon_to_tile(s, e, _TILE_ZOOM)
            # 丸めの違いで端を取り逃がさないよう、両側に 1 つずつ広げる
            for x in range(x0 - 1, x1 + 2):
                for y in range(y0 - 1, y1 + 2):
                    n_t, w_t = tile_to_latlon(x, y, _TILE_ZOOM)
                    s_t, e_t = tile_to_latlon(x + 1, y + 1, _TILE_ZOOM)
                    if _intersects(polygon, shapely.box(w_t, s_t, e_t, n_t)):
                        tiles.add((x, y))
    except shapely.errors.GEOSException as e:
        _stop_geometry('除外タイルを求める', _reason(e))
    return sorted(tiles)


def list_excluded_meshes(japan_codes: Collection[str], nt_polygons: Sequence, other_polygons: Sequence) -> list[str]:
    """北方領土のポリゴンと交差し、ほかの陸地とは交差しない日本全土の 1 次メッシュを昇順に返す（LLD 3.1.3）。"""
    excluded: list[str] = []
    try:
        tree = shapely.STRtree(other_polygons)
        for code in sorted(japan_codes):
            (s, w), (n, e) = common.mesh_to_latlon(code)
            rect = shapely.box(w, s, e, n)
            if not any(_intersects(p, rect) for p in nt_polygons):
                continue
            # STRtree は外接矩形や境界での接触でも候補を返すので、候補ごとに確かめ直す
            if any(_intersects(other_polygons[i], rect) for i in tree.query(rect, predicate='intersects')):
                continue
            excluded.append(code)
    except shapely.errors.GEOSException as e:
        _stop_geometry('除外メッシュを求める', _reason(e))
    return excluded


def _write_text(path: str, fill: Callable[[TextIO], None]) -> None:
    """一時ファイルを書く（LLD 2.3 の一時ファイルの決まり）。開いて中身を捨て、書き、flush・fsync して閉じる。"""
    with open(path, 'w', encoding='utf-8', newline='\n') as f:
        fill(f)
        f.flush()
        os.fsync(f.fileno())


def _remove_quietly(path: str) -> None:
    try:
        os.remove(path)
    except OSError:
        pass


def write_temp_outputs(
    regions: Sequence[dict],
    municipalities: Sequence[dict],
    tiles: Sequence[tuple[int, int]],
    meshes: Sequence[str],
    boundaries_dir: str,
) -> list[str]:
    """4 つの出力を一時ファイル（<名前>.tmp）に書き、_OUTPUT_NAMES の順のパスを返す（LLD 3.1.3）。置き換えはしない。"""

    def stop(path: str, e: OSError) -> NoReturn:
        _stop(
            f'出力を一時ファイルに書けない: {path}: {_reason(e)}',
            f'ディスクの空きと {boundaries_dir} の権限を確かめる（前の出力は残っている）。{_rerun()}',
        )

    try:
        os.makedirs(boundaries_dir, exist_ok=True)
    except OSError as e:
        stop(boundaries_dir, e)

    def geojson(features: Sequence[dict]) -> Callable[[TextIO], None]:
        def fill(f: TextIO) -> None:
            json.dump(
                {'type': 'FeatureCollection', 'features': list(features)},
                f,
                ensure_ascii=False,
                separators=(',', ':'),
                allow_nan=False,
            )
            f.write('\n')

        return fill

    def lines(rows: Sequence[str]) -> Callable[[TextIO], None]:
        def fill(f: TextIO) -> None:
            f.writelines(rows)

        return fill

    fills = [
        geojson(regions),
        geojson(municipalities),
        lines([f'{x} {y}\n' for x, y in tiles]),
        lines([f'{code}\n' for code in meshes]),
    ]
    paths = [os.path.join(boundaries_dir, name + '.tmp') for name in _OUTPUT_NAMES]
    for i, (path, fill) in enumerate(zip(paths, fills, strict=True)):
        try:
            _write_text(path, fill)
        except OSError as e:
            for written in paths[: i + 1]:  # 先に書き終えたものと、書けなかったもの
                _remove_quietly(written)
            stop(path, e)
    return paths


def replace_outputs(temp_paths: Sequence[str], data_dir: str, zip_date: str) -> None:
    """版の記録と取得完了の記録を消してから、一時ファイルを出力に置き換え、最後に版の記録を置く（LLD 3.1.3）。"""

    def stop(path: str, e: OSError) -> NoReturn:
        _stop(
            f'出力を置き換えられない: {path}: {_reason(e)}',
            f'{path} とそのディレクトリの権限を確かめる（版の記録を消した後なら、次の起動で作り直す）。{_rerun()}',
        )

    boundaries_dir = os.path.join(data_dir, 'boundaries')
    version_path = os.path.join(boundaries_dir, _VERSION_NAME)
    for target in (version_path, common.fetch_record_path(data_dir)):
        try:
            os.remove(target)
        except FileNotFoundError:
            pass
        except OSError as e:
            stop(target, e)
    for temp, name in zip(temp_paths, _OUTPUT_NAMES, strict=True):
        dest = os.path.join(boundaries_dir, name)
        try:
            os.replace(temp, dest)
        except OSError as e:
            stop(dest, e)
    version_tmp = version_path + '.tmp'
    try:
        _write_text(version_tmp, lambda f: f.write(f'{zip_date}\n'))
    except OSError as e:
        _remove_quietly(version_tmp)
        stop(version_tmp, e)
    try:
        os.replace(version_tmp, version_path)
    except OSError as e:
        stop(version_path, e)


_COUNT_NAMES = ('地域', '市区町村', '除外タイル', '除外メッシュ')


def _summary(completed: bool, outcome: str | None, zip_date: str | None, recorded: str | None,
             counts: dict[str, int], replacing: bool) -> str:
    """結果の要約（BL3〜BL5）。"""
    if completed and outcome == 'rebuilt':
        shown = '、'.join(f'{name} {counts[name]}' for name in _COUNT_NAMES)
        return f'結果の要約: 作り直した（版 {zip_date}）。{shown}'
    if completed:
        return f'結果の要約: 作り直さなかった。採用した ZIP の版 {zip_date}、版の記録 {recorded}'
    done = '、'.join(f'{name} {counts[name]}' for name in _COUNT_NAMES if name in counts) or 'なし'
    text = f'結果の要約: 途中で止まった。終えた分: {done}'
    if replacing:
        text += '。出力の置き換えに入った後に止まった（版の記録が消えていれば、次の起動で作り直す）'
    return text


def main() -> None:
    global _config_opt
    start = common.StartTime.now()
    args = _parse_args(sys.argv[1:])
    config_path = common.DEFAULT_CONFIG_PATH if args.config is None else args.config
    config = common.load_config(config_path, ('data_dir', 'log_dir'), ('data_dir',))
    data_dir = config.values['data_dir'].value
    log_dir = config.values['log_dir'].value
    boundaries_dir = os.path.join(data_dir, 'boundaries')
    common.acquire_lock(data_dir)
    common.start_log(log_dir, config, 'preprocess_boundaries', sys.argv[1:], start)
    _config_opt = f' --config {shlex.quote(config.path)}' if args.config is not None else ''
    completed = False
    code = common.EXIT_OK
    counts: dict[str, int] = {}
    replacing = False
    outcome: str | None = None
    zip_date: str | None = None
    recorded: str | None = None
    try:
        zip_path, zip_date = find_n03_zip(os.path.join(data_dir, 'ref'))
        if not needs_rebuild(boundaries_dir, args.rebuild, zip_date):
            recorded = _read_version(os.path.join(boundaries_dir, _VERSION_NAME))
            outcome = 'skipped'
            completed = True
        else:
            japan = common.read_mesh_list_file(_JAPAN_MESH_LIST_PATH, None)
            features = load_n03_features(zip_path, zip_date)
            validate_n03(features)
            regions = build_regions(features)
            counts['地域'] = len(regions)
            municipalities = build_municipalities(features)
            counts['市区町村'] = len(municipalities)
            nt, other = split_nt_polygons(features)
            tiles = list_excluded_tiles(nt)
            counts['除外タイル'] = len(tiles)
            meshes = list_excluded_meshes(japan, nt, other)
            counts['除外メッシュ'] = len(meshes)
            temp_paths = write_temp_outputs(regions, municipalities, tiles, meshes, boundaries_dir)
            replacing = True
            replace_outputs(temp_paths, data_dir, zip_date)
            outcome = 'rebuilt'
            completed = True
    finally:
        common.log_info(_summary(completed, outcome, zip_date, recorded, counts, replacing))
    sys.exit(code)


if __name__ == '__main__':
    main()
