"""Rank complete, byte-bounded caller and callee excerpts for guided research."""

import re
from math import log2

_NUMBER = re.compile(r"(?<![\w.])-?\d+(?:\.\d+)?(?!\w)")
_QUOTED = re.compile(r"""(["'\x60])([^\n]{1,64}?)\1|«([^»\n]{1,64})»""")
_CONDITIONS = (
    (
        r"\b(?:пуст\w*|empty)\b",
        r"\b(?:empty|is_?empty)\b|(?:==+|<=)\s*0\b|''|\"\"|\[\]",
    ),
    (r"\b(?:нул[ьяею]\w*|нол[ьяею]\w*|zero)\b", r"\b(?:0|zero)\b"),
    (r"\b(?:отрицательн\w*|negative)\b", r"<\s*0\b|\bnegative\b"),
    (
        r"\b(?:отсутств\w*|нет|missing|nil|null|none|undefined)\b",
        r"\b(?:absent|missing|none|nil|null|undefined)\b",
    ),
    (
        r"\b(?:ошиб\w*|исключени\w*|error|exception)\b",
        r"\b(?:err|error|raise|throw|except|catch|panic|exception)\b",
    ),
    (r"\b(?:false|лож\w*)\b", r"\bfalse\b"),
    (r"\b(?:true|истин\w*)\b", r"\btrue\b"),
    (r"\b(?:не\s+рав\w*|not\s+equal|is\s+not)\b|!=", r"!=|\bis\s+not\b"),
)


def features(query, terms, tokenize):
    """Keep condition signals local to packing, including numbers skipped by search."""
    query = query[:8192].casefold().replace("−", "-")
    weights = dict(terms)
    for number in _NUMBER.findall(query)[:16]:
        weights["#" + number] = 1.5
    literals = {a or b for _, a, b in _QUOTED.findall(query)[:16]}
    literals.update(re.findall(r"\\[rnt]", query))
    patterns = {}
    for literal in sorted(literals):
        if _NUMBER.fullmatch(literal) or literal in ("false", "true"):
            continue
        pattern = re.escape(literal)
        if not any(ch.isalnum() for ch in literal):
            pattern = """["'\x60]""" + pattern + """["'\x60]"""
        elif literal.isidentifier():
            pattern = r"(?<!\w)" + pattern + r"(?!\w)"
        patterns["=" + literal] = re.compile(pattern)
        weights["=" + literal] = 2.0
    for n, (question, code) in enumerate(_CONDITIONS):
        if re.search(question, query):
            key = "?" + str(n)
            patterns[key] = re.compile(code)
            weights[key] = 1.0

    def matches(text):
        yield from tokenize(text)
        lower = text.casefold()
        for number in _NUMBER.findall(lower):
            yield "#" + number
        for key, pattern in patterns.items():
            if pattern.search(lower):
                yield key

    return weights, matches


def prior(pair, ranks):
    """Prefer a high-ranked caller. Charge extra for displacing the first hit."""
    i, j = (ranks[e["symbol_id"]] for e in pair)
    cost = 2.0 + 0.2 * log2(max(i, j)) + (0.75 if min(i, j) > 1 else 0)
    return 3.0 / i + 1.5 / j - cost


def score(pair, ranks, weights, matches):
    """Count each question clue once across both visible excerpts.

    Bound the bonus by the weight of the top caller so a long snippet
    cannot win simply by repeating vocabulary.
    """
    covered = set()
    for piece in pair:
        for line in piece["text"].split("\n"):
            if line.lstrip().startswith(("#", "//", "*")):
                continue
            covered.update(word for word in matches(line) if word in weights)
    weight = sum(weights[k] for k in sorted(covered))
    return prior(pair, ranks) + min(3.0, weight * 0.5)
