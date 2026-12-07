"""Run sw_extract.walk_tree against fake SolidWorks objects that behave like
pywin32 late binding: methods with no arguments are plain attributes (calling
them with () would fail, as on a real machine)."""
import math
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

import sw_extract as sx  # noqa: E402


class Arr:
    def __init__(self, data):
        self.ArrayData = tuple(data)


class Transform:
    """Translation only, enough to check that coordinates go through it."""
    def __init__(self, offset):
        self.offset = offset

    @property
    def Inverse(self):  # zero-arg method -> attribute, like pywin32
        return Transform([-c for c in self.offset])


class MathUtility:
    def CreatePoint(self, xyz):
        return _Pt(xyz)

    def CreateVector(self, xyz):
        return _Vec(xyz)


class _Pt:
    def __init__(self, xyz):
        self.xyz = list(xyz)

    def MultiplyTransform(self, t):
        return Arr([a + b for a, b in zip(self.xyz, t.offset)])


class _Vec(_Pt):
    def MultiplyTransform(self, t):
        return Arr(self.xyz)


class P:
    def __init__(self, x, y, z=0.0):
        self.X, self.Y, self.Z = x, y, z


class Line:
    GetType = 0
    ConstructionGeometry = False

    def __init__(self, a, b):
        self.GetStartPoint2, self.GetEndPoint2 = P(*a), P(*b)


class Circle:
    GetType = 1
    ConstructionGeometry = False
    IsCircle = True

    def __init__(self, c, r):
        self.GetCenterPoint2, self.GetRadius = P(*c), r


class Sketch:
    def __init__(self, segs, offset):
        self.GetSketchSegments = tuple(segs)
        self.GetSketchPoints2 = ()
        self.ModelToSketchTransform = Transform([-c for c in offset])


class ExtrudeData:
    ReverseDirection = False
    Merge = True
    FlipSideToCut = False
    BothDirections = False
    IsThinFeature = False
    IsBossFeature = True

    def GetEndCondition(self, fwd): return 0
    def GetDepth(self, fwd): return 0.01
    def GetDraftWhileExtruding(self, fwd): return False


class Feature:
    def __init__(self, name, ftype, specific=None, definition=None, subs=()):
        self.Name, self.GetTypeName2 = name, ftype
        self.GetSpecificFeature2, self.GetDefinition = specific, definition
        self.IsSuppressed = False
        self.GetNextFeature = None
        self.GetNextSubFeature = None
        self.GetFirstSubFeature = subs[0] if subs else None
        for a, b in zip(subs, subs[1:]):
            a.GetNextSubFeature = b


class Model:
    def __init__(self, feats):
        for a, b in zip(feats, feats[1:]):
            a.GetNextFeature = b
        self.FirstFeature = feats[0]


class App:
    GetMathUtility = MathUtility()


def test_walk_tree_with_pywin32_style_objects():
    sketch = Feature("Sketch1", "ProfileFeature",
                     specific=Sketch([Line((0, 0), (0.1, 0)), Circle((0.05, 0.03), 0.01)], offset=[0, 0, 0.02]))
    boss = Feature("Boss-Extrude1", "Extrusion", definition=ExtrudeData(), subs=[sketch])
    model = Model([Feature("Origin", "OriginProfileFeature"), boss, Feature("Shell1", "Shell")])

    items, report = sx.walk_tree(App(), model)
    kinds = [(i["kind"], i["name"]) for i in items]
    assert kinds == [("sketch", "Sketch1"), ("extrude", "Boss-Extrude1"), ("unsupported", "Shell1")]
    sk = items[0]
    assert sk["entities"][0] == {"type": "line", "construction": False, "start": [0, 0, 0.02], "end": [0.1, 0, 0.02]}
    assert sk["entities"][1]["type"] == "circle" and math.isclose(sk["entities"][1]["radius"], 0.01)
    assert items[1]["sketch"] == "Sketch1" and items[1]["dir1"] == {"end": "BLIND", "endCode": 0, "depth": 0.01}
    assert report == []


def test_cut_detected_from_definition_not_type_name():
    class CutData(ExtrudeData):
        IsBossFeature = False
    sketch = Feature("Sketch2", "ProfileFeature", specific=Sketch([Line((0, 0), (0.1, 0))], offset=[0, 0, 0]))
    cut = Feature("Cut-Extrude2", "ICE", definition=CutData(), subs=[sketch])
    items, _ = sx.walk_tree(App(), Model([cut]))
    assert items[1]["operation"] == "REMOVE" and items[1]["swType"] == "ICE"


def test_base_extrude_stays_a_boss_even_if_isbossfeature_is_false():
    class BaseData(ExtrudeData):
        IsBossFeature = False
    sketch = Feature("Sketch2", "ProfileFeature", specific=Sketch([Line((0, 0), (0.1, 0))], offset=[0, 0, 0]))
    boss = Feature("Boss-Extrude1", "Extrusion", definition=BaseData(), subs=[sketch])
    items, _ = sx.walk_tree(App(), Model([boss]))
    assert items[1]["operation"] == "ADD"


def test_xform_uses_local_math_when_it_matches_solidworks():
    class RotTransform:
        # 90 deg about Z, row-vector convention (row i = image of axis i), plus translation
        ArrayData = (0, 1, 0, -1, 0, 0, 0, 0, 1, 0.5, 0.25, 0.0, 1.0, 0, 0, 0)

    class MU:
        calls = 0

        def CreatePoint(self, xyz):
            return Pt(xyz)

    class Pt:
        def __init__(self, xyz):
            self.xyz = list(xyz)

        def MultiplyTransform(self, t):
            MU.calls += 1
            x, y, z = self.xyz
            return Arr([-y + 0.5, x + 0.25, z])

    class A:
        GetMathUtility = MU()

    xf = sx.Xform(A(), RotTransform())
    assert xf.mode == "row"
    before = MU.calls
    assert xf.point([1.0, 2.0, 3.0]) == [-1.5, 1.25, 3.0]
    assert xf.vector([1.0, 0.0, 0.0]) == [0.0, 1.0, 0.0]
    assert MU.calls == before  # no SolidWorks round trips after calibration


class Params:
    UMinValue, UMaxValue = 0.0, 1.0


class Curve:
    def __init__(self, a, b):
        self.a, self.b = a, b

    def Evaluate2(self, t, n):
        return tuple(x + (y - x) * t for x, y in zip(self.a, self.b)) + (0, 0, 0)


class Vertex:
    def __init__(self, p):
        self.GetPoint = tuple(p)


class Edge:
    def __init__(self, a, b, curve=None):
        self.GetCurveParams3 = Params()
        self.GetCurve = curve or Curve(a, b)
        self.GetStartVertex, self.GetEndVertex = Vertex(a), Vertex(b)


class FilletData:
    Type = 0
    DefaultRadius = 0.002
    PropagateToTangentFaces = True

    def __init__(self, edges):
        self.Edges = tuple(edges)

    def AccessSelections(self, model, comp):
        self.accessed = True

    ReleaseSelectionAccess = None


def test_fillet_edges_are_sampled_in_model_space():
    fd = FilletData([Edge((0, 0, 0), (0.1, 0, 0))])
    fil = Feature("Fillet1", "Fillet", definition=fd)
    items, report = sx.walk_tree(App(), Model([fil]))
    assert items[0]["kind"] == "fillet" and items[0]["radius"] == 0.002 and items[0]["filletType"] == "CONSTANT"
    pts = items[0]["edges"][0]
    assert pts[0] == [0.0, 0.0, 0.0] and pts[1] == [0.1, 0.0, 0.0]
    assert any(math.isclose(p[0], 0.05) for p in pts) and fd.accessed and report == []


def test_edge_uses_only_vertices_when_curve_samples_land_elsewhere():
    # Like Fillet1 on Battery Cover: the curve parameters trace the wrong quarter of the circle.
    off = Curve((5, 5, 5), (6, 6, 6))
    pts = sx.edge_points(Edge((0, 0, 0), (1, 0, 0), curve=off))
    assert pts == [[0.0, 0.0, 0.0], [1.0, 0.0, 0.0]]


class SplineData:
    Dimension, Order, Periodic = 3, 3, False

    def GetControlPoints(self):
        return (True, (0.0, 0.0, 0.0, 0.01, 0.02, 0.0, 0.02, 0.0, 0.0))

    def GetKnotPoints(self):
        return (True, (0.0, 0.0, 0.0, 1.0, 1.0, 1.0))


class SplineCurve:
    def GetBCurveParams5(self, cubic, nonrational, nonperiodic, closed):
        return SplineData()


class SplineSeg:
    GetType = 3
    ConstructionGeometry = False
    GetCurve = SplineCurve()
    GetPoints2 = (0.0, 0.0, 0.0, 0.01, 0.01, 0.0, 0.02, 0.0, 0.0)


def test_spline_read_with_control_points_in_sketch_space():
    # Sketch offset 5 mm along Z: sketch-space control points must be moved into the plane.
    sketch = Feature("Sketch9", "ProfileFeature", specific=Sketch([SplineSeg()], offset=[0, 0, 0.005]))
    items, report = sx.walk_tree(App(), Model([sketch]))
    sp = items[0]["entities"][0]
    assert sp["type"] == "spline" and sp["degree"] == 2 and sp["knots"] == [0, 0, 0, 1, 1, 1]
    assert sp["controlPoints"][1] == [0.01, 0.02, 0.005] and sp["through"][1] == [0.01, 0.01, 0.005]
    assert report == []


class Body:
    def __init__(self, name, mp):
        self.Name, self.mp = name, mp

    def GetMassProperties(self, density):
        return tuple(self.mp)


class DeleteBodyData:
    KeepBodies = True

    def __init__(self, bodies):
        self.Bodies = tuple(bodies)

    def AccessSelections(self, model, comp):
        self.accessed = True

    ReleaseSelectionAccess = None


def test_body_keep_reads_bodies_with_centroid_and_volume():
    dd = DeleteBodyData([Body("Boss-Extrude1", [0.01, 0.001, 0.0, 6e-6, 7e-3, 6e-6])])
    feat = Feature("Body-Delete/Keep 1", "DeleteBody", definition=dd)
    items, report = sx.walk_tree(App(), Model([feat]))
    it = items[0]
    assert it["kind"] == "deleteBodies" and it["keep"] is True and dd.accessed and report == []
    assert it["bodies"] == [{"name": "Boss-Extrude1", "centroid": [0.01, 0.001, 0.0], "volume": 6e-6, "area": 7e-3}]
