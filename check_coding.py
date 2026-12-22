"""How well, and how fast, does Alfred write code?

    python check_coding.py                                  # the rented GPU
    python check_coding.py --compare configs/desktop.toml   # raced against this PC
    python check_coding.py --code-model qwen3.8:27b-q8_0    # try another model for code
    python check_coding.py --tasks expr regex               # only some of them

Five hard problems from training/coding, written the way Alfred writes any
code: his planner, tester and reviewer, up to three attempts. Then hidden tests
he never sees decide whether it works. Nothing is learned from a run, so it can
be repeated, and the code he wrote is kept for you to look at.

With --compare both sides run at the same time. That is fair only while they
are different machines, so close anything else that is using this PC's GPU.
"""

from __future__ import annotations

import argparse
import asyncio
import copy
import tempfile
import time
from pathlib import Path

from alfred import llm
from alfred.cadlab.coding import CHALLENGES, CodingTrack, run_tests
from alfred.config import load
from alfred.contracts import Task
from alfred.worker.handlers.code import code_write


async def one(cfg: dict, problem, folder: Path) -> dict:
    """One problem: seconds, tokens a second, and hidden tests passed."""
    core = cfg["core"]
    model = cfg["worker"].get("code_model") or core["model"]
    before, started = llm.written(core, model), time.monotonic()
    try:
        done = await code_write(Task(
            capability="code.write", prompt=f"{problem.title}\n\n{problem.brief}",
            inputs={"language": "Python", "filename": "solution.py"}), cfg)
        code = Path(core["artifact_dir"], done.task_id, "solution.py")
        text, why = (code.read_text(encoding="utf-8"), "") if code.exists() else ("", done.error or done.summary)
    except (llm.ModelUnavailable, RuntimeError, OSError) as exc:
        text, why = "", str(exc)
    took = time.monotonic() - started
    tokens, writing = (b - a for a, b in zip(before, llm.written(core, model)))
    hidden = (CHALLENGES / problem.id / "hidden_test.py").read_text(encoding="utf-8")
    results = await run_tests(folder / problem.id, text, hidden) if text else []
    return {"id": problem.id, "title": problem.title, "seconds": took, "tokens": tokens,
            "tokens_per_s": tokens / writing if writing else 0.0,
            "passed": sum(r["ok"] for r in results), "tests": len(results),
            "works": bool(results) and all(r["ok"] for r in results),
            "why": why or next((f"{r['test']}: {r['why']}" for r in results if not r["ok"]), "")}


async def side(name: str, cfg: dict, problems: list, folder: Path) -> list[dict]:
    cfg = copy.deepcopy(cfg)
    # Its own folder and an empty notebook: nothing carries over between runs
    # or reaches the lessons Alfred really uses.
    cfg["core"]["artifact_dir"] = str(folder / "work")
    cfg["skills"] = {**(cfg.get("skills") or {}), "notebook": str(folder / "notebook")}
    rows = []
    for problem in problems:
        row = await one(cfg, problem, folder)
        rows.append(row)
        print(f"{name:<10} {row['title'][:44]:<44} {said(row)}", flush=True)
    return rows


def said(row: dict) -> str:
    verdict = "WORKS" if row["works"] else "FAILS"
    line = (f"{verdict}  {row['passed']}/{row['tests']} hidden tests, {row['seconds']:.0f} s, "
            f"{row['tokens_per_s']:.1f} tokens a second")
    return line if row["works"] else f"{line}\n{'':<11}{row['why'].splitlines()[0][:150] if row['why'] else ''}"


def total(name: str, model: str, rows: list[dict]) -> str:
    return (f"{name}: {model} wrote {sum(r['works'] for r in rows)} of {len(rows)} programs that "
            f"fully work, in {sum(r['seconds'] for r in rows) / 60:.1f} minutes")


async def race(sides: list[tuple[str, dict]], problems: list, folder: Path) -> list[list[dict]]:
    return await asyncio.gather(*(
        side(name, cfg, problems, folder / name.replace(" ", "-").lower()) for name, cfg in sides))


def main(argv: list[str] | None = None) -> int:
    every = {p.id: p for p in CodingTrack(".").tasks()}
    ap = argparse.ArgumentParser(description="Alfred's timed coding test")
    ap.add_argument("--config", default="configs/hybrid.toml")
    ap.add_argument("--compare", metavar="CONFIG", help="run this config's model as well")
    ap.add_argument("--code-model", help="write the code with this model (it must be pulled)")
    ap.add_argument("--tasks", nargs="+", choices=list(every), default=list(every))
    args = ap.parse_args(argv)

    cfg = load(args.config)
    if args.code_model:
        cfg["worker"].update(code_model=args.code_model, code_think=False)
    sides = [("Hybrid", cfg)]
    if args.compare:
        sides.append(("This PC", load(args.compare)))
    folder = Path(tempfile.mkdtemp(prefix="alfred-coding-"))
    results = asyncio.run(race(sides, [every[t] for t in args.tasks], folder))
    print()
    for (name, c), rows in zip(sides, results):
        print(total(name, c["worker"].get("code_model") or c["core"]["model"], rows))
    print(f"His code: {folder}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
