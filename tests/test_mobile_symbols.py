import sqlite3
import tempfile
import unittest
from contextlib import closing
from pathlib import Path
from unittest.mock import patch

from grephopper import index, search


class MobileSymbols(unittest.TestCase):
    def test_swift_declarations_and_trailing_closures(self):
        source = """@MainActor public final class Widget {
    init(value: Int, callback: () -> Void) {}
    @available(iOS 15, *) class func build() {}
}
@MainActor
final class WidgetTests {
    func render() {
        Widget(value: 2) { didRender() }
    }
}
"""
        rows = [r for r in index._records("Example.swift", source) if r[1] != "chunk"]
        self.assertEqual(
            [r[:4] for r in rows],
            [
                ("Widget", "class", 1, 4),
                ("init", "method", 2, 2),
                ("build", "function", 3, 3),
                ("WidgetTests", "class", 6, 10),
                ("render", "function", 7, 9),
            ],
        )
        self.assertEqual(rows[0][4], "@MainActor public final class Widget {")
        self.assertEqual(rows[-1][-1], {("Widget", "calls"), ("didRender", "calls")})

    def test_kotlin_annotated_types_and_functions(self):
        source = """enum class Direction { UP, DOWN }
@Serializable data class Draft(val text: String) {
    @Synchronized fun save() {
        require(text.isNotBlank()) { "empty" }
        submit(this)
    }
    fun asText() = text.trim()
    fun valid() = text.isNotEmpty()
    fun placeholder() =
        "untitled"
}
"""
        for path in ("Draft.kt", "Draft.kts"):
            with self.subTest(path=path):
                rows = list(index._records(path, source))
                self.assertEqual(
                    [r[:4] for r in rows],
                    [
                        ("Direction", "class", 1, 1),
                        ("Draft", "class", 2, 11),
                        ("save", "function", 3, 6),
                        ("asText", "function", 7, 7),
                        ("valid", "function", 8, 8),
                        ("placeholder", "function", 9, 10),
                    ],
                )
                self.assertIn(("submit", "calls"), rows[2][-1])
                self.assertIn(("require", "calls"), rows[2][-1])

    def test_constructor_call_does_not_duplicate_class_declaration(self):
        with (
            tempfile.TemporaryDirectory() as temp,
            closing(sqlite3.connect(":memory:")) as db,
        ):
            root = Path(temp)
            (root / "Example.swift").write_text(
                "@MainActor\nfinal class Widget {}\nfunc render() {\n    Widget()\n}\n"
            )
            self.assertEqual(index.sync(db, [root])["edges"], 1)
            self.assertEqual(
                [
                    tuple(r)
                    for r in db.execute(
                        "SELECT kind,start FROM symbols WHERE name='Widget'"
                    )
                ],
                [("class", 2)],
            )
            self.assertEqual(
                db.execute("SELECT origin FROM edge_evidence").fetchone()[0],
                "native",
            )

    @patch.object(search, "configured_embeddings", return_value=None)
    def test_native_upgrade_repairs_declaration_links_and_postings(self, _):
        with (
            tempfile.TemporaryDirectory() as temp,
            closing(sqlite3.connect(":memory:")) as db,
        ):
            root = Path(temp)
            (root / "Screen.swift").write_text("@MainActor final class Editor {}\n")
            (root / "Preview.swift").write_text("func preview() { Editor() }\n")
            (root / "other.py").write_text("def helper(): pass\n")
            index.sync(db, [root], "native")
            with db:
                db.execute("DELETE FROM edges")
                db.execute("DELETE FROM symbols WHERE name='Editor'")
                db.execute(
                    "UPDATE fc_stat SET stamp=substr(stamp,9) WHERE path='Screen.swift'"
                )
            search.prepare_postings(db)
            self.assertEqual(index.sync(db, [root], "native")["changed"], 1)
            self.assertEqual(index.sync(db, [root], "native")["changed"], 0)
            hit = search.search(db, "Editor", limit=1)[0]
            self.assertEqual(
                (hit["name"], hit["kind"], hit["start"]), ("Editor", "class", 1)
            )
            self.assertEqual(
                db.execute(
                    "SELECT name FROM edges JOIN symbols ON src=id WHERE dst=?",
                    (hit["id"],),
                ).fetchone()[0],
                "preview",
            )
