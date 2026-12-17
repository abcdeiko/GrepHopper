import json
import unittest
from unittest.mock import Mock

from grephopper import mcp


class RevisionProtocolTests(unittest.TestCase):
    def setUp(self):
        self.call = Mock(return_value={"sha": "a" * 40, "result": []})

    def send(self, method, params=None, **options):
        request = dict(jsonrpc="2.0", id=1, method=method, params=params or {})
        return mcp.dispatch(request, self.call, **options)

    def test_revision_requires_opt_in_and_is_local_only(self):
        for options in (
            {},
            dict(write=True, synthesis=True),
            dict(allow_revisions=True),
            dict(allow_revisions=True, projects={"example": "uid"}),
        ):
            enabled = (
                options.get("allow_revisions", False) and "projects" not in options
            )
            with self.subTest(options=options):
                tools = self.send("tools/list", **options)["result"]["tools"]
                for tool in tools:
                    self.assertNotIn("ref", tool["inputSchema"]["properties"])
                available = {
                    t["name"]
                    for t in tools
                    if "revision" in t["inputSchema"]["properties"]
                }
                self.assertEqual(
                    available,
                    {"grep", "read", "search", "get_context"} if enabled else set(),
                )
                info = self.send(
                    "initialize", {"protocolVersion": "unknown"}, **options
                )["result"]
                self.assertEqual(info["protocolVersion"], mcp.VERSIONS[0])
                self.assertEqual("sha as revision" in info["instructions"], enabled)
                args = dict(query="attempts", revision="main")
                reply = self.send(
                    "tools/call", dict(name="search", arguments=args), **options
                )
                if enabled:
                    self.call.assert_called_once_with("search", args)
                    self.assertFalse(reply["result"]["isError"])
                    self.assertEqual(
                        json.loads(reply["result"]["content"][0]["text"]),
                        self.call.return_value,
                    )
                    self.call.reset_mock()
                else:
                    self.assertEqual(reply["error"]["code"], -32602)
                    self.call.assert_not_called()

    def test_revision_hints_follow_server_mode(self):
        disabled = (
            "history is disabled",
            "server owner",
            "enable revision",
            "trusted client",
            "serve --allow-revisions",
        )
        published = ("list_branches", "pass branch")
        projects = {"example": "uid"}
        for key, options, hints in (
            ("ref", {}, disabled),
            ("revision", {}, disabled),
            ("ref", dict(allow_revisions=True), ("Pass revision",)),
            ("ref", dict(projects=projects), published),
            ("revision", dict(projects=projects, allow_revisions=True), published),
        ):
            for name in ("read", "grep", "search", "get_context"):
                with self.subTest(name=name, key=key, options=options):
                    args = dict(path="retry.go") if name == "read" else dict(query="q")
                    args[key] = "private-branch"
                    reply = self.send(
                        "tools/call", dict(name=name, arguments=args), **options
                    )
                    self.assertEqual(reply["error"]["code"], -32602)
                    message = reply["error"]["message"]
                    prefix = f"Unexpected arguments ['{key}'], missing []"
                    self.assertTrue(message.startswith(prefix), message)
                    self.assertNotIn(args[key], message)
                    for hint in hints:
                        self.assertIn(hint, message)
                    if hints != disabled:
                        self.assertNotIn("--allow-revisions", message)
        self.call.assert_not_called()

    def test_other_validation_messages_stay_unchanged(self):
        for name, args, expected in (
            (
                "trace",
                dict(query="q", ref="main"),
                "Unexpected arguments ['ref'], missing []",
            ),
            ("read", dict(path="x", revision=""), "Invalid string length"),
            ("grep", dict(query="q", revision="main", limit=True), "Expected integer"),
            ("search", ["ref"], "Expected object"),
        ):
            with self.subTest(name=name, args=args):
                reply = self.send(
                    "tools/call", dict(name=name, arguments=args), allow_revisions=True
                )
                self.assertEqual(reply["error"], dict(code=-32602, message=expected))
        self.call.assert_not_called()

    def test_handshake_and_missing_revision(self):
        response = self.send(
            "initialize", {"protocolVersion": "2025-06-18"}, allow_revisions=True
        )
        self.assertEqual(response["result"]["protocolVersion"], "2025-06-18")
        notice = dict(jsonrpc="2.0", method="notifications/initialized")
        self.assertIsNone(mcp.dispatch(notice, self.call, allow_revisions=True))
        self.call.side_effect = ValueError("Git revision unavailable")
        args = dict(path="retry.go", revision="missing")
        reply = self.send(
            "tools/call", dict(name="read", arguments=args), allow_revisions=True
        )
        self.assertTrue(reply["result"]["isError"])
        self.assertEqual(
            reply["result"]["content"][0]["text"], "Git revision unavailable"
        )
        self.call.assert_called_once_with("read", args)

    def test_invalid_args_never_reach_the_handler(self):
        for name, args in (
            *(
                ("read", {"path": "retry.go", "revision": bad})
                for bad in (None, False, 7, "", "x" * 257)
            ),
            ("read", {"path": "retry.go", "revision": "main", "extra": 7}),
            ("read", {"symbol_id": "id", "path": "retry.go", "revision": "main"}),
            ("overview", {"revision": "main"}),
            ("search", {"query": "q", "revision": "main", "limit": True}),
            ("research", {"query": "q", "synthesize": True}),
            ("remember", {"title": "q", "body": "q", "sources": [{"path": "file.py"}]}),
        ):
            with self.subTest(name=name, args=args):
                reply = self.send(
                    "tools/call", dict(name=name, arguments=args), allow_revisions=True
                )
                self.assertEqual(reply["error"]["code"], -32602)
        self.call.assert_not_called()
