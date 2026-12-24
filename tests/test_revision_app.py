import hashlib
import unittest

from grephopper import search
from tests import test_app
from tests.test_tracking_git import git


def policy(n):
    return f"package retry\nconst maxAttempts = {n}\n// maxAttempts is {n}\n"


class RevisionApplication(unittest.TestCase):
    serve = test_app.Application.serve
    cli = test_app.Application.cli

    def setUp(self):
        test_app.Application.setUp(self)
        self.repo = str(self.a)
        for root, n in ((self.a, 3), (self.b, 11)):
            git(root, "init", "-qb", "main")
            (root / "retry.go").write_text(policy(n))
            git(root, "add", "retry.go")
            git(root, "commit", "-qm", "base")
        self.main = git(self.a, "rev-parse", "main")
        git(self.a, "tag", "v1")
        git(self.a, "switch", "-qc", "feature/retry-policy")
        self.path = self.a / "retry.go"
        self.path.write_text(policy(5))
        git(self.a, "commit", "-qam", "feature")
        self.head = git(self.a, "rev-parse", "HEAD")
        self.path.write_text(policy(7))
        (self.a / "retry_test.go").write_text("package retry\n// localOnlyTest\n")

    def state(self):
        return (
            git(self.a, "symbolic-ref", "HEAD"),
            git(self.a, "show-ref"),
            git(self.a, "ls-files", "-s"),
            self.path.read_bytes(),
            (self.a / "retry_test.go").read_bytes(),
        )

    def test_nested_out_worktree_and_commit(self):
        store = "src/adapters/out/store.go"
        adapters = {
            "src/adapters/in/handler.go": "HandleInvoice",
            store: "SaveInvoice",
            "src/adapters/out/store_test.go": "TestSaveInvoice",
        }
        for path, name in adapters.items():
            file = self.a / path
            file.parent.mkdir(parents=True, exist_ok=True)
            file.write_text(f"package adapter\nfunc {name}() {{}}\n")
        git(self.a, "add", "src")
        git(self.a, "commit", "-qm", "adapters")
        self.cli("index")
        with self.serve("--allow-revisions") as (_, call, value):
            page = value("grep", query="package adapter", limit=2)
            paths = [m["path"] for m in page["matches"]]
            self.assertEqual(page["next_offset"], 2)
            page = value("grep", query="package adapter", offset=page["next_offset"])
            paths.extend(m["path"] for m in page["matches"])
            self.assertIsNone(page["next_offset"])
            self.assertCountEqual(paths, adapters)
            for path, name in adapters.items():
                self.assertIn(name, value("read", path=path)["text"])

            marker = "localInvoiceChange"
            (self.a / store).write_text(
                f"package adapter\nfunc SaveInvoice() {{ {marker}() }}\n"
            )
            changes = {c["path"]: c for c in value("review", base="HEAD")["changes"]}
            self.assertEqual(changes[store]["status"], "M")
            self.assertNotIn("index_exclusion", changes[store])
            self.assertEqual(
                changes[store]["base_comparison"]["coverage"], "name_candidates"
            )
            (match,) = value("grep", query=marker)["matches"]
            local = value("read", path=store)
            self.assertIn(marker, local["text"])
            self.assertEqual(match["digest"], local["digest"])
            self.assertEqual(local["provenance"]["file_state"], "modified")
            head = dict(repo=self.repo, revision="HEAD")
            committed = value("read", path=store, **head)["result"]
            self.assertIn("SaveInvoice", committed["text"])
            self.assertNotIn(marker, committed["text"])

            new = "src/adapters/out/local_test.go"
            (self.a / new).write_text("package adapter\nfunc TestLocal() {}\n")
            state = value("read", path=new)["provenance"]["file_state"]
            self.assertEqual(state, "untracked")
            self.assertTrue(call("read", path=new, **head)["result"]["isError"])

    def test_revision_and_worktree_matrix(self):
        before = self.state()
        with self.serve("--allow-revisions") as (_, call, value):
            for ref, sha, n in (
                ("main", self.main, 3),
                ("HEAD", self.head, 5),
                ("v1", self.main, 3),
                (self.head, self.head, 5),
                (None, self.head, 7),
            ):
                with self.subTest(revision=ref):

                    def query(tool, **args):
                        if ref is None:
                            return value(tool, repo=self.repo, **args)
                        reply = value(tool, repo=self.repo, revision=ref, **args)
                        self.assertEqual(reply["repo"], self.repo)
                        self.assertEqual((reply["revision"], reply["sha"]), (ref, sha))
                        return reply["result"]

                    grep = query("grep", query="maxAttempts")["matches"][0]
                    read = query("read", path=grep["path"])
                    hit = query("search", query="maxAttempts")[0]
                    symbol = query("read", symbol_id=hit["id"])
                    source = query("get_context", query="maxAttempts")["evidence"][0]
                    self.assertEqual(read["text"], policy(n).rstrip())
                    digest = hashlib.sha256(policy(n).encode()).hexdigest()
                    for item in (grep, read, symbol, source):
                        self.assertIn(f"const maxAttempts = {n}", item["text"])
                        self.assertEqual(item["digest"], digest)
                    for item in (grep, read, hit, source):
                        if ref is None:
                            origin = item["provenance"]
                            self.assertEqual(origin["head"], self.head)
                            self.assertTrue(origin["dirty"])
                            self.assertEqual(origin["file_state"], "modified")
                        else:
                            self.assertNotIn("provenance", item)

            args = dict(repo=self.repo, revision="main")
            empty = value("grep", query="localOnlyTest", **args)
            self.assertEqual(empty["sha"], self.main)
            self.assertEqual(empty["result"]["matches"], [])
            missing = call("read", path="retry_test.go", **args)
            self.assertTrue(missing["result"]["isError"])
            for tool, params in (
                ("read", {"path": "retry.go"}),
                ("grep", {"query": "maxAttempts"}),
                ("search", {"query": "maxAttempts"}),
                ("get_context", {"query": "maxAttempts"}),
            ):
                error = call(tool, repo=self.repo, revision="missing", **params)
                self.assertTrue(error["result"]["isError"])
                self.assertIn(
                    "Git revision unavailable", error["result"]["content"][0]["text"]
                )
                self.assertNotIn("maxAttempts = 7", str(error))
        self.assertEqual(self.state(), before)

    def test_cli_fast_definition_and_compact_revision_budget(self):
        git(self.a, "add", "store.py")
        git(self.a, "commit", "-qm", "store")
        committed = self.file.read_bytes()
        self.file.write_text("def restore_purchase(): return False\n")
        args = ("restore_purchase", "--repo", self.repo, "--revision", "HEAD")
        found = self.cli(
            "search", *args, "--intent", "definition", "--limit", "1", "--fast"
        )
        self.assertEqual(found["sha"], git(self.a, "rev-parse", "HEAD"))
        (hit,) = found["result"]
        self.assertEqual(hit["reasons"], ["exact identifier"])
        reply = self.cli(
            "get_context",
            *args,
            "--adaptive",
            "--compact",
            "--assess",
            "--budget",
            "320",
        )
        self.assertEqual(reply["sha"], found["sha"])
        result = reply["result"]
        self.assertEqual(result["budget"], 320)
        self.assertLessEqual(search._tokens(reply), result["estimated_tokens"])
        self.assertLessEqual(result["estimated_tokens"], result["budget"])
        self.assertEqual(result["assessment"]["status"], "unverified")
        excerpt = result["evidence"][0]
        self.assertEqual(excerpt["text"], committed.decode().rstrip())
        file = result["files"][excerpt["file"]]
        self.assertEqual(file["path"], hit["path"])
        self.assertEqual(file["digest"], hashlib.sha256(committed).hexdigest())

    def test_sha_keeps_symbol_and_pages_pinned_after_branch_moves(self):
        args = ("read", "retry.go", "--repo", self.repo)
        saved = self.cli(*args)
        with (
            self.serve("--allow-revisions") as (_, _, value),
            self.serve("--allow-revisions") as (_, _, other),
        ):
            branch = dict(repo=self.repo, revision="main")
            first = value("grep", query="maxAttempts", limit=1, **branch)
            search = value("search", query="maxAttempts", diagnostics=True, **branch)
            read = value("read", path="retry.go", end=2, **branch)["result"]
            git(self.a, "branch", "-f", "main", self.head)
            moved = value("read", path="retry.go", **branch)
            self.assertEqual(moved["sha"], self.head)
            self.assertEqual(moved["result"]["text"], policy(5).rstrip())
            sibling = other("read", path="retry.go", repo=str(self.b), revision="main")
            self.assertEqual(sibling["result"]["text"], policy(11).rstrip())
            pinned = dict(repo=first["repo"], revision=first["sha"])
            page = value(
                "grep",
                query="maxAttempts",
                offset=first["result"]["next_offset"],
                **pinned,
            )
            tail = other("read", path="retry.go", start=read["next_start"], **pinned)
            hit = search["result"]["hits"][0]
            symbol = value(
                "read", symbol_id=hit["id"], repo=search["repo"], revision=search["sha"]
            )
            for reply in (page, tail, symbol):
                self.assertEqual(reply["sha"], self.main)
            (match,) = page["result"]["matches"]
            self.assertEqual(match["line"], 3)
            self.assertEqual(match["text"], "// maxAttempts is 3")
            self.assertEqual(tail["result"]["text"], match["text"])
            self.assertIn("const maxAttempts = 3", symbol["result"]["text"])
            for item in (match, tail["result"], symbol["result"]):
                self.assertEqual(item["digest"], read["digest"])
        self.assertEqual(self.cli("--snapshot", *args), saved)
