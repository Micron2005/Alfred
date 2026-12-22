"""Is the hybrid ready, and how much faster is the rented GPU?

    python check_hybrid.py                                  # ready or not
    python check_hybrid.py --compare configs/desktop.toml   # race the PC's own model

Reads and measures only; it never sends a quantum job. Speeds come from
Ollama's own counters for the same three questions, so they are the model's
speed, not Alfred's whole reply.
"""

from __future__ import annotations

import argparse
import json
import time
import urllib.request

from alfred import doctor, llm
from alfred.config import load

QUESTIONS = [
    "Explain in about 100 words why a suspension bridge stays up.",
    "Give me a dry, witty 80-word excuse for being late to dinner.",
    "Plan a two-hour evening for tidying a messy workshop, step by step.",
]


def _call(url: str, payload: dict | None = None, timeout: float = 300) -> dict:
    data = json.dumps(payload).encode() if payload is not None else None
    req = urllib.request.Request(url, data=data, headers={"Content-Type": "application/json"})
    with urllib.request.urlopen(req, timeout=timeout) as resp:
        return json.loads(resp.read())


def wait_for(base: str, seconds: float) -> None:
    deadline = time.monotonic() + seconds
    while time.monotonic() < deadline:
        try:
            llm.ollama_models(base, 3)
            return
        except llm.ModelUnavailable:
            time.sleep(1)


def on_gpu(base: str, model: str) -> doctor.Check:
    """Is all of the model on the GPU? Partly on the processor is what makes a
    big model crawl."""
    loaded = {m.get("name"): m for m in _call(base + "/api/ps", timeout=10).get("models", [])}
    entry = loaded.get(model) or loaded.get(model + ":latest")
    if not entry or not entry.get("size"):
        return doctor.Check("gpu", doctor.WARN, f"{model} isn't loaded, so I can't tell")
    share = entry.get("size_vram", 0) / entry["size"]
    detail = f"{share:.0%} of {model} is on the GPU ({entry['size'] / 1e9:.0f} GB)"
    return doctor.Check("gpu", doctor.OK if share > 0.99 else doctor.FAIL, detail)


def speed(core: dict, questions=QUESTIONS) -> dict:
    """Average words-per-second (tokens) and wait before the first word."""
    base, tokens, writing, first = llm.ollama_base(core), 0, 0.0, 0.0
    options = {"num_predict": 200, "temperature": 0.7}
    if core.get("num_ctx"):
        options["num_ctx"] = core["num_ctx"]

    def ask(question: str) -> dict:
        return _call(base + "/api/generate", {
            "model": core["model"], "prompt": question, "stream": False,
            "keep_alive": -1, "options": options})

    ask("Hi")  # loading the model isn't what's being measured
    for question in questions:
        got = ask(question)
        tokens += got["eval_count"]
        writing += got["eval_duration"] / 1e9
        first += got.get("prompt_eval_duration", 0) / 1e9
    return {"model": core["model"], "tokens_per_s": tokens / writing,
            "first_s": first / len(questions)}


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--config", default="configs/hybrid.toml")
    ap.add_argument("--wait", type=float, default=0, help="seconds to wait for the tunnel")
    ap.add_argument("--compare", metavar="CONFIG", help="also time this config's model")
    args = ap.parse_args(argv)

    cfg = load(args.config)
    core = cfg["core"]
    base = llm.ollama_base(core)
    if args.wait:
        wait_for(base, args.wait)
    checks = [*doctor.check_ollama(cfg), *doctor.check_quantum(cfg)]
    fast = None
    if not any(c.status == doctor.FAIL for c in checks if c.name in ("ollama", "model")):
        fast = speed(core)
        checks.append(on_gpu(base, core["model"]))
        checks.append(doctor.Check("speed", doctor.OK, _said(fast)))
    print(doctor.report(checks))
    if args.compare and fast:
        home = speed(load(args.compare)["core"])
        print(f"\nThis PC:    {_said(home)}\nRented GPU: {_said(fast)}")
    failed = any(c.status == doctor.FAIL for c in checks)
    print("\nNot ready yet." if failed else "\nReady.")
    return 1 if failed else 0


def _said(result: dict) -> str:
    return (f"{result['model']}: {result['tokens_per_s']:.1f} tokens a second, "
            f"first word after {result['first_s']:.1f} s")


if __name__ == "__main__":
    raise SystemExit(main())
