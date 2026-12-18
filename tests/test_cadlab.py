"""The practice lab, tested without Onshape and without a model."""

import asyncio
import json
import tempfile
import unittest
from pathlib import Path

from alfred.cadlab import stl
from alfred.cadlab.cad import CadTrack, grade, load_ladder
from alfred.cadlab.coding import CodingTrack, run_tests
from alfred.cadlab.crew import Crew, Outcome, Task
from alfred.cadlab.link import Built, OnshapeLink, fs_value
from alfred.cadlab.notebook import Attempt, Lesson, Notebook

ROOT = Path(__file__).resolve().parents[1]
REF = ROOT / "tests" / "cadlab_reference"
SEEDS = ROOT / "training"


def block(x=40, y=30, z=10):
    return stl.box((0, 0, 0), (x, y, z))


class MeshTests(unittest.TestCase):
    def test_box_measures(self):
        mesh = block()
        self.assertAlmostEqual(mesh.volume(), 12000, places=3)
        self.assertEqual(mesh.open_edges(), 0)
        self.assertEqual(mesh.shells(), 1)
        self.assertEqual(mesh.size(), (40, 30, 10))
        self.assertTrue(mesh.contains((20, 15, 5)))
        self.assertFalse(mesh.contains((50, 15, 5)))

    def test_binary_round_trip_and_two_pieces(self):
        two = stl.Mesh(block().triangles + stl.box((60, 0, 0), (70, 10, 10)).triangles)
        back = stl.read(stl.write_binary(two))
        self.assertEqual(back.shells(), 2)
        self.assertAlmostEqual(back.volume(), 13000, delta=1)

    def test_ascii(self):
        lines = ["solid t"]
        for a, b, c in block().triangles:
            lines += ["facet normal 0 0 0", "outer loop"]
            lines += [f"vertex {v[0]} {v[1]} {v[2]}" for v in (a, b, c)]
            lines += ["endloop", "endfacet"]
        lines.append("endsolid t")
        self.assertAlmostEqual(stl.read("\n".join(lines).encode()).volume(), 12000, places=3)

    def test_open_mesh_is_caught(self):
        broken = stl.Mesh(block().triangles[:-1])
        self.assertGreater(broken.open_edges(), 0)

    def test_garbage_is_refused(self):
        with self.assertRaises(ValueError):
            stl.read(b"not a mesh at all")


class GradeTests(unittest.TestCase):
    def setUp(self):
        self.rungs = {r["id"]: r["checks"] for r in load_ladder()["rungs"]}

    def test_block_passes_block_rung_wherever_it_sits(self):
        results = grade(block().moved((100, -50, 7)), self.rungs["block"])
        self.assertTrue(all(r["passed"] for r in results), results)

    def test_block_fails_the_hole_rung(self):
        failed = [r["check"] for r in grade(block(), self.rungs["block-hole"]) if not r["passed"]]
        self.assertTrue(any("empty at" in name for name in failed))
        self.assertIn("volume", failed)

    def test_own_checks_are_marked_own(self):
        results = grade(block(), self.rungs["block"], {"inside": [[45, 15, 5]], "outside": []})
        own = [r for r in results if r["source"] == "own"]
        self.assertEqual(len(own), 1)
        self.assertFalse(own[0]["passed"])

    def test_every_rung_is_well_formed(self):
        ladder = load_ladder()
        self.assertEqual(ladder["rungs"][2]["id"], "phone-stand")
        for rung in ladder["rungs"]:
            self.assertTrue(rung["brief"] and rung["title"])
            self.assertIn("volume_mm3", rung["checks"])


class NotebookTests(unittest.TestCase):
    def setUp(self):
        self.dir = tempfile.TemporaryDirectory()
        self.nb = Notebook(self.dir.name, SEEDS)

    def tearDown(self):
        self.dir.cleanup()

    def test_seeds_load_and_pick_by_error(self):
        picked = self.nb.pick("onshape", "block-hole", "hole radius diameter")
        self.assertTrue(picked)
        self.assertIn("seed-fs-radius", [l.id for l in picked])
        self.assertTrue(all(l.track == "onshape" for l in picked))

    def test_own_lesson_and_proving_it(self):
        lesson = self.nb.add_lesson(Lesson(id="", track="coding", title="Wrap angles", advice="use remainder",
                                           tags=["angle"], source="own"))
        self.nb.record(Attempt("coding", "ik2", "m", "r1", 1, "writer", "code", "pass", True,
                               lessons=[lesson.id]))
        again = {l.id: l for l in self.nb.lessons("coding")}[lesson.id]
        self.assertTrue(again.proven)
        self.assertEqual(again.source, "own")

    def test_bad_source_refused(self):
        with self.assertRaises(ValueError):
            self.nb.add_lesson(Lesson(id="", track="coding", title="t", advice="a", source="magic"))

    def test_unlocking_needs_consecutive_passes(self):
        order = ["a", "b", "c"]
        self.assertEqual(self.nb.unlocked("coding", order, "m", 2), ["a"])
        for run, ok in (("r1", True), ("r2", True)):
            self.nb.record(Attempt("coding", "a", "m", run, 1, "writer", "x", "pass" if ok else "test", ok))
        self.assertEqual(self.nb.unlocked("coding", order, "m", 2), ["a", "b"])
        self.assertEqual(self.nb.unlocked("coding", order, "other-model", 2), ["a"])

    def test_training_set_has_solve_and_repair(self):
        self.nb.record(Attempt("coding", "a", "m", "r1", 1, "writer", "bad", "test", False, errors=["boom"]))
        self.nb.record(Attempt("coding", "a", "m", "r1", 2, "fixer", "good", "pass", True))
        rows = self.nb.training_set("coding", {"a": "do a"})
        kinds = sorted(r["kind"] for r in rows)
        self.assertEqual(kinds, ["repair", "solve"])
        solve = next(r for r in rows if r["kind"] == "solve")
        self.assertEqual(solve["messages"][1]["content"], "good")

    def test_a_broken_line_does_not_hide_the_rest(self):
        self.nb.record(Attempt("coding", "a", "m", "r1", 1, "writer", "x", "pass", True))
        with open(Path(self.dir.name) / "attempts.jsonl", "a", encoding="utf-8") as fh:
            fh.write("{not json\n")
        self.nb.record(Attempt("coding", "a", "m", "r2", 1, "writer", "x", "pass", True))
        self.assertEqual(len(self.nb.attempts("coding")), 2)


class CodingTrackTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        self.dir = tempfile.TemporaryDirectory()
        self.track = CodingTrack(self.dir.name)

    async def asyncTearDown(self):
        self.dir.cleanup()

    def task(self, cid):
        return next(t for t in self.track.tasks() if t.id == cid)

    async def test_reference_answers_pass_every_hidden_test(self):
        names = {"ik2": "ik2", "expr": "expr", "grid-path": "grid_path", "regex": "regex",
                 "arm-path": "arm_path"}
        self.assertEqual(self.track.order(), list(names))
        for cid, mod in names.items():
            out = await self.track.run(self.task(cid), (REF / f"{mod}.py").read_text(encoding="utf-8"), None)
            self.assertTrue(out.passed, f"{cid}: {out.errors}")

    async def test_cheating_with_eval_and_re_fails(self):
        out = await self.track.run(self.task("expr"), "def evaluate(e):\n    return float(eval(e))\n", None)
        self.assertFalse(out.passed)
        out = await self.track.run(self.task("regex"),
                                   "import re\ndef full_match(p, t):\n    return re.fullmatch(p, t) is not None\n",
                                   None)
        self.assertFalse(out.passed)
        self.assertTrue(any("re module" in e for e in out.errors))

    async def test_hidden_source_never_shown(self):
        out = await self.track.run(self.task("ik2"), "def solve_ik(l1, l2, x, y):\n    return []\n", None)
        self.assertFalse(out.passed)
        hidden = (ROOT / "training" / "coding" / "ik2" / "hidden_test.py").read_text(encoding="utf-8")
        for line in hidden.splitlines():
            if "rng.uniform" in line:
                self.assertFalse(any(line.strip() in e for e in out.errors))
        self.assertTrue(all(e.startswith("hidden test ") for e in out.errors))

    async def test_own_tests_run_first_and_show_trace(self):
        own = "from solution import solve_ik\n\ndef test_far():\n    assert solve_ik(1, 1, 9, 9) == [], 'far is empty'\n"
        out = await self.track.run(self.task("ik2"), "def solve_ik(l1, l2, x, y):\n    return [1]\n", own)
        self.assertEqual(out.stage, "own")
        self.assertIn("far is empty", out.errors[0])

    async def test_endless_loop_is_stopped(self):
        res = await run_tests(Path(self.dir.name) / "loop", "def f():\n    pass\n",
                              "import solution\ndef test_x():\n    while True:\n        pass\n", timeout=2)
        self.assertFalse(res[0]["ok"])
        self.assertIn("longer than", res[0]["why"])


class FakeTrack:
    name = "coding"
    rules = "rules"
    tester_rules = "tester rules"

    def __init__(self):
        self.seen = []

    def tasks(self):
        return [Task("t", "Title", "Brief")]

    def extract(self, text):
        return text.strip(), ""

    def extract_checks(self, text):
        return ("checks" if "def test_" in text else None), ""

    async def run(self, task, code, own):
        self.seen.append((code, own))
        if code == "good":
            return Outcome("pass", True)
        return Outcome("test", False, ["hidden test test_x failed: AssertionError: wrong"])


class CrewTests(unittest.IsolatedAsyncioTestCase):
    async def test_writer_fails_reviewer_diagnoses_fixer_fixes_and_he_writes_a_lesson(self):
        prompts = []

        async def ask(prompt, role):
            prompts.append(role)
            return {"tester": "def test_a(): pass", "writer": "bad",
                    "reviewer": ('{"title": "Check the edge", "advice": "Handle the empty case first.", '
                                 '"tags": ["edge"]}' if "lesson" in prompt.lower() and "finished" in prompt
                                 else '{"cause": "missed the edge", "fix": "handle it"}'),
                    "fixer": "good"}[role]

        with tempfile.TemporaryDirectory() as d:
            nb = Notebook(d, SEEDS)
            track = FakeTrack()
            result = await Crew(track, nb, ask, "model-x", budget=4).solve(track.tasks()[0])
            self.assertTrue(result.passed)
            self.assertEqual(result.attempts, 2)
            self.assertEqual(prompts[:2], ["tester", "writer"])
            self.assertIn("fixer", prompts)
            self.assertEqual(track.seen[0][1], "checks")
            tries = nb.attempts("coding")
            self.assertEqual([t.role for t in tries], ["writer", "fixer"])
            self.assertEqual(tries[0].notes, "missed the edge")
            self.assertEqual(result.lesson.source, "own")
            self.assertEqual(tries[0].model, "model-x")

    async def test_budget_runs_out(self):
        async def ask(prompt, role):
            return "bad" if role in ("writer", "fixer") else "{}"

        with tempfile.TemporaryDirectory() as d:
            track = FakeTrack()
            result = await Crew(track, Notebook(d, SEEDS), ask, "m", budget=3, use_tester=False
                                ).solve(track.tasks()[0])
            self.assertFalse(result.passed)
            self.assertEqual(result.attempts, 3)


class StuckTrack(FakeTrack):
    """Fails the same way every time, except that 'other' fails differently."""

    async def run(self, task, code, own):
        self.seen.append((code, own))
        if code == "other":
            return Outcome("test", False, ["hidden test test_y failed: AssertionError: different"])
        return Outcome("test", False, [f"hidden test test_x failed: in C:\\scratch\\{len(self.seen)}abcdef\\x.py"])


class StuckTests(unittest.IsolatedAsyncioTestCase):
    async def run_crew(self, fixes, budget=4):
        prompts = []
        fixes = list(fixes)
        causes = iter(["cause A", "cause B", "cause C", "cause D", "cause E"])

        async def ask(prompt, role):
            prompts.append((role, prompt))
            if role == "writer":
                return "same"
            if role == "fixer":
                return fixes.pop(0)
            if "finished a practice task" in prompt:
                return "{}"
            return json.dumps({"cause": next(causes), "fix": "change it"})

        with tempfile.TemporaryDirectory() as d:
            nb = Notebook(d, SEEDS)
            lines = []
            await Crew(StuckTrack(), nb, ask, "m", budget=budget, use_tester=False
                       ).solve(StuckTrack().tasks()[0], log=lines.append)
            return prompts, lines, nb.attempts("coding")

    async def test_repeat_warns_the_reviewer_and_then_restarts_the_fixer(self):
        prompts, lines, tries = await self.run_crew(["same", "changed", "x"])
        reviews = [p for r, p in prompts if r == "reviewer" and "review a failed attempt" in p]
        fixes = [p for r, p in prompts if r == "fixer"]
        self.assertNotIn("WARNING", reviews[0])
        self.assertIn("same failure as the previous attempt", reviews[1])
        self.assertIn("- cause A", reviews[1])
        self.assertIn("- cause B", reviews[2])
        self.assertNotIn("WARNING", fixes[0])
        self.assertIn("did not change the result", fixes[1])
        self.assertIn("exactly the same code", fixes[1])
        self.assertIn("from scratch", fixes[2])
        self.assertNotIn("exactly the same code", fixes[2])
        self.assertTrue(any("changing course" in l for l in lines))
        self.assertTrue(tries[1].notes.startswith("[same failure again x2]"))

    async def test_a_different_failure_resets_the_count(self):
        prompts, _, _ = await self.run_crew(["other", "same"], budget=3)
        reviews = [p for r, p in prompts if r == "reviewer" and "review a failed attempt" in p]
        self.assertTrue(all("WARNING" not in p for p in reviews))


class FakeOnshape:
    """Answers like Onshape would, for the calls the link makes."""

    def __init__(self, status="OK", compile_error=None, solids=1, mesh=None):
        self.status, self.compile_error, self.solids = status, compile_error, solids
        self.mesh = mesh or block()
        self.calls = []

    def __call__(self, method, path, body=None, raw=False):
        self.calls.append((method, path, body))
        if method == "POST" and path.endswith("/partstudios/d/D/w/W"):
            return {"id": "PS"}
        if method == "POST" and path.endswith("/featurestudios/d/D/w/W"):
            return {"id": "FS"}
        if method == "GET" and path.endswith("/e/PS/features"):
            return {"libraryVersion": 2700}
        if path.endswith("/e/FS") and method == "GET":
            return {"serializationVersion": "1.2", "sourceMicroversion": "mv0"}
        if path.endswith("/e/FS") and method == "POST":
            notices = [{"level": "ERROR", "message": self.compile_error}] if self.compile_error else []
            return {"notices": notices}
        if path.endswith("/featurespecs"):
            return {"featureSpecs": [] if self.compile_error else [{"featureType": "alfredPart"}]}
        if path.endswith("/currentmicroversion"):
            return {"microversion": "mv1"}
        if path.endswith("/e/PS/features") and method == "POST":
            return {"feature": {"featureId": "F1"}, "featureState": {"featureStatus": self.status}}
        if path.endswith("/featurescript"):
            if "getFeatureError" in body["script"]:
                return {"result": {"btType": "BTFSValueString", "value": "CUBOID_ZERO_SIZE"}}
            return {"result": {"btType": "BTFSValueMap", "value": [
                {"key": {"value": "solids"}, "value": {"btType": "BTFSValueNumber", "value": self.solids}},
                {"key": {"value": "volume_mm3"}, "value": {"value": 12000.0}}]}}
        if "/stl" in path:
            return stl.write_binary(self.mesh)
        if method == "DELETE":
            return {}
        raise AssertionError(f"unexpected call {method} {path}")


class LinkTests(unittest.IsolatedAsyncioTestCase):
    async def make(self, **kw):
        fake = FakeOnshape(**kw)
        link = OnshapeLink("D", "W", call=fake)
        await link.setup("t")
        return link, fake

    async def test_good_build(self):
        link, fake = await self.make()
        built = await link.build('fCuboid(context, id + "a", {});')
        self.assertTrue(built.ok, built.errors)
        self.assertEqual(built.measure["solids"], 1)
        source = next(b for m, p, b in fake.calls if p.endswith("/e/FS") and m == "POST")["contents"]
        self.assertTrue(source.startswith("FeatureScript 2700;"))
        self.assertIn('version : "2700.0"', source)
        added = next(b for m, p, b in fake.calls if p.endswith("/e/PS/features") and m == "POST")
        self.assertEqual(added["feature"]["namespace"], "eFS::mmv1")

    async def test_compile_error_comes_back_verbatim(self):
        link, _ = await self.make(compile_error="line 3: unknown function fCube")
        built = await link.build("fCube(context);")
        self.assertEqual(built.stage, "compile")
        self.assertIn("fCube", built.errors[0])

    async def test_rebuild_error_names_the_reason(self):
        link, _ = await self.make(status="ERROR")
        built = await link.build("x(context);")
        self.assertEqual(built.stage, "rebuild")
        self.assertIn("CUBOID_ZERO_SIZE", built.errors[0])

    async def test_second_try_replaces_the_first(self):
        link, fake = await self.make()
        await link.build("a(context);")
        await link.build("b(context);")
        self.assertTrue(any(m == "DELETE" and p.endswith("/featureid/F1") for m, p, _ in fake.calls))

    def test_needs_a_training_document(self):
        with self.assertRaises(ValueError):
            OnshapeLink("", "")

    def test_fs_value_unwraps_nested(self):
        data = {"btType": "BTFSValueMap", "value": [
            {"key": {"value": "min"}, "value": {"btType": "BTFSValueArray",
                                                "value": [{"value": 1.0}, {"value": 2.0}]}}]}
        self.assertEqual(fs_value(data), {"min": [1.0, 2.0]})


class CadTrackTests(unittest.IsolatedAsyncioTestCase):
    async def test_block_passes_and_hole_rung_fails_with_reasons(self):
        track = CadTrack(OnshapeLink("D", "W", call=FakeOnshape()))
        tasks = {t.id: t for t in track.tasks()}
        out = await track.run(tasks["block"], 'fCuboid(context, id + "a", {});', None)
        self.assertTrue(out.passed, out.errors)
        self.assertIn("part.stl", out.artifacts)
        out = await track.run(tasks["block-hole"], 'fCuboid(context, id + "a", {});', None)
        self.assertFalse(out.passed)
        self.assertTrue(any("empty at" in e for e in out.errors))

    def test_extract_refuses_the_wrapper(self):
        track = CadTrack(OnshapeLink("D", "W", call=FakeOnshape()))
        code, problem = track.extract("FeatureScript 2700;\nimport(path : \"x\");")
        self.assertEqual(code, "")
        self.assertIn("only the statements", problem)
        code, problem = track.extract('```\nfCuboid(context, id + "a", {});\n```')
        self.assertEqual(problem, "")
        self.assertNotIn("```", code)

    def test_tester_points_are_parsed(self):
        track = CadTrack(OnshapeLink("D", "W", call=FakeOnshape()))
        checks, problem = track.extract_checks('{"inside": [[1, 2, 3], "bad"], "outside": [[4, 5, 6]]}')
        self.assertEqual(checks, {"inside": [[1, 2, 3]], "outside": [[4, 5, 6]]})


if __name__ == "__main__":
    unittest.main()
