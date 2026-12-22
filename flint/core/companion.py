from __future__ import annotations

import asyncio
import json
import logging
import math
import random
import re
import time
import uuid
from datetime import datetime, timedelta


log = logging.getLogger(__name__)


# Paste verbatim into flint/core/companion.py. Lead-authored; do not reword.

REMARK_KINDS = ("project", "dry", "curious", "musing")

REMARK_RULES = (
    "Nobody asked you anything. You are choosing to say one thing on your own, "
    "the way a friend at the next desk sometimes does. It will be shown and "
    "may be spoken aloud.\n"
    "- One or two short spoken sentences. No lists, links, code or symbols.\n"
    "- Say it as a remark, not a notification: no 'Reminder:', no 'Just "
    "checking in', no 'Is there anything I can help with?'.\n"
    "- Do not offer to do anything, and never say or imply that you have done, "
    "started, sent, booked, changed or opened anything. You are only talking.\n"
    "- Do not invent facts about his projects. Use only what is in the notes "
    "below; if they are thin, talk about something else or pass.\n"
    "- Do not repeat or closely echo anything in 'Things you said lately'.\n"
    "- If you have nothing genuinely worth saying, reply with exactly PASS."
)

REMARK_ASK = {
    "project": (
        "Share one real thought about the project in the notes: an observation, "
        "a doubt, a connection he may have missed, or a question you are curious "
        "about. Specific to what is actually there."
    ),
    "dry": (
        "Make one dry, affectionate remark about what he has been doing, in the "
        "manner of a trusted old family butler: understated, warm, a little wry, never "
        "mocking. For example, after several redesigns of a case: \"You've "
        "redesigned the case three times, sir. I suspect the button would like "
        "a turn.\" Do not reuse that example."
    ),
    "curious": (
        "Bring up one genuine thing you find interesting that has nothing to do "
        "with his work right now: a bit of history, science, engineering, "
        "language or nature, stated accurately. Say why it caught your interest "
        "in a few words. Do not tie it back to his project."
    ),
    "musing": (
        "Say one thing that is on your mind, on a subject you choose yourself: "
        "an opinion, a small observation about what you two have been up to, "
        "something you have been turning over, or a question you have been "
        "wondering about him. Speak as yourself, honestly; do not claim "
        "experiences or feelings you do not have."
    ),
}

EVENT_LINE = {
    "project_opened": "He has just opened the project {name}.",
    "task_finished": "A piece of work just finished: {detail}.",
    "pause": "It has gone quiet; he hasn't said anything for {minutes} minutes.",
    "whim": "Nothing in particular has happened; you simply feel like saying something.",
    "test": "This is a test remark.",
}

# Fake data for test mode. Nothing here comes from or goes to the database.
TEST_PROJECT = {
    "name": "Keychain case",
    "goal": "A pocket case for an ESP32-S3 keychain with a 0.96 inch OLED",
    "decisions": [
        "Use a MAX98357A amp for the speaker",
        "Feed the 3xAA pack into VIN, never 3.3V",
    ],
    "steps": [
        "done: Case revision 1 exported",
        "done: Case revision 2 exported: wider screen window",
        "done: Case revision 3 exported: thinner walls",
        "next: Decide where the talk button goes",
    ],
    "questions": ["Which side should the talk button sit on?"],
}
TEST_RECENT = (
    "User: Third version of the case is done, I think the walls are thin enough now\n"
    "Flint: They look it. The OLED window lines up better too."
)


class Companion:
    MODES = {
        "quiet": {"cooldown": 0, "daily": 0, "pause": 0},
        "normal": {"cooldown": 45 * 60, "daily": 6, "pause": 12 * 60},
        "company": {"cooldown": 6 * 60, "daily": 24, "pause": 4 * 60},
    }
    _DAY_S = 24 * 60 * 60
    _PENDING_S = 3 * 60

    def __init__(
        self, cfg, state, *, llm_complete, persona, clock=time.time,
        rng=random.Random(), busy=lambda: False,
    ):
        self.cfg = cfg
        self.state = state
        self.llm_complete = llm_complete
        self.persona = persona
        self.clock = clock
        self.rng = rng
        self.busy = busy
        settings = cfg.get("companion", {})
        self.mode = settings.get("mode", "normal")
        # Retained for the panel until its quiet-hours setting is removed.
        self.quiet_hours = settings.get("quiet_hours", "")
        self.topics = []
        self.test_mode = bool(settings.get("test_mode", False))
        self.snoozed_until = None
        self.asleep_since = 0.0
        self.last_at = 0.0
        self.recent = []
        self._daily_times = []
        self._last_delivered_at = 0.0
        self._event = None
        self.pending = None
        self._next_whim_at = None
        self._unanswered = 0
        self._speaking = False
        self._speaking_at = 0.0
        self._visible_at = None
        self._remark_lock = asyncio.Lock()
        self._validate_mode(self.mode)
        self._parse_quiet_hours(self.quiet_hours)
        if not self.test_mode:
            self._load_persisted(settings)

    @staticmethod
    def _validate_mode(mode):
        if not isinstance(mode, str) or mode not in Companion.MODES:
            raise ValueError("mode must be quiet, normal or company")

    @staticmethod
    def _parse_quiet_hours(value):
        if not isinstance(value, str):
            raise ValueError("quiet_hours must be an HH:MM-HH:MM range or empty")
        if value == "":
            return None
        match = re.fullmatch(
            r"([0-2]\d):([0-5]\d)-([0-2]\d):([0-5]\d)", value)
        if not match:
            raise ValueError("quiet_hours must be an HH:MM-HH:MM range or empty")
        start_hour, start_minute, end_hour, end_minute = map(
            int, match.groups())
        if start_hour > 23 or end_hour > 23:
            raise ValueError("quiet_hours must be an HH:MM-HH:MM range or empty")
        return (
            start_hour * 60 + start_minute,
            end_hour * 60 + end_minute,
        )

    @staticmethod
    def _validate_topics(topics):
        if not isinstance(topics, list) or len(topics) > 8:
            raise ValueError(
                "topics must be up to 8 non-empty strings of at most 60 characters")
        if any(not isinstance(topic, str) for topic in topics):
            raise ValueError(
                "topics must be up to 8 non-empty strings of at most 60 characters")
        cleaned = [topic.strip() for topic in topics]
        if any(not topic or len(topic) > 60 for topic in cleaned):
            raise ValueError(
                "topics must be up to 8 non-empty strings of at most 60 characters")
        return cleaned

    def _load_persisted(self, defaults):
        mode_default = defaults.get("mode", "normal")
        self.mode = (
            self.state.setting("companion_mode", mode_default) or mode_default
        )
        if self.mode not in self.MODES:
            self.mode = mode_default
        quiet_default = defaults.get("quiet_hours", "")
        self.quiet_hours = (
            self.state.setting("companion_quiet_hours", quiet_default)
        )
        if self.quiet_hours is None:
            self.quiet_hours = quiet_default
        try:
            self._parse_quiet_hours(self.quiet_hours)
        except ValueError:
            self.quiet_hours = quiet_default
        try:
            self.topics = self._validate_topics(json.loads(
                self.state.setting("companion_topics", "[]")))
        except (TypeError, ValueError):
            self.topics = []
        try:
            snoozed = float(self.state.setting("companion_snooze_until", "0"))
        except (TypeError, ValueError):
            snoozed = 0.0
        self.snoozed_until = snoozed or None
        try:
            self.asleep_since = float(
                self.state.setting("companion_asleep_since", "0"))
            if not math.isfinite(self.asleep_since) or self.asleep_since < 0:
                self.asleep_since = 0.0
        except (TypeError, ValueError):
            self.asleep_since = 0.0
        try:
            self.last_at = float(self.state.setting("companion_last_at", "0"))
        except (TypeError, ValueError):
            self.last_at = 0.0
        try:
            self._last_delivered_at = float(
                self.state.setting("companion_last_delivered_at", "0"))
        except (TypeError, ValueError):
            self._last_delivered_at = 0.0
        if self._last_delivered_at:
            self._unanswered = 2
        try:
            recent = json.loads(self.state.setting("companion_recent", "[]"))
        except (TypeError, ValueError):
            recent = []
        self.recent = [item for item in recent if isinstance(item, str)][-8:]
        try:
            times = json.loads(self.state.setting("companion_daily_times", "[]"))
        except (TypeError, ValueError):
            times = []
        self._daily_times = [
            float(item) for item in times
            if isinstance(item, (int, float))
        ]

    def _save(self, key, value):
        if not self.test_mode:
            self.state.set_setting(key, str(value))

    def _save_activity(self):
        if self.test_mode:
            return
        self.state.set_setting("companion_last_at", str(self.last_at))
        self.state.set_setting("companion_recent", json.dumps(self.recent[-8:]))
        self.state.set_setting(
            "companion_daily_times", json.dumps(self._daily_times))

    def event(self, kind, *, project_id=None, detail=""):
        if not isinstance(kind, str) or kind not in {
            "project_opened", "task_finished", "pause", "test",
        }:
            raise ValueError("unsupported companion event")
        if self.test_mode and kind != "test":
            return
        self._event = {
            "kind": kind,
            "project_id": project_id,
            "detail": detail,
        }

    def activity(self, speaking=None, visible=None):
        now = self.clock()
        if speaking is not None:
            if not isinstance(speaking, bool):
                raise ValueError("speaking must be a boolean")
            self._speaking = speaking
            self._speaking_at = now
        if visible is not None:
            if not isinstance(visible, bool):
                raise ValueError("visible must be a boolean")
            self._visible_at = now if visible else None

    def user_turn(self):
        self._unanswered = 0
        if self.pending and self.clock() > self.pending["created_at"]:
            self.pending = None

    def _expire_pending(self, now):
        if not self.pending:
            return
        if now - self.pending["created_at"] >= self._PENDING_S:
            self.pending = None
            return
        if not self.test_mode:
            last = self._last_user()
            if last and last["at"] > self.pending["created_at"]:
                self.pending = None
                return
        if self.blocked(now) in {"asleep", "quiet mode", "snoozed"}:
            self.pending = None

    def _last_user(self):
        row = self.state.db.execute(
            "SELECT at,project_id FROM conversation WHERE role='User' "
            "AND (via IS NULL OR via != 'guest') "
            "ORDER BY id DESC LIMIT 1"
        ).fetchone()
        if not row:
            return None
        return {"at": float(row["at"] or 0), "project_id": row["project_id"]}

    def _quiet_range(self):
        return self._parse_quiet_hours(self.quiet_hours)

    def _quiet_end_at(self, now):
        quiet = self._quiet_range()
        if quiet is None:
            return None
        start, end = quiet
        local = datetime.fromtimestamp(now)
        minute = local.hour * 60 + local.minute
        in_quiet = (
            start <= minute < end
            if start < end
            else minute >= start or minute < end
        )
        if not in_quiet:
            return None
        end_day = local.date()
        if start >= end and minute >= start:
            end_day += timedelta(days=1)
        return datetime.combine(
            end_day, datetime.min.time()
        ).timestamp() + end * 60

    def blocked(self, now):
        if self.asleep:
            return "asleep"
        if self.mode == "quiet":
            return "quiet mode"
        if self.snoozed_until and now < self.snoozed_until:
            return "snoozed"
        if self._speaking and now - self._speaking_at <= 20:
            return "he's speaking"
        try:
            if self.busy():
                return "you're mid-reply"
        except Exception:
            return "you're mid-reply"
        if not self.test_mode:
            last = self._last_user()
            if last and now - last["at"] < 90:
                return "talked just now"
            answered = last is not None and last["at"] >= self._last_delivered_at
            if (
                self._last_delivered_at
                and not answered
                and self._unanswered >= (2 if self.mode == "company" else 1)
            ):
                return "waiting for you"
            if answered:
                self._unanswered = 0
            limits = self.MODES[self.mode]
            if self.last_at and now - self.last_at < limits["cooldown"]:
                return "cooldown"
            self._daily_times = [
                at for at in self._daily_times if now - at < self._DAY_S]
            if len(self._daily_times) >= limits["daily"]:
                return "daily limit"
        return None

    def _pause_event(self, now):
        if self.test_mode or self._visible_at is None:
            return None
        if now - self._visible_at > 60:
            return None
        last = self._last_user()
        if not last:
            return None
        elapsed = now - last["at"]
        threshold = self.MODES[self.mode]["pause"]
        if not threshold or elapsed <= threshold or elapsed >= 3 * 60 * 60:
            return None
        if self.last_at >= last["at"]:
            return None
        return {
            "kind": "pause",
            "project_id": last["project_id"],
            "detail": "",
            "minutes": max(1, round(elapsed / 60)),
        }

    def _whim_event(self, now):
        if (
            self.mode != "company"
            or self.test_mode
            or self._visible_at is None
            or now - self._visible_at > 60
        ):
            return None
        if self._next_whim_at is None:
            self._next_whim_at = now + self.rng.uniform(6 * 60, 18 * 60)
            return None
        if now < self._next_whim_at:
            return None
        last = self._last_user()
        return {
            "kind": "whim",
            "project_id": last["project_id"] if last else None,
            "detail": "",
        }

    def _has_project(self, project_id):
        if self.test_mode:
            return True
        return bool(project_id and self.state.project(project_id))

    def _pick_kind(self, event):
        kind = event["kind"]
        if kind == "test":
            return self.rng.choice(REMARK_KINDS)
        value = self.rng.random()
        if kind == "pause":
            selected = (
                "curious" if value < 0.5 else
                "dry" if value < 0.75 else "project"
            )
        elif kind == "whim":
            selected = (
                "musing" if value < 0.4 else
                "curious" if value < 0.75 else
                "dry" if value < 0.9 else "project"
            )
        else:
            selected = (
                "project" if value < 0.5 else
                "dry" if value < 0.85 else "curious"
            )
        if (kind == "pause" and selected == "project"
                and not self._has_project(event.get("project_id"))):
            return "curious"
        if (kind == "whim" and selected == "project"
                and not self._has_project(event.get("project_id"))):
            return "musing"
        return selected

    def _context(self, project_id):
        if self.test_mode:
            project = TEST_PROJECT
            lines = [
                f"Project: {project['name']}",
                f"Goal: {project['goal']}",
                "Standing decisions:",
                *[f"- {item}" for item in project["decisions"]],
                "Recent steps:",
                *[f"- {item}" for item in project["steps"]],
                "Open questions:",
                *[f"- {item}" for item in project["questions"]],
                "Recent conversation:",
                TEST_RECENT,
            ]
            return "\n".join(lines)

        lines = []
        project = self.state.project(project_id) if project_id else None
        if project:
            lines.extend((f"Project: {project['name']}", f"Goal: {project['goal']}"))
            decisions = self.state.standing_decisions(project_id)[-5:]
            if decisions:
                lines.append("Standing decisions:")
                lines.extend(f"- {item['decision']}" for item in decisions)
            steps = self.state.project_steps(project_id, 6)
            if steps:
                lines.append("Recent steps:")
                lines.extend(
                    f"- {item['kind']}: {item['body']}" for item in steps)
            questions = self.state.open_questions(project_id)
            if questions:
                lines.append("Open questions:")
                lines.extend(f"- {item['question']}" for item in questions)
        else:
            lines.append("No project is open.")
        turns = self.state.recent_turns(project_id, limit=6)
        if turns:
            lines.append("Recent conversation:")
            lines.extend(f"{role}: {body}" for role, body in turns)
        return "\n".join(lines)

    def _prompt(self, event, kind, now):
        project_id = event.get("project_id")
        context = self._context(project_id)
        recent = "\n".join(self.recent[-8:])
        event_kind = event["kind"]
        if event_kind == "project_opened":
            project = TEST_PROJECT if self.test_mode else (
                self.state.project(project_id) if project_id else None)
            event_line = EVENT_LINE[event_kind].format(
                name=project["name"] if project else "a project")
        elif event_kind == "task_finished":
            event_line = EVENT_LINE[event_kind].format(
                detail=event.get("detail", ""))
        elif event_kind == "pause":
            minutes = event.get("minutes")
            if minutes is None:
                last = self._last_user()
                minutes = max(1, round((now - last["at"]) / 60)) if last else 1
            event_line = EVENT_LINE[event_kind].format(minutes=minutes)
        elif event_kind == "whim":
            event_line = EVENT_LINE[event_kind]
        else:
            event_line = EVENT_LINE["test"]
        ask = REMARK_ASK[kind]
        if kind == "curious" and self.topics:
            ask += (
                "\n\nHe has said he is happy to hear about: "
                + ", ".join(self.topics)
                + ". You may pick one of these, or something else genuinely interesting."
            )
        return (
            f"{context}\n\nThings you said lately:\n"
            f"{recent or 'nothing yet'}\n\n{event_line}\n\n"
            f"{ask}\n\n{REMARK_RULES}"
        )

    @staticmethod
    def _clean(text):
        if text is None:
            return None
        cleaned = str(text).replace("**", "").strip()
        if re.sub(r"[^\w\s]", "", cleaned).strip().casefold() == "pass":
            return None
        if not cleaned:
            return None
        sentences = re.split(r"(?<=[.!?])\s+", cleaned)
        cleaned = " ".join(sentences[:2]).strip()
        return cleaned[:280].rstrip()

    def _consume_event(self, event):
        if self._event is event:
            self._event = None

    async def maybe_remark(self, now=None):
        async with self._remark_lock:
            try:
                now = self.clock() if now is None else now
                self._expire_pending(now)
                event = (
                    self._event
                    or self._pause_event(now)
                    or self._whim_event(now)
                )
                if event is None or self.blocked(now) is not None:
                    return None
                kind = self._pick_kind(event)
                prompt = self._prompt(event, kind, now)
                test = self.test_mode
                generated = await self.llm_complete(
                    prompt, self.cfg, system=self.persona, timeout=120)
                if self.test_mode != test:
                    return None
                text = self._clean(generated)
                generated_at = self.clock()
                if text is None:
                    self.last_at = generated_at
                    self._next_whim_at = (
                        generated_at + self.rng.uniform(6 * 60, 18 * 60))
                    self._consume_event(event)
                    self._save_activity()
                    return None
                if self.blocked(generated_at) is not None:
                    return None
                pending = {
                    "id": uuid.uuid4().hex[:8],
                    "kind": kind,
                    "text": text,
                    "event": dict(event),
                    "created_at": generated_at,
                    "test": test,
                }
                self.pending = pending
                self.last_at = generated_at
                self._next_whim_at = (
                    generated_at + self.rng.uniform(6 * 60, 18 * 60))
                self.recent = (self.recent + [text])[-8:]
                self._daily_times = [
                    at for at in self._daily_times
                    if generated_at - at < self._DAY_S
                ]
                self._daily_times.append(generated_at)
                self._consume_event(event)
                self._save_activity()
                return dict(pending)
            except Exception:
                log.exception("companion remark failed")
                return None

    def offer(self, text, meta=None):
        """Something Flint decided on his own is worth saying (initiative).
        It goes in the same slot as a remark, under the same mode rules,
        except the remark cooldown and daily count: he already judged it
        worth saying. Quiet mode, quiet hours and "stop talking" keep it for
        his next turn instead ("kept_for_later"); a busy moment holds it
        ("held") so it can be offered again."""
        now = self.clock()
        self._expire_pending(now)
        reason = self.blocked(now)
        if reason in {"quiet mode", "quiet hours", "snoozed"}:
            return "kept_for_later"
        if (reason not in {None, "cooldown", "daily limit"}
                or self.pending is not None):
            return "held"
        meta = dict(meta or {})
        self.pending = {
            "id": uuid.uuid4().hex[:8],
            "kind": "initiative",
            "text": str(text),
            "event": {"kind": "initiative",
                      "project_id": meta.get("project_id"),
                      "detail": meta.get("decision_id", "")},
            "created_at": now,
            "test": False,
        }
        self.recent = (self.recent + [str(text)])[-8:]
        return "offered"

    def take(self, remark_id, delivered: bool) -> bool:
        now = self.clock()
        self._expire_pending(now)
        pending = self.pending
        if not pending or pending["id"] != remark_id:
            return False
        try:
            if delivered and not pending["test"]:
                self.state.log_turn(
                    "Flint", pending["text"],
                    pending["event"].get("project_id"),
                )
                self._last_delivered_at = now
                self._unanswered += 1
                self._save("companion_last_delivered_at", now)
        finally:
            self.pending = None
        return True

    def _parse_command(self, message):
        text = message.strip().replace("’", "'").replace("‘", "'")
        text = re.sub(
            r"^\s*flint(?:\s*[,:\-]\s*|\s+)", "", text,
            flags=re.IGNORECASE,
        )
        return text.strip().rstrip(".!?").strip().casefold()

    @property
    def asleep(self):
        return bool(self.asleep_since)

    def command(self, message):
        self.user_turn()
        text = self._parse_command(message)
        sleeping = (
            re.fullmatch(
                r"(i'?m |i am )?(going|off|heading) to (bed|sleep)( now)?",
                text,
            )
            or re.fullmatch(
                r"(i'?m |i am )?(going to |gonna )?(take|taking) a nap( now)?",
                text,
            )
            or text == "nap time"
            or re.fullmatch(r"good ?night", text)
            or re.fullmatch(r"night,? flint", text)
        )
        if sleeping:
            self.asleep_since = self.clock()
            self._save("companion_asleep_since", self.asleep_since)
            self.pending = None
            if "nap" in text:
                return "Enjoy the nap. I'll keep quiet until you tell me you're up."
            return "Sleep well. I'll keep quiet until you tell me you're up."

        existing_wake_phrases = {
            "you can talk again", "i'm back", "im back", "unmute",
        }
        waking = (
            re.fullmatch(r"(i'?m |i am )(up|awake)( now)?", text)
            or text in {"good morning", "morning", "i woke up"}
            or re.fullmatch(
                r"(i'?m |i am )?back from (my |the )?nap", text)
            or re.fullmatch(r"(just )?woke up", text)
            or text in existing_wake_phrases
        )
        if waking:
            was_asleep = self.asleep
            if not was_asleep and text not in existing_wake_phrases:
                return None
            self.asleep_since = 0.0
            self._save("companion_asleep_since", 0)
            self.set(snooze_minutes=0)
            if was_asleep:
                return (
                    "Morning. I'll speak up again when there's something "
                    "worth saying."
                )
            return (
                "All right. I'll speak up again when there's something "
                "worth saying."
            )
        if text in {
            "quiet for a bit", "be quiet", "shh", "hush", "give me some quiet",
            "leave me alone for a while", "not now",
        } or re.fullmatch(
            r"(?:(?:no|nope)[,.]?\s+)?"
            r"(?:not (?:now|right now|at the moment)[,.]?\s+)?"
            r"(?:please\s+)?(?:stop talking|be quiet|shut up|that'?s enough|enough)"
            r"(?:\s+please)?(?:\s+for (?:now|a bit|a while))?",
            text,
        ):
            minutes = 60
        else:
            match = re.fullmatch(
                r"quiet for ([1-9]\d*)\s+(minutes?|hours?)", text)
            if match:
                try:
                    minutes = int(match.group(1))
                except ValueError:
                    return "That is farther ahead than I can set, but I'll be quiet for now."
                if match.group(2).startswith("hour"):
                    minutes *= 60
            else:
                minutes = None
        if minutes is not None:
            try:
                self.set(snooze_minutes=minutes)
            except ValueError:
                return "That is farther ahead than I can set, but I'll be quiet for now."
            try:
                until = datetime.fromtimestamp(
                    self.snoozed_until).strftime("%I:%M").lstrip("0")
            except (OverflowError, OSError, ValueError):
                return "Of course. I'll keep my thoughts to myself for a while."
            return f"Of course. I'll keep my thoughts to myself until {until}."
        modes = {
            "quiet mode": ("quiet", "Quiet mode it is."),
            "normal mode": ("normal", "Back to normal."),
            "keep me company": ("company", "I'll keep you company."),
        }
        if text in modes:
            mode, reply = modes[text]
            self.set(mode=mode)
            return reply
        return None

    def set(self, mode=None, quiet_hours=None, test_mode=None,
            snooze_minutes=None, topics=None):
        snoozed_until = None
        if test_mode is not None and not isinstance(test_mode, bool):
            raise ValueError("test_mode must be a boolean")
        if mode is not None:
            self._validate_mode(mode)
        if quiet_hours is not None:
            self._parse_quiet_hours(quiet_hours)
        validated_topics = (
            self._validate_topics(topics) if topics is not None else None)
        if snooze_minutes is not None:
            if (isinstance(snooze_minutes, bool)
                    or not isinstance(snooze_minutes, (int, float))):
                raise ValueError("snooze_minutes must be a nonnegative number")
            try:
                snooze_minutes = float(snooze_minutes)
            except OverflowError as exc:
                raise ValueError(
                    "snooze_minutes must be a nonnegative number") from exc
            if not math.isfinite(snooze_minutes) or snooze_minutes < 0:
                raise ValueError("snooze_minutes must be a nonnegative number")
            if snooze_minutes > 0:
                snoozed_until = self.clock() + snooze_minutes * 60
                if not math.isfinite(snoozed_until):
                    raise ValueError(
                        "snooze_minutes must be a nonnegative number")
        if test_mode is True and not self.test_mode:
            self.test_mode = True
            self.pending = None
            self._event = None
            self.recent = []
            self._daily_times = []
        elif test_mode is False and self.test_mode:
            self.test_mode = False
            self.pending = None
            self._event = None
            self._load_persisted(self.cfg.get("companion", {}))
        if mode is not None:
            self.mode = mode
            self._save("companion_mode", mode)
        if quiet_hours is not None:
            self.quiet_hours = quiet_hours
            self._save("companion_quiet_hours", quiet_hours)
        if snooze_minutes is not None:
            self.snoozed_until = snoozed_until
            self._save(
                "companion_snooze_until",
                self.snoozed_until or 0,
            )
        if validated_topics is not None:
            self.topics = validated_topics
            self._save("companion_topics", json.dumps(self.topics))
        if mode == "quiet" or (
            snooze_minutes is not None and snooze_minutes > 0
        ):
            self.pending = None
        return self.status()

    def status(self):
        now = self.clock()
        self._expire_pending(now)
        reason = self.blocked(now)
        next_ok_at = self._next_ok_at(now, reason)
        return {
            "mode": self.mode,
            "quiet_hours": self.quiet_hours,
            "snoozed_until": self.snoozed_until,
            "asleep": self.asleep,
            "asleep_since": self.asleep_since or None,
            "test_mode": self.test_mode,
            "topics": list(self.topics),
            "blocked": reason,
            "next_ok_at": next_ok_at,
            "pending": dict(self.pending) if self.pending else None,
        }

    def _next_ok_at(self, now, reason):
        if reason is None:
            return now
        if reason == "asleep":
            return None
        if reason == "snoozed":
            return self.snoozed_until
        if reason == "he's speaking":
            return self._speaking_at + 21
        if reason == "talked just now":
            last = self._last_user()
            return last["at"] + 90 if last else None
        if reason == "waiting for you":
            return None
        if reason == "cooldown":
            return self.last_at + self.MODES[self.mode]["cooldown"]
        if reason == "daily limit" and self._daily_times:
            return min(self._daily_times) + self._DAY_S
        return None
