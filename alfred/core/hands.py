"""The owner's machine-scoped grants for Alfred's hands.

By default every `ui.act` (a click, a keystroke, opening or closing a
window) is parked on the panel and waits for Approve, exactly like a change
to the OS. The owner can grant hands on one machine, for a timed stretch or
with no time limit. Actions run without a card only on that machine, and
each one is written down as it happens.

STOP is the kill switch. It clears every grant at once, and anything still
queued in the current turn is refused rather than parked. Nothing here
survives a restart: a fresh process has no grant.

Eyes are elsewhere (sight.py). Looking never grants driving, and driving
never opens the eyes.
"""

from __future__ import annotations

import re
import time
from collections import deque
from collections.abc import Callable

MAX_MINUTES = 60
DEFAULT_MINUTES = 5

_STOP = re.compile(
    r"^\s*(alfred[,:]?\s*)?(stop( driving| now| it| that)?|halt|hands off|let go|that's enough)"
    r"[.!\s]*$", re.IGNORECASE)
_DRIVE = re.compile(
    r"\b(you can drive|go ahead and drive|take the wheel|take over|hands on|drive)"
    r"\b(?P<subject>.*?)\b(?P<minutes>\d{1,3})\s*"
    r"(?:m|min|mins|minute|minutes)\b(?P<after>[^\n]*)", re.IGNORECASE)
_REVOKE_MACHINE = re.compile(
    r"^(?:take away hands from|take your hands off|hands off|"
    r"stop driving(?: on)?)\s+(.+)$", re.IGNORECASE)
_TAKE_AWAY_ALL = re.compile(
    r"^(?:take away hands|take your hands off)[.!]*$", re.IGNORECASE)


class Hands:
    def __init__(self, local: str) -> None:
        self.local = local
        self.grants: dict[str, dict] = {}
        self.stopped_at = 0.0       # last STOP, for refusing the rest of a turn
        self.recent: deque[dict] = deque(maxlen=12)   # what the hands did, newest last
        self.last_command: tuple[str, str | None] | None = None

    # ---- the grant -------------------------------------------------------

    def _prune_expired(self) -> None:
        now = time.time()
        for key, grant in list(self.grants.items()):
            until = grant["until"]
            if until is not None and now >= until:
                del self.grants[key]

    @property
    def driving(self) -> bool:
        self._prune_expired()
        return bool(self.grants)

    @property
    def remaining_s(self) -> int:
        return self._remaining(self.local)

    def _remaining(self, machine: str) -> int:
        self._prune_expired()
        grant = self.grants.get(machine.casefold())
        if grant is None or grant["until"] is None:
            return 0
        return max(0, int(round(grant["until"] - time.time())))

    def grant(self, minutes: float | None, machine: str | None = None) -> dict:
        target = (machine or self.local).strip()
        granted_at = time.time()
        until = None
        if minutes is not None:
            minutes = min(max(float(minutes), 0.5), MAX_MINUTES)
            until = granted_at + minutes * 60
        self.grants[target.casefold()] = {
            "machine": target,
            "until": until,
            "granted_at": granted_at,
        }
        return self.status()

    def stop(self) -> dict:
        """The kill switch. Idempotent; pressing it twice is fine."""
        self.stopped_at = time.time()
        self.grants.clear()
        return self.status()

    def revoke(self, machine: str) -> dict:
        self._prune_expired()
        self.grants.pop(machine.casefold(), None)
        return self.status()

    def driving_on(self, machine: str) -> bool:
        self._prune_expired()
        return machine.casefold() in self.grants

    def stopped_since(self, t: float) -> bool:
        """Was STOP pressed at or after `t`? The conversation loop asks with
        the time the current request arrived.

        A tie counts as stopped: time.time() can return the same value for
        two calls close together (on Windows its tick is ~15 ms), and the
        kill switch must fail safe rather than let a queued action through.
        A STOP that was never pressed (stopped_at == 0) is never "since"."""
        return self.stopped_at > 0 and self.stopped_at >= t

    # ---- what happened ---------------------------------------------------

    def record(
        self, description: str, outcome: str, ok: bool, machine: str | None = None
    ) -> None:
        self.recent.append({"at": time.time(), "what": description,
                            "outcome": outcome[:200], "ok": ok,
                            "machine": machine or self.local})

    # ---- spoken commands ----------------------------------------------------

    def _resolve_target(
        self, name: str, resolve: Callable[[str], str | None] | None
    ) -> tuple[str | None, str]:
        name = re.sub(r"^(?:(?:the|on|from)\s+)+", "", name.strip(),
                      flags=re.IGNORECASE)
        name = " ".join(name.split())
        candidates = [name]
        shortened = re.sub(r"\s+(?:computer|laptop|pc)$", "", name,
                           flags=re.IGNORECASE).strip()
        if shortened != name:
            candidates.append(shortened)
        for candidate in candidates:
            if not candidate:
                continue
            if resolve is not None:
                machine = resolve(candidate)
            elif candidate.casefold() in {
                    self.local.casefold(), "this computer", "my computer", "brain"}:
                machine = self.local
            else:
                machine = None
            if machine:
                return machine, name
        return None, name

    def _unknown_machine(
        self, name: str, resolve: Callable[[str], str | None] | None
    ) -> str:
        known = getattr(resolve, "known_names", ()) if resolve else ()
        names = ", ".join(known) if known else self.local
        return f"I don't know a machine called {name}. Known machines: {names}."

    def _grant_reply(self, machine: str, minutes: float | None) -> str:
        if minutes is None:
            return (
                f"You've given me hands on {machine} with no time limit. Every click "
                "and keystroke is logged on my page; say \"take away hands\" or press "
                "STOP to end it. Restarting me also ends it."
            )
        duration = self._remaining(machine) // 60
        if machine.casefold() == self.local.casefold():
            return (f"Driving for {duration} minutes on {machine}. Every click and keystroke is "
                    "logged on the panel; say \"stop\" or press STOP to end it early.")
        return (f"Driving on {machine} for {duration} minutes. Every click and "
                "keystroke is logged on my page; say \"hands off the "
                f"{machine}\" or press STOP to end it early.")

    def command(
        self, message: str, resolve: Callable[[str], str | None] | None = None
    ) -> str | None:
        """Apply a spoken grant or revocation before a model sees the message."""
        self.last_command = None
        plain = message.strip().rstrip(" \t\r\n.,!?").strip()
        plain = re.sub(r"^alfred[,:]?\s*", "", plain, flags=re.IGNORECASE)

        if _STOP.match(message) or _TAKE_AWAY_ALL.fullmatch(plain):
            was = self.driving
            self.stop()
            self.last_command = ("stop", None)
            return ("Stopped. Hands off; every action needs your approval again."
                    if was else "Hands are off; nothing was running.")

        revoke = _REVOKE_MACHINE.fullmatch(plain)
        if revoke:
            machine, name = self._resolve_target(revoke.group(1), resolve)
            if machine is None:
                return self._unknown_machine(name, resolve)
            self.revoke(machine)
            self.last_command = ("revoke", machine)
            return f"Hands off {machine}. Every action there needs your approval again."

        m = _DRIVE.search(message)
        if m:
            subject = re.sub(r"^\s*for\b", "", m.group("subject"),
                             flags=re.IGNORECASE).strip()
            subject = re.sub(r"\bfor\s*$", "", subject,
                             flags=re.IGNORECASE).strip()
            if not subject:
                trailing = re.fullmatch(
                    r"\s*(?:on|for)\s+(.+?)\s*[.!?]*",
                    m.group("after"), flags=re.IGNORECASE)
                if trailing:
                    subject = trailing.group(1).strip()
            machine = self.local
            if subject:
                machine, name = self._resolve_target(subject, resolve)
                if machine is None:
                    return self._unknown_machine(name, resolve)
            minutes = int(m.group("minutes"))
            self.grant(minutes, machine)
            self.last_command = ("grant", machine)
            return self._grant_reply(machine, minutes)

        if plain.casefold() == "you can drive":
            self.grant(None)
            self.last_command = ("grant", self.local)
            return self._grant_reply(self.local, None)

        unlimited = re.fullmatch(r"(?:you can drive|take over)\s+(.+)", plain,
                                 flags=re.IGNORECASE)
        if unlimited is None:
            unlimited = re.fullmatch(r"give\s+(.+?)\s+hands", plain,
                                     flags=re.IGNORECASE)
        if unlimited:
            machine, name = self._resolve_target(unlimited.group(1), resolve)
            if machine is None:
                return self._unknown_machine(name, resolve)
            self.grant(None, machine)
            self.last_command = ("grant", machine)
            return self._grant_reply(machine, None)
        return None

    # ---- for the panel and the briefing ----------------------------------

    def status(self) -> dict:
        self._prune_expired()
        now = time.time()
        grants = []
        for grant in sorted(self.grants.values(),
                            key=lambda item: item["machine"].casefold()):
            until = grant["until"]
            grants.append({
                "machine": grant["machine"],
                "unlimited": until is None,
                "remaining_s": (
                    None if until is None else max(0, int(round(until - now)))
                ),
                "granted_at": grant["granted_at"],
            })
        local = self.grants.get(self.local.casefold())
        return {
            "driving": self.driving,
            "remaining_s": self.remaining_s,
            "until": local["until"] if local else None,
            "granted_at": local["granted_at"] if local else None,
            "max_minutes": MAX_MINUTES,
            "default_minutes": DEFAULT_MINUTES,
            "recent": list(self.recent),
            "grants": grants,
            "local_machine": self.local,
        }

    def briefing(self) -> str:
        grants = self.status()["grants"]
        if grants:
            active = []
            for grant in grants:
                if grant["unlimited"]:
                    duration = "no time limit"
                else:
                    seconds = grant["remaining_s"]
                    duration = f"{seconds // 60} min {seconds % 60:02d} s left"
                active.append(f"hands on {grant['machine']}: {duration}")
            return (
                "Hands: " + "; ".join(active) + ". Target ui.windows, screen.grab, "
                "and ui.act to the machine you are working on. Machines without a "
                "grant need owner approval for each ui.act."
            )
        return (
            "Hands: every ui.act is parked for the owner's approval on the panel "
            "before it runs. Target ui.windows, screen.grab, and ui.act to the "
            "machine you are working on; machines without a grant need approval "
            "for each ui.act. The owner can say \"drive for N minutes\" or grant "
            "hands on a named machine."
        )
