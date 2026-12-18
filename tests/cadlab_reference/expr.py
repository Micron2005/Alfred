def _tokens(s):
    out, i = [], 0
    while i < len(s):
        ch = s[i]
        if ch.isspace():
            i += 1
        elif ch.isdigit() or ch == ".":
            j = i
            while j < len(s) and (s[j].isdigit() or s[j] == "."):
                j += 1
            try:
                out.append(("num", float(s[i:j])))
            except ValueError:
                raise ValueError(f"bad number {s[i:j]!r}")
            i = j
        elif ch in "+-*/^()":
            out.append((ch, None))
            i += 1
        else:
            raise ValueError(f"unknown character {ch!r}")
    return out


def evaluate(expression):
    toks = _tokens(expression)
    pos = 0

    def peek():
        return toks[pos][0] if pos < len(toks) else None

    def take():
        nonlocal pos
        pos += 1
        return toks[pos - 1]

    def expr():
        v = term()
        while peek() in ("+", "-"):
            op = take()[0]
            r = term()
            v = v + r if op == "+" else v - r
        return v

    def term():
        v = unary()
        while peek() in ("*", "/"):
            op = take()[0]
            r = unary()
            if op == "*":
                v = v * r
            else:
                if r == 0:
                    raise ValueError("division by zero")
                v = v / r
        return v

    def unary():
        if peek() in ("+", "-"):
            op = take()[0]
            v = unary()
            return -v if op == "-" else v
        return power()

    def power():
        base = atom()
        if peek() == "^":
            take()
            return float(base ** unary())
        return base

    def atom():
        t = peek()
        if t == "num":
            return take()[1]
        if t == "(":
            take()
            v = expr()
            if peek() != ")":
                raise ValueError("missing )")
            take()
            return v
        raise ValueError(f"unexpected {t!r}")

    if not toks:
        raise ValueError("empty")
    v = expr()
    if pos != len(toks):
        raise ValueError(f"unexpected {peek()!r}")
    return float(v)
