"""Natural-language ranking should still respect explicit lookup constraints."""

import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from grephopper import search, workspace


@patch.dict(
    "os.environ",
    GREPHOPPER_E5_DIR="",
    GREPHOPPER_EMBED_MODEL="",
    GREPHOPPER_TRANSLATE_DIR="",
    GREPHOPPER_RERANK_DIR="",
)
class DescriptionRanking(unittest.TestCase):
    question = "Where is the reservation released and the sender notified when a parcel expires?"

    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        base = Path(tmp.name).resolve()
        root = base / "shipping"
        self.root = root
        root.mkdir()
        (root / "models.py").write_text(
            "class Parcel:\n"
            "    def apply(self, parcel):\n"
            "        self.parcel = parcel\n"
            "        return self.parcel\n"
        )
        (root / "actions.py").write_text(
            "class Dispatcher:\n"
            "    def apply(self, item):\n"
            "        if item.expired:\n"
            "            release(item.reservation)\n"
            "            notify(item.sender)\n"
        )
        self.db = workspace.connect(base / "index.sqlite")
        self.addCleanup(self.db.close)
        workspace.refresh(self.db, [str(root)], "native")

    def test_multiple_clues_in_body_beat_repeated_noun(self):
        # Enough strong name matches to push the implementation outside the
        # usual 40 lexical candidates for a five-result search.
        (self.root / "catalog.py").write_text(
            "".join(f"class ParcelSender_{i}: pass\n" for i in range(50))
            + "".join(f"class Warehouse_{i}: pass\n" for i in range(100))
        )
        workspace.refresh(self.db, [str(self.root)], "native")
        hits = search.search(self.db, self.question, limit=5)
        self.assertEqual(hits[0].get("qualified_name"), "Dispatcher.apply")
        self.assertTrue(any("coverage" in reason for reason in hits[0]["reasons"]))
        self.assertEqual(hits, search.search(self.db, self.question, limit=5))

    def test_request_for_a_class_keeps_the_container(self):
        query = "Which class handles expired items and notifies the sender?"
        self.assertEqual(search.search(self.db, query)[0]["name"], "Dispatcher")

    def test_qualified_subject_is_distinct_from_a_reference(self):
        question = "Что делает Parcel::apply при обработке элемента?"
        hit = search.search(self.db, question)[0]
        self.assertEqual(hit["qualified_name"], "Parcel.apply")
        self.assertIn("mentioned identifier", hit["reasons"])
        for query in (
            "Как вызвать Parcel.apply из обработчика?",
            "What calls Parcel.apply on expiration?",
            "Compare Parcel.apply and Dispatcher.apply",
        ):
            with self.subTest(query=query):
                hits = search.search(self.db, query)
                self.assertFalse(
                    any("mentioned identifier" in h["reasons"] for h in hits)
                )
        scoped = search.search(self.db, question, path_glob="actions.py")
        self.assertFalse(any(h.get("role") == "declaration" for h in scoped))

    def test_go_method_receiver_is_not_a_package_or_another_receiver(self):
        (self.root / "store.go").write_text(
            "package shipping\n"
            "func (s *Store[T]) Put(item T) {}\n"
            "func (b Basket) Put(item int) {}\n"
            "func Put(item int) {}\n"
        )
        workspace.refresh(self.db, [str(self.root)], "native")
        for owner, line in (("Store", 2), ("Basket", 3), ("shipping", 4)):
            with self.subTest(owner=owner):
                name = owner + ".Put"
                hits = search.search(self.db, name, intent="definition")
                self.assertEqual(
                    [(h["qualified_name"], h["start"]) for h in hits], [(name, line)]
                )
        self.assertEqual(search.search(self.db, "s.Put", intent="definition"), [])

    def test_go_receiver_does_not_hide_an_exact_package_function(self):
        for package in ("cache", "internal"):
            (self.root / package).mkdir()
        (self.root / "cache/put.go").write_text(
            "package cache\nfunc Put() {}\n"
            "type cache struct{}\nfunc (c cache) Put() {}\n"
        )
        (self.root / "internal/put.go").write_text(
            "package internal\ntype cache struct{}\nfunc (c *cache) Put() {}\n"
        )
        workspace.refresh(self.db, [str(self.root)], "native")

        def definitions(**options):
            hits = search.search(self.db, "cache.Put", intent="definition", **options)
            return {(h["path"], h["start"]) for h in hits}

        same = {("cache/put.go", 2), ("cache/put.go", 4)}
        other = {("internal/put.go", 3)}
        self.assertEqual(definitions(), same | other)
        self.assertEqual(definitions(language="go"), same | other)
        self.assertEqual(definitions(path_glob="cache/*"), same)
        self.assertEqual(definitions(path_glob="internal/*"), other)

    def test_go_usages_match_the_edge_target_and_filter_the_caller(self):
        (self.root / "cache.go").write_text(
            "package cache\ntype Cache struct{}\nfunc (c *Cache) Get() {}\n"
            "func Lookup(c *Cache) { c.Get() }\n"
        )
        (self.root / "cache_test.go").write_text(
            "package cache\nfunc TestLoad() { c := Cache{}; c.Get() }\n"
        )
        workspace.refresh(self.db, [str(self.root)], "native")
        hits = search.search(self.db, "Who calls Cache.Get?")
        self.assertEqual(
            {(h["name"], h["role"]) for h in hits},
            {("Lookup", "call"), ("TestLoad", "call")},
        )
        filtered = search.search(
            self.db, "Cache.Get", intent="usages", path_glob="*_test.go"
        )
        self.assertEqual([h["name"] for h in filtered], ["TestLoad"])
        for query in ("cache.Get", "c.Get", "Other.Get"):
            with self.subTest(query=query):
                self.assertEqual(search.search(self.db, query, intent="usages"), [])

    def test_receivers_and_lexical_owners_coexist_in_a_mixed_repository(self):
        (self.root / "store.go").write_text(
            "package shipping\nfunc (s *Store[T]) Put(item T) {}\n"
            "func (\n    other *Depot, // shared storage\n) Put(item int) {}\n"
        )
        (self.root / "models.py").write_text(
            "class Store:\n    def Put(self, item): pass\n"
        )
        (self.root / "Store.py").write_text("def Put(item): pass\n")
        workspace.refresh(self.db, [str(self.root)], "native")

        def definitions(query, **options):
            hits = search.search(self.db, query, intent="definition", **options)
            return {(h["path"], h["qualified_name"]) for h in hits}

        go = {("store.go", "Store.Put")}
        python = {("models.py", "Store.Put")}
        self.assertEqual(definitions("Store.Put"), go | python)
        self.assertEqual(definitions("Store.Put", language="go"), go)
        self.assertEqual(definitions("Store.Put", language="python"), python)
        self.assertEqual(definitions("Depot.Put"), {("store.go", "Depot.Put")})
        self.assertEqual(
            definitions("Store.Put", path_glob="Store.py"), {("Store.py", "Store.Put")}
        )

    def test_supporting_sources_remain_available_and_explicit_requests_win(self):
        (self.root / "test_shipping.py").write_text(
            "def test_release_reservation():\n    notify(sender)\n"
        )
        (self.root / "guide.md").write_text(
            "# Release reservation\nNotify the sender.\n"
        )
        workspace.refresh(self.db, [str(self.root)], "native")
        hits = search.search(self.db, self.question)
        self.assertEqual(hits[0]["path"], "actions.py")
        for source, path in (("docs", "guide.md"), ("tests", "test_shipping.py")):
            with self.subTest(source=source):
                self.assertIn(path, {h["path"] for h in hits})
                filtered = search.search(self.db, self.question, source=source)
                self.assertEqual({h["path"] for h in filtered}, {path})
                explicit = search.search(self.db, self.question + " Include " + source)
                for h in [*filtered, *explicit]:
                    self.assertFalse(
                        any("supporting source" in r for r in h["reasons"])
                    )

    def test_explicit_lookups_and_scope(self):
        self.assertEqual(search.search(self.db, "Parcel")[0]["name"], "Parcel")
        for name in ("Parcel.apply", "Dispatcher.apply"):
            with self.subTest(name=name):
                hit = search.search(self.db, name)[0]
                self.assertEqual(hit.get("qualified_name"), name)
        hits = search.search(self.db, self.question, path_glob="models.py")
        self.assertEqual({hit["path"] for hit in hits}, {"models.py"})
