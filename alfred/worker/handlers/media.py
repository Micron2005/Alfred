"""Alfred's eyes. Images, video, and files he inspects so you need not open them.

Honest scope, stated up front: a home-lab 7B setup does not "watch a movie"
the way a person does. What it genuinely does:

    vision.describe  looks at an image with a local vision model
    media.video      samples frames evenly across a video, looks at them
                     together, and transcribes the audio track — then answers
                     from both. A faithful gist, not a frame-by-frame viewing.
    media.inspect    what IS this file: type, size, and a safe text preview,
                     without you having to open it in anything.

Vision needs a vision-capable model pulled once on the machine running these:
    ollama pull llava:7b        (~4.7GB; moondream is a 1.7GB lighter option)
The main qwen2.5 model has no eyes; this one is loaded on demand.
"""

from __future__ import annotations

import asyncio
import base64
import html
import importlib.util
import json
import math
import re
import shutil
import tempfile
from pathlib import Path

from alfred import llm
from alfred.contracts import Task, TaskResult
from alfred.worker.handlers import fail, handler, ok

IMAGE_EXTS = {".png", ".jpg", ".jpeg", ".webp", ".gif", ".bmp"}
VIDEO_EXTS = {".mp4", ".mov", ".mkv", ".webm", ".avi", ".m4v"}
MAX_IMAGE_MB = 20
MAX_FRAMES = 6

VISION_SYSTEM = (
    llm.WORKER_SYSTEM
    + " Describe only what is actually visible. If asked a question the image "
    "cannot answer, say so rather than guessing."
)


def _vision_model(cfg: dict) -> str:
    return llm.vision_model(cfg)


def _local_watch_cfg(cfg: dict) -> dict:
    core = cfg.get("core") or {}
    worker = cfg.get("worker") or {}
    local_core = {
        "provider": "ollama",
        "ollama_url": (
            worker.get("ollama_url")
            or core.get("ollama_url")
            or "http://127.0.0.1:11434"
        ),
        "model": worker.get("watch_model") or (
            core.get("model")
            if core.get("provider") == "ollama"
            else "qwen2.5:7b"
        ),
    }
    for key in ("keep_alive", "num_ctx", "num_predict"):
        if key in core:
            local_core[key] = core[key]

    local = dict(cfg)
    local["core"] = local_core
    local["worker"] = {
        **worker,
        "vision_model": (
            worker.get("vision_model")
            or core.get("vision_model")
            or "llava:7b"
        ),
    }
    return local


def _b64(path: Path) -> str:
    return base64.b64encode(path.read_bytes()).decode()


@handler("vision.describe")
async def vision_describe(task: Task, cfg: dict) -> TaskResult:
    path = Path(str(task.inputs.get("path", ""))).expanduser()
    if not path.is_file():
        return fail(task, f"no such image: {path}")
    if path.suffix.lower() not in IMAGE_EXTS:
        return fail(task, f"{path.suffix} is not an image type I can look at")
    if path.stat().st_size > MAX_IMAGE_MB * 1024 * 1024:
        return fail(task, f"image over {MAX_IMAGE_MB}MB")

    question = task.inputs.get("question") or task.prompt or "Describe this image."
    try:
        answer = await llm.complete(
            f"{question}\n\nBe specific and concrete. Under 200 words.",
            cfg, system=VISION_SYSTEM, images=[_b64(path)],
            model=_vision_model(cfg), timeout=180,
        )
    except Exception as exc:
        return fail(
            task,
            f"vision model failed: {exc} — is it pulled? "
            f"ollama pull {_vision_model(cfg)}",
        )
    return ok(task, summary=answer, data={"file": path.name, "model": _vision_model(cfg)})


async def _ffprobe_duration(path: Path) -> float:
    proc = await asyncio.create_subprocess_exec(
        "ffprobe", "-v", "quiet", "-print_format", "json", "-show_format", str(path),
        stdout=asyncio.subprocess.PIPE, stderr=asyncio.subprocess.DEVNULL,
    )
    raw, _ = await proc.communicate()
    try:
        return float(json.loads(raw)["format"]["duration"])
    except Exception:
        return 0.0


@handler("media.video")
async def media_video(task: Task, cfg: dict) -> TaskResult:
    """Sample frames across the whole video + transcribe the audio, then
    answer from both. The honest version of "Alfred watched it"."""
    if shutil.which("ffmpeg") is None:
        return fail(task, "ffmpeg not installed (sudo apt install ffmpeg)")
    path = Path(str(task.inputs.get("path", ""))).expanduser()
    if not path.is_file():
        return fail(task, f"no such video: {path}")
    if path.suffix.lower() not in VIDEO_EXTS:
        return fail(task, f"{path.suffix} is not a video type I can watch")

    duration = await _ffprobe_duration(path)
    n_frames = min(int(task.inputs.get("frames", 5)), MAX_FRAMES)
    question = task.inputs.get("question") or task.prompt or "What happens in this video?"

    with tempfile.TemporaryDirectory() as tmp:
        tmpdir = Path(tmp)
        # frames spread evenly across the runtime, not just the opening seconds
        stamps = [duration * (i + 0.5) / n_frames for i in range(n_frames)] if duration \
                 else [i * 2.0 for i in range(n_frames)]
        frames: list[str] = []
        for i, ts in enumerate(stamps):
            out = tmpdir / f"f{i}.jpg"
            proc = await asyncio.create_subprocess_exec(
                "ffmpeg", "-ss", f"{ts:.2f}", "-i", str(path), "-frames:v", "1",
                "-vf", "scale=640:-1", "-y", str(out),
                stdout=asyncio.subprocess.DEVNULL, stderr=asyncio.subprocess.DEVNULL,
            )
            await proc.communicate()
            if out.exists() and out.stat().st_size > 0:
                frames.append(_b64(out))
        if not frames:
            return fail(task, "could not extract a single frame; is the file a real video?")

        # audio track -> transcript, when the ears are installed
        transcript, transcript_note = "", ""
        wav = tmpdir / "audio.wav"
        proc = await asyncio.create_subprocess_exec(
            "ffmpeg", "-i", str(path), "-vn", "-ac", "1", "-ar", "16000", "-y", str(wav),
            stdout=asyncio.subprocess.DEVNULL, stderr=asyncio.subprocess.DEVNULL,
        )
        await proc.communicate()
        if wav.exists() and wav.stat().st_size > 1000:
            try:
                from alfred.voice import transcribe_file
                transcript = await asyncio.to_thread(transcribe_file, str(wav))
                transcript = transcript[:4000]
            except ImportError:
                transcript_note = "audio present but not transcribed (pip install faster-whisper)"
            except Exception as exc:
                transcript_note = f"audio transcription failed: {exc}"

        prompt = (
            f"These {len(frames)} images are frames sampled evenly across a "
            f"{duration:.0f}-second video, in order.\n"
            + (f"The audio says: \"{transcript}\"\n" if transcript else "")
            + f"\nQuestion: {question}\n"
            "Answer from the frames and audio together. Say what happens in "
            "sequence. If something cannot be determined from these samples, "
            "say so. Under 250 words."
        )
        try:
            answer = await llm.complete(
                prompt, cfg, system=VISION_SYSTEM, images=frames,
                model=_vision_model(cfg), timeout=300,
            )
        except Exception as exc:
            return fail(task, f"vision model failed: {exc} — "
                              f"ollama pull {_vision_model(cfg)}")

    summary = answer + (f"\n\n({transcript_note})" if transcript_note else "")
    return ok(task, summary=summary, data={
        "file": path.name, "duration_s": round(duration, 1),
        "frames_used": len(frames), "audio_transcribed": bool(transcript),
    })


_SRT_TIME = re.compile(
    r"(\d+):(\d{2}):(\d{2})[,.](\d{1,3})\s*-->\s*"
    r"(\d+):(\d{2}):(\d{2})[,.](\d{1,3})"
)


def _srt_seconds(match: re.Match, offset: int = 0) -> float:
    hours, minutes, seconds, millis = (
        int(match.group(offset + i)) for i in range(1, 5))
    return hours * 3600 + minutes * 60 + seconds + millis / 1000


def _parse_srt(text: str) -> list[tuple[float, float, str]]:
    cues = []
    for block in re.split(r"\r?\n\s*\r?\n", text.strip()):
        lines = block.splitlines()
        for index, line in enumerate(lines):
            match = _SRT_TIME.search(line)
            if not match:
                continue
            start = _srt_seconds(match)
            end = _srt_seconds(match, 4)
            dialogue = " ".join(part.strip() for part in lines[index + 1:]
                                if part.strip())
            dialogue = html.unescape(re.sub(r"<[^>]*>", "", dialogue))
            if dialogue:
                cues.append((start, end, dialogue))
            break
    return cues


def _dialogue_for_window(
    cues: list[tuple[float, float, str]],
    start_s: float,
    end_s: float,
    limit: int = 3000,
) -> str:
    text = " ".join(
        dialogue for cue_start, cue_end, dialogue in cues
        if cue_end > start_s and cue_start < end_s
    )
    return text[:limit]


def _watch_segments(duration_s: float) -> list[tuple[float, float]]:
    count = min(12, max(1, math.ceil(max(0.0, duration_s) / 600)))
    return [
        (duration_s * index / count, duration_s * (index + 1) / count)
        for index in range(count)
    ]


async def _extract_watch_frame(path: Path, stamp: float, output: Path) -> bool:
    proc = await asyncio.create_subprocess_exec(
        "ffmpeg", "-ss", f"{stamp:.3f}", "-i", str(path), "-frames:v", "1",
        "-vf", "scale=640:-1", "-y", str(output),
        stdout=asyncio.subprocess.DEVNULL, stderr=asyncio.subprocess.DEVNULL,
    )
    await proc.communicate()
    return proc.returncode == 0 and output.is_file() and output.stat().st_size > 0


async def _extract_watch_audio(
    path: Path, start_s: float, duration_s: float, output: Path,
) -> bool:
    proc = await asyncio.create_subprocess_exec(
        "ffmpeg", "-ss", f"{start_s:.3f}", "-i", str(path), "-t",
        f"{duration_s:.3f}", "-vn", "-ac", "1", "-ar", "16000", "-y",
        str(output), stdout=asyncio.subprocess.DEVNULL,
        stderr=asyncio.subprocess.DEVNULL,
    )
    await proc.communicate()
    return proc.returncode == 0 and output.is_file() and output.stat().st_size > 0


def _subtitle_path(path: Path) -> Path | None:
    for candidate in (path.with_suffix(".srt"),
                     path.with_suffix(".en.srt")):
        if candidate.is_file():
            return candidate
    return None


@handler("media.watch")
async def media_watch(task: Task, cfg: dict) -> TaskResult:
    """Watch a video in short, ordered sections and synthesize a considered take."""
    if shutil.which("ffmpeg") is None:
        return fail(task, "ffmpeg not installed (sudo apt install ffmpeg)")
    path = Path(str(task.inputs.get("path", ""))).expanduser()
    if not path.is_file():
        return fail(task, f"no such video: {path}")
    if path.suffix.lower() not in VIDEO_EXTS:
        return fail(task, f"{path.suffix} is not a video type I can watch")

    watch_cfg = _local_watch_cfg(cfg)
    watch_vision_model = watch_cfg["worker"]["vision_model"]

    try:
        duration = await _ffprobe_duration(path)
    except Exception as exc:
        return fail(task, f"could not read video duration: {exc}")
    if duration <= 0:
        return fail(task, "could not read a positive video duration")

    windows = _watch_segments(duration)
    title = str(task.inputs.get("title") or path.stem)
    subtitle = _subtitle_path(path)
    cues = _parse_srt(subtitle.read_text(errors="replace")) if subtitle else []
    has_whisper = (
        subtitle is None and importlib.util.find_spec("faster_whisper") is not None
    )
    dialogue_kind = "subtitles" if subtitle else "transcribed" if has_whisper else "none"
    segment_notes = []
    successful_segments = 0

    with tempfile.TemporaryDirectory() as temporary:
        tmpdir = Path(temporary)
        for index, (start_s, end_s) in enumerate(windows):
            segment_dialogue = _dialogue_for_window(
                cues, start_s, end_s) if subtitle else ""
            if has_whisper:
                audio = tmpdir / f"segment-{index}.wav"
                try:
                    extracted = await _extract_watch_audio(
                        path, start_s, end_s - start_s, audio)
                    if extracted:
                        from alfred.voice import transcribe_file
                        segment_dialogue = await asyncio.to_thread(
                            transcribe_file, str(audio))
                        segment_dialogue = segment_dialogue[:3000]
                except Exception:
                    segment_dialogue = ""

            frames = []
            segment_length = end_s - start_s
            for frame_index in range(3):
                stamp = start_s + segment_length * (frame_index + 1) / 4
                output = tmpdir / f"segment-{index}-frame-{frame_index}.jpg"
                try:
                    if await _extract_watch_frame(path, stamp, output):
                        frames.append(_b64(output))
                except Exception:
                    continue

            if not frames:
                segment_notes.append(
                    f"Minutes {start_s / 60:.1f}–{end_s / 60:.1f}: "
                    "(could not see this part)")
                continue

            prompt = (
                f"These frames and lines come from minutes {start_s / 60:.1f}–"
                f"{end_s / 60:.1f} of a film/video, in order.\n"
                + (f"Dialogue: {segment_dialogue}\n"
                   if segment_dialogue else "")
                + ("audio not transcribed (pip install faster-whisper)\n"
                   if dialogue_kind == "none" else "")
                + "Describe what happens in this part of the story: who is "
                "involved, what they want, what changes, and the mood. Under "
                "120 words. Say so if it is unclear."
            )
            try:
                note = await llm.complete(
                    prompt, watch_cfg, system=VISION_SYSTEM, images=frames,
                    model=watch_vision_model, timeout=300,
                )
            except Exception:
                note = "(could not see this part)"
            else:
                successful_segments += 1
            segment_notes.append(
                f"Minutes {start_s / 60:.1f}–{end_s / 60:.1f}: {note}")

    if successful_segments == 0:
        return fail(task, "could not see any part of the video")

    synthesis_prompt = (
        f"Title: {title}\n\nOrdered notes from watching the video:\n"
        + "\n".join(segment_notes)
        + "\n\nReturn JSON with these fields: title (string), summary (the "
        "story in under 150 words), emotional_core (what it is really about "
        "and why it moves people, under 80 words), take (your own honest "
        "opinion as his friend who watched it with him: what worked, what didn't, what stayed with "
        "you as understanding; do not claim to have felt emotions), and lessons "
        "(up to 3 short lessons or ideas worth keeping)."
    )
    try:
        synthesis = await llm.complete_json(
            synthesis_prompt, watch_cfg, system=llm.WORKER_SYSTEM)
    except Exception as exc:
        return fail(task, f"could not synthesize the video notes: {exc}")

    data = {
        "title": str(synthesis.get("title") or title),
        "summary": str(synthesis.get("summary") or ""),
        "emotional_core": str(synthesis.get("emotional_core") or ""),
        "take": str(synthesis.get("take") or ""),
        "lessons": synthesis.get("lessons", []),
        "segments": len(windows),
        "dialogue": dialogue_kind,
        "duration_s": duration,
    }
    return ok(task, summary=data["take"], data=data)


@handler("media.inspect")
async def media_inspect(task: Task, cfg: dict) -> TaskResult:
    """What is this file, without opening it in anything."""
    path = Path(str(task.inputs.get("path", ""))).expanduser()
    if not path.is_file():
        return fail(task, f"no such file: {path}")

    size = path.stat().st_size
    kind = ""
    if shutil.which("file"):
        proc = await asyncio.create_subprocess_exec(
            "file", "-b", str(path), stdout=asyncio.subprocess.PIPE,
            stderr=asyncio.subprocess.DEVNULL,
        )
        raw, _ = await proc.communicate()
        kind = raw.decode(errors="replace").strip()

    head = path.read_bytes()[:4096]
    printable = sum(1 for b in head if 32 <= b < 127 or b in (9, 10, 13))
    is_texty = head and printable / len(head) > 0.85
    preview = head.decode(errors="replace")[:600] if is_texty else ""

    summary = f"{path.name}: {size/1024:.0f} KB, {kind or path.suffix or 'unknown type'}."
    if preview:
        summary += f" Begins:\n{preview}"
    else:
        summary += " Binary content; no text preview."
    return ok(task, summary=summary, data={
        "file": path.name, "bytes": size, "kind": kind, "texty": is_texty,
    })
