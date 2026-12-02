"""Spell checking for the message box, done by Alfred himself so it works in
any window the panel runs in (no browser spell checker needed).

Uses pyspellchecker's English word list locally; nothing leaves the machine.
"""
from __future__ import annotations

import importlib.util
import re
import threading

_WORD = re.compile(r"[^\W\d_]+(?:['\u2019][^\W\d_]+)*")
_MAX_TEXT = 4000
_lock = threading.Lock()
_checker = None


def available() -> bool:
    return importlib.util.find_spec("spellchecker") is not None


def _get():
    global _checker
    with _lock:
        if _checker is None:
            from spellchecker import SpellChecker
            _checker = SpellChecker()
        return _checker


def _utf16_len(s: str) -> int:
    return len(s.encode("utf-16-le")) // 2


def check(text: str, own_words: set[str] | frozenset[str] = frozenset(),
          limit: int = 5) -> list[dict]:
    """Misspelled words in ``text`` with up to ``limit`` suggestions, most
    common first. ``start``/``end`` are UTF-16 offsets, which is how the
    panel's JavaScript indexes the text (an emoji counts as two)."""
    sc = _get()
    out: list[dict] = []
    for m in _WORD.finditer(text[:_MAX_TEXT]):
        word = m.group(0)
        low = word.lower().replace("\u2019", "'")
        if len(word) < 2 or low in own_words or not low.isascii():
            continue                               # café, names: English list can't judge
        if word.isupper() and len(word) <= 5:      # acronyms: GPU, ESP, NATS
            continue
        if low in sc or (low.endswith("'s")
                         and (low[:-2] in sc or low[:-2] in own_words)):
            continue
        cands = sorted(sc.candidates(low) or (),
                       key=lambda c: (-sc.word_usage_frequency(c), c))
        cands = [c for c in cands if c != low][:limit]
        if word[0].isupper():
            cands = [c[:1].upper() + c[1:] for c in cands]
        if "\u2019" in word:
            cands = [c.replace("'", "\u2019") for c in cands]
        start = _utf16_len(text[:m.start()])
        out.append({"word": word, "start": start, "end": start + _utf16_len(word),
                    "suggestions": cands})
    return out
