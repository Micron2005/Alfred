"""What an approval card shows beneath its one-line description.

The line says which file; this says what goes in it, so the owner approves
the change itself and not just its path. Built from the parked task when the
card is read, so nothing extra is stored.
"""

from __future__ import annotations

import json

LIMIT = 20_000


def _clip(text: str) -> str:
    if len(text) <= LIMIT:
        return text
    return (f"{text[:LIMIT]}\n\n[{len(text) - LIMIT:,} more characters NOT shown. "
            "Decline if you need to see them first.]")


def preview(task_json: str) -> str:
    """The full text behind the card, or "" when the line already says it all."""
    try:
        task = json.loads(task_json)
        inputs = task.get("inputs") or {}
        capability = task.get("capability")
        action = inputs.get("action")
        args = inputs.get("args") or {}
        if capability == "os.apply" and action in ("file_write", "house_edit"):
            return _clip(str(args.get("content") or "(empty file)"))
        if capability == "files.change" and action == "overwrite":
            return _clip(str(inputs.get("content") or "(empty file)"))
        if capability == "files.change" and action == "replace":
            return _clip(f"Take out:\n{inputs.get('old', '')}\n\nPut in:\n{inputs.get('new', '')}")
        if capability == "code.test" and len(str(inputs.get("command") or "")) > 200:
            return _clip(str(inputs["command"]))
        if capability == "ui.act" and action == "type" and len(str(args.get("text") or "")) > 60:
            return _clip(str(args["text"]))
    except (AttributeError, TypeError, ValueError):
        pass
    return ""
