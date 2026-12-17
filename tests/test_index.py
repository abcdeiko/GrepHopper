import hashlib
import sqlite3
import subprocess
import tempfile
import unittest
from contextlib import closing
from pathlib import Path
from unittest.mock import patch

from grephopper import index
from tests.test_tracking_git import git


class IndexTests(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name).resolve()
        self.db = sqlite3.connect(":memory:")
        self.addCleanup(self.db.close)

    def sync(self, *roots, graph="native"):
        return index.sync(self.db, list(roots) or [self.root], graph)

    def results(self, sql):
        return [tuple(r) for r in self.db.execute(sql)]

    def test_python_scoped_imports_and_relink(self):
        pkg = self.root / "pkg"
        pkg.mkdir()
        (pkg / "__init__.py").write_text("class Item: pass\n")
        (pkg / "caller.py").write_text(
            "from .target import run as invoke\n"
            "from pkg import Item as Model\n"
            "import pkg.other as other\n"
            "from missing import run as absent\n"
            "def run(): pass\nclass Item: pass\n"
            "def use(): return invoke(), other.run(), run(), Model()\n"
            "def external(): return absent()\n"
            "def shadow(invoke): return invoke()\n"
            "def local():\n    from .target import run\n    return run()\n"
        )
        (pkg / "other.py").write_text("def run(): pass\n")
        target = pkg / "target.py"
        sql = """SELECT s.name,d.path,d.name,e.kind FROM edges e
            JOIN symbols s ON s.id=e.src JOIN symbols d ON d.id=e.dst
            ORDER BY s.name,d.path,d.name"""
        expected = [
            ("use", "pkg/__init__.py", "Item", "calls"),
            ("use", "pkg/caller.py", "run", "calls"),
            ("use", "pkg/other.py", "run", "calls"),
        ]
        for source, resolves in (
            ("# top\ndef run(): pass\n", True),
            ("def wrapper():\n    def run(): pass\n", False),
            ("# top\ndef run(): pass\n", True),
            (None, False),
        ):
            if source:
                target.write_text(source)
            else:
                target.unlink()
            self.sync()
            extra = [(n, "pkg/target.py", "run", "calls") for n in ("local", "use")]
            self.assertEqual(
                self.results(sql), sorted(expected + (extra if resolves else []))
            )
            with closing(sqlite3.connect(":memory:")) as check:
                index.sync(check, [self.root], "native")
                self.assertEqual(
                    self.results(sql), [tuple(r) for r in check.execute(sql)]
                )
        self.assertEqual(
            self.results("""SELECT name FROM fc_refs WHERE src IN
            (SELECT id FROM symbols WHERE name='external')"""),
            [("run",)],
        )

    def test_python_receiver_stays_in_class(self):
        (self.root / "sample.py").write_text(
            "class A:\n    def run(self): self.save()\n    def save(self): pass\n"
            "class B:\n    @classmethod\n    def run(cls): cls.save()\n    def save(self): pass\n"
            "class C:\n    def run(self): self.missing()\n"
            "def missing(): pass\n"
        )
        self.sync()
        self.assertEqual(
            self.results("""SELECT s.start,d.start FROM edges e
            JOIN symbols s ON s.id=e.src JOIN symbols d ON d.id=e.dst ORDER BY s.start"""),
            [(2, 3), (5, 7)],
        )

    def test_csharp_parser_upgrade_refreshes_only_csharp_inventory(self):
        (self.root / "Gauge.cs").write_text("class Gauge {\n    int Value => 1;\n}\n")
        (self.root / "pure.py").write_text("def pure(): return 1\n")
        self.sync()
        stamp = self.results("SELECT stamp FROM fc_stat WHERE path = 'Gauge.cs'")[0][0]
        self.assertFalse(stamp.startswith(index._STAMP_VERSION))
        with self.db:
            self.db.execute(
                "UPDATE fc_stat SET stamp=? WHERE path='Gauge.cs'",
                (stamp.removeprefix("cs1:"),),
            )
        self.assertEqual(self.sync()["changed"], 1)
        self.assertEqual(self.sync()["changed"], 0)

    def test_min_and_bundle_source_names(self):
        for name in ("min-version.js", "min-satisfying.js", "bundle-tools.ts"):
            self.assertTrue(index.eligible(Path(name)))
        for name in (
            "vendor.min.js",
            "vendor.bundle.js",
            "code.MIN.TS",
            "private-key.js",
        ):
            self.assertFalse(index.eligible(Path(name)))

    def test_incremental_relink_and_rename(self):
        a = self.root / "client"
        b = self.root / "service"
        a.mkdir()
        b.mkdir()
        (a / "a.py").write_text("def start():\n    return complete()\n")
        target = b / "b.py"
        target.write_bytes(b"def complete():\r\n    pass\r\n")
        self.assertEqual(self.sync(a, b)["edges"], 1)
        self.assertEqual(self.results("SELECT confidence FROM edges"), [(0.32,)])
        self.assertEqual(
            self.results("SELECT digest FROM files WHERE path='b.py'")[0][0],
            hashlib.sha256(target.read_bytes()).hexdigest(),
        )
        with patch.object(index, "_records", side_effect=AssertionError):
            self.assertEqual(self.sync(a, b)["changed"], 0)
        target.write_text("def replaced():\n    pass\n")
        self.assertEqual(self.sync(a, b)["edges"], 0)
        target.rename(b / "moved.py")
        self.assertEqual(self.sync(a, b)["removed"], 1)
        self.assertEqual(self.sync(a)["files"], 1)

    def test_native_delta_matches_full_graph(self):
        client = self.root / "client"
        service = self.root / "service"
        client.mkdir()
        service.mkdir()
        caller = client / "caller.py"
        caller.write_text(
            "def request():\n    return http.get('/item') or finish() or Config\n"
        )
        handler = service / "handler.py"
        handler.write_text(
            "@app.get('/item')\ndef finish():\n    pass\n\nclass Config:\n    pass\n"
        )
        local = client / "local.py"
        other = client / "other.py"
        stable_edges = "def keep():\n    pass\n\ndef stable():\n    return keep()\n"
        (service / "stable.py").write_text(stable_edges)

        def verify():
            with closing(sqlite3.connect(":memory:")) as check:
                index.sync(check, [client, service], "native")
                for table, order in (
                    ("symbols", "id"),
                    ("edge_evidence", "src,dst,kind"),
                    ("route_evidence", "client_repo,client_path,client_line"),
                ):
                    query = f"SELECT * FROM {table} ORDER BY {order}"
                    self.assertEqual(
                        self.results(query),
                        [tuple(row) for row in check.execute(query)],
                        table,
                    )

        self.sync(client, service)
        verify()
        self.db.execute("CREATE TABLE removed_edges(src,dst,kind)")
        self.db.execute("""CREATE TRIGGER log_removed_edges AFTER DELETE ON edges
            BEGIN INSERT INTO removed_edges VALUES (old.src,old.dst,old.kind); END""")
        for edit in (
            lambda: local.write_text("def finish():\n    pass\n"),
            lambda: other.write_text("def finish():\n    pass\n"),
            other.unlink,
            local.unlink,
            lambda: handler.write_text("\n" + handler.read_text()),
            lambda: caller.write_text(
                "def request():\n    return http.get('/other') or keep()\n"
            ),
            handler.unlink,
        ):
            edit()
            self.sync(client, service)
            verify()
        self.assertEqual(
            self.results("""SELECT count(*) FROM removed_edges r JOIN symbols s ON s.id=r.src
                WHERE s.name='stable'"""),
            [(0,)],
        )

    def test_filters_and_untracked(self):
        subprocess.run(["git", "init", "-q", str(self.root)], check=True)
        (self.root / ".gitignore").write_text("ignored.py\n")
        for name in [
            "keep.py",
            "ignored.py",
            "secrets.yaml",
            ".env.py",
            "node_modules/x.js",
            "Pods/foo.swift",
            ".grephopper/cache.py",
            "build/api.ts",
        ]:
            p = self.root / name
            p.parent.mkdir(exist_ok=True)
            p.write_text("pass")
        (self.root / "large.py").write_bytes(b"x" * (index.MAX_BYTES + 1))
        (self.root / "bin.py").write_bytes(b"abc\0")
        (self.root / "link.py").symlink_to(self.root / "keep.py")
        self.sync()
        self.assertEqual(self.results("SELECT path FROM files"), [("keep.py",)])

    def test_out_filter_is_relative_to_each_plain_directory_root(self):
        for name in ("out/x.go", "lib/OUT/x.go", "build/x.go", "src/generated.go"):
            path = self.root / name
            path.parent.mkdir(parents=True)
            path.write_text("package x\n")
        (self.root / "lib/keep.go").write_text("package x\n")
        self.sync()
        self.assertCountEqual(
            self.results("SELECT path FROM files"),
            [("lib/OUT/x.go",), ("lib/keep.go",)],
        )
        self.sync(self.root / "lib")
        self.assertEqual(self.results("SELECT path FROM files"), [("keep.go",)])

    def test_nested_out_respects_git_ignore_for_untracked_files(self):
        git(self.root, "init", "-q")
        name = "module/out/runtime.yaml"
        path = self.root / name
        path.parent.mkdir(parents=True)
        path.write_text("mode: test\n")
        self.sync()
        self.assertEqual(self.results("SELECT path FROM files"), [(name,)])
        (self.root / ".gitignore").write_text("module/out/\n")
        self.sync()
        self.assertEqual(self.results("SELECT path FROM files"), [])
        git(self.root, "add", "-f", name)
        self.sync()
        self.assertEqual(self.results("SELECT path FROM files"), [(name,)])

    def test_physical_line_ranges_reindexed_from_v2(self):
        (self.root / "sample.py").write_text(
            'ITEM = "first\u2028second"\r\n\r\ndef real_anchor():\r\n    pass\r\n',
            newline="",
        )
        (self.root / "sample.swift").write_bytes(
            b"// comment\rfunc first() { second() }\rfunc second() {}\r"
        )
        self.sync()
        self.db.execute("UPDATE fc_stat SET stamp='v2:' || substr(stamp,4)")
        self.db.execute(
            "UPDATE symbols SET summary='old position' WHERE name='real_anchor'"
        )
        old_digests = self.results("SELECT digest FROM files ORDER BY path")
        self.assertEqual(self.sync()["changed"], 2)
        self.assertEqual(
            self.results("SELECT digest FROM files ORDER BY path"), old_digests
        )
        self.assertEqual(
            self.results(
                "SELECT name,start,end,summary FROM symbols "
                "WHERE name IN ('real_anchor','first','second') ORDER BY name"
            ),
            [
                ("first", 2, 2, "func first() { second() }"),
                ("real_anchor", 3, 4, "def real_anchor():"),
                ("second", 3, 3, "func second() {}"),
            ],
        )

    def test_swift_docs_and_ambiguity(self):
        (self.root / "store.swift").write_text(
            'class Store {\n func buy() {\n  print("fake() }")\n  commit() // fake()\n }\n func commit() {}\n func fake() {}\n}\n'
        )
        (self.root / "doc.md").write_text("# Overview\ntext\n## Details\nbody\n")
        self.assertEqual(self.sync()["edges"], 1)
        self.assertEqual(
            self.results("SELECT name,start,end FROM symbols WHERE name='buy'"),
            [("buy", 2, 5)],
        )
        self.assertEqual(
            self.results(
                "SELECT start,end FROM symbols WHERE kind='section' ORDER BY start"
            ),
            [(1, 2), (3, 4)],
        )
        (self.root / "store.swift").write_text(
            "func buy() { commit() }\nfunc commit() {}\nfunc commit(id: Int) {}"
        )
        self.assertEqual(self.sync()["edges"], 0)

    def test_search_reaches_module_gaps_and_long_bodies(self):
        from grephopper.search import search

        (self.root / "module.py").write_text(
            "from opaqueimport import x\nFLAG = 'quartzconfig'\ndef run():\n"
            + "    pass\n" * 650
            + "    return 'sapphiretail'\n"
            + "FINAL = 'emeraldoutside'\n"
            + "def wide():\n"
            + ("    # " + "a" * 98 + "\n") * 250
            + "    return 'diamondtail'\n"
        )
        self.sync()
        for term in (
            "opaqueimport",
            "quartzconfig",
            "sapphiretail",
            "emeraldoutside",
            "diamondtail",
        ):
            with (
                self.subTest(term=term),
                patch("grephopper.search.configured_embeddings", return_value=None),
            ):
                hit = search(self.db, term)[0]
                self.assertEqual(hit["kind"], "chunk")
                self.assertLessEqual(hit["end"] - hit["start"] + 1, 60)

    def test_failed_relink_preserves_previous_snapshot(self):
        source = self.root / "test.py"
        source.write_text("def before(): pass")
        self.sync()
        source.write_text("def after(): pass")
        with (
            patch.object(index, "_link", side_effect=ValueError("failed")),
            self.assertRaisesRegex(ValueError, "failed"),
        ):
            self.sync()
        self.assertEqual(self.results("SELECT name FROM symbols"), [("before",)])
        self.assertEqual(self.sync()["changed"], 1)

    def test_upgrade_rebuilds_local_edges_once(self):
        (self.root / "test.py").write_text("def run(): finish()\ndef finish(): pass\n")
        self.sync()
        original = self.results("SELECT * FROM edge_evidence")
        self.db.executescript("""
            DROP VIEW edge_evidence;
            CREATE TABLE fc_state(id INTEGER PRIMARY KEY,backend TEXT,warning TEXT,imported INTEGER);
            INSERT INTO fc_state VALUES (1,'legacy','',1);
            CREATE TABLE fc_old_symbols(id TEXT PRIMARY KEY);
            CREATE TABLE fc_old_calls(src TEXT,dst TEXT,also_native INTEGER);
            CREATE VIEW edge_evidence AS SELECT e.*,c.also_native FROM edges e
                LEFT JOIN fc_old_calls c ON e.src=c.src AND e.dst=c.dst;
            INSERT INTO symbols VALUES ('extra','repo','test.py','extra','function',1,1,'');
            INSERT INTO fc_old_symbols VALUES ('extra');
            UPDATE edges SET confidence=1.0;
            INSERT INTO fc_old_calls SELECT src,dst,1 FROM edges;
        """)
        with patch.object(index, "_link", side_effect=ValueError("failed")):
            with self.assertRaisesRegex(ValueError, "failed"):
                self.sync()
        self.assertEqual(self.results("SELECT id FROM fc_old_symbols"), [("extra",)])
        self.assertEqual(self.sync(graph="auto")["changed"], 0)
        self.assertEqual(self.results("SELECT * FROM edge_evidence"), original)
        self.assertFalse(self.results("SELECT * FROM symbols WHERE id='extra'"))
        self.assertFalse(
            self.results("SELECT name FROM sqlite_master WHERE name GLOB 'fc_old_*'")
        )
        with patch.object(index, "_link", side_effect=AssertionError):
            self.assertEqual(self.sync()["changed"], 0)
