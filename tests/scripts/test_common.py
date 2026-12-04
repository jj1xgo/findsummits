"""scripts/common.py の単体テスト（UT 2.1 共通部品）。

期待値は LLD 2.1〜2.4 と UT 2.1 から導いた値で、common の定数や出力から写していない。
"""

# trace: UT-common-025, UT-common-026, UT-common-027, UT-common-028, UT-common-029, UT-common-042

import importlib
import sys
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(ROOT / 'scripts'))
common = importlib.import_module('common')


class CommonCase(unittest.TestCase):
    """各テストのクラスの基底。補助のメソッドはここに置く（Task 3 以降で足す）。"""


class ConstantsConvertTest(CommonCase):
    # LLD 2.4 の表 1（mesh_to_latlon）: メッシュ, 南端の緯度, 西端の経度, 北端の緯度, 東端の経度
    TABLE1 = (
        ('3036', 20.0, 136.0, 20.666666666666668, 137.0),
        ('3622', 24.0, 122.0, 24.666666666666668, 123.0),
        ('4934', 32.666666666666664, 134.0, 33.333333333333336, 135.0),
        ('5235', 34.666666666666664, 135.0, 35.333333333333336, 136.0),
        ('5339', 35.333333333333336, 139.0, 36.0, 140.0),
        ('6848', 45.333333333333336, 148.0, 46.0, 149.0),
    )

    # LLD 2.4 の表 2（latlon_to_tile）: 緯度, 経度, z, x, y
    TABLE2 = (
        (20.0, 136.0, 14, 14381, 7262),
        (20.666666666666668, 137.0, 14, 14427, 7230),
        (20.0, 136.0, 15, 28763, 14525),
        (20.666666666666668, 137.0, 15, 28854, 14460),
        (24.0, 122.0, 15, 27488, 14132),
        (24.666666666666668, 123.0, 14, 13789, 7033),
        (32.666666666666664, 134.0, 15, 28580, 13235),
        (33.333333333333336, 135.0, 14, 14336, 6581),
        (33.333333333333336, 135.0, 15, 28672, 13162),
        (34.666666666666664, 135.0, 15, 28672, 13016),
        (35.333333333333336, 139.0, 15, 29036, 12942),
        (36.0, 140.0, 15, 29127, 12867),
        (45.333333333333336, 148.0, 14, 14927, 5872),
        (46.0, 149.0, 15, 29946, 11657),
        (0.0, -180.0, 0, 0, 0),
        (0.0, 0.0, 1, 1, 1),
    )

    def test_ut_common_025(self):  # trace: UT-common-025
        self.assertEqual(common.fetch_record_path('/d'), '/d/tiles/fetch_complete.txt')

    def test_ut_common_026(self):  # trace: UT-common-026
        expected = {
            'EXIT_OK': 0,
            'EXIT_ERROR': 1,
            'EXIT_USAGE': 2,
            'EXIT_UNRESOLVED': 3,
            'EXIT_DEFECT': 4,
        }
        for name, value in expected.items():
            with self.subTest(name=name):
                self.assertEqual(getattr(common, name), value)

    def test_ut_common_027(self):  # trace: UT-common-027
        for mesh, south, west, north, east in self.TABLE1:
            with self.subTest(mesh=mesh):
                (s, w), (n, e) = common.mesh_to_latlon(mesh)
                self.assertEqual((s, w, n, e), (south, west, north, east))
                for value in (s, w, n, e):
                    self.assertIs(type(value), float)

    def test_ut_common_028(self):  # trace: UT-common-028
        for lat, lon, z, x, y in self.TABLE2:
            with self.subTest(lat=lat, lon=lon, z=z):
                self.assertEqual(common.latlon_to_tile(lat, lon, z), (x, y))

    def test_ut_common_029(self):  # trace: UT-common-029
        for mesh in ('533', '53a9'):
            with self.subTest(mesh=mesh):
                with self.assertRaises(ValueError):
                    common.mesh_to_latlon(mesh)

    def test_ut_common_042(self):  # trace: UT-common-042
        expected = (
            'data_dir',
            'log_dir',
            'max_parallel',
            'interval_ms',
            'user_agent_email',
            'prominence_primary_m',
            'activation_zone_drop_m',
            'delete_zone_max_drop_m',
            'prominence_final_m',
            'sota_geojson_version',
            'provisional_code_max_prefix',
            'unmatched_summit_threshold',
        )
        self.assertEqual(common.CONFIG_KEY_NAMES, expected)


if __name__ == '__main__':
    unittest.main()
