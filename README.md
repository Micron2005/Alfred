# Alfred

The butler. His mind (core, planner, memory), his hands (worker handlers),
his senses (capabilities, probe), and his runners. This repository is HIM --
and only him.

His house is a separate repository: **MicronOS** (cloned locally to ~/micron-os) -- the shell, the apps,
the configs, the deploy. He may renovate the house (house_edit,
owner-approved, git-revertible). He may never edit this repository:
ALFRED IS NOT HIS OS, and the code layout now says so.

Run him: see micron-os/DEPLOY.md -- the house fetches its butler.

## Projects: resume where you stopped

Say “continue working on Project X” or “resume Project X” to load its goal,
files, decisions, completed work, problems and next steps. Add a next step with
“next step: …”; Alfred records verified outcomes and keeps unfinished work
across restarts.

## Talking to Alfred

Use the talk button on his page to speak; typed and spoken turns share one
conversation. For local voice support, install `faster-whisper` and `piper-tts`
with `pip install faster-whisper piper-tts`. Speech recognition and synthesis
stay on this machine.

## Shared memories and watching together

Say “we just watched …” to save something you watched, or attach a video and
ask Alfred to watch it “with me” or “together”. He reviews it in short
segments; the tested `media.watch` worker is enabled by uncommenting it next
to `media.video` in `configs/desktop.toml`. Saved experiences, owner facts and
tested procedures can be inspected through `GET /api/memory` and corrected or
deleted through its authenticated `/api/memory/*` endpoints.

## Alfred can see you

Use the camera button on his page, then say “learn my face” to enroll or
“forget my face” to remove it; “camera on” and “camera off” also work. Saying
“look away” closes the camera too. Frames are analyzed locally in memory and
are never stored or uploaded; only face embeddings are saved. Recognition is
only for knowing and greeting you: it never unlocks the password lock or grants
permissions. Install local recognition with
`pip install opencv-python-headless`. Browsers require `localhost` or HTTPS for
webcam access, so open Alfred through localhost.

## Other machines (the Zenbook, a Pi, a spare laptop)

The desktop is the brain. It hosts the bus (`nats-server`, installed by
`install.sh`, started and stopped by `run_server.py`/`run_core.py`) and
broadcasts its address on the LAN. Nothing else plans, remembers or answers;
other machines are hands that pull work from the bus and send results back.

    # desktop: start.sh / start.bat -- runs the server and opens his page
    python run_server.py --config configs/desktop.toml --open

    # any other machine: join.sh / join.bat -- announces itself, you give it
    # a job from the page ("Give it a job"); no config file needed
    python run_node.py                                          # finds the beacon
    python run_node.py --bus nats://192.168.1.50:4222           # if broadcast is blocked

    # or a machine with a config that says what it offers
    python run_worker.py --config configs/zenbook.toml          # url = "auto"

The worker only needs to reach the desktop's port 4222 (open it in the
desktop firewall); the desktop never connects to the worker. A worker started
before the desktop waits and says so once in a while.

**Windows, with Alfred inside WSL.** The bus then lives in a Linux VM with a
private address, and Windows must forward the port in (`netsh interface
portproxy` plus a firewall rule, both needing administrator rights; the VM's
address also changes on reboot). The page checks this and shows **Open the
door** when it is not right; one UAC prompt and it is done, and the join
command it prints uses the Windows address. LAN discovery (`--bus auto`) does
not cross that boundary, so a laptop is told the address explicitly. With
WSL's mirrored networking none of this is needed and the page says so.

**Eyes.** On the desktop, Alfred glances at the screen every 20 s with the
local vision model (`ollama pull llava:7b`; under WSL the frame comes from the
Windows desktop via PowerShell). The page shows the indicator at all times and
the switch -- **Look away** / **Eyes on**, also as spoken commands -- and
**What's on my screen?** for a fresh look. Frames go to Ollama on the same
machine and nowhere else; seeing grants no permission to act, and other
machines' screens are looked at only when asked (`screen.view`). See SIGHT.md.

**Hands.** On the desktop, Alfred can move and click the mouse, type, press
key combinations and open, focus or close windows (`ui.act`; `ui.windows`
reads what is open). Under WSL this drives the Windows desktop through
`powershell.exe`; on a Linux desktop it uses `xdotool`. Every action is parked
under **Needs your approval** on the page, exactly like an OS change, unless
you press **Let Alfred drive** (or say "drive for 10 minutes"): then actions
run without a card until the countdown ends, each one logged on the Hands
card, and **STOP** (or saying "stop") ends the grant at once and drops the
rest of the plan. The catalog is closed: there is no action that runs a
command, and typing into a terminal, opening a shell, or closing Alfred's own
page is refused even with approval. The hands are the desktop's alone; an
enrolling laptop is never given `ui.*`.

**The machine itself, on Windows.** `os.observe` (disk, memory, cpu,
services, failed, packages, network, kernel, logs) and `os.apply` work on
Windows too: native Windows, or the desktop with Alfred in WSL, where they
report and change the Windows side -- drives, RAM, Windows services, winget.
"Is my PC low on space?" reads the C: drive; "install VS Code" is
`winget install Microsoft.VisualStudioCode`, parked for approval like any OS
change. Service changes ask Windows for administrator rights (one UAC prompt
per change). WSL itself, PowerShell, winget, Ollama and Python cannot be
removed, and core Windows services (WSL, networking, firewall, Defender,
Remote Desktop, Windows Update...) cannot be stopped or disabled, approval
or not. To mean the Linux VM instead, the task says `"on": "linux"`.

The page at http://127.0.0.1:8710 (`panel/index.html`, served when the Micron
OS shell is not installed, always at `/panel`) is the whole control surface:
chat, which machines are online, "Give it a job" for a new one, approve or
decline parked changes, the join command to copy, the lock. The REPL
(`run_core.py`, `/nodes`, `/assign`) and the API (`GET /api/status`,
`POST /api/nodes/<id>/assign`) do the same things for scripts. `[bus] kind =
"local"` is single-machine only: nothing can join it.
