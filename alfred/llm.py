"""Model access. Stdlib only, so it runs anywhere including the Pi.

Two providers, chosen per-call-site by config:

    ollama  — local, via Ollama's HTTP API
    openai  — any OpenAI-compatible endpoint (hosted, LM Studio, llama.cpp
              server, OpenRouter, vLLM)

This split exists because of a specific constraint: an 8GB card fits a 7B
model, and a 7B model is a weak planner. Alfred's core can point at a hosted
endpoint for planning and synthesis while every worker stays local — the
inference layout becomes a config decision instead of an architectural one.

The system prompt is the asymmetry that keeps there being one Alfred:

    Alfred core -> persona.md, memory, speaks to the user
    Worker      -> WORKER_SYSTEM, no memory, returns an artifact
"""

from __future__ import annotations

import asyncio
import json
import re
import os
import time
import urllib.error
import urllib.request

WORKER_SYSTEM = (
    "You are a task executor inside an automated pipeline. You have no name, "
    "no persona and no memory of anything outside this task. Do not greet, "
    "apologise, editorialise, or address a user. Return only the requested "
    "artifact. If the task is impossible with the given inputs, say exactly "
    "what is missing in one sentence."
)


# Tokens written and seconds spent writing them, per (server, model), from
# Ollama's own counters. Lets Alfred show how fast he really is.
_written: dict[tuple[str, str], list[float]] = {}


def _count(url: str, model: str, data: dict) -> None:
    if data.get("eval_count") and data.get("eval_duration"):
        total = _written.setdefault((url.split("/api/")[0], model), [0, 0.0])
        total[0] += data["eval_count"]
        total[1] += data["eval_duration"] / 1e9


def written(cfg: dict, model: str | None = None) -> tuple[int, float]:
    """(tokens, seconds) so far for `model`, the settings' own by default."""
    total = _written.get((ollama_base(cfg), model or cfg.get("model", "")), (0, 0.0))
    return int(total[0]), total[1]


def _post(url: str, payload: dict, timeout: int, headers: dict) -> dict:
    req = urllib.request.Request(
        url, data=json.dumps(payload).encode(),
        headers={"Content-Type": "application/json", **headers},
    )
    with urllib.request.urlopen(req, timeout=timeout) as resp:
        return json.loads(resp.read())


def _keep_alive(value):
    """Ollama takes a number of seconds or a duration like "30m"; a bare
    number written as text ("-1", the natural way to put it in a settings
    file) is refused with 400 Bad Request. Send it as a number."""
    if isinstance(value, str) and re.fullmatch(r"\s*-?\d+\s*", value):
        return int(value)
    return value


def _ollama(prompt, system, model, cfg, timeout, json_mode, images=None):
    options = {"temperature": 0.1 if json_mode else 0.7}
    # num_ctx and num_predict, when set, cap context and output length. On an
    # 8GB card a smaller context is markedly faster and rarely a real limit
    # for conversation; they are configurable so heavy tasks can raise them.
    if cfg.get("num_ctx"):
        options["num_ctx"] = cfg["num_ctx"]
    if cfg.get("num_predict"):
        options["num_predict"] = cfg["num_predict"]
    if cfg.get("seed") is not None:
        options["seed"] = cfg["seed"]
    payload = {
        "model": model, "prompt": prompt, "system": system, "stream": False,
        "options": options,
        # keep_alive: hold the model in VRAM between messages so a paused
        # conversation does not pay a full reload on the next word. The
        # single biggest latency win on a local box. Pinned ("-1") by default:
        # after a 30-minute unload the next "hello" paid a reload plus a full
        # reread of the persona (about 50 s on the Zenbook's processor).
        # "30m" or "0" to let it go.
        "keep_alive": _keep_alive(cfg.get("keep_alive", -1)),
    }
    if cfg.get("think") is not None:
        payload["think"] = cfg["think"]  # only for models that can think first
    if images:
        payload["images"] = images  # base64 strings; needs a vision model
    if json_mode:
        payload["format"] = "json"
    url = cfg.get("ollama_url", "http://127.0.0.1:11434") + "/api/generate"
    return url, payload, {}, lambda d: d.get("response", "")


def _openai(prompt, system, model, cfg, timeout, json_mode, images=None):
    user_content = prompt
    if images:
        user_content = [{"type": "text", "text": prompt}] + [
            {"type": "image_url",
             "image_url": {"url": f"data:image/png;base64,{b64}"}}
            for b64 in images
        ]
    payload = {
        "model": model,
        "messages": [{"role": "system", "content": system},
                     {"role": "user", "content": user_content}],
        "temperature": 0.1 if json_mode else 0.7,
        "max_tokens": cfg.get("max_tokens", 4096),
    }
    if json_mode:
        payload["response_format"] = {"type": "json_object"}
    key = os.environ.get(cfg.get("api_key_env", "ALFRED_API_KEY"), "")
    url = cfg.get("api_base", "https://api.openai.com/v1") + "/chat/completions"
    headers = {"Authorization": f"Bearer {key}"} if key else {}
    return url, payload, headers, lambda d: d["choices"][0]["message"]["content"]


PROVIDERS = {"ollama": _ollama, "openai": _openai}

# How long to wait for Ollama to answer a cheap "which models do you have?"
# before a generate call. A generate can legitimately take minutes on CPU; a
# server that cannot list its models in a few seconds is not going to answer,
# and the owner deserves to hear that instead of watching Alfred look frozen.
OLLAMA_CHECK_TIMEOUT_S = 4
_READY_TTL_S = 30
_ready: dict[tuple[str, str], float] = {}


class ModelUnavailable(RuntimeError):
    """The model server is not answering, or lacks the configured model."""


def ollama_base(cfg: dict) -> str:
    return (cfg.get("ollama_url") or "http://127.0.0.1:11434").rstrip("/")


def ollama_models(base: str, timeout: float = OLLAMA_CHECK_TIMEOUT_S) -> list[str]:
    """Installed model names at `base`; raises ModelUnavailable if Ollama
    does not answer within `timeout` seconds."""
    try:
        with urllib.request.urlopen(base + "/api/tags", timeout=timeout) as resp:
            data = json.loads(resp.read())
    except (urllib.error.URLError, OSError, ValueError) as exc:
        reason = getattr(exc, "reason", exc)
        raise ModelUnavailable(
            f"Ollama isn't answering at {base} ({reason}). Start Ollama, or "
            "point ollama_url in your config at the one that is running."
        ) from exc
    return [m.get("name", "") for m in data.get("models", []) if m.get("name")]


def has_model(installed: list[str], model: str) -> bool:
    """Ollama reports `llama3.2-vision:latest` for a model pulled as
    `llama3.2-vision`; treat the two spellings as the same model."""
    want = model if ":" in model else model + ":latest"
    return any((name if ":" in name else name + ":latest") == want for name in installed)


def missing_model_message(model: str, base: str, installed: list[str]) -> str:
    have = ", ".join(installed) if installed else "none"
    return (f"Model {model!r} isn't installed in Ollama at {base}. Installed: "
            f"{have}. Set `model` in your config to one of those, or run "
            f"`ollama pull {model}` yourself (Alfred never downloads models).")


def _ensure_ollama_ready(cfg: dict, model: str) -> None:
    base = ollama_base(cfg)
    key = (base, model)
    if time.monotonic() - _ready.get(key, -_READY_TTL_S) < _READY_TTL_S:
        return
    timeout = float(cfg.get("ollama_check_timeout_s", OLLAMA_CHECK_TIMEOUT_S))
    installed = ollama_models(base, timeout)
    if not has_model(installed, model):
        raise ModelUnavailable(missing_model_message(model, base, installed))
    _ready[key] = time.monotonic()


def vision_model(cfg: dict) -> str:
    """Which model gets the pictures. Ollama needs a dedicated one; a hosted
    chat model usually takes images itself, so it is the fallback there."""
    explicit = (cfg.get("worker", {}).get("vision_model")
                or cfg.get("core", {}).get("vision_model"))
    if explicit:
        return explicit
    core = cfg.get("core", {})
    if core.get("provider", "ollama") == "openai":
        return core.get("model", "gpt-4o-mini")
    return "llava:7b"


async def complete(
    prompt: str, cfg: dict, system: str = WORKER_SYSTEM,
    model: str | None = None, timeout: int = 300, json_mode: bool = False,
    section: str = "core", images: list[str] | None = None,
) -> str:
    """`section` selects which config block supplies the provider settings, so
    a worker can use local Ollama while the core calls somewhere else."""
    settings = cfg.get(section) or cfg.get("core", {})
    provider = settings.get("provider", "ollama")
    build = PROVIDERS.get(provider)
    if build is None:
        raise ValueError(f"unknown provider {provider!r}")

    chosen = model or settings.get("model", "qwen2.5:7b")
    url, payload, headers, extract = build(
        prompt, system, chosen, settings, timeout, json_mode, images=images
    )
    if provider == "ollama":
        await asyncio.to_thread(_ensure_ollama_ready, settings, chosen)
    try:
        data = await asyncio.to_thread(_post, url, payload, timeout, headers)
    except urllib.error.HTTPError as exc:
        raise RuntimeError(f"{provider} returned {exc.code}: {exc.read()[:300]!r}") from exc
    except urllib.error.URLError as exc:
        if isinstance(exc.reason, TimeoutError):
            raise ModelUnavailable(
                f"{provider} at {url} didn't answer within {timeout}s") from exc
        raise RuntimeError(f"{provider} unreachable at {url}: {exc}") from exc
    except TimeoutError as exc:
        _ready.clear()  # check again next time rather than trust a stale yes
        raise ModelUnavailable(
            f"{provider} at {url} didn't answer within {timeout}s") from exc
    if provider == "ollama":
        _count(url, chosen, data)
    return (extract(data) or "").strip()


def _stream_ollama(url, payload, timeout, on_text) -> tuple[str, bool]:
    """Read Ollama's reply as it is written. `on_text` gets each new piece
    and returns False to stop (the owner talked over him): closing the
    connection makes Ollama stop writing. Returns (text, finished)."""
    payload = dict(payload, stream=True)
    req = urllib.request.Request(
        url, data=json.dumps(payload).encode(),
        headers={"Content-Type": "application/json"},
    )
    parts: list[str] = []
    with urllib.request.urlopen(req, timeout=timeout) as resp:
        for line in resp:
            if not line.strip():
                continue
            data = json.loads(line)
            if data.get("error"):
                raise RuntimeError(f"ollama: {data['error']}")
            piece = data.get("response", "")
            if piece:
                parts.append(piece)
                if on_text(piece) is False:
                    return "".join(parts), False
            if data.get("done"):
                _count(url, payload.get("model", ""), data)
                break
    return "".join(parts), True


async def stream(
    prompt: str, cfg: dict, on_text, system: str = WORKER_SYSTEM,
    timeout: int = 300, section: str = "core",
) -> tuple[str, bool]:
    """Like complete(), but hands each piece of the reply to `on_text` (from
    a worker thread) as the model writes it, so speaking can start with the
    first sentence. Providers other than Ollama answer in one piece.
    Returns (text, finished): finished is False when on_text stopped it."""
    settings = cfg.get(section) or cfg.get("core", {})
    if settings.get("provider", "ollama") != "ollama":
        text = await complete(prompt, cfg, system=system, timeout=timeout, section=section)
        on_text(text)
        return text, True
    chosen = settings.get("model", "qwen2.5:7b")
    url, payload, _headers, _extract = _ollama(
        prompt, system, chosen, settings, timeout, False)
    await asyncio.to_thread(_ensure_ollama_ready, settings, chosen)
    try:
        text, finished = await asyncio.to_thread(
            _stream_ollama, url, payload, timeout, on_text)
    except urllib.error.HTTPError as exc:
        raise RuntimeError(f"ollama returned {exc.code}: {exc.read()[:300]!r}") from exc
    except urllib.error.URLError as exc:
        if isinstance(exc.reason, TimeoutError):
            raise ModelUnavailable(f"ollama at {url} didn't answer within {timeout}s") from exc
        raise RuntimeError(f"ollama unreachable at {url}: {exc}") from exc
    except TimeoutError as exc:
        _ready.clear()
        raise ModelUnavailable(f"ollama at {url} didn't answer within {timeout}s") from exc
    return text.strip(), finished


async def warm(cfg: dict, system: str, section: str = "core",
               prompt: str = "Hello.") -> float:
    """Load the model and read `system` and the start of the next prompt
    into Ollama's prompt cache, so the next real reply only reads what's
    new. One token out; under a second when already cached. Returns the
    seconds it took."""
    settings = cfg.get(section) or cfg.get("core", {})
    if settings.get("provider", "ollama") != "ollama":
        return 0.0
    model = settings.get("model", "qwen2.5:7b")
    url, payload, headers, _extract = _ollama(
        prompt, system, model, settings, 600, False)
    payload["options"]["num_predict"] = 1
    started = time.monotonic()
    await asyncio.to_thread(_post, url, payload, 600, headers)
    return time.monotonic() - started


async def complete_json(prompt: str, cfg: dict, system: str = WORKER_SYSTEM, **kw):
    raw = await complete(prompt, cfg, system=system, json_mode=True, **kw)
    raw = raw.strip().removeprefix("```json").removeprefix("```").removesuffix("```").strip()
    return json.loads(raw)
