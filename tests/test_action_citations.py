"""Choosing a passage inside a long, already-ranked symbol."""

import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from grephopper import search, workspace


class ActionCitations(unittest.TestCase):
    def excerpt(
        self, source, *, budget=1800, name="TicketEditor", path="Tickets.swift"
    ):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp).resolve()
            (root / path).write_text(source)
            db = workspace.connect(root / "db.sqlite")
            try:
                workspace.refresh(db, [str(root)], "native")
                # Isolate passage selection from class vs. method ranking.
                hit = db.execute(
                    "SELECT * FROM symbols WHERE name=?", (name,)
                ).fetchone()
                with (
                    patch.object(search, "_rank", return_value=[dict(hit, reasons=[])]),
                    patch.object(search, "configured_embeddings", return_value=None),
                ):
                    ctx = search.context(
                        db, "Where does the editor update or create a ticket?", budget
                    )
            finally:
                db.close()
        self.assertLessEqual(search._tokens(ctx), ctx["estimated_tokens"])
        self.assertLessEqual(ctx["estimated_tokens"], budget)
        (item,) = ctx["evidence"]
        self.assertEqual(
            item["text"],
            "\n".join(source.splitlines()[item["start"] - 1 : item["end"]]),
        )
        return item["text"]

    def editor(self, branch):
        return (
            "final class TicketEditor {\n"
            + "".join(f"    let field{i}: CreateTicketState\n" for i in range(60))
            + "\n" * 50
            + "    func submit() {\n"
            + branch
            + "    }\n}\n"
        )

    def test_decision_survives_repetitive_fields(self):
        branch = """        if let key = currentKey {
            service.updateTicket(key)
        } else {
            service.createTicket()
        }
"""
        for budget in (720, 1800, 3000):
            with self.subTest(budget=budget):
                text = self.excerpt(self.editor(branch), budget=budget)
                self.assertIn(branch.strip(), text)

    def test_repeated_call_and_quoted_calls_do_not_make_a_pair(self):
        branch = """        if retry {
            service.updateTicket(key)
            service.updateTicket(key)
            // service.createTicket()
            print("service.createTicket()")
        }
"""
        self.assertIn("CreateTicketState", self.excerpt(self.editor(branch)))

    def test_unrelated_calls_outside_the_decision_do_not_displace_it(self):
        source = (
            "func submit() {\n"
            "    if let id = ticket.id {\n"
            "        updateTicket(ticket)\n"
            "    } else {\n"
            "        createTicket(ticket)\n"
            "    }\n"
            + "".join(f"    state.check{i}()\n" for i in range(60))
            + "    analytics.createMetric()\n    analytics.updateMetric()\n}\n"
        )
        for budget in (720, 1800, 3000):
            with self.subTest(budget=budget):
                text = self.excerpt(source, budget=budget, name="submit")
                self.assertIn("if let id", text)
                self.assertIn("createTicket(ticket)", text)
                self.assertIn("updateTicket(ticket)", text)
                self.assertNotIn("analytics", text)

    def test_python_comment_is_not_a_decision_or_a_call(self):
        source = (
            "def submit(ticket):\n"
            "    if ticket.id:\n"
            "        update_ticket(ticket)\n"
            "    else:\n"
            "        create_ticket(ticket)\n"
            + "".join(f"    state.check{i}()\n" for i in range(60))
            + "    # Old API: if valid\n"
            "    # Old API: service.create_ticket()\n"
            "    # Old API: service.update_ticket()\n"
            "    return state\n"
        )
        text = self.excerpt(source, name="submit", path="tickets.py")
        self.assertIn("if ticket.id:", text)
        self.assertNotIn("Old API", text)
