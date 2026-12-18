"""The Onshape side of the CAD lab, through Onshape's REST API.

The model writes FeatureScript (the body of one custom feature). This file
puts it into a Feature Studio, adds that feature to a Part Studio, reads back
whether it rebuilt, measures what it made, and exports the STL for grading.

It uses the same API keys as the other Onshape tools
(ONSHAPE_ACCESS_KEY / ONSHAPE_SECRET_KEY in the worker's environment, never
the config file) and only ever writes inside the one training document named
in [cadlab] (or [onshape]) in the config.

What is checked against Onshape's published docs and what is not:

    checked    POST /partstudios/d/{did}/w/{wid}              new Part Studio
               POST /partstudios/.../e/{eid}/features         add a feature
               GET  /partstudios/.../e/{eid}/features         featureStates
               DELETE /partstudios/.../features/featureid/{fid}
               POST /partstudios/.../e/{eid}/featurescript    run a lambda
               GET  /partstudios/.../e/{eid}/stl              export
    unchecked  POST /featurestudios/d/{did}/w/{wid}           new Feature Studio
               GET/POST /featurestudios/.../e/{eid}           read / replace source
               GET  /featurestudios/.../e/{eid}/featurespecs  what it defines
               GET  /documents/d/{did}/w/{wid}/currentmicroversion
               the custom feature's "namespace" field: e{eid}::m{microversion}

`python run_lab.py smoke` exercises every one of these once with a known
answer, so the unchecked ones are proven (or fixed) on the first live run.
"""

from __future__ import annotations

import asyncio
import json
from dataclasses import dataclass, field

from alfred.worker.handlers.cad_onshape import _call

FEATURE_TYPE = "alfredPart"

# The model fills in the body. Everything else is ours: the version line, the
# import, the feature's name. The version comes from the Part Studio itself.
SOURCE = """FeatureScript {version};
import(path : "onshape/std/geometry.fs", version : "{version}.0");

annotation {{ "Feature Type Name" : "Alfred part" }}
export const alfredPart = defineFeature(function(context is Context, id is Id, definition is map)
    precondition
    {{
    }}
    {{
{body}
    }});
"""

# Read-only: how many solids, the tight bounding box and the volume, in mm.
MEASURE = """function(context is Context, queries) {
    var solids = qAllModifiableSolidBodies();
    var n = size(evaluateQuery(context, solids));
    if (n == 0)
        return { "solids" : 0 };
    var box = evBox3d(context, { "topology" : solids, "tight" : true });
    var lo = box.minCorner / millimeter;
    var hi = box.maxCorner / millimeter;
    return { "solids" : n,
             "min" : [lo[0], lo[1], lo[2]],
             "max" : [hi[0], hi[1], hi[2]],
             "volume_mm3" : evVolume(context, { "entities" : solids }) / (millimeter ^ 3) };
}"""

FEATURE_ERROR = """function(context is Context, queries) {
    return getFeatureError(context, makeId("%s"));
}"""


def fs_value(node):
    """Onshape returns FeatureScript values wrapped in typed objects
    (BTFSValueMap, BTFSValueArray, BTFSValueNumber...). Unwrap them."""
    if isinstance(node, list):
        return [fs_value(n) for n in node]
    if not isinstance(node, dict):
        return node
    if "value" not in node:
        return {k: fs_value(v) for k, v in node.items() if k != "btType"}
    inner = node["value"]
    if isinstance(inner, list):
        if inner and all(isinstance(e, dict) and "key" in e for e in inner):
            return {str(fs_value(e["key"])): fs_value(e["value"]) for e in inner}
        return [fs_value(e) for e in inner]
    return fs_value(inner)


@dataclass
class Built:
    """What one try produced, in the order it can fail."""
    stage: str                       # compile, rebuild, measure, export, done
    ok: bool
    errors: list[str] = field(default_factory=list)
    measure: dict = field(default_factory=dict)
    stl: bytes = b""
    feature_id: str = ""


class OnshapeLink:
    def __init__(self, document_id: str, workspace_id: str, call=_call):
        if not document_id or not workspace_id:
            raise ValueError("the CAD lab needs a training document: set document_id and "
                             "workspace_id under [cadlab] in the config")
        self.did, self.wid = document_id, workspace_id
        self._call = call
        self.part_studio = ""
        self.feature_studio = ""
        self.version = ""
        self._last_feature = ""

    def _w(self, kind: str, eid: str = "") -> str:
        base = f"/{kind}/d/{self.did}/w/{self.wid}"
        return f"{base}/e/{eid}" if eid else base

    async def call(self, method: str, path: str, body=None, raw: bool = False):
        return await asyncio.to_thread(self._call, method, path, body, raw)

    async def setup(self, name: str) -> None:
        """A fresh Part Studio and Feature Studio for one task, so tries never
        disturb anything else in the document."""
        ps = await self.call("POST", self._w("partstudios"), {"name": f"{name} (Alfred)"})
        fs = await self.call("POST", self._w("featurestudios"), {"name": f"{name} code (Alfred)"})
        self.part_studio = ps.get("id") or ps.get("elementId") or ""
        self.feature_studio = fs.get("id") or fs.get("elementId") or ""
        if not self.part_studio or not self.feature_studio:
            raise RuntimeError(f"Onshape didn't return element ids: {json.dumps(ps)[:200]} / "
                               f"{json.dumps(fs)[:200]}")
        features = await self.call("GET", self._w("partstudios", self.part_studio) + "/features")
        self.version = str(features.get("libraryVersion") or "")
        if not self.version:
            raise RuntimeError("couldn't read the FeatureScript version from the Part Studio")

    def source(self, body: str) -> str:
        indented = "\n".join("        " + line if line.strip() else "" for line in body.splitlines())
        return SOURCE.format(version=self.version, body=indented)

    async def build(self, body: str) -> Built:
        # 1. write the code
        path = self._w("featurestudios", self.feature_studio)
        current = await self.call("GET", path)
        reply = await self.call("POST", path, {
            "contents": self.source(body),
            "serializationVersion": current.get("serializationVersion", ""),
            "sourceMicroversion": current.get("sourceMicroversion", ""),
            "rejectMicroversionSkew": False,
        })
        errors = [n.get("message", str(n)) for n in (reply.get("notices") or [])
                  if str(n.get("level", "")).upper() == "ERROR"]
        specs = await self.call("GET", path + "/featurespecs")
        defined = [s.get("featureType") for s in (specs.get("featureSpecs") or [])]
        if errors or FEATURE_TYPE not in defined:
            return Built("compile", False, errors or ["the code didn't compile into a feature "
                                                      "(Onshape reports no feature defined)"])

        # 2. rebuild: put the feature in the Part Studio (replacing the last one)
        ps = self._w("partstudios", self.part_studio)
        if self._last_feature:
            await self.call("DELETE", f"{ps}/features/featureid/{self._last_feature}")
            self._last_feature = ""
        microversion = (await self.call("GET", self._w("documents") + "/currentmicroversion")
                        ).get("microversion", "")
        added = await self.call("POST", ps + "/features", {
            "btType": "BTFeatureDefinitionCall-1406",
            "feature": {
                "btType": "BTMFeature-134",
                "featureType": FEATURE_TYPE,
                "namespace": f"e{self.feature_studio}::m{microversion}",
                "name": "Alfred part",
                "parameters": [],
                "returnAfterSubfeatures": False,
                "suppressed": False,
            },
        })
        fid = (added.get("feature") or {}).get("featureId", "")
        self._last_feature = fid
        status = (added.get("featureState") or {}).get("featureStatus", "")
        if status != "OK":
            why = await self._feature_error(fid) if fid else ""
            return Built("rebuild", False,
                         [f"the feature didn't rebuild (status {status or 'unknown'})"
                          + (f": {why}" if why else "")], feature_id=fid)

        # 3. measure, then 4. export
        measured = await self.measure()
        if not measured.get("solids"):
            return Built("measure", False, ["the feature rebuilt but made no solid"],
                         measure=measured, feature_id=fid)
        stl = await self.call("GET", ps + "/stl?mode=binary&units=millimeter", None, True)
        if not stl or len(stl) < 84:
            return Built("export", False, ["the STL export came back empty"], measure=measured,
                         feature_id=fid)
        return Built("done", True, measure=measured, stl=stl, feature_id=fid)

    async def measure(self) -> dict:
        data = await self.call("POST", self._w("partstudios", self.part_studio) + "/featurescript",
                               {"script": MEASURE, "queries": []})
        value = fs_value(data.get("result"))
        return value if isinstance(value, dict) else {}

    async def _feature_error(self, fid: str) -> str:
        try:
            data = await self.call("POST", self._w("partstudios", self.part_studio) + "/featurescript",
                                   {"script": FEATURE_ERROR % fid, "queries": []})
            value = fs_value(data.get("result"))
            return "" if value in (None, "", {}) else str(value)
        except RuntimeError:
            return ""
