"""Finding the best option on a quantum computer.

When the owner asks something with a choice in it ("what's the best way
to...", "which of these should I..."), the work splits in three:

1. The language model (on the GPU) lists the options, with its own estimates of
   cost, payoff and odds.
2. The quantum computer looks for the best option, or the best mix that fits
   the limit. The options become qubits, and a short circuit (QAOA with a fixed
   ramp, so nothing is solved beforehand) makes good ones come up more often.
   The one that comes up most often, among those that fit, is its pick.
3. The language model writes the answer from that pick.

A single answer needs only a few qubits and is right most of the time. A mix
needs a qubit for every option and many more gates, so noise spoils it more.

This PC then checks the pick by trying every mix. With six options at most
that takes it no time at all, so the quantum computer isn't needed for this
yet; the check is how the owner sees whether it got it right. When it didn't,
the better mix is used and he is told.

Plain arithmetic except circuit(), which needs qiskit.
"""

from __future__ import annotations

import math
import re
from itertools import combinations

# With a real machine's noise simulated, out of 30 random problems each the pick was
# the best one: a single answer from 2, 3, 5 and 6 options, 30, 26, 24 and 26 times;
# a mix of up to 3 from 3, 4, 5 and 6 options, 30, 22, 23 and 17 times.
MAX_OPTIONS = 6
MAX_PICKS = 3
SHOTS = 2000
BOOST = 0.25           # two options that help each other: + a quarter of the smaller
# Depth, ramp and penalties, chosen on 360 random problems with 4 to 6 options.
# One layer did as well as three without noise, with a third of the gates to go wrong.
LAYERS, GAMMA, BETA = 1, 0.7, 0.45
COUNT_PENALTY, UNDER, OVER, CLASH_PENALTY = 0.5, 0.6, 1.0, 1.5
# A single answer needs only a couple of qubits, so there is room for a second layer.
ONE_LAYERS, ONE_GAMMA, ONE_BETA = 2, 0.9, 0.7

_QUESTION = re.compile(
    r"\b(?:best|better|worth|which|should\s+(?:i|we|you)|options?|choos\w+|decid\w+|pick|"
    r"prioriti[sz]e|strategy|what\s+(?:could|can|would)\s+(?:i|we|you)|"
    r"how\s+(?:can|could|would|should|do|might)\s+(?:i|we|you)|plan\s+(?:for|to))\b", re.I)
_TOLD = re.compile(
    r"^(?:(?:hey|ok|okay|now|so)[\s,]+)*(?:alfred[\s,]+)?(?:(?:can|could|would|will)\s+you\s+)?"
    r"(?:please\s+)?(?:use|ask|have|get|let)\s+(?:the|your|a)\s+quantum\s+"
    r"(?:computer|half|side|chip|machine|part)\b[\s,:]*(?:to|for|on|and)?\s*(?P<rest>.+)$",
    re.I | re.S)


# Any sign that he gave an amount, in figures or words. Not "one": "which one" is no limit.
_AMOUNT = re.compile(
    r"\d|\b(?:zero|two|three|four|five|six|seven|eight|nine|ten|eleven|twelve|"
    r"(?:thir|four|fif|six|seven|eigh|nine)teen|twenty|thirty|forty|fifty|sixty|seventy|"
    r"eighty|ninety|hundred|thousand|million|grand|dozen|half|couple|few|free|broke|"
    r"nothing|without\s+(?:spending|paying)|no\s+(?:money|budget|cash|cost))\b", re.I)


def told(message: str) -> str | None:
    """The question, when he was told outright to use the quantum computer."""
    match = _TOLD.match(message.strip())
    return match["rest"].strip() if match else None


def asks(message: str) -> bool:
    """Might this hold a choice? Only a first sieve: the model then says
    whether it really does."""
    return len(message.split()) >= 2 and _QUESTION.search(message) is not None


FRAME = """Recent conversation (reference only):
{recent}

The user says:
{message}

Does answering this come down to choosing between options: which of several
things to do, buy, make or try, or which approach would work best? Say false
for small talk, for a plain question of fact or a how-to, and for a job to
carry out on a computer (find, open, write, check or change something).

Return JSON only. If it does not: {{"choice": false}}
If it does:
{{"choice": true,
 "goal": what he wants, one short sentence that keeps his own conditions,
 "goal_chance": your honest percent chance (0 to 100) that the best plan fully reaches it, or null if there is no target to reach,
 "how_many": 1, the usual, when he wants the best one; 2 or 3 only when he asks for a mix or for several things,
 "limit": {{"amount": number, "unit": "$" or "hours" or similar}} if he gave one, else null,
 "options": 4 or 5 different real options (exactly the ones he named, if he named them), each
   {{"name": under 8 words, "cost": number in the limit's unit (0 if none),
     "payoff": 1 to 10, how good it is if it works,
     "chance": 1 to 100, percent chance it works,
     "why": under 15 words}},
 "clashes": [[name, name]] pairs that can't both be done, or [],
 "boosts": [[name, name]] pairs that help each other, or []}}

Leave out anything illegal, dishonest or against his conditions. Be realistic:
most ways to make a lot of money fast do not work, and their chance is low."""


def _number(value, low: float, high: float) -> float | None:
    if isinstance(value, bool):
        return None
    if isinstance(value, str):
        value = re.sub(r"[^\d.]", "", value)
    try:
        value = float(value)
    except (TypeError, ValueError):
        return None
    return min(high, max(low, value)) if math.isfinite(value) else None


def problem(raw, said: str) -> dict | None:
    """The model's framing, checked. None when there's no usable choice.
    `said` is what he said, with the recent conversation: a limit may be there."""
    if not isinstance(raw, dict) or raw.get("choice") is not True:
        return None
    limit = raw.get("limit") if isinstance(raw.get("limit"), dict) else {}
    amount = _number(limit.get("amount"), 0, 1e12)
    # A limit he never gave would quietly rule out good options.
    if amount is not None and not _AMOUNT.search(said):
        amount = None
    options, seen = [], set()
    for item in raw.get("options") if isinstance(raw.get("options"), list) else []:
        if not isinstance(item, dict):
            continue
        name = " ".join(str(item.get("name") or "").split())[:80]
        payoff, chance = _number(item.get("payoff"), 1, 10), _number(item.get("chance"), 1, 100)
        cost = _number(item.get("cost") or 0, 0, 1e12)
        if not name or name.casefold() in seen or None in (payoff, chance, cost):
            continue
        if amount is not None and cost > amount:
            continue  # can never fit; a qubit spent on it is wasted
        seen.add(name.casefold())
        options.append({"name": name, "cost": cost, "payoff": payoff, "chance": chance,
                        "why": " ".join(str(item.get("why") or "").split())[:160],
                        "score": round(payoff * chance / 100, 3)})
    options = options[:MAX_OPTIONS]
    if len(options) < 2:
        return None
    at = {o["name"].casefold(): i for i, o in enumerate(options)}

    def pairs(key: str) -> list[list[int]]:
        found = set()
        for pair in raw.get(key) if isinstance(raw.get(key), list) else []:
            if isinstance(pair, list) and len(pair) == 2:
                spots = {at.get(" ".join(str(n).split()).casefold()) for n in pair}
                if None not in spots and len(spots) == 2:
                    found.add(tuple(sorted(spots)))
        return [list(p) for p in sorted(found)]

    clashes = pairs("clashes")
    return {
        "goal": " ".join(str(raw.get("goal") or "the best option").split())[:300],
        "goal_chance": _number(raw.get("goal_chance"), 0, 100),
        "how_many": int(min(_number(raw.get("how_many"), 1, MAX_PICKS) or 1, len(options))),
        "limit": amount, "unit": str(limit.get("unit") or "")[:12] if amount is not None else "",
        "options": options, "clashes": clashes,
        "boosts": [p for p in pairs("boosts") if p not in clashes],
    }


# ---------------------------------------------------------------------------
# Scoring, and the ordinary check
# ---------------------------------------------------------------------------

def score(p: dict, mix: tuple[int, ...]) -> float | None:
    """How good a mix is, or None when it breaks a limit."""
    chosen = set(mix)
    if not 1 <= len(chosen) <= p["how_many"]:
        return None
    if p["limit"] is not None and sum(p["options"][i]["cost"] for i in chosen) > p["limit"] + 1e-9:
        return None
    if any(a in chosen and b in chosen for a, b in p["clashes"]):
        return None
    total = sum(p["options"][i]["score"] for i in chosen)
    for a, b in p["boosts"]:
        if a in chosen and b in chosen:
            total += BOOST * min(p["options"][a]["score"], p["options"][b]["score"])
    return round(total, 6)


def mixes(p: dict):
    return (m for k in range(1, p["how_many"] + 1)
            for m in combinations(range(len(p["options"])), k))


def best(p: dict) -> tuple[int, ...]:
    """The best mix, by trying them all."""
    return max((m for m in mixes(p) if score(p, m) is not None), key=lambda m: score(p, m))


# ---------------------------------------------------------------------------
# The quantum search
# ---------------------------------------------------------------------------

def _bits(p: dict, mix) -> int:
    """The measurement that stands for a mix. One answer: its number in the
    list, in binary. Several: a qubit for each option, 1 when it's in."""
    return mix[0] if p["how_many"] == 1 else sum(1 << i for i in mix)


def qubits(p: dict) -> int:
    n = len(p["options"])
    return (n - 1).bit_length() if p["how_many"] == 1 else n


def ising(p: dict) -> dict[tuple[int, ...], float]:
    """The choice as an energy for each qubit, pair or trio of qubits, scaled
    to spread 1. Good mixes that fit have low energy."""
    terms = _one(p) if p["how_many"] == 1 else _several(p)
    spread = math.sqrt(sum(w * w for w in terms.values())) or 1.0
    return {k: w / spread for k, w in terms.items() if abs(w) > 1e-9}


def _one(p: dict) -> dict[tuple[int, ...], float]:
    size, scores = 2 ** qubits(p), [o["score"] for o in p["options"]]
    energy = [-s for s in scores] + [0.0] * (size - len(scores))
    return {qs: sum(e * (-1) ** sum(x >> q & 1 for q in qs) for x, e in enumerate(energy)) / size
            for k in range(1, qubits(p) + 1) for qs in combinations(range(qubits(p)), k)}


def _several(p: dict) -> dict[tuple[int, ...], float]:
    n, options = len(p["options"]), p["options"]
    top = max(o["score"] for o in options)
    linear = [-o["score"] / top for o in options]
    pair = {c: 0.0 for c in combinations(range(n), 2)}

    def square(weights: list[float], target: float, strength: float) -> None:
        # strength * (sum of weights - target)^2, for 0/1 choices
        for i, w in enumerate(weights):
            linear[i] += strength * (w * w - 2 * target * w)
        for i, j in pair:
            pair[i, j] += strength * 2 * weights[i] * weights[j]

    square([1.0] * n, p["how_many"], COUNT_PENALTY)
    if p["limit"]:  # at a limit of zero only free options are left, so nothing to weigh
        share = [o["cost"] / p["limit"] for o in options]
        square(share, 1.0, OVER)
        for i, c in enumerate(share):
            linear[i] += UNDER * c
    for a, b in p["clashes"]:
        pair[a, b] += CLASH_PENALTY
    for a, b in p["boosts"]:
        pair[a, b] -= BOOST * min(options[a]["score"], options[b]["score"]) / top

    # 0/1 choices to spins: x = (1 - z) / 2
    terms = {(i,): -w / 2 for i, w in enumerate(linear)}
    for (a, b), w in pair.items():
        terms[a,] -= w / 4
        terms[b,] -= w / 4
        terms[a, b] = w / 4
    return terms


def circuit(p: dict):
    from qiskit import QuantumCircuit

    one, terms = p["how_many"] == 1, ising(p)
    layers, gamma, beta = (ONE_LAYERS, ONE_GAMMA, ONE_BETA) if one else (LAYERS, GAMMA, BETA)
    qc = QuantumCircuit(qubits(p))
    qc.h(range(qc.num_qubits))
    for layer in range(1, layers + 1):
        for qs, w in terms.items():
            angle = 2 * gamma * layer / layers * w
            if len(qs) == 2:
                qc.rzz(angle, *qs)
                continue
            for q in qs[:-1]:
                qc.cx(q, qs[-1])
            qc.rz(angle, qs[-1])
            for q in reversed(qs[:-1]):
                qc.cx(q, qs[-1])
        qc.rx(-2 * beta * (1 - (layer - 1) / layers), range(qc.num_qubits))
    qc.measure_all()
    return qc


def read(p: dict, counts: dict[str, int]) -> dict:
    """The quantum pick from the measurements, and how the check compares."""
    runs, spots = sum(counts.values()), 2 ** qubits(p)
    seen = {int(bits, 2): times for bits, times in counts.items()}
    fits = {m: seen[_bits(p, m)] for m in mixes(p)
            if score(p, m) is not None and seen.get(_bits(p, m))}
    if not fits:
        return {"quantum": None, "best": list(best(p)), "agrees": False, "runs": runs}
    pick = max(fits, key=lambda m: (fits[m], [-i for i in m]))
    top = best(p)
    often = sorted(fits, key=lambda m: -fits[m])[:4]
    return {"quantum": list(pick), "times": fits[pick], "runs": runs,
            "often": [[list(m), fits[m]] for m in often],
            "blind": round(runs / spots), "best": list(top),
            "agrees": score(p, pick) >= score(p, top) - 1e-6}


# ---------------------------------------------------------------------------
# Saying it
# ---------------------------------------------------------------------------

def names(p: dict, mix) -> str:
    return " + ".join(p["options"][i]["name"] for i in mix)


def receipt(p: dict, result: dict) -> str:
    """Written by code from the measurements, never by the model."""
    if not result["quantum"]:
        return ("The quantum search found no mix that fits, so I used an ordinary check's "
                f"pick: {names(p, result['best'])}.")
    said = (f"Quantum pick: {names(p, result['quantum'])} ({result['times']} of {result['runs']} "
            f"runs; blind guessing would land there about {result['blind']} times). ")
    if result["agrees"]:
        return said + "An ordinary check of every mix agrees it's the best."
    return (said + f"An ordinary check found a better one, so I used that: "
            f"{names(p, result['best'])}.")


def card(p: dict, used, result: dict | None) -> dict:
    """What his page draws under the reply: the options, what the quantum
    computer measured, and the check."""
    out = {"goal": p["goal"], "limit": p["limit"], "unit": p["unit"],
           "options": [{**{k: o[k] for k in ("name", "cost", "payoff", "chance")},
                        "used": i in used} for i, o in enumerate(p["options"])]}
    if result and result["quantum"]:
        out["measured"] = [{"mix": names(p, m), "times": t, "pick": m == result["quantum"]}
                           for m, t in result["often"]]
        out.update(runs=result["runs"], blind=result["blind"], agrees=result["agrees"],
                   best=names(p, result["best"]))
    return out


def finding(p: dict, mix, how: str) -> str:
    """What the model writes the answer from."""
    unit = p["unit"]

    def cost(o: dict) -> str:
        if p["limit"] is None:
            return ""
        return f", cost {unit}{o['cost']:g}" if unit == "$" else f", cost {o['cost']:g} {unit}"
    lines = [f"- {o['name']}: payoff {o['payoff']:g}/10, {o['chance']:g}% chance of working"
             f"{cost(o)}. {o['why']}" for o in p["options"]]
    odds = ""
    if p["goal_chance"] is not None:
        odds = (f"\nYour honest estimate that even the best plan fully reaches this: "
                f"{p['goal_chance']:g}%. Say that figure plainly near the start. If it is low, "
                "say what he could realistically expect instead.")
    return (f"He has a choice to make: {p['goal']}\nThe options, with your own estimates "
            "(guesses, not facts; nothing was looked up):\n" + "\n".join(lines) +
            f"\nThe pick, already settled ({how}): {names(p, mix)}.{odds}\n"
            "Answer from this pick: name it, say why it beats the others, and if he asked how "
            "to do something, give the concrete steps in order, inside his limit. This is a "
            "plan only: nothing has been bought, sent, signed up for or started, and don't "
            "offer it as certain. Don't recite the figures or explain how the pick was made; "
            "that is shown under your reply.")
