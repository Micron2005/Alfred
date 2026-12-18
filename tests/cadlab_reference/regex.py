"""Thompson NFA: parse to a tree, build states, simulate with sets."""

SPECIAL = set("().*+?|[]\\")


def _parse(p):
    i = 0

    def alt():
        nonlocal i
        branches = [seq()]
        while i < len(p) and p[i] == "|":
            i += 1
            branches.append(seq())
        return ("alt", branches) if len(branches) > 1 else branches[0]

    def seq():
        nonlocal i
        items = []
        while i < len(p) and p[i] not in "|)":
            items.append(quant())
        return ("seq", items)

    def quant():
        nonlocal i
        node = atom()
        while i < len(p) and p[i] in "*+?":
            node = (p[i], node)
            i += 1
        return node

    def atom():
        nonlocal i
        ch = p[i]
        if ch in "*+?":
            raise ValueError("quantifier with nothing before it")
        if ch == "(":
            i += 1
            node = alt()
            if i >= len(p) or p[i] != ")":
                raise ValueError("unbalanced (")
            i += 1
            return node
        if ch == "]":
            raise ValueError("unbalanced ]")
        if ch == "[":
            i += 1
            neg = i < len(p) and p[i] == "^"
            if neg:
                i += 1
            parts = []
            while i < len(p) and p[i] != "]":
                c = p[i]
                if c == "\\":
                    if i + 1 >= len(p):
                        raise ValueError("trailing backslash")
                    c = p[i + 1]
                    i += 1
                if i + 2 < len(p) and p[i + 1] == "-" and p[i + 2] != "]":
                    parts.append((c, p[i + 2]))
                    i += 3
                else:
                    parts.append((c, c))
                    i += 1
            if i >= len(p):
                raise ValueError("unbalanced [")
            i += 1
            return ("class", neg, parts)
        if ch == "\\":
            if i + 1 >= len(p):
                raise ValueError("trailing backslash")
            i += 2
            return ("lit", p[i - 1])
        i += 1
        return ("any",) if ch == "." else ("lit", ch)

    tree = alt()
    if i != len(p):
        raise ValueError("unbalanced )")
    return tree


def _build(tree):
    # states: list of (kind, data, out1, out2); kind: 'eps', 'char', 'end'
    states = []

    def new(kind, data=None):
        states.append([kind, data, None, None])
        return len(states) - 1

    def frag(node):
        """returns (start, list of dangling (state, slot))"""
        kind = node[0]
        if kind in ("lit", "any", "class"):
            s = new("char", node)
            return s, [(s, 2)]
        if kind == "seq":
            if not node[1]:
                s = new("eps")
                return s, [(s, 2)]
            start, outs = frag(node[1][0])
            for child in node[1][1:]:
                cs, couts = frag(child)
                for st, slot in outs:
                    states[st][slot] = cs
                outs = couts
            return start, outs
        if kind == "alt":
            s = new("eps")
            outs = []
            prev = s
            starts = [frag(b) for b in node[1]]
            # chain of eps splits
            states[s][2] = starts[0][0]
            for st, o in starts[1:]:
                split = new("eps")
                states[prev][3] = split
                states[split][2] = st
                prev = split
            for st, o in starts:
                outs += o
            return s, outs
        child = node[1]
        cs, couts = frag(child)
        s = new("eps")
        if kind == "*":
            states[s][2] = cs
            for st, slot in couts:
                states[st][slot] = s
            return s, [(s, 3)]
        if kind == "+":
            states[s][2] = cs
            for st, slot in couts:
                states[st][slot] = s
            return cs, [(s, 3)]
        if kind == "?":
            states[s][2] = cs
            return s, couts + [(s, 3)]
        raise ValueError(kind)

    start, outs = frag(tree)
    end = new("end")
    for st, slot in outs:
        states[st][slot] = end
    return states, start


def _matches(node, ch):
    if node[0] == "any":
        return True
    if node[0] == "lit":
        return node[1] == ch
    _, neg, parts = node
    hit = any(a <= ch <= b for a, b in parts)
    return hit != neg


def full_match(pattern, text):
    states, start = _build(_parse(pattern))

    def closure(seeds):
        seen, stack = set(), list(seeds)
        while stack:
            s = stack.pop()
            if s is None or s in seen:
                continue
            seen.add(s)
            if states[s][0] == "eps":
                stack.append(states[s][2])
                stack.append(states[s][3])
        return seen

    current = closure([start])
    for ch in text:
        nxt = [states[s][2] for s in current if states[s][0] == "char" and _matches(states[s][1], ch)]
        current = closure(nxt)
        if not current:
            return False
    return any(states[s][0] == "end" for s in current)
