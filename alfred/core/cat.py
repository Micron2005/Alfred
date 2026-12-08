"""Owner-mediated C.A.T. handoffs with a replaceable manual transport."""

from __future__ import annotations

import re
import secrets
import threading
import time
import unicodedata

from alfred.core.state import State

HANDOFF_ID = re.compile(r"\bCAT-[0-9A-F]{6}\b", re.IGNORECASE)
ASK = re.compile(
    r"(?:alfred[,\s]+)?"
    r"(?:(?:can\s+you|could\s+you|please)\s+)?"
    r"(?:ask|get)\b\s+"
    r"(?:cat\b|c\.?\s*a\.?\s*t(?:\.|\b))"
    r"(?:['’]s\s+help)?"
    r"(?:\s+(?:about|with|for|to|if|whether)\b|\s*[:,\-]\s*)?"
    r"\s*(?P<question>.*)",
    re.IGNORECASE | re.DOTALL,
)
_URL = re.compile(r"https?://[^\s<>]+", re.IGNORECASE)
_URL_TRAILING = ").,;:!?'\"]"
_CANCELLED_RETENTION_S = 60 * 60


class CatError(ValueError):
    """An owner-facing C.A.T. handoff error."""


class ManualTransport:
    def render(self, handoff: dict) -> str:
        handoff_id = handoff["id"]
        lines = [
            f"Request for C.A.T. from Alfred — ID {handoff_id}",
            f"Question: {handoff['question']}",
        ]
        approved = [
            item for item in handoff.get("context", [])
            if item.get("approved")
        ]
        if approved:
            lines.append("Context Mukarram approved:")
            lines.extend(
                f"- {item['label']}: {item['text']}" for item in approved
            )
        lines.append(
            f"Please start your reply with {handoff_id} so Alfred can match it.")
        return "\n".join(lines)

    def parse_reply(self, handoff: dict, text: str) -> dict:
        if not isinstance(text, str):
            raise CatError("Paste C.A.T.'s reply as text.")
        cleaned = "".join(
            char for char in text
            if char in "\n\t" or unicodedata.category(char) != "Cc"
        ).strip()
        if not cleaned:
            raise CatError("The reply can't be empty.")
        if len(cleaned) > 20000:
            raise CatError("The reply is too long (20,000 characters max).")

        ids = list(dict.fromkeys(
            match.upper() for match in HANDOFF_ID.findall(cleaned)))
        handoff_id = str(handoff["id"]).upper()
        foreign = next((found for found in ids if found != handoff_id), None)
        if ids and handoff_id not in ids:
            raise CatError(
                f"That reply is for {foreign}, not {handoff_id}.")

        sources = []
        seen = set()
        for match in _URL.finditer(cleaned):
            url = match.group().rstrip(_URL_TRAILING)
            if url and url not in seen:
                seen.add(url)
                sources.append(url)
                if len(sources) == 20:
                    break
        return {"reply": cleaned, "sources": sources}


class CatDesk:
    def __init__(self, state: State, transport: ManualTransport | None = None):
        self.state = state
        self.transport = transport or ManualTransport()
        self._lock = threading.RLock()

    @staticmethod
    def _question(value: str) -> str:
        if not isinstance(value, str):
            raise CatError("The question must be text.")
        question = value.strip()
        if not question or len(question) > 2000:
            raise CatError("The question must be 1–2,000 characters.")
        return question

    def _context_candidates(self, project_id: str | None) -> list[dict]:
        if not project_id:
            return []
        project = self.state.project(project_id)
        if not project:
            return []

        project_text = str(project.get("name") or "")
        goal = str(project.get("goal") or "").strip()
        if goal:
            project_text += f"\nGoal: {goal}"
        candidates = [{
            "label": "Project",
            "text": project_text,
            "approved": False,
        }]
        candidates.extend(
            {"label": "Decision", "text": str(row["decision"]), "approved": False}
            for row in self.state.standing_decisions(project_id)[:5]
        )
        candidates.extend(
            {"label": "Open question", "text": str(row["question"]), "approved": False}
            for row in self.state.open_questions(project_id)[:3]
        )
        return candidates

    def _get(self, handoff_id: str) -> dict:
        normalized = str(handoff_id).upper()
        row = self.state.cat_handoff(normalized)
        if row is None:
            raise CatError(f"No C.A.T. request {normalized}")
        return row

    def _view(self, handoff: dict) -> dict:
        return {
            "id": handoff["id"],
            "project_id": handoff["project_id"],
            "question": handoff["question"],
            "context": handoff["context"],
            "status": handoff["status"],
            "request_text": self.transport.render(handoff),
            "reply": handoff["reply"],
            "sources": handoff["sources"],
            "created_at": handoff["created_at"],
            "answered_at": handoff["answered_at"],
            "decision_id": handoff["decision_id"],
        }

    def ask(self, question: str, project_id: str | None) -> dict:
        cleaned = self._question(question)
        context = self._context_candidates(project_id)
        with self._lock:
            while True:
                handoff_id = "CAT-" + secrets.token_hex(3).upper()
                if self.state.cat_handoff(handoff_id) is None:
                    break
            handoff = self.state.create_cat_handoff(
                handoff_id, project_id, cleaned, context)
        return self._view(handoff)

    def command(self, message: str, project_id: str | None) -> str | None:
        match = ASK.fullmatch(message.strip())
        if not match:
            return None
        question = match.group("question").strip()
        if not re.search(r"\w", question):
            return (
                "What should I ask C.A.T.? Say it in one go, like "
                "“ask Cat what battery fits the ESP32”."
            )
        try:
            handoff = self.ask(question, project_id)
        except CatError as exc:
            return str(exc)
        return (
            f"I wrote request {handoff['id']} for C.A.T. Open Ask C.A.T. in the sidebar "
            "to choose what project context to share, copy it to her, then paste "
            "her answer there. I'll keep going in the meantime."
        )

    def set_context(
        self, handoff_id: str, approved: list[int],
        question: str | None = None,
    ) -> dict:
        with self._lock:
            handoff = self._get(handoff_id)
            if handoff["status"] != "pending":
                raise CatError("Context can only be changed while the request is pending.")
            if not isinstance(approved, list) or any(
                type(index) is not int for index in approved
            ):
                raise CatError("Approved context must be a list of indices.")
            if any(index < 0 or index >= len(handoff["context"]) for index in approved):
                raise CatError("A context selection is out of range.")
            if question is not None:
                question = self._question(question)
            selected = set(approved)
            context = [
                {**item, "approved": index in selected}
                for index, item in enumerate(handoff["context"])
            ]
            fields = {"context": context}
            if question is not None:
                fields["question"] = question
            self.state.update_cat_handoff(handoff["id"], **fields)
            return self._view(self._get(handoff["id"]))

    def import_reply(self, handoff_id: str, text: str) -> dict:
        with self._lock:
            handoff = self._get(handoff_id)
            if handoff["status"] == "cancelled":
                raise CatError("That request was cancelled.")
            if handoff["status"] == "answered":
                raise CatError("That request already has an answer.")
            parsed = self.transport.parse_reply(handoff, text)
            self.state.update_cat_handoff(
                handoff["id"], status="answered", reply=parsed["reply"],
                sources=parsed["sources"], answered_at=time.time(),
            )
            return self._view(self._get(handoff["id"]))

    def cancel(self, handoff_id: str) -> dict:
        with self._lock:
            handoff = self._get(handoff_id)
            if handoff["status"] == "answered":
                raise CatError("That request already has an answer.")
            if handoff["status"] == "cancelled":
                raise CatError("That request was already cancelled.")
            self.state.update_cat_handoff(handoff["id"], status="cancelled")
            return self._view(self._get(handoff["id"]))

    def save_decision(self, handoff_id: str, decision: str) -> dict:
        with self._lock:
            handoff = self._get(handoff_id)
            if handoff["status"] != "answered":
                raise CatError("A decision can only be saved after C.A.T. answers.")
            if not handoff["project_id"]:
                raise CatError("This request isn't attached to a project.")
            if handoff["decision_id"] is not None:
                raise CatError("A decision has already been saved for this request.")
            if not isinstance(decision, str):
                raise CatError("The decision must be text.")
            cleaned = decision.strip()
            if not cleaned or len(cleaned) > 500:
                raise CatError("The decision must be 1–500 characters.")
            decision_id = self.state.record_decision(
                handoff["project_id"], cleaned,
                f"From C.A.T. ({handoff['id']})",
            )
            self.state.update_cat_handoff(
                handoff["id"], decision_id=decision_id)
            return self._view(self._get(handoff["id"]))

    def list(self, limit: int = 20) -> list[dict]:
        now = time.time()
        rows = [
            row for row in self.state.cat_handoffs()
            if not (
                row["status"] == "cancelled"
                and now - float(row["created_at"] or 0) > _CANCELLED_RETENTION_S
            )
        ]
        rows.sort(key=lambda row: (
            row["status"] != "pending",
            -float(row["answered_at"] or row["created_at"] or 0),
        ))
        return [self._view(row) for row in rows[:max(0, int(limit))]]
