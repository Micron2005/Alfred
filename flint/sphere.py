"""Flint's floating sphere: whether it is out, whether it may wander, and
the spoken commands for it. One controller per process; the app window
launcher listens to it and moves the real windows."""
from __future__ import annotations

import random
import re
import threading

_STILL = re.compile(
    r"(?:please\s+)?(?:stay still|stop moving|stay there|stay put|don'?t move|hold still|freeze)(?:\s+please)?")
_WANDER = re.compile(
    r"(?:please\s+)?(?:move around|go wander|wander(?: around)?|you can move(?: now)?|start moving|roam(?: around)?)(?:\s+please)?")
_OUT = re.compile(r"(?:please\s+)?(?:float|go float|be the sphere|float around)(?:\s+please)?")
_BACK = re.compile(
    r"(?:please\s+)?(?:come back|open (?:the|your) window|show (?:the|your) window|stop floating)(?:\s+please)?")


def _clean(text: str) -> str:
    return re.sub(r"[\s.!?,]+$", "", re.sub(r"^\s*(?:flint[,.]?\s+)", "", text.strip().lower()))


class Sphere:
    def __init__(self) -> None:
        self.available = False      # True once the app window has made a sphere
        self.out = False            # the sphere is showing, the big window is hidden
        self.still = False          # he stays where he is
        self._lock = threading.Lock()
        self._listeners: list = []

    def status(self) -> dict:
        return {"available": self.available, "out": self.out, "still": self.still}

    def listen(self, fn) -> None:
        self._listeners.append(fn)

    def set(self, out: bool | None = None, still: bool | None = None) -> dict:
        with self._lock:
            if out is not None:
                self.out = bool(out) and self.available
            if still is not None:
                self.still = bool(still)
            status = self.status()
        for fn in list(self._listeners):
            try:
                fn(status)
            except Exception:
                pass
        return status

    def command(self, message: str) -> str | None:
        """A reply if the message is about the sphere and there is one; else None."""
        if not self.available:
            return None
        text = _clean(message)
        if _STILL.fullmatch(text):
            if not self.out:
                return None
            self.set(still=True)
            return "Staying put."
        if _WANDER.fullmatch(text):
            if not self.out:
                return None
            self.set(still=False)
            return "Off I go."
        if _OUT.fullmatch(text):
            self.set(out=True)
            return "Floating."
        if _BACK.fullmatch(text):
            if not self.out:
                return None
            self.set(out=False)
            return "Back in the window."
        return None


SPHERE = Sphere()


def drift_step(pos, target, area, size, rng=random, ease=0.02, arrive=4.0):
    """One frame of wandering. pos and target are (x, y); area is (width,
    height) of the screen. Returns the new (pos, target); a new target is
    picked once he arrives, always fully on screen."""
    w, h = area
    margin = 30
    lo_x, hi_x = margin, max(margin, w - size - margin)
    lo_y, hi_y = margin, max(margin, h - size - margin - 40)    # keep clear of the taskbar
    x, y = pos
    tx, ty = target
    tx, ty = min(max(tx, lo_x), hi_x), min(max(ty, lo_y), hi_y)
    if abs(tx - x) < arrive and abs(ty - y) < arrive:
        tx, ty = rng.uniform(lo_x, hi_x), rng.uniform(lo_y, hi_y)
    x += (tx - x) * ease
    y += (ty - y) * ease
    x, y = min(max(x, 0), max(0, w - size)), min(max(y, 0), max(0, h - size))
    return (x, y), (tx, ty)
