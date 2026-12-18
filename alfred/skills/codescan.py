"""A mechanical security check of code Alfred writes. No model involved.

`block` findings fail the attempt so his fixer has to remove them; `warn`
findings are reported on the job card. Secret values are always masked.
"""

from __future__ import annotations

import re
from dataclasses import dataclass


@dataclass
class Finding:
    level: str      # block | warn
    rule: str
    line: int
    text: str

    def __str__(self) -> str:
        return f"line {self.line}: {self.rule} ({self.text})"


SECRETS = [
    ("an AWS access key", re.compile(r"AKIA[0-9A-Z]{16}")),
    ("an API key", re.compile(r"sk-[A-Za-z0-9_\-]{20,}")),
    ("a GitHub token", re.compile(r"gh[pousr]_[A-Za-z0-9]{30,}")),
    ("a Slack token", re.compile(r"xox[abpr]-[A-Za-z0-9\-]{10,}")),
    ("a private key", re.compile(r"-----BEGIN [A-Z ]*PRIVATE KEY-----")),
    ("a hard-coded password or key", re.compile(
        r"(?i)\b(pass(word|wd)?|secret|api_?key|token|access_?key)\b\s*[:=]\s*[\"']([^\"'\s]{8,})[\"']")),
]

BLOCK = [
    ("shell=True runs text through the shell", re.compile(r"shell\s*=\s*True")),
    ("certificate checks turned off", re.compile(r"verify\s*=\s*False")),
    ("deletes from the root of the disk", re.compile(r"rm\s+-[a-z]*r[a-z]*f?[a-z]*\s+/(\s|$|\")|rmtree\(\s*[\"']/[\"']")),
]

WARN = [
    ("eval runs any text as code", re.compile(r"(?<![\w.])eval\(")),
    ("exec runs any text as code", re.compile(r"(?<![\w.])exec\(")),
    ("os.system runs text through the shell", re.compile(r"os\.system\(")),
    ("pickle can run code while loading", re.compile(r"pickle\.loads?\(")),
    ("yaml.load without a safe loader", re.compile(r"yaml\.load\((?![^)]*Safe)")),
]


def mask(secret: str) -> str:
    return secret[:4] + "…" if len(secret) > 4 else "…"


def _code_part(line: str) -> str:
    """The line without a trailing # comment (a # inside quotes is kept)."""
    quote = None
    for i, ch in enumerate(line):
        if quote:
            if ch == quote:
                quote = None
        elif ch in "\"'":
            quote = ch
        elif ch == "#":
            return line[:i]
    return line


def scan_code(code: str) -> list[Finding]:
    found: list[Finding] = []
    for number, line in enumerate((code or "").splitlines(), 1):
        part = _code_part(line)
        if not part.strip():
            continue
        for rule, pattern in SECRETS:
            match = pattern.search(part)
            if match:
                value = match.group(match.lastindex) if match.lastindex else match.group(0)
                if "environ" in part or "getenv" in part:
                    continue
                found.append(Finding("block", f"{rule} in the code", number, mask(value)))
                break
        for level, rules in (("block", BLOCK), ("warn", WARN)):
            for rule, pattern in rules:
                if pattern.search(part):
                    found.append(Finding(level, rule, number, part.strip()[:80]))
    return found


def summary(findings: list[Finding]) -> str:
    blocks = [f for f in findings if f.level == "block"]
    warns = [f for f in findings if f.level == "warn"]
    if blocks:
        return "security: blocked: " + "; ".join(str(f) for f in blocks[:3])
    if warns:
        return f"security: {len(warns)} warning(s): " + "; ".join(str(f) for f in warns[:3])
    return "security: clean"
