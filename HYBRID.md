# The hybrid run: Alfred on a rented GPU and a quantum computer

## What each part really does

- **The GPU does all the thinking.** Alfred's model goes from 8B to 70B
  (`llama3.3:70b`, 40 GB). Alfred himself, his page, voice, files and
  approvals stay on your PC and reach the GPU through an encrypted tunnel.
- **The quantum computer finds the best option.** When a question comes down
  to choosing ("which...", "what's the best way to...", with or without a
  budget), the GPU lists 4 or 5 options with its own estimates of payoff, odds
  and cost, and a job on the quantum computer searches them. The GPU then
  writes the answer from that pick.
- **It also supplies chance.** Every reply takes one number that was measured
  on it, which settles which of his likely words he uses. It flips coins you
  ask for, and runs a Bell test that shows it is really quantum.

No quantum computer today can hold a language model, so it does not run his
brain, and it does not make him smarter or faster. With this few options your
PC can try every one in no time, and it does, to check the quantum pick: when
the pick wasn't the best, Alfred uses the better one and says so. Said that
way, everything in the video is true:

> "Alfred's thinking runs on a rented 48 GB GPU. When he has to choose, a real
> IBM quantum computer searches the options, and my PC checks its pick."

How often the quantum pick was the best one, in rehearsal with the noise of
IBM's ibm_kingston (30 random problems each):

| Options | One best answer | Best mix of up to three |
|---|---|---|
| 2 | 30 of 30 | |
| 3 | 26 of 30 | 30 of 30 |
| 4 | | 22 of 30 |
| 5 | 24 of 30 | 23 of 30 |
| 6 | 26 of 30 | 17 of 30 |

For one answer its misses were near ties: on average the pick scored 98% of
the best or more. So ask on camera for **one** best option, not a mix.

The payoffs and odds are the model's guesses, not research. For "turn $250
into $500,000 in six months" he is told to say plainly how unlikely it is. He
only plans: he spends nothing, signs up for nothing and starts nothing.

## What to rent

| | What | Cost |
|---|---|---|
| GPU | A 48 GB card: **RTX A6000** or **A40**; if neither is free, **RTX 6000 Ada**. There is no 42 GB card on the lists I checked; 48 GB is the size that fits this model. | Runpod listed $0.69, $0.59 and $1.09 an hour on 22 December 2026: about $17, $14 or $26 for 24 hours, plus a little for disk. $30 of credit covers any of them |
| Quantum | **IBM Quantum Open Plan** | Free: up to 10 minutes of quantum time in any 28 days |

Both keep their own clock. The GPU bills from the moment it starts until you
**stop** it, used or not, and a stopped one still bills for its disk until you
delete it. Quantum time counts only while your job runs, not while it queues.

**Privacy.** What you say to Alfred during the run goes to the rented machine.
The hybrid config starts with an empty memory so your real history stays home;
`configs/hybrid.toml` says how to change that.

## Any day before (free)

1. **SSH key**, in Command Prompt: `ssh-keygen -t ed25519` (Enter through the
   questions). Print the public half with
   `type %USERPROFILE%\.ssh\id_ed25519.pub`.
2. **Quantum library**: `pip install qiskit qiskit-ibm-runtime qiskit-aer`
3. **Rehearse** on a simulator of IBM's machine:

       python -m alfred.quantum refill
       python -m alfred.quantum proof
       python -m alfred.quantum pick tacos pizza ramen

   Each takes about half a minute, and each says it was a rehearsal.
   `pick` is a fair random draw; the best-option search happens when you ask
   Alfred a question.
4. **IBM account**: sign up at https://quantum.cloud.ibm.com/registration,
   create an Open Plan instance (region us-east), create an API key on the
   dashboard, and copy the instance's CRN from the Instances page. Then
   `python -m alfred.quantum login`. The key goes in your own user folder,
   never in this one. Don't show it on camera.
5. **Runpod account**: add the public key from step 1 at
   https://console.runpod.io/user/credentials, and add credit.

## The day before: his voice

Open Alfred with `start.bat`, let him speak a reply, and talk to him once.
Speech recognition and his voice are downloaded on first use, and you don't
want that on camera.

## The day before: fill up on real quantum numbers

IBM's queue can be seconds or hours, so don't leave this for the camera.

1. In `configs/hybrid.toml` set `mode = "ibm"`.
2. `python -m alfred.quantum refill` gives 512 numbers, one per reply. If it
   says the job is still in the queue, run `python -m alfred.quantum status`
   later to pick it up.
3. `python -m alfred.quantum proof`

Each job is cut off at 30 seconds, and Alfred stops sending jobs after 8 of
your 10 minutes. Rehearsal numbers are never used in `ibm` mode.

## The day

1. On Runpod, deploy an RTX A6000 or A40 (all three cards were low in stock on
   22 December 2026; the RTX 6000 Ada is the backup, with the same 48 GB and the
   same steps) with the **Runpod PyTorch** template
   and a **volume disk of 70 GB** (100 GB if you will try a second model for code). The clock starts now.
2. When it is running, open **Connect** and find **SSH over exposed TCP**. It
   gives an IP address and a port.
3. In Command Prompt (not PowerShell), in Alfred's folder. This installs
   Ollama there and downloads 40 GB:

       ssh -i %USERPROFILE%\.ssh\id_ed25519 -p <port> root@<ip> "bash -s" < gpu_box.sh

   It should end with `100% GPU`.
4. `start-hybrid.bat <ip> <port>` opens the tunnel, checks everything, and
   opens Alfred.
   This Alfred opens at port 8730. If your everyday one is running, stop him
   first with `python alfred_launch.py --stop`, so only one answers you.
5. For the before-and-after numbers:
   `python check_hybrid.py --compare configs/desktop.toml`
6. The coding test, below.
7. **When you finish, terminate the pod on Runpod.** Closing Alfred does not
   stop the bill.

## Extremely hard questions, timed

    python check_hard.py
    python check_hard.py --config configs/hybrid.toml --compare configs/desktop.toml

Five questions with one right answer each. The first line asks him on this PC
as he is today, any time. The second, on the day, asks the rented GPU and this
PC at once. Each is timed and marked. `--quantum --config configs/hybrid.toml`
times one hard quantum search instead.

## How well, and how fast, does he write code?

    python check_coding.py --compare configs/desktop.toml

It gives him five hard programs to write on the rented GPU and on your PC at
the same time, the way he always writes code, then runs hidden tests he never
sees. It prints whether each one works, how long it took, and tokens a second.
Start with `--tasks expr` to see how long one takes. There are no results yet:
they need the real models.

The code comes from the rented machine and runs on your PC, as his code always
does, in its own folder but with your permissions.

**A model made for code?** The guides I read put
`qwen3.8:27b-q8_0` (30 GB) on a 48 GB card for coding; the makers report 61.7%
on SWE-bench Pro. None of them gives the 70B model a coding score, so measure
it. In Command Prompt, on the rented machine:

    ssh -i %USERPROFILE%\.ssh\id_ed25519 -p <port> root@<ip> "CODE_MODEL=qwen3.8:27b-q8_0 bash -s" < gpu_box.sh
    python check_coding.py --code-model qwen3.8:27b-q8_0

If it wins, take the `#` off the two `code_` lines in `configs/hybrid.toml`.
The card holds one of the two at a time, so he pauses to swap when he goes from
talking to coding and back.

## On camera

Keep two windows beside Alfred: the tunnel, and the GPU itself, which jumps
each time he thinks:

    ssh -t -i %USERPROFILE%\.ssh\id_ed25519 -p <port> root@<ip> "watch -n 0.5 nvidia-smi"

| Say | What happens |
|---|---|
| "Alfred, what are you running on?" | He explains both halves |
| Something hard, that the 8B model fumbles | The GPU doing the work |
| "Quantum status" | The machine's name, and how many replies have used a quantum number |
| "Which programming language should I learn first?", or any real choice of yours | The search. Under his reply: the options, how often the quantum computer landed on each, the ordinary check, the machine and job number, and his speed |
| "Ask the quantum computer to pick tacos, pizza or ramen" | The same, with your own options |
| "Flip a quantum coin" | A fair random draw, settled by a fresh job |
| "Prove your quantum half is real" | The Bell test: over 2 can't be done without entanglement |

All but the first three send a real job. A choice waits 90 seconds in the
queue at most; then he takes the job out, chooses the ordinary way and says
so. For the coin and the Bell test, "is the quantum job done?" fetches a late
one. The same job number appears on
your IBM dashboard, which makes a good shot.

## If something goes wrong

- **"Ollama isn't answering at 127.0.0.1:11435"**: look at the tunnel window.
  It reconnects by itself; a wrong IP or port shows there.
- **Slow, or the check says less than 100% on the GPU**: use the 34 GB model
  named in `configs/hybrid.toml`, there and in `gpu_box.sh`.
- **No quantum numbers left**: he still answers, with ordinary randomness, and
  "quantum status" says 0 left. "Refill your quantum numbers" gets more.
- **Back to normal**: close Alfred and use `start.bat`.

## What has been tested

On a test machine: the quantum jobs against a simulator with the noise of
IBM's ibm_kingston, and all of Alfred end to end, in a browser, with a stand-in for the GPU's answers.
**Not yet tested:** a real rented GPU, how well the real model lays out
options, any coding score, a real IBM job, the two `.bat` files, or
any of this on the owner's PC.
