from __future__ import annotations

import asyncio
import subprocess
import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

from tests.test_state_and_approval import FakeApprovalGateway
from world.process import approval_scope
from world.slack.approval_text import relay_decision
from world.slack.approvals import ApprovalMixin
from world.toolkit import make_approval_gated, result, tool


def _repo() -> Path:
    root = Path(tempfile.mkdtemp())
    for args in (["init", "-q"], ["config", "user.email", "t@t"], ["config", "user.name", "t"]):
        subprocess.run(["git", "-C", str(root), *args], check=True, capture_output=True)
    (root / "README.md").write_text("base\n")
    subprocess.run(["git", "-C", str(root), "add", "-A"], check=True, capture_output=True)
    subprocess.run(["git", "-C", str(root), "commit", "-qm", "base"], check=True, capture_output=True)
    return root


def git_broken():
    """git answers every call with a failure, as it does on a damaged worktree."""
    failed = subprocess.CompletedProcess([], 128, "", "fatal: not a git repository")
    return patch("world.process.approval_scope.subprocess.run", return_value=failed)


class ChangedFilesTests(unittest.TestCase):
    def test_reports_modified_and_untracked(self) -> None:
        root = _repo()
        (root / "README.md").write_text("edited\n")
        (root / "migrations").mkdir()
        (root / "migrations" / "001.sql").write_text("ALTER TABLE t ADD COLUMN c STRING;")
        self.assertEqual(
            ["README.md", "migrations/001.sql"], approval_scope.changed_files(root)
        )

    def test_a_rename_does_not_corrupt_the_next_entry(self) -> None:
        """A rename spends a second NUL field on the source path. Read as an entry, its
        first three characters get sliced off as a status code."""
        root = _repo()
        (root / "a.txt").write_text("x\n")
        subprocess.run(["git", "-C", str(root), "add", "-A"], check=True, capture_output=True)
        subprocess.run(["git", "-C", str(root), "commit", "-qm", "a"], check=True, capture_output=True)
        subprocess.run(["git", "-C", str(root), "mv", "a.txt", "b.txt"], check=True, capture_output=True)
        (root / "zzz.txt").write_text("later\n")
        files = approval_scope.changed_files(root)
        self.assertIn("b.txt", files)
        self.assertIn("zzz.txt", files)
        self.assertNotIn(".txt", files)     # "a.txt" mangled by a 3-char slice

    def test_no_worktree_and_no_changes_both_pin_nothing(self) -> None:
        self.assertEqual(("", []), approval_scope.fingerprint(None))
        self.assertEqual(("", []), approval_scope.fingerprint(_repo()))

    def test_a_worktree_git_cannot_read_is_not_an_unchanged_one(self) -> None:
        enclosing = _repo()
        (enclosing / ".gitignore").write_text("trees/\n")
        broken = enclosing / "trees" / "one"  # its own .git is gone; the outer repo's is not
        broken.mkdir(parents=True)
        for unreadable in (Path(tempfile.mkdtemp()), Path(tempfile.mkdtemp()) / "gone", broken):
            with self.subTest(unreadable.name), \
                    self.assertRaises(approval_scope.ScopeUnreadableError):
                approval_scope.fingerprint(unreadable)
        root = _repo()
        for failure in (OSError("no git"), subprocess.TimeoutExpired("git", 30)):
            with self.subTest(repr(failure)), \
                    patch("world.process.approval_scope.subprocess.run", side_effect=failure), \
                    self.assertRaises(approval_scope.ScopeUnreadableError):
                approval_scope.fingerprint(root)

    def test_fingerprint_follows_content_not_filenames(self) -> None:
        root = _repo()
        target = root / "m.sql"
        target.write_text("ALTER TABLE t ADD COLUMN c STRING;")
        first, files = approval_scope.fingerprint(root)
        self.assertEqual(["m.sql"], files)
        target.write_text("DROP TABLE t;")
        second, _ = approval_scope.fingerprint(root)
        self.assertNotEqual(first, second)

    def test_describe_names_the_files(self) -> None:
        self.assertEqual("", approval_scope.describe([]))
        self.assertIn("`m.sql`", approval_scope.describe(["m.sql"]))
        self.assertIn("외 2개", approval_scope.describe([f"f{i}" for i in range(10)]))


class _Listener(ApprovalMixin):
    """The mixin under test with only what thread_approved touches."""

    def __init__(self, worktree: Path) -> None:
        self.state = {"approved_threads": {}, "worktrees": {str(worktree): {"thread_ts": "T"}}}
        self.harness = SimpleNamespace(log=lambda _t: None)
        self.saved = 0

    def save_state(self) -> None:
        self.saved += 1


class GateTests(unittest.TestCase):
    def test_grant_survives_an_unrelated_edit_it_already_covered(self) -> None:
        root = _repo()
        (root / "m.sql").write_text("ALTER TABLE t ADD COLUMN c STRING;")
        listener = _Listener(root)
        scope_hash, _ = approval_scope.fingerprint(root)
        listener.state["approved_threads"]["T"] = {"by": "U1", "scope_hash": scope_hash}
        self.assertTrue(listener.thread_approved("T"))
        self.assertTrue(listener.thread_approved("T"))  # checking twice must not consume

    def test_editing_the_approved_file_drops_the_grant(self) -> None:
        root = _repo()
        target = root / "m.sql"
        target.write_text("ALTER TABLE t ADD COLUMN c STRING;")
        listener = _Listener(root)
        scope_hash, _ = approval_scope.fingerprint(root)
        listener.state["approved_threads"]["T"] = {"by": "U1", "scope_hash": scope_hash}

        target.write_text("DROP TABLE t;")
        self.assertFalse(listener.thread_approved("T"))
        # Dropped, not just reported: a later call must not find it again.
        self.assertNotIn("T", listener.state["approved_threads"])
        self.assertIn("changed after the approval", listener.last_refusal("T"))
        self.assertEqual("", listener.last_refusal("T"))  # consumed on read

    def test_a_new_file_appearing_also_invalidates(self) -> None:
        root = _repo()
        (root / "m.sql").write_text("x")
        listener = _Listener(root)
        scope_hash, _ = approval_scope.fingerprint(root)
        listener.state["approved_threads"]["T"] = {"by": "U1", "scope_hash": scope_hash}
        (root / "sneaky.sql").write_text("DROP TABLE t;")
        self.assertFalse(listener.thread_approved("T"))

    def test_an_unpinned_grant_behaves_as_before(self) -> None:
        """With no worktree to pin against, an old grant and a new one both stand."""
        for grant in ({"by": "U1"}, {"by": "U1", "scope_hash": ""}):
            listener = _Listener(_repo())
            listener.state["worktrees"] = {}
            listener.state["approved_threads"]["T"] = grant
            self.assertTrue(listener.thread_approved("T"))

    def test_work_written_after_an_approval_with_nothing_to_pin_is_allowed(self) -> None:
        root = _repo()
        listener = _Listener(root)
        listener._open_grant("T", "U1", {"summary": "add a migration"})
        self.assertEqual("", listener.state["approved_threads"]["T"]["scope_hash"])
        (root / "m.sql").write_text("ALTER TABLE t ADD COLUMN c STRING;")
        self.assertTrue(listener.thread_approved("T"))

    def test_an_old_grant_without_a_hash_is_dropped_when_files_are_changed(self) -> None:
        root = _repo()
        (root / "m.sql").write_text("ALTER TABLE t ADD COLUMN c STRING;")
        listener = _Listener(root)
        listener.state["approved_threads"]["T"] = {"by": "U1"}
        self.assertFalse(listener.thread_approved("T"))
        self.assertNotIn("T", listener.state["approved_threads"])
        self.assertIn("without a record of the files", listener.last_refusal("T"))

    def test_git_failing_while_pinning_leaves_nothing_the_tool_can_use(self) -> None:
        root = _repo()
        (root / "m.sql").write_text("ALTER TABLE t ADD COLUMN c STRING;")
        listener = _Listener(root)
        with git_broken():
            listener._open_grant("T", "U1", {"summary": "add a migration"})
        self.assertFalse(listener.thread_approved("T"))
        self.assertNotIn("T", listener.state["approved_threads"])
        self.assertIn("could not read this thread's changed files when", listener.last_refusal("T"))

    def test_git_failing_at_the_check_refuses_and_says_so(self) -> None:
        root = _repo()
        (root / "m.sql").write_text("ALTER TABLE t ADD COLUMN c STRING;")
        listener = _Listener(root)
        listener._open_grant("T", "U1", {"summary": "add a migration"})
        with git_broken():
            self.assertFalse(listener.thread_approved("T"))
        self.assertNotIn("T", listener.state["approved_threads"])
        self.assertIn("changed files just now", listener.last_refusal("T"))

    def test_no_grant_is_still_just_no(self) -> None:
        listener = _Listener(_repo())
        self.assertFalse(listener.thread_approved("T"))
        self.assertEqual("", listener.last_refusal("T"))


class MessageApprovalTests(unittest.IsolatedAsyncioTestCase):
    """An approval typed by a person or relayed by a bot pins the files like a click."""

    def setUp(self) -> None:
        self.root = _repo()
        self.target = self.root / "m.sql"
        self.target.write_text("ALTER TABLE t ADD COLUMN c STRING;")
        raw = tempfile.TemporaryDirectory()
        self.addCleanup(raw.cleanup)
        self.gateway = FakeApprovalGateway(Path(raw.name))
        self.gateway.state["worktrees"] = {str(self.root): {"thread_ts": "t"}}
        self.ran = 0

        @tool("apply", "applies the migration", {})
        async def apply(_args: dict) -> dict:
            self.ran += 1
            return result(0, "applied")

        self.gated = make_approval_gated(
            apply, is_approved=lambda: self.gateway.thread_approved("t"),
            consume=lambda: self.gateway.consume_thread_approval("t"),
            refusal=lambda: self.gateway.last_refusal("t"),
        )

    async def approve(self, how: str) -> None:
        if how == "typed":
            text, event = "approve", {"user": "U1"}
        else:
            text = relay_decision(True, "t", "1700000000.000100")
            event = {"user": "U2", "bot_id": "B2"}
        self.assertTrue(await self.gateway.on_approver_message("t", text, event))

    async def test_a_file_changed_after_the_approval_stops_the_tool(self) -> None:
        for how in ("typed", "relayed"):
            with self.subTest(how), patch.dict("os.environ", {"RELAY_SECRET": "example-secret"}):
                self.setUp()
                await self.approve(how)
                self.target.write_text("DROP TABLE t;")
                res = await self.gated.handler({})
                self.assertTrue(res["is_error"])
                self.assertIn("changed after the approval", res["content"][0]["text"])
                self.assertEqual(0, self.ran)

    async def test_unchanged_files_let_the_tool_run_once(self) -> None:
        for how in ("typed", "relayed"):
            with self.subTest(how), patch.dict("os.environ", {"RELAY_SECRET": "example-secret"}):
                self.setUp()
                await self.approve(how)
                self.assertFalse((await self.gated.handler({})).get("is_error"))
                self.assertTrue((await self.gated.handler({}))["is_error"])
                self.assertEqual(1, self.ran)


class RefusalMessageTests(unittest.IsolatedAsyncioTestCase):
    async def test_the_agent_is_told_which_refusal_this_is(self) -> None:
        @tool("do_it", "writes something outward", {})
        async def do_it(_args: dict) -> dict:
            return result(0, "done")

        async def run(refusal):
            gated = make_approval_gated(
                do_it, is_approved=lambda: False, consume=lambda: None, refusal=refusal
            )
            return (await gated.handler({}))["content"][0]["text"]

        self.assertIn("no approval is on record", await run(None))
        self.assertIn("files changed", await run(lambda: "the approved files changed"))


if __name__ == "__main__":
    unittest.main()
