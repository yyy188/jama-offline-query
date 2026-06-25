"""Boolean keyword expression parser for the search surface.

A tiny boolean mini-language over keywords: AND / OR / NOT + parentheses, e.g.
    (upload or download) and (encrypt or compress) and not deprecated

Operators are case-insensitive words (and/or/not) OR symbols (& && | || !);
full-width parens （） are accepted; commas separate terms. Adjacent terms with no
operator mean AND; a quoted phrase ("answer call") is ONE term.

The SAME parsed AST drives:
  * the FTS5 leg (native AND/OR/NOT)        -> bool_to_fts
  * the LIKE leg (nested SQL)               -> bool_to_like
  * the vector leg's seed terms             -> bool_terms

Parsing is best-effort: a malformed expression raises ValueError and the caller
falls back to a flat keyword list.
"""

_TOK_LP, _TOK_RP, _TOK_AND, _TOK_OR, _TOK_NOT, _TOK_TERM = "LP", "RP", "AND", "OR", "NOT", "TERM"


def _tokenize(s):
    """Tokenize a boolean expression string into (kind, value) pairs."""
    s = (s or "").replace("（", "(").replace("）", ")")
    toks, i, n = [], 0, len(s)
    while i < n:
        c = s[i]
        if c.isspace() or c == ",":
            i += 1
        elif c == "(":
            toks.append((_TOK_LP, None)); i += 1
        elif c == ")":
            toks.append((_TOK_RP, None)); i += 1
        elif c == '"':                                  # quoted phrase = one TERM
            j = s.find('"', i + 1)
            if j < 0:
                j = n
            toks.append((_TOK_TERM, s[i + 1:j])); i = j + 1
        elif c == "&":
            toks.append((_TOK_AND, None)); i += 2 if s[i:i + 2] == "&&" else 1
        elif c == "|":
            toks.append((_TOK_OR, None)); i += 2 if s[i:i + 2] == "||" else 1
        elif c == "!":
            toks.append((_TOK_NOT, None)); i += 1
        else:                                           # bare word: term or word-operator
            j = i
            while j < n and not s[j].isspace() and s[j] not in '(),&|!"':
                j += 1
            w, lw = s[i:j], s[i:j].lower()
            toks.append((_TOK_AND, None) if lw == "and" else
                        (_TOK_OR, None) if lw == "or" else
                        (_TOK_NOT, None) if lw == "not" else
                        (_TOK_TERM, w))
            i = j
    return toks


def parse(s):
    """Parse a boolean keyword expression into an AST:
       ('AND'|'OR', [children]) | ('NOT', child) | ('TERM', word).
    Raises ValueError on malformed input (caller falls back to a flat keyword list)."""
    toks = _tokenize(s)
    if not toks:
        raise ValueError("empty expression")
    pos = [0]
    depth = [0]
    _MAX_DEPTH = 64  # guard against pathological nesting -> RecursionError (not caught by callers)

    def peek():
        return toks[pos[0]][0] if pos[0] < len(toks) else None

    def take():
        t = toks[pos[0]]; pos[0] += 1; return t

    def p_or():
        nodes = [p_and()]
        while peek() == _TOK_OR:
            take(); nodes.append(p_and())
        return ("OR", nodes) if len(nodes) > 1 else nodes[0]

    def p_and():
        nodes = [p_not()]
        while peek() in (_TOK_AND, _TOK_NOT, _TOK_TERM, _TOK_LP):  # explicit AND or implicit adjacency
            if peek() == _TOK_AND:
                take()
            nodes.append(p_not())
        return ("AND", nodes) if len(nodes) > 1 else nodes[0]

    def p_not():
        if peek() == _TOK_NOT:
            take(); return ("NOT", p_not())
        return p_atom()

    def p_atom():
        t = peek()
        if t == _TOK_LP:
            depth[0] += 1
            if depth[0] > _MAX_DEPTH:
                raise ValueError(f"expression nested too deep (max {_MAX_DEPTH})")
            take(); node = p_or()
            if peek() != _TOK_RP:
                raise ValueError("unbalanced parenthesis")
            take(); depth[0] -= 1; return node
        if t == _TOK_TERM:
            return ("TERM", take()[1])
        raise ValueError(f"unexpected token {t}")

    tree = p_or()
    if pos[0] != len(toks):
        raise ValueError("trailing tokens")
    return tree


def to_fts(node):
    """Compile the AST to an FTS5 MATCH string. FTS5 has no UNARY NOT, so NOT is
    only emitted as the right side of an AND (X NOT Y); a NOT that can't be placed
    raises ValueError -> the FTS leg is dropped (LIKE + vector still run)."""
    typ = node[0]
    if typ == "TERM":
        return '"' + node[1].replace('"', '""') + '"'
    if typ == "OR":
        return "(" + " OR ".join(to_fts(c) for c in node[1]) + ")"
    if typ == "AND":
        pos = [c for c in node[1] if c[0] != "NOT"]
        neg = [c[1] for c in node[1] if c[0] == "NOT"]
        if not pos:
            raise ValueError("FTS needs at least one positive term in an AND")
        expr = "(" + " AND ".join(to_fts(c) for c in pos) + ")"
        for ng in neg:
            expr += " NOT " + to_fts(ng)
        return expr
    raise ValueError("NOT not expressible in FTS at this position")  # bare/top-level NOT


def to_like(node, col):
    """Compile the AST to a SQL boolean over `col LIKE '%term%' ESCAPE '\'`
    (full AND/OR/NOT + parens). Backslash, %, and _ in a term are escaped so they
    match literally (e.g. '100%' matches the literal string, not 'any prefix')."""
    typ = node[0]
    if typ == "TERM":
        esc = node[1].replace("\\", "\\\\").replace("%", "\\%").replace("_", "\\_")
        esc = esc.replace("'", "''")  # SQL string-literal quoting
        return f"{col} LIKE '%{esc}%' ESCAPE '\\'"
    if typ == "OR":
        return "(" + " OR ".join(to_like(c, col) for c in node[1]) + ")"
    if typ == "AND":
        return "(" + " AND ".join(to_like(c, col) for c in node[1]) + ")"
    if typ == "NOT":
        return "(NOT " + to_like(node[1], col) + ")"
    raise ValueError("bad node")


def terms(node, positive_only=True):
    """Leaf terms of the AST; skips NOT-negated terms when positive_only
    (used to seed the vector leg, which can't honour boolean logic)."""
    t = node[0]
    if t == "TERM":
        return [node[1]]
    if t == "NOT":
        return [] if positive_only else terms(node[1], positive_only)
    return [x for c in node[1] for x in terms(c, positive_only)]


def from_keywords(keywords, match):
    """Build a flat AST from a comma keyword list + match mode (any=OR, all=AND).
    Returns None if no keywords."""
    if not keywords:
        return None
    leaves = [("TERM", k) for k in keywords]
    if len(leaves) == 1:
        return leaves[0]
    return ("AND" if match == "all" else "OR", leaves)
