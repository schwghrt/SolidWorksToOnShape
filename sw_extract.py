#!/usr/bin/env python3
"""
sw_extract.py - Read a SolidWorks part's feature tree and save it as JSON.

Runs on Windows with SolidWorks installed. It drives SolidWorks through its
COM API (pip install pywin32), walks the FeatureManager tree in order, and
writes every sketch and supported feature to a JSON file that
onshape_rebuild.py turns into native Onshape features.

All coordinates are written in the part's model space, in meters, so the
rebuilder never needs to know SolidWorks' sketch coordinate conventions.

It reads: reference planes, sketches (lines, arcs, circles, points,
construction geometry), boss/cut extrudes, boss/cut revolves, constant-radius
fillets and chamfers. Anything
else is recorded as "unsupported" with its type, so the rebuild report can
list it.

Usage:
    python sw_extract.py                     # pick the .sldprt in a dialog
    python sw_extract.py bracket.SLDPRT      # writes bracket.features.json
    python sw_extract.py bracket.SLDPRT -o out.json
"""

from __future__ import annotations

import argparse
import json
import math
import sys
import traceback
import time
import types
from datetime import datetime, timezone
from pathlib import Path

FORMAT_VERSION = 1

# SolidWorks enum values (swconst)
SW_DOC_PART = 1                  # swDocumentTypes_e.swDocPART
SW_OPEN_SILENT = 1               # swOpenDocOptions_e.swOpenDocOptions_Silent
SEG_LINE, SEG_ARC, SEG_ELLIPSE, SEG_SPLINE, SEG_TEXT, SEG_PARABOLA = range(6)  # swSketchSegments_e

END_CONDITIONS = {               # swEndConditions_e
    0: "BLIND", 1: "THROUGH_ALL", 2: "UP_TO_NEXT", 3: "UP_TO_VERTEX", 4: "UP_TO_SURFACE",
    5: "OFFSET_FROM_SURFACE", 6: "MID_PLANE", 7: "UP_TO_BODY", 9: "THROUGH_ALL_BOTH",
}
REVOLVE_TYPES = {0: "ONE_DIRECTION", 1: "MID_PLANE", 2: "TWO_DIRECTIONS"}  # swRevolveType_e

# Feature types handled in stage 1, by IFeature.GetTypeName2
# Boss vs cut is read from IExtrudeFeatureData2.IsBossFeature; this map is only a fallback.
EXTRUDE_TYPES = {"Extrusion": "ADD", "Boss": "ADD", "Cut": "REMOVE", "ICE": "REMOVE"}
REVOLVE_TYPES_BY_NAME = {"Revolution": "ADD", "RevCut": "REMOVE"}
FILLET_TYPES = {"Fillet"}
CHAMFER_TYPES = {"Chamfer"}
FILLET_KINDS = {0: "CONSTANT", 1: "VARIABLE", 2: "FACE", 3: "FULL_ROUND"}          # swSimpleFilletType_e
CHAMFER_KINDS = {1: "ANGLE_DISTANCE", 2: "DISTANCE_DISTANCE", 3: "VERTEX", 4: "EQUAL_DISTANCE"}  # swChamferType_e

# Tree items that carry no geometry and are skipped silently
SILENT_TYPES = {
    "OriginProfileFeature", "MaterialFolder", "DetailCabinet", "SensorFolder", "HistoryFolder",
    "SelectionSetFolder", "CommentsFolder", "FavoriteFolder", "EqnFolder", "SolidBodyFolder",
    "SurfaceBodyFolder", "DocsFolder", "InkMarkupFolder", "EnvFolder", "LiveSection",
    "MateReferenceGroupFolder", "BlockFolder", "MarkupCommentFolder", "CutListFolder",
    "RefAxisFolder", "AnnotationViews", "BurstGroup",
}


# --------------------------------------------------------------------------- progress

_T0 = time.monotonic()
VERBOSE = {"segments": False}


def log(msg: str) -> None:
    """Progress line with elapsed time, flushed at once so a hang shows where it is."""
    print(f"[{time.monotonic() - _T0:6.1f}s] {msg}", flush=True)


# --------------------------------------------------------------------------- COM helpers

def connect_solidworks():
    try:
        import pythoncom  # noqa: F401
        import win32com.client
    except ImportError:
        sys.exit("Error: this script needs pywin32. Run: pip install pywin32")
    log("Connecting to SolidWorks (this starts it if it isn't running)...")
    try:
        app = win32com.client.Dispatch("SldWorks.Application")
    except Exception as e:  # pragma: no cover - Windows only
        sys.exit(f"Error: couldn't start or connect to SolidWorks ({e}).")
    app.Visible = True
    try:
        log(f"Connected to SolidWorks {call(app, 'RevisionNumber')}")
    except Exception:
        log("Connected to SolidWorks")
    return app



def call(obj, name, *args):
    """Call a SolidWorks API method through pywin32's late binding.

    pywin32 treats a method with no arguments as a property: reading the
    attribute already calls it, and adding () then fails with
    "Member not found". This helper handles both cases, and falls back to
    invoking by name for methods missing from the object's type info.
    """
    if not args:
        attr = getattr(obj, name)
        return attr() if isinstance(attr, types.MethodType) else attr
    try:
        attr = getattr(obj, name)
        if isinstance(attr, types.MethodType):
            return attr(*args)
    except Exception:
        pass
    import pythoncom
    ole = obj._oleobj_
    result = ole.Invoke(ole.GetIDsOfNames(name), 0, pythoncom.DISPATCH_METHOD, True, *args)
    return _wrap(result)


def _wrap(value):
    import win32com.client
    if type(value).__name__ == "PyIDispatch":
        return win32com.client.Dispatch(value)
    if isinstance(value, tuple):
        return tuple(_wrap(v) for v in value)
    return value


def access_selections(definition, model):
    """IFeatureData.AccessSelections(model, component) with an empty component.

    A plain None reaches SolidWorks as an empty VARIANT, which it rejects with
    "Type mismatch"; it wants a null IDispatch.
    """
    try:
        import pythoncom
        import win32com.client
        null_component = win32com.client.VARIANT(pythoncom.VT_DISPATCH, None)
    except ImportError:  # tests without pywin32
        null_component = None
    ok = call(definition, "AccessSelections", model, null_component)
    if ok is False:
        raise RuntimeError("SolidWorks refused AccessSelections")


def _byref_int():
    import pythoncom
    import win32com.client
    return win32com.client.VARIANT(pythoncom.VT_BYREF | pythoncom.VT_I4, 0)


def _doubles(values):
    try:
        import pythoncom
        import win32com.client
    except ImportError:  # tests without pywin32
        return [float(v) for v in values]
    return win32com.client.VARIANT(pythoncom.VT_ARRAY | pythoncom.VT_R8, [float(v) for v in values])


def open_part(app, path: Path):
    model = call(app, "GetOpenDocumentByName", str(path))
    if model is not None:
        log(f"{path.name} is already open in SolidWorks")
    else:
        log(f"Opening {path.name} (if this stalls, look for a dialog in SolidWorks)...")
        errors, warnings = _byref_int(), _byref_int()
        model = call(app, "OpenDoc6", str(path), SW_DOC_PART, SW_OPEN_SILENT, "", errors, warnings)
        if model is None:
            sys.exit(f"Error: SolidWorks couldn't open {path} (error code {errors.value}).")
        log("Opened")
    return model


class Xform:
    """Applies a SolidWorks MathTransform to points and vectors.

    Calling SolidWorks for every point is slow (two COM round trips each, which
    adds up to minutes on text-heavy sketches). So the transform's 4x3 matrix is
    read once and applied in Python. The matrix layout is checked against
    SolidWorks' own math on a test point first; if neither layout matches,
    every point goes through SolidWorks as before.
    """

    _TEST = (0.0123, -0.0456, 0.0789)

    def __init__(self, app, transform):
        self.mu = call(app, "GetMathUtility")
        self.t = transform
        self.mode = "com"
        try:
            a = [float(v) for v in transform.ArrayData]
            self.r, self.tr, self.s = [a[0:3], a[3:6], a[6:9]], a[9:12], a[12] or 1.0
            expected = self._com_point(self._TEST)
            for mode in ("row", "col"):
                self.mode = mode
                if all(abs(x - y) < 1e-12 for x, y in zip(self.point(self._TEST), expected)):
                    break
            else:
                self.mode = "com"
        except Exception:
            self.mode = "com"

    def _com_point(self, xyz):
        p = call(call(self.mu, "CreatePoint", _doubles(xyz)), "MultiplyTransform", self.t)
        return [float(v) for v in p.ArrayData[:3]]

    def _rotate(self, v):
        r = self.r
        if self.mode == "row":   # v . R
            return [v[0] * r[0][i] + v[1] * r[1][i] + v[2] * r[2][i] for i in range(3)]
        return [sum(r[i][j] * v[j] for j in range(3)) for i in range(3)]  # R . v

    def point(self, xyz):
        if self.mode == "com":
            return self._com_point(xyz)
        rv = self._rotate(xyz)
        return [rv[i] * self.s + self.tr[i] for i in range(3)]

    def vector(self, xyz):
        if self.mode == "com":
            v = call(call(self.mu, "CreateVector", _doubles(xyz)), "MultiplyTransform", self.t)
            d = [float(c) for c in v.ArrayData[:3]]
        else:
            d = self._rotate(xyz)
        n = math.sqrt(sum(c * c for c in d)) or 1.0
        return [c / n for c in d]


def _xyz(sketch_point):
    return [sketch_point.X, sketch_point.Y, sketch_point.Z]


# --------------------------------------------------------------------------- readers

def read_sketch(app, feat, report):
    sketch = call(feat, "GetSpecificFeature2")
    to_model = Xform(app, call(sketch.ModelToSketchTransform, "Inverse"))
    out = {
        "kind": "sketch",
        "name": feat.Name,
        "plane": {
            "origin": to_model.point([0, 0, 0]),
            "normal": to_model.vector([0, 0, 1]),
            "xDir": to_model.vector([1, 0, 0]),
        },
        "entities": [],
        "skipped": [],
    }
    segments = call(sketch, "GetSketchSegments") or ()
    log(f"    {len(segments)} sketch segments")
    for i, seg in enumerate(segments, 1):
        kind = call(seg, "GetType")
        if VERBOSE["segments"]:
            log(f"      segment {i}/{len(segments)} (type {kind})")
        construction = bool(seg.ConstructionGeometry)
        try:
            if kind == SEG_LINE:
                out["entities"].append({
                    "type": "line", "construction": construction,
                    "start": to_model.point(_xyz(call(seg, "GetStartPoint2"))),
                    "end": to_model.point(_xyz(call(seg, "GetEndPoint2"))),
                })
            elif kind == SEG_ARC:
                center = to_model.point(_xyz(call(seg, "GetCenterPoint2")))
                radius = float(call(seg, "GetRadius"))
                if call(seg, "IsCircle"):
                    out["entities"].append({"type": "circle", "construction": construction,
                                            "center": center, "radius": radius})
                else:
                    out["entities"].append({
                        "type": "arc", "construction": construction, "center": center, "radius": radius,
                        "start": to_model.point(_xyz(call(seg, "GetStartPoint2"))),
                        "end": to_model.point(_xyz(call(seg, "GetEndPoint2"))),
                        # +1 = counterclockwise about the sketch normal, -1 = clockwise
                        "ccw": call(seg, "GetRotationDir") == 1,
                    })
            elif kind == SEG_SPLINE:
                out["entities"].append(read_spline(seg, to_model, out["plane"], construction, report, feat.Name))
            else:
                name = {SEG_ELLIPSE: "ellipse", SEG_SPLINE: "spline", SEG_TEXT: "text",
                        SEG_PARABOLA: "parabola"}.get(kind, f"segment type {kind}")
                out["skipped"].append(name)
        except Exception as e:
            out["skipped"].append(f"segment type {kind} ({e})")
    # Free-standing points only: drop points that sit on a segment's end or center.
    used = []
    for e in out["entities"]:
        used += [e[k] for k in ("start", "end", "center") if k in e]
        used += e.get("through", []) + e.get("controlPoints", [])
    for pt in call(sketch, "GetSketchPoints2") or ():
        at = to_model.point(_xyz(pt))
        if not any(math.dist(at, u) < 1e-9 for u in used):
            out["entities"].append({"type": "point", "at": at})
            used.append(at)
    if out["skipped"]:
        report.append(f"Sketch '{feat.Name}': skipped {', '.join(sorted(set(out['skipped'])))}")
    return out


def _as_floats(res):
    """Floats from what an [out]-array call gave back, or None."""
    if isinstance(res, tuple) and len(res) == 2 and isinstance(res[0], (bool, int)) and \
            isinstance(res[1], (tuple, list)):
        res = res[1]
    if isinstance(res, (tuple, list)) and res and all(isinstance(v, (int, float)) for v in res):
        return [float(v) for v in res]
    return None


def _out_array(obj, name):
    """Read an array from a SolidWorks method with an [out] array argument.

    SplineParamData.GetControlPoints(out ControlPoints) and GetKnots(out
    Knots) return a bool and hand the array back through a by-reference
    argument. Called with no argument, SolidWorks answers "Parameter not
    optional", so a by-reference VARIANT is passed and read back.
    """
    errors = []
    try:
        import pythoncom
        import win32com.client
        ole = obj._oleobj_
        dispid = ole.GetIDsOfNames(name)
        out = win32com.client.VARIANT(pythoncom.VT_BYREF | pythoncom.VT_VARIANT, None)
        ret = ole.Invoke(dispid, 0, pythoncom.DISPATCH_METHOD, True, out)
        for candidate in (out.value, ret):
            got = _as_floats(candidate)
            if got:
                return got
        errors.append(f"by-reference call gave {ret!r}")
    except Exception as e:  # no pywin32 (tests) or the call itself failed
        errors.append(str(e))
    try:
        got = _as_floats(call(obj, name))
        if got:
            return got
    except Exception as e:
        errors.append(str(e))
    raise RuntimeError(f"{name} failed: {'; '.join(errors)}")


def _coplanar_all(points, plane, tol=1e-7):
    n, o = plane["normal"], plane["origin"]
    return all(abs(sum((p[i] - o[i]) * n[i] for i in range(3))) < tol for p in points)


def read_spline(seg, to_model, plane, construction, report, sketch_name):
    """A sketch spline: its exact NURBS data when SolidWorks gives it, plus its through points.

    Control points are returned in model space. Whether ICurve data comes in
    sketch or model space is decided by which reading lies in the sketch plane.
    """
    out = {"type": "spline", "construction": construction}

    # Through points (what the user dragged in SolidWorks) - always kept as a fallback.
    through = []
    try:
        raw = call(seg, "GetPoints2")
        raw = list(raw or ())
        if raw and isinstance(raw[0], (int, float)):
            through = [to_model.point(raw[i:i + 3]) for i in range(0, len(raw) - 2, 3)]
        else:
            through = [to_model.point(_xyz(p)) for p in raw]
    except Exception as e:
        report.append(f"Sketch '{sketch_name}': couldn't read spline points ({e})")
    if through:
        out["through"] = through
        out["start"], out["end"] = through[0], through[-1]

    # Exact NURBS.
    try:
        curve = call(seg, "GetCurve")
        try:
            spd = call(curve, "GetBCurveParams5", False, False, True, False)
        except Exception as e:
            raise RuntimeError(f"GetBCurveParams5 failed: {e}") from e
        dim, order = int(spd.Dimension), int(spd.Order)
        cps = _out_array(spd, "GetControlPoints")
        knots = _out_array(spd, "GetKnotPoints")
        pts = [cps[i:i + dim] for i in range(0, len(cps) - dim + 1, dim)]
        weights = [p[3] for p in pts] if dim == 4 else None
        xyz = [p[:3] for p in pts]
        as_model = xyz
        as_sketch = [to_model.point(p) for p in xyz]
        if _coplanar_all(as_model, plane) and not _coplanar_all(as_sketch, plane):
            ctrl = as_model
        elif _coplanar_all(as_sketch, plane) and not _coplanar_all(as_model, plane):
            ctrl = as_sketch
        elif through:   # both or neither lie in the plane: pick the one that starts where the spline starts
            ctrl = min((as_model, as_sketch), key=lambda c: math.dist(c[0], through[0]) + math.dist(c[-1], through[-1]))
        else:
            ctrl = as_sketch
        out.update({"degree": order - 1, "controlPoints": ctrl, "knots": knots, "weights": weights,
                    "periodic": bool(getattr(spd, "Periodic", False))})
        if not through:
            out["start"], out["end"] = ctrl[0], ctrl[-1]
    except Exception as e:
        report.append(f"Sketch '{sketch_name}': no exact spline data ({e}); using its through points")
    if "controlPoints" not in out and "through" not in out:
        raise RuntimeError("spline has neither curve data nor points")
    return out


def profile_sketch_name(feat):
    sub = call(feat, "GetFirstSubFeature")
    while sub is not None:
        if call(sub, "GetTypeName2") in ("ProfileFeature", "3DProfileFeature"):
            return sub.Name
        sub = call(sub, "GetNextSubFeature")
    return None


def read_extrude(feat, operation, report):
    d = call(feat, "GetDefinition")
    # "Extrusion"/"Boss" are always bosses and "Cut" always a cut. Only the
    # ambiguous "ICE" type asks IsBossFeature (which is False for a base extrude).
    if call(feat, "GetTypeName2") not in ("Extrusion", "Boss", "Cut"):
        try:
            operation = "ADD" if call(d, "IsBossFeature") else "REMOVE"
        except Exception:
            pass
    out = {
        "kind": "extrude",
        "name": feat.Name,
        "swType": call(feat, "GetTypeName2"),
        "operation": operation,
        "sketch": profile_sketch_name(feat),
        "reverse": bool(d.ReverseDirection),
        "merge": bool(getattr(d, "Merge", True)),
        "flipSideToCut": bool(getattr(d, "FlipSideToCut", False)) if operation == "REMOVE" else False,
        "bothDirections": bool(d.BothDirections),
        "dir1": _extrude_dir(d, True),
    }
    if out["bothDirections"]:
        out["dir2"] = _extrude_dir(d, False)
    try:
        if call(d, "IsThinFeature"):
            report.append(f"'{feat.Name}': thin-feature extrude, rebuilt as a solid extrude")
    except Exception:
        pass
    return out


def _extrude_dir(d, forward):
    code = int(call(d, "GetEndCondition", forward))
    out = {"end": END_CONDITIONS.get(code, f"UNKNOWN_{code}"), "endCode": code,
           "depth": float(call(d, "GetDepth", forward))}
    if call(d, "GetDraftWhileExtruding", forward):
        out["draftAngle"] = float(call(d, "GetDraftAngle", forward))
        out["draftOutward"] = bool(call(d, "GetDraftOutward", forward))
    return out


def read_revolve(app, model, feat, operation, report):
    d = call(feat, "GetDefinition")
    out = {
        "kind": "revolve",
        "name": feat.Name,
        "operation": operation,
        "sketch": profile_sketch_name(feat),
        "type": REVOLVE_TYPES.get(int(d.Type), f"UNKNOWN_{int(d.Type)}"),
        "angle1": float(call(d, "GetRevolutionAngle", True)),
        "angle2": float(call(d, "GetRevolutionAngle", False)),
        "reverse": bool(d.ReverseDirection),
        "merge": bool(getattr(d, "Merge", True)),
        "axis": None,
    }
    access_selections(d, model)
    try:
        axis = d.Axis
        try:  # sketch line or centerline
            sk = call(axis, "GetSketch")
            to_model = Xform(app, call(sk.ModelToSketchTransform, "Inverse"))
            out["axis"] = {"type": "sketchLine",
                           "start": to_model.point(_xyz(call(axis, "GetStartPoint2"))),
                           "end": to_model.point(_xyz(call(axis, "GetEndPoint2")))}
        except Exception:
            report.append(f"'{feat.Name}': revolve axis isn't a sketch line, which stage 1 can't rebuild")
    finally:
        call(d, "ReleaseSelectionAccess")
    return out


# --------------------------------------------------------------------------- edges (fillets, chamfers)

def edge_points(edge):
    """A few points on an edge in model space (meters).

    The edge's end vertices are always used: they are exact. Points sampled
    along the curve are added only if the curve's parameters line up with
    those vertices; on some edges (e.g. arcs whose circle runs the other way)
    ICurve.Evaluate2 over GetCurveParams3 lands on a different part of the
    circle. Closed edges have no vertices, so they use curve samples (any
    point on the closed curve is on the edge).
    """
    ends = []
    for getter in ("GetStartVertex", "GetEndVertex"):
        try:
            v = call(edge, getter)
            if v is not None:
                ends.append([float(c) for c in call(v, "GetPoint")[:3]])
        except Exception:
            pass
    samples = []
    try:
        params = call(edge, "GetCurveParams3")
        u0, u1 = float(params.UMinValue), float(params.UMaxValue)
        curve = call(edge, "GetCurve")
        for t in (0.0, 0.37, 0.5, 0.81, 1.0):
            res = call(curve, "Evaluate2", u0 + (u1 - u0) * t, 0)
            samples.append([float(c) for c in res[:3]])
    except Exception:
        samples = []
    if len(ends) < 2:
        return samples[:4] if samples else ends
    if samples:
        first, last = samples[0], samples[-1]
        lined_up = ((math.dist(first, ends[0]) < 1e-7 and math.dist(last, ends[1]) < 1e-7) or
                    (math.dist(first, ends[1]) < 1e-7 and math.dist(last, ends[0]) < 1e-7))
        if lined_up:
            return ends + samples[1:-1]
    return ends


def is_face(obj):
    try:
        call(obj, "GetEdges")
        call(obj, "GetSurface")
        return True
    except Exception:
        return False


def selected_edges(d, report, feat_name):
    """Edges a fillet/chamfer was applied to (faces are expanded to their edges)."""
    items = []
    for attr in ("Edges", "GetEdges"):
        try:
            got = call(d, attr)
            if got:
                items = list(got)
                break
        except Exception:
            pass
    if not items:
        try:
            n = int(call(d, "GetFilletItemsCount"))
            for i in range(n):
                try:
                    items.append(call(d, "GetFilletItemAtIndex", i + 1))
                except Exception:
                    items.append(call(d, "GetFilletItemAtIndex", i))
        except Exception:
            pass
    if not items:
        for attr in ("GetEntities", "GetChamferEntities"):
            try:
                got = call(d, attr)
                if got:
                    items = list(got)
                    break
            except Exception:
                pass
    edges = []
    for it in items:
        if it is None:
            continue
        if is_face(it):
            edges += list(call(it, "GetEdges") or ())
        else:
            edges.append(it)
    out = [edge_points(e) for e in edges]
    out = [p for p in out if p]
    if not out:
        report.append(f"'{feat_name}': couldn't read which edges it uses")
    return out


def read_fillet(model, feat, report):
    d = call(feat, "GetDefinition")
    access_selections(d, model)   # rolls back so the original edges exist
    try:
        kind = FILLET_KINDS.get(int(d.Type), f"UNKNOWN_{int(d.Type)}")
        out = {"kind": "fillet", "name": feat.Name, "filletType": kind,
               "radius": float(d.DefaultRadius),
               "tangentPropagation": bool(getattr(d, "PropagateToTangentFaces", True)),
               "edges": selected_edges(d, report, feat.Name)}
    finally:
        call(d, "ReleaseSelectionAccess")
    log(f"    {len(out['edges'])} edges, radius {out['radius'] * 1000:g} mm")
    return out


def read_chamfer(model, feat, report):
    d = call(feat, "GetDefinition")
    access_selections(d, model)
    try:
        kind = CHAMFER_KINDS.get(int(d.Type), f"UNKNOWN_{int(d.Type)}")
        out = {"kind": "chamfer", "name": feat.Name, "chamferType": kind,
               "edges": selected_edges(d, report, feat.Name)}
        try:
            out["distance1"] = float(call(d, "GetEdgeChamferDistance", 0))
            out["distance2"] = float(call(d, "GetEdgeChamferDistance", 1))
        except Exception:
            pass
        try:
            out["angle"] = float(d.EdgeChamferAngle)
        except Exception:
            pass
        try:
            out["flip"] = bool(d.FlipDirection)
        except Exception:
            out["flip"] = False
    finally:
        call(d, "ReleaseSelectionAccess")
    log(f"    {len(out['edges'])} edges, {kind}")
    return out


def body_summary(body):
    """Name, volume and centroid of a SolidWorks body (model space, meters)."""
    out = {"name": str(getattr(body, "Name", "") or "")}
    try:
        mp = list(call(body, "GetMassProperties", 1.0))   # [cx, cy, cz, volume, area, mass, ...]
        out.update({"centroid": [float(v) for v in mp[:3]], "volume": float(mp[3]), "area": float(mp[4])})
    except Exception:
        box = list(call(body, "GetBodyBox"))              # [xmin, ymin, zmin, xmax, ymax, zmax]
        out["centroid"] = [(float(box[i]) + float(box[i + 3])) / 2 for i in range(3)]
    return out


def read_delete_body(model, feat, report):
    """Body-Delete/Keep: which bodies it names, and whether it keeps or deletes them."""
    d = call(feat, "GetDefinition")
    access_selections(d, model)   # rolls back so the bodies exist as they were
    try:
        keep = bool(getattr(d, "KeepBodies", False))
        bodies = [body_summary(b) for b in (call(d, "Bodies") or ()) if b is not None]
    finally:
        call(d, "ReleaseSelectionAccess")
    if not bodies:
        raise RuntimeError("no bodies were read from it")
    log(f"    {'keeps' if keep else 'deletes'} {len(bodies)} bod{'y' if len(bodies) == 1 else 'ies'}: "
        + ", ".join(b["name"] or "?" for b in bodies))
    return {"kind": "deleteBodies", "name": feat.Name, "keep": keep, "bodies": bodies}


def read_ref_plane(app, feat):
    plane = call(feat, "GetSpecificFeature2")
    xf = Xform(app, plane.Transform)
    return {"kind": "plane", "name": feat.Name,
            "origin": xf.point([0, 0, 0]), "normal": xf.vector([0, 0, 1]), "xDir": xf.vector([1, 0, 0])}


def mass_properties(model):
    try:
        mp = call(model.Extension, "CreateMassProperty")
        return {"volume": float(mp.Volume), "surfaceArea": float(mp.SurfaceArea),
                "centerOfMass": [float(c) for c in mp.CenterOfMass]}
    except Exception as e:
        return {"error": str(e)}


def walk_tree(app, model):
    items, report = [], []
    seen_sketches = set()
    index = 0
    feat = call(model, "FirstFeature")
    while feat is not None:
        ftype, name = call(feat, "GetTypeName2"), feat.Name
        index += 1
        if ftype not in SILENT_TYPES:
            log(f"  [{index}] {name} ({ftype})")
        try:
            if call(feat, "IsSuppressed"):
                report.append(f"'{name}': suppressed, skipped")
            elif ftype in SILENT_TYPES:
                pass
            elif ftype in FILLET_TYPES:
                items.append(read_fillet(model, feat, report))
            elif ftype in CHAMFER_TYPES:
                items.append(read_chamfer(model, feat, report))
            elif ftype == "RefPlane":
                items.append(read_ref_plane(app, feat))
            elif ftype == "DeleteBody":
                items.append(read_delete_body(model, feat, report))
            elif ftype in ("ProfileFeature",):
                if name not in seen_sketches:
                    items.append(read_sketch(app, feat, report))
                    seen_sketches.add(name)
            elif ftype in EXTRUDE_TYPES or ftype in REVOLVE_TYPES_BY_NAME:
                # The profile sketch is a sub-feature; emit it just before the feature.
                sub = call(feat, "GetFirstSubFeature")
                while sub is not None:
                    if call(sub, "GetTypeName2") == "ProfileFeature" and sub.Name not in seen_sketches:
                        log(f"    reading its sketch {sub.Name}")
                        items.append(read_sketch(app, sub, report))
                        seen_sketches.add(sub.Name)
                    sub = call(sub, "GetNextSubFeature")
                if ftype in EXTRUDE_TYPES:
                    items.append(read_extrude(feat, EXTRUDE_TYPES[ftype], report))
                else:
                    items.append(read_revolve(app, model, feat, REVOLVE_TYPES_BY_NAME[ftype], report))
            else:
                items.append({"kind": "unsupported", "name": name, "swType": ftype})
        except Exception as e:
            items.append({"kind": "unsupported", "name": name, "swType": ftype, "error": str(e)})
            where = traceback.extract_tb(e.__traceback__)[-1]
            report.append(f"'{name}' ({ftype}): couldn't read: {e} [at line {where.lineno}: {where.line}]")
            if "--debug" in sys.argv:
                traceback.print_exc()
        feat = call(feat, "GetNextFeature")
    return items, report


# --------------------------------------------------------------------------- main

def pick_file():
    import tkinter as tk
    from tkinter import filedialog
    root = tk.Tk()
    root.withdraw()
    root.attributes("-topmost", True)
    chosen = filedialog.askopenfilename(title="Choose a SolidWorks part",
                                        filetypes=[("SolidWorks parts", "*.sldprt *.SLDPRT")])
    root.destroy()
    return Path(chosen) if chosen else None


def main(argv=None) -> int:
    p = argparse.ArgumentParser(description="Save a SolidWorks part's feature tree as JSON.")
    p.add_argument("file", type=Path, nargs="?", help="SolidWorks part (.sldprt); omit to pick one")
    p.add_argument("-o", "--output", type=Path, help="Output JSON (default: <part>.features.json)")
    p.add_argument("--debug", action="store_true", help="Print full errors and every sketch segment")
    args = p.parse_args(argv)
    VERBOSE["segments"] = args.debug

    path = args.file or pick_file()
    if path is None:
        print("No file selected.")
        return 2
    path = path.expanduser().resolve()
    if not path.is_file():
        print(f"Error: file not found: {path}", file=sys.stderr)
        return 2

    app = connect_solidworks()
    model = open_part(app, path)
    log(f"Reading feature tree of {path.name}...")
    items, report = walk_tree(app, model)
    log("Computing mass properties...")

    data = {
        "format": "sw-feature-tree",
        "formatVersion": FORMAT_VERSION,
        "source": path.name,
        "extractedAt": datetime.now(timezone.utc).isoformat(timespec="seconds"),
        "units": "meters, radians",
        "massProperties": mass_properties(model),
        "features": items,
        "notes": report,
    }
    out = args.output or path.with_suffix(".features.json")
    out.write_text(json.dumps(data, indent=2))

    counts = {}
    for it in items:
        counts[it["kind"]] = counts.get(it["kind"], 0) + 1
    print(f"Wrote {out}")
    print("  " + ", ".join(f"{v} {k}" for k, v in counts.items()))
    for line in report:
        print(f"  note: {line}")
    unsupported = [f"{i['name']} ({i['swType']})" for i in items if i["kind"] == "unsupported"]
    if unsupported:
        print("  not supported yet: " + ", ".join(unsupported))
    return 0


if __name__ == "__main__":
    from output_capture import capture_output_to_clipboard
    capture_output_to_clipboard()
    sys.exit(main())
