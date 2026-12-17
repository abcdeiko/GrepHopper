"""Local JSON API on a private Unix socket, sharing the MCP read tool schemas."""

import json
from http.server import BaseHTTPRequestHandler
from pathlib import Path
from socketserver import UnixStreamServer

from . import api


def serve(path, call, *, allow_revisions=False):
    socket = Path(path).expanduser().absolute()
    tools = {
        name: api.schema(name, allow_revisions=allow_revisions)
        for name in sorted(set(api.TOOLS) - api.WRITES)
    }

    class Handler(BaseHTTPRequestHandler):
        timeout = 10

        def log_message(self, *args):
            pass

        def reply(self, status, data):
            body = json.dumps(data, ensure_ascii=False).encode()
            self.send_response(status)
            self.send_header("Content-Type", "application/json; charset=utf-8")
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)

        def do_GET(self):
            if self.path != "/v1/tools":
                return self.reply(404, {"error": "Unknown route"})
            self.reply(200, list(tools.values()))

        def do_POST(self):
            name = self.path.removeprefix("/v1/")
            if self.path != "/v1/" + name or name not in tools:
                return self.reply(404, {"error": "Unknown route"})
            try:
                length = int(self.headers.get("Content-Length", "-1"))
                if not 0 <= length <= 65536:
                    raise ValueError("Expected Content-Length up to 65536")
                args = json.loads(self.rfile.read(length))
                api.validate(args, tools[name]["inputSchema"])
                data = call(name, args)
            except (ValueError, TypeError, RecursionError) as exc:
                return self.reply(400, {"error": str(exc)})
            except Exception as exc:
                return self.reply(500, {"error": str(exc)})
            self.reply(200, data)

    with UnixStreamServer(str(socket), Handler) as server:
        inode = socket.lstat().st_ino
        try:
            socket.chmod(0o600)
            server.serve_forever()
        finally:
            if socket.exists() and socket.lstat().st_ino == inode:
                socket.unlink()
