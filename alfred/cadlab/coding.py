"""The coding track: hard problems, judged by hidden tests.

Each challenge is a folder under training/coding/<id>/:

    task.json        title, brief, the function(s) to write
    hidden_test.py   test_* functions the model never sees

The model's own tester writes its own tests from the brief; those run first
and their failures are shown in full. The hidden tests run last and only
their names and assertion messages come back, never their source, so a pass
can't be faked by reading the answers.

Code runs the way code.test already runs Alfred's code: plain Python in his
own scratch folder (`python -I`, so nothing is picked up from the folder),
in its own process, with a time limit.
"""

from __future__ import annotations

import asyncio
import json
import re
import sys
import uuid
from pathlib import Path

from alfred.cadlab.crew import Outcome, Task

CHALLENGES = Path(__file__).resolve().parents[2] / "training" / "coding"
TIME_LIMIT_S = 30

RULES = """You write Python 3. Write one complete module that defines exactly the
function(s) the task asks for, with those names and arguments. Use only the
standard library. No input(), no printing, no files, no network. Put any helper
functions in the same module. Return only the code."""

TESTER_RULES = """Write Python test functions, one check each, named test_something, using
plain assert with a helpful message. Import what you test with
`from solution import <name>`. Use only the standard library. Cover the normal
cases and the awkward edge cases the brief mentions. Return only the code."""

# Runs one test file against solution.py and reports each test as it ends,
# so a test that hangs costs only itself: the run is restarted past it.
RUNNER = r"""
import json, sys, traceback, importlib.util
sys.path.insert(0, sys.argv[1])
skip = set(json.loads(sys.argv[3]))
spec = importlib.util.spec_from_file_location("tests_under_run", sys.argv[2])
try:
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
except Exception:
    print("LAB_TEST:" + json.dumps({"test": "(loading)", "ok": False,
          "why": traceback.format_exc().strip().splitlines()[-1][:600],
          "trace": traceback.format_exc()[-1500:]}), flush=True)
    sys.exit(0)
for name in sorted(n for n in dir(mod) if n.startswith("test_") and callable(getattr(mod, n))):
    if name in skip:
        continue
    print("LAB_START:" + name, flush=True)
    try:
        getattr(mod, name)()
        row = {"test": name, "ok": True}
    except AssertionError as exc:
        row = {"test": name, "ok": False, "why": ("AssertionError: " + str(exc))[:600],
               "trace": traceback.format_exc()[-1500:]}
    except Exception as exc:
        row = {"test": name, "ok": False, "why": f"{type(exc).__name__}: {exc}"[:600],
               "trace": traceback.format_exc()[-1500:]}
    print("LAB_TEST:" + json.dumps(row), flush=True)
print("LAB_DONE", flush=True)
"""


def _clean(text: str) -> str:
    match = re.search(r"```(?:python)?\s*\n(.*?)```", text or "", re.S)
    return (match.group(1) if match else (text or "")).strip()


async def _launch(folder: Path, test_file: Path, skip: list[str], timeout: int) -> tuple[str, bool]:
    runner = folder / "_runner.py"
    proc = await asyncio.create_subprocess_exec(
        sys.executable, "-I", str(runner), str(folder), str(test_file), json.dumps(skip),
        cwd=str(folder), stdout=asyncio.subprocess.PIPE, stderr=asyncio.subprocess.STDOUT)
    chunks: list[bytes] = []

    async def read():
        while True:
            line = await proc.stdout.readline()
            if not line:
                break
            chunks.append(line)

    try:
        await asyncio.wait_for(read(), timeout)
        await proc.wait()
        return b"".join(chunks).decode(errors="replace"), False
    except asyncio.TimeoutError:
        proc.kill()
        await proc.wait()
        return b"".join(chunks).decode(errors="replace"), True


async def run_tests(folder: Path, solution: str, tests: str, timeout: int = TIME_LIMIT_S) -> list[dict]:
    """Every test's result. `timeout` is per test: one that runs past it is
    reported as too slow and the others still run."""
    folder.mkdir(parents=True, exist_ok=True)
    (folder / "solution.py").write_text(solution, encoding="utf-8")
    test_file = folder / f"t_{uuid.uuid4().hex[:6]}.py"
    test_file.write_text(tests, encoding="utf-8")
    (folder / "_runner.py").write_text(RUNNER, encoding="utf-8")
    results: list[dict] = []
    try:
        for _ in range(64):
            done = [r["test"] for r in results]
            text, timed_out = await _launch(folder, test_file, done, timeout)
            started = None
            for line in text.splitlines():
                if line.startswith("LAB_START:"):
                    started = line[len("LAB_START:"):].strip()
                elif line.startswith("LAB_TEST:"):
                    row = json.loads(line[len("LAB_TEST:"):])
                    results.append(row)
                    started = None
            if "LAB_DONE" in text or any(r["test"] == "(loading)" for r in results):
                break
            if timed_out and started:
                results.append({"test": started, "ok": False,
                                "why": f"took longer than {timeout} s (an endless loop, or far too slow)"})
                continue
            if timed_out:
                results.append({"test": "(loading)", "ok": False,
                                "why": f"took longer than {timeout} s before any test started"})
                break
            results.append({"test": "(all)", "ok": False,
                            "why": "the tests stopped early: " + text.strip()[-400:]})
            break
    finally:
        test_file.unlink(missing_ok=True)
    return results or [{"test": "(all)", "ok": False, "why": "no tests ran"}]


class CodingTrack:
    name = "coding"
    rules = RULES
    tester_rules = TESTER_RULES

    def __init__(self, scratch: str | Path, folder: Path = CHALLENGES):
        self.scratch = Path(scratch).expanduser()
        self.folder = Path(folder)

    def order(self) -> list[str]:
        index = self.folder / "order.json"
        return json.loads(index.read_text(encoding="utf-8"))

    def tasks(self) -> list[Task]:
        out = []
        for cid in self.order():
            meta = json.loads((self.folder / cid / "task.json").read_text(encoding="utf-8"))
            out.append(Task(cid, meta["title"], meta["brief"]))
        return out

    def extract(self, text: str) -> tuple[str, str]:
        code = _clean(text)
        if not code:
            return "", "the answer was empty"
        try:
            compile(code, "solution.py", "exec")
        except SyntaxError as exc:
            return code, ""   # let it run: the real SyntaxError is the better teacher
        return code, ""

    def extract_checks(self, text: str):
        code = _clean(text)
        if "def test_" not in code:
            return None, "no test_ functions"
        try:
            compile(code, "own_test.py", "exec")
        except SyntaxError as exc:
            return None, f"the tests don't parse: {exc}"
        return code, ""

    async def run(self, task: Task, code: str, own_checks) -> Outcome:
        folder = self.scratch / "coding" / task.id / uuid.uuid4().hex[:8]
        checks: list[dict] = []
        if own_checks:
            own = await run_tests(folder, code, own_checks)
            checks += [{"check": r["test"], "passed": r["ok"], "source": "own", "why": r.get("why", "")}
                       for r in own]
            failed = [r for r in own if not r["ok"]]
            if failed:
                return Outcome("own", False, [f"your own test {r['test']} failed: {r['why']}\n{r.get('trace', '')}"
                                              for r in failed], checks)
        hidden = (self.folder / task.id / "hidden_test.py").read_text(encoding="utf-8")
        results = await run_tests(folder, code, hidden)
        checks += [{"check": r["test"], "passed": r["ok"], "source": "course", "why": r.get("why", "")}
                   for r in results]
        failed = [r for r in results if not r["ok"]]
        if failed:
            # Names and messages only: the hidden tests' source stays hidden.
            return Outcome("test", False, [f"hidden test {r['test']} failed: {r['why']}" for r in failed],
                           checks)
        return Outcome("pass", True, [], checks)
