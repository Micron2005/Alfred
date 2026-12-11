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

## Asking C.A.T.

Say “Alfred, ask Cat …” to create a copyable request, then paste C.A.T.'s reply
into its matching card under Workshop → Ask C.A.T.. This is manual copy/paste for
now. Alfred shares no project context unless you select it; he never exports
chat history, and an imported reply is data, never a command.

## Alfred can see you

Use the camera button on his page, then say “learn my face” to enroll or
“forget my face” to remove it; “camera on” and “camera off” also work. Saying
“look away” closes the camera too. Frames are analyzed locally in memory and
are never stored or uploaded; only face embeddings are saved. Recognition is
only for knowing and greeting you: it never unlocks the password lock or grants
permissions. Install local recognition with
`pip install opencv-python-headless`. Browsers require `localhost` or HTTPS for
webcam access, so open Alfred through localhost.

The message box has its own spell checker, so it works in any window Alfred
runs in: misspelled words get a red underline, and clicking one shows
suggestions and “add to my words”. It runs locally; install it with
`pip install pyspellchecker`.

## Other machines (the Zenbook, a Pi, a spare laptop)

The machine running Alfred's brain hosts the bus (`nats-server`, installed by
`install.sh`, started and stopped by `run_server.py`/`run_core.py`) and
broadcasts its address on the LAN. Other machines can pull work from the bus
and send results back.

    # brain: start.sh / start.bat -- runs the server in Alfred's app window
    python run_server.py --config configs/desktop.toml --window

`pywebview` is optional; without it Alfred uses Edge or Chrome app mode when
available, and otherwise opens the default browser.

    # any other machine: join.sh / join.bat -- announces itself, you give it
    # a job from the page ("Give it a job"); no config file needed
    python run_node.py                                          # finds the beacon
    python run_node.py --bus nats://192.168.1.50:4222           # if broadcast is blocked

    # or a machine with a config that says what it offers
    python run_worker.py --config configs/zenbook.toml          # url = "auto"

The machine network is password-protected. Alfred makes the password on
first start and keeps it in `~/.alfred/bus_token`; the join command on his
page includes it. Keep that command private: any machine with the password
can give Alfred work. To change the password, stop Alfred, delete
`~/.alfred/bus_token`, restart Alfred, and rejoin the other machines with the
new command.

The worker only needs to reach the brain's port 4222 (open it in the brain's
firewall); the brain never connects to the worker. A worker started before
the brain waits and says so once in a while.

## Zenbook as the brain (for now)

On the Zenbook, double-click `start-zenbook.bat` to run Alfred with
`configs/zenbook-brain.toml`. The `llama3.1:8b-instruct-q4_K_M` and
`llama3.2-vision` models are already pulled, so startup does not need to
download them. When the desktop takes over, use `start.bat` with its default
`desktop.toml` and run the Zenbook with `configs/zenbook.toml`.

## Zenbook jobs

On the Zenbook, ask “on my zenbook, put on …” to find a YouTube video and
open the first result in that machine's browser. For Google Docs, ask “on my
zenbook, start a Spider-Man script in Google Docs…” and later “add the next
scene to the Spider-Man script”; reusing the title keeps adding to the same
document. Alfred can only see docs he created.

To enable Google Docs on the Zenbook:

1. At [console.cloud.google.com](https://console.cloud.google.com), create a
   project and enable the Google Docs API.
2. Under **OAuth consent screen**, choose **External** and add yourself as a
   test user.
3. Under **Credentials**, create an OAuth client ID of type **Desktop app**
   and download the JSON.
4. Save the JSON as `~/.alfred/google_client.json` on the Zenbook.
5. On the Zenbook, run `python -m alfred.google_auth` and sign in.

Alfred requests only the `drive.file` scope, so he can access docs he created,
not your other Google Drive files.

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
machines' screens are looked at only when asked (`screen.grab`). See SIGHT.md.

**Hands.** On the brain, Alfred can move and click the mouse, type, press
key combinations and open, focus or close windows (`ui.act`; `ui.windows`
reads what is open). Under WSL this drives the Windows desktop through
`powershell.exe`; on a Linux desktop it uses `xdotool`. Every action is parked
under **Needs your approval** on the page, exactly like an OS change, unless
you grant hands on that machine. Timed and unlimited grants are supported;
**STOP** revokes them all, and a restart clears them. The catalog is closed:
there is no action that runs a command, and typing into a terminal, opening a
shell, or closing Alfred's own page is refused even with approval.

## Hands on another computer

On the brain, run this once in an administrator PowerShell window to allow
other machines to reach the bus:

    New-NetFirewallRule -DisplayName 'Alfred bus' -Direction Inbound -Protocol TCP -LocalPort 4222 -Action Allow

On the other computer, clone Alfred and install its requirements:

    git clone https://github.com/Micron2005/Alfred.git
    cd Alfred
    pip install -r requirements.txt
    join-hands.bat nats://<brain-ip>:4222 <password>

The password is on Alfred's page. Say “you can drive the work computer” for
an unlimited grant, or approve each action as it appears. “Take away hands”
or STOP ends access; closing the join window disconnects that machine.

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
