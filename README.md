# SolidWorks part → Onshape importer

`sw_to_onshape.py` uploads a `.sldprt` file to Onshape through the REST API, waits for Onshape to translate it into a native Part Studio, and prints the link.

## Setup
1. Python 3.9+ and `pip install -r requirements.txt`
2. Create an API key pair at https://cad.onshape.com/user/developer (needs read + write scope).
3. Set them in your shell:
   - macOS/Linux: `export ONSHAPE_ACCESS_KEY=...` and `export ONSHAPE_SECRET_KEY=...`
   - Windows PowerShell: `$env:ONSHAPE_ACCESS_KEY="..."` and `$env:ONSHAPE_SECRET_KEY="..."`

## Usage
```
python sw_to_onshape.py bracket.SLDPRT                                  # new doc named "bracket"
python sw_to_onshape.py bracket.SLDPRT --new-document "Bracket rev B"   # new doc, custom name
python sw_to_onshape.py bracket.SLDPRT --document-url "<paste Onshape URL>"
python sw_to_onshape.py bracket.SLDPRT --document-id <did> --workspace-id <wid>
```
Other options: `--no-wait`, `--timeout 600`, `--no-flatten`, `--base-url https://yourco.onshape.com` (Enterprise), `--force` (non-.sldprt files).

Exit codes: 0 success, 1 API/translation error, 2 bad input or missing keys.
