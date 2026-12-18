import re as real_re
import time

import solution
from solution import full_match

CASES = [
    ("abc", ["abc", "ab", "abcd", ""]),
    ("a.c", ["abc", "axc", "ac", "abbc"]),
    ("ab*c", ["ac", "abc", "abbbbc", "adc"]),
    ("ab+c", ["ac", "abc", "abbbc"]),
    ("colou?r", ["color", "colour", "colouur"]),
    ("cat|dog", ["cat", "dog", "catdog", "ca"]),
    ("(ab)+", ["ab", "abab", "aba", ""]),
    ("(a|b)*c", ["c", "abababc", "abca", "ac"]),
    ("[abc]+", ["abcabc", "abd", ""]),
    ("[a-z0-9]*x", ["abc9x", "x", "ABx"]),
    ("[^0-9]+", ["abc", "ab1", ""]),
    ("a\\.b", ["a.b", "axb"]),
    ("\\(\\*\\)", ["(*)", "*"]),
    ("a\\\\b", ["a\\b", "ab"]),
    ("(x(y|z)?)+w", ["xw", "xyxzxw", "xyzw", "w"]),
    ("((a|b)(c|d))*", ["", "acbd", "adbc", "ab"]),
    (".*end", ["the end", "end", "ending"]),
    ("h(e|a)l+o?", ["hello", "hal", "hallllo", "hlo"]),
    ("[a-c][^a-c]?", ["a", "ad", "ab", "d"]),
    ("", ["", "a"]),
    ("(a*)*b", ["b", "aab", "aaa"]),
    ("a|b|c|", ["a", "c", "", "d"]),
]
BAD = ["(", "a)", "(ab", "[abc", "*a", "a\\", "+", "a|*", "(?a)", "(*)", "a(|+)"]


def test_no_re_module():
    source = open(solution.__file__, encoding="utf-8").read()
    assert not real_re.search(r"^\s*(import\s+re\b|from\s+re\s+import)", source, real_re.M), \
        "you may not use the re module"


def test_matches_like_a_real_engine():
    for pattern, texts in CASES:
        for text in texts:
            want = real_re.fullmatch(pattern, text) is not None
            got = full_match(pattern, text)
            assert got is want, f"full_match({pattern!r}, {text!r}) gave {got}, expected {want}"


def test_malformed_patterns_raise():
    for pattern in BAD:
        try:
            full_match(pattern, "a")
        except ValueError:
            continue
        except Exception as exc:
            raise AssertionError(f"full_match({pattern!r}, 'a') raised {type(exc).__name__}, should raise ValueError")
        raise AssertionError(f"full_match({pattern!r}, 'a') should raise ValueError for a malformed pattern")


def test_no_exponential_blowup():
    for pattern, text in [("(a*)*b", "a" * 30), ("(a|aa)*c", "a" * 40), ("(a?)*a*a*a*a*b", "a" * 30)]:
        began = time.time()
        assert full_match(pattern, text) is False, f"{pattern!r} must not match {len(text)} a's"
        took = time.time() - began
        assert took < 1.0, f"full_match({pattern!r}, 'a' * {len(text)}) took {took:.2f} s"
