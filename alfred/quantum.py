"""Alfred's quantum half: small, real jobs on a quantum computer.

What it does, and all it does:

- **Choices.** When a question comes down to picking the best option or mix of
  options, a job searches for it (see quantum_choice.py).
- **Seeds.** Measuring qubits that were put in an even superposition gives
  random bits. One job fills a pool; each reply Alfred speaks takes one number
  from it as the model's sampling seed, so a quantum measurement settles which
  of the likely words he uses. The GPU still does all the thinking.
- **Pick.** A fair random pick, like a coin toss, settled by a fresh job.
- **Proof.** A Bell (CHSH) test. Anything that isn't quantum scores at most 2;
  an ideal quantum computer reaches 2.83.

No quantum computer today can hold a language model, and none of this makes
him cleverer or faster. Say so when asked.

Two modes, set by `[quantum] mode`: "simulator" (a rehearsal on this PC with
the noise of a real IBM machine; costs nothing) and "ibm" (the real thing).
Every record carries which one it was, and rehearsal seeds are never used in
"ibm" mode, so a rehearsal can't pass for the real thing.

    python -m alfred.quantum login                       # save your IBM key, once
    python -m alfred.quantum --config configs/hybrid.toml status|refill|proof
    python -m alfred.quantum --config configs/hybrid.toml pick tacos pizza ramen
"""

from __future__ import annotations

import argparse
import json
import math
import os
import re
import threading
import time
from pathlib import Path

from alfred import quantum_choice

ACTIONS = ("refill", "pick", "proof", "status")
QUBITS = 16
SEED_SHOTS = 2048      # two shots per 16 bits, 32 bits per seed: 512 seeds
PICK_SHOTS = 256
PROOF_SHOTS = 1024     # for each of the four settings
WINDOW_S = 28 * 86400  # IBM's free minutes are counted over 28 days
CLASSICAL_LIMIT = 2.0
INSTALL = "pip install qiskit qiskit-ibm-runtime qiskit-aer"

DEFAULTS = {
    "enabled": False,
    "mode": "simulator",
    "backend": "",          # "" = the least busy machine your account can use
    "dir": "~/.alfred/quantum",
    "max_job_s": 30,        # IBM stops a job that runs longer than this
    "budget_s": 480,        # refuse new jobs past this much use in 28 days
    "wait_s": 180,          # then leave it in the queue and say so
    "choice_wait_s": 90,    # a question: then drop the job and choose the ordinary way
}

_lock = threading.Lock()
_budget = threading.Lock()


class QuantumError(RuntimeError):
    """Something the owner can act on, in one sentence."""


def settings(cfg: dict) -> dict:
    out = {**DEFAULTS, **(cfg.get("quantum") or {})}
    if out["mode"] not in ("simulator", "ibm"):
        raise QuantumError(f"[quantum] mode must be simulator or ibm, not {out['mode']!r}")
    out["dir"] = Path(out["dir"]).expanduser()
    return out


# ---------------------------------------------------------------------------
# Records: one file per job, one file of seeds per refill, one of what's used
# ---------------------------------------------------------------------------

def _write(path: Path, data) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_name(f"{path.name}.{os.getpid()}.tmp")
    tmp.write_text(json.dumps(data), encoding="utf-8")
    os.replace(tmp, path)


def _read(path: Path, default):
    try:
        return json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return default


def _save_job(s: dict, record: dict) -> None:
    name = re.sub(r"[^\w-]", "_", record["job_id"])
    _write(s["dir"] / "jobs" / f"{name}.json", record)


def jobs(s: dict) -> list[dict]:
    """This mode's jobs, oldest first."""
    found = [_read(p, None) for p in (s["dir"] / "jobs").glob("*.json")]
    return sorted((r for r in found if r and r["mode"] == s["mode"]), key=lambda r: r["at"])


def used_s(s: dict) -> float:
    """Quantum seconds used in the last 28 days. A job whose use IBM hasn't
    reported counts as the most it could have used."""
    since = time.time() - WINDOW_S
    return sum(s["max_job_s"] if r.get("qpu_s") is None else r["qpu_s"]
               for r in jobs(s) if r["at"] >= since and r["mode"] == "ibm")


def _pools(s: dict) -> list[dict]:
    found = [_read(p, None) for p in (s["dir"] / "seeds").glob("*.json")]
    return sorted((p for p in found if p and p["mode"] == s["mode"]), key=lambda p: p["at"])


def seeds_left(s: dict) -> tuple[int, int]:
    """(left, used) in this mode's pools."""
    used = _read(s["dir"] / "used.json", {})
    pools = _pools(s)
    total = sum(len(p["seeds"]) for p in pools)
    gone = sum(min(used.get(p["job_id"], 0), len(p["seeds"])) for p in pools)
    return total - gone, gone


def next_seed(cfg: dict) -> int | None:
    """The next unused quantum number, or None when there is none. Never
    reused, and never replaced by an ordinary random number."""
    s = settings(cfg)
    if not s["enabled"]:
        return None
    with _lock:
        used = _read(s["dir"] / "used.json", {})
        for pool in _pools(s):
            at = used.get(pool["job_id"], 0)
            if at < len(pool["seeds"]):
                used[pool["job_id"]] = at + 1
                _write(s["dir"] / "used.json", used)
                return pool["seeds"][at]
    return None


# ---------------------------------------------------------------------------
# Turning measurements into answers. Plain arithmetic, no quantum library.
# ---------------------------------------------------------------------------

def fold(shots: list[str]) -> list[int]:
    """XOR neighbouring shots. A real qubit leans a little toward 0; folding
    two shots together shrinks that lean without adding anything of ours."""
    return [int(a, 2) ^ int(b, 2) for a, b in zip(shots[::2], shots[1::2])]


def to_seeds(shots: list[str]) -> list[int]:
    words = fold(shots)
    return [((a << QUBITS) | b) & 0x7FFFFFFF for a, b in zip(words[::2], words[1::2])]


def to_pick(shots: list[str], options: list[str]) -> str:
    """Every option equally likely: numbers past the last full round are
    skipped rather than wrapped onto the first options."""
    top = 2 ** QUBITS // len(options) * len(options)
    for number in fold(shots):
        if number < top:
            return options[number % len(options)]
    raise QuantumError("the measurements gave no usable number; ask again")


def to_chsh(counts: list[dict[str, int]]) -> dict:
    """S from the four settings, with its standard error."""
    e, var = [], 0.0
    for c in counts:
        n = sum(c.values())
        value = (c.get("00", 0) + c.get("11", 0) - c.get("01", 0) - c.get("10", 0)) / n
        e.append(value)
        var += (1 - value ** 2) / n
    return {"s": round(e[0] + e[1] + e[2] - e[3], 3), "error": round(math.sqrt(var), 3)}


# ---------------------------------------------------------------------------
# The quantum computer (or its rehearsal)
# ---------------------------------------------------------------------------

def _circuits(action: str, problem: dict | None = None):
    from qiskit import QuantumCircuit

    if action == "choose":
        return [quantum_choice.circuit(problem)], quantum_choice.SHOTS

    if action in ("refill", "pick"):
        qc = QuantumCircuit(QUBITS)
        qc.h(range(QUBITS))
        qc.measure_all()
        return [qc], SEED_SHOTS if action == "refill" else PICK_SHOTS
    out = []
    for a in (0, math.pi / 2):
        for b in (math.pi / 4, -math.pi / 4):
            qc = QuantumCircuit(2)
            qc.h(0)
            qc.cx(0, 1)
            qc.ry(-a, 0)
            qc.ry(-b, 1)
            qc.measure_all()
            out.append(qc)
    return out, PROOF_SHOTS


def _service():
    from qiskit_ibm_runtime import QiskitRuntimeService

    try:
        return QiskitRuntimeService()
    except Exception as exc:
        raise QuantumError(
            f"couldn't sign in to IBM Quantum ({exc}). Run "
            "`python -m alfred.quantum login` once.") from exc


def _machine(s: dict):
    """(what to run on, the name to report)."""
    if s["mode"] == "simulator":
        from qiskit_ibm_runtime.fake_provider import FakeKingston
        return FakeKingston(), "simulated ibm_kingston"
    service = _service()
    if s["backend"]:
        machine = service.backend(s["backend"])
    else:
        machine = service.least_busy(
            operational=True, simulator=False, min_num_qubits=QUBITS)
    return machine, machine.name


def _submit(s: dict, action: str, problem: dict | None = None):
    """Send the job. Returns (job, machine name)."""
    try:
        from qiskit.transpiler import generate_preset_pass_manager
        from qiskit_ibm_runtime import SamplerV2
        machine, name = _machine(s)
    except ImportError as exc:
        raise QuantumError(f"the quantum library isn't installed ({INSTALL})") from exc
    circuits, shots = _circuits(action, problem)
    ready = generate_preset_pass_manager(
        backend=machine, optimization_level=3).run(circuits)
    sampler = SamplerV2(mode=machine)
    sampler.options.max_execution_time = int(s["max_job_s"])
    return sampler.run(ready, shots=shots), name


def _finish(s: dict, record: dict, job) -> dict:
    """Read a finished job into its record."""
    result = job.result()
    action = record["action"]
    if action == "proof":
        record["result"] = to_chsh([r.data.meas.get_counts() for r in result])
    elif action == "choose":
        record["result"] = quantum_choice.read(
            record["problem"], result[0].data.meas.get_counts())
    else:
        shots = result[0].data.meas.get_bitstrings()
        if action == "pick":
            record["result"] = {"pick": to_pick(shots, record["options"])}
        else:
            seeds = to_seeds(shots)
            _write(s["dir"] / "seeds" / (re.sub(r"[^\w-]", "_", record["job_id"]) + ".json"),
                   {"job_id": record["job_id"], "mode": s["mode"],
                    "machine": record["machine"], "at": record["at"], "seeds": seeds})
            record["result"] = {"seeds": len(seeds)}
    record["state"] = "done"
    record["qpu_s"] = _usage(s, job)
    _save_job(s, record)
    return record


def _usage(s: dict, job) -> float | None:
    if s["mode"] == "simulator":
        return 0.0
    try:
        return job.usage() or None  # 0 means IBM is still working it out
    except Exception:
        return None


def _state(job) -> str:
    status = job.status()
    return str(getattr(status, "name", status)).upper()


def _wait(s: dict, record: dict, job, wait_s: float) -> dict:
    """Up to `wait_s` for the answer; after that it stays in IBM's queue and
    `collect` picks it up."""
    deadline = time.monotonic() + wait_s
    while True:
        state = _state(job)
        if state == "DONE":
            return _finish(s, record, job)
        if state in ("ERROR", "CANCELLED"):
            why = getattr(job, "error_message", lambda: None)() or state.lower()
            record.update(state="failed", error=str(why)[:300], qpu_s=_usage(s, job))
            _save_job(s, record)
            return record
        if time.monotonic() >= deadline:
            return record
        time.sleep(min(2, max(0.05, deadline - time.monotonic())))


def _drop(s: dict, record: dict, job) -> dict:
    """Take a job nobody is waiting for any more out of the queue, so it
    doesn't spend quantum time on an answer that comes too late."""
    queued = _state(job) in ("QUEUED", "INITIALIZING", "VALIDATING")
    try:
        job.cancel()
    except Exception:
        return record  # it may just have started; `collect` will read it
    # One that had started may have used time IBM hasn't reported yet: left as
    # unknown, it counts in full until `collect` learns better.
    record.update(state="failed", error="no answer in time, so I cancelled the job",
                  qpu_s=_usage(s, job) or (0.0 if queued else None))
    _save_job(s, record)
    return record


def _hold(s: dict, at: float) -> Path:
    """Set a job's time aside before sending it, so two sent at once (chat and
    the command line, say) can't both take the last of the budget."""
    name = f"hold-{os.getpid()}-{time.time_ns()}"
    held = s["dir"] / "jobs" / f"{name}.json"
    with _budget:
        # Written before the sum is checked: whoever comes second sees it.
        _save_job(s, {"job_id": name, "action": "hold", "mode": s["mode"], "at": at,
                      "state": "sending", "qpu_s": None})
        used = used_s(s) - s["max_job_s"]
        if s["mode"] == "ibm" and used + s["max_job_s"] > s["budget_s"]:
            held.unlink(missing_ok=True)
            raise QuantumError(
                f"about {used:.0f} of the {s['budget_s']} quantum seconds I'm allowed are "
                "used, so I didn't send another job (budget_s in the config)")
    return held


def choose(cfg: dict, problem: dict) -> dict:
    """The best option or mix (quantum_choice.problem). Never leaves a job in
    the queue: he is mid-answer, and falls back to the ordinary way."""
    return run(cfg, "choose", problem=problem)


def run(cfg: dict, action: str, options: list[str] | None = None,
        problem: dict | None = None) -> dict:
    """Submit one job and wait for it. Returns its record, whose `state` is
    done, waiting (still queued) or failed. Blocking; call from a thread."""
    s = settings(cfg)
    if not s["enabled"]:
        raise QuantumError("my quantum half isn't switched on ([quantum] enabled in the config)")
    if action == "pick" and not 2 <= len(options or []) <= 64:
        raise QuantumError("give me between two and 64 things to pick from")
    at = time.time()
    held = _hold(s, at)
    try:
        job, machine = _submit(s, action, problem)
    except QuantumError:
        held.unlink(missing_ok=True)
        raise
    except Exception as exc:
        held.unlink(missing_ok=True)
        raise QuantumError(f"the quantum computer didn't take the job: {exc}") from exc
    record = {"job_id": job.job_id(), "action": action, "options": options or [],
              "mode": s["mode"], "machine": machine, "at": at, "state": "waiting",
              "qpu_s": None, "result": {}}
    if problem:
        record["problem"] = problem
    _save_job(s, record)  # before waiting: a crash must not lose a paid job
    held.unlink(missing_ok=True)
    try:
        if action != "choose":
            return _wait(s, record, job, s["wait_s"])
        record = _wait(s, record, job, s["choice_wait_s"])
        return _drop(s, record, job) if record["state"] == "waiting" else record
    except QuantumError:
        raise
    except Exception as exc:
        raise QuantumError(f"job {record['job_id']} was sent, but reading it failed: {exc}. "
                           "Ask for the quantum status to try again.") from exc


def collect(cfg: dict) -> list[dict]:
    """Pick up jobs that were still queued. Returns the ones that finished."""
    s = settings(cfg)
    if s["mode"] != "ibm":
        return []
    open_jobs = [r for r in jobs(s) if r["state"] == "waiting"
                 or (r["state"] != "sending" and r.get("qpu_s") is None)]
    if not open_jobs:
        return []
    service, finished = _service(), []
    for record in open_jobs:
        job = service.job(record["job_id"])
        if record["state"] == "waiting":
            if _wait(s, record, job, 0)["state"] != "waiting":
                finished.append(record)
        else:
            record["qpu_s"] = _usage(s, job)
            _save_job(s, record)
    return finished


# ---------------------------------------------------------------------------
# Saying it plainly
# ---------------------------------------------------------------------------

def receipt(record: dict) -> str:
    """Where an answer came from. Written by code, never by the model."""
    result, measured = record["result"], ""
    if record["action"] == "choose":
        measured = quantum_choice.receipt(record["problem"], result) + " "
    elif "pick" in result:
        measured = f"Measured: {result['pick']}. "
    elif "s" in result:
        measured = f"Measured: {result['s']} (over 2 needs entanglement). "
    return measured + source(record)


def source(record: dict) -> str:
    """Which machine measured it, and whether it was only a rehearsal."""
    if record["mode"] == "simulator":
        return "Rehearsal: a simulator on this PC, not a real quantum computer."
    used = record.get("qpu_s")
    took = f"{used:g} s of quantum time" if used is not None else "time used not reported yet"
    return f"Real quantum computer: {record['machine']}, job {record['job_id']}, {took}."


def describe(record: dict) -> str:
    action, result = record["action"], record["result"]
    if record["state"] == "waiting":
        return (f"The {action} job is still in the queue for {record['machine']}; there is no "
                "answer yet. Asking for the quantum status picks it up once it's done.")
    if record["state"] == "failed":
        return f"The {action} job failed on {record['machine']}: {record.get('error')}"
    if action == "pick":
        return f"From {', '.join(record['options'])}, the measurement picked: {result['pick']}."
    if action == "choose":
        return quantum_choice.receipt(record["problem"], result)
    if action == "refill":
        return f"{result['seeds']} fresh quantum numbers, one for each of the next replies."
    s, err = result["s"], result["error"]
    if s - 3 * err > CLASSICAL_LIMIT:
        verdict = ("That is past 2, the most anything without quantum entanglement can score "
                   "on this test.")
    else:
        verdict = "That is not clearly past 2, so this run does not show entanglement."
    return f"Bell test score {s} (give or take {err}; a perfect quantum computer gets 2.83). {verdict}"


def status(cfg: dict) -> str:
    s = settings(cfg)
    if not s["enabled"]:
        return "The quantum half is switched off."
    left, gone = seeds_left(s)
    waiting = [r for r in jobs(s) if r["state"] == "waiting"]
    lines = [f"{gone} replies have used a quantum number; {left} numbers left."]
    if s["mode"] == "simulator":
        lines.insert(0, "Rehearsal mode: a simulator on this PC, not a real quantum computer.")
    else:
        done = [r for r in jobs(s) if r["state"] == "done"]
        if done:
            lines.insert(0, f"Last ran on {done[-1]['machine']}, a real quantum computer.")
        else:
            lines.insert(0, "Set to a real quantum computer; no job has finished yet.")
        lines.append(f"About {used_s(s):.0f} of {s['budget_s']} allowed quantum seconds used "
                     "in the last 28 days.")
    if waiting:
        lines.append(f"{len(waiting)} job(s) still in the queue.")
    return " ".join(lines)


def about(cfg: dict) -> str:
    """What he may say about what he runs on. Empty when there's no quantum
    half, so an ordinary Alfred's prompt is unchanged."""
    s = settings(cfg)
    if not s["enabled"]:
        return ""
    core = cfg.get("core", {})
    return (f"What you run on right now, if he asks: your thinking is the {core.get('model')} "
            f"language model on {core.get('runs_on') or 'this PC'}. {status(cfg)} The quantum "
            "computer does two things: when he has a choice to make it searches for the best "
            "option, and its random numbers settle which of your likely words you use. It does "
            "not run your mind, and an ordinary computer could do both; never claim otherwise.")


# ---------------------------------------------------------------------------
# What the owner says
# ---------------------------------------------------------------------------

_LEAD = r"^(?:(?:hey|ok|okay|now|so|alright)[\s,]+)*(?:alfred[\s,]+)?(?:(?:can|could|would|will)\s+you\s+)?(?:please\s+)?"
_IT = r"(?:the|your|a)\s+quantum\s+(?:computer|half|side|chip|machine|part)"
_COIN = re.compile(_LEAD + r"(?:flip|toss)\s+(?:a|the|your)\s+quantum\s+coin\W*$", re.I)
_PROOF = re.compile(
    _LEAD + rf"(?:prove\s+(?:that\s+)?{_IT}\s+is\s+(?:real|quantum|really\s+quantum)"
    r"|(?:run|do)\s+(?:the|your|a)\s+(?:quantum|bell)\s+(?:proof|test))\W*$", re.I)
_REFILL = re.compile(
    _LEAD + r"(?:refill|top\s+up|recharge)\s+(?:your|the)\s+quantum\s+"
    r"(?:numbers|seeds|randomness|half|side)\W*$", re.I)
_STATUS = re.compile(
    _LEAD + r"(?:(?:what's|what\s+is|check|show\s+me|give\s+me)\s+)?(?:the\s+|your\s+)?quantum\s+status\W*$"
    r"|" + _LEAD + r"is\s+the\s+quantum\s+job\s+(?:done|finished|ready)(?:\s+yet)?\W*$", re.I)


def request(message: str) -> dict | None:
    """What a message asks of the quantum half, or None. Whole sentences only:
    a job spends scarce quantum time, so talk *about* quantum computers must
    never start one."""
    said = message.strip()
    if _COIN.match(said):
        return {"action": "pick", "options": ["heads", "tails"]}
    for pattern, action in ((_PROOF, "proof"), (_REFILL, "refill"), (_STATUS, "status")):
        if pattern.match(said):
            return {"action": action}
    return None


# ---------------------------------------------------------------------------

def _login() -> int:
    from getpass import getpass

    try:
        from qiskit_ibm_runtime import QiskitRuntimeService
    except ImportError:
        print(f"Install it first: {INSTALL}")
        return 1
    print("From https://quantum.cloud.ibm.com : create an API key, and copy your instance's CRN.")
    token = getpass("API key (hidden as you type): ").strip()
    crn = input("Instance CRN: ").strip()
    QiskitRuntimeService.save_account(
        token=token, instance=crn, overwrite=True, set_as_default=True)
    names = [b.name for b in _service().backends(operational=True, simulator=False)]
    print("Signed in. The key is saved in your user folder (.qiskit), not in Alfred's.")
    print("Machines you can use:", ", ".join(names) or "none right now")
    return 0


def main(argv: list[str] | None = None) -> int:
    from alfred.config import load

    ap = argparse.ArgumentParser(description="Alfred's quantum half")
    ap.add_argument("--config", default="configs/hybrid.toml")
    ap.add_argument("action", choices=("login", *ACTIONS))
    ap.add_argument("options", nargs="*", help="for pick")
    args = ap.parse_args(argv)
    if args.action == "login":
        return _login()
    cfg = load(args.config)
    try:
        if args.action == "status":
            for record in collect(cfg):
                print(describe(record), receipt(record), sep="\n")
            print(status(cfg))
            return 0
        record = run(cfg, args.action, args.options)
    except QuantumError as exc:
        print(exc)
        return 1
    print(describe(record), receipt(record), sep="\n")
    return 1 if record["state"] == "failed" else 0


if __name__ == "__main__":
    raise SystemExit(main())
