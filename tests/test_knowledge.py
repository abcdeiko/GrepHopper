import os
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from grephopper import knowledge, workspace


class Knowledge(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        root = Path(tmp.name).resolve()
        self.source = root / "feature.py"
        self.source.write_text(
            "def charge():\n    return True\ndef checkout():\n    return charge()\n"
        )
        self.db = workspace.connect(root / "index.sqlite3")
        self.addCleanup(self.db.close)
        self.sync()

    def sync(self):
        workspace.refresh(self.db, [str(self.source.parent)], "native")

    def test_directed(self):
        ids = dict(self.db.execute("SELECT name,id FROM symbols"))
        self.assertTrue(
            knowledge.path_between(self.db, ids["checkout"], ids["charge"])["found"]
        )
        self.assertFalse(
            knowledge.path_between(self.db, ids["charge"], ids["checkout"])["found"]
        )

    def test_enrichment_uses_configured_local_model(self):
        reply = '{"description":"Accept payment","topics":["Billing"]}'
        with (
            patch.dict(os.environ, GREPHOPPER_MLX_DIR="local", clear=True),
            patch("grephopper.local_model.complete", return_value=(reply, 12)) as local,
            patch("urllib.request.build_opener", side_effect=AssertionError),
            patch("subprocess.Popen", side_effect=AssertionError),
        ):
            self.assertEqual(knowledge.enrich(self.db, limit=1)["count"], 1)
        local.assert_called_once()
        self.assertEqual(local.call_args.args[0], "local")
        row = self.db.execute("SELECT model FROM annotation_info").fetchone()
        self.assertEqual(row["model"], "local")

    @patch.dict(os.environ, GREPHOPPER_LLM_MODEL="fixture")
    def test_generated_hints_expire(self):
        with patch(
            "grephopper.research.model_json",
            return_value={"description": "Accept payment", "topics": ["Billing"]},
        ) as model:
            self.assertGreater(knowledge.enrich(self.db)["count"], 0)
            count = model.call_count
            self.assertEqual(knowledge.enrich(self.db)["count"], 0)
            self.assertEqual(model.call_count, count)
        self.assertEqual(knowledge.topics(self.db)["entries"][0]["topic"], "Billing")
        self.source.write_text("def charge():\n    return False\n")
        self.sync()
        self.assertFalse(knowledge.topics(self.db)["entries"])
