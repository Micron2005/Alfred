"""Lessons and the record of every attempt. Plain JSON lines, any model.

Two kinds of file:

    lessons.jsonl   short notes, each with an optional worked example. Seeds
                    ship in the repo (training/<track>/lessons.jsonl); the
                    ones a model writes for itself, or a coach writes for it,
                    go to the notebook folder.
    attempts.jsonl  every try at every task: which model, the code, what
                    stage it reached, the real errors, the checks. Passes and
                    failures both; the failures are the useful part.

Where a lesson came from is kept apart, so it is always clear what a model
taught itself:

    seed     shipped with the course, not yet proven on a live run
    own      written by the model about its own mistake
    coach    written by an outside coach (Claude, or a person)

and whether it is `proven`: an attempt that was shown the lesson passed.

`training_set()` turns the record into fine-tuning examples for any model:
task -> passing solution, and failed solution + real error -> fix.
"""

from __future__ import annotations

import json
import re
import time
from dataclasses import asdict, dataclass, field
from pathlib import Path

SOURCES = ("seed", "own", "coach")
_WORD = re.compile(r"[a-z][a-z0-9_]{2,}")
_STOP = {"the", "and", "for", "with", "this", "that", "not", "are", "was", "from", "your", "has",
         "but", "use", "you", "its", "can", "all", "one", "two", "into", "out", "per"}


def _words(text: str) -> set[str]:
    return {w for w in _WORD.findall((text or "").lower()) if w not in _STOP}


@dataclass
class Lesson:
    id: str
    track: str
    title: str
    advice: str
    example: str = ""
    tags: list[str] = field(default_factory=list)
    task: str = ""          # a task id it is about, or "" for general
    source: str = "seed"
    proven: bool = False
    at: float = 0.0

    def text(self) -> str:
        head = f"- {self.title}: {self.advice}"
        if self.example:
            head += "\n  Example:\n" + "\n".join("    " + line for line in self.example.splitlines())
        return head


@dataclass
class Attempt:
    track: str
    task: str
    model: str
    run: str
    attempt: int
    role: str               # writer | fixer
    code: str
    stage: str              # where it stopped: compile, rebuild, measure, grade, test, pass
    passed: bool
    errors: list[str] = field(default_factory=list)
    checks: list[dict] = field(default_factory=list)
    lessons: list[str] = field(default_factory=list)   # lesson ids it was shown
    notes: str = ""         # the reviewer's diagnosis, when there was one
    at: float = 0.0


class Notebook:
    def __init__(self, folder: str | Path, seeds: str | Path | None = None):
        self.folder = Path(folder).expanduser()
        self.folder.mkdir(parents=True, exist_ok=True)
        self.seeds = Path(seeds) if seeds else None

    # ---- files ----
    def _read(self, path: Path) -> list[dict]:
        if not path.exists():
            return []
        rows = []
        for line in path.read_text(encoding="utf-8").splitlines():
            line = line.strip()
            if line:
                try:
                    rows.append(json.loads(line))
                except json.JSONDecodeError:
                    continue   # one bad line never hides the rest
        return rows

    def _append(self, path: Path, row: dict) -> None:
        with path.open("a", encoding="utf-8") as fh:
            fh.write(json.dumps(row, ensure_ascii=False) + "\n")

    # ---- lessons ----
    def lessons(self, track: str | None = None) -> list[Lesson]:
        rows: list[dict] = []
        if self.seeds:
            for path in sorted(self.seeds.glob("*/lessons.jsonl")):
                rows += self._read(path)
        rows += self._read(self.folder / "lessons.jsonl")
        proven = {r["id"] for r in self._read(self.folder / "proven.jsonl")}
        out: dict[str, Lesson] = {}
        for row in rows:
            known = {k: row[k] for k in Lesson.__dataclass_fields__ if k in row}
            if not known.get("id") or not known.get("title"):
                continue
            lesson = Lesson(**known)
            lesson.proven = lesson.proven or lesson.id in proven
            out[lesson.id] = lesson          # a later row replaces an earlier one
        found = list(out.values())
        return [l for l in found if track is None or l.track == track]

    def add_lesson(self, lesson: Lesson) -> Lesson:
        if lesson.source not in SOURCES:
            raise ValueError(f"source must be one of {SOURCES}")
        if not lesson.id:
            lesson.id = f"{lesson.source}-{int(time.time() * 1000)}"
        lesson.at = lesson.at or time.time()
        self._append(self.folder / "lessons.jsonl", asdict(lesson))
        return lesson

    def mark_proven(self, ids: list[str]) -> None:
        known = {r["id"] for r in self._read(self.folder / "proven.jsonl")}
        for lesson_id in ids:
            if lesson_id not in known:
                self._append(self.folder / "proven.jsonl", {"id": lesson_id, "at": time.time()})

    def pick(self, track: str, task: str, about: str, limit: int = 4) -> list[Lesson]:
        """The few lessons most likely to help with this task and this error.
        Proven lessons first; a lesson about this exact task counts double."""
        want = _words(about)
        scored = []
        for lesson in self.lessons(track):
            if lesson.task and lesson.task != task:
                continue
            overlap = len(want & (_words(" ".join(lesson.tags)) | _words(lesson.title + " " + lesson.advice)))
            score = overlap + (3 if lesson.task == task else 0) + (2 if lesson.proven else 0)
            if "basics" in lesson.tags:
                score += 1
            if score > 0:
                scored.append((score, lesson.at, lesson))
        scored.sort(key=lambda s: (-s[0], -s[1]))
        return [s[2] for s in scored[:limit]]

    # ---- attempts ----
    def record(self, attempt: Attempt) -> None:
        attempt.at = attempt.at or time.time()
        self._append(self.folder / "attempts.jsonl", asdict(attempt))
        if attempt.passed and attempt.lessons:
            self.mark_proven(attempt.lessons)

    def attempts(self, track: str | None = None, model: str | None = None) -> list[Attempt]:
        out = []
        for row in self._read(self.folder / "attempts.jsonl"):
            known = {k: row[k] for k in Attempt.__dataclass_fields__ if k in row}
            try:
                attempt = Attempt(**known)
            except TypeError:
                continue
            if (track is None or attempt.track == track) and (model is None or attempt.model == model):
                out.append(attempt)
        return out

    def passes(self, track: str, task: str, model: str) -> list[bool]:
        """One result per run, oldest first: did that run end in a pass?"""
        runs: dict[str, bool] = {}
        for a in self.attempts(track, model):
            if a.task == task:
                runs[a.run] = runs.get(a.run, False) or a.passed
        return list(runs.values())

    def unlocked(self, track: str, order: list[str], model: str, need: int) -> list[str]:
        """Tasks this model may try: every one it has finished, plus the next.
        Finished means its last `need` runs all passed."""
        open_tasks = []
        for task in order:
            open_tasks.append(task)
            results = self.passes(track, task, model)
            if len(results) < need or not all(results[-need:]):
                break
        return open_tasks

    # ---- for training other models ----
    def training_set(self, track: str | None = None, prompts: dict[str, str] | None = None) -> list[dict]:
        """Chat-format examples. `prompts` maps task id -> the task as it was
        put to the model (without lessons), so the set teaches the skill and
        not the crutch."""
        prompts = prompts or {}
        by_run: dict[str, list[Attempt]] = {}
        for a in self.attempts(track):
            by_run.setdefault(a.run, []).append(a)
        examples = []
        for run, tries in by_run.items():
            tries.sort(key=lambda a: a.attempt)
            win = next((a for a in tries if a.passed), None)
            if not win:
                continue
            ask = prompts.get(win.task, f"{win.track} task {win.task}")
            examples.append({"kind": "solve", "track": win.track, "task": win.task, "model": win.model,
                             "messages": [{"role": "user", "content": ask},
                                          {"role": "assistant", "content": win.code}]})
            for failed in tries:
                if failed.passed or not failed.errors or failed.attempt >= win.attempt:
                    continue
                fix_ask = (f"{ask}\n\nThis attempt failed:\n{failed.code}\n\n"
                           f"Error:\n{failed.errors[0]}\n\nFix it.")
                examples.append({"kind": "repair", "track": win.track, "task": win.task, "model": win.model,
                                 "messages": [{"role": "user", "content": fix_ask},
                                              {"role": "assistant", "content": win.code}]})
        return examples
