import json
import math
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

import onshape_rebuild as rb  # noqa: E402
from onshape_api import fs_value  # noqa: E402

SAMPLE = ROOT / "examples" / "sample_plate.features.json"


def params(feature):
    out = {}
    for p in feature["parameters"]:
        if "queries" in p:
            q = p["queries"][0]
            out[p["parameterId"]] = q.get("deterministicIds") or q["queryString"]
        else:
            out[p["parameterId"]] = p.get("value", p.get("expression"))
    return out


def test_orientation_maps_sw_planes_to_onshape_planes():
    assert rb.sw_to_onshape([0, 0, 1]) == [0, -1, 0]   # SW Front normal -> Onshape Front normal
    assert rb.sw_to_onshape([0, 1, 0]) == [0, 0, 1]    # SW Top -> Onshape Top
    assert rb.sw_to_onshape([1, 0, 0]) == [1, 0, 0]    # SW Right -> Onshape Right


def test_arc_direction_and_points():
    frame = rb.Frame([0, 0, 0], [0, 0, 1], [1, 0, 0])
    arc = {"type": "arc", "center": [0, 0, 0], "radius": 1.0, "start": [1, 0, 0], "end": [0, 1, 0], "ccw": True}
    ents, _ = rb.sketch_entities({"entities": [arc]}, frame, [0, 0, 1])
    assert math.isclose(ents[0]["startParam"], 0) and math.isclose(ents[0]["endParam"], math.pi / 2)
    # Same arc clockwise is the long way round: 3/4 of a circle.
    ents, _ = rb.sketch_entities({"entities": [{**arc, "ccw": False}]}, frame, [0, 0, 1])
    assert math.isclose(ents[0]["endParam"] - ents[0]["startParam"], 3 * math.pi / 2)
    # A flipped sketch normal reverses the sense again.
    ents, _ = rb.sketch_entities({"entities": [{**arc, "ccw": False}]}, frame, [0, 0, -1])
    assert math.isclose(ents[0]["endParam"] - ents[0]["startParam"], math.pi / 2)


def test_rectangle_gets_coincident_and_hv_constraints():
    frame = rb.Frame([0, 0, 0], [0, 0, 1], [1, 0, 0])
    pts = [[0, 0, 0], [2, 0, 0], [2, 1, 0], [0, 1, 0]]
    lines = [{"type": "line", "start": pts[i], "end": pts[(i + 1) % 4]} for i in range(4)]
    _, cons = rb.sketch_entities({"entities": lines}, frame, [0, 0, 1])
    kinds = [c["constraintType"] for c in cons]
    assert kinds.count("COINCIDENT") == 4 and kinds.count("HORIZONTAL") == 2 and kinds.count("VERTICAL") == 2


def test_dry_run_sample():
    backend = rb.DryRunBackend()
    r = rb.Rebuilder(backend, dry_run=True)
    r.run(json.loads(SAMPLE.read_text()))
    feats = {f["name"]: f for f in backend.features}
    assert list(feats) == ["Sketch1", "Boss-Extrude1", "Plane Sketch2", "Sketch2", "Cut-Extrude1", "Plane1", "Sketch3", "Revolve1",
                           "Fillet1", "Chamfer1"]
    assert params(feats["Sketch1"])["sketchPlane"] == 'query = qCreatedBy(makeId("Front"), EntityType.FACE);'
    assert "qSketchRegion" in params(feats["Boss-Extrude1"])["entities"]
    # a sketch on a face parallel to a default plane goes on an offset plane made for it
    assert params(feats["Sketch2"])["sketchPlane"] == 'query = qCreatedBy(makeId("F3"), EntityType.FACE);'
    boss, cut = params(feats["Boss-Extrude1"]), params(feats["Cut-Extrude1"])
    assert boss["operationType"] == "NEW" and boss["depth"] == "10 mm" and boss["oppositeDirection"] is False
    assert cut["operationType"] == "REMOVE" and cut["endBound"] == "THROUGH_ALL" and cut["oppositeDirection"] is True
    plane = params(feats["Plane1"])
    assert plane["entities"] == 'query = qCreatedBy(makeId("Top"), EntityType.FACE);' and plane["offset"] == "60 mm" and plane["oppositeDirection"] is False
    assert params(feats["Sketch3"])["sketchPlane"] == 'query = qCreatedBy(makeId("F6"), EntityType.FACE);'
    rev = params(feats["Revolve1"])
    assert rev["revolveType"] == "FULL" and rev["operationType"] == "ADD"
    assert "sketchEntityQuery" in rev["axis"]
    fil = params(feats["Fillet1"])
    assert fil["radius"] == "2 mm" and fil["entities"] == ["EDGE"]
    ch = params(feats["Chamfer1"])
    assert ch["chamferType"] == "EQUAL_OFFSETS" and ch["width"] == "1 mm" and ch["entities"] == ["EDGE"]
    assert "VarFillet" not in feats and any("VarFillet" in p for p in r.problems)


def test_fs_value_parsing():
    raw = {"btType": "BTFSValueMap-1062", "value": [
        {"btType": "BTFSValueMapEntry-2077", "key": {"btType": "BTFSValueString-1422", "value": "id"},
         "value": {"btType": "BTFSValueString-1422", "value": "JDC"}},
        {"btType": "BTFSValueMapEntry-2077", "key": {"btType": "BTFSValueString-1422", "value": "normal"},
         "value": {"btType": "BTFSValueArray-1499", "value": [
             {"btType": "BTFSValueNumber-772", "value": 0.0}, {"btType": "BTFSValueNumber-772", "value": 1.0}]}},
    ]}
    assert fs_value(raw) == {"id": "JDC", "normal": [0.0, 1.0]}


def test_mass_comparison():
    lines = rb.compare_mass({"volume": 1e-6, "surfaceArea": 6e-4},
                            {"bodies": {"-all-": {"volume": [1e-6, 0, 0], "periphery": [6.1e-4, 0, 0]}}})
    assert "match" in lines[0] and "MISMATCH" in lines[1]


def test_fs_value_parsing_fully_qualified_types():
    q = "com.belmonttech.serialize.fsvalue."
    raw = {"btType": q + "BTFSValueMap", "value": [
        {"btType": q + "BTFSValueMapEntry", "key": {"btType": q + "BTFSValueString", "value": "id"},
         "value": {"btType": q + "BTFSValueString", "value": "JDC"}},
        {"btType": q + "BTFSValueMapEntry", "key": {"btType": q + "BTFSValueString", "value": "x"},
         "value": {"btType": q + "BTFSValueArray", "value": [{"btType": q + "BTFSValueNumber", "value": 1.0}]}},
    ]}
    assert fs_value(raw) == {"id": "JDC", "x": [1.0]}
    assert fs_value({"btType": q + "BTFSValueUndefined"}) is None


def test_misread_base_extrude_is_fixed_before_direction_is_chosen():
    data = json.loads(SAMPLE.read_text())
    boss = next(f for f in data["features"] if f["name"] == "Boss-Extrude1")
    boss.update({"operation": "REMOVE", "swType": "Extrusion"})
    backend = rb.DryRunBackend()
    rb.Rebuilder(backend, dry_run=True).run(data)
    p = params(next(f for f in backend.features if f["name"] == "Boss-Extrude1"))
    assert p["operationType"] == "NEW" and p["oppositeDirection"] is False


def test_edge_lookup_script_lists_points_in_onshape_coordinates():
    script = rb.fs_find_edges([[rb.sw_to_onshape([0.0, 0.0, 0.01]), rb.sw_to_onshape([0.1, 0.0, 0.01])]])
    assert "vector(0.0, -0.01, 0.0)" in script and "vector(0.1, -0.01, 0.0)" in script
    assert "qAllModifiableSolidBodies" in script and "qContainsPoint" in script


# ----------------------------------------------------------------------------- splines

QUAD = {"type": "spline", "degree": 2, "controlPoints": [[0, 0, 0], [1, 2, 0], [2, 0, 0]],
        "knots": [0, 0, 0, 1, 1, 1], "weights": None, "through": [[0, 0, 0], [1, 1, 0], [2, 0, 0]],
        "start": [0, 0, 0], "end": [2, 0, 0]}


def test_nurbs_point_matches_bezier():
    # Quadratic Bezier: midpoint = 0.25*P0 + 0.5*P1 + 0.25*P2
    p = rb.nurbs_point(2, QUAD["controlPoints"], QUAD["knots"], None, 0.5)
    assert all(math.isclose(a, b) for a, b in zip(p, [1.0, 1.0, 0.0]))
    # Rational: a quarter circle as a weighted quadratic
    w = [1, math.sqrt(0.5), 1]
    q = rb.nurbs_point(2, [[1, 0, 0], [1, 1, 0], [0, 1, 0]], [0, 0, 0, 1, 1, 1], w, 0.5)
    assert math.isclose(math.hypot(q[0], q[1]), 1.0)


def test_spline_modes():
    frame = rb.Frame([0, 0, 0], [0, 0, 1], [1, 0, 0])
    line = {"type": "line", "start": [2, 0, 0], "end": [0, 0, 0]}
    ents, cons = rb.sketch_entities({"entities": [QUAD, line]}, frame, [0, 0, 1], "controlpoint")
    g = ents[0]["geometry"]
    assert g["btType"].startswith("BTCurveGeometryControlPointSpline") and g["controlPoints"] == [0, 0, 1, 2, 2, 0]
    assert ents[0]["startParam"] == 0 and ents[0]["endParam"] == 1
    assert sum(c["constraintType"] == "COINCIDENT" for c in cons) == 2   # closed with the line
    ents, _ = rb.sketch_entities({"entities": [QUAD]}, frame, [0, 0, 1], "interpolated")
    assert ents[0]["geometry"]["interpolationPoints"] == [0, 0, 1, 1, 2, 0]
    ents, cons = rb.sketch_entities({"entities": [QUAD, line]}, frame, [0, 0, 1], "polyline")
    assert len(ents) == 49 and all(e["geometry"]["btType"].startswith("BTCurveGeometryLine") for e in ents)


def test_spline_format_falls_back_when_onshape_rejects_it():
    class Picky(rb.DryRunBackend):
        def add(self, feature):
            types = [e["geometry"]["btType"] for e in feature.get("entities", []) if "geometry" in e]
            if any("ControlPoint" in t for t in types):
                raise rb.OnshapeError("HTTP 400: bad spline")
            fid, _ = super().add(feature)
            return fid, ("ERROR" if any("Interpolated" in t for t in types) else "OK")

    backend = Picky()
    r = rb.Rebuilder(backend, dry_run=True)
    sk = {"kind": "sketch", "name": "S", "plane": {"origin": [0, 0, 0], "normal": [0, 0, 1], "xDir": [1, 0, 0]},
          "entities": [QUAD], "skipped": []}
    r.do_sketch(sk)
    assert r.spline_mode == "polyline" and len(backend.features) == 1
    assert any("many short lines" in p for p in r.problems)


def test_second_run_reuses_the_document(tmp_path, monkeypatch):
    src = tmp_path / "Plate.features.json"
    src.write_text(SAMPLE.read_text())

    class FakeClient:
        calls = 0

        def __init__(self):
            self.log = []

        def create_document(self, name):
            self.log.append("create_document"); return "D", "W"  # noqa: E702

        def first_part_studio(self, did, wid):
            return "E1"

        def create_part_studio(self, did, wid, name):
            self.log.append("create_part_studio"); return "E2"  # noqa: E702

        def delete_element(self, did, wid, eid):
            self.log.append(f"delete {eid}")

        def document_url(self, did, wid, eid=None):
            return f"https://cad.onshape.com/documents/{did}/w/{wid}/e/{eid}"

        def mass_properties(self, *a):
            return {}

    fake = FakeClient()
    monkeypatch.setattr(rb, "client_from_env", lambda: fake)
    monkeypatch.setattr(rb.Rebuilder, "run", lambda self, data: None)
    rb.main([str(src)])
    rb.main([str(src)])
    assert fake.log == ["create_document", "create_part_studio", "delete E1"]
    assert json.loads((tmp_path / "Plate.onshape.json").read_text())["eid"] == "E2"


class BodyBackend(rb.DryRunBackend):
    def fs(self, script):
        if "evApproximateCentroid" in script:
            return {"ids": ["MAIN", "TEXT1", "TEXT2"], "matches": [{"index": 0, "gap": 1e-5, "ratio": 1.01}]}
        return super().fs(script)


def run_bodies(keep, names, known=("Boss-Extrude14", "Boss-Extrude15")):
    b = BodyBackend()
    r = rb.Rebuilder(b)
    for n in known:
        r.b.add({"name": n})
    r.run({"features": [{"kind": "deleteBodies", "name": "Body-Delete/Keep 1", "keep": keep,
                         "bodies": [{"name": n, "centroid": [0, 0.001, 0.003], "volume": 6e-6} for n in names]}]})
    return params(b.features[-1])["entities"] if b.features[-1].get("featureType") == "deleteBodies" else None, r


def test_body_delete_finds_bodies_by_the_feature_that_made_them():
    q, r = run_bodies(False, ["Boss-Extrude14[1]", "Boss-Extrude14[2]", "Boss-Extrude15[1]"])
    assert q == 'query = qUnion([qCreatedBy(makeId("F1"), EntityType.BODY), qCreatedBy(makeId("F2"), EntityType.BODY)]);'
    assert r.problems == []


def test_body_keep_deletes_everything_else():
    q, r = run_bodies(True, ["Boss-Extrude1"], known=("Boss-Extrude1",))
    assert q == ('query = qSubtraction(qAllModifiableSolidBodies(), '
                 'qUnion([qCreatedBy(makeId("F1"), EntityType.BODY)]));')


def test_body_keep_with_unknown_body_falls_back_to_shape_match():
    q, r = run_bodies(True, ["Imported1"], known=())
    assert 'qTransient("MAIN")' in q


def _square(c, h):
    x, y = c
    pts = [(x - h, y - h), (x + h, y - h), (x + h, y + h), (x - h, y + h), (x - h, y - h)]
    return [{"type": "line", "start": [a[0], a[1], 0.0], "end": [b[0], b[1], 0.0]} for a, b in zip(pts, pts[1:])]


def test_nested_loops_pick_alternate_regions_like_solidworks():
    # frame, inner frame, and a shape inside the inner frame (like the battery icon's lightning bolt)
    ents = _square((0, 0), 0.010) + _square((0, 0), 0.008) + _square((0, 0), 0.003)
    top = rb.Frame([0, 0, 0], [0, 0, 1], [1, 0, 0])
    pts = rb.nested_region_points(ents, top, [0, 0, 1])
    assert len(pts) == 2
    ring, core = sorted(pts, key=lambda p: -max(abs(p[0]), abs(p[1])))
    assert 0.008 < max(abs(ring[0]), abs(ring[1])) < 0.010 and max(abs(core[0]), abs(core[1])) < 0.003


def test_single_level_holes_are_left_to_onshape():
    ents = _square((0, 0), 0.010) + _square((0, 0), 0.008)
    assert rb.nested_region_points(ents, rb.Frame([0, 0, 0], [0, 0, 1], [1, 0, 0]), [0, 0, 1]) is None


def test_body_delete_of_a_skipped_feature_is_quietly_dropped():
    b = BodyBackend()
    r = rb.Rebuilder(b)
    r.run({"features": [{"kind": "unsupported", "name": "Surface-Offset1", "swType": "OffsetRefSurface"},
                        {"kind": "deleteBodies", "name": "Body-Delete/Keep 1", "keep": False,
                         "bodies": [{"name": "Surface-Offset1", "centroid": [0, 0, 0]}]}]})
    assert b.features == [] and len(r.problems) == 1
