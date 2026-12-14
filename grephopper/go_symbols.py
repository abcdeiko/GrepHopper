"""Locate Go function bodies in comment- and literal-masked source."""

import re

MASK = re.compile(
    r"""//[^\n]*|/\*.*?\*/|"(?:\\.|[^"\\\n])*"|'(?:\\.|[^'\\\n])*'|`[^`]*`""",
    re.S,
)
_FUNC = re.compile(r"(?m)(?:^|;)[ \t]*(?P<keyword>func)\b")
_SPACE = re.compile(r"\s*")
_IDENTIFIER = re.compile(r"[^\W\d]\w*")
_DELIMITER = re.compile(r"[()[\]{}]")
_RESULT_TOKEN = re.compile(r"[^\W\d]\w*|<-|\S")
_PAIRS = {"(": ")", "[": "]", "{": "}"}
_CONTINUED = {"chan", "func", "interface", "map", "struct", "*", "<-", "."}
_KEYWORDS = set(
    "break case chan const continue default defer else fallthrough for func go goto "
    "if import interface map package range return select struct switch type var".split()
)


def _groups(clean):
    stack, groups = [], {}
    for token in _DELIMITER.finditer(clean):
        char, offset = token[0], token.start()
        if char in _PAIRS:
            stack.append((offset, _PAIRS[char]))
        elif stack and char == stack[-1][1]:
            groups[stack.pop()[0]] = offset
        else:
            stack.clear()
    return groups


def _after_space(clean, pos):
    return _SPACE.match(clean, pos).end()


def _body_bounds(clean, pos, groups):
    previous = ")"
    while token := _RESULT_TOKEN.search(clean, pos):
        value, offset = token[0], token.start()
        if previous not in _CONTINUED and "\n" in clean[pos:offset]:
            # Go inserts a semicolon here, so this declaration has no body.
            break
        if value == "{" and previous not in {"interface", "struct"}:
            return offset, groups.get(offset)
        if value in _PAIRS:
            end = groups.get(offset)
            if end is None:
                break
            previous, pos = clean[end], end + 1
        elif _IDENTIFIER.fullmatch(value) or value in _CONTINUED:
            previous, pos = value, token.end()
        else:
            break
    return pos, pos - 1


def functions(clean):
    """Yield start, name, body start (or end + 1), and inclusive end offset."""
    groups = _groups(clean)
    last_end = -1
    for match in _FUNC.finditer(clean):
        start = match.start("keyword")
        if start <= last_end:
            continue
        pos = _after_space(clean, match.end())
        if clean[pos : pos + 1] == "(":
            if pos not in groups:
                continue
            pos = _after_space(clean, groups[pos] + 1)
        name = _IDENTIFIER.match(clean, pos)
        if not name or name[0] in _KEYWORDS:
            continue
        pos = _after_space(clean, name.end())
        if clean[pos : pos + 1] == "[":
            if pos not in groups:
                continue
            pos = _after_space(clean, groups[pos] + 1)
        if clean[pos : pos + 1] != "(" or pos not in groups:
            continue
        body, end = _body_bounds(clean, groups[pos] + 1, groups)
        if end is not None:
            last_end = end
        yield start, name[0], body, end
