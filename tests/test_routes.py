import sqlite3
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from grephopper import index


class RouteTests(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.client = Path(temp.name, "client").resolve()
        self.server = self.client.with_name("server")
        self.client.mkdir()
        self.server.mkdir()
        self.db = sqlite3.connect(":memory:")
        self.addCleanup(self.db.close)

    def sync(self):
        return index.sync(self.db, [self.client, self.server], "native")

    def test_fetch_to_fastapi_and_invalidation(self):
        (self.client / "call.ts").write_text(
            "export async function load(id) {\n"
            " return fetch(\x60${base}/users/${id}/?compact=true\x60, {method:'PATCH'})\n}\n"
        )
        server = self.server / "api.py"
        server.write_text(
            '@router.patch("/users/{user_id}")\nasync def update(user_id): pass\n'
        )
        self.assertEqual(self.sync()["http_candidates"], 1)
        ev = dict(self.db.execute("SELECT * FROM route_evidence").fetchone())
        self.assertEqual(
            (ev["method"], ev["route"], ev["client_line"], ev["server_line"]),
            ("PATCH", "/users/{}", 2, 1),
        )
        self.assertEqual(
            self.db.execute(
                "SELECT name FROM symbols WHERE id=?", (ev["dst"],)
            ).fetchone()[0],
            "update",
        )
        with patch("grephopper.routes._javascript", side_effect=AssertionError):
            self.assertEqual(self.sync()["http_candidates"], 1)
        server.write_text('@router.get("/users/{id}")\ndef read(id): pass\n')
        self.assertEqual(self.sync()["http_candidates"], 0)
        self.assertIsNone(
            self.db.execute(
                "SELECT * FROM edges WHERE kind='http_candidate'"
            ).fetchone()
        )

    def test_requests_to_express_ambiguity_and_deletion(self):
        (self.client / "call.py").write_text(
            'def load(uid):\n return requests.get(f"https://host/users/{uid}")\n'
        )
        (self.server / "api.js").write_text("router.get('/users/:id', showUser)\n")
        self.assertEqual(self.sync()["http_candidates"], 1)
        other = self.server / "other.js"
        other.write_text("app.get('/users/current', showCurrent)\n")
        self.assertEqual(self.sync()["http_candidates"], 0)
        other.write_text("app.get('/users/:user', showOther)\n")
        self.assertEqual(self.sync()["http_candidates"], 0)
        other.unlink()
        self.assertEqual(self.sync()["http_candidates"], 1)

    def test_filter_comments_dynamic_calls_and_method_mismatch(self):
        (self.client / "call.js").write_text("""
        // axios.delete('/orders/42')
        /* fetch('/orders/42', {method:'DELETE'}) */
        const text = "axios.delete('/orders/42')"
        fetch('/orders/42', options)
        fetch('/orders/42', {method: dynamic})
        fetch('/orders/42', { ...config })
        axios.delete('/orders/42' + suffix)
        axios.get('/orders/42')
        axios.delete('/orders/42')
        """)
        (self.server / "api.py").write_text(
            '@app.route("/orders/<int:id>",methods=["DELETE"])\ndef remove(id): pass\n'
        )
        self.assertEqual(self.sync()["http_candidates"], 1)
        self.assertEqual(
            self.db.execute("SELECT client_line FROM route_evidence").fetchone()[0], 10
        )

    def test_existing_cache_upgrade_and_single_repo_no_scan(self):
        (self.client / "call.py").write_text("httpx.get('/billing')\n")
        (self.server / "api.js").write_text("app.get('/billing', getBill)\n")
        self.assertEqual(self.sync()["http_candidates"], 1)
        self.db.execute("DELETE FROM fc_route_state")
        self.db.execute("DELETE FROM route_evidence")
        self.assertEqual(self.sync()["http_candidates"], 1)
        with patch("grephopper.routes._python", side_effect=AssertionError):
            self.assertEqual(
                index.sync(self.db, [self.client], "native")["http_candidates"], 0
            )

    def test_cross_repo_edit_reuses_unchanged_parser_results(self):
        (self.client / "call.py").write_text("httpx.get('/billing')\n")
        (self.server / "api.js").write_text("app.get('/billing', getBill)\n")
        self.assertEqual(self.sync()["http_candidates"], 1)
        (self.server / "api.js").write_text("app.get('/shipping', getShip)\n")
        with patch("grephopper.routes._python", side_effect=AssertionError):
            self.assertEqual(self.sync()["http_candidates"], 0)
        (self.server / "api.js").unlink()
        self.assertEqual(self.sync()["http_candidates"], 0)
        self.assertFalse(
            self.db.execute(
                "SELECT 1 FROM fc_route_sites WHERE role='server'"
            ).fetchone()
        )
