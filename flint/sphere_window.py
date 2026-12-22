"""The real windows behind Flint's floating sphere (pywebview, Windows first).

The sphere is a second, frameless, always-on-top window cut into a circle:
a round dark lens with his core inside. While it is out the big window
hides; a thread drifts the sphere around the main screen unless he's told
to stay still or is being dragged."""
from __future__ import annotations

import logging
import os
import threading
import time

from flint.sphere import SPHERE, drift_step

log = logging.getLogger("flint.sphere")
SIZE = 180
AUTOPLAY = "--autoplay-policy=no-user-gesture-required"


def allow_sound_without_click() -> None:
    """WebView2 won't play sound in a window nobody clicked, and while the
    sphere is out nobody clicks the hidden window he speaks from."""
    current = os.environ.get("WEBVIEW2_ADDITIONAL_BROWSER_ARGUMENTS", "")
    if AUTOPLAY not in current:
        os.environ["WEBVIEW2_ADDITIONAL_BROWSER_ARGUMENTS"] = (current + " " + AUTOPLAY).strip()


class SphereApi:
    """Called from panel/sphere.html (window.pywebview.api)."""

    def __init__(self) -> None:
        self.window = None
        self.pos = [0.0, 0.0]
        self.held = False
        self.moved = threading.Event()

    def drag(self, dx, dy):
        self.held = True
        self.pos[0] += float(dx)
        self.pos[1] += float(dy)
        self.window.move(int(self.pos[0]), int(self.pos[1]))

    def drop(self):
        self.held = False
        SPHERE.set(still=True)            # he stays where you put him
        return SPHERE.status()

    def open(self):
        SPHERE.set(out=False)
        return SPHERE.status()

    def toggle_still(self):
        return SPHERE.set(still=not SPHERE.still)

    def status(self):
        return SPHERE.status()


def create(webview, url: str):
    api = SphereApi()
    window = webview.create_window(
        "Flint", url.rstrip("/") + "/sphere", width=SIZE, height=SIZE, frameless=True,
        on_top=True, easy_drag=False, hidden=True, resizable=False, focus=False,
        js_api=api, background_color="#0b0b0c")
    api.window = window
    return window, api


def _round(window) -> None:
    """Cut the window into a circle (Windows); elsewhere it stays a dark square."""
    try:
        from webview.platforms.winforms import BrowserView
        from System import Action
        from System.Drawing import Region
        from System.Drawing.Drawing2D import GraphicsPath
        form = BrowserView.instances[window.uid]

        def cut():
            path = GraphicsPath()
            path.AddEllipse(0, 0, form.Width, form.Height)
            form.Region = Region(path)

        form.Invoke(Action(cut))
    except Exception as exc:
        log.info("the sphere stays square here: %s", exc)


def run(webview, main, sphere, api, start_out: bool = False) -> None:
    """webview.start's worker: wire the sphere up, then drift it while it's out."""
    stop = threading.Event()
    main.events.closed += lambda *_: (stop.set(), _quietly(sphere.destroy))
    sphere.events.closed += lambda *_: (stop.set(), setattr(SPHERE, "available", False))
    sphere.events.loaded.wait(15)
    _round(sphere)
    try:
        screen = webview.screens[0]
        area = (int(screen.width), int(screen.height))
    except Exception:
        area = (1280, 800)
    api.pos[:] = [area[0] - SIZE - 80, area[1] // 3]
    target = tuple(api.pos)

    def on_change(status):
        if status["out"]:
            sphere.move(int(api.pos[0]), int(api.pos[1]))
            sphere.show()
            main.hide()
        else:
            main.show()
            sphere.hide()

    SPHERE.available = True
    SPHERE.listen(on_change)
    if start_out:
        SPHERE.set(out=True)
    while not stop.is_set():
        if not SPHERE.out or SPHERE.still or api.held:
            time.sleep(0.2)
            continue
        pos, target = drift_step(tuple(api.pos), target, area, SIZE)
        api.pos[:] = pos
        try:
            sphere.move(int(pos[0]), int(pos[1]))
        except Exception:
            pass
        time.sleep(1 / 60)


def _quietly(fn):
    try:
        fn()
    except Exception:
        pass
