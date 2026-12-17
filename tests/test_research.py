import hashlib
import json
import os
import sqlite3
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import MagicMock, patch

from grephopper import api, codex_model, local_model, mcp, search, workspace
from grephopper import research as r
from grephopper.research_model import resolve

HTTP_MODEL = {
    "GREPHOPPER_LLM_URL": "http://localhost:9000/v1/chat/completions",
    "GREPHOPPER_LLM_MODEL": "test",
}


class ResearchTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.root = Path(self.tmp.name)
        self.db = sqlite3.connect(":memory:")
        self.db.row_factory = sqlite3.Row
        self.db.executescript("""
        CREATE TABLE files(repo TEXT,path TEXT,digest TEXT,body TEXT,PRIMARY KEY(repo,path));
        CREATE TABLE symbols(id TEXT PRIMARY KEY,repo TEXT,path TEXT,name TEXT,kind TEXT,start INT,end INT,summary TEXT);
        CREATE TABLE edges(src TEXT,dst TEXT,kind TEXT,confidence REAL);
        """)
        self.add("target", "service.py", "def restore():\n    return True\n")
        self.add("caller", "ui.py", "def click():\n    restore()\n")
        self.add("test", "test_service.py", "def test_restore():\n    restore()\n")
        self.db.executemany(
            "INSERT INTO edges VALUES(?,?,?,?)",
            [("caller", "target", "calls", 1.0), ("test", "target", "calls", 1.0)],
        )
        self.target = dict(
            self.db.execute("SELECT * FROM symbols WHERE id='target'").fetchone()
        )
        self.mock = patch.object(r, "_search", return_value=[self.target])
        self.mock.start()

    def tearDown(self):
        self.mock.stop()
        self.db.close()
        self.tmp.cleanup()

    def add(self, ident, path, body):
        (self.root / path).write_text(body)
        self.db.execute(
            "INSERT INTO files VALUES(?,?,?,?)",
            (str(self.root), path, hashlib.sha256(body.encode()).hexdigest(), body),
        )
        self.db.execute(
            "INSERT INTO symbols VALUES(?,?,?,?,?,?,?,?)",
            (
                ident,
                str(self.root),
                path,
                ident,
                "function",
                1,
                len(body.splitlines()),
                "",
            ),
        )

    def test_incoming_impact_includes_test(self):
        impact = r.impact(self.db, "restore")
        self.assertEqual({"caller", "test"}, {n["id"] for n in impact["affected"]})
        self.assertEqual(["test"], [n["id"] for n in impact["candidate_tests"]])

    def test_trace_depth_zero_does_not_expand(self):
        self.assertEqual(1, len(r.trace(self.db, "restore", 0)["nodes"]))
        self.assertEqual(3, len(r.trace(self.db, "restore", 2)["nodes"]))

    def test_cited_research_and_freshness(self):
        result = r.research(self.db, "restore")
        self.assertTrue(result["evidence"])
        self.assertIn("[E1]", result["report"])
        self.assertTrue(all(e["fresh"] for e in result["evidence"]))
        (self.root / "service.py").write_text("changed")
        changed = r.research(self.db, "restore")
        self.assertFalse(changed["evidence"][0]["fresh"])
        self.assertTrue(any("Reindex" in w for w in changed["uncertainty"]))

    def test_default_does_not_call_models(self):
        with (
            patch.dict(os.environ, HTTP_MODEL, clear=True),
            patch.object(r.urllib.request, "build_opener") as request,
            patch("grephopper.local_model.complete") as local,
            patch("subprocess.Popen") as process,
        ):
            r.research(self.db, "restore")
            request.assert_not_called()
            local.assert_not_called()
            process.assert_not_called()

    def test_source_budget(self):
        result = r.research(self.db, "restore", budget=400)
        self.assertLessEqual(
            sum(len(e["text"].encode()) for e in result["evidence"]), 400
        )

    def test_long_unicode_line_is_clipped_with_coordinates(self):
        body = "def checkout(): # " + "🚀" * 400 + "\n    return 42\n"
        self.add("long", "long.py", body)
        symbol = dict(
            self.db.execute("SELECT * FROM symbols WHERE id='long'").fetchone()
        )
        evidence = r._evidence(self.db, [symbol], 400)
        self.assertEqual(len(evidence), 1)
        item = evidence[0]
        self.assertTrue(item["truncated"])
        self.assertEqual((item["start"], item["end"], item["column_start"]), (1, 1, 1))
        self.assertEqual(item["text"], body.split("\n")[0][: item["column_end"]])
        self.assertLessEqual(r._evidence_cost(item), 400)

    def test_physical_lines_preserve_unicode_separator(self):
        body = 'ITEM="first\u2028second"\n\ndef real_anchor():\n    pass\n'
        self.add("anchor", "anchor.py", body)
        symbol = dict(
            self.db.execute("SELECT * FROM symbols WHERE id='anchor'").fetchone()
        )
        symbol.update(start=3, end=4)
        item = r._evidence(self.db, [symbol], 1000)[0]
        self.assertEqual(item["text"], "def real_anchor():\n    pass")

    def test_empty_query(self):
        with self.assertRaises(ValueError):
            r.research(self.db, " ")

    def test_invalid_synthesis_citation(self):
        opener = MagicMock()
        opener.open.return_value.__enter__.return_value.read.return_value = json.dumps(
            {
                "choices": [
                    {
                        "message": {
                            "content": json.dumps(
                                {
                                    "claims": [
                                        {"text": "invention", "citations": ["E999"]}
                                    ]
                                }
                            )
                        }
                    }
                ]
            }
        ).encode()
        with (
            patch.dict(os.environ, HTTP_MODEL, clear=True),
            patch.object(r.urllib.request, "build_opener", return_value=opener),
        ):
            with self.assertRaisesRegex(ValueError, "unknown evidence"):
                r.research(self.db, "restore", synthesize=True)

    def test_valid_synthesis(self):
        opener = MagicMock()
        opener.open.return_value = self.response(
            {"claims": [{"text": "Restoration entry", "citations": ["E1"]}]}
        )
        with (
            patch.dict(os.environ, HTTP_MODEL, clear=True),
            patch.object(r.urllib.request, "build_opener", return_value=opener),
            patch("grephopper.local_model.complete", side_effect=AssertionError),
            patch("subprocess.Popen", side_effect=AssertionError),
        ):
            result = r.research(self.db, "restore", synthesize=True)
            request = opener.open.call_args.args[0]
            self.assertEqual(request.full_url, HTTP_MODEL["GREPHOPPER_LLM_URL"])
            self.assertEqual(json.loads(request.data)["model"], "test")
            self.assertEqual("Restoration entry [E1]", result["report"])
            self.assertEqual("model", result["synthesis"])

    def test_research_prefers_mlx_when_http_is_configured(self):
        with (
            patch.dict(os.environ, HTTP_MODEL, clear=True),
            patch.object(r.urllib.request, "build_opener", side_effect=AssertionError),
            patch("subprocess.Popen", side_effect=AssertionError),
        ):
            result = self.local_research("E1 | Local answer")
        self.assertEqual(result["report"], "Local answer [E1]")
        self.assertEqual(result["model_usage"]["output_tokens"], 17)

    def test_explicit_profiles_share_prompt_and_followup_evidence(self):
        self.add("receipt", "receipt.py", "def validate_receipt():\n    return True\n")
        (self.root / "config.json").write_text("{}")
        followup = "| НЕДОСТАТОЧНО ДАННЫХ: нужна проверка\nSEARCH receipt validation"
        replies = [followup + "\nSEARCH Receipt Validation", "E4 | Receipt found."]
        packets = []

        def remember(task, evidence):
            budget = 4000 if len(packets) % 2 else 2000
            self.assertLessEqual(sum(map(r._evidence_cost, evidence)), budget)
            packets.append(local_model._research_messages(task, evidence))
            return local_model._cited(replies[(len(packets) - 1) % 2])

        def mlx(directory, messages, limit):
            self.assertEqual(Path(directory), self.root.resolve())
            self.assertEqual(limit, 128)
            return remember(**json.loads(messages[-1]["content"])), 7

        def cloud(selection, task, evidence):
            counts = {"output_tokens": 7, "reasoning_output_tokens": 2}
            return remember(task, evidence), counts

        with (
            patch.dict(os.environ, dict(HTTP_MODEL, GREPHOPPER_MLX_DIR=str(self.root))),
            patch.object(r.urllib.request, "build_opener", side_effect=AssertionError),
            patch.object(local_model, "complete", side_effect=mlx) as local,
            patch.object(codex_model, "complete", side_effect=cloud) as remote,
        ):
            for name in ("qwen-local", "astra-low", "terra-low"):
                choice = resolve(name)
                out = r.research(
                    self.db, "restore", synthesize=True, research_model=choice
                )
                self.assertEqual(out["report"], "Receipt found. [E4]")
                self.assertEqual(out["evidence"][3]["path"], "receipt.py")
                usage = out["model_usage"]
                self.assertEqual(usage["profile"], name)
                self.assertEqual(usage["model"], choice.model)
                self.assertEqual(usage["calls"], 2)
                self.assertEqual(usage["output_tokens"], 14)
                self.assertLessEqual(usage["input_bytes"], 120000)
                self.assertEqual(packets[:2], packets[-2:])
            self.assertEqual(local.call_count, 2)
            self.assertEqual(remote.call_count, 4)

    def test_codex_abstention_unknown_usage_and_no_fallback(self):
        def run():
            return r.research(
                self.db, "restore", synthesize=True, research_model=resolve("terra-low")
            )

        with (
            patch.dict(os.environ, dict(HTTP_MODEL, GREPHOPPER_MLX_DIR="unused")),
            patch.object(r.urllib.request, "build_opener", side_effect=AssertionError),
            patch.object(local_model, "complete", side_effect=AssertionError),
            patch.object(codex_model, "complete") as remote,
        ):
            remote.return_value = (
                local_model._cited("NOT ENOUGH EVIDENCE\nSEARCH restore"),
                {},
            )
            result = run()
            self.assertTrue(result["abstained"])
            self.assertIsNone(result["model_usage"]["output_tokens"])
            self.assertEqual(result["model_usage"]["codex_usage"], [{}])
            remote.return_value = (local_model._cited("E999 | Unsupported"), {})
            with self.assertRaisesRegex(ValueError, "unknown evidence"):
                run()
            remote.side_effect = ValueError("provider unavailable")
            with self.assertRaisesRegex(ValueError, "provider unavailable"):
                run()
            with patch.object(r, "_fresh", return_value=False):
                self.assertEqual(run()["synthesis"], "skipped_no_fresh_evidence")
            self.assertEqual(remote.call_count, 3)

    def test_codex_checks_serialized_budget_before_launch(self):
        usage = dict(
            calls=1,
            max_calls=3,
            input_bytes=119900,
            max_input_bytes=120000,
            max_output_tokens_per_call=None,
        )
        with (
            patch.object(codex_model, "complete", side_effect=AssertionError),
            self.assertRaisesRegex(ValueError, "budget exhausted"),
        ):
            r._model_json(
                {"mode": "research"}, [], usage, selection=resolve("astra-low")
            )
        self.assertEqual(usage["calls"], 1)

    def git(self, *args):
        return subprocess.run(
            ["git", "-C", str(self.root), *args], capture_output=True, check=True
        )

    def test_review_real_diff_and_untracked(self):
        self.git("init", "-q")
        self.git("add", ".")
        self.git(
            "-c",
            "user.name=Test",
            "-c",
            "user.email=test@example.com",
            "commit",
            "-qm",
            "initial",
        )
        (self.root / "service.py").write_text("def restore():\n    return False\n")
        (self.root / "new.py").write_text("pass\n")
        result = r.review(self.db)
        self.assertFalse(result["errors"])
        changes = {c["path"]: c for c in result["changes"]}
        self.assertEqual(
            ["target"], [s["id"] for s in changes["service.py"]["symbols"]]
        )
        self.assertNotIn("new.py", changes)
        self.assertTrue(changes["service.py"]["impact"]["candidate_tests"])
        failed = r.review(self.db, base="--help")
        self.assertTrue(failed["errors"])

    def test_review_only_explains_current_rules_for_unindexed_changes(self):
        self.git("init", "-q")
        (self.root / "build").mkdir()
        paths = ["build/generated.py", "build/present.py", "other.py"]
        deleted = self.root / "build/deleted.py"
        deleted.write_text("before\n")
        for path in paths:
            (self.root / path).write_text("before\n")
        self.git("add", "-f", ".")
        self.git(
            "-c",
            "user.name=Test",
            "-c",
            "user.email=test@example.com",
            "commit",
            "-qm",
            "initial",
        )
        deleted.unlink()
        for path in paths:
            (self.root / path).write_text("after\n")
        # A previous index can contain a now-filtered path with no symbols.
        self.db.execute(
            "INSERT INTO files VALUES(?,?,?,?)",
            (str(self.root), "build/present.py", "digest", "after\n"),
        )
        result = r.review(self.db)
        self.assertFalse(result["errors"])
        changes = {c["path"]: c for c in result["changes"]}
        self.assertEqual(
            changes["build/generated.py"]["index_exclusion"],
            {"source": "builtin", "rule": "directory:build"},
        )
        for path in ("build/deleted.py", "build/present.py", "other.py"):
            self.assertNotIn("index_exclusion", changes[path])
        self.assertEqual(workspace.read(self.db, "build/present.py")["text"], "after")
        with self.assertRaisesRegex(
            ValueError,
            r"^Path excluded by indexing rules: 'build/absent\.py'"
            r".*source=builtin.*rule=directory:build",
        ):
            workspace.read(self.db, "build/absent.py")
        with self.assertRaisesRegex(ValueError, "Indexed path not found"):
            workspace.read(self.db, "src/adapters/out/store.py")

    def test_deleted_file_diff(self):
        self.git("init", "-q")
        self.git("add", ".")
        self.git(
            "-c",
            "user.name=Test",
            "-c",
            "user.email=test@example.com",
            "commit",
            "-qm",
            "initial",
        )
        (self.root / "service.py").unlink()
        result = r.review(self.db)
        self.assertEqual("D", result["changes"][0]["status"])
        self.assertEqual("target", result["changes"][0]["symbols"][0]["id"])

    def response(self, data):
        response = MagicMock()
        response.__enter__.return_value.read.return_value = json.dumps(
            {
                "choices": [{"message": {"content": json.dumps(data)}}],
                "usage": {"completion_tokens": 25},
            }
        ).encode()
        return response

    def test_iterative_research_finds_gap(self):
        self.add("receipt", "receipt.py", "def validate_receipt():\n    return True\n")
        self.mock.stop()
        opener = MagicMock()
        opener.open.side_effect = [
            self.response(
                {
                    "claims": [{"text": "Need validation", "citations": ["E1"]}],
                    "follow_up_queries": ["receipt validation"],
                }
            ),
            self.response(
                {
                    "claims": [
                        {"text": "Receipt validation is present", "citations": ["E4"]}
                    ]
                }
            ),
        ]
        with (
            patch.object(r, "_guided_evidence", wraps=r._guided_evidence) as guided,
            patch.dict(os.environ, HTTP_MODEL, clear=True),
            patch.object(r.urllib.request, "build_opener", return_value=opener),
        ):
            result = r.research(self.db, "restore", budget=4000, synthesize=True)
            self.assertEqual(2, result["model_usage"]["calls"])
            self.assertEqual("receipt validation", guided.call_args.args[1])
            self.assertIn("[E4]", result["report"])
            self.assertEqual(2, len(result["iterations"]))
            self.assertEqual(50, result["model_usage"]["output_tokens"])

    def test_explicit_abstention_can_request_more_evidence(self):
        self.add("receipt", "receipt.py", "def validate_receipt():\n    return True\n")
        self.mock.stop()

        def answer(_task, evidence, _usage):
            receipt = next((e for e in evidence if e["path"] == "receipt.py"), None)
            if receipt is None:
                return {
                    "claims": [],
                    "abstain": True,
                    "follow_up_queries": ["receipt validation"],
                }
            return {"claims": [{"text": "Receipt found", "citations": [receipt["id"]]}]}

        with patch.object(r, "_model_json", side_effect=answer) as model:
            result = r.research(self.db, "restore", synthesize=True)
            self.assertEqual(2, model.call_count)
            self.assertNotIn("abstained", result)

        with patch.object(
            r, "_model_json", return_value={"claims": [], "abstain": True}
        ):
            result = r.research(self.db, "Как работает restore?", synthesize=True)
            self.assertTrue(result["abstained"])
            self.assertIn("Недостаточно", result["report"])

    def local_research(self, *replies):
        mlx = MagicMock()
        mlx.stream_generate.side_effect = [
            [SimpleNamespace(text=reply, finish_reason="stop", generation_tokens=17)]
            for reply in replies
        ]
        with (
            patch.dict(os.environ, {"GREPHOPPER_MLX_DIR": "local"}),
            patch.dict(
                sys.modules, {"mlx_lm": mlx, "mlx_lm.sample_utils": MagicMock()}
            ),
            patch("grephopper.local_model._load", return_value=(object(), MagicMock())),
        ):
            return r.research(self.db, "restore", synthesize=True)

    def test_local_abstention_searches_once_and_cites_new_evidence(self):
        self.add("receipt", "receipt.py", "def validate_receipt():\n    return True\n")
        with patch.object(r, "_guided_evidence", wraps=r._guided_evidence) as guided:
            result = self.local_research(
                " | НЕДОСТАТОЧНО ДАННЫХ: нет кода проверки.\n"
                "SEARCH: receipt validation\nSEARCH Receipt Validation",
                "E4 | Receipt found.",
            )
        self.assertEqual(
            [call.args[1] for call in guided.call_args_list],
            ["restore", "receipt validation"],
        )
        self.assertEqual(result["model_usage"]["calls"], 2)
        receipt = next(e for e in result["evidence"] if e["path"] == "receipt.py")
        self.assertEqual(receipt["id"], "E4")
        self.assertEqual(result["report"], "Receipt found. [E4]")
        self.assertNotIn("abstained", result)

    def test_local_abstention_with_repeated_query_keeps_no_claims(self):
        result = self.local_research(
            "E1 | НЕДОСТАТОЧНО ДАННЫХ. Нет кода.\nSEARCH RESTORE"
        )
        self.assertEqual(result["model_usage"]["calls"], 1)
        self.assertTrue(result["abstained"])
        self.assertEqual(result["claims"], [])
        self.assertEqual(
            result["report"], "Not enough evidence in the retrieved excerpts."
        )

    def test_local_abstention_preserves_followup_limits(self):
        for searches in ["SEARCH a\nSEARCH b\nSEARCH c", "SEARCH " + "x" * 401]:
            with (
                self.subTest(searches=searches),
                self.assertRaisesRegex(ValueError, "Invalid model follow-up queries"),
            ):
                self.local_research(f"| НЕДОСТАТОЧНО ДАННЫХ\n{searches}")

    def test_local_abstention_stops_at_model_call_limit(self):
        self.add("receipt", "receipt.py", "def receipt():\n    pass\n")
        self.add("invoice", "invoice.py", "def invoice():\n    pass\n")
        with patch.object(r, "_guided_evidence", wraps=r._guided_evidence) as guided:
            result = self.local_research(
                "| НЕДОСТАТОЧНО ДАННЫХ\nSEARCH receipt",
                "| НЕДОСТАТОЧНО ДАННЫХ\nSEARCH invoice",
                "| НЕДОСТАТОЧНО ДАННЫХ\nSEARCH billing",
            )
        self.assertEqual(
            [call.args[1] for call in guided.call_args_list],
            ["restore", "receipt", "invoice"],
        )
        self.assertEqual(result["model_usage"]["calls"], 3)
        self.assertTrue(result["abstained"])
        self.assertEqual(result["claims"], [])

    def test_review_model_only_sends_indexed_current_source(self):
        self.git("init", "-q")
        self.git("add", ".")
        self.git(
            "-c",
            "user.name=Test",
            "-c",
            "user.email=test@example.com",
            "commit",
            "-qm",
            "initial",
        )
        body = "def restore():\n    return False\n"
        (self.root / "service.py").write_text(body)
        (self.root / "secret.env").write_text("SECRET_MUST_NOT_LEAVE_MACHINE")
        self.db.execute(
            "UPDATE files SET body=?,digest=? WHERE path='service.py'",
            (body, hashlib.sha256(body.encode()).hexdigest()),
        )
        opener = MagicMock()
        opener.open.return_value = self.response(
            {
                "findings": [
                    {
                        "text": "Restore returns False",
                        "citations": ["E1"],
                        "path": "service.py",
                        "line": 2,
                        "severity": "medium",
                    }
                ]
            }
        )
        with (
            patch.dict(os.environ, HTTP_MODEL, clear=True),
            patch.object(r.urllib.request, "build_opener", return_value=opener),
        ):
            result = r.review(self.db, synthesize=True)
            self.assertEqual(1, len(result["changes"][0]["findings"]))
            request = opener.open.call_args.args[0]
            self.assertEqual(json.loads(request.data)["model"], "test")
            self.assertNotIn("SECRET_MUST_NOT_LEAVE_MACHINE", request.data.decode())
            self.assertNotIn("return True", request.data.decode())
            self.assertIn("return False", request.data.decode())
            bad = {
                "findings": [
                    {
                        "text": "invalid",
                        "citations": ["E1"],
                        "path": "service.py",
                        "line": 1,
                        "severity": "medium",
                    }
                ]
            }
            opener.open.return_value = self.response(bad)
            with self.assertRaisesRegex(ValueError, "outside changed"):
                r.review(self.db, synthesize=True)

    def test_review_roots_settings_survives_empty_index(self):
        self.git("init", "-q")
        self.git("add", ".")
        self.git(
            "-c",
            "user.name=Test",
            "-c",
            "user.email=test@example.com",
            "commit",
            "-qm",
            "initial",
        )
        self.db.execute("CREATE TABLE settings(key TEXT PRIMARY KEY,value TEXT)")
        self.db.execute(
            "INSERT INTO settings VALUES('roots',?)", (json.dumps([str(self.root)]),)
        )
        self.db.execute("DELETE FROM files")
        self.db.execute("DELETE FROM symbols")
        (self.root / "service.py").unlink()
        result = r.review(self.db)
        self.assertEqual("D", result["changes"][0]["status"])

    def test_model_helper_and_budget(self):
        opener = MagicMock()
        opener.open.return_value = self.response({"summary": "Useful"})
        with (
            patch.dict(os.environ, HTTP_MODEL, clear=True),
            patch.object(r.urllib.request, "build_opener", return_value=opener),
            patch("subprocess.Popen", side_effect=AssertionError),
        ):
            self.assertEqual(
                "Useful", r.model_json("summarize", {"source": "pass"})["summary"]
            )
            with self.assertRaisesRegex(ValueError, "budget exhausted"):
                r.model_json("summarize", {"source": "x" * 121000})
            opener.open.assert_called_once()

    def test_exact_impact_does_not_seed_graph_consumers(self):
        self.mock.stop()
        with patch.object(
            r,
            "_search",
            return_value=[
                self.target,
                dict(
                    self.db.execute(
                        "SELECT * FROM symbols WHERE id='caller'"
                    ).fetchone()
                ),
            ],
        ) as search:
            result = r.impact(self.db, "target")
            search.assert_not_called()
            self.assertEqual("exact", result["resolution"])
            self.assertEqual({"caller", "test"}, {s["id"] for s in result["affected"]})

    def test_impact_ambiguous_names_require_id(self):
        self.db.execute(
            "UPDATE symbols SET name='restore' WHERE id IN ('target','caller')"
        )
        result = r.impact(self.db, "restore")
        self.assertTrue(result["ambiguous"])
        self.assertEqual([], result["changed"])
        self.assertEqual(2, len(result["candidates"]))

    def test_followup_hit_already_in_graph_gets_reserved_budget(self):
        overhead = len((str(self.root) + "late.py1").encode()) + 100
        self.add("late", "late.py", ("x" * max(1, 270 - overhead) + "\n") * 80)
        self.db.execute("INSERT INTO edges VALUES ('target','late','calls',1.0)")
        self.mock.stop()
        seen = []

        def answer(task, evidence, usage):
            seen.append(evidence)
            if len(seen) == 1:
                self.assertNotIn("late", {e["symbol_id"] for e in evidence})
                return {
                    "claims": [
                        {"text": "Missing gap", "citations": [evidence[0]["id"]]}
                    ],
                    "follow_up_queries": ["late logic"],
                }
            item = next(e for e in evidence if e["symbol_id"] == "late")
            return {
                "claims": [{"text": "Found missing logic", "citations": [item["id"]]}]
            }

        with patch.object(r, "_model_json", side_effect=answer):
            result = r.research(self.db, "restore", budget=1600, synthesize=True)
            self.assertEqual(2, len(seen))
            for previous in seen[0]:
                self.assertIn(previous, seen[1])
            self.assertTrue(any(e["symbol_id"] == "late" for e in result["evidence"]))

    def test_synthesis_uses_guided_source_and_retains_its_digest(self):
        body = (
            "def resolve_endpoint():\n"
            + '    """Routing notes.\n'
            + "    Configuration is loaded at startup.\n" * 75
            + '    """\n    return 7341\n'
        )
        self.add("resolve_endpoint", "routing.py", body)
        query = "Why does resolve_endpoint() return 7341?"
        budget = 1000
        given = []

        def answer(task, evidence, _usage):
            given.extend(evidence)
            item = next(e for e in evidence if "return 7341" in e["text"])
            return {"claims": [{"text": "Returns 7341", "citations": [item["id"]]}]}

        with patch.object(r, "_model_json", side_effect=answer):
            response = mcp.dispatch(
                {
                    "jsonrpc": "2.0",
                    "id": 1,
                    "method": "tools/call",
                    "params": {
                        "name": "research",
                        "arguments": {
                            "query": query,
                            "budget": budget,
                            "synthesize": True,
                        },
                    },
                },
                lambda name, args: api.invoke(self.db, name, args, synthesis=True),
                synthesis=True,
            )
        self.assertFalse(response["result"]["isError"], response)
        report = json.loads(response["result"]["content"][0]["text"])
        self.assertLessEqual(sum(map(r._evidence_cost, given)), budget // 2)
        self.assertEqual(report["evidence"], given)
        item = next(e for e in given if "return 7341" in e["text"])
        self.assertEqual(item["symbol_id"], "resolve_endpoint")
        self.assertEqual(item["digest"], hashlib.sha256(body.encode()).hexdigest())
        self.assertEqual(
            item["text"], "\n".join(body.splitlines()[item["start"] - 1 : item["end"]])
        )
        public = search.context(self.db, query, mode="research")
        self.assertNotIn("_ranked", public)
        self.assertNotIn("symbol_id", public["evidence"][0])

        updated = body.replace("7341", "7342")
        (self.root / "routing.py").write_text(updated)
        self.db.execute(
            "UPDATE files SET digest=?, body=? WHERE path='routing.py'",
            (hashlib.sha256(updated.encode()).hexdigest(), updated),
        )
        self.assertFalse(r._fresh(self.db, item))
        self.assertTrue(r._fresh(self.db, {"repo": item["repo"], "path": item["path"]}))

    def test_synthesis_reserves_bytes_for_both_named_definitions(self):
        body = 'def baz_qux(): return "' + "a" * 1550 + '"\n'
        self.add("baz_qux", "baz_qux.py", body)
        self.add("foo_bar", "foo_bar.py", "def foo_bar(): return 42\n")
        query = "Compare foo_bar() and baz_qux()"

        evidence, _ = r._guided_evidence(self.db, query, 1800)

        by_name = {item["name"]: item for item in evidence}
        self.assertIn("return 42", by_name["foo_bar"]["text"])
        self.assertTrue(by_name["baz_qux"]["truncated"])
        self.assertLessEqual(sum(map(r._evidence_cost, evidence)), 1800)

    def test_followup_does_not_repeat_a_shorter_slice_of_the_same_line(self):
        body = 'def foo_bar(): return "' + "a" * 1500 + '"\n'
        self.add("foo_bar", "foo_bar.py", body)
        evidence, _ = r._guided_evidence(self.db, "foo_bar()", 330)
        self.assertEqual(128, evidence[0]["column_end"])
        updated, _ = r._guided_evidence(
            self.db, "foo_bar() code", 550, existing=evidence
        )
        self.assertEqual(1, sum(e["path"] == "foo_bar.py" for e in updated))

    def test_synthesis_rejects_source_refreshed_during_inference(self):
        def answer(task, evidence, _usage):
            item = next(e for e in evidence if e["path"] == "service.py")
            body = "def restore():\n    return False\n"
            (self.root / item["path"]).write_text(body)
            self.db.execute(
                "UPDATE files SET digest=?, body=? WHERE path=?",
                (hashlib.sha256(body.encode()).hexdigest(), body, item["path"]),
            )
            return {"claims": [{"text": "Restores", "citations": [item["id"]]}]}

        with patch.object(r, "_model_json", side_effect=answer):
            with self.assertRaisesRegex(ValueError, "Source changed during research"):
                r.research(self.db, "restore", synthesize=True)

    def test_synthesis_rejects_stale_citation_from_prior_round(self):
        self.add("receipt", "receipt.py", "def validate_receipt():\n    return True\n")

        def find_evidence(db, query, budget, existing=()):
            evidence, ranked = collect(db, query, budget, existing)
            if existing:
                for item in evidence:
                    (self.root / item["path"]).write_text("# source changed\n")
            return evidence, ranked

        collect = r._guided_evidence
        reply = {
            "claims": [{"text": "Restores", "citations": ["E1"]}],
            "follow_up_queries": ["receipt validation"],
        }
        with (
            patch.object(r, "_guided_evidence", side_effect=find_evidence) as guided,
            patch.object(r, "_model_json", return_value=reply) as model,
            self.assertRaisesRegex(ValueError, "Source changed during research"),
        ):
            r.research(self.db, "restore", synthesize=True)
        self.assertEqual(2, guided.call_count)
        self.assertEqual(1, model.call_count)

    def test_git_subdirectory_scope_and_environment(self):
        parent = self.root
        self.git("init", "-q")
        self.db.execute("DELETE FROM files")
        self.db.execute("DELETE FROM symbols")
        self.db.execute("DELETE FROM edges")
        self.root = parent / "scope"
        self.root.mkdir()
        self.add("literal", ":(glob)*.py", "def literal():\n    return True\n")
        (parent / "outside.py").write_text("return True\n")
        self.git("add", ".")
        subprocess.run(
            ["git", "-C", str(parent), "add", "."], check=True, capture_output=True
        )
        self.git(
            "-c",
            "user.name=Test",
            "-c",
            "user.email=test@example.com",
            "commit",
            "-qm",
            "initial",
        )
        (self.root / ":(glob)*.py").write_text("def literal():\n    return False\n")
        (parent / "outside.py").write_text("return False\n")
        with patch.dict(
            os.environ,
            {
                "GIT_DIR": "/nonexistent-git",
                "GIT_WORK_TREE": "/nonexistent-tree",
                "GIT_INDEX_FILE": "/nonexistent-index",
            },
        ):
            result = r.review(self.db)
        self.assertEqual([], result["errors"])
        self.assertEqual([":(glob)*.py"], [c["path"] for c in result["changes"]])
        self.assertTrue(result["changes"][0]["hunks"])

    def test_indexed_untracked_gets_hunks_impact_and_review(self):
        self.git("init", "-q")
        self.git("add", ".")
        self.git(
            "-c",
            "user.name=Test",
            "-c",
            "user.email=test@example.com",
            "commit",
            "-qm",
            "initial",
        )
        self.add("new", "new.py", "def new():\n    return False\n")
        self.db.execute("INSERT INTO edges VALUES('test','new','calls',1.0)")
        with patch.object(r, "_model_json", return_value={"findings": []}) as model:
            result = r.review(self.db, synthesize=True)
        item = next(c for c in result["changes"] if c["path"] == "new.py")
        self.assertEqual(2, item["hunks"][0]["new_count"])
        self.assertTrue(item["impact"]["candidate_tests"])
        self.assertEqual("model", item["synthesis"])
        model.assert_called_once()

    def test_review_centers_changed_line_in_large_symbol(self):
        original = "def restore():\n" + "    pass\n" * 3000
        (self.root / "service.py").write_text(original)
        self.git("init", "-q")
        self.git("add", ".")
        self.git(
            "-c",
            "user.name=Test",
            "-c",
            "user.email=test@example.com",
            "commit",
            "-qm",
            "initial",
        )
        lines = original.splitlines()
        lines[2800] = "    return False"
        current = "\n".join(lines) + "\n"
        (self.root / "service.py").write_text(current)
        self.db.execute(
            "UPDATE files SET body=?,digest=? WHERE path='service.py'",
            (current, hashlib.sha256(current.encode()).hexdigest()),
        )
        self.db.execute("UPDATE symbols SET end=3001 WHERE id='target'")
        with patch.object(
            r,
            "_model_json",
            return_value={
                "findings": [
                    {
                        "text": "Potential early return",
                        "citations": ["E1"],
                        "path": "service.py",
                        "line": 2801,
                        "severity": "medium",
                    }
                ]
            },
        ) as model:
            result = r.review(self.db, synthesize=True)
        change = result["changes"][0]
        self.assertFalse(change["coverage_incomplete"])
        self.assertLessEqual(change["evidence"][0]["start"], 2801)
        self.assertGreaterEqual(change["evidence"][0]["end"], 2801)
        self.assertIn("return False", model.call_args.args[1][0]["text"])


if __name__ == "__main__":
    unittest.main()
