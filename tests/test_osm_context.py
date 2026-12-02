"""osm_context — 네트워크 없이: 투영 전환 왕복, PNG(terrarium) 디코더, 관계 링 잇기, 태그 → 높이·종류, Overpass 응답 → ContextData,
일본(지리원 표고 화소, PLATEAU 팩 읽기·중복 거르기, OSM 메우기, 일본 판정)."""

import json
import math
import os
import sqlite3
import struct
import sys
import tempfile
import unittest
import urllib.parse
import zlib

sys.path.insert(0, os.path.join(os.path.dirname(os.path.abspath(__file__)), "..", "scripts"))
import constants  # noqa: E402
import non_rhino_utils  # noqa: E402
import osm_context  # noqa: E402
import remote_config  # noqa: E402


def _png(width, height, rows, filter_type=1):
    """8비트 RGB PNG bytes. rows = [[(r, g, b), ...], ...]. filter_type 1(Sub)로 인코딩해 디코더의 필터 복원까지 본다."""
    raw = b""
    for row in rows:
        line = bytes(v for pixel in row for v in pixel)
        if filter_type == 1:
            line = bytes((line[i] - (line[i - 3] if i >= 3 else 0)) & 255 for i in range(len(line)))
        raw += bytes([filter_type]) + line
    def chunk(kind, data):
        return struct.pack(">I", len(data)) + kind + data + struct.pack(">I", zlib.crc32(kind + data) & 0xffffffff)
    return (b"\x89PNG\r\n\x1a\n" + chunk(b"IHDR", struct.pack(">IIBBBBB", width, height, 8, 2, 0, 0, 0))
            + chunk(b"IDAT", zlib.compress(raw)) + chunk(b"IEND", b""))


class TerrainWebpTest(unittest.TestCase):
    """Mapterhorn 정밀 지형(2026-11-14) — 무손실 WebP 해독(기준 = Pillow·dwebp 화소), 줌 고르기, 404 부모 타일, 실패하면 Terrain Tiles."""

    UNIFORM_TILE = bytes.fromhex("524946462e000000574542505650384c220000002fffc17f0007d0d80616b2ff018140b2bff70c45f43fe33ffff9cf7ffef39ffffc1f")   # z17 512 px 한 색 433.5625 m(루체른 호수)
    PALETTE = bytes.fromhex("5249464634000000574542505650384c270000002f2400010017202049913580028124f4d1469bffd0640341b6cd612633bd619f20a2ff8161d87e00")   # 37×5 세 색 — 팔레트·화소 묶기

    def tearDown(self):
        non_rhino_utils.set_projection()
        osm_context._TERRAIN_TILES.clear()

    @staticmethod
    def elevation(p):
        return ((p >> 16) & 255) * 256 + ((p >> 8) & 255) + (p & 255) / 256 - 32768

    def test_decode_terrain_crop(self):
        # 실제 알프스 타일(15/17154/11530) 97×79 조각 — cwebp -lossless -z 9: 예측·색 변환·색 캐시·역참조. md5 = Pillow 해독 RGB
        import hashlib
        with open(os.path.join(os.path.dirname(os.path.abspath(__file__)), "fixtures", "mapterhorn_crop.webp"), "rb") as f:
            width, height, px = osm_context.decode_webp(f.read())
        self.assertEqual((width, height), (97, 79))
        rgb = bytes(c for p in px for c in ((p >> 16) & 255, (p >> 8) & 255, p & 255))
        self.assertEqual(hashlib.md5(rgb).hexdigest(), "d0823109c1acf7669d2d03d42ba17555")
        self.assertEqual((self.elevation(px[0]), self.elevation(px[40 * 97 + 50]), self.elevation(px[-1])), (616.0, 592.5625, 569.9375))

    def test_decode_palette_and_uniform(self):
        width, height, px = osm_context.decode_webp(self.PALETTE)
        colors = [(128, 0, 0), (128, 1, 128), (128, 3, 64)]
        self.assertEqual([((p >> 16) & 255, (p >> 8) & 255, p & 255) for p in px], [colors[(x * 7 + y * 3) % 3] for y in range(5) for x in range(37)])
        width, height, px = osm_context.decode_webp(self.UNIFORM_TILE)
        self.assertEqual((width, height, len(px), set(map(self.elevation, px))), (512, 512, 512 * 512, {433.5625}))

    def test_decode_rejects_lossy(self):
        with self.assertRaises(ValueError):   # 손실 WebP(VP8)는 화소 값이 바뀌어 표고가 틀린다
            osm_context.decode_webp(b"RIFF\x0c\x00\x00\x00WEBPVP8 \x00\x00\x00\x00")

    def test_grid(self):
        cases = [((11.40, 47.27), 270.0, 14, 3.2),    # 인스브루크 500 m 사각형 — 하한 3 m, 한 단계 거친 줌 화소 3.2 m(TERRAIN_SPOT_SLACK 안)
                 ((11.40, 47.27), 1020.0, 13, 6.5),   # 2 km 사각형 — 표고점 상한으로 간격이 넓어진다
                 ((11.40, 47.27), 2020.0, 12, 13.0),  # 4 km 사각형
                 ((7.00, 61.20), 270.0, 14, 3.0),     # 노르웨이 — 고위도는 같은 줌 화소가 작다
                 ((-78.5, -0.2), 270.0, 15, 3.0)]     # 키토(적도)
        for (lng, lat), half, zoom, spacing in cases:
            non_rhino_utils.set_projection(lng, lat)
            grid = osm_context.get_mapterhorn_grid((-half, -half, half, half))
            self.assertEqual((grid[0], grid[2]), (zoom, spacing), (lng, lat, half))
            self.assertLessEqual((2 * half) ** 2 / grid[2] ** 2, constants.TERRAIN_MAX_SPOTS * 1.01)

    def test_spots_parent_tile_and_fallback(self):
        import urllib.error
        non_rhino_utils.set_projection(8.517, 46.98)
        bounds = (-150.0, -150.0, 150.0, 150.0)
        zoom = osm_context.get_mapterhorn_grid(bounds)[0]
        asked = []

        def fetch(url, data=None, timeout=None):   # 그 줌과 한 단계 위는 없고(404) 두 단계 위 부모만 있다
            asked.append(url)
            if "/%d/" % zoom in url or "/%d/" % (zoom - 1) in url:
                raise urllib.error.HTTPError(url, 404, "Not Found", {}, None)
            return self.UNIFORM_TILE
        saved = osm_context._fetch, osm_context._get_tile_spots
        try:
            osm_context._fetch = fetch
            spots, used = osm_context.get_terrain_spots(bounds, "2026-11-14")
            self.assertEqual(used, {"mapterhorn"})
            self.assertTrue(spots and all(s.value == 433.56 and s.source_id == "mapterhorn" for s in spots))
            self.assertTrue(any("/%d/" % (zoom - 2) in url for url in asked))
            spacing = osm_context.get_mapterhorn_grid(bounds)[2]
            self.assertLess(len(spots), (300 / spacing) ** 2 / 2)   # 부모 화소 간격(약 6.5 m) — 거친 원천을 3 m로 촘촘히 되풀이하지 않는다

            def down(url, data=None, timeout=None):
                raise urllib.error.URLError("timed out")
            osm_context._TERRAIN_TILES.clear()
            osm_context._fetch = down
            osm_context._get_tile_spots = lambda bounds, today: (["aws"], {"aws_terrain"})
            self.assertEqual(osm_context.get_terrain_spots(bounds, "2026-11-14"), (["aws"], {"aws_terrain"}))   # Mapterhorn이 막히면 Terrain Tiles
            import http.client
            for broken in (lambda url, data=None, timeout=None: (_ for _ in ()).throw(http.client.IncompleteRead(b"")),   # 받다가 끊김
                           lambda url, data=None, timeout=None: b"RIFF\x00\x00\x00\x00WEBPVP8L"):   # 잘린 WebP(IndexError)
                osm_context._TERRAIN_TILES.clear()
                osm_context._fetch = broken
                self.assertEqual(osm_context.get_terrain_spots(bounds, "2026-11-14"), (["aws"], {"aws_terrain"}))
        finally:
            osm_context._fetch, osm_context._get_tile_spots = saved

    def test_coverage_credit(self):
        # coverage 벡터 타일의 source 값 + attribution.json → 고운 원천부터 기관·라이선스
        layer = b"\x0a\x08coverage" + b"".join(b"\x22" + bytes([len(v) + 2, 0x0a, len(v)]) + v for v in (b"glo30", b"swissalti3d"))
        tile = b"\x1a" + bytes([len(layer)]) + layer
        catalog = [{"source": "glo30", "producer": "DLR, Airbus", "name": "COPERNICUS GLO-30", "license": "COPERNICUS", "resolution": 30.0},
                   {"source": "swissalti3d", "producer": "swisstopo", "name": "swissALTI3D", "license": "Open Government Data", "resolution": 0.5},
                   {"source": "at1", "producer": "BEV", "name": "ALS-DGM", "license": "CC-BY-4.0", "resolution": 1.0}]
        saved = osm_context._fetch
        try:
            osm_context._fetch = lambda url, data=None, timeout=None: json.dumps(catalog).encode() if url.endswith(".json") else tile
            non_rhino_utils.set_projection(8.517, 46.98)
            sources = osm_context.get_mapterhorn_sources((-100.0, -100.0, 100.0, 100.0))
        finally:
            osm_context._fetch = saved
            osm_context._CACHE.pop(("mapterhorn_attribution",), None)
        self.assertEqual([s["source"] for s in sources], ["swissalti3d", "glo30"])
        self.assertEqual(osm_context.get_mapterhorn_credit(sources),
                         "swisstopo swissALTI3D 0.5 m (Open Government Data); DLR, Airbus COPERNICUS GLO-30 30 m (COPERNICUS)")
        self.assertEqual(osm_context.get_mapterhorn_credit([]), "mapterhorn.com/attribution")


class ProjectionTest(unittest.TestCase):
    def tearDown(self):
        non_rhino_utils.set_projection()

    def test_local_and_korea(self):
        non_rhino_utils.set_projection(-122.42, 37.79)
        self.assertTrue(non_rhino_utils.is_local_projection())
        x, y = non_rhino_utils.get_tm_from_wgs84(-122.4194, 37.7929)
        self.assertLess(abs(x), 1000)
        lng, lat = non_rhino_utils.get_wgs84_from_tm(x, y)
        self.assertAlmostEqual(lng, -122.4194, places=9)
        self.assertAlmostEqual(lat, 37.7929, places=9)
        non_rhino_utils.set_projection(127.05, 37.54)   # 한국 안이면 EPSG:5186
        self.assertFalse(non_rhino_utils.is_local_projection())
        self.assertEqual(non_rhino_utils.get_crs_label(), "EPSG:5186")


class ParseTest(unittest.TestCase):
    def test_png_terrarium(self):
        rows = [[(128, 0, 0), (128, 10, 128)], [(127, 255, 0), (130, 1, 0)]]
        width, height, channels, decoded = osm_context.decode_png(_png(2, 2, rows))
        self.assertEqual((width, height, channels), (2, 2, 3))
        r, g, b = decoded[0][3:6]
        self.assertAlmostEqual(r * 256 + g + b / 256 - 32768, 10.5)

    def test_ring_stitch(self):
        ways = [[(0, 0), (10, 0)], [(10, 10), (10, 0)], [(10, 10), (0, 10), (0, 0)]]   # 방향이 뒤집힌 조각 포함
        rings = osm_context._get_rings_from_ways(ways)
        self.assertEqual(len(rings), 1)
        self.assertEqual(rings[0][0], rings[0][-1])
        self.assertEqual(len(rings[0]), 5)

    def test_tags(self):
        self.assertEqual(osm_context.get_building_height({"height": "24 m"})[2:], ("osm_height", "B"))
        self.assertEqual(osm_context.get_building_height({"building:levels": "5"})[1:], (5, "osm_levels", "C"))
        self.assertEqual(osm_context.get_building_height({})[2:], ("default", "D"))
        self.assertEqual(osm_context.get_road_width({"highway": "residential", "lanes": "2"}), 6.6)
        self.assertEqual(osm_context.get_feature_kind({"natural": "water"}, True), ("water", "lake"))   # water=* 없으면 고인 물
        self.assertEqual(osm_context.get_feature_kind({"natural": "water", "water": "river"}, True), ("water", "river"))
        self.assertEqual(osm_context.get_feature_kind({"waterway": "riverbank"}, True), ("water", "river"))
        self.assertEqual(osm_context.get_feature_kind({"highway": "primary"}, False), ("road", "centerline"))
        self.assertIsNone(osm_context.get_feature_kind({"amenity": "bench"}, False))
        self.assertEqual(osm_context.get_feature_kind({"amenity": "school"}, True), ("public", "school_lot"))
        self.assertEqual(osm_context.get_feature_kind({"place": "square"}, True), ("public", "plaza"))
        self.assertEqual(osm_context.get_feature_kind({"area:highway": "primary"}, True), ("road", "surface"))
        self.assertIsNone(osm_context.get_feature_kind({"highway": "residential"}, True))   # 닫힌 순환로는 면이 아니라 선으로 간다
        self.assertIsNone(osm_context.get_feature_kind({"amenity": "hospital"}, True))   # 병원 면은 그리지 않고 안 건물의 용도로만
        self.assertEqual(osm_context.get_building_use({"building": "yes", "amenity": "library"}), "10000")
        for value in constants.OSM_PUBLIC_USE:   # Overpass가 시설 면을 받아 와야 용도를 줄 수 있다
            self.assertIn(value, constants.OSM_OVERPASS_QUERY)

    def test_remote_queries_unchanged(self):
        """REMOTE_KEYS 질의 상수는 0.4.0과 같은 값 — 바꾸면 옛 설치본도 부분까지 받는다(쓰지 않으면서). 부분 줄은 새 코드만 붙인다."""
        self.assertEqual(constants.OSM_OVERPASS_BUILDINGS, 'way["building"]; relation["building"]["type"="multipolygon"];')
        for name in ("OSM_OVERPASS_QUERY", "OSM_OVERPASS_BUILDING_QUERY", "OSM_OVERPASS_BUILDINGS"):
            self.assertNotIn("building:part", getattr(constants, name))
        self.assertNotIn("OSM_OVERPASS_BUILDING_PARTS", remote_config.REMOTE_KEYS)
        sent = []
        saved = osm_context._fetch
        osm_context._fetch = lambda url, data=None, timeout=None: sent.append(urllib.parse.unquote_plus(data.decode("utf-8"))) or b'{"elements": []}'
        try:
            for query in (None, constants.OSM_OVERPASS_BUILDING_QUERY, constants.OSM_OVERPASS_QUERY.replace(constants.OSM_OVERPASS_BUILDINGS, "")):
                osm_context._CACHE.clear()
                osm_context.get_overpass_elements((0.0, 0.0, 10.0, 10.0), query, ("https://a/api",))
        finally:
            osm_context._fetch = saved
        self.assertEqual(["building:part" in q for q in sent], [True, True, False])   # 건물 줄 뺀 질의(일본)에는 붙이지 않는다

    def test_building_parts(self):
        """외곽을 거의 덮는 부분(building:part)은 외곽 대신 각자 높이로, 덜 덮으면 외곽만, 외곽 없는 부분은 그대로(마드리드 카탈로그 수입본)."""
        non_rhino_utils.set_projection(2.29, 48.86)
        try:
            def ring(x0, y0, x1, y1):   # m → 경위도(대략)
                lng, lat = lambda x: 2.29 + x / 73300.0, lambda y: 48.86 + y / 111250.0
                return [{"lon": lng(x), "lat": lat(y)} for x, y in ((x0, y0), (x1, y0), (x1, y1), (x0, y1), (x0, y0))]

            def way(element_id, tags, box):
                return {"type": "way", "id": element_id, "tags": tags, "geometry": ring(*box)}
            elements = [
                way(1, {"building": "apartments", "name": "Casa", "building:levels:underground": "1"}, (0, 0, 20, 20)),   # 외곽 — 부분 셋이 덮는다
                way(2, {"building:part": "yes", "building:levels": "3"}, (0, 0, 10, 20)),
                way(3, {"building:part": "yes", "building:levels": "6"}, (10, 0, 20, 20)),
                way(4, {"building:part": "yes", "building:levels": "5", "building:min_level": "1"}, (20, 5, 23, 15)),   # 길 위로 내민 처마(외곽 밖) — 외곽 없는 부분
                way(5, {"building:part": "yes", "building:levels": "8", "min_height": "4"}, (2, 2, 8, 8)),             # 외곽 안 떠 있는 부분
                way(6, {"building": "office", "height": "12"}, (40, 0, 60, 20)),                                         # 외곽 — 탑만 부분(25 %)
                way(7, {"building:part": "yes", "height": "80"}, (45, 5, 55, 15)),
                way(8, {"building": "yes", "building:levels": "4"}, (80, 0, 90, 10)),                                    # 부분 없는 외곽 — 그대로
                way(9, {"building": "yes", "building:levels": "2"}, (100, 0, 110, 10)),                                  # 층수 없는 부분은 외곽 층수
                way(10, {"building:part": "yes"}, (100, 0, 110, 10)),
                way(11, {"building:part": "yes", "amenity": "school"}, (200, 0, 210, 10)),                              # 부분은 시설 면이 아니다
            ]
            buildings = osm_context._get_buildings(elements, "2026-12-03")
            got = {b.src_key: b for b in buildings}
            self.assertEqual(sorted(got), ["osm:way/10", "osm:way/11", "osm:way/2", "osm:way/3", "osm:way/4", "osm:way/5", "osm:way/6", "osm:way/8"])
            self.assertEqual([(got[k].height_m, got[k].height_src, got[k].min_height) for k in ("osm:way/2", "osm:way/3")],
                             [(9.9, "osm_levels", 0.0), (18.3, "osm_levels", 0.0)])
            self.assertEqual((got["osm:way/2"].usability, got["osm:way/2"].bld_nm, got["osm:way/2"].ugrnd_flr, got["osm:way/2"].ngii_kind),
                             ("02000", "Casa", 1, "apartments"))   # 외곽의 용도·이름·지하층을 물려받는다
            self.assertEqual((got["osm:way/4"].min_height, got["osm:way/4"].height_m), (2.8, 15.5))   # building:min_level × 층고
            self.assertEqual((got["osm:way/5"].min_height, got["osm:way/5"].height_m), (4.0, 23.9))
            self.assertEqual(got["osm:way/6"].height_m, 12.0)   # 덜 덮인 외곽은 외곽 그대로
            self.assertEqual((got["osm:way/10"].height_m, got["osm:way/10"].height_src), (7.1, "osm_levels"))
            self.assertEqual(osm_context._get_features(elements, "2026-12-03"), [])
        finally:
            non_rhino_utils.set_projection()

    def _overpass_with(self, answers, waits=(0.0, 0.0, 0.0), on_wait=None):
        """_fetch가 answers를 차례로 낸다(예외면 raise). 돌려줌: (결과 또는 예외, 부른 주소들)."""
        calls = []

        def fake_fetch(url, data=None, timeout=None):
            calls.append(url)
            answer = answers[min(len(calls), len(answers)) - 1]
            if isinstance(answer, Exception):
                raise answer
            return json.dumps({"elements": answer}).encode("utf-8")
        saved = osm_context._fetch, constants.OSM_RETRY_WAITS, osm_context.time.sleep
        osm_context._fetch, constants.OSM_RETRY_WAITS, osm_context.time.sleep = fake_fetch, waits, lambda s: None
        osm_context._CACHE.clear()
        try:
            result = osm_context.get_overpass_elements((200000.0, 550000.0, 200100.0, 550100.0), endpoints=("https://a/api", "https://b/api"), on_wait=on_wait)
        except Exception as error:
            result = error
        finally:
            osm_context._fetch, constants.OSM_RETRY_WAITS, osm_context.time.sleep = saved
            osm_context._CACHE.clear()
        return result, calls

    def test_first_server_busy_retries(self):
        """첫 Overpass 서버가 붐비면(502·429·runtime error) 쉬며 세 번까지 다시 묻는다 — 2026-11-04 Innsbruck 502 뒤 같은 질의가 받아졌다."""
        import io
        import urllib.error
        busy = lambda code: urllib.error.HTTPError("https://a/api", code, "busy", {}, io.BytesIO(b""))
        result, calls = self._overpass_with([busy(502), busy(429), RuntimeError("runtime error: Query timed out"), [{"id": 7}]])
        self.assertEqual((result, calls), ([{"id": 7}], ["https://a/api"] * 4))
        result, calls = self._overpass_with([busy(504)] * 4 + [[{"id": 8}]])   # 세 번 다 붐비면 다음 미러
        self.assertEqual((result, calls), ([{"id": 8}], ["https://a/api"] * 4 + ["https://b/api"]))

    def test_retry_wait_reports_and_cancels(self):
        """기다리는 동안 1초마다 진행 문구 — 콜백이 취소 예외를 내면 더 묻지 않고 그대로 올라간다."""
        import io
        import urllib.error
        texts = []

        class Cancelled(Exception):   # context_builder.Cancelled와 같은 일반 예외
            pass

        def on_wait(text):
            texts.append(text)
            if len(texts) == 3:
                raise Cancelled("cancel")
        result, calls = self._overpass_with([urllib.error.HTTPError("https://a/api", 502, "busy", {}, io.BytesIO(b""))], waits=(5.0, 15.0, 30.0), on_wait=on_wait)
        self.assertIsInstance(result, Cancelled)   # 붐빔 RuntimeError로 바뀌지 않는다
        self.assertEqual(calls, ["https://a/api"])
        self.assertIn("1/3", texts[0])
        self.assertIn("5", texts[0])

    def test_timeout_not_retried(self):
        """시간 초과는 다시 묻지 않는다(한 번에 60 s — 세 번이면 생성이 몇 분 멈춘다). 붐빔으로는 알린다."""
        result, calls = self._overpass_with([OSError("timed out")])
        self.assertEqual(calls, ["https://a/api", "https://b/api"])
        self.assertIn(osm_context.tr("OSM(Overpass) 서버가 붐빕니다. 1~2분 뒤 다시 시도하세요"), str(result))

    def test_elements_to_context(self):
        non_rhino_utils.set_projection(2.29, 48.86)
        try:
            square = [{"lat": 48.8600, "lon": 2.2900}, {"lat": 48.8600, "lon": 2.2902}, {"lat": 48.8602, "lon": 2.2902},
                      {"lat": 48.8602, "lon": 2.2900}, {"lat": 48.8600, "lon": 2.2900}]
            elements = [
                {"type": "way", "id": 1, "tags": {"building": "apartments", "building:levels": "6"}, "geometry": square},
                {"type": "way", "id": 2, "tags": {"highway": "secondary"}, "geometry": square[:2]},
                {"type": "way", "id": 3, "tags": {"leisure": "park"}, "geometry": square},
            ]
            buildings = osm_context._get_buildings(elements, "2026-10-13")
            features = osm_context._get_features(elements, "2026-10-13")
            self.assertEqual(len(buildings), 1)
            self.assertEqual(buildings[0].usability, "02000")
            self.assertGreater(buildings[0].footprint_area, 300)   # 약 14.7 m × 22.2 m
            self.assertEqual(sorted((f.theme, f.kind) for f in features), [("green", "park"), ("road", "centerline"), ("road", "surface")])
            surface = [f for f in features if f.kind == "surface"][0]   # 중심선을 폭(secondary 12 m)만큼 버퍼한 도로면 — 길이 ≈ 14.7 m
            self.assertEqual(surface.attrs["derived"], "buffer")
            self.assertAlmostEqual(abs(non_rhino_utils.get_ring_area(surface.geometry["coordinates"][0])), 14.7 * 12 + 3 * 36, delta=12)
            # 터널은 면을 만들지 않고, 주차장 면·보행자 광장(area=yes)은 면 그대로
            tunnel = [{"type": "way", "id": 9, "tags": {"highway": "primary", "tunnel": "yes"}, "geometry": square[:2]}]
            self.assertEqual([f.kind for f in osm_context._get_features(tunnel, "2026-10-13")], ["centerline"])
            paved = [{"type": "way", "id": 10, "tags": {"amenity": "parking"}, "geometry": square},
                     {"type": "way", "id": 11, "tags": {"highway": "pedestrian", "area": "yes"}, "geometry": square}]
            self.assertEqual([(f.kind, f.code, f.geometry["type"]) for f in osm_context._get_features(paved, "2026-10-13")],
                             [("surface", "parking", "Polygon"), ("surface", "pedestrian", "Polygon")])
            # 역 점 · 학교 부지 면 · 병원 면 안 building=yes → 공공시설·역세권 도면
            far = [{"lat": p["lat"] + 0.001, "lon": p["lon"]} for p in square]
            elements += [
                {"type": "node", "id": 4, "lat": 48.8601, "lon": 2.2901, "tags": {"railway": "station", "name": "Gare"}},
                {"type": "node", "id": 5, "lat": 48.8601, "lon": 2.2901, "tags": {"railway": "station"}},   # 이름 없는 역은 뺀다
                {"type": "way", "id": 6, "tags": {"amenity": "school"}, "geometry": square},
                {"type": "way", "id": 7, "tags": {"amenity": "hospital"}, "geometry": far},
                {"type": "way", "id": 8, "tags": {"building": "yes"}, "geometry": far},
            ]
            features = osm_context._get_features(elements, "2026-10-13")
            stations = [f for f in features if f.theme == "transit"]
            self.assertEqual([(f.kind, f.name, f.geometry["type"]) for f in stations], [("station", "Gare", "Point")])
            self.assertIn(("public", "school_lot"), [(f.theme, f.kind) for f in features])
            buildings = osm_context._get_buildings(elements, "2026-10-13")
            self.assertEqual(osm_context._apply_public_use(buildings, elements), 1)
            self.assertEqual([b.usability for b in buildings], ["02000", "09000"])   # 아파트는 그대로, 병원 면 안 건물만
        finally:
            non_rhino_utils.set_projection()


# 일본 팩 표 — 데이터 구축 스크립트(gorani-ops gorani-ops/scripts/dev_plateau.py)의 SCHEMA_SQL·FEATURES_SQL 중 런타임이 읽는 칸. 팩 칸을 더하면 여기도 맞춘다
JP_SCHEMA_SQL = """
CREATE TABLE data_sources (
    source_id TEXT PRIMARY KEY, name TEXT NOT NULL, page_url TEXT NOT NULL, reference_date TEXT,
    acquired_at TEXT NOT NULL, crs TEXT, license TEXT, note TEXT
);
CREATE TABLE buildings (
    building_id INTEGER PRIMARY KEY, src_key TEXT NOT NULL, pnu TEXT, usability TEXT, strct_cd TEXT,
    grnd_flr INTEGER NOT NULL DEFAULT 0, ugrnd_flr INTEGER NOT NULL DEFAULT 0, flr_src TEXT,
    height_m REAL NOT NULL, height_src TEXT NOT NULL, height_grade TEXT NOT NULL, attr_flag TEXT, use_apr_day TEXT,
    status TEXT NOT NULL DEFAULT 'active', bld_nm TEXT, ngii_kind TEXT, ngii_use TEXT,
    footprint_area_sqm REAL NOT NULL, total_area_sqm REAL, geometry_json TEXT NOT NULL, geometry_crs INTEGER NOT NULL,
    source_id TEXT NOT NULL, reference_date TEXT, min_x REAL NOT NULL, max_x REAL NOT NULL, min_y REAL NOT NULL, max_y REAL NOT NULL
);
"""
JP_FEATURES_SQL = """
CREATE TABLE IF NOT EXISTS features (
    feature_id INTEGER PRIMARY KEY, source_id TEXT NOT NULL, theme TEXT NOT NULL, kind TEXT NOT NULL, code TEXT, name TEXT, value REAL,
    attrs_json TEXT, sheet TEXT, geometry_json TEXT NOT NULL, geometry_crs INTEGER NOT NULL, reference_date TEXT,
    min_x REAL NOT NULL, max_x REAL NOT NULL, min_y REAL NOT NULL, max_y REAL NOT NULL
);
"""
JP_LICENSE = "CC BY 4.0(公共データ利用規約 第1.0版 호환). 저작권은 각 지방공공단체"


def _get_jp_ring(points):
    """[(경도, 위도)] → 소수 PLATEAU_DIGITS 자리 닫힌 링(팩에 들어가는 꼴)."""
    ring = [[round(x, constants.PLATEAU_DIGITS), round(y, constants.PLATEAU_DIGITS)] for x, y in points]
    return ring if ring[0] == ring[-1] else ring + [ring[0]]


def _get_bounds(ring):
    xs, ys = [p[0] for p in ring], [p[1] for p in ring]
    return min(xs), max(xs), min(ys), max(ys)


def _write_jp_pack(data_dir, code, buildings, year):
    """일본 건물 팩 하나(높이 10 m, 등급 B)를 만들고 packs.json에 경위도 범위를 적는다. buildings = [(gml:id, [(경도, 위도)…], 용도)]."""
    name = "jp%s_context.db" % code
    connection = sqlite3.connect(os.path.join(data_dir, name))
    connection.executescript(JP_SCHEMA_SQL)
    for n, (gml_id, ring, usage) in enumerate(buildings, start=1):
        ring = _get_jp_ring(ring)
        meters = math.radians(1.0) * 6378137.0   # 경위도 면적 → ㎡, 위도 가운데 등장방형 근사
        area = abs(sum(ring[i][0] * ring[i + 1][1] - ring[i + 1][0] * ring[i][1] for i in range(len(ring) - 1))) * 0.5 * meters * meters * math.cos(math.radians(ring[0][1]))
        row = (int(code) * 10 ** 7 + n, "plateau:" + gml_id, None, "", None, 0, 0, "", 10.0, "plateau_height", "B", None, None, "active", None,
               usage, None, round(area, 2), None, json.dumps({"type": "Polygon", "coordinates": [ring]}), 4326, "plateau", None) + _get_bounds(ring)
        connection.execute("INSERT INTO buildings VALUES (%s)" % ",".join("?" * len(row)), row)
    connection.execute("INSERT INTO data_sources VALUES (?, ?, ?, ?, ?, ?, ?, ?)",
                       ("plateau", "3D都市モデル（Project PLATEAU）市%s（%d年度）" % (code, year), "https://www.geospatial.jp/ckan/dataset/plateau-%s-x-%d" % (code, year),
                        "%d-03-31" % (year + 1), "2026-10-21T00:00:00", "", JP_LICENSE, ""))
    connection.commit()
    connection.close()
    state_path = os.path.join(data_dir, "packs.json")
    state = {}
    if os.path.exists(state_path):
        with open(state_path) as f:
            state = json.load(f)
    state[name] = {"sha256": "x", "bounds": [139.0, 35.0, 140.0, 36.0]}
    with open(state_path, "w") as f:
        json.dump(state, f)


def _write_jp_roads(data_dir, code, roads, reference_date="2026-03-31"):
    """있는 일본 팩에 도로면 features 표를 넣는다(gorani-ops dev_plateau roads 단계와 같은 칸). roads = [(gml:id, [(경도, 위도)…], function)]."""
    connection = sqlite3.connect(os.path.join(data_dir, "jp%s_context.db" % code))
    connection.executescript(JP_FEATURES_SQL)
    for n, (gml_id, ring, function) in enumerate(roads, start=1):
        ring = _get_jp_ring(ring)
        attrs = json.dumps({"plateau": gml_id, "function": function, "class": "1020"})
        row = (int(code) * 10 ** 6 + n, "plateau", "road", "surface", function, None, None, attrs, "",
               json.dumps({"type": "Polygon", "coordinates": [ring]}), 4326, reference_date) + _get_bounds(ring)
        connection.execute("INSERT INTO features VALUES (%s)" % ",".join("?" * len(row)), row)
    connection.commit()
    connection.close()


def _square(lng, lat, size=0.0002):
    return [(lng, lat), (lng + size, lat), (lng + size, lat + size), (lng, lat + size), (lng, lat)]


class JapanTest(unittest.TestCase):
    def setUp(self):
        non_rhino_utils.set_projection(139.70, 35.69)

    def tearDown(self):
        non_rhino_utils.set_projection()

    def test_is_japan(self):
        self.assertTrue(osm_context.is_japan(139.70, 35.69))    # 신주쿠
        self.assertTrue(osm_context.is_japan(130.40, 33.59))    # 후쿠오카 — 한국 판정 상자 안
        self.assertFalse(osm_context.is_japan(129.07, 35.18))   # 부산
        self.assertFalse(osm_context.is_japan(126.98, 37.57))   # 서울
        self.assertFalse(osm_context.is_japan(2.35, 48.86))     # 파리

    def test_gsi_elevation(self):
        self.assertAlmostEqual(osm_context.get_elevation("gsi_dem", 0, 39, 16), 100.0)   # 10000 × 0.01 m
        self.assertIsNone(osm_context.get_elevation("gsi_dem", 128, 0, 0))               # 값 없음(수면)
        self.assertAlmostEqual(osm_context.get_elevation("gsi_dem", 255, 254, 12), -5.0)   # 2²⁴ − 500 → −5 m
        self.assertAlmostEqual(osm_context.get_elevation("aws_terrain", 128, 10, 128), 10.5)

    def test_plateau_packs(self):
        with tempfile.TemporaryDirectory() as data_dir:
            # 새 연도 팩(13104)과 옛 연도 팩(13113)이 같은 건물 하나(gml:id 같음)와 같은 자리 건물 하나(gml:id 다름)를 함께 담았다
            _write_jp_pack(data_dir, "13104", [("a", _square(139.700, 35.690), "412"), ("b", _square(139.701, 35.690), "401")], 2025)
            _write_jp_pack(data_dir, "13113", [("a", _square(139.700, 35.690), "412"), ("c", _square(139.70101, 35.69001, 0.00018), "461"),
                                               ("d", _square(139.703, 35.690), "411")], 2023)
            open(os.path.join(data_dir, "seoul_context.db"), "w").close()   # 한국 개발 DB는 일본 조회에 섞이지 않는다
            buildings, sources = osm_context.load_plateau_buildings((139.69, 35.68, 139.71, 35.70), data_dir)
            self.assertEqual(sorted(b.src_key for b in buildings), ["plateau:a", "plateau:b", "plateau:d"])
            by_key = {b.src_key: b for b in buildings}
            self.assertEqual((by_key["plateau:a"].usability, by_key["plateau:b"].usability), ("02000", "14000"))
            self.assertEqual(by_key["plateau:a"].reference_date, "2026-03-31")   # 새 연도 팩 것을 남긴다
            x, y = by_key["plateau:a"].geometry["coordinates"][0][0]
            self.assertLess(abs(x), 100)   # 지금 투영(신주쿠 원점) m
            self.assertGreater(by_key["plateau:a"].footprint_area, 300)
            self.assertEqual([s.source_id for s in sources], ["plateau"])
            self.assertIn("市13104（2025年度）・市13113（2023年度）", sources[0].name)
            self.assertEqual(sources[0].reference_date, "2024-03-31")   # 기준일은 가장 오래된 도시
            self.assertEqual(osm_context.load_plateau_buildings((130.0, 33.0, 130.1, 33.1), os.path.join(data_dir, "none")), ([], []))

    def test_plateau_roads_and_osm_fill(self):
        """팩의 도로면(tran)은 그대로 쓰고, OSM 버퍼 도로면은 중심선 가운데가 PLATEAU 도로면 밖인 것만 남긴다. 옛 팩(features 표 없음)은 빈 목록."""
        with tempfile.TemporaryDirectory() as data_dir:
            _write_jp_pack(data_dir, "13104", [("a", _square(139.700, 35.690), "412")], 2025)
            _write_jp_pack(data_dir, "13113", [("z", _square(139.720, 35.690), "412")], 2023)   # 도로면 표 없는 옛 팩
            self.assertEqual(osm_context.load_plateau_roads((139.71, 35.68, 139.73, 35.70), data_dir), [])
            _write_jp_roads(data_dir, "13104", [("r1", _square(139.7010, 35.6900, 0.0006), "3")])
            roads = osm_context.load_plateau_roads((139.69, 35.68, 139.71, 35.70), data_dir)
            self.assertEqual([(r.theme, r.kind, r.code, r.source_id, r.attrs["plateau"]) for r in roads], [("road", "surface", "3", "plateau", "r1")])
            self.assertLess(abs(roads[0].geometry["coordinates"][0][0][0]), 500)   # 지금 투영 m
            non_rhino_utils.set_projection(139.7006, 35.6896)
            try:
                inside = [{"lat": 35.6901, "lon": 139.7011}, {"lat": 35.6902, "lon": 139.7014}]     # PLATEAU 도로면 안을 지나는 OSM 도로
                outside = [{"lat": 35.6950, "lon": 139.7011}, {"lat": 35.6952, "lon": 139.7014}]    # 밖(사유지 통로 등)
                elements = [{"type": "way", "id": 1, "tags": {"highway": "residential"}, "geometry": inside},
                            {"type": "way", "id": 2, "tags": {"highway": "service"}, "geometry": outside}]
                roads = osm_context.load_plateau_roads((139.69, 35.68, 139.71, 35.70), data_dir)
                features = osm_context.get_surfaces_apart(osm_context._get_features(elements, "2026-10-22"), roads)
                self.assertEqual(sorted((f.kind, f.attrs["osm"]) for f in features), [("centerline", "way/1"), ("centerline", "way/2"), ("surface", "way/2")])
            finally:
                non_rhino_utils.set_projection()

    def test_dutch_pack(self):
        """네덜란드 팩(nl<도엽>, source pdok)도 같은 읽기 경로 — 출처는 팩 data_sources 그대로, 용도 매핑 없음, 일본 팩과 섞이지 않는다(경위도 범위)."""
        with tempfile.TemporaryDirectory() as data_dir:
            name = "nl25gn1_context.db"
            connection = sqlite3.connect(os.path.join(data_dir, name))
            connection.executescript(JP_SCHEMA_SQL)
            ring = _get_jp_ring(_square(4.8950, 52.3700))
            connection.execute("INSERT INTO buildings VALUES (%s)" % ",".join("?" * 27),
                               (10 ** 7 + 1, "pdok:0363100012", None, "", None, 0, 0, "", 15.5, "pdok_height", "B", None, "1966-01-01", "active", None, "slanted", None,
                                300.0, None, json.dumps({"type": "Polygon", "coordinates": [ring]}), 4326, "pdok", None, 4.8950, 4.8952, 52.3700, 52.3702))
            connection.execute("INSERT INTO data_sources VALUES (?, ?, ?, ?, ?, ?, ?, ?)",
                               ("pdok", "3D Basisvoorziening hoogtestatistieken gebouwen 25GN1 (2025)", "https://www.pdok.nl/", "2025-12-31", "2026-10-22T00:00:00", "",
                                constants.PDOK_LICENSE, "Bron: Kadaster, 3D Basisvoorziening (CC BY 4.0), bewerkt door Gorani"))
            connection.commit()
            connection.close()
            with open(os.path.join(data_dir, "packs.json"), "w") as f:
                json.dump({name: {"sha256": "x", "bounds": [4.87, 52.31, 4.95, 52.38]}}, f)
            non_rhino_utils.set_projection(4.8952, 52.3702)
            try:
                buildings, sources = osm_context.load_plateau_buildings((4.89, 52.36, 4.90, 52.38), data_dir)
                self.assertEqual([(b.src_key, b.height_m, b.height_grade, b.usability, b.use_apr_day) for b in buildings], [("pdok:0363100012", 15.5, "B", "", "1966-01-01")])
                self.assertEqual([(s.source_id, s.reference_date) for s in sources], [("pdok", "2025-12-31")])
                self.assertIn("Kadaster", sources[0].note)
                self.assertEqual(osm_context.load_plateau_roads((4.89, 52.36, 4.90, 52.38), data_dir), [])   # features 표 없음
                self.assertEqual(osm_context.load_plateau_buildings((139.69, 35.68, 139.71, 35.70), data_dir), ([], []))   # 일본 범위에는 안 걸린다
            finally:
                non_rhino_utils.set_projection()

    def test_overpass_down_keeps_plateau(self):
        """Overpass와 타일 대체가 모두 막혀도 일본 팩이 있으면 PLATEAU 건물로 만든다(출처에 osm 없음). 팩이 없으면 그대로 실패."""
        def down(bounds, query=None, endpoints=None, on_wait=None):
            raise RuntimeError("Overpass down")

        def tiles_down(bounds, on_wait=None):
            raise OSError("OpenFreeMap down")
        saved = osm_context.get_overpass_elements, osm_context.get_terrain_spots, osm_context.data_pack.get_data_dir, osm_context.get_tile_elements
        with tempfile.TemporaryDirectory() as data_dir:
            _write_jp_pack(data_dir, "13104", [("a", _square(139.700, 35.690), "412")], 2025)
            osm_context.get_overpass_elements, osm_context.get_terrain_spots = down, lambda bounds, today: ([], set())
            osm_context.get_tile_elements = tiles_down
            osm_context.data_pack.get_data_dir = lambda: data_dir
            try:
                x, y = non_rhino_utils.get_tm_from_wgs84(139.7001, 35.6901)
                context = osm_context.load((x - 50, y - 50, x + 50, y + 50), "2026-10-21")
                self.assertEqual([b.src_key for b in context.buildings], ["plateau:a"])
                self.assertEqual([s.source_id for s in context.sources], ["plateau"])
                x, y = non_rhino_utils.get_tm_from_wgs84(139.80, 35.60)   # 팩 범위 밖(packs.json 범위는 넓지만 건물 없음)
                with self.assertRaises(RuntimeError):
                    osm_context.load((x - 50, y - 50, x + 50, y + 50), "2026-10-21")
            finally:
                osm_context.get_overpass_elements, osm_context.get_terrain_spots, osm_context.data_pack.get_data_dir, osm_context.get_tile_elements = saved

    def test_detail_query_apart(self):
        """디테일(가로수 등)은 켠 것만 본 질의와 따로 — 본 질의는 그대로, 디테일 질의만 실패하면 notes에 osm_detail_missing(2026-11-13)."""
        queries = []

        def fetch(bounds, query=None, endpoints=None, on_wait=None):
            queries.append(query)
            if query and "natural" in query and "tree" in query:
                raise RuntimeError("busy")
            return []
        saved = osm_context.get_overpass_elements, osm_context.get_terrain_spots, osm_context.load_plateau_buildings
        osm_context.get_overpass_elements, osm_context.get_terrain_spots = fetch, lambda bounds, today: ([], set())
        osm_context.load_plateau_buildings = lambda lnglat_bounds, data_dir=None: ([], [])   # 이 PC에 받아 둔 PLATEAU 팩과 상관없이 'OSM만' 길(팩이 있으면 질의가 둘로 나뉜다)
        try:
            context = osm_context.load((0, 0, 100, 100), "2026-11-13", details=["detail_trees", "detail_markings"])
            self.assertEqual(context.notes, ["osm_detail_missing"])
            self.assertEqual(queries[0], None)   # 본 질의 = constants.OSM_OVERPASS_QUERY 그대로
            self.assertNotIn("tree", constants.OSM_OVERPASS_QUERY)
            self.assertIn('node["highway"="crossing"]', queries[1])
            queries.clear()
            self.assertEqual(osm_context.load((0, 0, 100, 100), "2026-11-13").notes, [])
            self.assertEqual(queries, [None])   # 디테일을 다 끄면 묻지 않는다
        finally:
            osm_context.get_overpass_elements, osm_context.get_terrain_spots, osm_context.load_plateau_buildings = saved

    def test_osm_fills_gaps(self):
        def building(ring, key):
            geometry = {"type": "Polygon", "coordinates": [[list(non_rhino_utils.get_tm_from_wgs84(*p)) for p in ring]]}
            min_x, max_x, min_y, max_y = osm_context._get_bounds(geometry)
            return osm_context.BuildingInfo(1, key, "", "", "", 0, 0, "", 10.0, "", "B", "", "", "active", "", "", "", 0.0, 0.0,
                                            geometry, "osm", "", min_x, max_x, min_y, max_y)
        plateau = [building(_square(139.700, 35.690), "p1"), building(_square(139.7005, 35.690), "p2")]
        osm = [building(_square(139.70001, 35.69001), "same"),                 # 같은 건물(살짝 어긋남)
               building(_square(139.6999, 35.6899, 0.0012), "block"),          # 두 동을 한 외곽으로 그린 OSM — PLATEAU 중심점을 품는다
               building(_square(139.705, 35.690), "new")]                      # PLATEAU에 없는 건물
        self.assertEqual([b.src_key for b in osm_context.get_buildings_apart(osm, plateau)], ["new"])
        self.assertEqual(len(osm_context.get_buildings_apart(osm, [])), 3)


if __name__ == "__main__":
    unittest.main()



class CrosswalkTest(unittest.TestCase):
    """OSM 횡단보도 점 → 도로 방향 직사각형(2026-11-08)."""

    def test_crosswalk_rings(self):
        road = {"type": "way", "id": 1, "tags": {"highway": "residential", "width": "8"}, "nodes": [10, 11, 12],
                "geometry": [{"lat": 37.5, "lon": 127.0}, {"lat": 37.5, "lon": 127.001}, {"lat": 37.5, "lon": 127.002}]}
        marked = {"type": "node", "id": 11, "lat": 37.5, "lon": 127.001, "tags": {"highway": "crossing", "crossing:markings": "zebra"}}
        unmarked = {"type": "node", "id": 12, "lat": 37.5, "lon": 127.002, "tags": {"highway": "crossing", "crossing": "unmarked"}}
        rings = osm_context.get_crosswalk_rings([road, marked, unmarked])
        self.assertEqual([node for _ring, node in rings], [11])
        xs, ys = [p[0] for p in rings[0][0]], [p[1] for p in rings[0][0]]
        self.assertAlmostEqual(max(xs) - min(xs), constants.OSM_CROSSWALK_WIDTH, delta=0.05)   # 동서 도로 — 폭은 도로 방향
        self.assertAlmostEqual(max(ys) - min(ys), 8.0, delta=0.05)                            # 길이 = 도로 폭
        self.assertFalse(osm_context.is_marked_crossing({"highway": "crossing", "crossing:markings": "no", "crossing": "zebra"}))
