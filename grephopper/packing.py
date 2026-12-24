"""Find whole-line evidence windows in a ranked symbol without changing its rank."""

import ast
import re
import textwrap
from collections import Counter, deque

from . import go_symbols, index

_CONDITION = re.compile(r"\b(?:if|elif|else|except|case|match|switch|catch)\b|=>")
_SETTER = re.compile(r"set(?:[A-Z_]\w*)?")
_OUTCOME = re.compile(
    r"\b(?:return|yield|raise|throw|break|continue)\b|^\s*(?:Ok|Err|Some)\s*\("
    r"|^\s*[\w.]+\s*=(?![=>])"
)


def _masked(body, path, *, keep_literals=False):
    if path.endswith(".rs"):
        return index._rust_code(body)
    mask = go_symbols.MASK if path.endswith(".go") else index._MASK

    def replace(match):
        if keep_literals and not match[0].startswith("/"):
            return match[0]
        return "\n" * match[0].count("\n") + " "

    return mask.sub(replace, body)


def _python_sites(lines, path):
    sites = {}

    def observe(owner, node, resolved, scope):
        if scope != "!":
            key = (*owner[2:4], resolved)
            sites.setdefault(key, []).append((node.lineno, node.end_lineno))

    try:
        index._python("\n".join(lines), path, on_call=observe)
    except (ValueError, SyntaxError, RecursionError):
        return {}
    return sites


_GO_RECEIVER = re.compile(r"\s*func\s*\(\s*(\w+)\s+\*?\s*(\w+)")

# A name may have several graph destinations even within the same repository.
# Filter by file only *after* verifying that the destination is unambiguous.
UNIQUE_CALLEES = """SELECT min(d.id) FROM edges e JOIN retrieval_docs d ON d.id=e.dst
    WHERE e.src=? AND lower(e.kind)='calls' AND e.confidence>=0.6
    AND d.repo=? GROUP BY d.name HAVING count(DISTINCT d.id)=1"""


def _go_call(code, name, declaration):
    """Conservatively accept free functions or calls on the same Go receiver."""
    callee = _GO_RECEIVER.match(declaration)
    if not callee:
        if not re.match(r"\s*func\s+\w+", declaration):
            return None
        return r"(?<![\w.])" + re.escape(name)
    receiver = _GO_RECEIVER.match(code)
    if not receiver or receiver[2] != callee[2]:
        return None
    return r"(?<![\w.])" + re.escape(receiver[1]) + r"\s*\.\s*" + re.escape(name)


def call_site(lines, caller, name, *, cache=None, together=False, declaration=None):
    """Require one call or, in ranked mode, a range covering every call."""
    start, end = caller["start"], caller["end"]
    if not name or not 1 <= start <= end <= len(lines) or end - start > 1024:
        return None
    path = caller["path"]
    if path.endswith(".py"):
        # Match the binding resolved by the index, including import aliases.
        # An arbitrary receiver with the same method name is not a match.
        if cache is None:
            cache = {}
        key = caller.get("repo"), path
        if key not in cache:
            cache[key] = _python_sites(lines, path)
        sites = cache[key].get((start, end, name), [])
        if not sites or len(sites) > 1 and not together:
            return None
        return min(x for x, _ in sites), max(y for _, y in sites)
    body = "\n".join(lines[start - 1 : end])
    if len(body) > 128_000:
        return None

    code = _masked(body, path)
    pattern = r"(?<!\w)" + re.escape(name)
    if declaration is not None and path.endswith(".go"):
        pattern = _go_call(code, name, declaration)
        if not pattern:
            return None
    calls = re.compile(pattern + r"\s*\(").finditer(code)
    match = next(calls, None)
    if not match:
        return None
    first = start + code.count("\n", 0, match.start())
    pos = -1
    while match:
        # A nested invocation is already included by its outer expression.
        if match.start() > pos:
            level = 1
            for pos in range(match.end(), len(code)):
                level += (code[pos] == "(") - (code[pos] == ")")
                if not level:
                    break
            else:
                return None
        match = next(calls, None)
        if match and not together:
            return None
    return first, start + code.count("\n", 0, pos)


def _markers(lines, start, end, path, *, setters=False):
    body = "\n".join(lines[start - 1 : end])
    guards, outcomes = set(), {}
    if path.endswith(".py"):
        try:
            nodes = ast.walk(ast.parse(textwrap.dedent(body)))
        except (ValueError, SyntaxError, RecursionError):
            return guards, outcomes
        for node in nodes:
            if isinstance(node, (ast.If, ast.Match, ast.ExceptHandler)):
                guards.add(start + node.lineno - 1)
            if isinstance(
                node,
                (
                    ast.Return,
                    ast.Raise,
                    ast.Yield,
                    ast.YieldFrom,
                    ast.Break,
                    ast.Continue,
                ),
            ) or (
                setters
                and isinstance(node, ast.Expr)
                and isinstance(node.value, ast.Call)
                and isinstance(node.value.func, ast.Attribute)
                and _SETTER.fullmatch(node.value.func.attr)
            ):
                outcomes[start + node.end_lineno - 1] = start + node.lineno - 1
    else:
        code = _masked(body, path)
        for i, line in enumerate(code.split("\n"), start):
            if _CONDITION.search(line):
                guards.add(i)
            if _OUTCOME.search(line) or (
                setters and re.match(r"\s*[\w.]+\." + _SETTER.pattern + r"\s*\(", line)
            ):
                outcomes[i] = i
    return guards, outcomes


def window(
    lines,
    start,
    end,
    room,
    terms,
    tokenize,
    *,
    path,
    required=None,
    avoid_continuation=False,
):
    """Slide a byte-bounded window, rewarding a guard followed by a result.

    The caller window must include the complete call. Never concatenate lines
    from separate regions or change a physical source coordinate.
    """
    if room < 1 or not 1 <= start <= end <= len(lines) or end - start > 1024:
        return None
    if required and not start <= required[0] <= required[1] <= end:
        return None
    guards, outcomes = _markers(lines, start, end, path)
    if path.endswith(".py") and not required and not outcomes:
        # A documented stub has no executable result. Keep the existing
        # documentation window instead of selecting the trailing pass.
        return None
    words = Counter()
    active = deque()
    left = start
    cost = weight = 0
    best = None
    guard = completed_guard = outcome = 0
    for right in range(start, end + 1):
        line = lines[right - 1]
        size = len(line.encode()) + 1
        cost += size
        matched = sorted(terms.keys() & set(tokenize(line)))
        active.append((matched, size))
        for word in matched:
            if not words[word]:
                weight += terms[word]
            words[word] += 1
        while cost > room:
            old, width = active.popleft()
            for word in old:
                words[word] -= 1
                if not words[word]:
                    weight -= terms[word]
            cost -= width
            left += 1
        if not line.strip() or line.lstrip().startswith(("#", "//", "*")):
            continue
        if right in guards:
            guard = right
        if right in outcomes:
            outcome = outcomes[right]
            if guard <= outcome:
                completed_guard = guard
        if left > right or required and not left <= required[0] <= required[1] <= right:
            continue
        if not required and outcome < left and right != end:
            continue
        # A tie should keep the signature and the longest available context.
        score = (
            round(weight, 4)
            + (left <= completed_guard)
            + 0.5 * (right == end)
            + 1.5 * (left == start)
            - 2
            * (
                avoid_continuation
                and lines[left - 1].lstrip().startswith(("??", "&&", "||", "."))
            ),
            right - left,
            -left,
        )
        if best is None or score > best[0]:
            best = score, left, right
    if best:
        _, lo, hi = best
        return list(enumerate(lines[lo - 1 : hi], lo))
    return None
