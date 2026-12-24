"""Black-box checks with a real watcher, a persistent MCP session and local Git."""

import json
import os
import select
import subprocess
import sys
import tempfile
import time
import unittest
from pathlib import Path

from grephopper import mcp, search

CLI = [sys.executable, "-m", "grephopper"]
FEATURE = "feature/payments"
METHOD = "restore_payment"


class TrackingApp(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name).resolve()
        self.env = {
            k: v
            for k, v in os.environ.items()
            if not k.startswith(("GREPHOPPER_", "GIT_"))
        }
        self.env.update(
            HOME=str(self.root),
            XDG_CACHE_HOME=str(self.root / "cache"),
            GREPHOPPER_TRACK_HOME=str(self.root / "registry"),
            GIT_CONFIG_GLOBAL=os.devnull,
            GIT_CONFIG_NOSYSTEM="1",
        )
        self.remote = self.root / "origin.git"
        self.dev = self.root / "dev"
        self.peer = self.root / "peer"
        self.git(self.root, "init", "--bare", "-b", "trunk", self.remote)
        self.git(self.root, "clone", self.remote, self.peer)
        self.trunk = self.push("trunk", "def initial(): return 1\n")
        self.git(self.root, "clone", self.remote, self.dev)

    def git(self, cwd, *args):
        return (
            subprocess.run(
                [
                    "git",
                    "-c",
                    "user.name=Test",
                    "-c",
                    "user.email=test@example.com",
                    *args,
                ],
                cwd=cwd,
                env=self.env,
                capture_output=True,
                check=True,
                timeout=10,
            )
            .stdout.decode()
            .strip()
        )

    def push(self, branch, code, path="shop.py"):
        (self.peer / path).write_text(code)
        self.git(self.peer, "add", path)
        self.git(self.peer, "commit", "-m", branch)
        self.git(self.peer, "push", "origin", "HEAD:refs/heads/" + branch)
        return self.git(self.peer, "rev-parse", "HEAD")

    def cli(self, *args, ok=True):
        proc = subprocess.run(
            [*CLI, *args], env=self.env, text=True, capture_output=True, timeout=30
        )
        self.assertEqual(proc.returncode, 0 if ok else 1, proc.stderr or proc.stdout)
        return json.loads(proc.stdout) if ok else proc.stderr

    def launch(self, *args):
        proc = subprocess.Popen(
            [*CLI, *args],
            env=self.env,
            text=True,
            stdin=subprocess.PIPE,
            stdout=subprocess.PIPE,
        )

        def stop():
            if proc.poll() is None:
                proc.terminate()
            proc.communicate(timeout=10)

        self.addCleanup(stop)
        return proc

    def serve(self, *args):
        proc = self.launch(*args, "serve")

        def send(method, **params):
            msg = dict(jsonrpc="2.0", method=method, params=params)
            if not method.startswith("notifications/"):
                msg["id"] = 1
            print(json.dumps(msg), file=proc.stdin, flush=True)
            if "id" in msg:
                self.assertTrue(select.select([proc.stdout], [], [], 10)[0], method)
                return json.loads(proc.stdout.readline())

        info = send("initialize", protocolVersion="unknown")["result"]
        self.assertEqual(info["protocolVersion"], mcp.VERSIONS[0])
        send("notifications/initialized")
        tools = send("tools/list")["result"]["tools"]

        def call(name, **args):
            return send("tools/call", name=name, arguments=args)

        def value(name, **args):
            reply = call(name, **args)["result"]
            self.assertFalse(reply["isError"], reply)
            return json.loads(reply["content"][0]["text"])

        return {t["name"]: t["inputSchema"] for t in tools}, call, value

    def user_state(self):
        return (
            self.git(self.dev, "symbolic-ref", "HEAD"),
            self.git(self.dev, "show-ref"),
            self.git(self.dev, "status", "--porcelain"),
            (self.dev / ".git/config").read_bytes(),
            (self.dev / "shop.py").read_bytes(),
            (self.dev / "untracked.py").read_bytes(),
        )

    def test_project_mcp_reads_published_retry_policy(self):
        path = "retry.go"
        source = "package retry\nconst maxAttempts = {}\n"
        published = []
        for branch, count in (("main", 3), ("feature/retry-policy", 5)):
            self.git(self.peer, "switch", "-c", branch)
            sha = self.push(branch, source.format(count), path)
            published.append((branch, sha, count))
        (self.peer / path).write_text(source.format(7))
        self.cli("track", "add", "backend", self.peer)
        tools, call, value = self.serve("--project", "backend")
        for tool in ("grep", "read", "search", "get_context"):
            self.assertNotIn("revision", tools[tool]["properties"])
            self.assertNotIn("active_path", tools[tool]["properties"])
            self.assertIn("branch", tools[tool]["properties"])
        for compact in (False, True):
            for budget in (256, 900):
                reply = value(
                    "get_context",
                    query="maxAttempts",
                    branch="main",
                    budget=budget,
                    compact=compact,
                    adaptive=True,
                )
                self.assertLessEqual(
                    search._tokens(reply), reply["result"]["estimated_tokens"]
                )
                self.assertLessEqual(reply["result"]["estimated_tokens"], budget)
                if budget == 900:
                    self.assertTrue(reply["result"]["evidence"])
        self.assertEqual(
            call("read", path=path, revision="main")["error"]["code"], -32602
        )
        for tool, args in (
            ("grep", dict(query="maxAttempts")),
            ("read", dict(path=path, start=2)),
        ):
            for branch, sha, count in published:
                with self.subTest(tool=tool, branch=branch):
                    reply = value(tool, branch=branch, **args)
                    self.assertEqual((reply["branch"], reply["sha"]), (branch, sha))
                    result = reply["result"]
                    if tool == "grep":
                        (result,) = result["matches"]
                    self.assertEqual(result["text"], f"const maxAttempts = {count}")
                    self.assertNotIn("provenance", result)
            self.assertTrue(call(tool, branch="missing", **args)["result"]["isError"])

    def test_push_visible_in_running_mcp_and_cli(self):
        (self.dev / "shop.py").write_text("def dirty(): return 2\n")
        (self.dev / "untracked.py").write_text("local only\n")
        before = self.user_state()
        added = self.cli("track", "add", "backend", self.dev)
        self.assertEqual(added["default_branch"], "trunk")
        self.assertEqual(added["branches"][0]["published_sha"], self.trunk)

        watcher = self.launch("track", "watch", "--interval", "0.1")
        tools, call, value = self.serve("--project", "backend")
        self.assertNotIn("project", tools["search"]["required"])
        self.assertEqual(value("list_branches")["default_branch"], "trunk")
        missing = call("search", query=METHOD, branch=FEATURE)
        self.assertTrue(missing["result"]["isError"])
        self.assertEqual(
            value("read", path="shop.py")["result"]["text"], "def initial(): return 1"
        )
        self.assertTrue(call("read", path="untracked.py")["result"]["isError"])

        self.git(self.peer, "switch", "-c", FEATURE)
        sha = self.push(
            FEATURE,
            f"def {METHOD}():\n    return amount()\n\ndef amount(): return 40\n",
        )
        deadline = time.monotonic() + 20
        while True:
            self.assertIsNone(watcher.poll())
            entries = value("list_branches")["branches"]
            if {b["branch"]: b["published_sha"] for b in entries}.get(FEATURE) == sha:
                break
            self.assertLess(time.monotonic(), deadline, entries)
            time.sleep(0.05)

        self.assertTrue(self.cli("track", "status")["watching"])
        first = value("list_branches", limit=1)
        second = value("list_branches", limit=1, offset=first["next_offset"])
        self.assertIsNone(second["next_offset"])
        self.assertEqual(
            {b["branch"] for b in first["branches"] + second["branches"]},
            {FEATURE, "trunk"},
        )
        api_hit = value("search", project="backend", branch=FEATURE, query=METHOD)
        cli_hit = self.cli(
            "--project", "backend", "--branch", FEATURE, "search", METHOD
        )
        for reply in (api_hit, cli_hit):
            self.assertEqual(reply["sha"], sha)
            self.assertEqual(reply["branch"], FEATURE)
            self.assertEqual(reply["project"], "backend")
            hit = reply["result"][0]
            self.assertEqual(hit["name"], METHOD)
            self.assertEqual((hit["path"], hit["start"], hit["end"]), ("shop.py", 1, 2))
        context = value("get_context", query=METHOD, branch=FEATURE)
        self.assertEqual(context["sha"], sha)
        self.assertEqual(context["result"]["evidence"][0]["path"], "shop.py")
        read = value("read", path="shop.py", branch=FEATURE, start=2, end=2)
        self.assertEqual(read["sha"], sha)
        self.assertEqual(read["result"]["text"], "    return amount()")
        flow = value("flow", entry=METHOD, branch=FEATURE)["result"]
        self.assertEqual([s["name"] for s in flow["steps"]], [METHOD, "amount"])
        self.assertFalse(value("flow", entry=METHOD)["result"]["steps"])
        for tool in ("trace", "impact"):
            self.assertNotIn("revision", tools[tool]["properties"])
            self.assertIn("branch", tools[tool]["properties"])
            error = call(tool, query="amount", revision=sha)["error"]
            self.assertEqual(error["code"], -32602)
            graph = value(tool, query="amount", branch=FEATURE)
            self.assertEqual((graph["branch"], graph["sha"]), (FEATURE, sha))
            self.assertNotIn("provenance_by_file", graph)
            self.assertNotIn("provenance_by_file", graph["result"])
            self.assertTrue(graph["result"]["edges"])
            self.assertNotIn("Reindex", str(graph["result"]["uncertainty"]))

        for reply in (
            value("search", query=METHOD),
            self.cli("--project", "backend", "search", METHOD),
        ):
            self.assertEqual(reply["branch"], "trunk")
            self.assertEqual(reply["sha"], self.trunk)
            self.assertNotIn(METHOD, [hit["name"] for hit in reply["result"]])
        self.assertEqual(self.user_state(), before)

    def test_permissions_are_scoped_to_the_allowed_registrations(self):
        self.cli("track", "add", "backend", self.dev)
        other = self.root / "other.git"
        self.git(self.root, "clone", "--bare", self.remote, other)
        self.cli("track", "add", "client", other)
        tools, call, value = self.serve("--project", "backend", "--project", "client")
        inputs = tools["search"]
        self.assertIn("project", inputs["required"])
        self.assertEqual(inputs["properties"]["project"]["enum"], ["backend", "client"])
        self.assertEqual(value("list_branches", project="client")["project"], "client")
        for name in ("remember", "save_research", "review", "sync"):
            self.assertNotIn(name, tools)
            self.assertEqual(call(name)["error"]["code"], -32602)
        for args in (
            {},
            {"project": "forbidden"},
            {"project": "client", "branch": ""},
            {"project": "client", "limit": True},
            {"project": "client", "db": "/tmp/index"},
        ):
            self.assertEqual(
                call("search", query=METHOD, **args)["error"]["code"], -32602
            )
        self.cli("track", "remove", "backend")
        self.cli("track", "add", "backend", self.dev)
        self.assertTrue(call("list_branches", project="backend")["result"]["isError"])
        denied = call("read", project="backend", path="shop.py")
        self.assertTrue(denied["result"]["isError"])
        self.assertEqual(
            value("read", project="client", path="shop.py")["sha"], self.trunk
        )

    def test_selected_remote_filters_and_no_credentials_in_errors(self):
        self.git(self.dev, "remote", "rename", "origin", "upstream")
        self.git(self.peer, "push", "origin", "HEAD:refs/heads/" + FEATURE)
        self.cli(
            "track",
            "add",
            "backend",
            self.dev,
            "--remote",
            "upstream",
            "--include",
            "tr*",
            "--include",
            "feature/*",
            "--exclude",
            "feature/p*",
        )
        info = self.cli("track", "branches", "backend")
        self.assertEqual([b["branch"] for b in info["branches"]], ["trunk"])
        error = self.cli(
            "track",
            "add",
            "invalid",
            "https://test:secret@127.0.0.1:1/team/repo.git",
            ok=False,
        )
        self.assertNotIn("secret", error)

    def test_incompatible_options_do_not_open_a_workspace(self):
        database = self.root / "untouched.sqlite3"
        self.cli("track", "add", "backend", self.dev)
        for args in (
            ("--branch", FEATURE, "search", METHOD),
            ("--project", "backend", "--db", database, "search", METHOD),
            ("--project", "backend", "--root", self.dev, "overview"),
            ("--project", "backend", "--snapshot", "serve"),
            ("--project", "backend", "index"),
            ("--project", "backend", "serve", "--allow-memory"),
            ("--project", "backend", "serve", "--allow-synthesis"),
            ("--project", "backend", "serve", "--allow-revisions"),
            ("--project", "backend", "search", METHOD, "--revision", "HEAD"),
            ("--project", "backend", "--branch", FEATURE, "serve"),
        ):
            with self.subTest(args=args):
                self.cli(*args, ok=False)
        self.assertFalse(database.exists())
