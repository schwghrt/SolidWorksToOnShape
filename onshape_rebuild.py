#!/usr/bin/env python3
"""
onshape_rebuild.py - Rebuild a SolidWorks feature tree as native Onshape features.

Reads the JSON written by sw_extract.py and adds each plane, sketch, extrude
and revolve to an Onshape Part Studio in the same order and with the same
names. At the end it compares Onshape's volume and surface area with the
numbers SolidWorks reported, and writes a report of anything it skipped.

Orientation: SolidWorks is Y-up and Onshape is Z-up, so the part is rotated
so that SolidWorks' Front/Top/Right planes land on Onshape's Front/Top/Right.

Usage:
    python onshape_rebuild.py                                       # pick the .features.json in a dialog
    python onshape_rebuild.py bracket.features.json                 # same document as last run (else new)
    python onshape_rebuild.py bracket.features.json --document-url "<Onshape URL>"
    python onshape_rebuild.py bracket.features.json --dry-run       # no API calls; writes the feature JSON
    python onshape_rebuild.py --dump-features "<Onshape Part Studio URL>"   # print a Part Studio's features
"""

from __future__ import annotations

import argparse
import json
import math
import re
import sys
from pathlib import Path

from onshape_api import DOC_URL_RE, OnshapeError, client_from_env

TOL = 1e-9          # meters, for matching points
ANG_TOL = 1e-7      # for unit-vector comparisons

# ----------------------------------------------------------------------------- vector math

Vec = list


def sub(a, b): return [a[0] - b[0], a[1] - b[1], a[2] - b[2]]
def dot(a, b): return a[0] * b[0] + a[1] * b[1] + a[2] * b[2]
def cross(a, b): return [a[1] * b[2] - a[2] * b[1], a[2] * b[0] - a[0] * b[2], a[0] * b[1] - a[1] * b[0]]
def scale(a, s): return [a[0] * s, a[1] * s, a[2] * s]
def norm(a): return math.sqrt(dot(a, a))
def unit(a): n = norm(a) or 1.0; return scale(a, 1 / n)  # noqa: E702


def sw_to_onshape(p: Vec) -> Vec:
    """SolidWorks (Y-up) -> Onshape (Z-up): Front->Front, Top->Top, Right->Right."""
    return [p[0], -p[2], p[1]]


DEFAULT_PLANES = {  # Onshape default plane frames
    "Top":   {"origin": [0, 0, 0], "normal": [0, 0, 1], "x": [1, 0, 0]},
    "Front": {"origin": [0, 0, 0], "normal": [0, -1, 0], "x": [1, 0, 0]},
    "Right": {"origin": [0, 0, 0], "normal": [1, 0, 0], "x": [0, 1, 0]},
}


def coplanar(origin, normal, frame) -> bool:
    return abs(abs(dot(normal, frame["normal"])) - 1) < ANG_TOL and abs(dot(sub(origin, frame["origin"]), frame["normal"])) < 1e-8


class Frame:
    """A sketch plane as Onshape defines it; converts model points to sketch 2D."""

    def __init__(self, origin, normal, x):
        self.origin, self.normal, self.x = origin, unit(normal), unit(x)
        self.y = cross(self.normal, self.x)

    def uv(self, p):
        d = sub(p, self.origin)
        return dot(d, self.x), dot(d, self.y)


# ----------------------------------------------------------------------------- feature JSON

def q_ids(param_id, ids):
    return {"btType": "BTMParameterQueryList-148", "parameterId": param_id,
            "queries": [{"btType": "BTMIndividualQuery-138", "deterministicIds": list(ids)}]}


def q_fs(param_id, expression):
    """A query written in FeatureScript, resolved by Onshape when the feature regenerates.

    Saves the separate FeatureScript call a deterministic-id lookup would cost.
    """
    return {"btType": "BTMParameterQueryList-148", "parameterId": param_id,
            "queries": [{"btType": "BTMIndividualQuery-138", "queryString": f"query = {expression};"}]}


def q_plane(param_id, found):
    """Query for a plane found by Rebuilder.find_plane: by FeatureScript or by id."""
    return q_fs(param_id, found["query"]) if "query" in found else q_ids(param_id, [found["id"]])


def fs_default_plane(name):
    return f'qCreatedBy(makeId("{name}"), EntityType.FACE)'


def p_enum(param_id, enum_name, value):
    return {"btType": "BTMParameterEnum-145", "parameterId": param_id, "enumName": enum_name, "value": value}


def p_bool(param_id, value):
    return {"btType": "BTMParameterBoolean-144", "parameterId": param_id, "value": bool(value)}


def p_qty(param_id, expression):
    return {"btType": "BTMParameterQuantity-147", "parameterId": param_id, "expression": expression}


def mm(meters: float) -> str:
    return f"{round(meters * 1000, 6):g} mm"


def deg(radians: float) -> str:
    return f"{round(math.degrees(radians), 6):g} deg"


# ----------------------------------------------------------------------------- splines

SPLINE_MODES = ("controlpoint", "interpolated", "polyline")


def nurbs_point(degree, ctrl, knots, weights, t):
    """Evaluate a (rational) B-spline at t with de Boor's algorithm."""
    n = len(ctrl) - 1
    t = min(max(t, knots[degree]), knots[n + 1])
    k = degree
    while k < n and t >= knots[k + 1]:
        k += 1
    w = weights or [1.0] * len(ctrl)
    dim = len(ctrl[0])
    d = [[ctrl[j][i] * w[j] for i in range(dim)] + [w[j]] for j in range(k - degree, k + 1)]
    for r in range(1, degree + 1):
        for j in range(degree, r - 1, -1):
            i = j + k - degree
            denom = knots[i + degree - r + 1] - knots[i]
            a = 0.0 if denom == 0 else (t - knots[i]) / denom
            d[j] = [(1 - a) * d[j - 1][c] + a * d[j][c] for c in range(dim + 1)]
    return [d[degree][c] / d[degree][dim] for c in range(dim)]


def spline_samples(e, count=48):
    """Points along a spline entity (model space), from its NURBS data or its through points."""
    if e.get("controlPoints"):
        deg, knots = e["degree"], e["knots"]
        t0, t1 = knots[deg], knots[len(e["controlPoints"])]
        return [nurbs_point(deg, e["controlPoints"], knots, e.get("weights"), t0 + (t1 - t0) * i / count)
                for i in range(count + 1)]
    return list(e.get("through", []))


def sketch_entities(sk: dict, frame: Frame, sw_normal: Vec, spline_mode: str = "controlpoint"):
    """Build Onshape sketch entities + coincident/horizontal/vertical constraints."""
    entities, constraints, points = [], [], []   # points: (u, v, "id.start")
    flipped = dot(sw_normal, frame.normal) < 0   # arcs turn the other way if the plane normal flipped
    n = {"line": 0, "arc": 0, "circle": 0, "point": 0}

    def next_id(kind):
        n[kind] += 1
        return f"{kind}{n[kind]}"

    for e in sk["entities"]:
        kind = e["type"]
        if kind == "line":
            eid = next_id("line")
            (x0, y0), (x1, y1) = frame.uv(e["start"]), frame.uv(e["end"])
            length = math.hypot(x1 - x0, y1 - y0)
            if length < TOL:
                continue
            entities.append({
                "btType": "BTMSketchCurveSegment-155", "entityId": eid, "isConstruction": e.get("construction", False),
                "startPointId": f"{eid}.start", "endPointId": f"{eid}.end", "startParam": 0.0, "endParam": length,
                "geometry": {"btType": "BTCurveGeometryLine-117", "pntX": x0, "pntY": y0,
                             "dirX": (x1 - x0) / length, "dirY": (y1 - y0) / length},
            })
            points += [(x0, y0, f"{eid}.start"), (x1, y1, f"{eid}.end")]
            if abs(y1 - y0) < TOL:
                constraints.append(("HORIZONTAL", eid))
            elif abs(x1 - x0) < TOL:
                constraints.append(("VERTICAL", eid))
        elif kind == "circle":
            eid = next_id("circle")
            cx, cy = frame.uv(e["center"])
            entities.append({
                "btType": "BTMSketchCurve-4", "entityId": eid, "centerId": f"{eid}.center",
                "isConstruction": e.get("construction", False),
                "geometry": {"btType": "BTCurveGeometryCircle-115", "radius": e["radius"], "xCenter": cx,
                             "yCenter": cy, "xDir": 1.0, "yDir": 0.0, "clockwise": False},
            })
            points.append((cx, cy, f"{eid}.center"))
        elif kind == "arc":
            eid = next_id("arc")
            cx, cy = frame.uv(e["center"])
            s, t = frame.uv(e["start"]), frame.uv(e["end"])
            ccw = e["ccw"] != flipped
            if not ccw:                      # store every arc counterclockwise
                s, t = t, s
            a0 = math.atan2(s[1] - cy, s[0] - cx)
            a1 = math.atan2(t[1] - cy, t[0] - cx)
            while a1 <= a0:
                a1 += 2 * math.pi
            start_id, end_id = (f"{eid}.start", f"{eid}.end")
            entities.append({
                "btType": "BTMSketchCurveSegment-155", "entityId": eid, "isConstruction": e.get("construction", False),
                "startPointId": start_id, "endPointId": end_id, "centerId": f"{eid}.center",
                "startParam": a0, "endParam": a1,
                "geometry": {"btType": "BTCurveGeometryCircle-115", "radius": e["radius"], "xCenter": cx,
                             "yCenter": cy, "xDir": 1.0, "yDir": 0.0, "clockwise": False},
            })
            points += [(s[0], s[1], start_id), (t[0], t[1], end_id), (cx, cy, f"{eid}.center")]
        elif kind == "spline":
            n["spline"] = n.get("spline", 0) + 1
            eid = f"spline{n['spline']}"
            construction = e.get("construction", False)
            mode = spline_mode
            if mode == "controlpoint" and not e.get("controlPoints"):
                mode = "interpolated"
            if mode == "interpolated" and len(e.get("through") or []) < 2:
                mode = "polyline"
            if mode == "controlpoint":
                deg, knots = e["degree"], e["knots"]
                k0, k1 = knots[0], knots[-1]
                span = (k1 - k0) or 1.0
                norm_knots = [(k - k0) / span for k in knots]
                uv = [frame.uv(p) for p in e["controlPoints"]]
                geom = {"btType": "BTCurveGeometryControlPointSpline-2197", "degree": deg,
                        "isPeriodic": False, "isRational": bool(e.get("weights")),
                        "controlPointCount": len(uv),
                        "controlPoints": [c for p in uv for c in p], "knots": norm_knots}
                if e.get("weights"):
                    geom["weights"] = list(e["weights"])
                entities.append({"btType": "BTMSketchCurveSegment-155", "entityId": eid,
                                 "isConstruction": construction,
                                 "startPointId": f"{eid}.start", "endPointId": f"{eid}.end",
                                 "startParam": norm_knots[deg], "endParam": norm_knots[len(uv)],
                                 "geometry": geom})
                ends = (uv[0], uv[-1])
            elif mode == "interpolated":
                uv = [frame.uv(p) for p in e["through"]]
                entities.append({"btType": "BTMSketchCurveSegment-155", "entityId": eid,
                                 "isConstruction": construction,
                                 "startPointId": f"{eid}.start", "endPointId": f"{eid}.end",
                                 "startParam": 0.0, "endParam": 1.0,
                                 "geometry": {"btType": "BTCurveGeometryInterpolatedSpline-116",
                                              "isPeriodic": False,
                                              "interpolationPoints": [c for p in uv for c in p]}})
                ends = (uv[0], uv[-1])
            else:  # polyline: always accepted, close to the curve, but not a real spline
                uv = [frame.uv(p) for p in spline_samples(e)]
                for j, (a, b) in enumerate(zip(uv, uv[1:])):
                    length = math.hypot(b[0] - a[0], b[1] - a[1])
                    if length < TOL:
                        continue
                    lid = f"{eid}_seg{j}"
                    entities.append({
                        "btType": "BTMSketchCurveSegment-155", "entityId": lid, "isConstruction": construction,
                        "startPointId": f"{lid}.start", "endPointId": f"{lid}.end",
                        "startParam": 0.0, "endParam": length,
                        "geometry": {"btType": "BTCurveGeometryLine-117", "pntX": a[0], "pntY": a[1],
                                     "dirX": (b[0] - a[0]) / length, "dirY": (b[1] - a[1]) / length}})
                    points += [(a[0], a[1], f"{lid}.start"), (b[0], b[1], f"{lid}.end")]
                continue
            points += [(ends[0][0], ends[0][1], f"{eid}.start"), (ends[1][0], ends[1][1], f"{eid}.end")]
        elif kind == "point":
            eid = next_id("point")
            x, y = frame.uv(e["at"])
            entities.append({"btType": "BTMSketchPoint-158", "entityId": eid, "isUserPoint": True, "x": x, "y": y})
            points.append((x, y, eid))

    # Coincident constraints wherever end points meet.
    groups: list[list] = []
    for x, y, pid in points:
        for g in groups:
            if math.hypot(g[0][0] - x, g[0][1] - y) < 1e-8:
                g.append((x, y, pid))
                break
        else:
            groups.append([(x, y, pid)])
    out_constraints = []
    k = 0
    for g in groups:
        for a, b in zip(g, g[1:]):
            k += 1
            out_constraints.append({
                "btType": "BTMSketchConstraint-2", "constraintType": "COINCIDENT", "entityId": f"coincident{k}",
                "parameters": [{"btType": "BTMParameterString-149", "parameterId": "localFirst", "value": a[2]},
                               {"btType": "BTMParameterString-149", "parameterId": "localSecond", "value": b[2]}],
            })
    for ctype, eid in constraints:
        k += 1
        out_constraints.append({
            "btType": "BTMSketchConstraint-2", "constraintType": ctype, "entityId": f"{ctype.lower()}{k}",
            "parameters": [{"btType": "BTMParameterString-149", "parameterId": "localFirst", "value": eid}],
        })
    return entities, out_constraints


# ----------------------------------------------------------------------------- FeatureScript snippets

# ----------------------------------------------------------------------------- nested profiles

def _polyline(e, frame, flipped):
    """A sketch curve as 2D points in the sketch frame, or None for points/construction."""
    kind = e["type"]
    if e.get("construction") or kind == "point":
        return None
    if kind == "line":
        return [frame.uv(e["start"]), frame.uv(e["end"])]
    if kind == "circle":
        cx, cy = frame.uv(e["center"])
        r = e["radius"]
        return [(cx + r * math.cos(a), cy + r * math.sin(a)) for a in
                (2 * math.pi * i / 32 for i in range(33))]
    if kind == "arc":
        cx, cy = frame.uv(e["center"])
        s, t = frame.uv(e["start"]), frame.uv(e["end"])
        ccw = e["ccw"] != flipped
        a0, a1 = math.atan2(s[1] - cy, s[0] - cx), math.atan2(t[1] - cy, t[0] - cx)
        if ccw:
            while a1 <= a0:
                a1 += 2 * math.pi
        else:
            while a1 >= a0:
                a1 -= 2 * math.pi
        r = e["radius"]
        mid = [(cx + r * math.cos(a0 + (a1 - a0) * i / 16), cy + r * math.sin(a0 + (a1 - a0) * i / 16))
               for i in range(1, 16)]
        return [s] + mid + [t]
    if kind == "spline":
        pts = [frame.uv(p) for p in spline_samples(e)]
        if e.get("start") and e.get("end"):
            pts[0], pts[-1] = frame.uv(e["start"]), frame.uv(e["end"])
        return pts
    return None


def _loops(curves, tol=1e-7):
    """Chain open curves end to end into closed loops; None if they don't form clean loops."""
    loops, open_ = [], []
    for c in curves:
        if math.dist(c[0], c[-1]) < tol and len(c) > 2:
            loops.append(c)
        else:
            open_.append(c)
    nodes = []

    def node(p):
        for i, q in enumerate(nodes):
            if math.dist(p, q) < tol:
                return i
        nodes.append(p)
        return len(nodes) - 1

    ends = [(node(c[0]), node(c[-1])) for c in open_]
    at = {}
    for k, (a, b) in enumerate(ends):
        at.setdefault(a, []).append(k)
        at.setdefault(b, []).append(k)
    if any(len(v) != 2 for v in at.values()):
        return None                      # a branch or a loose end: leave the regions to Onshape
    used = set()
    for k0 in range(len(open_)):
        if k0 in used:
            continue
        pts, k, here = [], k0, ends[k0][0]
        while k not in used:
            used.add(k)
            seg = open_[k] if ends[k][0] == here else open_[k][::-1]
            here = ends[k][1] if ends[k][0] == here else ends[k][0]
            pts += seg[:-1]
            k = next(j for j in at[here] if j != k)
        loops.append(pts + [pts[0]])
    return loops


def _inside(p, poly):
    x, y, hit = p[0], p[1], False
    for (x0, y0), (x1, y1) in zip(poly, poly[1:]):
        if (y0 > y) != (y1 > y) and x < x0 + (y - y0) * (x1 - x0) / (y1 - y0):
            hit = not hit
    return hit


def _dist_to(p, poly):
    best = float("inf")
    for a, b in zip(poly, poly[1:]):
        dx, dy = b[0] - a[0], b[1] - a[1]
        L = dx * dx + dy * dy
        t = 0 if L == 0 else max(0, min(1, ((p[0] - a[0]) * dx + (p[1] - a[1]) * dy) / L))
        best = min(best, math.hypot(p[0] - a[0] - t * dx, p[1] - a[1] - t * dy))
    return best


def nested_region_points(entities, frame, sw_normal):
    """SolidWorks extrudes nested closed loops alternately (outer ring in, island out, the shape
    inside the island in again). Onshape's qSketchRegion(id, true) drops everything nested inside
    a hole. When a sketch nests loops 2+ deep, return one point (Onshape model space) inside each
    region SolidWorks would use; otherwise None (Onshape's own choice already matches)."""
    flipped = dot(sw_normal, frame.normal) < 0
    curves = [c for c in (_polyline(e, frame, flipped) for e in entities) if c]
    loops = _loops(curves) if curves else None
    if not loops:
        return None
    depth = [sum(_inside(loops[i][0], loops[j]) for j in range(len(loops)) if j != i) for i in range(len(loops))]
    if max(depth) < 2:
        return None
    points = []
    for i, loop in enumerate(loops):
        if depth[i] % 2:
            continue
        holes = [loops[j] for j in range(len(loops)) if depth[j] == depth[i] + 1 and _inside(loops[j][0], loop)]
        us, vs = [p[0] for p in loop], [p[1] for p in loop]
        best, best_d = None, 0.0
        n = 40
        for a in range(1, n):
            for b in range(1, n):
                p = (min(us) + (max(us) - min(us)) * a / n, min(vs) + (max(vs) - min(vs)) * b / n)
                if not _inside(p, loop) or any(_inside(p, h) for h in holes):
                    continue
                d = min([_dist_to(p, loop)] + [_dist_to(p, h) for h in holes])
                if d > best_d:
                    best, best_d = p, d
        if best is None:
            return None
        points.append([frame.origin[k] + best[0] * frame.x[k] + best[1] * frame.y[k] for k in range(3)])
    return points


def fs_vec(v):
    return "vector(" + ", ".join(repr(float(c)) for c in v) + ")"


def fs_find_plane(origin, normal, plane_feature_ids):
    extra = "".join(f'cands = append(cands, qCreatedBy(makeId("{fid}"), EntityType.FACE));\n'
                    for fid in plane_feature_ids)
    return f"""function(context is Context, queries is map)
{{
    var n = {fs_vec(normal)};
    var o = {fs_vec(origin)} * meter;
    var cands = [qCreatedBy(makeId("Top"), EntityType.FACE), qCreatedBy(makeId("Front"), EntityType.FACE),
                 qCreatedBy(makeId("Right"), EntityType.FACE)];
    {extra}
    cands = append(cands, qGeometry(qEverything(EntityType.FACE), GeometryType.PLANE));
    for (var c in cands)
    {{
        for (var f in evaluateQuery(context, c))
        {{
            var pl = evPlane(context, {{ "face" : f }});
            if (abs(abs(dot(pl.normal, n)) - 1) < 1e-6 && abs(dot(o - pl.origin, pl.normal)) < 1e-6 * meter)
            {{
                return {{ "id" : transientQueriesToStrings(f),
                         "origin" : [pl.origin[0] / meter, pl.origin[1] / meter, pl.origin[2] / meter],
                         "normal" : [pl.normal[0], pl.normal[1], pl.normal[2]],
                         "x" : [pl.x[0], pl.x[1], pl.x[2]] }};
            }}
        }}
    }}
    return undefined;
}}"""


def fs_sketch_regions(feature_id):
    return f"""function(context is Context, queries is map)
{{
    return transientQueriesToStrings(evaluateQuery(context, qSketchRegion(makeId("{feature_id}"), true)));
}}"""


def fs_sketch_edge(feature_id, entity_id):
    return f"""function(context is Context, queries is map)
{{
    return transientQueriesToStrings(evaluateQuery(context, sketchEntityQuery(makeId("{feature_id}"), EntityType.EDGE, "{entity_id}")));
}}"""


def fs_find_edges(point_sets):
    """For each SolidWorks edge (a list of points on it), find the matching Onshape solid edge.

    First the exact test (edges passing through every point). If none do, the
    solid edge whose farthest sample point is closest wins, as long as that is
    within 0.05 mm. Each result says how far off the match was.
    """
    sets = ", ".join("[" + ", ".join(fs_vec(p) for p in pts) + "]" for pts in point_sets)
    return f"""function(context is Context, queries is map)
{{
    var solidEdges = qOwnedByBody(qAllModifiableSolidBodies(), EntityType.EDGE);
    var allEdges = evaluateQuery(context, solidEdges);
    var out = [];
    for (var pts in [{sets}])
    {{
        var q = solidEdges;
        for (var p in pts)
        {{
            q = qContainsPoint(q, p * meter);
        }}
        var exact = evaluateQuery(context, q);
        if (size(exact) > 0)
        {{
            out = append(out, {{ "ids" : transientQueriesToStrings(exact), "gap" : 0 }});
            continue;
        }}
        var best = undefined;
        var bestGap = 1e9;
        for (var e in allEdges)
        {{
            var worst = 0;
            for (var p in pts)
            {{
                var d = evDistance(context, {{ "side0" : e, "side1" : p * meter }}).distance / meter;
                if (d > worst)
                    worst = d;
            }}
            if (worst < bestGap)
            {{
                bestGap = worst;
                best = e;
            }}
        }}
        if (best != undefined && bestGap < 5e-5)
            out = append(out, {{ "ids" : [transientQueriesToStrings(best)], "gap" : bestGap }});
        else
            out = append(out, {{ "ids" : [], "gap" : bestGap }});
    }}
    return out;
}}"""


def fs_match_bodies(targets):
    """Match SolidWorks bodies (Onshape-space centroid in m, volume in m^3) to Onshape solid bodies.

    Each target takes the unmatched body with the closest centroid, with volume
    as a tie-breaker. Returns every body's id, which ones matched, and how well.
    """
    rows = ", ".join(f"[{fs_vec(t['centroid'])} * meter, {float(t.get('volume') or 0)!r}]" for t in targets)
    return f"""function(context is Context, queries is map)
{{
    var bodies = evaluateQuery(context, qAllModifiableSolidBodies());
    var info = [];
    for (var b in bodies)
    {{
        info = append(info, {{ "c" : evApproximateCentroid(context, {{ "entities" : b }}),
                               "v" : evVolume(context, {{ "entities" : b }}) / (meter ^ 3) }});
    }}
    var used = {{}};
    var matches = [];
    for (var t in [{rows}])
    {{
        var best = -1;
        var bestScore = inf;
        for (var i = 0; i < size(info); i += 1)
        {{
            if (used[i] == true)
                continue;
            var ratio = t[1] > 0 ? info[i].v / t[1] : 1;
            var score = norm(info[i].c - t[0]) / meter * 1000 + 10 * abs(ratio - 1);
            if (score < bestScore)
            {{
                best = i;
                bestScore = score;
            }}
        }}
        if (best < 0)
        {{
            matches = append(matches, {{ "index" : -1 }});
            continue;
        }}
        used[best] = true;
        matches = append(matches, {{ "index" : best, "gap" : norm(info[best].c - t[0]) / meter,
                                     "ratio" : t[1] > 0 ? info[best].v / t[1] : 1 }});
    }}
    var ids = [];
    for (var b in bodies)
    {{
        ids = append(ids, transientQueriesToStrings(b));
    }}
    return {{ "ids" : ids, "matches" : matches }};
}}"""


def fs_inspect(fids):
    """Where each feature's sketch vertices / bodies ended up, and each sketch's plane."""
    ids = ", ".join(f'"{fid}"' for fid in fids)
    return f"""function(context is Context, queries is map)
{{
    var result = {{}};
    for (var fid in [{ids}])
    {{
        var r = {{}};
        var verts = qCreatedBy(makeId(fid), EntityType.VERTEX);
        var bodies = qCreatedBy(makeId(fid), EntityType.BODY);
        var q = size(evaluateQuery(context, bodies)) > 0 ? bodies : verts;
        if (size(evaluateQuery(context, q)) > 0)
        {{
            var bb = evBox3d(context, {{ "topology" : q, "tight" : true }});
            r.min = [bb.minCorner[0] / meter, bb.minCorner[1] / meter, bb.minCorner[2] / meter];
            r.max = [bb.maxCorner[0] / meter, bb.maxCorner[1] / meter, bb.maxCorner[2] / meter];
        }}
        var edges = evaluateQuery(context, qCreatedBy(makeId(fid), EntityType.EDGE));
        if (size(edges) > 0 && size(evaluateQuery(context, bodies)) == 0)
        {{
            try silent
            {{
                var pl = evOwnerSketchPlane(context, {{ "entity" : edges[0] }});
                r.planeOrigin = [pl.origin[0] / meter, pl.origin[1] / meter, pl.origin[2] / meter];
                r.planeNormal = [pl.normal[0], pl.normal[1], pl.normal[2]];
                r.planeX = [pl.x[0], pl.x[1], pl.x[2]];
            }}
        }}
        result[fid] = r;
    }}
    return result;
}}"""


def expected_sketch_box(sk):
    pts = []
    for e in sk.get("entities", []):
        if e.get("construction") or e["type"] == "point":
            continue
        for k in ("start", "end"):
            if k in e:
                pts.append(sw_to_onshape(e[k]))
        if e["type"] == "circle":
            c, r = e["center"], e["radius"]
            pts += [sw_to_onshape([c[0] + dx, c[1] + dy, c[2] + dz]) for dx, dy, dz in
                    ((r, 0, 0), (-r, 0, 0), (0, r, 0), (0, -r, 0), (0, 0, r), (0, 0, -r))]
    if not pts:
        return None
    return [min(p[i] for p in pts) for i in range(3)], [max(p[i] for p in pts) for i in range(3)]


def inspect(c, data, did, wid, eid):
    """Print where each rebuilt sketch and body is in Onshape, next to where SolidWorks has it."""
    feats = c.get_features(did, wid, eid).get("features", [])
    by_name = {f.get("name"): f.get("featureId") for f in feats}
    res = c.eval_featurescript(did, wid, eid, fs_inspect([f.get("featureId") for f in feats])) or {}
    fmt = lambda v: "(" + ", ".join(f"{x * 1000:8.2f}" for x in v) + ")"  # noqa: E731
    print("Positions in mm, Onshape axes (SolidWorks x, y, z -> x, -z, y)\n")
    for it in data["features"]:
        fid = by_name.get(it["name"])
        if not fid or it["kind"] == "plane":
            continue
        r = res.get(fid) or {}
        print(f"{it['name']} ({it['kind']})")
        if "min" in r:
            print(f"   Onshape    min {fmt(r['min'])}  max {fmt(r['max'])}")
        if it["kind"] == "sketch":
            exp = expected_sketch_box(it)
            if exp:
                print(f"   SolidWorks min {fmt(exp[0])}  max {fmt(exp[1])}")
            if "planeOrigin" in r:
                print(f"   sketch plane origin {fmt(r['planeOrigin'])} normal {r['planeNormal']} x {r['planeX']}")


# ----------------------------------------------------------------------------- backends

class LiveBackend:
    def __init__(self, client, did, wid, eid):
        self.c, self.did, self.wid, self.eid = client, did, wid, eid

    def add(self, feature):
        r = self.c.add_feature(self.did, self.wid, self.eid, feature)
        status = (r.get("featureState") or {}).get("featureStatus", "OK")
        return r["feature"]["featureId"], status

    def fs(self, script):
        return self.c.eval_featurescript(self.did, self.wid, self.eid, script)

    def delete(self, fid):
        self.c.delete_feature(self.did, self.wid, self.eid, fid)


class DryRunBackend:
    """No network: records the features and fakes the lookups Onshape would answer."""

    def __init__(self):
        self.features, self.n = [], 0

    def add(self, feature):
        self.n += 1
        fid = f"F{self.n}"
        self.features.append({"featureId": fid, **feature})
        return fid, "DRY_RUN"

    def delete(self, fid):
        self.features = [f for f in self.features if f["featureId"] != fid]

    def fs(self, script):
        if "evPlane" in script:
            return "PLANE"   # handled by caller in dry-run
        if "qSketchRegion" in script:
            return ["REGIONS"]
        if "evApproximateCentroid" in script:
            n = script.count("* meter, ")
            return {"ids": [f"BODY{i}" for i in range(n + 1)],
                    "matches": [{"index": i, "gap": 0, "ratio": 1} for i in range(n)]}
        if "qContainsPoint" in script:
            return [{"ids": ["EDGE"], "gap": 0} for _ in range(script.count("[vector("))]
        return ["EDGE"]


# ----------------------------------------------------------------------------- rebuild

class _Wrapped:
    """A backend with some methods replaced."""

    def __init__(self, inner, **overrides):
        self._inner, self._over = inner, overrides

    def __getattr__(self, name):
        return self._over.get(name) or getattr(self._inner, name)


BODY_NAME_RE = re.compile(r"^(.*?)(?:\[(\d+)\])?$")


class Rebuilder:
    def __init__(self, backend, dry_run=False):
        self.b, self.dry = backend, dry_run
        self.fids = {}            # SolidWorks feature name -> Onshape feature id
        self.skipped_features = set()
        add = backend.add

        def add_and_remember(feature):
            fid, status = add(feature)
            self.fids[feature.get("name")] = fid
            return fid, status
        self.b = _Wrapped(backend, add=add_and_remember)
        self.sketches = {}        # SW name -> {"featureId", "entities", "frame", "lines"}
        self.plane_fids = []      # Onshape feature ids of planes we created
        self.local_planes = {}    # name -> frame dict (for dry-run lookup)
        self.has_body = False
        self.spline_mode = "controlpoint"
        self.log, self.problems = [], []

    def note(self, msg):
        self.problems.append(msg)
        print(f"  ! {msg}")

    # planes -------------------------------------------------------------
    def find_plane(self, origin, normal, faces=True):
        for name, fr in DEFAULT_PLANES.items():   # known frames: no Onshape call needed
            if coplanar(origin, normal, fr):
                return {"query": fs_default_plane(name), **fr}
        for name, fr in self.local_planes.items():   # planes this rebuild made: known frames too
            if coplanar(origin, normal, fr):
                return {"query": f'qCreatedBy(makeId("{fr["fid"]}"), EntityType.FACE)',
                        **{k: fr[k] for k in ("origin", "normal", "x")}}
        if not faces:
            return None
        if self.dry:
            return {"id": "<face>", "origin": origin, "normal": normal, "x": perpendicular(normal)}
        return self.b.fs(fs_find_plane(origin, normal, self.plane_fids))

    def make_offset_plane(self, name, origin, normal):
        """Offset plane from the parallel default plane; returns its feature id or None."""
        for fr in DEFAULT_PLANES.values():
            if abs(abs(dot(normal, fr["normal"])) - 1) < ANG_TOL:
                offset = dot(origin, fr["normal"])
                base = self.find_plane(fr["origin"], fr["normal"])
                if not isinstance(base, dict):
                    raise OnshapeError(f"unexpected plane lookup result: {str(base)[:300]}")
                feat = {"btType": "BTMFeature-134", "featureType": "cPlane", "name": name, "parameters": [
                    q_plane("entities", base),
                    p_enum("cplaneType", "CPlaneType", "OFFSET"),
                    p_qty("offset", mm(abs(offset))),
                    p_bool("oppositeDirection", offset < 0),
                ]}
                fid, status = self.b.add(feat)
                self.plane_fids.append(fid)
                self.local_planes[name] = {"origin": scale(fr["normal"], offset), "normal": fr["normal"],
                                           "x": fr["x"], "fid": fid}
                self.log.append((name, "plane", status))
                return fid
        return None

    def do_plane(self, it):
        origin, normal = sw_to_onshape(it["origin"]), unit(sw_to_onshape(it["normal"]))
        for fr in DEFAULT_PLANES.values():
            if coplanar(origin, normal, fr):
                return  # SolidWorks' own Front/Top/Right: Onshape already has them
        if not self.make_offset_plane(it["name"], origin, normal):
            self.note(f"Plane '{it['name']}' isn't parallel to Front, Top or Right; stage 1 can't rebuild it")

    # sketches -----------------------------------------------------------
    def do_sketch(self, it):
        pl = it["plane"]
        origin, normal = sw_to_onshape(pl["origin"]), unit(sw_to_onshape(pl["normal"]))
        found = self.find_plane(origin, normal, faces=False)
        if found is None and \
                any(abs(abs(dot(normal, fr["normal"])) - 1) < ANG_TOL for fr in DEFAULT_PLANES.values()):
            # A face parallel to Front/Top/Right. Onshape doesn't always lay a sketch on a face the
            # way its plane reads (Sketch14 on Battery Cover landed ~50 mm off), so use an offset
            # plane at the same place instead: its sketch frame is known exactly, and later
            # sketches at that height reuse it with no lookup.
            if self.make_offset_plane(f"Plane {it['name']}", origin, normal):
                found = self.find_plane(origin, normal, faces=False)
        if found is None:
            found = self.find_plane(origin, normal)
        if not found:
            # The face it sat on doesn't exist here (e.g. an earlier feature was skipped):
            # put the sketch on an offset plane in the same place instead.
            if self.make_offset_plane(f"{it['name']} plane", origin, normal):
                self.note(f"Sketch '{it['name']}': its face wasn't found, so it's on a new offset plane")
                found = self.find_plane(origin, normal, faces=False)
        if found is None and \
                any(abs(abs(dot(normal, fr["normal"])) - 1) < ANG_TOL for fr in DEFAULT_PLANES.values()):
            # A face parallel to Front/Top/Right. Onshape doesn't always lay a sketch on a face the
            # way its plane reads (Sketch14 on Battery Cover landed ~50 mm off), so use an offset
            # plane at the same place instead: its sketch frame is known exactly, and later
            # sketches at that height reuse it with no lookup.
            if self.make_offset_plane(f"Plane {it['name']}", origin, normal):
                found = self.find_plane(origin, normal, faces=False)
        if found is None:
            found = self.find_plane(origin, normal)
        if not found:
            self.note(f"Sketch '{it['name']}': no matching plane or face in Onshape, skipped")
            return
        if not isinstance(found, dict):
            raise OnshapeError(f"unexpected plane lookup result: {str(found)[:300]}")
        frame = Frame(found["origin"], found["normal"], found["x"])
        model_entities = [{**e,
                           **{k: sw_to_onshape(e[k]) for k in ("start", "end", "center", "at") if k in e},
                           **{k: [sw_to_onshape(p) for p in e[k]] for k in ("through", "controlPoints")
                              if e.get(k)}}
                          for e in it["entities"]]
        has_spline = any(e["type"] == "spline" for e in model_entities)
        modes = SPLINE_MODES[SPLINE_MODES.index(self.spline_mode):] if has_spline else (self.spline_mode,)
        fid = status = None
        for mode in modes:
            entities, constraints = sketch_entities({"entities": model_entities}, frame, normal, mode)
            feat = {"btType": "BTMSketch-151", "featureType": "newSketch", "name": it["name"],
                    "parameters": [q_plane("sketchPlane", found)],
                    "entities": entities, "constraints": constraints}
            try:
                fid, status = self.b.add(feat)
            except OnshapeError as e:
                if mode == modes[-1]:
                    raise
                print(f"    Onshape rejected the {mode} spline format ({str(e)[:120]}); trying the next one")
                continue
            if has_spline and status in ("ERROR", "WARNING") and mode != modes[-1]:
                print(f"    the {mode} spline format gave a sketch {status.lower()}; trying the next one")
                self.b.delete(fid)
                continue
            if has_spline and mode != self.spline_mode:
                self.note(f"Splines are rebuilt as {'interpolated splines' if mode == 'interpolated' else 'many short lines'} "
                          f"(Onshape didn't accept the exact format)")
            if has_spline:
                self.spline_mode = mode
            break
        lines = []
        for src, ent in zip([e for e in model_entities if e["type"] == "line"],
                            [e for e in entities if e["entityId"].startswith("line")]):
            lines.append((src["start"], src["end"], ent["entityId"]))
        self.sketches[it["name"]] = {"featureId": fid, "frame": frame, "swNormal": normal, "lines": lines,
                                     "skipped": it.get("skipped", []),
                                     "regionPoints": nested_region_points(model_entities, frame, normal)}
        self.log.append((it["name"], "sketch", status))
        skipped = it.get("skipped", [])
        for kind in sorted(set(skipped)):
            n = skipped.count(kind)
            self.note(f"Sketch '{it['name']}': {n} {kind} item{'s' if n > 1 else ''} not supported yet")

    def regions(self, param_id, sk):
        """The sketch's closed regions, resolved by Onshape inside the feature (no extra call)."""
        if sk.get("regionPoints"):   # nested loops: pick the regions SolidWorks would
            all_regions = f'qSketchRegion(makeId("{sk["featureId"]}"), false)'
            picks = ", ".join(f"qContainsPoint({all_regions}, {fs_vec(p)} * meter)" for p in sk["regionPoints"])
            return q_fs(param_id, f"qUnion([{picks}])")
        return q_fs(param_id, f'qSketchRegion(makeId("{sk["featureId"]}"), true)')

    def operation(self, it):
        if it["operation"] == "REMOVE":
            return "REMOVE"
        if not self.has_body or not it.get("merge", True):
            self.has_body = True
            return "NEW"
        return "ADD"

    # extrude ------------------------------------------------------------
    def do_extrude(self, it):
        if it.get("swType") in ("Extrusion", "Boss"):   # files from the 5092963 reader misread these
            it["operation"] = "ADD"
        sk = self.sketches.get(it.get("sketch"))
        if not sk:
            self.note(f"Extrude '{it['name']}': its sketch wasn't rebuilt, skipped")
            return
        d1 = it["dir1"]
        supported = {"BLIND", "THROUGH_ALL", "UP_TO_NEXT", "MID_PLANE", "THROUGH_ALL_BOTH"}
        if d1["end"] not in supported or (it.get("bothDirections") and it["dir2"]["end"] not in supported):
            self.note(f"Extrude '{it['name']}': end condition {d1['end']} needs a face/vertex reference "
                      f"(stage 2), skipped")
            return
        # SolidWorks: bosses go along the sketch normal, cuts go against it; Reverse flips either.
        direction = scale(sk["swNormal"], -1 if it["operation"] == "REMOVE" else 1)
        if it.get("reverse"):
            direction = scale(direction, -1)
        opposite = dot(direction, sk["frame"].normal) < 0

        params = [
            p_enum("bodyType", "ExtendedToolBodyType", "SOLID"),
            p_enum("operationType", "NewBodyOperationType", self.operation(it)),
            self.regions("entities", sk),
            p_bool("oppositeDirection", opposite),
        ]
        end = d1["end"]
        if end == "MID_PLANE":
            params += [p_enum("endBound", "BoundingType", "BLIND"), p_qty("depth", mm(d1["depth"])),
                       p_bool("symmetric", True)]
        elif end in ("THROUGH_ALL", "THROUGH_ALL_BOTH"):
            params.append(p_enum("endBound", "BoundingType", "THROUGH_ALL"))
        else:
            params += [p_enum("endBound", "BoundingType", end), p_qty("depth", mm(d1["depth"]))]
        if end == "THROUGH_ALL_BOTH":
            params += [p_bool("hasSecondDirection", True),
                       p_enum("secondDirectionBound", "SecondDirectionBoundingType", "THROUGH_ALL")]
        elif it.get("bothDirections") and end != "MID_PLANE":
            d2 = it["dir2"]
            params += [p_bool("hasSecondDirection", True),
                       p_enum("secondDirectionBound", "SecondDirectionBoundingType",
                              "THROUGH_ALL" if d2["end"].startswith("THROUGH_ALL") else d2["end"])]
            if d2["end"] not in ("THROUGH_ALL", "THROUGH_ALL_BOTH"):
                params.append(p_qty("secondDirectionDepth", mm(d2["depth"])))
        if "draftAngle" in d1:
            params += [p_bool("hasDraft", True), p_qty("draftAngle", deg(d1["draftAngle"])),
                       p_bool("draftPullDirection", d1.get("draftOutward", False))]
        if it.get("flipSideToCut"):
            self.note(f"Extrude '{it['name']}': 'flip side to cut' isn't supported, cut uses the inside")

        fid, status = self.b.add({"btType": "BTMFeature-134", "featureType": "extrude",
                                  "name": it["name"], "parameters": params})
        self.log.append((it["name"], "extrude", status))
        if status == "ERROR" and sk.get("skipped"):
            self.note(f"Extrude '{it['name']}': sketch '{it['sketch']}' may have no closed profile here "
                      f"(its skipped {', '.join(sorted(set(sk['skipped'])))} probably formed it)")

    # revolve ------------------------------------------------------------
    def do_revolve(self, it):
        sk = self.sketches.get(it.get("sketch"))
        if not sk:
            self.note(f"Revolve '{it['name']}': its sketch wasn't rebuilt, skipped")
            return
        axis = it.get("axis")
        if not axis:
            self.note(f"Revolve '{it['name']}': axis isn't a sketch line, skipped")
            return
        a, b = sw_to_onshape(axis["start"]), sw_to_onshape(axis["end"])
        axis_fid = axis_eid = None
        for other in self.sketches.values():          # axis may live in this or another sketch
            for s, e, eid in other["lines"]:
                if (norm(sub(s, a)) < 1e-8 and norm(sub(e, b)) < 1e-8) or \
                   (norm(sub(s, b)) < 1e-8 and norm(sub(e, a)) < 1e-8):
                    axis_fid, axis_eid = other["featureId"], eid
                    break
            if axis_fid:
                break
        if not axis_fid:
            self.note(f"Revolve '{it['name']}': couldn't find its axis line in the rebuilt sketches, skipped")
            return

        rtype, a1, a2 = it["type"], it["angle1"], it["angle2"]
        params = [
            p_enum("bodyType", "ExtendedToolBodyType", "SOLID"),
            p_enum("operationType", "NewBodyOperationType", self.operation(it)),
            self.regions("entities", sk),
            q_fs("axis", f'sketchEntityQuery(makeId("{axis_fid}"), EntityType.EDGE, "{axis_eid}")'),
            p_bool("oppositeDirection", bool(it.get("reverse"))),
        ]
        if rtype == "ONE_DIRECTION" and abs(a1 - 2 * math.pi) < 1e-9:
            params.append(p_enum("revolveType", "RevolveType", "FULL"))
        elif rtype == "ONE_DIRECTION":
            params += [p_enum("revolveType", "RevolveType", "ONE_DIRECTION"), p_qty("angle", deg(a1))]
            self.note(f"Revolve '{it['name']}': partial revolve; check it turns the same way as in SolidWorks")
        elif rtype == "MID_PLANE":
            params += [p_enum("revolveType", "RevolveType", "SYMMETRIC"), p_qty("angle", deg(a1))]
        elif rtype == "TWO_DIRECTIONS":
            params += [p_enum("revolveType", "RevolveType", "TWO_DIRECTIONS"), p_qty("angle", deg(a1)),
                       p_qty("angleBack", deg(a2))]
            self.note(f"Revolve '{it['name']}': two-direction revolve; check it turns the same way as in SolidWorks")
        else:
            self.note(f"Revolve '{it['name']}': revolve type {rtype} not supported, skipped")
            return
        fid, status = self.b.add({"btType": "BTMFeature-134", "featureType": "revolve",
                                  "name": it["name"], "parameters": params})
        self.log.append((it["name"], "revolve", status))

    # fillets and chamfers -----------------------------------------------
    def match_edges(self, it):
        point_sets = [[sw_to_onshape(p) for p in pts] for pts in it.get("edges", [])]
        if not point_sets:
            self.note(f"{it['kind'].title()} '{it['name']}': no edges were read from SolidWorks, skipped")
            return None
        found = self.b.fs(fs_find_edges(point_sets)) or []
        ids, missing, gaps = [], 0, []
        for match in found:
            if not isinstance(match, dict):
                match = {"ids": match if isinstance(match, list) else [match], "gap": 0}
            got = [m for m in (match.get("ids") or []) if m]
            gap = float(match.get("gap") or 0)
            if got:
                ids += got
                if gap > 0:
                    gaps.append(gap)
            else:
                missing += 1
                gaps.append(gap)
        ids = list(dict.fromkeys(ids))
        if gaps:
            print(f"    edge match: closest misses {', '.join(f'{g * 1000:.4f} mm' for g in gaps)}")
        if missing:
            self.note(f"{it['kind'].title()} '{it['name']}': {missing} of {len(point_sets)} edges not found in Onshape "
                      f"(nearest edge was {max(gaps) * 1000:.3f} mm away)")
        if not ids:
            self.note(f"{it['kind'].title()} '{it['name']}': none of its edges were found, skipped")
            return None
        return ids

    def do_fillet(self, it):
        if it.get("filletType") != "CONSTANT":
            self.note(f"Fillet '{it['name']}': {it.get('filletType')} fillets aren't supported yet, skipped")
            return
        ids = self.match_edges(it)
        if not ids:
            return
        params = [q_ids("entities", ids), p_qty("radius", mm(it["radius"])),
                  p_bool("tangentPropagation", it.get("tangentPropagation", True))]
        fid, status = self.b.add({"btType": "BTMFeature-134", "featureType": "fillet",
                                  "name": it["name"], "parameters": params})
        self.log.append((it["name"], "fillet", status))

    def do_chamfer(self, it):
        kind = it.get("chamferType")
        ids = self.match_edges(it) if kind in ("EQUAL_DISTANCE", "DISTANCE_DISTANCE", "ANGLE_DISTANCE") else None
        if kind not in ("EQUAL_DISTANCE", "DISTANCE_DISTANCE", "ANGLE_DISTANCE"):
            self.note(f"Chamfer '{it['name']}': {kind} chamfers aren't supported yet, skipped")
            return
        if not ids:
            return
        d1, d2 = it.get("distance1", 0.0), it.get("distance2", 0.0)
        params = [q_ids("entities", ids), p_bool("tangentPropagation", True)]
        if kind == "EQUAL_DISTANCE" or (kind == "DISTANCE_DISTANCE" and abs(d1 - d2) < 1e-12):
            params += [p_enum("chamferType", "ChamferType", "EQUAL_OFFSETS"), p_qty("width", mm(d1))]
        elif kind == "DISTANCE_DISTANCE":
            params += [p_enum("chamferType", "ChamferType", "TWO_OFFSETS"), p_qty("width1", mm(d1)),
                       p_qty("width2", mm(d2)), p_bool("oppositeDirection", it.get("flip", False))]
            self.note(f"Chamfer '{it['name']}': unequal distances; check they're on the right faces")
        else:
            params += [p_enum("chamferType", "ChamferType", "OFFSET_ANGLE"), p_qty("width", mm(d1)),
                       p_qty("angle", deg(it.get("angle", math.pi / 4))),
                       p_bool("oppositeDirection", it.get("flip", False))]
            self.note(f"Chamfer '{it['name']}': distance-angle; check the distance is on the right face")
        fid, status = self.b.add({"btType": "BTMFeature-134", "featureType": "chamfer",
                                  "name": it["name"], "parameters": params})
        self.log.append((it["name"], "chamfer", status))

    # body delete/keep ---------------------------------------------------
    def do_delete_bodies(self, it):
        """SolidWorks names a body after the feature that made it ("Boss-Extrude14[2]"), so the
        bodies are found in Onshape by that feature; centroid and volume are the fallback."""
        what = "Body-Keep" if it.get("keep") else "Body-Delete"
        bodies = it.get("bodies", [])
        if not bodies:
            self.note(f"{what} '{it['name']}': no bodies were read from SolidWorks, skipped")
            return
        by_feature, unnamed, never_built = [], [], []
        for b in bodies:
            feat = BODY_NAME_RE.match(b.get("name") or "").group(1)
            if feat in self.skipped_features and not it.get("keep"):
                never_built.append(b.get("name"))   # nothing to delete: it was never rebuilt
            elif feat in self.fids:
                if self.fids[feat] not in by_feature:
                    by_feature.append(self.fids[feat])
            else:
                unnamed.append(b)
        queries = [f'qCreatedBy(makeId("{fid}"), EntityType.BODY)' for fid in by_feature]
        if unnamed:
            found = self.match_bodies_by_shape(unnamed, what, it["name"])
            if found is None:
                if it.get("keep"):
                    self.note(f"{what} '{it['name']}': not every kept body was found, so nothing was deleted")
                    return
            else:
                queries += [f'qTransient("{i}")' for i in found]
        if not queries:
            if never_built and not unnamed:
                print(f"    nothing to delete: {', '.join(never_built)} wasn't rebuilt")
            else:
                self.note(f"{what} '{it['name']}': none of its bodies were found in Onshape, skipped")
            return
        named = f"qUnion([{', '.join(queries)}])"
        expr = f"qSubtraction(qAllModifiableSolidBodies(), {named})" if it.get("keep") else named
        fid, status = self.b.add({"btType": "BTMFeature-134", "featureType": "deleteBodies",
                                  "name": it["name"], "parameters": [q_fs("entities", expr)]})
        self.log.append((it["name"], "body delete", status))

    def match_bodies_by_shape(self, bodies, what, name):
        """Transient ids of the Onshape bodies matching these by centroid (within 1 mm) and volume,
        or None if any is missing."""
        targets = [{"centroid": sw_to_onshape(b["centroid"]), "volume": b.get("volume")}
                   for b in bodies if b.get("centroid")]
        res = self.b.fs(fs_match_bodies(targets)) or {}
        ids = [i[0] if isinstance(i, list) else i for i in (res.get("ids") or [])]
        found, missing = [], []
        for b, m in zip(bodies, res.get("matches") or []):
            idx = int(m.get("index", -1)) if isinstance(m, dict) else -1
            gap = float(m.get("gap") or 0) if isinstance(m, dict) else 0
            if 0 <= idx < len(ids) and gap <= 1e-3:
                found.append(ids[idx])
            else:
                missing.append(f"{b.get('name') or 'a body'}" + (f" (nearest {gap * 1000:.1f} mm away)" if idx >= 0 else ""))
        if missing:
            self.note(f"{what} '{name}': not found in Onshape: {', '.join(missing)}")
        return found if not missing else None

    # driver -------------------------------------------------------------
    def run(self, data):
        handlers = {"plane": self.do_plane, "sketch": self.do_sketch,
                    "extrude": self.do_extrude, "revolve": self.do_revolve,
                    "fillet": self.do_fillet, "chamfer": self.do_chamfer,
                    "deleteBodies": self.do_delete_bodies}
        for it in data["features"]:
            kind = it["kind"]
            if kind == "unsupported":
                self.skipped_features.add(it["name"])
                self.note(f"'{it['name']}' ({it['swType']}) isn't supported yet, skipped")
                continue
            print(f"- {kind}: {it['name']}")
            try:
                handlers[kind](it)
            except OnshapeError as e:
                self.note(f"{kind} '{it['name']}' failed: {e}")
        for name, kind, status in self.log:
            if status not in ("OK", "INFO", "DRY_RUN"):
                self.note(f"Onshape reports {status} on {kind} '{name}'")


def perpendicular(n):
    a = [1, 0, 0] if abs(n[0]) < 0.9 else [0, 1, 0]
    return unit(cross(cross(n, a), n))


def compare_mass(sw: dict, onshape: dict) -> list[str]:
    lines = []
    body = (onshape.get("bodies") or {}).get("-all-") or {}
    pairs = [("Volume", sw.get("volume"), (body.get("volume") or [None])[0], 1e9, "mm³"),
             ("Surface area", sw.get("surfaceArea"), (body.get("periphery") or [None])[0], 1e6, "mm²")]
    for label, a, b, k, unit_name in pairs:
        if a is None or b is None:
            lines.append(f"{label}: couldn't compare")
            continue
        diff = abs(a - b) / a * 100 if a else 0.0
        verdict = "match" if diff < 0.01 else "MISMATCH"
        lines.append(f"{label}: SolidWorks {a * k:,.3f} {unit_name}, Onshape {b * k:,.3f} {unit_name} "
                     f"({diff:.4f}% diff, {verdict})")
    return lines


# ----------------------------------------------------------------------------- main

def pick_json():
    try:
        import tkinter as tk
        from tkinter import filedialog
    except ImportError:
        print("Error: no file dialog available; pass the .features.json path.", file=sys.stderr)
        return None
    root = tk.Tk()
    root.withdraw()
    root.attributes("-topmost", True)
    chosen = filedialog.askopenfilename(title="Choose the .features.json written by sw_extract.py",
                                        filetypes=[("Feature tree JSON", "*.features.json"), ("JSON", "*.json")])
    root.destroy()
    return Path(chosen) if chosen else None


def main(argv=None) -> int:
    p = argparse.ArgumentParser(description="Rebuild a SolidWorks feature tree (from sw_extract.py) in Onshape.")
    p.add_argument("json", type=Path, nargs="?", help="Feature JSON written by sw_extract.py")
    p.add_argument("--document-url", help="Onshape document or Part Studio URL to build into "
                                          "(default: the document from the last run, else a new one)")
    p.add_argument("--new-document", metavar="NAME", help="Always create a new document, with this name")
    p.add_argument("--dry-run", action="store_true", help="Don't call Onshape; write the feature JSON instead")
    p.add_argument("--dump-features", metavar="URL", help="Print the features of an Onshape Part Studio and exit")
    p.add_argument("--inspect", action="store_true",
                   help="Don't rebuild: compare where the last rebuild put each sketch and body (2 API calls)")
    args = p.parse_args(argv)

    try:
        if args.dump_features:
            m = DOC_URL_RE.search(args.dump_features)
            if not m or not m.group(3):
                p.error("--dump-features needs a Part Studio URL (with /e/<id>)")
            c = client_from_env()
            print(json.dumps(c.get_features(*m.groups()), indent=2))
            return 0
        if not args.json:
            args.json = pick_json()
            if args.json is None:
                print("No file selected.")
                return 2
        if not args.json.is_file():
            print(f"Error: file not found: {args.json.resolve()}\n"
                  "sw_extract.py saves the .features.json next to the .SLDPRT file; "
                  "its 'Wrote ...' line shows the full path.", file=sys.stderr)
            return 2

        data = json.loads(args.json.read_text())
        if data.get("format") != "sw-feature-tree":
            print("Error: that isn't a file from sw_extract.py.", file=sys.stderr)
            return 2

        if args.inspect:
            state_path = args.json.with_name(args.json.name.replace(".features.json", "") + ".onshape.json")
            if not state_path.is_file():
                print("Error: no earlier rebuild of this part to inspect.", file=sys.stderr)
                return 2
            prev = json.loads(state_path.read_text())
            c = client_from_env()
            inspect(c, data, prev["did"], prev["wid"], prev["eid"])
            print(f"\n{c.calls} Onshape API calls.")
            return 0

        if args.dry_run:
            backend = DryRunBackend()
            rb = Rebuilder(backend, dry_run=True)
            rb.run(data)
            out = args.json.with_name(args.json.name.replace(".features.json", "") + ".onshape-features.json")
            out.write_text(json.dumps(backend.features, indent=2))
            print(f"\nDry run: wrote {len(backend.features)} Onshape features to {out}")
            return 0

        c = client_from_env()
        state_path = args.json.with_name(args.json.name.replace(".features.json", "") + ".onshape.json")
        name = Path(data.get("source", "Part")).stem
        replace_eid = None   # the previous rebuild's Part Studio, deleted once the new one is built
        did = None
        if args.document_url:
            m = DOC_URL_RE.search(args.document_url)
            if not m:
                print("Error: couldn't find /documents/<id>/w/<id> in that URL.", file=sys.stderr)
                return 2
            did, wid, eid = m.groups()
            eid = eid or c.first_part_studio(did, wid)
        elif not args.new_document and state_path.is_file():
            # Rebuild into the same document as last time: a fresh Part Studio replaces the old one.
            try:
                prev = json.loads(state_path.read_text())
                print(f"Rebuilding in the same Onshape document as last time ({prev['url']})...")
                eid = c.create_part_studio(prev["did"], prev["wid"], name)
                did, wid, replace_eid = prev["did"], prev["wid"], prev["eid"]
            except (OnshapeError, KeyError, ValueError) as e:
                print(f"  couldn't use it ({str(e)[:200]}); creating a new document instead")
        if did is None and not args.document_url:
            name = args.new_document or name
            print(f"Creating document '{name}'...")
            did, wid = c.create_document(name)
            eid = c.first_part_studio(did, wid)

        rb = Rebuilder(LiveBackend(c, did, wid, eid))
        rb.run(data)
        if replace_eid and replace_eid != eid:
            try:
                c.delete_element(did, wid, replace_eid)
            except OnshapeError as e:
                rb.note(f"Couldn't delete the previous Part Studio: {str(e)[:200]}")
        if not args.document_url:
            state_path.write_text(json.dumps({"did": did, "wid": wid, "eid": eid,
                                              "url": c.document_url(did, wid, eid)}, indent=2))

        report = [f"Rebuild of {data.get('source')}", f"Onshape: {c.document_url(did, wid, eid)}", ""]
        try:
            report += compare_mass(data.get("massProperties") or {}, c.mass_properties(did, wid, eid))
        except OnshapeError as e:
            report.append(f"Couldn't read Onshape mass properties: {e}")
        report += ["", f"{len(rb.log)} features built, using {c.calls} Onshape API calls."]
        if rb.problems:
            report += ["Needs attention:"] + [f"  - {x}" for x in rb.problems]
        report_path = args.json.with_name(args.json.name.replace(".features.json", "") + ".rebuild-report.txt")
        report_path.write_text("\n".join(report) + "\n")
        print("\n" + "\n".join(report))
        print(f"\nReport saved to {report_path}")
        return 0 if not rb.problems else 1
    except OnshapeError as e:
        print(f"Error: {e}", file=sys.stderr)
        return 1


if __name__ == "__main__":
    from output_capture import capture_output_to_clipboard
    capture_output_to_clipboard()
    sys.exit(main())
