import json
import tempfile
import unittest
from functools import partial
from pathlib import Path

from grephopper import api, mcp, search, workspace
from grephopper.scope import active_root


class ActiveScope(unittest.TestCase):
    def setUp(self):
        work = tempfile.TemporaryDirectory()
        self.addCleanup(work.cleanup)
        base = Path(work.name).resolve()
        self.a, self.b = (str(base / r) for r in ("lib", "lib-next"))
        for root in (self.a, self.b):
            folder = Path(root)
            folder.mkdir()
            (folder / "main.py").write_text(
                f"def buy_item(): return {folder.name!r}\ndef peek(): return 42\n"
            )
        self.db = workspace.connect(base / "index.sqlite")
        self.addCleanup(self.db.close)
        workspace.refresh(self.db, [self.a, self.b], "native")
        self.invoke = partial(api.invoke, self.db)

    def test_path_components_and_innermost_root(self):
        roots = ["/lib", "/lib/nested", "/lib-next"]
        self.assertEqual(active_root("/lib-next", roots), "/lib-next")
        self.assertEqual(active_root("/lib/nested/dir/a.py", roots), "/lib/nested")
        for path in ("relative/file", "/library", "/lib/../lib-next", "/lib/\x00"):
            with (
                self.subTest(path=path),
                self.assertRaisesRegex(ValueError, "active_path"),
            ):
                active_root(path, roots)

    def test_boundaries_precedence_and_no_path_access(self):
        for tool, field in (
            ("search", None),
            ("get_context", "evidence"),
            ("grep", "matches"),
        ):
            for selection, expected in (
                (dict(active_path=self.a + "/unsaved.py"), {self.a}),
                (dict(active_path=self.b), {self.b}),
                (dict(active_path=self.a, repo=self.b), {self.b}),
                (dict(active_path=self.b, repos=[self.a]), {self.a}),
                (dict(active_path="*"), {self.a, self.b}),
            ):
                with self.subTest(tool=tool, selection=selection):
                    result = self.invoke(tool, dict(query="buy_item", **selection))
                    items = result[field] if field else result
                    self.assertEqual({e["repo"] for e in items}, expected)
            with self.assertRaisesRegex(ValueError, "outside"):
                self.invoke(
                    tool, dict(query="buy_item", active_path=self.a + "-unknown")
                )
            self.assertNotIn(
                "active_path",
                api.schema(tool, projects=["tracked"])["inputSchema"]["properties"],
            )
            with self.assertRaisesRegex(ValueError, "revision"):
                api.invoke_revision(
                    None,
                    [self.a],
                    tool,
                    dict(query="buy_item", revision="HEAD", active_path=self.b),
                )

    def test_named_hints_cannot_redirect_but_comparisons_are_preserved(self):
        scoped = search.search(
            self.db, "repo lib-next buy_item", active_path=self.a, diagnostics=True
        )
        self.assertEqual(scoped["diagnostics"]["scope"], [self.a])
        self.assertEqual({h["repo"] for h in scoped["hits"]}, {self.a})
        for query in (
            "Как идёт сравнение с лимитом buy_item?",
            "compare buy_item values",
        ):
            self.assertEqual(
                search.search(self.db, query, active_path=self.a),
                search.search(self.db, query, repo=self.a),
            )
        for query, intent in (
            ("buy_item", "compare"),
            ("compare buy_item with lib-next", "auto"),
        ):
            result = search.context(
                self.db, query, active_path=self.a, diagnostics=True, intent=intent
            )
            self.assertEqual(result["diagnostics"]["intent"], "compare")
            self.assertEqual({h["repo"] for h in result["evidence"]}, {self.a, self.b})
        self.assertEqual(
            search.search(self.db, "buy_item", active_path=self.b, language="go"),
            [],
        )

    def test_identifiers_named_after_other_projects_do_not_request_a_comparison(self):
        names = ("app", "client", "server")
        base = Path(self.a).parent
        roots = [str(base / name) for name in names]
        for root in roots:
            Path(root).mkdir()
            Path(root, "check.py").write_text(
                "def connect(client, server): return client.open(server)\n"
            )
        db = workspace.connect(base / "identifiers.sqlite")
        self.addCleanup(db.close)
        workspace.refresh(db, roots, "native")
        for query in (
            "Как connect получает `server` из `client`?",
            "Как connect сравнивает `server` и `client`?",
            "How does connect pass `server` to `client`?",
            "How does connect compare `server` with None?",
            "How does connect compare `server` and `client`?",
            "How does connect compare `server` vs `client`?",
            "Как connect сравнивает `server` versus `client`?",
        ):
            for tool, field in (("get_context", "evidence"), ("search", "hits")):
                with self.subTest(tool=tool, query=query):
                    options = dict(query=query, lexical=True, diagnostics=True)
                    result = api.invoke(
                        db, tool, dict(options, active_path=roots[0] + "/check.py")
                    )
                    self.assertEqual(result["diagnostics"]["scope"], [roots[0]])
                    self.assertEqual({e["repo"] for e in result[field]}, {roots[0]})
                    direct = api.invoke(db, tool, dict(options, repo=roots[0]))
                    self.assertEqual(result[field], direct[field])
                    both = api.invoke(
                        db, tool, dict(options, intent="compare", active_path=roots[0])
                    )
                    if "`client`" in query:
                        self.assertEqual(
                            {e["repo"] for e in both[field]}, set(roots[1:])
                        )
        for query in ("Compare `server` with None", "Сравни `client` с None"):
            result = search.search(db, query, active_path=roots[0], diagnostics=True)
            self.assertEqual(result["diagnostics"]["scope"], [roots[0]])

    def test_scoped_snapshot_without_git_observations(self):
        self.db.execute("DELETE FROM fc_repo_provenance")
        for tool in ("search", "get_context", "grep"):
            with self.subTest(tool=tool):
                args = dict(query="buy_item")
                scoped = self.invoke(tool, dict(args, repo=self.b))
                selected = self.invoke(tool, dict(args, active_path=self.b + "/new.py"))
                self.assertEqual(scoped, selected)
        self.db.execute("DROP TABLE settings")
        hits = self.invoke("search", dict(query="buy_item", active_path=self.b))
        self.assertEqual({hit["repo"] for hit in hits}, {self.b})

    def test_empty_nested_root_without_provenance_cannot_fall_back_to_parent(self):
        nested = Path(self.a) / "nested"
        nested.mkdir()
        db = workspace.connect(nested.parent.parent / "nested.sqlite")
        self.addCleanup(db.close)
        workspace.refresh(db, [self.a, str(nested)], "native")
        db.execute("DELETE FROM fc_repo_provenance WHERE repo=?", (str(nested),))
        args = dict(query="buy_item", active_path=str(nested / "new.py"))
        self.assertTrue(api.invoke(db, "search", dict(query="buy_item", repo=self.a)))
        self.assertEqual(api.invoke(db, "search", args), [])
        self.assertEqual(api.invoke(db, "grep", args)["matches"], [])
        self.assertEqual(api.invoke(db, "get_context", args)["evidence"], [])

    def test_comparison_names_two_plain_roots_without_including_the_rest(self):
        extra = Path(self.a).parent / "shop"
        extra.mkdir()
        (extra / "main.py").write_text("def buy_item(): return 'shop'\n")
        db = workspace.connect(extra.parent / "comparison.sqlite")
        self.addCleanup(db.close)
        workspace.refresh(db, [self.a, self.b, str(extra)], "native")
        for query in (
            "compare buy_item in lib vs shop",
            "Please compare buy_item in lib vs repo shop",
            "Сравни buy_item в lib и shop",
            'compare buy_item in "lib" vs "shop"',
            "Сравни buy_item в «lib» и «shop»",
            'compare buy_item in "lib" vs `shop`',
            'buy_item "lib" vs. "shop"',
            "buy_item lib versus shop",
            "lib vs. shop buy_item",
            '«lib» VS "shop" buy_item',
            "lib versus shop buy_item",
            "compare buy_item in “lib” vs “shop”",
        ):
            for active in (self.a, self.b):
                with self.subTest(query=query, active=active):
                    result = search.search(
                        db, query, active_path=active, diagnostics=True
                    )
                    expected = {self.a, str(extra)}
                    self.assertEqual(set(result["diagnostics"]["scope"]), expected)
                    self.assertEqual({e["repo"] for e in result["hits"]}, expected)
                    ctx = search.context(db, query, active_path=active)
                    self.assertEqual({e["repo"] for e in ctx["evidence"]}, expected)
                    one = search.search(db, query, repo=self.b, active_path=active)
                    self.assertEqual({h["repo"] for h in one}, {self.b})
        for query in ("compare buy_item with shop", "Сравни buy_item с shop"):
            result = search.search(db, query, active_path=self.a, diagnostics=True)
            self.assertEqual(set(result["diagnostics"]["scope"]), {self.a, str(extra)})
        local = search.search(
            db,
            "How are prices compared with shop discounts?",
            active_path=self.a,
            diagnostics=True,
        )
        self.assertEqual(local["diagnostics"]["scope"], [self.a])

    def test_distinctive_prefix_and_explicit_all_roots(self):
        for tool, field in (("search", None), ("get_context", "evidence")):
            for path, query, intent, expected in (
                (self.b, "lib-next buy_item", "definition", {self.b}),
                (self.b, "lib-next peek", "definition", {self.b}),
                ("*", "lib buy_item", "auto", {self.a, self.b}),
                ("*", "lib-next buy_item", "definition", {self.a, self.b}),
            ):
                with self.subTest(tool=tool, path=path, query=query):
                    result = self.invoke(
                        tool, dict(query=query, active_path=path, intent=intent)
                    )
                    items = result[field] if field else result
                    self.assertEqual({e["repo"] for e in items}, expected)

    def test_mcp_metadata_is_scoped_to_one_call_and_validated(self):
        def request(meta, args=None, **kwargs):
            params = dict(
                name="search",
                arguments=dict(query="buy_item", **(args or {})),
                _meta=meta,
            )
            req = dict(jsonrpc="2.0", id=1, method="tools/call", params=params)
            return mcp.dispatch(req, self.invoke, **kwargs)

        def roots(*args, **kwargs):
            result = request(*args, **kwargs)["result"]
            self.assertFalse(result["isError"], result)
            return {h["repo"] for h in json.loads(result["content"][0]["text"])}

        a = {"grephopper/activePath": self.a + "/main.py"}
        available = (self.a, self.b)
        self.assertEqual(
            request(a, roots=available)["result"]["_meta"],
            {"grephopper/activeRoot": self.a},
        )
        self.assertNotIn("_meta", request({}, roots=available)["result"])
        self.assertNotIn(
            "_meta", request(a, dict(repo=self.b), roots=available)["result"]
        )
        self.assertEqual(
            request(a, dict(active_path="*"), roots=available)["result"]["_meta"],
            {"grephopper/activeRoot": "*"},
        )
        self.assertEqual(roots(a, active_path=self.b), {self.a})
        self.assertEqual(roots(a, dict(repo=self.b)), {self.b})
        self.assertEqual(roots(a, dict(active_path="*")), {self.a, self.b})
        self.assertEqual(roots({}, active_path=self.b), {self.b})
        self.assertEqual(roots({}), {self.a, self.b})
        self.assertEqual(
            request({"grephopper/activePath": True})["error"]["code"], -32602
        )
