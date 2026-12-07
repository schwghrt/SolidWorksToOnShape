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
            out[p["parameterId"]] = p["queries"][0]["deterministicIds"]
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
    assert list(feats) == ["Sketch1", "Boss-Extrude1", "Sketch2", "Cut-Extrude1", "Plane1", "Sketch3", "Revolve1",
                           "Fillet1", "Chamfer1"]
    assert params(feats["Sketch1"])["sketchPlane"] == ["<Front>"]
    boss, cut = params(feats["Boss-Extrude1"]), params(feats["Cut-Extrude1"])
    assert boss["operationType"] == "NEW" and boss["depth"] == "10 mm" and boss["oppositeDirection"] is False
    assert cut["operationType"] == "REMOVE" and cut["endBound"] == "THROUGH_ALL" and cut["oppositeDirection"] is True
    plane = params(feats["Plane1"])
    assert plane["entities"] == ["<Top>"] and plane["offset"] == "60 mm" and plane["oppositeDirection"] is False
    assert params(feats["Sketch3"])["sketchPlane"] == ["<Plane1>"]
    rev = params(feats["Revolve1"])
    assert rev["revolveType"] == "FULL" and rev["operationType"] == "ADD"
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
