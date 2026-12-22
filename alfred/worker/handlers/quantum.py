"""quantum.run: a small job on the quantum computer (see alfred/quantum.py).

Failures are refusals, never plain errors: an error would be retried, and a
retry would spend the owner's scarce quantum time again.
"""

from __future__ import annotations

import asyncio

from alfred import quantum
from alfred.contracts import Task, TaskResult
from alfred.worker.handlers import handler, ok, refuse


@handler("quantum.run")
async def quantum_run(task: Task, cfg: dict) -> TaskResult:
    action = task.inputs.get("action")
    if action not in quantum.ACTIONS:
        return refuse(task, f"unknown quantum action {action!r}")
    try:
        if action == "status":
            finished = await asyncio.to_thread(quantum.collect, cfg)
            said = [quantum.describe(r) for r in finished] + [quantum.status(cfg)]
            return ok(task, " ".join(said), data={
                "state": "done", "receipt": "\n".join(quantum.receipt(r) for r in finished)})
        record = await asyncio.to_thread(
            quantum.run, cfg, action, task.inputs.get("options"))
    except quantum.QuantumError as exc:
        return refuse(task, str(exc))
    except Exception as exc:
        return refuse(task, f"the quantum job went wrong: {exc}")
    if record["state"] == "failed":
        return refuse(task, quantum.describe(record))
    return ok(task, quantum.describe(record), data={
        "state": record["state"], "receipt": quantum.receipt(record)})
