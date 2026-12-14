import subprocess
import tempfile
import unittest
from pathlib import Path

from grephopper import research
from grephopper import workspace as ws


class RemovedDeclarations(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        base = Path(tmp.name).resolve()
        self.root = base / "module"
        self.root.mkdir()
        self.db = ws.connect(base / "index.sqlite3")
        self.addCleanup(self.db.close)
        self.src = self.root / "service [old].py"
        self.src.write_text(
            "def old_price():\n    return 'private historical body'\n\ndef kept():\n    return 3\n"
        )
        (self.root / "test_checkout.py").write_text(
            "def test_checkout():\n    assert old_price()\n"
        )
        (self.root / "secrets.py").write_text("def never_list():\n    pass\n")
        for args in [["init", "-q"], ["add", "module"], ["commit", "-qm", "base"]]:
            subprocess.run(
                [
                    "git",
                    "-c",
                    "user.name=Fixture",
                    "-c",
                    "user.email=test@example.invalid",
                    "-c",
                    "commit.gpgsign=false",
                    *args,
                ],
                cwd=base,
                check=True,
            )

    def changes(self):
        ws.refresh(self.db, [str(self.root)], "native")
        report = research.review(self.db)
        self.assertFalse(report["errors"])
        return {item["path"]: item["base_comparison"] for item in report["changes"]}

    def test_deletion_preserves_unresolved_consumers(self):
        self.src.unlink()
        (self.root / "secrets.py").unlink()
        changes = self.changes()
        old = changes[self.src.name]
        self.assertNotIn("private historical body", str(old))
        self.assertNotIn("never_list", str(changes))
        self.assertEqual(changes["secrets.py"]["coverage"], "not_applicable")
        symbol = next(x for x in old["removed"] if x["name"] == "old_price")
        self.assertEqual(symbol["base_locations"], [dict(start=1, end=2)])
        self.assertEqual(symbol["possible_consumers"][0]["name"], "test_checkout")
        self.assertTrue(old["possible_impact"]["candidate_tests"])

    def test_move_is_ambiguous_and_kept_symbol_excluded(self):
        self.src.write_text("def kept():\n    return 5\n")
        (self.root / "moved.py").write_text("def old_price():\n    return 3\n")
        ws.refresh(self.db, [str(self.root)], "native")
        report = research.review(self.db)
        old = next(c for c in report["changes"] if c["path"] == self.src.name)[
            "base_comparison"
        ]
        self.assertEqual([x["name"] for x in old["removed"]], ["old_price"])
        self.assertTrue(old["removed"][0]["ambiguous"])
        self.assertEqual(
            old["removed"][0]["remaining_definitions"][0]["path"], "moved.py"
        )

    def test_truncated_file(self):
        self.src.write_text("")
        old = self.changes()[self.src.name]
        self.assertEqual({r["name"] for r in old["removed"]}, {"old_price", "kept"})

    def test_removed_block_does_not_mark_survivor_at_old_line(self):
        self.src.write_text("def kept():\n    return 3\n")
        ws.refresh(self.db, [str(self.root)], "native")
        item = research.review(self.db)["changes"][0]
        self.assertEqual(item["symbols"], [])
        self.assertEqual(item["base_comparison"]["removed"][0]["name"], "old_price")
