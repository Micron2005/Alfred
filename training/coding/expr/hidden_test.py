from solution import evaluate

CASES = [
    ("1 + 2 * 3", 7), ("(1+2)*3", 9), ("2^3^2", 512), ("-2^2", -4), ("2^-1", 0.5),
    ("(-2)^2", 4), ("10/4", 2.5), ("7 - 3 - 2", 2), ("8/2/2", 2), (" 3.5 * .5 ", 1.75),
    ("--2", 2), ("-(1+2)*-3", 9), ("2*-3", -6), ("1-(-1)", 2), ("((((3))))", 3),
    ("2^2*3", 12), ("2*3^2", 18), ("-3^2^0", -3), ("+4", 4), ("1+-+-1", 2),
    ("100", 100), ("0.25 + 0.75", 1), ("2^0.5^2", 2 ** 0.25), ("6/3*2", 4), ("2 ^ 10 - 24", 1000),
]
BAD = ["", "   ", "1 +", "(1+2", "1+2)", "1 2", "1..2", "1.2.3", "2 * * 3", "abc", "1/0",
       "1/(2-2)", "()", "3(2)", ".", "+", "2^", "(*1)", "1 + 2 $ 3"]


def test_values():
    for text, want in CASES:
        got = evaluate(text)
        assert abs(got - want) < 1e-9, f"evaluate({text!r}) gave {got}, expected {want}"


def test_returns_float():
    assert isinstance(evaluate("2"), float), "always return a float"
    assert isinstance(evaluate("6/3"), float), "always return a float"


def test_errors():
    for text in BAD:
        try:
            got = evaluate(text)
        except ValueError:
            continue
        except Exception as exc:
            raise AssertionError(f"evaluate({text!r}) raised {type(exc).__name__}, should raise ValueError")
        raise AssertionError(f"evaluate({text!r}) returned {got}, should raise ValueError")


def test_long_chain():
    assert evaluate("+".join(["1"] * 5000)) == 5000, "a long sum of 5000 ones"
    assert evaluate("(" * 40 + "2" + ")" * 40) == 2, "forty nested parentheses"
