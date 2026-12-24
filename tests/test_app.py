import hashlib
import json
import os
import shutil
import sqlite3
import subprocess
import sys
import tempfile
import unittest
from contextlib import contextmanager
from itertools import product
from pathlib import Path

from grephopper import mcp
from tests.test_tracking_git import git


class Application(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name).resolve()
        self.env = {
            k: v for k, v in os.environ.items() if not k.startswith("GREPHOPPER_")
        }
        self.env["XDG_CACHE_HOME"] = str(self.root / "cache")
        self.a = self.root / "client"
        self.b = self.root / "server"
        self.a.mkdir()
        self.b.mkdir()
        self.file = self.a / "store.py"
        self.file.write_text("def restore_purchase():\n    return True\n")
        (self.b / "store.py").write_text("def process_invoice():\n    return 42\n")
        self.cmd = [
            sys.executable,
            "-m",
            "grephopper",
            "--root",
            str(self.a),
            "--root",
            str(self.b),
        ]

    def cli(self, *args, ok=True):
        p = subprocess.run(
            self.cmd + list(args),
            env=self.env,
            text=True,
            capture_output=True,
            timeout=45,
        )
        self.assertEqual(p.returncode, 0 if ok else 1, p.stderr)
        return json.loads(p.stdout) if ok else p.stderr

    def test_memory_lifecycle_and_scope(self):
        stats = self.cli("index")
        self.assertEqual(len(stats["roots"]), 2)
        self.cli("read", "store.py", ok=False)
        ref = self.cli("read", "store.py", "--repo", str(self.a))
        src = json.dumps({k: ref[k] for k in ("path", "repo", "digest")})
        note = self.cli("remember", "Purchase", "Restore a purchase", "--source", src)
        self.assertEqual(note["status"], "draft")
        self.cli("verify", note["id"])
        self.assertEqual(self.cli("memory")[0]["status"], "verified")
        self.file.write_text("def replace_purchase():\n    return False\n")
        self.assertEqual(self.cli("memory")[0]["status"], "stale")
        self.cli("verify", note["id"], ok=False)
        self.cli("remember", "Old", "Stale", "--source", src, ok=False)
        self.assertEqual(self.cli("search", "replace_purchase")[0]["path"], "store.py")
        self.file.unlink()
        self.cli("read", "store.py", "--repo", str(self.a), ok=False)
        self.cmd = self.cmd[:3] + ["--db", stats["database"]]
        self.assertEqual(len(self.cli("overview")["repositories"]), 2)
        self.cli("--root", str(self.b), "overview", ok=False)

    @contextmanager
    def serve(self, *flags, version="2025-06-18"):
        with subprocess.Popen(
            self.cmd + ["serve", *flags],
            env=self.env,
            text=True,
            stdin=subprocess.PIPE,
            stdout=subprocess.PIPE,
        ) as p:
            try:

                def send(method, params=None, notify=False):
                    msg = dict(jsonrpc="2.0", method=method, params=params or {})
                    if not notify:
                        msg["id"] = 12
                    print(json.dumps(msg), file=p.stdin, flush=True)
                    if not notify:
                        return json.loads(p.stdout.readline())

                info = send("initialize", dict(protocolVersion=version))["result"]
                self.assertIn("tools", info["capabilities"])
                expected = version if version in mcp.VERSIONS else mcp.VERSIONS[0]
                self.assertEqual(info["protocolVersion"], expected)
                send("notifications/initialized", notify=True)
                tools = {t["name"]: t for t in send("tools/list")["result"]["tools"]}

                def call(name, **kw):
                    return send("tools/call", dict(name=name, arguments=kw))

                def value(name, **kw):
                    result = call(name, **kw)["result"]
                    self.assertFalse(result["isError"], result)
                    return json.loads(result["content"][0]["text"])

                yield tools, call, value
                self.assertEqual(send("ping")["result"], {})
            finally:
                p.stdin.close()
                p.wait(timeout=10)

    def test_lexical_preparation_reports_partial_caches_without_loading_models(self):
        info = self.cli("index", "--prepare-search")
        with sqlite3.connect(info["database"]) as db:
            self.addCleanup(db.close)
            db.execute(
                "INSERT INTO retrieval_vectors SELECT 'test', id, X'0000803F' "
                "FROM retrieval_docs WHERE repo=? LIMIT 1",
                (str(self.a),),
            )
        self.env["GREPHOPPER_E5_DIR"] = str(self.root / "no-model")
        stats = self.cli("index", "--prepare-search")
        self.assertEqual(
            stats["vector_cache"],
            [dict(provider="test", covered=1, pending=stats["search_documents"] - 1)],
        )
        self.file.write_text("def update_cart(): return 42\n")
        self.assertEqual(self.cli("index", "--prepare-search")["vector_cache"], [])

    def test_mcp_explicit_all_roots_applies_even_with_a_textual_hint(self):
        (self.b / "shared.py").write_text("def restore_purchase(): return False\n")
        query = dict(query="client restore_purchase", diagnostics=True)
        with self.serve("--active-path", "*") as (_, call, value):
            self.assertEqual(value("overview")["default_search_root"], "*")
            data = call("search", **query)["result"]
            self.assertEqual(data["_meta"]["grephopper/activeRoot"], "*")
            result = json.loads(data["content"][0]["text"])
            self.assertEqual(result, value("search", active_path="*", **query))
            self.assertEqual(result["diagnostics"]["scope"], "all")
            self.assertEqual(
                {hit["repo"] for hit in result["hits"]}, {str(self.a), str(self.b)}
            )
            other = value("search", active_path=str(self.b), **query)
            self.assertEqual(other["diagnostics"]["scope"], [str(self.b)])

    def test_lexical_preparation_active_file_and_compact_mcp(self):
        info = self.cli("index", "--prepare-search")
        self.assertTrue(info["search_prepared"])
        self.assertEqual(info["search_documents"], info["sync"]["symbols"])
        self.assertEqual(info["vector_cache"], [])
        with sqlite3.connect(info["database"]) as db:
            self.addCleanup(db.close)
            self.assertEqual(
                db.execute("SELECT COUNT(*) FROM retrieval_pending").fetchone()[0], 0
            )
            self.assertGreater(
                db.execute("SELECT COUNT(*) FROM retrieval_terms").fetchone()[0], 0
            )
        self.assertFalse(
            self.cli("grep", "process_invoice", "--active-path", str(self.file))[
                "matches"
            ]
        )
        with self.serve("--active-path", str(self.file)) as (tools, call, value):
            self.assertIn("active_path", tools["search"]["inputSchema"]["properties"])
            self.assertEqual(value("overview")["default_search_root"], str(self.a))
            empty = call("grep", query="process_invoice")["result"]
            self.assertEqual(empty["_meta"]["grephopper/activeRoot"], str(self.a))
            self.assertFalse(value("grep", query="process_invoice")["matches"])
            self.assertTrue(
                value("grep", query="process_invoice", active_path="*")["matches"]
            )
            ctx = value(
                "get_context", query="restore_purchase", adaptive=True, compact=True
            )
            self.assertEqual(ctx["budget"], 3000)
            self.assertEqual(
                ctx["files"][ctx["evidence"][0]["file"]]["repo"], str(self.a)
            )
            self.assertEqual(
                value("search", query="process_invoice", repo=str(self.b))[0]["repo"],
                str(self.b),
            )
        self.file.write_text("def update_cart(): return 42\n")
        self.cli("index", "--prepare-search")
        self.assertEqual(
            self.cli(
                "--snapshot", "search", "restore_purchase", "--intent", "definition"
            ),
            [],
        )

    def test_protocol_and_live_refresh(self):
        with self.serve() as (tools, call, value):
            self.assertNotIn("remember", tools)
            self.assertNotIn(
                "synthesize", tools["research"]["inputSchema"]["properties"]
            )
            self.assertEqual(
                call("search", query="abc", limit=True)["error"]["code"], -32602
            )
            self.assertEqual(call("remember")["error"]["code"], -32602)
            self.assertTrue(call("read", path="../other")["result"]["isError"])
            self.assertTrue(value("get_context", query="restore_purchase")["evidence"])
            self.file.write_text("def refund_subscription():\n    return 23\n")
            self.assertIn(
                "refund_subscription",
                value("read", path="store.py", repo=str(self.a))["text"],
            )
            for name in ["trace", "impact", "research"]:
                self.assertTrue(value(name, query="refund_subscription"))

    def test_mcp_graph_provenance_matches_read_and_search(self):
        git(self.a, "init", "-qb", "main")
        handler = self.a / "handler.py"
        handler.write_text("def handle_restore_purchase(): return False\n")
        git(self.a, "add", ".")
        git(self.a, "commit", "-qm", "base")
        head = git(self.a, "rev-parse", "HEAD")
        handler.write_text("def handle_restore_purchase(): return restore_purchase()\n")
        (self.a / "test_handler.py").write_text(
            "def test_handle_restore_purchase(): assert handle_restore_purchase()\n"
        )

        repo = str(self.a)
        query = "restore_purchase"
        base = dict(source="worktree", branch="main", head=head, dirty=True)
        expected = {
            "store.py": dict(base, file_state="matches_head"),
            "handler.py": dict(base, file_state="modified"),
            "test_handler.py": dict(base, file_state="untracked"),
        }
        with self.serve("--allow-revisions") as (tools, call, value):
            hits = value("search", query=query)
            self.assertEqual(
                {(h["repo"], h["path"]): h["provenance"] for h in hits},
                {(repo, path): version for path, version in expected.items()},
            )
            for path, version in expected.items():
                page = value("read", repo=repo, path=path)
                self.assertEqual(page["provenance"], version)
            for tool in ("trace", "impact"):
                with self.subTest(tool=tool):
                    props = tools[tool]["inputSchema"]["properties"]
                    self.assertNotIn("revision", props)
                    error = call(tool, query=query, revision="HEAD")["error"]
                    self.assertEqual(error["code"], -32602)
                    graph = value(tool, query=query)
                    if tool == "trace":
                        nodes = graph["nodes"]
                    else:
                        nodes = graph["changed"] + graph["affected"]
                        (test,) = graph["candidate_tests"]
                        self.assertEqual(test["path"], "test_handler.py")
                        self.assertIn(test, graph["affected"])
                    self.assertCountEqual(
                        [(n["repo"], n["path"]) for n in nodes],
                        [(repo, path) for path in expected],
                    )
                    self.assertEqual(graph["provenance_by_file"], {repo: expected})

    def test_revision_cli_and_saved_roots_are_independent_of_refresh(self):
        git(self.a, "init", "-qb", "main")
        git(self.a, "add", ".")
        git(self.a, "commit", "-qm", "base")
        sha = git(self.a, "rev-parse", "HEAD")
        self.file.write_text("def restore_purchase(): return 7\n")
        path = str(self.root / "private.sqlite3")
        args = ("read", "store.py", "--repo", str(self.a))
        first = self.cli("--db", path, *args, "--revision", "main")
        self.assertEqual(first["sha"], sha)
        self.assertIn("return True", first["result"]["text"])
        self.assertFalse(Path(path).exists())
        # A historical query should also work with just a legacy roots table.
        old = self.root / "old.sqlite3"
        db = sqlite3.connect(old)
        try:
            db.execute("CREATE TABLE settings(key TEXT PRIMARY KEY, value TEXT)")
            db.execute(
                "INSERT INTO settings VALUES ('roots', ?)", (json.dumps([str(self.a)]),)
            )
            db.commit()
        finally:
            db.close()
        original = old.read_bytes()
        self.cli("--db", str(old), *args, "--revision", "main", ok=False)
        multi = self.cmd
        self.cmd = self.cmd[:3]
        self.assertEqual(self.cli("--db", str(old), *args, "--revision", "main"), first)
        self.assertEqual(old.read_bytes(), original)
        self.cmd = multi
        self.cli("--db", path, "index")
        self.cmd = self.cmd[:3] + ["--db", path]
        self.file.write_text("def restore_purchase(): return 9\n")
        saved = self.cli("--snapshot", *args)
        self.assertIn("return 7", saved["text"])
        self.assertEqual(self.cli(*args, "--revision", "main"), first)
        self.assertEqual(self.cli("--snapshot", *args), saved)
        self.cli("--snapshot", *args, "--revision", "main", ok=False)
        self.cli(*args, "--revision", "missing", ok=False)
        self.cli(*args, "--revision", "", ok=False)
        self.cli("read", "store.py", "--revision", sha, ok=False)
        self.cli(
            "grep", "restore", "--revision", sha, "--repo", str(self.root), ok=False
        )
        self.assertEqual(self.cli("--snapshot", *args), saved)
        with self.serve("--allow-revisions") as (_, call, value):
            scope = dict(query="restore", revision=sha, repos=[str(self.a)])
            reply = value("grep", **scope)
            self.assertEqual(reply["repo"], str(self.a))
            self.assertEqual(reply["sha"], sha)
            self.assertTrue(
                call("grep", **scope, repo=str(self.a))["result"]["isError"]
            )
            scope["repos"].append(str(self.b))
            self.assertTrue(call("grep", **scope)["result"]["isError"])
            self.assertEqual(self.cli("--snapshot", *args), saved)
            self.assertIn(
                "return 9", value("read", repo=str(self.a), path="store.py")["text"]
            )

    def test_mcp_git_provenance_and_cli_snapshot_after_branch_switch(self):
        path = self.a / "retry.go"
        repo = str(self.a)
        branch = "feature/retry-policy"
        git(self.a, "init", "-q", "-b", "main")
        committed = b"package retry\nconst maxAttempts = 3\n"
        path.write_bytes(committed)
        unchanged = self.file.read_bytes()
        git(self.a, "add", ".")
        git(self.a, "commit", "-qm", "base")
        main = git(self.a, "rev-parse", "HEAD")
        git(self.a, "switch", "-qc", branch)
        path.write_text("package retry\nconst maxAttempts = 5\n")
        git(self.a, "commit", "-qam", "feature")
        head = git(self.a, "rev-parse", "HEAD")
        modified = b"package retry\nconst maxAttempts = 7\n"
        path.write_bytes(modified)

        def snapshot(tool, *, query=None, path=None, repo=None):
            if tool == "read":
                return self.cli("--snapshot", tool, path, "--repo", repo)
            return self.cli("--snapshot", tool, query)

        def check(invoke, root, retry_body, retry_state):
            pages = {}
            for name, query, body, file_state in (
                (path.name, "maxAttempts", retry_body, retry_state),
                (self.file.name, "restore_purchase", unchanged, "matches_head"),
            ):
                with self.subTest(
                    snapshot=invoke is snapshot, branch=root["branch"], path=name
                ):
                    expected = dict(root, file_state=file_state)
                    hit = invoke("search", query=query)[0]
                    (match,) = invoke("grep", query=query)["matches"]
                    page = invoke("read", path=name, repo=repo)
                    pages[name] = page
                    for item in (hit, match, page):
                        self.assertEqual((item["repo"], item["path"]), (repo, name))
                        self.assertEqual(item["provenance"], expected)
                    self.assertEqual(page["text"], body.decode().rstrip())
                    self.assertIn(match["text"], page["text"].splitlines())
                    self.assertIn(query, match["text"])
                    self.assertEqual(page["digest"], hashlib.sha256(body).hexdigest())
                    self.assertEqual(match["digest"], page["digest"])
                    for tool in ("trace", "impact"):
                        graph = invoke(tool, query=query)
                        self.assertEqual(
                            graph["provenance_by_file"], {repo: {name: expected}}, tool
                        )
            return pages

        with self.serve() as (_, _, value):
            roots = value("overview")["repositories"]
            base = dict(source="worktree", branch=branch, head=head, dirty=True)
            client = next(r for r in roots if r["repo"] == repo)
            self.assertEqual(client["provenance"], base)
            saved = check(value, base, modified, "modified")
            excerpt = value("get_context", query="maxAttempts")["evidence"][0]
            self.assertIn("maxAttempts = 7", excerpt["text"])
            for field in ("path", "digest", "provenance"):
                self.assertEqual(excerpt[field], saved[path.name][field])

            git(self.a, "restore", "--", path.name)
            git(self.a, "switch", "-q", "main")
            self.assertEqual(check(snapshot, base, modified, "modified"), saved)
            fresh = dict(base, branch="main", head=main, dirty=False)
            check(value, fresh, committed, "matches_head")

    def fake_codex(self):
        self.env.update(PATH=str(self.root), CODEX_HOME=str(self.root / "isolated"))
        (self.root / "git").symlink_to(shutil.which("git"))
        cli = self.root / "codex"
        cli.write_text(f"""#!{sys.executable}
import json, sys
sys.stdin.read()
model = sys.argv[sys.argv.index("-m") + 1]
print(json.dumps(dict(type="thread.started")))
print(json.dumps(dict(type="turn.started")))
print(json.dumps(dict(type="item.completed", item=dict(type="agent_message", text="E1 | " + model))))
print(json.dumps(dict(type="turn.completed")))
""")
        cli.chmod(0o700)

    def test_cli_research_model(self):
        self.fake_codex()
        db = self.root / "test.sqlite3"
        self.cmd.extend(["--db", str(db)])
        query = "restore_purchase"
        for cmd in ("research", "save_research", "serve"):
            args = [cmd] if cmd == "serve" else [cmd, query]
            error = self.cli(*args, "--research-model", "astra-low", ok=False)
            self.assertIn(
                "--allow-synthesis" if cmd == "serve" else "--synthesize", error
            )
            self.assertFalse(db.exists())
        flags = ("--synthesize", "--research-model")
        report = self.cli("research", query, *flags, "astra-low")
        self.assertIn("gpt-6.3-astra", report["report"])
        saved = self.cli("save_research", query, *flags, "terra-low")
        self.assertIn("gpt-6.1-terra", saved["report"]["report"])

    def test_mcp_research_permissions(self):
        self.fake_codex()
        args = dict(query="restore_purchase", synthesize=True)
        for write, synthesis in product((False, True), repeat=2):
            flags = ["--allow-memory"] if write else []
            if synthesis:
                flags += ["--allow-synthesis", "--research-model", "astra-low"]
            with (
                self.subTest(flags=flags),
                self.serve(*flags, version="unknown") as session,
            ):
                tools, call, value = session
                self.assertEqual("save_research" in tools, write)
                for name in ("research", "save_research"):
                    if name in tools:
                        props = tools[name]["inputSchema"]["properties"]
                        self.assertNotIn("research_model", props)
                        self.assertEqual("synthesize" in props, synthesis)
                        override = call(name, **args, research_model="terra-low")
                        self.assertEqual(override["error"]["code"], -32602)
                    if not synthesis or name not in tools:
                        self.assertEqual(call(name, **args)["error"]["code"], -32602)
                        continue
                    report = value(name, **args)
                    if name == "save_research":
                        report = report["report"]
                    self.assertEqual(report["model_usage"]["profile"], "astra-low")
                    self.assertIn("gpt-6.3-astra", report["report"])
                plain = value("research", query=args["query"])
                self.assertEqual(plain["synthesis"], "disabled")
                if synthesis:
                    failed = call("research", query=" ", synthesize=True)
                    self.assertTrue(failed["result"]["isError"])

    def test_concurrent_first_use(self):
        from concurrent.futures import ThreadPoolExecutor

        with ThreadPoolExecutor(max_workers=4) as pool:
            results = list(pool.map(lambda _: self.cli("overview"), range(8)))
        self.assertTrue(all(len(r["repositories"]) == 2 for r in results))
