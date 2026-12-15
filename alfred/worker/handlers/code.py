"""Engineering capabilities. Configured onto the Zenbook, available anywhere.

Note the shape of every handler: read a lot, do the slow thing, return a
little. `code.test` may generate 4000 lines of pytest output; what goes back
to Alfred is "17 passed, 2 failed" plus the two failing test names. The full
log becomes an artifact he can ask for if he needs it.
"""

from __future__ import annotations

import asyncio
import re
import sys
from pathlib import Path
from urllib.request import url2pathname
from urllib.parse import urlparse

from alfred import llm
from alfred.contracts import Task, TaskResult
from alfred.worker.handlers import fail, handler, ok, refuse


DEFAULT_TEST = "python -m pytest -q"


def _inside(path: Path, root: Path) -> bool:
    try:
        path.relative_to(root)
        return True
    except ValueError:
        return False


def needs_owner_ok(inputs: dict, artifact_dir: str | None) -> str | None:
    """Why this code.test needs the owner's OK, or None when it's the plain
    case: the default test run on code he has just written in his own
    scratch folder. Any other command, or any other folder, can change
    anything on the machine, so it waits for Approve like an OS change."""
    command = " ".join(str(inputs.get("command") or DEFAULT_TEST).split())
    if command != DEFAULT_TEST:
        return f"run `{command}`"
    workdir = inputs.get("workdir")
    if workdir:
        try:
            root = Path(str(artifact_dir or "")).expanduser().resolve()
            folder = Path(str(workdir)).expanduser().resolve()
        except (OSError, RuntimeError):
            return f"run the tests in {workdir}"
        if not artifact_dir or not _inside(folder, root):
            return f"run the tests in {workdir}"
    return None


def describe_test(inputs: dict) -> str:
    """The sentence on the approval card."""
    command = " ".join(str(inputs.get("command") or DEFAULT_TEST).split())
    where = inputs.get("workdir") or "the folder of the code he just wrote"
    return f"Run `{command[:200]}` in {where}"


def _artifact_path(cfg: dict, task: Task, name: str) -> Path:
    directory = Path(cfg["core"]["artifact_dir"]) / task.id
    directory.mkdir(parents=True, exist_ok=True)
    return directory / name


@handler("code.write")
async def code_write(task: Task, cfg: dict) -> TaskResult:
    context = "\n".join(f"- {k}: {v}" for k, v in task.inputs.items())
    prompt = (
        f"Write {task.inputs.get('language', 'Python')} code for this task.\n\n"
        f"Task: {task.prompt}\n\n"
        f"Context:\n{context}\n\n"
        "Return only the code, no prose, no fences."
    )
    code = await llm.complete(prompt, cfg, model=cfg["worker"].get("code_model"))
    code = re.sub(r"^```[a-z]*\n|```$", "", code.strip(), flags=re.MULTILINE)

    filename = task.inputs.get("filename", "generated.py")
    path = _artifact_path(cfg, task, filename)
    path.write_text(code)

    lines = code.count("\n") + 1
    return ok(
        task,
        summary=f"Wrote {path} ({lines} lines). Untested.",
        artifacts=[path.as_uri()],
        data={"lines": lines, "language": task.inputs.get("language", "python")},
    )


@handler("code.test")
async def code_test(task: Task, cfg: dict) -> TaskResult:
    """Mechanical verification. No model involved, so no opinion involved.

    This is the handler that makes Alfred's "verify results" step real rather
    than one language model vouching for another.
    """
    reason = needs_owner_ok(task.inputs, (cfg.get("core") or {}).get("artifact_dir"))
    if reason and not task.inputs.get("_approved"):
        return refuse(
            task,
            f"code.test would {reason} without the owner's approval; this task "
            "should have been parked as a pending change, not dispatched",
        )
    workdir = task.inputs.get("workdir")
    # The usual case: testing what an upstream code.write just produced. Its
    # artifacts arrive as file URIs, and the planner cannot know that path in
    # advance, so the test runs where the code actually landed.
    produced = [Path(url2pathname(urlparse(u).path)) for u in task.artifacts
                if u.startswith("file:")]
    if produced and not (workdir and any(p.parent == Path(workdir).resolve()
                                         for p in produced)):
        workdir = str(produced[0].parent)
    if not workdir or not Path(workdir).is_dir():
        return refuse(task, f"workdir not found: {workdir!r}")

    command = task.inputs.get("command") or DEFAULT_TEST
    feed = str(task.inputs.get("stdin") or "")
    proc = await asyncio.create_subprocess_shell(
        command,
        cwd=workdir,
        stdin=asyncio.subprocess.PIPE,
        stdout=asyncio.subprocess.PIPE,
        stderr=asyncio.subprocess.STDOUT,
    )
    try:
        raw, _ = await asyncio.wait_for(
            proc.communicate(feed.encode()), timeout=min(task.timeout_s, 600))
    except asyncio.TimeoutError:
        proc.kill()
        await proc.wait()
        return fail(task, f"`{command}` did not finish within {min(task.timeout_s, 600)}s "
                          "(waiting for input, or an infinite loop?)")
    output = raw.decode(errors="replace")

    log_path = _artifact_path(cfg, task, "test-output.log")
    log_path.write_text(output)

    tail = "\n".join(output.strip().splitlines()[-3:])
    failures = re.findall(r"^(FAILED|ERROR) (\S+)", output, flags=re.MULTILINE)
    status = "ok" if proc.returncode == 0 else "error"

    result = TaskResult(
        task_id=task.id,
        worker_id="",
        status=status,
        summary=(
            f"`{command}` exited {proc.returncode}. {tail}"
            + (f" Failing: {', '.join(n for _, n in failures[:5])}" if failures else "")
        ),
        artifacts=[log_path.as_uri()],
        data={"exit_code": proc.returncode, "failures": [n for _, n in failures]},
    )
    if status == "error":
        result.error = f"tests failed (exit {proc.returncode})"
    return result


@handler("calc.engineering")
async def calc_engineering(task: Task, cfg: dict) -> TaskResult:
    """Numeric work, executed rather than predicted.

    The model writes a script; Python runs it. A language model asked for a
    torque figure will produce a confident number with no arithmetic behind
    it, which is exactly the failure mode you cannot afford in a design.
    """
    prompt = (
        f"Write a Python script that computes the answer to this and prints "
        f"clearly labelled results with units.\n\nTask: {task.prompt}\n\n"
        f"Given: {task.inputs}\n\n"
        "Use only the standard library and `math`. Show intermediate values. "
        "Return only the script."
    )
    script = await llm.complete(prompt, cfg)
    script = re.sub(r"^```[a-z]*\n|```$", "", script.strip(), flags=re.MULTILINE)
    path = _artifact_path(cfg, task, "calc.py")
    path.write_text(script)

    proc = await asyncio.create_subprocess_exec(
        sys.executable, str(path),
        stdout=asyncio.subprocess.PIPE, stderr=asyncio.subprocess.STDOUT,
    )
    raw, _ = await proc.communicate()
    output = raw.decode(errors="replace").strip()

    if proc.returncode != 0:
        return fail(task, f"calculation script failed:\n{output[-500:]}")
    return ok(
        task,
        summary=output[:1500],
        artifacts=[path.as_uri()],
        data={"exit_code": 0},
    )
