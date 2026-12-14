"""Follow bounded, source-linked call paths through a functional scenario."""

from collections import deque

MAX_STEPS = 80
MAX_OUTGOING = 12


def _symbol(db, identifier):
    return db.execute(
        """SELECT s.id,s.repo,s.path,s.name,s.kind,s.start,s.end,f.digest
        FROM symbols s JOIN files f USING(repo,path) WHERE s.id=?""",
        (identifier,),
    ).fetchone()


def _start(db, entry, repo):
    """Resolve anchors exactly. Weakly related text cannot become a flow root."""
    row = _symbol(db, entry)
    if row and (not repo or row["repo"] == repo):
        return [dict(row)]
    from .search import _owners

    owner, _, name = entry.removesuffix("()").replace("::", ".").rpartition(".")
    owners = {}
    matches = []
    for row in db.execute(
        """SELECT s.*,f.digest FROM symbols s JOIN files f USING(repo,path)
        WHERE s.name=? AND s.kind NOT IN ('file','chunk','section')
          AND (?='' OR s.repo=?) ORDER BY s.repo,s.path,s.start""",
        (name, repo, repo),
    ):
        if owner:
            key = row["repo"], row["path"]
            if key not in owners:
                owners[key] = _owners(db, *key)
            actual = owners[key].get(row["id"], "")
            if not ("." + actual).endswith("." + owner):
                continue
        else:
            actual = ""
        matches.append(
            dict(row, qualified_name=actual + "." + name if actual else name)
        )
        if len(matches) == 50:
            break
    return matches


def _route_sites(db, edge):
    return [
        dict(row)
        for row in db.execute(
            """SELECT r.method,r.route,r.client_repo,r.client_path,r.client_line,
                      r.server_repo,r.server_path,r.server_line,
                      a.digest AS client_digest,b.digest AS server_digest
               FROM route_evidence r
               JOIN files a ON a.repo=r.client_repo AND a.path=r.client_path
               JOIN files b ON b.repo=r.server_repo AND b.path=r.server_path
               WHERE r.src=? AND r.dst=?
               ORDER BY r.method,r.route,r.client_line,r.server_line LIMIT 20""",
            (edge["src"], edge["dst"]),
        )
    ]


def flow(db, entry, depth=4, limit=40, repo=""):
    """Build a bounded static scenario from an exact identifier or symbol ID."""
    if not 0 <= depth <= 8 or not 1 <= limit <= MAX_STEPS:
        raise ValueError(f"Depth must be 0..8 and limit 1..{MAX_STEPS}")
    depth, limit = int(depth), int(limit)
    roots = _start(db, entry.strip(), repo)
    result = {
        "entry": entry,
        "anchor_status": "exact"
        if len(roots) == 1
        else "ambiguous"
        if roots
        else "missing",
        "anchors": roots,
        "steps": [],
        "transitions": [],
        "frontier": [],
        "truncated": False,
        "interpretation": "Possible static branches. A call edge identifies enclosing declarations. HTTP links are matched candidates with both source locations. Execution order and runtime routing require independent evidence.",
    }
    if len(roots) != 1:
        return result

    start = roots[0]
    queue = deque([(start, 0)])
    seen = {start["id"]}
    pending = set()
    while queue:
        node, distance = queue.popleft()
        parent = node["id"]
        result["steps"].append(dict(node, distance=distance))
        # Keep edge enumeration independent of source length and graph fan-out.
        outgoing = db.execute(
            """SELECT * FROM edge_evidence WHERE src=? AND kind IN ('calls','http_candidate')
            ORDER BY confidence DESC,dst,kind LIMIT ?""",
            (parent, MAX_OUTGOING + 1),
        ).fetchall()
        if distance >= depth:
            if outgoing:
                pending.add(parent)
            continue
        if len(outgoing) > MAX_OUTGOING:
            pending.add(parent)
        for row in outgoing[:MAX_OUTGOING]:
            edge = dict(row)
            target = edge["dst"]
            if target not in seen:
                if len(seen) >= limit:
                    pending.add(parent)
                    continue
                child = _symbol(db, target)
                if child is None:
                    pending.add(parent)
                    continue
                queue.append((dict(child), distance + 1))
                seen.add(target)
            if edge["kind"] == "http_candidate":
                edge["route_sites"] = _route_sites(db, edge)
            result["transitions"].append(edge)
    result["frontier"] = sorted(pending)
    result["truncated"] = bool(pending)
    return result
