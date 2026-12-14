"""Local comparison of removed declarations against references in the current tree."""

from collections import defaultdict
from pathlib import Path

from . import index


def removed(db, repo, commit, path, status, git):
    result = dict(base_commit=commit, removed=[], truncated=False)
    if (
        status not in {"M", "D", "T"}
        or not index.eligible(Path(path))
        or Path(path).suffix.lower() not in index.LANG
    ):
        return dict(result, coverage="not_applicable")
    current = db.execute(
        "SELECT body FROM files WHERE repo=? AND path=?", (repo, path)
    ).fetchone()
    if status != "D" and current is None:
        target = Path(repo, path)
        if (
            target.resolve() != target
            or not target.is_file()
            or target.stat().st_size != 0
        ):
            return dict(result, coverage="current_source_unavailable")
        current = ("",)
    listing = git(repo, "ls-tree", "-z", commit, "--", path)
    if not listing:
        return dict(result, coverage="base_unavailable")
    mode, kind, oid = listing.partition("\t")[0].split()
    if mode not in ("100644", "100755") or kind != "blob":
        return dict(result, coverage="unsupported_base_entry")
    if int(git(repo, "cat-file", "-s", oid)) > index.MAX_BYTES:
        return dict(result, coverage="base_too_large")
    body = git(repo, "cat-file", "blob", oid)
    if "\0" in body or "\ufffd" in body:
        return dict(result, coverage="unsupported_base_encoding")
    old = _declarations(path, body)
    new = _declarations(path, current[0]) if status != "D" else {}
    has_refs = db.execute(
        "SELECT 1 FROM sqlite_master WHERE type='table' AND name='fc_refs'"
    ).fetchone()
    result["coverage"] = "name_candidates" if has_refs else "declarations_only"
    for (name, kind), locations in sorted(old.items()):
        count = len(locations) - len(new.get((name, kind), []))
        if count <= 0:
            continue
        if len(result["removed"]) >= 50:
            result["truncated"] = True
            break
        # The current graph cannot resolve a removed definition. Retain unresolved
        # call sites as candidates, including sites with another same-name target.
        uses = []
        if has_refs:
            uses = list(
                map(
                    dict,
                    db.execute(
                        """SELECT s.id,s.repo,s.path,s.name,s.start,s.end,r.kind AS reference
                FROM fc_refs r JOIN symbols s ON s.id=r.src WHERE r.name=?
                ORDER BY s.repo=? DESC,s.path,s.start LIMIT 26""",
                        (name, repo),
                    ),
                )
            )
        alternatives = list(
            map(
                dict,
                db.execute(
                    """SELECT id,repo,path,name,start,end FROM symbols
            WHERE name=? AND kind NOT IN ('chunk','section','file') ORDER BY repo,path,start LIMIT 11""",
                    (name,),
                ),
            )
        )
        result["removed"].append(
            dict(
                name=name,
                kind=kind,
                count_removed=count,
                base_locations=locations[:10],
                ambiguous=len(locations) > 1 or bool(alternatives),
                possible_consumers=uses[:25],
                remaining_definitions=alternatives[:10],
                truncated=len(locations) > 10
                or len(uses) > 25
                or len(alternatives) > 10,
            )
        )
    if result["removed"]:
        result["interpretation"] = (
            "Fewer declarations in this file than at the base commit. Candidate consumers are current enclosing symbols matched by name. Check moves, overloads and alternate definitions before concluding a call is broken."
        )
    return result


def _declarations(path, body):
    declarations = defaultdict(list)
    if not body:
        return declarations
    for name, kind, start, end, _, _ in index._records(path, body):
        if kind not in {"file", "section", "chunk"}:
            declarations[name, kind].append(dict(start=start, end=end))
    return declarations
