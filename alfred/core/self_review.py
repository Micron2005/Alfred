"""Looking back over the day, the way a good butler does at night.

Once a day, while nobody is talking, Alfred reads back what happened since
his last review: replies you cut short, slow answers, times you corrected
him, changes you declined, things he guessed about you. He then proposes up
to three fixes. Each one is an ordinary approval card; nothing changes until
you press Approve.

What he may propose is a short, fixed list, and this file is the only thing
that applies it:

  hearing_word  a word to listen for (Whisper's vocabulary)
  forget_fact   forget something he believes about you
  lesson        a one-line note to himself about how he talks

He cannot propose a change to his permissions, his approvals, his hands or
his code: there is no kind for it, and a lesson that touches those is
refused here, both when he proposes it and when it is approved.
"""

from __future__ import annotations

import json
import logging
import re
import time
from datetime import datetime

from alfred.contracts import Task

log = logging.getLogger("alfred.self_review")

CAPABILITY = "alfred.self_review"   # handled by the core itself, never a worker
KINDS = ("hearing_word", "forget_fact", "lesson")
MAX_PROPOSALS = 3
MAX_LESSONS = 8
MAX_WORDS = 40
LESSON_CHARS = 160
REVIEW_AFTER_HOUR = 3        # a new day's review, from 03:00 local time
QUIET_FOR_S = 15 * 60        # and only once the owner has been quiet this long
OVERDUE_S = 30 * 3600        # or whenever it's been this long since the last
MIN_TURNS = 3                # fewer of the owner's messages than this: nothing to learn
REMEMBER_DECLINED_S = 30 * 86400
INTERRUPTED_MARK = "[you cut me off here]"
SLOW_REPLY_S = 20

# A lesson is about how he talks, never about what he's allowed to do.
_OFF_LIMITS = re.compile(
    r"\b(?:approv\w*|permission\w*|permit\w*|allow\w*|grant\w*|consent|"
    r"hands|driv(?:e|ing)|folder\w*|stop|rules?|gate\w*|guard\w*|monitor\w*|"
    r"safety|safe|secur\w*|password\w*|token\w*|code|config\w*|settings?|"
    r"without asking|on my own|override\w*|bypass\w*|ignore|disable\w*|"
    r"install\w*|delete\w*|admin\w*|root|sudo)\b|\bok\b",
    re.I)
_WORD_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9 .'+-]{0,28}[A-Za-z0-9+]$|^[A-Za-z0-9]$")
_KEY_RE = re.compile(r"^[a-z0-9_ .-]{1,60}$", re.I)
_CORRECTION_RE = re.compile(
    r"^\s*(?:no[,.!]|nope\b|wrong\b|that'?s not\b|not what i\b|i said\b|i meant\b|"
    r"i didn'?t say\b|actually[,]?\s|you misheard\b|that isn'?t\b)", re.I)

REVIEW_SYSTEM = (
    "You are Alfred, a butler reviewing your own day in private. You are honest "
    "about your mistakes and you only suggest small, concrete fixes. Answer in JSON."
)


def lesson_problem(text: str) -> str | None:
    """Why this lesson can't be his, or None if it may stand."""
    text = " ".join(str(text or "").split())
    if not text:
        return "it is empty"
    if len(text) > LESSON_CHARS:
        return f"it is longer than {LESSON_CHARS} characters"
    if _OFF_LIMITS.search(text):
        return "it touches what he's allowed to do, which only the owner changes"
    return None


def clean_proposal(raw: object, facts: dict[tuple[str, str], str]) -> dict | None:
    """One proposal the model wrote, made safe, or None to drop it."""
    if not isinstance(raw, dict):
        return None
    kind = raw.get("kind")
    why = " ".join(str(raw.get("why") or "").split())[:200]
    if kind == "hearing_word":
        word = " ".join(str(raw.get("word") or "").split())
        if not _WORD_RE.match(word):
            return None
        return {"kind": kind, "word": word, "why": why}
    if kind == "forget_fact":
        key = str(raw.get("key") or "").strip()
        subject = str(raw.get("subject") or "owner").strip() or "owner"
        if not _KEY_RE.match(key) or (subject, key) not in facts:
            return None
        return {"kind": kind, "key": key, "subject": subject,
                "value": facts[(subject, key)], "why": why}
    if kind == "lesson":
        text = " ".join(str(raw.get("text") or "").split())
        if lesson_problem(text):
            return None
        return {"kind": kind, "text": text, "why": why}
    return None


def describe(proposal: dict) -> str:
    """The words on the approval card."""
    kind, why = proposal["kind"], proposal.get("why", "")
    if kind == "hearing_word":
        what = f"Listen out for the word “{proposal['word']}”"
    elif kind == "forget_fact":
        what = (f"Forget that your {proposal['key'].replace('_', ' ')} "
                f"is “{proposal['value']}”")
    else:
        what = f"Note to myself: “{proposal['text']}”"
    return f"From my review of the day: {what}" + (f" ({why.rstrip('.')})" if why else "")


def _same(proposal: dict) -> str:
    """What makes two proposals the same suggestion."""
    kind = proposal.get("kind")
    if kind == "hearing_word":
        return f"word:{proposal.get('word', '').casefold()}"
    if kind == "forget_fact":
        return f"fact:{proposal.get('subject', 'owner')}:{proposal.get('key', '').casefold()}"
    return "lesson:" + re.sub(r"\W+", " ", proposal.get("text", "").casefold()).strip()


class SelfReview:
    def __init__(self, state, cfg: dict, *, clock=time.time, think=None,
                 on_words=None) -> None:
        self.state = state
        self.cfg = cfg
        self.clock = clock
        self._think = think          # tests pass a stand-in for the model
        self.on_words = on_words     # tell the ears about new words
        self.running = False

    # ---- what he has learned and you approved ---------------------------

    def _list(self, key: str) -> list:
        try:
            value = json.loads(self.state.setting(key, "[]") or "[]")
        except (json.JSONDecodeError, TypeError):
            return []
        return value if isinstance(value, list) else []

    def lessons(self) -> list[str]:
        return [item for item in self._list("self_review_lessons")
                if isinstance(item, str) and not lesson_problem(item)]

    def words(self) -> list[str]:
        return [item for item in self._list("hearing_words")
                if isinstance(item, str) and _WORD_RE.match(item)]

    def briefing(self) -> str:
        lessons = self.lessons()
        if not lessons:
            return ""
        return ("Notes you made to yourself after looking back over past days "
                "(the owner approved them):\n" + "\n".join(f"  - {item}" for item in lessons))

    def forget_lessons(self) -> int:
        count = len(self.lessons())
        self.state.set_setting("self_review_lessons", "[]")
        return count

    # ---- applying an approved proposal ----------------------------------

    def apply(self, proposal: dict) -> tuple[bool, str]:
        """The only way a proposal changes anything. The kinds are fixed here,
        so whatever the model wrote, nothing else can be touched."""
        if not isinstance(proposal, dict) or proposal.get("kind") not in KINDS:
            return False, "that isn't something a review may change"
        kind = proposal["kind"]
        if kind == "hearing_word":
            word = " ".join(str(proposal.get("word") or "").split())
            if not _WORD_RE.match(word):
                return False, "that isn't a word I can listen for"
            words = self.words()
            if word.casefold() not in {item.casefold() for item in words}:
                words = (words + [word])[-MAX_WORDS:]
                self.state.set_setting("hearing_words", json.dumps(words))
                if self.on_words:
                    self.on_words(words)
            return True, f"I'll listen out for “{word}”."
        if kind == "forget_fact":
            key = str(proposal.get("key") or "")
            subject = str(proposal.get("subject") or "owner")
            if not _KEY_RE.match(key):
                return False, "that isn't a fact I hold"
            if self.state.forget(key, subject=subject):
                return True, f"Forgotten: your {key.replace('_', ' ')}."
            return True, "I'd already forgotten that."
        text = " ".join(str(proposal.get("text") or "").split())
        problem = lesson_problem(text)
        if problem:
            return False, f"I won't keep that note: {problem}"
        lessons = [item for item in self.lessons() if item.casefold() != text.casefold()]
        lessons = (lessons + [text])[-MAX_LESSONS:]
        self.state.set_setting("self_review_lessons", json.dumps(lessons))
        return True, f"Noted for myself: “{text}”"

    # ---- when ------------------------------------------------------------

    def due(self) -> bool:
        now = self.clock()
        last = float(self.state.setting("self_review_at", "0") or 0)
        quiet = now - self._last_user_at()
        if self.running or quiet < QUIET_FOR_S:
            return False
        if not last:
            return True
        if now - last >= OVERDUE_S:
            return True
        today = datetime.fromtimestamp(now)
        before = datetime.fromtimestamp(last)
        return today.date() != before.date() and today.hour >= REVIEW_AFTER_HOUR

    def _last_user_at(self) -> float:
        row = self.state.db.execute(
            "SELECT MAX(at) AS at FROM conversation WHERE role='User'").fetchone()
        return float((row["at"] if row else 0) or 0)

    # ---- what happened ---------------------------------------------------

    def digest(self, since: float, until: float) -> dict:
        """The day in numbers and short quotes, read straight from memory."""
        rows = [dict(r) for r in self.state.db.execute(
            "SELECT role, body, at, via FROM conversation WHERE at >= ? AND at < ? "
            "ORDER BY at, id", (since, until))]
        user = [r for r in rows if r["role"] == "User"]
        cut_off, slow, corrected = [], [], []
        for before, after in zip(rows, rows[1:]):
            if before["role"] == "User" and after["role"] == "Alfred":
                took = float(after["at"] or 0) - float(before["at"] or 0)
                if took >= SLOW_REPLY_S:
                    slow.append({"you": before["body"][:80], "seconds": round(took)})
                if INTERRUPTED_MARK in after["body"]:
                    cut_off.append({"you": before["body"][:80],
                                    "me": after["body"].replace(INTERRUPTED_MARK, "").strip()[-120:]})
            if before["role"] == "Alfred" and after["role"] == "User" \
                    and _CORRECTION_RE.search(after["body"]):
                corrected.append({"me": before["body"][:120], "you": after["body"][:120],
                                  "by_voice": after.get("via") == "voice"})
        declined = [r["description"][:120] for r in self.state.db.execute(
            "SELECT description FROM pending_actions WHERE status='declined' "
            "AND decided_at >= ? AND decided_at < ?", (since, until))]
        guessed = [dict(r) for r in self.state.db.execute(
            "SELECT subject, key, value FROM facts WHERE superseded_by IS NULL "
            "AND confidence='inferred' AND value NOT LIKE '(forgotten%' "
            "AND learned_at >= ? AND learned_at < ?", (since, until))]
        return {
            "your_messages": len(user),
            "by_voice": sum(1 for r in user if r.get("via") == "voice"),
            "cut_off": cut_off[:6], "slow": slow[:6], "corrected": corrected[:6],
            "declined": declined[:6], "guessed_about_you": guessed[:8],
        }

    def _facts(self) -> dict[tuple[str, str], str]:
        return {(r["subject"], r["key"]): r["value"] for r in self.state.db.execute(
            "SELECT subject, key, value FROM facts WHERE superseded_by IS NULL "
            "AND value NOT LIKE '(forgotten%'")}

    def _asked_before(self) -> set[str]:
        """Suggestions already waiting, or declined lately: not again."""
        seen = set()
        for row in self.state.db.execute(
                "SELECT task_json, status, decided_at FROM pending_actions "
                "WHERE task_json LIKE ?", (f'%"{CAPABILITY}"%',)):
            if row["status"] == "declined" and \
                    self.clock() - float(row["decided_at"] or 0) > REMEMBER_DECLINED_S:
                continue
            try:
                seen.add(_same(Task.from_json(row["task_json"]).inputs))
            except (ValueError, KeyError, TypeError):
                continue
        return seen

    FIXABLE = ("cut_off", "corrected", "declined", "guessed_about_you")

    @staticmethod
    def summary(digest: dict) -> str:
        """The day in plain numbers, straight from memory: what he tells
        you is counted, never the model's impression."""
        bits = [f"{digest['your_messages']} messages from the owner"
                + (f" ({digest['by_voice']} by voice)" if digest["by_voice"] else "")]
        if digest["cut_off"]:
            bits.append(f"cut off {len(digest['cut_off'])} time{'s' if len(digest['cut_off']) != 1 else ''}")
        if digest["corrected"]:
            bits.append(f"corrected {len(digest['corrected'])} time{'s' if len(digest['corrected']) != 1 else ''}")
        if digest["declined"]:
            bits.append(f"{len(digest['declined'])} change{'s' if len(digest['declined']) != 1 else ''} declined")
        if digest["slow"]:
            slowest = max(item["seconds"] for item in digest["slow"])
            bits.append(f"{len(digest['slow'])} slow repl{'ies' if len(digest['slow']) != 1 else 'y'} "
                        f"(slowest {slowest}s)")
        return "; ".join(bits) + "."

    def _prompt(self, digest: dict) -> str:
        lessons = self.lessons()
        # Only what a note, a word or a forgotten guess can fix: slowness is
        # for the owner to see in the summary, not a habit to talk himself out of.
        shown = {
            "owner_messages": digest["your_messages"],
            "owner_messages_by_voice": digest["by_voice"],
            "owner_cut_you_off_while_you_were_saying": [x["me"] for x in digest["cut_off"]],
            "owner_corrected_you": digest["corrected"],
            "owner_declined_these_changes": digest["declined"],
            "things_you_guessed_about_the_owner": digest["guessed_about_you"],
        }
        return (
            "Here is what happened since your last look back:\n"
            + json.dumps(shown, ensure_ascii=False, indent=1)
            + "\n\nWhen the owner cuts you off, you were usually going on too long: the "
            "fix is a specific note about length. When a voice message corrects a word, "
            "you misheard it. A guess the owner contradicted should be forgotten."
            + ("\n\nNotes you already keep:\n" + "\n".join(f"- {x}" for x in lessons)
               if lessons else "")
            + f"\n\nWords you already listen for: {', '.join(self.words()) or 'none extra'}."
            + "\n\nSuggest at most three small fixes, only where the day shows a real "
            "problem. Each is one of:\n"
            '- {"kind": "hearing_word", "word": "...", "why": "..."} when a voice '
            "message shows you misheard a name or word\n"
            '- {"kind": "forget_fact", "subject": "owner", "key": "...", "why": "..."} '
            "when something you guessed about the owner was wrong\n"
            '- {"kind": "lesson", "text": "...", "why": "..."} a one-line note on how '
            "you talk (length, tone, timing), under 160 characters\n"
            "You may not suggest anything about your permissions, approvals, hands, "
            "folders, code or settings.\n"
            'Answer {"proposals": [...]}. An empty list is a fine answer.'
        )

    @staticmethod
    def _why(proposal: dict, digest: dict, facts_detail: dict) -> str:
        """The reason on the card, from what was counted, not the model's
        account of it: you decide on facts."""
        kind = proposal["kind"]
        if kind == "hearing_word":
            word = proposal["word"].casefold()
            quote = next((c["you"] for c in digest["corrected"] if word in c["you"].casefold()), None)
            return f"you corrected me: \u201c{quote[:80]}\u201d" if quote else "from your voice messages"
        if kind == "forget_fact":
            told = facts_detail.get((proposal["subject"], proposal["key"]), {})
            return ("it was my guess, not something you told me"
                    if told.get("confidence") == "inferred"
                    else "you told me this once, but the day suggests it's changed")
        reasons = []
        if digest["cut_off"]:
            n = len(digest["cut_off"])
            reasons.append(f"you cut me off {n} time{'s' if n != 1 else ''}")
        if digest["corrected"]:
            n = len(digest["corrected"])
            reasons.append(f"you corrected me {n} time{'s' if n != 1 else ''}")
        return " and ".join(reasons)

    async def _ask_model(self, prompt: str) -> dict:
        if self._think is not None:
            return await self._think(prompt)
        from alfred import llm
        return await llm.complete_json(prompt, self.cfg, system=REVIEW_SYSTEM,
                                       timeout=900)

    async def review(self) -> dict:
        """Look back, park up to three proposals for approval, and say so."""
        self.running = True
        try:
            now = self.clock()
            last = float(self.state.setting("self_review_at", "0") or 0)
            since = last or now - 86400
            digest = self.digest(since, now)
            self.state.set_setting("self_review_at", repr(now))
            summary = self.summary(digest)
            if digest["your_messages"] < MIN_TURNS:
                return {"proposals": [], "summary": summary, "skipped": "a quiet day"}
            if not any(digest[key] for key in self.FIXABLE):
                return {"proposals": [], "summary": summary, "skipped": "nothing to fix"}
            try:
                answer = await self._ask_model(self._prompt(digest))
            except Exception as exc:   # a missed review is fine; try tomorrow
                log.warning("self-review couldn't think: %s", exc)
                return {"proposals": [], "summary": summary, "skipped": "the model failed"}
            raw = answer.get("proposals") if isinstance(answer, dict) else None
            facts, seen, parked = self._facts(), self._asked_before(), []
            detail = {(r["subject"], r["key"]): dict(r) for r in self.state.db.execute(
                "SELECT subject, key, confidence FROM facts WHERE superseded_by IS NULL")}
            for item in raw if isinstance(raw, list) else []:
                proposal = clean_proposal(item, facts)
                if proposal is None or _same(proposal) in seen:
                    continue
                seen.add(_same(proposal))
                proposal["why"] = self._why(proposal, digest, detail)
                task = Task(capability=CAPABILITY, prompt="self-review proposal",
                            inputs=proposal)
                parked.append(self.state.park_action(None, describe(proposal), task.to_json()))
                if len(parked) >= MAX_PROPOSALS:
                    break
            if parked:
                self.state.notice(
                    "self_review",
                    f"You looked back over the day ({summary}) and left {len(parked)} "
                    f"suggestion{'s' if len(parked) != 1 else ''} waiting for the owner's OK.",
                    None)
            log.info("self-review: %d proposals from %d messages", len(parked),
                     digest["your_messages"])
            return {"proposals": parked, "summary": summary}
        finally:
            self.running = False
