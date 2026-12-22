"""Extremely hard questions: does Alfred get them right, and how fast?

    python check_hard.py                                    # this PC, everyday setup
    python check_hard.py --config configs/hybrid.toml       # the rented GPU
    python check_hard.py --config configs/hybrid.toml --compare configs/desktop.toml
    python check_hard.py --quantum --config configs/hybrid.toml   # time the quantum search

Five questions with one right answer each, worked out beforehand by trying
every case (tests/test_hard.py does it again). Alfred answers with his own
model, personality and settings, but no memory and no tools: this is his own
thinking, not a calculator's. The time is the whole answer; loading the model
beforehand isn't counted. Nothing is remembered afterwards.

--quantum asks no questions. It times one search on the hardest kind of choice
he sends: six options, up to three together, a budget, and pairs that clash or
help. The config's [quantum] mode decides whether that is a rehearsal on this
PC or a real job, which uses some of your free quantum time.
"""

from __future__ import annotations

import argparse
import asyncio
import copy
import re
import tempfile
import time
from pathlib import Path

from alfred import llm, quantum, quantum_choice
from alfred.bus.local import LocalBus
from alfred.config import load
from alfred.core.alfred import Alfred

QUESTIONS = [
    ("Tower of powers", 343,
     "What are the last three digits of 7^(7^7)? The exponent is 7^7 = 823543."),
    ("Domino tilings", 2131,
     "In how many ways can a 3 by 12 rectangle be completely covered by 2 by 1 dominoes? "
     "Rotations and reflections count as different."),
    ("Four couples", 1488,
     "Four married couples sit at a round table with eight chairs. How many seatings have nobody "
     "next to their own spouse? Seatings that differ only by rotation are the same; mirror "
     "images are different."),
    ("Three sixes", 258,
     "You roll a fair six-sided die until you get three sixes in a row. What is the expected "
     "number of rolls?"),
    ("Forbidden crossing", 1234,
     "How many paths go from (0,0) to (8,8) in steps of one right or one up, never going above "
     "the line y = x, and never passing through the point (4,4)?"),
]
HOW = ("\n\nWork it out carefully, briefly showing your steps. Finish with one last line in exactly "
       "this form: ANSWER: <number>")

# The hardest kind of choice: a qubit for each of six options, and every rule in play.
HARDEST = {
    "choice": True, "goal": "the best mix", "how_many": 3, "limit": {"amount": 250, "unit": "$"},
    "options": [{"name": f"Option {name}", "cost": cost, "payoff": payoff, "chance": chance}
                for name, cost, payoff, chance in (
                    ("A", 120, 4, 65), ("B", 60, 5, 40), ("C", 100, 8, 35),
                    ("D", 90, 3, 55), ("E", 150, 10, 30), ("F", 40, 6, 25))],
    "clashes": [["Option A", "Option C"]],
    "boosts": [["Option B", "Option C"], ["Option E", "Option F"]]}


def answer(reply: str) -> float | None:
    """The number on his last ANSWER line, or None when he never gave one."""
    found = re.findall(r"ANSWER\W*?(-?\d[\d,]*(?:\.\d+)?)", reply)
    return float(found[-1].replace(",", "")) if found else None


async def side(name: str, cfg: dict, questions: list, folder: Path) -> list[dict]:
    cfg = copy.deepcopy(cfg)
    folder.mkdir(parents=True)
    cfg["core"].update(state_db=str(folder / "state.db"), artifact_dir=str(folder))
    cfg.pop("quantum", None)  # no choices here, and no quantum numbers used up
    core, rows = Alfred(LocalBus(), cfg), []
    try:
        await llm.warm(cfg, core.persona)
        for title, right, question in questions:
            before, started = llm.written(cfg["core"]), time.monotonic()
            reply = await core._speak(question + HOW, "", "", [])
            took = time.monotonic() - started
            tokens, writing = (b - a for a, b in zip(before, llm.written(cfg["core"])))
            got = answer(reply)
            (folder / f"{title}.txt").write_text(f"{question}\n\n{reply}\n", encoding="utf-8")
            rows.append({"title": title, "seconds": took, "right": got == right, "got": got,
                         "tokens_per_s": tokens / writing if writing else 0.0})
            said = "no final answer" if got is None else f"said {got:g}"
            print(f"{name:<8} {title:<20} {'RIGHT' if got == right else 'WRONG':<6} {took:6.1f} s  "
                  f"{rows[-1]['tokens_per_s']:5.1f} tokens a second  {said}, answer {right}", flush=True)
    finally:
        core.state.db.close()
    return rows


async def race(sides: list[tuple[str, dict]], questions: list, folder: Path) -> list[list[dict]]:
    return await asyncio.gather(*(
        side(name, cfg, questions, folder / name.replace(" ", "-")) for name, cfg in sides))


def time_quantum(cfg: dict) -> int:
    problem = quantum_choice.problem(HARDEST, "$250")
    started = time.monotonic()
    try:
        record = quantum.choose(cfg, problem)
    except quantum.QuantumError as exc:
        print(exc)
        return 1
    took = time.monotonic() - started
    if record["state"] != "done":
        print(quantum.describe(record))
        return 1
    real = record["mode"] == "ibm"
    print(quantum.receipt(record))
    print(f"{'From sending to answer, queue included' if real else 'Simulator time on this PC'}: "
          f"{took:.1f} s. {'RIGHT' if record['result']['agrees'] else 'WRONG'}")
    if not real:
        print("That is how long pretending to be a quantum computer takes, not how fast a real one is.")
    return 0


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(description="Extremely hard questions, timed and marked")
    ap.add_argument("--config", default="configs/desktop.toml")
    ap.add_argument("--compare", metavar="CONFIG", help="ask this config's model as well, at the same time")
    ap.add_argument("--quantum", action="store_true", help="time one hard quantum search instead")
    args = ap.parse_args(argv)
    cfg = load(args.config)
    if args.quantum:
        return time_quantum(cfg)

    sides = [(Path(c).stem, load(c)) for c in dict.fromkeys(filter(None, (args.config, args.compare)))]
    folder = Path(tempfile.mkdtemp(prefix="alfred-hard-"))
    try:
        results = asyncio.run(race(sides, QUESTIONS, folder))
    except (llm.ModelUnavailable, RuntimeError, OSError) as exc:
        print(f"Couldn't ask him: {exc}")
        return 1
    print()
    for (name, c), rows in zip(sides, results):
        print(f"{name}: {c['core']['model']} got {sum(r['right'] for r in rows)} of {len(rows)} right, "
              f"{sum(r['seconds'] for r in rows) / len(rows):.1f} s each on average")
    print(f"His full answers: {folder}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
