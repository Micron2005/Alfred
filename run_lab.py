#!/usr/bin/env python3
"""Flint's practice lab: hard coding problems and Onshape parts.

    python run_lab.py coding                 next unlocked coding challenge
    python run_lab.py coding --task regex    one challenge
    python run_lab.py coding --all --rounds 3
    python run_lab.py onshape                next part on the ladder (needs Onshape)
    python run_lab.py smoke                  prove the Onshape connection, no model
    python run_lab.py report                 how far each model has got
    python run_lab.py export --out set.jsonl every passing run as training data
    python run_lab.py lesson --track coding --title ... --advice ... [--example FILE]

Every role in a run (writer, tester, reviewer, fixer) is the model being
trained: Flint's own model unless --model names another. Nothing here
speaks or plays sound, and nothing touches Flint's own memory or settings.

Settings, all optional, under [cadlab] in the config:

    notebook     = "~/.flint/cadlab"   lessons and attempts (any model)
    model        = ""                   default: the [core] model
    budget       = 5                    attempts per run
    document_id  = ""                   the Onshape training document
    workspace_id = ""                   (defaults: the [onshape] ones)
"""

from __future__ import annotations

import argparse
import asyncio
import json
import sys
import time
from pathlib import Path

from flint import config as config_mod
from flint import llm
from flint.cadlab.crew import Crew
from flint.cadlab.notebook import Lesson, Notebook

ROOT = Path(__file__).resolve().parent
SEEDS = ROOT / "training"


def settings(cfg: dict) -> dict:
    lab = dict(cfg.get("cadlab") or {})
    onshape = cfg.get("onshape") or {}
    lab.setdefault("notebook", "~/.flint/cadlab")
    lab.setdefault("budget", 5)
    lab.setdefault("document_id", onshape.get("document_id", ""))
    lab.setdefault("workspace_id", onshape.get("workspace_id", ""))
    lab["model"] = lab.get("model") or (cfg.get("core") or {}).get("model", "")
    return lab


def make_ask(cfg: dict, model: str):
    async def ask(prompt: str, role: str) -> str:
        # Code and checks want low temperature; json_mode only for the reviewer.
        return await llm.complete(prompt, cfg, model=model, timeout=600,
                                  json_mode=(role == "reviewer"))
    return ask


def track_for(name: str, cfg: dict, lab: dict):
    if name == "coding":
        from flint.cadlab.coding import CodingTrack
        return CodingTrack(Path(lab["notebook"]) / "scratch"), None
    from flint.cadlab.cad import CadTrack
    from flint.cadlab.link import OnshapeLink
    link = OnshapeLink(lab["document_id"], lab["workspace_id"])
    track = CadTrack(link)
    return track, track.ladder.get("pass_to_unlock", 2)


async def practise(args, cfg, lab) -> int:
    notebook = Notebook(lab["notebook"], SEEDS)
    track, need = track_for(args.command, cfg, lab)
    need = need or 2
    model = args.model or lab["model"]
    order = [t.id for t in track.tasks()]
    by_id = {t.id: t for t in track.tasks()}
    if args.task:
        if args.task not in by_id:
            print(f"no such task {args.task!r}; choose from {', '.join(order)}")
            return 2
        chosen = [args.task]
    elif args.all:
        chosen = order
    else:
        open_tasks = notebook.unlocked(track.name, order, model, need)
        chosen = [open_tasks[-1]]
    crew = Crew(track, notebook, make_ask(cfg, model), model,
                budget=int(args.budget or lab["budget"]), use_tester=not args.no_tester)
    failures = 0
    for task_id in chosen:
        for round_no in range(1, args.rounds + 1):
            began = time.time()
            print(f"\n== {track.name} / {task_id} (round {round_no}, model {model}) ==")
            result = await crew.solve(by_id[task_id], log=lambda line: print("  " + line))
            verdict = "PASS" if result.passed else "FAIL"
            print(f"-> {verdict} after {result.attempts} attempt(s), {time.time() - began:.0f} s")
            if result.lesson:
                print(f"   lesson for next time: {result.lesson.title}: {result.lesson.advice}")
            for name, data in (result.artifacts or {}).items():
                if isinstance(data, bytes):
                    out = Path(lab["notebook"]) / "parts" / f"{task_id}-{result.run}-{name}"
                    out.parent.mkdir(parents=True, exist_ok=True)
                    out.write_bytes(data)
                    print(f"   saved {out}")
            failures += not result.passed
    return 1 if failures else 0


async def smoke(cfg, lab) -> int:
    """The first live run: one known-good block, no model involved. Proves
    every Onshape call the lab uses, including the ones not in the docs."""
    from flint.cadlab import stl
    from flint.cadlab.cad import CadTrack, grade, explain
    from flint.cadlab.link import OnshapeLink
    body = ('fCuboid(context, id + "base", { "corner1" : vector(0, 0, 0) * millimeter,\n'
            '                                "corner2" : vector(40, 30, 10) * millimeter });')
    link = OnshapeLink(lab["document_id"], lab["workspace_id"])
    track = CadTrack(link)
    print("setting up a Part Studio and Feature Studio in the training document...")
    await link.setup("smoke")
    print(f"  ok: FeatureScript version {link.version}")
    built = await link.build(body)
    print(f"  build: stage {built.stage}, ok {built.ok}, {built.errors or ''}")
    if not built.ok:
        return 1
    print(f"  measured: {built.measure}")
    results = grade(stl.read(built.stl), track.checks_for("block"))
    bad = explain(results)
    print("  STL grade: " + ("all checks passed" if not bad else "; ".join(bad)))
    return 0 if not bad else 1


def report(lab) -> int:
    notebook = Notebook(lab["notebook"], SEEDS)
    rows: dict[tuple, list] = {}
    for a in notebook.attempts():
        rows.setdefault((a.model, a.track, a.task), []).append(a)
    if not rows:
        print("no attempts yet")
        return 0
    for (model, track, task), tries in sorted(rows.items()):
        runs = {}
        for a in tries:
            runs[a.run] = runs.get(a.run, False) or a.passed
        passed = sum(runs.values())
        stages = {}
        for a in tries:
            if not a.passed:
                stages[a.stage] = stages.get(a.stage, 0) + 1
        common = max(stages, key=stages.get) if stages else "-"
        print(f"{model:32} {track:8} {task:14} {passed}/{len(runs)} runs passed, "
              f"{len(tries)} attempts, most failures at: {common}")
    own = [l for l in notebook.lessons() if l.source == "own"]
    print(f"\nlessons he wrote himself: {len(own)} ({sum(l.proven for l in own)} proven)")
    return 0


def export(args, lab) -> int:
    notebook = Notebook(lab["notebook"], SEEDS)
    prompts = {}
    try:
        from flint.cadlab.coding import CodingTrack, RULES as CODE_RULES
        for t in CodingTrack(Path(lab["notebook"]) / "scratch").tasks():
            prompts[t.id] = f"{CODE_RULES}\n\nTask: {t.title}\n{t.brief}"
        from flint.cadlab.cad import RULES as CAD_RULES, load_ladder
        ladder = load_ladder()
        for r in ladder["rungs"]:
            prompts[r["id"]] = f"{CAD_RULES}\n\nTask: {r['title']}\n{r['brief']}\n\n{ladder['conventions']}"
    except (OSError, KeyError):
        pass
    rows = notebook.training_set(args.track, prompts)
    out = Path(args.out)
    with out.open("w", encoding="utf-8") as fh:
        for row in rows:
            fh.write(json.dumps(row, ensure_ascii=False) + "\n")
    print(f"wrote {len(rows)} examples to {out}")
    return 0


def add_lesson(args, lab) -> int:
    notebook = Notebook(lab["notebook"], SEEDS)
    example = Path(args.example).read_text(encoding="utf-8") if args.example else ""
    lesson = notebook.add_lesson(Lesson(
        id="", track=args.track, title=args.title, advice=args.advice, example=example,
        tags=[t.strip() for t in (args.tags or "").split(",") if t.strip()], task=args.task or "",
        source=args.source))
    print(f"saved lesson {lesson.id} ({lesson.source})")
    return 0


def main(argv=None) -> int:
    ap = argparse.ArgumentParser(description=__doc__.split("\n\n")[0])
    ap.add_argument("command", choices=["coding", "onshape", "smoke", "report", "export", "lesson"])
    ap.add_argument("--config", default=str(ROOT / "configs" / "desktop.toml"))
    ap.add_argument("--model", default="")
    ap.add_argument("--task", default="")
    ap.add_argument("--all", action="store_true")
    ap.add_argument("--rounds", type=int, default=1)
    ap.add_argument("--budget", type=int, default=0)
    ap.add_argument("--no-tester", action="store_true", help="skip the model's own tester")
    ap.add_argument("--out", default="lab-training.jsonl")
    ap.add_argument("--track", default=None)
    ap.add_argument("--title", default="")
    ap.add_argument("--advice", default="")
    ap.add_argument("--example", default="")
    ap.add_argument("--tags", default="")
    ap.add_argument("--source", default="coach", choices=["coach", "own", "seed"])
    args = ap.parse_args(argv)
    cfg = config_mod.load(args.config)
    lab = settings(cfg)
    if args.command in ("coding", "onshape"):
        return asyncio.run(practise(args, cfg, lab))
    if args.command == "smoke":
        return asyncio.run(smoke(cfg, lab))
    if args.command == "report":
        return report(lab)
    if args.command == "export":
        return export(args, lab)
    if not (args.track and args.title and args.advice):
        print("a lesson needs --track, --title and --advice")
        return 2
    return add_lesson(args, lab)


if __name__ == "__main__":
    import flint
    flint.carry_over()     # his saved data and settings from before the rename
    sys.exit(main())
