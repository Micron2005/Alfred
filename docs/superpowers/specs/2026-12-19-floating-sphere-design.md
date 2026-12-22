# Flint's floating sphere (design)

## Intent
The owner wants Flint loose on the desktop: just his glowing ribbon core, drifting around the screen on his own, instead of the big window. You can tell him to stay still, stop moving or start moving again, or drag him yourself. While he talks he pulses with his voice, like a radio wave jumping with the sound. Flint has to be the fastest local assistant around, so the sphere must cost almost nothing while idle and react instantly.

## Decided with the owner
- The sphere replaces the big window: while it's out, the window hides. Clicking the sphere brings the window back.
- It's a **round dark lens**: his core on a small dark disc, so it looks the same as in his window on light and dark screens. A fully see-through look was tried and rejected, because his additive glow washes out on light backgrounds.
- It must look like his real core (the five brass ribbons), not a blur.

## How it works
- **Window.** In `--window` mode, `run_server.py` also opens a second pywebview window. It's frameless, always on top, about 180 px, cut into a circle, and starts hidden. It serves a new page, `panel/sphere.html`, which holds a copy of the core renderer from `panel/index.html`.
- **Going out and back.** A Float button on Talk, or saying "float", sends him out: the window hides and the sphere shows. A click on the sphere, or saying "come back", reverses it. The state lives in `flint/sphere.py` (one controller per process). The launcher listens to it.
- **Wandering.** A thread in the launcher drifts the sphere with easing towards random points that stay on screen. This uses a pure step function that can be tested.
- **Staying still.** "stay still", "stop moving", "stay there" and "don't move" stop the wandering. "move around", "go wander" and "you can move" start it again. These are matched before the model is called, so he reacts instantly. A right-click on the sphere toggles the same thing. If you drag him, he stays where you drop him.
- **Drag, click, hold.**
  - Drag: the pointer moves more than 4 px.
  - Click: a quick press opens the big window.
  - Hold: pressing for 350 ms without moving talks to him. It uses the window's own hold-to-talk, so talking over him still stops him.
- **The pulse.** The hidden window keeps running timers at 30 per second (checked by test). Over a BroadcastChannel it sends the sphere his mode and voice level 30 times a second while he's busy, and twice a second while idle. The sphere keeps the last 48 levels as a wave and ripples the strands with it, like a radio trace, with rings on loud syllables.
- **Sound without a click.** WebView2 only plays sound after a click unless it's started with `--autoplay-policy=no-user-gesture-required`. Without the flag, a hidden window can't speak. This was checked by test.

## Not in this version
- Multiple screens: he stays on the main screen.
- Hold Space while the sphere is out: the hidden window has no keyboard focus. Use a hold on the sphere, or hands-free.

## Left to check live
- Whether the microphone opens in the hidden window. This needs the owner's OK to make sound.
