"""Small Onshape REST client used by onshape_rebuild.py (API-key basic auth)."""

from __future__ import annotations

import os
import re

import requests

DEFAULT_BASE_URL = "https://cad.onshape.com"
API_VERSION = "v9"
KEYS_URL = "https://cad.onshape.com/user/developer"
DOC_URL_RE = re.compile(r"/documents/([0-9a-f]{24})/w/([0-9a-f]{24})(?:/e/([0-9a-f]{24}))?", re.IGNORECASE)


class OnshapeError(RuntimeError):
    pass


def client_from_env(base_url: str | None = None) -> "OnshapeClient":
    access, secret = os.environ.get("ONSHAPE_ACCESS_KEY"), os.environ.get("ONSHAPE_SECRET_KEY")
    if not access or not secret:
        raise OnshapeError(f"Set ONSHAPE_ACCESS_KEY and ONSHAPE_SECRET_KEY (create keys at {KEYS_URL}).")
    return OnshapeClient(access, secret, base_url or os.environ.get("ONSHAPE_BASE_URL", DEFAULT_BASE_URL))


class OnshapeClient:
    def __init__(self, access_key: str, secret_key: str, base_url: str = DEFAULT_BASE_URL):
        self.base_url = base_url.rstrip("/")
        self.session = requests.Session()
        self.session.auth = (access_key, secret_key)
        self.session.headers["Accept"] = "application/json;charset=UTF-8; qs=0.09"
        self.calls = 0          # successful calls, i.e. the ones Onshape counts against the yearly limit

    def _url(self, path: str) -> str:
        return f"{self.base_url}/api/{API_VERSION}{path}"

    def _call(self, method: str, path: str, **kw) -> dict | list:
        resp = self.session.request(method, self._url(path), **kw)
        if resp.status_code == 402:
            raise OnshapeError("Onshape refused the call (402): the yearly API call limit for this account is used up.")
        if resp.status_code < 400:
            self.calls += 1
        if resp.status_code == 401:
            raise OnshapeError("Authentication failed (401). Check ONSHAPE_ACCESS_KEY / ONSHAPE_SECRET_KEY.")
        if resp.status_code == 403:
            raise OnshapeError("Forbidden (403). The API key may lack write access to this document.")
        if not resp.ok:
            raise OnshapeError(f"HTTP {resp.status_code} from {method} {path}: {resp.text[:800]}")
        return resp.json() if resp.content else {}

    # documents
    def create_document(self, name: str) -> tuple[str, str]:
        data = self._call("POST", "/documents", json={"name": name, "isPublic": False})
        return data["id"], data["defaultWorkspace"]["id"]

    def first_part_studio(self, did: str, wid: str) -> str:
        elements = self._call("GET", f"/documents/d/{did}/w/{wid}/elements", params={"elementType": "PARTSTUDIO"})
        if not elements:
            raise OnshapeError("That document has no Part Studio.")
        return elements[0]["id"]

    def create_part_studio(self, did: str, wid: str, name: str) -> str:
        return self._call("POST", f"/partstudios/d/{did}/w/{wid}", json={"name": name})["id"]

    def delete_element(self, did: str, wid: str, eid: str) -> None:
        self._call("DELETE", f"/elements/d/{did}/w/{wid}/e/{eid}")

    def document_url(self, did: str, wid: str, eid: str | None = None) -> str:
        url = f"{self.base_url}/documents/{did}/w/{wid}"
        return f"{url}/e/{eid}" if eid else url

    # part studios
    def add_feature(self, did: str, wid: str, eid: str, feature: dict) -> dict:
        body = {"btType": "BTFeatureDefinitionCall-1406", "feature": feature}
        return self._call("POST", f"/partstudios/d/{did}/w/{wid}/e/{eid}/features", json=body)

    def delete_feature(self, did: str, wid: str, eid: str, fid: str) -> None:
        self._call("DELETE", f"/partstudios/d/{did}/w/{wid}/e/{eid}/features/featureid/{fid}")

    def get_features(self, did: str, wid: str, eid: str) -> dict:
        return self._call("GET", f"/partstudios/d/{did}/w/{wid}/e/{eid}/features")

    def eval_featurescript(self, did: str, wid: str, eid: str, script: str):
        data = self._call("POST", f"/partstudios/d/{did}/w/{wid}/e/{eid}/featurescript",
                          json={"script": script, "queries": {}})
        errors = [n for n in data.get("notices", []) if n.get("level") == "ERROR"]
        if errors:
            raise OnshapeError(f"FeatureScript error: {errors[0].get('message')}")
        return fs_value(data.get("result"))

    def mass_properties(self, did: str, wid: str, eid: str) -> dict:
        return self._call("GET", f"/partstudios/d/{did}/w/{wid}/e/{eid}/massproperties",
                          params={"massAsGroup": "true"})


def fs_value(v):
    """Convert an Onshape BTFSValue JSON tree into plain Python values."""
    if not isinstance(v, dict):
        return v
    # btType may be short ("BTFSValueMap-1062") or fully qualified
    # ("com.belmonttech.serialize.fsvalue.BTFSValueMap"), so match on the name.
    bt = v.get("btType", "") or v.get("typeName", "")
    if "BTFSValueMapEntry" in bt:
        return fs_value(v.get("value"))
    if "BTFSValueMap" in bt:
        return {fs_value(e["key"]): fs_value(e["value"]) for e in v.get("value", [])}
    if "BTFSValueArray" in bt:
        return [fs_value(x) for x in v.get("value", [])]
    if "BTFSValueUndefined" in bt:
        return None
    return v.get("value")
