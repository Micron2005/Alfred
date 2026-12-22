# Alfred

A.L.F.R.E.D. (Adaptive Local Framework for Research, Execution, and
Delegation): the owner's local-first personal assistant. His mind (core,
planner, memory), his hands (worker handlers), his senses (capabilities,
probe), and his runners. This repository is Alfred and only Alfred.

MicronOS (the owner's operating system) and Micron Core (the owner's local
model) are separate projects in separate repositories. Alfred does not serve
the MicronOS shell. Two leftovers from when they were one project still reach
into MicronOS and are flagged in DIRECTION.md: `alfred/provider.py` (a plug
for an old MicronOS assistant interface) and the `house_edit` / `self_update`
OS actions in `alfred/worker/handlers/oscontrol.py`, which can edit or pull
`~/micron-os` with approval. See DIRECTION.md for who Alfred is, the
architecture rules and the build order.

Run him on Windows with `start.bat` (Linux: `start.sh`). For everyday use on
Windows, make the icons once:

    python alfred_launch.py --add-shortcuts --at-login

That puts **Alfred** on the desktop and in the Start menu (it opens his window,
starting him first only if he isn't already running; closing the window leaves
him running), **Stop Alfred** in the Start menu (a clean stop), and, with
`--at-login`, starts him in the background each time you sign in. His log is
`~/.alfred/logs/server.log`. `python alfred_launch.py --status` says whether
he is running; `--remove-shortcuts` takes the icons away again. Tests use only the
standard library: `python -m unittest discover -s tests`.

## The hybrid run

[HYBRID.md](HYBRID.md) runs Alfred with a much bigger model on a rented GPU and
a small, real job for a quantum computer. It uses its own config; `start.bat`
is unchanged and stays fully local.

## Projects: resume where you stopped

Say “continue working on Project X” or “resume Project X” to load its goal,
files, decisions, completed work, problems and next steps. Add a next step with
“next step: …”; Alfred records verified outcomes and keeps unfinished work
across restarts.

## Alfred's own initiative

Say "keep an eye on the Omnitrix" and Alfred follows that project's folder.
When a file there changes, a job you approved finishes, or you say something
about the project, he decides for himself whether it's worth doing anything.
Usually it isn't. When it is, he might mention it, pull two revisions up side
by side, make a separate study copy in the project's `studies` folder (your
file is never changed), or ask you the one question that matters. Remarks
follow the quiet/normal/company setting and are tagged "on his own".

- "stop" stops anything of his that's still waiting. Each job waits 20 s
  before it starts, so there's time to say it.
- "leave the Omnitrix alone": no studies, no side-by-sides, nothing touched.
  "You can work on the Omnitrix again" lifts it.
- "why'd you do that?": what happened, what mattered, what he did, what he
  was unsure of, and where the result is.

He never gives himself permission. Anything he reads grants nothing.
Contacting people is a mock for now: it saves an unsent draft, and nobody
is reached. `python initiative_scenarios.py --config <your settings>` checks
his judgment with fictional projects and people against the real model.

## Talking to Alfred

Use the talk button on his page to speak; typed and spoken turns share one
conversation. For local voice support, install `faster-whisper` and `piper-tts`
with `pip install faster-whisper piper-tts`. Speech recognition and synthesis
stay on this machine.

He speaks each sentence as he writes it. With `kokoro-onnx` and its model
files in `~/.alfred/voices/kokoro`, his voice is Kokoro's George (`[voice]
kokoro_voice` picks another); Piper otherwise.

While he speaks, the microphone listens: talk over him and he pauses. "Never
mind", "stop" or "that's enough" drop it; anything else he answers instead;
his own voice coming back from the speakers doesn't count. "Talk over him:
on/off" on his page.

**Knowing your voice.** With `sherpa-onnx` and WeSpeaker's CAM++ model in
`~/.alfred/voices/voiceprint`, he learns your voice from the voice messages
you send, about a dozen, and keeps improving. Then only your voice can talk
over him, and hands-free he won't take someone else's voice as yours, or
answer you while you're plainly talking with someone else, unless you say
"Alfred". "Do you know my voice?" says how far he's got; "forget my voice"
sets the samples aside. A voice is never a permission. It stays on this
machine.

**Looking back over the day.** Once a day (from 3 a.m., or whenever he's
been quiet a quarter of an hour on a new day) he reads back what happened:
times you cut him off or corrected him, changes you declined, guesses he
made about you. He proposes up to three fixes, each an approval card: a word
to listen for, a guess to forget, or a one-line note to himself about how he
talks. Nothing changes until you approve it, and the reason on each card is
counted from the day, not his impression of it. He can't propose anything
about his permissions, approvals, hands, folders or code, and he can't write
his own code or `~/.alfred` even inside a folder you approved. "Review your
day" starts one now; "what notes have you made?" lists them; "forget your
notes" drops them.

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
only for knowing and greeting you: it never unlocks anything or grants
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

Alfred's page is on port 8720 by default (8710 is the MicronOS shell
preview's). Use `--port` to pick another, or `start.bat desktop 8730`.
Before starting he runs a doctor check and logs it: Ollama reachable,
configured models installed, port free, microphone and speaker present,
optional packages present. To run only the check:

    python run_server.py --config configs/desktop.toml --doctor

If Ollama is down or the model is missing, chat says so plainly within a few
seconds instead of hanging. Alfred never pulls models himself.

Before merging a change, run the "works on my PC" check (or double-click
`check.bat`):

    python check_pc.py            # about 5 minutes with a cold model
    python check_pc.py --quick    # no model reply or speech

It runs the tests here and on `main` (in a separate worktree) and fails only
on failures that are new on this branch. It also runs the doctor, then starts
a throwaway Alfred with an empty temporary home folder on a spare port. Your
memory and approvals aren't touched. Through that Alfred's own
endpoints it checks the page, a typed reply, a restart followed by "where
were we?", transcription of a sentence spoken by the Windows voice, and a
plain message when Ollama is down. On Windows it also checks that a typed
reply opens no connection off this PC, and says a sentence out loud while
recording your real microphone, then sends what it heard as a spoken request
(`--no-sound` skips that). It installs and downloads nothing. The report goes
to `~/.alfred/checks/`, and it ends with what it can't check: the Talk button
with your own voice, Stop while he speaks, and Wi-Fi actually off.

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

The page at http://127.0.0.1:8720 (`panel/index.html`, also at `/panel`) is the whole control surface:
chat, which machines are online, "Give it a job" for a new one, approve or
decline parked changes, the join command to copy. There is no password:
your Windows sign-in is the lock. The page and API answer only this PC, and
only Alfred's own page or a program on this PC; a request from any other
website open in your browser is refused (403). The REPL
(`run_core.py`, `/nodes`, `/assign`) and the API (`GET /api/status`,
`POST /api/nodes/<id>/assign`) do the same things for scripts. `[bus] kind =
"local"` is single-machine only: nothing can join it.
