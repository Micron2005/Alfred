"""Local email drafts. This module has no sending path."""

from __future__ import annotations

import os
import re
import time
from pathlib import Path

from alfred import llm
from alfred.contracts import Task, TaskResult
from alfred.worker.handlers import fail, handler, ok

EMAIL_SYSTEM = llm.WORKER_SYSTEM + " You write email drafts. Default to a professional tone. Reproduce any required phrase exactly, character for character, including profanity; never censor, soften or asterisk it. Output only the email body, no subject line, no commentary."


def _missing_phrases(body: str, phrases: list[str]) -> list[str]:
    return [phrase for phrase in phrases if phrase not in body]


@handler("email.draft")
async def email_draft(task: Task, cfg: dict) -> TaskResult:
    inputs = task.inputs
    to = inputs.get("to", "")
    subject = inputs.get("subject", "")
    body = inputs.get("body")
    instruction = inputs.get("instruction", "")
    tone = inputs.get("tone", "professional")
    must_include = inputs.get("must_include", [])

    if not isinstance(to, str):
        return fail(task, "to must be a string")
    if not isinstance(subject, str):
        return fail(task, "subject must be a string")
    if body is not None and not isinstance(body, str):
        return fail(task, "body must be a string")
    if not isinstance(instruction, str):
        return fail(task, "instruction must be a string")
    if body is None and not instruction.strip():
        return fail(task, "instruction is required")
    if not isinstance(tone, str) or tone not in {
        "professional", "blunt", "casual"
    }:
        return fail(task, "tone must be professional, blunt or casual")
    if not isinstance(must_include, list) or any(
        not isinstance(phrase, str) for phrase in must_include
    ):
        return fail(task, "must_include must be a list of strings")

    previous_body = None
    if inputs.get("revise_last") and body is None:
        directory = Path.home() / ".alfred" / "drafts"
        try:
            latest = max(
                directory.glob("*.txt"),
                key=lambda path: path.stat().st_mtime,
            )
            previous = latest.read_text(encoding="utf-8")
        except (OSError, UnicodeError, ValueError):
            previous = None
        if previous is not None:
            header, separator, previous_body = previous.partition("\n\n")
            if separator:
                for line in header.splitlines():
                    key, separator, value = line.partition(":")
                    if not separator:
                        continue
                    if key == "To" and not to:
                        to = value.strip()
                    elif key == "Subject" and not subject:
                        subject = value.strip()
            else:
                previous_body = None

    if body is None:
        lines = [
            f"Instruction: {instruction}",
            f"Tone: {tone}",
            f"To: {to}",
            f"Subject: {subject}",
        ]
        if must_include:
            lines.append(
                "Required phrases (verbatim): " + ", ".join(must_include))
        if previous_body is not None:
            lines.append(
                "Draft to revise (keep its recipient and subject unless told "
                f"otherwise):\n{previous_body}")
        prompt = "\n".join(lines)
        draft = await llm.complete(prompt, cfg, system=EMAIL_SYSTEM)
        missing = _missing_phrases(draft, must_include)
        if missing:
            retry_prompt = (
                prompt
                + "\n\nYour previous draft left out a required phrase. "
                "Include each required phrase exactly."
            )
            draft = await llm.complete(
                retry_prompt, cfg, system=EMAIL_SYSTEM)
            missing = _missing_phrases(draft, must_include)
    else:
        draft = body
        missing = _missing_phrases(draft, must_include)

    if missing:
        return fail(task, "the draft left out: " + ", ".join(missing))

    slug = re.sub(r"[^a-z0-9-]+", "-", subject.lower()).strip("-")[:40].rstrip("-")
    slug = slug or "draft"
    directory = Path.home() / ".alfred" / "drafts"
    directory.mkdir(parents=True, exist_ok=True)
    saved = (
        f"To: {to}\nSubject: {subject}\nStatus: NOT SENT (draft)\n\n{draft}"
    )
    stem = f"{int(time.time())}-{slug}"
    suffix = 1
    directory.mkdir(mode=0o700, parents=True, exist_ok=True)
    try:
        os.chmod(directory, 0o700)
    except OSError:
        pass
    while True:
        numbered = "" if suffix == 1 else f"-{suffix}"
        path = directory / f"{stem}{numbered}.txt"
        try:
            descriptor = os.open(
                path, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
        except FileExistsError:
            suffix += 1
            continue
        with os.fdopen(descriptor, "w", encoding="utf-8") as draft_file:
            draft_file.write(saved)
        break
    return ok(
        task,
        summary=saved,
        artifacts=[path.as_uri()],
        data={"path": str(path), "sent": False},
    )
