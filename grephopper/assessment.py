"""Flag narrow condition gaps in the excerpts actually shown to the reader."""

import re
import tokenize
from io import StringIO

from .pair_rank import _QUOTED, features

# Preserve both operands. Seeing the threshold elsewhere, or a test of another
# variable, says nothing about a particular comparison.
_OPERAND = r"(-?[0-9]{1,16}(?:\.[0-9]{1,16})?|[A-Z_][A-Z_0-9]{0,47})"
_COMPARISON = re.compile(
    rf"(?<![\w.]){_OPERAND}\s*(==|!=|<=|>=|<|>)\s*{_OPERAND}(?!\w|\.\d)",
    re.I,
)
_OPERATORS = frozenset("+-*/%@&|^~<>=!")
_INVERSE = {"==": "!=", "!=": "==", "<": ">=", ">=": "<", ">": "<=", "<=": ">"}
_REVERSED = {"==": "==", "!=": "!=", "<": ">", ">=": "<=", ">": "<", "<=": ">="}
_KEYWORDS = {"true", "false", "null", "none", "nil"}
_GUARD = re.compile(r"^([ \t]*)(?:if|elif)\b([^:{;]+)([:{])\s*(.*)")
# Each alternative captures only the object actually tested. In particular,
# the name of a collection on the left of an emptiness test is not its contents.
_LOOKUP = r"[\w.]*\b(?:r?find|(?:last_?)?index(?:_?of)?)\(([^()]*)\)"
_GUARD_OPERAND = re.compile(
    rf"(?:{_LOOKUP}\s*(?:={{2,3}}|>=)\s*0|0\s*(?:={{2,3}}|<=)\s*{_LOOKUP})"
    r"|(?:[\w.]+\.)?(is_?(?:duplicate|empty|negative))\([^()]*\)"
    r"|(?:[\w.]+\.)?contains?\(([^()]*)\)"
    r"|[\w.]+(?:\[\w+\])?\s*((?:={2,3}|\bis\b)\s*"
    r"""(?:['"](?:\\[rnt]| )?['"]|\[\]|nil|null|none|undefined))"""
    r"""|(['"](?:\\[rnt]| )['"])\s+in\s+[\w.]+"""
    r"|[\w.]+(\s*<\s*0|\.(?:length|len|size)(?:\(\))?\s*(?:={2,3}|<=)\s*0)",
    re.I,
)
_COUNTER_UPDATE = re.compile(r"\w+\s*(?:\+\+|--|[+-]=\s*\d+)\s*;?")
_RETURN_REQUEST = re.compile(
    r"\b(?:return(?:s|ed|ing)?|(?:верн[еёу]\w*|возвращ\w*)(?:\s+ли(?:\s+[\w.]+)?)?)\b\s*",
    re.I,
)
_RETURN_VALUE = re.compile(r"""return\s+(["'])([\w .-]{1,64})\1\s*;?\s*\}?\s*""")
_OUTCOME = re.compile(
    r"(?P<reject>raise\b|throw\b|(?:return\s+)?(?:reject|deny|Err)\s*\()"
    r"|(?P<allow>(?:return\s+)?(?:accept|allow)\s*\()"
    r"|(?P<skip>continue\b|(?:ignore|skip)\s*\()"
)
_ACTION = re.compile(
    r"\b(?:(?P<reject>reject\w*|forbid\w*|disallow\w*|den(?:y|ies|ied)|"
    r"отклон\w*|запре\w*|отверг\w*)"
    r"|(?P<allow>allow\w*|accept\w*|разреш\w*|допуск\w*|принима\w*)"
    r"|(?P<skip>ignor\w*|skip\w*|игнорир\w*))\b",
    re.I,
)
_NEGATION = re.compile(
    r"\b(?:not|never|no|cannot|without|не|нет|без|никогда)\b|n['’]t\b|!", re.I
)
_INSTEAD = re.compile(r"\b(?:instead\s+of|rather\s+than|вместо|а\s+не)\b", re.I)
# A natural-language action needs a specific object. The second pattern covers
# alternative source spellings of that object, including escaped characters.
_OBJECTS = (
    (
        r"new[ _-]?lines?|line[ _-]?breaks?|crlf|cr\s*(?:[/&]|and|or|и|или)\s*lf|"
        r"(?:перенос|перевод|разрыв|нов)\w*\s+строк\w*",
        r"\\[rn]",
    ),
    (r"tabs?|табуляц\w*", r"\\t"),
    (r"spaces?|пробел\w*", r"""['"] ['"]"""),
    (r"duplicates?|дубликат\w*", r"\bis_?duplicate\b"),
    (
        r"empty|пуст\w*",
        r"""\bis_?empty\b|={2,3}\s*(?:''|""|\[\])"""
        r"|(?:\blen\s*\([^()\n]+\)|\.(?:length|len|size)(?:\(\))?)"
        r"\s*(?:={2,3}|<=)\s*0(?!\w|\.\d)",
    ),
    (r"negative|отрицательн\w*", r"(?<!<)<\s*0(?!\w|\.\d)"),
    (r"null|none|nil|undefined", r"\b(?:null|none|nil|undefined)\b"),
)


def _action(text):
    # "Reject instead of skipping" specifies a direction. "Reject or skip"
    # leaves it open, as do clauses with multiple or negated alternatives.
    main, *alternatives = _INSTEAD.split(text)
    if len(alternatives) > 1 or _NEGATION.search(main):
        return None
    actions = {match.lastgroup for match in _ACTION.finditer(main)}
    if alternatives:
        other = alternatives[0]
        excluded = {match.lastgroup for match in _ACTION.finditer(other)}
        if len(excluded) != 1 or excluded & actions or _NEGATION.search(other):
            return None
    if len(actions) == 1:
        return actions.pop()


def _short(text, size=26):
    """Keep warnings small even for multibyte literals and long identifiers."""
    return text if len(text) <= size else text[: size - 1] + "…"


def _observation_lines(text, path):
    """Hide multiline examples without moving guards or losing line comments."""
    python = path.endswith((".py", ".pyi"))
    if (python or not path) and any(s in text for s in ('"""', "'''", "\\\n")):
        lines = text.split("\n")
        try:
            for token in tokenize.generate_tokens(StringIO(text).readline):
                start, end = token.start[0], token.end[0]
                if start < end:
                    lines[start:end] = [""] * (end - start)
        except (tokenize.TokenError, SyntaxError):
            # The excerpt may begin or end inside a string.
            return []
        return lines
    delimiters = ("`", '"', "/*", "*/")
    if not python and any(s in text for s in delimiters):
        from . import go_symbols, index

        if path.endswith(".rs"):
            # The Rust mask also erases real line comments and guard operands.
            # Use it only to tell whether each line starts inside a literal or
            # block comment. A final masked marker means a truncated fragment.
            marked = ";" + text.replace("\n", "\n;") + "\n;"
            starts = index._rust_code(marked).split("\n")
            if starts.pop() != ";":
                return []
            return [
                line if start.startswith(";") else ""
                for line, start in zip(text.split("\n"), starts)
            ]
        lexer = go_symbols.MASK if path.endswith(".go") else index._MASK
        if '"""' in text:
            lexer = re.compile('""".*?"""|' + lexer.pattern, lexer.flags)
        remaining = lexer.sub(" ", text)
        if any(s in remaining for s in delimiters):
            return []  # Unpaired delimiter outside comments and quoted values.

        def hide_multiline(match):
            value = match[0]
            if value.startswith("/*"):
                # Keep marked documentation, never a bare example guard.
                return "\n".join(
                    line if line.lstrip().startswith(("/*", "*")) else ""
                    for line in value.split("\n")
                )
            if "\n" in value:
                return "\n" * value.count("\n") + "..."
            return value

        text = lexer.sub(hide_multiline, text)
    return text.split("\n")


def _observations(evidence, read):
    """Stay within one visible guard and its outcome, or a single comment."""
    masked = {}
    for index, item in enumerate(evidence):
        # A clipped line could have lost a negation, comment prefix or quote.
        if "column_start" in item or "column_end" in item:
            continue
        if read is None:
            lines = _observation_lines(item["text"], item.get("path", ""))
        else:
            # Quotes or comment delimiters can lie entirely outside the
            # excerpt. Lex the cached file, then only inspect visible lines.
            key = item["repo"], item["path"]
            if key not in masked:
                masked[key] = _observation_lines("\n".join(read(item)[1]), item["path"])
            lines = masked[key][item["start"] - 1 : item["end"]]
        for offset, line in enumerate(lines):
            number = item["start"] + offset
            if line.lstrip().startswith(("//", "#", "/*", "*")):
                for clause in re.split(r"[.;,?!]", line):
                    yield index, number, clause, None, None
                continue
            match = _GUARD.match(line)
            if not match:
                continue
            indent, guard, opening, body = match.groups()
            statement = number
            if not body:
                # Skips often advance a counter before continuing. Never look
                # past a call, another branch, or a Python dedent.
                for step, following in enumerate(lines[offset + 1 : offset + 4], 1):
                    if opening == ":" and not following.startswith(
                        (indent + " ", indent + "\t")
                    ):
                        break
                    body = following.lstrip()
                    statement = number + step
                    if not _COUNTER_UPDATE.fullmatch(body):
                        break
            yield index, number, guard, statement, body


def _opposite(index, number, condition, statement=None):
    result = dict(
        status="possible_counterevidence",
        condition=condition,
        evidence_index=index,
        line=statement or number,
    )
    if statement and statement != number:
        result["guard_line"] = number
    return result


def _simple_comparison(query):
    matches = list(_COMPARISON.finditer(query))
    if len(matches) != 1 or _NEGATION.search(query.replace("!=", "")):
        return None
    match = matches[0]
    left = query[: match.start()].rstrip()
    right = query[match.end() :].lstrip()
    # Neither operand may be part of a larger arithmetic or chained comparison.
    if (
        left[-1:] in _OPERATORS
        or right[:1] in _OPERATORS
        or left.endswith(".")
        or re.match(r"\.\w|\[|\(", right)
    ):
        return None
    # Leaving empty quotes can make the next quoted literal start too early.
    if left[-1:] + right[:1] in ('""', "''", "``", "«»"):
        left, right = left[:-1], right[1:]
    return match, left + " " + right


def _operands(match):
    """Keep identifier case and put a literal on the right, e.g. 3 > x becomes x < 3."""
    name, op, value = match.groups()
    if not name.isidentifier() or name.lower() in _KEYWORDS:
        name, op, value = value, _REVERSED[op], name
    if value.lower() in _KEYWORDS:
        value = value.lower()
    return name, op, value


def _matching_return(query, body, evidence):
    # An early return of a different value can support the very claim the
    # inverse guard appears to contradict. Require one visible, direct return.
    request = _RETURN_REQUEST.search(query)
    if not request:
        return True
    returned = _RETURN_VALUE.fullmatch(body)
    literal = _QUOTED.match(query, request.end())
    if (
        not returned
        or not literal
        or (literal[2] or literal[3]) != returned[2]
        or len(_QUOTED.findall(query)) != 1
    ):
        return False
    return (
        sum(
            (value or angle) == returned[2]
            for item in evidence
            for _, value, angle in _QUOTED.findall(item["text"])
        )
        == 1
    )


def _comparison(match, query, evidence, read):
    name, op, value = _operands(match)
    if not name.isidentifier() or name.lower() in _KEYWORDS:
        return None
    label = f"{name} {op} {value}"

    def relation(found):
        other, operator, rhs = _operands(found)
        if other == name and rhs == value:
            return operator
        if other == value and rhs == name:
            return _REVERSED[operator]
        if (
            other == name
            and operator == op == "=="
            and {rhs, value} == {"true", "false"}
        ):
            return "!="
        return None

    # A direct mention anywhere, including in a compound expression or return,
    # is enough to suppress a gap. Only a simple guard can suggest the inverse.
    for item in evidence:
        for found in _COMPARISON.finditer(item["text"]):
            if relation(found) == op:
                return None
    locations = set()
    candidate = None
    for index, number, guard, statement, body in _observations(evidence, read):
        if statement is None:
            continue
        guard = guard.strip()
        if guard.startswith("(") and guard.endswith(")"):
            guard = guard[1:-1].strip()
        if (
            value in ("true", "false")
            and op in ("==", "!=")
            and re.fullmatch(r"(?:not\s+|!\s*)?" + re.escape(name), guard)
        ):
            # Truthiness and equality need not coincide.
            return dict(status="unverified")
        for found in _COMPARISON.finditer(guard):
            if relation(found) != _INVERSE[op]:
                continue
            # A compound condition can guard a different action than a
            # nested simple test. Never pick an arbitrary line between them.
            item = evidence[index]
            locations.add((item.get("repo"), item.get("path"), number, guard))
            if found[0] == guard and candidate is None:
                if not _matching_return(query, body, evidence):
                    return dict(status="unverified")
                candidate = _opposite(index, number, label)
    if candidate:
        return candidate if len(locations) == 1 else dict(status="unverified")
    # A name on both sides can also be prose or a generic type argument.
    if value.isidentifier() and value not in _KEYWORDS:
        return None
    return dict(status="missing_condition", missing=[label])


def _positive_guard(guard, marker):
    """Only point to a branch if it explicitly tests for the requested input."""
    guard = guard.strip()
    if guard.startswith("(") and guard.endswith(")"):
        guard = guard[1:-1].strip()
    # A test for absence, an unrelated alternative, or an arbitrary predicate
    # containing a matching word is not evidence that the branch accepts it.
    for clause in re.split(r"\|\||\bor\b", guard):
        part = clause.strip()
        if marker.fullmatch(part):
            continue
        found = _GUARD_OPERAND.fullmatch(part)
        if not found or not marker.search(found[found.lastindex]):
            return False
    return True


def _behavior(query, evidence, translated, read):
    action = _action(query)
    # A translation can veto an ambiguous reading, never add a premise.
    if not action or translated and _action(translated) != action:
        return None
    targets = []
    for words, spelling in _OBJECTS:
        pattern = rf"\b(?:{words})\b"
        if match := re.search(pattern, query, re.I):
            targets.append((match[0], re.compile(pattern + "|" + spelling, re.I)))
    if len(targets) != 1:
        return None
    subject, marker = targets[0]
    verb = _ACTION.search(query)[0]
    label = _short(verb, 16) + " " + _short(" ".join(subject.split()), 24)
    opposite = None
    for index, number, guard, statement, body in _observations(evidence, read):
        if statement is None:
            observed = _action(guard)
        else:
            outcome = _OUTCOME.match(body)
            observed = outcome and outcome.lastgroup
        if not observed or _NEGATION.search(guard) or not marker.search(guard):
            continue
        if statement and not _positive_guard(guard, marker):
            continue
        if observed == action:
            return None
        # Skipping an input and accepting it are not mutually exclusive.
        if "reject" in (observed, action) and not opposite:
            opposite = _opposite(index, number, label, statement)
    if opposite:
        return opposite
    if not any(marker.search(item["text"]) for item in evidence):
        return dict(status="missing_condition", missing=[label])


def assess(
    query: str, evidence: list[dict], *, translated: str = "", read=None
) -> dict:
    """Describe material to verify, never whether the program satisfies a claim.

    An evidence index is zero-based. Line numbers are absolute and one-based.
    """
    if not evidence:
        return dict(status="no_candidates")
    query = query[:8192].replace("−", "-")
    if comparison := _simple_comparison(query):
        match, query = comparison
        if warning := _comparison(match, query, evidence, read):
            return warning
    if warning := _behavior(query, evidence, translated[:8192], read):
        return warning

    # Reuse packing's boundary-aware number and quoted-literal matching. Broad
    # tokens like "error" are useful for ranking but too weak for a warning.
    clues, matches = features(query, {}, lambda _: ())
    missing = {
        key: _short(key[1:])
        for key in clues
        if key.startswith(("#", "=")) and key.isprintable()
    }
    for item in evidence:
        if not missing:
            break
        for key in matches(item["text"]):
            missing.pop(key, None)
    # Example arguments can be computed without appearing verbatim in code.
    # Keep them distinct from an explicitly requested guard or action.
    result = dict(status="unverified")
    if missing:
        result["unseen_literals"] = list(missing.values())[:2]
    return result
