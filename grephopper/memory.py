"""Persist explicitly requested research and track the direct graph around notes."""

import hashlib
import json
import os
from datetime import datetime, timezone

from . import __version__, research, search
from .research_model import ResearchModel


def init(db):
    db.executescript("""
        CREATE TABLE IF NOT EXISTS note_tracking(
            note_id TEXT PRIMARY KEY, created TEXT NOT NULL, neighborhood TEXT NOT NULL,
            reason TEXT);
        CREATE TABLE IF NOT EXISTS saved_research(
            note_id TEXT PRIMARY KEY, fingerprint TEXT NOT NULL, provider TEXT NOT NULL,
            report TEXT NOT NULL);
        CREATE INDEX IF NOT EXISTS saved_fingerprint ON saved_research(fingerprint);
        CREATE TABLE IF NOT EXISTS research_requests(
            request_key TEXT PRIMARY KEY, note_id TEXT NOT NULL, revision INTEGER NOT NULL);
        CREATE TRIGGER IF NOT EXISTS invalidate_on_verified_insert AFTER INSERT ON notes
            WHEN NEW.status='verified' BEGIN DELETE FROM research_requests; END;
        CREATE TRIGGER IF NOT EXISTS invalidate_on_verified_update AFTER UPDATE ON notes
            WHEN OLD.status='verified' OR NEW.status='verified' BEGIN DELETE FROM research_requests; END;
        CREATE TRIGGER IF NOT EXISTS invalidate_on_verified_delete AFTER DELETE ON notes
            WHEN OLD.status='verified' BEGIN DELETE FROM research_requests; END;
        CREATE TRIGGER IF NOT EXISTS invalidate_on_annotation_insert AFTER INSERT ON annotations
            BEGIN DELETE FROM research_requests; END;
        CREATE TRIGGER IF NOT EXISTS invalidate_on_annotation_update AFTER UPDATE ON annotations
            BEGIN DELETE FROM research_requests; END;
        CREATE TRIGGER IF NOT EXISTS invalidate_on_annotation_delete AFTER DELETE ON annotations
            BEGIN DELETE FROM research_requests; END;
    """)


def _neighborhood(db, uid):
    # Include neighbor file versions so a changed callee invalidates the explanation
    # even if the symbol ID and the reference itself did not move.
    rows = db.execute(
        """
        WITH owned AS (
            SELECT s.id FROM note_sources n JOIN symbols s USING(repo,path)
            WHERE n.note_id=?
        ), links AS (
            SELECT e.src,e.dst,e.kind,e.confidence,e.dst AS other FROM owned o JOIN edges e ON e.src=o.id
            UNION ALL
            SELECT e.src,e.dst,e.kind,e.confidence,e.src AS other FROM owned o JOIN edges e ON e.dst=o.id
        )
        SELECT l.src,l.dst,l.kind,l.confidence,f.digest
        FROM links l JOIN symbols s ON s.id=l.other JOIN files f USING(repo,path)
        ORDER BY l.src,l.dst,l.kind,f.digest""",
        (uid,),
    )
    digest = hashlib.sha256()
    for row in rows:
        digest.update(json.dumps(tuple(row)).encode())
    return digest.hexdigest()


def track(db, uid):
    db.execute(
        "INSERT INTO note_tracking VALUES (?,?,?,NULL)",
        (uid, datetime.now(timezone.utc).isoformat(), _neighborhood(db, uid)),
    )


def seed_legacy(db):
    """Capture direct graph neighborhoods from the previous persisted snapshot."""
    for (uid,) in db.execute("""SELECT n.id FROM notes n LEFT JOIN note_tracking t
        ON n.id=t.note_id WHERE t.note_id IS NULL AND n.status!='stale'""").fetchall():
        track(db, uid)


def invalidate(db):
    revision = db.execute("SELECT revision FROM fc_generation WHERE id=1").fetchone()[0]
    last = db.execute(
        "SELECT value FROM settings WHERE key='memory_revision'"
    ).fetchone()
    if last and int(last[0]) == revision:
        return
    # Also covers databases from 0.1, which have file hashes but no graph baseline.
    rows = db.execute("""SELECT n.id,t.neighborhood,EXISTS(
        SELECT 1 FROM note_sources r LEFT JOIN files f USING(repo,path)
        WHERE r.note_id=n.id AND (f.digest IS NULL OR f.digest<>r.digest)
        ) AS changed FROM notes n LEFT JOIN note_tracking t ON t.note_id=n.id
        WHERE n.status!='stale'""").fetchall()
    for uid, old, changed in rows:
        if old is None:
            track(db, uid)
        if changed:
            reason = "source_changed_or_removed"
        elif old is not None and _neighborhood(db, uid) != old:
            reason = "direct_dependency_or_consumer_changed"
        else:
            continue
        db.execute("UPDATE notes SET status='stale' WHERE id=?", (uid,))
        db.execute("UPDATE note_tracking SET reason=? WHERE note_id=?", (reason, uid))

    db.execute(
        "INSERT OR REPLACE INTO settings VALUES ('memory_revision',?)", (str(revision),)
    )


def detail(db, id):
    row = db.execute(
        """SELECT n.*,t.created,t.reason AS stale_reason,r.provider,r.report
        FROM notes n LEFT JOIN note_tracking t ON t.note_id=n.id
        LEFT JOIN saved_research r ON r.note_id=n.id WHERE n.id=?""",
        (id,),
    ).fetchone()
    if row is None:
        raise ValueError("Unknown note ID")
    result = dict(row)
    result["sources"] = [
        dict(r)
        for r in db.execute(
            """SELECT n.repo,n.path,n.digest,
        f.digest AS current_digest FROM note_sources n LEFT JOIN files f USING(repo,path)
        WHERE n.note_id=? ORDER BY n.repo,n.path""",
            (id,),
        )
    ]
    result["report"] = json.loads(row["report"]) if row["report"] else None
    current = {
        (s["repo"], s["path"]): s["digest"] == s["current_digest"]
        and research._fresh(db, s)
        for s in result["sources"]
    }
    if result["report"]:
        for item in result["report"]["evidence"]:
            item["fresh_at_capture"] = item["fresh"]
            item["fresh"] = current.get((item["repo"], item["path"]), False)
    result["usable_as_verified"] = row["status"] == "verified" and all(current.values())
    return result


def _key(db, query, budget, synthesize, *, research_model: ResearchModel | None = None):
    if research_model is not None and not synthesize:
        raise ValueError("A research model requires synthesis")
    env = [
        "GREPHOPPER_E5_DIR",
        "GREPHOPPER_EMBED_MODEL",
        "GREPHOPPER_OLLAMA_URL",
        "GREPHOPPER_RERANK_DIR",
        "GREPHOPPER_TRANSLATE_DIR",
    ]
    if synthesize and research_model is None:
        env.extend(["GREPHOPPER_MLX_DIR", "GREPHOPPER_LLM_MODEL", "GREPHOPPER_LLM_URL"])
    provider = search.configured_embeddings()
    coverage = None
    if provider:
        count = 0
        if db.execute(
            "SELECT 1 FROM sqlite_master WHERE type='table' AND name='retrieval_vectors'"
        ).fetchone():
            count = db.execute(
                "SELECT count(*) FROM retrieval_vectors WHERE provider=?",
                (provider.identity,),
            ).fetchone()[0]
        coverage = (provider.identity, count)
    params = [
        __version__,
        query,
        budget,
        synthesize,
        coverage,
        [os.getenv(k) for k in env],
    ]
    if synthesize:
        params.append("guided-cited-v8")
        if research_model is not None:
            params.append(research_model.identity)
        if os.getenv("GREPHOPPER_BEHAVIOR") == "1":
            params.append("behavior-v1")
        if os.getenv("GREPHOPPER_JOINT_PACK") == "1":
            params.append("joint-pack-v1")
        if os.getenv("GREPHOPPER_PAIR_RANK") == "1":
            params.append("pair-rank-v1")
    return hashlib.sha256(json.dumps(params).encode()).hexdigest()


def capture(
    db,
    query,
    budget=4000,
    synthesize=False,
    force=False,
    *,
    research_model: ResearchModel | None = None,
):
    from . import workspace as ws

    revision = db.execute("SELECT revision FROM fc_generation WHERE id=1").fetchone()[0]
    request_key = _key(db, query, budget, synthesize, research_model=research_model)
    if not force:
        cached = db.execute(
            """SELECT n.id,n.status,r.report FROM research_requests q
            JOIN notes n ON n.id=q.note_id JOIN saved_research r ON r.note_id=n.id
            WHERE q.request_key=? AND q.revision=? AND n.status!='stale'""",
            (request_key, revision),
        ).fetchone()
        if cached:
            previous = json.loads(cached["report"])
            if all(research._fresh(db, e) for e in previous["evidence"]):
                return dict(
                    id=cached["id"],
                    status=cached["status"],
                    reused=True,
                    cache_hit=True,
                    report=previous,
                )
    if research_model is None:
        report = research.research(db, query, budget, synthesize)
    else:
        report = research.research(
            db, query, budget, synthesize, research_model=research_model
        )
    if not report["evidence"]:
        raise ValueError("No evidence to save")
    provider = "source"
    if report["synthesis"] == "model":
        if research_model is not None:
            provider = research_model.identity
        else:
            provider = os.environ.get("GREPHOPPER_MLX_DIR") or os.environ.get(
                "GREPHOPPER_LLM_MODEL", "configured model"
            )
    refs = {}
    for item in report["evidence"]:
        key = item["repo"], item["path"]
        if not item["fresh"] or not research._fresh(db, item):
            raise ValueError("Source changed during research. Refresh and retry.")
        if key not in refs:
            refs[key] = ws.source(db, item["path"], item["repo"])
        captured_digest = item.setdefault("digest", refs[key]["digest"])
        if captured_digest != refs[key]["digest"]:
            raise ValueError("Source changed during research. Refresh and retry.")
    # Exclude timings and accounting from identity. Repeated identical findings
    # should not crowd out other notes or reset an existing human verification.
    identity = [provider, {k: v for k, v in report.items() if k != "model_usage"}]
    fingerprint = hashlib.sha256(
        json.dumps(identity, sort_keys=True).encode()
    ).hexdigest()
    previous = db.execute(
        """SELECT n.id,n.status FROM notes n JOIN saved_research r
        ON n.id=r.note_id WHERE r.fingerprint=? AND n.status!='stale' LIMIT 1""",
        (fingerprint,),
    ).fetchone()
    if previous:
        note = dict(previous)
    else:
        note = ws.remember(db, query[:256], report["report"], list(refs.values()))
        db.execute(
            "INSERT INTO saved_research VALUES (?,?,?,?)",
            (note["id"], fingerprint, provider, json.dumps(report, ensure_ascii=False)),
        )
    db.execute(
        "INSERT OR REPLACE INTO research_requests VALUES (?,?,?)",
        (
            _key(db, query, budget, synthesize, research_model=research_model),
            note["id"],
            revision,
        ),
    )
    return dict(note, reused=bool(previous), cache_hit=False, report=report)
