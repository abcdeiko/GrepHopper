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
from pathlib import Path


class LocalAPI(unittest.TestCase):
    def test_unix_socket(self):
        with tempfile.TemporaryDirectory(dir="/tmp") as tmp:
            path = Path(tmp) / "reader.sock"
            (Path(tmp) / "code.py").write_text('message = "a:b"\n' * 250)
            proc = subprocess.Popen(
                [
                    sys.executable,
                    "-m",
                    "grephopper",
                    "--root",
                    tmp,
                    "--db",
                    tmp + "/state.sqlite3",
                    "http",
                    str(path),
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

                def post(name, **args):
                    with socket.socket(socket.AF_UNIX) as sock:
                        sock.settimeout(10)
                        sock.connect(str(path))
                        client = http.client.HTTPConnection("localhost")
                        client.sock = sock
                        client.request("POST", "/v1/" + name, json.dumps(args))
                        response = client.getresponse()
                        return response.status, json.loads(response.read())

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
                self.assertEqual(post("read", path="code.py", _provenance=True)[0], 400)
                self.assertEqual(post("remember")[0], 404)
                self.assertEqual(post("save_research", query="test")[0], 404)
                self.assertEqual(
                    post("research", query="test", synthesize=True)[0], 400
                )
                self.assertEqual(
                    post("research", query="test", research_model="astra-low")[0], 400
                )
            finally:
                proc.send_signal(signal.SIGINT)
                proc.wait(timeout=10)
            self.assertFalse(path.exists())
