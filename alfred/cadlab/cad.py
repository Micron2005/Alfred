"""The CAD track: design parts in Onshape, graded from the exported STL."""

from __future__ import annotations

import json
import re
from pathlib import Path

from alfred.cadlab import stl
from alfred.cadlab.crew import Outcome, Task

LADDER = Path(__file__).resolve().parents[2] / "training" / "onshape" / "ladder.json"

RULES = """You write FeatureScript for Onshape. Write ONLY the body of one feature:
the statements that go inside

    export const alfredPart = defineFeature(function(context is Context, id is Id, definition is map)
        precondition {}
        {
            <your statements here>
        });

The version line, the import and the defineFeature wrapper are added for you.
Do not write them. Do not write "FeatureScript", "import" or "defineFeature".

Rules:
- Every length carries a unit: 40 * millimeter, never a bare 40.
- Every operation gets its own id: id + "base", id + "hole1", id + "hole2" ...
  Never reuse an id.
- X across, Y front to back, Z up. The part sits on the XY plane (Z = 0 up).
- Useful operations (from onshape/std/geometry.fs):
    fCuboid(context, id + "a", { "corner1" : vector(0, 0, 0) * millimeter,
                                 "corner2" : vector(40, 30, 10) * millimeter });
    fCylinder(context, id + "c", { "bottomCenter" : vector(20, 15, -1) * millimeter,
                                   "topCenter" : vector(20, 15, 11) * millimeter,
                                   "radius" : 3 * millimeter });
    opBoolean(context, id + "cut", { "tools" : qCreatedBy(id + "c", EntityType.BODY),
                                     "targets" : qCreatedBy(id + "a", EntityType.BODY),
                                     "operationType" : BooleanOperationType.SUBTRACTION });
    opBoolean(context, id + "join", { "tools" : qUnion([qCreatedBy(id + "a", EntityType.BODY),
                                                       qCreatedBy(id + "b", EntityType.BODY)]),
                                      "operationType" : BooleanOperationType.UNION });
    opTransform(context, id + "tilt", { "bodies" : qCreatedBy(id + "b", EntityType.BODY),
        "transform" : rotationAround(line(vector(0, 74, 6) * millimeter, vector(1, 0, 0)), -15 * degree) });
- A cutting tool must pass fully through: start it below Z = 0 and end it above the top.
- When parts must be one solid, UNION them at the end. When they must stay separate, don't."""

TESTER_RULES = """Write your checks as JSON only:
{"inside": [[x, y, z], ...], "outside": [[x, y, z], ...]}
Points are in millimetres in the part's own frame: its lowest corner is at 0,0,0,
X across, Y front to back, Z up. "inside" points must be inside solid material;
"outside" points must be empty (inside holes, openings, or open space). Keep every
point at least 1 mm away from any surface. Give 3 to 8 points of each kind."""


def load_ladder(path: Path = LADDER) -> dict:
    return json.loads(Path(path).read_text(encoding="utf-8"))


def _clean(text: str) -> str:
    text = re.sub(r"^\s*```[a-zA-Z]*\s*$", "", text or "", flags=re.M)
    return text.strip()


def grade(mesh: stl.Mesh, checks: dict, own: dict | None = None) -> list[dict]:
    """Every check, passed or not, with what was measured. Nothing is judged
    by a model here."""
    mesh = mesh.to_origin()
    results: list[dict] = []

    def add(name, passed, measured, wanted, source="course"):
        results.append({"check": name, "passed": bool(passed), "measured": measured,
                        "wanted": wanted, "source": source})

    open_edges = mesh.open_edges()
    add("closed solid", open_edges == 0, f"{open_edges} open edges", "0 open edges")
    if "solids" in checks:
        shells = mesh.shells()
        add("pieces", shells == checks["solids"], shells, checks["solids"])
    size = mesh.size()
    for axis, i in (("x", 0), ("y", 1), ("z", 2)):
        rng = (checks.get("size_mm") or {}).get(axis)
        if rng:
            add(f"size {axis.upper()}", rng[0] <= size[i] <= rng[1], round(size[i], 2), rng)
    if checks.get("volume_mm3") and open_edges == 0:
        vol = mesh.volume()
        lo, hi = checks["volume_mm3"]
        add("volume", lo <= vol <= hi, round(vol, 1), [lo, hi])
    for point in checks.get("inside") or []:
        add(f"solid at {point}", mesh.contains(tuple(point)), "solid" if mesh.contains(tuple(point)) else "empty",
            "solid")
    for point in checks.get("outside") or []:
        add(f"empty at {point}", not mesh.contains(tuple(point)),
            "solid" if mesh.contains(tuple(point)) else "empty", "empty")
    for kind in ("inside", "outside"):
        for point in (own or {}).get(kind) or []:
            inside = mesh.contains(tuple(point))
            add(f"{'solid' if kind == 'inside' else 'empty'} at {point}", inside == (kind == "inside"),
                "solid" if inside else "empty", "solid" if kind == "inside" else "empty", source="own")
    return results


def explain(results: list[dict]) -> list[str]:
    return [f"{r['check']}: measured {r['measured']}, wanted {r['wanted']}"
            + (" (your own tester's check)" if r["source"] == "own" else "")
            for r in results if not r["passed"]]


class CadTrack:
    name = "onshape"
    rules = RULES
    tester_rules = TESTER_RULES

    def __init__(self, link, ladder: dict | None = None):
        self.link = link
        self.ladder = ladder or load_ladder()
        self._ready: str = ""

    def tasks(self) -> list[Task]:
        return [Task(r["id"], r["title"], r["brief"] + "\n\n" + self.ladder["conventions"])
                for r in self.ladder["rungs"]]

    def checks_for(self, task_id: str) -> dict:
        return next(r["checks"] for r in self.ladder["rungs"] if r["id"] == task_id)

    def extract(self, text: str) -> tuple[str, str]:
        body = _clean(text)
        if not body:
            return "", "the answer was empty"
        for word in ("defineFeature", "FeatureScript ", "import("):
            if word in body:
                return "", (f"write only the statements inside the feature: remove the "
                            f"`{word.strip()}` part, it is added for you")
        if "context" not in body:
            return "", "the body never uses `context`, so it can't build anything"
        return body, ""

    def extract_checks(self, text: str):
        match = re.search(r"\{.*\}", text or "", re.S)
        if not match:
            return None, "no JSON"
        try:
            data = json.loads(match.group(0))
        except json.JSONDecodeError as exc:
            return None, f"bad JSON: {exc}"
        good = {}
        for kind in ("inside", "outside"):
            pts = [p for p in (data.get(kind) or [])
                   if isinstance(p, list) and len(p) == 3 and all(isinstance(c, (int, float)) for c in p)]
            good[kind] = pts[:8]
        return (good, "") if good["inside"] or good["outside"] else (None, "no usable points")

    async def run(self, task: Task, code: str, own_checks) -> Outcome:
        if self._ready != task.id:
            await self.link.setup(task.id)
            self._ready = task.id
        built = await self.link.build(code)
        if not built.ok:
            return Outcome(built.stage, False, built.errors)
        try:
            mesh = stl.read(built.stl)
        except ValueError as exc:
            return Outcome("export", False, [str(exc)])
        results = grade(mesh, self.checks_for(task.id), own_checks)
        course_failed = [r for r in results if not r["passed"] and r["source"] == "course"]
        own_failed = [r for r in results if not r["passed"] and r["source"] == "own"]
        if course_failed or own_failed:
            stage = "grade" if course_failed else "own"
            return Outcome(stage, False, explain(results), results, {"part.stl": built.stl})
        return Outcome("pass", True, [], results, {"part.stl": built.stl})
