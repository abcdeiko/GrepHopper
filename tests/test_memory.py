import hashlib
import json
import os
import tempfile
import unittest
from contextlib import closing
from pathlib import Path
from unittest.mock import patch

from grephopper import __version__, api, mcp, memory
from grephopper import workspace as ws
from grephopper.research_model import resolve

REPLY = '{"claims":[{"text":"The invoice is 17","citations":["E1"]}]}'


class ResearchMemory(unittest.TestCase):
    def setUp(self):
        env = patch.dict(os.environ, GREPHOPPER_E5_DIR="", GREPHOPPER_EMBED_MODEL="")
        env.start()
        self.addCleanup(env.stop)
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name).resolve()
        self.db = ws.connect(self.root / "db.sqlite3")
        self.addCleanup(self.db.close)
        self.src = self.root / "price.py"
        self.src.write_text("def compute_invoice():\n    return 17\n")
        self.sync()

    def sync(self):
        ws.refresh(self.db, [str(self.root)], "native")

    def test_capture_and_reopen_without_model(self):
        result = memory.capture(self.db, "compute_invoice")
        uid = result["id"]
        self.assertEqual(result["status"], "draft")
        self.assertTrue(memory.capture(self.db, "compute_invoice")["reused"])
        ws.verify(self.db, uid)
        self.assertEqual(len(ws.memory(self.db, query="INVOICE")), 1)
        with patch("grephopper.research.research", side_effect=AssertionError):
            detail = memory.detail(self.db, uid)
        self.assertTrue(detail["usable_as_verified"])
        self.assertEqual(
            detail["report"]["evidence"][0]["text"], self.src.read_text().rstrip()
        )
        self.assertEqual(
            detail["sources"][0]["digest"], detail["report"]["evidence"][0]["digest"]
        )
        self.src.write_text("def compute_invoice():\n    return 22\n")
        self.sync()
        old = memory.detail(self.db, uid)
        self.assertEqual(old["stale_reason"], "source_changed_or_removed")
        self.assertFalse(old["usable_as_verified"])
        self.assertFalse(old["report"]["evidence"][0]["fresh"])
        self.assertTrue(old["report"]["evidence"][0]["fresh_at_capture"])
        self.assertIn("17", old["report"]["evidence"][0]["text"])
        self.assertNotEqual(memory.capture(self.db, "compute_invoice")["id"], uid)

    def test_capture_does_not_save_research_under_a_newer_source_digest(self):
        source = ws.source

        def refreshed_source(db, path, repo):
            self.src.write_text("def compute_invoice():\n    return 22\n")
            self.sync()
            return source(db, path, repo)

        model_reply = {"claims": [{"text": "The invoice is 17", "citations": ["E1"]}]}
        for synthesize in (False, True):
            with self.subTest(synthesize=synthesize):
                self.src.write_text("def compute_invoice():\n    return 17\n")
                self.sync()
                with (
                    patch("grephopper.research._model_json", return_value=model_reply),
                    patch.object(ws, "source", side_effect=refreshed_source),
                    self.assertRaisesRegex(
                        ValueError, "Source changed during research"
                    ),
                ):
                    memory.capture(self.db, "compute_invoice", synthesize=synthesize)
                self.assertEqual([], ws.memory(self.db))

    def test_changed_neighborhood_but_unchanged_source(self):
        uid = ws.remember(
            self.db, "Price", "Known consumers", [{"path": "price.py"}], True
        )["id"]
        caller = self.root / "consumer.py"
        caller.write_text("def unrelated():\n    return 1\n")
        self.sync()
        self.assertTrue(memory.detail(self.db, uid)["usable_as_verified"])
        caller.write_text("def checkout():\n    return compute_invoice()\n")
        self.sync()
        self.assertEqual(
            memory.detail(self.db, uid)["stale_reason"],
            "direct_dependency_or_consumer_changed",
        )
        uid = ws.remember(
            self.db, "Price", "Checkout uses price", [{"path": "price.py"}], True
        )["id"]
        caller.write_text("def checkout():\n    return compute_invoice()+1\n")
        self.sync()
        self.assertEqual(memory.detail(self.db, uid)["status"], "stale")

    def test_legacy_note_migration_and_fast_path(self):
        self.db.execute("INSERT INTO notes VALUES ('old','old','body','verified')")
        self.db.execute(
            "INSERT INTO note_sources SELECT 'old',repo,path,digest FROM files"
        )
        self.db.execute("DELETE FROM settings WHERE key='memory_revision'")
        self.sync()
        self.assertTrue(memory.detail(self.db, "old")["usable_as_verified"])
        with patch("grephopper.memory._neighborhood", side_effect=AssertionError):
            self.sync()
        self.src.unlink()
        self.sync()
        self.assertFalse(memory.detail(self.db, "old")["usable_as_verified"])

    def test_write_and_model_permissions_are_independent(self):
        req = dict(
            jsonrpc="2.0",
            id=1,
            method="tools/call",
            params=dict(name="save_research", arguments=dict(query="compute_invoice")),
        )

        def call(name, args):
            return api.invoke(self.db, name, args)

        self.assertEqual(mcp.dispatch(req, call)["error"]["code"], -32602)
        self.assertEqual(
            mcp.dispatch(req, call, synthesis=True)["error"]["code"], -32602
        )
        self.assertFalse(mcp.dispatch(req, call, write=True)["result"]["isError"])
        req["params"]["arguments"]["synthesize"] = True
        self.assertEqual(mcp.dispatch(req, call, write=True)["error"]["code"], -32602)
        self.assertFalse(api.schema("save_research")["annotations"]["readOnlyHint"])

    def test_missing_evidence_not_saved(self):
        with self.assertRaises(ValueError):
            memory.capture(self.db, "zzzabsent")
        self.assertEqual(ws.memory(self.db), [])

    def test_repeated_request_skips_inference_and_force_bypasses_cache(self):
        with patch("grephopper.research.research", wraps=memory.research.research) as run:
            first = memory.capture(self.db, "compute_invoice")
            self.sync()
            hit = memory.capture(self.db, "compute_invoice")
            self.assertTrue(hit["cache_hit"])
            self.assertEqual(run.call_count, 1)
            forced = memory.capture(self.db, "compute_invoice", force=True)
            self.assertFalse(forced["cache_hit"])
            self.assertEqual(forced["id"], first["id"])
            self.assertEqual(run.call_count, 2)
            (self.root / "other.py").write_text("def other(): return True")
            self.sync()
            self.assertFalse(memory.capture(self.db, "compute_invoice")["cache_hit"])
            ws.verify(self.db, first["id"])
            self.assertFalse(memory.capture(self.db, "compute_invoice")["cache_hit"])
            self.assertGreaterEqual(run.call_count, 4)

    def capture_model(self, selection, *, force=False):
        return memory.capture(
            self.db,
            "compute_invoice",
            synthesize=True,
            force=force,
            research_model=selection,
        )

    @patch.dict(os.environ, clear=True)
    def test_identical_reports_are_reused_only_for_the_selected_model(self):
        cloud = self.enterContext(
            patch("grephopper.codex_model.complete", return_value=(REPLY, {}))
        )
        local = self.enterContext(
            patch("grephopper.local_model.complete", return_value=(REPLY, 12))
        )
        selections = [resolve("astra-low"), resolve("terra-low")]
        for name in ("weights-1", "weights-2"):
            root = self.root / name
            root.mkdir()
            (root / "config.json").write_text("{}")
            os.environ["GREPHOPPER_MLX_DIR"] = str(root)
            selections.append(resolve("qwen-local"))
        ids = {}
        for selection in selections:
            result = self.capture_model(selection)
            self.assertFalse(result["cache_hit"])
            self.assertFalse(result["reused"])
            ids[selection] = result["id"]
            detail = memory.detail(self.db, result["id"])
            self.assertEqual(detail["provider"], selection.identity)
            self.assertEqual(detail["report"]["model_usage"]["model"], selection.model)
        self.assertEqual(len(set(ids.values())), len(selections))
        os.environ.update(
            GREPHOPPER_LLM_MODEL="unused",
            GREPHOPPER_LLM_URL="unused",
            GREPHOPPER_MLX_DIR="unused",
        )
        for selection, uid in ids.items():
            hit = self.capture_model(selection)
            self.assertTrue(hit["cache_hit"])
            self.assertEqual(hit["id"], uid)
        self.assertEqual((cloud.call_count, local.call_count), (2, 2))
        self.assertEqual(
            [call.args[0] for call in local.call_args_list],
            [
                selection.model
                for selection in selections
                if selection.provider == "mlx"
            ],
        )
        astra = selections[0]
        cloud.return_value = (REPLY, {"output_tokens": 23})
        forced = self.capture_model(astra, force=True)
        self.assertFalse(forced["cache_hit"])
        self.assertEqual(forced["id"], ids[astra])
        self.assertEqual(cloud.call_count, 3)

    @patch.dict(os.environ, GREPHOPPER_MLX_DIR="legacy", clear=True)
    def test_legacy_synthesized_request_and_report_survive_reopen(self):
        with patch("grephopper.local_model.complete", return_value=(REPLY, 12)):
            saved = memory.capture(self.db, "compute_invoice", synthesize=True)
        self.db.commit()
        # The pre-profile cache key includes all three generator settings.
        params = [
            __version__,
            "compute_invoice",
            4000,
            True,
            None,
            [None] * 5 + ["legacy", None, None],
            "guided-cited-v8",
        ]
        expected = hashlib.sha256(json.dumps(params).encode()).hexdigest()
        with (
            closing(ws.connect(self.root / "db.sqlite3")) as db,
            patch("grephopper.research.research", side_effect=AssertionError),
        ):
            key = db.execute("SELECT request_key FROM research_requests").fetchone()[0]
            self.assertEqual(key, expected)
            self.assertEqual(memory.detail(db, saved["id"])["provider"], "legacy")
            hit = memory.capture(db, "compute_invoice", synthesize=True)
            self.assertTrue(hit["cache_hit"])
            self.assertEqual(hit["id"], saved["id"])

    def test_explicit_model_errors_do_not_create_or_overwrite_records(self):
        selection = resolve("astra-low")
        with self.assertRaisesRegex(ValueError, "requires synthesis"):
            memory.capture(self.db, "compute_invoice", research_model=selection)
        with patch("grephopper.codex_model.complete") as cloud:
            cloud.side_effect = ValueError("provider failed")
            with self.assertRaisesRegex(ValueError, "provider failed"):
                self.capture_model(selection)
            for table in ("notes", "saved_research", "research_requests"):
                self.assertIsNone(self.db.execute(f"SELECT 1 FROM {table}").fetchone())
            cloud.side_effect = None
            cloud.return_value = (REPLY, {})
            first = self.capture_model(selection)
            cloud.side_effect = ValueError("provider failed")
            with self.assertRaisesRegex(ValueError, "provider failed"):
                self.capture_model(selection, force=True)
            self.assertEqual(self.capture_model(selection)["id"], first["id"])

    def test_explicit_profile_does_not_reuse_stale_research(self):
        selection = resolve("terra-low")
        with patch("grephopper.codex_model.complete", return_value=(REPLY, {})) as cloud:
            first = self.capture_model(selection)
            self.src.write_text("def compute_invoice():\n    return 22\n")
            self.sync()
            cloud.return_value = (REPLY.replace("17", "22"), {})
            new = self.capture_model(selection)
        self.assertEqual(cloud.call_count, 2)
        self.assertFalse(new["cache_hit"])
        self.assertNotEqual(first["id"], new["id"])
        self.assertEqual(memory.detail(self.db, first["id"])["status"], "stale")

    def test_behavior_profile_separates_only_synthesized_research(self):
        def keys():
            return [
                memory._key(self.db, "Как считается цена?", 4000, s)
                for s in (False, True)
            ]

        with patch.dict(os.environ, GREPHOPPER_BEHAVIOR="0"):
            plain, synthesized = keys()
        with patch.dict(os.environ, GREPHOPPER_BEHAVIOR="1"):
            unchanged, experimental = keys()
        self.assertEqual(plain, unchanged)
        self.assertNotEqual(synthesized, experimental)

    def test_joint_packing_separates_only_synthesized_research(self):
        def keys(flag):
            with patch.dict(os.environ, GREPHOPPER_JOINT_PACK=flag):
                return [memory._key(self.db, "invoice", 4000, s) for s in (False, True)]

        plain, synthesized = keys("0")
        unchanged, experimental = keys("1")
        self.assertEqual(plain, unchanged)
        self.assertNotEqual(synthesized, experimental)

    def test_pair_rank_separates_reports_without_changing_provider_selection(self):
        provider = resolve("astra-low")

        def keys(flag):
            with patch.dict(os.environ, GREPHOPPER_PAIR_RANK=flag):
                return (
                    memory._key(self.db, "tax", 4000, False),
                    memory._key(self.db, "tax", 4000, True),
                    memory._key(self.db, "tax", 4000, True, research_model=provider),
                )

        old, new = keys("0"), keys("1")
        self.assertEqual(old[0], new[0])
        self.assertEqual(len(set(old[1:] + new[1:])), 4)

    def test_more_vectors_make_cached_research_ineligible(self):
        class Provider:
            identity = "fixture"

            def embed(self, texts):
                return [[1.0, 0.0] for _ in texts]

        (self.root / "extra.py").write_text(
            "\n".join(f"def extra_{i}(): return {i}" for i in range(90))
        )
        self.sync()
        with patch("grephopper.search.configured_embeddings", return_value=Provider()):
            memory.capture(self.db, "compute_invoice")
            self.assertTrue(memory.capture(self.db, "compute_invoice")["cache_hit"])
            self.assertGreater(memory.search.prewarm(self.db)["new"], 0)
            self.assertFalse(memory.capture(self.db, "compute_invoice")["cache_hit"])

    def test_budget_specific_report(self):
        memory.capture(self.db, "compute_invoice", budget=1000)
        memory.capture(self.db, "compute_invoice", budget=4000)
        result = memory.capture(self.db, "compute_invoice", budget=4000)
        self.assertTrue(result["cache_hit"])
        self.assertEqual(result["report"]["source_budget"], 4000)
