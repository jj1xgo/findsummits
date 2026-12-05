"""CMP1 行政区域前処理（LLD 3.1）。N03 行政区域 ZIP から、地域と市区町村の GeoJSON、
北方領土除外タイルリスト、北方領土除外メッシュリスト、版の記録を作る。"""

# trace: LLD-preprocess_boundaries

import math
import os
import re
import shlex
import sys
from collections.abc import Sequence
from dataclasses import dataclass
from typing import NoReturn

import common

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

# モジュールの状態（LLD 3.1.2。初めは空の文字列）
_n03_source = ''  # load_n03_features が入れる、メッセージの対象のファイルを示す文
_config_opt = ''  # main が start_log の後に入れる、メッセージの {config_opt}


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


def main() -> None:
    pass


if __name__ == '__main__':
    main()
