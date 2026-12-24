"""Opt-in behavior ranking on small, model-free workspace snapshots."""

import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from grephopper import behavior, search, workspace

EN = "What happens to the order payment when the cart limit is 42?"
RU = "Как меняется оплата заказа при лимите корзины 42?"
PREVIEWS = "".join(
    f"def preview_{i}(cart, order):\n    return cart.limit, order.payment\n"
    for i in range(6)
)
SUBMIT = (
    "def submit(cart, order):\n    if cart.limit == 42:\n        return order.payment\n"
)


@patch.dict(
    "os.environ",
    GREPHOPPER_E5_DIR="",
    GREPHOPPER_EMBED_MODEL="",
    GREPHOPPER_TRANSLATE_DIR="",
    GREPHOPPER_RERANK_DIR="",
)
class BehavioralRanking(unittest.TestCase):
    def index(self, sources):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        base = Path(tmp.name).resolve()
        root = base / "shop"
        for path, body in sources.items():
            file = root / path
            file.parent.mkdir(parents=True, exist_ok=True)
            file.write_text(body)
        db = workspace.connect(base / "index.sqlite")
        self.addCleanup(db.close)
        workspace.refresh(db, [root], "native")
        return db

    def test_decision_moves_one_hit_without_changing_scores_or_later_searches(self):
        db = self.index({"store.py": PREVIEWS + SUBMIT})
        for question in (EN, RU):
            with self.subTest(question=question):
                original = search.search(db, question)
                expected = original.copy()
                winner = expected.pop()
                self.assertEqual(winner["name"], "submit")
                reasons = winner["reasons"] + [
                    "query terms near a decision and outcome"
                ]
                expected.insert(4, dict(winner, reasons=reasons))
                promoted = search.search(db, question, behavioral=True)
                self.assertEqual(promoted, expected)
                self.assertEqual(
                    search.search(db, question, limit=5, behavioral=True), promoted[:5]
                )
                self.assertEqual(search.search(db, question), original)

                traced = search.search(db, question, behavioral=True, diagnostics=True)
                self.assertEqual(
                    traced,
                    search.search(db, question, behavioral=True, diagnostics=True),
                )
                for rank, hit in enumerate(traced["hits"], 1):
                    self.assertEqual(hit.pop("rank"), rank)
                    self.assertEqual(hit.pop("previous_in_file"), rank - 1)
                    self.assertIsNotNone(hit.pop("lexical_rank"))
                self.assertEqual(traced["hits"], promoted)

    def test_comments_strings_and_a_different_threshold_do_not_qualify(self):
        db = self.index(
            {
                "store.py": PREVIEWS
                + "def hint(cart, order):\n    pass  # if cart.limit == 42: return order.payment\n"
                + 'def text(cart, order):\n    return "if cart.limit == 42: return order.payment"\n'
                + "def fallback(value):\n    if value: # cart limit 42 order payment\n        return None\n"
                + SUBMIT.replace("42", "41")
            }
        )
        baseline = search.search(db, EN)
        self.assertTrue(
            {"hint", "text", "fallback", "submit"} <= {h["name"] for h in baseline[5:]}
        )
        self.assertEqual(search.search(db, EN, behavioral=True), baseline)

    def test_go_comment_must_name_the_declaration(self):
        body = "(cart Cart, order Order) int { return cart.limit + order.payment }\n"
        comment = " finds the order payment for a cart limit of 42.\n"
        code = "package shop\n" + "".join(f"func Preview{i}{body}" for i in range(5))
        code += (
            f"// CheckCart{comment}func Check{body}// Finish{comment}func Finish{body}"
        )
        db = self.index({"store.go": code})
        original = search.search(db, EN)
        self.assertEqual([h["name"] for h in original[5:7]], ["Check", "Finish"])
        hit = search.search(db, EN, limit=5, behavioral=True)[4]
        self.assertEqual(hit["name"], "Finish")
        self.assertIn("matching declaration comment and implementation", hit["reasons"])
        context = search.context(
            db, EN, behavioral=True, compact=True, diagnostics=True, budget=4500
        )
        item = next(e for e in context["evidence"] if e["symbol"] == "Finish")
        # A separate, already cited comment must not be added a second time.
        self.assertEqual(sum("// Finish" in e["text"] for e in context["evidence"]), 1)
        self.assertFalse(item["truncated"])
        self.assertEqual(
            item["text"], "\n".join(code.splitlines()[item["start"] - 1 : item["end"]])
        )
        self.assertLessEqual(search._tokens(context), 4500)
        # With room for code and a short comment, but no additional citation,
        # the comment and the declaration may share a source range.
        narrow = search.context(
            db,
            EN,
            behavioral=True,
            compact=True,
            diagnostics=True,
            budget=context["estimated_tokens"]
            - search._tokens(context["evidence"][-1])
            + 25,
        )
        shown = next(e for e in narrow["evidence"] if e["symbol"] == "Finish")
        self.assertTrue(shown["text"].startswith("// Finish"))
        self.assertEqual(shown["end"], item["end"])
        self.assertLessEqual(search._tokens(narrow), narrow["budget"])

    def test_keep_one_copy_of_repeated_clues_when_another_branch_mutates_state(self):
        copies = ["preview", "quote", "apply", "check", "preview", "save"]
        for path, body in (
            ("store.py", "    if cart.limit == 42:\n        order.set_payment(cart)"),
            ("store.go", "if cart.limit == 42 {\n    order.setPayment(cart)\n}"),
        ):
            with self.subTest(path=path):
                hits = [
                    dict(
                        name=name,
                        repo="/store",
                        path=f"v{i}/{path}",
                        kind="function",
                        start=1,
                        end=3,
                        score=1 - i * 0.02,
                        matched_terms=["cart", "limit"],
                        reasons=[],
                    )
                    for i, name in enumerate(copies)
                ]

                def read(hit):
                    if hit["name"] == "save":
                        return (
                            "def save(cart, order):\n" + body
                            if path.endswith(".py")
                            else body
                        ).splitlines()
                    return SUBMIT.splitlines()

                behavior.promote(hits, EN, search._query_terms(EN), search._terms, read)
                self.assertEqual([h["name"] for h in hits[:4]], copies[:4])
                self.assertEqual(hits[4]["name"], "save")
                self.assertEqual(hits[5]["name"], "preview")

    def test_keep_a_whole_function_when_the_last_branch_fits(self):
        body = (
            "def charge(wallet):\n"
            "    if wallet.payment:\n"
            + "        wallet.balance += 1\n" * 48
            + "    else:\n        return wallet.refund\n"
        )
        db = self.index({"payments.py": body})
        query = "What happens to wallet balance after a payment or refund?"
        plain = search.context(db, query, budget=3000)
        self.assertNotEqual(plain["evidence"][0]["text"], body.rstrip())
        whole = search.context(db, query, budget=3000, behavioral=True)
        self.assertEqual(whole["evidence"][0]["text"], body.rstrip())
        small = search.context(db, query, budget=480, behavioral=True)
        self.assertLessEqual(small["estimated_tokens"], 480)
        self.assertNotEqual(small["evidence"][0]["text"], body.rstrip())

        # Leave room for competing candidates at the usual budget. The
        # choice of citation format need not change the selected window.
        db = self.index(
            {"payments.py": body + "\ndef show(wallet): return wallet.balance\n"}
        )
        for budget in (3000, 4500):
            for compact in (False, True):
                result = search.context(
                    db, query, budget=budget, behavioral=True, compact=compact
                )
                payment = next(e for e in result["evidence"] if e["symbol"] == "charge")
                self.assertEqual(payment["text"] == body.rstrip(), budget > 3000)

    def test_explain_includes_only_the_visible_dispatchers_other_arm(self):
        query = "What happens to wallet balance after a refund success or failure?"
        code = (
            "def dispatch(wallet, refund):\n"
            "    if refund.approved:\n"
            "        return handle_success(wallet)\n"
            "    else:\n"
            "        return handle_failure(wallet)\n\n"
            "def handle_success(wallet):\n"
            "    wallet.balance += wallet.refund\n"
            "    return wallet.balance\n\n"
            "def handle_failure(wallet):\n"
            "    return False\n"
        )
        # Crowding pushes the short branch outside retrieval's 32 candidates.
        previews = "".join(
            f"def details{i}(wallet):\n    return wallet.refund.balance, wallet.failure\n"
            for i in range(6)
        )
        sources = {f"view{i}.py": previews for i in range(6)}
        db = self.index({**sources, "payments.py": code})
        hits = search.search(db, query, limit=32, behavioral=True)
        self.assertNotIn("handle_failure", {h["name"] for h in hits})
        opts = dict(compact=True, diagnostics=True, budget=3000)
        plain = search.context(db, query, **opts)
        self.assertNotIn("handle_failure", {e["symbol"] for e in plain["evidence"]})
        result = search.context(db, query, behavioral=True, **opts)
        entries = result["evidence"]
        (alternate,) = [e for e in entries if e.get("role") == "alternate"]
        self.assertEqual(alternate["symbol"], "handle_failure")
        self.assertIsNone(alternate["rank"])
        self.assertFalse(alternate["truncated"])
        self.assertEqual(result["files"][alternate["file"]]["path"], "payments.py")
        self.assertEqual(
            alternate["text"], "def handle_failure(wallet):\n    return False"
        )
        prior = {e["symbol"] for e in entries[: entries.index(alternate)]}
        self.assertTrue({"handle_success", "dispatch"} <= prior)
        self.assertLessEqual(result["estimated_tokens"], opts["budget"])
        self.assertEqual(hits, search.search(db, query, limit=32, behavioral=True))

        # Both graph edges still exist, but the calls can be sequential.
        for dispatch in (
            "    handle_success(wallet)\n    ",
            '    handle_success(wallet); """\n    else:\n        """; ',
            "    for value in refund.approved:\n        handle_success(wallet)\n    else:\n        ",
            "    if handle_success(wallet): return True\n    else:\n        ",
        ):
            with self.subTest(dispatch=dispatch):
                sequential = code.replace(
                    "    if refund.approved:\n        return handle_success(wallet)\n    else:\n        ",
                    dispatch,
                )
                db = self.index({**sources, "payments.py": sequential})
                other = search.context(db, query, behavioral=True, **opts)
                self.assertFalse(
                    any(e.get("role") == "alternate" for e in other["evidence"])
                )

    def test_else_in_a_go_comment_is_not_a_branch(self):
        lines = [
            "func dispatch(ok bool) {",
            "    if ok {",
            "        handleSuccess() /*",
            "    } else {",
            "        */ handleFailure()",
            "    }",
            "}",
            "func handleSuccess() {}",
            "func handleFailure() {}",
        ]
        caller = dict(path="dispatch.go", start=1, end=7)
        success = dict(name="handleSuccess", start=8, end=8)
        failure = dict(name="handleFailure", start=9, end=9)
        self.assertFalse(behavior._opposing_calls(lines, caller, success, failure, {}))
        lines[2] = "        handleSuccess()"
        lines[4] = "        handleFailure()"
        self.assertTrue(behavior._opposing_calls(lines, caller, success, failure, {}))

    def test_exact_and_qualified_subjects_keep_their_full_ranking(self):
        db = self.index(
            {
                "store.py": PREVIEWS + SUBMIT,
                "ledger.py": "class Ledger:\n    def enter(self, cart, order):\n        return cart.limit, order.payment\n",
            }
        )
        for query in (
            "Ledger.enter",
            "What does Ledger.enter do with the order payment when the cart limit is 42?",
        ):
            with self.subTest(query=query):
                baseline = search.search(db, query)
                self.assertEqual(baseline[0]["qualified_name"], "Ledger.enter")
                self.assertEqual(search.search(db, query, behavioral=True), baseline)

    def test_scoped_search_never_promotes_an_excluded_file_or_a_test(self):
        db = self.index(
            {
                "views.py": PREVIEWS,
                "store.py": SUBMIT,
                "tests/test_store.py": PREVIEWS + SUBMIT,
            }
        )
        for filters, path in [
            (dict(source="code", exclude_glob="store.py"), "views.py"),
            (dict(source="tests"), "tests/test_store.py"),
        ]:
            with self.subTest(filters=filters):
                baseline = search.search(db, RU, **filters)
                self.assertGreater(len(baseline), 5)
                self.assertEqual({hit["path"] for hit in baseline}, {path})
                self.assertEqual(
                    search.search(db, RU, behavioral=True, **filters), baseline
                )
