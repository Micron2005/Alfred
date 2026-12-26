"""Flint core. This file runs on the configured brain machine.

Two loops sharing one state store:

    converse()   — runs when you speak. Plans, dispatches, synthesises.
    supervise()  — runs on a clock. Reclaims dead leases, notices finished
                   work, spots stale projects. Never speaks to you directly;
                   it leaves notices the conversation loop delivers.

Without the second loop, "anticipate needs" cannot be implemented at all:
Flint would only ever discover a finished job because you happened to ask.
"""

from __future__ import annotations

import asyncio
import contextvars
import base64
import json
import logging
import os
import re
import time
import uuid
from dataclasses import replace
from datetime import date, datetime, time as dt_time
from pathlib import Path
from urllib.parse import urlparse
from urllib.request import url2pathname

from flint import llm, quantum, quantum_choice
from flint.bus.base import Bus
from flint.contracts import (
    Assignment, NodeProfile, Task, TaskResult, WorkerAdvert, _new_id,
)
from flint.core import enrollment, planner, scheduler
from flint.core.cat import CatDesk
from flint.core.companion import Companion
from flint.core.initiative import Initiative
from flint.core.voiceprint import Voiceprint
from flint.core import self_review as review
from flint.core.self_review import SelfReview
from flint.core.hands import Hands
from flint.core.memory import Memory, fact_line
from flint.core.presence import Presence
from flint.core.sight import Sight
from flint.core.state import State
from flint.probe import node_id as local_node_id
from flint.speech_text import SentenceFeed, split_spoken
from flint.worker.handlers import registered_capabilities
from flint.worker.handlers.screen import VISION_SYSTEM

log = logging.getLogger("flint.core")

PERSONA_PATH = Path(__file__).with_name("persona.md")
STALE_PROJECT_DAYS = 7
_VIDEO_EXTS = frozenset({".mp4", ".mov", ".mkv", ".webm", ".avi", ".m4v"})
_WATCH_PATH = re.compile(
    r"^(?:(?:let(?:'|’)s|let us)\s+)?watch\s+(.+?)\s+(?:with me|together)$",
    re.IGNORECASE,
)
_WATCH_TOGETHER = re.compile(
    r"\b(?:let(?:'|’)s|let us)\s+watch\b|\bwatch\b.{0,40}\b(?:with me|together)\b",
    re.IGNORECASE,
)
_TOLD_WATCH = re.compile(
    r"(?:we|i)\s+(?:just\s+)?watched\s+(.+)", re.IGNORECASE)
# Words that ask for something done, or name something he can act on. A
# message with none of these is conversation and skips the planner.
_WORK_CUE_RE = re.compile(
    r"(?:https?://|www\.|[\\/][\w.-]+[\\/]|\b\w+\.(?:py|js|ts|html|css|json|toml|md|txt|"
    r"csv|xlsx?|docx?|pdf|pptx?|stl|step|stp|scad|f3d|ino|cpp|c|h|png|jpe?g|mp[34]|wav)\b)"
    r"|\b(?:can|could|would|will)\s+you\b|\bplease\b|\b(?:i\s+(?:need|want)|i'd\s+like)\s+(?:you|to)\b"
    r"|\b(?:open|close|launch|start|stop|pause|resume|play|put\s+on|skip|watch|listen|"
    r"find|search|look\s+(?:up|for|at|into|through)|google|research|check|inspect|scan|read|"
    r"write|draft|make|build|create|design|generate|model|code|program|script|test|run|fix|debug|"
    r"change|edit|update|rename|move|copy|delete|remove|save|export|import|print|measure|"
    r"calculate|compute|convert|summari[sz]e|translate|compare|send|email|mail|text|message|"
    r"call|schedule|remind|set|turn|switch|type|click|scroll|download|upload|install|show|"
    r"tell\s+me\s+(?:about|what|how|when|where|who|which)|what's\s+on|"
    r"take\s+a\s+(?:screenshot|photo|picture|look))(?:s|es|e?d|ing)?\b"
    r"|\b(?:file|folder|document|doc|docs|email|inbox|video|youtube|song|music|playlist|"
    r"website|site|page|link|screen|window|app|browser|notepad|cad|part|sketch|drawing|"
    r"sensor|temperature|mqtt|esp32|arduino|pi|printer|repo|branch|commit|pdf|spreadsheet|"
    r"slides|weather|forecast|news|price|calendar|meeting|reminder|timer|alarm|log)s?\b"
    # Answers to what he just offered or asked: "yes", "do it", "shorter".
    r"|^(?:yes|yeah|yep|yup|sure|ok|okay|alright|go\s+ahead|go\s+on|do\s+it|do\s+that|"
    r"again|shorter|longer|simpler|another|more|less|redo|retry|try\s+again|instead|"
    r"the\s+(?:first|second|third|other|last|next)(?:\s+one)?|that\s+one|this\s+one)\b"
    r"|\bdo\s+(?:it|that|this|the|both|all)\b"
    r"|\bwhat\s+(?:should|could|can|do)\s+(?:i|we)\s+do\b|\bnext\s+steps?\b"
)


# Asking about him is conversation, though "where do you run" and "what can you
# do" hold words that otherwise mean work.
_ABOUT_HIM_RE = re.compile(
    r"\b(?:who|what)\s+are\s+you\b|\b(?:where|how|what)\s+do\s+you\s+run(?:\s+on)?\b"
    r"|\bwhat\s+can\s+you\s+do\s*(?=[?.!]|$)"
)

# A worker's clock starts when it takes a job, his when he hands it out. This
# covers the gap, so an answer isn't thrown away for arriving just after.
CLAIM_GRACE_S = 60
# With nobody online who can do the job, waiting its full time is pointless.
NOBODY_ONLINE_S = 300


_RESEARCH_RE = re.compile(
    r"\b(look(?:ing)?\s+up|search\s+(?:for|the\s+web|online)|google|find\s+(?:me\s+)?(?:links|sources|articles)|research\s+(?:on|about|into)\b)\b",
    re.IGNORECASE,
)
_RESEARCH_OPT_OUT_RE = re.compile(
    r"\b(?:don['’]?t|do\s+not|never|no\s+need\s+to)\b"
    r"[^.?!]{0,20}\b(?:look(?:ing)?\s+up|search|research|find|"
    r"google\s+(?:it|that|this|anything))\b"
    r"|\b(?:don['’]?t|do\s+not|never)\s+google\b",
    re.I,
)
_RESEARCH_REQUEST_PREFIX = re.compile(
    r"^(?:please\s+)?(?:can you\s+|could you\s+)?"
    r"(?:look(?:ing)?\s+up|search\s+(?:for|the\s+web\s+for|online\s+for)|"
    r"google|find\s+(?:me\s+)?(?:links|sources|articles)\s+(?:on|about|for)|"
    r"research\s+(?:on|about|into))\s+",
    re.IGNORECASE,
)
_RESEARCH_LINKS_SUFFIX = re.compile(
    r"(?:\s*,\s*|\s+and\s+|\s+)"
    r"(?:give|send|show)\s+me\s+(?:some\s+)?(?:links|sources)\.?$",
    re.IGNORECASE,
)
_RESEARCH_WITH_LINKS_SUFFIX = re.compile(
    r"\s+with\s+(?:links|sources)\.?$",
    re.IGNORECASE,
)
_SEE_ASK_RE = re.compile(
    r"\b(see|seeing|camera|look|looking|watch|face)\b", re.IGNORECASE)
_SEE_OPENER_RE = re.compile(
    r"^\s*I (?:can )?see you\b[^.!?]*[.!?]\s*", re.IGNORECASE)
# Questions about the owner as the camera shows him. "Look at me" alone is
# the camera-on switch and never reaches this.
_CAMERA_ASK_RE = re.compile(
    r"\b(?:can|do|could) you see me\b|\bsee me\b|\blook at me and\b"
    r"|\bwhat am i (?:holding|wearing|doing with my hands?)\b"
    r"|\bwhat(?:'s| is) in my hands?\b|\bhow many fingers\b"
    r"|\bam i (?:waving|smiling|frowning|pointing)\b"
    r"|\bwhat do i look like\b|\bhow do i look\b"
    r"|\b(?:through|on|in) (?:the|your|my) (?:camera|webcam)\b",
    re.IGNORECASE,
)
_MARKDOWN_LINK_RE = re.compile(r"\[([^\]]+)\]\(([^)\s]+)\)")
_BARE_URL_RE = re.compile(r"https?://\S+")
_FILE_DELETE_RE = re.compile(r"\b(delete|remove|trash)\b", re.I)
_FILE_PATH_TOKEN_RE = re.compile(r"^(?:/|~/|[A-Za-z]:\\)")
_EMAIL_DRAFT_RE = re.compile(
    r"\b(draft|write|compose|prepare)\b[^.?!]{0,60}\b(e-?mail|reply)\b",
    re.IGNORECASE,
)
_REVISE_DRAFT_RE = re.compile(
    r"\b(?:(?:that|last|previous|same)\s+(?:draft|email|one)|this\s+draft|"
    r"the\s+(?:last|previous)\s+(?:draft|email)|"
    r"revise|rewrite|reword|redo|tweak|"
    r"make\s+(?:it|that|this)\s+"
    r"(?:shorter|longer|softer|friendlier|more\s+\w+|less\s+\w+))\b",
    re.IGNORECASE,
)
_QUOTED_PHRASES_RE = re.compile(
    r'"(?P<double>[^"]*)"|“(?P<curly>[^”]*)”|'
    r"(?<!\S)'(?P<single>[^']*)'(?!\S)",
    re.DOTALL,
)
_AGAIN = re.compile(
    r"(?:(?:ok|okay|alright|yeah|now)(?:,\s*|\s+))?"
    r"(?:again|(?:do|run|try)\s+(?:that|it|this)\s+again|try\s+again|"
    r"redo\s+(?:that|it)|one\s+more\s+time|"
    r"(?:do|run)\s+(?:that|it)\s+one\s+more\s+time)"
    r"(?:\s+please)?"
)

# Capabilities that change the owner's machine or touch his screen: parked
# for approval, never dispatched on Flint's say-so.
GATED = frozenset({"os.apply", "ui.act", "files.change"})


def needs_owner(task: Task, cfg: dict | None = None) -> bool:
    """Whether this task waits for the owner's Approve. Always for the
    GATED capabilities; for code.test, unless it's the default test of code
    he has just written in his own scratch folder."""
    if task.capability in GATED:
        return True
    if task.capability == "code.test":
        from flint.worker.handlers.code import needs_owner_ok

        artifact_dir = ((cfg or {}).get("core") or {}).get("artifact_dir")
        return needs_owner_ok(task.inputs, artifact_dir) is not None
    return False
VOICE_STYLE = ("He said this out loud, and your reply will be spoken to him by a voice. "
               "Talk the way you would face to face: natural spoken sentences, usually "
               "one to three. No lists, headings, code, links, file paths or symbols; "
               "say numbers the way people say them. If the real answer needs something "
               "long, such as code, a table or a document, say the gist in a sentence "
               "or two, then a line containing only ---, then the full detail for the "
               "screen.")


def hands_outcome(result: TaskResult) -> str:
    """The short past-tense phrase for the Hands card, next to the description
    it already shows."""
    if not result.ok:
        return f"failed: {result.error}"
    return str(result.data.get("did") or result.summary or "done")


def describe_gated(task: Task) -> str:
    """The sentence on the approval card."""
    action = str(task.inputs.get("action", "?"))
    args = task.inputs.get("args") or {}
    if task.capability == "files.change":
        from flint.worker.handlers.files import describe_action
        return describe_action(action, task.inputs)
    if task.capability == "code.test":
        from flint.worker.handlers.code import describe_test
        return describe_test(task.inputs)
    if task.capability == "ui.act":
        from flint.worker.handlers.hands import describe_action
    else:
        from flint.worker.handlers.oscontrol import describe_action
    return describe_action(action, args)


_SPOKEN_PROJECT_RE = re.compile(
    r"(?:please\s+)?(?:(?:can|could|will|would)\s+you\s+)?(?:please\s+)?"
    r"(?:start|create|make|begin|set\s+up)\s+(?:me\s+)?(?:a\s+|the\s+|my\s+)?"
    r"(?:new\s+)?project\s+(?:called|named)\s+(.+)", re.IGNORECASE)
_AND_MORE_WORK_RE = re.compile(
    r"[.;!?]\s|,?\s+(?:and|then)\s+(?:then\s+)?(?:please\s+)?"
    r"(?:add|ask|build|create|design|draft|find|make|open|plan|put|read|research|"
    r"run|save|search|set|show|start|tell|test|write)\b", re.IGNORECASE)


def _spoken_project_name(plain: str) -> str | None:
    """The name in "start a project called Drone". None when the message asks
    for more than that; the planner takes those."""
    match = _SPOKEN_PROJECT_RE.fullmatch(plain)
    if not match or _AND_MORE_WORK_RE.search(match.group(1)):
        return None
    name = re.sub(r"(?:\s+for\s+me)?(?:,?\s+please)?$", "", match.group(1).strip(),
                  flags=re.IGNORECASE)
    return name.strip(" \"'“”‘’") or None


def _research_query(message: str) -> str:
    query = _RESEARCH_REQUEST_PREFIX.sub("", message, count=1)
    query = _RESEARCH_LINKS_SUFFIX.sub("", query)
    query = _RESEARCH_WITH_LINKS_SUFFIX.sub("", query)
    query = query.strip().rstrip(".,;:!?").strip()
    return query or message


def _procedure_problem(body: str, step: str) -> str:
    prefix = f"{step} failed:"
    if body.startswith(prefix):
        detail = body[len(prefix):].strip()
        return f"{step}: {detail}" if detail else step
    return body


def _drop_camera_opener(reply: str, message: str) -> str:
    if _SEE_ASK_RE.search(message):
        return reply
    trimmed = _SEE_OPENER_RE.sub("", reply, count=1)
    return trimmed if trimmed.strip() else reply


def _quoted_phrases(message: str) -> list[str]:
    phrases = []
    seen = set()
    for match in _QUOTED_PHRASES_RE.finditer(message):
        phrase = next(value for value in match.groups() if value is not None)
        phrase = phrase.strip()
        if not 1 <= len(phrase) <= 200 or phrase in seen:
            continue
        seen.add(phrase)
        phrases.append(phrase)
        if len(phrases) == 5:
            break
    return phrases


def _draft_recipient(message: str) -> str:
    to_match = re.search(
        r"\b(?i:e-?mail|reply|message|note)\s+"
        r"(?:(?i:back)\s+)?(?i:to)\s+"
        r"([\w.+-]+@[\w-]+(?:\.[\w-]+)+|"
        r"the\s+[a-z]\w*|"
        r"[A-Z][\w'-]*(?:\s+[A-Z][\w'-]*)?)",
        _QUOTED_PHRASES_RE.sub("", message),
    )
    return to_match.group(1) if to_match else ""


_NUMBER = r"-?\d+(?:\.\d+)?"
_OPERATORS = {
    "+": "+", "plus": "+", "-": "-", "minus": "-",
    "*": "*", "x": "*", "×": "*", "times": "*", "multiplied by": "*",
    "/": "/", "÷": "/", "divided by": "/", "over": "/",
}
_SUM_RE = re.compile(
    r"^(?:flint[,\s]+)?(?:what(?:'s|\s+is)|how\s+much\s+is|calculate|work\s+out)?\s*"
    rf"({_NUMBER})\s*(multiplied by|divided by|plus|minus|times|over|[-+*x×/÷])\s*({_NUMBER})"
    r"\s*[?.!]*$",
    re.IGNORECASE,
)


# While a reply streams to the owner's page, this holds where each sentence
# goes (set by the server for that one conversation turn; .owner is the task
# it belongs to, so background work that inherits it never streams).
REPLY_SINK: contextvars.ContextVar = contextvars.ContextVar("reply_sink", default=None)
# Kept on a reply he was talked over in, so the next turn knows he was cut off.
INTERRUPTED_MARK = "[you cut me off here]"


def unquote_reply(reply: str) -> str:
    """The model sometimes wraps its whole answer in quote marks, as if
    writing a line of dialogue; the panel showed them and the voice read
    them. Remove one pair that wraps the whole reply and nothing else."""
    text = (reply or "").strip()
    for left, right in (('"', '"'), ("“", "”")):
        inner = text[1:-1]
        if (len(text) > 2 and text.startswith(left) and text.endswith(right)
                and left not in inner and right not in inner):
            return inner.strip()
    return text


def simple_arithmetic(message: str) -> str | None:
    """A finding for "what's 12 times 7?": two numbers and one operator,
    worked out exactly here. Anything more involved goes to the planner."""
    match = _SUM_RE.match(message.strip())
    if not match:
        return None
    from decimal import Decimal, DivisionByZero, InvalidOperation

    left, word, right = match.groups()
    op = _OPERATORS[word.casefold()]
    a, b = Decimal(left), Decimal(right)
    try:
        value = {"+": a + b, "-": a - b, "*": a * b, "/": a / b if b else None}[op]
    except (DivisionByZero, InvalidOperation):
        value = None
    if value is None:
        return None
    if value == value.to_integral_value():
        shown = str(value.quantize(Decimal(1)))
    else:
        shown = format(value.normalize(), "f")
    symbol = {"+": "+", "-": "−", "*": "×", "/": "÷"}[op]
    return (f"[sum] OK (worked out exactly just now): "
            f"{left} {symbol} {right} = {shown}")


class Flint:
    def __init__(self, bus: Bus, cfg: dict) -> None:
        self.bus = bus
        self.cfg = cfg
        self.state = State(cfg["core"]["state_db"])
        if not self.state.setting("approved_folders"):
            self.state.set_setting("approved_folders", "[]")
        current_project = self.state.setting("current_project")
        current = self.state.project(current_project) if current_project else None
        self.active_project: str | None = (
            current_project if current and current["status"] == "active" else None
        )
        self.persona = PERSONA_PATH.read_text() if PERSONA_PATH.exists() else ""
        self.local_worker_id: str = cfg["worker"]["id"]
        self.quantum_on: bool = bool(quantum.settings(cfg)["enabled"])
        self.local_node_id: str = local_node_id()
        self._bg_tasks: set = set()   # background learners, kept referenced
        self._online_nodes: set[str] = set()   # heartbeating machines, last tick
        self._offline_nodes: set[str] = set()  # assigned machines absent, last tick
        self._assigned_seen: set[str] | None = None  # assignments known last tick
        self._talking = False   # a reply is being composed; the eyes hold still
        self._asked_at = 0.0    # when the message being answered arrived
        self.sight = Sight(cfg, self.state, busy=lambda: self._talking)
        self.cat = CatDesk(self.state)
        self.companion = Companion(
            cfg, self.state,
            llm_complete=lambda *args, **kwargs: llm.complete(*args, **kwargs),
            persona=self.persona, busy=lambda: self._talking,
        )
        self._companion_seen_finished_ids = {
            row["id"] for row in self.state.db.execute(
                "SELECT id FROM tasks WHERE finished_at IS NOT NULL "
                "AND status NOT IN ('queued','claimed','running','pending')"
            ).fetchall()
        }
        self.memory = Memory(self.state)
        self.presence = Presence(cfg, self.state)
        self._camera_evidence: dict | None = None
        self._hybrid_card: dict | None = None
        self._written = llm.written(cfg.get("core", {}))
        self.hands = Hands(self.local_worker_id)
        self.initiative = Initiative(
            self.state, cfg, offer=self.companion.offer)
        self.voiceprint = Voiceprint(self.state)
        self.self_review = SelfReview(self.state, cfg)

    def _approved_folders(self) -> list[str]:
        try:
            folders = json.loads(
                self.state.setting("approved_folders", "[]") or "[]")
        except (json.JSONDecodeError, TypeError):
            return []
        if not isinstance(folders, list):
            return []
        return [folder for folder in folders if isinstance(folder, str)]

    # ---- dispatch --------------------------------------------------------

    async def _dispatch(self, task: Task) -> TaskResult:
        """Submit, wait, retry, and let the local worker take over if nobody
        else does. The fallback is not a special path — the brain's own
        worker claims from the same queue as everyone else, just later."""
        if task.capability in {"files.local", "files.change"}:
            task.target = self.local_worker_id
            task.inputs["_folders"] = self._approved_folders()
        if task.capability in {"ui.act", "ui.windows"} and not task.target:
            task.target = self.local_worker_id
        if (task.capability == "code.test"
                and not task.inputs.get("workdir")
                and not task.artifacts and not task.depends_on
                and task.target in (None, self.local_worker_id)):
            # "Run it": the code came from an earlier message, so no upstream
            # step says where it is. Name the folder now, so the card does too.
            uri = self.state.latest_code_uri(task.project_id)
            folder = Path(url2pathname(urlparse(uri).path)).parent if uri else None
            if folder is not None and folder.is_dir():
                task.inputs["workdir"] = str(folder)
                task.target = self.local_worker_id
        if task.capability == "code.test" and task.artifacts:
            # It runs where the code landed (see code_test), whatever folder
            # the planner guessed, so the card must name that one.
            made = [str(Path(url2pathname(urlparse(uri).path)).parent)
                    for uri in task.artifacts if uri.startswith("file:")]
            if made and task.inputs.get("workdir") not in made:
                task.inputs["workdir"] = made[0]
        # OS changes and touches on a machine never run on Flint's
        # judgment. Park them; the owner's approval (shell button or
        # /approve) is what dispatches them. A machine-scoped hands grant is
        # the exception for ui.act, and STOP ends all grants.
        granted = False
        approved = (
            task.inputs.get("_approved") is True
            if task.capability == "files.change"
            else bool(task.inputs.get("_approved"))
        )
        if needs_owner(task, self.cfg) and not approved:
            if task.capability == "files.change":
                from flint.worker.handlers.files import _resolve_inside

                for key in ("path", "to"):
                    raw = task.inputs.get(key)
                    if not isinstance(raw, str):
                        continue
                    try:
                        task.inputs[key] = str(_resolve_inside(
                            raw, self._approved_folders()))
                    except (OSError, RuntimeError, ValueError):
                        pass
            description = describe_gated(task)
            machine = task.target or self.local_worker_id
            if machine.casefold() != self.local_worker_id.casefold():
                description = f"On {machine}: {description}"
            if task.capability == "ui.act" and self.hands.stopped_since(self._asked_at):
                return TaskResult(
                    task_id=task.id, worker_id="owner-stop", status="rejected",
                    error=f"'{description}' not done: the owner pressed STOP",
                )
            if task.capability == "ui.act" and self.hands.driving_on(machine):
                task.inputs["_approved"] = True
                task.inputs["_granted"] = True
                granted = True
            else:
                action_id = self.state.park_action(
                    task.project_id, description, task.to_json())
                return TaskResult(
                    task_id=task.id, worker_id="owner-approval", status="pending",
                    summary=f"'{description}' is queued as pending change #{action_id}, "
                            "awaiting your approval.",
                )
        if granted:
            result = await self._dispatch_now(task)
            self.hands.record(
                description, hands_outcome(result), result.ok, machine=machine)
            outcome = result.summary if result.ok else f"failed: {result.error}"
            self.state.notice(
                "hands", f"Hands (driving on {machine}): {outcome}", task.project_id)
            return result
        return await self._dispatch_now(task)

    async def _dispatch_now(self, task: Task) -> TaskResult:
        while True:
            self.state.enqueue(task)
            # The lease is what lets the supervisor notice an abandoned task.
            # Without it, `expired_leases()` returns nothing forever and a
            # worker that sleeps mid-job takes the work silently with it.
            limit = task.timeout_s + CLAIM_GRACE_S
            self.state.lease(task.id, "queued", limit + 60)
            await self.bus.submit(task)

            waited = 0.0
            result: TaskResult | None = None
            fallback_announced = False
            nobody = 0.0
            while waited < limit and nobody < NOBODY_ONLINE_S:
                result = await self.bus.await_result(task.id, timeout=5.0)
                if result is not None:
                    break
                waited += 5.0
                workers = await self.bus.workers()
                nobody = 0.0 if any(
                    w.can(task.capability) for w in workers) else nobody + 5.0
                if not fallback_announced and scheduler.should_run_locally(
                    task, workers, self.local_worker_id,
                    waited, self.cfg["core"]["fallback_after_s"],
                ):
                    log.info("no remote worker for %s; the local worker will take it",
                             task.capability)
                    fallback_announced = True

            if result is not None:
                if task.capability == "screen.grab":
                    image_b64 = result.data.pop("image_b64", None)
                    if result.ok:
                        machine = task.target or result.worker_id or "remote machine"
                        if not image_b64:
                            result.summary = (
                                f"{machine}'s screen picture arrived without an image."
                            )
                            result.error = "screen capture result had no image"
                            result.status = "error"
                        else:
                            question = (
                                task.inputs.get("question") or task.prompt
                                or "What is on this screen? Describe what is visible."
                            )
                            try:
                                description = await llm.complete(
                                    f"{question}\n\nBe specific and concrete. Under 200 words.",
                                    self.cfg, system=VISION_SYSTEM,
                                    images=[image_b64],
                                    model=llm.vision_model(self.cfg), timeout=180,
                                )
                                result.summary = f"{machine}'s screen: {description}"
                            except Exception as exc:
                                result.summary = (
                                    f"{machine}'s screen picture arrived, but the vision "
                                    f"model failed: {exc}"
                                )
                                result.error = f"vision model failed: {exc}"
                                result.status = "error"
                self.state.finish(task.id, result.status, result.summary, result.error or "")
                for uri in result.artifacts:
                    self.state.add_artifact(task.project_id or "", task.id, uri)
                if result.ok or result.status == "rejected" or task.attempt >= task.max_retries:
                    return result
                if str(result.error or "").startswith("timed out after"):
                    return result   # the same limit again would end the same way
                log.warning("task %s failed (%s), retry %d/%d",
                            task.id, result.error, task.attempt + 1, task.max_retries)
            else:
                self.state.finish(task.id, "error", error="no worker answered in time")
                if task.attempt >= task.max_retries:
                    return TaskResult(
                        task_id=task.id, worker_id="none", status="error",
                        error=f"no worker finished {task.capability} within {waited:.0f}s",
                    )

            # Retry as a NEW task id, so the old ledger row and the old result
            # future stay intact and the attempt history is readable.
            task = replace(task, id=_new_id("task"), attempt=task.attempt + 1)

    async def _run_graph(self, tasks: list[Task],
                         offline: dict[str, str] | None = None) -> dict[str, TaskResult]:
        """Execute the DAG, running everything whose dependencies are met
        concurrently. A flat list would serialise work with no reason to be
        sequential.

        Steps that need a capability only an offline machine offers are
        refused here, not queued: nothing would claim them, and the owner is
        better served by "the zenbook is off" now than a timeout later."""
        results: dict[str, TaskResult] = {}
        remaining = {t.id: t for t in tasks}
        for task in tasks:
            machine = (offline or {}).get(task.capability)
            if machine:
                results[task.id] = TaskResult(
                    task_id=task.id, worker_id="none", status="rejected",
                    error=f"needs {task.capability}, which only {machine} offers, "
                          f"and {machine} is offline; nothing was done",
                )
                remaining.pop(task.id)

        while remaining:
            ready = [
                t for t in remaining.values()
                if all(dep in results for dep in t.depends_on)
            ]
            resolved = False
            for task in ready[:]:
                waiting = [d for d in task.depends_on
                           if results[d].status == "pending"]
                if waiting:
                    results[task.id] = TaskResult(
                        task_id=task.id, worker_id="owner-approval",
                        status="pending",
                        summary="waiting: depends on a change awaiting your approval",
                        error="",
                    )
                    remaining.pop(task.id)
                    ready.remove(task)
                    resolved = True
                    continue
                blocked = [d for d in task.depends_on
                           if results[d].status == "rejected" and results[d].worker_id == "none"]
                if blocked:
                    results[task.id] = TaskResult(
                        task_id=task.id, worker_id="none", status="rejected",
                        error="skipped: depends on a step that could not run",
                    )
                    remaining.pop(task.id)
                    ready.remove(task)
                    resolved = True
            if not ready and not remaining:
                break
            if not ready:
                if resolved:
                    continue
                for t in remaining.values():
                    results[t.id] = TaskResult(
                        task_id=t.id, worker_id="none", status="error",
                        error="dependency cycle or unmet dependency",
                    )
                break

            for task in ready:
                # Upstream summaries flow downstream, plus the URIs of what
                # was produced — never the artifact contents, or the context
                # saving is undone. A tester needs to know where the code is.
                upstream = [results[d].summary for d in task.depends_on if d in results]
                if upstream:
                    task.inputs["upstream"] = upstream
                task.artifacts = [
                    uri for d in task.depends_on if d in results
                    for uri in results[d].artifacts
                ]
                if task.capability == "code.test" and task.artifacts and not task.target:
                    # Only the machine that wrote the code has the file.
                    writers = {results[d].worker_id for d in task.depends_on
                               if d in results and results[d].artifacts}
                    task.target = next(
                        (w.worker_id for w in await self.bus.workers()
                         if w.worker_id in writers and w.can("code.test")), None)

            done = await asyncio.gather(*(self._dispatch(t) for t in ready))
            for task, result in zip(ready, done):
                results[task.id] = result
                remaining.pop(task.id, None)
        return results

    # ---- conversation loop ----------------------------------------------

    async def _network_capabilities(
        self, *, only: str | None = None,
    ) -> list[str]:
        """What the network can do right now, from live heartbeats.

        A sleeping Zenbook removes code.write from the menu, so Flint plans
        around its absence instead of queueing work nobody will claim.
        """
        implemented = registered_capabilities()
        available: set[str] = set()
        for worker in await self.bus.workers():
            if only is not None and worker.worker_id.casefold() != only.casefold():
                continue
            for cap in worker.capabilities:
                if cap.endswith(".*"):
                    available |= {c for c in implemented if c.startswith(cap[:-1])}
                else:
                    available.add(cap)
        return sorted(available)

    ATTACH_ROUTES = (
        ({".png",".jpg",".jpeg",".webp",".gif",".bmp"}, "vision.describe", 240),
        ({".mp4",".mov",".mkv",".webm",".avi",".m4v"}, "media.video", 600),
        ({".pdf",".txt",".md"}, "research.document", 300),
    )

    def _attachment_tasks(self, attachments: list[str], message: str,
                          available: set[str] | None = None) -> list[Task]:
        """Files the user showed him. Routed by type, deterministically — a
        7B planner should never be between an uploaded image and the vision
        model. When the preferred capability is not offered anywhere on the
        network (no vision model yet), the file degrades honestly to
        media.inspect rather than dispatching into a void."""
        tasks = []
        for raw in attachments:
            path = str(raw)
            ext = ("." + path.rsplit(".", 1)[-1].lower()) if "." in path else ""
            if ext in _VIDEO_EXTS and _WATCH_TOGETHER.search(message):
                tasks.append(Task(
                    capability="media.watch", prompt=message,
                    inputs={"path": path, "title": Path(path).stem},
                    timeout_s=7200,
                ))
                continue
            for exts, capability, timeout in self.ATTACH_ROUTES:
                if ext in exts and (available is None or capability in available):
                    inputs = ({"paths": [path]} if capability == "research.document"
                              else {"path": path, "question": message})
                    tasks.append(Task(capability=capability, prompt=message,
                                      inputs=inputs, timeout_s=timeout))
                    break
            else:
                tasks.append(Task(capability="media.inspect", prompt=message,
                                  inputs={"path": path}, timeout_s=120))
        return tasks

    async def _offline_hands(self, available: list[str]) -> dict[str, str]:
        """Capabilities the household has on paper but not on the bus right
        now, mapped to the machine that offers them: a sleeping Zenbook takes
        code.write with it. The planner still plans for them so the refusal
        can name the step and the machine, instead of quietly planning around
        a hole."""
        live = await self.live_workers_by_node()
        out: dict[str, str] = {}
        for row in self.state.all_nodes():
            if row["node_id"] in live:
                continue
            for cap in json.loads(row.get("capabilities") or "[]"):
                if cap not in available:
                    out.setdefault(cap, row.get("name") or row["node_id"])
        return out

    def _brain_name(self) -> str:
        return self.local_worker_id

    def _known_machines(self) -> dict[str, tuple[str, str]]:
        names = {}
        for row in self.state.all_nodes():
            name = (row.get("name") or "").strip()
            if name:
                names.setdefault(name.casefold(), (name, name))
        names[self.local_worker_id.casefold()] = (
            self.local_worker_id, self.local_worker_id)
        for alias in ("this computer", "my computer", "brain"):
            names[alias] = (self._brain_name(), self.local_worker_id)
        if self.local_worker_id.casefold() != "desktop":
            names.setdefault("desktop", ("desktop", "desktop"))
        return names

    def _hands_resolver(self):
        names = self._known_machines()

        def resolve(name: str) -> str | None:
            match = names.get(name.casefold())
            return match[0] if match else None

        resolve.known_names = sorted(
            {display for _, display in names.values()}, key=str.casefold)
        return resolve

    async def _hands_command_reply(self, message: str) -> str | None:
        reply = self.hands.command(message, self._hands_resolver())
        command = self.hands.last_command
        if not reply or not command or command[0] != "grant":
            return reply
        machine = command[1]
        if machine is None or machine.casefold() == self.local_worker_id.casefold():
            return reply
        try:
            workers = await self.bus.workers()
        except Exception:
            workers = []
        joined = any(
            "ui.act" in worker.capabilities
            and machine.casefold() in {
                worker.worker_id.casefold(),
                (worker.node_id or "").casefold(),
            }
            for worker in workers
        )
        if not joined:
            reply += (
                f" {machine} hasn't joined with hands yet: run join-hands.bat on it."
            )
        return reply

    def _machine_name_pattern(self, names: dict[str, tuple[str, str]]) -> str:
        return "|".join(
            re.escape(name) for name in sorted(names, key=len, reverse=True))

    def _named_machine(self, message: str) -> str | None:
        names = self._known_machines()
        if not names:
            return None
        match = re.search(
            r"\b(?:on|using|with)\s+(?:my\s+|the\s+)?("
            + self._machine_name_pattern(names) + r")\b",
            message, re.IGNORECASE,
        )
        return names[match.group(1).casefold()][1] if match else None

    async def _machine_context(
        self,
    ) -> tuple[str, list[WorkerAdvert]]:
        workers = [w for w in await self.bus.workers() if w.capabilities]
        lines = []
        for worker in sorted(workers, key=lambda item: item.worker_id.casefold()):
            role = self.state.setting(
                f"machine_role:{worker.worker_id.casefold()}", "")
            description = f"- {worker.worker_id}"
            if role:
                description += f" — {role}"
            description += (
                f"; capabilities: {', '.join(worker.capabilities)}"
                f"; full: {', '.join(worker.full) or 'none'}"
            )
            lines.append(description)
        return "\n".join(lines), workers

    async def _machine_command(self, message: str) -> str | None:
        plain = re.sub(
            r"^flint(?:,\s*|\s+)", "", message.strip(), flags=re.IGNORECASE
        ).rstrip(" \t\r\n.,!?;:").strip()
        names = self._known_machines()
        pattern = self._machine_name_pattern(names)
        if re.fullmatch(
                r"what are my machines|what(?:'|’)s each machine doing|machines",
                plain, re.IGNORECASE):
            workers = {
                worker.worker_id.casefold(): worker
                for worker in await self.bus.workers()
                if worker.capabilities
            }
            actual = {
                row["name"].strip().casefold(): row["name"].strip()
                for row in self.state.all_nodes() if row.get("name")
            }
            actual[self.local_worker_id.casefold()] = self.local_worker_id
            lines = []
            for display in sorted(actual.values(), key=str.casefold):
                target = display
                worker = workers.get(target.casefold())
                status = (
                    "offline" if worker is None
                    else "busy" if worker.queue_depth or worker.full
                    else "online"
                )
                line = f"{display}: {status}"
                if worker:
                    line += f" ({', '.join(worker.capabilities)})"
                role = self.state.setting(f"machine_role:{target.casefold()}", "")
                if role:
                    line += f" — {role}"
                lines.append(line)
            return "\n".join(lines) or "No machines are known yet."

        role = re.fullmatch(
            rf"(?:the\s+|my\s+)?({pattern})\s+is\s+(?:for|my)\s+(.+)",
            plain, re.IGNORECASE,
        ) if pattern else None
        if role:
            display, target = names[role.group(1).casefold()]
            purpose = role.group(2).strip()
            self.state.set_setting(
                f"machine_role:{target.casefold()}", purpose)
            return f"Got it, the {display} is for {purpose}."

        pin = re.fullmatch(
            rf"(?:project\s+)?(.+?)\s+(?:is|lives)\s+on\s+"
            rf"(?:my\s+|the\s+)?({pattern})",
            plain, re.IGNORECASE,
        ) if pattern else None
        if pin:
            project = self.state.find_project(pin.group(1).strip())
            if project:
                display, target = names[pin.group(2).casefold()]
                self.state.set_project_machine(project["id"], target)
                return f"Okay, {project['name']} lives on the {display}."
        return None

    @staticmethod
    def _is_reroute_yes(message: str) -> bool:
        plain = message.strip().casefold().rstrip(" \t\r\n.,!?")
        return bool(re.fullmatch(
            r"(?:yes|yeah|yep|sure|ok|okay|do it|go ahead)(?: please)?",
            plain,
        ))

    @staticmethod
    def _is_reroute_no(message: str) -> bool:
        plain = message.strip().casefold().rstrip(" \t\r\n.,!?")
        return bool(re.fullmatch(
            r"(?:no|nope|wait|never mind|never-mind|not now)", plain))

    async def _pending_reroute_reply(
        self, message: str, via: str,
    ) -> tuple[str, str | None] | None:
        raw = self.state.setting("pending_reroute", "")
        if not raw:
            return None
        try:
            pending = json.loads(raw)
            created_at = float(pending["at"])
            machine = str(pending["machine"])
        except (TypeError, ValueError, KeyError, json.JSONDecodeError):
            self.state.set_setting("pending_reroute", "")
            return None
        age = time.time() - created_at
        if age < 0 or age >= 10 * 60:
            self.state.set_setting("pending_reroute", "")
            return None
        if self._is_reroute_yes(message):
            self.state.set_setting("pending_reroute", "")
            project_id = pending.get("project_id")
            attachments = pending.get("attachments", [])
            if not isinstance(attachments, list):
                attachments = []
            else:
                attachments = [str(path) for path in attachments]
            if pending.get("kind") == "resume" and project_id:
                return await self._resume(
                    str(project_id), str(project_id), via=via,
                    request_message=str(pending["message"]),
                    forced_target=self.local_worker_id,
                )
            rerouted = await self._converse(
                str(pending["message"]), project_id, attachments,
                via=via, forced_target=self.local_worker_id, remember=False,
            )
            return rerouted, project_id
        if self._is_reroute_no(message):
            self.state.set_setting("pending_reroute", "")
            return f"Okay, I'll leave it for the {machine}.", pending.get("project_id")
        self.state.set_setting("pending_reroute", "")
        return None

    async def _route_tasks(
        self, tasks: list[Task], message: str, project_id: str | None,
        workers: list[WorkerAdvert], *, forced_target: str | None = None,
        kind: str | None = None, attachments: list[str] | None = None,
    ) -> str | None:
        project = self.state.project(project_id) if project_id else None
        named = self._named_machine(message)
        project_target = project.get("machine") if project else None
        target = forced_target or named or project_target
        if forced_target or named:
            for task in tasks:
                task.target = target
        elif project_target:
            for task in tasks:
                if (
                    task.capability not in {"screen.grab", "ui.windows", "ui.act"}
                    or not task.target
                ):
                    task.target = project_target
        for task in tasks:
            if task.capability == "media.play" and not named:
                task.target = self.local_worker_id
            if task.capability in {"files.local", "files.change", "quantum.run"}:
                task.target = self.local_worker_id

        by_target: dict[str, list[Task]] = {}
        for task in tasks:
            if task.target:
                by_target.setdefault(task.target, []).append(task)
        for machine, planned in by_target.items():
            advert = next(
                (worker for worker in workers
                 if worker.worker_id.casefold() == machine.casefold()),
                None,
            )
            if machine.casefold() == self.local_worker_id.casefold():
                unsupported = next(
                    (task.capability for task in planned
                     if advert is None or not advert.can(task.capability)),
                    None,
                )
                if unsupported:
                    return (
                        f"The {self._brain_name()} isn't set up for that "
                        f"({unsupported}).")
                continue
            reason = ""
            capability = ""
            if advert is None:
                reason = "offline"
            elif all(advert.is_full(task.capability) for task in planned):
                reason = "busy"
            else:
                unsupported = next(
                    (task.capability for task in planned
                     if not advert.can(task.capability)),
                    None,
                )
                if unsupported:
                    reason = "capability"
                    capability = unsupported
            if not reason:
                continue
            pending = {
                "message": message, "project_id": project_id,
                "machine": machine, "reason": reason, "at": time.time(),
                "attachments": [str(path) for path in attachments or []],
            }
            if kind:
                pending["kind"] = kind
            self.state.set_setting("pending_reroute", json.dumps(pending))
            if reason == "offline":
                reply = f"The {machine}'s offline right now."
            elif reason == "busy":
                reply = f"The {machine}'s busy with something else right now."
            else:
                reply = f"The {machine} isn't set up for that ({capability})."
            if project and project_target and not named and not forced_target:
                reply = f"{project['name']} lives on the {machine}. {reply}"
            return (
                reply + f" Want me to do it on the {self._brain_name()} instead?")
        return None

    def _owner_briefing(self) -> str:
        """What Flint currently knows about his friend. The fresh-start
        persona promises he learns you over time; this is where that memory
        actually enters his context."""
        facts = self.state.known_facts("owner")
        if not facts:
            return ""
        lines = []
        for f in facts:
            tag = " (inferred)" if f["confidence"] == "inferred" else ""
            line = fact_line(f["key"], f["value"])
            if line != f["value"]:
                line = f"{f['key'].replace('_', ' ')}: {f['value']}"
            lines.append(f"  - {line}{tag}")
        return ("What you know about him (learned over time; use "
                "it naturally, do not recite it):\n" + "\n".join(lines))

    _CHAT_ONLY = frozenset({
        "", "hi", "hello", "hey", "good morning", "good afternoon",
        "good evening", "good night", "how are you", "thanks", "thank you",
        "got it",
    })

    def _might_need_work(self, message: str) -> bool:
        """Only a message that asks for something done goes to the planner.
        Asking the model "is this a job?" cost about 40 s on the Zenbook's
        processor for "how are you doing today?"; plain conversation goes
        straight to his reply. A word for an action, a thing he can act on
        (a file, a video, a window, a machine) or a polite request is enough
        to send it on, so a real request is rarely mistaken for chat."""
        said = _ABOUT_HIM_RE.sub(" ", message.casefold()).strip()
        if said.rstrip(".!?") in self._CHAT_ONLY:
            return self._named_machine(message) is not None
        return (
            self._named_machine(message) is not None
            or _WORK_CUE_RE.search(said) is not None
        )

    # A pause this long ends a conversation: coming back the next day and
    # saying "hello" starts a new one instead of rereading yesterday's. Without
    # it, an old topic (YouTube, 1.5 days old) opened every greeting, and each
    # reply about it kept it among the last six turns, so it never faded.
    CONVERSATION_GAP_S = 2 * 60 * 60
    SMALL_TALK_TURNS = 2

    def _recent_conversation(self, project_id: str | None, *,
                             small_talk: bool = False) -> str:
        turns = self.state.recent_turns_at(project_id, limit=6)
        kept: list[tuple[str, str]] = []
        newer = time.time()
        for role, text, at, _via in reversed(turns):
            if newer - float(at or 0) > self.CONVERSATION_GAP_S:
                break
            kept.append((role, text))
            newer = float(at or 0)
        kept.reverse()
        if small_talk:
            kept = kept[-self.SMALL_TALK_TURNS:]
        return "\n".join(
            f"{role}: {text if len(text) <= 400 else text[:250] + ' … ' + text[-147:]}"
            for role, text in kept
        )

    async def _asleep_reply(
        self, message: str, project_id: str | None, via: str,
    ) -> str:
        asleep_since = self.companion.asleep_since
        asleep_at = datetime.fromtimestamp(asleep_since).strftime("%H:%M")
        guest_note = (
            f"The owner is asleep (since {asleep_at}, local time). Whoever is "
            "talking may not be him: treat them as a guest. Be friendly and "
            "natural, and tell them he's asleep if it's relevant. Share nothing "
            "about his projects, messages, files, memories, plans, schedule or "
            "anything he has told you, and do nothing on his computers for them. "
            "Recognising someone grants no permissions. If it is him, he can say "
            "he's up."
        )
        presence = self.presence.briefing()
        briefing = f"{presence}\n\n{guest_note}" if presence else guest_note
        rows = self.state.db.execute(
            "SELECT role, body FROM conversation "
            "WHERE project_id IS ? AND at >= ? AND via = 'guest' "
            "ORDER BY id DESC LIMIT ?",
            (project_id, asleep_since, 6),
        ).fetchall()

        def format_turn(row):
            body = row["body"]
            if len(body) > 400:
                body = body[:250] + " … " + body[-147:]
            return f"{row['role']}: {body}"

        recent = "\n".join(format_turn(row) for row in reversed(rows))
        reply = await self._speak_via(message, briefing, recent, [], via)
        self.state.log_turn(
            "User", message, project_id, at=self._asked_at,
            via="guest",
        )
        logged_reply = split_spoken(reply)[0] if via == "voice" else reply
        self.state.log_turn(
            "Flint", logged_reply, project_id, at=self._asked_at,
            via="guest")
        return reply

    def _save_last_run(
        self, message: str, project_id: str | None,
        attachments: list[str] | None, tasks: list[Task],
    ) -> None:
        task_data = []
        for task in tasks:
            data = json.loads(task.to_json())
            data["inputs"] = {
                key: value
                for key, value in data.get("inputs", {}).items()
                if not key.startswith("_")
            }
            task_data.append(data)
        self.state.set_setting("last_run", json.dumps({
            "message": message,
            "project_id": project_id,
            "attachments": [str(path) for path in attachments or []],
            "tasks": task_data,
            "at": time.time(),
        }, ensure_ascii=False))

    async def _again_reply(
        self, message: str, project_id: str | None, via: str,
    ) -> tuple[str, str | None] | None:
        normalized = message.strip().rstrip(" .!?").casefold()
        if _AGAIN.fullmatch(normalized) is None:
            return None

        no_run = "I haven't done anything recently to do again. What should I do?"
        raw = self.state.setting("last_run")
        try:
            saved = json.loads(raw)
            if not isinstance(saved, dict):
                return no_run, project_id
            stored_message = saved.get("message")
            stored_project = saved.get("project_id")
            attachments = saved.get("attachments")
            task_data = saved.get("tasks")
            saved_at = saved.get("at")
            if (
                not isinstance(stored_message, str)
                or not stored_message
                or (stored_project is not None
                    and not isinstance(stored_project, str))
                or not isinstance(attachments, list)
                or not all(isinstance(path, str) for path in attachments)
                or not isinstance(task_data, list)
                or not task_data
                or isinstance(saved_at, bool)
                or not isinstance(saved_at, (int, float))
                or time.time() - saved_at > 24 * 60 * 60
            ):
                return no_run, project_id
            tasks = []
            for item in task_data:
                if not isinstance(item, dict):
                    return no_run, project_id
                task = Task.from_json(json.dumps(item))
                inputs = {
                    key: value for key, value in task.inputs.items()
                    if not key.startswith("_")
                }
                tasks.append(replace(task, inputs=inputs))
            if not tasks or len({task.id for task in tasks}) != len(tasks):
                return no_run, project_id
            new_ids = {task.id: _new_id("task") for task in tasks}
            tasks = [
                replace(
                    task,
                    id=new_ids[task.id],
                    depends_on=[new_ids.get(dep, dep) for dep in task.depends_on],
                    attempt=0,
                    idempotency_key=(
                        f"again:{new_ids[task.id]}"
                        if task.idempotency_key else None
                    ),
                    created_at=time.time(),
                    inputs={
                        key: value for key, value in task.inputs.items()
                        if not key.startswith("_")
                    },
                )
                for task in tasks
            ]
        except (KeyError, TypeError, ValueError):
            return no_run, project_id

        saved_targets = {task.target for task in tasks}
        forced_target = (
            next(iter(saved_targets))
            if len(saved_targets) == 1 and None not in saved_targets
            else None
        )
        _, adverts = await self._machine_context()
        reroute = await self._route_tasks(
            tasks, stored_message, stored_project, adverts,
            forced_target=forced_target, attachments=attachments,
        )
        if reroute:
            return reroute, stored_project

        recent = self._recent_conversation(stored_project)
        briefing, _ = self._conversation_briefing(
            stored_project, message=stored_message)
        records, checked = await self._run_and_check(tasks, {})
        self._save_last_run(stored_message, stored_project, attachments, tasks)
        reply = await self._speak_and_attach(
            f"{stored_message} (again — the owner asked to repeat it)",
            tasks, records, checked, briefing, recent, via=via,
        )
        return reply, stored_project

    def _conversation_briefing(
        self, project_id: str | None, base: str | None = None, *,
        message: str = "", include_pending: bool = True,
        for_planner: bool = False, small_talk: bool = False,
    ) -> tuple[str, list[dict]]:
        briefing = base if base is not None else (
            self.state.briefing(project_id, recent_work=not small_talk)
            if project_id else "")
        memory_briefing = (
            self.memory.procedures_briefing(message, project_id)
            if for_planner else self.memory.briefing(message, project_id)
        )
        talk_briefings = (
            ()
            if for_planner
            else (
                self.memory.style_briefing(),
                self.memory.followups_briefing(),
            )
        )
        # What stays the same from one message to the next goes first, so
        # Ollama can reuse its reading of it; what depends on this message
        # (memory recalled for it) and what changes by the second (the
        # screen's "last frame is from 3s ago") goes last.
        for part in (
            self._owner_briefing(), self.self_review.briefing(), *talk_briefings,
            self.hands.briefing(), self.presence.briefing(),
            memory_briefing, self.sight.briefing(),
        ):
            if part:
                briefing = (briefing + "\n\n" + part) if briefing else part
        pending = self.state.undelivered() if include_pending else []
        if pending:
            briefing += (
                "\n\nHappened since your last reply (these are facts and supersede "
                "anything said earlier in the conversation; mention briefly, and "
                "only if relevant to what the user is saying):\n"
                + "\n".join(f"  - {notice['body']}" for notice in pending)
            )
        return briefing, pending

    async def converse(self, message: str, project_id: str | None = None,
                       attachments: list[str] | None = None, *,
                       via: str = "text") -> str:
        self._asked_at = time.time()
        active_before = self.active_project
        self._talking = True
        self._camera_evidence = None
        try:
            self.companion.user_turn()
            if not self.companion.asleep:
                pending = self.state.undelivered()
                reroute_reply = await self._pending_reroute_reply(message, via)
                if reroute_reply is not None:
                    reply, reroute_project_id = reroute_reply
                    self._remember(
                        message, reply, pending, reroute_project_id, via=via)
                    return reply
            cat_reply = self.cat.command(message, project_id or self.active_project)
            if cat_reply is not None:
                self._remember(message, cat_reply, [], project_id, via=via)
                return cat_reply
            initiative_reply = (self._voiceprint_command(message)
                                or self._review_command(message)
                                or self._initiative_command(message, project_id))
            if initiative_reply is not None:
                self._remember(message, initiative_reply, [], project_id, via=via)
                return initiative_reply
            from flint.sphere import SPHERE   # the floating sphere: answered at once, no model
            sphere_reply = SPHERE.command(message)
            if sphere_reply is not None:
                self._remember(message, sphere_reply, [], project_id, via=via)
                return sphere_reply
            companion_reply = self.companion.command(message)
            if companion_reply is not None:
                self._remember(message, companion_reply, [], project_id, via=via)
                return companion_reply
            if self.companion.asleep:
                return await self._asleep_reply(message, project_id, via)
            pending = self.state.undelivered()
            sight_reply = self.sight.command(message)
            if sight_reply and not self.sight.open:
                self.presence.set_camera(False)
            recent_turns = self.state.recent_turns(project_id, limit=6)
            last_reply = next(
                (body for role, body in reversed(recent_turns) if role == "Flint"),
                None,
            )
            switched = (
                sight_reply or self.presence.command(message)
                or self.memory.command(message, last_reply=last_reply)
            )
            if not switched:
                switched = await self._hands_command_reply(message)
            if switched:
                self._remember(message, switched, [], project_id, via=via)
                return switched
            again_reply = await self._again_reply(message, project_id, via)
            if again_reply is not None:
                reply, project_id_used = again_reply
                self._remember(
                    message, reply, pending, project_id_used, via=via)
                return reply
            machine_reply = await self._machine_command(message)
            if machine_reply is not None:
                self._remember(message, machine_reply, pending, project_id, via=via)
                return machine_reply
            command = await self._project_command(message, project_id, via=via)
            if command is not None:
                reply, project_id_used = command
                self._remember(message, reply, pending, project_id_used, via=via)
                return reply
            return await self._converse(message, project_id, attachments, via=via)
        finally:
            self._talking = False
            if self.active_project and self.active_project != active_before:
                self.companion.event(
                    "project_opened", project_id=self.active_project)

    async def presence_frame(self, jpeg: bytes,
                             project_id: str | None = None,
                             client: str | None = None) -> dict:
        if not self.presence.can_observe:
            return {"camera": False}
        try:
            faces = await asyncio.to_thread(self.presence.analyze, jpeg)
        except Exception:
            self.presence.analysis_failed()
            return {"camera": False}
        self.presence.analysis_succeeded()

        row = self.state.db.execute(
            "SELECT MAX(at) AS at FROM conversation WHERE role='User' "
            "AND (via IS NULL OR via != 'guest')"
        ).fetchone()
        last_message_at = row["at"] if row and row["at"] is not None else None
        project_id = project_id or self.active_project
        result = self.presence.observe_faces(
            faces, last_message_at=last_message_at, client=client)
        if "faces" in result:
            self.presence.remember_frame(jpeg, result)
        if result.get("greet") and not self._talking and not self.companion.asleep:
            greeting = await self.greet(
                result["greet"].get("absent_s"), project_id)
            if greeting:
                result["greeting"] = greeting
                self.state.log_turn("Flint", greeting, project_id)
        return result

    async def greet(self, absent_s: int | None,
                    project_id: str | None = None) -> str:
        briefing, _ = self._conversation_briefing(
            project_id, include_pending=False)
        recent = self._recent_conversation(project_id)
        if absent_s is None:
            arrival = (
                "Your camera just recognised him sitting down at his desk; "
                "this is the first time you've seen him since you started."
            )
        else:
            minutes = max(1, round(absent_s / 60))
            arrival = (
                "Your camera just recognised him sitting down at his desk; "
                f"he was away about {minutes} minutes."
            )
        prompt = (
            f"{briefing}\n\nRecent conversation:\n{recent}\n\n{arrival}\n"
            "Say hello the way a friend would: one short spoken sentence, with "
            "no questions about tasks unless something in your notes genuinely "
            "matters. Do not say 'sir'.\n\n"
            f"{VOICE_STYLE}"
        )
        return await llm.complete(
            prompt, self.cfg, system=self.persona, timeout=600)

    async def _converse(self, message: str, project_id: str | None,
                        attachments: list[str] | None, *,
                        via: str = "text", forced_target: str | None = None,
                        remember: bool = True) -> str:
        pending = self.state.undelivered()

        def remember_reply(reply: str) -> None:
            if remember:
                self._remember(message, reply, pending, project_id, via=via)

        watch_paths = self._watch_path(message, attachments)
        if watch_paths:
            available = await self._network_capabilities()
            watch_tasks = [
                Task(
                    capability="media.watch", prompt=message,
                    inputs={"path": str(path), "title": path.stem},
                    project_id=project_id or self.active_project,
                    timeout_s=7200,
                )
                for path in watch_paths
            ]
            _, machine_adverts = await self._machine_context()
            reroute = await self._route_tasks(
                watch_tasks, message, project_id, machine_adverts,
                forced_target=forced_target, attachments=attachments,
            )
            if reroute:
                remember_reply(reroute)
                return reroute
            if "media.watch" not in available:
                reply = (
                    "I can't watch videos yet. The watcher isn't switched on: "
                    'uncomment "media.watch" in this machine\'s config (it needs '
                    "ffmpeg and a vision model)."
                )
                remember_reply(reply)
                return reply
            for watch_path, watch_task in zip(watch_paths, watch_tasks):
                self._schedule_watch(
                    watch_path, message, project_id, target=watch_task.target)
            names = [path.name for path in watch_paths]
            videos = " and ".join(names)
            reply = (
                f"Okay, watching {videos} now. It'll take me a while "
                "for a full film. I'll tell you what I thought when I'm done."
            )
            remember_reply(reply)
            return reply

        told_title = self._told_watch_title(message, attachments)
        if told_title:
            experience_id = self.state.add_experience(
                "watched", told_title, source="told",
                project_id=project_id or self.active_project,
            )
            self.memory.open(experience_id)
            briefing, pending = self._conversation_briefing(
                project_id, message=message)
            recent = self._recent_conversation(project_id)
            prompt = (
                f"He just told you he watched {told_title}. If you know it, "
                "give a brief honest take and say you know it from what you've "
                "read, not from seeing it with him. If you don't know it, say "
                "so. Then ask what he thought."
            )
            reply = await self._speak_via(
                prompt, briefing, recent, [], via)
            remember_reply(reply)
            return reply

        sum_finding = None if attachments else simple_arithmetic(message)
        small_talk = not attachments and (
            sum_finding is not None or not self._might_need_work(message))
        recent = self._recent_conversation(project_id, small_talk=small_talk)
        if not small_talk and self.initiative.following(project_id):
            # Something said about a project he follows: weighed later, in
            # the background, once the conversation pauses. Never in the way
            # of this reply.
            self.initiative.trigger(
                "conversation", f'He said: "{message[:600]}"',
                project_id=project_id, key=f"conversation:{uuid.uuid4().hex}")
        briefing, pending = self._conversation_briefing(
            project_id, message=message, small_talk=small_talk)

        offline: dict[str, str] = {}
        machine_adverts: list[WorkerAdvert] = []
        if attachments:
            available = await self._network_capabilities(only=forced_target)
            tasks = self._attachment_tasks(attachments, message, available=set(available))
        elif self._asks_about_camera(message):
            # "Can you see me?" is answered from a real, fresh camera frame,
            # or honestly not at all; the panel shows the frame as proof.
            reply = await self._speak_via(
                message, briefing, recent, [await self._fresh_camera_look(message)], via)
            remember_reply(reply)
            return reply
        elif self._asks_about_own_screen(message):
            # A fresh look beats a twenty-second-old glance, and the owner's
            # own screen never goes through the planner or a worker.
            reply = await self._speak_via(
                message, briefing, recent, [await self._fresh_look(message)], via)
            remember_reply(reply)
            return reply
        elif sum_finding is not None:
            # "What's 12 times 7?" needs no planner, worker or file: the
            # planner alone took 36 s on the Zenbook's processor.
            reply = await self._speak_via(
                message, briefing, recent, [sum_finding], via)
            remember_reply(reply)
            return reply
        elif quantum_ask := (
                self.quantum_on and quantum.request(message)):
            # Only these exact requests reach the quantum computer, never the
            # planner's guess, and never twice: its time is scarce.
            wait_s = quantum.settings(self.cfg)["wait_s"]
            tasks = [Task(
                capability="quantum.run", prompt=message, inputs=quantum_ask,
                project_id=project_id, target=self.local_worker_id,
                timeout_s=int(wait_s) + 300, max_retries=0,
            )]
        elif self.quantum_on and (choice := await self._choice(message, recent)):
            reply = await self._choose(message, choice, briefing, recent, via)
            remember_reply(reply)
            self._learn_in_background(message)
            return reply
        elif self._might_need_work(message):
            available = await self._network_capabilities()
            offline = await self._offline_hands(available)
            machine_briefing, machine_adverts = await self._machine_context()
            planner_briefing, _ = self._conversation_briefing(
                project_id, message=message, for_planner=True)
            tasks = await planner.plan(
                message, planner_briefing, self.cfg, project_id,
                available=sorted(set(available) | set(offline)),
                recent_conversation=recent,
                machines=machine_briefing,
                machine_adverts=machine_adverts,
            )
            stripped = _QUOTED_PHRASES_RE.sub("", message)
            research = _RESEARCH_RE.search(stripped)
            opt_out = _RESEARCH_OPT_OUT_RE.search(stripped)
            if (
                not tasks
                and research
                and opt_out is None
                and "research.web" in available
            ):
                tasks = [Task(
                    capability="research.web",
                    prompt=message,
                    inputs={"query": _research_query(message)},
                    project_id=project_id,
                )]
            if (
                not tasks
                and _FILE_DELETE_RE.search(message)
                and "files.change" in available
            ):
                candidates = [
                    token.rstrip(".,;:!?\"'")
                    for token in message.split()
                    if _FILE_PATH_TOKEN_RE.match(token)
                ]
                if len(candidates) == 1:
                    from flint.worker.handlers.files import _resolve_inside

                    try:
                        resolved = _resolve_inside(
                            candidates[0], self._approved_folders())
                    except (OSError, RuntimeError, ValueError):
                        resolved = None
                    if resolved is not None:
                        resolved_path = str(resolved)
                        tasks = [Task(
                            capability="files.change",
                            prompt=message,
                            inputs={"action": "delete", "path": resolved_path},
                            project_id=project_id,
                            idempotency_key=(
                                f"{project_id or 'adhoc'}:files-delete:"
                                f"{resolved_path}:{uuid.uuid4().hex}"
                            ),
                        )]
            if (
                not tasks
                and _EMAIL_DRAFT_RE.search(message)
                and not re.search(
                    r"\b(?:don['’]?t|do\s+not|never|no\s+need\s+to)\b"
                    r"[^.?!]{0,20}\b(?:draft|write|compose|prepare)\b",
                    _QUOTED_PHRASES_RE.sub("", message),
                    re.IGNORECASE,
                )
                and "email.draft" in available
            ):
                subject_match = re.search(
                    r"\babout\s+(?:the\s+|my\s+|our\s+)?(.+?)"
                    r"(?=\s+(?:that|which|and|saying|telling|asking)\b"
                    r"|[.,;!?]|$)",
                    message,
                    re.IGNORECASE,
                )
                to = _draft_recipient(message)
                subject = subject_match.group(1).strip() if subject_match else ""
                subject = subject[:80]
                if subject:
                    subject = subject[0].upper() + subject[1:]
                tasks = [Task(
                    capability="email.draft",
                    prompt=message,
                    inputs={
                        "instruction": message,
                        "tone": "professional",
                        "must_include": _quoted_phrases(message),
                        "to": to,
                        "subject": subject,
                    },
                    project_id=project_id,
                )]
        else:
            tasks = []

        for task in tasks:
            if task.capability != "email.draft":
                continue
            recipient = task.inputs.get("to")
            if (
                isinstance(recipient, str)
                and "@" in recipient
                and recipient.casefold() not in message.casefold()
            ):
                task.inputs["to"] = _draft_recipient(message)
            task.inputs["instruction"] = message
            if re.search(
                r"\b(blunt|swear\w*|profan\w*|harsh|don'?t soften)\b",
                message, re.IGNORECASE,
            ):
                task.inputs["tone"] = "blunt"
            elif re.search(r"\bcasual\b", message, re.IGNORECASE):
                task.inputs["tone"] = "casual"
            else:
                task.inputs["tone"] = "professional"
            existing = task.inputs.get("must_include")
            planner_phrases = existing if isinstance(existing, list) else []
            merged = []
            for phrase in [*_quoted_phrases(message), *planner_phrases]:
                if (
                    isinstance(phrase, str)
                    and phrase
                    and phrase in message
                    and phrase not in merged
                ):
                    merged.append(phrase)
            task.inputs["must_include"] = merged
            if _REVISE_DRAFT_RE.search(message):
                task.inputs["revise_last"] = True
            else:
                task.inputs.pop("revise_last", None)
            body = task.inputs.get("body")
            if not isinstance(body, str) or not body or body not in message:
                task.inputs.pop("body", None)

        if not tasks:
            # Nothing worth delegating. Answer directly.
            no_tool_instruction = (
                "No tool ran for this message: nothing was searched, opened, "
                "played or saved. Don't say you will look something up or that "
                "you are checking; if he wants that, say plainly you haven't. "
                "If the answer is in what you know about him or in the recent "
                "conversation, give it."
            )
            reply = await self._speak_via(
                message, f"{briefing}\n\n{no_tool_instruction}".strip(),
                recent, [], via,
            )
            reply = _drop_camera_opener(reply, message)
            remember_reply(reply)
            self._learn_in_background(message)
            return reply

        if not machine_adverts:
            _, machine_adverts = await self._machine_context()
        reroute = await self._route_tasks(
            tasks, message, project_id, machine_adverts,
            forced_target=forced_target, attachments=attachments,
        )
        if reroute:
            remember_reply(reroute)
            return reroute

        log.info("plan: %d tasks across %s", len(tasks),
                 ", ".join(sorted({t.capability for t in tasks})))
        records, checked = await self._run_and_check(tasks, offline)
        self._save_last_run(message, project_id, attachments, tasks)
        email_tasks = [
            task for task in tasks if task.capability == "email.draft"
        ]
        results = {task.id: result for task, result, _ in records}
        if (
            email_tasks
            and len(email_tasks) == len(tasks)
            and all(results[task.id].ok for task in email_tasks)
        ):
            drafts = []
            for task in email_tasks:
                result = results[task.id]
                path = (result.data or {}).get("path", "")
                drafts.append(
                    f"{result.summary}\n\nSaved as an unsent draft: {path}")
            reply = (
                "Here's the draft. It's saved, not sent; nothing goes out "
                "without you.\n\n" + "\n\n".join(drafts)
            )
        else:
            reply = await self._speak_and_attach(
                message, tasks, records, checked, briefing, recent, via=via)
            for task in email_tasks:
                result = results[task.id]
                if result.ok:
                    continue
                error = result.error or result.summary or "failed"
                failure = "The draft failed: " + error
                if failure not in reply:
                    reply = reply.rstrip() + "\n\n" + failure
        remember_reply(reply)
        self._learn_in_background(message)
        return reply

    @staticmethod
    def _watch_path(message: str,
                    attachments: list[str] | None) -> list[Path]:
        plain = message.strip().rstrip(" \t\r\n.,!?")
        match = _WATCH_PATH.fullmatch(plain)
        if match:
            candidate = Path(match.group(1).strip().strip("\"'")).expanduser()
            if candidate.is_file() and candidate.suffix.lower() in _VIDEO_EXTS:
                return [candidate]
        if not _WATCH_TOGETHER.search(message):
            return []
        return [
            candidate
            for raw in attachments or []
            if (candidate := Path(str(raw)).expanduser()).is_file()
            and candidate.suffix.lower() in _VIDEO_EXTS
        ]

    @staticmethod
    def _told_watch_title(message: str,
                          attachments: list[str] | None) -> str | None:
        if any(Path(str(raw)).suffix.lower() in _VIDEO_EXTS
               for raw in attachments or []):
            return None
        if "?" in message:
            return None
        plain = message.strip().rstrip(" \t\r\n.,!?")
        match = _TOLD_WATCH.fullmatch(plain)
        if not match:
            return None
        title = match.group(1).strip().strip("\"'")
        if len(title) > 80 or len(title.split()) > 8:
            return None
        folded = title.casefold()
        if any(phrase in folded for phrase in (
                " and ", " but ", " so ", " because ", " then ", " which ", ",")):
            return None
        return title or None

    def _schedule_watch(self, path: Path, message: str,
                        project_id: str | None, *,
                        target: str | None = None) -> None:
        project_id = project_id or self.active_project
        watch_task = Task(
            capability="media.watch", prompt=message,
            inputs={"path": str(path), "title": path.stem},
            project_id=project_id,
            timeout_s=7200,
            target=target,
        )

        async def _run() -> None:
            try:
                result = await self._dispatch(watch_task)
            except Exception as exc:
                failure = f"I couldn't watch {path.name}: {exc}"
                self.state.notice("watch_failed", failure, project_id)
                self.state.log_turn("Flint", failure, project_id)
                return
            if not result.ok:
                failure = (
                    f"I couldn't watch {path.name}: "
                    f"{result.error or result.summary or 'the task failed'}"
                )
                self.state.notice("watch_failed", failure, project_id)
                self.state.log_turn("Flint", failure, project_id)
                return

            data = result.data if isinstance(result.data, dict) else {}
            title = str(data.get("title") or path.stem)
            lessons = data.get("lessons", [])
            if not isinstance(lessons, list):
                lessons = []
            experience_id = self.state.add_experience(
                "watched", title,
                summary=str(data.get("summary") or ""),
                take=str(data.get("take") or ""),
                lessons=lessons,
                source=f"watched {path.name}",
                project_id=project_id or self.active_project,
            )
            self.memory.open(experience_id)
            briefing, _ = self._conversation_briefing(
                project_id, message=title, include_pending=False)
            recent = self._recent_conversation(project_id)
            instruction = (
                f"You just finished watching {title} with him. Share your "
                "honest take in 2-4 sentences (what it's about underneath, "
                "what worked), then ask what he thought. Do not claim to have "
                "felt it; speak from understanding."
            )
            try:
                reply = await self._speak(
                    instruction, briefing, recent,
                    [json.dumps(data, ensure_ascii=False)],
                )
            except Exception:
                reply = f"I finished watching {title}; I'll tell you what I think shortly."
            self.state.log_turn("Flint", reply, project_id)
            self.state.notice(
                "watched", f"Finished watching {title}.", project_id)

        background = asyncio.create_task(_run())
        self._bg_tasks.add(background)
        background.add_done_callback(self._bg_tasks.discard)

    async def _run_and_check(
        self, tasks: list[Task], offline: dict[str, str],
    ) -> tuple[list[tuple[Task, TaskResult, str]], list[str]]:
        results = await self._run_graph(tasks, offline)
        checked: list[str] = []
        failed: list[str] = []
        records: list[tuple[Task, TaskResult, str]] = []
        for task in tasks:
            result = results[task.id]
            label = planner.outcome(task, result)
            _, note = planner.verify(task, result)
            records.append((task, result, label))
            machine = f"; worker_id={result.worker_id}"
            if result.worker_id not in {
                    self.local_worker_id, "owner-approval", "owner-stop", "none", ""}:
                machine += f" (done on {result.worker_id})"
            checked.append(
                f"[{task.capability}] {label}{machine} ({note})\n"
                f"{result.summary or result.error}"
            )
            if label == "failed":
                failed.append(f"{task.capability}: {note}")
        if failed:
            checked.insert(0, (
                f"{len(failed)} of {len(tasks)} steps FAILED and the user must be told "
                "which, and why, in plain words:\n  - " + "\n  - ".join(failed)
            ))

        return records, checked

    async def _speak_and_attach(
        self, message: str, tasks: list[Task],
        records: list[tuple[Task, TaskResult, str]], checked: list[str],
        briefing: str, recent: str, *, via: str = "text",
    ) -> str:
        reply = await self._speak_via(message, briefing, recent, checked, via)
        results = {task.id: result for task, result, _ in records}
        reply = self._attach_deliverables(reply, tasks, results, self.local_worker_id)
        for result in results.values():
            if result.data.get("receipt"):
                reply = self._with_receipt(reply, result.data["receipt"], via)
        return reply

    @staticmethod
    def _with_receipt(reply: str, receipt: str, via: str) -> str:
        # By voice, what follows "---" is shown and not read aloud.
        rule = "---\n\n" if via == "voice" and "\n---" not in reply else ""
        return f"{reply.rstrip()}\n\n{rule}{receipt}"

    async def _choice(self, message: str, recent: str) -> dict | None:
        """The options behind a question that comes down to choosing, laid out
        by the model; None for everything else, which goes the usual way."""
        told = quantum_choice.told(message)
        if told is None and not quantum_choice.asks(message):
            return None
        said = told or message
        try:
            raw = await llm.complete_json(
                quantum_choice.FRAME.format(recent=recent, message=said),
                self.cfg, timeout=180)
        except (ValueError, RuntimeError) as exc:
            log.warning("couldn't lay out the options: %s", exc)
            return None
        return quantum_choice.problem(raw, f"{recent}\n{said}")

    async def _choose(self, message: str, choice: dict, briefing: str,
                      recent: str, via: str) -> str:
        """The quantum computer finds the best option; he answers from it."""
        sink = REPLY_SINK.get()
        if sink is not None and getattr(sink, "owner", None) is asyncio.current_task():
            sink("Let me put the options to the quantum computer.")
        try:
            record = await asyncio.to_thread(quantum.choose, self.cfg, choice)
            why = record.get("error") if record["state"] != "done" else None
        except quantum.QuantumError as exc:
            record, why = None, str(exc)
        result = None
        if why or record["state"] != "done":
            mix = quantum_choice.best(choice)
            receipt = ("Picked the ordinary way, not by the quantum computer: "
                       f"{why or 'no answer in time'}.")
            how = "by trying every mix on this PC"
        else:
            result = record["result"]
            mix = result["quantum"] if result["agrees"] else result["best"]
            receipt = quantum.receipt(record)
            how = ("found by the quantum computer" if result["agrees"] else
                   "by an ordinary check, which beat the quantum computer's pick")
        self._hybrid_card = {
            **quantum_choice.card(choice, mix, result),
            "source": quantum.source(record) if result else receipt,
            "rehearsal": bool(result) and record["mode"] == "simulator"}
        reply = await self._speak_via(
            message, briefing, recent, [quantum_choice.finding(choice, mix, how)], via)
        return self._with_receipt(reply, receipt, via)

    async def _speak_via(
        self, message: str, briefing: str, recent: str,
        findings: list[str], via: str,
    ) -> str:
        if via == "voice":
            return await self._speak(
                message, briefing, recent, findings, via="voice")
        return await self._speak(message, briefing, recent, findings)

    def _current_project_id(self, project_id: str | None) -> str | None:
        for candidate in (project_id, self.active_project):
            project = self.state.project(candidate) if candidate else None
            if project and project["status"] == "active":
                return candidate
        return None

    def _active_project_listing(self) -> str:
        projects = self.state.active_projects()
        if not projects:
            return "There are no active projects yet."
        return "Active projects: " + ", ".join(
            f"{project['name']} ({project['id']})" for project in projects)

    def _project_candidates(self, query: str) -> list[dict]:
        folded = query.casefold()
        return [
            project for project in self.state.active_projects()
            if folded in project["name"].casefold()
        ]

    async def _project_command(
        self, message: str, project_id: str | None, *, via: str = "text",
    ) -> tuple[str, str | None] | None:
        command = message.strip()
        command = re.sub(r"^flint(?:,\s*|\s+)", "", command, flags=re.IGNORECASE)
        plain = command.strip().rstrip(".!?").strip()
        current_pid = self._current_project_id(project_id)

        resume = re.fullmatch(
            r"(?:continue|resume|keep going|carry on|pick up)\s+"
            r"(?:(?:working\s+on|on|with)\s+(?:project\s+)?|project\s+)(.+)",
            plain, re.IGNORECASE)
        if resume:
            return await self._resume(
                resume.group(1).strip(), current_pid, via=via,
                request_message=message)
        resume = re.fullmatch(
            r"let(?:'|’)s continue working on\s+(.+)", plain, re.IGNORECASE)
        if resume:
            return await self._resume(
                resume.group(1).strip(), current_pid, via=via,
                request_message=message)
        if re.fullmatch(r"continue working", plain, re.IGNORECASE):
            return await self._resume(
                "", current_pid, via=via, request_message=message)

        implicit_resume = re.fullmatch(r"(?:continue|resume)\s+(.+)", plain,
                                       re.IGNORECASE)
        if implicit_resume:
            name = implicit_resume.group(1).strip()
            has_command_keyword = re.search(
                r"\b(?:working|on|with|project)\b", name, re.IGNORECASE)
            if not has_command_keyword:
                project = self.state.find_project(name)
                candidates = self._project_candidates(name)
                if ((project and project["status"] == "active")
                        or len(candidates) > 1):
                    return await self._resume(
                        name, current_pid, via=via, request_message=message)

        where_status = re.fullmatch(
            r"where did we leave off"
            r"(?:\s+(?:of|on|for)\s+(?:project\s+)?(.+))?",
            plain, re.IGNORECASE)
        if where_status:
            return await self._project_status(
                (where_status.group(1) or "").strip(), current_pid, via=via)

        what_status = re.fullmatch(
            r"what(?:'|’)s the status"
            r"(?:\s+(of|on)\s+(?:(project)\s+)?(.+))?",
            plain, re.IGNORECASE)
        if what_status:
            name = (what_status.group(3) or "").strip()
            if not name:
                return None
            if not what_status.group(2):
                project = self.state.find_project(name)
                if not project or project["status"] != "active":
                    return None
            return await self._project_status(name, current_pid, via=via)

        next_step = re.fullmatch(r"(?:add\s+)?next step\s*:\s*(.+)", command,
                                 re.IGNORECASE | re.DOTALL)
        if next_step:
            body = next_step.group(1).strip()
            if not current_pid:
                return self._ask_for_project(), None
            self.state.log_step(current_pid, "next", body)
            steps = self.state.steps(current_pid, "next", limit=5)
            listing = "\n".join(
                f"{index}. {step['body']}" for index, step in enumerate(steps, 1))
            return f"Added next step. Open next steps:\n{listing}", current_pid

        problem = re.fullmatch(r"problem\s*:\s*(.+)", command,
                               re.IGNORECASE | re.DOTALL)
        if problem:
            if not current_pid:
                return self._ask_for_project(), None
            body = problem.group(1).strip()
            self.state.log_step(current_pid, "problem", body)
            return f"Recorded the problem: {body}", current_pid

        decision = re.fullmatch(
            r"decision\s*:\s*(.+?)\s+because\s+(.+)", command,
            re.IGNORECASE | re.DOTALL)
        if decision:
            if not current_pid:
                return self._ask_for_project(), None
            choice, rationale = decision.group(1).strip(), decision.group(2).strip()
            self.state.record_decision(current_pid, choice, rationale)
            return f"Recorded the decision: {choice} ({rationale}).", current_pid

        done = re.fullmatch(r"done\s*:\s*(.+)", command,
                            re.IGNORECASE | re.DOTALL)
        if done:
            if not current_pid:
                return self._ask_for_project(), None
            body = done.group(1).strip()
            self.state.log_step(current_pid, "done", body)
            matching = next(
                (step for step in self.state.steps(current_pid, "next")
                 if step["body"].casefold() == body.casefold()),
                None,
            )
            if matching:
                self.state.close_step(matching["id"], closed_by_kind="done")
            return f"Recorded as done: {body}", current_pid

        new_project = re.fullmatch(r"new project\s+(.+)", plain, re.IGNORECASE)
        spoken_name = None if new_project else _spoken_project_name(plain)
        if new_project or spoken_name:
            specification = spoken_name or new_project.group(1).strip()
            root = None
            # Said naturally, "in" is part of the name unless a path follows.
            root_matches = list(re.finditer(
                r"\s+in\s+((?:~|/|[a-z]:[\\/]).*)$" if spoken_name else r"\s+in\s+(.+)$",
                specification, re.IGNORECASE))
            if root_matches:
                root_match = root_matches[-1]
                root = root_match.group(1).strip()
                specification = specification[:root_match.start()].strip()
            if ":" in specification:
                name, goal = (part.strip() for part in specification.split(":", 1))
            else:
                name, goal = specification, ""
            if not name:
                return "Please provide a name for the new project.", current_pid
            if root:
                root_path = Path(root).expanduser()
                if not root_path.is_dir():
                    return (f"I didn't create {name}: {root} isn't an existing "
                            "directory."), current_pid
                root = str(root_path.resolve())
            pid = self.state.create_project(
                name, goal, root=root,
                machine=self.local_worker_id if root else None,
            )
            self.active_project = pid
            self.state.set_setting("current_project", pid)
            suffix = f" Root: {root}." if root else ""
            return f"Created and switched to project {name} ({pid}).{suffix}", pid

        return None

    def _ask_for_project(self) -> str:
        return "Which project should I use? " + self._active_project_listing()

    async def _project_status(
        self, name: str, fallback_pid: str | None, *, via: str = "text",
    ) -> tuple[str, str | None]:
        query = name or fallback_pid
        project = self.state.find_project(query) if query else None
        if project and project["status"] != "active":
            project = None
        if not project:
            if name:
                candidates = self._project_candidates(name)
                if len(candidates) > 1:
                    listing = ", ".join(
                        f"{item['name']} ({item['id']})" for item in candidates)
                    return f"That name is ambiguous: {listing}. Which project?", fallback_pid
                return f"I couldn't find an active project named {name}. " + (
                    self._active_project_listing()), fallback_pid
            return self._ask_for_project(), fallback_pid

        brief = self.state.resume_brief(project["id"])
        briefing, _ = self._conversation_briefing(project["id"], base=brief)
        recent = self._recent_conversation(project["id"])
        reply = await self._speak_via(
            f"Summarize the current status of {project['name']} from the project brief. "
            "Take no action.",
            briefing, recent, [], via,
        )
        return reply, project["id"]

    async def _resume(
        self, name: str, fallback_pid: str | None, *, via: str = "text",
        request_message: str = "", forced_target: str | None = None,
    ) -> tuple[str, str | None]:
        query = name or fallback_pid
        project = self.state.find_project(query) if query else None
        if project and project["status"] != "active":
            project = None
        if not project:
            if name:
                candidates = self._project_candidates(name)
                if len(candidates) > 1:
                    listing = ", ".join(
                        f"{item['name']} ({item['id']})" for item in candidates)
                    return f"That project name is ambiguous: {listing}. Which one?", fallback_pid
                return f"I couldn't find an active project named {name}. " + (
                    self._active_project_listing()), fallback_pid
            return self._ask_for_project(), fallback_pid

        pid = project["id"]
        self.active_project = pid
        self.state.set_setting("current_project", pid)
        brief = self.state.resume_brief(pid)
        next_steps = self.state.steps(pid, "next")
        memory_query = next_steps[0]["body"] if next_steps else name
        briefing, _ = self._conversation_briefing(
            pid, base=brief, message=memory_query)
        recent = self._recent_conversation(pid)
        if not next_steps:
            reply = await self._speak_via(
                "Summarize this project briefly and ask what the next step should be.",
                briefing, recent, [], via,
            )
            return reply, pid

        step_body = next_steps[0]["body"]
        planner_request = f"Next step for this project: {step_body}"
        available = await self._network_capabilities()
        offline = await self._offline_hands(available)
        machine_briefing, machine_adverts = await self._machine_context()
        planner_briefing, _ = self._conversation_briefing(
            pid, base=brief, message=memory_query, for_planner=True)
        tasks = await planner.plan(
            planner_request, planner_briefing, self.cfg, pid,
            available=sorted(set(available) | set(offline)),
            recent_conversation=recent,
            strict=True,
            machines=machine_briefing,
            machine_adverts=machine_adverts,
        )
        if not tasks:
            self.state.log_step(pid, "note", f"could not plan step: {step_body}")
            reply = await self._speak_via(
                f"The next step is {step_body!r}, but I couldn't plan it. Explain that "
                "and ask for a more specific step.",
                briefing, recent, [], via,
            )
            return reply, pid

        reroute = await self._route_tasks(
            tasks, request_message or planner_request, pid, machine_adverts,
            forced_target=forced_target, kind="resume")
        if reroute:
            return reroute, pid

        records, checked = await self._run_and_check(tasks, offline)
        labels = ", ".join(label for _, _, label in records)
        task_ids = [task.id for task, _, _ in records]
        if records and all(label in {"verified", "done, unverified"}
                           for _, _, label in records):
            summaries = "; ".join(
                f"{task.capability}: {(result.summary or result.error or '')[:200]}"
                for task, result, _ in records
            )
            self.state.close_step(next_steps[0]["id"])
            failure_prefix = f"{step_body} failed:"
            for problem in self.state.steps(pid, "problem"):
                if problem["body"].startswith(failure_prefix):
                    if all(label == "verified" for _, _, label in records):
                        self.state.add_procedure(
                            pid,
                            _procedure_problem(problem["body"], step_body),
                            f"{step_body} — {summaries[:300]}",
                            verified_by=labels,
                        )
                    self.state.close_step(problem["id"])
            self.state.log_step(
                pid, "done", f"{step_body} — {labels}: {summaries}", task_ids)
        elif any(label == "failed" for _, _, label in records):
            notes = "; ".join(
                f"{task.capability}: {(result.error or result.summary or 'failed')[:200]}"
                for task, result, label in records if label == "failed"
            )
            self.state.log_step(
                pid, "problem", f"{step_body} failed: {notes}", task_ids)
        elif any(label == "awaiting approval" for _, _, label in records):
            for task, result, label in records:
                if label != "awaiting approval":
                    continue
                pending = re.search(
                    r"pending change #(\d+)", result.summary or "")
                if pending:
                    change = pending.group(1)
                elif needs_owner(task, self.cfg):
                    actions = [
                        action for action in self.state.pending_actions()
                        if action["project_id"] == pid
                    ]
                    change = str(actions[-1]["id"]) if actions else "unknown"
                else:
                    continue
                self.state.log_step(
                    pid, "note",
                    f"awaiting approval: {step_body} (pending change #{change})",
                    task_ids,
                )
                if change.isdigit():
                    self.state.set_setting(
                        f"pending_step:{change}",
                        json.dumps({
                            "step": next_steps[0]["id"],
                            "only": needs_owner(task, self.cfg) and all(
                                other_label in {"verified", "done, unverified"}
                                for other_task, _, other_label in records
                                if other_task.id != task.id
                            ),
                        }),
                    )
                    self.state.set_setting(
                        f"pending_step_meta:{change}",
                        json.dumps({
                            "prior_labels": [
                                other_label
                                for other_task, _, other_label in records
                                if other_task.id != task.id
                            ],
                            "prior_summaries": [
                                f"{other_task.capability}: "
                                f"{(other_result.summary or other_result.error or '')[:200]}"
                                for other_task, other_result, _ in records
                                if other_task.id != task.id
                            ],
                        }),
                    )
        outcomes = ", ".join(
            f"[{task.capability}] {label}" for task, _, label in records)
        state_line = f"Project state: {step_body} — {outcomes}."
        open_steps = self.state.steps(pid, "next")
        if open_steps:
            state_line += f" Next open step: {open_steps[0]['body']}."
        else:
            state_line += " No open next step remains."
        checked.append(state_line)
        reply = await self._speak_and_attach(
            step_body, tasks, records, checked, briefing, recent, via=via)
        return reply, pid

    def _asks_about_own_screen(self, message: str) -> bool:
        """"What's on my screen?" -- but "what's on the zenbook's screen" is a
        request about another machine and goes to the planner as before."""
        if not self.sight.watching or not self.sight.asks_about_screen(message):
            return False
        m = message.lower()
        others = (self._online_nodes | self._offline_nodes) - {self.local_node_id}
        if any(n.lower() in m for n in others):
            return False
        for node in self.state.all_nodes():
            name = (node.get("name") or "").strip()
            if (
                not name
                or node.get("node_id") == self.local_node_id
                or name.casefold() == self.local_worker_id.casefold()
            ):
                continue
            escaped = re.escape(name)
            machine_reference = (
                rf"\b(?:on|using|with|from|of)\s+(?:the\s+|my\s+)?{escaped}\b"
                rf"|\b{escaped}(?:['’]s\b|\s+(?:screen|computer|laptop|pc|machine)\b)"
            )
            if re.search(machine_reference, message, re.IGNORECASE):
                return False
        return True

    def _asks_about_camera(self, message: str) -> bool:
        if not self.presence.enabled:
            return False
        if self.sight.asks_about_screen(message) and not re.search(
                r"\b(camera|webcam|me)\b", message, re.IGNORECASE):
            return False
        return bool(_CAMERA_ASK_RE.search(message))

    def take_camera_evidence(self) -> dict | None:
        """What the last camera look was based on, handed once to the panel."""
        evidence, self._camera_evidence = self._camera_evidence, None
        return evidence

    def take_hybrid_card(self) -> dict | None:
        """For the hybrid run, handed once to the panel: what runs his
        thinking and how fast it just wrote, and the last quantum choice."""
        if not self.quantum_on:
            return None
        card, self._hybrid_card = self._hybrid_card or {}, None
        core = self.cfg.get("core", {})
        now = llm.written(core)
        tokens, seconds = now[0] - self._written[0], now[1] - self._written[1]
        self._written = now
        if tokens and seconds > 0:
            card["thinking"] = {"model": core.get("model"), "on": core.get("runs_on") or "this PC",
                                "tokens_per_s": round(tokens / seconds, 1)}
        return card or None

    async def _fresh_camera_look(self, question: str) -> str:
        """Look through the camera now. Every outcome is labelled so the reply
        can only claim what a real frame showed."""
        presence = self.presence
        if not presence.camera:
            self._camera_evidence = {"ok": False, "reason": "camera off"}
            return ("[camera] OFF (the camera is switched off, so you cannot see "
                    "him; say so plainly, and that he can say \"camera on\")")
        latest = presence.latest_frame()
        if latest is None:
            age = presence.frame_age_s()
            why = ("no camera frame has arrived yet" if age is None
                   else f"the newest camera frame is {age:.0f}s old")
            self._camera_evidence = {"ok": False, "reason": why}
            return (f"[camera] NO FRESH FRAME ({why}; you cannot see him right "
                    "now. Say so plainly and do not describe him; the Flint "
                    "page must be open with the camera on)")
        jpeg, age, info = latest
        if not info.get("faces"):
            faces = "no face found"
        elif info.get("owner"):
            faces = f"{info['faces']} face(s), one matches him"
        elif info.get("enrolled"):
            faces = f"{info['faces']} face(s), none match his learned face"
        else:
            faces = f"{info['faces']} face(s); his face is not learned yet"
        score = info.get("owner_score")
        evidence = {
            "ok": False, "frame_age_s": round(age, 1),
            "faces": info.get("faces", 0), "owner": bool(info.get("owner")),
            "owner_score": None if score is None else round(float(score), 2),
            "image": "data:image/jpeg;base64," + base64.b64encode(jpeg).decode(),
        }
        facts = f"frame {age:.1f}s old; face check: {faces}"
        if score is not None:
            facts += f" (match score {float(score):.2f})"
        try:
            seen = await self.sight.describe_camera(jpeg, question)
        except Exception as exc:
            evidence["reason"] = f"vision model unavailable: {exc}"
            self._camera_evidence = evidence
            return ("[camera] FACE CHECK ONLY (" + facts + "). The local vision "
                    f"model could not describe the frame: {exc}. You may say "
                    "whether you recognise him, but describe nothing else.")
        evidence["ok"] = True
        evidence["description"] = seen
        self._camera_evidence = evidence
        return ("[camera] OK (a fresh look through the camera, " + facts + "; "
                "answer from this only, and mention nothing it does not show)\n"
                + seen)

    async def _fresh_look(self, question: str) -> str:
        try:
            seen = await self.sight.glance(question)
        except Exception as exc:
            return ("[eyes] FAILED (could not look at the screen just now)\n"
                    f"{exc}")
        return ("[eyes] OK (a fresh look at the owner's screen, taken just now; "
                f"answer from this, not from older glances)\n{seen}")

    @staticmethod
    def _attach_deliverables(reply: str, tasks: list[Task],
                             results: dict[str, TaskResult], local_worker_id: str) -> str:
        """Copy the owner asked for is handed over in full, however the
        narration treated it, and every file produced is named so he can
        find it — including which machine it is on, when that is not this
        one. Small models like to describe a draft instead of pasting it."""
        extra: list[str] = []
        research_tasks = [
            task for task in tasks if task.capability == "research.web"]
        if research_tasks:
            known = set()
            for task in research_tasks:
                data = results[task.id].data
                for key in ("fetched", "urls"):
                    values = data.get(key, []) if isinstance(data, dict) else []
                    if isinstance(values, (list, tuple, set)):
                        known.update(
                            url for url in values if isinstance(url, str))

            removed_links = False

            def filter_markdown_link(match):
                nonlocal removed_links
                if match.group(2) in known:
                    return match.group(0)
                removed_links = True
                return match.group(1)

            reply = _MARKDOWN_LINK_RE.sub(filter_markdown_link, reply)

            def filter_bare_url(match):
                nonlocal removed_links
                url = match.group(0).rstrip(".,;!?)")
                if url in known:
                    return match.group(0)
                removed_links = True
                return ""

            reply = _BARE_URL_RE.sub(filter_bare_url, reply)
            if removed_links:
                extra.append("(I removed links I hadn't actually opened.)")

        for task in tasks:
            result = results[task.id]
            if task.capability == "marketing.draft" and result.ok and result.summary:
                draft = result.summary.split("\n---\n")[0].strip()
                probe = " ".join(draft.split())[:60]
                if probe and probe not in " ".join(reply.split()):
                    extra.append(draft)
            if task.capability == "email.draft" and result.ok and result.summary:
                draft = result.summary
                if draft not in reply:
                    extra.append(draft)
                path = (result.data or {}).get("path")
                if path:
                    saved = f"Saved as an unsent draft: {path}"
                    if saved not in reply:
                        extra.append(saved)
            if task.capability == "research.web" and result.ok:
                missing = [u for u in result.data.get("fetched", []) if u not in reply]
                if missing:
                    extra.append("Sources read:\n" + "\n".join(f"  {u}" for u in missing))
        failures = []
        reply_folded = reply.casefold()
        for task in tasks:
            result = results[task.id]
            if (
                result.ok
                or result.status == "pending"
                or task.capability == "email.draft"
            ):
                continue
            error = result.error or result.summary or "failed"
            if error[:60].casefold() not in reply_folded:
                failures.append(f"{task.capability}: {error}")
        if failures:
            extra.append("What didn't work:\n" + "\n".join(
                f"  {line}" for line in failures))
        files = []
        for task in tasks:
            result = results[task.id]
            if not result.ok:
                continue
            if task.capability == "email.draft":
                continue
            where = "" if result.worker_id in {local_worker_id, ""} else f"  (on {result.worker_id})"
            paths = [url2pathname(urlparse(u).path) for u in result.artifacts if u.startswith("file:")]
            files += [p + where for p in paths if p not in reply]  # the model may have named it already
        if files:
            extra.append("Files:\n" + "\n".join(f"  {p}" for p in files))
        return reply if not extra else reply.rstrip() + "\n\n" + "\n\n".join(extra)

    async def _speak(self, message: str, briefing: str, recent: str,
                     findings: list[str], *, via: str = "text") -> str:
        """The only place in the entire system that produces user-facing text.

        Workers return artifacts. Flint does all the narrating. That is the
        whole of what "there is only one Flint" means in code.
        """
        if findings:
            body = "\n\n".join(findings)
            prompt = (
                f"{briefing}\n\nRecent conversation:\n{recent}\n\n"
                f"User: {message}\n\nWorker results for this message:\n{body}\n\n"
                "Reply to the user about THIS message only. Lead with the answer. "
                "State plainly anything in this message's worker results that "
                "failed or is unverified — do not paper over it; if nothing did, "
                "say nothing about failures at all. Older failures "
                "and earlier topics were already reported; do not repeat them "
                "unless the user asks. Mention which machine did the work when "
                f"it was not the {self._brain_name()}. If a decision was made, say what it was "
                "and why."
            )
        else:
            # Plain conversation. No worker ran, and the reply must neither
            # mention that machinery nor pretend anything was done.
            prompt = (
                f"{briefing}\n\nRecent conversation:\n{recent}\n\n"
                f"User: {message}\n\n"
                "Reply to the user directly and naturally, as in conversation; "
                "never mention tasks, workers or requests. Nothing was done, made "
                "or looked up for this message — if the user asked for that, say "
                "so plainly and say what you would need, or that it is beyond you; "
                "never imply it happened. Use earlier turns to resolve references. "
                "If the intended action or item is unclear, ask one specific question "
                "rather than guessing."
            )
        if via == "voice":
            prompt += "\n\n" + VOICE_STYLE
        cfg = self.cfg
        if self.quantum_on:
            # Last, not first: what comes before stays in the prompt cache.
            prompt += "\n\n" + quantum.about(cfg)
            seed = quantum.next_seed(cfg)
            if seed is None:
                log.warning("no quantum numbers left; this reply is seeded the ordinary way")
            else:
                cfg = {**cfg, "core": {**cfg["core"], "seed": seed}}
        sink = REPLY_SINK.get()
        if sink is None or getattr(sink, "owner", None) is not asyncio.current_task():
            return unquote_reply(await llm.complete(
                prompt, cfg, system=self.persona, timeout=600))
        # Someone is listening as he speaks: hand each sentence over as it is
        # written. If the owner talks over him, the model is stopped there and
        # the reply is remembered as cut off.
        feed = SentenceFeed(sink)
        text, finished = await llm.stream(
            prompt, cfg, feed.feed, system=self.persona, timeout=600)
        if finished:
            feed.close()
            return unquote_reply(text)
        return unquote_reply(text).rstrip() + " " + INTERRUPTED_MARK

    def _remember(self, message: str, reply: str, delivered: list[dict],
                  project_id: str | None, via: str = "text") -> None:
        self.state.log_turn(
            "User", message, project_id, at=self._asked_at,
            via=via if via == "voice" else None,
        )
        logged_reply = split_spoken(reply)[0] if via == "voice" else reply
        self.state.log_turn("Flint", logged_reply, project_id)
        self.state.mark_delivered([n["id"] for n in delivered])
        self.memory.note_asked(reply)
        if self.state.count_turns("User") % 20 == 0:
            self._learn_style_in_background()

    # Noting facts from a message took about 19 s on the Zenbook's processor;
    # started right after the reply, a quick next message waited behind it.
    LEARN_AFTER_QUIET_S = 15

    async def _wait_for_a_pause(self) -> None:
        """Until he isn't talking and the owner has been quiet a moment, so
        background model work never sits in front of a reply."""
        while True:
            last = self.state.db.execute(
                "SELECT MAX(at) AS at FROM conversation WHERE role='User'"
            ).fetchone()
            quiet = time.time() - float((last["at"] if last else 0) or 0)
            if not self._talking and quiet >= self.LEARN_AFTER_QUIET_S:
                return
            await asyncio.sleep(1)

    def _learn_in_background(self, message: str) -> None:
        async def _run():
            try:
                await self._wait_for_a_pause()
                await self._learn_from(message)
            except Exception:
                pass  # a missed fact is fine; never disturb the reply
        task = asyncio.ensure_future(_run())
        self._bg_tasks.add(task)
        task.add_done_callback(self._bg_tasks.discard)

    def _learn_style_in_background(self) -> None:
        async def _run():
            try:
                await self._learn_style()
            except Exception:
                pass
        task = asyncio.ensure_future(_run())
        self._bg_tasks.add(task)
        task.add_done_callback(self._bg_tasks.discard)

    async def _learn_style(self) -> None:
        messages = self.state.recent_user_messages(limit=20)
        if not messages:
            return
        prompt = (
            "Infer only how this person writes to a friend from these user "
            "messages. Return strict JSON with length, tone, slang, and humor; "
            "each value must be at most 80 characters and empty when unclear. "
            "Do not infer demographics or imitate slang unnaturally.\n\n"
            + "\n".join(f"- {message[:1000]}" for message in messages)
        )
        data = await llm.complete_json(prompt, self.cfg, timeout=60)
        if not isinstance(data, dict):
            return
        for field, key in (
            ("length", "his_length"),
            ("tone", "his_tone"),
            ("slang", "his_slang"),
            ("humor", "his_humor"),
        ):
            value = data.get(field)
            if not isinstance(value, str):
                continue
            value = value.strip()[:80]
            if value:
                self.state.learn(
                    key, value, source="inferred from conversation",
                    subject="style", confidence="inferred",
                )

    async def _learn_from(self, message: str) -> None:
        """Notice durable facts the owner stated about himself and file
        them. Conservative on purpose: clear, lasting facts only — a name,
        a preference, a constraint — never a passing mood. A miss is fine;
        a false memory is not. Explicit forget is honoured directly."""
        text = message.strip()
        low = text.lower()
        if low.startswith(("forget ", "forget that ")):
            what = text.split(" ", 1)[1].strip().rstrip(".").lower()
            for f in self.state.known_facts("owner"):
                if f["key"].replace("_", " ") in what or f["value"].lower() in what:
                    self.state.forget(f["key"])
            return
        opened = self.memory.current_open()
        if opened:
            reaction_prompt = (
                f"The user is talking about {opened['title']} "
                f"({opened['kind']}). From this message only, extract "
                '{"owner_reaction": "his thought or feeling in his words, '
                'under 30 words, or empty", "lessons": '
                '[lessons he states, max 2]}. User message: "'
                + text[:600] + '"'
            )
            try:
                extracted = await llm.complete_json(
                    reaction_prompt, self.cfg, timeout=60)
            except Exception:
                extracted = {}
            if isinstance(extracted, dict):
                updates = {}
                reaction = str(extracted.get("owner_reaction") or "").strip()
                if reaction:
                    updates["owner_reaction"] = " ".join(reaction.split()[:30])
                lessons = extracted.get("lessons", [])
                if isinstance(lessons, list):
                    lessons = [
                        str(lesson).strip() for lesson in lessons[:2]
                        if str(lesson).strip()
                    ]
                    if lessons:
                        updates["lessons"] = lessons
                if updates:
                    self.state.update_experience(
                        opened["id"], append=True, **updates)
        today = date.today().isoformat()
        schema = (
            "Extract only durable facts the user stated about THEMSELVES that "
            "a friend should remember long-term: name or preferred form of "
            "address, stable preferences, standing constraints, key "
            "relationships, recurring context. Ignore anything transient, "
            "hypothetical, about the world rather than the user, or already "
            "obvious. Also identify at most two upcoming or ongoing things in "
            "his own life that a friend would check on later, such as an exam, "
            "interview, trip, illness, or deadline. Do not include ordinary "
            "plans or things about other people. Return strict JSON "
            "{\"facts\":[{\"key\":\"snake_case\",\"value\":\"short\","
            "\"confidence\":\"stated|inferred\"}],\"followups\":[{"
            "\"topic\":\"short\",\"detail\":\"under 20 words\","
            "\"when\":\"YYYY-MM-DD or empty\"}]} with empty lists where "
            "nothing qualifies. Today's local date is " + today
            + ". User message: \"" + text[:600] + "\""
        )
        try:
            data = await llm.complete_json(schema, self.cfg, timeout=60)
        except Exception:
            return
        if not isinstance(data, dict):
            return
        facts = data.get("facts", [])
        if isinstance(facts, list):
            for fact in facts[:3]:
                if not isinstance(fact, dict):
                    continue
                key = str(fact.get("key", "")).strip()
                value = str(fact.get("value", "")).strip()
                if key and value and len(value) < 200:
                    self.state.learn(
                        key, value, source=text[:200],
                        confidence=fact.get("confidence", "stated"),
                    )
        followups = data.get("followups", [])
        if not isinstance(followups, list):
            return
        for item in followups[:2]:
            if not isinstance(item, dict):
                continue
            topic = str(item.get("topic") or "").strip()[:80]
            if not topic:
                continue
            detail = " ".join(str(item.get("detail") or "").split()[:20])
            due_at = None
            when = str(item.get("when") or "").strip()
            if when:
                try:
                    due = date.fromisoformat(when)
                except ValueError:
                    pass
                else:
                    due_at = datetime.combine(due, dt_time(18, 0)).timestamp()
            self.state.add_followup(topic, detail, due_at=due_at)

    # ---- enrollment ------------------------------------------------------

    async def live_workers_by_node(self) -> dict[str, WorkerAdvert]:
        """Heartbeating workers keyed by the machine they run on."""
        return {
            w.node_id or w.worker_id: w
            for w in await self.bus.workers()
            if w.capabilities
        }

    async def unassigned_nodes(self) -> list[NodeProfile]:
        """Machines that have announced themselves but have no job yet.

        A machine whose worker already heartbeats with capabilities — one
        started from its own config file rather than enrolled — has a job,
        and is not nagged about."""
        working = await self.live_workers_by_node()
        out = []
        for profile in await self.bus.seen_nodes():
            if profile.node_id in working:
                continue
            if await self.bus.get_assignment(profile.node_id) is None:
                out.append(profile)
        return out

    async def propose_for(self, node_id: str, hint: str = "") -> Assignment | None:
        profile = next(
            (p for p in await self.bus.seen_nodes() if p.node_id == node_id), None
        )
        if profile is None:
            return None
        return await enrollment.propose(
            profile, hint, self.cfg, taken=self.state.coverage()
        )

    async def enroll(self, assignment: Assignment) -> str:
        """Commit an assignment. The node adopts it within one heartbeat."""
        profile = next(
            (p for p in await self.bus.seen_nodes() if p.node_id == assignment.node_id), None
        )
        if profile is None:
            return f"no machine with id {assignment.node_id} is announcing right now"
        good, bad = enrollment.validate(profile, assignment.capabilities)
        if not good:
            return f"none of those will work here: {'; '.join(bad)}"
        assignment.capabilities = good
        await self.bus.assign(assignment)
        self.state.record_node(assignment, profile)
        self.state.notice("enrolled",
                          f"{assignment.name} joined offering {', '.join(good)}")
        message = f"enrolled {assignment.name}: {', '.join(good)}"
        if bad:
            message += f" (declined: {'; '.join(bad)})"
        return message

    # ---- owner approval gate ---------------------------------------------

    @staticmethod
    def _pending_step_mapping(value: str) -> tuple[str | None, bool]:
        try:
            mapping = json.loads(value)
        except json.JSONDecodeError:
            mapping = value
        if isinstance(mapping, dict):
            step_id = mapping.get("step")
            if (isinstance(step_id, bool)
                    or not isinstance(step_id, (int, str))
                    or not str(step_id).isdigit()):
                return None, False
            return str(step_id), mapping.get("only") is True
        if isinstance(mapping, int) and not isinstance(mapping, bool):
            return str(mapping), True
        if isinstance(mapping, str) and mapping.isdigit():
            return mapping, True
        return None, False

    @staticmethod
    def _pending_step_details(value: str) -> dict:
        try:
            details = json.loads(value)
        except json.JSONDecodeError:
            return {}
        return details if isinstance(details, dict) else {}

    async def approve_action(self, action_id: int) -> str:
        row = self.state.take_action(action_id)   # atomic; double-click safe
        if row is None:
            return f"pending change #{action_id} is not awaiting approval"
        task = Task.from_json(row["task_json"])
        if task.capability == review.CAPABILITY:
            # One of his own suggestions from looking back over the day. It
            # never goes to a worker: the review applies it from a fixed list
            # of kinds, and nothing else.
            ok, outcome = self.self_review.apply(task.inputs)
            self.state.settle_action(action_id, ok, outcome)
            return outcome
        task.inputs["_approved"] = True           # the mark this path and a grant set
        # The owner's approval is taken atomically once, which is the very
        # guarantee the key exists to provide.
        task.idempotency_key = task.idempotency_key or f"approved-action:{action_id}"
        result = await self._dispatch(task)
        last_run_task = replace(task, depends_on=[])
        self._save_last_run(
            row["description"], row["project_id"], [], [last_run_task])
        self.state.settle_action(action_id, result.ok, result.summary or result.error or "")
        setting_key = f"pending_step:{action_id}"
        mapping = self.state.setting(setting_key)
        details_key = f"pending_step_meta:{action_id}"
        raw_details = self.state.setting(details_key)
        details = self._pending_step_details(raw_details) if raw_details else {}
        step_id, only = (
            self._pending_step_mapping(mapping) if mapping else (None, False))
        if step_id:
            step = next(
                (item for item in self.state.steps(row["project_id"], "next")
                 if str(item["id"]) == step_id),
                None,
            )
            if step:
                if result.ok:
                    label = planner.outcome(task, result)
                    if only:
                        self.state.close_step(int(step_id))
                        summary = (result.summary or "")[:200]
                        self.state.log_step(
                            row["project_id"], "done",
                            f"{step['body']} — approved, {label}: {summary}",
                            [task.id],
                        )
                        failure_prefix = f"{step['body']} failed:"
                        for problem in self.state.steps(
                                row["project_id"], "problem"):
                            if problem["body"].startswith(failure_prefix):
                                prior_labels = details.get("prior_labels")
                                if (isinstance(prior_labels, list)
                                        and label == "verified"
                                        and all(item == "verified"
                                                for item in prior_labels)):
                                    labels = [*prior_labels, label]
                                    prior_summaries = details.get(
                                        "prior_summaries", [])
                                    if not isinstance(prior_summaries, list):
                                        prior_summaries = []
                                    summaries = "; ".join([
                                        *prior_summaries,
                                        f"{task.capability}: "
                                        f"{(result.summary or result.error or '')[:200]}",
                                    ])
                                    self.state.add_procedure(
                                        row["project_id"],
                                        _procedure_problem(
                                            problem["body"], step["body"]),
                                        f"{step['body']} — {summaries[:300]}",
                                        verified_by=", ".join(labels),
                                    )
                                self.state.close_step(problem["id"])
                    else:
                        self.state.log_step(
                            row["project_id"], "note",
                            f"approved change #{action_id} ran ({label}); "
                            "the rest of this step still needs to run",
                            [task.id],
                        )
                else:
                    error = (result.error or result.summary or "failed")[:200]
                    self.state.log_step(
                        row["project_id"], "problem",
                        f"{step['body']} failed: {error}", [task.id])
        self.state.set_setting(setting_key, "")
        self.state.set_setting(details_key, "")
        outcome = result.summary if result.ok else f"failed: {result.error}"
        if task.capability == "ui.act":
            machine = task.target or self.local_worker_id
            self.hands.record(
                row["description"], hands_outcome(result), result.ok,
                machine=machine,
            )
            self.state.notice(
                "hands", f"Hands #{action_id} on {machine}: {outcome}",
                row["project_id"],
            )
        else:
            self.state.notice("os_change", f"Change #{action_id}: {outcome}", row["project_id"])
        return outcome

    def decline_action(self, action_id: int) -> str:
        row = next(
            (item for item in self.state.pending_actions()
             if item["id"] == action_id),
            None,
        )
        if self.state.decline_action(action_id):
            setting_key = f"pending_step:{action_id}"
            details_key = f"pending_step_meta:{action_id}"
            mapping = self.state.setting(setting_key)
            step_id, _ = (
                self._pending_step_mapping(mapping) if mapping else (None, False))
            if step_id:
                step = None
                if row:
                    step = next(
                        (item for item in self.state.steps(
                            row["project_id"], "next")
                         if str(item["id"]) == step_id),
                        None,
                    )
                if step and row:
                    self.state.log_step(
                        row["project_id"], "note",
                        f"owner declined pending change #{action_id} for: "
                        f"{step['body']}",
                    )
            self.state.set_setting(setting_key, "")
            self.state.set_setting(details_key, "")
            return f"declined pending change #{action_id}"
        return f"pending change #{action_id} is not awaiting approval"

    # ---- supervisor loop -------------------------------------------------

    async def supervise(self) -> None:
        """Runs forever, independent of conversation. This is the difference
        between a butler and a chatbot."""
        tick = self.cfg["core"]["supervisor_tick_s"]
        while True:
            try:
                await self._tick()
                await self._write_status()
            except Exception:
                log.exception("supervisor tick failed")
            await asyncio.sleep(tick)

    WARM_EVERY_S = 240

    def _reply_opening(self) -> str:
        """The start of the prompt his next conversational reply will have:
        the briefing and recent conversation, up to the owner's words. Read
        ahead of time, the first "hello" after a pause pays only for itself.
        Must match how _speak lays the prompt out."""
        last = self.state.db.execute(
            "SELECT project_id FROM conversation WHERE role='User' "
            "ORDER BY at DESC, id DESC LIMIT 1").fetchone()
        project_id = self.active_project or (last["project_id"] if last else None)
        briefing, _ = self._conversation_briefing(
            project_id, message="hello", small_talk=True)
        recent = self._recent_conversation(project_id, small_talk=True)
        return f"{briefing}\n\nRecent conversation:\n{recent}\n\nUser: "

    async def keep_warm_loop(self) -> None:
        """Keep his model loaded and his persona in Ollama's prompt cache, so
        a "hello" after a quiet spell reads only the new part of the prompt
        instead of the whole persona again. Runs at startup, then only while
        nobody is talking, so it never delays a reply."""
        first = True
        while True:
            try:
                last = self.state.db.execute(
                    "SELECT MAX(at) AS at FROM conversation WHERE role='User'"
                ).fetchone()
                idle = time.time() - float((last["at"] if last else 0) or 0)
                if first or (not self._talking and idle >= 60):
                    took = await llm.warm(self.cfg, self.persona,
                                          prompt=self._reply_opening())
                    if first or took > 5:
                        log.info("model warm (persona and briefing cached) in %.1fs", took)
                    first = False
            except Exception as exc:
                log.warning("couldn't warm the model: %s", exc)
            await asyncio.sleep(self.WARM_EVERY_S)

    INITIATIVE_IDLE_S = 20      # the conversation has paused this long
    INITIATIVE_SCAN_S = 60

    async def initiative_loop(self, tick: float = 5.0) -> None:
        """Noticing (a folder listing), deliberating and running his own jobs.
        Deliberation waits until nobody is mid-conversation, so it never
        holds up a reply; the jobs never call the model at all."""
        last_scan = 0.0
        while True:
            try:
                now = time.time()
                if now - last_scan >= self.INITIATIVE_SCAN_S:
                    last_scan = now
                    self.initiative.scan()
                self.initiative.run_due_jobs()
                self.initiative.retry_held()
                last = self.state.db.execute(
                    "SELECT MAX(at) AS at FROM conversation WHERE role='User'"
                ).fetchone()
                quiet_for = now - float((last["at"] if last else 0) or 0)
                if not self._talking and quiet_for >= self.INITIATIVE_IDLE_S:
                    await self.initiative.deliberate_pending(limit=1)
            except Exception:
                log.exception("initiative loop failed")
            await asyncio.sleep(tick)

    _STOP_RE = re.compile(
        r"(?:stop|stop that|stop it|cancel that|cancel it|never mind|don'?t do that)",
        re.IGNORECASE)
    _WHY_RE = re.compile(
        r"(?:why(?:'d| did) you (?:do|say|make|pull up) (?:that|this|it)"
        r"|what made you (?:do|say) (?:that|this|it)|why that)",
        re.IGNORECASE)
    _LEAVE_RE = re.compile(
        r"(?:leave|don'?t touch|hands off|stay out of)\s+(?:the\s+)?(.+?)"
        r"(?:\s+(?:project|alone))*", re.IGNORECASE)
    _MAY_TOUCH_RE = re.compile(
        r"you can (?:work on|touch)\s+(?:the\s+)?(.+?)(?:\s+project)?\s+again",
        re.IGNORECASE)
    _FOLLOW_RE = re.compile(
        r"(?:keep an eye on|follow)\s+(?:the\s+)?(.+?)(?:\s+project)?",
        re.IGNORECASE)
    _UNFOLLOW_RE = re.compile(
        r"stop following\s+(?:the\s+)?(.+?)(?:\s+project)?", re.IGNORECASE)

    _FORGET_VOICE_RE = re.compile(
        r"^\s*(?:flint[,:]?\s*)?(?:please\s+)?(?:forget|delete|erase|stop\s+learning)\s+my\s+voice\b", re.I)
    _KNOW_VOICE_RE = re.compile(
        r"\b(?:do|how\s+well\s+do|can)\s+you\s+(?:know|recogni[sz]e|tell)\s+my\s+voice\b", re.I)

    _REVIEW_NOW_RE = re.compile(
        r"^\s*(?:flint[,:]?\s*)?(?:please\s+|can you\s+|could you\s+)?"
        r"(?:review|look back (?:over|on|at))\s+(?:your|the|to)?\s*(?:day|today|yesterday)\b", re.I)
    _NOTES_RE = re.compile(
        r"\bwhat\s+(?:notes|lessons)\s+have\s+you\s+(?:made|kept|learned)\b"
        r"|\bwhat\s+have\s+you\s+learned\s+about\s+yourself\b", re.I)
    _FORGET_NOTES_RE = re.compile(
        r"^\s*(?:flint[,:]?\s*)?(?:please\s+)?(?:forget|drop|clear)\s+(?:all\s+)?"
        r"your\s+(?:notes|lessons)\b", re.I)

    def _review_command(self, message: str) -> str | None:
        if self._FORGET_NOTES_RE.search(message):
            count = self.self_review.forget_lessons()
            return (f"Done. I've dropped the {count} notes I'd kept for myself."
                    if count else "I wasn't keeping any notes for myself.")
        if self._NOTES_RE.search(message):
            lessons = self.self_review.lessons()
            if not lessons:
                return "None yet. When I look back over a day, anything I'd change comes to you for your OK first."
            return "The notes I keep, each one with your OK:\n" + "\n".join(f"- {x}" for x in lessons)
        if self._REVIEW_NOW_RE.search(message):
            if self.self_review.running:
                return "I'm already looking back over the day; my suggestions will come to you as cards."
            self._review_in_background()
            return ("Very good. I'll look back over the day once we've stopped talking; anything I'd "
                    "change comes to you as a card, and nothing changes without your OK.")
        return None

    def _review_in_background(self) -> None:
        async def _run():
            try:
                await self._wait_for_a_pause()
                await self.self_review.review()
            except Exception:
                log.exception("self-review failed")
        task = asyncio.ensure_future(_run())
        self._bg_tasks.add(task)
        task.add_done_callback(self._bg_tasks.discard)

    REVIEW_CHECK_S = 300

    async def self_review_loop(self) -> None:
        """Once a day, while nobody is talking, he looks back over the day
        and leaves his suggestions for your OK. Silent: nothing is said."""
        while True:
            try:
                if not self._talking and self.self_review.due():
                    await self.self_review.review()
            except Exception:
                log.exception("self-review loop failed")
            await asyncio.sleep(self.REVIEW_CHECK_S)

    def _voiceprint_command(self, message: str) -> str | None:
        if self._FORGET_VOICE_RE.search(message):
            count = self.voiceprint.forget()
            return (f"Done. I've set aside the {count} samples of your voice and won't use them; "
                    "I'll start learning it again from scratch the next time you talk to me.")
        if self._KNOW_VOICE_RE.search(message):
            status = self.voiceprint.status()
            if not status["available"]:
                return "I can't learn voices on this machine yet: the voiceprint model isn't installed."
            if status["ready"]:
                return (f"Yes. I know it from {status['samples']} of your voice messages, and I keep "
                        "learning. Only you can talk over me; someone else's voice, or my own from the "
                        "speakers, doesn't stop me.")
            return (f"Not yet: I've learned from {status['samples']} of the {status['needed']} voice "
                    "messages I need. Until then, anyone's voice can talk over me.")
        return None

    def _initiative_command(self, message: str, project_id: str | None) -> str | None:
        """The owner's controls over Flint's own initiative. Plain code: a
        stop, a hands-off or a "why" never waits on the model."""
        text = re.sub(r"^\s*flint\s*,?\s*", "", message.strip(), flags=re.IGNORECASE)
        text = text.strip().rstrip(".!?").strip()
        if self._WHY_RE.fullmatch(text):
            return self.initiative.explain()
        if self._STOP_RE.fullmatch(text):
            stopped = self.initiative.stop()
            if not stopped:
                return None
            return (f"Stopped. {'That' if stopped == 1 else 'Those'} won't run, "
                    "and I won't start it again on my own.")
        for pattern, action in (
            (self._UNFOLLOW_RE, "unfollow"), (self._MAY_TOUCH_RE, "may_touch"),
            (self._LEAVE_RE, "leave"), (self._FOLLOW_RE, "follow"),
        ):
            match = pattern.fullmatch(text)
            if not match:
                continue
            name = match.group(1).strip()
            if name.casefold() in {"it", "this", "that"}:
                project = self.state.project(project_id) if project_id else None
            else:
                project = self.state.find_project(name)
            if not project:
                return None
            pid, label = project["id"], project["name"]
            if action == "leave":
                stopped = self.initiative.leave_alone(pid, said=message)
                extra = (f" I've stopped {stopped} thing{'s' if stopped != 1 else ''} "
                         "I had waiting for it.") if stopped else ""
                return (f"Understood. I won't touch {label}: no studies, no "
                        f"changes, nothing pulled up. I may still mention "
                        f"something if it matters.{extra}")
            if action == "may_touch":
                self.initiative.may_touch(pid)
                return f"All right, {label} is open to me again."
            if action == "unfollow":
                self.initiative.unfollow(pid)
                return f"I'll stop following {label}."
            if not project.get("root"):
                return (f"{label} has no folder I can look at, so there's "
                        "nothing for me to follow yet.")
            self.initiative.follow(pid)
            return (f"I'll keep an eye on {label}'s folder. When something "
                    "changes I'll decide whether it's worth your time; "
                    "usually it won't be.")
        return None

    async def companion_loop(self) -> None:
        while True:
            try:
                await self.companion.maybe_remark()
            except Exception:
                log.exception("companion loop failed")
            await asyncio.sleep(10)

    async def _write_status(self) -> None:
        """Heartbeat for the dashboard: current household truth to a file the
        status board reads. Best-effort; never breaks supervision."""
        try:
            now = time.time()
            workers = await self.live_workers_by_node()
            seen = {p.node_id: p for p in await self.bus.seen_nodes()}
            nodes = []
            for row in self.state.all_nodes():
                nid = row["node_id"]
                last = seen[nid].seen_at if nid in seen else (row.get("last_seen") or 0)
                online = nid in seen or nid in workers
                try:
                    caps = json.loads(row.get("capabilities") or "[]")
                except Exception:
                    caps = [c for c in (row.get("capabilities") or "").split(",") if c]
                nodes.append({
                    "id": nid, "name": row.get("name") or nid,
                    "capabilities": caps,
                    "online": bool(online),
                    "last_seen_s": round(now - last, 1) if last else None,
                    "working": nid in workers and workers[nid].queue_depth > 0,
                    "queue": workers.get(nid).queue_depth if nid in workers else 0,
                })
            status = {
                "ts": now,
                "flint": {
                    "model": self.cfg.get("core", {}).get("model", "?"),
                    "bus": self.cfg.get("bus", {}).get("kind", "?"),
                    "projects": len(self.state.active_projects()),
                    "pending_actions": len(self.state.pending_actions()),
                },
                "nodes": nodes,
                "in_flight": self.state.in_flight_tasks(),
            }
            path = Path.home() / ".flint" / "status.json"
            path.parent.mkdir(exist_ok=True)
            tmp = path.with_suffix(".tmp")
            tmp.write_text(json.dumps(status))
            os.replace(tmp, path)
        except Exception:
            if not getattr(self, "_status_err_logged", False):
                self._status_err_logged = True
                log.exception("status heartbeat failed (dashboard will be blind)")

    async def _tick(self) -> None:
        # A closed laptop lid is indistinguishable from a crash, and both
        # want the same response.
        for row in self.state.expired_leases():
            if row["attempt"] < 2:
                log.warning("lease expired on %s, requeueing", row["id"])
                self.state.finish(row["id"], "queued")
                self.state.notice(
                    "requeue",
                    f"{row['capability']} was reclaimed from {row['assigned_to']} and requeued",
                    row["project_id"],
                )
            else:
                self.state.finish(row["id"], "error", error="abandoned after 2 attempts")
                self.state.notice(
                    "failed",
                    f"{row['capability']} failed after repeated worker loss",
                    row["project_id"],
                )
        for row in self.state.db.execute(
            "SELECT id,project_id,capability,status FROM tasks "
            "WHERE finished_at IS NOT NULL "
            "AND status NOT IN ('queued','claimed','running','pending') "
            "ORDER BY finished_at,id"
        ).fetchall():
            if row["id"] in self._companion_seen_finished_ids:
                continue
            self._companion_seen_finished_ids.add(row["id"])
            if (row["capability"].startswith("speech.")
                    or row["capability"] == "screen.grab"):
                continue
            self.companion.event(
                "task_finished", project_id=row["project_id"],
                detail=f"{row['capability']} {row['status']}",
            )
            if self.initiative.following(row["project_id"]):
                self.initiative.trigger(
                    "job_finished",
                    f"{row['capability']} finished: {row['status']}",
                    project_id=row["project_id"], key=f"job_finished:{row['id']}")

        # A machine that shows up should not have to wait for you to think
        # to ask. Noticed here, mentioned on your next turn.
        for profile in await self.unassigned_nodes():
            if not self.state.known_node(profile.node_id):
                self.state.notice(
                    "new_node",
                    f"A new machine is on the network and has no job: "
                    f"{profile.describe()} [id {profile.node_id}]",
                )
                self.state.record_node(
                    Assignment(node_id=profile.node_id, name="", capabilities=[],
                               note="seen, not yet assigned"),
                    profile,
                )

        # A worker that arrived with its own config file is as much a member
        # of the household as an enrolled one: record it so /nodes, the
        # dashboard and the enrollment proposals know what it covers.
        seen = {p.node_id: p for p in await self.bus.seen_nodes()}
        live = await self.live_workers_by_node()
        for node_id, worker in live.items():
            known = self.state.known_node(node_id)
            if known and json.loads(known.get("capabilities") or "[]") == worker.capabilities:
                continue
            profile = seen.get(node_id)
            if profile is None:
                continue
            if not known and node_id != self.local_node_id:
                self.state.notice(
                    "new_node",
                    f"{worker.worker_id} ({profile.hostname}) joined offering "
                    f"{', '.join(worker.capabilities)}",
                )
            self.state.record_node(
                Assignment(node_id=node_id, name=worker.worker_id,
                           capabilities=list(worker.capabilities),
                           note="configured on the machine itself"),
                profile,
            )

        # Comings and goings, once per transition: the owner hears that the
        # zenbook dropped off before he asks for the work only it can do.
        online = set(live)
        assigned = {
            r["node_id"]: r for r in self.state.all_nodes()
            if r.get("capabilities") not in (None, "", "[]")
        }
        for node_id in (self._online_nodes - online) & set(assigned):
            self.state.notice("node_offline",
                              f"{assigned[node_id].get('name') or node_id} went offline")
        for node_id in online & self._offline_nodes:
            self.state.notice("node_online", f"{live[node_id].worker_id} is back online")
        # A machine enrolled this tick has not "gone" anywhere: its first
        # heartbeat is a join (already announced), not a return. Likewise the
        # first tick after boot, before anyone has had time to heartbeat.
        fresh = set(assigned) if self._assigned_seen is None else set(assigned) - self._assigned_seen
        self._online_nodes = online
        self._offline_nodes = set(assigned) - online - fresh
        self._assigned_seen = set(assigned)

        cutoff = time.time() - STALE_PROJECT_DAYS * 86400
        for project in self.state.active_projects():
            if project["updated_at"] < cutoff:
                blocking = [q for q in self.state.open_questions(project["id"]) if q["blocking"]]
                if blocking:
                    self.state.notice(
                        "stalled",
                        f"{project['name']} has been idle a week, blocked on: "
                        f"{blocking[0]['question']}",
                        project["id"],
                    )
