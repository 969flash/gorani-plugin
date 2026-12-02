# 3D 결과 등고선 커브 — 성북동 226-44 R=300(산지)로 생성해 CTX::Terrain::contours가 지형 메시 위에 있는지 잰다
# python3 scripts/dev_rhino_run.py tests/rhino/driver_contours.py → out/log.txt·contours.json(그림용 메시·등고선). 헤드리스 문서, 끝에 지운다.
# DB는 저장소 data/의 서울 전체 DB(SITE_DB·CONTEXT_DB 전역으로 바꿔 쓴다).
import json
import os
import statistics
import time

import Rhino
import Rhino.Geometry as rg

import constants
import context_baker
import context_builder

PNUS = ["1129010100102260044"]   # 성북동 226-44 — 북악산 남사면 주택지
SITE_DB = "/Users/sanghoon/Documents/GitHub/UrbanDesignTool/data/seoul_site.db"
CONTEXT_DB = "/Users/sanghoon/Documents/GitHub/UrbanDesignTool/data/seoul_context.db"

doc = Rhino.RhinoDoc.CreateHeadless(None)
doc.ModelUnitSystem = Rhino.UnitSystem.Meters
lot_key = context_baker.get_lot_key(PNUS)
request = {"pnus": PNUS, "site_db": SITE_DB, "context_db": CONTEXT_DB, "result_root": OUT_DIR,   # noqa: F821
           "options": {"radius": 300, "shape": "circle"}}
t0 = time.time()
try:
    response = context_builder.run(request, lambda phase, fraction, text: True, doc)
    print("ok", response["ok"], "elapsed", response.get("elapsed_s"), "error", response.get("error"))
    layers = {}
    for obj in doc.Objects:
        path = doc.Layers[obj.Attributes.LayerIndex].FullPath
        if path.startswith("CTX::"):
            layers.setdefault(path, []).append(obj)
    for path in sorted(layers):
        print("%-34s %5d %s" % (path, len(layers[path]), tuple(doc.Layers.FindByFullPath(path, -1) >= 0 and [doc.Layers[doc.Layers.FindByFullPath(path, -1)].Color.R,
                                                                                                          doc.Layers[doc.Layers.FindByFullPath(path, -1)].Color.G,
                                                                                                          doc.Layers[doc.Layers.FindByFullPath(path, -1)].Color.B])))
    contours = [o for p, objs in layers.items() if p.startswith("CTX::Terrain::contours::") for o in objs]
    assert contours, "등고선 커브가 없다"
    ground_layers = ("CTX::Terrain", "CTX::Green", "CTX::Roads", "CTX::Roads::sidewalk", "CTX::Rail", "CTX::Site::ground")
    meshes = [o.Geometry for p in ground_layers for o in layers.get(p, []) if isinstance(o.Geometry, rg.Mesh)]
    # 등고선 위 점(5 m 간격)을 지반 메시에 수직 투영 — 메시 높이 − 등고선 높이
    pts, zs = [], []
    for o in contours:
        crv = o.Geometry
        z = float(o.Attributes.GetUserString("ELEV_M"))
        assert abs(crv.PointAtStart.Z - z) < 1e-6, "커브 높이 ≠ ELEV_M"
        for t in crv.DivideByLength(5.0, True) or []:
            p = crv.PointAt(t)
            pts.append(rg.Point3d(p.X, p.Y, 2000.0))
            zs.append(z)
    diffs = []
    for p, z in zip(pts, zs):
        hits = [rg.Intersect.Intersection.MeshRay(m, rg.Ray3d(p, rg.Vector3d(0, 0, -1))) for m in meshes]
        ts = [h for h in hits if h >= 0]
        if ts:
            diffs.append((2000.0 - min(ts)) - z)
    absd = sorted(abs(d) for d in diffs)
    stats = {"curves": len(contours), "samples": len(pts), "hit": len(diffs), "median_abs": round(statistics.median(absd), 3),
             "p90_abs": round(absd[int(0.9 * len(absd))], 3), "within_0_5": round(sum(d <= 0.5 for d in absd) / len(absd), 3),
             "within_1": round(sum(d <= 1.0 for d in absd) / len(absd), 3), "max_abs": round(absd[-1], 3),
             "kinds": {k: sum(o.Attributes.GetUserString("KIND") == k for o in contours) for k in ("main", "index")}}
    print("contour_vs_mesh", json.dumps(stats))
    # 사본 3dm에도 들어갔는지
    model = Rhino.FileIO.File3dm.Read(response["context"]["path"]) if isinstance(response.get("context"), dict) and response["context"].get("path") else None
    if model is not None:
        names = {layer.Index: layer.FullPath for layer in model.AllLayers}
        print("3dm contours", sum(1 for o in model.Objects if names.get(o.Attributes.LayerIndex, "").startswith("CTX::Terrain::contours")))
    # 그림용 — 지반 메시(로컬 m)와 등고선
    dump = {"meshes": [], "contours": [], "stats": stats}
    for m in meshes:
        m = m.DuplicateMesh()
        m.Faces.ConvertQuadsToTriangles()
        dump["meshes"].append({"v": [[round(v.X, 2), round(v.Y, 2), round(v.Z, 2)] for v in m.Vertices],
                               "f": [[f.A, f.B, f.C] for f in m.Faces]})
    for o in contours:
        pl = [o.Geometry.Point(i) for i in range(o.Geometry.PointCount)]
        dump["contours"].append({"kind": o.Attributes.GetUserString("KIND"), "z": float(o.Attributes.GetUserString("ELEV_M")),
                                 "p": [[round(p.X, 2), round(p.Y, 2)] for p in pl]})
    with open(os.path.join(OUT_DIR, "contours.json"), "w") as f:   # noqa: F821
        json.dump(dump, f)
finally:
    print("clear", context_baker.clear_previous(doc, lot_key))
    doc.Dispose()
print("total %.1fs" % (time.time() - t0))
