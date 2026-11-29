import re


def speakable(text: str) -> str:
    """What Alfred says aloud is not identical to what he prints.

    Code blocks are unreadable as speech; markdown furniture is noise. The
    screen keeps the full reply — this is only the spoken rendition.
    """
    out = text
    n_blocks = len(re.findall(r"```", out)) // 2
    out = re.sub(r"```.*?```", " The code is on screen. ", out, flags=re.DOTALL)
    out = re.sub(r"`([^`]*)`", r"\1", out)
    out = re.sub(r"^#+\s*", "", out, flags=re.MULTILINE)
    out = re.sub(r"[*_]{1,3}([^*_]+)[*_]{1,3}", r"\1", out)
    out = re.sub(r"\[([^\]]+)\]\([^)]+\)", r"\1", out)
    out = re.sub(r"^\s*[-•]\s*", "", out, flags=re.MULTILINE)
    out = re.sub(r"file://\S+", "a file on disk", out)
    out = re.sub(r"\s+", " ", out).strip()
    if n_blocks > 1:
        out = out.replace(" The code is on screen. ", " ", n_blocks - 1)
    return out


def split_spoken(reply: str) -> tuple[str, str]:
    lines = reply.splitlines()
    marker = None
    in_fence = False
    for i, line in enumerate(lines):
        stripped = line.strip()
        if stripped.startswith("```"):
            in_fence = not in_fence
            continue
        if not in_fence and stripped == "---":
            marker = i
            break
    if marker is None:
        return reply, speakable(reply)

    head = "\n".join(lines[:marker])
    tail_lines = lines[marker + 1:]
    while tail_lines and not tail_lines[0].strip():
        tail_lines.pop(0)
    tail = "\n".join(tail_lines)
    full_reply = head.rstrip() + "\n\n" + tail
    if head.strip():
        return full_reply, speakable(head)

    spoken = speakable(tail)
    sentences = re.split(r"(?<=[.!?]) ", spoken)
    return full_reply, " ".join(sentences[:2])
