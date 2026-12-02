"""등고선 팩 분리 — dev_deploy가 나눈 컨텍스트·등고선 두 파일을 context_db가 원본 한 파일과 같게 읽는지."""

import math
import os
import sys
import tempfile
import unittest

ROOT_DIR = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, os.path.join(ROOT_DIR, "scripts"))
import constants  # noqa: E402
import context_db  # noqa: E402
import dev_deploy  # noqa: E402

FIXTURE = os.path.join(ROOT_DIR, "tests", "fixtures", "seongsu_context.db")


@unittest.skipUnless(os.path.exists(FIXTURE), "tests/fixtures/seongsu_context.db가 없다")
class TerrainPackTest(unittest.TestCase):
    def test_split_reads_like_original(self):
        with tempfile.TemporaryDirectory() as tmp:
            context_path = os.path.join(tmp, "seoul_context.db")
            terrain_path = os.path.join(tmp, constants.TERRAIN_DATABASE_NAME)
            dev_deploy._make_pack_database("seoul_context.db", FIXTURE, context_path)
            context_only = context_db.get_counts(context_path)
            dev_deploy._make_pack_database(constants.TERRAIN_DATABASE_NAME, FIXTURE, terrain_path)
            self.assertFalse(any(key.startswith(constants.TERRAIN_THEME + "/") for key in context_only["features"]))
            packed, original = context_db.get_counts(context_path), context_db.get_counts(FIXTURE)
            packed["features"].pop("qa/align_sheet"), original["features"].pop("qa/align_sample")   # 팩은 정합 샘플을 도엽 요약으로 줄인다
            self.assertEqual(packed, original)
            sheet_bounds = (-1e9, 1e9, -1e9, 1e9)
            self.assertEqual(len(context_db.load_features_in_bounds(sheet_bounds, themes=[constants.TERRAIN_THEME], database_path=context_path)),
                             len(context_db.load_features_in_bounds(sheet_bounds, themes=[constants.TERRAIN_THEME], database_path=FIXTURE)))


class ContourLinesTest(unittest.TestCase):
    """3D 결과 등고선 커브(context_geometry.get_contour_lines) — 범위 링으로 자르고 계곡선·주곡선을 나눈다. fixture 없이 돈다."""

    def test_clipped_and_split(self):
        from types import SimpleNamespace as NS
        import context_geometry
        import non_rhino_utils
        ring = [(100 * math.cos(a * math.pi / 32), 100 * math.sin(a * math.pi / 32)) for a in range(64)]   # 반경 100 m 원
        line = lambda y: {"type": "LineString", "coordinates": [(-300.0, y), (300.0, y)]}
        features = [NS(value=25.0, attrs={"구분": "계곡선"}, geometry=line(0.0), min_x=-300, max_x=300, min_y=0, max_y=0),
                    NS(value=30.0, attrs={"구분": "주곡선"}, geometry=line(50.0), min_x=-300, max_x=300, min_y=50, max_y=50),
                    NS(value=35.0, attrs={"구분": "주곡선"}, geometry=line(500.0), min_x=-300, max_x=300, min_y=500, max_y=500),   # 범위 밖
                    NS(value=None, attrs={}, geometry=line(10.0), min_x=-300, max_x=300, min_y=10, max_y=10)]   # 수치 없음
        context = NS(get_features=lambda theme, kind: features if (theme, kind) == ("terrain", "contour") else [])
        lines = context_geometry.get_contour_lines(NS(extent_ring=ring, context=context))
        self.assertEqual([(layer, z, kind) for layer, _line, z, kind in lines],
                         [("Terrain::contours::index", 25.0, "계곡선"), ("Terrain::contours::main", 30.0, "주곡선")])
        for _layer, pts, _z, _kind in lines:   # 원 밖 선은 잘렸다
            self.assertTrue(all(math.hypot(x, y) <= 100.01 for x, y in pts))
        self.assertIsNotNone(non_rhino_utils.get_convex_ring(ring))
        self.assertIn("Terrain::contours", constants.CTX_DESKTOP_ONLY_LAYERS)   # 웹판에서 뺀다(deliverables B.4)


if __name__ == "__main__":
    unittest.main()
