import re


# A path on its own line may hold spaces; inside a sentence only a Windows
# path's folders may, since a drive letter shows where it starts.
_PATH_LINE = re.compile(
    r"^([ \t]*(?:[^/\\\n]*:[ \t]+)?)(?![^\n]*\S[ \t]+(?:~|[A-Za-z]:)?[\\/][^\n]*[\\/])"
    r"(?:~|[A-Za-z]:)?[\\/][^\n]*[\\/]([^\\/\n]*\.\w{1,8})"
    r"(\s+\(on [^)\n]+\))?[ \t]*$", re.MULTILINE)
_PATH_INLINE = re.compile(
    r"(?<![\w:/\\.~])(?:"
    r"[A-Za-z]:[\\/](?:[^\\/\n:*?\"<>|]+[\\/])*"
    r"|~[\\/](?:[^\s\\/:]+[\\/])*"
    r"|/(?:[^\s\\/:]+/)+)"
    r"([^\s\\/:*?\"<>|,;)\]]*\w)[\\/]?")


def _name_only(match: re.Match) -> str:
    return match.group(1).replace("_", " ")


def speak_file_names(text: str) -> str:
    """File names in place of whole paths, which nobody wants read aloud."""
    text = _PATH_LINE.sub(
        lambda m: m.group(1) + m.group(2).replace("_", " ") + (m.group(3) or ""), text)
    return _PATH_INLINE.sub(_name_only, text)


def speakable(text: str) -> str:
    """What Alfred says aloud is not identical to what he prints.

    Code blocks are unreadable as speech; markdown furniture is noise. The
    screen keeps the full reply — this is only the spoken rendition.
    """
    out = text
    n_blocks = len(re.findall(r"```", out)) // 2
    out = re.sub(r"```.*?```", " The code is on screen. ", out, flags=re.DOTALL)
    out = re.sub(r"`([^`]*)`", r"\1", out)
    out = speak_file_names(out)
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


# The end of a spoken sentence: . ! ? or … (with any closing quote or
# bracket) followed by a space or a new line. "0.4 mm" and "e.g." in the
# middle of a word are not ends.
_SENTENCE_END = re.compile(r"[.!?…]+[\"'’”)\]]*(?=\s)|\n")


class SentenceFeed:
    """Turns a reply, piece by piece as the model writes it, into whole
    sentences for the voice, so he can start speaking with the first one.

    `emit(sentence)` is called for each; when it returns False (the owner
    talked over him) feed() returns False too, and the model is stopped.
    Speaking stops at a line holding only --- (what follows is for the
    screen) or at code, which is never read aloud."""

    def __init__(self, emit):
        self.emit = emit
        self.buffer = ""
        self.started = False
        self.quoted = False
        self.done = False
        self.spoken: list[str] = []

    def feed(self, piece: str) -> bool:
        if self.done:
            return True
        self.buffer += piece
        while not self.done:
            match = _SENTENCE_END.search(self.buffer)
            if match is None:
                return True
            sentence, self.buffer = self.buffer[:match.end()], self.buffer[match.end():]
            if self._say(sentence) is False:
                return False
        return True

    def close(self) -> None:
        """The reply is complete: say whatever is left."""
        if not self.done and self.buffer.strip():
            rest = self.buffer
            if self.quoted:
                rest = rest.rstrip().rstrip('"”')
            self._say(rest)
        self.buffer = ""
        self.done = True

    def _say(self, sentence: str) -> bool:
        line = sentence.strip()
        if line == "---":
            self.done = True
            return True
        if line.startswith("```"):
            self.done = True
            return self._emit("The code is on screen.")
        if not self.started:
            stripped = line.lstrip('"“')
            self.quoted = stripped != line
            line = stripped
        text = speakable(line)
        if not re.search(r"\w", text):
            return True
        self.started = True
        return self._emit(text)

    def _emit(self, text: str) -> bool:
        self.spoken.append(text)
        return self.emit(text) is not False
