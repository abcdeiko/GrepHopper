import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from grephopper import search, workspace


class NonoverlappingContext(unittest.TestCase):
    def test_nested_symbols_keep_coordinates_without_repetition(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp).resolve()
            lines = [
                "class Basket:",
                "    def total(self):",
                "        return 12",
                "    def clear(self):",
                "        pass",
            ]
            (root / "basket.py").write_text("\n".join(lines))
            db = workspace.connect(root / "db.sqlite3")
            try:
                workspace.refresh(db, [str(root)], "native")
                rows = {
                    s["name"]: dict(s, reasons=[])
                    for s in db.execute("SELECT * FROM symbols")
                }
                with (
                    patch.object(
                        search,
                        "_rank",
                        return_value=[rows[n] for n in ("total", "Basket", "clear")],
                    ),
                    patch.object(search, "configured_embeddings", return_value=None),
                ):
                    result = search.context(db, "total", budget=2000)
                seen = set()
                for item in result["evidence"]:
                    span = set(range(item["start"], item["end"] + 1))
                    self.assertFalse(seen & span)
                    seen.update(span)
                    self.assertEqual(
                        item["text"], "\n".join(lines[item["start"] - 1 : item["end"]])
                    )
                self.assertIn(2, seen)
                self.assertIn(4, seen)
                self.assertLessEqual(result["estimated_tokens"], 2000)
            finally:
                db.close()
