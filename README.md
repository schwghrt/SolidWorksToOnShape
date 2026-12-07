# SolidWorks → Onshape

Rebuild a SolidWorks part's **feature tree** as native Onshape features, so the part keeps editable sketches and features in Onshape instead of arriving as dead geometry.

It works in two steps:

1. **`sw_extract.py`** runs on a Windows PC with SolidWorks installed. It opens the part through the SolidWorks API, reads the feature tree in order, and saves it as `<part>.features.json` in the same folder as the part.
2. **`onshape_rebuild.py`** reads that file and adds each feature to an Onshape Part Studio through the Onshape REST API, with the same names and order. At the end it compares Onshape's volume and surface area with SolidWorks' numbers and writes `<part>.rebuild-report.txt`.

## What's supported

| SolidWorks | Onshape |
|---|---|
| Reference planes parallel to Front/Top/Right | Offset plane |
| Sketches: lines, arcs, circles, points, construction geometry | Sketch, with coincident, horizontal and vertical constraints |
| Sketch splines | Exact control-point spline from SolidWorks' NURBS data. If Onshape rejects that, an interpolated spline through the same points, then (last resort) a chain of short lines; the report says which was used |
| Boss-Extrude / Cut-Extrude: blind, through all, up to next, mid plane, both directions, draft | Extrude (new / add / remove) |
| Revolved Boss / Revolved Cut about a sketch line | Revolve (full, one direction, symmetric, two directions) |
| Constant-radius fillets on edges or faces | Fillet (edges found in Onshape by points sampled on each SolidWorks edge) |
| Chamfers: equal distance, distance-distance, angle-distance | Chamfer |
| Body-Delete/Keep | Delete bodies (bodies found by the feature that made them, e.g. Boss-Extrude14[2], else by centroid within 1 mm; with Keep, every other solid is deleted. If a kept body isn't found, nothing is deleted and the report says so) |

Everything else (variable/face/full-round fillets, vertex chamfers, shells, Hole Wizard, patterns, mirrors, sweeps, lofts, sketch text, sketch dimensions) is skipped and listed in the report. Those come in later stages.

The part is rotated so SolidWorks' Front, Top and Right planes land on Onshape's Front, Top and Right planes (SolidWorks is Y-up, Onshape is Z-up).

## Setup

1. Python 3.9+ on Windows, then `pip install -r requirements.txt`.
2. Create an Onshape API key pair at https://cad.onshape.com/user/developer (read + write).
3. Save the keys, then open a new window:
   ```
   setx ONSHAPE_ACCESS_KEY "your-access-key"
   setx ONSHAPE_SECRET_KEY "your-secret-key"
   ```

## Usage

```
python sw_extract.py bracket.SLDPRT                 # or no argument to pick the file in a dialog
python onshape_rebuild.py bracket.features.json     # builds in Onshape (no argument: pick the file)
```

The first rebuild of a part creates an Onshape document and remembers it in `<part>.onshape.json`
next to the part. Later rebuilds go into that same document: a fresh Part Studio replaces the old
one, so no copies pile up. Delete `<part>.onshape.json` (or use `--new-document`) to start over.

Options for `onshape_rebuild.py`:
- `--new-document "Bracket rev B"`: always create a new document, with this name
- `--document-url "<Onshape URL>"`: build into an existing document or Part Studio
- `--dry-run`: no Onshape calls; writes the Onshape feature JSON it would send
- `--dump-features "<Part Studio URL>"`: print the raw features of a Part Studio (handy for comparing with a feature made by hand)

Both scripts copy everything they print to the clipboard when they finish (add `--no-clipboard` to turn that off).

`onshape_rebuild.py` exits with 0 when everything was rebuilt, and 1 when something was skipped or failed (see the report).

## Other script

`sw_to_onshape.py` uploads the `.sldprt` file as-is and lets Onshape translate it. You get the geometry quickly but no feature tree.

## Tests

`python -m pytest tests` checks the geometry and feature JSON without SolidWorks or Onshape, using `examples/sample_plate.features.json`.
