#!/usr/bin/env python3
"""
sw_to_onshape.py - Import a SolidWorks part (.sldprt) into Onshape.

Uploads the file through the Onshape REST API translation endpoint, waits for
Onshape to translate it into a Part Studio, and prints a link to the result.

Credentials come from environment variables (create keys at
https://cad.onshape.com/user/developer):

    ONSHAPE_ACCESS_KEY
    ONSHAPE_SECRET_KEY

Examples:

    # Pick the file in a dialog box (also what happens if you double-click the script)
    python sw_to_onshape.py

    # Import into a brand-new document named after the file
    python sw_to_onshape.py bracket.SLDPRT

    # Import into a new document with a custom name
    python sw_to_onshape.py bracket.SLDPRT --new-document "Bracket rev B"

    # Import into an existing document/workspace
    python sw_to_onshape.py bracket.SLDPRT --document-id <did> --workspace-id <wid>

    # Or paste the document URL straight from your browser
    python sw_to_onshape.py bracket.SLDPRT --document-url "https://cad.onshape.com/documents/<did>/w/<wid>/e/<eid>"
"""

from __future__ import annotations

import argparse
import os
import re
import sys
import time
from pathlib import Path

import requests

DEFAULT_BASE_URL = "https://cad.onshape.com"
API_VERSION = "v9"
SOLIDWORKS_EXTENSIONS = {".sldprt"}
DOC_URL_RE = re.compile(r"/documents/([0-9a-f]{24})/w/([0-9a-f]{24})", re.IGNORECASE)


class OnshapeError(RuntimeError):
    pass


class OnshapeClient:
    """Minimal Onshape REST client using API-key basic auth."""

    def __init__(self, access_key: str, secret_key: str, base_url: str = DEFAULT_BASE_URL):
        self.base_url = base_url.rstrip("/")
        self.session = requests.Session()
        self.session.auth = (access_key, secret_key)
        self.session.headers["Accept"] = "application/json;charset=UTF-8; qs=0.09"

    def _url(self, path: str) -> str:
        return f"{self.base_url}/api/{API_VERSION}{path}"

    def _check(self, resp: requests.Response) -> dict:
        if resp.status_code == 401:
            raise OnshapeError("Authentication failed (401). Check ONSHAPE_ACCESS_KEY / ONSHAPE_SECRET_KEY.")
        if resp.status_code == 403:
            raise OnshapeError("Forbidden (403). The API key may lack write access to this document.")
        if not resp.ok:
            raise OnshapeError(f"HTTP {resp.status_code} from {resp.request.method} {resp.url}: {resp.text[:500]}")
        return resp.json() if resp.content else {}

    def create_document(self, name: str) -> tuple[str, str]:
        """Create a private document. Returns (document_id, workspace_id)."""
        data = self._check(self.session.post(self._url("/documents"), json={"name": name, "isPublic": False}))
        return data["id"], data["defaultWorkspace"]["id"]

    def start_import(self, did: str, wid: str, file_path: Path, flatten: bool = True) -> dict:
        """Upload the file and start a translation into an Onshape Part Studio."""
        with file_path.open("rb") as fh:
            files = {"file": (file_path.name, fh, "application/octet-stream")}
            form = {
                "formatName": "",            # blank = auto-detect from the file
                "translate": "true",         # convert to native Onshape geometry
                "storeInDocument": "true",   # put the result in this document
                "flattenAssemblies": str(flatten).lower(),
            }
            resp = self.session.post(self._url(f"/translations/d/{did}/w/{wid}"), data=form, files=files)
        return self._check(resp)

    def get_translation(self, translation_id: str) -> dict:
        return self._check(self.session.get(self._url(f"/translations/{translation_id}")))

    def wait_for_translation(self, translation_id: str, timeout: float = 600, verbose: bool = True) -> dict:
        """Poll with exponential backoff until the translation is DONE or FAILED."""
        delay, deadline = 1.0, time.monotonic() + timeout
        while True:
            status = self.get_translation(translation_id)
            state = status.get("requestState")
            if state == "DONE":
                return status
            if state == "FAILED":
                raise OnshapeError(f"Translation failed: {status.get('failureReason') or 'no reason given'}")
            if time.monotonic() + delay > deadline:
                raise OnshapeError(f"Timed out after {timeout:.0f}s; translation {translation_id} is still {state}.")
            if verbose:
                print(f"  ...{state or 'pending'}, checking again in {delay:.0f}s", flush=True)
            time.sleep(delay)
            delay = min(delay * 2, 30.0)


def parse_args(argv=None) -> argparse.Namespace:
    p = argparse.ArgumentParser(description="Import a SolidWorks part file into Onshape.")
    p.add_argument("file", type=Path, nargs="?",
                   help="Path to the SolidWorks part (.sldprt). Omit it to pick a file in a dialog.")
    target = p.add_mutually_exclusive_group()
    target.add_argument("--new-document", metavar="NAME",
                        help="Name for a new document (default: new document named after the file)")
    target.add_argument("--document-url", help="Onshape document URL to import into")
    target.add_argument("--document-id", help="Existing document ID (use with --workspace-id)")
    p.add_argument("--workspace-id", help="Workspace ID of the existing document")
    p.add_argument("--no-flatten", action="store_true", help="Don't flatten multi-body/assembly structure")
    p.add_argument("--no-wait", action="store_true", help="Start the import and exit without waiting")
    p.add_argument("--timeout", type=float, default=600, help="Seconds to wait for translation (default 600)")
    p.add_argument("--base-url", default=os.environ.get("ONSHAPE_BASE_URL", DEFAULT_BASE_URL),
                   help="Onshape server, e.g. https://yourcompany.onshape.com for Enterprise")
    p.add_argument("--force", action="store_true", help="Allow files without a .sldprt extension")
    args = p.parse_args(argv)
    if args.document_id and not args.workspace_id:
        p.error("--document-id needs --workspace-id")
    if args.workspace_id and not args.document_id:
        p.error("--workspace-id needs --document-id")
    return args


def pick_file() -> Path | None:
    """Show a native file-open dialog filtered to SolidWorks parts. Returns None if cancelled."""
    try:
        import tkinter as tk
        from tkinter import filedialog
    except ImportError:
        print("Error: tkinter isn't available, so no file dialog. Pass the file path on the command line.",
              file=sys.stderr)
        return None
    root = tk.Tk()
    root.withdraw()
    root.attributes("-topmost", True)  # keep the dialog in front of the console window
    chosen = filedialog.askopenfilename(
        title="Choose a SolidWorks part to import into Onshape",
        filetypes=[("SolidWorks parts", "*.sldprt *.SLDPRT"), ("All files", "*.*")],
    )
    root.destroy()
    return Path(chosen) if chosen else None


def main(argv=None) -> int:
    args = parse_args(argv)
    if args.file is None:
        picked = pick_file()
        if picked is None:
            print("No file selected.")
            return 2
        args.file = picked
    path: Path = args.file.expanduser().resolve()

    if not path.is_file():
        print(f"Error: file not found: {path}", file=sys.stderr)
        return 2
    if path.suffix.lower() not in SOLIDWORKS_EXTENSIONS and not args.force:
        print(f"Error: {path.name} is not a .sldprt file (use --force to import anyway).", file=sys.stderr)
        return 2

    access, secret = os.environ.get("ONSHAPE_ACCESS_KEY"), os.environ.get("ONSHAPE_SECRET_KEY")
    if not access or not secret:
        print("Error: set ONSHAPE_ACCESS_KEY and ONSHAPE_SECRET_KEY (from https://cad.onshape.com/user/developer).",
              file=sys.stderr)
        return 2

    client = OnshapeClient(access, secret, args.base_url)
    try:
        if args.document_url:
            m = DOC_URL_RE.search(args.document_url)
            if not m:
                print("Error: couldn't find /documents/<id>/w/<id> in that URL.", file=sys.stderr)
                return 2
            did, wid = m.group(1), m.group(2)
        elif args.document_id:
            did, wid = args.document_id, args.workspace_id
        else:
            name = args.new_document or path.stem
            print(f"Creating document '{name}'...")
            did, wid = client.create_document(name)

        print(f"Uploading {path.name} ({path.stat().st_size / 1024:.1f} KB)...")
        tr = client.start_import(did, wid, path, flatten=not args.no_flatten)
        tid = tr["id"]
        print(f"Translation started (id {tid}).")

        doc_url = f"{args.base_url.rstrip('/')}/documents/{did}/w/{wid}"
        if args.no_wait:
            print(f"Not waiting. Document: {doc_url}")
            return 0

        result = client.wait_for_translation(tid, timeout=args.timeout)
        eids = result.get("resultElementIds") or []
        print("Import complete.")
        if eids:
            for eid in eids:
                print(f"  Part Studio: {doc_url}/e/{eid}")
        else:
            print(f"  Document: {doc_url}")
        return 0
    except (OnshapeError, requests.RequestException) as e:
        print(f"Error: {e}", file=sys.stderr)
        return 1


if __name__ == "__main__":
    launched_without_args = len(sys.argv) == 1
    code = main()
    if launched_without_args and sys.stdin and sys.stdin.isatty():
        # Keep the console open when the script was double-clicked, so the result can be read.
        input("\nPress Enter to close...")
    sys.exit(code)
