"""Recognize JavaScript and TypeScript functions and class implementations."""

import re

_IDENTIFIER = r"[$A-Za-z_][$\w]*"
_DECLARATION = re.compile(rf"(?<![.$\w])(?:const|let|var)\s+({_IDENTIFIER})\s*(?=[:=])")
_PARAMETER = re.compile(_IDENTIFIER)
_SPACE = re.compile(r"\s*")
_ASYNC = re.compile(r"async[ \t]+(?=[$A-Za-z_(<])")
_NEXT_FUNCTION = re.compile(r"(?:(?:export|default|declare|async)\s+)*function\b")
_AFTER_NEWLINE = re.compile(
    r"(?:[.?(\[*/%<>=&|^]|\+(?!\+)|-(?!-)|(?:in|instanceof|as|satisfies)\b)"
)
_PAIRS = {"(": ")", "[": "]", "{": "}"}
_MAX_SPAN = 64 * 1024
_MAX_NESTING = 128
_MEMBER = re.compile(
    rf"(?m)^[ \t]*(?P<header>(?:(?:public|private|protected|static|override|async|get|set)\s+)*"
    rf"(?:\*[ \t]*)?(?P<name>{_IDENTIFIER}))[ \t]*(?=[(<])|\{{"
)


def _skip_space(text, start, stop):
    return _SPACE.match(text, start, stop).end()


def _balanced(text, start, stop, *, types=False):
    pairs = {**_PAIRS, "<": ">"} if types else _PAIRS
    closing = pairs.values()
    stack = [pairs[text[start]]]
    for pos in range(start + 1, stop):
        char = text[pos]
        if char in pairs:
            if len(stack) >= _MAX_NESTING:
                break
            stack.append(pairs[char])
        elif char in closing:
            if types and char == ">" and text[pos - 1] == "=":
                continue
            if char != stack[-1]:
                break
            stack.pop()
            if not stack:
                return pos + 1
    return None


def _annotation_end(text, start, stop, delimiter):
    pos = start
    while pos < stop:
        char = text[pos]
        if text.startswith(delimiter, pos, stop):
            if delimiter != "=" or not text.startswith("=>", pos, stop):
                return pos
        if char in "([{<":
            pos = _balanced(text, pos, stop, types=True)
            if pos is None:
                break
        elif char in ";)}]" or (char == "," and delimiter != "{"):
            break
        else:
            pos += 1
    return None


def function_ends(text, name_end, braces, *, limit=None):
    """Return inclusive signature and body ends. An overload has only the first."""
    stop = min(len(text) if limit is None else limit, name_end + _MAX_SPAN)
    pos = _skip_space(text, name_end, stop)
    if pos >= stop:
        return None, None
    if text[pos] == "<":
        pos = _balanced(text, pos, stop, types=True)
        if pos is None:
            return None, None
        pos = _skip_space(text, pos, stop)
    if pos >= stop or text[pos] != "(":
        return None, None
    pos = _balanced(text, pos, stop)
    if pos is None:
        return None, None
    signature_end = pos
    pos = _skip_space(text, pos, stop)
    if pos < stop and text[pos] == ":":
        # An object return type can itself start with a brace. Stop before
        # the next member when an overload omits its trailing semicolon.
        pos = _skip_space(text, pos + 1, stop)
        needs_type = True
        while pos < stop:
            char = text[pos]
            if char == "{" and not needs_type:
                break
            if char in ";,)}]":
                break
            needs_type = char in "|&" or text.startswith("=>", pos, stop)
            if char in "([{<":
                pos = _balanced(text, pos, stop, types=True)
                if pos is None:
                    return None, None
            else:
                pos += 2 if text.startswith("=>", pos, stop) else 1
            signature_end = pos
            following = _skip_space(text, pos, stop)
            if (
                "\n" in text[pos:following]
                and not needs_type
                and following < stop
                and text[following] not in "{|&?:"
            ):
                pos = following
                break
            pos = following
    if pos in braces and pos < stop:
        return signature_end - 1, braces[pos]
    if pos < stop and text[pos] == ";":
        return pos, None
    if pos == len(text) or _NEXT_FUNCTION.match(text, pos, stop):
        return signature_end - 1, None
    # Unsupported syntax (including regexp literals) isn't an overload.
    # Let the caller fall back to the original declaration bounds.
    return None, None


def typescript_class(text, header_end, braces):
    """Return the class end and its direct methods, including bodyless signatures."""
    stop = min(len(text), header_end + _MAX_SPAN)
    opening = _annotation_end(text, header_end, stop, "{")
    end = braces.get(opening)
    methods = {}
    if end is None:
        return None, methods
    pos = opening + 1
    while member := _MEMBER.search(text, pos, end):
        if member["name"] is None:
            # Skip nested blocks, including method bodies and type literals.
            pos = braces[member.start()] + 1
            continue
        start = member.start("header")
        _, last = function_ends(text, member.end(), braces, limit=end)
        methods[start] = (member["name"], last)
        pos = last + 1 if last is not None else member.end()
    return end, methods


def _body_start(text, position, stop):
    if text[position] == ":":
        position = _annotation_end(text, position + 1, stop, "=")
        if position is None:
            return None
    pos = _skip_space(text, position + 1, stop)
    async_prefix = _ASYNC.match(text, pos, stop)
    if async_prefix:
        pos = async_prefix.end()
    if pos < stop and text[pos] == "<":
        pos = _balanced(text, pos, stop, types=True)
        if pos is None:
            return None
        pos = _skip_space(text, pos, stop)
    if pos < stop and text[pos] == "(":
        pos = _balanced(text, pos, stop)
        if pos is None:
            return None
    else:
        parameter = _PARAMETER.match(text, pos, stop)
        if parameter is None:
            return None
        pos = parameter.end()
    start = _skip_space(text, pos, stop)
    if start < stop and text[start] == ":":
        start = _annotation_end(text, start + 1, stop, "=>")
        if start is None:
            return None
        pos = start
    if "\n" in text[pos:start] or not text.startswith("=>", start, stop):
        return None
    return start + 2


def _expression_end(text, start, stop):
    end = start
    while end < stop:
        pos = _skip_space(text, end, stop)
        if pos == stop or text[pos] in ";,)}]":
            return end
        if end > start and "\n" in text[end:pos]:
            continues = text[end - 1] in "=?:+-*/%<>&|^!.~" and text[
                end - 2 : end
            ] not in {"++", "--"}
            if not continues and not _AFTER_NEWLINE.match(text, pos, stop):
                return end
        if text[pos] in _PAIRS:
            end = _balanced(text, pos, stop)
            if end is None:
                return None
        else:
            end = pos + 1
    return end if stop == len(text) else None


def arrows(masked: str):
    """Yield the name, declaration offset and exclusive body end for each arrow."""
    for declaration in _DECLARATION.finditer(masked):
        stop = min(len(masked), declaration.start() + _MAX_SPAN)
        if declaration.end() >= stop:
            continue
        after_arrow = _body_start(masked, declaration.end(), stop)
        if after_arrow is None:
            continue
        start = _skip_space(masked, after_arrow, stop)
        if start < stop and masked[start] == "{":
            end = _balanced(masked, start, stop)
        else:
            end = _expression_end(masked, start, stop)
            if end == start:
                # A space-only mask can remove an entire literal expression.
                end = after_arrow
        if end is not None:
            yield declaration[1], declaration.start(), end
