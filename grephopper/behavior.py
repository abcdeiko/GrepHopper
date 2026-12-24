"""Use local implementation evidence to diversify the first page of a description."""

import ast
import re
import textwrap
import tokenize
from collections import Counter
from io import StringIO

from . import packing, pair_rank
from .scope import source_type

COMMENT_SUPPORT = "matching declaration comment and implementation"


def _support(hit, lines, clues):
    """Require a nearby decision and outcome, or a name-bound comment and code."""
    first = hit["start"] - 1
    if not 0 <= first < hit["end"] <= len(lines):
        return None
    body = "\n".join(lines[first : min(hit["end"], first + 150)])[:12000]
    if hit["path"].endswith(".py"):
        code = body.split("\n")
        if "#" in body:
            try:
                for token in tokenize.generate_tokens(StringIO(body).readline):
                    if token.type == tokenize.COMMENT:
                        line, column = token.start
                        code[line - 1] = code[line - 1][:column]
            except (tokenize.TokenError, SyntaxError):
                return None
    else:
        # A quoted value can be relevant to a question. Only the structural
        # check below must always ignore string contents.
        code = packing._masked(body, hit["path"], keep_literals=True).split("\n")
    actual = clues("\n".join(code))
    if len(actual) >= 5:
        # Use the same parsed Python guards and masked brace-language markers
        # as excerpt selection. A string or comment is not a branch.
        original = body.split("\n")
        guards, outcomes = packing._markers(
            original, 1, len(original), hit["path"], setters=True
        )
        for guard in sorted(guards):
            i = guard - 1
            if (
                any(line in outcomes for line in range(guard, guard + 7))
                and len(clues(code[i])) >= 2
                and len(clues("\n".join(code[i : i + 7]))) >= 4
            ):
                return "query terms near a decision and outcome"
    # Do not index adjacent prose as a description of every nearby symbol.
    # In a Go doc comment the first word conventionally names the declaration.
    if hit["path"].endswith(".go") and len(actual) >= 2:
        start = first
        while (
            start and first - start < 12 and lines[start - 1].lstrip().startswith("//")
        ):
            start -= 1
        doc = "\n".join(lines[start:first])[:2000]
        if re.match(r"\s*//\s+" + re.escape(hit["name"]) + r"\b", doc):
            described = clues(doc)
            if len(actual & described) >= 2 and (
                len(described) >= 4
                or len(described) >= 3
                and any(t.startswith(("#", "=")) for t in described)
            ):
                return COMMENT_SUPPORT
    return None


def promote(hits, query, terms, tokenize, read):
    """Protect the first four results and admit at most one close challenger."""
    if len(hits) <= 5:
        return
    weights, matches = pair_rank.features(query, terms, tokenize)

    def clues(text):
        return set(matches(text)).intersection(weights)

    # Keep the original retrieval score. A different ordering is only justified
    # for close candidates and is explained separately in the selected hit.
    best = hits[4]["score"] - 0.5
    winner = None
    for i, hit in enumerate(hits[4:20], 4):
        # A second implementation with the same name and identical clues
        # need not occupy two of the five slots if a new decision qualifies.
        if (
            i == 4
            and len(hit["matched_terms"]) >= 2
            and any(
                h["repo"] == hit["repo"]
                and h.get("qualified_name", h["name"])
                == hit.get("qualified_name", hit["name"])
                and h["matched_terms"] == hit["matched_terms"]
                for h in hits[:4]
            )
        ):
            continue
        if (
            hit["score"] <= best
            or hit["kind"] not in {"method", "function"}
            or source_type(hit["path"]) != "code"
        ):
            continue
        reason = _support(hit, read(hit), clues)
        if reason:
            best, winner = hit["score"], (i, reason)
    if not winner or winner[0] == 4:
        return
    index, reason = winner
    incumbent = hits[4]
    if "graph: calls" in incumbent["reasons"] and set(
        incumbent["matched_terms"]
    ).issuperset(hits[index]["matched_terms"]):
        # A caller or callee with the same lexical coverage already has
        # independent support from another candidate.
        return
    choice = hits.pop(index)
    choice["reasons"].append(reason)
    hits.insert(4, choice)
    if "previous_in_file" in choice:
        seen = Counter()
        for hit in hits:
            key = hit["repo"], hit["path"]
            hit["previous_in_file"] = seen[key]
            seen[key] += 1


def with_alternate(db, ranked, terms, tokenize, read, evidence):
    """Offer one unranked sibling if the caller and one arm are already visible."""
    direct = {w for w, weight in terms.items() if weight >= 0.8}
    ranks = {h["id"]: i for i, h in enumerate(ranked, 1)}
    sites = {}
    for caller in ranked[:10]:
        path = caller["path"]
        if (
            caller["kind"] not in {"function", "method"}
            or caller["end"] - caller["start"] >= 96
            or source_type(path) != "code"
            or len(direct.intersection(caller["matched_terms"])) < 2
        ):
            continue
        # Stay inside the caller's file and therefore inside all path filters.
        targets = db.execute(
            f"""SELECT id, repo, path, name, kind, start, end FROM retrieval_docs
                WHERE id IN ({packing.UNIQUE_CALLEES}) AND path=?
                AND kind IN ('function','method') AND end-start<16
                AND (end<? OR start>?) ORDER BY start,id LIMIT 16""",
            (caller["id"], caller["repo"], path, caller["start"], caller["end"]),
        )
        arms = [(h, direct.intersection(tokenize(h["name"]))) for h in targets]
        for hit, first in arms:
            if ranks.get(hit["id"], 11) > 10 or not first:
                continue
            for other, second in arms:
                if other["id"] in ranks or not (first - second and second - first):
                    continue
                source = read(caller)
                if not source or not _opposing_calls(
                    source[1], caller, hit, other, sites
                ):
                    continue
                cut = max(5, ranks[caller["id"]], ranks[hit["id"]])
                yield from ranked[:cut]
                if _shown(caller, evidence) and _shown(hit, evidence):
                    yield dict(
                        other,
                        score=0.0,
                        role="alternate",
                        matched_terms=sorted(second),
                        reasons=["graph: calls", "alternate branch"],
                    )
                yield from ranked[cut:]
                return
    yield from ranked


def _shown(hit, evidence):
    return any(
        (e["repo"], e["path"]) == (hit["repo"], hit["path"])
        and e["start"] <= hit["start"]
        and e["end"] >= hit["end"]
        and "column_start" not in e
        for e in evidence
    )


def _opposing_calls(lines, caller, hit, other, cache):
    if not all(1 <= t["start"] <= t["end"] <= len(lines) for t in (hit, other)):
        return False
    sites = [
        packing.call_site(
            lines, caller, t["name"], cache=cache, declaration=lines[t["start"] - 1]
        )
        for t in (hit, other)
    ]
    if not all(sites):
        return False
    lo, hi = sorted(sites)
    offset = caller["start"] - 1
    body = "\n".join(lines[offset : caller["end"]])
    if caller["path"].endswith(".py"):
        # A loop's else can run after its body. A call in an if condition
        # runs before either branch. Require statements in opposing arms.
        try:
            tree = ast.parse(textwrap.dedent(body))
        except (ValueError, SyntaxError, RecursionError):
            return False
        return any(
            isinstance(node, ast.If)
            and node.orelse
            and node.test.end_lineno + offset < lo[0]
            and node.body[-1].end_lineno + offset == lo[1]
            and node.orelse[0].lineno + offset == hi[0]
            for node in ast.walk(tree)
        )
    code = packing._masked(body, caller["path"]).split("\n")
    before = "\n".join(code[: lo[0] - offset - 1])
    between = "\n".join(code[lo[1] - offset : hi[0] - offset - 1])
    return bool(
        re.search(r"\bif\b[^{}]*\{\s*\Z", before)
        and re.fullmatch(r"\s*}\s*else\s*\{\s*", between)
    )
