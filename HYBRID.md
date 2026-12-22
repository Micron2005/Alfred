# The hybrid run: Alfred on a rented GPU and a quantum computer

## What each part really does

- **The GPU does all the thinking.** Alfred's model goes from 8B to 70B
  (`llama3.3:70b`, 40 GB). Alfred himself, his page, voice, files and
  approvals stay on your PC and reach the GPU through an encrypted tunnel.
- **The quantum computer supplies chance.** Every reply takes one number that
  was measured on it, and that number settles which of his likely words he
  uses. It also makes picks you ask for, and runs a Bell test that shows it is
  really quantum.

No quantum computer today can hold a language model, so it does not run his
brain, and it does not make him smarter or faster. An ordinary random number
would do the same job. Said that way, everything in the video is true:

> "Alfred's thinking runs on a rented 48 GB GPU, and a real IBM quantum
> computer is settling his word choices."

## What to rent

| | What | Cost |
|---|---|---|
| GPU | A 48 GB card: **RTX A6000** or **A40**. There is no 42 GB card on the lists I checked; 48 GB is the size that fits this model. | Runpod listed $0.69 and $0.59 an hour in December 2026: about $17 or $14 for 24 hours, plus a little for disk |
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
4. **IBM account**: sign up at https://quantum.cloud.ibm.com/registration,
   create an Open Plan instance (region us-east), create an API key on the
   dashboard, and copy the instance's CRN from the Instances page. Then
   `python -m alfred.quantum login`. The key goes in your own user folder,
   never in this one. Don't show it on camera.
5. **Runpod account**: add the public key from step 1 at
   https://console.runpod.io/user/credentials, and add credit.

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

1. On Runpod, deploy an RTX A6000 or A40 with the **Runpod PyTorch** template
   and a **volume disk of 70 GB**. The clock starts now.
2. When it is running, open **Connect** and find **SSH over exposed TCP**. It
   gives an IP address and a port.
3. In Command Prompt (not PowerShell), in Alfred's folder. This installs
   Ollama there and downloads 40 GB:

       ssh -i %USERPROFILE%\.ssh\id_ed25519 -p <port> root@<ip> "bash -s" < gpu_box.sh

   It should end with `100% GPU`.
4. `start-hybrid.bat <ip> <port>` opens the tunnel, checks everything, and
   opens Alfred.
5. For the before-and-after numbers:
   `python check_hybrid.py --compare configs/desktop.toml`
6. **When you finish, terminate the pod on Runpod.** Closing Alfred does not
   stop the bill.

## On camera

Keep two windows beside Alfred: the tunnel, and the GPU itself, which jumps
each time he thinks:

    ssh -t -i %USERPROFILE%\.ssh\id_ed25519 -p <port> root@<ip> "watch -n 0.5 nvidia-smi"

| Say | What happens |
|---|---|
| "Alfred, what are you running on?" | He explains both halves |
| Something hard, that the 8B model fumbles | The GPU doing the work |
| "Quantum status" | The machine's name, and how many replies have used a quantum number |
| "Ask the quantum computer to pick between pizza, tacos and ramen" | A new job, with the machine's name and job number under his reply |
| "Prove your quantum half is real" | The Bell test: over 2 can't be done without entanglement |

The last two send a real job and may sit in the queue. If he says it is still
waiting, "is the quantum job done?" fetches it. The same job number appears on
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
IBM's ibm_kingston, and all of Alfred end to end with a stand-in for the GPU.
**Not yet tested:** a real rented GPU, a real IBM job, the two `.bat` files, or
any of this on the owner's PC.
