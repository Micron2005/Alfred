"""Handler registry.

A handler is one async function bound to one capability. Every machine ships
every handler; a machine simply never claims work for capabilities it did not
declare. That keeps deployment to a single `git pull` rather than five
divergent codebases you have to remember to update in lockstep.

Handler modules that need an optional dependency (paho-mqtt on the Pi,
pypdf on the MacBook) are imported defensively — a missing library removes
one capability instead of taking down the worker.
"""

from __future__ import annotations

import importlib
import logging
import re
from typing import Any, Awaitable, Callable

from alfred.contracts import Task, TaskResult

log = logging.getLogger("alfred.handlers")

Handler = Callable[[Task, dict], Awaitable[TaskResult]]
_REGISTRY: dict[str, Handler] = {}
_LOADED = False

HANDLER_MODULES = [
    "alfred.worker.handlers.code",
    "alfred.worker.handlers.research",
    "alfred.worker.handlers.docs",
    "alfred.worker.handlers.marketing",
    "alfred.worker.handlers.email",
    "alfred.worker.handlers.hardware",
    "alfred.worker.handlers.cad_onshape",
    "alfred.worker.handlers.cad_freecad",
    "alfred.worker.handlers.oscontrol",
    "alfred.worker.handlers.files",
    "alfred.worker.handlers.media",
    "alfred.worker.handlers.web",
    "alfred.worker.handlers.gdocs",
    "alfred.worker.handlers.screen",
    "alfred.worker.handlers.hands",
    "alfred.worker.handlers.speech",
    "alfred.worker.handlers.security",
    "alfred.worker.handlers.codesetup",
    "alfred.worker.handlers.quantum",
]


def handler(capability: str) -> Callable[[Handler], Handler]:
    def decorate(fn: Handler) -> Handler:
        _REGISTRY[capability] = fn
        return fn
    return decorate


def _load_all() -> None:
    # A loaded FLAG, not an emptiness check. Direct imports of a single
    # handler module (which the core does for describe_action) pre-fill the
    # registry; deciding "already loaded" from non-emptiness would then skip
    # every other module and silently strip the worker of its capabilities.
    global _LOADED
    if _LOADED:
        return
    _LOADED = True
    for module in HANDLER_MODULES:
        try:
            importlib.import_module(module)
        except ImportError as exc:
            log.info("skipping %s (%s)", module, exc)


def get_handler(capability: str) -> Handler | None:
    _load_all()
    return _REGISTRY.get(capability)


def registered_capabilities() -> set[str]:
    _load_all()
    return set(_REGISTRY)


def plain_filename(name: Any, default: str) -> str:
    """A bare file name from whatever the model suggested. Folders, drives and
    `..` are dropped, so the file always lands in the task's own folder."""
    last = re.split(r"[\\/]", str(name or ""))[-1]
    last = re.sub(r'[<>:"|?*\x00-\x1f]', "_", last).strip().rstrip(". ")
    return last or default


def ok(task: Task, summary: str, **kw: Any) -> TaskResult:
    """Success. `summary` is the compressed thing Alfred actually reads —
    keep it under a few hundred words and put bulk output in artifacts."""
    return TaskResult(task_id=task.id, worker_id="", summary=summary, **kw)


def fail(task: Task, error: str) -> TaskResult:
    return TaskResult(task_id=task.id, worker_id="", status="error", error=error)


def refuse(task: Task, error: str) -> TaskResult:
    """The task can never succeed as specified — bad inputs, missing
    configuration, not in the catalog. Unlike `fail`, the core does not
    retry it; the same request would meet the same wall."""
    return TaskResult(task_id=task.id, worker_id="", status="rejected", error=error)
