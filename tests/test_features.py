import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from grephopper import features, workspace


class FeatureTests(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        home = Path(temp.name).resolve()
        self.a, self.b = home / "client", home / "server"
        self.a.mkdir()
        self.b.mkdir()
        self.db = workspace.connect(home / "test.sqlite3")
        self.addCleanup(self.db.close)
        self.write(
            self.a,
            "src/orders/api.py",
            """def send_order(order_id):
    return requests.post(f"/orders/{order_id}")
""",
        )
        self.write(
            self.a,
            "src/inventory/calculate.py",
            """def available_stock():
    return 3
""",
        )
        self.write(
            self.a,
            "tests/test_orders.py",
            """def test_order():
    assert send_order(1)
""",
        )
        self.write(
            self.a,
            "OrdersTests.swift",
            """func testsTheOrder() {
}
""",
        )
        self.write(
            self.a,
            "src/orders/README.md",
            """# Checkout and order creation

Client-side order management.
""",
        )
        self.write(
            self.b,
            "src/orders/api.py",
            """@app.post("/orders/{order_id}")
def create_order(order_id):
    return format_order(order_id)
""",
        )
        self.write(
            self.b,
            "src/formatting/payloads.py",
            """def format_order(order_id):
    return {"id":order_id}
""",
        )
        self.sync()

    def sync(self):
        workspace.refresh(self.db, [self.a, self.b], "native")

    @staticmethod
    def write(repo, name, data):
        path = repo / name
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(data, encoding="utf-8")
        return path

    def listed(self, repo, group):
        return next(
            v
            for v in features.feature_map(self.db)["features"]
            if v["repo"] == str(repo) and v["group"] == group
        )

    def test_map_filter_paging_and_separate_repositories(self):
        page = features.feature_map(self.db, limit=1)
        self.assertEqual(page["total"], 6)
        self.assertEqual(page["next_offset"], 1)
        following = features.feature_map(self.db, limit=1, offset=page["next_offset"])
        self.assertNotEqual(page["features"][0]["id"], following["features"][0]["id"])
        target = self.listed(self.b, "src/orders/")
        twin = self.listed(self.a, "src/orders/")
        self.assertNotEqual(target["id"], twin["id"])
        self.assertEqual(twin["indexed_files"], 2)
        named = features.feature_map(self.db, query="createOrder")["features"]
        self.assertEqual([item["id"] for item in named], [target["id"]])

    def test_detailed_module_contains_cited_evidence(self):
        group = self.listed(self.b, "src/orders/")
        server = features.feature(self.db, group["id"])
        entry = server["entry_points"][0]
        self.assertEqual(
            (entry["name"], entry["start"], entry["reason"]),
            ("create_order", 1, "HTTP handler candidate"),
        )
        route = server["route_candidates"][0]
        self.assertEqual(
            (route["client_line"], route["server_line"], route["route"]),
            (2, 1, "/orders/{}"),
        )
        self.assertEqual(route["server_digest"], entry["digest"])
        self.assertEqual(
            server["outgoing_dependencies"][0]["target_feature"]["group"],
            "src/formatting/",
        )
        client = features.feature(self.db, self.listed(self.a, "src/orders/")["id"])
        self.assertEqual(
            client["purpose_hints"][0]["text"], "Checkout and order creation"
        )
        self.assertEqual(
            client["outgoing_dependencies"][0]["target_feature"]["repo"], str(self.b)
        )
        self.assertEqual(
            client["candidate_tests"][0]["basis"], "static call from test file"
        )
        self.assertTrue(
            any(
                test["path"] == "OrdersTests.swift"
                for test in client["candidate_tests"]
            )
        )

    def test_current_verified_notes_and_generated_hints(self):
        group = self.listed(self.a, "src/orders/")
        sid, digest = self.db.execute("""SELECT s.id,f.digest FROM symbols s
                                      JOIN files f USING(repo,path) WHERE s.name='send_order'""").fetchone()
        workspace.remember(
            self.db,
            "draft",
            "waiting",
            [{"path": "src/orders/api.py", "repo": str(self.a)}],
        )
        workspace.remember(
            self.db,
            "verified",
            "checked",
            [
                {"path": "src/orders/api.py", "repo": str(self.a)},
                {"path": "src/inventory/calculate.py", "repo": str(self.a)},
            ],
            verified=True,
        )
        self.db.execute(
            "INSERT INTO annotations VALUES (?,?,?)", (sid, digest, "Generated summary")
        )
        self.db.execute(
            "INSERT INTO annotation_info VALUES (?,?,?)", (sid, "model", '["renewal"]')
        )
        detail = features.feature(self.db, group["id"])
        self.assertEqual(
            [note["title"] for note in detail["verified_notes"]], ["verified"]
        )
        self.assertEqual(detail["model_generated_hints"][0]["topics"], ["renewal"])
        self.write(
            self.a, "src/inventory/calculate.py", "def available_stock(): return 4\n"
        )
        self.sync()
        detail = features.feature(self.db, group["id"])
        self.assertFalse(detail["verified_notes"])
        self.assertTrue(detail["model_generated_hints"])
        self.write(
            self.a, "src/orders/api.py", "def send_order(order_id): return order_id\n"
        )
        self.sync()
        detail = features.feature(self.db, group["id"])
        self.assertFalse(detail["model_generated_hints"])
        self.assertFalse(detail["route_candidates"])

    def test_semantic_results_group_representative_citations(self):
        names = (
            "format_order",
            "send_order",
            "Checkout and order creation",
            "available_stock",
        )
        hits = [
            dict(
                self.db.execute(
                    "SELECT * FROM symbols WHERE name=?", (name,)
                ).fetchone(),
                reasons=["fixture"],
            )
            for name in names
        ]
        with patch("grephopper.search.search", return_value=hits) as search:
            result = features.feature_map(
                self.db, "Где создаётся заказ?", limit=2, semantic=True
            )
        search.assert_called_once_with(self.db, "Где создаётся заказ?", limit=100)
        self.assertEqual(result["search_mode"], "semantic")
        self.assertEqual(result["total"], 3)
        self.assertEqual(
            [item["group"] for item in result["features"]],
            ["src/formatting/", "src/orders/"],
        )
        self.assertEqual(
            [item["name"] for item in result["features"][1]["matches"]],
            list(names[1:3]),
        )
        self.assertTrue(result["features"][1]["matches"][0]["digest"])
        self.assertEqual(result["next_offset"], 2)
        self.assertEqual(
            features.feature_map(self.db, semantic=True)["search_mode"], "names"
        )

    def test_dependency_limit_applies_after_grouping(self):
        self.write(
            self.a,
            "src/orders/more.py",
            "".join(
                f"def inventory_call_{i}(): return available_stock()\n"
                for i in range(12)
            ),
        )
        self.sync()
        ref = self.listed(self.a, "src/orders/")
        limited = features.feature(self.db, ref["id"], limit=1)
        self.assertTrue(limited["outgoing_dependencies_truncated"])
        full = features.feature(self.db, ref["id"], limit=2)
        self.assertFalse(full["outgoing_dependencies_truncated"])
        self.assertEqual(
            [x["target_feature"]["group"] for x in full["outgoing_dependencies"]],
            ["src/inventory/", "src/orders/"],
        )

    def test_removed_group_and_invalid_id(self):
        group = self.listed(self.a, "src/inventory/")
        (self.a / "src/inventory/calculate.py").unlink()
        self.sync()
        for bad in [
            group["id"],
            "module_danger!",
            features._identifier(str(self.a), "src/"),
        ]:
            with self.assertRaises(ValueError):
                features.feature(self.db, bad)

    def test_map_accepts_default_sqlite_row_factory(self):
        self.db.row_factory = None
        group = self.listed(self.a, "src/orders/")
        result = features.feature(self.db, group["id"], limit=1)
        self.assertEqual(len(result["entry_points"]), 1)
        self.assertEqual(result["entry_points"][0]["path"], "src/orders/api.py")


if __name__ == "__main__":
    unittest.main()
