import sqlite3
import tempfile
import unittest
from pathlib import Path

from grephopper import api, cli, index, workspace
from tests.test_tracking_git import git


class Navigation(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        base = Path(tmp.name).resolve()
        self.a, self.b = str(base / "a"), str(base / "b")
        for path, body in {
            "a/Tests/Flags.swift": "sendLabelFixture()\n" + "ENABLE_TAGS\n" * 60,
            "a/Docs/Flags.md": "# sendLabel\n",
            "a/main.py": "class CreateLabelBody:\n    pass\n",
            "b/main.py": "# intro\nclass CreateLabelBody:\n    pass\n\nx = 1\n",
            "a/model/TagDraft.kt": "class TagDraft\n",
            "b/model/TagDraft.kt": "class TagDraft\n",
            "b/other/TagDraft.kt": "class TagDraft\n",
            "b/src/main/kotlin/Flags.kt": (
                "sendLabelFixture(); sendLabel()\n" + "ENABLE_TAGS\n" * 7
            ),
        }.items():
            file = base / path
            file.parent.mkdir(parents=True, exist_ok=True)
            file.write_text(body)
        self.db = sqlite3.connect(":memory:")
        self.addCleanup(self.db.close)
        index.sync(self.db, [self.a, self.b], graph="native")

    def grep(self, query, **args):
        return api.invoke(self.db, "grep", dict(query=query, **args))

    def read(self, **args):
        return api.invoke(self.db, "read", args)

    def test_literal_and_whole_identifier(self):
        self.assertEqual(len(self.grep("sendLabel")["matches"]), 3)
        exact = self.grep("sendLabel", whole_identifier=True, source="code")
        self.assertEqual([m["column"] for m in exact["matches"]], [21])
        self.assertFalse(self.grep("sendLabel", repo=self.a, source="code")["matches"])
        self.assertEqual(len(self.grep("sendLabel()", repo=self.b)["matches"]), 1)

    def test_grep_pages_are_stable_and_scoped_before_limit(self):
        first = self.grep("ENABLE_TAGS", limit=50)
        self.assertEqual(first["next_offset"], 50)
        second = self.grep("ENABLE_TAGS", limit=50, offset=first["next_offset"])
        self.assertIsNone(second["next_offset"])
        rows = first["matches"] + second["matches"]
        self.assertEqual(len(rows), 67)
        self.assertEqual(len({(r["repo"], r["path"], r["line"]) for r in rows}), 67)
        scope = dict(repos=[self.a, self.b], source="code")
        self.assertEqual(self.grep("ENABLE_TAGS", **scope)["matches"], rows[-7:])
        scope.update(language="kotlin", path_glob="**/src/main/**")
        page = self.grep("ENABLE_TAGS", limit=3, offset=2, **scope)
        self.assertEqual(page["matches"], rows[-5:-2])
        self.assertEqual(page["next_offset"], 5)
        self.assertFalse(
            self.grep("ENABLE_TAGS", exclude_glob="**/*.kt", **scope)["matches"]
        )

    def test_git_context_follows_match_and_symbol_across_pages(self):
        for root, branch in ((self.a, "main"), (self.b, "feature")):
            git(root, "init", "-q", "-b", branch)
        git(self.a, "add", ".")
        git(self.a, "commit", "-qm", "base")
        index.sync(self.db, [self.a, self.b], graph="native")
        git(self.a, "switch", "-qc", "after-index")
        first = self.grep("CreateLabelBody", limit=1)
        second = self.grep("CreateLabelBody", limit=1, offset=first["next_offset"])
        self.assertIsNone(second["next_offset"])
        for page, root, branch, state in (
            (first, self.a, "main", "matches_head"),
            (second, self.b, "feature", "untracked"),
        ):
            item = page["matches"][0]
            info = item["provenance"]
            self.assertEqual((item["repo"], item["path"]), (root, "main.py"))
            self.assertEqual((info["branch"], info["file_state"]), (branch, state))
            symbol = self.db.execute(
                "SELECT id FROM symbols WHERE repo=? AND name='CreateLabelBody'",
                (root,),
            ).fetchone()[0]
            self.assertEqual(self.read(symbol_id=symbol)["provenance"], info)
            self.assertEqual(self.read(path="main.py", repo=root)["provenance"], info)

    def test_overview_includes_empty_root_without_file_status(self):
        empty = Path(self.a).parent / "empty"
        git(empty.parent, "init", "-q", "-b", "trunk", str(empty))
        db = workspace.connect(empty.parent / "index.sqlite")
        self.addCleanup(db.close)
        workspace.refresh(db, [empty], "native")
        (root,) = api.invoke(db, "overview", {})["repositories"]
        self.assertEqual(root["files"], 0)
        self.assertEqual(root["provenance"]["branch"], "trunk")
        self.assertIsNone(root["provenance"]["head"])
        self.assertNotIn("file_state", root["provenance"])

    def test_suggest_without_auto_open_or_foreign_paths(self):
        with self.assertRaisesRegex(ValueError, "Ambiguous path"):
            self.read(path="main.py")
        with self.assertRaisesRegex(ValueError, "not found") as error:
            self.read(path="wrong/TagDraft.kt", repo=self.b)
        self.assertNotIn(self.a, str(error.exception))
        for path in ("model/TagDraft.kt", "other/TagDraft.kt"):
            self.assertIn(path, str(error.exception))
        with self.assertRaisesRegex(ValueError, "excluded"):
            self.read(path=".env")

    def test_symbol_read_is_scoped_and_stops_at_end_of_symbol(self):
        with self.assertRaisesRegex(ValueError, "main.py") as error:
            self.read(path="CreateLabelBody.py", repo=self.b)
        self.assertNotIn(self.a, str(error.exception))
        symbol_id = self.db.execute(
            "SELECT id FROM symbols WHERE repo=? AND name='CreateLabelBody'", (self.b,)
        ).fetchone()[0]
        self.assertIn(symbol_id, str(error.exception))
        ref = self.read(symbol_id=symbol_id)
        self.assertEqual((ref["path"], ref["start"], ref["end"]), ("main.py", 2, 3))
        self.assertIsNone(ref["next_start"])
        self.assertEqual(
            ref["digest"], self.read(path="main.py", repo=self.b)["digest"]
        )
        with self.assertRaisesRegex(ValueError, "Unknown symbol_id"):
            self.read(symbol_id=symbol_id, repo=self.a)
        with self.assertRaisesRegex(ValueError, "exactly one"):
            self.read(path="main.py", symbol_id=symbol_id)
        with self.assertRaisesRegex(ValueError, "end=3"):
            self.read(symbol_id=symbol_id, end=4)

    def test_actionable_limits_and_cli_arguments(self):
        with self.assertRaisesRegex(ValueError, "limit=100.*limit=50"):
            self.grep("sendLabel", limit=100)
        with self.assertRaisesRegex(ValueError, "start=2.*end=500.*end=301"):
            self.read(path="main.py", repo=self.b, start=2, end=500)
        self.assertEqual(self.read(path="Tests/Flags.swift", end=10)["next_start"], 11)
        parse = cli.parser().parse_args
        self.assertEqual(parse(["read", "main.py"]).path, "main.py")
        self.assertEqual(parse(["read", "--symbol-id", "xyz"]).symbol_id, "xyz")
        args = parse(["grep", "foo", "--repos", self.a, "--repos", self.b])
        self.assertEqual(args.repos, [self.a, self.b])
