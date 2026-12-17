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

from tests.test_tracking_git import git


class LocalAPI(unittest.TestCase):
    @contextmanager
    def serve(self, root, *flags):
        with tempfile.TemporaryDirectory(dir="/tmp") as tmp:
            path = Path(tmp) / "reader.sock"
            proc = subprocess.Popen(
                [
                    sys.executable,
                    "-m",
                    "grephopper",
                    "--root",
                    str(root),
                    "--db",
                    tmp + "/state.sqlite3",
                    "http",
                    str(path),
                    *flags,
                ],
                env={
                    k: v for k, v in os.environ.items() if not k.startswith("GREPHOPPER_")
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
            with self.subTest(flags=flags), self.serve(root, *flags) as request:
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
