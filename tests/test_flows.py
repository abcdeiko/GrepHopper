import tempfile
import unittest
from pathlib import Path

from grephopper import flows, workspace


class FlowTest(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        root = Path(tmp.name).resolve()
        self.front = root / "front"
        self.back = root / "back"
        self.front.mkdir()
        self.back.mkdir()
        (self.front / "screen.js").write_text(
            "function startOrder() {\n  return axios.post('/orders')\n}\n"
        )
        (self.back / "server.py").write_text(
            "@app.post('/orders')\ndef submit_order():\n    return save_order()\n\ndef save_order():\n    return True\n"
        )
        self.db = workspace.connect(root / "db.sqlite3")
        self.addCleanup(self.db.close)
        self.refresh()

    def refresh(self):
        workspace.refresh(self.db, [str(self.front), str(self.back)], "native")

    def test_http_and_call_have_source_evidence(self):
        scenario = flows.flow(self.db, "startOrder")
        self.assertEqual(
            [x["name"] for x in scenario["steps"]],
            ["startOrder", "submit_order", "save_order"],
        )
        self.assertFalse(scenario["truncated"])
        route = scenario["transitions"][0]["route_sites"][0]
        self.assertEqual(
            (
                route["method"],
                route["route"],
                route["client_line"],
                route["server_line"],
            ),
            ("POST", "/orders", 2, 1),
        )
        self.assertEqual(route["server_digest"], scenario["steps"][1]["digest"])
        self.assertEqual(scenario["transitions"][1]["kind"], "calls")

    def test_traversal_bound_reports_frontier(self):
        scenario = flows.flow(self.db, "startOrder", depth=1)
        self.assertEqual(len(scenario["steps"]), 2)
        self.assertTrue(scenario["truncated"])
        self.assertEqual(scenario["frontier"], [scenario["steps"][-1]["id"]])

    def test_ambiguity_and_missing_anchor(self):
        self.assertEqual(
            flows.flow(self.db, "What orders fail?")["anchor_status"], "missing"
        )
        (self.front / "fixture.py").write_text("def save_order(): return False\n")
        self.refresh()
        self.assertEqual(
            flows.flow(self.db, "save_order")["anchor_status"], "ambiguous"
        )
        variant = flows.flow(self.db, "save_order", repo=str(self.back))
        self.assertEqual(variant["anchor_status"], "exact")
        self.assertEqual(variant["steps"][0]["path"], "server.py")

    def test_unknown_python_receiver_stays_unresolved(self):
        (self.back / "worker.py").write_text(
            "def save(): pass\ndef use(callback): callback.save()\n"
        )
        self.refresh()
        self.assertEqual(
            [x["name"] for x in flows.flow(self.db, "use")["steps"]], ["use"]
        )
        self.assertTrue(
            self.db.execute(
                "SELECT 1 FROM fc_refs WHERE name='save' AND kind='calls'"
            ).fetchone()
        )
