#!/usr/bin/env python3
"""
sw_extract.py - Read a SolidWorks part's feature tree and save it as JSON.

Runs on Windows with SolidWorks installed. It drives SolidWorks through its
COM API (pip install pywin32), walks the FeatureManager tree in order, and
writes every sketch and supported feature to a JSON file that
onshape_rebuild.py turns into native Onshape features.

All coordinates are written in the part's model space, in meters, so the
rebuilder never needs to know SolidWorks' sketch coordinate conventions.

Stage 1 reads: reference planes, sketches (lines, arcs, circles, points,
construction geometry), boss/cut extrudes and boss/cut revolves. Anything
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

# Feature types handled in stage 1, by IFeature.GetTypeName2()
EXTRUDE_TYPES = {"Extrusion": "ADD", "Boss": "ADD", "Cut": "REMOVE", "ICE": "ADD"}
REVOLVE_TYPES_BY_NAME = {"Revolution": "ADD", "RevCut": "REMOVE"}

# Tree items that carry no geometry and are skipped silently
SILENT_TYPES = {
    "OriginProfileFeature", "MaterialFolder", "DetailCabinet", "SensorFolder", "HistoryFolder",
    "SelectionSetFolder", "CommentsFolder", "FavoriteFolder", "EqnFolder", "SolidBodyFolder",
    "SurfaceBodyFolder", "DocsFolder", "InkMarkupFolder", "EnvFolder", "LiveSection",
    "MateReferenceGroupFolder", "BlockFolder", "MarkupCommentFolder", "CutListFolder",
    "RefAxisFolder", "AnnotationViews", "BurstGroup",
}


# --------------------------------------------------------------------------- COM helpers

def connect_solidworks():
    try:
        import pythoncom  # noqa: F401
        import win32com.client
    except ImportError:
        sys.exit("Error: this script needs pywin32. Run: pip install pywin32")
    try:
        app = win32com.client.Dispatch("SldWorks.Application")
    except Exception as e:  # pragma: no cover - Windows only
        sys.exit(f"Error: couldn't start or connect to SolidWorks ({e}).")
    app.Visible = True
    return app


def _byref_int():
    import pythoncom
    import win32com.client
    return win32com.client.VARIANT(pythoncom.VT_BYREF | pythoncom.VT_I4, 0)


def _doubles(values):
    import pythoncom
    import win32com.client
    return win32com.client.VARIANT(pythoncom.VT_ARRAY | pythoncom.VT_R8, [float(v) for v in values])


def open_part(app, path: Path):
    model = app.GetOpenDocumentByName(str(path))
    if model is None:
        errors, warnings = _byref_int(), _byref_int()
        model = app.OpenDoc6(str(path), SW_DOC_PART, SW_OPEN_SILENT, "", errors, warnings)
        if model is None:
            sys.exit(f"Error: SolidWorks couldn't open {path} (error code {errors.value}).")
    return model


class Xform:
    """Applies a SolidWorks MathTransform with SolidWorks' own math, so conventions can't drift."""

    def __init__(self, app, transform):
        self.mu = app.GetMathUtility()
        self.t = transform

    def point(self, xyz):
        p = self.mu.CreatePoint(_doubles(xyz)).MultiplyTransform(self.t)
        return [float(v) for v in p.ArrayData[:3]]

    def vector(self, xyz):
        v = self.mu.CreateVector(_doubles(xyz)).MultiplyTransform(self.t)
        d = [float(c) for c in v.ArrayData[:3]]
        n = math.sqrt(sum(c * c for c in d)) or 1.0
        return [c / n for c in d]


def _xyz(sketch_point):
    return [sketch_point.X, sketch_point.Y, sketch_point.Z]


# --------------------------------------------------------------------------- readers

def read_sketch(app, feat, report):
    sketch = feat.GetSpecificFeature2()
    to_model = Xform(app, sketch.ModelToSketchTransform.Inverse())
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
    for seg in sketch.GetSketchSegments() or ():
        kind = seg.GetType()
        construction = bool(seg.ConstructionGeometry)
        try:
            if kind == SEG_LINE:
                out["entities"].append({
                    "type": "line", "construction": construction,
                    "start": to_model.point(_xyz(seg.GetStartPoint2())),
                    "end": to_model.point(_xyz(seg.GetEndPoint2())),
                })
            elif kind == SEG_ARC:
                center = to_model.point(_xyz(seg.GetCenterPoint2()))
                radius = float(seg.GetRadius())
                if seg.IsCircle():
                    out["entities"].append({"type": "circle", "construction": construction,
                                            "center": center, "radius": radius})
                else:
                    out["entities"].append({
                        "type": "arc", "construction": construction, "center": center, "radius": radius,
                        "start": to_model.point(_xyz(seg.GetStartPoint2())),
                        "end": to_model.point(_xyz(seg.GetEndPoint2())),
                        # +1 = counterclockwise about the sketch normal, -1 = clockwise
                        "ccw": seg.GetRotationDir() == 1,
                    })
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
    for pt in sketch.GetSketchPoints2() or ():
        at = to_model.point(_xyz(pt))
        if not any(math.dist(at, u) < 1e-9 for u in used):
            out["entities"].append({"type": "point", "at": at})
            used.append(at)
    if out["skipped"]:
        report.append(f"Sketch '{feat.Name}': skipped {', '.join(sorted(set(out['skipped'])))}")
    return out


def profile_sketch_name(feat):
    sub = feat.GetFirstSubFeature()
    while sub is not None:
        if sub.GetTypeName2() in ("ProfileFeature", "3DProfileFeature"):
            return sub.Name
        sub = sub.GetNextSubFeature()
    return None


def read_extrude(feat, operation, report):
    d = feat.GetDefinition()
    out = {
        "kind": "extrude",
        "name": feat.Name,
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
        if d.IsThinFeature():
            report.append(f"'{feat.Name}': thin-feature extrude, rebuilt as a solid extrude")
    except Exception:
        pass
    return out


def _extrude_dir(d, forward):
    code = int(d.GetEndCondition(forward))
    out = {"end": END_CONDITIONS.get(code, f"UNKNOWN_{code}"), "endCode": code,
           "depth": float(d.GetDepth(forward))}
    if d.GetDraftWhileExtruding(forward):
        out["draftAngle"] = float(d.GetDraftAngle(forward))
        out["draftOutward"] = bool(d.GetDraftOutward(forward))
    return out


def read_revolve(app, model, feat, operation, report):
    d = feat.GetDefinition()
    out = {
        "kind": "revolve",
        "name": feat.Name,
        "operation": operation,
        "sketch": profile_sketch_name(feat),
        "type": REVOLVE_TYPES.get(int(d.Type), f"UNKNOWN_{int(d.Type)}"),
        "angle1": float(d.GetRevolutionAngle(True)),
        "angle2": float(d.GetRevolutionAngle(False)),
        "reverse": bool(d.ReverseDirection),
        "merge": bool(getattr(d, "Merge", True)),
        "axis": None,
    }
    d.AccessSelections(model, None)
    try:
        axis = d.Axis
        try:  # sketch line or centerline
            sk = axis.GetSketch()
            to_model = Xform(app, sk.ModelToSketchTransform.Inverse())
            out["axis"] = {"type": "sketchLine",
                           "start": to_model.point(_xyz(axis.GetStartPoint2())),
                           "end": to_model.point(_xyz(axis.GetEndPoint2()))}
        except Exception:
            report.append(f"'{feat.Name}': revolve axis isn't a sketch line, which stage 1 can't rebuild")
    finally:
        d.ReleaseSelectionAccess()
    return out


def read_ref_plane(app, feat):
    plane = feat.GetSpecificFeature2()
    xf = Xform(app, plane.Transform)
    return {"kind": "plane", "name": feat.Name,
            "origin": xf.point([0, 0, 0]), "normal": xf.vector([0, 0, 1]), "xDir": xf.vector([1, 0, 0])}


def mass_properties(model):
    try:
        mp = model.Extension.CreateMassProperty()
        return {"volume": float(mp.Volume), "surfaceArea": float(mp.SurfaceArea),
                "centerOfMass": [float(c) for c in mp.CenterOfMass]}
    except Exception as e:
        return {"error": str(e)}


def walk_tree(app, model):
    items, report = [], []
    seen_sketches = set()
    feat = model.FirstFeature()
    while feat is not None:
        ftype, name = feat.GetTypeName2(), feat.Name
        try:
            if feat.IsSuppressed():
                report.append(f"'{name}': suppressed, skipped")
            elif ftype in SILENT_TYPES:
                pass
            elif ftype == "RefPlane":
                items.append(read_ref_plane(app, feat))
            elif ftype in ("ProfileFeature",):
                if name not in seen_sketches:
                    items.append(read_sketch(app, feat, report))
                    seen_sketches.add(name)
            elif ftype in EXTRUDE_TYPES or ftype in REVOLVE_TYPES_BY_NAME:
                # The profile sketch is a sub-feature; emit it just before the feature.
                sub = feat.GetFirstSubFeature()
                while sub is not None:
                    if sub.GetTypeName2() == "ProfileFeature" and sub.Name not in seen_sketches:
                        items.append(read_sketch(app, sub, report))
                        seen_sketches.add(sub.Name)
                    sub = sub.GetNextSubFeature()
                if ftype in EXTRUDE_TYPES:
                    items.append(read_extrude(feat, EXTRUDE_TYPES[ftype], report))
                else:
                    items.append(read_revolve(app, model, feat, REVOLVE_TYPES_BY_NAME[ftype], report))
            else:
                items.append({"kind": "unsupported", "name": name, "swType": ftype})
        except Exception as e:
            items.append({"kind": "unsupported", "name": name, "swType": ftype, "error": str(e)})
            report.append(f"'{name}' ({ftype}): couldn't read: {e}")
            if "--debug" in sys.argv:
                traceback.print_exc()
        feat = feat.GetNextFeature()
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
    p.add_argument("--debug", action="store_true", help="Print full errors")
    args = p.parse_args(argv)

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
    print(f"Reading feature tree of {path.name}...")
    items, report = walk_tree(app, model)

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
    code = main()
    if len(sys.argv) == 1 and sys.stdin and sys.stdin.isatty():
        input("\nPress Enter to close...")
    sys.exit(code)
