import tempfile
import unittest
from pathlib import Path

from grephopper import research, search, workspace


class SourceCoordinates(unittest.TestCase):
    def test_unicode_text_does_not_shift_physical_coordinates(self):
        for newline in ("\n", "\r\n", "\r"):
            with (
                self.subTest(newline=repr(newline)),
                tempfile.TemporaryDirectory() as tmp,
            ):
                root = Path(tmp).resolve()
                lines = [
                    'value = "first\u2028second"',
                    "def checkout():",
                    "    return value",
                ]
                (root / "service.py").write_bytes(newline.join(lines).encode())
                db = workspace.connect(root / "db.sqlite3")
                try:
                    workspace.refresh(db, [str(root)], "native")
                    result = workspace.read(db, "service.py", start=2, end=3)
                    self.assertEqual(result["text"], "\n".join(lines[1:]))
                    self.assertEqual(
                        workspace.grep(db, "def checkout")["matches"][0]["line"], 2
                    )
                    context = search.context(db, "checkout")
                    evidence = context["evidence"][0]
                    self.assertEqual(evidence["start"], 2)
                    self.assertEqual(evidence["text"], result["text"])
                    self.assertEqual(
                        research.research(db, "checkout")["evidence"][0]["text"],
                        result["text"],
                    )
                finally:
                    db.close()
