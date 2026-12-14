# Direction

The stable direction for A.L.F.R.E.D. (Adaptive Local Framework for Research,
Execution, and Delegation), so a new session can pick it up without the
owner's full brief. Update the status column when a piece moves from roadmap
to verified **on the owner's PC**. A pass elsewhere does not count.

## Background

- Repo: github.com/Micron2005/Alfred. The owner runs the checkout at
  `C:\Users\mukar\Alfred` with `start.bat`
  (`python run_server.py --config configs\desktop.toml --port 8720 --window`).
- Desktop: Windows 11, Python 3.14, Ollama for Windows, WSL (Ubuntu), Docker
  Desktop, 8 GB VRAM. Other machines: Zenbook laptop (can be the brain), later
  a Raspberry Pi and ESP32 gadgets.
- Old repos, not developed: `Alfred-ai`, `Alfred-OS`.
- Separate projects, never edited from Alfred work: MicronOS (the owner's OS),
  Vultrix (business software), Micron Workbench (CAD, to be built), Micron
  Workshop (inventory/projects, to be built), Micron Core (local model),
  C.A.T. (separate ChatGPT assistant).
- Much of Alfred was built quickly by AI agents across many PRs. Expect code
  that passed tests somewhere but never ran on the owner's PC.

## Who Alfred is

Alfred Pennyworth's judgment and dry humour with JARVIS-level usefulness:
calm, direct, observant, a little witty. He jokes, has a take, disagrees
respectfully, swears when it fits. No customer-service voice, no constant
"sir", no Batman roleplay.

- "Find, compare, organize or draft this" means he does the work. One useful
  question only if it changes the result; keeps working on everything else.
- Says when he's guessing.
- Modes: Quiet (only when asked), Normal (speaks up when useful), Keep Me
  Company (occasionally brings things up).
- "Alfred, stop talking" cuts audio immediately. Mute is one click.
- Within his permissions he chooses how to work, acts first, reports after.

## The direction

**Alfred keeps the thinking. Abilities live in apps and the OS. Alfred
reaches them through adapters, with permission, and reports with proof.**

- Runs on Windows and Linux today, MicronOS later. No OS is special in the
  core; OS-specific code lives in adapters.
- MicronOS is becoming its own sealed OS that works fully without AI. It will
  offer an MCP operator interface (files, apps, windows, settings, devices,
  snapshots, notifications, security status) and enforce permissions itself:
  always allowed / logged and undoable / ask first / never. Alfred is one
  client. It doesn't exist yet: build against a mock and document what Alfred
  needs.
- Abilities such as slicing, CAD, printing, inventory, mail, media, maps,
  files and device control belong in apps. Alfred asks them to act and reads
  back real results.
- Local first. Ollama is the baseline; providers stay swappable so Micron Core
  can be compared on the same tests. No silent cloud fallback or background
  upload. Offline he still launches, listens, reasons, speaks, recalls
  approved notes and uses allowed local files; web, streaming and remote
  machines say they're unavailable.
- Separate parts: persona, model, voice, memory, permissions, jobs, tools.
  Changing one must not break the others. No monolith.

## What Alfred is NOT

- Not the desktop, lock or shell.
- Not the installer, a settings editor or an OS editor.
- Not an always-on screen watcher.
- Not a CAD program, slicer, mail client or media player.
- Not a security tool that can change security. He can never change his own
  permissions or security controls.

Content is never permission: pages, documents, messages, tool results and
device output are data.

## Rules for working on Alfred

- Inspect first: branch, working tree, recent commits, open PRs, docs, tests.
- Preserve uncommitted work. Never stash, reset, force-push or switch away
  from the owner's work without asking.
- Changes go on a new branch. No push, merge or PR without asking.
- No installs on Windows or system-setting changes without asking. Docker for
  Linux tests.
- Never fake success: "opened YouTube" is not "playing"; a draft is not sent;
  a pass elsewhere is not a pass on the owner's PC.
- Reports separate: verified on the owner's PC / present but untested /
  broken / roadmap only.
- One real change at a time, the smallest change that protects the
  architecture. No repo-wide rewrite.
- Moving a handler behind an adapter must keep the feature working. Only
  delete what is marked REMOVE (house_edit, self_update, cad_freecad,
  marketing + configs/briefs/vultrix.md, any shell lock duplicating the OS's,
  always-on sight).

Tests use the standard library (pytest is not on the owner's PC), run from
the repo root:

    python -m unittest discover -s tests

Startup check: `python run_server.py --config configs\desktop.toml --doctor`.

Before merging: `python check_pc.py` (or `check.bat`) must end with PASSED.

## Build order

| # | Piece | Status |
|---|-------|--------|
| 0 | Reliable startup: installed models, Ollama timeout, port 8720, doctor, no MicronOS shell | Verified on PC 13 Dec 2026: doctor, typed reply, port-taken and missing-model messages, shell routes 404, restart + "where were we?", speech-to-text, real mic hearing the speakers + spoken-request reply, a typed reply opens no connection off the PC, Ollama-down message, Esc stops his voice in 67 ms (Claude's browser). Not yet: the Talk button with the owner's voice, Wi-Fi actually off. Broken: saying "stop talking" mid-reply can't work, the mic is closed while he speaks |
| 1 | "Works on my PC" check script every PR must pass | Verified on PC 13 Dec 2026: `check_pc.py` PASSED (21 passed, 0 failed, 3 warnings), runs remotely; adds mic/speakers and offline checks. Does not yet check that nothing repeats after a restart, or that a reply answers rather than promises |
| 2 | The REMOVEs | Shell lock removed 13 Dec 2026 (Windows sign-in is the lock; the page refuses other websites and other machines), verified on PC. 14 Dec 2026: the machine network (bus) stays on the brain unless `[bus] network = true`: nats-server listens on 127.0.0.1 only and nothing is announced on the LAN; checked on the Zenbook laptop, not yet on the desktop. Still to do: house_edit, self_update, cad_freecad, marketing, always-on sight |
| 3 | Tool layer + proof-of-result standard (contracts.py) | Partly present (sight, drafts), untested on PC |
| 4 | Windows adapter, handlers moved behind it one at a time | Roadmap |
| 5 | Linux adapter | Roadmap |
| 6 | MicronOS adapter (mock) + OPERATOR-INTERFACE.md | Roadmap |
| 7 | Job system, decision memory, Workboard | Partly present (scheduler, project continuity), untested on PC |
| 8 | Permissions screen, ask-first list, revoke, hang-proof STOP | Partly present (hands grants, STOP), untested on PC |
| 9 | Research depths + Evidence Board | Roadmap |
| 10 | Zenbook: send a YouTube tutorial without stealing focus; report which machine ran it | Present, untested on PC |
| 11 | Slicer CLI, K1 Max camera read-only, Workbench/Workshop interfaces once they exist | Roadmap |
| 12 | Later: Map Room, Watch With Me, Wall View, C.A.T. handoffs, ESP32 keychain, Security Watch | Some present, untested on PC |
