import sqlite3
import tempfile
import unittest
from pathlib import Path

from grephopper import index, search
from grephopper.http_matches import http_matches
from grephopper.scope import make_scope


class HttpMatches(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        root = Path(tmp.name).resolve()
        self.a, self.b = str(root / "a"), str(root / "b")
        for path, body in {
            "a/Requests.swift": (
                'struct Create {\n let method = "POST"\n let path = "v2/items"\n}\n'
                'struct List {\n let path = "/v2/items"\n let method = "GET"\n}\n'
                'struct Find {\n let method = "GET"\n var path: String { "v2/items/\\(id)" }\n}\n'
                'struct WrongVerb {\n let method = "PUT"\n}\n'
                'struct WrongPath {\n let path = "v2/items"\n}\n'
                '// api.send("PUT", "v2/items")\n'
            ),
            "a/Retry.swift": 'func retry() { api.send("POST", "v2/items") }',
            "a/Tests/Api.swift": 'func test() { api.send("POST", "v2/items") }',
            "b/src/Api.kt": (
                'fun add() = client.send(\n "POST",\n "v2/items", draft)\n'
                'fun list() = client.send("GET", "v2/items")\n'
                'fun find() = client.send("GET", "v2/items/$id")\n'
                'fun delete() = client.send("DELETE", "v2/items/$id")\n'
                'fun patch() = client.send("PATCH", "v2/items/$id")\n'
            ),
            "b/api.py": '@app.patch(\n "/users/{id}"\n)\ndef edit(): pass\n',
            "a/app.ts": (
                "function edit() {\n return fetch('/users/:id', {\n"
                "  method: 'PATCH'\n })\n}\n"
            ),
        }.items():
            file = root / path
            file.parent.mkdir(parents=True, exist_ok=True)
            file.write_text(body)
        self.db = sqlite3.connect(":memory:")
        self.addCleanup(self.db.close)
        index.sync(self.db, [self.a, self.b], graph="native")
        search.prepare_postings(self.db)

    def find(self, query, limit=10, **filters):
        return http_matches(self.db, query, make_scope(**filters), limit)

    def test_collection_methods_and_balanced_first_page(self):
        hits = self.find("Где отправляется POST /v2/items?", limit=2)
        self.assertEqual(
            [(h["name"], h["start"], h["end"]) for h in hits],
            [("Create", 2, 3), ("add", 1, 3)],
        )
        self.assertEqual(
            [h["name"] for h in self.find("GET v2/items")], ["List", "list"]
        )
        self.assertEqual(self.find("PUT /v2/items"), [])
        self.assertIsNone(self.find("/v2/items"))
        self.assertIsNone(self.find("post a comment"))
        self.assertIsNone(self.find("get src/server.py"))

    def test_resource_template_is_distinct_from_collection(self):
        self.assertEqual(
            [h["name"] for h in self.find("GET /v2/items/{itemId}")], ["Find", "find"]
        )
        for verb in ("PATCH", "DELETE"):
            self.assertEqual(self.find(verb + " /v2/items"), [])
            (record,) = self.find(verb + " /v2/items/:id")
            self.assertEqual(record["name"], verb.lower())

    def test_context_never_splits_verb_from_path(self):
        for budget in (256, 400, 1500):
            context = search.context(
                self.db, "POST /v2/items", budget=budget, source="code"
            )
            for entry in context["evidence"]:
                self.assertIn("POST", entry["text"])
                self.assertIn("v2/items", entry["text"])
            self.assertLessEqual(context["estimated_tokens"], budget)
        self.assertEqual({e["repo"] for e in context["evidence"]}, {self.a, self.b})

    def test_scoped_calls_do_not_reuse_foreign_candidates(self):
        query = "POST /v2/items"
        self.assertEqual(len(self.find(query, repo=self.a, source="code")), 2)
        self.assertEqual(self.find(query, repo=self.b)[0]["name"], "add")
        self.assertEqual(self.find(query, repo=self.a, language="kotlin"), [])
        self.assertEqual(self.find(query, repo=self.b, exclude_glob="src/*"), [])
        self.assertEqual(self.find(query, source="tests")[0]["name"], "test")

    def test_multiline_routes_keep_the_method_and_path(self):
        hits = self.find("PATCH /users/{user}")
        self.assertEqual(
            [(h["path"], h["start"], h["end"]) for h in hits],
            [("app.ts", 2, 4), ("api.py", 1, 3)],
        )
