"""Run these retrieval checks from the project root.

python3 -B -m unittest -v tests.test_retrieval_eval
GREPHOPPER_E5_DIR=.grephopper/e5 GREPHOPPER_TRANSLATE_DIR=.grephopper/translate \
  .grephopper/runtime/bin/python -B -m unittest -v tests.test_retrieval_eval

Only the second profile needs optional dependencies and local weights.
Hit and MRR use the primary function. Recall and full context also require
the related function when specified. For unanswerable questions the target
is a near miss and must be cited with the expected warning.
"""

import hashlib
import json
import os
import tempfile
import unittest
from collections import Counter, defaultdict
from pathlib import Path
from unittest.mock import patch

from grephopper import api, workspace

FIXTURES = Path(__file__).parent / "fixtures" / "retrieval"
SHA256 = {
    "delivery.py": "4ba66bdb5317976479f9ffa767bb5f1d5dbbd0ff0f51d29504283086b500c83e",
    "frames.ts": "98c83f6a01f4711fb0c09f4aa7a4d11c5734a02a5d36f6c600778f1143c72d7e",
    "questions.json": "642567471275df5bb0ef82db70061c7526eb8bc87f1fb6ae6cd317ae3fc44693",
}


class RetrievalEval(unittest.TestCase):
    def test_native(self):
        self.evaluate("native")

    def test_local_e5_and_marian(self):
        paths = {
            key: os.getenv(key, "").strip()
            for key in ("GREPHOPPER_E5_DIR", "GREPHOPPER_TRANSLATE_DIR")
        }
        for key, path in paths.items():
            if path:
                self.assertTrue(Path(path).expanduser().is_dir(), f"Invalid {key}")
        if not all(paths.values()):
            self.skipTest("Set both GREPHOPPER_E5_DIR and GREPHOPPER_TRANSLATE_DIR")
        self.evaluate("E5+Marian", **paths)

    def evaluate(self, profile, **models):
        # Isolate both profiles from unrelated providers and experimental flags.
        disabled = {key: "" for key in os.environ if key.startswith("GREPHOPPER_")}
        self.enterContext(patch.dict(os.environ, {**disabled, **models}))
        base = Path(self.enterContext(tempfile.TemporaryDirectory())).resolve()
        self.root = base / "corpus"
        self.root.mkdir()
        sources = {}
        for name, digest in SHA256.items():
            raw = (FIXTURES / name).read_bytes()
            self.assertEqual(hashlib.sha256(raw).hexdigest(), digest, name)
            sources[name] = raw
        cases = json.loads(sources.pop("questions.json"))
        self.lines = {}
        for name, raw in sources.items():
            (self.root / name).write_bytes(raw)
            self.lines[name] = raw.decode("utf-8").splitlines()
        self.db = workspace.connect(base / "index.sqlite")
        self.addCleanup(self.db.close)
        workspace.refresh(self.db, [str(self.root)], "native")
        # IDs contain the temporary root. Bind them to precise source locations.
        self.symbols = {
            row["id"]: (row["path"], row["name"], row["start"], row["end"])
            for row in self.db.execute("SELECT * FROM symbols WHERE kind='function'")
        }
        self.models = bool(models)
        groups = defaultdict(Counter)
        for case in cases:
            path = case["target"][0]
            language = {".py": "Python", ".ts": "TypeScript"}[Path(path).suffix]
            for locale, label, query in case["questions"]:
                with self.subTest(profile=profile, query=query):
                    stats = groups[f"{locale} {language}"]
                    self.check_query(case, label, query, stats, locale)

        groups["total"] = sum(groups.values(), Counter())
        for group, s in sorted(groups.items()):
            n = s["positive"]
            print(
                f"{profile} {group}  Hit@5={s['hits']}/{n} "
                f"MRR@5={s['rr'] / n:.3f} Recall@5={s['recall'] / n:.3f} "
                f"full@3000={s['full']}/{n} "
                f"negative_errors={s['negative'] - s['correct']}/{s['negative']} "
                f"citations={s['valid']}/{s['citations']}"
            )
        # A top-five hit alone would allow every answer to slip to fifth place.
        total = groups["total"]
        self.assertGreaterEqual(total["rr"] / total["positive"], 0.90)

    def check_query(self, case, label, query, stats, locale):
        target = tuple(case["target"])
        positive = label == "answerable"
        stats["positive" if positive else "negative"] += 1
        hits = api.invoke(self.db, "search", dict(query=query, limit=5))
        self.assertLessEqual(len(hits), 5)
        ranked = []
        for hit in hits:
            self.assertEqual(hit["repo"], str(self.root))
            span = (hit["path"], hit["name"], hit["start"], hit["end"])
            self.assertEqual(self.symbols[hit["id"]], span)
            ranked.append(span)
        context = api.invoke(
            self.db,
            "get_context",
            dict(query=query, budget=3000, assess=True, diagnostics=True),
        )
        response = json.dumps(context, ensure_ascii=False, separators=(",", ":"))
        self.assertLessEqual(len(response.encode()), 3 * context["estimated_tokens"])
        self.assertLessEqual(context["estimated_tokens"], 3000)
        vectors = any("embedding: cosine similarity" in h["reasons"] for h in hits)
        self.assertEqual(vectors, self.models)
        self.assertEqual(
            bool(context.get("query_translation")), self.models and locale == "ru"
        )

        cited = self.check_citations(context["evidence"], stats)
        assessment = context["assessment"]
        if positive:
            required = {target}
            if "related" in case:
                required.add(tuple(case["related"]))
            stats["hits"] += target in ranked
            stats["rr"] += 1 / (ranked.index(target) + 1) if target in ranked else 0
            stats["recall"] += len(required.intersection(ranked)) / len(required)
            stats["full"] += required.issubset(cited)
            self.assertLessEqual(required, set(ranked))
            self.assertLessEqual(required, set(cited))
            self.assertEqual(assessment["status"], "unverified")
        else:
            self.assertIn(target, cited)
            self.assertEqual(assessment["status"], label)
            # Each negative question ends in the exact requested comparison.
            condition = " ".join(query.removesuffix("?").split()[-3:])
            if label == "possible_counterevidence":
                self.assertEqual(assessment["evidence_index"], cited.index(target))
                # All four functions put the guard immediately after the declaration.
                self.assertEqual(assessment["line"], target[2] + 1)
                self.assertEqual(assessment["condition"], condition)
            else:
                self.assertEqual(assessment["missing"], [condition])
            stats["correct"] += 1

    def check_citations(self, evidence, stats):
        cited = []
        stats["citations"] += len(evidence)
        for row in evidence:
            self.assertEqual(row["repo"], str(self.root))
            path, start, end = row["path"], row["start"], row["end"]
            self.assertEqual(row["digest"], SHA256[path])
            file, name, first, last = self.symbols[row["symbol_id"]]
            self.assertEqual((path, row["symbol"]), (file, name))
            lines = self.lines[path]
            self.assertTrue(1 <= first <= start <= end <= last <= len(lines))
            self.assertEqual(row["text"], "\n".join(lines[start - 1 : end]))
            # A clipped distractor is fine. A clipped target cannot earn credit.
            cited.append((path, name, start, end))
            stats["valid"] += 1
        return cited
