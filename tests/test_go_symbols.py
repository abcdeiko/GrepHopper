import sqlite3
import tempfile
import unittest
from contextlib import closing
from pathlib import Path

from grephopper import index


class GoSymbols(unittest.TestCase):
    def test_compact_declarations_and_function_literals(self):
        source = """package sample

type T struct{}

func(t T)F(){
    func() { Immediate() }()
    go func() { Async() }()
}
func External() func(int) int; func G() { Other() }; func H() {}
var _ =
    func() chan(chan int) { return nil }
func Other() {}
"""
        declarations = [
            (name, kind, start, end, refs)
            for name, kind, start, end, _, refs in index._records("compact.go", source)
            if kind != "chunk"
        ]
        self.assertEqual(
            declarations,
            [
                ("T", "class", 3, 3, set()),
                ("F", "function", 5, 8, {("Immediate", "calls"), ("Async", "calls")}),
                ("External", "function", 9, 9, set()),
                ("G", "function", 9, 9, {("Other", "calls")}),
                ("H", "function", 9, 9, set()),
                ("Other", "function", 12, 12, set()),
            ],
        )

    def test_function_extents_follow_go_signatures(self):
        source = r"""package sample

type scanner struct{}

func (s *scanner) Scan(
    value interface { SignatureOnly() string },
    convert func(struct {
        Text string `json:"}"`
    }) interface{},
) (struct{ Text string }, error) {
    /* } */ _ = "}"
    _ = '}'
    _ = `raw \`
    return helper(), nil
} // Scan

func Generic[T interface{ ~string }](value interface{}) *struct {
    Text T
} {
    return nil
} // Generic

func Factory() func() interface{} {
    return nil
} // Factory

func External(value interface{}) (string, error)
func Plain() { helper() }
func helper() struct{ Text string } { return struct{ Text string }{} }
"""
        rows = list(index._records("sample.go", source.replace("\n", "\r\n")))
        functions = {
            name: (start, end, refs)
            for name, kind, start, end, _, refs in rows
            if kind == "function"
        }
        self.assertEqual(
            functions,
            {
                "Scan": (5, 15, {("helper", "calls")}),
                "Generic": (17, 21, set()),
                "Factory": (23, 25, set()),
                "External": (27, 27, set()),
                "Plain": (28, 28, {("helper", "calls")}),
                "helper": (29, 29, set()),
            },
        )

    def test_native_go_upgrade_repairs_existing_database_in_place(self):
        with tempfile.TemporaryDirectory() as temp:
            root = Path(temp).resolve()
            db_path = root / ".index.sqlite3"
            (root / "scan.go").write_text(
                "package sample\n"
                "func (s *scanner) Scan(value interface{}) error {\n"
                "    return parse(value)\n"
                "}\n"
                "func parse(value interface{}) error { return nil }\n"
            )
            (root / "other.py").write_text(
                "def target(): pass\ndef unrelated(): target()\n"
            )
            with closing(sqlite3.connect(db_path)) as db:
                index.sync(db, [root], "native")
                original = tuple(
                    db.execute(
                        "SELECT id,kind,start,end FROM symbols WHERE name='Scan'"
                    ).fetchone()
                )
                self.assertEqual(original[1:], ("function", 2, 4))
                with db:
                    db.execute(
                        "UPDATE fc_stat SET stamp=substr(stamp, 5) WHERE path='scan.go'"
                    )
                    db.execute(
                        "UPDATE symbols SET end=start WHERE id=?", (original[0],)
                    )
                    db.execute("DELETE FROM fc_refs WHERE src=?", (original[0],))
                    db.execute("DELETE FROM edges WHERE src=?", (original[0],))
                    db.execute("""
                        CREATE TRIGGER preserve_other_edges BEFORE DELETE ON edges
                        WHEN old.src IN (SELECT id FROM symbols WHERE name='unrelated')
                        BEGIN SELECT RAISE(FAIL, 'unrelated Python edge was deleted'); END
                        """)
            with closing(sqlite3.connect(db_path)) as db:
                report = index.sync(db, [root], "native")
                self.assertEqual(
                    (report["backend"], report["changed"], report["edges"]),
                    ("native", 1, 2),
                )
                self.assertEqual(
                    tuple(
                        db.execute(
                            "SELECT id,kind,start,end FROM symbols WHERE name='Scan'"
                        ).fetchone()
                    ),
                    original,
                )
                self.assertEqual(
                    db.execute(
                        "SELECT d.name FROM edges e JOIN symbols d ON d.id=e.dst WHERE e.src=?",
                        (original[0],),
                    ).fetchone()[0],
                    "parse",
                )
                self.assertEqual(index.sync(db, [root], "native")["changed"], 0)

    def test_method_call_links_to_go_function(self):
        with (
            tempfile.TemporaryDirectory() as temp,
            closing(sqlite3.connect(":memory:")) as db,
        ):
            root = Path(temp)
            (root / "scan.go").write_text(
                "package sample\n"
                "func (s *scanner) Scan(value interface{}) error {\n"
                "    return parse(value)\n"
                "}\n"
                "func parse(value interface{}) error { return nil }\n"
            )
            self.assertEqual(index.sync(db, [root])["edges"], 1)
            self.assertEqual(
                [
                    tuple(row)
                    for row in db.execute(
                        "SELECT kind,start,end FROM symbols WHERE name='Scan'"
                    )
                ],
                [("function", 2, 4)],
            )
            self.assertEqual(
                db.execute("SELECT origin FROM edge_evidence").fetchone()[0],
                "native",
            )
