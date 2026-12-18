"""Load skill packs and pick the ones that fit a job.

A pack file starts with `key: value` lines (name, title, when,
capabilities), then a blank line, then its steps. Capabilities are exact
names ("code.write"), prefixes ending in a dot ("code.") or "*". An
optional `only_when_asked: yes` means the pack is picked only when the job's
words match its `when` line (debugging, say, only when something is broken).
"""

from __future__ import annotations

import logging
import re
from dataclasses import dataclass
from pathlib import Path

log = logging.getLogger("alfred.skills")

BUILTIN = Path(__file__).resolve().parent / "builtin"
USER = Path("~/.alfred/skills").expanduser()
_WORD = re.compile(r"[a-z][a-z0-9]+")
_COMMON = {"the", "and", "for", "with", "that", "this", "you", "your", "are", "from", "into",
           "a", "an", "or", "of", "to", "in", "on", "it", "so", "is", "be", "make", "me"}


@dataclass
class Pack:
    name: str
    title: str
    when: str
    capabilities: list[str]
    steps: str
    folder: Path
    only_when_asked: bool = False

    def text(self) -> str:
        return f"## {self.title}\n{self.steps.strip()}"

    def fits(self, capability: str) -> int:
        best = 0
        for c in self.capabilities:
            if c == capability:
                best = max(best, 3)
            elif c.endswith(".") and capability.startswith(c):
                best = max(best, 2)
            elif c == "*":
                best = max(best, 1)
        return best


def read_pack(path: Path) -> Pack:
    raw = path.read_text(encoding="utf-8")
    head, _, steps = raw.partition("\n\n")
    meta = {}
    for line in head.splitlines():
        key, sep, value = line.partition(":")
        if not sep:
            raise ValueError(f"bad header line {line!r}")
        meta[key.strip().lower()] = value.strip()
    for key in ("name", "title", "when", "capabilities"):
        if not meta.get(key):
            raise ValueError(f"missing {key}")
    if not steps.strip():
        raise ValueError("no steps")
    caps = [c.strip() for c in meta["capabilities"].split(",") if c.strip()]
    return Pack(meta["name"], meta["title"], meta["when"], caps, steps.strip(), path.parent,
                meta.get("only_when_asked", "").lower() in ("yes", "true"))


def load_packs(extra: Path | None = USER) -> list[Pack]:
    """Built-in packs, then the owner's own. An owner pack with the same name
    as a built-in one is skipped: built-ins can't be replaced from outside."""
    packs: dict[str, Pack] = {}
    for root, builtin in ((BUILTIN, True), (extra, False)):
        if not root or not Path(root).is_dir():
            continue
        for path in sorted(Path(root).glob("*/pack.md")):
            try:
                pack = read_pack(path)
            except (OSError, UnicodeDecodeError, ValueError) as exc:
                log.warning("skipping pack %s: %s", path, exc)
                continue
            if pack.name in packs and not builtin:
                log.warning("skipping %s: a built-in pack is already called %r", path, pack.name)
                continue
            packs[pack.name] = pack
    return list(packs.values())


def _stem(word: str) -> str:
    for end in ("ing", "ed", "es", "s"):
        if word.endswith(end) and len(word) - len(end) >= 3:
            return word[: -len(end)]
    return word


def _words(text: str) -> set[str]:
    return {_stem(w) for w in _WORD.findall(text.lower()) if w not in _COMMON}


def pick(packs: list[Pack], capability: str, prompt: str, limit: int = 2,
         budget: int = 1500) -> list[Pack]:
    words = _words(prompt)
    scored = []
    for p in packs:
        fit = p.fits(capability)
        if not fit:
            continue
        overlap = len(words & _words(p.when + " " + p.title))
        if p.only_when_asked and not overlap:
            continue
        scored.append((fit + 3 * overlap, overlap, p.name, p))
    scored.sort(key=lambda s: (-s[0], -s[1], s[2]))
    chosen, used = [], 0
    for _, _, _, p in scored:
        size = len(p.text())
        if len(chosen) >= limit or used + size > budget:
            continue
        chosen.append(p)
        used += size
    return chosen


def guidance(picked: list[Pack]) -> str:
    if not picked:
        return ""
    return "Follow these steps:\n" + "\n\n".join(p.text() for p in picked) + "\n"
