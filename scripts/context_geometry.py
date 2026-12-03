"""컨텍스트 지오메트리 규칙 — 지형 TIN 입력점·분류 폴리곤·용도지역 링·건물 속성(mesh_geometry가 쓰는 순수 파이썬 도우미)."""
# [blender-cut]
# Rhino판: Prepared(세계좌표 m) → RhinoCommon 객체(로컬 좌표) BakeItem 목록 (docs/code_map.md §5~§7.1).
#
#     build(prepared) -> ContextGeo                 지형·건물·커브 전부
#     build_terrain(prepared) -> (meshes, tris, counts)   TIN → 면 분류 → 수면 평탄 → 분류별 Mesh
#     build_buildings(prepared, tin_mesh) -> (items, counts, skipped, warnings)
#     build_curves(prepared) -> items               Site·Parcels·Roads::centerline·Ref 범위·도엽 경계·(옵션) Zoning::<구분>::<종류>
#
# RhinoDoc은 쓰지 않는다 — 객체를 만들어 돌려줄 뿐 문서는 context_baker가 만진다.
# 원점 적용(세계 → 로컬)은 get_local_pts 한 함수에서만 한다. sheet_svg용 삼각형은 세계좌표로 되돌려 준다.
# Rhino가 없으면(Blender·python3) 순수 파이썬 도우미(get_tin_points·get_parts·NearestXYZ·get_class_polygons·get_building_attrs·get_zoning_rings)만 쓴다 —
# mesh_geometry(Blender·SketchUp판)가 같은 규칙으로 지형을 만든다.
# [/blender-cut]

import math
import time
from dataclasses import dataclass, field

# [blender-cut]
try:
    import Rhino
    import Rhino.Geometry as rg
    from Rhino.Geometry.Intersect import Intersection
    from System.Collections.Generic import List
except ImportError:   # Blender·python3 — 순수 파이썬 도우미만
    Rhino = rg = Intersection = List = None
# [/blender-cut]

import basemap_ai
import constants
import context_report
import non_rhino_utils
import sheet_svg
from context_builder import DomainError
from i18n import tr

TOPO_SOURCE_ID = "ngii_topo_5000"
CLASS_LAYERS = {"terrain": "Terrain", "water": "Water", "road": "Roads", "green": "Green", "rail": "Rail", "block": "Terrain::block",
                "sidewalk": "Roads::sidewalk", "curb": "Roads::curb"}
SITE_LAYERS = {"site_wall": "Terrain::site_wall", "site_original": "Terrain::site_original",
               "site_natural_terrain": "Site::original::Terrain", "site_natural_green": "Site::original::Green"}   # site_ground는 옵션 따라(_get_terrain_items)
# 대상지 면 출력(평평하게 끔) — 대상지 안 지형·녹지만 대상지 면으로 바꾼다. 도로·철도·수면은 그대로(2026-11-08 사용자 — 대상지를 지나는 기반시설은 덮지 않는다)
SITE_CUT_CLASSES = {"terrain": "site_terrain", "green": "site_green"}
SITE_ORIGINAL_CLASSES = {"site_terrain": "site_natural_terrain", "site_green": "site_natural_green"}   # 대상지 면과 같은 모양의 원래 지형·녹지 — 꺼 둔 CTX::Site::original 하나만 켜면 보인다
GROUND_CLASSES = ("terrain", "sidewalk", "road", "green", "rail", "site_terrain", "site_green")   # 물가 비탈·계단을 같이 거치는 지반


# [blender-cut] Rhino판 베이크 항목(mesh_geometry.BakeItem이 메시판)
@dataclass
class BakeItem:
    """베이크 한 건. layer는 FullPath('CTX::Buildings'), geometry는 로컬 좌표 RhinoCommon 객체, attrs는 UserString(키 → str).
    text_height는 TextEntity의 높이 m — 문서 밖 TextEntity의 TextHeight 속성은 믿을 수 없어(스타일이 문서에 없으면 1.0으로 읽힘) 따로 싣는다."""

    layer: str
    geometry: object
    attrs: dict = field(default_factory=dict)
    name: str = ""
    text_height: float = 0.0
# [/blender-cut]


@dataclass
class ContextGeo:
    """build()의 결과. terrain_tris_world는 세계좌표 [((x,y,z),(x,y,z),(x,y,z), class_name)] — sheet_svg용."""

    items: list = field(default_factory=list)
    terrain_tris_world: list = field(default_factory=list)
    counts: dict = field(default_factory=dict)
    skipped: list = field(default_factory=list)
    warnings: list = field(default_factory=list)


# ── 좌표 ───────────────────────────────────────────────────

# [blender-cut]
def get_local_pts(coords, origin, z=None):
    # type: (list, tuple, float) -> list
    """세계좌표 → 로컬 Point3d 목록. 원점(E, N)을 빼는 유일한 자리.

    입력: coords ``[(x, y)]`` 또는 ``[(x, y, z)]``, origin ``(E, N)``, z: 주면 모든 점의 Z를 이 값으로.
    처리: x − E, y − N. Z는 z 인자 → 좌표의 세 번째 값 → 0 순.
    출력: ``[Rhino.Geometry.Point3d]``. 입력은 바꾸지 않는다.
    """
    ox, oy = float(origin[0]), float(origin[1])
    pts = []
    for c in coords:
        cz = z if z is not None else (float(c[2]) if len(c) > 2 else 0.0)
        pts.append(rg.Point3d(float(c[0]) - ox, float(c[1]) - oy, cz))
    return pts
# [/blender-cut]


def _layer(name):
    # type: (str) -> str
    return "%s::%s" % (constants.CTX_ROOT_LAYER, name)


def _warning(level, code, text, detail=""):
    # type: (str, str, str, str) -> dict
    """panel_ui.md 공통 경고 스키마 한 건(context_builder._warning과 같은 모양 — 순환 import를 피해 여기 둔다)."""
    return {"level": level, "code": code, "text": text, "detail": detail, "action": None, "center": None}


def _strip_ring(ring):
    # type: (list) -> list
    """GeoJSON 링 → ``[(x, y)]`` 닫힘 중복점 제거."""
    pts = [(float(p[0]), float(p[1])) for p in ring]
    if len(pts) > 1 and pts[0] == pts[-1]:
        pts.pop()
    return pts


def get_parts(geometry):
    # type: (dict) -> list
    """Polygon·MultiPolygon → ``[[outer, hole, ...], ...]`` (링은 _strip_ring). 다른 타입은 빈 목록."""
    if not geometry or geometry.get("type") not in ("Polygon", "MultiPolygon"):
        return []
    return [[_strip_ring(ring) for ring in part if len(ring) >= 3] for part in non_rhino_utils.get_polygon_parts_from_geojson(geometry)]


def get_clip_ring(prepared):
    # type: (object) -> list
    """자르기용 범위 링(세계좌표, 반시계 볼록). 건물·커브는 늘 범위 링으로 자른다. 오목한 범위(예전 buffer·site)면 None."""
    return non_rhino_utils.get_convex_ring(prepared.extent_ring)


def get_building_parts(prepared, clip):
    # type: (object, list) -> tuple
    """범위 안 건물과 파트 → ``(buildings, parts_by_building, clipped)``. clip(get_clip_ring)이 있으면 파트를 범위 링으로 자르고
    다 밖인 동은 뺀다(clipped = 잘리거나 빠진 동 수). 없으면 지금처럼 범위 bbox와 겹치는 동 전부."""
    buildings = context_report.get_buildings_in_extent(prepared)
    parts = [get_parts(b.geometry) for b in buildings]
    if clip is None:
        return buildings, parts, 0
    kept, kept_parts, clipped = [], [], 0
    for b, building_parts in zip(buildings, parts):
        cut = non_rhino_utils.get_clipped_parts(building_parts, clip)
        clipped += cut != building_parts
        if cut:
            kept.append(b)
            kept_parts.append(cut)
    return kept, kept_parts, clipped


def get_clipped_curves(rings, lines, clip):
    # type: (list, list, list) -> tuple
    """닫힌 링·열린 선(세계좌표)을 clip으로 자른다 → ``(rings, lines)``. clip이 None이면 그대로. 다 밖인 것은 빠진다."""
    if clip is None:
        return rings, lines
    rings = [r for r in (non_rhino_utils.get_convex_clipped_ring(ring, clip) for ring in rings) if len(r) >= 3]
    return rings, [piece for line in lines for piece in non_rhino_utils.get_clipped_lines(line, clip)]


def get_zoning_layer(overlay):
    # type: (object) -> str
    """계획 오버레이 → 'Zoning::<구분>::<종류>'(constants.ZONING_LAYERS). 용도지역은 현황도 11 범례 이름, 나머지는 kind. 현황도에 없는 theme은 None."""
    group = constants.ZONING_LAYERS.get(overlay.theme)
    if group is None:
        return None
    if overlay.theme == constants.OVERLAY_THEME_ZONE:
        key = sheet_svg.get_zone_key(overlay.name)
        leaf = next(label for entry_key, label, _ in constants.SHEET_LEGENDS["zone"][1] if entry_key == key)
    else:
        leaf = overlay.kind or group
    return "Zoning::%s::%s" % (group, leaf)


def get_zoning_rings(prepared):
    # type: (object) -> list
    """CTX::Zoning에 넣을 [(레이어, 오버레이, 링)]. 링은 범위 bbox로 자른다 — 서울 도로 결정 도형은 가로망 전체라 몇 km씩 뻗는다
    (성수 333-139 반경 500 m: 자르기 전 24만 점, 필지 3.2만 점의 7배). 자른 자리는 bbox 변 위의 선으로 남는다."""
    bbox = non_rhino_utils.get_bbox(prepared.extent_ring)
    rings = []
    for o in prepared.overlays:
        layer = get_zoning_layer(o)
        for part in get_parts(o.geometry) if layer else []:
            for ring in part:
                clipped = sheet_svg.get_clipped_ring(ring, bbox)
                if len(clipped) >= 3:
                    rings.append((layer, o, clipped))
    return rings


def get_contour_lines(prepared):
    # type: (object) -> list
    """지형 메시와 함께 굽는 원천 등고선 ``[(레이어, 세계좌표 선, 표고, 구분)]`` — 국내 수치지형도 N3L_F0010000(features terrain/contour, TIN 입력과 같은 선).
    범위 bbox와 겹치는 것을 범위 링으로 자른다(지형 메시와 같은 테두리). 계곡선은 Terrain::contours::index, 나머지(주곡선 등)는 ::main.
    해외(격자 지형)는 원천 등고선이 없어 빈 목록 — 메시에서 새로 뽑지 않는다(Rhino _Contour 명령이 한 번에 한다)."""
    clip = get_clip_ring(prepared)
    ex0, ey0, ex1, ey1 = non_rhino_utils.get_bbox(prepared.extent_ring)
    lines = []
    for f in prepared.context.get_features("terrain", "contour"):
        if f.value is None or f.geometry.get("type") != "LineString" or f.max_x < ex0 or f.min_x > ex1 or f.max_y < ey0 or f.min_y > ey1:
            continue
        kind = str((f.attrs or {}).get("구분") or "")
        layer = "Terrain::contours::index" if kind == "계곡선" else "Terrain::contours::main"
        lines += [(layer, line, float(f.value), kind) for line in get_clipped_curves([], [f.geometry["coordinates"]], clip)[1]]
    return lines


# [blender-cut]
def _get_ring_crv(ring, origin, z):
    # type: (list, tuple, float) -> rg.PolylineCurve
    """``[(x, y)]`` 세계좌표 링 → 닫힌 PolylineCurve(로컬, Z 고정)."""
    pts = get_local_pts(ring, origin, z)
    pts.append(pts[0])
    return rg.PolylineCurve(pts)


def _get_prism_extrusion(part, origin, base_z, height):
    # type: (list, tuple, float, float) -> rg.Extrusion
    """건물 한 파트(외곽 링 + 구멍 링들, 세계좌표) → 닫힌 각기둥 Extrusion(로컬). 실패면 None."""
    plane = rg.Plane(rg.Point3d(0, 0, base_z), rg.Vector3d.ZAxis)
    ext = rg.Extrusion.Create(_get_ring_crv(part[0], origin, base_z), plane, float(height), True)
    if ext is None:
        return None
    _ok, to_profile = ext.GetProfileTransformation(0.0).TryGetInverse()
    for hole in part[1:]:
        # 구멍은 세계 좌표가 아니라 단면 좌표로 받는다 — 그대로 넣으면 Z ≠ 0이라 거절돼 안뜰이 메워졌다
        # (2026-10-30 Rhino 8 실측, 성수 BLD_ID 929230: 부피 206.3 → 183.2 m³ = 외곽 − 구멍)
        hole_crv = _get_ring_crv(hole, origin, base_z)
        hole_crv.Transform(to_profile)
        ext.AddInnerProfile(hole_crv)
    return ext


def _get_prism_mesh(part, origin, base_z, height):
    # type: (list, tuple, float, float) -> rg.Mesh
    """건물 한 파트 → 닫힌 각기둥 Mesh(로컬). 실패면 None.

    Extrusion을 만들고 Rhino 내장 Mesh.CreateFromExtrusion(Minimal)으로 메시화한다 — 파이썬에서 정점을 하나씩 넣는 직접 조립(0.74 s)보다
    빠르고(3,454동 0.16 s) 결과가 같다(면 44,423·전부 닫힘, 2026-10-08 실측).
    왜 Mesh인가: Extrusion 3,454동은 Rhino가 첫 음영 화면에서 동마다 렌더 메시를 만들어 18.7 s 멈춘다. 동별 Mesh는 0.9 s.
    """
    ext = _get_prism_extrusion(part, origin, base_z, height)
    return None if ext is None else rg.Mesh.CreateFromExtrusion(ext, rg.MeshingParameters.Minimal)


def _get_prism_brep(part, origin, base_z, height):
    # type: (list, tuple, float, float) -> rg.Brep
    """건물 한 파트 → 닫힌 폴리서피스(options.geometry_type = brep). 실패면 None. 꺾인 면은 나눈다(ToBrep(True))."""
    ext = _get_prism_extrusion(part, origin, base_z, height)
    return None if ext is None else ext.ToBrep(True)


def get_mesh_brep(mesh):
    # type: (rg.Mesh) -> rg.Brep
    """
    입력: 분류별 지형 메시(로컬 m). options.geometry_type = brep일 때만.
    처리: 같은 평면인 이웃 면을 n-gon으로 묶고(Mesh.MergeAllCoplanarFaces — 같은 TIN 삼각형 위 3 m 칸, 계단 지형의 단 하나)
          non_rhino_utils.get_planar_faces로 n-gon마다 평면 면 하나(윗단 섬·블록을 두른 도로 고리는 구멍), 나머지 면은 면 하나씩 —
          정점·변을 좌표로 공유하는 Brep을 직접 조립한다(PlaneSurface + 선분 모서리·트림). 모양·면적은 메시와 같다.
          2026-11-08: 예전에는 n-gon마다 CreatePlanarBreps + 나머지 CreateFromMesh → JoinBreps였다. 구멍 있는 n-gon을 건너뛰어 계단 지형의
          단이 칸마다 Brep 면(메시 와이어프레임처럼 보임)이었고, 고양 덕양 산지 사각형 250 m 계단 1 m 녹지는 JoinBreps만 186 s였다
          (긴 폴리라인 모서리를 이웃 면 변마다 쪼개 맞춘다). 같은 조각을 Append + JoinNakedEdges는 3,974 s, Brep.MergeCoplanarFaces는 3,992면에 108.8 s,
          CreateFromMesh는 n-gon을 무시한다. 직접 조립: 성북동 사각형 250 m 계단 1 m 지형 메시 102,253면 → Brep 16,403면 10.8 s, 성수 driver_brep 계단 2 m 6.9 → 3.5 s.
    출력: Brep 하나(떨어진 덩어리는 한 Brep 안의 여러 껍질). 실패(IsValid 아님)면 None — 부른 쪽이 메시로 남긴다.
    """
    tol = constants.GEOMETRY_TOLERANCE
    flat = mesh.DuplicateMesh()
    flat.MergeAllCoplanarFaces(tol, math.radians(constants.BREP_COPLANAR_ANGLE))
    verts, faces = _get_mesh_faces(flat)
    groups = [[int(f) for f in flat.Ngons[k].FaceIndexList()] for k in range(flat.Ngons.Count)]
    points, planes = non_rhino_utils.get_planar_faces(verts, faces, groups, tol)
    if not planes:
        return None
    brep = rg.Brep()
    vertices, edges = {}, {}

    def vertex(k):   # 모서리가 쓰는 정점만 — 쓰지 않는 Brep 정점은 무효
        if k not in vertices:
            vertices[k] = brep.Vertices.Add(rg.Point3d(*points[k]), tol).VertexIndex
        return vertices[k]

    for origin, x_axis, y_axis, loops in planes:
        us = [q[1] for loop in loops for q in loop]
        vs = [q[2] for loop in loops for q in loop]
        pad = 0.01 * max(max(us) - min(us), max(vs) - min(vs)) + tol
        plane = rg.Plane(rg.Point3d(*origin), rg.Vector3d(*x_axis), rg.Vector3d(*y_axis))
        surface = rg.PlaneSurface(plane, rg.Interval(min(us) - pad, max(us) + pad), rg.Interval(min(vs) - pad, max(vs) + pad))
        face = brep.Faces.Add(brep.AddSurface(surface))
        for n, loop in enumerate(loops):
            brep_loop = brep.Loops.Add(rg.BrepLoopType.Outer if n == 0 else rg.BrepLoopType.Inner, face)
            for k in range(len(loop)):
                (a, ua, va), (b, ub, vb) = loop[k], loop[(k + 1) % len(loop)]
                key = (a, b) if a < b else (b, a)
                edge = edges.get(key)
                if edge is None:
                    curve = brep.AddEdgeCurve(rg.LineCurve(rg.Point3d(*points[key[0]]), rg.Point3d(*points[key[1]])))
                    edge = edges[key] = brep.Edges.Add(vertex(key[0]), vertex(key[1]), curve, tol)
                trim_curve = brep.AddTrimCurve(rg.LineCurve(rg.Point2d(ua, va), rg.Point2d(ub, vb)))
                brep.Trims.Add(edge, a > b, brep_loop, trim_curve)
    brep.SetTolerancesBoxesAndFlags(False, True, True, True, True, True, False, True)   # 정점·모서리·트림 허용오차, 트림 iso·종류(mated|boundary)
    return brep if brep.IsValid else None
# [/blender-cut]


class NearestXYZ(object):
    """(x, y, z) 점의 격자 색인 — 최근접 점의 Z. 범위 링 정점·수면 경계·건물 폴백 ①이 쓴다."""

    def __init__(self, points, cell):
        # type: (list, float) -> None
        self.cell = float(cell)
        self._cells = {}
        for p in points:
            self._cells.setdefault(self._key(p[0], p[1]), []).append(p)

    def _key(self, x, y):
        # type: (float, float) -> tuple
        return int(math.floor(x / self.cell)), int(math.floor(y / self.cell))

    def nearest_z(self, x, y, max_rings=64):
        # type: (float, float, int) -> float
        """셀 링을 넓혀 가며 찾는다. 링 r에서 찾은 최단거리가 r×cell 이하면 확정. 못 찾으면 None."""
        ix, iy = self._key(x, y)
        best, best_d = None, None
        for r in range(max_rings):
            if r == 0:
                keys = [(ix, iy)]
            else:   # 링 r의 둘레 셀만
                keys = ([(ix + d, iy - r) for d in range(-r, r + 1)] + [(ix + d, iy + r) for d in range(-r, r + 1)]
                        + [(ix - r, iy + d) for d in range(-r + 1, r)] + [(ix + r, iy + d) for d in range(-r + 1, r)])
            for key in keys:
                for p in self._cells.get(key, ()):
                    d = (p[0] - x) ** 2 + (p[1] - y) ** 2
                    if best_d is None or d < best_d:
                        best, best_d = p, d
            if best is not None and best_d <= (r * self.cell) ** 2:
                break
        return best[2] if best is not None else None


# ── 지형 ───────────────────────────────────────────────────

def get_class_polygons(prepared):
    # type: (object) -> list
    """면 분류 폴리곤 ``[(class, name, parts, still)]``. water = features 하천·실폭하천·호수(없으면 lot_water = 지목 하천·구거·유지 — 도로·철도 뒤),
    rail = 철도부지선(면), sidewalk = 인도·도로분리대·교통섬(도로경계 안 — 차도보다 우선), road = 도로경계(면),
    path = OSM 보행로 버퍼(차도 뒤 — 겹친 곳은 차도), green = 경지계 ∪ 지목 공원·임야·체육용지·유원지.
    still = 고인 물(호수·저수지·연못, 지목 유지 — 평평한 수면). 나머지 수면은 흐르는 물(물가를 따라 기운다)."""
    polys = []
    for f in prepared.features:
        cls = None
        if f.theme == "water" and f.kind in constants.WATER_SURFACE_KINDS:
            cls = "water"
        elif f.theme == "rail" and f.kind == "surface":
            cls = "rail"
        elif f.theme == "road" and (f.kind in constants.SIDEWALK_KINDS or (f.kind == "safety_zone" and (f.attrs or {}).get("구조") == constants.SAFETY_ISLAND)):
            cls = "sidewalk"
        elif f.theme == "road" and f.kind == "surface":
            cls = "path" if f.code in constants.OSM_PATH_HIGHWAYS else "road"
        elif f.theme == "green":
            cls = "green"
        if cls:
            polys.append((cls, f.name or f.kind, get_parts(f.geometry), cls == "water" and f.kind in constants.WATER_STILL_KINDS))
    # 지목 하천·구거·유지 필지는 수치지형도 수면이 없을 때만 수면으로 — 하천 필지는 둔치·제방 비탈까지 품어
    # 수면 판이 둔치 높이에 떠 강이 금 간 듯 깨졌다(성수 R=1000: 수면 판 78개, 하천 필지 판 15 m vs 본류 4.2 m)
    has_water = any(poly[0] == "water" for poly in polys)
    for lot in list(prepared.target_lots) + list(prepared.near_lots):
        if lot.land_category in constants.LAND_CATEGORIES_WATER:
            if not has_water:
                polys.append(("lot_water", lot.land_category, get_parts(lot.geometry), lot.land_category in constants.LAND_CATEGORIES_STILL_WATER))
        elif constants.SHEET_LAND_CATEGORY_KEYS.get(lot.land_category) in ("park", "forest"):
            polys.append(("green", lot.land_category, get_parts(lot.geometry), False))
    return polys


def get_detail(prepared, key):
    # type: (object, str) -> bool
    """디테일 켜기 — options.<key>(패널 3D 설정 '디테일'), 없으면 constants.DETAIL_OPTIONS 기본값."""
    value = (prepared.request.get("options") or {}).get(key)
    return constants.DETAIL_OPTIONS.get(key, True) if value is None else bool(value)


def _get_float(value):
    # type: (object) -> float
    """'12', '12 m' → 12.0, 못 읽으면 None(OSM height·diameter_crown 태그)."""
    try:
        return float(str(value).replace("m", "").strip())
    except (TypeError, ValueError):
        return None


def get_structure_lines(prepared, kind):
    # type: (object, str) -> list
    """옹벽(kind wall — 수치지형도 옹벽·석축, OSM barrier=retaining_wall)·담장(kind fence — 수치지형도 '담'(문주는 뺀다), OSM barrier=wall|fence)
    선 ``[[(x, y)…]]``(세계좌표) — 범위 링으로 자른다."""
    x0, y0, x1, y1 = non_rhino_utils.get_bbox(prepared.extent_ring)
    lines = []
    for f in prepared.features:
        if f.theme != "structure" or f.kind != kind or f.max_x < x0 or f.min_x > x1 or f.max_y < y0 or f.min_y > y1:
            continue
        if (f.attrs or {}).get("구분") == "문주" or f.geometry.get("type") not in ("LineString", "MultiLineString"):
            continue
        coords = f.geometry["coordinates"]
        lines += [[tuple(p[:2]) for p in line] for line in (coords if f.geometry["type"] == "MultiLineString" else [coords])]
    return [[tuple(p[:2]) for p in piece] for piece in get_clipped_curves([], lines, get_clip_ring(prepared))[1]]


def get_trees(prepared):
    # type: (object) -> list
    """가로수(세계좌표) ``[(x, y, 수종, 높이 또는 None, 수관 지름 또는 None)]`` — theme tree 점(서울 가로수 위치정보·OSM natural=tree)은 범위 링 안만,
    OSM natural=tree_row 선은 OSM_TREE_ROW_SPACING마다. OSM 침엽수(leaf_type needleleaved)는 표의 'needleleaved'(원뿔)."""
    ext = prepared.extent_ring
    x0, y0, x1, y1 = non_rhino_utils.get_bbox(ext)
    out = []
    for f in prepared.features:
        if f.theme != "tree" or f.max_x < x0 or f.min_x > x1 or f.max_y < y0 or f.min_y > y1:
            continue
        attrs = f.attrs or {}
        kind = attrs.get("수종") or ("needleleaved" if attrs.get("leaf_type") == "needleleaved" else attrs.get("species") or attrs.get("genus") or "")
        height, crown = _get_float(attrs.get("height")), _get_float(attrs.get("diameter_crown"))
        if f.geometry.get("type") == "Point":
            pts = [f.geometry["coordinates"]]
        elif f.geometry.get("type") == "LineString":
            pts = non_rhino_utils.get_resampled_ring(f.geometry["coordinates"], constants.OSM_TREE_ROW_SPACING, closed=False)
        else:
            continue
        out += [(float(x), float(y), kind, height, crown) for x, y in (p[:2] for p in pts) if non_rhino_utils.is_point_in_ring(x, y, ext)]
    return out


def get_detail_meshes(prepared, to_local, z_of):
    # type: (object, object, object) -> tuple
    """옹벽·담장·가로수(디테일 옵션마다) → (``{레이어: (verts, faces)}``, counts) 로컬. to_local(선) → [(x, y)], z_of = 최종 지반."""
    meshes, counts = {}, {}
    if get_detail(prepared, "detail_walls"):
        lines = get_structure_lines(prepared, "wall")
        meshes["Walls::retaining"] = non_rhino_utils.get_retaining_wall_mesh([to_local(line) for line in lines], z_of, constants.WALL)
        counts["wall_lines"] = len(lines)
    if get_detail(prepared, "detail_fences"):
        lines = get_structure_lines(prepared, "fence")
        meshes["Walls::fence"] = non_rhino_utils.get_fence_mesh([to_local(line) for line in lines], z_of, constants.FENCE)
        counts["fence_lines"] = len(lines)
    if get_detail(prepared, "detail_trees"):
        trees = get_trees(prepared)
        points = to_local([t[:2] for t in trees]) if trees else []
        meshes["Trees"] = non_rhino_utils.get_tree_mesh([(x, y) + t[2:] for (x, y), t in zip(points, trees)], z_of, constants.TREES, constants.TREE_TRUNK)
        counts["trees"] = len(trees)
    return {k: v for k, v in meshes.items() if v[1]}, counts


def get_roof_details(prepared, roofs):
    # type: (object, list) -> tuple
    """건물 옥상 파라펫·층 구분선(디테일 옵션) — roofs = ``[(로컬 파트 [[외곽, 구멍…]], 바닥 Z, 높이, 지상층수)]``.
    출력: (파라펫 (verts, faces) 또는 None, 층선 [([(x, y, z)…], True)], 층수 없는 동의 추정 층선 — 같은 꼴)."""
    parapet = non_rhino_utils.get_parapet_mesh([(parts, base + height) for parts, base, height, _f in roofs], constants.PARAPET) \
        if get_detail(prepared, "building_parapet") else None
    floors, estimated = non_rhino_utils.get_floor_rings(roofs, constants.FLOOR_LINE_MIN_FLOORS, constants.FLOOR_LINE_STORY_HEIGHT) \
        if get_detail(prepared, "building_floors") else ([], [])
    return (parapet if parapet and parapet[1] else None), floors, estimated


def _is_osm_level(f, bridge=False):
    # type: (object, bool) -> bool
    """OSM 피처가 지상인지 — tunnel·bridge 태그가 없고 layer·level이 0(없음 포함).
    bridge면 교량(bridge=*, layer 0 이상)도 — 교량 위 선로는 상판 높이로 올린다(get_bridges)."""
    attrs = f.attrs or {}
    if attrs.get("tunnel", "no") not in ("", "no"):
        return False
    if attrs.get("bridge", "no") not in ("", "no"):
        return bridge and _get_osm_layer(f) >= 0
    return all(str(attrs.get(key) or "0").strip() in ("0", "") for key in ("layer", "level"))


def _get_osm_layer(f):
    # type: (object) -> int
    """OSM layer 태그(없거나 못 읽으면 교량은 1, 아니면 0)."""
    attrs = f.attrs or {}
    try:
        return int(float(str(attrs.get("layer")).split(";")[0]))
    except ValueError:
        return 1 if attrs.get("bridge", "no") not in ("", "no") else 0


def get_bridges(prepared):
    # type: (object) -> list
    """교량 묶음(세계좌표) ``[{"parts", "kind", "height", "thickness", "axes", "ends", "spots", "names"}]`` — non_rhino_utils.BridgeDeck 입력.

    교량 면 = 수치지형도 theme bridge(BRIDGE_KINDS — 도로교·고가차도·철교·보도교·육교, 인터체인지·지하차도 빼고),
              OSM bridge=* 도로 중심선(도로폭 버퍼)·선로(OSM_BRIDGE_RAIL_WIDTH 버퍼). 범위 링으로 자른다.
    서로 닿는 면(OSM은 layer가 같은 것만)을 한 묶음으로 — 이음매에서 높이가 이어진다. 겹친 면(동호대교 도로교 둘 + 철교)도 하나로 덮인다.
    축·끝점: 국내는 non_rhino_utils.get_bridge_axes(도로 상판은 도로중심선, 철교는 선로 중 면 테두리와 나란한 것), OSM은 그 길 자체 — 끝점 = 다른 교량 면 밖 길 끝.
    중심선이 없으면(육교) 최소 넓이 직사각형 긴 축. 상판 표고점 = 묶음 면 안 terrain spot_struct.
    kind = rail(철교가 있으면 — 승강장을 올린다) > road > foot, 두께 = 가장 두꺼운 것, height = 가장 큰 통과높이 + 두께(OSM은 layer 단마다 BRIDGE_LEVEL)."""
    ext = prepared.extent_ring
    x0, y0, x1, y1 = non_rhino_utils.get_bbox(ext)
    clip = get_clip_ring(prepared)
    near = lambda f: f.max_x >= x0 and f.min_x <= x1 and f.max_y >= y0 and f.min_y <= y1
    members = []   # (parts, kind, clearance, layer, OSM 중심선 또는 None, 이름)
    for f in prepared.features:
        if not near(f) or not f.geometry:
            continue
        attrs = f.attrs or {}
        line, layer = None, 0
        if f.theme == "bridge" and f.geometry.get("type") in ("Polygon", "MultiPolygon"):
            sub = attrs.get("종류") or attrs.get("구분")
            kind = constants.BRIDGE_KINDS.get((f.kind, sub)) or constants.BRIDGE_KINDS.get((f.kind, None))   # 지하차도·인터체인지는 표에 없다
            if not kind:
                continue
            parts = [part for part in get_parts(f.geometry) if part]
            try:
                clearance = float(attrs.get("높이") or 0)
            except ValueError:
                clearance = 0.0
            clearance = clearance or constants.BRIDGE_DECK[kind]["clearance"]
        elif f.source_id == "osm" and f.geometry.get("type") == "LineString" and _is_osm_level(f, True) and attrs.get("bridge", "no") not in ("", "no"):
            if f.theme == "road" and f.kind == "centerline" and (f.value or 0) > 0:
                kind, width = ("foot" if f.code in constants.OSM_PATH_HIGHWAYS else "road"), float(f.value)
            elif f.theme == "rail" and f.kind == "centerline" and f.code in constants.RAIL_3D_TYPES:
                kind, width = "rail", constants.OSM_BRIDGE_RAIL_WIDTH
            else:
                continue
            line = [tuple(p[:2]) for p in f.geometry["coordinates"]]
            ring = non_rhino_utils.get_buffered_line_ring(line, width, constants.OSM_ROAD_ARC_SEGMENTS, caps=False)
            if ring is None:
                continue
            parts, layer = [[ring]], _get_osm_layer(f)
            clearance = constants.BRIDGE_DECK[kind]["clearance"] + max(0, layer - 1) * constants.BRIDGE_LEVEL
        else:
            continue
        full = parts
        parts = non_rhino_utils.get_clipped_parts(parts, clip) if clip is not None else parts
        if parts:
            members.append((parts, kind, clearance, layer, line, f.name or "", full))
    if not members:
        return []
    index = [non_rhino_utils.PolygonIndex(m[0]) for m in members]
    boxes = [non_rhino_utils.get_bbox([p for part in m[0] for p in part[0]]) for m in members]
    samples = [[p for part in m[0] for p in non_rhino_utils.get_resampled_ring(part[0], 5.0)] for m in members]
    parent = list(range(len(members)))

    def find(i):
        while parent[i] != i:
            parent[i] = parent[parent[i]]
            i = parent[i]
        return i
    for i in range(len(members)):
        for j in range(i + 1, len(members)):
            a, b = boxes[i], boxes[j]
            if members[i][3] != members[j][3] or a[2] < b[0] - 1 or b[2] < a[0] - 1 or a[3] < b[1] - 1 or b[3] < a[1] - 1:
                continue
            if not (any(index[j].contains(x, y) or index[j].is_near(x, y, 1.0) for x, y in samples[i][::2]) or
                    any(index[i].contains(x, y) or index[i].is_near(x, y, 1.0) for x, y in samples[j][::2])):
                continue
            deep = [sum(1 for x, y in samples[a] if index[b].contains(x, y) and not index[b].is_near(x, y, 1.0)) / float(len(samples[a]) or 1)
                    for a, b in ((i, j), (j, i))]
            if max(deep) == 0 or max(deep) > 0.5:   # 끝끼리 이어진 것·거의 겹친 것(동호대교 도로교 둘)만 — 가로지르는 것(문현 교차로)은 높이가 다르다
                parent[find(i)] = find(j)
    groups = {}
    for i in range(len(members)):
        groups.setdefault(find(i), []).append(i)
    lines = {"road": [], "rail": [], "foot": []}   # 상판 종류마다 축 후보 — 철교 밑을 나란히 지나는 도로(성수 2호선 아래 성수이로)가 철교 축이 되지 않게
    for f in prepared.features:
        if near(f) and f.source_id != "osm" and f.geometry.get("type") == "LineString" and (f.theme, f.kind) in (("road", "centerline"), ("rail", "line")):
            lines[f.theme].append([tuple(p[:2]) for p in f.geometry["coordinates"]])
    spots = [(float(f.geometry["coordinates"][0]), float(f.geometry["coordinates"][1]), float(f.value))   # 읽어 온 것 전부 — 범위 밖 표고점도 잘리기 전 교량 면 안이면 쓴다
             for f in prepared.context.get_features("terrain", "spot_struct") if f.value is not None]   # (성수 2호선: 범위 200 m면 범위 안 표고점이 없어 추정 높이 17 m, 250 m면 실측 21 m였다)
    ext_index = non_rhino_utils.PolygonIndex([[ext]])
    out = []
    for ids in groups.values():
        parts = [part for i in ids for part in members[i][0]]
        kinds = {members[i][1] for i in ids}
        kind = "rail" if "rail" in kinds else ("road" if "road" in kinds else "foot")
        osm = [(i, members[i][4]) for i in ids if members[i][4] is not None]
        if osm:
            axes = [[tuple(p[:2]) for p in run] for run in get_clipped_curves([], [line for _i, line in osm], clip)[1]]
            ends = [(x, y) for i, line in osm for x, y in (line[0], line[-1])   # 길 끝이 다른 교량 면(층이 달라도) 안이면 이음매
                    if not any(k != i and index[k].contains(x, y) for k in range(len(members)))
                    and non_rhino_utils.is_point_in_ring(x, y, ext) and not ext_index.is_near(x, y, constants.BRIDGE_END_NEAR)]
        else:
            axes, ends = [], []
            for k in sorted(kinds):
                k_axes, k_ends = non_rhino_utils.get_bridge_axes(parts, lines[k], ext, constants.BRIDGE_STEP, constants.BRIDGE_END_NEAR, k != "rail")
                axes += k_axes
                ends += k_ends
        if not axes:
            axes = [axis for part in parts for axis in [non_rhino_utils.get_long_axis(part[0])] if axis]
        group_index = non_rhino_utils.PolygonIndex([part for i in ids for part in members[i][6]])
        out.append({"parts": parts, "kind": kind, "kinds": kinds, "axes": axes, "ends": ends, "names": sorted({members[i][5] for i in ids if members[i][5]}),
                    "thickness": max(constants.BRIDGE_DECK[members[i][1]]["thickness"] for i in ids),
                    "height": max(members[i][2] + constants.BRIDGE_DECK[members[i][1]]["thickness"] for i in ids),
                    "spots": [p for p in spots if group_index.contains(p[0], p[1])]})
    return out


def get_bridge_decks(prepared, to_local, ground_z):
    # type: (object, object, object) -> list
    """get_bridges → 로컬 non_rhino_utils.BridgeDeck 목록. to_local(링) → [(x, y)] 로컬, ground_z(x, y) = 로컬 최종 지반 높이.
    두 묶음 면에 다 든 표고점(가로지르는 고가 — 문현 교차로)은 그 자리에서 더 높은 상판의 것으로 — 항공측량 표고점은 위 상판 윗면이다."""
    groups = get_bridges(prepared)
    seen = {}
    for g in groups:
        for spot in g["spots"]:
            seen[spot] = seen.get(spot, 0) + 1
    decks, shared = [], {}
    for k, g in enumerate(groups):
        parts = [[to_local(ring) for ring in part] for part in g["parts"]]
        local = lambda pts: [(x, y, z) for (x, y), (_wx, _wy, z) in zip(to_local([p[:2] for p in pts]), pts)] if pts else []
        decks.append(non_rhino_utils.BridgeDeck(parts, [to_local(axis) for axis in g["axes"]], to_local(g["ends"]) if g["ends"] else [],
                                                local([p for p in g["spots"] if seen[p] == 1]), g["height"], g["thickness"], ground_z, g["kind"],
                                                g["names"], g["kinds"]))
        for p in local([p for p in g["spots"] if seen[p] > 1]):
            shared.setdefault(p, []).append(k)
    for (x, y, z), owners in shared.items():
        best = max(owners, key=lambda k: decks[k].top_z(x, y))
        decks[best].add_spot(x, y, z)
    return decks


def get_deck_z(decks, ground_z, kind=None):
    # type: (list, object, str) -> object
    """(x, y) → 상판 윗면(그 자리 상판이 있으면 — kind를 주면 그 종류만) 또는 지반 높이. 승강장이 쓴다."""
    def get_z(x, y):
        for deck in decks:
            if (kind is None or kind in deck.kinds) and deck.contains(x, y):
                return deck.top_z(x, y)
        return ground_z(x, y)
    return get_z


def get_pier_check(deck, decks, on_road):
    # type: (object, list, object) -> object
    """교각을 세워도 되는지 (x, y, 상판 밑 높이) → bool — 차도 위(on_road)와 더 낮은 다른 상판 위는 뺀다.
    교각 위치는 데이터가 없는 추정이라, 차로 한가운데·밑 고가를 뚫고 서면 바로 어색해 보인다(2026-11-13 사용자). 인도·녹지·물·철도 위는 둔다."""
    def is_ok(x, y, bottom):
        if on_road is not None and on_road(x, y):
            return False
        return not any(other is not deck and other.contains(x, y) and other.top_z(x, y) < bottom for other in decks)
    return is_ok


def get_deck_attrs(deck):
    # type: (object) -> dict
    """상판 객체 속성 — 종류·이름·높이 출처(spot = 수치지형도 상판 표고점, rule = 끝점 경사·통과높이 추정)."""
    return {"KIND": deck.kind, "NAME": ", ".join(deck.names), "DECK_Z_SRC": deck.src, "SPOTS": str(len(deck.spots)), "ENDS": str(len(deck.ends)),
            "THICKNESS_M": "%g" % deck.thickness}


def split_on_decks(lines, decks, step, kind="road"):
    # type: (list, list, float, str) -> tuple
    """로컬 선 ``[(선, *나머지)]`` → (땅 위 [(구간, *나머지)], {상판 번호: [(구간, *나머지)]}) — non_rhino_utils.get_deck_runs(kind = road 차선·rail 선로)."""
    ground, on_deck = [], {}
    for line, *rest in lines:
        for run, deck in non_rhino_utils.get_deck_runs(line, decks, step, kind):
            (ground if deck is None else on_deck.setdefault(decks.index(deck), [])).append((run, *rest))
    return ground, on_deck


def get_rail_detail(prepared):
    # type: (object) -> tuple
    """철도 디테일 입력(세계좌표) — ``(선로 [(선 [(x, y)], 궤간 m)], 승강장 [(kind, 파트 [외곽, 구멍…], 이름)])``.
    선로 = 수치지형도 철도(A0150000, 선로마다 한 줄 — 지하 구간은 적재 안 함) 또는 OSM railway(RAIL_3D_TYPES). 철도중심선(A0171119)은 노선 축이라 쓰지 않는다.
    철교·터널 면(RAIL_EXCLUDE) 안 구간과 범위 밖은 뺀다 — 고가 높이를 모른다(성수 2호선은 전부 교량 '철교' 안). OSM은 tunnel·bridge·layer로 거른다.
    승강장 = 수치지형도 플랫폼·플랫폼 지붕 면, OSM railway=platform 면(지상만). 범위 링으로 자르고, 꼭짓점 하나라도 제외 면 안이면 뺀다.
    지붕은 남은 승강장과 겹칠 때만."""
    bridges = get_detail(prepared, "detail_bridges")   # 교량을 끄면 철교 위 선로·승강장은 예전처럼 뺀다(땅에 깔리면 안 된다)
    rules = constants.RAIL_EXCLUDE + (() if bridges else (("bridge", "bridge", "종류", "철교"),))
    exclude = non_rhino_utils.PolygonIndex([part for f in prepared.features for theme, kind, key, value in rules
                                            if f.theme == theme and f.kind == kind and (key is None or (f.attrs or {}).get(key) == value)
                                            for part in get_parts(f.geometry) if part])
    ext = prepared.extent_ring
    clip = get_clip_ring(prepared)
    is_cut = lambda x, y: exclude.contains(x, y) or not non_rhino_utils.is_point_in_ring(x, y, ext)   # 범위 밖도 뺀다(bbox로 읽어 범위를 넘는다)
    lines, platforms = [], []
    for f in prepared.features:
        if f.theme != "rail" or f.geometry.get("type") not in ("LineString", "MultiLineString", "Polygon", "MultiPolygon"):
            continue
        osm = f.source_id == "osm"
        if f.kind in ("platform", "platform_roof") and f.geometry["type"] in ("Polygon", "MultiPolygon"):
            if osm and not _is_osm_level(f):
                continue
            parts = [part for part in get_parts(f.geometry) if part]
            for part in non_rhino_utils.get_clipped_parts(parts, clip) if clip is not None else parts:   # 건물처럼 범위 링으로 자른다
                if not any(exclude.contains(x, y) for x, y in part[0]):   # 꼭짓점 하나라도 교량 안이면 고가 역(성수역 지붕은 중심이 교량 밖이었다)
                    platforms.append(("roof" if f.kind == "platform_roof" else "platform", part, f.name or ""))
            continue
        if not (f.kind == "line" or (osm and f.kind == "centerline" and f.code in constants.RAIL_3D_TYPES and _is_osm_level(f, bridges))):
            continue
        gauge = constants.RAIL_GAUGE
        try:
            gauge = float(str((f.attrs or {}).get("gauge") or "").split(";")[0]) / 1000.0 or gauge
        except ValueError:
            pass
        coords = f.geometry["coordinates"]
        for line in (coords if f.geometry["type"] == "MultiLineString" else [coords]):
            lines += [(run, gauge) for run in non_rhino_utils.get_line_runs(line, is_cut, constants.RAIL_STEP / 2.0)]
    decks = [non_rhino_utils.get_bbox(part[0]) for kind, part, _name in platforms if kind == "platform"]   # 지붕은 남은 승강장에 걸칠 때만
    platforms = [p for p in platforms if p[0] == "platform" or any(
        b[0] <= d[2] and b[2] >= d[0] and b[1] <= d[3] and b[3] >= d[1] for b in [non_rhino_utils.get_bbox(p[1][0])] for d in decks)]
    return lines, platforms


def get_markings(prepared):
    # type: (object) -> tuple
    """노면표시 입력(세계좌표) — ``(선 [(선 [(x, y)], type, color, pattern)], 횡단보도 [외곽 링])``. features theme 'marking'(서울 교통안전시설물).
    선은 범위 링으로 자르고(오목한 범위면 bbox 겹침 그대로), 횡단보도는 중심이 범위 안인 것만.
    도로면(road/surface) 안이거나 경계에서 MARKING_ROAD_NEAR 안인 구간만 남긴다 — 표시 데이터(2021-08)가 도로면보다 오래돼
    광장·보도로 바뀐 옛 차로(광화문광장) 위에 차선이 떴다."""
    ext = prepared.extent_ring
    x0, y0, x1, y1 = non_rhino_utils.get_bbox(ext)
    clip = get_clip_ring(prepared)
    road = non_rhino_utils.PolygonIndex([part for f in prepared.features if f.theme == "road" and f.kind == "surface"
                                         and f.max_x >= x0 and f.min_x <= x1 and f.max_y >= y0 and f.min_y <= y1
                                         for part in get_parts(f.geometry) if part])
    near = constants.MARKING_ROAD_NEAR
    off_road = lambda x, y: not road.contains(x, y) and not road.is_near(x, y, near)
    lines, crosswalks = [], []
    for f in prepared.features:
        if f.theme != "marking" or f.max_x < x0 or f.min_x > x1 or f.max_y < y0 or f.min_y > y1:
            continue
        if f.kind == "crosswalk":
            for part in (part for part in get_parts(f.geometry) if part):
                bx0, by0, bx1, by1 = non_rhino_utils.get_bbox(part[0])
                cx, cy = (bx0 + bx1) * 0.5, (by0 + by1) * 0.5
                if non_rhino_utils.is_point_in_ring(cx, cy, ext) and not off_road(cx, cy):
                    crosswalks.append(part[0])
        elif f.kind == "line" and f.geometry.get("type") in ("LineString", "MultiLineString"):
            attrs = f.attrs or {}
            coords = f.geometry["coordinates"]
            pieces = coords if f.geometry["type"] == "MultiLineString" else [coords]
            for piece in get_clipped_curves([], pieces, clip)[1]:
                for run in non_rhino_utils.get_line_runs([tuple(p[:2]) for p in piece], off_road, constants.MARKING_STEP):
                    lines.append((run, attrs.get("type", ""), attrs.get("color", "white"), attrs.get("pattern", "solid")))
    return lines, crosswalks


def get_marking_z(road, road_verts, ground):
    # type: (object, list, object) -> object
    """노면표시 높이 (x, y) → z — 차도 면(내린 높이), 차도 밖이면 가장 가까운 차도 정점, 차도가 없으면 지반.
    횡단보도 끝은 인도 위로 꺾여 오르지 않고 연석 밑으로 숨고, 성토 도로 가장자리 표시가 낮은 둘레 지반으로 처지지 않는다(서울역 −1.7 m).
    road·ground는 hit_z·get_z가 있는 높이 조회(TriangleZ·mesh_geometry._Ground), road_verts는 차도 정점(로컬)."""
    nearest = NearestXYZ(road_verts, constants.CLASSIFY_GRID) if road is not None and road_verts else None

    def get_z(x, y):
        z = road.hit_z(x, y) if road is not None else None
        if z is None and nearest is not None:
            z = nearest.nearest_z(x, y)
        return ground.get_z(x, y) if z is None else z
    return get_z


def get_marking_style():
    # type: () -> dict
    """non_rhino_utils.get_marking_meshes의 style — constants에서(원격 설정이 덮을 수 있게 부를 때마다 읽는다)."""
    return {"widths": constants.MARKING_WIDTHS, "dash": constants.MARKING_DASH, "gap": constants.MARKING_DOUBLE_GAP,
            "bar": constants.MARKING_CROSSWALK_BAR, "lift": constants.MARKING_LIFT, "step": constants.MARKING_STEP}


def get_platform_levels(part, z_of, kind):
    # type: (list, object, str) -> tuple
    """승강장·지붕 각기둥의 (바닥 Z, 높이) — 외곽 정점 지반 Z의 가운데값 + 레일면 + 승강장 높이(지붕은 + 지붕 밑 높이). 바닥은 최저 지반 − 0.1 m.
    z_of는 외곽 링 좌표계(로컬)의 지반 높이."""
    zs = sorted(z_of(x, y) for x, y in part[0])
    rail_top = constants.RAIL_TRACK["ballast_height"] + constants.RAIL_TRACK["sleeper_rise"] + constants.RAIL_TRACK["rail_height"]
    deck = zs[len(zs) // 2] + rail_top + constants.RAIL_PLATFORM_HEIGHT
    if kind == "roof":
        return deck + constants.RAIL_ROOF_CLEARANCE, constants.RAIL_ROOF_THICKNESS
    base = zs[0] - 0.1
    return base, deck - base


def get_tin_points(prepared):
    # type: (object) -> tuple
    """TIN 입력점(세계좌표). 드라이버의 정밀도 검사도 이것과 비교한다.

    입력: Prepared. 처리: TIN 범위 = 범위 bbox ∪ 범위 안 건물 bbox + TERRAIN_MARGIN → 등고선 4 m 리샘플 + 표고점(spot_struct 제외)
          → (x, y) mm 단위 중복 제거 → 수면 폴리곤 안쪽 점 빼기 → 범위 링 정점(Z = 최근접 입력점) → 수면 경계 조밀화(WATER_EDGE_STEP — 도로·철도·녹지 경계 점은 2026-11-08에 뺐다
          × radius/CONTEXT_RADIUS — 반경에 비례해 간격을 넓힌다, Z = 최근접, 범위 bbox 안만).
    출력: ``([(x, y, z)], water_polys, counts)``. 등고선·표고점이 0이면 DomainError(no_terrain_points).
    """
    buildings = context_report.get_buildings_in_extent(prepared)
    ex0, ey0, ex1, ey1 = non_rhino_utils.get_bbox(prepared.extent_ring)
    min_x, min_y, max_x, max_y = ex0, ey0, ex1, ey1
    for b in buildings:
        min_x, min_y, max_x, max_y = min(min_x, b.min_x), min(min_y, b.min_y), max(max_x, b.max_x), max(max_y, b.max_y)
    m = constants.TERRAIN_MARGIN
    min_x, min_y, max_x, max_y = min_x - m, min_y - m, max_x + m, max_y + m
    pts = {}

    def in_bounds(x, y):
        return min_x <= x <= max_x and min_y <= y <= max_y

    def add(x, y, z):
        if z is not None and in_bounds(x, y):
            pts[(round(x, 3), round(y, 3))] = (x, y, float(z))

    for f in prepared.context.get_features("terrain", "contour"):
        if f.value is None or f.geometry.get("type") != "LineString":
            continue
        for p in non_rhino_utils.get_resampled_ring(f.geometry["coordinates"], constants.TERRAIN_RESAMPLE, closed=False):
            add(p[0], p[1], f.value)
    grid_keys = set()   # 격자 지형(해외 AWS terrarium) 표고점 — 물가 칸이 호수 바닥 수심과 섞여 있다
    for f in prepared.context.get_features("terrain", "spot"):
        if f.value is not None and f.geometry.get("type") == "Point":
            x, y = float(f.geometry["coordinates"][0]), float(f.geometry["coordinates"][1])
            add(x, y, f.value)
            if f.source_id == constants.WATER_BLEND_SOURCE:
                grid_keys.add((round(x, 3), round(y, 3)))
    # 수면 안쪽 지형 점은 뺀다(하이드로 플래트닝) — 물가 높이가 땅 쪽 점에서만 나오게. 강 안 하상 표고점(성수 중랑천 4.2 m)·
    # 해외 지형 타일의 호수 바닥 수심(취리히 호수 물가 중앙값 400 m, 실제 수위 약 406 m)이 물가를 끌어내려 둑이 협곡처럼 깎였다.
    # 격자 지형(AWS terrarium, 원천 약 30 m)은 물가 바깥 한 칸도 수심과 섞여 있어 경계에서 WATER_BLEND_BUFFER 안 점도 뺀다(국내 등고선은 물가 등고선이 진짜라 그대로)
    polys = get_class_polygons(prepared)
    water_polys = [p for p in polys if constants.TERRAIN_CLASS_MESH.get(p[0], p[0]) == "water"]
    if water_polys:
        inside = non_rhino_utils.PolygonIndex([part for _cls, _name, parts, _still in water_polys for part in parts])
        before = len(pts)
        buffer = constants.WATER_BLEND_BUFFER
        pts = {k: v for k, v in pts.items() if not inside.contains(v[0], v[1]) and not (k in grid_keys and inside.is_near(v[0], v[1], buffer))}
        n_water = before - len(pts)
    else:
        n_water = 0
    n_input = len(pts)
    if not n_input:
        raise DomainError("no_terrain_points", tr("범위 안에 등고선과 표고점이 없습니다. 컨텍스트 DB 도엽을 확인하세요"))
    nearest = NearestXYZ(list(pts.values()), constants.CLASSIFY_GRID)
    for x, y in prepared.extent_ring:
        add(x, y, nearest.nearest_z(x, y))
    # 분류 폴리곤 경계 조밀화 — 수면만 WATER_EDGE_STEP(물가 높이). (예전: 도로·철도·녹지도 TERRAIN_RESAMPLE — 성수 fixture는 등고선·표고점이 689점뿐이라
    # (평지) 이 점이 없으면 범위 안 면 1,488개·도로면 124개로 분류가 무의미했다(job 1007-221623-027d).
    # 간격은 반경에 비례(R=500 4 m, R=1 km 8 m) — 폴리곤 수가 R²로 늘어 R=1 km에서 74,014점·148k면·분류 6.3 s였다(job 1007-225058)
    # ponytail: 그래도 점 수 ∝ R. 1 km 분류가 거슬리면 step ∝ R² 또는 범위 링 안(is_point_in_ring)만 넣기
    step_factor = max(1.0, float(prepared.radius) / constants.CONTEXT_RADIUS)
    for cls, _name, parts, _still in polys:
        if constants.TERRAIN_CLASS_MESH.get(cls, cls) != "water":   # 도로·철도·녹지 경계 점은 넣지 않는다 — Z = 최근접 등고선 점이라 도로 옆 지형이 계단처럼 울퉁불퉁했다(2026-11-08 사용자, 죽림리 301-3 구역 계단 테두리).
            continue         # 출력 메시는 3 m 격자를 따로 만들고 TIN은 높이만 읽으므로(2026-10-10 쿼드 메싱) 분류용 점이 필요 없다
        step = constants.WATER_EDGE_STEP * step_factor
        for part in parts:
            for ring in part:
                for p in non_rhino_utils.get_resampled_ring(ring, step):
                    # 범위 bbox 안만(건물 bbox로 넓힌 TIN 여유 구역은 등고선·표고점만) — 범위 밖 점에 최근접 탐색을 돌리지 않는다(하천 필지는 수 km)
                    if ex0 <= p[0] <= ex1 and ey0 <= p[1] <= ey1:
                        add(p[0], p[1], nearest.nearest_z(p[0], p[1]))
    counts = {"tin_input": n_input, "tin_points": len(pts), "tin_bounds": (min_x, min_y, max_x, max_y), "water_points_excluded": n_water,
              "struct_excluded": len(prepared.context.get_features("terrain", "spot_struct"))}
    return list(pts.values()), water_polys, counts


# [blender-cut]
def _get_closed_crv(ring):
    # type: (list) -> rg.PolylineCurve
    """로컬 링 [(x, y)] → Z=0 닫힌 PolylineCurve."""
    pts = [rg.Point3d(x, y, 0.0) for x, y in ring]
    return rg.PolylineCurve(pts + [pts[0]])


def _get_union_rings(rings, tol, counts):
    # type: (list, float, dict) -> list
    """겹치는 분류 링(로컬 m) → Curve.CreateBooleanUnion 외곽·구멍 링. 분류는 원래 폴리곤(index_grid)으로 하므로 경계만 바뀐다.
    파리 R=300: 도로 583링 → 252커브 0.6 s. 실패(None)하면 원래 링을 돌려준다."""
    if len(rings) < 2:
        return rings
    t = time.time()
    union = rg.Curve.CreateBooleanUnion(List[rg.Curve]([_get_closed_crv(r) for r in rings]), tol)
    counts["union_s"] = round(counts.get("union_s", 0.0) + time.time() - t, 3)
    if not union:
        counts["union_failed"] = counts.get("union_failed", 0) + 1
        return rings
    out = []
    for crv in union:
        ok, pl = crv.TryGetPolyline()
        if not ok:
            pl = crv.ToPolyline(tol, 0.0, 0.0, 0.0).ToPolyline()
        pts = [(p.X, p.Y) for p in pl]
        if len(pts) > 1 and pts[0] == pts[-1]:
            pts.pop()
        if len(pts) >= 3:
            out.append(pts)
    counts["union_rings"] = counts.get("union_rings", 0) + len(out)
    return out or rings


def _get_region_meshes(ext_ring, cut_rings, edge, counts, sub_rings=(), cdt=False):
    # type: (list, list, float, dict, list, bool) -> list
    """범위 평면 Brep 하나를 경계 커브(분류 폴리곤·대상지)로 면 분할 → Rhino 메싱(평면도 격자 — 안쪽 쿼드, 경계만 삼각형).
    sub_rings(인도 — 도로면 안)는 두 번째로, 첫 꼭짓점을 품은 면만 그 링들로 다시 나눈다 — 한 번에 넣으면 성수 R=1000 분할 12 → 33 s(2026-11-08).
    면끼리 모서리를 공유하므로 이웃 영역 경계 정점이 같다(용접하면 이음매 없음). 입력은 로컬 m. 출력은 Brep 면 순서의 Mesh 목록(Z=0).
    2026-10-10: 격자를 경계로 자르면 계단(분류) 또는 243 s(SplitWithProjectedPolylines 643 링) — 이 방법은 반경 500 m 2.6 s.
    cdt=True면 면 분할 없이 바로 제약 삼각분할(_get_cdt_region_meshes) — 해외(OSM) 도로·보행로 버퍼는 서로 겹쳐 큰 범위에서 Split이 오래 돌다 실패한다
    (2026-11-19 인스브루크 R=1000 사각형: Split 240 s 뒤 실패 → CDT, 결과 같음. 처음부터 CDT면 10 s. 파리 R=300: Split 5.1 s·CDT 1.7 s, 분류별 면적 1~3 % 안)."""
    tol = constants.GEOMETRY_TOLERANCE
    t = time.time()
    if cdt and cut_rings:
        regions = _get_cdt_region_meshes(ext_ring, list(cut_rings) + list(sub_rings), edge, counts)
        counts["split_s"] = round(time.time() - t, 3)
        return regions
    breps = rg.Brep.CreatePlanarBreps(_get_closed_crv(ext_ring), tol)
    if not breps:
        raise RuntimeError(tr("범위 평면을 만들지 못했습니다"))
    brep = breps[0]
    split = brep.Faces[0].Split(List[rg.Curve]([_get_closed_crv(r) for r in cut_rings]), tol) if cut_rings else None
    if split is None and cut_rings:   # 겹친·걸친 분류 경계에서 실패한다 — 노딩한 선분으로 제약 삼각분할(서울 팩 청계천·창릉천 R=500: 범위 전체가 한 분류였다)
        counts["region_split_failed"] = True
        regions = _get_cdt_region_meshes(ext_ring, list(cut_rings) + list(sub_rings), edge, counts)
        counts["split_s"] = round(time.time() - t, 3)
        return regions
    brep = split or brep
    if sub_rings:
        hits = {}
        boxes = [brep.Faces[i].GetBoundingBox(True) for i in range(brep.Faces.Count)]
        for ring in sub_rings:
            x, y = ring[0]
            for i, box in enumerate(boxes):
                if box.Min.X <= x <= box.Max.X and box.Min.Y <= y <= box.Max.Y:
                    ok, u, v = brep.Faces[i].ClosestPoint(rg.Point3d(x, y, 0.0))
                    if ok and brep.Faces[i].IsPointOnFace(u, v) == rg.PointFaceRelation.Interior:
                        hits.setdefault(i, []).append(_get_closed_crv(ring))
                        break
        for i in sorted(hits, reverse=True):   # 뒤 면부터 — 나눈 조각이 앞 면 번호를 밀지 않게
            piece = brep.Faces[i].Split(List[rg.Curve](hits[i]), tol)
            if piece is None:
                counts["sub_split_failed"] = counts.get("sub_split_failed", 0) + 1
            else:
                brep = piece
    counts["regions"] = brep.Faces.Count
    counts["split_s"] = round(time.time() - t, 3)
    mp = rg.MeshingParameters()
    mp.SimplePlanes = False                  # 평면도 격자로 — 기본(True)은 평면을 긴 삼각형 몇 개로 끝낸다
    mp.MaximumEdgeLength = edge
    mp.MinimumEdgeLength = 0.0001
    mp.GridAspectRatio = 1.0                 # 정사각 칸
    mp.GridAngle = 0.0
    mp.RefineGrid = False
    mp.JaggedSeams = False
    mp.Tolerance = 0.0
    return list(rg.Mesh.CreateFromBrep(brep, mp) or [])


def _get_cdt_region_meshes(ext_ring, cut_rings, edge, counts):
    # type: (list, list, float, dict) -> list
    """면 분할이 실패할 때의 영역 메시 — 범위 링 + 분류 링을 노딩(non_rhino_utils.get_noded_segments)해 제약선으로, 범위 안 edge 간격 격자점을
    안쪽 점으로 넣어 Mesh.CreateFromTessellation(제약 들로네) → 범위 밖 삼각형을 버리고 제약선으로 나뉜 영역마다 Mesh 하나(Z=0).
    영역끼리 경계 정점을 공유한다(용접하면 이음매 없음). 경계 근처는 삼각형, 안쪽은 격자 간격 — Split판(안쪽 쿼드)과 밀도가 비슷하다."""
    x0, y0, x1, y1 = non_rhino_utils.get_bbox(ext_ring)
    rings = [ext_ring] + [r for r in cut_rings if non_rhino_utils.get_bbox(r)[2] >= x0 and non_rhino_utils.get_bbox(r)[0] <= x1
                          and non_rhino_utils.get_bbox(r)[3] >= y0 and non_rhino_utils.get_bbox(r)[1] <= y1]
    segments = non_rhino_utils.get_noded_segments(rings, constants.GEOMETRY_TOLERANCE)
    keep = {}
    for a, b in segments:
        keep[a] = keep[b] = True
    near = non_rhino_utils.PolygonIndex([[[a, b]] for a, b in segments])   # 선분 근처 격자점은 빼서 가는 삼각형을 줄인다
    loose = []
    for i in range(int(math.ceil((x1 - x0) / edge)) + 1):
        for j in range(int(math.ceil((y1 - y0) / edge)) + 1):
            x, y = x0 + (i + 0.5) * edge, y0 + (j + 0.5) * edge
            if non_rhino_utils.is_point_in_ring(x, y, ext_ring) and not near.is_near(x, y, 0.3 * edge):
                loose.append((x, y))
    pts = List[rg.Point3d]([rg.Point3d(x, y, 0.0) for x, y in list(keep) + loose])
    lines = List[List[rg.Point3d]]([List[rg.Point3d]([rg.Point3d(a[0], a[1], 0.0), rg.Point3d(b[0], b[1], 0.0)]) for a, b in segments])
    mesh = rg.Mesh.CreateFromTessellation(pts, lines, rg.Plane.WorldXY, False)
    if mesh is None or mesh.Faces.Count == 0:
        raise RuntimeError(tr("범위 평면을 만들지 못했습니다"))
    verts, faces = _get_mesh_faces(mesh)
    out = []
    for group in non_rhino_utils.get_split_triangles(verts, faces, segments, constants.GEOMETRY_TOLERANCE):
        a, b, c = (verts[i] for i in faces[group[0]][:3])
        if not non_rhino_utils.is_point_in_ring((a[0] + b[0] + c[0]) / 3.0, (a[1] + b[1] + c[1]) / 3.0, ext_ring):
            continue   # 제약 들로네는 점들의 볼록 껍질을 다 덮는다 — 범위 밖 영역
        used = sorted({i for f in group for i in faces[f]})
        remap = {v: k for k, v in enumerate(used)}
        out.append(_get_rhino_mesh([(verts[v][0], verts[v][1], 0.0) for v in used], [tuple(remap[i] for i in faces[f]) for f in group]))
    counts["regions"] = len(out)
    counts["region_fallback"] = "cdt"
    return out


def _drape(meshes, tin):
    # type: (list, rg.Mesh) -> None
    """메시들 정점 Z = TIN 수직 투영(전부 한 번에). TIN 밖 점은 최근접 TIN 정점 Z. 같은 XY는 같은 Z라 용접 뒤에도 이음매가 없다."""
    top = tin.GetBoundingBox(True).Max.Z + 100.0
    pts, owners = [], []
    for m_index, mesh in enumerate(meshes):
        mesh.Vertices.UseDoublePrecisionVertices = True
        for k, v in enumerate(mesh.Vertices.ToPoint3dArray()):
            pts.append(rg.Point3d(v.X, v.Y, top))
            owners.append((m_index, k))
    out, indices = _project_to_mesh(tin, pts)
    zs = [None] * len(pts)
    for pt, i in zip(out, indices):
        if zs[i] is None or pt.Z > zs[i]:
            zs[i] = pt.Z
    missing = [i for i, z in enumerate(zs) if z is None]
    if missing:
        nearest = NearestXYZ([(v.X, v.Y, v.Z) for v in tin.Vertices.ToPoint3dArray()], constants.CLASSIFY_GRID)
        for i in missing:
            zs[i] = nearest.nearest_z(pts[i].X, pts[i].Y) or 0.0
    for (m_index, k), p, z in zip(owners, pts, zs):
        meshes[m_index].Vertices.SetVertex(k, p.X, p.Y, z)
    return len(missing)


def _smooth_ground(meshes, prepared, edge, levels, counts):
    # type: (list, object, float, list, dict) -> None
    """TIN 높이를 입힌 분류 영역 메시(수면 빼고)를 등고선 고정 다듬기(non_rhino_utils.get_smoothed_z) — TIN 삼각형 면의 꺾임을 편다.
    정점은 좌표로 묶어 영역 경계가 같이 움직인다. 고정: 원본 등고선·표고점에서 TERRAIN_SMOOTH_FIX × 격자 칸 안,
    영역 바깥 테두리(한 면만 쓰는 변 — 범위 경계·물가·평탄화 대상지 둘레). XY는 그대로, Z만 바꾼다."""
    t = time.time()
    index, xy, zs, owners, edge_use = {}, [], [], [], {}
    for m_index, mesh in enumerate(meshes):
        verts, faces = _get_mesh_faces(mesh)
        ids = []
        for k, (x, y, z) in enumerate(verts):
            key = (round(x, 4), round(y, 4))
            i = index.get(key)
            if i is None:
                i = index[key] = len(xy)
                xy.append((x, y))
                zs.append(z)
            ids.append(i)
            owners.append((m_index, k, x, y, i))
        for face in faces:
            g = [ids[v] for v in face]
            for a in range(len(g)):
                p, q = g[a], g[(a + 1) % len(g)]
                if p != q:
                    key = (p, q) if p < q else (q, p)
                    edge_use[key] = edge_use.get(key, 0) + 1
    neighbors = [[] for _ in xy]
    fixed = [False] * len(xy)
    for (p, q), n in edge_use.items():
        neighbors[p].append(q)
        neighbors[q].append(p)
        if n == 1:
            fixed[p] = fixed[q] = True
    ox, oy = float(prepared.origin[0]), float(prepared.origin[1])
    lines = []
    for f in prepared.context.get_features("terrain", "contour"):
        if f.geometry.get("type") == "LineString":
            pts = [(c[0] - ox, c[1] - oy) for c in f.geometry["coordinates"]]
            lines += [[[a, b]] for a, b in zip(pts, pts[1:])]
    for f in prepared.context.get_features("terrain", "spot"):
        if f.geometry.get("type") == "Point":
            p = (f.geometry["coordinates"][0] - ox, f.geometry["coordinates"][1] - oy)
            lines.append([[p, p]])
    near = non_rhino_utils.PolygonIndex(lines)
    radius = constants.TERRAIN_SMOOTH_FIX * edge
    for i, (x, y) in enumerate(xy):
        if not fixed[i] and near.is_near(x, y, radius):
            fixed[i] = True
    new = non_rhino_utils.get_smoothed_z(zs, neighbors, fixed, levels, constants.TERRAIN_SMOOTH_ITERATIONS)
    for m_index, k, x, y, i in owners:
        if new[i] != zs[i]:
            meshes[m_index].Vertices.SetVertex(k, x, y, new[i])
    counts.update(smooth_vertices=len(xy), smooth_fixed=sum(fixed), smooth_s=round(time.time() - t, 3))


def _join(meshes):
    # type: (list) -> rg.Mesh
    """메시들을 하나로 + 같은 정점 용접 + 법선. 비어 있으면 빈 Mesh."""
    joined = rg.Mesh()
    joined.Vertices.UseDoublePrecisionVertices = True
    for mesh in meshes:
        joined.Append(mesh)
    if joined.Vertices.Count:
        joined.Vertices.CombineIdentical(True, True)
        joined.Compact()
        joined.Normals.ComputeNormals()
    return joined


def _get_mesh_faces(mesh):
    # type: (rg.Mesh) -> tuple
    """(정점 [(x,y,z)], 면 [(a,b,c) 또는 (a,b,c,d)]) — .NET 호출을 면마다 하지 않게 한 번에(job 1007-221823-c0aa: 면마다 호출 2분)."""
    verts = [(p.X, p.Y, p.Z) for p in mesh.Vertices.ToPoint3dArray()]
    flat = list(mesh.Faces.ToIntArray(False))
    faces = []
    for i in range(0, len(flat), 4):
        a, b, c, d = flat[i], flat[i + 1], flat[i + 2], flat[i + 3]
        faces.append((a, b, c) if c == d else (a, b, c, d))
    return verts, faces


def _get_site_level(mesh, rings, how):
    # type: (rg.Mesh, list, str) -> float
    """평탄화 높이 — 대상지 경계(로컬 m)를 격자 간격으로 조밀화한 점의 자연 지반 Z의 평균|최저|최고."""
    pts = []
    for ring in rings:
        pts += [rg.Point3d(x, y, 1e5) for x, y in non_rhino_utils.get_resampled_ring(ring, constants.TERRAIN_GRID, True)]
    out, _indices = _project_to_mesh(mesh, pts)
    zs = [pt.Z for pt in out]
    if not zs:
        raise RuntimeError(tr("대상지 경계에서 지반 높이를 읽지 못했습니다"))
    return min(zs) if how == "min" else max(zs) if how == "max" else sum(zs) / len(zs)


def _get_site_wall(site_mesh, level, step=0.0, tin=None):
    # type: (rg.Mesh, float, float, object) -> rg.Mesh
    """평탄면과 주변 지반 사이 수직 벽(옹벽 자리). 대상지 원지형 메시의 바깥 경계(GetNakedEdges) 정점을 그대로 쓴다 —
    윗선 = 주변 지형 경계와 같은 정점(분할 Brep이 모서리를 공유), 아랫선 = 같은 XY의 평탄 높이 → 틈이 생길 수 없다.
    step > 0(계단 지형)이면 윗선을 주변 계단 단 높이로(get_stepped_edges — 주변 지형과 같은 tin).
    2026-10-10: 경계를 3 m마다 다시 뽑은 점으로 만들었더니 정점이 어긋나고 모서리를 건너뛰어 틈이 보였다(사용자 지적)."""
    wall = rg.Mesh()
    for polyline in site_mesh.GetNakedEdges() or []:
        pts = list(polyline)
        if len(pts) > 1 and pts[0].DistanceTo(pts[-1]) < 1e-9:
            pts = pts[:-1]
        n = len(pts)
        for k in range(n):
            p, q = pts[k], pts[(k + 1) % n]
            for a, b in non_rhino_utils.get_stepped_edges((p.X, p.Y, p.Z), (q.X, q.Y, q.Z), step, tin):
                da, db = abs(a[2] - level) > 1e-4, abs(b[2] - level) > 1e-4
                if not da and not db:
                    continue
                base = wall.Vertices.Count
                wall.Vertices.Add(a[0], a[1], level)
                wall.Vertices.Add(b[0], b[1], level)
                if da and db:
                    wall.Vertices.Add(b[0], b[1], b[2])
                    wall.Vertices.Add(a[0], a[1], a[2])
                    wall.Faces.AddFace(base, base + 1, base + 2, base + 3)
                elif db:
                    wall.Vertices.Add(b[0], b[1], b[2])
                    wall.Faces.AddFace(base, base + 1, base + 2)
                else:
                    wall.Vertices.Add(a[0], a[1], a[2])
                    wall.Faces.AddFace(base, base + 1, base + 2)
    wall.Vertices.UseDoublePrecisionVertices = True
    wall.Vertices.CombineIdentical(True, True)
    wall.Compact()
    wall.Normals.ComputeNormals()
    return wall


def _get_stepped(mesh, step, tin=None):
    # type: (rg.Mesh, float, object) -> rg.Mesh
    """메시 → 계단 지형 메시(non_rhino_utils.get_stepped_mesh). 다시 용접하지 않는다 — 벽과 단 면 정점을 따로 둬야 모서리가 선다.
    tin(TinProfile)이 있으면 단 경계를 3 m 격자 변 보간 대신 TIN 단면에서 찾는다(평평한 TIN 삼각형 위 격자 톱니 방지)."""
    return _get_rhino_mesh(*non_rhino_utils.get_stepped_mesh(*_get_mesh_faces(mesh), step=step, tin=tin))


def _get_rhino_mesh(verts, faces):
    # type: (list, list) -> rg.Mesh
    """(정점 [(x,y,z)], 면 [3·4각형]) → Mesh(배정밀도 정점, 법선 계산)."""
    out = rg.Mesh()
    out.Vertices.UseDoublePrecisionVertices = True
    out.Vertices.AddVertices(List[rg.Point3d]([rg.Point3d(*v) for v in verts]))
    out.Faces.AddFaces(List[rg.MeshFace]([rg.MeshFace(*f) for f in faces]))
    out.Normals.ComputeNormals()
    return out


def build_terrain(prepared):
    # type: (object) -> tuple
    """TIN(보간용) → 범위 평면을 분류·대상지 경계로 면 분할 → 쿼드 위주 메싱 → TIN 높이 입히기 → 분류별 메시 (code_map §5.1~§5.4).

    입력: Prepared(세계좌표). options.flatten_site·flatten_level(mean|min|max)·site_output(mesh|curve) — 대상지 처리는 lots·area만.
          options.terrain_step(m, 0 = 매끈) — 지반 메시를 계단형으로(평탄면·원지형 사본은 그대로, 경계 벽 윗선은 계단에 맞춘다).
    처리: get_tin_points → Mesh.CreateFromTessellation(보간에만 — 들로네 삼각형은 내보내지 않는다)
          → _get_region_meshes(범위 링, 범위와 겹치는 분류 폴리곤 링 + 대상지 링) — 경계는 원래 선 그대로, 안쪽은 TERRAIN_GRID m 쿼드
          → 영역마다 안쪽 한 점으로 분류(TERRAIN_CLASS_PRIORITY 순 PIP)·대상지 여부 → _drape(TIN 수직 투영) → 분류별로 용접
          → 수면(고인 물 평면, 흐르는 물은 물가를 따라 기운다 — get_water_surface) + WATER_LIFT, 물가 정점 = 수위 → 대상지: 바닥 메시 출력(site_output=mesh)이나 평탄화면 따로 떼어
            평탄면(site_ground, Z = 경계 자연 지반 mean|min|max)·경계 벽(site_wall)·원지형 사본(site_original, 숨김 레이어).
    출력: ``(meshes, tris_world, counts)``. meshes = {"all": 건물 투영용 최종 지반, "terrain"|"water"|"road"|"green"|"rail"|"site_ground"|"site_wall"|"site_original"}.
          tris_world = 세계좌표 TIN 삼각형 [((x,y,z)×3, "terrain"|"outside")] — 평탄화 전 자연 지형(시트 12·13, sheet_svg가 outside를 거른다).
    """
    origin = prepared.origin
    ox, oy = float(origin[0]), float(origin[1])
    options = prepared.request.get("options") or {}
    points, water_polys, counts = get_tin_points(prepared)

    t = time.time()
    local_pts = get_local_pts(points, origin)
    tin = rg.Mesh.CreateFromTessellation(local_pts, List[List[rg.Point3d]](), rg.Plane.WorldXY, False)
    if tin is None or tin.Faces.Count == 0:
        raise RuntimeError(tr("지형 TIN 생성 실패 — 입력점 {0}", len(points)))
    # 같은 높이 등고선끼리 이은 평평한 삼각형(골짜기 바닥·꼭대기)에 점을 더해 다시 — 계단 단 테두리가 원본 등고선을 따른다(non_rhino_utils.get_flat_fill_points)
    levels = sorted({float(f.value) for f in prepared.context.get_features("terrain", "contour") if f.value is not None})
    fill = non_rhino_utils.get_flat_fill_points(*_get_mesh_faces(tin), levels=levels)
    if fill:
        tin = rg.Mesh.CreateFromTessellation(local_pts + [rg.Point3d(*p) for p in fill], List[List[rg.Point3d]](), rg.Plane.WorldXY, False)
    counts["flat_fill_points"] = len(fill)
    tin.Vertices.UseDoublePrecisionVertices = True
    counts["tin_s"] = round(time.time() - t, 3)
    counts["tin_faces"] = tin.Faces.Count

    # 시트용 자연 지형 삼각형 = TIN
    verts, faces = _get_mesh_faces(tin)
    ext_ring = prepared.extent_ring
    wx0, wy0, wx1, wy1 = non_rhino_utils.get_bbox(ext_ring)
    tris = []
    for f in faces:
        a, b, c = f[0], f[1], f[2]
        x = (verts[a][0] + verts[b][0] + verts[c][0]) / 3.0 + ox
        y = (verts[a][1] + verts[b][1] + verts[c][1]) / 3.0 + oy
        inside = wx0 <= x <= wx1 and wy0 <= y <= wy1 and non_rhino_utils.is_point_in_ring(x, y, ext_ring)
        tris.append(((verts[a][0] + ox, verts[a][1] + oy, verts[a][2]), (verts[b][0] + ox, verts[b][1] + oy, verts[b][2]),
                     (verts[c][0] + ox, verts[c][1] + oy, verts[c][2]), "terrain" if inside else "outside"))

    # 경계 커브 — 범위와 겹치는 분류 폴리곤 링 전부 + 대상지 링
    polys = get_class_polygons(prepared)
    index_grid = non_rhino_utils.GridIndex(constants.CLASSIFY_GRID)
    cut_rings, class_rings, sub_rings = [], {}, []
    for index, (cls, _name, parts, _still) in enumerate(polys):
        prio = constants.TERRAIN_CLASS_PRIORITY.index(cls)
        for part in parts:
            if not part:
                continue
            index_grid.add(non_rhino_utils.get_bbox(part[0]), (prio, index, part))
            for ring in part:
                r0, s0, r1, s1 = non_rhino_utils.get_bbox(ring)
                if r1 >= wx0 and r0 <= wx1 and s1 >= wy0 and s0 <= wy1:
                    class_rings.setdefault(cls, []).append([(x - ox, y - oy) for x, y in ring])
    for cls, rings in class_rings.items():   # OSM 도로면 버퍼는 서로 겹쳐 그대로 넣으면 면 분할이 실패한다(파리 R=300 583링 16 s 뒤 실패, 2026-10-22) — 합집합 외곽으로
        if cls == "sidewalk":   # 인도 테두리는 도로경계·이웃 인도와 겹친다 — 조금 들여 겹침만 피하고(분류는 원래 면 PIP) 도로면만 두 번째로 나눈다
            sub_rings = [non_rhino_utils.get_inset_ring(ring, constants.SIDEWALK_SPLIT_INSET) for ring in rings]
            continue
        cut_rings += _get_union_rings(rings, constants.GEOMETRY_TOLERANCE, counts) if cls in constants.TERRAIN_UNION_CLASSES else rings
    mode = getattr(prepared, "mode", "lots")
    site_world = getattr(prepared, "site_rings", None) or []
    flatten = bool(options.get("flatten_site")) and mode in ("lots", "area") and bool(site_world)
    site_mesh_out = options.get("site_output") == "mesh" and mode in ("lots", "area") and bool(site_world)
    separate_site = flatten   # 평평하게는 대상지 땅을 통째로 뗀다(도로까지 같은 높이로)
    site_cut = site_mesh_out and not flatten   # 면 출력은 대상지 안 지형·녹지만 대상지 면으로 — 도로·철도·수면은 그대로(2026-11-08 사용자)
    site_local = [[(x - ox, y - oy) for x, y in ring] for ring in site_world] if (separate_site or site_cut) else []
    cut_rings += site_local   # 대상지 경계를 제약선으로 — 면이 경계에서 나뉜다

    t = time.time()
    edge = max(constants.TERRAIN_GRID, math.sqrt((wx1 - wx0) * (wy1 - wy0) / float(constants.TERRAIN_GRID_MAX_FACES)))
    counts["mesh_edge"] = round(edge, 2)
    osm = any(getattr(s, "source_id", "") in constants.GLOBAL_SOURCE_IDS for s in getattr(prepared, "sources", None) or [])   # 해외·OSM 모드 — 겹친 버퍼라 바로 CDT
    regions = _get_region_meshes([(x - ox, y - oy) for x, y in ext_ring], cut_rings, edge, counts, sub_rings, cdt=osm)
    counts["mesh_s"] = round(time.time() - t - counts["split_s"], 3)

    # 영역 분류 — 영역 안쪽 한 점(첫 면 중심)
    t = time.time()
    buckets = {}
    water_regions = {}
    for mesh in regions:
        if mesh is None or mesh.Faces.Count == 0:
            continue
        c = mesh.Faces.GetFaceCenter(0)
        x, y = c.X + ox, c.Y + oy
        if separate_site and any(non_rhino_utils.is_point_in_ring(c.X, c.Y, ring) for ring in site_local):
            buckets.setdefault("site", []).append(mesh)
            continue
        best = None
        for prio, index, part in index_grid.query(x, y):
            if (best is None or prio < best[0]) and non_rhino_utils.is_point_in_polygon(x, y, part):
                best = (prio, index)
                if prio == 0:
                    break
        cls = constants.TERRAIN_CLASS_PRIORITY[best[0]] if best else "terrain"
        cls = constants.TERRAIN_CLASS_MESH.get(cls, cls)
        if site_cut and cls in SITE_CUT_CLASSES and any(non_rhino_utils.is_point_in_ring(c.X, c.Y, ring) for ring in site_local):
            cls = SITE_CUT_CLASSES[cls]   # 대상지 안 지형·녹지 — 물가 비탈·계단은 원래 분류와 똑같이 거친 뒤 대상지 면이 된다
        buckets.setdefault(cls, []).append(mesh)
        if cls == "water":
            water_regions.setdefault(best[1], []).append(mesh)
    counts["classify_s"] = round(time.time() - t, 3)
    t = time.time()
    counts["drape_missing"] = _drape([m for group in buckets.values() for m in group], tin)
    counts["drape_s"] = round(time.time() - t, 3)
    # 매끈한 지형만 다듬는다 — 계단은 보정한 TIN을 그대로 잘라야 단 테두리가 원본 등고선에 붙는다(성북동 계단 5 m: 원본 0.5 m 이내 다듬기 없이 63 %·다듬으면 55 %).
    # 원본 등고선이 있을 때만(국내) — 격자 지형(해외)은 고정할 선이 없다
    if levels and not float(options.get("terrain_step") or 0) > 0:
        _smooth_ground([m for cls, group in buckets.items() if cls != "water" for m in group], prepared, edge, levels, counts)

    meshes = {}
    for cls in GROUND_CLASSES:
        if buckets.get(cls):
            meshes[cls] = _join(buckets[cls])
    # 수면 — 고인 물은 평평하게, 흐르는 물은 물가를 따라 기울게(non_rhino_utils.get_water_surface) + WATER_LIFT, 물가 정점 = 수위
    order = sorted(water_regions)
    water_bodies = []
    if order:
        raw = [_join(water_regions[i]) for i in order]
        draped = [_get_mesh_faces(m) for m in raw]
        surfaces, levels = non_rhino_utils.get_water_surface(
            draped, [polys[i][3] for i in order], [(x - ox, y - oy) for x, y in ext_ring],
            constants.WATER_SHORE_WINDOW, constants.WATER_MAX_GRADE, constants.WATER_SURFACE_CELL)
        for mesh, verts in zip(raw, surfaces):   # 높이를 먼저 맞춘 뒤 잇는다 — 도엽 이음매 정점이 같은 높이라야 용접된다
            for k, (x, y, z) in enumerate(verts):
                mesh.Vertices.SetVertex(k, x, y, z + constants.WATER_LIFT)
        meshes["water"] = _get_rhino_mesh(*non_rhino_utils.get_welded_mesh(*_get_mesh_faces(_join(raw)), tol=constants.MESH_WELD))   # 조각 이음매를 한 정점으로
        water_bodies = [{"name": polys[i][1], "still": polys[i][3], "level": round(low, 2), "level_max": round(high, 2), "faces": m.Faces.Count}
                        for i, m, (low, high) in zip(order, raw, levels)]
        shore = non_rhino_utils.WaterShore(_get_mesh_faces(meshes["water"]))   # 물가선 = 수위 — 지형·도로가 물가에서 비탈로 오른다
        for cls in GROUND_CLASSES:
            if cls in meshes:
                mesh = meshes[cls]
                points = mesh.Vertices.ToPoint3dArray()
                fitted = non_rhino_utils.get_shore_fitted([(v.X, v.Y, v.Z) for v in points], shore)   # 물가선 = 수위, WATER_SHORE_FALLOFF 안은 비탈로
                for k, (v, (x, y, z)) in enumerate(zip(points, fitted)):
                    if z != v.Z:
                        mesh.Vertices.SetVertex(k, x, y, z)
                mesh.Normals.ComputeNormals()
    counts["water_bodies"] = water_bodies
    step = float(options.get("terrain_step") or 0)
    profile = None
    if step > 0:
        t = time.time()
        profile = non_rhino_utils.TinProfile(*_get_mesh_faces(tin), cell=constants.TERRAIN_PROFILE_CELL)
        for cls in GROUND_CLASSES + ("water",):
            if cls in meshes:   # 수면은 TIN과 따로 정한 높이 — 정점 보간
                meshes[cls] = _get_stepped(meshes[cls], step, None if cls == "water" else profile)
        counts.update(terrain_step=step, step_s=round(time.time() - t, 3))
    elif "road" in meshes and constants.CURB_HEIGHT > 0 and get_detail(prepared, "detail_curb"):   # 차도를 연석 높이만큼 내리고 옆면 — ponytail: 계단 지형은 단 벽이 메시 안 경계라 연석을 세우지 않는다
        road, walls = non_rhino_utils.get_curb(_get_mesh_faces(meshes["road"]), [(x - ox, y - oy) for x, y in ext_ring], constants.CURB_HEIGHT)
        meshes["road"] = _get_rhino_mesh(*road)
        if walls[1]:
            meshes["curb"] = _get_rhino_mesh(*walls)
        counts.update(curb_height=constants.CURB_HEIGHT, curb_faces=len(walls[1]))

    # 대상지 — 면 출력: 대상지 안 지형·녹지 = 대상지 면(Site::ground), 같은 모양의 원래 지형·녹지는 꺼 둔 레이어(Site::original 몫)에 — 겹치지 않는다 /
    # 평평하게: 평탄면 + 벽 + 원지형 사본(숨김)
    if site_cut:
        originals = {SITE_ORIGINAL_CLASSES[cls]: meshes.pop(cls) for cls in SITE_CUT_CLASSES.values() if cls in meshes}
        if originals:
            meshes["site_ground"] = _join([m.DuplicateMesh() for m in originals.values()])
            meshes.update(originals)   # 원래 지형·녹지 — 꺼 둔 Site::original
            counts["site_output"] = "mesh"
    ground_parts = [meshes[cls] for cls in ("terrain", "sidewalk", "road", "green", "rail") if cls in meshes]
    if site_cut and "site_ground" in meshes:
        ground_parts.append(meshes["site_ground"])
    if buckets.get("site"):
        site_in = _join(buckets["site"])
        if flatten:
            level = _get_site_level(tin, site_local, options.get("flatten_level") or "mean")
            flat = site_in.DuplicateMesh()
            for k in range(flat.Vertices.Count):
                v = flat.Vertices.Point3dAt(k)
                flat.Vertices.SetVertex(k, v.X, v.Y, level)
            flat.Normals.ComputeNormals()
            meshes.update(site_ground=flat, site_wall=_get_site_wall(site_in, level, step, profile), site_original=site_in)
            counts.update(site_level=round(level, 2), site_level_how=options.get("flatten_level") or "mean")
        else:
            meshes["site_ground"] = _get_stepped(site_in, step, profile) if step > 0 else site_in
        counts["site_output"] = "mesh" if site_mesh_out else "flatten_only"
        ground_parts.append(meshes["site_ground"])
    meshes["all"] = _join([m.DuplicateMesh() for m in ground_parts])
    clip = get_clip_ring(prepared) if options.get("terrain_block") else None
    if clip is not None:   # 지형을 바닥까지 채우기 — 윗면(분류별 + 수면 + 대상지) 범위 경계에서 바닥까지 옆면·바닥면
        t = time.time()
        tops = [_get_mesh_faces(meshes[k]) for k in GROUND_CLASSES + ("water", "site_ground") if k in meshes]
        base = non_rhino_utils.get_block_base(min(v[2] for verts_, _f in tops for v in verts_), clip)
        block = non_rhino_utils.get_block_skirt(tops, [(x - ox, y - oy) for x, y in clip], base)
        if block[1]:
            meshes["block"] = _get_rhino_mesh(*block)
        counts.update(block_base=base, block_s=round(time.time() - t, 3))
    if "water" in meshes:   # 남은 수면 단차(보·댐·평탄화 대상지)를 세로 벽으로 막아 지형에 붙인다 — 용접하지 않는다(모서리 음영이 뭉개진다)
        walls = non_rhino_utils.get_water_walls(_get_mesh_faces(meshes["water"]),
                                                [_get_mesh_faces(meshes[k]) for k in GROUND_CLASSES + ("site_ground",) if k in meshes])
        if walls[1]:
            wall_mesh = _get_rhino_mesh(*walls)
            if "terrain" in meshes:
                meshes["terrain"].Append(wall_mesh)
                meshes["terrain"].Normals.ComputeNormals()
            else:
                meshes["terrain"] = wall_mesh
        counts["water_walls"] = len(walls[1])
    counts["faces"] = sum(m.Faces.Count for k, m in meshes.items() if k in GROUND_CLASSES + ("site_ground",))
    counts["quads"] = sum(m.Faces.QuadCount for k, m in meshes.items() if k in GROUND_CLASSES + ("site_ground",))
    counts["faces_by_class"] = {k: m.Faces.Count for k, m in meshes.items() if k != "all"}
    return meshes, tris, counts


def _get_terrain_items(prepared, meshes, counts):
    # type: (object, dict, dict) -> list
    """분류별 메시 + 구조물 위 표고점 → BakeItem(code_map §7.1 UserString). options.geometry_type = brep면 메시를 Brep으로."""
    as_brep = (prepared.request.get("options") or {}).get("geometry_type") == "brep"
    items = []
    for cls, mesh in meshes.items():
        if cls == "all":
            continue
        if cls == "terrain":
            attrs = {"SRC": TOPO_SOURCE_ID, "RESAMPLE_M": "%g" % constants.TERRAIN_RESAMPLE,
                     "N_POINTS": str(counts["tin_points"]), "N_STRUCT_EXCLUDED": str(counts["struct_excluded"])}
        elif cls == "water":
            bodies = counts["water_bodies"]
            attrs = {"NAME": "; ".join(b["name"] for b in bodies),
                     "LEVEL_M": "; ".join("%.2f" % b["level"] if b["level_max"] - b["level"] < 0.01 else "%.2f~%.2f" % (b["level"], b["level_max"]) for b in bodies),
                     "LEVEL_SRC": "; ".join("terrain_min" if b["still"] else "shore_smoothed" for b in bodies)}
        elif cls == "green":
            attrs = {"KIND": "field|park|forest"}
        elif cls == "rail":
            attrs = {"KIND": "surface", "SRC": TOPO_SOURCE_ID}
        elif cls == "curb":
            attrs = {"KIND": "curb", "HEIGHT_M": "%g" % counts["curb_height"]}
        elif cls == "block":
            attrs = {"KIND": "block", "BASE_M": "%g" % counts["block_base"]}
        elif cls.startswith("site_"):
            flat = "site_level" in counts
            attrs = {"KIND": {"site_ground": "flattened" if flat else "natural", "site_wall": "edge_wall", "site_original": "natural", "site_natural_terrain": "natural", "site_natural_green": "natural"}[cls]}
            if flat:
                attrs.update(LEVEL_M="%.2f" % counts["site_level"], LEVEL_SRC="site_edge_%s" % counts["site_level_how"])
        else:
            attrs = {"SRC": TOPO_SOURCE_ID}
        if cls == "site_ground":   # 바닥 메시 출력이면 대상지 색(CTX::Site::ground), 평탄화만이면 지형 색
            layer = "Site::ground" if counts.get("site_output") == "mesh" else "Terrain::site_flat"
        else:
            layer = SITE_LAYERS.get(cls) or CLASS_LAYERS[cls]
        geometry = mesh
        if as_brep:
            geometry = get_mesh_brep(mesh)
            if geometry is None:   # 변환 실패면 그 분류만 메시로 남긴다
                geometry = mesh
                counts.setdefault("brep_failed", []).append(cls)
        items.append(BakeItem(_layer(layer), geometry, attrs))
    min_x, min_y, max_x, max_y = counts["tin_bounds"]
    for f in prepared.context.get_features("terrain", "spot_struct"):
        x, y = float(f.geometry["coordinates"][0]), float(f.geometry["coordinates"][1])
        if f.value is not None and min_x <= x <= max_x and min_y <= y <= max_y:
            items.append(BakeItem(_layer("Terrain::struct_pts"), rg.Point(get_local_pts([(x, y)], prepared.origin, float(f.value))[0]),
                                  {"SRC": TOPO_SOURCE_ID, "ELEV_M": "%g" % f.value, "KIND": "spot_struct"}))
    for layer, line, z, kind in get_contour_lines(prepared):   # 등고선 커브(표고 높이) — 지형 메시와 같은 로컬 좌표
        items.append(BakeItem(_layer(layer), rg.PolylineCurve(get_local_pts(line, prepared.origin, z)),
                              {"SRC": TOPO_SOURCE_ID, "ELEV_M": "%g" % z, "KIND": layer.rpartition("::")[2], "GUBUN": kind}, "%g" % z))
    return items


# ── 건물 ───────────────────────────────────────────────────

def _project_to_mesh(mesh, pts):
    # type: (rg.Mesh, list) -> tuple
    """Intersection.ProjectPointsToMeshesEx 1회 → (투영점 목록, 입력 인덱스 목록). 출력은 입력과 1:1이 아니다
    (빗나간 점 소실·다중 적중 중복 — 벤치 14,768 → 14,241) — indices로 동을 되찾는다. pythonnet은 out 인자를 반환 튜플로 준다."""
    direction, tol = rg.Vector3d(0, 0, -1), constants.GEOMETRY_TOLERANCE
    try:
        result = Intersection.ProjectPointsToMeshesEx([mesh], pts, direction, tol)
    except TypeError:   # out 인자를 자리로 요구하는 바인딩
        result = Intersection.ProjectPointsToMeshesEx([mesh], pts, direction, tol, None)
    if isinstance(result, tuple):
        out, indices = result
    else:   # out 인자가 반환되지 않는 바인딩이면 1:1로 간주할 수 없다 — 빈 결과로 폴백 ①에 맡긴다
        out, indices = [], []
    return list(out or []), list(indices or [])
# [/blender-cut]


def get_building_attrs(b, height_src):
    # type: (object, str) -> dict
    """CTX::Buildings UserString 14키(code_map §7.1). DEMOL_DAY는 v1 빈 값."""
    return {"BLD_ID": str(b.building_id), "PNU": b.pnu, "PNU_SRC": b.src_key.split(":")[0],
            "GRND_FLR": str(b.grnd_flr), "FLR_SRC": b.flr_src, "UGRND_FLR": str(b.ugrnd_flr),
            "HEIGHT_M": "%.2f" % b.height_m, "HEIGHT_SRC": height_src, "HEIGHT_GRADE": b.height_grade,
            "USABILITY": b.usability, "USEAPR_DAY": b.use_apr_day, "BLD_NM": b.bld_nm, "STATUS": b.status, "DEMOL_DAY": ""}


# [blender-cut]
def build_buildings(prepared, tin_mesh):
    # type: (object, rg.Mesh) -> tuple
    """범위 안 건물 → 동별 Mesh BakeItem (code_map §5.5; 2026-10-08 Extrusion → Mesh — 첫 음영 화면 18.7 s → 0.9 s).

    입력: Prepared, tin_mesh = build_terrain()의 meshes["all"](로컬 좌표 전체 TIN).
    처리: 발자국 정점 전체를 ProjectPointsToMeshesEx 1회 → indices로 동별 최저 Z(base_z)·고저차 → 투영 0인 동은 ① 최근접 TIN 정점 Z
          ② 없으면 건너뜀 → 고저차 > BUILDING_SLOPE_FLAG면 HEIGHT_SRC '~slope' → 파트별 각기둥 Mesh(_get_prism_mesh)를 동 하나로 합친다.
          options.geometry_type = brep면 Mesh 대신 닫힌 폴리서피스(_get_prism_brep).
    출력: ``(items, counts, skipped, warnings)``. skipped = 건너뛴 동 'BLD_ID(사유)' 목록, counts에 투영·폴백·실패 수.
    """
    origin = prepared.origin
    as_brep = (prepared.request.get("options") or {}).get("geometry_type") == "brep"
    make_part = _get_prism_brep if as_brep else _get_prism_mesh
    buildings, parts_by_building, clipped = get_building_parts(prepared, get_clip_ring(prepared))
    top_z = tin_mesh.GetBoundingBox(True).Max.Z + 1.0
    pts, owner = [], []
    for bi, parts in enumerate(parts_by_building):
        for part in parts:
            for ring in part:
                pts.extend(get_local_pts(ring, origin, top_z))
                owner.extend([bi] * len(ring))

    t = time.time()
    out, indices = _project_to_mesh(tin_mesh, pts)
    z_min, z_max = {}, {}
    for p, idx in zip(out, indices):
        bi = owner[idx]
        z_min[bi] = min(z_min.get(bi, p.Z), p.Z)
        z_max[bi] = max(z_max.get(bi, p.Z), p.Z)
    counts = {"buildings_in_extent": len(buildings), "project_in": len(pts), "project_out": len(out), "project_indices": len(indices),
              "project_s": round(time.time() - t, 3), "fallback_nearest": 0, "fallback_skipped": 0, "extrude_failed": 0, "parts": 0,
              "clipped": clipped}
    nearest = None
    items, skipped, roofs = [], [], []
    t = time.time()
    for bi, b in enumerate(buildings):
        parts = parts_by_building[bi]
        if not parts or b.height_m <= 0:
            skipped.append(tr("{0}(빈 발자국·높이 0)", b.building_id))
            counts["fallback_skipped"] += 1
            continue
        if bi in z_min:
            base_z, top = z_min[bi], z_max[bi]
        else:
            # 폴백 ① — 큰 단지·TIN 가장자리 발자국이 투영에 빗나간 동(벤치 527점 소실): 최근접 TIN 정점 Z
            if nearest is None:
                nearest = NearestXYZ([(p.X, p.Y, p.Z) for p in tin_mesh.Vertices.ToPoint3dArray()], constants.CLASSIFY_GRID)
            center_pt = get_local_pts([((b.min_x + b.max_x) * 0.5, (b.min_y + b.max_y) * 0.5)], origin)[0]
            base_z = nearest.nearest_z(center_pt.X, center_pt.Y)
            if base_z is None:
                skipped.append(tr("{0}(투영·최근접 정점 없음)", b.building_id))
                counts["fallback_skipped"] += 1
                continue
            top = base_z
            counts["fallback_nearest"] += 1
        height_src = b.height_src + ("~slope" if top - base_z > constants.BUILDING_SLOPE_FLAG else "")
        attrs = get_building_attrs(b, height_src)
        building_geo = rg.Brep() if as_brep else rg.Mesh()   # 멀티폴리곤 파트도 한 동 = 한 객체(UserText 한 벌)
        made = 0
        low, top_z = float(b.min_height or 0), float(b.height_m)   # 떠 있는 부분(OSM building:part min_height)은 그 높이부터
        for part in parts:
            part_geo = make_part(part, origin, base_z + low, top_z - low)
            if part_geo is None:
                continue
            building_geo.Append(part_geo)
            made += 1
        if made:
            items.append(BakeItem(_layer("Buildings"), building_geo, attrs, b.bld_nm))
            roofs.append(([[[(p.X, p.Y) for p in get_local_pts(ring, origin)] for ring in part] for part in parts], base_z + low, top_z - low,
                          round((b.grnd_flr or 0) * (top_z - low) / top_z)))
        counts["parts"] += made
        if not made:
            # 자기교차 발자국 → 캡·Extrusion 모두 실패 (벤치 8,517동 중 2) — 건너뛰고 기록
            skipped.append(tr("{0}(압출 실패)", b.building_id))
            counts["extrude_failed"] += 1
    counts["extrude_s"] = round(time.time() - t, 3)
    counts["buildings"] = len(buildings) - counts["fallback_skipped"] - counts["extrude_failed"]
    parapet, floors, estimated = get_roof_details(prepared, roofs)   # 옥상 파라펫·층 구분선(디테일 옵션)
    if parapet:
        items.append(BakeItem(_layer("Buildings::parapet"), _get_rhino_mesh(*parapet), {"KIND": "parapet", "HEIGHT_M": "%g" % constants.PARAPET["height"]}, "parapet"))
    for rings, attrs in ((floors, {"KIND": "floor_line"}), (estimated, {"KIND": "floor_line", "FLR_SRC": "estimate"})):   # 층수 없는 동은 높이로 추정한 층선
        items += [BakeItem(_layer("Buildings::floors"), rg.PolylineCurve(List[rg.Point3d]([rg.Point3d(*p) for p in pts + pts[:1]])), dict(attrs))
                  for pts, _closed in rings]
    counts.update(parapet_faces=len(parapet[1]) if parapet else 0, floor_lines=len(floors) + len(estimated), floor_lines_estimated=len(estimated))
    warnings = []
    if skipped:
        warnings.append(_warning("warn", "skipped", tr("건물 {0}동 건너뜀 — 투영·압출 실패", len(skipped)), ", ".join(skipped[:20])))
    return items, counts, skipped, warnings


def _get_cdt_tris(rings, loose):
    # type: (list, list) -> tuple
    """로컬 링 + 안쪽 점 → (xy, 삼각형) — 링 변을 노딩해 제약선으로 Mesh.CreateFromTessellation(교량 상판. 면 밖 삼각형은 부르는 쪽이 거른다)."""
    segments = non_rhino_utils.get_noded_segments(rings, constants.GEOMETRY_TOLERANCE)
    ends = {}
    for a, b in segments:
        ends[a] = ends[b] = True
    pts = List[rg.Point3d]([rg.Point3d(x, y, 0.0) for x, y in list(ends) + list(loose)])
    lines = List[List[rg.Point3d]]([List[rg.Point3d]([rg.Point3d(a[0], a[1], 0.0), rg.Point3d(b[0], b[1], 0.0)]) for a, b in segments])
    mesh = rg.Mesh.CreateFromTessellation(pts, lines, rg.Plane.WorldXY, False)
    if mesh is None or mesh.Faces.Count == 0:
        return [], []
    verts, faces = _get_mesh_faces(mesh)
    return [(v[0], v[1]) for v in verts], [f[:3] for f in faces] + [(f[0], f[2], f[3]) for f in faces if len(f) == 4]


def build_bridges(prepared, ground_z, on_road=None):
    # type: (object, object, object) -> tuple
    """교량·고가 상판(닫힌 판)·난간·교각 → ``(items, decks, counts)`` — 상판마다 'CTX::Bridges::deck' 객체(NAME·DECK_Z_SRC), 난간·교각은 레이어마다 하나.
    decks = 로컬 BridgeDeck(선로·노면표시·승강장이 상판 높이를 쓴다). ground_z = 로컬 최종 지반 높이, on_road(x, y) = 차도 위인지(교각을 뺀다 — get_pier_check)."""
    to_local = lambda ring: [(p.X, p.Y) for p in get_local_pts(ring, prepared.origin)]
    decks = get_bridge_decks(prepared, to_local, ground_z)
    if not decks:
        return [], [], {}
    ext = to_local(prepared.extent_ring)
    items, rest = [], {}
    for deck in decks:
        meshes = non_rhino_utils.get_bridge_meshes([deck], _get_cdt_tris, ext, constants.BRIDGE_STEP, get_pier_check(deck, decks, on_road))
        if meshes["deck"][1]:
            items.append(BakeItem(_layer("Bridges::deck"), _get_rhino_mesh(*meshes["deck"]), get_deck_attrs(deck), ", ".join(deck.names) or deck.kind))
        non_rhino_utils.merge_meshes(rest, {key: meshes[key] for key in ("parapet", "pier")})
    items += [BakeItem(_layer("Bridges::" + key), _get_rhino_mesh(*mesh), {"KIND": key}, key) for key, mesh in sorted(rest.items()) if mesh[1]]
    return items, decks, {"bridge_decks": len(decks), "bridge_spot_decks": sum(d.src == "spot" for d in decks), "bridge_piers": len(rest.get("pier", ([], []))[1]) // 4}


def build_rail(prepared, z_of, decks=()):
    # type: (object, object, list) -> tuple
    """선로(자갈 도상·레일·침목 — 레이어마다 메시 하나)·승강장·승강장 지붕(각기둥, 면마다 객체) → ``(items, counts)``.
    z_of(x, y) = 로컬 최종 지반 높이(_get_surface(...).get_z). 입력은 get_rail_detail(지하 구간 제외), 높이는 get_platform_levels.
    상판 위를 따라가는 구간(split_on_decks)은 상판 윗면에, 철교 상판 안 승강장은 상판 높이로(get_deck_z)."""
    lines, platforms = get_rail_detail(prepared)
    if not lines and not platforms:
        return [], {}
    origin = prepared.origin
    local = [([(p.X, p.Y) for p in get_local_pts(line, origin)], gauge) for line, gauge in lines]
    ground, on_deck = split_on_decks(local, list(decks), constants.RAIL_STEP, "rail")
    tracks = non_rhino_utils.get_track_meshes(ground, z_of, constants.RAIL_TRACK, constants.RAIL_STEP, constants.RAIL_SMOOTH)
    for k, runs in on_deck.items():
        non_rhino_utils.merge_meshes(tracks, non_rhino_utils.get_track_meshes(runs, decks[k].top_z, constants.RAIL_TRACK, constants.RAIL_STEP, constants.RAIL_SMOOTH))
    items = [BakeItem(_layer("Rail::" + key), _get_rhino_mesh(*mesh), {"KIND": key, "TRACKS": str(len(local))}, key)
             for key, mesh in tracks.items() if mesh[1]]
    make_part = _get_prism_brep if (prepared.request.get("options") or {}).get("geometry_type") == "brep" else _get_prism_mesh
    plat_z = get_deck_z(list(decks), z_of, "rail")
    for kind, part, name in platforms:
        base, height = get_platform_levels([[(p.X, p.Y) for p in get_local_pts(ring, origin)] for ring in part], plat_z, kind)
        geo = make_part(part, origin, base, height)
        if geo is not None:
            items.append(BakeItem(_layer("Rail::" + kind), geo, {"KIND": kind, "NAME": name, "TOP_M": "%.2f" % (base + height)}, name))
    track_m = sum(math.hypot(b[0] - a[0], b[1] - a[1]) for line, _g in local for a, b in zip(line, line[1:]))
    return items, {"rail_tracks": len(local), "rail_track_m": round(track_m), "rail_platforms": len(platforms)}


def _get_surface(mesh):
    # type: (rg.Mesh) -> non_rhino_utils.TriangleZ
    """로컬 Mesh → 높이 조회(get_z·hit_z)."""
    verts, faces = _get_mesh_faces(mesh)
    return non_rhino_utils.TriangleZ([(verts[f[0]], verts[f[k]], verts[f[k + 1]]) for f in faces for k in range(1, len(f) - 1)])


def build_markings(prepared, z_of, counts, decks=()):
    # type: (object, object, dict, list) -> list
    """노면표시(차선·정지선·횡단보도) → 색마다 Mesh 하나 'CTX::Roads::marking_<색>'. z_of = 최종 지반 높이(차도는 연석 높이만큼 내린 뒤). counts에 수를 더한다.
    상판 위를 따라가는 차선은 상판 윗면에(split_on_decks — 교량 밑을 건너는 차선·횡단보도는 땅에)."""
    lines, crosswalks = get_markings(prepared)
    if not lines and not crosswalks:
        return []
    origin = prepared.origin
    to_local = lambda ring: [(p.X, p.Y) for p in get_local_pts(ring, origin)]
    style = get_marking_style()
    ground, on_deck = split_on_decks([(to_local(line), kind, color, pattern) for line, kind, color, pattern in lines], list(decks), style["step"])
    meshes = non_rhino_utils.get_marking_meshes(ground, [to_local(ring) for ring in crosswalks], z_of, style)
    for k, runs in on_deck.items():
        non_rhino_utils.merge_meshes(meshes, non_rhino_utils.get_marking_meshes(runs, [], decks[k].top_z, style))
    counts.update(marking_lines=len(lines), crosswalks=len(crosswalks))
    return [BakeItem(_layer("Roads::marking_" + color), _get_rhino_mesh(*mesh), {"KIND": "marking", "COLOR": color, "SRC": "seoul_traffic_safety"}, color)
            for color, mesh in sorted(meshes.items()) if mesh[1]]


# ── 커브 ───────────────────────────────────────────────────

def build_curves(prepared):
    # type: (object) -> list
    """Site·Parcels(구멍 보존)·Roads::centerline·Ref 범위·도엽 경계·(옵션) Zoning PolylineCurve Z=0 (code_map §5.6·§7.1).

    입력: Prepared. 처리: 대상지 = site_rings(여러 필지면 합필 외곽 — 합필 전 필지는 Site::lots, 기본 끔), 주변 필지는 범위 bbox와 겹치는 것 전부 링마다 커브,
          도로중심선 = features road/centerline LineString(범위 bbox와 겹치는 것) → 열린 PolylineCurve, UserString WIDTH_M·LANES·NAME,
          Ref = extent_ring + prepared.stats['sheets'] 도엽 사각형(경위도 → TM),
          Zoning = options.include_zoning일 때 overlays(용도지역·지구·구역·시설·지구단위) → 'CTX::Zoning::<구분>::<종류>', 범위 bbox로 자름(get_zoning_rings).
    출력: BakeItem 목록.
    """
    origin = prepared.origin
    mode = getattr(prepared, "mode", "lots")
    items = []
    targets = {lot.pnu for lot in prepared.target_lots} if mode == "lots" else set()
    if mode == "lots":   # 필지 방식 — 대상지 외곽(여러 필지면 합필한 외곽, context_builder.get_target_rings). 합필 전 필지는 Site::lots(기본 끔)
        merged = len(prepared.target_lots) > 1
        for ring in prepared.site_rings or []:
            attrs = {"PNU": ",".join(sorted(targets)), "LOTS": str(len(targets)), "AREA_M2": "%.1f" % non_rhino_utils.get_ring_area(ring)}
            items.append(BakeItem(_layer("Site"), _get_ring_crv(ring, origin, 0.0), attrs,
                                  prepared.lot_name if merged else prepared.target_lots[0].lot_number))
        for lot in prepared.target_lots if merged else []:
            outer = max((part[0] for part in get_parts(lot.geometry) if part), key=non_rhino_utils.get_ring_area)
            items.append(BakeItem(_layer("Site::lots"), _get_ring_crv(outer, origin, 0.0), {"PNU": lot.pnu}, lot.lot_number))
    for ring in (prepared.site_rings or []) if mode == "area" else []:   # 구역 방식 — 구역 링 하나, 안의 필지는 Parcels에 IN_SITE=1
        items.append(BakeItem(_layer("Site"), _get_ring_crv(ring, origin, 0.0),
                              {"KIND": "area", "AREA_M2": "%.1f" % non_rhino_utils.get_ring_area(ring), "LOTS": str(len(prepared.target_lots))}, "area"))
    in_site = {lot.pnu for lot in prepared.target_lots} if mode == "area" else set()
    clip = get_clip_ring(prepared)   # 주변 필지·도로중심선·용도지역을 범위 링으로 자른다
    for lot in context_report.get_lots_in_extent(prepared):
        if lot.pnu in targets:
            continue
        attrs = {"PNU": lot.pnu, "JIMOK": lot.land_category or "", "ZONE": lot.zone_name or ""}
        if lot.pnu in in_site:
            attrs["IN_SITE"] = "1"
        for ring in get_clipped_curves([ring for part in get_parts(lot.geometry) for ring in part], [], clip)[0]:
            items.append(BakeItem(_layer("Parcels"), _get_ring_crv(ring, origin, 0.0), attrs))
    ex0, ey0, ex1, ey1 = non_rhino_utils.get_bbox(prepared.extent_ring)
    for f in prepared.context.get_features("road", "centerline"):
        if f.geometry.get("type") != "LineString" or f.max_x < ex0 or f.min_x > ex1 or f.max_y < ey0 or f.min_y > ey1:
            continue
        attrs = {"WIDTH_M": "" if f.value is None else "%g" % f.value, "LANES": str((f.attrs or {}).get("차로수", "")), "NAME": f.name or ""}
        for line in get_clipped_curves([], [f.geometry["coordinates"]], clip)[1]:
            items.append(BakeItem(_layer("Roads::centerline"), rg.PolylineCurve(get_local_pts(line, origin, 0.0)), attrs, f.name or ""))
    items.append(BakeItem(_layer("Ref"), _get_ring_crv(prepared.extent_ring, origin, 0.0),
                          {"KIND": "extent", "RADIUS_M": "%g" % prepared.radius, "SHAPE": prepared.shape}, "extent"))
    for code in (prepared.stats or {}).get("sheets") or []:
        left, bottom, right, top = non_rhino_utils.get_topo_sheet_bounds(code)
        ring = [non_rhino_utils.get_tm_from_wgs84(lng, lat) for lng, lat in ((left, bottom), (right, bottom), (right, top), (left, top))]
        items.append(BakeItem(_layer("Ref"), _get_ring_crv(ring, origin, 0.0), {"KIND": "topo_sheet", "SHEET": code}, code))
    if (prepared.request.get("options") or {}).get("include_zoning"):
        for layer, o, ring in get_zoning_rings(prepared):
            attrs = {"THEME": o.theme, "KIND": o.kind or "", "NAME": o.name or "", "NOTICE_NO": o.notice_number or ""}
            for cut in get_clipped_curves([ring], [], clip)[0]:
                items.append(BakeItem(_layer(layer), _get_ring_crv(cut, origin, 0.0), attrs, o.name or ""))
    return items


# ── 베이스맵 2D (BM::) ───────────────────────────────────────

def build_basemap_2d(prepared, scale):
    # type: (object, int) -> list
    """basemap_<축척>.ai와 같은 도면(basemap_ai.build_ai)을 3dm 2D 레이어 BakeItem으로. Z=0 커브·텍스트, 칠은 없다(레이어 색만).

    입력: Prepared, 축척 분모(레이어 선택·프레임 범위·글자 높이를 정한다). 처리: ShapeRecorder로 받아 polygon 링 → 닫힌 커브,
          line → 열린 커브, text → TextEntity(가운데 정렬, 높이 = 종이 mm × 축척 / 1000 m). 레이어는 'BM::07_bldg_low 건물 1~4층'.
    출력: BakeItem 목록. BM 루트 레이어는 베이커가 꺼 둔 채 만든다(constants.BM_ROOT_LAYER).
    """
    recorder = basemap_ai.build_ai(prepared, scale, basemap_ai.ShapeRecorder())
    labels = {name: label for name, label, *_ in constants.BM_LAYERS}
    origin = prepared.origin
    items = []
    for name, kind, data in recorder.shapes:
        layer = "%s::%s %s" % (constants.BM_ROOT_LAYER, name, tr(labels[name]))   # 설명은 패널 언어(베이커는 첫 낱말 = 이름만 본다)
        if kind == "polygon":
            items += [BakeItem(layer, _get_ring_crv(ring, origin, 0.0)) for ring in data]
        elif kind == "line":
            items.append(BakeItem(layer, rg.PolylineCurve(get_local_pts(data, origin, 0.0))))
        else:
            content, x, y, size_mm = data
            height = size_mm * scale / 1000.0
            text = rg.TextEntity()
            text.Plane = rg.Plane(get_local_pts([(x, y)], origin, 0.0)[0], rg.Vector3d.ZAxis)
            text.PlainText = content
            text.Justification = rg.TextJustification.MiddleCenter
            text.TextHeight = height
            items.append(BakeItem(layer, text, name=content, text_height=height))
    return items



# ── 구역 커브 (패널 '구역 그리기') ───────────────────────────

def get_curve_ring(curve, unit_scale, tolerance):
    # type: (rg.Curve, float, float) -> tuple
    """Rhino 커브 → 구역 링(문서 좌표를 m로 환산한 값). 안전장치에 걸리면 (None, 사용자용 이유).

    입력: curve(문서 단위), unit_scale(문서 단위 → m 배율), tolerance(문서 단위 — doc.ModelAbsoluteTolerance).
    처리: 닫힘 → XY 평면(법선 ±Z) → 자기교차 0 → 폴리라인(아니면 CURVE_POLYLINE_TOLERANCE로 근사) → m 환산 → get_clean_ring·get_ring_problem.
    출력: ([(x, y)] m, '') 또는 (None, 이유).
    """
    if curve is None:
        return None, tr("커브가 아닙니다")
    if not curve.IsClosed:
        return None, tr("닫힌 커브가 아닙니다. 끝점이 붙은 커브를 고르세요")
    ok, plane = curve.TryGetPlane(tolerance)
    if not ok:
        return None, tr("평면 커브가 아닙니다")
    if abs(plane.Normal.Z) < 0.999:
        return None, tr("기울어진 커브입니다. XY 평면(Top)에 놓인 커브를 고르세요")
    events = Intersection.CurveSelf(curve, tolerance)
    if events is not None and events.Count > 0:
        return None, tr("꼬인(자기교차) 커브입니다. 꼬이지 않은 닫힌 커브를 고르세요")
    ok, polyline = curve.TryGetPolyline()
    if not ok:
        approx = curve.ToPolyline(constants.CURVE_POLYLINE_TOLERANCE / unit_scale, math.radians(2.0), 0.0, 0.0)
        if approx is None:
            return None, tr("커브를 폴리라인으로 바꾸지 못했습니다")
        polyline = approx.ToPolyline()
    ring = non_rhino_utils.get_clean_ring([(pt.X * unit_scale, pt.Y * unit_scale) for pt in polyline])
    problem = non_rhino_utils.get_ring_problem(ring)
    return (None, problem) if problem else (ring, "")


# ── 전체 ───────────────────────────────────────────────────

def build(prepared):
    # type: (object) -> ContextGeo
    """지형 → 건물 → 커브 → 2D 도면(BM::) 순으로 전부 만들어 ContextGeo로 묶는다(phase 'terrain' 전체). 문서는 건드리지 않는다."""
    meshes, tris, counts = build_terrain(prepared)
    items = _get_terrain_items(prepared, meshes, counts)
    b_items, b_counts, skipped, warnings = build_buildings(prepared, meshes["all"])
    items += b_items
    ground = _get_surface(meshes["all"])   # 선로가 쓰는 최종 지반 높이(차도는 내린 뒤)
    road = meshes.get("road")
    road_surface = _get_surface(road) if road else None
    on_road = (lambda x, y: road_surface.hit_z(x, y) is not None) if road_surface else None
    d_items, decks, d_counts = build_bridges(prepared, ground.get_z, on_road) if get_detail(prepared, "detail_bridges") else ([], [], {})
    r_items, r_counts = build_rail(prepared, ground.get_z, decks) if get_detail(prepared, "detail_rail") else ([], {})
    to_local = lambda line: [(p.X, p.Y) for p in get_local_pts(line, prepared.origin)]
    detail, t_counts = get_detail_meshes(prepared, to_local, ground.get_z)   # 옹벽·담장·가로수
    items += [BakeItem(_layer(layer), _get_rhino_mesh(*mesh), {"KIND": layer.rpartition("::")[2].lower()}, layer.rpartition("::")[2].lower())
              for layer, mesh in sorted(detail.items())]
    counts.update(t_counts)
    items += d_items + r_items + (build_markings(prepared, get_marking_z(road_surface, _get_mesh_faces(road)[0] if road else [], ground), r_counts, decks)
                                  if get_detail(prepared, "detail_markings") else [])
    counts.update(r_counts)
    counts.update(d_counts)
    curve_items = build_curves(prepared)
    items += curve_items
    options = prepared.request.get("options") or {}
    # 2D는 가장 상세한 축척 한 장만 — 축척마다 넣으면 3dm이 축척 수만큼 커진다. 3D만(베이스맵·DWG 끔)이면 굽지 않는다 — 프레임만큼 조회하지 않았다
    bm_items = build_basemap_2d(prepared, min(prepared.scales)) if options.get("make_basemap") or options.get("make_dwg") else []
    items += bm_items
    counts["basemap_2d"] = len(bm_items)
    counts.update(b_counts)
    counts["curves"] = len(curve_items)
    counts["items"] = len(items)
    counts["demolished"] = 0   # v1: status 전부 active (code_map §7.1 P1)
    if counts.get("brep_failed"):
        warnings.append(_warning("warn", "brep_failed", tr("지형 일부를 Brep으로 바꾸지 못해 메시로 냈습니다"), ", ".join(counts["brep_failed"])))
    if get_clip_ring(prepared) is None:
        warnings.append(_warning("info", "clip_skipped", tr("범위가 원이나 사각형이 아니라 경계에서 자르지 않았습니다")))
    return ContextGeo(items=items, terrain_tris_world=tris, counts=counts, skipped=skipped, warnings=warnings)
# [/blender-cut]
