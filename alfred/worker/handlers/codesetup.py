"""code.setup: start a new Python project properly.

The project goes under <artifact_dir>/projects/<name>, never anywhere else,
so nothing outside Alfred's own folder is touched without the owner. A
virtual environment is made only when asked (it takes a while and some disk).
"""

from __future__ import annotations

import asyncio
import re
import shutil
import sys
from pathlib import Path

from alfred.contracts import Task, TaskResult
from alfred.worker.handlers import fail, handler, ok, refuse

GITIGNORE = """__pycache__/
*.pyc
.venv/
venv/
.env
*.egg-info/
dist/
build/
.pytest_cache/
"""


def slug(name: str) -> str:
    s = re.sub(r"[^a-z0-9]+", "-", (name or "").lower()).strip("-")
    return s[:50] or "project"


def make_project(root: Path, name: str) -> list[Path]:
    """Write the files. Refuses a folder that already has anything in it."""
    project = Path(root) / slug(name)
    if project.exists() and any(project.iterdir()):
        raise FileExistsError(f"{project} already has files in it")
    pkg = slug(name).replace("-", "_")
    if pkg[0].isdigit():
        pkg = "p_" + pkg
    files = {
        "README.md": (f"# {name.strip() or pkg}\n\nWhat it is: (one line)\n\n"
                      "## Run the tests\n\n    python -m unittest discover -s tests\n"),
        ".gitignore": GITIGNORE,
        "pyproject.toml": (f'[project]\nname = "{slug(name)}"\nversion = "0.1.0"\n'
                           'requires-python = ">=3.10"\ndependencies = []\n'),
        f"{pkg}/__init__.py": f'"""{name.strip() or pkg}."""\n\n__version__ = "0.1.0"\n',
        "tests/__init__.py": "",
        "tests/test_smoke.py": (f"import unittest\n\nimport {pkg}\n\n\n"
                                "class Smoke(unittest.TestCase):\n"
                                "    def test_it_imports(self):\n"
                                f"        self.assertEqual({pkg}.__version__, \"0.1.0\")\n\n\n"
                                "if __name__ == \"__main__\":\n    unittest.main()\n"),
    }
    written = []
    for rel, text in files.items():
        path = project / rel
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(text, encoding="utf-8")
        written.append(path)
    return written


async def _run(argv: list[str], cwd: Path, timeout: int = 300) -> tuple[int, str]:
    proc = await asyncio.create_subprocess_exec(*argv, cwd=str(cwd), stdout=asyncio.subprocess.PIPE,
                                                stderr=asyncio.subprocess.STDOUT)
    try:
        raw, _ = await asyncio.wait_for(proc.communicate(), timeout)
    except asyncio.TimeoutError:
        proc.kill()
        await proc.wait()
        return -1, "timed out"
    return proc.returncode, raw.decode(errors="replace")


@handler("code.setup")
async def code_setup(task: Task, cfg: dict) -> TaskResult:
    name = str(task.inputs.get("name") or "").strip()
    if not name:
        return refuse(task, "code.setup needs a project name in inputs.name")
    root = Path(cfg["core"]["artifact_dir"]) / "projects"
    try:
        written = make_project(root, name)
    except FileExistsError as exc:
        return refuse(task, str(exc))
    project = written[0].parent
    notes = []
    if shutil.which("git"):
        code, _ = await _run(["git", "init", "-q"], project)
        notes.append("git started" if code == 0 else "git init failed")
    else:
        notes.append("git isn't installed, so no repository yet")
    if task.inputs.get("venv"):
        code, out = await _run([sys.executable, "-m", "venv", ".venv"], project)
        notes.append("virtual environment made in .venv" if code == 0 else f"venv failed: {out[-200:]}")
    code, out = await _run([sys.executable, "-m", "unittest", "discover", "-s", "tests"], project, 120)
    if code != 0:
        return fail(task, f"made {project} but its first test failed: {out[-300:]}")
    return ok(task, summary=(f"Packs: code-setup. Started {project}: README, .gitignore, pyproject.toml, "
                             f"a package and a first test, which passes. {'; '.join(notes)}."),
              artifacts=[project.as_uri()],
              data={"project": str(project), "files": [str(p) for p in written], "smoke_passed": True})
