import http.client
import json
import os
import signal
import socket
import subprocess
import sys
import tempfile
import time
import unittest
from contextlib import contextmanager
from pathlib import Path

from grephopper import search
from tests.test_tracking_git import git


class LocalAPI(unittest.TestCase):
    @contextmanager
    def serve(self, *roots, flags=()):
        with tempfile.TemporaryDirectory(dir="/tmp") as tmp:
            path = Path(tmp) / "reader.sock"
            proc = subprocess.Popen(
                [
                    sys.executable,
                    "-m",
                    "grephopper",
                    *(arg for root in roots for arg in ("--root", str(root))),
                    "--db",
                    tmp + "/state.sqlite3",
                    "http",
                    str(path),
                    *flags,
                ],
                env={
                    k: v
                    for k, v in os.environ.items()
                    if not k.startswith("GREPHOPPER_")
                },
            )
            try:
                for _ in range(200):
                    if path.exists() or proc.poll() is not None:
                        break
                    time.sleep(0.02)
                self.assertEqual(path.stat().st_mode & 0o777, 0o600)

                def request(name, method="POST", **args):
                    with socket.socket(socket.AF_UNIX) as sock:
                        sock.settimeout(10)
                        sock.connect(str(path))
                        client = http.client.HTTPConnection("localhost")
                        client.sock = sock
                        body = json.dumps(args) if method == "POST" else None
                        client.request(method, "/v1/" + name, body)
                        response = client.getresponse()
                        return response.status, json.loads(response.read())

                yield request
            finally:
                proc.send_signal(signal.SIGINT)
                proc.wait(timeout=10)
            self.assertFalse(path.exists())

    def test_unix_socket(self):
        root = Path(self.enterContext(tempfile.TemporaryDirectory()))
        (root / "code.py").write_text('message = "a:b"\n' * 250)
        with self.serve(root) as post:
            status, data = post("grep", query="a:b", limit=2, offset=4)
            self.assertEqual(status, 200)
            self.assertEqual(data["matches"][0]["line"], 5)
            self.assertEqual(data["next_offset"], 6)
            info = data["matches"][0]["provenance"]
            self.assertEqual(info["source"], "directory")
            self.assertIsNone(info["dirty"])
            _, page = post("read", path="code.py", start=201)
            self.assertEqual(page["end"], 250)
            self.assertEqual(page["provenance"], info)
            for tool in ("trace", "impact"):
                status, graph = post(tool, query="code.py")
                self.assertEqual(status, 200)
                self.assertEqual(
                    graph["provenance_by_file"], {page["repo"]: {"code.py": info}}
                )
            self.assertEqual(post("read", path="code.py", _provenance=True)[0], 400)
            self.assertEqual(post("remember")[0], 404)
            self.assertEqual(post("save_research", query="test")[0], 404)
            self.assertEqual(post("research", query="test", synthesize=True)[0], 400)
            self.assertEqual(
                post("research", query="test", research_model="astra-low")[0], 400
            )

    def test_scoped_search_and_compact_context(self):
        base = Path(self.enterContext(tempfile.TemporaryDirectory())).resolve()
        a, b = base / "client", base / "server"
        for root in (a, b):
            root.mkdir()
            (root / "payment.py").write_text(
                f"def retry_payment(): return {root.name!r}\n"
            )
        active = str(b / "payment.py")
        with self.serve(a, b) as post:
            status, matches = post("grep", query="retry_payment", active_path=active)
            self.assertEqual(status, 200)
            self.assertEqual([m["repo"] for m in matches["matches"]], [str(b)])
            status, hits = post(
                "search",
                query="retry_payment",
                active_path=active,
                fast=True,
                intent="definition",
                limit=1,
            )
            self.assertEqual(status, 200)
            self.assertEqual(hits[0]["repo"], str(b))
            self.assertEqual(hits[0]["reasons"], ["exact identifier"])
            query = "How can we retry payment failures?"
            status, result = post(
                "get_context",
                query=query,
                active_path=active,
                compact=True,
                adaptive=True,
                assess=True,
            )
            self.assertEqual(status, 200)
            self.assertEqual(result["budget"], 4500)
            self.assertLessEqual(search._tokens(result), result["estimated_tokens"])
            self.assertLessEqual(result["estimated_tokens"], result["budget"])
            self.assertEqual(result["assessment"]["status"], "unverified")
            self.assertEqual([f["repo"] for f in result["files"]], [str(b)])
            file = result["files"][result["evidence"][0]["file"]]
            self.assertEqual(file["digest"], matches["matches"][0]["digest"])
            self.assertEqual(file["provenance"], hits[0]["provenance"])
            status, plain = post("get_context", query=query)
            self.assertEqual(status, 200)
            self.assertEqual(plain["budget"], 3000)
            self.assertNotIn("files", plain)
            self.assertNotIn("assessment", plain)
            self.assertEqual({e["repo"] for e in plain["evidence"]}, {str(a), str(b)})

    def test_revision_opt_in(self):
        root = Path(self.enterContext(tempfile.TemporaryDirectory())).resolve()
        git(root, "init", "-qb", "main")
        path = root / "retry.py"
        path.write_text("maxAttempts = 3\n")
        git(root, "add", path.name)
        git(root, "commit", "-qm", "base")
        sha = git(root, "rev-parse", "HEAD")
        path.write_text("maxAttempts = 7\n")
        for flags in ([], ["--allow-revisions"]):
            with self.subTest(flags=flags), self.serve(root, flags=flags) as request:
                status, tools = request("tools", "GET")
                self.assertEqual(status, 200)
                self.assertEqual(
                    {
                        t["name"]
                        for t in tools
                        if "revision" in t["inputSchema"]["properties"]
                    },
                    {"grep", "read", "search", "get_context"} if flags else set(),
                )
                status, reply = request("grep", query="maxAttempts", revision="main")
                if not flags:
                    self.assertEqual(status, 400)
                    continue
                self.assertEqual(status, 200)
                self.assertEqual(reply["sha"], sha)
                status, error = request(
                    "get_context",
                    query="maxAttempts",
                    active_path=str(path),
                    revision=sha,
                )
                self.assertEqual(status, 400)
                self.assertIn("active_path", error["error"])
                match = reply["result"]["matches"][0]
                self.assertEqual(match["text"], "maxAttempts = 3")
                status, page = request("read", path=path.name, revision=reply["sha"])
                self.assertEqual(status, 200)
                self.assertEqual(page["sha"], sha)
                self.assertEqual(page["result"]["digest"], match["digest"])
                status, error = request("read", path=path.name, revision="missing")
                self.assertEqual(status, 400)
                self.assertIn("error", error)
                self.assertNotIn("maxAttempts", str(error))
                _, local = request("read", path=path.name)
                self.assertEqual(local["text"], "maxAttempts = 7")
                self.assertEqual(local["provenance"]["file_state"], "modified")
