import os
import sqlite3
import unittest
from unittest.mock import patch

from grephopper.search import (
    OllamaEmbeddingProvider,
    _is_test,
    configured_embeddings,
    context,
    prewarm,
    retrieval_limitations,
    search,
)


class FakeEmbeddings:
    identity = "fixture-v1"

    def __init__(self):
        self.document_queries = 0

    def embed(self, texts):
        self.document_queries += sum("\n" in text for text in texts)
        return [[1.0, 0.0] if "renewal" in text else [0.0, 1.0] for text in texts]


class SearchTest(unittest.TestCase):
    def setUp(self):
        self.db = sqlite3.connect(":memory:")
        self.addCleanup(self.db.close)
        self.db.row_factory = sqlite3.Row
        self.db.executescript("""
            CREATE TABLE files (repo TEXT, path TEXT, digest TEXT, body TEXT, PRIMARY KEY(repo,path));
            CREATE TABLE symbols (id TEXT PRIMARY KEY,repo TEXT,path TEXT,name TEXT,kind TEXT,start INT,end INT,summary TEXT);
            CREATE TABLE edges (src TEXT,dst TEXT,kind TEXT,confidence REAL);
            CREATE TABLE notes (id TEXT PRIMARY KEY,title TEXT,body TEXT,status TEXT);
            CREATE TABLE note_sources (note_id TEXT,repo TEXT,path TEXT,digest TEXT);
        """)
        self.add(
            "restore",
            "/client",
            "checkout.py",
            "restorePurchases",
            "def restorePurchases():\n    reconcileEntitlements()\n    return True",
            "Recover purchase history",
        )
        self.add(
            "cart",
            "/client",
            "cart.py",
            "addToCart",
            "def addToCart(item):\n    items.append(item)",
        )
        self.add(
            "audit",
            "/server",
            "handlers.py",
            "reconcileEntitlements",
            "def reconcileEntitlements():\n    renewal()",
        )
        self.add(
            "test",
            "/server",
            "tests/test_handler.py",
            "test_handler",
            "def test_handler():\n    assert expected",
        )
        self.db.executemany(
            "INSERT INTO edges VALUES (?,?,?,?)",
            [
                ("restore", "audit", "CALLS", 0.91),
                ("test", "audit", "TESTS", 0.94),
            ],
        )
        self.addCleanup(patch.stopall)
        patch.dict(
            os.environ, {"GREPHOPPER_EMBED_MODEL": "", "GREPHOPPER_E5_DIR": ""}
        ).start()

    def add(self, id, repo, path, name, body, summary=""):
        self.db.execute(
            "INSERT INTO files VALUES (?,?,?,?)", (repo, path, f"revision-{id}", body)
        )
        self.db.execute(
            "INSERT INTO symbols VALUES (?,?,?,?,?,?,?,?)",
            (id, repo, path, name, "function", 1, len(body.splitlines()), summary),
        )

    def test_behavior_prefers_code_using_an_option_over_a_test_double(self):
        from grephopper.research import _guided_evidence

        self.add(
            "fake", "/client", "tests/mock.py", "onTimeout", "def onTimeout(): pass"
        )
        self.add(
            "worker",
            "/client",
            "worker.py",
            "dispatch",
            "def dispatch(options):\n    if options.onTimeout:\n        return 17",
        )
        query = "Какое значение возвращается при onTimeout?"

        def first(text):
            evidence, _ = _guided_evidence(self.db, text, 900)
            return evidence[0]["symbol_id"]

        with patch.dict(os.environ, GREPHOPPER_BEHAVIOR="0"):
            self.assertEqual(first(query), "fake")
            public = search(self.db, query)
        with patch.dict(os.environ, GREPHOPPER_BEHAVIOR="1"):
            self.assertEqual(first(query), "worker")
            self.assertEqual(search(self.db, query), public)
            self.assertEqual(first("onTimeout"), "fake")
            self.assertEqual(first("Как работает dispatch()?"), "worker")

    def test_guided_fusion_uses_consensus_only_without_a_named_target(self):
        from grephopper.research import _evidence_cost

        # A strong name match and a semantic match each have one rival.
        # Only the caller occurs in both lists.
        lexical = {
            "cart": (1.0, ["lexical: cart"]),
            "restore": (0.1, ["lexical: cart"]),
        }
        vectors = {"test": 0.95, "restore": 0.4}
        self.db.execute("DELETE FROM edges")

        def lists(*args):
            return lexical.copy(), dict.fromkeys(lexical, ["cart"])

        def first(query, guided=True):
            response = context(
                self.db,
                query,
                1200,
                mode="research",
                embeddings=FakeEmbeddings(),
                _source_cost=_evidence_cost if guided else None,
            )
            return response["evidence"][0]["symbol"]

        with (
            patch("grephopper.search._lexical", lists),
            patch("grephopper.search._vector_scores", return_value=vectors),
        ):
            self.assertEqual(first("Как работает cartLimit?"), "restorePurchases")
            self.assertEqual(first("Как работает cartLimit?", False), "addToCart")
            self.assertEqual(first("Как работает корзина?"), "addToCart")
            self.add("plain", "/client", "limits.py", "limit", "def limit(): pass")
            self.assertEqual(first("Как работает limit?"), "addToCart")
            self.add("other", "/server", "limits.py", "limit", "def limit(): pass")
            self.assertEqual(first("Как работает limit?"), "restorePurchases")
            self.assertEqual(first("Как работает addToCart?"), "addToCart")
            self.assertEqual(first("Где корзина в client.py?"), "addToCart")
            self.assertEqual(first("addToCart"), "addToCart")

    def test_russian_english_and_identifier_retrieval(self):
        for phrase in (
            "Где восстанавливаются покупки?",
            "Как восстановить покупку?",
            "restore completed purchases",
            "restorePurchases",
        ):
            with self.subTest(phrase=phrase):
                self.assertEqual(search(self.db, phrase)[0]["id"], "restore")

    def test_research_prefers_implementation_when_a_query_has_no_identifier(self):
        body = "def check_threshold():\n    return threshold"
        self.add("guide", "/client", "docs/rule.md", "check_threshold", body)
        self.db.execute("UPDATE symbols SET kind='section' WHERE id='guide'")
        self.add("check", "/client", "syntax.py", "check_threshold", body)
        bundle = context(self.db, "Как определяется threshold?", 1200, "research")
        self.assertEqual(bundle["evidence"][0]["path"], "syntax.py")
        self.assertTrue(
            any(row["path"] == "docs/rule.md" for row in bundle["evidence"])
        )

    def test_russian_binary_widths_find_types_in_implementation(self):
        for bits in (16, 24):
            name = f"read_u{bits}"
            self.add(name, "/client", f"type{bits}.rs", name, f"fn {name}() {{}}")
        query = "Как прочитать трёхбайтовое беззнаковое число?"
        hits = search(self.db, query, repos=["/client"])
        self.assertEqual(hits[0]["name"], "read_u24")
        self.assertIn("u24", hits[0]["matched_terms"])

    def test_context_keeps_exact_definition_ahead_of_promoted_tests(self):
        self.add(
            "ct",
            "/client",
            "tests/test_cart.py",
            "test_addToCart",
            "def test_addToCart():\n    assert addToCart(1)",
        )
        for mode in ("implementation", "impact", "review", "refactor"):
            with self.subTest(mode=mode):
                result = context(self.db, "addToCart()", 160, mode)
                self.assertEqual(result["evidence"][0]["symbol"], "addToCart")
                self.assertEqual(result["limitations"], [])
                self.assertLessEqual(result["estimated_tokens"], 160)
        self.assertFalse(_is_test({"path": "latest.py", "kind": "function"}))
        self.assertTrue(_is_test({"path": "BasketTests.swift", "kind": "method"}))

    def test_research_prefers_a_qualified_declaration_in_a_question(self):
        body = (
            "class Dispatcher:\n"
            "    description = 'Send the request'\n"
            "\n"
            "    def run_task(self):\n"
            "        return 'queued'"
        )
        self.add("dispatcher", "/client", "dispatch.py", "Dispatcher", body)
        self.db.execute("UPDATE symbols SET kind='class' WHERE id='dispatcher'")
        self.db.execute(
            "INSERT INTO symbols VALUES (?,?,?,?,?,?,?,?)",
            ("run", "/client", "dispatch.py", "run_task", "method", 4, 5, ""),
        )
        self.add(
            "example",
            "/client",
            "examples/dispatch.py",
            "run_task",
            "def run_task():\n    return 'example'",
            "How Dispatcher.run_task sends and queues requests or dispatches tasks.",
        )
        self.add(
            "other_run",
            "/server",
            "dispatch.py",
            "run_task",
            "def run_task():\n    return 'remote'",
        )
        for query in (
            "Что возвращает Dispatcher.run_task при отправке запроса?",
            "What does Dispatcher.run_task return when it queues a request?",
        ):
            with self.subTest(query=query):
                result = context(self.db, query, budget=1200, mode="research")
                excerpt = result["evidence"][0]
                self.assertEqual(excerpt["repo"], "/client")
                self.assertEqual(excerpt["path"], "dispatch.py")
                self.assertEqual(excerpt["qualified_name"], "Dispatcher.run_task")
                self.assertIn("return 'queued'", excerpt["text"])
                self.assertLessEqual(result["estimated_tokens"], 1200)

    def test_research_retains_another_repos_example_for_the_same_symbol(self):
        for repo, path in (
            ("/client", "registry.py"),
            ("/server", "examples/registry.py"),
        ):
            body = "class Registry:\n    def run_task(self):\n        return True"
            self.add(repo, repo, path, "Registry", body)
            self.db.execute("UPDATE symbols SET kind='class' WHERE id=?", (repo,))
            self.db.execute(
                "INSERT INTO symbols VALUES (?,?,?,?,?,?,?,?)",
                (repo + "-run", repo, path, "run_task", "method", 2, 3, ""),
            )
        result = context(
            self.db, "Как работает Registry.run_task?", budget=1600, mode="research"
        )
        self.assertEqual(result["evidence"][0]["repo"], "/client")
        self.assertIn(
            ("/server", "examples/registry.py"),
            [(row["repo"], row["path"]) for row in result["evidence"]],
        )

    def test_research_window_prefers_distinct_literals_over_repeated_names(self):
        body = (
            "def resolve_path():\n"
            "    if STRICT_MODE:\n"
            "        return 'validated'\n"
            + "    trace(resolve_path)\n" * 36
            + "    return 'fallback'"
        )
        self.add("resolve", "/client", "paths.py", "resolve_path", body)
        result = context(
            self.db,
            "Что возвращает resolve_path при STRICT_MODE?",
            budget=1600,
            mode="research",
        )
        excerpt = result["evidence"][0]
        self.assertEqual(excerpt["start"], 1)
        self.assertIn("if STRICT_MODE:\n        return 'validated'", excerpt["text"])

    def test_research_keeps_implementation_after_long_docstring(self):
        body = (
            "def process(strict=False):\n"
            '    """Run a request.\n'
            + "    process strict requests\n"
            * 25
            + '    Preserve the original value.\n    """\n'
            "    if strict:\n        raise ValueError()\n    return None"
        )
        self.add("process", "/client", "worker.py", "process", body)
        query = "What happens in worker.process(strict=True)?"
        for mode in ("research", "explain"):
            with self.subTest(mode=mode):
                result = context(self.db, query, budget=900, mode=mode)
                excerpt = result["evidence"][0]
                self.assertLessEqual(result["estimated_tokens"], 900)
                self.assertEqual(
                    excerpt["text"],
                    "\n".join(body.splitlines()[excerpt["start"] - 1 : excerpt["end"]]),
                )
                if mode == "research":
                    self.assertIn("Preserve the original value.", excerpt["text"])
                    self.assertIn("raise ValueError()", excerpt["text"])
                    self.assertEqual(excerpt["end"], len(body.splitlines()))
                else:
                    self.assertNotIn("raise ValueError()", excerpt["text"])

    def test_guided_research_reads_code_after_docstring_for_plain_function_name(self):
        from grephopper.research import _evidence_cost

        body = (
            "def process(value):\n"
            '    """Process a request.\n'
            + "    process handles values\n"
            * 30
            + '    """\n'
            "    if value < 0:\n"
            "        raise ValueError(value)\n"
            "    return value * 2"
        )
        self.add("process", "/client", "worker.py", "process", body)

        result = context(
            self.db,
            "Как process обрабатывает значения?",
            budget=1000,
            mode="research",
            _source_cost=_evidence_cost,
        )

        excerpt = result["evidence"][0]
        self.assertIn("raise ValueError(value)\n    return value * 2", excerpt["text"])
        self.assertEqual(excerpt["end"], len(body.splitlines()))
        self.assertEqual(
            excerpt["text"], "\n".join(body.splitlines()[excerpt["start"] - 1 :])
        )
        self.assertLessEqual(sum(map(_evidence_cost, result["evidence"])), 1000)

    def test_guided_research_keeps_a_complete_body_that_fits_the_source_budget(self):
        from grephopper.research import _evidence_cost

        body = (
            "def process(value):\n"
            '    """Process a request.\n'
            + "    Document every processing step.\n"
            * 25
            + '    """\n'
            "    if value < 0:\n"
            "        raise ValueError(value)\n"
            + "    value += 1\n" * 38
            + "    return value * 2"
        )
        self.add("process", "/client", "worker.py", "process", body)

        result = context(
            self.db,
            "Как process обрабатывает отрицательное значение и что возвращает?",
            budget=2000,
            mode="research",
            _source_cost=_evidence_cost,
        )

        excerpt = result["evidence"][0]
        self.assertIn("raise ValueError(value)", excerpt["text"])
        self.assertIn("return value * 2", excerpt["text"])
        self.assertEqual(
            excerpt["text"], "\n".join(body.splitlines()[excerpt["start"] - 1 :])
        )
        self.assertLessEqual(result["estimated_tokens"], 2000)
        self.assertLessEqual(sum(map(_evidence_cost, result["evidence"])), 2000)

    def test_complete_function_can_need_callers_or_unlinked_constants(self):
        from grephopper.research import _evidence_cost

        self.add(
            "limit",
            "/client",
            "limits.py",
            "apply_limit",
            "MAX_LIMIT = 7\nMIN_LIMIT = 2\nCHUNK = 4\n\n"
            "def apply_limit(n):\n    value = min(n, MAX_LIMIT)\n    return value",
        )
        self.db.execute("UPDATE symbols SET start=5 WHERE id='limit'")
        self.db.execute(
            "INSERT INTO symbols VALUES ('value','/client','limits.py','limits.py L1','chunk',1,3,'')"
        )
        self.add(
            "caller",
            "/client",
            "app.py",
            "use_limit",
            "def use_limit(): return apply_limit(12)",
        )
        self.db.execute("INSERT INTO edges VALUES ('caller','limit','calls',0.83)")

        def texts(query):
            output = context(
                self.db,
                query,
                budget=4000,
                mode="research",
                repos=["/client"],
                _source_cost=_evidence_cost,
            )
            return "\n".join(row["text"] for row in output["evidence"])

        self.assertIn(
            "apply_limit(12)", texts("Какое значение передаётся в apply_limit?")
        )
        self.assertIn(
            "MAX_LIMIT = 7", texts("Какое максимальное значение вернёт apply_limit?")
        )

    def test_wrapper_recovers_only_a_unique_missing_implementation(self):
        from grephopper.search import _include_delegate_check

        search(self.db, "restorePurchases")
        root = dict(
            self.db.execute("SELECT * FROM symbols WHERE id='restore'").fetchone()
        )
        root["reasons"] = ["mentioned identifier"]
        rows = [root]
        # A cross-repository edge must not bring in another workspace.
        _include_delegate_check(self.db, rows)
        self.assertEqual(rows, [root])
        self.db.execute("INSERT INTO edges VALUES ('restore','cart','calls',0.83)")
        _include_delegate_check(self.db, rows)
        self.assertEqual([r["id"] for r in rows], ["restore", "cart"])
        self.assertEqual(rows[1]["reasons"], ["graph: calls"])
        self.db.execute("INSERT INTO edges VALUES ('cart','restore','calls',0.83)")
        _include_delegate_check(self.db, rows)
        self.assertEqual([r["id"] for r in rows], ["restore", "cart"])

    def test_guided_research_follows_delegate_to_local_leaf(self):
        from grephopper.research import _evidence_cost

        self.add(
            "entry",
            "/client",
            "entry.py",
            "read_value",
            "def read_value(data): return parse_value(data)",
        )
        self.add(
            "delegate",
            "/client",
            "parser.py",
            "parse_value",
            "def parse_value(data): return check(data) or fallback(data)\n\n"
            "def check(data): return data > 0\n\ndef fallback(data): return data < 0",
        )
        self.db.execute("UPDATE symbols SET end=1 WHERE id='delegate'")
        self.add(
            "other",
            "/client",
            "other.py",
            "other",
            "def other(): return read_value(1)",
        )
        self.db.execute(
            "INSERT INTO symbols VALUES ('leaf','/client','parser.py','check','function',3,3,'')"
        )
        self.db.executemany(
            "INSERT INTO edges VALUES (?,?,'calls',0.83)",
            [("entry", "delegate"), ("delegate", "leaf")],
        )

        def symbols():
            result = context(
                self.db,
                "Как работает read_value?",
                budget=2000,
                mode="research",
                _source_cost=_evidence_cost,
            )
            return [row["symbol"] for row in result["evidence"][:3]]

        self.assertEqual(symbols(), ["read_value", "parse_value", "check"])
        self.db.execute(
            "INSERT INTO symbols VALUES ('second','/client','parser.py','fallback','function',5,5,'')"
        )
        self.db.execute("INSERT INTO edges VALUES ('delegate','second','calls',0.83)")
        self.assertEqual(symbols(), ["read_value", "parse_value", "other"])

    @patch.dict(os.environ, GREPHOPPER_PAIR_RANK="0")
    def test_joint_pack_reserves_call_and_guard_without_changing_ranks(self):
        from grephopper.research import _evidence_cost

        body = (
            "def invoice(x):\n"
            + "    prepare(x)  # расчёт\n" * 44
            + "    return choose_rate(x)"
        )
        target = "def choose_rate(x):\n    if x is None:\n        return False\n    return True"
        self.add("price", "/client", "shop.py", "invoice", body)
        self.add("rate", "/client", "rate.py", "choose_rate", target)
        self.db.execute("INSERT INTO edges VALUES ('price','rate','calls',0.93)")
        query = "Как работает invoice?"

        def run():
            return context(
                self.db, query, budget=350, mode="research", _source_cost=_evidence_cost
            )

        with patch.dict(os.environ, GREPHOPPER_JOINT_PACK="0"):
            ranks = search(self.db, query)
            before = run()["evidence"]
        with patch.dict(os.environ, GREPHOPPER_JOINT_PACK="1"):
            self.assertEqual(ranks, search(self.db, query))
            result = run()
        self.assertNotIn("choose_rate(", before[0]["text"])
        pair = result["evidence"]
        self.assertEqual([e["symbol_id"] for e in pair[:2]], ["price", "rate"])
        self.assertIn("return choose_rate(x)", pair[0]["text"])
        self.assertIn("if x is None:\n        return False", pair[1]["text"])
        for entry, source in zip(pair[:2], (body, target), strict=True):
            self.assertEqual(
                entry["text"],
                "\n".join(source.splitlines()[entry["start"] - 1 : entry["end"]]),
            )
        self.assertLessEqual(result["estimated_tokens"], 350)
        self.assertLessEqual(sum(map(_evidence_cost, pair)), 350)

    @patch.dict(os.environ, GREPHOPPER_PAIR_RANK="0")
    def test_joint_pack_preserves_early_return_in_named_caller(self):
        from grephopper.research import _evidence_cost

        body = (
            "def invoice(x):\n    if x < 0:\n        return None\n"
            + "".join(f"    x = x + {i}  # cumulative charges\n" for i in range(25))
            + "    return choose_rate(x)"
        )
        target = (
            "def choose_rate(x):\n"
            + "    x = x + 1  # accumulate rate\n" * 47
            + "    return x"
        )
        self.add("price", "/client", "shop.py", "invoice", body)
        self.add("rate", "/client", "rate.py", "choose_rate", target)
        self.db.execute("INSERT INTO edges VALUES ('price','rate','calls',0.93)")
        for flag in ("0", "1"):
            with (
                self.subTest(flag=flag),
                patch.dict(os.environ, GREPHOPPER_JOINT_PACK=flag),
            ):
                result = context(
                    self.db,
                    "Что возвращает invoice() для отрицательного x?",
                    budget=2000,
                    mode="research",
                    _source_cost=_evidence_cost,
                )
                self.assertEqual(result["evidence"][0]["text"], body)
                self.assertLessEqual(result["estimated_tokens"], 2000)
                self.assertLessEqual(sum(map(_evidence_cost, result["evidence"])), 2000)

    def test_pair_rank_uses_the_question_on_fixed_hits(self):
        from grephopper.research import _evidence_cost, _guided_evidence

        caller = "def submit(x):\n    a = left(x)\n    return right(a)"
        left = "def left(x):\n    if x == 41:\n        return 'first'\n    return x"
        right = "def right(x):\n    if x == 42:\n        return 'second'\n    return x"
        for key, body in (("submit", caller), ("left", left), ("right", right)):
            self.add(key, "/client", key + ".py", key, body)
        self.db.executemany(
            "INSERT INTO edges VALUES (?,?,'calls',0.93)",
            [("submit", "left"), ("submit", "right"), ("right", "submit")],
        )
        context(self.db, "submit")
        rows = [
            dict(
                row,
                matched_terms=["submit"],
                score=3 - i,
                reasons=["mentioned identifier"] if not i else [],
            )
            for i, row in enumerate(
                self.db.execute(
                    "SELECT * FROM symbols WHERE id IN ('submit','left','right') ORDER BY rowid"
                )
            )
        ]
        with (
            patch("grephopper.search._rank", return_value=rows),
            patch.dict(os.environ, GREPHOPPER_JOINT_PACK="0", GREPHOPPER_PAIR_RANK="1"),
        ):
            for value, expected in ((41, "left"), (42, "right"), (420, "left")):
                q = f"Что вернёт submit при {value}?"
                evidence, ranked = _guided_evidence(self.db, q, 385)
                self.assertEqual([x["id"] for x in ranked], ["submit", "left", "right"])
                self.assertEqual(
                    [x["symbol_id"] for x in evidence], ["submit", expected]
                )
                self.assertIn(expected + "(", evidence[0]["text"])
                self.assertLessEqual(sum(map(_evidence_cost, evidence)), 385)
                self.assertEqual(
                    evidence[1]["text"], left if expected == "left" else right
                )
            # The best-scoring partner was already supplied. A later round
            # must keep its ID and use the next admissible pair.
            previous = [dict(evidence[1], id="E1")]
            follow, _ = _guided_evidence(
                self.db, "Что вернёт submit при 41?", 560, previous
            )
            self.assertEqual(
                [x["symbol_id"] for x in follow], ["left", "submit", "right"]
            )
            self.assertEqual(follow[0], dict(evidence[1], id="E1"))
            self.assertEqual([x["id"] for x in follow], ["E1", "E2", "E3"])
            self.assertLessEqual(sum(map(_evidence_cost, follow)), 560)

    def test_pair_rank_preserves_explicit_class_ahead_of_related_functions(self):
        from grephopper.research import _guided_evidence

        self.add("tax", "/client", "tax.py", "TaxRate", "class TaxRate:\n    value = 5")
        self.db.execute("UPDATE symbols SET kind='class' WHERE id='tax'")
        self.add(
            "apply",
            "/client",
            "apply.py",
            "apply",
            "def apply(x: TaxRate):\n    return compute(x)",
        )
        self.add(
            "compute",
            "/client",
            "compute.py",
            "compute",
            "def compute(x: TaxRate):\n    return x.value",
        )
        self.db.execute("INSERT INTO edges VALUES ('apply','compute','calls',0.93)")
        for path, query in (
            ("tax.py", "TaxRate"),
            ("tax.py", "Как работает TaxRate?"),
            ("tax.pyi", "TaxRate"),
            ("tax.pyi", "Как работает TaxRate?"),
        ):
            self.db.execute(
                "UPDATE files SET path=? WHERE digest='revision-tax'", (path,)
            )
            self.db.execute("UPDATE symbols SET path=? WHERE id='tax'", (path,))
            for budget in (350, 2000):
                with (
                    self.subTest(query=query, budget=budget, path=path),
                    patch.dict(os.environ, GREPHOPPER_PAIR_RANK="1"),
                ):
                    evidence, ranked = _guided_evidence(self.db, query, budget)
                    self.assertEqual(ranked[0]["id"], "tax")
                    self.assertEqual(evidence[0]["symbol_id"], "tax")
                    self.assertIn("value = 5", evidence[0]["text"])

    def test_joint_pack_rejects_foreign_or_ambiguous_destinations(self):
        from grephopper.research import _evidence_cost
        from grephopper.search import _joint_sources

        def check(ids):
            context(self.db, "restorePurchases")
            rows = [
                dict(
                    self.db.execute(
                        "SELECT * FROM symbols WHERE id=?", (key,)
                    ).fetchone(),
                    reasons=[],
                )
                for key in ids
            ]
            for question in (None, "Как работает restorePurchases?"):
                self.assertEqual(
                    _joint_sources(
                        self.db,
                        rows,
                        {},
                        _evidence_cost,
                        400,
                        lambda _: self.fail("unsafe destination"),
                        question=question,
                    ),
                    [],
                )

        check(("restore", "audit"))
        for key in ("first", "second"):
            self.add(
                key,
                "/client",
                key + ".py",
                "reconcileEntitlements",
                "def reconcileEntitlements(): return True",
            )
            self.db.execute(
                "INSERT INTO edges VALUES ('restore',?,'calls',0.91)", (key,)
            )
        check(("restore", "first", "second"))

    def test_guided_research_fits_compact_helper_beyond_line_cap(self):
        from grephopper.research import _evidence_cost

        self.add(
            "entry",
            "/client",
            "entry.go",
            "ReadValue",
            "func ReadValue() int { return decode() }",
        )
        body = (
            "func decode() int {\n    n := 0\n" + "    n++\n" * 40 + "    return n\n}"
        )
        self.add("helper", "/client", "decode.go", "decode", body)
        self.db.execute("INSERT INTO edges VALUES ('entry','helper','CALLS',0.95)")
        result = context(
            self.db,
            "What does ReadValue() return?",
            budget=2000,
            mode="research",
            _source_cost=_evidence_cost,
        )
        excerpts = {row["symbol"]: row["text"] for row in result["evidence"]}
        self.assertIn("ReadValue", excerpts)
        self.assertEqual(excerpts["decode"], body)
        self.assertLessEqual(result["estimated_tokens"], 2000)
        self.assertLessEqual(sum(map(_evidence_cost, result["evidence"])), 2000)

    def test_guided_complete_bodies_preserve_later_named_sources(self):
        from grephopper.research import _evidence_cost

        for name, reference, kind, call in (
            (
                "CacheManager",
                "`CacheManager`",
                "class",
                "    value = CacheManager.process(value)\n",
            ),
            ("send", "send", "function", "    value = send(value)  # forward call\n"),
        ):
            with self.subTest(name=name):
                repo = f"/{name}"
                body = (
                    "def process(value):\n"
                    '    """Process a request."""\n'
                    + call * 40
                    + "    return value * 2"
                )
                self.add(f"process-{name}", repo, "process.py", "process", body)
                definition = (
                    "class CacheManager:\n    pass"
                    if kind == "class"
                    else "def send(value):\n    return value"
                )
                self.add(name, repo, "target.py", name, definition)
                self.db.execute("UPDATE symbols SET kind=? WHERE id=?", (kind, name))
                result = context(
                    self.db,
                    f"Как process() использует {reference}?",
                    budget=1800,
                    mode="research",
                    repos=[repo],
                    _source_cost=_evidence_cost,
                )
                rows = result["evidence"]
                self.assertEqual({row["symbol"] for row in rows}, {"process", name})
                self.assertLessEqual(sum(map(_evidence_cost, rows)), 1800)
                self.assertLessEqual(result["estimated_tokens"], 1800)

    def test_guided_research_preserves_documentation_for_python_stubs(self):
        from grephopper.research import _evidence_cost

        for stub, ending in (("handle_pass", "pass"), ("handle_ellipsis", "...")):
            with self.subTest(ending=ending):
                body = (
                    f"def {stub}(value):\n"
                    f'    """{stub} defines the return contract.\n'
                    + "    More context.\n" * 50
                    + f'    """\n    {ending}'
                )
                self.add(stub, "/client", f"{stub}.py", stub, body)
                result = context(
                    self.db,
                    f"What is the documented behavior of {stub}?",
                    budget=900,
                    mode="research",
                    _source_cost=_evidence_cost,
                )
                self.assertIn(
                    "defines the return contract", result["evidence"][0]["text"]
                )

    def test_partial_lexical_support_is_visible_without_dropping_candidates(self):
        for query, missing in (
            ("Как восстановить пароль?", "пароль"),
            ("Как вернуть деньги за покупку?", "вернуть"),
            ("restore passwords", "passwords"),
        ):
            with self.subTest(query=query):
                hits = search(self.db, query)
                self.assertEqual(hits[0]["id"], "restore")
                warnings = retrieval_limitations(query, hits)
                self.assertIn(missing, warnings[0])
                result = context(self.db, query, 300)
                self.assertEqual(result["limitations"], warnings)
                self.assertTrue(result["evidence"])
                self.assertLessEqual(result["estimated_tokens"], 300)
        self.assertEqual(
            context(self.db, "Как восстановить покупку?")["limitations"], []
        )

    def test_distinguish_no_match_vector_candidates_and_budget_exhaustion(self):
        query = "lunar calendar"
        empty = context(self.db, query)
        self.assertIn("No candidate", empty["limitations"][0])
        semantic = context(self.db, query, embeddings=FakeEmbeddings())
        self.assertTrue(semantic["evidence"])
        self.assertIn("No lexical match", semantic["limitations"][0])
        small = context(self.db, "addToCart", 100)
        self.assertFalse(small["evidence"])
        self.assertIn("budget", small["limitations"][0])

    def test_graph_expands_across_repos_and_scope_contains_results(self):
        expanded = search(self.db, "restorePurchases")
        self.assertIn(
            "graph: CALLS",
            next(hit for hit in expanded if hit["id"] == "audit")["reasons"],
        )
        scoped = search(self.db, "restorePurchases", repos={"/client"})
        self.assertTrue(scoped)
        self.assertEqual({hit["repo"] for hit in scoped}, {"/client"})
        self.assertEqual(search(self.db, "restorePurchases", repos=[]), [])

    def test_excerpts_have_exact_line_locations_and_fit_budget(self):
        for budget in (100, 256, 500, 3000):
            with self.subTest(budget=budget):
                output = context(self.db, "Как восстановить покупку?", budget)
                self.assertLessEqual(output["estimated_tokens"], budget)
                if budget >= 256:
                    self.assertTrue(output["evidence"])
                for evidence in output["evidence"]:
                    source = self.db.execute(
                        "SELECT digest,body FROM files WHERE repo=? AND path=?",
                        (evidence["repo"], evidence["path"]),
                    ).fetchone()
                    self.assertEqual(source["digest"], evidence["digest"])
                    lines = source["body"].splitlines()
                    self.assertEqual(
                        evidence["text"],
                        "\n".join(lines[evidence["start"] - 1 : evidence["end"]]),
                    )

    def test_guided_source_includes_attached_contract_and_owner(self):
        from grephopper.research import _evidence_cost

        body = (
            "// Unrelated earlier declaration\n\n"
            "impl Reader for Network {\n"
            "    /// Fails on an empty stream.\n"
            "    /// Preserves bytes such as é.\n"
            "    fn read_frame() { consume(); }\n}"
        )
        self.add("frame", "/client", "wire.rs", "read_frame", body)
        self.db.execute("UPDATE symbols SET start=6, end=6 WHERE id='frame'")

        def retrieve(**kwargs):
            return context(self.db, "read_frame", 1000, "research", **kwargs)

        result = retrieve(_source_cost=_evidence_cost)
        item = result["evidence"][0]
        self.assertEqual((item["start"], item["end"]), (3, 6))
        self.assertEqual(item["text"], "\n".join(body.splitlines()[2:6]))
        self.assertEqual(item["digest"], "revision-frame")
        self.assertEqual(item["symbol_id"], "frame")
        self.assertLessEqual(sum(map(_evidence_cost, result["evidence"])), 1000)
        self.assertLessEqual(result["estimated_tokens"], 1000)
        self.assertEqual(retrieve()["evidence"][0]["start"], 6)

        seen = retrieve(
            _source_cost=_evidence_cost,
            _already_seen=lambda row: row["path"] == "wire.rs" and row["start"] < 6,
        )
        self.assertEqual(seen["evidence"][0]["start"], 6)

    def test_guided_source_keeps_code_when_comments_exceed_budget(self):
        from grephopper.research import _evidence_cost

        code = "func readFrame() { consume() }"
        body = "// " + "stream " * 300 + "\n" + code
        self.add("frame", "/client", "wire.go", "readFrame", body)
        self.db.execute("UPDATE symbols SET start=2 WHERE id='frame'")
        result = context(
            self.db, "readFrame", 900, "research", _source_cost=_evidence_cost
        )
        self.assertEqual(result["evidence"][0]["text"], code)
        self.assertLessEqual(sum(map(_evidence_cost, result["evidence"])), 900)

    def test_unnamed_source_only_spends_space_on_relevant_long_comments(self):
        from grephopper.research import _evidence_cost

        body = "// Retries failed packets\n// over the network\n// twice\nfunc transfer() {}"
        self.add("send", "/wire", "send.go", "transfer", body)
        self.db.execute("UPDATE symbols SET start=4 WHERE id='send'")
        for query, first in (("transfer packets network", 1), ("transfer bytes", 4)):
            with self.subTest(query=query):
                result = context(
                    self.db,
                    query,
                    1000,
                    "research",
                    repos=["/wire"],
                    _source_cost=_evidence_cost,
                )
                self.assertEqual(result["evidence"][0]["start"], first)

    def test_guided_comments_never_displace_another_named_definition(self):
        from grephopper.research import _evidence_cost

        self.add(
            "read",
            "/wire",
            "read.go",
            "readFrame",
            "// " + "unrelated " * 48 + "\nfunc readFrame() {}",
        )
        self.db.execute("UPDATE symbols SET start=2 WHERE id='read'")
        self.add("write", "/wire", "write.go", "writeFrame", "func writeFrame() {}")

        def both_sources(budget):
            result = context(
                self.db,
                "readFrame() writeFrame()",
                budget,
                "research",
                repos=["/wire"],
                _source_cost=_evidence_cost,
            )
            rows = result["evidence"]
            self.assertEqual({e["path"] for e in rows}, {"read.go", "write.go"})
            self.assertLessEqual(sum(map(_evidence_cost, rows)), budget)
            self.assertLessEqual(result["estimated_tokens"], budget)
            return next(e for e in rows if e["path"] == "read.go")

        for budget in (650, 700, 750):
            with self.subTest(budget=budget):
                self.assertEqual(both_sources(budget)["start"], 2)
        self.assertEqual(both_sources(1200)["start"], 1)

        # A longer second definition is ineligible for the small-source reservation.
        body = "func writeFrame() {\n" + "    consume()\n" * 15 + "}"
        self.db.execute(
            "UPDATE files SET body=?, digest='long' WHERE path='write.go'", (body,)
        )
        self.db.execute("UPDATE symbols SET end=17 WHERE id='write'")
        self.assertEqual(both_sources(900)["start"], 2)

    def test_research_reserves_budget_for_later_complete_excerpts(self):
        body = "def rebuild_index():\n" + "\n".join(
            "    rebuild_step('" + "source records " * 9 + "')" for _ in range(40)
        )
        self.add("rebuild", "/client", "builder.py", "rebuild_index", body)
        self.add(
            "guard",
            "/client",
            "guard.py",
            "check_source",
            "def check_source():\n    return source_exists()\n    # verify the source",
        )
        self.add(
            "emit",
            "/client",
            "writer.py",
            "emit_records",
            "def emit_records():\n    return copy_records()\n    # return all records",
        )
        query = "How does rebuild_index use check_source and emit_records?"
        output = context(self.db, query, 1200, "research", repos=["/client"])
        evidence = output["evidence"]
        self.assertEqual(evidence[0]["symbol"], "rebuild_index")
        self.assertEqual(
            {
                (item["symbol"], item["start"], item["end"])
                for item in evidence
                if item["symbol"] != "rebuild_index"
            },
            {("check_source", 1, 3), ("emit_records", 1, 3)},
        )
        self.assertLessEqual(output["estimated_tokens"], 1200)
        for item in evidence:
            row = self.db.execute(
                "SELECT body, digest FROM files WHERE repo=? AND path=?",
                (item["repo"], item["path"]),
            ).fetchone()
            self.assertEqual(item["digest"], row["digest"])
            self.assertEqual(
                item["text"],
                "\n".join(row["body"].splitlines()[item["start"] - 1 : item["end"]]),
            )

    def test_research_uses_reserved_definition_without_padding_or_window_cap(self):
        self.add(
            "run",
            "/client",
            "worker.py",
            "run_work",
            "def run_work():\n    return check_source() and emit_records()",
        )
        helper = "def check_source():\n" + "    value = 1\n" * 14 + "    return value"
        self.add("check", "/client", "check.py", "check_source", helper)
        writer = "def emit_records():\n    data = collect()\n    return data"
        self.add(
            "write", "/client", "write.py", "emit_records", "#" * 4000 + "\n\n" + writer
        )
        self.db.execute("UPDATE symbols SET start=3 WHERE id='write'")
        query = "How does run_work use check_source and emit_records?"
        result = context(self.db, query, 900, "research", repos=["/client"])
        evidence = {item["symbol"]: item for item in result["evidence"]}
        self.assertEqual(evidence["check_source"]["text"], helper)
        self.assertEqual(evidence["emit_records"]["text"], writer)
        self.assertLessEqual(result["estimated_tokens"], 900)

    def test_source_and_symbol_revisions_invalidate_postings(self):
        self.assertEqual(search(self.db, "restorePurchases")[0]["id"], "restore")
        self.db.execute(
            "UPDATE files SET body='def newName(): return kintsugi', digest='second' "
            "WHERE path='checkout.py'"
        )
        self.db.execute(
            "UPDATE symbols SET name='newName',summary='porcelain' WHERE id='restore'"
        )
        self.assertEqual(search(self.db, "kintsugi")[0]["id"], "restore")
        self.assertEqual(search(self.db, "porcelain")[0]["id"], "restore")
        self.db.execute("UPDATE symbols SET summary='gold seam' WHERE id='restore'")
        self.assertEqual(search(self.db, "porcelain"), [])
        self.db.execute("DELETE FROM symbols WHERE id='restore'")
        self.assertEqual(search(self.db, "kintsugi"), [])

    def test_verified_note_only_while_every_source_matches_snapshot(self):
        self.db.execute(
            "INSERT INTO notes VALUES ('n', 'Escrow unlock', 'Two-stage recovery', 'draft')"
        )
        self.db.executemany(
            "INSERT INTO note_sources VALUES ('n',?,?,?)",
            [
                ("/client", "checkout.py", "revision-restore"),
                ("/server", "handlers.py", "revision-audit"),
            ],
        )
        self.assertEqual(search(self.db, "escrow unlock"), [])
        self.db.execute("UPDATE notes SET status='verified' WHERE id='n'")
        result = context(self.db, "escrow unlock")
        self.assertEqual(result["notes"][0]["id"], "n")
        self.assertEqual(
            result["notes"][0]["lookup"],
            {"tool": "memory_detail", "arguments": {"id": "n"}},
        )
        self.assertEqual(len(result["notes"][0]["sources"]), 2)
        self.db.execute("UPDATE files SET digest='other' WHERE path='handlers.py'")
        self.assertEqual(search(self.db, "escrow unlock"), [])

    def test_description_is_searchable_only_for_matching_source(self):
        self.assertEqual(search(self.db, "cashback"), [])
        self.db.execute(
            "CREATE TABLE annotations(symbol_id TEXT PRIMARY KEY, digest TEXT, description TEXT)"
        )
        self.db.execute(
            "INSERT INTO annotations VALUES ('restore','revision-restore','cashback')"
        )
        self.assertEqual(search(self.db, "cashback")[0]["id"], "restore")
        self.db.execute("UPDATE annotations SET description='grace period'")
        self.assertEqual(search(self.db, "cashback"), [])
        self.assertEqual(search(self.db, "grace period")[0]["id"], "restore")
        self.db.execute("UPDATE files SET digest='changed' WHERE path='checkout.py'")
        self.assertEqual(search(self.db, "grace period"), [])

    def test_embeddings_rank_without_lexical_match_and_cache_by_revision(self):
        provider = FakeEmbeddings()
        first = search(self.db, "unrelated query", embeddings=provider)
        self.assertTrue(first)
        self.assertIn("embedding: cosine similarity", first[0]["reasons"])
        self.assertEqual(provider.document_queries, 4)
        search(self.db, "another unrelated query", embeddings=provider)
        self.assertEqual(provider.document_queries, 4)
        self.db.execute("UPDATE files SET digest='new' WHERE path='handlers.py'")
        search(self.db, "another unrelated query", embeddings=provider)
        self.assertEqual(provider.document_queries, 5)

    def test_prewarm_reports_remaining_coverage_and_skips_cached_documents(self):
        provider = FakeEmbeddings()
        with patch("grephopper.search.configured_embeddings", return_value=provider):
            first = prewarm(self.db, 2)
            self.assertEqual(
                (first["new"], first["pending"], first["total"]), (2, 2, 4)
            )
            second = prewarm(self.db, 10)
            self.assertEqual(
                (second["new"], second["covered"], second["pending"]), (2, 4, 0)
            )
            self.assertEqual(prewarm(self.db)["new"], 0)
        self.assertEqual(provider.document_queries, 4)

    def test_search_across_morphology_and_technical_translation(self):
        self.add(
            "paths",
            "/client",
            "paths.py",
            "normalizedCacheLocation",
            "def normalizedCacheLocation():\n    return localCachePath()",
        )
        for phrase in (
            "Which method normalizes the cache location?",
            "Как нормализуется путь к кэшу?",
        ):
            with self.subTest(phrase=phrase):
                self.assertEqual(search(self.db, phrase)[0]["id"], "paths")

    def test_large_chunk_search_and_partial_line_citation(self):
        source = "let bytes = '" + "a" * 25000 + "'; let specialIdentifier = 42;"
        self.add("large", "/client", "bundle.js", "bundle.js L1", source)
        self.db.execute("UPDATE symbols SET kind='chunk' WHERE id='large'")
        self.assertEqual(search(self.db, "specialIdentifier")[0]["id"], "large")
        result = context(self.db, "specialIdentifier", 450)
        evidence = result["evidence"][0]
        self.assertIn("specialIdentifier", evidence["text"])
        self.assertEqual(
            evidence["text"],
            source[evidence["column_start"] - 1 : evidence["column_end"]],
        )
        traced = context(self.db, "specialIdentifier", 450, diagnostics=True)
        self.assertTrue(traced["evidence"][0]["truncated"])
        self.assertIn("specialIdentifier", traced["evidence"][0]["text"])

    def test_qualified_method_lookup_and_owner_rename(self):
        for key, owner in [("a", "Widget"), ("b", "Gadget")]:
            self.add(
                key,
                "/client",
                key + ".py",
                owner,
                "class " + owner + ":\n    def render(self): pass",
            )
            self.db.execute("UPDATE symbols SET kind='class' WHERE id=?", (key,))
            self.db.execute(
                "INSERT INTO symbols VALUES (?,?,?,?,?,?,?,?)",
                (key + "method", "/client", key + ".py", "render", "method", 2, 2, ""),
            )
        self.add(
            "module_render", "/client", "src/Gadget.py", "render", "def render(): pass"
        )
        for query in ("Gadget.render()", "Gadget::render"):
            hit, *rest = search(self.db, query)
            self.assertEqual(hit["id"], "bmethod")
            self.assertEqual(hit["qualified_name"], "Gadget.render")
            self.assertIn("exact identifier", hit["reasons"])
            self.assertTrue(all("exact identifier" not in h["reasons"] for h in rest))
        missing = context(self.db, "Unknown.render()")
        self.assertIn("No exact qualified identifier", missing["limitations"][0])
        self.db.execute("UPDATE symbols SET name='Panel' WHERE id='b'")
        self.assertEqual(
            search(self.db, "Panel.render")[0]["qualified_name"], "Panel.render"
        )

    def test_qualified_top_level_function_lookup(self):
        for id, repo, path in (
            ("cli", "/client", "src/click/termui.py"),
            ("unrelated", "/client", "src/notclick/terminal.py"),
            ("remote", "/server", "src/click/termui.py"),
        ):
            self.add(id, repo, path, "confirm", "def confirm():\n    return True")
        self.add(
            "wrapper",
            "/client",
            "src/click/example.py",
            "wrapper",
            "def wrapper():\n    def confirm():\n        return False",
        )
        self.db.execute(
            "INSERT INTO symbols VALUES (?,?,?,?,?,?,?,?)",
            (
                "nested",
                "/client",
                "src/click/example.py",
                "confirm",
                "function",
                2,
                3,
                "",
            ),
        )
        for repo, module in (("/client", "termui"), ("/server", "commands")):
            self.add(
                repo + "-init",
                repo,
                "src/click/__init__.py",
                "__init__",
                f"from .{module} import confirm as confirm",
            )
        for qualifier in ("click", "termui", "click.termui"):
            with self.subTest(qualifier=qualifier):
                query = qualifier + ".confirm"
                hits = search(self.db, query, repos=["/client"])
                exact = [hit for hit in hits if "exact identifier" in hit["reasons"]]
                self.assertEqual([hit["id"] for hit in exact], ["cli"])
                self.assertEqual(hits[0]["qualified_name"], query)
        self.assertEqual(
            search(self.db, "click.confirm", repos=["/server"])[0]["id"], "remote"
        )
        self.assertEqual(search(self.db, "click.confirm", repos=[]), [])
        hits = search(self.db, "other.click.confirm", repos=["/client"])
        self.assertTrue(retrieval_limitations("other.click.confirm", hits))
        result = context(
            self.db,
            "What does click.confirm return?",
            500,
            "research",
            repos=["/client"],
        )
        excerpt = result["evidence"][0]
        self.assertEqual(excerpt["qualified_name"], "click.confirm")
        self.assertEqual(excerpt["path"], "src/click/termui.py")
        self.assertIn("mentioned identifier", excerpt["reasons"])
        self.assertLessEqual(result["estimated_tokens"], 500)

    def test_module_and_lexical_owner_matches_from_different_repos(self):
        self.add("plain", "/client", "pkg.py", "run", "def run(): return 1")
        self.add(
            "container",
            "/server",
            "service.py",
            "pkg",
            "class pkg:\n    def run(self): return 2",
        )
        self.db.execute("UPDATE symbols SET kind='class' WHERE id='container'")
        self.db.execute(
            "INSERT INTO symbols VALUES (?,?,?,?,?,?,?,?)",
            ("class-run", "/server", "service.py", "run", "method", 2, 2, ""),
        )
        hits = search(self.db, "pkg.run")
        self.assertEqual(
            {hit["id"] for hit in hits if "exact identifier" in hit["reasons"]},
            {"plain", "class-run"},
        )

    def test_package_name_needs_a_direct_reexport(self):
        self.add("internal", "/client", "src/pkg/helper.py", "run", "def run(): pass")
        self.add(
            "package",
            "/client",
            "src/pkg/__init__.py",
            "__init__",
            "from .helper import run as _run",
        )
        hits = search(self.db, "pkg.run")
        self.assertFalse(any("exact identifier" in hit["reasons"] for hit in hits))

    def test_go_qualified_function_uses_the_declared_package(self):
        self.add(
            "param",
            "/checkout-not-chi",
            "context.go",
            "URLParam",
            "/*\npackage decoy\n*/\npackage chi\n\n"
            'func URLParam() string { return "package" }\n'
            'func (ctx Context) URLParam() string { return "receiver" }',
        )
        self.db.execute("UPDATE symbols SET start=6,end=6 WHERE id='param'")
        self.db.execute(
            "INSERT INTO symbols VALUES (?,?,?,?,?,?,?,?)",
            (
                "receiver",
                "/checkout-not-chi",
                "context.go",
                "URLParam",
                "function",
                7,
                7,
                "",
            ),
        )
        hits = search(self.db, "chi.URLParam")
        exact = [hit for hit in hits if "exact identifier" in hit["reasons"]]
        self.assertEqual([hit["id"] for hit in exact], ["param"])
        self.assertEqual(hits[0]["qualified_name"], "chi.URLParam")
        for query in ("decoy.URLParam", "context.URLParam"):
            self.assertTrue(retrieval_limitations(query, search(self.db, query)))

    def test_pending_files_do_not_evict_unrelated_vectors(self):
        provider = FakeEmbeddings()
        search(self.db, "renewal", embeddings=provider)
        self.db.execute("DELETE FROM symbols WHERE id='test'")
        self.db.execute("UPDATE symbols SET summary='new summary' WHERE id='cart'")
        self.assertEqual(
            {r[0] for r in self.db.execute("SELECT path FROM retrieval_pending")},
            {"cart.py", "tests/test_handler.py"},
        )
        search(self.db, "renewal", embeddings=provider)
        self.assertEqual(provider.document_queries, 5)
        self.assertEqual(
            self.db.execute("SELECT count(*) FROM retrieval_vectors").fetchone()[0], 3
        )
        self.assertEqual(
            self.db.execute("SELECT count(*) FROM retrieval_pending").fetchone()[0], 0
        )

    def test_moved_symbol_replaces_old_postings_before_reinsertion(self):
        search(self.db, "restorePurchases")
        self.db.execute(
            "INSERT INTO files SELECT repo,'a.py',digest,body FROM files WHERE path='checkout.py'"
        )
        self.db.execute(
            "INSERT OR REPLACE INTO symbols SELECT id,repo,'a.py',name,kind,start,end,summary FROM symbols WHERE id='restore'"
        )
        self.assertEqual(search(self.db, "restorePurchases")[0]["path"], "a.py")

    def test_upgrade_rebuilds_legacy_cache_once(self):
        provider = FakeEmbeddings()
        search(self.db, "restore", embeddings=provider)
        self.db.execute("UPDATE retrieval_meta SET value='3' WHERE key='schema'")
        self.db.execute("DROP TABLE retrieval_pending")
        for _ in range(2):
            search(self.db, "restore", embeddings=provider)
        self.assertEqual(provider.document_queries, 8)

    def test_ollama_requires_explicit_model_and_loopback(self):
        self.assertIsNone(configured_embeddings())
        with self.assertRaises(ValueError):
            OllamaEmbeddingProvider("fixture", "https://external.example")
        with self.assertRaises(ValueError):
            OllamaEmbeddingProvider(
                "fixture", "http://127.0.0.1:11434@external.example"
            )
        with patch.dict(os.environ, {"GREPHOPPER_EMBED_MODEL": "fixture"}):
            self.assertEqual(
                configured_embeddings().identity, "ollama:127.0.0.1:11434:fixture"
            )

    def test_missing_compound_identifier_is_flagged(self):
        for query in ("restorePasswords()", "addToWishlist"):
            result = context(self.db, query, budget=300)
            self.assertTrue(any("exact" in w for w in result["limitations"]))

    def test_warning_uses_emitted_excerpts(self):
        self.add(
            "extra",
            "/client",
            "other.py",
            "foo",
            "def foo():\n    restore()\n    passwords()",
        )
        result = context(self.db, "restore passwords", budget=220)
        self.assertTrue(result["evidence"])
        self.assertTrue(result["limitations"])


if __name__ == "__main__":
    unittest.main()
