"""Flint's own helpers on a real code job.

The practice lab's crew, pointed at real work. All of them run on his own
model:

    planner   writes a short contract: the functions, what each takes and
              returns, and the awkward cases
    writer    writes the code from the job, the contract and the packs
    tester    writes his own tests from the job and the contract only; it
              never sees the code
    reviewer  reads the real failures and names the cause
    fixer     removes that cause (and changes course when a fix did nothing)
    security  a mechanical scan; a blocking finding fails the attempt

His own tests passing is his own opinion of his work. The job card says so:
it stays "unverified" until a real test suite passes.
"""

from __future__ import annotations

import ast
import importlib.util
import logging
import sys
import uuid
from dataclasses import dataclass, field
from pathlib import Path

from flint.cadlab.coding import _clean, run_tests
from flint.cadlab.crew import Crew, Outcome, Task as LabTask
from flint.cadlab.notebook import Notebook
from flint.skills.codescan import Finding, scan_code

log = logging.getLogger("flint.skills.helpers")

HELPERS = ["planner", "writer", "tester", "reviewer", "fixer", "security"]
NOTEBOOK = Path("~/.flint/skills/notebook").expanduser()

RULES = """You write Python 3. Write one complete module. Put the work in the functions
the plan names, with exactly those names and arguments. If the job is a program,
start it under `if __name__ == "__main__":` so that importing the module runs
nothing and never waits for input. Use only the standard library unless the job
names a package. Return only the code.
{guidance}"""

TESTER_RULES = """Write Python test functions, one check each, named test_something, using
plain assert with a helpful message. Import what you test with
`from solution import <name>`, using the names in the plan. Use only the standard
library. Don't touch the network, and only write files inside a
tempfile.TemporaryDirectory(). Cover normal cases and the awkward cases in the
plan. Return only the code."""

PLANNER = """You plan a small piece of Python before anyone writes it.

Job: {prompt}
{guidance}
Write the plan in under 15 lines:
- the function(s) to write: name, arguments, what each returns
- what happens with empty, missing, wrong or impossible input
- two or three concrete examples: input -> expected result
Return only the plan."""

IMPORT_CHECK = """import solution


def test_module_loads():
    assert solution is not None
"""


@dataclass
class JobReport:
    code: str
    passed_own: bool
    own_tests: int
    attempts: int
    security: list[Finding] = field(default_factory=list)
    helpers: list[str] = field(default_factory=list)
    contract: str = ""
    errors: list[str] = field(default_factory=list)


def _import_solution(tests: str) -> str:
    """Point his tests at the code. It is always saved as `solution`, but a
    small model often imports the job's own file name instead; the tests then
    never loaded, and he "fixed" code that had nothing wrong with it."""
    tree = ast.parse(tests)
    changed = False

    def unknown(name: str) -> bool:
        root = name.split(".")[0]
        if root == "solution" or root in sys.stdlib_module_names:
            return False
        return importlib.util.find_spec(root) is None

    for node in ast.walk(tree):
        if isinstance(node, ast.ImportFrom) and (node.level or unknown(node.module or "")):
            node.module, node.level, changed = "solution", 0, True
        elif isinstance(node, ast.Import):
            for alias in node.names:
                if "." not in alias.name and unknown(alias.name):
                    alias.asname = alias.asname or alias.name
                    alias.name, changed = "solution", True
    return ast.unparse(tree) if changed else tests


class JobTrack:
    """The crew's Track for a real job: his own tests, then the security scan."""

    name = "job-code"
    tester_rules = TESTER_RULES

    def __init__(self, workdir: Path, guidance: str = ""):
        self.workdir = Path(workdir)
        self.rules = RULES.format(guidance=guidance)
        self.last_tests = 0
        self.last_security: list[Finding] = []

    def tasks(self) -> list[LabTask]:
        return []

    def extract(self, text: str) -> tuple[str, str]:
        code = _clean(text)
        return (code, "") if code else ("", "the answer was empty")

    def extract_checks(self, text: str):
        code = _clean(text)
        if "def test_" not in code:
            return None, "no test_ functions"
        try:
            return _import_solution(code), ""
        except (SyntaxError, ValueError) as exc:
            return None, f"the tests don't parse: {exc}"

    async def run(self, task: LabTask, code: str, own_checks) -> Outcome:
        folder = self.workdir / "helpers" / uuid.uuid4().hex[:8]
        results = await run_tests(folder, code, own_checks or IMPORT_CHECK)
        self.last_tests = len(results) if own_checks else 0
        checks = [{"check": r["test"], "passed": r["ok"], "source": "own" if own_checks else "load",
                   "why": r.get("why", "")} for r in results]
        failed = [r for r in results if not r["ok"]]
        if failed:
            stage = "own" if own_checks else "load"
            return Outcome(stage, False, [f"{'your own test ' if own_checks else ''}{r['test']} failed: "
                                          f"{r['why']}\n{r.get('trace', '')}" for r in failed], checks)
        self.last_security = scan_code(code)
        blocks = [f for f in self.last_security if f.level == "block"]
        if blocks:
            return Outcome("security", False, [f"security check: {f}. Remove it." for f in blocks], checks)
        return Outcome("pass", True, [], checks)


async def run_helpers(prompt: str, ask, model: str, workdir: Path, notebook: Notebook | None = None,
                      guidance: str = "", budget: int = 3, log_line=lambda line: None) -> JobReport:
    """`ask(prompt, role) -> text` calls his own model."""
    notebook = notebook or Notebook(NOTEBOOK, Path(__file__).resolve().parent / "builtin")
    contract = _clean(await ask(PLANNER.format(prompt=prompt, guidance=guidance), "planner"))
    log_line("planner: wrote the plan" if contract else "planner: no plan")
    track = JobTrack(workdir, guidance)
    title = prompt.strip().splitlines()[0][:80] if prompt.strip() else "code job"
    brief = prompt.strip() + ("\n\nThe plan:\n" + contract if contract else "")
    crew = Crew(track, notebook, ask, model, budget=budget)
    result = await crew.solve(LabTask(f"job-{uuid.uuid4().hex[:6]}", title, brief), log=log_line)
    attempts = notebook.attempts(track.name)
    mine = [a for a in attempts if a.run == result.run]
    code = mine[-1].code if mine else ""
    own = track.last_tests
    return JobReport(code=code, passed_own=result.passed and own > 0, own_tests=own,
                     attempts=result.attempts, security=track.last_security if result.passed else
                     scan_code(code), helpers=list(HELPERS), contract=contract,
                     errors=[] if result.passed else result.errors)
