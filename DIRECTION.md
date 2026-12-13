# Direction

The stable direction for Alfred, so a new session can pick it up without the
whole brief. Update the status column when a piece moves from roadmap to
verified **on the owner's PC** (a passing test elsewhere does not count).

## Who Alfred is

A.L.F.R.E.D. (Adaptive Local Framework for Research, Execution, and
Delegation) is the owner's personal assistant: Alfred Pennyworth's judgment
and dry humour with JARVIS-level usefulness. Calm, direct, observant, a little
witty. He can joke, hold a view, disagree respectfully and swear when it fits.
No customer-service voice, no constant "sir", no Batman roleplay.

- "Find, compare, organize or draft this" means he does it, not explains how.
- One useful question only when the answer changes the result; keep working meanwhile.
- Says when he is guessing or unsure.
- Modes: Quiet (only when asked), Normal (speaks up when useful), Keep Me Company.
- "Alfred, stop talking" stops audio immediately. Mute is always one click.
- Being present never requires watching the screen.

## Architecture rules

- Separate parts: persona, model provider, voice, memory, permissions, jobs,
  tools. Changing a model must not change who he is or erase projects;
  changing a tool must not break speech. No monolith.
- Alfred (the assistant), MicronOS (the owner's OS, no built-in AI) and Micron
  Core (the owner's local model) are separate projects. Never edit the
  MicronOS, Vultrix or Micron Workbench repos from here.
- Runs on Windows and Linux independently; OS-specific actions live behind
  platform adapters and the core stays portable.
- A future MicronOS MCP operator interface will be reached through an adapter.
  Not built now; nothing depends on it.
- Local first. Ollama is the baseline; providers stay swappable so Micron Core
  can be compared against Ollama on the same questions.
- No silent cloud fallback or background upload. Offline he still launches,
  listens, reasons locally, speaks, recalls approved notes and uses allowed
  local files; web search, streaming and remote machines say they are unavailable.

## How work is done

Inspect first, preserve uncommitted work, new branch per change, no push / PR
/ installs / system-setting changes without asking, Docker for Linux tests,
never report success without evidence, one real fix at a time. Reports keep
three lists apart: verified on the owner's PC, present but untested, roadmap.

Tests run with the standard library (pytest is not on the owner's PC):

    python -m unittest discover -s tests

## Build order

| # | Piece | Status |
|---|-------|--------|
| 0 | Reliable startup: installed models, Ollama timeout, port 8720, doctor check | Verified on PC 13 Dec 2026 except voice and Wi-Fi-off (see first-pass report) |
| 1 | "Works on my PC" check script (cold start, talk, stop, restart, offline) | Roadmap |
| 2 | Jobs as the backbone (queued/running/waiting/blocked/done/cancelled, restart-safe, no repeats) | Roadmap |
| 3 | Project continuity from stored decisions, reviewable memories, no cross-project leaks | Partly present, untested on PC |
| 4 | Workboard, separate from Talk | Roadmap |
| 5 | Proof of result from every tool | Partly present (sight, drafts), untested on PC |
| 6 | Permissions outside the model; Stop that works when the model hangs | Partly present (hands grants, STOP), untested on PC |
| 7 | Research depths and Evidence Board | Roadmap |
| 8 | Everyday tools (files, notes, drafts, apps, web search, opened vs playing) | Partly present, untested on PC |
| 9 | Other machines (named machines, pairing, Zenbook YouTube test) | Present, untested on PC |
| 10 | Workshop (Micron Workbench interface, K1 Max camera read-only, Wall View, Pi/ESP32) | Roadmap |
| 11 | Optional: Map Room, Watch With Me, face learning, C.A.T., ESP32 keychain, Security Watch | Some present, untested on PC |
