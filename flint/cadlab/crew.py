"""Flint's own crew: the agents that check his work and fix it.

Every role is the same model Flint runs on (or whichever model is taking
the course). No outside help in the loop; Claude only coaches from outside,
afterwards, and its lessons are marked `coach`.

    writer    writes the solution from the task, the rules and a few lessons
    tester    writes its OWN checks from the task alone, without seeing the
              code, so it can't just agree with the writer's mistakes
    reviewer  reads the code and the real errors and names the cause
    fixer     changes the code to remove that cause

When a fix leaves the result exactly as it was, the crew notices: the
reviewer is told its last diagnosis was wrong and must trace the code by hand
for a different cause, and after two such repeats the fixer is told to stop
patching and start again from a fresh, simpler approach.

The track (CAD or coding) does the real running and grading; nothing here
decides whether something passed. A run ends on a pass or when the attempt
budget is spent, and the reviewer then writes the lesson it learned, into
the notebook, marked `own`.
"""

from __future__ import annotations

import json
import re
import uuid
from dataclasses import dataclass, field
from typing import Awaitable, Callable, Protocol

from flint.cadlab.notebook import Attempt, Lesson, Notebook

Ask = Callable[[str, str], Awaitable[str]]     # (prompt, role) -> text


@dataclass
class Task:
    id: str
    title: str
    brief: str


@dataclass
class Outcome:
    stage: str
    passed: bool
    errors: list[str] = field(default_factory=list)
    checks: list[dict] = field(default_factory=list)
    artifacts: dict = field(default_factory=dict)   # name -> bytes or path


class Track(Protocol):
    name: str
    rules: str                     # how the code must be written
    tester_rules: str              # how the tester writes its own checks

    def tasks(self) -> list[Task]: ...
    def extract(self, text: str) -> tuple[str, str]: ...      # (code, problem)
    def extract_checks(self, text: str) -> tuple[object, str]: ...
    async def run(self, task: Task, code: str, own_checks) -> Outcome: ...


WRITER = """{rules}

Task: {title}
{brief}
{lessons}
Write the solution now. Return only the code."""

TESTER = """You check other people's work. You will NOT see their solution. From the
task alone, write checks that a correct solution must pass, including the
awkward cases a hurried solution gets wrong.

{tester_rules}

Task: {title}
{brief}

Return only the checks."""

REVIEWER = """You review a failed attempt. Find the real cause, not the symptom.

Task: {title}
{brief}

The code:
{code}

What went wrong (real output from running it):
{errors}

{stuck}Answer in JSON only: {{"cause": "one or two sentences", "fix": "exactly what to change",
"own_check_wrong": true or false}}. Set own_check_wrong to true only if every failure
comes from the tester's own checks and the check itself is mistaken."""

FIXER = """{rules}

Task: {title}
{brief}

Your last attempt:
{code}

It failed with:
{errors}

Your reviewer says the cause is: {cause}
And the fix is: {fix}
{stuck}{lessons}
Write the corrected solution. Return only the code."""

LESSON = """You just finished a practice task. Write the one lesson that would have
saved you the most time, for next time. Name the actual mistake that cost the
most attempts and how to avoid it; a general habit like "test more" or "check
edge cases" is not a lesson.

Task: {title}
What happened, in order:
{history}

Answer in JSON only: {{"title": "a few words", "advice": "one or two sentences you
can act on", "tags": ["a", "few", "keywords"], "example": "a short code snippet that
shows the right way, or empty"}}"""


def _json(text: str) -> dict:
    match = re.search(r"\{.*\}", text or "", re.S)
    if not match:
        return {}
    try:
        data = json.loads(match.group(0))
        return data if isinstance(data, dict) else {}
    except json.JSONDecodeError:
        return {}


def _lesson_block(lessons: list[Lesson]) -> str:
    if not lessons:
        return ""
    return "\nNotes from earlier practice (use them):\n" + "\n".join(l.text() for l in lessons) + "\n"


_PATH = re.compile(r"[A-Za-z]:[\\/][^\s\"']+|/(?:tmp|home|Users)/[^\s\"']+")
_HEX = re.compile(r"\b[0-9a-f]{6,}\b")


def failure_key(outcome: Outcome) -> str:
    """What a failure looks like, without the parts that change every run
    (scratch folders, ids), so the same failure twice compares equal."""
    parts = []
    for e in outcome.errors:
        e = _HEX.sub("#", _PATH.sub("<path>", e.lower()))
        parts.append(" ".join(e.split())[:300])
    return outcome.stage + "|" + "|".join(sorted(parts))


def _same_code(a: str, b: str) -> bool:
    return " ".join((a or "").split()) == " ".join((b or "").split())


STUCK_REVIEW = """WARNING: this is the same failure as the previous attempt{times}. The fix that was
tried did not change the result, so the cause named before was wrong. Causes already
blamed, all wrong:
{blamed}
Do not name any of these again. Read the code line by line from the top. Take one
failing input from the errors and trace by hand what the code does with it, step by
step, until you reach the line that gives the wrong answer. Name THAT line.

"""

STUCK_FIX_AGAIN = """WARNING: your last change did not change the result at all. The reviewer has a
new diagnosis above: follow it, and change the code where it says.
{same}
"""

STUCK_FIX_RESTART = """WARNING: the same failure has now happened {count} times in a row. Patching is not
working. Throw this version away and write a new solution from scratch with a fresh,
simpler approach. Do not reuse its structure or its helper functions.
{same}
"""

SAME_CODE = "You also returned exactly the same code as before, which cannot fix anything.\n"


def _errors(outcome: Outcome, limit: int = 6) -> str:
    lines = outcome.errors[:limit] or [f"stopped at the {outcome.stage} stage"]
    return "\n".join(f"- {e[:900]}" for e in lines)


@dataclass
class RunResult:
    task: str
    run: str
    passed: bool
    attempts: int
    stage: str
    errors: list[str]
    lesson: Lesson | None = None
    artifacts: dict = field(default_factory=dict)


class Crew:
    def __init__(self, track: Track, notebook: Notebook, ask: Ask, model: str,
                 budget: int = 5, learn: bool = True, use_tester: bool = True):
        self.track, self.notebook, self.ask, self.model = track, notebook, ask, model
        self.budget, self.learn, self.use_tester = budget, learn, use_tester

    async def solve(self, task: Task, log=lambda line: None) -> RunResult:
        run = uuid.uuid4().hex[:10]
        lessons = self.notebook.pick(self.track.name, task.id, task.title + " " + task.brief + " basics")
        shown = [l.id for l in lessons]

        own_checks = None
        if self.use_tester:
            text = await self.ask(TESTER.format(tester_rules=self.track.tester_rules,
                                                title=task.title, brief=task.brief), "tester")
            own_checks, problem = self.track.extract_checks(text)
            log(f"tester: {'wrote its own checks' if own_checks else 'no usable checks (' + problem + ')'}")

        text = await self.ask(WRITER.format(rules=self.track.rules, title=task.title, brief=task.brief,
                                            lessons=_lesson_block(lessons)), "writer")
        history: list[str] = []
        outcome = Outcome("write", False, ["no code yet"])
        code = ""
        last_key, last_code = None, None
        repeats = 0                 # how many attempts in a row ended like the one before
        blamed: list[str] = []      # causes named for the current repeated failure
        for attempt in range(1, self.budget + 1):
            role = "writer" if attempt == 1 else "fixer"
            code, problem = self.track.extract(text)
            if problem:
                outcome = Outcome("format", False, [problem])
            else:
                outcome = await self.track.run(task, code, own_checks)
            notes, dropped = "", False
            key = failure_key(outcome)
            same_code = attempt > 1 and _same_code(code or text, last_code)
            if not outcome.passed and key == last_key:
                repeats += 1
                log(f"crew: same failure as last time ({repeats + 1} in a row)"
                    + ("; the code didn't even change" if same_code else "") + ": changing course")
            else:
                repeats, blamed = 0, []
            if not outcome.passed:
                stuck = ""
                if repeats:
                    stuck = STUCK_REVIEW.format(
                        times=f" ({repeats + 1} in a row)" if repeats > 1 else "",
                        blamed="\n".join(f"- {c}" for c in blamed) or "- (none recorded)")
                review = _json(await self.ask(REVIEWER.format(
                    title=task.title, brief=task.brief, code=code or text[:3000],
                    errors=_errors(outcome), stuck=stuck), "reviewer"))
                notes = review.get("cause", "")
                if notes:
                    blamed.append(notes[:300])
                if review.get("own_check_wrong") and own_checks is not None and outcome.stage == "own":
                    log("reviewer: the tester's own check is wrong; dropping it")
                    own_checks, dropped = None, True
            self.notebook.record(Attempt(
                track=self.track.name, task=task.id, model=self.model, run=run, attempt=attempt,
                role=role, code=code or text, stage=outcome.stage, passed=outcome.passed,
                errors=outcome.errors[:8], checks=outcome.checks, lessons=shown,
                notes=(f"[same failure again x{repeats + 1}] " if repeats else "") + notes))
            history.append(f"attempt {attempt} ({role}): "
                           + ("passed" if outcome.passed else f"failed at {outcome.stage}: "
                              + "; ".join(e[:200] for e in outcome.errors[:2])
                              + (f" [same failure as before, {repeats + 1} in a row]" if repeats else "")
                              + (f" | reviewer: {notes}" if notes else "")))
            log(history[-1])
            if outcome.passed:
                break
            if attempt == self.budget:
                if dropped:
                    # No attempt is left to run without the wrong check, so
                    # judge this code without it now.
                    outcome = await self.track.run(task, code, None)
                    log("crew: without the wrong check: "
                        + ("passed" if outcome.passed else f"failed at {outcome.stage}"))
                break
            last_key, last_code = key, code or text
            same = SAME_CODE if same_code else ""
            if repeats >= 2:
                stuck_fix = STUCK_FIX_RESTART.format(count=repeats + 1, same=same)
            elif repeats == 1:
                stuck_fix = STUCK_FIX_AGAIN.format(same=same)
            else:
                stuck_fix = same
            more = self.notebook.pick(self.track.name, task.id, " ".join(outcome.errors) + " " + notes)
            for lesson in more:
                if lesson.id not in shown:
                    shown.append(lesson.id)
            text = await self.ask(FIXER.format(
                rules=self.track.rules, title=task.title, brief=task.brief, code=code or text[:3000],
                errors=_errors(outcome), cause=notes or "unknown",
                fix=review.get("fix", "make the errors above go away"),
                stuck=stuck_fix, lessons=_lesson_block(more)), "fixer")

        lesson = None
        if self.learn and (len(history) > 1 or not outcome.passed):
            data = _json(await self.ask(LESSON.format(title=task.title, history="\n".join(history)),
                                        "reviewer"))
            if data.get("title") and data.get("advice"):
                lesson = self.notebook.add_lesson(Lesson(
                    id="", track=self.track.name, task=task.id, title=str(data["title"])[:80],
                    advice=str(data["advice"])[:400], example=str(data.get("example") or "")[:1500],
                    tags=[str(t)[:30] for t in (data.get("tags") or [])][:6], source="own"))
        return RunResult(task.id, run, outcome.passed, len(history), outcome.stage,
                         outcome.errors, lesson, outcome.artifacts)
