import hashlib
import json
import sqlite3
import tempfile
import unittest
from contextlib import closing
from pathlib import Path
from unittest.mock import patch

from grephopper import flows, index, search


class RustSymbols(unittest.TestCase):
    def test_adjacent_outer_attributes_preserve_summary_and_calls(self):
        source = """/// Short description.
    #[cfg(feature = "a]b")]
    #[inline] // hot
    pub fn render() {
        paint();
    }
"""
        rows = list(index._records("example.rs", source.replace("\n", "\r\n")))
        self.assertEqual(
            rows[0],
            ("render", "function", 2, 6, "pub fn render() {", {("paint", "calls")}),
        )
        self.assertEqual([(r[2], r[3]) for r in rows[1:]], [(1, 1)])

    def test_boundaries(self):
        for prefix in (
            "#![allow(dead_code)]",
            "#[inline]\n",
            "#[inline]\n// separate",
            "#[inline] fn other() {} #[inline]",
            "//// divider",
        ):
            with self.subTest(prefix=prefix):
                source = prefix + "\nfn render() {}\n"
                row = next(
                    r for r in index._records("x.rs", source) if r[0] == "render"
                )
                self.assertEqual(row[2], len(source.splitlines()))
        self.assertEqual(
            next(index._records("x.go", "#[inline]\nfunc render() {}"))[2], 2
        )

    def test_rust_function_headers_and_destructuring(self):
        source = """\
struct Version {}
impl Version {
    #[inline]
    pub const fn new() -> Self {
        Self {}
    }
}
pub(crate) fn matches_req() {
    let (value, _) = if lookup() { (1, 2) } else { (3, 4) };
    consume(value);
}
trait Matcher {
    fn required(callback: fn(u8));
}
pub(super) fn generic<T>() -> [u8; { 1 + 1 }] {
    make()
}
extern "C" fn compatible() {
    finish();
}
const TEXT: &str = r#"quoted " text
fn hidden() {}
"#;
/* outer /* inner */
fn commented() {}
*/
fn βeta() {}
"""
        rows = [r for r in index._records("example.rs", source) if r[1] != "chunk"]
        self.assertEqual(
            [r[:4] for r in rows],
            [
                ("Version", "class", 1, 1),
                ("new", "function", 3, 6),
                ("matches_req", "function", 8, 11),
                ("Matcher", "class", 12, 14),
                ("required", "function", 13, 13),
                ("generic", "function", 15, 17),
                ("compatible", "function", 18, 20),
                ("βeta", "function", 27, 27),
            ],
        )
        refs = {r[0]: r[-1] for r in rows}
        self.assertIn(("lookup", "calls"), refs["matches_req"])
        self.assertIn(("consume", "calls"), refs["matches_req"])
        self.assertNotIn(("pub", "calls"), refs["matches_req"])
        self.assertEqual(refs["required"], set())
        self.assertEqual(refs["generic"], {("make", "calls")})
        self.assertEqual(refs["compatible"], {("finish", "calls")})
        self.assertEqual(
            index._rust_impl_owners(source.splitlines()),
            {(3, "new"): "Version", (4, "new"): "Version"},
        )

    @patch.object(search, "configured_embeddings", return_value=None)
    def test_upgrade_refreshes_only_rust_preserving_identity_and_search(self, _):
        with (
            tempfile.TemporaryDirectory() as temp,
            closing(sqlite3.connect(":memory:")) as db,
        ):
            root = Path(temp).resolve()
            (root / "x.rs").write_text(
                "#[inline]\npub fn render() { paint(); }\npub(crate) fn hidden() {}\n"
            )
            (root / "x.py").write_text("def paint(): pass\ndef unrelated(): paint()\n")
            index.sync(db, [root], "native")
            python_stamp = db.execute(
                "SELECT stamp FROM fc_stat WHERE path='x.py'"
            ).fetchone()[0]
            uid = hashlib.sha256(
                json.dumps([str(root), "x.rs", "render", "function", 2]).encode()
            ).hexdigest()[:24]
            db.execute(
                "UPDATE fc_stat SET stamp='rs1:' || substr(stamp, 5) WHERE path='x.rs'"
            )
            db.execute("UPDATE symbols SET start=2 WHERE id=?", (uid,))
            db.execute("DELETE FROM symbols WHERE name='hidden'")
            db.execute("""
                CREATE TRIGGER preserve_python_edges BEFORE DELETE ON edges
                WHEN old.src IN (SELECT id FROM symbols WHERE name='unrelated')
                BEGIN SELECT RAISE(FAIL, 'unrelated Python edge was deleted'); END
                """)
            self.assertEqual(search.search(db, "render")[0]["start"], 2)
            self.assertEqual(index.sync(db, [root], "native")["changed"], 1)
            self.assertEqual(index.sync(db, [root], "native")["changed"], 0)
            stamps = dict(db.execute("SELECT path,stamp FROM fc_stat"))
            self.assertTrue(stamps["x.rs"].startswith("rs2:"))
            self.assertEqual(stamps["x.py"], python_stamp)
            self.assertEqual(
                tuple(
                    db.execute(
                        "SELECT kind,start FROM symbols WHERE name='hidden'"
                    ).fetchone()
                ),
                ("function", 3),
            )
            hit = search.search(db, "render")[0]
            self.assertEqual((hit["id"], hit["start"], hit["end"]), (uid, 1, 2))
            self.assertIn("exact identifier", hit["reasons"])
            self.assertEqual(hit["summary"], "pub fn render() { paint(); }")
            indexed = db.execute(
                "SELECT * FROM retrieval_docs WHERE id=?", (uid,)
            ).fetchone()
            self.assertNotIn("inline", search._embedding_text(db, indexed))
            excerpt = search.context(db, "render", mode="research")["evidence"][0]
            self.assertEqual(excerpt["text"], "#[inline]\npub fn render() { paint(); }")

    def test_attributed_function_resolves_call(self):
        with (
            tempfile.TemporaryDirectory() as temp,
            closing(sqlite3.connect(":memory:")) as db,
        ):
            root = Path(temp)
            (root / "x.rs").write_text(
                "#[inline]\nfn render() { paint(); }\nfn paint() {}\n"
            )
            self.assertEqual(index.sync(db, [root])["edges"], 1)
            self.assertEqual(
                [
                    r[0]
                    for r in db.execute("SELECT start FROM symbols WHERE name='render'")
                ],
                [1],
            )

    @patch.object(search, "configured_embeddings", return_value=None)
    def test_exact_lookup_of_rust_impl_members(self, _):
        source = """\
trait Decode {
    fn read_word() -> u16;
    fn declared_only() -> u16 { 0 }
}
struct Red;
struct Blue<T>(T);

impl Decode for Red {
    #[inline]
    fn read_word() -> u16 { 1 }
    fn wrapper() {
        fn nested_word() -> u16 { 2 }
    }
    fn r#type() {}
}

impl<T> crate::Blue<Vec<T>>
where
    T: Fn() -> u16,
{
    fn read_word() -> u16 { 3 }
}

impl<T> Decode for T where T: Copy {
    fn read_word() -> u16 { 4 }
}

impl Decode for fn() -> u16 {
    fn unnamed() -> u16 { 9 }
}

impl<#[allow(unused)] Reader> Decode for Reader {
    fn attributed_generic() -> u16 { 10 }
}

macro_rules! example {
    () => {
        impl Generated {
            fn read_word() -> u16 { 5 }
        }
    }
}

const TEXT: &str = r###"";;
impl Quoted {
    fn read_word() -> u16 { 6 }
}
"###;

/* an outer comment /* nested */
impl Commented {
    fn read_word() -> u16 { 7 }
}
*/

fn read_word() -> u16 { 8 }
"""
        with (
            tempfile.TemporaryDirectory() as temp,
            closing(sqlite3.connect(":memory:")) as db,
        ):
            root = Path(temp)
            path = root / "decode.rs"
            path.write_text(source)
            (root / "helper.py").write_text("def helper(): pass\n")
            index.sync(db, [root], "native")

            def exact(query):
                return [
                    hit
                    for hit in search.search(db, query)
                    if "exact identifier" in hit["reasons"]
                ]

            (red,) = exact("Red::read_word")
            (blue,) = exact("Blue::read_word")
            self.assertEqual(red["qualified_name"], "Red.read_word")
            self.assertEqual(blue["qualified_name"], "crate.Blue.read_word")
            self.assertEqual(exact("crate::Blue::read_word")[0]["id"], blue["id"])
            (trait,) = exact("Decode::read_word")
            self.assertEqual(trait["qualified_name"], "Decode.read_word")
            for name in (
                "Missing::read_word",
                "T::read_word",
                "fn::unnamed",
                "Reader::attributed_generic",
                "Generated::read_word",
                "Quoted::read_word",
                "Commented::read_word",
                "Red::nested_word",
                "Red::r",
            ):
                with self.subTest(name=name):
                    self.assertEqual(exact(name), [])

            query = "Compare Red::read_word with Blue::read_word"
            evidence = search.context(db, query, budget=900, mode="research")[
                "evidence"
            ]
            cited = {item["qualified_name"]: item["text"] for item in evidence[:2]}
            self.assertIn("#[inline]", cited["Red.read_word"])
            self.assertIn("u16 { 3 }", cited["crate.Blue.read_word"])
            self.assertEqual(flows.flow(db, "Red::read_word")["anchor_status"], "exact")

            (helper,) = exact("helper")
            db.executemany(
                "INSERT INTO retrieval_vectors VALUES ('fixture',?,?)",
                [(red["id"], b"rust"), (helper["id"], b"python")],
            )
            db.execute(
                """DELETE FROM retrieval_scopes WHERE id IN
                   (SELECT id FROM retrieval_docs WHERE path='decode.rs')"""
            )
            db.execute("DELETE FROM retrieval_meta WHERE key='rust_scopes'")
            self.assertEqual(exact("Red::read_word")[0]["id"], red["id"])
            self.assertEqual(
                [
                    tuple(row)
                    for row in db.execute("SELECT id,vector FROM retrieval_vectors")
                ],
                [(helper["id"], b"python")],
            )
            self.assertEqual(index.sync(db, [root], "native")["changed"], 0)
            path.write_text(
                source.replace("impl Decode for Red", "impl Decode for Orange")
            )
            index.sync(db, [root], "native")
            self.assertEqual(exact("Red::read_word"), [])
            self.assertEqual(exact("Orange::read_word")[0]["id"], red["id"])
